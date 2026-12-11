"""
Name:        bytesplit.py
Description: a register the code mostly writes a byte of at a time, kept in C as two variables: its low byte
             and its high byte
Version:     0.1.0
Created:     07-12-2026
Modified:    10-12-2026

The 65816's A is 16 bits, but most code runs with an 8-bit accumulator: "LDA $13" then writes the low byte
alone and keeps the high one, which a later 16-bit instruction may read (XBA, a 16-bit store, TAX). Kept whole,
every such load becomes "a = (a & ~0xFFu) | ram[0x13]" and every use "(uint8_t)a". Split into its bytes (the
65816's own names: A the low byte, B the high one), the load is "a = ram[0x13]" and the use "a"; the two meet
again, "(b << 8) | a", only where something reads all of it: a 16-bit instruction, or a call, a return or an
effect that takes the register whole (the register itself is then written just before it, from its bytes, and
split again after anything that writes it). Where A was last written whole in the block, from a temporary or a
constant, and neither byte since, a read of all of it reads that value itself, not its bytes joined again: 16-bit
code reads as "t = ...; ram16[0x14] = t", not "a = t; b = t >> 8; ram16[0x14] = a | b << 8". The passes that run
after this (cleanup, tidy, knownbits) drop what nothing reads.

split(function, register, low, high, reads, writes): 'low' and 'high' are the indexes of the two new
variables (8 bits each); 'reads' tells whether a statement or block end reads the register beyond what its
expressions say (a call's, an effect's), 'writes' which of its bytes (0 the low one, 1 the high one) a
statement may write that way: the byte it leaves as it was keeps its variable.
"""
from v60 import ir


def low_writes(function, register):
    """How many statements write the register's low byte alone, keeping the rest."""
    count = 0
    for block in function.blocks.values():
        for statement in block.statements:
            if isinstance(statement, ir.SetReg) and statement.index == register and kept_high(statement) is not None:
                count += 1
    return count


def kept_high(statement):
    """For "R = (R & 0xFF00) | rest": rest; None otherwise."""
    value = statement.value
    if not (isinstance(value, ir.Op) and value.name == "or"):
        return None
    for kept, rest in (value.args, value.args[::-1]):
        if isinstance(kept, ir.Op) and kept.name == "and" and kept.args[0] == ir.Reg(statement.index, value.bits) \
                and kept.args[1] == ir.Const(0xFF00, value.bits):
            return rest
    return None


def kept_low(statement):
    """For "R = (R & 0xFF) | rest": rest (its high byte); None otherwise."""
    value = statement.value
    if not (isinstance(value, ir.Op) and value.name == "or"):
        return None
    for kept, rest in (value.args, value.args[::-1]):
        if isinstance(kept, ir.Op) and kept.name == "and" and kept.args[0] == ir.Reg(statement.index, value.bits) \
                and kept.args[1] == ir.Const(0xFF, value.bits):
            return rest
    return None


def split(function, register, low, high, reads, writes, bits=16):
    """Splits 'register' in 'function' (see the module's notes); False, and nothing changed, where a way back
    into the function's first block would take its bytes from the register again."""
    entry = next(iter(function.blocks))
    if any(entry in block.successors() for block in function.blocks.values()):
        return False
    # (a new node for each read: the passes after this one tell reads apart by their nodes)
    whole = ir.Reg(register, bits)

    # (what A holds whole while its bytes both still come from it: a temporary or a constant, the value of the last
    # write of all of A in the block; None after anything writes a byte alone)
    current = [None]

    def joined():
        if current[0] is not None:
            return current[0]
        return ir.op("or", (ir.zext(ir.Reg(low, 8), bits),
                            ir.op("shl", (ir.zext(ir.Reg(high, 8), bits), ir.Const(8, 8)), bits)), bits)

    def read(node):
        if isinstance(node, ir.Op) and node.name == "trunc" and node.bits == 8:
            inner = node.args[0]
            if inner == whole:
                return ir.Reg(low, 8)
            if isinstance(inner, ir.Op) and inner.name == "shr" and inner.args[0] == whole \
                    and inner.args[1] == ir.Const(8, 8):
                return ir.Reg(high, 8)
        if node == whole:
            return joined()
        if isinstance(node, ir.Load):
            address = read(node.address)
            return node if address is node.address else ir.Load(address, node.bits)
        if isinstance(node, ir.Op):
            args = tuple(read(arg) for arg in node.args)
            return node if all(a is b for a, b in zip(args, node.args)) else ir.Op(node.name, args, node.bits)
        return node

    def apart(parts=(0, 1)):
        found = []
        if 0 in parts:
            found.append(ir.SetReg(low, ir.trunc(ir.Reg(register, bits), 8)))
        if 1 in parts:
            found.append(ir.SetReg(high, ir.trunc(ir.op("shr", (ir.Reg(register, bits), ir.Const(8, 8)), bits), 8)))
        return found

    temps = 0
    for label, block in function.blocks.items():
        out = apart() if label == entry else []
        current[0] = None
        for statement in block.statements:
            if isinstance(statement, ir.SetReg) and statement.index == register:
                rest = kept_high(statement)
                if rest is not None:
                    out.append(ir.SetReg(low, ir.trunc(read(rest), 8)))
                    current[0] = None
                    continue
                rest = kept_low(statement)
                if rest is not None:
                    out.append(ir.SetReg(high, ir.trunc(ir.op("shr", (read(rest), ir.Const(8, 8)), bits), 8)))
                    current[0] = None
                    continue
                value = read(statement.value)
                if isinstance(value, (ir.Const, ir.Reg)):
                    out.append(ir.SetReg(low, ir.trunc(value, 8)))
                    again = ir.Reg(value.index, value.bits) if isinstance(value, ir.Reg) else value
                    out.append(ir.SetReg(high, ir.trunc(ir.op("shr", (again, ir.Const(8, 8)), bits), 8)))
                    # (a register's value may change before A is read: only a constant stands for A)
                    current[0] = value if isinstance(value, ir.Const) else None
                else:
                    temps += 1
                    temp = ir.Temp(f"split{function.entry:X}_{temps}", bits)
                    out.append(ir.SetTemp(temp, value))
                    out.append(ir.SetReg(low, ir.trunc(temp, 8)))
                    out.append(ir.SetReg(high, ir.trunc(ir.op("shr", (temp, ir.Const(8, 8)), bits), 8)))
                    current[0] = temp
                continue
            if isinstance(statement, ir.SetReg) and statement.index in (low, high):
                current[0] = None
            rewrite_reads(statement, read)
            if reads(statement):
                out.append(ir.SetReg(register, joined()))
            out.append(statement)
            parts = writes(statement)
            out.extend(apart(parts))
            if parts:
                current[0] = None
        rewrite_reads(block.end, read)
        if reads(block.end):
            out.append(ir.SetReg(register, joined()))
        block.statements = out
    return True


def rewrite_reads(statement, read):
    """'read' applied top-down to every expression the statement reads, in place."""
    if isinstance(statement, (ir.SetTemp, ir.SetReg, ir.SetFlag, ir.SetStack)):
        statement.value = read(statement.value)
    elif isinstance(statement, ir.Store):
        statement.address = read(statement.address)
        statement.value = read(statement.value)
    elif isinstance(statement, ir.Effect):
        statement.args = tuple(read(arg) for arg in statement.args)
    elif isinstance(statement, ir.Call):
        if statement.address is not None:
            statement.address = read(statement.address)
    elif isinstance(statement, ir.Branch):
        statement.condition = read(statement.condition)
    elif isinstance(statement, (ir.Switch, ir.ComputedJump)):
        statement.address = read(statement.address)
    elif isinstance(statement, ir.InterruptReturn):
        statement.frame = read(statement.frame)
