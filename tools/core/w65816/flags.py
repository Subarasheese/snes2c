"""
Name:        flags.py
Description: PHP ... PLP where PLP gives a flag back unchanged: the restore goes

PHP pushes the flags packed in a byte and PLP sets each from it. After the stack pass (decompiler/stack.py) the byte
is a slot, and every flag PLP sets looks like a new value: (stack >> 6) & 1. Where no way from the PHP to the PLP
writes the flag (nor calls a function, which may), the flag PLP sets is the one it already has: the statement goes.
A flag the code changed in between keeps its restore. So a function that saves its caller's flags around its own
work hands back nothing it did not change, which keeps carry, overflow and decimal out of most functions' results.
"""
from v60 import ir

FLAG_NAMES = ("s", "ov", "d", "z", "cy")
ALL = frozenset(FLAG_NAMES) | {"i"}
I_FLAG = ir.op("helper:i_flag", (), 1)


def packed(value, temps):
    """{bit: what PHP put there} of a packed status byte, or None when 'value' is not one."""
    while isinstance(value, ir.Temp) and value.name in temps:
        value = temps[value.name]
    terms = {}

    def gather(node):
        if isinstance(node, ir.Op) and node.name == "or":
            return all(gather(arg) for arg in node.args)
        if isinstance(node, ir.Const):
            return True
        if isinstance(node, ir.Op) and node.name == "shl" and isinstance(node.args[1], ir.Const) \
                and isinstance(node.args[0], ir.Op) and node.args[0].name == "zext":
            terms[node.args[1].value] = node.args[0].args[0]
            return True
        if isinstance(node, ir.Op) and node.name == "zext":
            terms[0] = node.args[0]
            return True
        return False
    return terms if gather(value) and terms else None


def unpacked(value, temps):
    """(slot offset, bit) where 'value' is a bit of a slot (PLP's: ir.bit of the byte it pulled), else None."""
    number = 0
    if isinstance(value, ir.Op) and value.name == "trunc" and value.bits == 1:
        value = value.args[0]
        if isinstance(value, ir.Op) and value.name == "shr" and isinstance(value.args[1], ir.Const):
            number = value.args[1].value
            value = value.args[0]
    else:
        return None
    while isinstance(value, ir.Temp) and value.name in temps:
        value = temps[value.name]
    return (value.offset, number) if isinstance(value, ir.Stack) else None


def written(statement):
    """The flags 'statement' may change."""
    if isinstance(statement, ir.SetFlag):
        return {statement.name}
    if isinstance(statement, ir.Effect) and statement.name == "set_i":
        return {"i"}
    if isinstance(statement, ir.Call) or (isinstance(statement, ir.Effect) and statement.name.startswith("core")):
        return set(ALL) - {"d"}       # (code the core runs keeps the decimal flag: the runtime checks)
    return set()


def transfer(state, statement):
    """The state after 'statement': {slot offset: (value stored, flags written since)}."""
    if isinstance(statement, ir.SetStack):
        state = dict(state)
        state[statement.offset] = (statement.value, frozenset())
        return state
    changed = written(statement)
    if changed:
        state = {offset: (value, flags | changed) for offset, (value, flags) in state.items()}
    return state


def meet(a, b):
    found = {}
    for offset in a.keys() & b.keys():
        if a[offset][0] is b[offset][0]:
            found[offset] = (a[offset][0], a[offset][1] | b[offset][1])
    return found


def reaching(function):
    """{block label: {slot offset: (value stored, flags written since)} where the block starts}."""
    entry = function.entry
    start = {entry: {}}
    pending = [entry]
    while pending:
        label = pending.pop()
        state = start[label]
        block = function.blocks[label]
        for statement in block.statements:
            state = transfer(state, statement)
        for successor in block.successors():
            if successor not in function.blocks:
                continue
            merged = state if successor not in start else meet(start[successor], state)
            if successor not in start or merged != start[successor]:
                start[successor] = merged
                pending.append(successor)
    return start


def drop_restores(function):
    """Removes PLP's restores of flags nothing changed since PHP (in place). Returns how many."""
    start = reaching(function)
    temps = {statement.temp.name: statement.value for block in function.blocks.values()
             for statement in block.statements if isinstance(statement, ir.SetTemp)}
    dropped = 0
    for label, block in function.blocks.items():
        if label not in start:
            continue
        state = start[label]
        kept = []
        for statement in block.statements:
            target = statement.name if isinstance(statement, ir.SetFlag) else \
                "i" if isinstance(statement, ir.Effect) and statement.name == "set_i" else None
            if target is not None:
                value = statement.value if isinstance(statement, ir.SetFlag) else statement.args[0]
                found = unpacked(value, temps)
                if found is not None and found[0] in state:
                    stored, changed = state[found[0]]
                    terms = packed(stored, temps)
                    put = terms.get(found[1]) if terms else None
                    same = put == (I_FLAG if target == "i" else ir.Flag(target))
                    if same and target not in changed:
                        dropped += 1
                        continue
            state = transfer(state, statement)
            kept.append(statement)
        block.statements = kept
    return dropped


def prune_packs(function):
    """PHP's byte keeps only the flags something still takes from it (in place): where every read the stored byte
    reaches is a PLP's, bit by bit, the bits none of them reads are 0 in what is stored, so the flags they held
    are not read for nothing. Returns how many bits went."""
    start = reaching(function)
    source = {}                 # SetTemp name -> id of the value stored that it reads, or None (not known)
    offsets = {}                # id of a value stored -> its SetStack statements
    for label, block in function.blocks.items():
        state = start.get(label, {})
        for statement in block.statements:
            if isinstance(statement, ir.SetTemp) and isinstance(statement.value, ir.Stack):
                found = state.get(statement.value.offset)
                source[statement.temp.name] = id(found[0]) if found else ("offset", statement.value.offset)
            elif isinstance(statement, ir.SetTemp) and isinstance(statement.value, ir.Temp) \
                    and statement.value.name in source:
                source[statement.temp.name] = source[statement.value.name]      # (a copy: set_p's)
            if isinstance(statement, ir.SetStack):
                offsets.setdefault(id(statement.value), []).append(statement)
            state = transfer(state, statement)
    used = {}
    bad = set()

    def look(node):
        if isinstance(node, ir.Op) and node.name == "trunc" and node.bits == 1:
            inner, number = node.args[0], 0
            if isinstance(inner, ir.Op) and inner.name == "shr" and isinstance(inner.args[1], ir.Const):
                number, inner = inner.args[1].value, inner.args[0]
            if isinstance(inner, ir.Temp) and inner.name in source:
                used.setdefault(source[inner.name], set()).add(number)
                return
        if isinstance(node, ir.Temp) and node.name in source:
            bad.add(source[node.name])
            return
        if isinstance(node, ir.Stack):
            bad.add(("offset", node.offset))
            return
        if isinstance(node, ir.Op):
            for arg in node.args:
                look(arg)
        elif isinstance(node, ir.Load):
            look(node.address)

    for block in function.blocks.values():
        for statement in block.statements + [block.end]:
            if isinstance(statement, ir.SetTemp) and (isinstance(statement.value, ir.Stack) or (
                    isinstance(statement.value, ir.Temp) and statement.value.name in source)):
                continue
            for expression in ir.statement_expressions(statement):
                look(expression)
    bad_offsets = {key[1] for key in bad | set(used) if isinstance(key, tuple)}
    gone = 0
    for key, statements in offsets.items():
        for statement in statements:
            if key in bad or statement.offset in bad_offsets:
                continue
            terms = packed(statement.value, {})
            if terms is None:
                continue
            keep = used.get(key, set())
            value = ir.const(constant_bits(statement.value), 8)
            for number, term in sorted(terms.items()):
                if number in keep:
                    value = ir.op("or", (value, ir.op("shl", (ir.zext(term, 8), ir.const(number, 8)), 8)), 8)
                else:
                    gone += 1
            statement.value = value
    return gone


def constant_bits(value):
    if isinstance(value, ir.Const):
        return value.value
    if isinstance(value, ir.Op) and value.name == "or":
        return constant_bits(value.args[0]) | constant_bits(value.args[1])
    return 0


def binary_arithmetic(function):
    """ADC and SBC where the decimal flag is known clear (w65816/banks.py made it a constant 0): the runtime's
    helpers become the sum they compute, as LakeSnes does it (SBC adds the complement): result a + v + carry,
    carry its bit 8 (or 16), overflow where a and v agree in sign and the result does not. In place; returns how
    many."""
    count = 0

    def change(node):
        nonlocal count
        if not (isinstance(node, ir.Op) and node.name.startswith("helper:") and len(node.args) == 4
                and node.args[3] == ir.const(0, node.args[3].bits)):
            return None
        name = node.name[len("helper:"):]
        for kind in ("adc", "sbc"):
            for width in (8, 16):
                base = f"{kind}{width}"
                if name not in (base, base + "_c", base + "_v"):
                    continue
                a, v = (ir.trunc(arg, width) if arg.bits > width else ir.zext(arg, width) if arg.bits < width
                        else arg for arg in node.args[:2])
                carry = node.args[2]
                if kind == "sbc":
                    v = ir.op("xor", (v, ir.const((1 << width) - 1, width)), width)
                wide = ir.op("add", (ir.op("add", (ir.zext(a, 32), ir.zext(v, 32)), 32), ir.zext(carry, 32)), 32)
                result = ir.trunc(wide, width)
                count += 1
                if name == base:
                    return result if node.bits == width else ir.zext(result, node.bits)
                if name == base + "_c":
                    return ir.bit(wide, width)
                both = ir.op("and", (ir.op("xor", (a, result), width), ir.op("xor", (v, result), width)), width)
                return ir.bit(both, width - 1)
        return None
    for block in function.blocks.values():
        for statement in block.statements + ([block.end] if block.end is not None else []):
            ir.map_statement(statement, change)
    return count


def drop_dead_restores(function, flow, entry):
    """PLP's restores of flags nothing reads after them go (in place), by the data flow's liveness ('flow', solved):
    prune_packs then has fewer bits to keep, and a PHP stops reading flags its function's callers would otherwise
    have to hand it (SMW: V, which PHP ... PLP pairs in common routines kept among ~960 functions' results).
    Returns how many."""
    live_in, _ = flow.liveness(entry)
    exit_live = flow.exit_live.get(entry, frozenset())
    temps = {statement.temp.name: statement.value for block in function.blocks.values()
             for statement in block.statements if isinstance(statement, ir.SetTemp)}
    dropped = 0
    for block in function.blocks.values():
        live = set()
        for successor in block.successors():
            live |= live_in.get(successor, set())
        if isinstance(block.end, (ir.Return, ir.TailCall, ir.InterruptReturn)):
            live |= exit_live
        scratch = {}
        flow.transfer(block.end, live, scratch, end=True)
        kept = []
        for statement in reversed(block.statements):
            if isinstance(statement, ir.SetFlag) and statement.name in FLAG_NAMES \
                    and ("f", statement.name) not in live and unpacked(statement.value, temps) is not None:
                dropped += 1
                continue
            flow.transfer(statement, live, scratch)
            kept.append(statement)
        block.statements = kept[::-1]
    return dropped


V_FLAG = ir.op("helper:v_flag", (), 1)


def overflow_global(function, flow, entry):
    """V as the CPU keeps it, one flag for all the code (runtime: overflow_flag, set_overflow_flag), in place: first
    the writes of it nothing reads go, by the solved data flow ('flow'); then every write left is Effect set_v and
    every read helper:v_flag. Few places read a V they did not set (SMW: 30, a BVC on a way that skips the BIT,
    a PHP, code the core runs), yet through them V was a parameter or a result of ~960 functions; as a global it is
    neither, and the C is the same. The runtime saves it around an interrupt as the CPU does, and code the core
    runs works on it itself (what core_call leaves needs no copy). Returns (writes dropped, writes left)."""
    live_in, _ = flow.liveness(entry)
    exit_live = flow.exit_live.get(entry, frozenset())
    dropped = left = 0
    for block in function.blocks.values():
        live = set()
        for successor in block.successors():
            live |= live_in.get(successor, set())
        if isinstance(block.end, (ir.Return, ir.TailCall, ir.InterruptReturn)):
            live |= exit_live
        scratch = {}
        flow.transfer(block.end, live, scratch, end=True)
        kept = []
        for statement in reversed(block.statements):
            if isinstance(statement, ir.SetFlag) and statement.name == "ov" and ("f", "ov") not in live:
                dropped += 1
                continue
            flow.transfer(statement, live, scratch)
            kept.append(statement)
        block.statements = kept[::-1]

    def change(node):
        return V_FLAG if isinstance(node, ir.Flag) and node.name == "ov" else None
    for block in function.blocks.values():
        statements = []
        for statement in block.statements:
            if isinstance(statement, ir.SetFlag) and statement.name == "ov":
                value = statement.value
                if isinstance(value, ir.Op) and value.name == "helper:core_flag":
                    continue        # (the core left it in the global)
                statement = ir.Effect("set_v", (ir.rebuild(value, change),))
                left += 1
            else:
                ir.map_statement(statement, change)
            statements.append(statement)
        block.statements = statements
        if block.end is not None:
            ir.map_statement(block.end, change)
    return dropped, left



A_REGISTER = 0
HIGH_A = ("r", A_REGISTER, 1)       # (A's high byte, B, in the data flow)
LOW_A = ("r", A_REGISTER, 0)
B_REGISTER = ir.op("helper:b_reg", (), 8)


def accumulator_b_global(built, flow):
    """B, A's high byte, as the CPU keeps it, one byte for all the code (runtime: accumulator_b and
    set_accumulator_b, the high byte of the CPU's A), in place, every function of 'built' at once. Code with an
    8-bit accumulator leaves B as it was, so B goes through every call between the code that sets it and the code
    that reads it (a 16-bit TAX, XBA, a 16-bit store), and A was a parameter or a result of most functions for B
    alone (SMW: 680 of the 712 that handed A back). A function keeps B in A as before, and meets the global only
    at its ends: it takes B from it as it starts where it reads B before writing it, and gives B back to it before
    a call or the core reads it, and before it returns where its callers read it, wherever B changed since the
    two last met; after a call that may write B it takes B again. B is then no part of any signature, and the
    C does what it did. The runtime keeps B over an interrupt (the handler's own C keeps the interrupted code's
    B in its variables, not the CPU). Returns (functions that take it as they start, places they give it
    back)."""
    reads = {entry: HIGH_A in summary.reads for entry, summary in flow.summaries.items()}
    writes = {entry: HIGH_A in summary.writes for entry, summary in flow.summaries.items()}
    exits = {entry: HIGH_A in flow.exit_live.get(entry, frozenset()) for entry in flow.summaries}

    def any_of(targets, facts):
        return any(facts.get(target, True) for target in targets)

    def targets(call):
        try:
            return flow.call_targets(call)
        except ValueError:
            return [None]

    def give():
        return ir.Effect("set_b", (ir.trunc(ir.op("shr", (ir.Reg(A_REGISTER, 16), ir.const(8, 8)), 16), 8),))

    def take(low_live):
        """A's high byte from the global; its low byte kept where something reads it (else no read of it: A
        would become a parameter or a result for it)."""
        high = ir.op("shl", (ir.zext(B_REGISTER, 16), ir.const(8, 8)), 16)
        if not low_live:
            return ir.SetReg(A_REGISTER, high)
        return ir.SetReg(A_REGISTER, ir.op("or", (ir.op("and", (ir.Reg(A_REGISTER, 16), ir.const(0xFF, 16)), 16),
                                                  high), 16))

    def writes_high(statement):
        if not (isinstance(statement, ir.SetReg) and statement.index == A_REGISTER):
            return False
        value = statement.value
        if isinstance(value, ir.Op) and value.name == "or":
            for kept in value.args:
                if isinstance(kept, ir.Op) and kept.name == "and" and kept.args[0] == ir.Reg(A_REGISTER, 16) \
                        and kept.args[1] == ir.const(0xFF00, 16):
                    return False
        return True

    def from_core(statement):
        return isinstance(statement.value, ir.Op) and statement.value.name == "helper:core_register"

    def needs_b(statement):
        if isinstance(statement, ir.Call):
            return any_of(targets(statement), reads)
        return isinstance(statement, ir.Effect) and statement.name.startswith(("core_", "thread_"))

    def yields(statement):
        return isinstance(statement, ir.Effect) and statement.name == "thread_yield"

    # A function that leaves B as it found it (it pushes A and pulls it back) but gives another B to the global on
    # the way, for a call or a yield: its callers go on as if the global still had theirs. It takes B as it starts
    # and gives it back before it returns (Goof Troop's yield at 008142: PHA with 16 bits, TSC, the other threads
    # run, and the scheduler's resume pulls A back: B is the thread's again, in the global too).
    restoring = set()
    for entry, function in built.items():
        if writes.get(entry, True):
            continue
        statements = [statement for block in function.blocks.values() for statement in block.statements]
        if any(yields(statement) for statement in statements) \
                or any(needs_b(statement) for statement in statements) and any(writes_high(statement)
                                                                               for statement in statements):
            restoring.add(entry)
            reads[entry] = True

    def run(function, entry, label, block, synced, out, live_after=None):
        """The block from 'synced' (whether B in A is the global's): the state at its end; with 'out' (a list),
        its statements with B given and taken, into it ('live_after': what is live after each statement)."""
        for number, statement in enumerate(block.statements):
            if needs_b(statement) and not synced:
                if out is not None:
                    out.append(give())
                synced = True
            if out is not None:
                out.append(statement)
            if yields(statement):
                synced = False      # (the other threads ran: the global's B is theirs)
            if isinstance(statement, ir.SetReg) and statement.index == A_REGISTER:
                if from_core(statement):
                    synced = True
                elif writes_high(statement):
                    synced = False
            elif isinstance(statement, ir.Call):
                if statement.slot is not None:
                    synced = False      # (the handler's B is no part of the C: A keeps the caller's)
                elif any_of(targets(statement), writes):
                    if out is not None:
                        out.append(take(LOW_A in live_after[number]))
                    synced = True
        end = block.end
        wanted = False
        if isinstance(end, ir.Return):
            wanted = exits.get(entry, True) or entry in restoring
        elif isinstance(end, ir.InterruptReturn):
            wanted = True
        elif isinstance(end, ir.TailCall):
            # (the callee returns for this function: B goes to it, and through it to this function's callers
            # where it leaves B as it was)
            wanted = reads.get(end.target, True) or (exits.get(entry, True) and not writes.get(end.target, True))
        first = next(iter(function.blocks))
        if first in block.successors() and reads.get(entry, True):
            wanted = True       # (a way back to the start, which takes B again)
        if wanted and not synced:
            if out is not None:
                out.append(give())
            synced = True
        return synced

    def lives(entry, block, live_in):
        """What is live after each of the block's statements."""
        live = set()
        for successor in block.successors():
            live |= live_in.get(successor, set())
        if isinstance(block.end, (ir.Return, ir.TailCall, ir.InterruptReturn)):
            live |= flow.exit_live.get(entry, frozenset())
        scratch = {}
        flow.transfer(block.end, live, scratch, end=True)
        found = []
        for statement in reversed(block.statements):
            found.append(set(live))
            flow.transfer(statement, live, scratch)
        return found[::-1]

    took = gave = 0
    for entry, function in built.items():
        first = next(iter(function.blocks))
        live_in, _ = flow.liveness(entry)
        synced_in = {label: True for label in function.blocks}
        changed = True
        while changed:
            changed = False
            for label, block in function.blocks.items():
                at_end = run(function, entry, label, block, synced_in[label], None)
                if not at_end:
                    for successor in block.successors():
                        if synced_in.get(successor):
                            synced_in[successor] = False
                            changed = True
        for label, block in function.blocks.items():
            out = []
            if label == first and reads.get(entry, True):
                out.append(take(LOW_A in live_in.get(first, set())))
                took += 1
            before = len(out)
            run(function, entry, label, block, synced_in[label], out, lives(entry, block, live_in))
            gave += sum(1 for statement in out[before:] if isinstance(statement, ir.Effect)
                        and statement.name == "set_b")
            block.statements = out
    return took, gave


def branch_conditions(function):
    """A branch on a temporary its block sets just for it (the lift's 't = z == 0', then the branch on t) branches on
    the value itself, so conditions.recover sees the flags it tests and can read the comparison that set them. In
    place; returns how many."""
    uses = {}
    for block in function.blocks.values():
        for statement in block.statements + ([block.end] if block.end is not None else []):
            for expression in ir.statement_expressions(statement):
                for node in ir.walk(expression):
                    if isinstance(node, ir.Temp):
                        uses[node.name] = uses.get(node.name, 0) + 1
    count = 0
    for block in function.blocks.values():
        end = block.end
        if not isinstance(end, ir.Branch) or not isinstance(end.condition, ir.Temp) \
                or uses.get(end.condition.name) != 1:
            continue
        found = [index for index, statement in enumerate(block.statements)
                 if isinstance(statement, ir.SetTemp) and statement.temp.name == end.condition.name]
        if len(found) != 1:
            continue
        value = block.statements[found[0]].value
        flags_read = {node.name for node in ir.walk(value) if isinstance(node, ir.Flag)}
        # (nothing after it may change a flag it reads)
        if any(isinstance(statement, ir.SetFlag) and statement.name in flags_read
               or isinstance(statement, (ir.Call, ir.Effect)) and statement.name not in ("cycles", "cycles_if")
               if isinstance(statement, ir.Effect) else isinstance(statement, (ir.SetFlag, ir.Call))
               and (not isinstance(statement, ir.SetFlag) or statement.name in flags_read)
               for statement in block.statements[found[0] + 1:]):
            continue
        end.condition = value
        del block.statements[found[0]]
        count += 1
    return count
