"""
Name:        banks.py
Description: what the data bank (DB) and the direct page (D) hold, across the whole program, so that the C reads
             memory at the addresses the code means

Every absolute access of the 65816 goes through DB and every direct-page access through D. Games set them seldom
(PHK PLB, PHB ... PLB, PEA PLD, LDA # TCD) and pass them on through calls, so a function is mostly entered with the
same values from every caller. After the stack pass (decompiler/stack.py: pushes and pulls are stack slots), this
works out, as a fixed point over the whole program:
  - each function's summary: what DB and D are where it returns, as its entry value (it keeps them or puts them
    back), a constant, or unknown;
  - what each function is entered with: the value every call, tail call and switch case hands it, where they all
    agree; unknown for the code the CPU enters by itself (the vectors) and for what nothing in the program reaches;
  - the reads of DB and D then become the constants they are, where they are.
Values are followed through the registers, the temporaries and the stack slots (8 and 16 bits), and through calls
by the summaries; anything else (memory, code in RAM, a computed value) is unknown. It is the same for any game.
"""
from decompiler import parallel
from v60 import ir

from . import flags, lift, timing

DECIMAL = "d"            # the decimal flag (SED, CLD, PLP), followed as DB and D are: games keep it clear
TRACKED = (lift.DB, lift.D, DECIMAL)
RESET = {lift.DB: 0, lift.D: 0, DECIMAL: 0}      # what the CPU sets them to at reset (an interrupt clears D too)
ENTRY = "entry"          # the value the function was entered with
TOP = "top"              # not known yet (the fixed point starts optimistic)


class Value:
    """A tracked value: ('const', n), ('entry', register), or None (unknown)."""


def meet(a, b):
    if a == TOP:
        return b
    if b == TOP:
        return a
    return a if a == b else None


def evaluate(node, env, temps, slots):
    """The value of an expression: ('const', n, bits), ('bits', n, known mask, bits) where only some bits are
    known, ('entry', register) or None."""
    if isinstance(node, ir.Const):
        return ("const", node.value, node.bits)
    if isinstance(node, ir.Reg):
        return env.get(node.index)
    if isinstance(node, ir.Flag):
        return env.get(node.name) if node.name == DECIMAL else None
    if isinstance(node, ir.Temp):
        return temps.get(node.name)
    if isinstance(node, ir.Stack):
        return slots.get((node.offset, node.bits))
    if not isinstance(node, ir.Op):
        return None
    args = [evaluate(arg, env, temps, slots) for arg in node.args]
    full = ir.MASKS.get(node.bits, (1 << node.bits) - 1)
    if node.name in ("zext", "trunc") and args[0] is not None and args[0][0] == "entry":
        return args[0] if node.name == "zext" or node.bits >= 8 else None
    known = [bits_of(arg, a.bits) for arg, a in zip(args, node.args)]
    name = node.name
    if name in ("zext", "trunc"):
        value, mask = known[0]
        if name == "zext":
            mask |= full & ~ir.MASKS.get(node.args[0].bits, (1 << node.args[0].bits) - 1)
        return made(value & full, mask & full, node.bits)
    if len(known) == 2:
        (a, am), (b, bm) = known
        if name == "and":
            mask = (am & bm) | (am & ~a) | (bm & ~b)
            return made(a & b, mask & full, node.bits)
        if name == "or":
            mask = (am & bm) | (am & a) | (bm & b)
            return made(a | b, mask & full, node.bits)
        if name == "xor":
            return made(a ^ b, am & bm & full, node.bits)
        if name in ("shl", "shr") and bm == ir.MASKS.get(node.args[1].bits, 0xFF):
            if name == "shl":
                return made((a << b) & full, ((am << b) | ((1 << b) - 1)) & full, node.bits)
            return made(a >> b, ((am >> b) | (full & ~(full >> b))) & full, node.bits)
        if name in ("add", "sub") and am == full and bm == full:
            return made((a + b if name == "add" else a - b) & full, full, node.bits)
    return None


def largest(node):
    """The largest value an index can have, from its width (the narrowest cut or extension it is made of), its masks
    and its sums; None for one that reads DB or D (an index is not a bank)."""
    if isinstance(node, ir.Const):
        return node.value
    if isinstance(node, ir.Reg) and node.index in (lift.DB, lift.D):
        return None
    if isinstance(node, ir.Op):
        if node.name in ("zext", "fits", "trunc"):
            inner = largest(node.args[0])
            return None if inner is None else min(inner, ir.MASKS.get(node.bits, (1 << node.bits) - 1))
        if node.name == "and":
            bounds = [largest(arg) for arg in node.args]
            return None if None in bounds else min(bounds)
        if node.name == "add":
            bounds = [largest(arg) for arg in node.args]
            return None if None in bounds else min(sum(bounds), ir.MASKS.get(node.bits, (1 << node.bits) - 1))
    if any(isinstance(inner, ir.Reg) and inner.index in (lift.DB, lift.D) for inner in ir.walk(node)):
        return None
    return ir.MASKS.get(node.bits, (1 << node.bits) - 1)


def based_on_bank(address):
    """(base, index) for an address the code works out as "base + index" (cut to 24 bits or not), where the base is
    what DB and D and constants make and the index reads neither; or None."""
    if isinstance(address, ir.Op) and address.name == "and" and isinstance(address.args[1], ir.Const) \
            and address.args[1].value == 0xFFFFFF:
        address = address.args[0]
    if not (isinstance(address, ir.Op) and address.name == "add"):
        return None
    for base, index in (address.args, reversed(address.args)):
        if largest(index) is not None and not isinstance(index, ir.Const):
            return base, index
    return None


def bits_of(value, bits):
    """(value, known mask) of a tracked value."""
    if value is None or value[0] in ("entry", "set"):
        return 0, 0
    if value[0] == "const":
        return value[1], ir.MASKS.get(bits, (1 << bits) - 1)
    return value[1], value[2]


def made(value, mask, bits):
    full = ir.MASKS.get(bits, (1 << bits) - 1)
    if mask & full == full:
        return ("const", value & full, bits)
    if mask == 0:
        return None
    return ("bits", value & mask, mask, bits)


def members(value):
    """The values a tracked value may be: several where ways met with different ones."""
    if value is not None and value[0] == "set":
        return list(value[1])
    return [normal(value)]


def merged(a, b):
    """Two ways' values of DB or D where they meet: the same one, or the set of both (at most 8), else None."""
    if same(a, b):
        return a
    values = set(members(a)) | set(members(b))
    if None in values or len(values) > 8:
        return None
    return ("set", frozenset(values))


def joined(found, values):
    """The set of exit values 'found' with 'values' added; None (anything) once one is unknown or there are
    many."""
    if found is None or any(value is None for value in values):
        return None
    found = found | frozenset(values)
    return found if len(found) <= 8 else None


def call_targets(statement):
    """The functions a call or tail call may go to: its target, or the choices of a call through a table of code
    (none for a call through a memory slot, which the program says nothing of)."""
    if statement.target is not None:
        return [statement.target]
    if isinstance(statement, ir.Call) and statement.slot is None and getattr(statement, "choices", None):
        return list(statement.choices)
    return []


def same(a, b):
    """Whether two values are the same: equal, or the same constant at other widths."""
    if a == b:
        return True
    a, b = normal(a), normal(b)
    return a is not None and a == b


def normal(value):
    """A value as the lattice keeps it: constants without their width; a value known only in part, or one of
    several, is unknown."""
    if value is None or value == TOP:
        return value
    if value[0] == "const":
        return ("const", value[1])
    if value[0] in ("bits", "set"):
        return None
    return value


class Banks:
    def __init__(self, functions, roots, opaque=None, place=None, reset=None):
        self.functions = functions          # entry -> decompiler Function, after stack.analyse
        self.roots = set(roots)             # entered by the CPU itself: unknown values
        # functions the stack pass refused (entry -> Function, before it): what they leave is their entry value for
        # a register they never set (DB only changes by PLB, MVN and MVP, D by PLD and TCD) and their callees keep,
        # else unknown
        self.opaque = dict(opaque or {})
        # the memory an address reaches, the same for all its mirrors (None: no such place, or not known); an access
        # whose address is a constant for each value DB may have reads one place when they all reach the same
        self.place = place
        self.reset = reset                  # the reset's function: entered with DB and D at their reset values
        # what each function leaves DB and D as where it returns: the set of what it may be (its entry value, constants),
        # None if anything else
        self.summaries = {entry: {r: frozenset({("entry", r)}) for r in TRACKED} for entry in functions}
        self.entries = {entry: {r: TOP for r in TRACKED} for entry in functions}
        self.everywhere = {}                # (run: the registers that hold one constant everywhere)

    def summary_of(self, entry):
        return self.walk(entry, symbolic=True)[0]

    def writes_of(self, entry):
        """What the function's writes of DB, D and the decimal flag set them to (step, with self.writes)."""
        self.writes = {r: set() for r in TRACKED}
        self.walk(entry, symbolic=True)
        return self.writes

    def handed_of(self, entry):
        return self.walk(entry, symbolic=False)[1]

    def run(self):
        """The summaries, then the values each function is entered with (see the module's notes). Each round's walks
        run in worker processes, from the summaries and entry values the round starts with: the same ones in the end,
        which only grow, whatever order they are taken in (decompiler/parallel.py)."""
        with parallel.Workers(self, ("summaries", "entries", "everywhere")) as workers:
            return self.rounds(workers)

    def rounds(self, workers):
        for _ in range(50):
            changed = False
            for entry, function in self.opaque.items():
                summary = self.opaque_summary(function)
                if summary != self.summaries.get(entry):
                    self.summaries[entry] = summary
                    changed = True
            entries = list(self.functions)
            for entry, summary in zip(entries, workers.run("summary_of", entries)):
                if summary != self.summaries[entry]:
                    self.summaries[entry] = summary
                    changed = True
            if not changed:
                break
        # a register every write of the program sets to one constant, or back to what it was on entry, holds that
        # constant everywhere (with its value at reset): also where an interrupt comes
        writes = {r: set() for r in TRACKED}
        for found in workers.run("writes_of", list(self.functions)):
            for r in TRACKED:
                writes[r] |= found[r]
        self.writes = writes
        self.everywhere = {}
        for r in TRACKED:
            values = {normal(v) for v in self.writes[r]} - {("entry", r)}
            if all(v is not None and v[0] == "const" for v in values) and {v[1] for v in values} <= {RESET[r]}:
                self.everywhere[r] = ("const", RESET[r])
        called = set()
        for entry in self.functions:
            for target in self.callees(entry):
                called.add(target)
        for entry in self.functions:
            if entry in self.roots or entry not in called:
                self.entries[entry] = {r: self.everywhere.get(r) for r in TRACKED}
            if entry in self.roots:
                self.entries[entry][DECIMAL] = ("const", 0)     # (the CPU clears D as it takes an interrupt)
            if entry == self.reset:
                self.entries[entry] = {r: ("const", RESET[r]) for r in TRACKED}
        for _ in range(100):
            handed = {}
            walked = [entry for entry in self.functions
                      # (not reached yet: it hands nothing; or nothing enters it: the C enters a function only by a
                      # call of the C, a vector or a thread's start, and code the core runs runs its calls itself)
                      if TOP not in self.entries[entry].values()
                      and (entry in called or entry in self.roots or entry == self.reset)]
            for calls in workers.run("handed_of", walked):
                for target, values in calls:
                    if target not in self.functions:
                        continue
                    seen = handed.setdefault(target, {r: TOP for r in TRACKED})
                    for r in TRACKED:
                        seen[r] = values[r] if seen[r] == TOP else merged(seen[r], values[r])
            changed = False
            for entry in self.functions:
                if entry in self.roots or entry not in called:
                    continue
                new = handed.get(entry, {r: TOP for r in TRACKED})
                if new != self.entries[entry]:
                    self.entries[entry] = new
                    changed = True
            if not changed:
                break
        return self

    def opaque_summary(self, function):
        summary = {}
        for r in TRACKED:
            kept = True
            for block in function.blocks.values():
                for statement in block.statements + [block.end]:
                    if isinstance(statement, ir.SetReg) and statement.index == r \
                            or isinstance(statement, ir.SetFlag) and statement.name == r:
                        kept = False
                    elif isinstance(statement, (ir.Call, ir.TailCall)):
                        targets = call_targets(statement)
                        if not targets or any(self.summaries.get(target) is None
                                              or self.summaries[target][r] != frozenset({("entry", r)})
                                              for target in targets):
                            kept = False
            summary[r] = frozenset({("entry", r)}) if kept else None
        return summary

    def callees(self, entry):
        for block in self.functions[entry].blocks.values():
            for statement in block.statements + [block.end]:
                if isinstance(statement, (ir.Call, ir.TailCall)):
                    yield from call_targets(statement)

    def fixed(self, r):
        """The constant 'r' holds everywhere, or None."""
        return getattr(self, "everywhere", {}).get(r)

    def start_env(self, entry, symbolic):
        if symbolic:
            return {r: self.fixed(r) or ("entry", r) for r in TRACKED}
        env = {}
        for r in TRACKED:
            value = self.entries[entry][r]
            env[r] = value if value != TOP else None      # (what nothing reaches)
        return env

    def walk(self, entry, symbolic, substitute=False):
        """Forward over the function's blocks: (summary at its returns, [(callee, values handed)]); with
        'substitute', the reads of DB and D that are constants are rewritten (in place)."""
        function = self.functions[entry]
        start = self.start_env(entry, symbolic)
        state_in = {function.entry: (start, {})}
        order = list(function.blocks)
        exits = {r: frozenset() for r in TRACKED}
        handed = []
        for _ in range(4 * len(order) + 8):
            changed = False
            handed = []
            exits = {r: frozenset() for r in TRACKED}
            for label in order:
                if label not in state_in:
                    continue
                env, slots = dict(state_in[label][0]), dict(state_in[label][1])
                block = function.blocks[label]
                temps = {}
                # (RTI: the flags the CPU pushed as the interrupt came, the interrupted code's own)
                self.returning_from_interrupt = isinstance(block.end, ir.InterruptReturn)
                for statement in block.statements:
                    self.step(statement, env, temps, slots, handed)
                self.returning_from_interrupt = False
                end = block.end
                if isinstance(end, ir.TailCall):
                    handed.append((end.target, {r: env.get(r) for r in TRACKED}))
                    callee = self.summaries.get(end.target)
                    for r in TRACKED:
                        exits[r] = joined(exits[r], self.after_call(callee, r, env, every=True))
                    continue
                if isinstance(end, (ir.Return, ir.InterruptReturn)):
                    for r in TRACKED:
                        exits[r] = joined(exits[r], members(env.get(r)))
                    continue
                for successor in block.successors():
                    old = state_in.get(successor)
                    if old is None:
                        state_in[successor] = (dict(env), dict(slots))
                        changed = True
                        continue
                    merged_env = {r: merged(old[0].get(r), env.get(r)) for r in TRACKED}
                    merged_slots = {k: v for k, v in old[1].items() if same(slots.get(k), v)}
                    if merged_env != old[0] or merged_slots != old[1]:
                        state_in[successor] = (merged_env, merged_slots)
                        changed = True
            if not changed:
                break
        if substitute:
            # (once the states at the blocks' starts are final)
            for label, (env, slots) in state_in.items():
                env, slots, temps = dict(env), dict(slots), {}
                for statement in function.blocks[label].statements:
                    self.rewrite(statement, env, temps, slots)
                    self.step(statement, env, temps, slots, [])
        summary = {r: (exits[r] if exits[r] != frozenset() else frozenset({("entry", r)})) for r in TRACKED}
        return summary, handed

    def concrete(self, value, start):
        return normal(value)

    def after_call(self, summary, r, env, every=False):
        """What 'r' holds after a call of a function with 'summary', 'env' the values at the call: one value (None
        when it may be several), or with 'every' the list of what it may be (None in it for anything)."""
        if self.fixed(r):
            values = [self.fixed(r)]
        elif summary is None or summary[r] is None:
            values = [None]
        else:
            values = []
            for v in summary[r]:
                values += members(env.get(v[1])) if v[0] == "entry" else [v]
        if every:
            return values
        if len(set(values)) == 1:
            return values[0]
        return None if None in values or len(set(values)) > 8 else ("set", frozenset(values))

    def step(self, statement, env, temps, slots, handed):
        if isinstance(statement, ir.SetTemp):
            temps[statement.temp.name] = evaluate(statement.value, env, temps, slots)
            # (a temporary that holds a slot's byte, for PLP's decimal flag below)
            if isinstance(statement.value, ir.Stack):
                temps[("slot", statement.temp.name)] = statement.value.offset
            elif isinstance(statement.value, ir.Temp) and ("slot", statement.value.name) in temps:
                temps[("slot", statement.temp.name)] = temps[("slot", statement.value.name)]
        elif isinstance(statement, ir.SetReg):
            env[statement.index] = evaluate(statement.value, env, temps, slots)
            if statement.index not in TRACKED:
                return
            if hasattr(self, "writes"):
                self.writes[statement.index].add(normal(env[statement.index]))
        elif isinstance(statement, ir.SetFlag) and statement.name == DECIMAL:
            env[DECIMAL] = evaluate(statement.value, env, temps, slots)
            # PLP: the decimal flag PHP put in the byte, whatever it was (the function's entry value too)
            value = statement.value
            if isinstance(value, ir.Op) and value.name == "trunc" and isinstance(value.args[0], ir.Op) \
                    and value.args[0].name == "shr" and value.args[0].args[1] == ir.const(3, value.args[0].args[1].bits) \
                    and isinstance(value.args[0].args[0], ir.Temp):
                offset = temps.get(("slot", value.args[0].args[0].name))
                if offset is not None and (offset, DECIMAL) in slots:
                    env[DECIMAL] = slots[(offset, DECIMAL)]
            # RTI gives the interrupted code its decimal flag back: not a value of its own, what it was
            if env[DECIMAL] is None and getattr(self, "returning_from_interrupt", False):
                env[DECIMAL] = ("entry", DECIMAL)
            if hasattr(self, "writes"):
                self.writes[DECIMAL].add(normal(env[DECIMAL]))
        elif isinstance(statement, ir.SetStack):
            value = evaluate(statement.value, env, temps, slots)
            for key in [k for k in slots if k[0] < statement.offset + statement.bits // 8
                        and statement.offset < k[0] + (k[1] // 8 if isinstance(k[1], int) else 1)]:
                del slots[key]
            terms = flags.packed(statement.value, {}) if statement.bits == 8 else None
            if terms is not None and 3 in terms:
                slots[(statement.offset, DECIMAL)] = evaluate(terms[3], env, temps, slots)
            slots[(statement.offset, statement.bits)] = value
            if statement.bits == 16 and value is not None:
                if value[0] == "const":
                    slots[(statement.offset, 8)] = ("const", value[1] & 0xFF, 8)
                    slots[(statement.offset + 1, 8)] = ("const", value[1] >> 8, 8)
        elif isinstance(statement, ir.Call):
            targets = call_targets(statement)
            if targets:
                # (a call through a table of code, JSR (abs,X): each of its targets, and after it what any leaves)
                values = {r: env.get(r) for r in TRACKED}
                after = {}
                for target in targets:
                    handed.append((target, values))
                    callee = self.summaries.get(target)
                    for r in TRACKED:
                        found = self.after_call(callee, r, values)
                        after[r] = found if r not in after else merged(after[r], found)
                for r in TRACKED:
                    env[r] = after[r]
                for r in list(env):
                    if r not in TRACKED:
                        env[r] = None
            else:
                for r in TRACKED:
                    env[r] = None
        # (code the core runs, Effect core_call, keeps DB, D and the decimal flag: the runtime stops if it does not)

    def rewrite(self, statement, env, temps, slots):
        def change(node):
            if isinstance(node, ir.Reg) and node.index in TRACKED:
                value = env.get(node.index)
                if value is not None and value[0] == "const":
                    return ir.const(value[1], node.bits)
            if isinstance(node, ir.Flag) and node.name == DECIMAL:
                value = env.get(DECIMAL)
                if value is not None and value[0] == "const":
                    return ir.const(value[1] & 1, 1)
            return None

        def placed(address):
            """The address as one place, where DB may be several values that all reach it; or "place + index"
            for a base and an index, where every value DB may have takes the index's whole range to the same
            places in the same order (the work RAM and the registers banks $00-$3F show at $0000-$7FFF)."""
            value = env.get(lift.DB)
            if self.place is None or value is None or value[0] != "set":
                return None
            if any(candidate is None or candidate[0] != "const" for candidate in value[1]):
                return None
            trials = []
            for candidate in value[1]:
                trial = dict(env)
                trial[lift.DB] = ("const", candidate[1], 8)
                trials.append(trial)
            # (an address whose place costs another time than the address stays as the code has it: a long read of
            # the ROM in a fast bank, which its canonical address, in the slow mirror, would time as 8 cycles
            # (Goof Troop's 02B2A3, LDA $8AE500,X))
            places = set()
            raw = set()
            for trial in trials:
                found = evaluate(address, trial, temps, slots)
                if found is None or found[0] != "const":
                    places = None
                    break
                raw.add(found[1])
                places.add(self.place(found[1]))
            if places is not None:
                if len(places) != 1 or None in places:
                    return None
                place = places.pop()
                if any(timing.access_time(found) != timing.access_time(place) for found in raw):
                    return None
                return ir.const(place, address.bits)
            split = based_on_bank(address)
            if split is None:
                return None
            base, index = split
            reach = largest(index)
            starts = set()
            for trial in trials:
                found = evaluate(base, trial, temps, slots)
                if found is None or found[0] != "const" or found[1] + reach > 0xFFFFFF:
                    return None
                low, high = self.place(found[1]), self.place(found[1] + reach)
                if low is None or high is None or high - low != reach or (low >> 16) != (high >> 16):
                    return None
                if timing.access_time(found[1]) != timing.access_time(low):
                    return None
                starts.add(low)
            if len(starts) != 1:
                return None
            return ir.op("add", (ir.const(starts.pop(), address.bits), index), address.bits)

        def loads(node):
            if isinstance(node, ir.Load):
                address = placed(node.address)
                if address is not None:
                    return ir.Load(address, node.bits)
            return None
        if isinstance(statement, ir.Store):
            address = placed(statement.address)
            if address is not None:
                statement.address = address
        ir.map_statement(statement, loads)
        ir.map_statement(statement, change)

    def substitute(self):
        """Rewrites, in every function, the reads of DB and D whose value is a constant there."""
        count = 0
        for entry in self.functions:
            before = sum(repr(s).count("Reg(index=5") + repr(s).count("Reg(index=4")
                         for b in self.functions[entry].blocks.values() for s in b.statements)
            self.walk(entry, symbolic=False, substitute=True)
            after = sum(repr(s).count("Reg(index=5") + repr(s).count("Reg(index=4")
                        for b in self.functions[entry].blocks.values() for s in b.statements)
            count += before - after
        return count
