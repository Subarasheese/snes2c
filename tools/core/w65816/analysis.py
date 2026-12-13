"""
Name:        analysis.py
Description: static analysis of a 65816 program: the code reachable from its entry points, with the M and X
             flags known at every instruction

Recursive descent from entry points (the vectors, symbols), without traces. An instruction's length depends on
the M and X flags, so the analysis follows them along every path:
- REP and SEP clear and set them; XCE after CLC enters native mode with M and X as they were, after SEC enters
  emulation mode, which forces both to 8 bits (the carry is tracked for this);
- PHP saves them on a stack the state carries, PLP takes them back (unknown if the PHP was not seen);
- a call is analysed once per entry state (its target and the flags it is called with), and records the flags
  it returns with (RTS, RTL); the code after the call is followed with each of those. A routine that never
  returns (it pops its return address to read the bytes after the call as a table, or loops forever) leaves
  the code after its calls unfollowed: those bytes are usually data.
The Z flag after a load of an immediate and the carry after CLC, SEC, REP and SEP are tracked too, so that a
branch they decide (LDX #0 then BEQ, SEC then BCS) is followed only where it goes: the bytes after an
always-taken branch are often data.
A flag can be unknown (None): at an interrupt's entry, after PLP of an unseen PHP. An instruction whose length
depends on an unknown flag (an immediate) stops the path, and the stop is recorded.

Table calls: a routine that pops its return address and jumps through a table of addresses placed right after
the call (Nintendo's ExecutePtr and ExecutePtrLong in Super Mario World: JSL, then 16- or 24-bit entries, the
index in A) is given in 'table_calls' as {address: (entry size, (m, x) at the targets)}. A call to it reads the
table instead of entering the routine; each entry is followed in the caller's function (the routine dropped
the return address, so the target's RTS returns to the caller's caller). A 16-bit entry is in the caller's
bank. The table has at most 256 entries; a null entry is an unused slot and is skipped; it ends at the first
other entry outside the program ROM, or where the
code after it starts: the lowest target past the table's start (code that follows a table is usually one of
its entries), or an address already decoded as an instruction. A jump to such a routine made into a long call by
hand (PHK, PER to the jump's last byte, JML) is a table call too, its table after the jump.

What symbols.txt says bounds this: 'labels' (every labelled address) ends a table call's table, as a table
does not run into a label, and 'data' (the data labels) are never decoded as code: a branch, jump, call or
table entry that lands on one is recorded (Result.refused) and not followed (Super Mario World's table of
sprite routines points one unused sprite at a data table).

A path that reaches four bytes of $FF (SBC $FFFFFF,X: a bank's unused fill, never code) stops there.

Jumps through memory (JMP (abs), JMP (abs,x), JML [abs], JSR (abs,x)) have no target here: they are recorded
for the game's profile and later passes (jump tables) to resolve. Calls into RAM (code built at run time) are
recorded and assumed to keep the flags.

The memory is the CPU's 24-bit space (disassembler.FlatMemory or any object with read8); 'canonical' maps an
address to the one the analysis keys it by (a LoROM game's fast mirror $80-$FF onto $00-$7F) or None when it is
not in the program ROM.
"""
from collections import deque
from dataclasses import dataclass, field
from typing import NamedTuple

from . import disassembler as dis

MAX_SAVED = 8


class State(NamedTuple):
    m: object           # True (8 bits), False (16 bits), None (unknown)
    x: object
    carry: object       # True, False, None: what CLC, SEC, REP and SEP say, for XCE, BCC and BCS
    saved: tuple = ()   # (m, x) pairs PHP pushed, innermost last
    zero: object = None  # True, False, None: the Z flag after a load of an immediate, for BEQ and BNE
    stack_read: bool = False    # the instruction before was TSC (A holds S): a store now saves the stack
    slot_read: bool = False     # the instruction before loaded A from a thread's stack slot: TCS now switches
    past: bool = False  # a PLP took flags no PHP of this code saved: the code pulls its callers' frame (a non-local
                        # exit, PLX PLX JMP into the caller's caller's epilogue), and its return is not to its caller


# Instructions that leave the Z flag as it is
KEEPS_ZERO = {"sta", "stx", "sty", "stz", "clc", "sec", "cli", "sei", "cld", "sed", "clv", "php", "pha", "phx",
              "phy", "phb", "phd", "phk", "pea", "pei", "per", "nop", "xce", "wai", "txs", "tcs", "mvn", "mvp",
              "wdm"}
# The branches a known flag decides: mnemonic -> (flag, value that takes the branch)
DECIDED = {"beq": ("zero", True), "bne": ("zero", False), "bcs": ("carry", True), "bcc": ("carry", False)}


@dataclass
class Result:
    instructions: dict = field(default_factory=dict)   # address -> Instruction (first decode)
    flags: dict = field(default_factory=dict)          # address -> set of (m, x) it was decoded under
    conflicts: list = field(default_factory=list)      # (address, lengths): one address, several lengths
    stops: dict = field(default_factory=dict)          # address -> why a path stopped there
    indirect: dict = field(default_factory=dict)       # address -> Instruction: jumps and calls through memory
    external: dict = field(default_factory=dict)       # address -> target outside the program ROM
    exits: dict = field(default_factory=dict)          # (entry, m, x) -> set of (m, x) it returns with
    exit_carry: dict = field(default_factory=dict)     # ((entry, m, x), (m, x)) -> the carry each of those returns
                                                       # leaves (CLC RTL), None where they differ or do not say
    unreturned: dict = field(default_factory=dict)     # call address -> callee key that never returned
    functions: set = field(default_factory=set)        # (entry, m, x)
    tables: dict = field(default_factory=dict)         # table address -> list of targets (table calls)
    refused: dict = field(default_factory=dict)        # address -> data label it would have gone to
    came_from: dict = field(default_factory=dict)      # (address, m, x) -> the instruction it was first reached
                                                       # from (None for an entry point)
    successors: dict = field(default_factory=dict)     # address -> addresses that follow it in its function (a
                                                       # call: the instruction after it)
    states: dict = field(default_factory=dict)         # address -> set of State it was reached with
    bodies: dict = field(default_factory=dict)         # function key -> {(address, m, x)}: its instructions, with
                                                       # the flags each runs under in it
    edges: dict = field(default_factory=dict)          # function key -> {(address, m, x): {(address, m, x)}}: what
                                                       # follows each in that function (a call: what follows it)
    suspends: dict = field(default_factory=dict)       # address of a store that saves a thread's S (a yield) ->
                                                       # (address, m, x) of what follows it: the scheduler's code
    resumes: set = field(default_factory=set)          # addresses of the code after a switch that pulls and returns
    thread_switches: set = field(default_factory=set)  # addresses of TCS that load a thread's saved S
    thread_starts: set = field(default_factory=set)    # (address, m, x) after a switch that starts a thread: its
                                                       # first code, a function of its own

    def code_bytes(self):
        """The bytes the instructions found cover; .starts: those an instruction starts at; .inside: those inside
        an instruction (not its first byte; BIT's operand left out, a skip's)."""
        covered = CodeBytes()
        covered.inside = {}
        for address, instruction in self.instructions.items():
            for i in range(instruction.length):
                byte = (address & 0xFF0000) | ((address + i) & 0xFFFF)
                covered.add(byte)
                if i and instruction.mnemonic != "bit":     # (BIT as a skip: its operand is code on purpose)
                    covered.inside[byte] = address
        covered.starts = set(self.instructions)
        return covered


class CodeBytes(set):
    starts = frozenset()
    inside = {}


def _effect(instruction, state):
    """The state after a normal instruction."""
    name = instruction.mnemonic
    m, x, carry, saved, zero = state[:5]
    past = state.past
    if name in ("lda", "ldx", "ldy") and instruction.operand.mode == "immediate":
        zero = instruction.operand.value == 0
    elif name in ("rep", "sep"):
        if instruction.operand.value & 0x02:
            zero = name == "sep"
    elif name not in KEEPS_ZERO:
        zero = None
    if name == "rep":
        value = instruction.operand.value
        m = False if value & 0x20 else m
        x = False if value & 0x10 else x
        carry = False if value & 0x01 else carry
    elif name == "sep":
        value = instruction.operand.value
        m = True if value & 0x20 else m
        x = True if value & 0x10 else x
        carry = True if value & 0x01 else carry
    elif name == "clc":
        carry = False
    elif name == "sec":
        carry = True
    elif name == "xce":
        if carry is True:
            m = x = True            # emulation mode
        elif carry is None:
            m = x = None
        carry = None                # the carry takes the old E bit
    elif name == "php":
        saved = (saved + ((m, x),))[-MAX_SAVED:]
    elif name == "plp":
        if saved:
            m, x = saved[-1]
            saved = saved[:-1]
        else:
            m = x = None
            past = True
        carry = None
    elif name in ("adc", "sbc", "cmp", "cpx", "cpy", "asl", "lsr", "rol", "ror", "plp", "rti"):
        carry = None
    return state._replace(m=m, x=x, carry=carry, saved=saved, zero=zero, past=past, stack_read=name == "tsc",
                          slot_read=False)


def _needs(instruction_opcode):
    """Which flag decides the length: 'm', 'x' or None."""
    _, flag, mode = dis.OPCODES[instruction_opcode]
    if mode != dis.IMM:
        return None
    return {dis.M: "m", dis.X: "x"}.get(flag)


def _pushed_return(mem, address, following):
    """A jump at 'address' made into a long call by hand: PHK, then PER pushing the address of the jump's last
    byte (what JSL pushes), then the jump."""
    bank = address & 0xFF0000
    phk = bank | ((address - 4) & 0xFFFF)
    per = bank | ((address - 3) & 0xFFFF)
    if mem.read8(phk) != 0x4B or mem.read8(per) != 0x62:
        return False
    pushed = dis.decode(mem, per).operand.target
    return (pushed + 1) & 0xFFFF == following & 0xFFFF


def read_table(mem, start, size, canonical, decoded, labels=frozenset()):
    """The targets of a table call's table at 'start' (see the module's notes)."""
    bank = start & 0xFF0000
    limit = start + 256 * size
    targets = []
    position = start
    while position + size <= limit:
        address = (bank | (position & 0xFFFF))
        if targets and (canonical(address) in decoded or canonical(address) in labels):
            break
        word = mem.read8(address) | mem.read8(bank | ((position + 1) & 0xFFFF)) << 8
        target = bank | word if size == 2 else word | mem.read8(bank | ((position + 2) & 0xFFFF)) << 16
        if target & (0xFFFF if size == 2 else 0xFFFFFF) == 0:
            position += size            # an unused slot
            continue
        target = canonical(target)
        if target is None:
            break
        targets.append(target)
        if target & 0xFF0000 == bank and target > start:
            limit = min(limit, target)
        position += size
    return targets


def analyze(mem, entries, canonical, table_calls=None, labels=frozenset(), data=frozenset(), dispatch=None,
            stack_slots=frozenset()):
    """entries: [(address, m, x)] with m and x True, False or None; table_calls: {routine address: (entry size,
    or a function of the call's following address that gives the targets, (m, x) at the targets)}; labels, data:
    canonical addresses (see the module's notes); dispatch: {address of a jump or call through memory, or of a
    return used as a jump: [(target, m, x)]}, followed with those flags, or where one is None the flag at
    the jump (w65816/discover.py finds them); stack_slots: the operands (mode, value) that code loads S from
    (LDA slot, TCS: a thread's saved stack; discover.stack_slots). Returns a Result.

    Threads (a cooperative scheduler): code that saves S in one of those slots (TSC, then STA slot) leaves its
    thread (a yield); code that loads S from one (LDA slot, TCS) switches to another thread. After a switch,
    either the code pulls what the thread pushed before it left and returns (a resume: Result.resumes), or it
    goes on to the thread's first code (a start). As the C sees it (snes_runtime.h thread_switch, thread_yield),
    a thread's code runs in a C stack of its own: its yield waits there, then goes on with the resume's code (the
    pulls and the return: the yield returns to its caller as the thread did), so the yield's path goes from the
    store to the resume. The scheduler's switch waits for the next yield, then goes on with the code that follows
    that yield's store (Result.suspends): those are the switch's successors, in the function that switches. A
    start's code is a function of its own (Result.thread_starts)."""
    dispatch = dispatch or {}
    table_calls = {canonical(a): v for a, v in (table_calls or {}).items()}
    result = Result()
    waiting = {}                # callee key -> [(next address, caller state, caller key)]
    seen = set()
    work = deque()

    def push(address, state, key, origin=None, edge=True, origin_flags=None):
        if edge and origin is not None:
            result.successors.setdefault(origin, set()).add(address)
        if origin_flags is not None and address not in data:
            result.edges.setdefault(key, {}).setdefault((origin, *origin_flags), set()).add(
                (address, state.m, state.x))
        if address in data:
            result.refused.setdefault(origin if origin is not None else address, address)
            return
        item = (address, state, key)
        result.came_from.setdefault((address, state.m, state.x), origin)
        if item not in seen:
            seen.add(item)
            work.append(item)

    def enter(address, m, x, origin=None):
        key = (address, m, x)
        if key not in result.functions:
            result.functions.add(key)
            result.exits.setdefault(key, set())
            push(address, State(m, x, None), key, origin, edge=False)
        return key

    def table_call(routine, following, state, key, origin=None):
        size, (table_m, table_x) = table_calls[routine]
        start = canonical(following)
        if start not in result.tables:
            if callable(size):
                result.tables[start] = size(following)
            else:
                result.tables[start] = read_table(mem, start, size, canonical, result.instructions, labels)
        for entry in result.tables[start]:
            push(entry, State(table_m, table_x, None, state.saved), key, start, edge=False)
            if origin is not None and entry not in data:
                result.edges.setdefault(key, {}).setdefault(origin, set()).add((entry, table_m, table_x))

    yields = []                 # (key, address, state after, flags) of each yield's store, as the paths reach it
    switches = []               # (key, address, flags) of each switch: the yields' following code goes on there

    def resume_code(start):
        """Whether the code at 'start' pulls registers, then returns (a thread's resume), as the CPU reads it."""
        address = start
        for _ in range(8):
            mnemonic = dis.decode(mem, address, True, True).mnemonic
            if mnemonic in ("rts", "rtl", "rti"):
                return True
            if mnemonic not in ("pla", "plx", "ply", "plp", "pld", "plb"):
                return False
            address = (address & 0xFF0000) | ((address + 1) & 0xFFFF)
        return False

    def after_switch(key, address, here, following, m, x):
        """What follows a yield's store: the scheduler's code, after each switch."""
        push(following, State(m, x, None), key, address, origin_flags=here)

    for address, m, x in entries:
        address = canonical(address)
        if address is not None:
            enter(address, m, x)
    for routine in table_calls:             # their own code, which the calls to them do not enter
        if routine is not None:
            enter(routine, None, None)

    def returns(key, state, address):
        """The function 'key' returns from 'address' with 'state': its exit flags, and the code after the calls to
        it."""
        exit_flags = (state.m, state.x)
        # (the carry the returns leave goes to the code after the call: a routine that returns with a 16-bit A
        # only by CLC RTL, its caller's BCC then never falls into code written for an 8-bit A (MMX 849C0E))
        new = exit_flags not in result.exits[key]
        carry = state.carry if new else result.exit_carry.get((key, exit_flags))
        if carry != state.carry:
            carry = None
        if new or carry != result.exit_carry.get((key, exit_flags)):
            result.exits[key].add(exit_flags)
            result.exit_carry[(key, exit_flags)] = carry
            for following_address, after, caller, call_address, call_flags in waiting.get(key, ()):
                result.successors.setdefault(call_address, set()).add(following_address)
                push(following_address, State(exit_flags[0], exit_flags[1], carry, after.saved), caller,
                     address, edge=False)
                result.edges.setdefault(caller, {}).setdefault((call_address, *call_flags), set()).add(
                    (following_address, *exit_flags))

    while work:
        address, state, key = work.popleft()
        opcode = mem.read8(address)
        need = _needs(opcode)
        if need and getattr(state, need) is None:
            result.stops.setdefault(address, f"the length depends on {need.upper()}, which is unknown here")
            continue
        m = True if state.m is None else state.m
        x = True if state.x is None else state.x
        instruction = dis.decode(mem, address, m, x)
        if instruction.length == 4 and set(instruction.raw) == {0xFF}:
            result.stops.setdefault(address, "unused ROM ($FF fill)")
            continue
        known = result.instructions.get(address)
        if known is None:
            result.instructions[address] = instruction
        elif known.length != instruction.length:
            result.conflicts.append((address, (known.length, instruction.length)))
        result.flags.setdefault(address, set()).add((state.m, state.x))
        result.bodies.setdefault(key, set()).add((address, state.m, state.x))
        here = (state.m, state.x)
        result.states.setdefault(address, set()).add(state)

        following = (address & 0xFF0000) | ((address + instruction.length) & 0xFFFF)
        flow = instruction.flow

        def go(target, new_state):
            target_canonical = canonical(target)
            if target_canonical is None:
                result.external[address] = target
                return False
            push(target_canonical, new_state, key, address, origin_flags=here)
            return True

        if flow == dis.FLOW_NORMAL and state.stack_read and instruction.mnemonic == "sta" \
                and (instruction.operand.mode, instruction.operand.value) in stack_slots:
            # a yield (see above): the thread goes on with each resume's code; the scheduler, after each switch,
            # with what follows the store
            after = _effect(instruction, state)
            # (the resume's code starts with the flags the yield's PHP saved, which its PLP takes back: a node of
            # its own for each, as the C has it; PLP reads the same whatever the flags before it)
            m_back, x_back = after.saved[-1] if after.saved else (after.m, after.x)
            after = after._replace(m=m_back, x=x_back, stack_read=False, carry=None, zero=None)
            yields.append((key, address, after, here))
            if address not in result.suspends:
                result.suspends[address] = (following, after.m, after.x)
                for switch_key, switch_address, switch_flags in switches:
                    after_switch(switch_key, switch_address, switch_flags, following, after.m, after.x)
            for resume in sorted(result.resumes):
                push(resume, after, key, address, origin_flags=here)
        elif flow == dis.FLOW_NORMAL and instruction.mnemonic == "tcs" and state.slot_read:
            # a switch (see above): a resume (its code is the yields'), or a start (its code, a function)
            result.thread_switches.add(address)
            if resume_code(following):
                if following not in result.resumes:
                    result.resumes.add(following)
                    for yield_key, store, after, yield_flags in yields:     # (each yield's thread goes on there)
                        push(following, after, yield_key, store, origin_flags=yield_flags)
            else:
                result.thread_starts.add(enter(following, state.m, state.x, address))
            switches.append((key, address, here))
            for following_address, m_after, x_after in result.suspends.values():
                after_switch(key, address, here, following_address, m_after, x_after)
        elif flow == dis.FLOW_NORMAL:
            after = _effect(instruction, state)
            if instruction.mnemonic == "lda" and (instruction.operand.mode, instruction.operand.value) in stack_slots:
                after = after._replace(slot_read=True)
            push(following, after, key, address, origin_flags=here)
        elif flow == dis.FLOW_BRANCH:
            decided = DECIDED.get(instruction.mnemonic)
            taken = None
            if decided is not None and getattr(state, decided[0]) is not None:
                taken = getattr(state, decided[0]) == decided[1]
            if taken is not True:
                push(following, state, key, address, origin_flags=here)
            if taken is not False:
                go(instruction.target, state)
        elif flow == dis.FLOW_JUMP:
            if instruction.target is None:
                result.indirect[address] = instruction
                for target, m, x in dispatch.get(address, ()):
                    go(target, State(state.m if m is None else m, state.x if x is None else x, None, state.saved))
                if not dispatch.get(address) and not state.past and instruction.operand.mode in (
                        "absolute_ind", "absolute_x_ind") and instruction.mnemonic == "jmp":
                    # a jump through memory with no targets known: the core runs the function, which may come back
                    # through it (to code that returns), with the widths it has here, as a call through memory with
                    # no targets is taken to; the code after the calls to it is code (Turtles in Time's 00A1A7, a
                    # jump through a table its caller's A indexes, the loop after its call at 00A196). Only JMP (a)
                    # and JMP (a,X), within the bank: a JML through memory is how a routine that pulled its own
                    # return address goes on (a call followed by a table of long pointers: Super Mario World's
                    # 0086FA, whose callers' tables would be read as the code after the call)
                    returns(key, state, address)
            elif canonical(instruction.target) in table_calls and _pushed_return(mem, address, following):
                table_call(canonical(instruction.target), following, state, key, (address, *here))
            else:
                go(instruction.target, state)
        elif flow == dis.FLOW_CALL:
            after = State(state.m, state.x, None, state.saved)
            if instruction.target is None:
                result.indirect[address] = instruction
                targets = [t for t in (canonical(t) for t, _, _ in dispatch.get(address, ())) if t is not None]
                for target in targets:
                    callee = enter(target, state.m, state.x, address)
                    waiting.setdefault(callee, []).append((following, after, key, address, here))
                    for exit_m, exit_x in result.exits[callee]:
                        push(following, State(exit_m, exit_x, result.exit_carry.get((callee, (exit_m, exit_x))),
                                              state.saved), key, address, origin_flags=here)
                if not targets:
                    push(following, after, key, address, origin_flags=here)
                continue
            target = canonical(instruction.target)
            if target is None:
                result.external[address] = instruction.target
                push(following, after, key, address, origin_flags=here)
                continue
            if target in table_calls:
                table_call(target, following, state, key, (address, *here))
                continue
            callee = enter(target, state.m, state.x, address)
            waiting.setdefault(callee, []).append((following, after, key, address, here))
            for exit_m, exit_x in result.exits[callee]:
                push(following, State(exit_m, exit_x, result.exit_carry.get((callee, (exit_m, exit_x))),
                                      state.saved), key, address, origin_flags=here)
        elif flow == dis.FLOW_RETURN:
            if address in dispatch:         # a return used as a jump: the address it pulls was pushed before
                for target, m, x in dispatch[address]:
                    go(target, State(state.m if m is None else m, state.x if x is None else x, None, state.saved))
                continue
            if instruction.mnemonic == "rti":
                continue
            if state.past:
                continue        # (a return past the caller: not one with flags for the code after the call)
            returns(key, state, address)
        else:                   # trap, halt
            result.stops.setdefault(address, instruction.mnemonic)

    for callee, callers in waiting.items():
        if not result.exits[callee]:
            for _, _, _, call_address, _ in callers:
                result.unreturned[call_address] = callee
    return result


def lorom_canonical(rom_size):
    """A LoROM program's canonical addresses: banks $00-$7D and their mirror $80-$FF, $8000-$FFFF, inside the
    ROM; the result is in banks $00-$7D."""
    banks = rom_size // 0x8000

    def canonical(address):
        bank = (address >> 16) & 0x7F
        if (address & 0xFFFF) < 0x8000 or bank >= banks or bank >= 0x7E:
            return None
        return (bank << 16) | (address & 0xFFFF)
    return canonical


def lorom_memory(rom):
    banks = {}
    for i in range(0, len(rom), 0x8000):
        image = b"\xFF" * 0x8000 + rom[i:i + 0x8000]
        banks[i // 0x8000] = image
        banks[0x80 + i // 0x8000] = image
    return dis.FlatMemory(banks=banks)


def vectors(rom, header=0x7FC0):
    """The native and emulation mode vectors of the header at 'header': name -> 16-bit address in bank 0."""
    names = {0x24: "native_cop", 0x26: "native_brk", 0x2A: "native_nmi", 0x2E: "native_irq",
             0x34: "emulation_cop", 0x3C: "reset", 0x3A: "emulation_nmi", 0x3E: "emulation_irq"}
    return {name: rom[header + offset] | rom[header + offset + 1] << 8 for offset, name in names.items()}
