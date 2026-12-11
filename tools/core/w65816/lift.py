"""
Name:        lift.py
Description: translates 65816 instructions into IR statements that do what LakeSnes's core does
             (snes/reference/lakesnes/cpu.c, the reference the game is checked against), cycle by cycle

Every opcode becomes IR (v60/ir.py, the core's IR), read from the instruction's bytes, lifted for the M, X and E
flags it runs under (the static analysis knows them at every instruction: w65816/analysis.py): its memory read
and written one byte at a time, at the addresses and in the order LakeSnes's core makes the accesses, every flag
set as the core sets it, and the bus cycles that carry no data where the core makes them, as effects:

    fetch ADDRESS     a read of the instruction's own bytes (the opcode, operands, immediates): the value is a
                      constant of the lift, but the read takes its time and leaves the open bus
    idle              an internal cycle; idle_if CONDITION one that depends on the state (the direct page not
                      page-aligned, an indexed address crossing a page, a branch taken)
    check_int         where the core samples the interrupt lines (cpu_checkInt); check_int_if CONDITION
    implied NEXT      the 2-cycle implied instructions' second cycle: the lines sampled, then a read of NEXT if
                      an interrupt is pending, else an idle cycle (cpu_adrImp)
    wai, stp          the CPU waits for an interrupt, stops until a reset

The SNES's PPU, DMA and sound advance with the CPU's cycles, so the C a game is translated into makes all of them,
and stays in step with the reference frame by frame. snes/reference/compare_65816_lift.py runs each instruction
on the core (oracle_65816_step) and on this IR (w65816/interpreter.py) from many states, and compares the
registers, the flags, the pending interrupt and the whole sequence of bus cycles.

Registers: A 0, X 1, Y 2, S 3, D 4 (16 bits), DB 5, PB 6 (8 bits), PC 7 (16 bits; written by whoever runs the IR,
from the instruction's Control, never by statements). With M set the accumulator is A's low byte and its high
byte (B) is kept; with X set, X and Y are 8 bits and their high bytes 0, as the core keeps them. Flags: n v m x d i
z c, and e (emulation mode).

Memory: a Load or a Store of 8 bits at a 24-bit address. Direct page, stack and the pointers read through them are
in bank 0 and wrap at 16 bits; absolute addresses take the data bank and carry into the next bank; long
addresses wrap at 24 bits. A 16-bit value is read low byte first, written low byte first, except by the
read-modify-write instructions, which write the high byte first.

Helpers (helper:NAME, the interpreter's helper(); the runtime's C has the same): adc8 adc16 sbc8 sbc16 (the core's
binary and decimal arithmetic) with _c and _v for their carry and overflow; their arguments the accumulator, the
operand, C and D.

Control is the instruction's Control: how execution goes on, every address 24 bits.
"""
from dataclasses import dataclass, field

from v60 import ir

from . import disassembler as dis

A, X, Y, S, D, DB, PB, PC = range(8)
REGISTER_BITS = {A: 16, X: 16, Y: 16, S: 16, D: 16, DB: 8, PB: 8, PC: 16}
REGISTER_NAMES = ("A", "X", "Y", "S", "D", "DB", "PB", "PC")
FLAGS = ("n", "v", "m", "x", "d", "i", "z", "c")          # P, bits 7-0
FLAG_BITS = {name: 7 - i for i, name in enumerate(FLAGS)}
VECTOR_COP, VECTOR_BRK = 0xFFE4, 0xFFE6
# The opcodes whose indexed addressing always takes its extra cycle (the core's 'write' argument)
WRITE_INDEXED = {0x1E, 0x3E, 0x5E, 0x7E, 0x91, 0x99, 0x9D, 0x9E, 0xDE, 0xFE}


class Unsupported(Exception):
    pass


@dataclass
class Control:
    """How execution goes on after an instruction (every address 24 bits).
    next     on to the next instruction
    goto     to 'target' (BRA, BRL, JMP and JML to a fixed place)
    branch   to 'target' when 'condition' (1 bit) holds, else on (Bcc; MVN and MVP back to themselves)
    call     to 'target' (JSR, JSL) or to the computed 'address' (JSR (abs,x)), the return address pushed by the
             statements
    jump     to the computed 'address' (JMP (abs), JMP (abs,x), JML [abs], BRK, COP)
    return   to the computed 'address' the statements pulled (RTS, RTL, RTI)
    halt     on to the next instruction's address, where the stopped CPU stays (STP)
    """
    kind: str = "next"
    target: int = None
    address: object = None
    condition: object = None


def c(value, bits=32):
    return ir.const(value, bits)


def add(*terms, bits=32):
    value = terms[0]
    for term in terms[1:]:
        value = ir.op("add", (ir.zext(value, bits) if value.bits != bits else value,
                              ir.zext(term, bits) if term.bits != bits else term), bits)
    return value


def mask(value, m):
    return ir.op("and", (value, c(m, value.bits)), value.bits)


def bit(value, number):
    return ir.bit(value, number)


def lnot(value):
    return ir.op("eq", (value, c(0, value.bits)), 1)


def reg(index):
    return ir.Reg(index, REGISTER_BITS[index])


def flag(name):
    return ir.Flag(name)


def combine16(low, high):
    return ir.op("or", (ir.zext(low, 16), ir.op("shl", (ir.zext(high, 16), c(8, 8)), 16)), 16)


@dataclass
class Lifter:
    instruction: object
    m: bool
    x: bool
    e: bool
    statements: list = field(default_factory=list)
    control: Control = field(default_factory=Control)
    temps: int = 0

    @property
    def address(self):
        return self.instruction.address

    @property
    def next_address(self):
        return (self.address & 0xFF0000) | ((self.address + self.instruction.length) & 0xFFFF)

    @property
    def bank(self):
        return self.address & 0xFF0000

    @property
    def data_program_bank(self):
        """The bank the CPU reads the program bank's data from ((abs,X) pointers): the instruction's own, but where
        lift() was told the real one (a decompiler that numbers a fast ROM's banks $80-$FF as $00-$7F)."""
        return self.program_bank if getattr(self, "program_bank", None) is not None else self.bank

    def byte(self, i):
        return self.instruction.raw[i]

    def word(self, i):
        return self.byte(i) | self.byte(i + 1) << 8

    # ---- statements ----

    def temp(self, value, bits=None):
        bits = bits or value.bits
        name = f"t{self.temps}"
        self.temps += 1
        self.statements.append(ir.SetTemp(ir.Temp(name, bits), value))
        return ir.Temp(name, bits)

    def set(self, index, value):
        bits = REGISTER_BITS[index]
        value = ir.trunc(value, bits) if value.bits > bits else ir.zext(value, bits)
        self.statements.append(ir.SetReg(index, value))

    def set_flag(self, name, value):
        self.statements.append(ir.SetFlag(name, value if value.bits == 1 else ir.trunc(value, 1)))

    def effect(self, name, *args):
        self.statements.append(ir.Effect(name, tuple(args)))

    def fetch(self, i):
        self.effect("fetch", c(self.bank | ((self.address + i) & 0xFFFF)))

    def idle(self):
        self.effect("idle")

    def idle_if(self, condition):
        self.effect("idle_if", condition)

    def check_int(self):
        self.effect("check_int")

    def implied(self):
        self.effect("implied", c(self.next_address))

    def read(self, address):
        return self.temp(ir.Load(address, 8))

    def write(self, address, value):
        self.statements.append(ir.Store(address, ir.trunc(value, 8) if value.bits > 8 else value, 8))

    def read_word(self, low, high, int_check):
        first = self.read(low)
        if int_check:
            self.check_int()
        second = self.read(high)
        return self.temp(combine16(first, second))

    def read_value(self, low, high, bits):
        """An operation's operand from memory: 8 bits after the interrupt check, or 16 with it between the
        bytes."""
        if bits == 8:
            self.check_int()
            return self.read(low)
        return self.read_word(low, high, True)

    def write_value(self, low, high, value, bits):
        if bits == 8:
            self.check_int()
            self.write(low, value)
            return
        self.write(low, ir.trunc(value, 8))
        self.check_int()
        self.write(high, ir.trunc(ir.op("shr", (value, c(8, 8)), 16), 8))

    # ---- the stack ----

    def wrap_stack(self, value):
        """S after a step, wrapped to page 1 in emulation mode."""
        if self.e:
            return ir.op("or", (mask(value, 0xFF), c(0x100, 16)), 16)
        return value

    def push8(self, value):
        self.write(ir.zext(reg(S), 32), value)
        self.set(S, self.wrap_stack(ir.op("sub", (reg(S), c(1, 16)), 16)))

    def push16(self, value, int_check):
        self.push8(ir.trunc(ir.op("shr", (value, c(8, 8)), 16), 8))
        if int_check:
            self.check_int()
        self.push8(ir.trunc(value, 8))

    def pull8(self):
        self.set(S, self.wrap_stack(ir.op("add", (reg(S), c(1, 16)), 16)))
        return self.read(ir.zext(reg(S), 32))

    def pull16(self, int_check):
        low = self.pull8()
        if int_check:
            self.check_int()
        high = self.pull8()
        return self.temp(combine16(low, high))

    # ---- flags ----

    def zn(self, value, bits):
        value = ir.trunc(value, bits) if value.bits > bits else value
        self.set_flag("z", ir.op("eq", (value, c(0, bits)), 1))
        self.set_flag("n", bit(value, bits - 1))

    def p(self):
        """The status register as PHP pushes it."""
        value = c(0, 8)
        for name in FLAGS:
            value = ir.op("or", (value, ir.op("shl", (ir.zext(flag(name), 8), c(FLAG_BITS[name], 8)), 8)), 8)
        return value

    def set_p(self, value):
        """cpu_setFlags: P from 'value' (8 bits); emulation mode forces M and X and S's page; X set clears the
        index registers' high bytes."""
        value = self.temp(value)
        for name in FLAGS:
            self.set_flag(name, bit(value, FLAG_BITS[name]))
        if self.e:
            self.set_flag("m", c(1, 1))
            self.set_flag("x", c(1, 1))
            self.set(S, ir.op("or", (mask(reg(S), 0xFF), c(0x100, 16)), 16))
        self.clear_index_high(flag("x"))

    def clear_index_high(self, condition):
        """X and Y keep only their low bytes when 'condition' (1 bit, or True) holds."""
        for index in (X, Y):
            if condition is True:
                self.set(index, mask(reg(index), 0xFF))
            else:
                self.set(index, ir.op("select", (condition, mask(reg(index), 0xFF), reg(index)), 16))

    # ---- registers at their width ----

    def acc(self):
        return ir.trunc(reg(A), 8) if self.m else reg(A)

    def set_acc(self, value):
        """A's low byte (M set: B kept) or all of it."""
        if self.m:
            value = ir.trunc(value, 8) if value.bits > 8 else value
            self.set(A, ir.op("or", (mask(reg(A), 0xFF00), ir.zext(value, 16)), 16))
        else:
            self.set(A, value)

    def index(self, number):
        return ir.trunc(reg(number), 8) if self.x else reg(number)

    def set_index(self, number, value):
        if self.x:
            value = ir.trunc(value, 8) if value.bits > 8 else value
        self.set(number, ir.zext(value, 16))

    # ---- addressing modes: the fetches and cycles, then (low, high) addresses, 32-bit expressions ----

    def dp_cycle(self):
        """The extra cycle when the direct page is not page-aligned."""
        self.idle_if(ir.op("ne", (mask(reg(D), 0xFF), c(0, 16)), 1))

    def dp(self, offset, index=None):
        base = add(reg(D), c(offset), *([reg(index)] if index is not None else []))
        return mask(base, 0xFFFF), mask(add(base, c(1)), 0xFFFF)

    def index_cycle(self, base, index_register):
        """abx, aby, idy: the extra cycle a write, 16-bit index registers or a page crossed takes."""
        if self.instruction.opcode in WRITE_INDEXED or not self.x:
            self.idle()
        else:
            crossed = ir.op("ult", (c(0xFF), add(mask(ir.zext(base, 32), 0xFF), reg(index_register))), 1)
            self.idle_if(crossed)

    def operand_addresses(self, mode):
        b1 = self.byte(1)
        databank = ir.op("shl", (ir.zext(reg(DB), 32), c(16, 8)), 32)
        self.fetch(1)
        if mode == dis.D:
            self.dp_cycle()
            return self.dp(b1)
        if mode in (dis.DX, dis.DY):
            self.dp_cycle()
            self.idle()
            return self.dp(b1, X if mode == dis.DX else Y)
        if mode in (dis.DI, dis.DXI):
            self.dp_cycle()
            if mode == dis.DXI:
                self.idle()
            low, high = self.dp(b1, X if mode == dis.DXI else None)
            pointer = self.read_word(low, high, False)
            base = add(databank, pointer)
            return base, mask(add(base, c(1)), 0xFFFFFF)
        if mode == dis.DIY:
            self.dp_cycle()
            low, high = self.dp(b1)
            pointer = self.read_word(low, high, False)
            self.index_cycle(pointer, Y)
            base = add(databank, pointer, reg(Y))
            return mask(base, 0xFFFFFF), mask(add(base, c(1)), 0xFFFFFF)
        if mode in (dis.DLI, dis.DLIY):
            self.dp_cycle()
            low, high = self.dp(b1)
            word = self.read_word(low, high, False)
            bank_byte = self.read(mask(add(reg(D), c(b1 + 2)), 0xFFFF))
            pointer = self.temp(ir.op("or", (ir.zext(word, 32), ir.op("shl", (ir.zext(bank_byte, 32), c(16, 8)),
                                                                                32)), 32))
            base = add(pointer, reg(Y)) if mode == dis.DLIY else pointer
            return mask(base, 0xFFFFFF), mask(add(base, c(1)), 0xFFFFFF)
        if mode == dis.S:
            self.idle()
            base = add(reg(S), c(b1))
            return mask(base, 0xFFFF), mask(add(base, c(1)), 0xFFFF)
        if mode == dis.SIY:
            self.idle()
            base = add(reg(S), c(b1))
            pointer = self.read_word(mask(base, 0xFFFF), mask(add(base, c(1)), 0xFFFF), False)
            self.idle()
            full = add(databank, pointer, reg(Y))
            return mask(full, 0xFFFFFF), mask(add(full, c(1)), 0xFFFFFF)
        self.fetch(2)
        if mode in (dis.A, dis.AX, dis.AY):
            word = self.word(1)
            base = add(databank, c(word))
            if mode == dis.A:
                return base, mask(add(base, c(1)), 0xFFFFFF)
            index_register = X if mode == dis.AX else Y
            self.index_cycle(c(word, 16), index_register)
            base = add(base, reg(index_register))
            return mask(base, 0xFFFFFF), mask(add(base, c(1)), 0xFFFFFF)
        if mode in (dis.AL, dis.ALX):
            self.fetch(3)
            base = c(self.word(1) | self.byte(3) << 16)
            if mode == dis.ALX:
                base = mask(add(base, reg(X)), 0xFFFFFF)
            return base, mask(add(base, c(1)), 0xFFFFFF)
        raise Unsupported(f"addressing mode {mode}")

    def immediate(self, bits):
        """An immediate operand: its bytes read as an operation reads memory (cpu_adrImm hands the addresses on)."""
        if bits == 8:
            self.check_int()
            self.fetch(1)
            return c(self.byte(1), 8)
        self.fetch(1)
        self.check_int()
        self.fetch(2)
        return c(self.word(1), 16)

    def operand(self, mode, bits):
        """The value an operation reads: an immediate or memory."""
        if mode == dis.IMM:
            return self.immediate(bits)
        low, high = self.operand_addresses(mode)
        # (an operand outside work RAM and the ROM, the board's registers or nothing at all, reads as the data bus
        # holds it: the open bus, the last byte the CPU read, which is the operand's last byte (the address's
        # high byte, or its bank): Effect open_bus, which the C needs as it fetches no operand)
        if mode in (dis.A, dis.AX, dis.AY) and 0x2000 <= self.word(1) < 0x8000:
            self.effect("open_bus", c(self.byte(2), 8))
        elif mode in (dis.AL, dis.ALX) and 0x2000 <= self.word(1) < 0x8000 and self.byte(3) & 0x7F < 0x40:
            self.effect("open_bus", c(self.byte(3), 8))
        return self.read_value(low, high, bits)

    # ---- the instructions ----

    def lift(self):
        name, _, mode = dis.OPCODES[self.instruction.opcode]
        accumulator_bits = 8 if self.m else 16
        index_bits = 8 if self.x else 16
        method = getattr(self, "op_" + name, None)
        if method is None:
            raise Unsupported(name)
        self.effect("fetch", c(self.address))
        method(mode, accumulator_bits, index_bits)
        return self

    # loads and stores
    def op_lda(self, mode, w, xw):
        self.set_acc(self.operand(mode, w))
        self.zn(self.acc(), w)

    def op_ldx(self, mode, w, xw):
        self.set_index(X, self.operand(mode, xw))
        self.zn(self.index(X), xw)

    def op_ldy(self, mode, w, xw):
        self.set_index(Y, self.operand(mode, xw))
        self.zn(self.index(Y), xw)

    def store(self, mode, value, bits):
        low, high = self.operand_addresses(mode)
        self.write_value(low, high, value, bits)

    def op_sta(self, mode, w, xw):
        self.store(mode, self.acc(), w)

    def op_stx(self, mode, w, xw):
        self.store(mode, self.index(X), xw)

    def op_sty(self, mode, w, xw):
        self.store(mode, self.index(Y), xw)

    def op_stz(self, mode, w, xw):
        self.store(mode, c(0, w), w)

    # logic and arithmetic on A
    def logic(self, mode, w, operator):
        value = self.operand(mode, w)
        self.set_acc(ir.op(operator, (self.acc(), value), w))
        self.zn(self.acc(), w)

    def op_and(self, mode, w, xw):
        self.logic(mode, w, "and")

    def op_ora(self, mode, w, xw):
        self.logic(mode, w, "or")

    def op_eor(self, mode, w, xw):
        self.logic(mode, w, "xor")

    def arithmetic(self, mode, w, name):
        value = self.operand(mode, w)
        args = (self.acc(), value, flag("c"), flag("d"))
        result = self.temp(ir.op(f"helper:{name}{w}", args, w))
        carry = self.temp(ir.op(f"helper:{name}{w}_c", args, 1))
        overflow = self.temp(ir.op(f"helper:{name}{w}_v", args, 1))
        self.set_flag("v", overflow)
        self.set_flag("c", carry)
        self.set_acc(result)
        self.zn(self.acc(), w)

    def op_adc(self, mode, w, xw):
        self.arithmetic(mode, w, "adc")

    def op_sbc(self, mode, w, xw):
        self.arithmetic(mode, w, "sbc")

    def compare(self, mode, register_value, bits):
        value = self.operand(mode, bits)
        self.set_flag("c", ir.op("ule", (value, register_value), 1))
        self.zn(ir.op("sub", (register_value, value), bits), bits)

    def op_cmp(self, mode, w, xw):
        self.compare(mode, self.acc(), w)

    def op_cpx(self, mode, w, xw):
        self.compare(mode, self.index(X), xw)

    def op_cpy(self, mode, w, xw):
        self.compare(mode, self.index(Y), xw)

    def op_bit(self, mode, w, xw):
        value = self.operand(mode, w)
        self.set_flag("z", ir.op("eq", (ir.op("and", (self.acc(), value), w), c(0, w)), 1))
        if mode != dis.IMM:
            self.set_flag("n", bit(value, w - 1))
            self.set_flag("v", bit(value, w - 2))

    # read-modify-write
    def modify(self, mode, w, compute):
        """compute(value, accumulator) sets the flags and returns the result to write."""
        if mode == dis.ACC:
            self.implied()
            compute(self.acc(), accumulator=True)
            return
        low, high = self.operand_addresses(mode)
        if w == 8:
            value = self.read(low)
        else:
            value = self.read_word(low, high, False)
        self.idle()
        result = compute(value, accumulator=False)
        if w == 8:
            self.check_int()
            self.write(low, result)
        else:
            self.write(high, ir.trunc(ir.op("shr", (result, c(8, 8)), 16), 8))
            self.check_int()
            self.write(low, ir.trunc(result, 8))

    def shift(self, mode, w, kind):
        def compute(value, accumulator):
            if kind == "asl":
                result = ir.op("shl", (value, c(1, 8)), w)
                carry = bit(value, w - 1)
            elif kind == "lsr":
                result = ir.op("shr", (value, c(1, 8)), w)
                carry = bit(value, 0)
            elif kind == "rol":
                result = ir.op("or", (ir.op("shl", (value, c(1, 8)), w), ir.zext(flag("c"), w)), w)
                carry = bit(value, w - 1)
            else:
                result = ir.op("or", (ir.op("shr", (value, c(1, 8)), w),
                                      ir.op("shl", (ir.zext(flag("c"), w), c(w - 1, 8)), w)), w)
                carry = bit(value, 0)
            result = self.temp(result)
            carry = self.temp(carry)
            if accumulator:
                self.set_flag("c", carry)
                self.set_acc(result)
                self.zn(self.acc(), w)
            else:
                self.zn(result, w)
                self.set_flag("c", carry)
            return result
        self.modify(mode, w, compute)

    def op_asl(self, mode, w, xw):
        self.shift(mode, w, "asl")

    def op_lsr(self, mode, w, xw):
        self.shift(mode, w, "lsr")

    def op_rol(self, mode, w, xw):
        self.shift(mode, w, "rol")

    def op_ror(self, mode, w, xw):
        self.shift(mode, w, "ror")

    def step(self, mode, w, delta):
        def compute(value, accumulator):
            result = self.temp(ir.op("add" if delta > 0 else "sub", (value, c(1, w)), w))
            if accumulator:
                self.set_acc(result)
                self.zn(self.acc(), w)
            else:
                self.zn(result, w)
            return result
        self.modify(mode, w, compute)

    def op_inc(self, mode, w, xw):
        self.step(mode, w, 1)

    def op_dec(self, mode, w, xw):
        self.step(mode, w, -1)

    def op_ina(self, mode, w, xw):
        self.step(dis.ACC, w, 1)

    def op_dea(self, mode, w, xw):
        self.step(dis.ACC, w, -1)

    def test_bits(self, mode, w, setting):
        def compute(value, accumulator):
            self.set_flag("z", ir.op("eq", (ir.op("and", (self.acc(), value), w), c(0, w)), 1))
            if setting:
                return self.temp(ir.op("or", (value, self.acc()), w))
            return self.temp(ir.op("and", (value, ir.op("not", (self.acc(),), w)), w))
        self.modify(mode, w, compute)

    def op_tsb(self, mode, w, xw):
        self.test_bits(mode, w, True)

    def op_trb(self, mode, w, xw):
        self.test_bits(mode, w, False)

    # index registers
    def index_step(self, number, xw, delta):
        self.implied()
        result = ir.op("add" if delta > 0 else "sub", (self.index(number), c(1, xw)), xw)
        self.set_index(number, result)
        self.zn(self.index(number), xw)

    def op_inx(self, mode, w, xw):
        self.index_step(X, xw, 1)

    def op_iny(self, mode, w, xw):
        self.index_step(Y, xw, 1)

    def op_dex(self, mode, w, xw):
        self.index_step(X, xw, -1)

    def op_dey(self, mode, w, xw):
        self.index_step(Y, xw, -1)

    # transfers
    def to_acc(self, value, w):
        self.implied()
        self.set_acc(value)
        self.zn(self.acc(), w)

    def op_txa(self, mode, w, xw):
        self.to_acc(ir.trunc(reg(X), 8) if self.m else reg(X), w)

    def op_tya(self, mode, w, xw):
        self.to_acc(ir.trunc(reg(Y), 8) if self.m else reg(Y), w)

    def to_index(self, number, value, xw):
        self.implied()
        self.set_index(number, ir.trunc(value, 8) if self.x else value)
        self.zn(self.index(number), xw)

    def op_tax(self, mode, w, xw):
        self.to_index(X, reg(A), xw)

    def op_tay(self, mode, w, xw):
        self.to_index(Y, reg(A), xw)

    def op_txy(self, mode, w, xw):
        self.to_index(Y, reg(X), xw)

    def op_tyx(self, mode, w, xw):
        self.to_index(X, reg(Y), xw)

    def op_tsx(self, mode, w, xw):
        self.to_index(X, reg(S), xw)

    def op_txs(self, mode, w, xw):
        self.implied()
        self.set(S, reg(X))

    def op_tcs(self, mode, w, xw):
        self.implied()
        self.set(S, reg(A))

    def op_tsc(self, mode, w, xw):
        self.implied()
        self.set(A, reg(S))
        self.zn(reg(A), 16)

    def op_tcd(self, mode, w, xw):
        self.implied()
        self.set(D, reg(A))
        self.zn(reg(D), 16)

    def op_tdc(self, mode, w, xw):
        self.implied()
        self.set(A, reg(D))
        self.zn(reg(A), 16)

    def op_xba(self, mode, w, xw):
        low = self.temp(ir.trunc(reg(A), 8))
        high = self.temp(ir.trunc(ir.op("shr", (reg(A), c(8, 8)), 16), 8))
        self.set(A, ir.op("or", (ir.op("shl", (ir.zext(low, 16), c(8, 8)), 16), ir.zext(high, 16)), 16))
        self.zn(high, 8)
        self.idle()
        self.check_int()
        self.idle()

    # flags
    def set_flag_implied(self, name, value):
        self.implied()
        self.set_flag(name, c(value, 1))

    def op_clc(self, mode, w, xw):
        self.set_flag_implied("c", 0)

    def op_sec(self, mode, w, xw):
        self.set_flag_implied("c", 1)

    def op_cli(self, mode, w, xw):
        self.set_flag_implied("i", 0)

    def op_sei(self, mode, w, xw):
        self.set_flag_implied("i", 1)

    def op_cld(self, mode, w, xw):
        self.set_flag_implied("d", 0)

    def op_sed(self, mode, w, xw):
        self.set_flag_implied("d", 1)

    def op_clv(self, mode, w, xw):
        self.set_flag_implied("v", 0)

    def change_p(self, setting):
        value = self.byte(1)
        self.fetch(1)
        self.check_int()
        for name in FLAGS:
            if value >> FLAG_BITS[name] & 1:
                self.set_flag(name, c(1 if setting else 0, 1))
        if self.e:
            self.set_flag("m", c(1, 1))
            self.set_flag("x", c(1, 1))
            self.set(S, ir.op("or", (mask(reg(S), 0xFF), c(0x100, 16)), 16))
        new_x = self.e or ((self.x or bool(value & 0x10)) if setting else (self.x and not value & 0x10))
        if new_x:
            self.clear_index_high(True)
        self.idle()

    def op_rep(self, mode, w, xw):
        self.change_p(False)

    def op_sep(self, mode, w, xw):
        self.change_p(True)

    def op_xce(self, mode, w, xw):
        self.implied()
        carry = self.temp(flag("c"))
        self.set_flag("c", c(int(self.e), 1))
        self.set_flag("e", carry)
        self.set_flag("m", ir.op("or", (flag("m"), carry), 1))
        self.set_flag("x", ir.op("or", (flag("x"), carry), 1))
        self.set(S, ir.op("select", (carry, ir.op("or", (mask(reg(S), 0xFF), c(0x100, 16)), 16), reg(S)), 16))
        self.clear_index_high(flag("x"))

    # the stack
    def push_register(self, value, eight):
        self.idle()
        if eight:
            self.check_int()
            self.push8(ir.trunc(value, 8))
        else:
            self.push16(value, True)

    def op_pha(self, mode, w, xw):
        self.push_register(reg(A), self.m)

    def op_phx(self, mode, w, xw):
        self.push_register(reg(X), self.x)

    def op_phy(self, mode, w, xw):
        self.push_register(reg(Y), self.x)

    def op_php(self, mode, w, xw):
        self.idle()
        self.check_int()
        self.push8(self.p())

    def op_phb(self, mode, w, xw):
        self.push_register(reg(DB), True)

    def op_phk(self, mode, w, xw):
        self.push_register(reg(PB), True)

    def op_phd(self, mode, w, xw):
        self.push_register(reg(D), False)

    def pull_register(self, eight):
        self.idle()
        self.idle()
        if eight:
            self.check_int()
            return self.pull8()
        return self.pull16(True)

    def op_pla(self, mode, w, xw):
        self.set_acc(self.pull_register(self.m))
        self.zn(self.acc(), w)

    def op_plx(self, mode, w, xw):
        self.set_index(X, self.pull_register(self.x))
        self.zn(self.index(X), xw)

    def op_ply(self, mode, w, xw):
        self.set_index(Y, self.pull_register(self.x))
        self.zn(self.index(Y), xw)

    def op_plb(self, mode, w, xw):
        self.set(DB, self.pull_register(True))
        self.zn(reg(DB), 8)

    def op_pld(self, mode, w, xw):
        self.set(D, self.pull_register(False))
        self.zn(reg(D), 16)

    def op_plp(self, mode, w, xw):
        self.set_p(self.pull_register(True))

    def op_pea(self, mode, w, xw):
        self.fetch(1)
        self.fetch(2)
        self.push16(c(self.word(1), 16), True)

    def op_pei(self, mode, w, xw):
        self.fetch(1)
        self.dp_cycle()
        low, high = self.dp(self.byte(1))
        self.push16(self.read_word(low, high, False), True)

    def op_per(self, mode, w, xw):
        self.fetch(1)
        self.fetch(2)
        self.idle()
        self.push16(c((self.address + 3 + self.word(1)) & 0xFFFF, 16), True)

    # control
    def branch(self, condition):
        condition = self.temp(condition)
        self.effect("check_int_if", lnot(condition))
        self.fetch(1)
        self.effect("check_int_if", condition)
        self.idle_if(condition)
        self.control = Control("branch", target=self.instruction.target, condition=condition)

    def op_bpl(self, mode, w, xw):
        self.branch(lnot(flag("n")))

    def op_bmi(self, mode, w, xw):
        self.branch(flag("n"))

    def op_bvc(self, mode, w, xw):
        self.branch(lnot(flag("v")))

    def op_bvs(self, mode, w, xw):
        self.branch(flag("v"))

    def op_bcc(self, mode, w, xw):
        self.branch(lnot(flag("c")))

    def op_bcs(self, mode, w, xw):
        self.branch(flag("c"))

    def op_bne(self, mode, w, xw):
        self.branch(lnot(flag("z")))

    def op_beq(self, mode, w, xw):
        self.branch(flag("z"))

    def op_bra(self, mode, w, xw):
        self.fetch(1)
        self.check_int()
        self.idle()
        self.control = Control("goto", target=self.instruction.target)

    def op_brl(self, mode, w, xw):
        self.fetch(1)
        self.fetch(2)
        self.check_int()
        self.idle()
        self.control = Control("goto", target=self.instruction.target)

    def op_jmp(self, mode, w, xw):
        if mode == dis.A:
            self.fetch(1)
            self.check_int()
            self.fetch(2)
            self.control = Control("goto", target=self.instruction.target)
            return
        if mode == dis.AL:
            self.fetch(1)
            self.fetch(2)
            self.check_int()
            self.fetch(3)
            self.control = Control("goto", target=self.instruction.target)
            return
        pointer = self.word(1)
        self.fetch(1)
        self.fetch(2)
        if mode == dis.AI:          # (abs): the pointer in bank 0
            value = self.read_word(c(pointer), c((pointer + 1) & 0xFFFF), True)
        else:                       # (abs,x): the pointer in the program bank
            self.idle()
            value = self.indexed_pointer(pointer)
        self.control = Control("jump", address=add(c(self.bank), value))

    def indexed_pointer(self, pointer):
        base = add(c(pointer), reg(X))
        bank = c(self.data_program_bank)
        return self.read_word(add(bank, mask(base, 0xFFFF)), add(bank, mask(add(base, c(1)), 0xFFFF)), True)

    def op_jml(self, mode, w, xw):
        pointer = self.word(1)
        self.fetch(1)
        self.fetch(2)
        value = self.read_word(c(pointer), c((pointer + 1) & 0xFFFF), False)
        self.check_int()
        bank_byte = self.read(c((pointer + 2) & 0xFFFF))
        self.set(PB, bank_byte)
        self.control = Control("jump", address=ir.op("or", (ir.zext(value, 32), ir.op(
            "shl", (ir.zext(bank_byte, 32), c(16, 8)), 32)), 32))

    def op_jsr(self, mode, w, xw):
        return_address = (self.address + 2) & 0xFFFF
        if mode == dis.A:
            self.fetch(1)
            self.fetch(2)
            self.idle()
            self.push16(c(return_address, 16), True)
            self.control = Control("call", target=self.instruction.target)
            return
        self.fetch(1)                               # (abs,x): pushed between its operand's bytes
        self.push16(c(return_address, 16), False)
        self.fetch(2)
        self.idle()
        value = self.indexed_pointer(self.word(1))
        self.control = Control("call", address=add(c(self.bank), value))

    def op_jsl(self, mode, w, xw):
        self.fetch(1)
        self.fetch(2)
        self.push8(reg(PB))
        self.idle()
        self.fetch(3)
        self.push16(c((self.address + 3) & 0xFFFF, 16), True)
        self.set(PB, c(self.byte(3), 8))
        self.control = Control("call", target=self.instruction.target)

    def op_rts(self, mode, w, xw):
        self.idle()
        self.idle()
        value = self.pull16(False)
        self.check_int()
        self.idle()
        self.control = Control("return", address=add(c(self.bank), mask(add(value, c(1)), 0xFFFF)))

    def op_rtl(self, mode, w, xw):
        self.idle()
        self.idle()
        value = self.pull16(False)
        self.check_int()
        bank_byte = self.pull8()
        self.set(PB, bank_byte)
        self.control = Control("return", address=ir.op("or", (
            mask(add(value, c(1)), 0xFFFF), ir.op("shl", (ir.zext(bank_byte, 32), c(16, 8)), 32)), 32))

    def op_rti(self, mode, w, xw):
        self.idle()
        self.idle()
        self.set_p(self.pull8())
        value = self.pull16(False)
        self.check_int()
        bank_byte = self.pull8()
        self.set(PB, bank_byte)
        self.control = Control("return", address=ir.op("or", (
            ir.zext(value, 32), ir.op("shl", (ir.zext(bank_byte, 32), c(16, 8)), 32)), 32))

    def interrupt(self, vector):
        self.fetch(1)
        self.push8(reg(PB))
        self.push16(c((self.address + 2) & 0xFFFF, 16), False)
        self.push8(self.p())
        self.set_flag("i", c(1, 1))
        self.set_flag("d", c(0, 1))
        self.set(PB, c(0, 8))
        value = self.read_word(c(vector), c(vector + 1), True)
        self.control = Control("jump", address=ir.zext(value, 32))

    def op_brk(self, mode, w, xw):
        self.interrupt(VECTOR_BRK)

    def op_cop(self, mode, w, xw):
        self.interrupt(VECTOR_COP)

    def block_move(self, step):
        destination, source = self.byte(1), self.byte(2)
        self.fetch(1)
        self.fetch(2)
        self.set(DB, c(destination, 8))
        value = self.read(add(c(source << 16), ir.zext(reg(X), 32)))
        self.write(add(c(destination << 16), ir.zext(reg(Y), 32)), value)
        self.set(A, ir.op("sub", (reg(A), c(1, 16)), 16))
        operator = "add" if step > 0 else "sub"
        self.set(X, ir.op(operator, (reg(X), c(1, 16)), 16))
        self.set(Y, ir.op(operator, (reg(Y), c(1, 16)), 16))
        if self.x:
            self.clear_index_high(True)
        self.idle()
        self.check_int()
        self.idle()
        self.control = Control("branch", target=self.address,
                               condition=ir.op("ne", (reg(A), c(0xFFFF, 16)), 1))

    def op_mvn(self, mode, w, xw):
        self.block_move(1)

    def op_mvp(self, mode, w, xw):
        self.block_move(-1)

    # the rest
    def op_nop(self, mode, w, xw):
        self.implied()

    def op_wdm(self, mode, w, xw):
        self.check_int()
        self.fetch(1)

    def op_wai(self, mode, w, xw):
        self.effect("wai")
        self.idle()
        self.idle()

    def op_stp(self, mode, w, xw):
        self.effect("stp")
        self.idle()
        self.idle()
        self.control = Control("halt")


def lift(mem, address, m, x, e=False, program_bank=None):
    """The Lifter (statements, control) of the instruction at the 24-bit 'address' under the flags M, X, E
    (True: set); program_bank: the bank the CPU runs it in, where 'address' is another's mirror (data it reads
    from its program bank comes from there)."""
    if e:
        m = x = True
    instruction = dis.decode(mem, address, m, x)
    lifter = Lifter(instruction, m, x, e)
    lifter.program_bank = program_bank
    return lifter.lift()
