"""
Name:        interpreter.py
Description: runs the IR of lifted 65816 instructions on a model of the CPU and its memory, access by access: the
             half of the lift's check that is not LakeSnes's core

A Machine holds what the IR reads and writes: the registers as w65816/lift.py numbers them, the flags (with e),
and the 24-bit space: the bytes written so far, and elsewhere pattern(seed, address), which the oracle
(snes/reference/oracle_65816_step.c) computes the same way. Every data access is listed the way the oracle lists
the core's: ('R' or 'W', the address, the byte), the instruction's own fetches among the reads, ('I', 0, 0) for an
idle cycle and ('K', 0, 0) where the interrupt lines are sampled. 'nmi' and 'irq' are the lines the CPU sees;
int_wanted is what the last sample found (an implied instruction reads the next byte instead of idling when it is
set).

The helpers (helper:NAME) are LakeSnes's cpu_adc and cpu_sbc, binary and decimal.
"""
from v60 import ir

from . import lift


def mask(bits):
    return (1 << bits) - 1


def signed(value, bits):
    value &= mask(bits)
    return value - (1 << bits) if value >> (bits - 1) else value


def pattern(seed, address):
    """What memory holds where nothing wrote (splitmix64 of the seed and the address, its low byte)."""
    z = (seed * 0x9E3779B97F4A7C15 + address * 0xBF58476D1CE4E5B9 + 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & 0xFFFFFFFFFFFFFFFF
    z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & 0xFFFFFFFFFFFFFFFF
    return (z ^ (z >> 31)) & 0xFF


# ---- the helpers: LakeSnes's cpu_adc and cpu_sbc ----

def adc(a, value, carry, decimal, bits):
    if bits == 8:
        if decimal:
            result = (a & 0xF) + (value & 0xF) + carry
            if result > 0x9:
                result = ((result + 0x6) & 0xF) + 0x10
            result = (a & 0xF0) + (value & 0xF0) + result
        else:
            result = (a & 0xFF) + value + carry
        overflow = int((a & 0x80) == (value & 0x80) and (value & 0x80) != (result & 0x80))
        if decimal and result > 0x9F:
            result += 0x60
        return result & 0xFF, int(result > 0xFF), overflow
    if decimal:
        result = (a & 0xF) + (value & 0xF) + carry
        if result > 0x9:
            result = ((result + 0x6) & 0xF) + 0x10
        result = (a & 0xF0) + (value & 0xF0) + result
        if result > 0x9F:
            result = ((result + 0x60) & 0xFF) + 0x100
        result = (a & 0xF00) + (value & 0xF00) + result
        if result > 0x9FF:
            result = ((result + 0x600) & 0xFFF) + 0x1000
        result = (a & 0xF000) + (value & 0xF000) + result
    else:
        result = a + value + carry
    overflow = int((a & 0x8000) == (value & 0x8000) and (value & 0x8000) != (result & 0x8000))
    if decimal and result > 0x9FFF:
        result += 0x6000
    return result & 0xFFFF, int(result > 0xFFFF), overflow


def sbc(a, value, carry, decimal, bits):
    if bits == 8:
        value ^= 0xFF
        if decimal:
            result = (a & 0xF) + (value & 0xF) + carry
            if result < 0x10:
                result = (result - 0x6) & (0xF if result - 0x6 < 0 else 0x1F)
            result = (a & 0xF0) + (value & 0xF0) + result
        else:
            result = (a & 0xFF) + value + carry
        overflow = int((a & 0x80) == (value & 0x80) and (value & 0x80) != (result & 0x80))
        if decimal and result < 0x100:
            result -= 0x60
        return result & 0xFF, int(result > 0xFF), overflow
    value ^= 0xFFFF
    if decimal:
        result = (a & 0xF) + (value & 0xF) + carry
        if result < 0x10:
            result = (result - 0x6) & (0xF if result - 0x6 < 0 else 0x1F)
        result = (a & 0xF0) + (value & 0xF0) + result
        if result < 0x100:
            result = (result - 0x60) & (0xFF if result - 0x60 < 0 else 0x1FF)
        result = (a & 0xF00) + (value & 0xF00) + result
        if result < 0x1000:
            result = (result - 0x600) & (0xFFF if result - 0x600 < 0 else 0x1FFF)
        result = (a & 0xF000) + (value & 0xF000) + result
    else:
        result = a + value + carry
    overflow = int((a & 0x8000) == (value & 0x8000) and (value & 0x8000) != (result & 0x8000))
    if decimal and result < 0x10000:
        result -= 0x6000
    return result & 0xFFFF, int(result > 0xFFFF), overflow


def helper(name, args):
    base, _, part = name.partition("_")
    operation, bits = base[:3], int(base[3:])
    result = (adc if operation == "adc" else sbc)(*args, bits)
    return result[{"": 0, "c": 1, "v": 2}[part]]


class Machine:
    """The registers, the flags and the 24-bit space the IR works on, and the data accesses it makes."""

    def __init__(self, registers, flags, seed=0, written=None, nmi=False, irq=False, int_wanted=False):
        self.regs = list(registers)
        self.flags = dict(flags)
        self.seed = seed
        self.written = dict(written or {})
        self.accesses = []
        self.effects = []
        self.nmi, self.irq, self.int_wanted = nmi, irq, int_wanted

    def idle(self):
        self.accesses.append(("I", 0, 0))

    def check_int(self):
        self.accesses.append(("K", 0, 0))
        self.int_wanted = self.nmi or (self.irq and not self.flags["i"])

    def effect(self, name, args):
        if name == "fetch":
            self.load(args[0])
        elif name == "idle":
            self.idle()
        elif name == "idle_if":
            if args[0]:
                self.idle()
        elif name == "open_bus":
            pass        # (the fetches have left it on the bus)
        elif name == "check_int":
            self.check_int()
        elif name == "check_int_if":
            if args[0]:
                self.check_int()
        elif name == "implied":
            self.check_int()
            if self.int_wanted:
                self.load(args[0])
            else:
                self.idle()
        elif name in ("wai", "stp"):
            self.effects.append(name)
        else:
            raise ValueError(f"unknown effect {name}")

    def byte(self, address):
        address &= 0xFFFFFF
        value = self.written.get(address)
        return value if value is not None else pattern(self.seed, address)

    def load(self, address):
        address &= 0xFFFFFF
        value = self.byte(address)
        self.accesses.append(("R", address, value))
        return value

    def store(self, address, value):
        address &= 0xFFFFFF
        value &= 0xFF
        self.accesses.append(("W", address, value))
        self.written[address] = value

    def evaluate(self, node, temps):
        if isinstance(node, ir.Const):
            return node.value
        if isinstance(node, ir.Reg):
            return self.regs[node.index] & mask(node.bits)
        if isinstance(node, ir.Flag):
            return self.flags[node.name]
        if isinstance(node, ir.Temp):
            return temps[node.name]
        if isinstance(node, ir.Load):
            return self.load(self.evaluate(node.address, temps))
        if isinstance(node, ir.Op):
            return self.operator(node, temps)
        raise TypeError(f"not an expression: {node!r}")

    def operator(self, node, temps):
        name, bits = node.name, node.bits
        if name == "select":
            condition = self.evaluate(node.args[0], temps)
            return self.evaluate(node.args[1] if condition else node.args[2], temps)
        args = [self.evaluate(arg, temps) for arg in node.args]
        full = mask(bits)
        if name == "add":
            return (args[0] + args[1]) & full
        if name == "sub":
            return (args[0] - args[1]) & full
        if name == "and":
            return args[0] & args[1] & full
        if name == "or":
            return (args[0] | args[1]) & full
        if name == "xor":
            return (args[0] ^ args[1]) & full
        if name == "not":
            return ~args[0] & full
        if name in ("shl", "shr"):
            count = args[1] & 31
            return ((args[0] << count) if name == "shl" else (args[0] & full) >> count) & full
        if name in ("eq", "ne", "ult", "ule"):
            width = node.args[0].bits
            a, b = args[0] & mask(width), args[1] & mask(width)
            return int({"eq": a == b, "ne": a != b, "ult": a < b, "ule": a <= b}[name])
        if name in ("zext", "trunc"):
            return args[0] & full
        if name.startswith("helper:"):
            return helper(name[7:], args) & full
        raise ValueError(f"unknown operator {name}")

    def run(self, lifter):
        """Runs one lifted instruction; returns the 24-bit address of the next one (None after STP) and sets PB
        and PC to it."""
        temps = {}
        for statement in lifter.statements:
            if isinstance(statement, ir.SetTemp):
                temps[statement.temp.name] = self.evaluate(statement.value, temps) & mask(statement.temp.bits)
            elif isinstance(statement, ir.SetReg):
                self.regs[statement.index] = self.evaluate(statement.value, temps) & mask(
                    lift.REGISTER_BITS[statement.index])
            elif isinstance(statement, ir.SetFlag):
                self.flags[statement.name] = self.evaluate(statement.value, temps) & 1
            elif isinstance(statement, ir.Store):
                address = self.evaluate(statement.address, temps)
                self.store(address, self.evaluate(statement.value, temps))
            elif isinstance(statement, ir.Effect):
                self.effect(statement.name, [self.evaluate(arg, temps) for arg in statement.args])
            else:
                raise TypeError(f"not a statement: {statement!r}")
        control = lifter.control
        if control.kind == "halt":
            following = lifter.next_address
        elif control.kind == "next":
            following = lifter.next_address
        elif control.kind == "goto":
            following = control.target
        elif control.kind == "branch":
            following = control.target if self.evaluate(control.condition, temps) else lifter.next_address
        elif control.kind == "call" and control.target is not None:
            following = control.target
        else:
            following = self.evaluate(control.address, temps)
        following &= 0xFFFFFF
        self.regs[lift.PB] = following >> 16
        self.regs[lift.PC] = following & 0xFFFF
        return following
