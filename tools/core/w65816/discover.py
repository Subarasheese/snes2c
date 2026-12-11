"""
Name:        discover.py
Description: finds a SNES game's code from its ROM alone: the static analysis (w65816/analysis.py) and the
             resolution of its jumps through memory (w65816/values.py), in turn until neither finds more

Each round analyses the program from the vectors with what the rounds before resolved, then takes every jump,
call or return through memory it found and runs the window of code that leads to it (values.py). What resolves:
    one target                          followed from the jump
    a jump table (ROM, base + k*i)      read entry by entry, each followed from the jump
    a table call (the table after       the routine becomes a table call: at each call to it the table after
    each call to the routine)           the call is read, and the code after the call is not followed
A return is taken when the window pushed what it returns to (PHA, PEA... then RTS: a jump), or switched stacks
(TCS, TXS: a thread switch, the other thread's stack kept in RAM, its first frame written by the code that
creates it); RTI's targets run with the flags it pulls when the window knows them.

A jump through a pointer the game keeps in work RAM (its target made of RAM bytes, at fixed addresses or in a RAM
table) is resolved from the code that writes the pointer: every store to those bytes anywhere in the code found
so far is run in its own window, and where one window writes all the pointer's bytes, what it writes takes their
place in the jump's target (a constant, or entries of a ROM table it was read from). When what it writes is a
register as the window found it, the register is taken from each way into the window: each call to the routine
when the window starts at its entry, else each instruction that leads to where it starts.

Tables have no stated length. One is read from its first entry while every entry:
    - lies in the ROM, on bytes no instruction was decoded from (but the first entries may: an index that
      starts at 1 puts the table's base before its first entry; up to four such entries are passed);
    - lies before the first target in the table's own bank that comes after the table's start (code that
      follows a table is usually one of its targets);
    - does not point inside an instruction the analysis decoded (past its first byte; not BIT's operand, which a
      skip jumps into), even where it was decoded from too: such an entry is data that follows the table (SMW's
      Koopa Kid table at $01FAC7 is followed by bytes that point into AND #$0F);
    - is a target in the ROM whose first byte is not BRK, COP, STP or WDM; an entry whose 16-bit address is 0
      is an unused slot and is passed;
and there are at most 256 entries.
"""
from dataclasses import dataclass, field

from . import analysis, cartridge, values
from . import disassembler as dis

MAX_ENTRIES = 256
SKIP_FIRST = 4
BAD_FIRST_BYTES = {0x00, 0x02, 0xDB, 0x42}


@dataclass
class Discovery:
    result: object
    dispatch: dict = field(default_factory=dict)       # jump address -> targets
    table_calls: dict = field(default_factory=dict)    # routine -> (reader, (m, x))
    unresolved: dict = field(default_factory=dict)     # jump address -> why
    kinds: dict = field(default_factory=dict)          # jump address -> 'constant', 'table', 'table call'
    stack_slots: set = field(default_factory=set)      # (mode, value) of what code loads S from (stack_slots)
    rounds: int = 0


LOCAL_STEPS = 400      # instructions a save of S is followed for the load of it back (local_slot)


def stack_slots(result, preds, canonical=None):
    """The operands code loads S from: LDA slot right before TCS ((mode, value), mode as the disassembler names it).
    A thread's saved stack: code that stores S into one leaves its thread (analysis.analyze). Not a slot at a fixed
    address that a function stores S into and loads back itself (local_slot): that is the function's own S, put
    back (Rock N' Roll Racing 01BE81: TSC, STA $02C8, the arguments of a call pushed, then LDA $02C8, TCS)."""
    slots = {}
    for address, instruction in result.instructions.items():
        if instruction.mnemonic != "tcs":
            continue
        for before in preds.get(address, ()):
            load = result.instructions.get(before)
            if load is not None and load.mnemonic == "lda" and load.operand.mode != "immediate":
                slots.setdefault((load.operand.mode, load.operand.value), set()).add(before)
    return {slot for slot, loads in slots.items()
            if canonical is None or not local_slot(result, preds, canonical, slot, loads)}


def local_slot(result, preds, canonical, slot, loads):
    """Whether every load of S from the slot ('loads', LDA before TCS) is one that code which stored S there (TSC,
    STA slot) reaches in its own function: by the instructions that follow it, stepping over calls, with no
    return, no other store into the slot and no jump through memory on the way. Only a slot at a fixed address
    (an indexed one is a thread's, of the one the index names)."""
    mode, value = slot
    if mode not in ("absolute", "direct"):
        return False
    stores = [address for address, instruction in result.instructions.items()
              if instruction.mnemonic == "sta" and (instruction.operand.mode, instruction.operand.value) == slot]
    reached = set()
    for store in stores:
        if not any(result.instructions.get(before) is not None and result.instructions[before].mnemonic == "tsc"
                   for before in preds.get(store, ())):
            continue
        pending, seen = [next_of(result.instructions[store])], set()
        while pending and len(seen) < LOCAL_STEPS:
            address = canonical(pending.pop())
            if address is None or address in seen:
                continue
            seen.add(address)
            instruction = result.instructions.get(address)
            if instruction is None:
                continue
            if address in loads:
                reached.add(address)
            if instruction.mnemonic == "sta" and (instruction.operand.mode, instruction.operand.value) == slot:
                continue
            if instruction.flow in (dis.FLOW_NORMAL, dis.FLOW_CALL):
                pending.append(next_of(instruction))
            elif instruction.flow == dis.FLOW_BRANCH:
                pending += [next_of(instruction), instruction.target]
            elif instruction.flow == dis.FLOW_JUMP and instruction.target is not None:
                pending.append(instruction.target)
    return bool(loads) and loads <= reached


def next_of(instruction):
    address = instruction.address
    return (address & 0xFF0000) | ((address + instruction.length) & 0xFFFF)


def table_entries(cart, start, code):
    """The canonical targets of a table of 16-bit pointers at 'start' (in the bank of the code that reads it), up
    to its end: an entry whose bytes are code, the lowest target after the table in its bank, or an entry that
    points where no code can be (plausible)."""
    bank = start & 0xFF0000
    limit, found = None, set()
    for n in range(MAX_ENTRIES):
        low, high = bank | ((start + 2 * n) & 0xFFFF), bank | ((start + 2 * n + 1) & 0xFFFF)
        if limit is not None and high >= limit or cart.canonical(low) in code or cart.canonical(high) in code:
            break
        if cart.read8(low) == 0 and cart.read8(high) == 0:
            continue                                # (an unused slot, as read_dispatch: MMX2's $01:FDA3, entry 6)
        target = cart.canonical(bank | cart.read8(low) | cart.read8(high) << 8)
        if target is None or not plausible(cart, target):
            break                                   # (no code there: past the table's end)
        found.add(target)
        if target > cart.canonical(start):
            limit = target if limit is None else min(limit, target)
    return found


def predecessors(result):
    preds = {}
    for a, following in result.successors.items():
        for b in following:
            preds.setdefault(b, set()).add(a)
    return preds


def window(result, preds, entries, jump):
    """The straight-line instructions that end at 'jump', and whether they start at a function's entry."""
    chain = [jump]
    current = jump
    while len(chain) < values.MAX_WINDOW:
        if current in entries:
            return chain, True
        before = preds.get(current, ())
        if len(before) != 1:
            return chain, False
        (previous,) = before
        instruction = result.instructions.get(previous)
        if instruction is None or instruction.flow == dis.FLOW_CALL:
            return chain, False
        chain.insert(0, previous)
        current = previous
    return chain, False


def flag_choices(result, chain):
    """The flags to run the window with: where the analysis knows one setting, that one; where it does not know
    a flag or knows several, each of the window's four guesses (one M and one X for the whole window)."""
    choices = []
    for guess_m in (True, False):
        for guess_x in (True, False):
            flags = {}
            for a in chain:
                states = result.flags.get(a, ())
                ms = {m for m, _ in states}
                xs = {x for _, x in states}
                m = next(iter(ms)) if len(ms) == 1 and None not in ms else guess_m
                x = next(iter(xs)) if len(xs) == 1 and None not in xs else guess_x
                flags[a] = (m, x)
            if flags not in choices:
                choices.append(flags)
    return choices


def read_dispatch(cart, d, code, ret=None, data_bank=None, origin=None):
    """The targets of a table Dispatch (see the module's notes)."""
    if d.index is None:                             # a pointer at a fixed place in the ROM
        target, addresses = d.entry(0, ret, cart.read8, data_bank)
        ok = target is not None and all(cart.canonical(a) is not None for a in addresses)
        # (bytes of code are no pointer: an index past the table's end, which reads the code after it)
        ok = ok and not any(cart.canonical(a) in code for a in addresses)
        return [target] if ok and plausible(cart, target) else []
    targets, limit, start, skipped = [], None, None, 0
    n = 0
    while n < MAX_ENTRIES + SKIP_FIRST:
        target, addresses = d.entry(n, ret, cart.read8, data_bank)
        n += 1
        if target is None:
            break
        canon = [cart.canonical(a) for a in addresses]
        if any(a is None for a in canon):
            break
        if any(a in code for a in canon):
            if not targets and skipped < SKIP_FIRST:
                skipped += 1
                continue
            break
        if start is None:
            start = min(canon)
        if limit is not None and max(canon) >= limit:
            break
        if len(targets) >= MAX_ENTRIES:
            break
        if target & 0xFFFF == 0:
            continue                                # an unused slot
        if not plausible(cart, target):
            break
        t = cart.canonical(target)
        if t in getattr(code, "inside", {}):
            break                                   # (into the middle of an instruction: data past the table)
        targets.append(target)
        t = cart.canonical(target)
        if t >> 16 == start >> 16 and t > start:
            limit = t if limit is None else min(limit, t)
    return targets


STORES = {"sta", "stx", "sty", "stz", "mvn", "mvp"}
MAX_DEPTH = 3
MAX_WRITERS = 64
BUDGET = 1500           # window runs to resolve one jump


def store_index(result, mem, evaluator, preds, entries):
    """work RAM offset -> the instructions that may write it: stores (alone), block moves (with the window before
    them, which gives their addresses and length)."""
    index = {}
    for address, instruction in result.instructions.items():
        if instruction.mnemonic not in STORES:
            continue
        if instruction.mnemonic in ("mvn", "mvp"):
            chain, _ = window(result, preds, entries, address)
            choices = flag_choices(result, chain)
        else:
            chain, choices = [address], [{address: (instruction.m, instruction.x)}]
        for flags in choices:
            try:
                evaluator.run(mem, chain, flags, False)
            except Exception:           # noqa: BLE001
                continue
            for a in evaluator.addresses.values():
                offset = values.wram(a)
                if offset is not None:
                    index.setdefault(offset, set()).add(address)
            break
    return index


def ram_cells(cart, value):
    """The value's RAM bytes: ({symbol: work RAM offset}, {symbol: address Lin} for bytes read through an address
    that itself depends on RAM), or None when it holds an unknown that is no RAM byte (nor a register where a
    window starts)."""
    cells, inner, indexed = {}, {}, set()
    for s in value.terms:
        if s[0] == "ram":
            offset = values.wram(values.Lin(s[1]))
        elif s[0] == "tb":
            address = values.Lin(s[1][0], dict(s[1][1]))
            if any(k[0] in ("ram", "tb") for k in address.terms):
                inner[s] = address
                continue
            if address.is_const and cart.rom_offset(address.const) is not None:
                return None
            offset = values.wram(values.Lin(address.const, {k: c for k, c in address.terms.items()
                                                            if k[0] == "DB"}))
            if any(k[0] in ("X", "Y") for k in address.terms) and offset is not None:
                indexed.add(offset)
        elif s[0] in ("A", "X", "Y"):
            continue
        else:
            return None
        if offset is None:
            return None
        cells[s] = offset
    cells = Cells(cells)
    cells.indexed = indexed
    return cells, inner


class Cells(dict):
    """{symbol: work RAM offset}; .indexed: the offsets read through an index register (a table of slots)."""
    indexed = frozenset()


class Writers:
    """Resolves values made of RAM bytes from the code that writes them (see the module's notes)."""

    def __init__(self, cart, mem, evaluator, result, preds, entries, code):
        self.cart, self.mem, self.evaluator, self.result = cart, mem, evaluator, result
        self.preds, self.entries, self.code = preds, entries, code
        self.stores = None
        self.callers = None
        self.cache = {}
        self.budget = 0

    def run(self, chain, flags):
        """The evaluator on a window, within the budget; False when spent or the lift fails."""
        if self.budget <= 0:
            return False
        self.budget -= 1
        try:
            self.evaluator.run(self.mem, chain, flags, False)
        except Exception:               # noqa: BLE001
            return False
        return True

    def targets(self, target, bank):
        """Code addresses a jump with this target Lin may go to."""
        constants, tables = set(), []
        self.budget = BUDGET
        self.resolve(target, bank, 0, constants, tables)
        found = set(constants)
        for d, table_bank in tables:
            found.update(read_dispatch(self.cart, d, self.code, None, table_bank))
        return sorted(t for t in found if plausible(self.cart, t))

    def resolve(self, value, bank, depth, constants, tables):
        value = value.masked(24)
        key = (value.key(), bank)
        if key in self.cache:
            found_constants, found_tables = self.cache[key]
            constants.update(found_constants)
            tables.extend(found_tables)
            return
        mine_constants, mine_tables = set(), []
        self.cache[key] = (mine_constants, mine_tables)     # a value that leads back to itself adds nothing
        self.resolve_uncached(value, bank, depth, mine_constants, mine_tables)
        constants.update(mine_constants)
        tables.extend(mine_tables)

    def resolve_uncached(self, value, bank, depth, constants, tables):
        if value.is_const:
            constants.add(value.const)
            return
        if depth > MAX_DEPTH:
            return
        d = values.classify(value, False)
        if d is not None and d.table is None:
            constants.update(d.targets)
            return
        if d is not None and d.table is not None and not any(
                s[0] in ("ram", "A", "X", "Y") for s in value.terms):
            # a ROM table, or a RAM table (its bytes 'tb' at RAM addresses): a ROM one is read now
            address = next(iter(d.bytes_.values()))
            if address.is_const or all(k[0] in ("DB",) or k in dict(d.index or ()) for k in address.terms):
                base = values.substitute(address, d.index, 0, None, bank, stride=d.stride)
                if base is not None and self.cart.rom_offset(base) is not None:
                    tables.append((d, bank))
                    return
        cells = ram_cells(self.cart, value)
        if cells is None:
            return
        cells, inner = cells
        if inner:
            # bytes read through a pointer kept in RAM (a saved stack pointer, a pointer to a pointer): the
            # pointer's own bytes from their writers, once for all the bytes read through it
            pointer_cells = {}
            for address in inner.values():
                found = ram_cells(self.cart, address)
                if found is None or found[1]:
                    return
                pointer_cells.update(found[0])
            for written in self.writes(pointer_cells):
                replacements = {}
                for symbol, address in inner.items():
                    a = values.substitute_symbols(address, written).masked(24)
                    if not a.is_const:
                        break
                    replacements[symbol] = self.evaluator.read_constant(a.const, {})
                else:
                    self.resolve(values.substitute_symbols(value, replacements), bank, depth + 1, constants, tables)
            return
        if not cells:
            return
        for written in self.writes(cells):
            self.resolve(values.substitute_symbols(value, written), bank, depth + 1, constants, tables)

    def writes(self, cells):
        """For each window that writes all the cells ({symbol: work RAM offset}), {symbol: what it writes}; what
        a window writes from the registers it starts with is taken from each way into it."""
        if self.stores is None:
            self.stores = store_index(self.result, self.mem, self.evaluator, self.preds, self.entries)
        writers = set()
        for offset in cells.values():
            writers |= self.stores.get(offset, set())
        for store in sorted(writers)[:MAX_WRITERS]:
            chain, at_entry = window(self.result, self.preds, self.entries, store)
            for flags in flag_choices(self.result, chain):
                if not self.run(chain, flags):
                    continue
                written = {}
                indexed = getattr(cells, "indexed", ())
                for key, address in self.evaluator.addresses.items():
                    offset = values.wram(address)
                    if offset is None:
                        continue
                    if offset in indexed:
                        # (a byte read from a table of slots, through X or Y, is written there through an index
                        # too: a store to a fixed direct page byte is another table's (an object's, D its base:
                        # MMX2's 0181AF wrote an object's long pointer at "$31", not the task table at $32,X)
                        by = self.result.instructions.get(self.evaluator.stored_by.get(key))
                        mode = by.operand.mode if by is not None and by.operand is not None else ""
                        if by is not None and by.mnemonic not in ("mvn", "mvp") and "_x" not in mode \
                                and "_y" not in mode:
                            continue
                    written[offset] = self.evaluator.memory[key]
                if not all(offset in written for offset in cells.values()):
                    continue
                found = {s: written[o] for s, o in cells.items()}
                if any(k[0] in ("A", "X", "Y") for v in found.values() for k in v.terms):
                    yield from self.from_sources(found, chain, at_entry)
                else:
                    yield found
                break

    def from_sources(self, found, chain, at_entry):
        """What a window wrote from the registers it starts with (A, X, Y), with them taken from each path into
        where it starts: at a routine's entry, the calls to it and the jumps into it (JMP to a routine that ends
        with RTS: Mega Man X sets a task's code in A and calls, or jumps to, the same routine)."""
        if self.callers is None:
            self.callers = call_sites(self.result)
        sources = set(self.preds.get(chain[0], ()))
        if at_entry:
            sources |= set(self.callers.get(chain[0], ()))
        for source in sorted(sources)[:MAX_WRITERS]:
            source_chain, _ = window(self.result, self.preds, self.entries, source)
            for flags in flag_choices(self.result, source_chain):
                if not self.run(source_chain, flags):
                    continue
                replacements = {}
                for number, name in enumerate(("A", "X", "Y")):
                    replacements.update(values.register_bytes(name, self.evaluator.regs[number]))
                yield {s: values.substitute_symbols(v, replacements) for s, v in found.items()}
                break


def call_sites(result):
    """routine -> the calls to it (JSR, JSL with a known target)."""
    sites = {}
    for address, instruction in result.instructions.items():
        if instruction.flow == dis.FLOW_CALL and instruction.target is not None:
            sites.setdefault(instruction.target & 0x7FFFFF if (instruction.target >> 16) >= 0x80 else
                             instruction.target, set()).add(address)
    return sites


def with_flags(run_flags, instruction, targets):
    """Targets as (target, m, x): for RTI the M and X flags it pulled, when the window knew them; else None (the
    flags at the jump)."""
    m = x = None
    if instruction.mnemonic == "rti" and run_flags is not None:
        pulled_m, pulled_x = run_flags
        if pulled_m.is_const and pulled_x.is_const:
            m, x = bool(pulled_m.const), bool(pulled_x.const)
    return [(t, m, x) for t in targets]


def plausible(cart, target):
    """A target the ROM could hold code at: in the ROM, not starting with BRK, COP, STP or WDM, and not in unused
    ROM (four bytes of $FF or $00: a bank's fill)."""
    t = cart.canonical(target)
    if t is None or cart.read8(t) in BAD_FIRST_BYTES:
        return False
    first = {cart.read8((t & 0xFF0000) | ((t + i) & 0xFFFF)) for i in range(4)}
    return first not in ({0xFF}, {0x00})


def discover(cart, max_rounds=64, labels=frozenset(), data=frozenset()):
    mem = cartridge.Memory(cart)
    evaluator = values.Evaluator(cart, lambda a: cart.rom_offset(a) is not None)
    found = Discovery(None)
    tried = {}
    settled = False

    def rom_table(jump):
        """Whether the jump is JMP or JSR (table,X) with its table in the ROM: its entries are read from there."""
        instruction = found.result.instructions[jump]
        return instruction.operand.mode == "absolute_x_ind" and cart.canonical(
            (jump & 0xFF0000) | instruction.operand.value) is not None

    def table_only(jump, kind):
        """A ROM table's jump whose index the resolver did not follow: its entries, from the table alone."""
        if rom_table(jump) and again(jump, []):
            found.kinds[jump] = kind
            found.unresolved.pop(jump, None)
            return True
        return False

    def again(jump, targets):
        """Takes a jump's targets: added to those it had, or once settled, in their place; whether they changed."""
        instruction = found.result.instructions[jump]
        if rom_table(jump):
            # (JMP or JSR (table,X) in the ROM: no target past the table's end, where code starts or where one of
            # its own targets does; whatever the index's writers say it may be)
            allowed = table_entries(cart, (jump & 0xFF0000) | instruction.operand.value, code)   # (this round's)
            targets = [t for t in targets if cart.canonical(t[0]) in allowed]
            # and every entry up to that end: an index the code reads from RAM may take values whose writers the
            # resolver does not see (Mega Man X: 29 of a table's 70 entries)
            known = {cart.canonical(t[0]) for t in targets}
            targets += [(target, None, None) for target in sorted(allowed - known)]
        before = set(found.dispatch.get(jump, ()))
        after = set(targets) if settled else before | set(targets)
        if after == before:
            return False
        found.dispatch[jump] = sorted(after)
        return True

    for found.rounds in range(1, max_rounds + 1):
        result = analysis.analyze(mem, cart.entries(), cart.canonical, found.table_calls, labels, data,
                                  found.dispatch, frozenset(found.stack_slots))
        found.result = result
        code = result.code_bytes()
        preds = predecessors(result)
        entries = {key[0] for key in result.functions}
        changed = False
        slots = stack_slots(result, preds, cart.canonical)
        if slots - found.stack_slots:
            found.stack_slots |= slots
            changed = True
        writers = Writers(cart, mem, evaluator, result, preds, entries, code)
        candidates = list(result.indirect)
        candidates += [a for a, i in result.instructions.items()
                       if i.mnemonic in ("rts", "rtl", "rti") and a not in result.indirect]
        for jump in candidates:
            chain, at_entry = window(result, preds, entries, jump)
            signature = (tuple(chain), at_entry, len(code))
            if tried.get(jump) == signature:
                continue
            tried[jump] = signature
            instruction = result.instructions[jump]
            if instruction.flow == dis.FLOW_RETURN and not any(
                    result.instructions[a].mnemonic in ("pha", "phx", "phy", "pea", "per", "phk", "pei", "phd",
                                                        "tcs", "txs")
                    for a in chain[:-1]):
                continue
            switched = any(result.instructions[a].mnemonic in ("tcs", "txs") for a in chain[:-1])
            d, target, run_flags = None, None, None
            for flags in flag_choices(result, chain):
                try:
                    target = evaluator.run(mem, chain, flags, at_entry)
                    run_flags = evaluator.flags_after
                except Exception as error:      # noqa: BLE001 (a window the lift cannot take is left unresolved)
                    target = f"lift: {error}"
                    continue
                d = values.classify(target, at_entry)
                if d is not None:
                    break
            if d is None:
                if not isinstance(target, values.Lin) or (instruction.flow == dis.FLOW_RETURN and not switched):
                    if instruction.flow != dis.FLOW_RETURN:
                        found.unresolved[jump] = f"target {target!r}"
                        changed |= table_only(jump, "table")
                    continue
                targets = writers.targets(target, jump >> 16)
                if not targets:
                    if instruction.flow != dis.FLOW_RETURN:
                        found.unresolved[jump] = f"target {target!r}"
                        changed |= table_only(jump, "table")
                    continue
                targets = with_flags(run_flags, instruction, targets)
                if again(jump, targets):
                    found.kinds[jump] = "RAM pointer"
                    found.unresolved.pop(jump, None)
                    changed = True
                continue
            if d.inline and d.table is not None:
                routine = chain[0]
                if routine not in found.table_calls:
                    m, x = flags[jump]

                    def reader(following, d=d):
                        r = following - 1
                        ret = ((r & 0xFF), (r >> 8) & 0xFF, (following >> 16) & 0xFF)
                        return read_dispatch(cart, d, found.result.code_bytes(), ret, following >> 16)
                    reader.dispatch = d         # (the C's switch numbers its cases by entry: function.py)
                    found.table_calls[routine] = (reader, (m, x))
                    found.kinds[jump] = "table call"
                    found.unresolved.pop(jump, None)
                    changed = True
                continue
            if d.table is None:
                targets = d.targets
                kind = "constant"
            else:
                targets = read_dispatch(cart, d, code, None, jump >> 16)
                kind = "table"
                if not targets and (instruction.flow != dis.FLOW_RETURN or switched):   # in RAM: who writes it
                    targets = writers.targets(target, jump >> 16)
                    kind = "RAM pointer"
                    # (a value no code stores whole, made of a byte the analysis took from every writer: MMX2's
                    # $A1 + $200 * a byte gave $C2A1, the operand of the BEQ at $C2A0; code jumped to starts
                    # where no instruction found has its middle)
                    targets = [t for t in targets if cart.canonical(t) not in code.inside]
            if instruction.flow == dis.FLOW_RETURN:
                targets = [t for t in targets if plausible(cart, t)]
            targets = [t for t in targets if cart.canonical(t) is not None]
            if instruction.opcode in (0x6C, 0x7C, 0xFC, 0x60):
                # (JMP (a), JMP (a,X), JSR (a,X), RTS: a 16-bit address in the jump's own bank; a value read with
                # a bank (a task's entry stored as a word, read as a long) goes nowhere else: MMX2 008145)
                targets = [t for t in targets if cart.canonical(t) >> 16 == cart.canonical(jump) >> 16]
            targets = with_flags(run_flags, instruction, targets)
            if not targets:
                found.unresolved[jump] = f"{kind}: no target read"
                changed |= table_only(jump, "table")
                continue
            if again(jump, targets):
                found.kinds[jump] = kind
                found.unresolved.pop(jump, None)
                changed = True
        if not changed and settled:
            break
        if not changed:
            # (settled once: each jump's targets read again with all the code known, in place of what the rounds
            # gathered: a table's entries read before the code after it was found (an index past its end) go)
            settled = True
            for jump, kind in found.kinds.items():
                if kind in ("table", "RAM pointer"):     # (the targets read from memory: the others stay)
                    tried.pop(jump, None)
    return found

