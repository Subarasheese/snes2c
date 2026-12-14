"""
Name:        values.py
Description: where a 65816 jump through memory goes, from the code before it: a symbolic run of the lifted
             instructions (w65816/lift.py) that leaves the target as an expression

A window is the straight-line code that leads to the jump: back from it, one predecessor at a time, up to the
function's entry or to a place several paths meet. It runs on symbols instead of values: what the registers,
flags and memory hold where the window starts is unknown, each byte or register its own symbol; at a function's
entry the stack holds its return address, the bytes ret0 ret1 (and ret2, the bank, after JSL) above S. A value is
an affine form, a constant plus symbols times coefficients: what adding, shifting and combining bytes into words
keep exactly; an operation that does not keep that form (an AND that is no mask, a comparison of unknowns) gives
a new symbol. A read from the ROM at a constant address is its byte; a read anywhere else that nothing in the
window wrote is a symbol that remembers its address (a table byte).

The jump's target then says what the jump is:
    constant                    one target
    table bytes at base + k*i   a jump table: entry n is the target with i = n (each byte read at base + k*n);
                                the bytes may come from several tables indexed alike
    table bytes at ret + k*i    a table call: the routine reads a table placed after each call to it, the
                                return address the call pushed being where (entry n at the call site's return
                                address + k*n)
anything else (a pointer the game wrote in RAM elsewhere, a value computed from unknowns) is not resolved here.
The data bank, when the window does not set it, is taken to be the program bank (PHK PLB is the rule), and the
direct page to be 0 (pointers built on the direct page are read back as absolute addresses: JML [$0000]).

The decimal flag is taken to be clear and the CPU in native mode: code that computes jump targets does not use
BCD.
"""
from dataclasses import dataclass, field
from itertools import count

from v60 import ir

from . import disassembler as dis
from . import interpreter, lift

MAX_WINDOW = 48


class Lin:
    """const + sum(coefficient * symbol). Symbols are hashable tuples."""
    __slots__ = ("const", "terms")

    def __init__(self, const=0, terms=None):
        self.const = const
        self.terms = {s: c for s, c in (terms or {}).items() if c}

    @property
    def is_const(self):
        return not self.terms

    def key(self):
        return (self.const, tuple(sorted(self.terms.items(), key=repr)))

    def __add__(self, other):
        terms = dict(self.terms)
        for s, c in other.terms.items():
            terms[s] = terms.get(s, 0) + c
        return Lin(self.const + other.const, terms)

    def scale(self, factor):
        return Lin(self.const * factor, {s: c * factor for s, c in self.terms.items()})

    def masked(self, bits):
        """Modulo 2^bits: coefficients reduced, terms that vanish dropped (a symbol stands for a value inside its
        own width, so a term shifted out of the width is gone)."""
        m = (1 << bits) - 1
        return Lin(self.const & m, {s: c & m for s, c in self.terms.items()})

    def __repr__(self):
        return " + ".join([f"{self.const:#x}"] + [f"{c:#x}*{s}" for s, c in self.terms.items()])


def sym(*name):
    return Lin(0, {name: 1})


def symbol_bits(symbol):
    """The width of what a symbol stands for, where known: a register's byte, a byte read from memory, DB, a
    flag; None for the others (a value an operation made)."""
    if symbol[0] in ("A", "X", "Y", "S") and symbol[1:] in (("lo",), ("hi",)):
        return 8
    if symbol[0] in ("ram", "tb", "DB"):
        return 8
    if symbol[0] == "f":
        return 1
    return None


def largest(value):
    """The most the symbols of a Lin may add to its constant, or None (a width not known, a negative term)."""
    most = 0
    for symbol, coefficient in value.terms.items():
        bits = symbol_bits(symbol)
        if bits is None or coefficient < 0:
            return None
        most += coefficient * ((1 << bits) - 1)
    return most


def word(name):
    """A 16-bit register where a window starts: its two bytes, each a symbol."""
    return Lin(0, {(name, "lo"): 1, (name, "hi"): 0x100})


def register_bytes(name, value):
    """Replacements for word(name)'s byte symbols by a Lin's bytes."""
    return {(name, "lo"): value.masked(8),
            (name, "hi"): Lin(value.const >> 8, {s: c >> 8 for s, c in value.terms.items()}).masked(8)}


@dataclass
class Dispatch:
    """A resolved jump: 'targets' (constant ones) or a table read through entry(n, ret)."""
    targets: list = field(default_factory=list)
    table: object = None        # Lin of the target, with table bytes ('tb', key) whose addresses hold ('i',)
    bytes_: dict = None         # table byte symbol -> its address Lin
    index: tuple = None         # the index: ((symbol, coefficient), ...), entry n where they sum to stride * n
    stride: int = 0
    inline: bool = False        # the table is placed after each call to the routine

    def entry(self, n, ret=None, read8=None, data_bank=None):
        """(target, byte addresses) of entry n; ret: the call's return address bytes for an inline table."""
        values = {}
        addresses = []
        for symbol, address in self.bytes_.items():
            a = substitute(address, self.index, n, ret, data_bank, stride=self.stride)
            if a is None:
                return None, None
            addresses.append(a)
            values[symbol] = read8(a)
        target = substitute(self.table, None, 0, ret, data_bank, values)
        return target, addresses


def substitute(value, index, n, ret, data_bank, extra=None, stride=None):
    total = value.const
    index_terms = dict(index) if index is not None else {}
    if index_terms:
        total += (stride or min(index_terms.values())) * n
    for s, c in value.terms.items():
        if s in index_terms:
            continue
        elif s[0] == "ret" and ret is not None:
            v = ret[s[1]]
        elif s[0] == "DB" and data_bank is not None:
            v = data_bank
        elif extra is not None and s in extra:
            v = extra[s]
        else:
            return None
        total += c * v
    return total & 0xFFFFFF


class Evaluator:
    def __init__(self, cartridge, rom_address):
        self.cartridge = cartridge
        self.rom_address = rom_address      # address -> True when it reads the ROM
        self.fresh = count()

    def new(self, hint="u"):
        return sym(hint, next(self.fresh))

    def run(self, mem, window, flags, at_entry):
        """The target Lin of the window's last instruction (a jump, call or return), or None."""
        regs = [word("A"), word("X"), word("Y"), word("S"), Lin(0), sym("DB"), None, None]
        first = window[0]
        regs[lift.PB] = Lin(first >> 16)
        values = {name: self.new("f") for name in lift.FLAGS}
        values["d"] = Lin(0)
        values["e"] = Lin(0)
        memory = {}
        self.addresses = {}                 # memory key -> the address Lin of what the window wrote
        self.stored_by = {}                 # memory key -> the instruction that wrote it
        if at_entry:
            for j in range(3):
                memory[(word("S") + Lin(1 + j)).key()] = sym("ret", j)
        target = None
        self.memory = memory
        for position, address in enumerate(window):
            m, x = flags[address]
            values["m"], values["x"] = Lin(int(m)), Lin(int(x))
            regs[lift.PB] = Lin(address >> 16)
            if self.block_move(mem, address, regs, memory):
                continue
            lifter = lift.lift(mem, address, m, x)
            temps = {}
            for statement in lifter.statements:
                if isinstance(statement, ir.SetTemp):
                    temps[statement.temp.name] = self.value(statement.value, regs, values, temps, memory) \
                        .masked(statement.temp.bits)
                elif isinstance(statement, ir.SetReg):
                    regs[statement.index] = self.value(statement.value, regs, values, temps, memory).masked(
                        lift.REGISTER_BITS[statement.index])
                elif isinstance(statement, ir.SetFlag):
                    values[statement.name] = self.value(statement.value, regs, values, temps, memory).masked(1)
                elif isinstance(statement, ir.Store):
                    a = self.value(statement.address, regs, values, temps, memory).masked(24)
                    memory[a.key()] = self.value(statement.value, regs, values, temps, memory).masked(8)
                    self.addresses[a.key()] = a
                    self.stored_by[a.key()] = address
            self.regs = regs
            if position == len(window) - 1:
                control = lifter.control
                if control.address is not None:
                    target = self.value(control.address, regs, values, temps, memory).masked(24)
                elif control.target is not None:
                    target = Lin(control.target)
        self.regs = regs
        self.flags_after = (values["m"], values["x"])
        return target

    def read_constant(self, address, memory):
        """The byte at a constant address: what the window wrote there, the ROM's, or a RAM symbol."""
        known = memory.get(Lin(address).key())
        if known is not None:
            return known
        if self.rom_address(address):
            return Lin(self.cartridge.read8(address))
        return sym("ram", address)

    def block_move(self, mem, address, regs, memory):
        """MVN or MVP with A, X and Y known: the whole block at once (the lift does one byte and loops). False
        when it is not one or they are not known."""
        opcode = self.cartridge.read8(address)
        if opcode not in (0x54, 0x44) or not all(regs[r].is_const for r in (lift.A, lift.X, lift.Y)):
            return False
        destination, source = self.cartridge.read8(address + 1) << 16, self.cartridge.read8(address + 2) << 16
        size = regs[lift.A].const + 1
        step = 1 if opcode == 0x54 else -1
        x, y = regs[lift.X].const, regs[lift.Y].const
        if size > 0x1000:
            return False
        for i in range(size):
            value = self.read_constant(source | ((x + step * i) & 0xFFFF), memory)
            key_address = Lin(destination | ((y + step * i) & 0xFFFF))
            memory[key_address.key()] = value
            self.addresses[key_address.key()] = key_address
        regs[lift.A] = Lin(0xFFFF)
        regs[lift.X] = Lin((x + step * size) & 0xFFFF)
        regs[lift.Y] = Lin((y + step * size) & 0xFFFF)
        regs[lift.DB] = Lin(destination >> 16)
        return True

    def value(self, node, regs, values, temps, memory):
        if isinstance(node, ir.Const):
            return Lin(node.value)
        if isinstance(node, ir.Reg):
            return regs[node.index] if regs[node.index] is not None else self.new()
        if isinstance(node, ir.Flag):
            return values[node.name]
        if isinstance(node, ir.Temp):
            return temps[node.name]
        if isinstance(node, ir.Load):
            a = self.value(node.address, regs, values, temps, memory).masked(24)
            known = memory.get(a.key())
            if known is not None:
                return known
            if a.terms and all(s[0] == "DB" for s in a.terms) and regs[lift.PB].is_const:
                a = substitute_symbols(a, {("DB",): regs[lift.PB]}).masked(24)    # the data bank taken as PB
                known = memory.get(a.key())
                if known is not None:
                    return known
            if a.is_const:
                if self.rom_address(a.const):
                    return Lin(self.cartridge.read8(a.const))
                offset = wram(a)
                if offset is not None and offset < 0x2000:
                    # (a byte of the low 8 KB the window stored through an unknown data bank, which every bank
                    # that has them reads the same: International Superstar Soccer Deluxe's 8CA863, STA $142C,
                    # then JML ($142C))
                    for key, stored in self.addresses.items():
                        if set(stored.terms) == {("DB",)} and stored.const & 0xFFFF == offset:
                            return memory[key]
                return sym("ram", a.const)
            return Lin(0, {("tb", a.key()): 1})
        name, args, bits = node.name, node.args, node.bits
        if name == "select":
            condition = self.value(args[0], regs, values, temps, memory)
            if condition.is_const:
                return self.value(args[1] if condition.const else args[2], regs, values, temps, memory)
            return self.new()
        vals = [self.value(a, regs, values, temps, memory) for a in args]
        if all(v.is_const for v in vals):
            return Lin(self.constant(name, [v.const for v in vals], node))
        if name == "add":
            return (vals[0] + vals[1]).masked(bits)
        if name == "sub":
            return (vals[0] + vals[1].scale(-1)).masked(bits)
        if name == "or":
            if vals[0].is_const and vals[0].const == 0:
                return vals[1]
            if vals[1].is_const and vals[1].const == 0:
                return vals[0]
            return (vals[0] + vals[1]).masked(bits)        # combining bytes into a word: disjoint bits
        if name == "zext":
            # a value with unknowns and a constant in the top half of its width: the constant a negative one, an
            # index register made from an entry counted from 1 (DEC, ASL: X = 2 * A - 2), which the unknowns keep
            # inside the width; read as $FFFE + 2 * A, the table's base would be past the end of its bank
            width = args[0].bits
            if vals[0].terms and width < bits and vals[0].const >= 1 << (width - 1):
                return Lin(vals[0].const - (1 << width), vals[0].terms)
            return vals[0]
        if name == "trunc":
            return vals[0].masked(bits)
        if name == "shl" and vals[1].is_const:
            return vals[0].scale(1 << vals[1].const).masked(bits)
        if name == "shr" and vals[1].is_const:
            shift = 1 << vals[1].const
            return Lin(vals[0].const // shift, {s: c // shift for s, c in vals[0].terms.items()}).masked(bits)
        if name == "and":
            value, mask = (vals[0], vals[1]) if vals[1].is_const else (vals[1], vals[0])
            if mask.is_const and mask.const and (mask.const + 1) & mask.const == 0:
                return value.masked(mask.const.bit_length())
            if mask.is_const and mask.const:
                below = (1 << ((mask.const & -mask.const).bit_length() - 1)) - 1
                # terms all inside the mask's bits stay; terms that cannot carry out of the bits below it go
                # (8-bit code keeps A's high byte: LDA #hi; XBA; LDA #lo makes a word)
                inside = {sy: co for sy, co in value.terms.items() if co & below == 0}
                most = largest(Lin(0, {sy: co for sy, co in value.terms.items() if sy not in inside}))
                if most is not None and (value.const & below) + most <= below \
                        and (mask.const | below) + 1 & (mask.const | below) == 0:
                    return Lin(value.const & mask.const, inside).masked(bits)
                low = (mask.const & -mask.const).bit_length() - 1      # bits 'low' and up: a value times 2^low
                if ((mask.const >> low) + 1) & (mask.const >> low) == 0:
                    return self.new().scale(1 << low).masked(bits)
            return self.new()
        if name.startswith("helper:") and name[7:10] in ("adc", "sbc") and not name.endswith(("_c", "_v")):
            a, v, carry = vals[0], vals[1], vals[2]
            if not carry.is_const:
                return self.new()
            if name[7:10] == "adc":
                return (a + v + carry).masked(bits)
            return (a + v.scale(-1) + Lin(carry.const - 1)).masked(bits)
        return self.new()

    @staticmethod
    def constant(name, args, node):
        bits = node.bits
        full = (1 << bits) - 1
        if name in ("add", "sub", "and", "or", "xor", "shl", "shr"):
            a, b = args
            return {"add": a + b, "sub": a - b, "and": a & b, "or": a | b, "xor": a ^ b,
                    "shl": a << (b & 31), "shr": a >> (b & 31)}[name] & full
        if name == "not":
            return ~args[0] & full
        if name in ("eq", "ne", "ult", "ule"):
            a, b = args
            return int({"eq": a == b, "ne": a != b, "ult": a < b, "ule": a <= b}[name])
        if name in ("zext", "trunc"):
            return args[0] & full
        if name.startswith("helper:"):
            return interpreter.helper(name[7:], args) & full
        raise ValueError(name)


def wram(address):
    """The work RAM offset an address Lin names (0-$1FFFF), or None. An unknown data bank is taken to be $7E above
    $1FFF (the low 8 KB read the same in every bank that has them); the index registers are left out."""
    low = address.const & 0xFFFF
    if any(s[0] == "DB" for s in address.terms):
        return low
    bank = (address.const >> 16) & 0xFF
    if bank == 0x7E:
        return low
    if bank == 0x7F:
        return 0x10000 | low
    if (bank & 0x7F) < 0x40 and low < 0x2000:
        return low
    return None


def substitute_symbols(value, replacements):
    """'value' with symbols replaced by Lins."""
    result = Lin(value.const)
    for s, c in value.terms.items():
        result = result + (replacements[s] if s in replacements else Lin(0, {s: 1})).scale(c)
    return result


def classify(target, at_entry):
    """The Dispatch a target Lin describes, or None."""
    if target is None:
        return None
    if target.is_const:
        return Dispatch(targets=[target.const])
    table_bytes = {}
    for s in target.terms:
        if s[0] == "tb":
            const, terms = s[1]
            table_bytes[s] = Lin(const, dict(terms))
        elif s[0] == "ret" and at_entry:
            continue
        else:
            return None
    if not table_bytes:
        # no table: the return address alone (a plain return), or a computed jump base + k*i into code laid out
        # in steps (an unrolled loop entered part way): the base, from which the rest is reached in a line
        rest = [(s, c) for s, c in target.terms.items() if s[0] != "ret"]
        if rest and not any(s[0] == "ret" for s in target.terms) and all(0 < c <= 64 for _, c in rest):
            return Dispatch(targets=[target.const])
        return None
    index, inline = None, False
    for address in table_bytes.values():
        terms = {}
        for s, c in address.terms.items():
            if s[0] == "ret":
                if not at_entry:
                    return None
                inline = True
            elif s[0] == "DB":
                continue
            elif s[0] == "tb" and c < 2:
                return None             # a pointer read through a pointer
            else:
                # (a value read from memory times 2 or more: an index into a table of words, from a variable such
                # as an object's state (LDA $0000,X; ASL; TAX; LDA table,X): every entry, whatever its writers
                # store (Turtles in Time's 04D3D4, entry 7 set by code the writers missed))
                terms[s] = c
        terms = tuple(sorted(terms.items(), key=repr)) or None
        if index is None:
            index = terms
        elif terms != index:
            return None                 # tables indexed differently
    stride = 0
    if index is not None:
        # the index: one unknown, or a word of unknown bytes (low + 256 * high), times the stride
        stride = min(c for _, c in index)
        if not 0 < stride <= 8 or any(c % stride or (c // stride) & ((c // stride) - 1) for _, c in index):
            return None
        # an entry's bytes side by side (base, base+1...) with the index stepping by less than the entry: the game
        # keeps the index a multiple of the entry's size (an index register used as it is)
        offsets = sorted(a.const for a in table_bytes.values())
        if offsets == list(range(offsets[0], offsets[0] + len(offsets))) and stride < len(offsets):
            stride = len(offsets)
    return Dispatch(table=target, bytes_=table_bytes, index=index, stride=stride or 0, inline=inline)


__all__ = ["Lin", "Dispatch", "Evaluator", "classify", "MAX_WINDOW", "dis"]
