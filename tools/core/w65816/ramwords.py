"""
Name:        ramwords.py
Description: work RAM's 16-bit values as 16-bit accesses: the variables then have the width the code gives them

The lifter reads and writes memory a byte at a time (w65816/lift.py), as the 65816 does: a 16-bit LDA of $1A5C is
a load of $1A5C and one of $1A5D, made one value, (lo | hi << 8). The memory pass (decompiler/memory.py) names
work RAM's variables by the widths the code uses, so each byte became a variable of its own,
"unk_7E1A5C | ((uint32_t)unk_7E1A5D << 8)". Before it, pair() writes such a value as one 16-bit load, and two
stores of a value's bytes at adjacent addresses as one 16-bit store, where both bytes are in work RAM: the
variable is then unk_7E1A5C, 16 bits.

It is the same in the C. Work RAM is the console's bytes (RAM16 is the two bytes, the low one first, as the
65816 has them), and reading or writing it does nothing else: the C charges an access of work RAM no time of its
own (the block's cycles hold it), it does not change the open bus, and nothing runs between the two bytes of one
expression or of two adjacent stores. Only what is surely work RAM is paired: a constant address, or a constant
plus an index whose largest value keeps both bytes there; the second byte at the first's address plus one, which
is where the 65816 reads it for any address outside the direct page (the direct page's wrap is at 16 bits, and
work RAM's low 8 KB has $2000 after it, not RAM: those addresses are never both in work RAM).
"""
from v60 import ir
from decompiler import memory
from w65816 import timing

WORK_RAM = (0x7E0000, 0x800000)


def split(address):
    """(constant part, the rest or None) of an address expression."""
    if isinstance(address, ir.Const):
        return address.value, None
    if isinstance(address, ir.Op) and address.name == "add" and len(address.args) == 2:
        a, b = address.args
        if isinstance(a, ir.Const):
            return a.value, b
        if isinstance(b, ir.Const):
            return b.value, a
    return None, None


def in_work_ram(base, rest, size):
    """Whether bytes base .. base + size - 1 (plus 'rest' at its largest) are all work RAM."""
    if base is None:
        return False
    if rest is None:
        top = 0
    else:
        top = memory.offset_bound(rest)
        if top is None:
            return False
    return WORK_RAM[0] <= base and base + top + size <= WORK_RAM[1]


def next_byte(low, high, bases=frozenset()):
    """Whether address 'high' is address 'low' plus one, both in work RAM: the low byte's address, or None. A
    constant address within two bytes of a table's start ('bases') is not paired."""
    lbase, lrest = split(low)
    hbase, hrest = split(high)
    if lbase is None or hbase != lbase + 1 or lrest != hrest:
        return None
    if lrest is None and any(lbase - 2 <= base <= lbase + 2 for base in bases):
        return None
    return low if in_work_ram(lbase, lrest, 2) else None


def byte_load(node):
    """The address of zext(Load8 ...) (or a bare Load8), or None."""
    if isinstance(node, ir.Op) and node.name == "zext" and len(node.args) == 1:
        node = node.args[0]
    if isinstance(node, ir.Load) and node.bits == 8:
        return node.address
    return None


def shifted_load(node, shift):
    """The address of shl(zext(Load8 ...), shift), or None."""
    if isinstance(node, ir.Op) and node.name == "shl" and len(node.args) == 2 \
            and isinstance(node.args[1], ir.Const) and node.args[1].value == shift:
        return byte_load(node.args[0])
    return None


def word_of(node, bases=frozenset()):
    """or(zext(Load8 a), shl(zext(Load8 a + 1), 8)) as the 16-bit load it is (widened to the node's bits), or
    None."""
    if not (isinstance(node, ir.Op) and node.name == "or" and len(node.args) == 2 and node.bits >= 16):
        return None
    for low, high in (node.args, node.args[::-1]):
        a, b = byte_load(low), shifted_load(high, 8)
        if a is not None and b is not None and next_byte(a, b, bases) is not None:
            load = ir.Load(a, 16)
            return load if node.bits == 16 else ir.zext(load, node.bits)
    return None


def pure(node):
    """Whether evaluating 'node' twice is the same as once: no loads (one may be the board's), no helpers."""
    for inner in ir.walk(node):
        if isinstance(inner, ir.Load) or isinstance(inner, ir.Op) and inner.name.startswith("helper:"):
            return False
    return True


def high_of(value):
    """V where 'value' is V's high byte (trunc(shr(V, 8), 8), fits(...) the same where the bits above are 0), else
    None."""
    if isinstance(value, ir.Op) and value.name in ("trunc", "fits") and len(value.args) == 1:
        value = value.args[0]
    if isinstance(value, ir.Op) and value.name == "shr" and len(value.args) == 2 \
            and isinstance(value.args[1], ir.Const) and value.args[1].value == 8:
        return value.args[0]
    return None


def low_of(value):
    """V where 'value' is V's low byte (trunc(V, 8)), else None."""
    if isinstance(value, ir.Op) and value.name in ("trunc", "fits") and len(value.args) == 1 \
            and value.args[0].bits >= 16:
        return value.args[0]
    return None


def word_value(low, high):
    """The 16-bit value whose low byte the store of 'low' writes and whose high byte the store of 'high' does, or
    None."""
    if isinstance(low, ir.Const) and isinstance(high, ir.Const):
        return ir.const((low.value & 0xFF) | (high.value & 0xFF) << 8, 16)
    whole, top = low_of(low), high_of(high)
    if whole is not None and top is not None and whole == top and pure(whole):
        return whole if whole.bits == 16 else ir.trunc(whole, 16)
    return None


def register_value(statements, position, value):
    """What the register 'value' (an ir.Reg) holds at 'position' when the block set it before from a temporary's
    byte, nothing between that may change it (a call, an effect beyond the time): that byte, else 'value'."""
    if not isinstance(value, ir.Reg):
        return value
    for earlier in reversed(statements[:position]):
        if isinstance(earlier, ir.SetReg) and earlier.index == value.index:
            found = earlier.value
            inner = high_of(found)
            inner = low_of(found) if inner is None else inner
            return found if isinstance(inner, ir.Temp) else value
        if isinstance(earlier, ir.Call) or isinstance(earlier, ir.Effect) and earlier.name not in timing.TIME_ONLY:
            return value
    return value


def indexed_bases(functions):
    """The constant parts of the addresses the functions read or write with an index: the tables' starts."""
    bases = set()
    for function in functions:
        for block in function.blocks.values():
            for statement in block.statements + ([block.end] if block.end is not None else []):
                nodes = [statement.address] if isinstance(statement, ir.Store) else []
                for expression in ir.statement_expressions(statement):
                    nodes += [node.address for node in ir.walk(expression) if isinstance(node, ir.Load)]
                for address in nodes:
                    base, rest = split(address)
                    if base is not None and rest is not None:
                        bases.add(base)
    return bases


def pair_all(functions):
    """pair() on every function, leaving alone the constant addresses next to a table's start (an index reaches
    there: the bytes are the table's elements as much as a variable, which the memory pass names one way).
    Returns how many."""
    functions = list(functions)
    bases = indexed_bases(functions)
    return sum(pair(function, bases) for function in functions)


def pair(function, bases=frozenset()):
    """The function's 16-bit work RAM values as 16-bit loads and stores (in place). Returns how many."""
    count = 0

    def change(node):
        nonlocal count
        word = word_of(node, bases)
        if word is not None:
            count += 1
        return word
    for block in function.blocks.values():
        for statement in block.statements + ([block.end] if block.end is not None else []):
            ir.map_statement(statement, change)
        statements = block.statements
        k = 0
        while k + 1 < len(statements):
            one, two = statements[k], statements[k + 1]
            if isinstance(one, ir.Store) and isinstance(two, ir.Store) and one.bits == 8 and two.bits == 8:
                for low, high in ((one, two), (two, one)):
                    if next_byte(low.address, high.address, bases) is None:
                        continue
                    value = word_value(register_value(statements, k, low.value),
                                       register_value(statements, k, high.value))
                    if value is None:
                        continue
                    statements[k:k + 2] = [ir.Store(low.address, value, 16)]
                    count += 1
                    break
            k += 1
    return count
