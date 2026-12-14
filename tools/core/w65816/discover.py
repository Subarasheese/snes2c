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

from . import analysis, cartridge, lift, values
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
    scheduler_slots: set = field(default_factory=set)  # (mode, value) of the scheduler's own S (scheduler_slot)
    # returns used as jumps to an address their own code pushed, on the stack it had (no TCS or TXS before them)
    pushed_returns: set = field(default_factory=set)
    computed_returns: set = field(default_factory=set)     # (returns to an address read from RAM, pushed: no targets)
    # the canonical addresses of the entries of the ROM tables jumps were read through: no target is there
    table_bytes: set = field(default_factory=set)
    rounds: int = 0


LOCAL_STEPS = 4000     # instructions a save of S is followed for the load of it back (local_slot): International
# Superstar Soccer Deluxe's fills of buffers by pushes reach their LDA $04, TCS some thousand instructions on


def stack_slots(result, preds, canonical=None, mem=None, schedulers=None):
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
    kept = {slot for slot, loads in slots.items()
            if canonical is None or not local_slot(result, preds, canonical, slot, loads, mem)}
    scheduler = {slot for slot in kept if mem is not None and scheduler_slot(result, preds, slot, kept, mem)}
    if schedulers is not None:
        schedulers |= scheduler
    return kept - scheduler


SCHEDULER_STEPS = 12


def scheduler_slot(result, preds, slot, slots, mem):
    """Whether the slot holds the S of the code that switches threads, not a thread's: every store of S into it
    (TSC, STA slot) is followed, within a few instructions straight on, by a switch to another slot (LDA slot,
    TCS); the threads go back with LDA slot, TCS, and the scheduler goes on there with what it pushed (Goof
    Troop's 0080D4: TSC, STA $0025, LDA $0052,Y, TCS; its threads' LDA $0025, TCS at 008124 and 00816A). The
    stores and the loads are then the scheduler's own S, saved and given back, around a switch (nothing pushed or
    pulled between the store and the switch: the S it saves is the one it has at the switch, which the C's switch,
    a call, comes back with)."""
    mode, value = slot
    if mode not in ("absolute", "direct", "long"):
        return False
    stores = [address for address, instruction in result.instructions.items()
              if instruction.mnemonic == "sta" and instruction.operand.value == value
              and instruction.operand.mode in ("absolute", "direct", "long")
              and any(result.instructions.get(before) is not None and result.instructions[before].mnemonic == "tsc"
                      for before in preds.get(address, ()))]
    if not stores:
        return False
    for store in stores:
        instruction = result.instructions[store]
        m, x = instruction.m, instruction.x
        address, loaded, switches = next_of(instruction), None, False
        for _ in range(SCHEDULER_STEPS):
            if m is None or x is None:
                break
            step = result.instructions.get(address) or dis.decode(mem, address, m, x)
            if step.mnemonic == "lda" and (step.operand.mode, step.operand.value) in slots \
                    and step.operand.value != value:
                loaded = step
            elif step.mnemonic == "tcs":
                switches = loaded is not None
                break
            elif step.mnemonic in ("rep", "sep"):
                bits = step.operand.value
                m = (step.mnemonic == "sep") if bits & 0x20 else m
                x = (step.mnemonic == "sep") if bits & 0x10 else x
            if step.flow != dis.FLOW_NORMAL or step.mnemonic in ("plp", "xce", "sta", "txs") \
                    or step.mnemonic.startswith(("ph", "pl")) or step.mnemonic == "pea":
                break       # (nothing pushed or pulled between: the S saved is the S at the switch)
            address = next_of(step)
        if not switches:
            return False
    return True


def local_slot(result, preds, canonical, slot, loads, mem=None):
    """Whether every load of S from the slot ('loads', LDA before TCS) is one that code which stored S there (TSC,
    STA slot) reaches in its own function: by the instructions that follow it, stepping over calls, with no
    return, no other store into the slot and no jump through memory on the way. Only a slot at a fixed address
    (an indexed one is a thread's, of the one the index names). The code after the store is read from 'mem' where
    the analysis has not taken it, with the widths the store has and those SEP and REP set on the way: the
    analysis stops at a store into a slot, which it takes for a thread leaving (International Superstar Soccer
    Deluxe: TSC, STA $04 at 009585, S pointed at a buffer to fill it with pushes, LDA $04, TCS at 009111)."""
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
        widths = sorted(result.flags.get(store, ()), key=repr)
        m, x = widths[0] if widths else (None, None)
        pending, seen = [(next_of(result.instructions[store]), m, x)], set()
        while pending and len(seen) < LOCAL_STEPS:
            address, m, x = pending.pop()
            address = canonical(address)
            if address is None or address in seen:
                continue
            seen.add(address)
            instruction = result.instructions.get(address)
            if instruction is None and mem is not None and m is not None and x is not None:
                instruction = dis.decode(mem, address, m, x)
            if instruction is None:
                continue
            if address in loads:
                reached.add(address)
            if instruction.mnemonic == "sta" and (instruction.operand.mode, instruction.operand.value) == slot:
                continue
            if instruction.mnemonic in ("rep", "sep"):
                bits = instruction.operand.value
                m = (instruction.mnemonic == "sep") if bits & 0x20 else m
                x = (instruction.mnemonic == "sep") if bits & 0x10 else x
            elif instruction.mnemonic in ("plp", "xce", "rti"):
                m = x = None
            if instruction.flow in (dis.FLOW_NORMAL, dis.FLOW_CALL):
                pending.append((next_of(instruction), m, x))
            elif instruction.flow == dis.FLOW_BRANCH:
                pending += [(next_of(instruction), m, x), (instruction.target, m, x)]
            elif instruction.flow == dis.FLOW_JUMP and instruction.target is not None:
                pending.append((instruction.target, m, x))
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


PUSHES = ("pha", "phx", "phy", "pea", "per", "phk", "pei", "phd")


def return_window(result, preds, entries, jump):
    """window() for a return: where paths meet at it, the window of the first path that pushes, since the stack
    is as deep on every path there and so the return pulls on each of them what that one pushed (Turtles in
    Time's 03C629: LDA table,Y; PHA; ...; BEQ to the RTS, the other path going on through calls to the same
    RTS)."""
    before = preds.get(jump, ())
    if len(before) > 1:
        for previous in sorted(before):
            instruction = result.instructions.get(previous)
            if instruction is None or instruction.flow == dis.FLOW_CALL:
                continue
            chain, at_entry = window(result, preds, entries, previous)
            if len(chain) < values.MAX_WINDOW and any(result.instructions[a].mnemonic in PUSHES for a in chain):
                return chain + [jump], at_entry
    return window(result, preds, entries, jump)


def owner_banks(result, entry_banks):
    """{address: DB there}, for the instructions of the functions that are entered with a known data bank
    ('entry_banks') and have no instruction that changes it (PLB, MVN, MVP)."""
    banks = {}
    mixed = set()
    for key, nodes in result.bodies.items():
        bank = entry_banks.get(key[0])
        if bank is not None and any(result.instructions[address].mnemonic in ("plb", "mvn", "mvp")
                                    for address, _, _ in nodes if address in result.instructions):
            bank = None
        for address, _, _ in nodes:
            if bank is None or banks.setdefault(address, bank) != bank:
                mixed.add(address)
    return {address: bank for address, bank in banks.items() if address not in mixed}


def restores_own_stack(result, evaluator, mem, chain, flags, owners):
    """Whether the TCS or TXS last in a return's window puts back a stack pointer the function itself saved: S as
    the window found it (TSC ... TCS), or a RAM word that is written only right after a TSC or TSX, in the same
    function as the return (the other writes of that word in the same function, none). The return is then the function's own, not a jump: what comes before it pushed onto a
    stack pointed elsewhere for a while, to fill a buffer (International Superstar Soccer Deluxe: TSC; STA $00;
    LDA #$0383; TCS; PHA ...; LDA $00; TCS; RTL at 2490F5, and TSC; STA $04 at 009066 put back at 009111).
    A thread's stack pointer, saved by other code, is no such word."""
    places = [i for i, a in enumerate(chain[:-1]) if result.instructions[a].mnemonic in ("tcs", "txs")]
    if not places or places[-1] == 0:
        return False
    place = places[-1]
    try:
        evaluator.run(mem, chain[:place], flags, False)
    except Exception:                   # noqa: BLE001
        return False
    moved = evaluator.regs[lift_index("A" if result.instructions[chain[place]].mnemonic == "tcs" else "X")]
    if moved is None:
        return False
    if set(moved.terms) == {("S", "lo"), ("S", "hi")} and moved.terms[("S", "hi")] == 0x100:
        return True
    cells = {}
    for symbol, coefficient in moved.terms.items():
        if symbol[0] != "ram" or not isinstance(symbol[1], int) or coefficient not in (1, 0x100):
            return False
        cells[coefficient] = symbol[1]
    if moved.const or set(cells) != {1, 0x100} or cells[0x100] != cells[1] + 1:
        return False
    low = cells[1] & 0xFFFF
    mine = owners.get(chain[-1], set())
    writers = 0
    for address, instruction in result.instructions.items():
        if instruction.mnemonic not in STORES or instruction.operand.value is None:
            continue
        if not owners.get(address, set()) & mine:
            continue                    # (other code's use of the same cell: scratch bytes on the direct page)
        if instruction.operand.mode not in ("direct", "absolute", "direct_x", "absolute_x", "absolute_y",
                                            "long", "long_x") \
                or instruction.operand.value & 0xFFFF not in (low, low + 1, (low - 1) & 0xFFFF):
            continue
        previous = PREVIOUS.get(address)
        if previous is None or result.instructions[previous].mnemonic not in ("tsc", "tsx") \
                or instruction.operand.mode not in ("direct", "absolute") or instruction.operand.value & 0xFFFF != low:
            return False
        writers += 1
    return writers > 0


PREVIOUS = {}           # address -> the instruction just before it, where only one comes before (discover)


def lift_index(name):
    from . import lift
    return getattr(lift, name)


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


def read_dispatch(cart, d, code, ret=None, data_bank=None, origin=None, skip_unused=False, entries=None, bound=None):
    """The targets of a table Dispatch (see the module's notes). 'skip_unused': entries before the first that is
    no place in the ROM are skipped, as entries in code are (an index that never takes those values). 'entries':
    a set the canonical addresses of the entries read are added to. 'bound': with 'skip_unused', the address
    (16 bits) of the next table the same code reads: the table ends there, and an entry before it that is no place
    or the middle of an instruction is skipped wherever it is (parallel tables, some of whose entries the index
    never takes: Turtles in Time's $01:B8D7, read at 03C5D0 before $B901, its entries 6 to 8 small numbers and 9 a
    handler the game jumps to)."""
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
        if bound is not None and skip_unused and max(canon) & 0xFFFF >= bound:
            break
        if len(targets) >= MAX_ENTRIES:
            break
        if target & 0xFFFF == 0:
            continue                                # an unused slot
        if not plausible(cart, target):
            if skip_unused and not targets and skipped < SKIP_FIRST and cart.canonical(target) is None:
                skipped += 1
                start = None
                continue
            if skip_unused and bound is not None and cart.canonical(target) is None:
                continue
            break
        t = cart.canonical(target)
        if t in getattr(code, "inside", {}):
            if skip_unused and bound is not None:
                continue
            break                                   # (into the middle of an instruction: data past the table)
        targets.append(target)
        if entries is not None:
            entries.update(canon)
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


def nested_table(cart, mem, value):
    """The addresses a value read from a ROM table at an offset read from another ROM table may be: the inner
    table's entries in order, each the place of an address in the outer one, up to where the inner table's first
    entry points (the outer table's data follows it) or to an address that is no code (International Superstar
    Soccer Deluxe's 8CA850: LDA $8CBEB8,X; TAX; LDA $8C0000,X ... JML through what that read)."""
    if not value.terms or any(s[0] != "tb" for s in value.terms):
        return []
    outer, inner = {}, {}
    for s in value.terms:
        address = values.Lin(s[1][0], dict(s[1][1]))
        if not address.terms or any(k[0] != "tb" for k in address.terms):
            return []
        outer[s] = address
        for k in address.terms:
            inner[k] = values.Lin(k[1][0], dict(k[1][1]))
    index = {frozenset(a.terms.items()) for a in inner.values()}
    if len(index) != 1:
        return []
    (index,) = index
    if not index or any(k[0] not in ("ram", "A", "X", "Y") for k, _ in index):
        return []
    stride = min(c for _, c in index)
    if stride not in (1, 2, 3, 4) or any(cart.rom_offset(a.const) is None for a in inner.values()):
        return []
    base = min(a.const for a in inner.values())
    targets, bound = [], None
    for number in range(256):
        if bound is not None and (base + stride * number) & 0xFFFF >= bound:
            break
        replacements = {}
        for k, address in inner.items():
            at = address.const + stride * number
            if cart.rom_offset(at) is None:
                return targets
            replacements[k] = values.Lin(cart.read8(at))
        target = value.const
        for s, coefficient in value.terms.items():
            at = values.substitute_symbols(outer[s], replacements).masked(24)
            if not at.is_const or cart.rom_offset(at.const) is None:
                return targets
            target += coefficient * cart.read8(at.const)
            if at.const >> 16 == base >> 16 and at.const & 0xFFFF > base & 0xFFFF:
                bound = at.const & 0xFFFF if bound is None else min(bound, at.const & 0xFFFF)
        target &= 0xFFFFFF
        if not plausible(cart, target) or not runs_as_code(cart, mem, target):
            break
        targets.append(target)
    return targets


class Writers:
    """Resolves values made of RAM bytes from the code that writes them (see the module's notes)."""

    def __init__(self, cart, mem, evaluator, result, preds, entries, code, dispatch=None):
        self.cart, self.mem, self.evaluator, self.result = cart, mem, evaluator, result
        self.preds, self.entries, self.code = preds, entries, code
        self.dispatch = dispatch if dispatch is not None else {}
        self.stores = None
        self.callers = None
        self.successors = None
        self.cache = {}
        self.budget = 0
        self.jump, self.jump_chain = None, ()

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

    def targets(self, target, bank, jump=None, chain=(), at_entry=False):
        """Code addresses a jump with this target Lin may go to ('jump' and its window 'chain': for a pointer in
        the direct page the code it jumps to runs with, dp_writes)."""
        constants, tables = set(), []
        self.budget = BUDGET
        if (jump, tuple(chain)) != (self.jump, self.jump_chain):
            self.cache = {}
        self.jump, self.jump_chain = jump, tuple(chain)
        if chain and any(s[0] in ("A", "X", "Y") for s in target.terms):
            # (a pointer the window stores from a register and jumps through: the register, and the bytes the
            # window did not store, from each path into it (International Superstar Soccer Deluxe's 00B427,
            # STA $142C after paths meet, then JML ($142C)))
            for found in self.from_sources({None: target}, list(chain), at_entry, {}, jump):
                self.resolve(found[None], bank, 0, constants, tables)
        else:
            self.resolve(target, bank, 0, constants, tables)
        found = set(constants)
        for d, table_bank in tables:
            found.update(read_dispatch(self.cart, d, self.code, None, table_bank))
        # (a code address as the program names it: a fast ROM's banks $80-$FF as their mirrors $00-$7F
        # (International Superstar Soccer Deluxe's tasks, their banks stored as $85))
        return sorted({self.cart.canonical(t) for t in found if plausible(self.cart, t)})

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
        if any(s[0] == "dp" for s in value.terms):
            for written in self.dp_writes(value):
                self.resolve(values.substitute_symbols(value, written), bank, depth + 1, constants, tables)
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
        nested = nested_table(self.cart, self.mem, value)
        if nested:
            constants.update(nested)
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
                found = {s: written[o] for s, o in cells.items() if o in written}
                from_registers = any(k[0] in ("A", "X", "Y") for v in found.values() for k in v.terms)
                if len(found) < len(cells) and not (found and from_registers):
                    continue
                if at_entry and len(found) == len(cells) and any(on_stack(s) for v in found.values() for s in v.terms):
                    # (bytes read from the stack at the routine's entry: its return address, or past it, the
                    # bytes its callers' calls pushed or found there; from each call to it)
                    yield from self.through_calls(found, chain, 0)
                    break
                if from_registers:
                    # (the bytes it did not write may come from the windows before it, which set the registers:
                    # a jump's pointer whose low word is stored after paths meet, its bank on each path before
                    # (International Superstar Soccer Deluxe's 00B427 and 00B40B or 00B421))
                    yield from self.from_sources(found, chain, at_entry, cells, store)
                else:
                    yield found
                break

    def through_calls(self, found, chain, depth):
        """What a window that starts at a routine's entry wrote from the stack it found there (on_stack()), with
        those bytes taken from each call to the routine: the return address the call pushed, and past it what the
        caller's own window had there, up to MAX_CALLERS_DEEP callers up. A routine that reads its caller's return
        address and stores it plus two is how a script sleeps: it goes on after the call's two bytes when the
        address is jumped to (International Superstar Soccer Deluxe's 05865A, LDA 3,S; INA; INA; STA $1446,
        called by 058670, whose callers' code after them runs only from there)."""
        if self.callers is None:
            self.callers = call_sites(self.result)
        for site in sorted(self.callers.get(chain[0], ()))[:MAX_WRITERS]:
            if self.result.instructions[site].mnemonic not in ("jsr", "jsl"):
                continue
            source_chain, source_entry = window(self.result, self.preds, self.entries, site)
            for flags in flag_choices(self.result, source_chain):
                if not self.run(source_chain, flags):
                    continue
                s = self.evaluator.regs[lift.S]         # (where the callee starts: past the return address)
                memory = self.evaluator.memory
                replacements = {}
                for v in found.values():
                    for symbol in v.terms:
                        if symbol[0] == "ret":
                            offset = 1 + symbol[1]
                        elif on_stack(symbol):
                            const, terms = symbol[1]
                            offset = const
                        else:
                            continue
                        # (S plus a small step either way, as the evaluator keys the stack's bytes: the step
                        # wrapped in 24 bits)
                        step = ((s.const + offset + 0x800000) & 0xFFFFFF) - 0x800000
                        step = ((step + 0x8000) & 0xFFFF) - 0x8000
                        address = values.Lin(step, {k: v for k, v in s.terms.items()}).masked(24)
                        known = memory.get(address.key())
                        replacements[symbol] = known if known is not None else values.Lin(0, {("tb", address.key()): 1})
                complete = {key: values.substitute_symbols(v, replacements) for key, v in found.items()}
                if source_entry and depth + 1 < MAX_CALLERS_DEEP and any(
                        on_stack(symbol) for v in complete.values() for symbol in v.terms):
                    yield from self.through_calls(complete, source_chain, depth + 1)
                else:
                    yield complete
                break

    def from_sources(self, found, chain, at_entry, cells=None, store=None):
        """What a window wrote from the registers it starts with (A, X, Y), with them taken from each path into
        where it starts: at a routine's entry, the calls to it and the jumps into it (JMP to a routine that ends
        with RTS: Mega Man X sets a task's code in A and calls, or jumps to, the same routine). With 'cells', the
        bytes the window did not write are taken from what each of those windows wrote; 'store', the store that
        wrote the others."""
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
                complete = {s: values.substitute_symbols(v, replacements) for s, v in found.items()}
                if cells is not None:
                    before = {}
                    for key, address in self.evaluator.addresses.items():
                        offset = values.wram(address)
                        if offset is not None:
                            before[offset] = self.evaluator.memory[key]
                    for s, offset in cells.items():
                        if s not in complete and offset in before:
                            complete[s] = before[offset]
                    if len(complete) < len(cells) + (None in complete):
                        continue
                    # (and the RAM bytes they read that the window before wrote)
                    written = {}
                    for v in complete.values():
                        for k in v.terms:
                            if k[0] == "ram" and values.wram(values.Lin(k[1])) in before:
                                written[k] = before[values.wram(values.Lin(k[1]))]
                    complete = {s: values.substitute_symbols(v, written) for s, v in complete.items()}
                    complete = self.in_direct_page(complete, source_chain, store)
                yield complete
                break

    def in_direct_page(self, found, chain, store):
        """Bytes a window read from the direct page it set (PLD, TCD) and that the jump's own window stores as
        its pointer, with D as it is at the jump, as ("dp", offset): the jump goes to code that runs with that D,
        which writes the pointer there (dp_writes). International Superstar Soccer Deluxe's task scheduler at
        00B402 takes each task's D (PLD), reads its resume address at $38 and $3A, and jumps to it at 00B42A;
        the task stores the next one there (LDA #next; STA $38; RTL)."""
        sets_d = ("tcd", "pld")
        if store not in self.jump_chain or not any(self.result.instructions[a].mnemonic in sets_d for a in chain):
            return found
        if any(self.result.instructions[a].mnemonic in sets_d for a in self.jump_chain):
            return found
        d = self.evaluator.regs[lift.D]
        replacements = {}
        for value in found.values():
            for s in value.terms:
                if s[0] == "ram":
                    address = values.Lin(s[1])
                elif s[0] == "tb":
                    address = values.Lin(s[1][0], dict(s[1][1]))
                else:
                    continue
                offset = address + d.scale(-1)
                if offset.is_const and 0 <= offset.const < 0x100:
                    replacements[s] = values.sym("dp", offset.const)
        if not replacements:
            return found
        return {s: values.substitute_symbols(v, replacements) for s, v in found.items()}

    def dp_writes(self, value):
        """For a pointer in the direct page of the code a jump goes to (in_direct_page): what that code stores
        there, and the routines it calls, from each target the jump has, up to where it changes D, a byte it does
        not store keeping the
        target's own (a task that stores its next step's address alone goes on in its own bank); and what code
        anywhere stores whole through an index at those offsets, a direct page given as X or Y (a task made by
        storing its first step's address in its block: International Superstar Soccer Deluxe's A4D4A3,
        TYA; STA $0038,X; PLA; STA $003A,X, called with the address in A and its bank in X)."""
        if any(s[0] != "dp" for s in value.terms):
            return
        cells = {s: s[1] for s in value.terms}
        if self.successors is None:
            self.successors = {}
            for address, before in self.preds.items():
                for previous in before:
                    self.successors.setdefault(previous, set()).add(address)
        stores = {}             # store -> (the code it is in, the target whose bytes it keeps, or None)
        for target in sorted({t[0] for t in self.dispatch.get(self.jump, ())}):
            reached, work = set(), [self.cart.canonical(target)]
            while work:
                address = work.pop()
                instruction = self.result.instructions.get(address)
                if address in reached or instruction is None or instruction.mnemonic in ("tcd", "pld", "xce"):
                    continue
                reached.add(address)
                if instruction.flow == dis.FLOW_CALL:
                    # (on into the routine it calls, which runs with the same D: a task's routines that store its
                    # next step, International Superstar Soccer Deluxe's 858670)
                    work.append(address + instruction.length)
                    if instruction.target is not None and self.cart.canonical(instruction.target) is not None:
                        work.append(self.cart.canonical(instruction.target))
                elif instruction.flow != dis.FLOW_RETURN:
                    work.extend(self.successors.get(address, ()))
            for address in reached:
                instruction = self.result.instructions[address]
                if instruction.mnemonic in STORES and instruction.operand is not None \
                        and instruction.operand.mode == "direct" and instruction.operand.value in cells.values():
                    stores.setdefault(address, (reached, target))
        for address, instruction in self.result.instructions.items():
            if instruction.mnemonic in STORES and instruction.operand is not None \
                    and instruction.operand.mode in ("absolute_x", "absolute_y") \
                    and instruction.operand.value in cells.values():
                stores.setdefault(address, (None, None))
        later = []
        for address in sorted(stores)[:MAX_WRITERS]:
            reached, target = stores[address]
            chain, at_entry = window(self.result, self.preds, self.entries, address)
            if reached is not None:
                while chain and chain[0] not in reached:
                    chain, at_entry = chain[1:], False
            for flags in flag_choices(self.result, chain):
                if not self.run(chain, flags):
                    continue
                written = {}
                for key, a in self.evaluator.addresses.items():
                    by = self.result.instructions.get(self.evaluator.stored_by.get(key))
                    if by is None or by.operand is None or by.mnemonic not in STORES:
                        continue
                    if reached is not None and by.operand.mode == "direct" and a.is_const:
                        offset = a.const
                    elif reached is None and by.operand.mode in ("absolute_x", "absolute_y"):
                        # (the byte's place in the store: the address less the store's own first byte's)
                        first = [b for k, b in self.evaluator.addresses.items()
                                 if self.evaluator.stored_by.get(k) == self.evaluator.stored_by.get(key)]
                        low = min(b.const for b in first)
                        offset = by.operand.value + a.const - low
                    else:
                        continue
                    if offset in cells.values():
                        written[offset] = self.evaluator.memory[key]
                found = {s: written[o] for s, o in cells.items() if o in written}
                if target is not None:
                    for s, coefficient in value.terms.items():
                        if s not in found and coefficient in (1, 0x100, 0x10000):
                            found[s] = values.Lin((target >> (coefficient.bit_length() - 1)) & 0xFF)
                if len(found) < len(cells):
                    break
                if any(k[0] in ("A", "X", "Y") for v in found.values() for k in v.terms):
                    later.append((found, chain, at_entry))
                elif all(v.is_const for v in found.values()):
                    yield found
                else:
                    later.append((found, None, None))
                break
        # (the values that need more than the window, after all those it gives whole: the windows they lead to
        # may spend the budget (a task resumed where a routine two calls down saved its return address,
        # International Superstar Soccer Deluxe's 85865A, LDA $3,S))
        for found, chain, at_entry in later:
            if chain is None:
                yield found
            else:
                yield from self.from_sources(found, chain, at_entry)


MAX_CALLERS_DEEP = 4     # (Writers.through_calls: callers up from a routine that reads the stack it found)


def on_stack(symbol):
    """Whether a Values symbol is a byte of the stack a window found at a routine's entry: its return address
    ("ret"), or a byte read past it, at S plus a constant."""
    if symbol[0] == "ret":
        return True
    if symbol[0] != "tb":
        return False
    terms = dict(symbol[1][1])
    return bool(terms) and terms == values.word("S").terms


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


PULLS = {"pla", "plb", "pld", "plp", "plx", "ply", "rts", "rtl", "rti", "tcs", "txs"}


def ram_code_targets(target, mem):
    """The targets of a jump into the code the game ran in work RAM (cartridge.RAM_CODE) at a place no analysis
    follows: 'target', a value in bank $7E or $7F plus unknowns, any instruction that ran in that bank, under the
    widths it ran with, up to the first that pulls from the stack or sets S in each run of code (an entry past it
    would leave what the jump's code pushed: Turtles in Time's 0091FC, an RTL to an address it pushed, into a run of
    129 stores it enters part way, which ends with PLB, RTL); none without that code, or for a target with no bank of
    work RAM."""
    ram_code = cartridge.RAM_CODE
    if ram_code is None or not isinstance(target, values.Lin) or target.is_const:
        return []
    bank = (target.const >> 16) & 0xFF
    if bank not in (0x7E, 0x7F) or any(abs(c) >= 0x10000 for c in target.terms.values()):
        return []
    base = (bank - 0x7E) << 16
    ran = sorted((0x7E0000 + offset, m, x) for offset, m, x in ram_code.ran
                 if offset >> 16 == base >> 16 and offset in ram_code.starts)
    targets, stopped, previous = [], False, None
    for address, m, x in ran:
        if previous is not None and address - previous > 8:
            stopped = False         # (another run of code)
        previous = address
        if stopped:
            continue
        try:
            mnemonic = dis.decode(mem, address, m, x).mnemonic
        except LookupError:
            stopped = True
            continue
        if mnemonic in PULLS:
            stopped = True
            continue
        targets.append((address, m, x))
    return targets


def plausible(cart, target):
    """A target the ROM could hold code at: in the ROM, not starting with BRK, COP, STP or WDM, and not in unused
    ROM (four bytes of $FF or $00: a bank's fill)."""
    t = cart.canonical(target)
    if t is None or cart.read8(t) in BAD_FIRST_BYTES:
        return False
    first = {cart.read8((t & 0xFF0000) | ((t + i) & 0xFFFF)) for i in range(4)}
    return first not in ({0xFF}, {0x00})


MAX_RUN = 4096          # instructions read from a target before it is taken for data


def runs_as_code(cart, mem, target, m=None, x=None):
    """Whether a target read from memory (a table's entry, a RAM pointer's value) reads as code up to its first
    jump or return, under one setting of the widths that is not known ('m', 'x': None): no BRK, COP, STP or WDM
    and no end of the bank on the way (SEP and REP change the widths as it goes). Almost any byte is an
    instruction of the 65816, but those four seldom are in code and often are in data: graphics and tables read
    as long runs of code that the rounds then take further, each round finding more (International Superstar
    Soccer Deluxe: from round 9 on, 20000 instructions a round, from RAM pointers whose writers store other
    things in the same bytes)."""
    start = cart.canonical(target)
    if start is None:
        return True                     # (code in work RAM: the reference saw it run)
    for guess_m in ((m,) if m is not None else (True, False)):
        for guess_x in ((x,) if x is not None else (True, False)):
            address, wide_m, wide_x = start, guess_m, guess_x
            for _ in range(MAX_RUN):
                if cart.canonical(address) is None:
                    break
                instruction = dis.decode(mem, address, wide_m, wide_x)
                if instruction.flow in (dis.FLOW_TRAP, dis.FLOW_HALT, dis.FLOW_INVALID) \
                        or instruction.mnemonic == "wdm":
                    break
                if instruction.flow in (dis.FLOW_JUMP, dis.FLOW_RETURN):
                    return True
                if instruction.mnemonic in ("rep", "sep"):
                    bits = instruction.operand.value
                    if bits & 0x20:
                        wide_m = instruction.mnemonic == "sep"
                    if bits & 0x10:
                        wide_x = instruction.mnemonic == "sep"
                following = address + instruction.length
                if following >> 16 != address >> 16:
                    break                   # (past the end of the bank)
                address = following
    return False


def discover(cart, max_rounds=64, labels=frozenset(), data=frozenset(), entry_banks=None):
    """What the program's code is (see the module's notes). 'entry_banks': {function entry: DB}, the data bank a
    function is called with where the decompiler's banks pass knows it, for its tables read through DB."""
    entry_banks = entry_banks or {}
    mem = cartridge.Memory(cart)
    evaluator = values.Evaluator(cart, lambda a: cart.rom_offset(a) is not None)
    found = Discovery(None)
    tried = {}
    settled = False
    settled_targets = {}
    slot_history = set()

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

    def again(jump, targets, pointer=False, partial=False):
        """Takes a jump's targets: added to those it had, or once settled, in their place; whether they changed.
        'pointer': targets that writers of a RAM pointer give, not read from a table; 'partial': targets found
        before the writers' budget ran out, which are added to those it had even once settled."""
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
        # (no target of a RAM pointer inside a table jumps were read through, whose bytes read as code that runs on
        # into what follows the table: Turtles in Time's RAM pointer at 05F4F5, one of whose writers' values is
        # 05EEBE, inside the table of the jump at 05EEA9. A table's own entry may be there: a table read on past its
        # end takes the code after it for entries (Mega Man X2's three call tables from $03:8D88, code at 038D9C))
        targets = [t for t in targets if runs_as_code(cart, mem, *t)
                   and not (pointer and cart.canonical(t[0]) in found.table_bytes)]
        before = set(found.dispatch.get(jump, ()))
        after = set(targets) if settled and not partial else before | set(targets)
        if settled:
            # (a jump whose targets come back to a set they had once settled goes round: the targets of one jump
            # make code of another's table, which cuts that table short, and so on; it keeps all of them
            # (Turtles in Time's 058013 and 05EEA9, their tables decoded from a RAM pointer's targets at 05F4F5))
            history = settled_targets.setdefault(jump, [])
            if frozenset(after) in history:
                after = before | after
            history.append(frozenset(after))
        if after == before:
            return False
        found.dispatch[jump] = sorted(after)
        return True

    for found.rounds in range(1, max_rounds + 1):
        result = analysis.analyze(mem, cart.entries(), cart.canonical, found.table_calls, labels, data,
                                  found.dispatch, frozenset(found.stack_slots), frozenset(found.scheduler_slots))
        found.result = result
        code = result.code_bytes()
        preds = predecessors(result)
        entries = {key[0] for key in result.functions}
        changed = False
        schedulers = set()
        slots = stack_slots(result, preds, cart.canonical, mem, schedulers)
        if schedulers - found.scheduler_slots:
            found.scheduler_slots |= schedulers
            changed = True
        if slots != found.stack_slots:
            # (in place of the last round's: a slot that more code shows to be a function's own goes, and the
            # analysis then follows the code after the store into it; a set of slots that comes back keeps all)
            if frozenset(slots) in slot_history:
                slots = slots | found.stack_slots
            slot_history.add(frozenset(slots))
            if slots != found.stack_slots:
                found.stack_slots = set(slots)
                changed = True
        writers = Writers(cart, mem, evaluator, result, preds, entries, code, found.dispatch)
        candidates = list(result.indirect)
        candidates += [a for a, i in result.instructions.items()
                       if i.mnemonic in ("rts", "rtl", "rti") and a not in result.indirect]
        banks_at = owner_banks(result, entry_banks) if entry_banks else {}
        owners = {}
        for key, nodes in result.bodies.items():
            for address, _, _ in nodes:
                owners.setdefault(address, set()).add(key[0])
        PREVIOUS.clear()
        PREVIOUS.update({address: next(iter(before)) for address, before in preds.items() if len(before) == 1})
        for jump in candidates:
            if result.instructions[jump].flow == dis.FLOW_RETURN:
                chain, at_entry = return_window(result, preds, entries, jump)
            else:
                chain, at_entry = window(result, preds, entries, jump)
            signature = (tuple(chain), at_entry, len(code))
            if tried.get(jump) == signature:
                continue
            tried[jump] = signature
            instruction = result.instructions[jump]
            # (what a long call made by hand pushed before its jump is that call's return address, which its target
            # pulled: no address for a return after it, analysis.analyze hand_calls)
            own = chain[:-1]
            for position, address in enumerate(own):
                if address in result.hand_calls:
                    own = own[position + 1:]
            if instruction.flow == dis.FLOW_RETURN and not any(
                    result.instructions[a].mnemonic in PUSHES + ("tcs", "txs") for a in own):
                continue
            switched = any(result.instructions[a].mnemonic in ("tcs", "txs") for a in chain[:-1])
            if switched and instruction.flow == dis.FLOW_RETURN and restores_own_stack(
                    result, evaluator, mem, chain, next(iter(flag_choices(result, chain))), owners):
                found.pushed_returns.discard(jump)
                continue
            if instruction.flow == dis.FLOW_RETURN:
                if switched:
                    found.pushed_returns.discard(jump)
                else:
                    found.pushed_returns.add(jump)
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
            into_ram = ram_code_targets(target, mem) if d is None and (
                instruction.flow != dis.FLOW_RETURN or not switched) else []
            if into_ram:
                # (a jump into the code in work RAM, entered where the value says: each of its instructions a case)
                if again(jump, into_ram):
                    found.kinds[jump] = "into code in work RAM"
                    found.unresolved.pop(jump, None)
                    changed = True
                continue
            found.computed_returns.discard(jump)
            if d is None:
                if not isinstance(target, values.Lin) or (instruction.flow == dis.FLOW_RETURN and not switched):
                    if instruction.flow == dis.FLOW_RETURN and isinstance(target, values.Lin) \
                            and jump in found.pushed_returns and target.terms \
                            and not any(s[0] == "S" or on_stack(s) for s in target.terms):
                        # (a return to an address the code pushed from what it read, its own return address pulled
                        # before: PLX; DEA; PHA; RTS with A read from RAM. Its caller goes on there, which the C
                        # runs on the core (w65816/function.py; International Superstar Soccer Deluxe's 04FC6A))
                        found.computed_returns.add(jump)
                    if instruction.flow != dis.FLOW_RETURN:
                        found.unresolved[jump] = f"target {target!r}"
                        changed |= table_only(jump, "table")
                    continue
                targets = writers.targets(target, jump >> 16, jump, chain, at_entry)
                # (as for a table's RAM pointer below: no target in the middle of an instruction found (Turtles in
                # Time's 05F4F5, whose writers' values include 05C020, inside the STA at 05C01F))
                targets = [t for t in targets if cart.canonical(t) not in code.inside]
                if not targets:
                    if instruction.flow != dis.FLOW_RETURN:
                        found.unresolved[jump] = f"target {target!r}"
                        changed |= table_only(jump, "table")
                    continue
                targets = with_flags(run_flags, instruction, targets)
                if again(jump, targets, pointer=True, partial=writers.budget <= 0):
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
                targets = read_dispatch(cart, d, code, None, jump >> 16, entries=found.table_bytes)
                kind = "table"
                if not targets and any(("DB",) in address.terms for address in d.bytes_.values()) \
                        and not any(result.instructions[a].mnemonic in ("plb", "mvn", "mvp") for a in chain):
                    # (a table read through DB, which the code's bank holds no targets in: the bank the
                    # function is called with, which the decompiler's banks pass found (decompile_65816.py
                    # prepare: Turtles in Time's 038187, LDA table,Y; PHA; RTS, called with DB 1 in bank 3);
                    # past the function's entry, where nothing in the function changes DB (its 03C629, in
                    # one of the handlers 038187 jumps to))
                    bank = entry_banks.get(chain[0]) if at_entry else banks_at.get(chain[0])
                    if bank is not None and bank != jump >> 16:
                        base = min(address.const for address in d.bytes_.values()) & 0xFFFF
                        later = sorted(result.instructions[a].operand.value for a in chain
                                       if result.instructions[a].operand.mode in ("absolute_x", "absolute_y")
                                       and result.instructions[a].operand.value is not None
                                       and result.instructions[a].operand.value > base)
                        targets = read_dispatch(cart, d, code, None, bank, skip_unused=True,
                                                entries=found.table_bytes, bound=later[0] if later else None)
                if not targets and (instruction.flow != dis.FLOW_RETURN or switched):   # in RAM: who writes it
                    targets = writers.targets(target, jump >> 16, jump, chain, at_entry)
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
            if again(jump, targets, pointer=kind == "RAM pointer", partial=kind == "RAM pointer" and writers.budget <= 0):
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

