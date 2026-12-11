"""
Name:        preserved.py
Description: finds registers a function saves on the stack and puts back before every return, and
             removes the saving and the putting back
Version:     0.1.0
Created:     11-10-2026
Modified:    10-12-2026
Author:      Sebastian Toyos

A register is preserved when, on every path to every return, it holds again the value it had when the
function started. A register that becomes a variable of each C function (a parameter, a result or a
local) cannot have its caller's value changed by the callee, so the push that saved it and the pop that
put it back are dropped; the register stays free for the function's own use in between, and the
function no longer counts as writing it (function.preserved, read by dataflow.py). A context register
is a global variable in C, seen by every function the callee calls in between: its save and restore
only go when nothing writes it in between, and otherwise stay as a saved copy in the C. Works on the
stack slots stack.py makes, before data flow.
"""
from v60 import ir

from . import cpu

# registers whose whole value fits in fewer bits where a function starts, whoever calls it: {function entry:
# {register: bits}} (the 65816's index registers, with 8-bit indexes their high bytes are 0:
# snes/decompile_65816.py sets it). There a save and a restore of those low bits keep the whole register:
# PHX and PLX of an 8-bit X
NARROW = {}


def plain(value, register, bits):
    """The register or stack slot 'value' is, seen through the casts between its low 'bits' and the register's
    width (zext(trunc(x, 8), 16), trunc(..., 8)); 'value' itself otherwise."""
    while isinstance(value, ir.Op) and value.name in ("zext", "trunc") and value.bits >= bits \
            and value.args[0].bits >= bits:
        value = value.args[0]
    return value


def analyse(function, call_writes, registers=None, context=()):
    """Registers the function preserves; their saves and restores are removed from 'function' and added
    to function.preserved. 'call_writes(call)' gives the variables a call may write, from the callees'
    summaries; 'context' lists the registers that are global variables in C."""
    if not hasattr(function, "preserved"):
        function.preserved = set()
    found = []
    for register in registers if registers is not None else cpu.current.registers:
        if register in function.preserved or not mentions_register(function, register):
            continue
        traced = trace(function, register, call_writes, register in context)
        if traced is None:
            continue
        found.append(register)
        if any(read_after(function, label, register, traced[1]) for label in function.blocks):
            # the function uses what it puts back: the copy stays in its C, its callers' value is safe
            continue
        removed = set().union(*traced)
        for block in function.blocks.values():
            block.statements = [statement for statement in block.statements if id(statement) not in removed]
    function.preserved |= set(found)
    return found


def mentions_register(function, register):
    for block in function.blocks.values():
        for statement in block.statements:
            if isinstance(statement, ir.SetReg) and statement.index == register:
                return True
    return False


def writes_register(statement, register, call_writes):
    """True if a statement other than a restore may change the register."""
    if isinstance(statement, ir.SetReg):
        return statement.index == register
    if isinstance(statement, ir.Effect) and statement.name in ("divx", "divux"):
        target = statement.args[1]
        return isinstance(target, ir.Const) and register in (target.value, target.value + 1)
    if isinstance(statement, ir.Effect) and statement.name in ("move_string", "move_bits_down", "move_bits_up", "search_bytes"):
        return register in (27, 28)
    if isinstance(statement, ir.Effect) and statement.name == "search_bits_up":
        return register in (statement.args[4].value, 28)
    if isinstance(statement, ir.Effect) and statement.name == "refresh_read":
        return register == statement.args[1].value
    if isinstance(statement, ir.Call):
        return ("r", register) in call_writes(statement)
    return False


def register_byte(value, register, bits):
    """Which byte of the register 'value' is (0 for trunc(R), 1 for trunc(shr(R, 8)), ...), or None: the pieces a
    push of a wide register in bytes stores (the 65816's PHD, PHX and PHY of 16 bits)."""
    if not (isinstance(value, ir.Op) and value.name == "trunc" and value.bits == 8):
        return None
    inner = value.args[0]
    if isinstance(inner, ir.Reg) and inner.index == register and inner.bits == bits:
        return 0
    if isinstance(inner, ir.Op) and inner.name == "shr" and isinstance(inner.args[1], ir.Const) \
            and inner.args[1].value % 8 == 0 and isinstance(inner.args[0], ir.Reg) \
            and inner.args[0].index == register and inner.args[0].bits == bits:
        return inner.args[1].value // 8
    return None


def joined_slot(value, temps, size):
    """The stack slot whose bytes 'value' joins back into a register, low byte first (zext(byte 0) | zext(byte 1)
    << 8 ..., each byte read from a slot straight or through a temporary): (offset of the lowest byte, the
    temporaries it read the bytes through), or None."""
    pieces = []
    work = [value]
    while work:
        node = work.pop()
        if isinstance(node, ir.Op) and node.name == "or":
            work += list(node.args)
            continue
        shift = 0
        if isinstance(node, ir.Op) and node.name == "shl" and isinstance(node.args[1], ir.Const):
            shift, node = node.args[1].value, node.args[0]
        if not (isinstance(node, ir.Op) and node.name == "zext"):
            return None
        node = node.args[0]
        feeder = None
        if isinstance(node, ir.Temp) and node.name in temps:
            feeder = temps[node.name]
            node = feeder.value
        if not (isinstance(node, ir.Stack) and node.bits == 8 and shift % 8 == 0):
            return None
        pieces.append((shift // 8, node.offset, feeder))
    if sorted(index for index, _, _ in pieces) != list(range(size)):
        return None
    low = {index: offset for index, offset, _ in pieces}
    if any(low[index] != low[0] + index for index in low):
        return None
    return low[0], [feeder for _, _, feeder in pieces if feeder is not None]


def run(block, state, register, call_writes, narrow=None):
    """(intact, slots holding the entry value, what the block does to the register) at the end of
    'block', from 'state' at its start; 'narrow', the bits that hold all of the register's entry value
    (NARROW), where fewer than its own."""
    intact, slots = state
    slots = set(slots)
    size = cpu.current.register_bits.get(register, 32) // 8    # bytes of the slot that keeps the register
    if narrow is not None:
        size = narrow // 8
    found = {"saves": set(), "restores": set(), "feeders": set(), "saving_slots": set(), "written": False}
    temps = {}
    # (a wide register pushed a byte at a time: the slots holding its bytes so far, {offset: which byte})
    pieces = {}
    for statement in block.statements:
        if isinstance(statement, ir.SetTemp):
            temps[statement.temp.name] = statement
        if isinstance(statement, ir.SetStack):
            value, feeder = statement.value, None
            if isinstance(value, ir.Temp) and value.name in temps:
                # "push R0" reads the register into a temporary first (OutRunners' interrupt handlers)
                feeder = temps[value.name]
                value = feeder.value
            if narrow is not None:
                value = plain(value, register, narrow)
            if isinstance(value, ir.Reg) and value.index == register and intact \
                    and statement.bits == (value.bits if narrow is None else narrow):
                slots.add(statement.offset)
                found["saves"].add(id(statement))
                found["saving_slots"].add(statement.offset)
                if feeder is not None:
                    found["feeders"].add(id(feeder))
                continue
            byte = register_byte(value, register, size * 8) if narrow is None and size > 1 \
                and statement.bits == 8 else None
            if byte is not None and intact:
                pieces[statement.offset] = byte
                found["saves"].add(id(statement))
                found["saving_slots"].add(statement.offset)
                if feeder is not None:
                    found["feeders"].add(id(feeder))
                low = statement.offset - byte
                if all(pieces.get(low + index) == index for index in range(size)):
                    slots.add(low)
                continue
            end = statement.offset + statement.bits // 8
            slots -= {offset for offset in slots if offset < end and statement.offset < offset + size}
            pieces = {offset: index for offset, index in pieces.items()
                      if not (statement.offset <= offset < end)}
        if isinstance(statement, ir.SetReg) and statement.index == register:
            value, feeder = statement.value, None
            if narrow is not None:
                value = plain(value, register, narrow)
            if isinstance(value, ir.Temp) and value.name in temps:
                feeder = temps[value.name]
                value = feeder.value
            if isinstance(value, ir.Stack) and value.offset in slots and value.bits == size * 8:
                intact = True
                found["restores"].add(id(statement))
                if feeder is not None:
                    found["feeders"].add(id(feeder))
                continue
            joined = joined_slot(value, temps, size) if narrow is None and size > 1 else None
            if joined is not None and joined[0] in slots:
                intact = True
                found["restores"].add(id(statement))
                found["feeders"] |= {id(piece) for piece in joined[1]} | ({id(feeder)} if feeder else set())
                continue
        if writes_register(statement, register, call_writes):
            intact = False
            found["written"] = True
    return intact, frozenset(slots), found


def reads_register(statement, register):
    return any(isinstance(node, ir.Reg) and node.index == register
               for expression in ir.statement_expressions(statement) for node in ir.walk(expression))


def read_after(function, label, register, restores):
    """True if, after a restore in block 'label', a statement reads the register before the function
    returns or writes it again."""
    statements = function.blocks[label].statements
    positions = [index for index, statement in enumerate(statements) if id(statement) in restores]
    if not positions:
        return False
    seen = set()
    work = [(label, positions[0] + 1)]
    while work:
        current, start = work.pop()
        if (current, start) in seen:
            continue
        seen.add((current, start))
        block = function.blocks[current]
        for statement in block.statements[start:]:
            if id(statement) in restores:
                continue
            if reads_register(statement, register) or isinstance(statement, ir.Call):
                return True
            if isinstance(statement, ir.SetReg) and statement.index == register:
                break
        else:
            if isinstance(block.end, ir.TailCall) or reads_register(block.end, register):
                return True
            if not isinstance(block.end, (ir.Return, ir.InterruptReturn)):
                work += [(successor, 0) for successor in block.successors()]
    return False


def trace(function, register, call_writes, is_context=False):
    """(saves, restores, the temporaries the restores read the slots through) as sets of statement ids
    if 'register' is preserved, else None.

    Forward over the blocks with a state per path: does the register hold its entry value, and which
    slots hold it. The save is a SetStack of the whole register while it is untouched, or of each of its
    bytes into adjacent slots (the 65816 pushes D, and X and Y of 16 bits, a byte at a time); a restore is a
    SetReg from such a slot, straight or through the temporary a pop reads it into, or from the bytes of the
    slot joined again (zext(low) | zext(high) << 8). Every return has to
    see the entry value. A slot that saved it must not be read for anything else.
    """
    blocks = function.blocks
    narrow = NARROW.get(function.entry, {}).get(register)
    # forward to a fixed point: the register is intact where it is on every path, a slot holds it where
    # it does on every path
    start = {function.entry: (True, frozenset())}
    pending = [function.entry]
    while pending:
        label = pending.pop()
        intact, slots, _ = run(blocks[label], start[label], register, call_writes, narrow)
        for successor in blocks[label].successors():
            new = (intact, slots)
            if successor in start:
                old_intact, old_slots = start[successor]
                new = (old_intact and intact, old_slots & slots)
                if new == start[successor]:
                    continue
            start[successor] = new
            pending.append(successor)

    saves, restores, feeders = set(), set(), set()
    saving_slots = set()
    written_between = False
    for label, state in start.items():
        block = blocks[label]
        intact, _, found = run(block, state, register, call_writes, narrow)
        saves |= found["saves"]
        restores |= found["restores"]
        feeders |= found["feeders"]
        saving_slots |= found["saving_slots"]
        written_between = written_between or found["written"]
        end = block.end
        if isinstance(end, (ir.Return, ir.InterruptReturn)) and not intact:
            return None
        if isinstance(end, ir.ComputedJump):
            return None
        if isinstance(end, ir.TailCall) and (not intact or ("r", register) in call_writes(ir.Call(target=end.target))):
            return None
    if not saves or (is_context and written_between):
        return None
    # the saving slots and the temporaries of the restores serve nothing else
    feeder_names = set()
    for block in blocks.values():
        for statement in block.statements:
            if id(statement) in feeders:
                feeder_names.add(statement.temp.name)
    for block in blocks.values():
        for statement in block.statements + [block.end]:
            if id(statement) in restores or id(statement) in feeders or id(statement) in saves:
                continue
            for expression in ir.statement_expressions(statement):
                for node in ir.walk(expression):
                    if isinstance(node, ir.Stack) and node.offset in saving_slots:
                        return None
                    if isinstance(node, ir.Temp) and node.name in feeder_names:
                        return None
    return saves, restores, feeders


def drop_identity_masks(function, call_writes):
    """Drops the masks of a register to bits it is known to hold alone (NARROW) while it still holds its entry
    value: the 65816's SEP #$10 truncates X and Y to their low bytes, which, in a function entered with 8-bit index
    registers and before X or Y is written again (calls included), are all of them, their high bytes being 0. Such a
    mask writes nothing, yet counted as a write, it made the register something the function hands back. How many
    it dropped."""
    narrow = NARROW.get(function.entry, {})
    dropped = 0
    for register, bits in narrow.items():
        low = (1 << bits) - 1

        def identity(statement):
            value = statement.value
            return isinstance(value, ir.Op) and value.name == "and" and isinstance(value.args[0], ir.Reg) \
                and value.args[0].index == register and isinstance(value.args[1], ir.Const) \
                and value.args[1].value & low == low

        def walk(block, intact, masks=None):
            for statement in block.statements:
                if isinstance(statement, ir.SetReg) and statement.index == register:
                    if intact and identity(statement):
                        if masks is not None:
                            masks.add(id(statement))
                        continue
                    intact = False
                elif writes_register(statement, register, call_writes):
                    intact = False
            return intact

        if not any(isinstance(statement, ir.SetReg) and statement.index == register and identity(statement)
                   for block in function.blocks.values() for statement in block.statements):
            continue
        # forward to a fixed point: the register holds its entry value where it does on every path
        start = {function.entry: True}
        pending = [function.entry]
        while pending:
            label = pending.pop()
            intact = walk(function.blocks[label], start[label])
            for successor in function.blocks[label].successors():
                new = intact and start.get(successor, True)
                if successor not in start or start[successor] != new:
                    start[successor] = new
                    pending.append(successor)
        masks = set()
        for label, intact in start.items():
            walk(function.blocks[label], intact, masks)
        for block in function.blocks.values():
            block.statements = [statement for statement in block.statements if id(statement) not in masks]
        dropped += len(masks)
    return dropped
