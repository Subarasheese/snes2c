"""
Name:        function.py
Description: a SNES game's 65816 code split into functions, each a control-flow graph of IR blocks for the
             decompiler (decompiler/function.py), from the code discovery alone (w65816/discover.py)

Program takes what the discovery finds and splits it into functions:
  - a function starts at each entry the analysis keys ((address, m, x): vectors, call targets, table entries,
    dispatch targets), one function per flag setting it is entered with;
  - code two functions run into becomes a function of its own (where the ways meet), so that no instruction
    belongs to two functions: the others reach it with a tail call;
  - an instruction is a node (address, m, x): the same address under other flags in one function is another
    node, a block label of its own (the address plus VARIANT times its number).

Builder lifts every node (w65816/lift.py) and says the CPU's ways of calling and returning as C has them:
  - JSR and JSL are calls, RTS, RTL and RTI returns: the return addresses they push and pull are gone (a call
    leaves S where it was: the profile's return_address_bytes is 0);
  - a call of a table-call routine (discover.py: ExecutePtr and the like) is a switch on the target the table
    holds, each case a tail call; a jump or call through memory, or a return used as a jump, is a switch on
    the computed address over the targets the discovery found;
  - M, X and E are the node's constants (no flag of the IR): what REP, SEP and PLP do to them is the analysis's;
    PB is the code's bank; I is the runtime's (Effect set_i, helper:i_flag);
  - the flags N V Z C D are the decompiler's s ov z cy d, C as the 65816 keeps it (set when nothing was
    borrowed);
  - timing (the model the reference keeps with --leaders --lazy): Effect("snes_block") where a block of
    leaders.txt starts (interrupts are taken there); the cycles the code spends besides its memory accesses
    (whose time the runtime's accessors count) are Effect("cycles", n) for the fixed ones, before any access that
    may reach the board's registers and at every block's end, and Effect("cycles_if", condition, n) for the
    others; the opcode and operand fetches are Effect("fetch_cycles", count, bank).
"""
from dataclasses import dataclass, field

from decompiler.function import Block, Function
from v60 import ir

from . import disassembler as dis
from . import lift

VARIANT = 0x1000000          # a node's label: address + VARIANT x n, n its number among its address's nodes
IDLE = 6                     # master cycles of an internal cycle
STACK_VALUE = 35             # S's value where code reads it (decompiler/cpu.py W65816, decompiler/stack.py)
LEFT_CALLER = 33             # whether a call returned past its caller too (decompiler/stack.py LEFT_CALLER)
FLAG_NAMES = {"n": "s", "v": "ov", "z": "z", "c": "cy", "d": "d"}
STATIC_FLAGS = ("m", "x", "e")


class Unsupported(Exception):
    pass


def node_label(node, variants):
    return node[0] + VARIANT * variants[node]


@dataclass
class Program:
    """The functions of the discovered code: entries {entry node: name}, bodies {entry node: set of nodes},
    edges {node: set of nodes} (in the whole program; a call's: the node after it)."""
    cart: object
    found: object
    entries: dict = field(default_factory=dict)
    bodies: dict = field(default_factory=dict)
    edges: dict = field(default_factory=dict)
    tail_switches: dict = field(default_factory=dict)    # call node -> table targets (table calls)

    @classmethod
    def build(cls, cart, found, kept_inside=frozenset()):
        """kept_inside: the places where functions meet that stay part of each function that runs into them, not
        a function of their own (code that pulls what the functions pushed before it: the decompiler's stack pass
        refuses it alone)."""
        program = cls(cart, found)
        program.kept_inside = set(kept_inside)
        result = found.result
        for key_edges in result.edges.values():
            for node, following in key_edges.items():
                program.edges.setdefault(node, set()).update(following)
        # (the table-call routines' own code runs only through their calls, which become switches; a vector at
        # $FFFF is an unused one)
        entries = {key for key in result.functions
                   if key[0] not in found.table_calls and key[0] & 0xFFFF != 0xFFFF}
        # table calls: the call ends its function's way; the table's targets are functions
        for node in list(program.edges):
            instruction = result.instructions.get(node[0])
            if instruction is None:
                continue
            if instruction.flow in (dis.FLOW_CALL, dis.FLOW_JUMP) and instruction.target is not None \
                    and cart.canonical(instruction.target) in found.table_calls:
                targets = program.edges.pop(node)
                program.tail_switches[node] = sorted(targets)
                entries.update(targets)
        # dispatch targets (switches): functions of their own
        for address, targets in found.dispatch.items():
            for node in [n for n in program.edges if n[0] == address]:
                # (a target kept inside, which the stack pass refuses alone (it pulls what the jump's function
                # pushed): code of the jump's function, as the jump's edge keeps it)
                kept = {target for target in program.edges[node] if target in program.kept_inside
                        and target not in result.functions}
                # (a JSR (abs,X)'s edges hold the code after it too, where its targets return: that stays)
                places = {t for t, _, _ in targets}
                on = {target for target in program.edges[node] if target[0] not in places}
                for target in program.edges.pop(node) - kept - on:
                    entries.add(target)
                if kept | on:
                    program.edges[node] = kept | on
                program.tail_switches.setdefault(node, [])
                program.tail_switches[node] = sorted(set(program.tail_switches[node]) | {
                    (t, m if m is not None else node[1], x if x is not None else node[2])
                    for t, m, x in targets})
        # code two functions run into is a function of its own, where the ways meet
        while True:
            owners = {}
            bodies = {}
            for entry in entries:
                seen = {entry}
                work = [entry]
                while work:
                    node = work.pop()
                    for following in program.edges.get(node, ()):
                        if following not in seen and following not in entries:
                            seen.add(following)
                            work.append(following)
                bodies[entry] = seen
                for node in seen:
                    owners.setdefault(node, set()).add(entry)
            covered = set()
            for head in kept_inside:
                work = [head] if head in owners and head not in entries else []
                while work:
                    node = work.pop()
                    if node in covered:
                        continue
                    covered.add(node)
                    work.extend(n for n in program.edges.get(node, ()) if n not in entries)
            shared = {node for node, who in owners.items() if len(who) > 1} - covered
            if not shared:
                break
            heads = set()
            for node in shared:
                for before in program.predecessors().get(node, ()):
                    if owners.get(before) != owners[node]:
                        heads.add(node)
            if not heads:         # a loop shared whole: any node of it
                heads = {min(shared)}
            entries |= heads
        program.bodies = bodies
        names = {}
        by_address = {}
        for entry in entries:
            by_address.setdefault(entry[0], []).append(entry)
        for address, keys in by_address.items():
            for key in keys:
                suffix = "" if len(keys) == 1 else "_" + "".join(
                    {True: "8", False: "16", None: "u"}[v] for v in key[1:])
                names[key] = f"sub_{address:06X}{suffix}"
        program.entries = names
        return program

    def shared_heads(self):
        """The entries that are places where functions meet (not the analysis's own entries)."""
        own = set(self.found.result.functions)
        return {entry for entry in self.entries if entry not in own and entry not in self.table_targets()}

    def table_targets(self):
        found = set()
        for targets in self.tail_switches.values():
            found.update(targets)
        return found

    def predecessors(self):
        if not hasattr(self, "_predecessors"):
            found = {}
            for node, following in self.edges.items():
                for other in following:
                    found.setdefault(other, set()).add(node)
            self._predecessors = found
        return self._predecessors


def is_stack_address(node):
    """zext(S) (a push's or pull's address) or S plus a constant (the stack-relative modes)."""
    if isinstance(node, ir.Op) and node.name == "zext" and node.args[0] == lift.reg(lift.S):
        return True
    if s_offset(node) is not None:
        return True
    if isinstance(node, ir.Op) and node.name == "and":
        return is_stack_address(node.args[0])
    if isinstance(node, ir.Op) and node.name == "add":
        return any(is_stack_address(arg) or arg == lift.reg(lift.S) for arg in node.args)
    return False


def unreached():
    """The end of a block the code never leaves by: after a call that never returns, a BRK or COP with no handler,
    STP. A Return in the IR, marked: no return of the function goes through it, so the stack may be anywhere there
    (decompiler/stack.py)."""
    end = ir.Return()
    end.unreached = True
    return end


CORE_REGISTERS = (lift.A, lift.X, lift.Y, lift.D, lift.DB)
CORE_FLAGS = ("s", "ov", "z", "cy", "d")
# the code the game ran in work RAM, as the reference found it there (snesref --ram-code), or None: the code the
# game builds there is read for what a call of it uses (ram_routine_uses)
RAM_CODE = None
RAM_CODE_PATH = None    # (its file: an analysis kept from before it is stale)
RAM_ROUTINE_LIMIT = 4096     # instructions (under the flags and writes they run with) read of one routine at most


def ram_offset(address):
    """The place in work RAM (0 to $1FFFF) of a 24-bit address, or None: banks $7E and $7F, and the low 8 KB the
    system banks show."""
    bank, offset = address >> 16, address & 0xFFFF
    if bank in (0x7E, 0x7F):
        return ((bank - 0x7E) << 16) | offset
    if (bank & 0x7F) < 0x40 and offset < 0x2000:
        return offset
    return None


class RamCode:
    """What snesref --ram-code says ran in work RAM: the instructions that ran (place, M, X) and the bytes the CPU
    found there, for the disassembler (read8). A byte seen as two values (code the game wrote again) is not
    known, nor one no instruction that ran was read from. Code with such a byte (an operand the game rewrites
    between runs, the immediate of an "ADC #n" it writes before each call) is not code the decompiler knows: no
    instruction starts in its run of code (the bytes that ran, 8 or fewer apart), so a call of it runs on the core
    and comes back as the code does."""

    def __init__(self, text):
        self.ran = set()
        self.starts = set()
        self.bytes = {}
        self.changed = set()
        for line in text.splitlines():
            fields = line.split()
            if len(fields) < 5:
                continue
            address, m, x, e, found = int(fields[0], 16), fields[1] == "1", fields[2] == "1", fields[3] == "1", \
                int(fields[4], 16)
            offset = ram_offset(address)
            if offset is None or e:
                continue
            self.ran.add((offset, m, x))
            self.starts.add(offset)
            for number in range(4):
                place = ram_offset((address & 0xFF0000) | ((address + number) & 0xFFFF))
                value = (found >> (8 * (3 - number))) & 0xFF
                if place is not None and self.bytes.setdefault(place, value) != value:
                    self.changed.add(place)
        if self.changed:
            runs, run = [], []
            for offset in sorted(self.bytes):
                if run and offset - run[-1] > 8:
                    runs.append(run)
                    run = []
                run.append(offset)
            runs.append(run)
            rewritten = set()
            for run in runs:
                if self.changed & set(run):
                    rewritten |= set(range(run[0], run[-1] + 1))
            self.starts -= rewritten
            self.ran = {key for key in self.ran if key[0] not in rewritten}

    def starts_at(self, address):
        """Whether an instruction that ran started at 'address' (with any widths)."""
        offset = ram_offset(address)
        return offset is not None and offset in self.starts

    def read8(self, address):
        offset = ram_offset(address)
        if offset is None or offset not in self.bytes or offset in self.changed:
            raise LookupError(f"{address:06X}: no code known there")
        return self.bytes[offset]


BYTE_REGISTERS = (lift.A, lift.X, lift.Y)      # (read and written a byte at a time, as M and X make them)


def register_bytes(node, found):
    """The registers' bytes (register, 0 the low one or 1 the high one) 'node' reads, into 'found': all of a
    register but where only a byte of it counts (a byte taken of it, the byte "R & 0xFF00" keeps)."""
    if isinstance(node, ir.Op) and node.args and isinstance(node.args[0], ir.Reg) \
            and node.args[0].index in BYTE_REGISTERS:
        register = node.args[0].index
        if node.name == "trunc" and node.bits == 8:
            found.add((register, 0))
            return
        if node.name == "and" and node.args[1] in (ir.Const(0xFF00, 16), ir.Const(0xFF, 16)):
            found.add((register, 1 if node.args[1].value == 0xFF00 else 0))
            return
    if isinstance(node, ir.Op) and node.name == "trunc" and node.bits == 8 and isinstance(node.args[0], ir.Op) \
            and node.args[0].name == "shr" and isinstance(node.args[0].args[0], ir.Reg) \
            and node.args[0].args[0].index in BYTE_REGISTERS and node.args[0].args[1] == ir.Const(8, 8):
        found.add((node.args[0].args[0].index, 1))
        return
    if isinstance(node, ir.Reg) and node.index in CORE_REGISTERS:
        found.update((node.index, part) for part in (0, 1))
        return
    for child in ir.children(node):
        register_bytes(child, found)


def written_bytes(statement):
    """The bytes of a register a SetReg writes: only the low one for "R = (R & 0xFF00) | ...", only the high one
    for "R = (R & 0xFF) | ...", else both."""
    value = statement.value
    if statement.index in BYTE_REGISTERS and isinstance(value, ir.Op) and value.name == "or":
        for kept in value.args:
            if isinstance(kept, ir.Op) and kept.name == "and" and kept.args[0] == ir.Reg(statement.index, 16):
                if kept.args[1] == ir.Const(0xFF00, 16):
                    return {(statement.index, 0)}
                if kept.args[1] == ir.Const(0xFF, 16):
                    return {(statement.index, 1)}
    return {(statement.index, 0), (statement.index, 1)}


def ram_routine_uses(target, m, x):
    """(what code the game built in work RAM reads before it writes it, what it may write, {register: the bits
    of it it leaves as they were}), as routine_uses says them, every way through it from 'target' under M and X
    until it returns: from RAM_CODE, the code as it ran. A register's byte the code only keeps (8-bit A's high
    one under "LDA #$F0") is not read: the C keeps it, and takes back the byte the code writes.
    None (the core then takes and sets everything) without RAM_CODE, or where a way through it goes where no
    code ran under those flags, through bytes the game wrote again, out of work RAM, to a call or a computed
    place, or sets M or X to what is not known, or is longer than RAM_ROUTINE_LIMIT."""
    if RAM_CODE is None:
        return None
    memory = RAM_CODE
    reads, writes = set(), set()
    seen = set()
    pending = [(target, m, x, frozenset())]
    while pending:
        key = pending.pop()
        if key in seen:
            continue
        seen.add(key)
        if len(seen) > RAM_ROUTINE_LIMIT:
            return None
        address, m, x, written = key
        if (ram_offset(address), m, x) not in memory.ran:
            return None
        try:
            lifter = lift.lift(memory, address, m, x, False)
        except (LookupError, lift.Unsupported):
            return None
        written = set(written)
        for statement in lifter.statements:
            for expression in ir.statement_expressions(statement):
                found = set()
                if isinstance(statement, ir.SetReg) and expression is statement.value \
                        and written_bytes(statement) != {(statement.index, 0), (statement.index, 1)}:
                    # (the byte "R = (R & 0xFF00) | ..." keeps is not read: the rest of the value is)
                    for kept in expression.args:
                        if not (isinstance(kept, ir.Op) and kept.name == "and"
                                and kept.args[0] == ir.Reg(statement.index, 16)):
                            register_bytes(kept, found)
                else:
                    register_bytes(expression, found)
                reads |= {part for part in found if part not in written}
                for node in ir.walk(expression):
                    if isinstance(node, ir.Flag) and FLAG_NAMES.get(node.name) in CORE_FLAGS \
                            and FLAG_NAMES[node.name] not in written:
                        reads.add(FLAG_NAMES[node.name])
            if isinstance(statement, ir.SetReg) and statement.index in CORE_REGISTERS:
                written |= written_bytes(statement)
            if isinstance(statement, ir.SetFlag):
                if statement.name in FLAG_NAMES:
                    written.add(FLAG_NAMES[statement.name])
                if statement.name in ("m", "x", "e"):
                    if not isinstance(statement.value, ir.Const) or statement.name == "e":
                        return None
                    if statement.name == "m":
                        m = bool(statement.value.value)
                    else:
                        x = bool(statement.value.value)
        writes |= written
        control = lifter.control
        if control.kind == "return":
            continue
        if control.kind == "next":
            following = [lifter.next_address]
        elif control.kind == "goto" and control.target is not None:
            following = [control.target]
        elif control.kind == "branch" and control.target is not None:
            following = [control.target, lifter.next_address]
        else:
            return None
        for address in following:
            pending.append((address, m, x, frozenset(written)))

    def registers(parts):
        return {part[0] if isinstance(part, tuple) else part for part in parts}
    kept = {}
    for register in registers(writes) & set(BYTE_REGISTERS):
        if (register, 0) not in writes:
            kept[register] = 0xFF
        elif (register, 1) not in writes:
            kept[register] = 0xFF00
    return registers(reads), registers(writes), kept


def exit_widths(functions):
    """Where a call's callee returns with M and X set one way or another (the caller's switch on helper:mx_flags),
    the callee, and any function it ends by jumping to, gives the runtime its widths before it returns:
    Effect("set_widths", (M x 2 + X,)). In place."""
    pending = []
    for function in functions.values():
        for block in function.blocks.values():
            if isinstance(block.end, ir.Switch) and isinstance(block.end.address, ir.Op) \
                    and block.end.address.name == "helper:mx_flags":
                calls = [statement for statement in block.statements if isinstance(statement, ir.Call)]
                if calls and calls[-1].target is not None:
                    pending.append(calls[-1].target)
    marked = set()
    while pending:
        entry = pending.pop()
        if entry in marked or entry not in functions:
            continue
        marked.add(entry)
        for block in functions[entry].blocks.values():
            if isinstance(block.end, ir.TailCall):
                pending.append(block.end.target)
            elif isinstance(block.end, ir.Return) and getattr(block.end, "widths", None) is not None \
                    and not any(isinstance(statement, ir.Effect) and statement.name == "set_widths"
                                for statement in block.statements[-1:]):
                # (once: this runs again after the stack pass, whose returns of some jumps need it too)
                block.statements.append(ir.Effect("set_widths", (ir.const(block.end.widths, 8),)))
    return marked


def in_work_ram(address):
    """Whether an address is in work RAM: banks $7E and $7F, and its low 8 KB in the system banks."""
    bank, low = (address >> 16) & 0xFF, address & 0xFFFF
    return bank in (0x7E, 0x7F) or ((bank & 0x7F) < 0x40 and low < 0x2000)


def core_call(target, m, x, table_call=None, uses=None, pushes=0, leaves_d=False):
    """Statements that run code on the reference's core (code in RAM, or a function the decompiler cannot take):
    Effect core_call with the registers and flags the C has, and S as the code starts with it (STACK_VALUE, less
    the 'pushes' of the call it stands for: 0 where it is the function's own code, entered by a call already),
    then A, X, Y and the flags set from what the core leaves. With 'uses' ((registers and flags it reads, those it
    writes): a table-call routine's own code), only those it reads are handed over (0 for the others) and only
    those it writes are set after. With 'leaves_d', the code sets D and leaves it so (Builder.leaves_d): the C
    takes the D it left, and the runtime does not hold it to the one it was given."""
    reads, writes = uses[:2] if uses is not None else (None, None)
    kept = uses[2] if uses is not None and len(uses) > 2 else {}
    args = (ir.const(target, 32), ir.const(int(m), 1), ir.const(int(x), 1)) \
        + tuple(ir.Reg(index, lift.REGISTER_BITS[index]) if reads is None or index in reads
                else ir.const(0, lift.REGISTER_BITS[index]) for index in CORE_REGISTERS) \
        + tuple(ir.Flag(name) if reads is None or name in reads else ir.const(0, 1) for name in CORE_FLAGS)
    if table_call is not None:
        # (a table call: the routine's code ends at 'end', the return address the call pushed is 'following'; S
        # as the call finds it, where the call pushes that address)
        name, start, end, following, pushed = table_call
        stack = ir.Reg(STACK_VALUE, lift.REGISTER_BITS[lift.S])
        statements = [ir.Effect(name, args + (ir.const(start, 32), ir.const(end, 32), ir.const(following, 32),
                                              ir.const(pushed, 8), stack))]
    else:
        stack = ir.Reg(STACK_VALUE, lift.REGISTER_BITS[lift.S])
        if pushes:
            stack = ir.op("sub", (stack, ir.const(pushes, stack.bits)), stack.bits)
        statements = [ir.Effect("core_call", args + (stack,))]
        if leaves_d:
            statements[0].leaves_d = True
            statements.append(ir.SetReg(lift.D, ir.op("helper:core_register", (ir.const(3, 8),),
                                                      lift.REGISTER_BITS[lift.D])))
    # (DB and D: the core keeps them, which the runtime checks; the passes then keep what they know of them. Code in
    # work RAM, which the decompiler does not see, may leave another DB: the C takes the one it left
    # (International Superstar Soccer Deluxe's routine at $0008, a block move, its caller's PLB after it))
    if table_call is None and in_work_ram(target):
        statements.append(ir.SetReg(lift.DB, ir.op("helper:core_register", (ir.const(4, 8),),
                                                   lift.REGISTER_BITS[lift.DB])))
    for number, index in enumerate(CORE_REGISTERS[:3]):
        if writes is None or index in writes:
            value = ir.op("helper:core_register", (ir.const(number, 8),), lift.REGISTER_BITS[index])
            if index in kept:
                # (the bits the code leaves: the C's own, which it did not hand over)
                bits = lift.REGISTER_BITS[index]
                value = ir.op("or", (ir.op("and", (ir.Reg(index, bits), ir.const(kept[index], bits)), bits),
                                     ir.op("and", (value, ir.const(~kept[index] & 0xFFFF, bits)), bits)), bits)
            statements.append(ir.SetReg(index, value))
    for number, name in enumerate(CORE_FLAGS):
        if name == "d":
            continue        # (code the core runs keeps the decimal flag, as it keeps D and DB: the runtime stops if not)
        if writes is None or name in writes:
            statements.append(ir.SetFlag(name, ir.op("helper:core_flag", (ir.const(number, 8),), 1)))
    return statements


def register_arguments():
    """The registers and flags the C has, as core_call hands them over."""
    return tuple(ir.Reg(index, lift.REGISTER_BITS[index]) for index in CORE_REGISTERS) \
        + tuple(ir.Flag(name) for name in CORE_FLAGS)


def registers_back(banks=False):
    """A, X, Y and the flags (but D) set from what the runtime hands back (core_register, core_flag); with
    'banks', the direct page and the data bank too (after a thread switch: the yield's, which the scheduler goes on
    with, MMX2's from an object's code with D its base)."""
    statements = [ir.SetReg(index, ir.op("helper:core_register", (ir.const(number, 8),), lift.REGISTER_BITS[index]))
                  for number, index in enumerate(CORE_REGISTERS[:5 if banks else 3])]
    statements += [ir.SetFlag(name, ir.op("helper:core_flag", (ir.const(number, 8),), 1))
                   for number, name in enumerate(CORE_FLAGS) if name != "d"]
    return statements


UNKNOWN_TARGET = 0xFFFFFFFF     # what the runtime's known_target gives for a target the C has no case for


def core_jump(target, m, x, pushes=0, back=None, size=0):
    """Statements that run on the core the code a jump through memory goes to where the decompiler does not know
    the target ('target', a value): as core_call, which keeps D and DB (a task's state in International Superstar
    Soccer Deluxe, called through the pointer its task keeps: the states the ROM alone does not show). 'back', the
    return address the code finds above S ('size' bytes: the call's, or one pushed by hand), which the C kept in its
    variables: the core writes it to the stack, where the code may read it (International Superstar Soccer Deluxe's
    scripts that sleep read it: 05865A)."""
    stack = ir.Reg(STACK_VALUE, lift.REGISTER_BITS[lift.S])
    if pushes:
        stack = ir.op("sub", (stack, ir.const(pushes, stack.bits)), stack.bits)
    args = (target, ir.const(int(m), 1), ir.const(int(x), 1)) + register_arguments() + (stack,) + (
        ir.const(back if back is not None else 0xFFFFFFFF, 32), ir.const(size if back is not None else 0, 32))
    return [ir.Effect("core_jump", args)] + registers_back()


def left_by_core(block, pops):
    """A jump the core ran in place of the function's return (core_jump): the code may have pulled more than the
    function's own return address and gone back past its caller, as a return that drops it does (PLA; RTS), which
    the C learns from the runtime: LEFT_CALLER, for the caller to return at once too (decompiler/stack.py
    link_caller_exits; International Superstar Soccer Deluxe's 04FE47, JMP (table,X) to code that returns to 0481E8,
    past 04FC6B, which called it at 04FCC0)."""
    left = ir.SetReg(LEFT_CALLER, ir.op("helper:core_left_caller", (ir.const(pops, 32),), 32))
    left.origin = getattr(block.end, "origin", None)
    block.statements.append(left)
    block.end.left_by_core = True


def stack_accesses(statement):
    """How many bytes of the stack a statement reads or writes."""
    found = 0
    if isinstance(statement, ir.Store) and is_stack_address(statement.address):
        found += statement.bits // 8
    for expression in ir.statement_expressions(statement):
        for node in ir.walk(expression):
            if isinstance(node, ir.Load) and is_stack_address(node.address):
                found += node.bits // 8
    return found


def touches_stack(statement):
    if isinstance(statement, ir.SetReg) and statement.index == lift.S:
        return True
    if isinstance(statement, ir.Store) and is_stack_address(statement.address):
        return True
    if isinstance(statement, ir.SetTemp) and isinstance(statement.value, ir.Load) \
            and is_stack_address(statement.value.address):
        return True
    return False


class Canonical:
    """Rewrites a lifted node's statements for the decompiler: static flags and PB as constants, S as the
    decompiler's 32-bit stack pointer, the flags renamed, I the runtime's, the cycles counted."""

    def __init__(self, node, bank):
        self.m, self.x = node[1], node[2]
        self.bank = bank

    def expression(self, node):
        def change(n):
            if isinstance(n, ir.Flag):
                if n.name in ("m", "x"):
                    value = self.m if n.name == "m" else self.x
                    return ir.op(f"helper:{n.name}_flag", (), 1) if value is None else ir.const(int(value), 1)
                if n.name == "e":
                    return ir.const(0, 1)
                if n.name == "i":
                    return ir.op("helper:i_flag", (), 1)
                return ir.Flag(FLAG_NAMES[n.name])
            if isinstance(n, ir.Reg) and n.index == lift.PB:
                return ir.const(self.bank >> 16, 8)
            if isinstance(n, ir.Reg) and n.index == lift.S:
                return ir.trunc(s_plus(-1), 16)
            if isinstance(n, ir.Reg) and n.index in (lift.X, lift.Y) and n.bits == 16 and self.x:
                # (with 8-bit indexes their high bytes are 0: an indexed access then stays within 256 bytes)
                return ir.zext(ir.trunc(n, 8), 16)
            return None
        return rewrite(node, change)

    def statement(self, statement):
        """The statement for the decompiler, or None when it goes."""
        if isinstance(statement, ir.SetFlag):
            if statement.name in STATIC_FLAGS:
                return None
            value = self.expression(statement.value)
            if statement.name == "i":
                return ir.Effect("set_i", (value,))
            return ir.SetFlag(FLAG_NAMES[statement.name], value)
        if isinstance(statement, ir.SetReg):
            value = self.expression(statement.value)
            if statement.index == lift.S:
                return ir.SetReg(lift.S, stack_value(value))
            if statement.index == lift.PB:
                return None
            return ir.SetReg(statement.index, value)
        if isinstance(statement, ir.SetTemp):
            return ir.SetTemp(statement.temp, self.expression(statement.value))
        if isinstance(statement, ir.Store):
            return ir.Store(self.expression(statement.address), self.expression(statement.value), statement.bits)
        if isinstance(statement, ir.Effect):
            return ir.Effect(statement.name, tuple(self.expression(arg) for arg in statement.args))
        raise Unsupported(f"statement {statement!r}")


def rewrite(node, change):
    """'node' with change(n) in place of each n it returns something for, bottom up otherwise."""
    replaced = change(node)
    if replaced is not None:
        return replaced
    if isinstance(node, ir.Load):
        return ir.Load(rewrite(node.address, change), node.bits)
    if isinstance(node, ir.Op):
        return fold(ir.op(node.name, tuple(rewrite(arg, change) for arg in node.args), node.bits))
    return node


def s_plus(k):
    """The decompiler's S plus k. Its S is the 65816's plus one, the address of the last byte pushed (the stack
    pass's: a push stores below S, then lowers it); the 65816's S is the next free byte."""
    s32 = ir.Reg(lift.S, 32)
    if k == 0:
        return s32
    return ir.op("add", (s32, ir.const(k, 32)), 32) if k > 0 else ir.op("sub", (s32, ir.const(-k, 32)), 32)


def s_offset(node):
    """k where 'node' is the decompiler's S plus k (at 32 bits), else None."""
    s32 = ir.Reg(lift.S, 32)
    if node == s32:
        return 0
    if isinstance(node, ir.Op) and node.name in ("add", "sub") and node.bits == 32 and node.args[0] == s32 \
            and isinstance(node.args[1], ir.Const):
        value = node.args[1].value
        return value if node.name == "add" else -value
    return None


def fold(node):
    """fold_stack, and a select on a constant (PLP's X and Y in a function whose X is known)."""
    if node.name == "select" and isinstance(node.args[0], ir.Const):
        return node.args[1] if node.args[0].value else node.args[2]
    return fold_stack(node)


def fold_stack(node):
    """The few foldings the stack pointer needs: zext(trunc(S32 + k, 16), 32) is S32 + k (S never leaves bank 0's
    64 KB), an add or sub of it at 16 bits becomes one at 32, and so does an and with $FFFF."""
    if node.name == "zext" and node.bits == 32 and isinstance(node.args[0], ir.Op) and node.args[0].name == "trunc" \
            and node.args[0].bits == 16 and s_offset(node.args[0].args[0]) is not None:
        return node.args[0].args[0]
    if node.name in ("add", "sub") and node.bits == 16 and isinstance(node.args[0], ir.Op) \
            and node.args[0].name == "trunc" and s_offset(node.args[0].args[0]) is not None \
            and isinstance(node.args[1], ir.Const):
        k = s_offset(node.args[0].args[0])
        change = node.args[1].value if node.name == "add" else -node.args[1].value
        if change >= 0x8000:
            change -= 0x10000
        return ir.trunc(s_plus(k + change), 16)
    if node.name == "and" and node.args[1] == ir.const(0xFFFF, node.bits) and s_offset(node.args[0]) is not None:
        return node.args[0]
    if node.name in ("add", "sub") and node.bits == 32 and s_offset(node.args[0]) is not None \
            and isinstance(node.args[1], ir.Const):
        k = s_offset(node.args[0]) + (node.args[1].value if node.name == "add" else -node.args[1].value)
        return s_plus(k)
    return node


def stack_value(value):
    """What the decompiler's S is set to, as a 32-bit value, when the 65816's S is set to 'value' (16 bits)."""
    if isinstance(value, ir.Op) and value.name == "trunc" and s_offset(value.args[0]) is not None:
        return s_plus(s_offset(value.args[0]) + 1)
    if isinstance(value, ir.Const):
        return ir.const((value.value & 0xFFFF) + 1, 32)
    return ir.op("add", (ir.zext(value, 32), ir.const(1, 32)), 32)


def may_reach_registers(address):
    """Whether an access at 'address' (a 32-bit expression) may be to the board's registers (banks $00-$3F and
    $80-$BF, $2000-$5FFF): constants are decided, anything else may."""
    if isinstance(address, ir.Const):
        bank, low = (address.value >> 16) & 0xFF, address.value & 0xFFFF
        return (bank < 0x40 or 0x80 <= bank < 0xC0) and 0x2000 <= low < 0x6000
    if address == ir.Reg(lift.S, 32) or (isinstance(address, ir.Op) and address.name in ("add", "sub")
                                         and address.args[0] == ir.Reg(lift.S, 32)):
        return False
    return True


class Builder:
    def __init__(self, program, leaders):
        self.program = program
        self.cart = program.cart
        self.result = program.found.result
        self.leaders = leaders                    # canonical addresses where a block of the timing model starts

    def function_id(self, node):
        return node_label(node, self.variants)

    @property
    def variants(self):
        """Every node's number among its address's nodes, the same in every function (a function's entry is
        its id)."""
        if not hasattr(self, "_variants"):
            nodes = set(self.program.entries)
            for body in self.program.bodies.values():
                nodes |= body
            found, counts = {}, {}
            for node in sorted(nodes, key=lambda n: (n[0], str(n[1:]))):
                found[node] = counts.get(node[0], 0)
                counts[node[0]] = found[node] + 1
            self._variants = found
        return self._variants

    def build(self, entry):
        body = self.program.bodies[entry]
        function = Function(self.function_id(entry), self.program.entries[entry])
        self.entry = entry
        self.current = function
        # the analysis's functions this one is code of: what follows a node here is what follows it in them (the
        # program's edges hold every function's through shared code: after a PLP, the flags each pushed)
        self.keys = [key for key in self.result.functions if entry in self.result.bodies.get(key, ())]
        predecessors = {}
        for node in body:
            for following in self.edges_of(node):
                if following in body:
                    predecessors.setdefault(following, set()).add(node)
        starts = {entry}
        for node in body:
            if node[0] in self.leaders or len(predecessors.get(node, ())) != 1:
                starts.add(node)
            following = self.edges_of(node)
            instruction = self.instruction(node)
            if len(following) != 1 or instruction.flow != dis.FLOW_NORMAL:
                starts.update(n for n in following if n in body)
            if instruction.mnemonic in ("mvn", "mvp"):        # a loop of its own: back to itself until A is $FFFF
                starts.add(node)
                starts.update(n for n in following if n in body)
        for start in sorted(starts & body, key=lambda n: (n[0], str(n[1:]))):
            block = Block(self.label(start))
            function.blocks[block.label] = block
            node = start
            while True:
                block.addresses.append(node[0])
                following = self.lift(function, block, node)
                if block.end is not None:
                    break
                if following is None or following not in body or following in starts:
                    self.flush(block)
                    block.end = self.transfer(following)
                    break
                node = following
        # the entry first
        first = function.blocks.pop(self.label(entry))
        function.blocks = {first.label: first, **function.blocks}
        # (the blocks of code only another function's flags reach: edges_of leaves them out)
        reached, work = set(), [first.label]
        while work:
            label = work.pop()
            if label not in reached:
                reached.add(label)
                work.extend(function.blocks[label].successors())
        function.blocks = {label: block for label, block in function.blocks.items() if label in reached}
        return function

    def leaves_d(self, entry):
        """Whether the function's own code sets D (TCD) and never pulls it back (PLD): it returns with another D
        than it was called with (Goof Troop's 00F343, an object's wait: TCD with the object's address its caller
        loaded, then RTS; the caller sets D again). The core, running it, leaves that D."""
        names = set()
        for node in self.program.bodies.get(entry, ()):
            instruction = self.program.found.result.instructions.get(node[0])
            if instruction is not None:
                names.add(instruction.mnemonic)
        return "tcd" in names and "pld" not in names

    def core_stub(self, entry):
        """A function the C cannot be written for (Unsupported): its code runs on the core from its entry until it
        returns, with the registers and flags the C has (core_call), as a call the stack pass refuses does."""
        address, m, x = entry
        function = Function(self.function_id(entry), self.program.entries[entry])
        block = Block(self.label(entry))
        block.addresses.append(address)
        block.statements = core_call(address, m is not False, x is not False, leaves_d=self.leaves_d(entry))
        block.end = ir.Return()
        function.blocks[block.label] = block
        function.core_stub = True
        return function

    def bank_zero_nodes(self):
        """The nodes the CPU runs with its program bank $00 (the slow mirror of a fast ROM's banks $80-$FF): from
        the vectors (an interrupt or the reset sets K to $00) until a long jump into another bank (JML) or a
        return; the code after a JSL too, and a JSR's callee. A game whose code runs in the fast banks gets there
        with a JML first: these few instructions are timed as reads of bank $00."""
        if hasattr(self, "_bank_zero"):
            return self._bank_zero
        vectors = {self.cart.canonical(address) for address in self.cart.vectors().values()} - {None}
        nodes = set().union(*self.program.bodies.values())
        work = [node for node in nodes if node[0] in vectors]
        found = set(work)
        while work:
            node = work.pop()
            instruction = self.result.instructions.get(node[0])
            if instruction is None or instruction.flow == dis.FLOW_RETURN:
                continue
            following = set(self.program.edges.get(node, ()))
            if instruction.mnemonic in ("jml",) or (instruction.mnemonic == "jmp" and instruction.length == 4):
                if instruction.target is None or instruction.target >> 16 != 0:
                    continue        # (into the bank the JML names: K is that bank from there)
            if instruction.flow == dis.FLOW_CALL and instruction.length == 3 and instruction.target is not None:
                callee = self.cart.canonical(instruction.target)
                following |= {entry for entry in self.program.entries if entry[0] == callee}
            for after in following:
                if after not in found:
                    found.add(after)
                    work.append(after)
        self._bank_zero = found if self.cart.fast_code() else set()
        return self._bank_zero

    def label(self, node):
        return node_label(node, self.variants)

    def instruction(self, node):
        return dis.decode(self.cart_memory(), node[0], node[1] is not False, node[2] is not False)

    def cart_memory(self):
        if not hasattr(self, "_memory"):
            from . import cartridge
            self._memory = cartridge.Memory(self.cart)
        return self._memory

    def transfer(self, node):
        """How execution gets to 'node': a jump in this function or a tail call."""
        if node in self.program.bodies[self.entry] and node != self.entry:
            return ir.Goto(self.label(node))
        if node in self.program.entries:
            if node == self.entry:
                return ir.Goto(self.label(node))
            call = ir.TailCall(self.function_id(node))
            # (a function that never returns, as the analysis has it (a thread's end): what the jump leaves on the
            # stack stays there, decompiler/stack.py)
            call.never_returns = not self.may_return(node)
            return call
        raise Unsupported(f"no code at {node[0]:06X} {node[1:]}")

    # ---- cycles ----

    def flush(self, block):
        pending = getattr(block, "pending", 0)
        fetches = getattr(block, "fetches", 0)
        if fetches and getattr(block, "bank_zero", False):
            # (code the CPU runs from bank $00 itself, slow ROM whatever the game's banks: bank_zero_nodes)
            block.statements.append(ir.Effect("cycles", (ir.const(8 * fetches, 32),)))
        elif fetches:
            block.statements.append(ir.Effect("fetch_cycles", (ir.const(fetches, 32), ir.const(self.bank, 32))))
        if pending:
            block.statements.append(ir.Effect("cycles", (ir.const(pending, 32),)))
        block.pending = 0
        block.fetches = 0

    def routine_extent(self, routine):
        """(first, end) of a table-call routine's own code: the instructions of its body as the analysis found it
        (else from the routine's address while they follow one another)."""
        instructions = self.result.instructions
        body = {address for key, nodes in self.result.bodies.items() if key[0] == routine
                for address, _, _ in nodes}
        if body:
            last = max(body)
            return routine, last + instructions[last].length
        end = routine
        while end in instructions:
            end += instructions[end].length
        return routine, end

    def routine_uses(self, start, end, m, x):
        """(what a table-call routine's code reads before it writes it, what it writes): registers A X Y D DB and
        the flags by the decompiler's names, its instructions taken in order (such a routine runs straight on to
        its jump), with M and X as its REP and SEP set them."""
        reads, writes = set(), set()
        body = sorted({address for key, nodes in self.result.bodies.items() if key[0] == start
                       for address, _, _ in nodes})
        address = start
        while address < end and (not body or address in body):
            lifter = lift.lift(self.cart_memory(), address, m, x, False)
            for statement in lifter.statements:
                for expression in ir.statement_expressions(statement):
                    for node in ir.walk(expression):
                        if isinstance(node, ir.Reg) and node.index in CORE_REGISTERS and node.index not in writes:
                            reads.add(node.index)
                        if isinstance(node, ir.Flag) and FLAG_NAMES.get(node.name) in CORE_FLAGS \
                                and FLAG_NAMES[node.name] not in writes:
                            reads.add(FLAG_NAMES[node.name])
                if isinstance(statement, ir.SetReg):
                    writes.add(statement.index)
                if isinstance(statement, ir.SetFlag):
                    if statement.name in FLAG_NAMES:
                        writes.add(FLAG_NAMES[statement.name])
                    if statement.name == "m" and isinstance(statement.value, ir.Const):
                        m = bool(statement.value.value)
                    if statement.name == "x" and isinstance(statement.value, ir.Const):
                        x = bool(statement.value.value)
            address = lifter.next_address
        return reads, writes

    def table_entries(self, routine, following, targets):
        """A table call's switch by entry number: (the number, from the registers at the call, as the routine
        works it out; {number: target node}), or None where the routine's dispatch is not known that well. The
        table is the one after this call (w65816/discover.py: Dispatch.entry)."""
        reader = self.program.found.table_calls.get(self.cart.canonical(routine))
        if reader is None:
            reader = self.program.found.table_calls.get(routine)
        d = getattr(reader[0], "dispatch", None) if reader is not None else None
        if d is None or not d.index or not d.stride:
            return None
        number = None
        for (name, part), coefficient in d.index:
            if name not in ("A", "X", "Y") or coefficient % d.stride:
                return None
            register = lift.reg({"A": lift.A, "X": lift.X, "Y": lift.Y}[name])
            byte = ir.trunc(register, 8) if part == "lo" else ir.trunc(ir.op("shr", (register, ir.const(8, 16)), 16), 8)
            term = ir.zext(byte, 16)
            if coefficient // d.stride != 1:
                term = ir.op("mul", (term, ir.const(coefficient // d.stride, 16)), 16)
            number = term if number is None else ir.op("add", (number, term), 16)
        r = following - 1
        ret = (r & 0xFF, (r >> 8) & 0xFF, (following >> 16) & 0xFF)
        by_address = {}
        for target in targets:
            by_address.setdefault(target[0], target)
        numbered = {}
        for n in range(256):
            try:
                found, _ = d.entry(n, ret, self.cart.read8, None)
            except Exception:                   # noqa: BLE001 (an entry the table cannot give ends it)
                break
            place = self.cart.canonical(found) if found is not None else None
            if place in by_address:
                numbered[n] = by_address[place]
            elif set(numbered.values()) >= set(by_address.values()):
                break
        if set(numbered.values()) != set(by_address.values()):
            return None
        return number, numbered

    def lift(self, function, block, node):
        """Lifts 'node' into 'block'; returns the node that follows it, or None when the block has ended."""
        address, m, x = node
        if node in getattr(self, "cut", {}).get(self.entry, ()):
            # (widths the analysis brings on a path the game never takes, with which the bytes read as other
            # instructions: the run stops there, decompile_65816.cut_misread)
            self.flush(block)
            block.statements.append(ir.Effect("invalid_flags", (ir.const(address, 32),)))
            block.end = ir.Return()
            return None
        if m is None or x is None:
            m, x = self.either_flags(node)
        if not block.statements and address in self.leaders:
            # (the block's address and its M and X, 4 where unknown: an interrupt taken here reads the address,
            # and a handler entered with the widths unknown asks the runtime for them)
            widths = 4 if m is None or x is None else int(m) << 1 | int(x)
            block.statements.append(ir.Effect("snes_block", (ir.const(address, 32), ir.const(widths, 8))))
        self.bank = address & 0xFF0000
        # (PB as the CPU has it: a game made for the fast ROM runs its code in banks $80-$FF, but where an
        # interrupt or the reset has just set it to $00: bank_zero_nodes)
        program_bank = self.bank
        if node in self.bank_zero_nodes():
            block.bank_zero = True
        elif self.cart.fast_code() and self.bank >> 16 <= 0x7D and self.cart.rom_offset(address) is not None:
            # (code in work RAM runs in the bank it is in: the system banks' low RAM is reached from a vector, K $00)
            program_bank |= 0x800000
        lifter = lift.lift(self.cart_memory(), address, m, x, False, program_bank)
        instruction = lifter.instruction
        canonical = Canonical(node, program_bank)
        control = lifter.control
        prefix = f"t{address:06X}_{self.variants[node]}_"
        drop_stack = control.kind in ("call", "return")
        if control.kind == "return" and address in self.program.found.dispatch \
                and address in getattr(self.program.found, "pushed_returns", ()):
            # (a return used as a jump to an address its own code pushed: what it pulls is gone from the stack
            # there, and the code it goes to starts with SP past it, as the function had it before the push (Turtles
            # in Time's 0091FC into work RAM, and 03818B, LDA table,Y; PHA; RTS))
            drop_stack = False
        computed = control.kind == "return" and address not in self.program.found.dispatch \
            and address in getattr(self.program.found, "computed_returns", ()) and m is not None and x is not None
        if computed:
            drop_stack = False      # (the pull is the code's own, of the address it pushed: below)
        if instruction.mnemonic == "xce":
            # the mode switch: the analysis knows the carry it takes (CLC before it: native mode, the C's); the
            # runtime keeps the mode, and the carry takes the old E
            carries = {state.carry for state in self.result.states.get(address, ())}
            if carries != {False}:
                raise Unsupported(f"{address:06X}: XCE into emulation mode, or with a carry not known")
            self.flush(block)
            block.statements.append(ir.SetFlag("cy", ir.op("helper:e_flag", (), 1)))
            block.statements.append(ir.Effect("native_mode"))
            block.pending = getattr(block, "pending", 0) + IDLE
            block.fetches = getattr(block, "fetches", 0) + 1
            return self.following_one(block, node)
        statements = lifter.statements
        if instruction.mnemonic == "tsc" and lifter.next_address in self.result.suspends:
            # a yield's S (analysis.analyze, threads): the value S has, followed from the function's start by the
            # stack pass (stack.STACK_VALUE); the game stores it, and may read it again (MMX2's HDMA reads a slot)
            value = ir.Reg(STACK_VALUE, lift.REGISTER_BITS[lift.S])

            def as_value(expression):
                return value if isinstance(expression, ir.Reg) and expression.index == lift.S else None
            for statement in statements:
                ir.map_statement(statement, as_value)
        if address in self.result.thread_switches or address in self.result.thread_ends \
                or address in self.result.scheduler_backs:
            # a switch: S from the thread's slot, which the runtime turns into its thread (below); a thread's end:
            # the scheduler's S, which its own code goes on with; the scheduler taking back the S it saved right
            # before its switch, which the C's switch (a call) comes back with: S as it was there (Goof Troop's
            # 00816A, LDA $0025; TCS after the yield's store, for TSC; STA $0025 before the switch at 0080DA)
            statements = [statement for statement in statements
                          if not (isinstance(statement, ir.SetReg) and statement.index == lift.S)]
            if address in self.result.scheduler_backs:
                # (the board has S as the yield left it: the scheduler's again, for the interrupt handlers' C)
                stack_set = ir.Effect("stack_set", (ir.Reg(STACK_VALUE, lift.REGISTER_BITS[lift.S]),))
                stack_set.origin = address
                statements = statements + [stack_set]
        for statement in statements:
            if isinstance(statement, ir.Effect) and statement.name in ("fetch", "idle", "idle_if", "check_int",
                                                                       "check_int_if", "implied"):
                if statement.name == "fetch":
                    block.fetches = getattr(block, "fetches", 0) + 1
                elif statement.name == "idle" or statement.name == "implied":
                    block.pending = getattr(block, "pending", 0) + IDLE
                elif statement.name == "idle_if":
                    block.statements.append(ir.Effect("cycles_if", (canonical.expression(
                        renamed(statement.args[0], prefix)), ir.const(IDLE, 32))))
                continue
            if stack_accesses(statement):
                # the stack is work RAM of bank 0 (8 cycles an access): its accesses' time is counted here, as
                # the stack pass makes them slots and calls and returns drop theirs
                block.pending = getattr(block, "pending", 0) + 8 * stack_accesses(statement)
            if drop_stack and touches_stack(statement):
                continue
            if isinstance(statement, ir.SetFlag) and statement.name in ("m", "x") \
                    and not isinstance(statement.value, ir.Const):
                # (PLP: the widths it pulls, for a switch on them where the node after it is one of several)
                if not hasattr(block, "pulled_widths"):
                    block.pulled_widths = {}
                block.pulled_widths[statement.name] = canonical.expression(renamed(statement.value, prefix))
            changed = canonical.statement(renamed_statement(statement, prefix))
            if changed is None:
                continue
            for access in accesses(changed):
                if may_reach_registers(access):
                    self.flush(block)
                    break
            if isinstance(changed, ir.SetReg) and changed.index == lift.S:
                # TCS, TXS: S from a register this block has just set to a constant (a new stack)
                source = changed.value
                if isinstance(source, ir.Op) and source.name == "add" and source.args[1] == ir.const(1, 32):
                    source = source.args[0]
                if isinstance(source, ir.Op) and source.name == "zext":
                    source = source.args[0]
                if isinstance(source, ir.Reg) and source.index in getattr(block, "constants", {}):
                    changed = ir.SetReg(lift.S, ir.const((block.constants[source.index].value & 0xFFFF) + 1, 32))
            if isinstance(changed, ir.SetReg) and changed.index != lift.S:
                block.constants = getattr(block, "constants", {})
                if isinstance(changed.value, ir.Const):
                    block.constants[changed.index] = changed.value
                else:
                    block.constants.pop(changed.index, None)
            changed.origin = address
            block.statements.append(changed)
            if isinstance(changed, ir.SetReg) and changed.index == lift.S and instruction.mnemonic in ("tcs", "txs"):
                # a new S: the board keeps it, for the interrupt handlers' C, whose S is the interrupted code's
                # (interrupt_stack: a call the core runs from the handler pushes where the console's would)
                # (Turtles in Time's NMI, whose code at 00915D jumps into work RAM by a pushed address and RTL)
                stack_set = ir.Effect("stack_set", (ir.Reg(STACK_VALUE, lift.REGISTER_BITS[lift.S]),))
                stack_set.origin = address
                block.statements.append(stack_set)
        following = self.edges_of(node)
        kind = control.kind
        if address in self.result.thread_ends:
            # a thread's end (analysis.analyze): a yield that no switch resumes; the scheduler goes on after its
            # switch with the code after this TCS (thread_site() is its address). The runtime frees the thread's C
            # stack when the scheduler starts a thread with the same S again (snes_runtime.h)
            self.flush(block)
            effect = ir.Effect("thread_yield", (ir.const(address, 32),) + register_arguments()
                               + (ir.Reg(STACK_VALUE, lift.REGISTER_BITS[lift.S]),))
            effect.origin = address
            block.statements.append(effect)
            block.end = unreached()
            return None
        if address in self.result.suspends:
            # a yield: the thread waits in its own C stack until a switch resumes it, then goes on (the resume's
            # code: analysis.analyze); the registers it has go to the scheduler, after its switch
            self.flush(block)
            # (and S: the runtime knows the waiting thread by it, as the switch that resumes it loads it)
            effect = ir.Effect("thread_yield", (ir.const(address, 32),) + register_arguments()
                               + (ir.Reg(STACK_VALUE, lift.REGISTER_BITS[lift.S]),))
            effect.origin = address
            block.statements.append(effect)
            return self.following_one(block, node)
        if address in self.result.thread_switches:
            # a switch: the runtime starts the thread (the code after the TCS, a function: the registers are
            # its arguments) or resumes it, and comes back at the next yield, with the registers that yield had
            # and its address: the code after that yield's store is what follows
            self.flush(block)
            effect = ir.Effect("thread_switch", (ir.trunc(lift.reg(lift.A), 16), ir.const(lifter.next_address, 32))
                               + register_arguments())
            effect.origin = address
            block.statements.append(effect)
            for statement in registers_back(banks=True):
                statement.origin = address
                block.statements.append(statement)
            stores = {(after, m_after, x_after): store
                      for store, (after, m_after, x_after) in self.result.suspends.items()}
            block.end = ir.Switch(ir.op("helper:thread_site", (), 32),
                                  {stores[following_node]: self.transfer_label(self.current, following_node)
                                   for following_node in sorted(following, key=repr) if following_node in stores})
            return None
        if node in self.program.tail_switches:
            self.flush(block)
            targets = self.program.tail_switches[node]
            numbered = None if control.address is not None \
                else self.table_entries(instruction.target, lifter.next_address, targets)
            if control.address is not None:
                subject = canonical.expression(renamed(control.address, prefix))
            elif numbered is not None:
                subject, numbered = numbered
                # the routine itself runs on the core (its time, the scratch bytes it writes, the registers it
                # leaves): from the call, with the call's return address on the stack, until it leaves its code;
                # the switch takes the entry number the registers gave before
                saved = ir.Temp(prefix + "entry", 16)
                block.statements.append(ir.SetTemp(saved, canonical.expression(subject)))
                start, end = self.routine_extent(self.cart.canonical(instruction.target))
                pushed = 3 if instruction.length == 4 or kind != "call" else 2     # (JSL, or a long call by hand)
                for statement in core_call(instruction.target, m, x, ("core_table_call", start, end,
                                                                      lifter.next_address, pushed),
                                           self.routine_uses(start, end, m, x)):
                    statement.origin = address
                    block.statements.append(statement)
                subject = saved
            else:
                subject = ir.op("helper:table_target", (ir.const(instruction.target, 32),
                                                        ir.trunc(lift.reg(lift.A), 16)), 32)
            cases = {}
            # (a long call made by hand, analysis.analyze: a call as JSR (abs,X) is, whose return address the code
            # pushed itself, three bytes the callee's RTL pulls)
            hand = self.result.hand_calls.get(address) if control.address is not None else None

            def returned(block_, returns):
                """The end of a block that called one of the targets: on with the widths it returns with."""
                if hand is not None:
                    pulled = ir.SetReg(lift.S, ir.op("add", (lift.reg(lift.S), ir.const(3, 16)), 16))
                    pulled.origin = address
                    block_.statements.append(pulled)
                after = sorted((node for node in following if returns is None or (node[1], node[2]) in returns),
                               key=repr) or sorted(following, key=repr)
                if not after:
                    block_.end = ir.Return()
                elif len(after) == 1 or len({node[0] for node in after}) != 1 \
                        or any(None in node[1:] for node in after):
                    block_.end = self.transfer(after[0])
                else:
                    block_.end = ir.Switch(ir.op("helper:mx_flags", (), 8),
                                           {int(node[1]) * 2 + int(node[2]): self.transfer_label(function, node)
                                            for node in after})

            for target in targets:
                label = ("tail", target)
                # (a target kept inside: code of this function, a jump to it; else a function, a tail call)
                function.blocks[label] = Block(label, end=self.transfer(target) if kind != "call" and hand is None
                                               else ir.TailCall(self.function_id(target)))
                if numbered is None:
                    cases[target[0]] = label
            for number, target in (numbered or {}).items():
                cases[number] = ("tail", target)
            if (kind == "call" or hand is not None) and control.address is not None:
                # JSR (abs,X): each case a call, then on with the widths that callee returns with (one way, or a
                # switch on the runtime's where it returns with either: the callee gives them, exit_widths)
                for target in targets:
                    label = ("call", target, address)
                    call = ir.Call(target=self.function_id(target))
                    # (JSR (abs,X): its return address, for S's value: stack.STACK_VALUE; pushed already by hand)
                    call.pushes = 2 if hand is None else 0
                    if hand is not None:
                        # (the address the code pushed, as a JSL would have: for a callee that reads it)
                        call.return_address = ((hand - 1) & 0xFFFF) | (program_bank & 0xFF0000)
                    call.origin = address
                    block_ = Block(label, [call])
                    function.blocks[label] = block_
                    returned(block_, self.result.exits.get(target))
                    cases[target[0]] = label
            block.end = ir.Switch(subject, cases)
            if control.address is not None and numbered is None \
                    and self.program.found.kinds.get(address) == "RAM pointer" \
                    and (kind in ("call", "jump")) and instruction.mnemonic in ("jmp", "jml", "jsr"):
                # the pointer is one the game keeps in work RAM, and the code that writes it is not all the ROM
                # shows: a target that is none of those found runs on the core, until it returns (as a call's does;
                # a jump's returns for this function)
                # (the switch is on what the runtime's known_target gives: the target where it is one of the cases,
                # else UNKNOWN_TARGET, the case that runs it on the core; vectors.c has the cases for it)
                core = Block(("core", address))
                if hand is not None:
                    back, size = ((hand - 1) & 0xFFFF) | (program_bank & 0xFF0000), 3
                elif kind == "call":
                    back, size = (address + 2) & 0xFFFF, 2
                else:
                    back, size = None, 0
                for statement in core_jump(ir.op("helper:unknown_target", (), 32), m, x,
                                           pushes=2 if kind == "call" else 0, back=back, size=size):
                    statement.origin = address
                    core.statements.append(statement)
                if kind == "call" or hand is not None:
                    returned(core, None)
                else:
                    core.end = ir.Return()
                    core.end.origin = address
                    core.end.pops = 3 if instruction.mnemonic == "jml" else 2
                    left_by_core(core, core.end.pops)
                    core.end.widths = None
                function.blocks[core.label] = core
                if not hasattr(function, "known_targets"):
                    function.known_targets = {}
                function.known_targets[address] = sorted(case for case in cases if isinstance(case, int))
                cases[UNKNOWN_TARGET] = core.label
                block.end.address = ir.op("helper:known_target", (ir.const(address, 32), subject), 32)
            if kind == "return" and instruction.mnemonic in ("rts", "rtl"):
                # (a return used as a jump: what it pulls, the pull itself dropped as a return's is; where S stands
                # at the function's start there, it is the function's return: stack.returns_through_slots)
                block.end.pops = 3 if instruction.mnemonic == "rtl" else 2
                block.end.widths = None if m is None or x is None else int(m) << 1 | int(x)
            return None
        if kind == "next":
            return next(iter(following), None) if len(following) == 1 else self.ended(block, following)
        if kind == "goto":
            return next(iter(following), None) if len(following) == 1 else self.ended(block, following)
        if kind == "branch":
            self.flush(block)
            condition = canonical.expression(renamed(control.condition, prefix))
            taken = node if control.target == address else self.find(following, self.cart.canonical(control.target))
            on = self.find(following, lifter.next_address)
            if taken is None or on is None:
                # a branch the analysis knows goes one way only
                only = taken if taken is not None else on
                block.end = self.transfer(only)
                return None
            block.end = ir.Branch(condition, self.transfer_label(function, taken),
                                  self.transfer_label(function, on))
            return None
        if kind == "call":
            target = self.cart.canonical(control.target) if control.target is not None else None
            if target is None and control.target is not None:
                # code the game builds in RAM (or reads from elsewhere): the runtime runs it, as the CPU would,
                # with the registers and flags the C keeps
                self.flush(block)
                for statement in core_call(control.target, m, x, uses=ram_routine_uses(control.target, m, x),
                                           pushes=3 if instruction.length == 4 else 2):
                    statement.origin = address
                    block.statements.append(statement)
                return next(iter(following), None) if len(following) == 1 else self.ended(block, following)
            if target is None and control.address is not None and instruction.mnemonic == "jsr" \
                    and m is not None and x is not None:
                # a call through a table none of whose entries the decompiler could read: the core runs the entry
                # the game takes, until it returns (International Superstar Soccer Deluxe's 00B508, JSR ($B519,X))
                self.flush(block)
                for statement in core_jump(canonical.expression(renamed(control.address, prefix)), m, x, pushes=2,
                                           back=(address + 2) & 0xFFFF, size=2):
                    statement.origin = address
                    block.statements.append(statement)
                return next(iter(following), None) if len(following) == 1 else self.ended(block, following)
            if target is None:
                raise Unsupported(f"{address:06X}: {instruction.text}: a call with no target")
            callee = (target, m, x)
            if callee not in self.program.entries:
                raise Unsupported(f"{address:06X}: {instruction.text}: no function {callee}")
            self.flush(block)
            # (the return address as the call pushes it, for a callee that reads it (PLA, then a jump: it returns past
            # its caller): JSR the address of its own last byte, JSL that with the program bank above it)
            pushed = (lifter.next_address - 1) & 0xFFFF
            if instruction.length == 4:
                pushed |= program_bank & 0xFF0000
            call = ir.Call(target=self.function_id(callee), return_address=pushed)
            call.origin = address
            call.pushes = 3 if instruction.length == 4 else 2     # (the return address: stack.STACK_VALUE)
            block.statements.append(call)
            if not following:
                block.end = unreached()     # (the callee never returns: nothing follows the call)
                return None
            if len(following) == 1:
                return next(iter(following))
            return self.ended(block, following)
        if kind == "return" and computed and instruction.mnemonic in ("rts", "rtl"):
            # a return to an address the code pushed from what it read in RAM, its own return address pulled before
            # (PLX; DEA; PHA; RTS): the code there is its caller's, which goes on at it instead of after the call.
            # The core runs it, from S past what the return pulled, until it returns for the caller; the function
            # then returns past its caller, SP two bytes up where it ends (decompiler/stack.py; International
            # Superstar Soccer Deluxe's 04FC61, whose caller at 04F966 goes on at 04F956 when $3A says so)
            self.flush(block)
            for statement in core_jump(canonical.expression(renamed(control.address, prefix)), m, x):
                statement.origin = address
                block.statements.append(statement)
            block.end = ir.Return()
            block.end.origin = address
            block.end.pops = 3 if instruction.mnemonic == "rtl" else 2
            block.end.widths = int(m) << 1 | int(x)
            return None
        if kind == "return":
            self.flush(block)
            block.end = ir.Return()
            block.end.origin = address
            # (what the return pulls: the return address of the call that entered the function; a function that
            # has pulled as much more before it leaves past its caller, decompiler/stack.py)
            block.end.pops = 3 if instruction.mnemonic == "rtl" else 2
            block.end.widths = None if m is None or x is None else int(m) << 1 | int(x)
            if instruction.mnemonic == "rti":
                block.end = ir.InterruptReturn(ir.const(0, 32))   # (RTI pulls only what the interrupt pushed)
            return None
        if kind == "jump" and instruction.mnemonic in ("brk", "cop"):
            # a software interrupt the analysis finds no handler for: the runtime's (the game never gets there)
            self.flush(block)
            block.statements.append(ir.Effect(instruction.mnemonic, (ir.const(address, 32),)))
            block.end = unreached()
            return None
        if kind == "jump" and instruction.mnemonic == "jmp" and control.address is not None \
                and m is not None and x is not None and not following:
            # a jump through memory with no targets known (JMP (a), JMP (a,X)): the core runs the code it goes to,
            # which returns for this function, as the analysis takes it to (analysis.analyze; International
            # Superstar Soccer Deluxe's 0483BE, JMP ($83BF,X))
            self.flush(block)
            for statement in core_jump(canonical.expression(renamed(control.address, prefix)), m, x):
                statement.origin = address
                block.statements.append(statement)
            block.end = ir.Return()
            block.end.origin = address
            block.end.pops = 2
            left_by_core(block, 2)
            block.end.widths = int(m) << 1 | int(x)
            return None
        if kind == "jump":
            raise Unsupported(f"{address:06X}: {instruction.text}: a jump through memory with no targets")
        if kind == "halt":
            self.flush(block)
            block.end = unreached()
            return None
        raise Unsupported(f"{address:06X}: control {kind}")

    def either_flags(self, node):
        """Flags to lift a node with where the analysis does not know M or X (an interrupt handler's first
        instructions): any, when the instruction does the same under each value the unknown flag may have, but
        for reading M and X themselves (PHP), which the runtime answers (helper:m_flag, helper:x_flag)."""
        address, m, x = node
        lifts = []
        for try_m in ((m,) if m is not None else (True, False)):
            for try_x in ((x,) if x is not None else (True, False)):
                lifter = lift.lift(self.cart_memory(), address, try_m, try_x, False)
                text = repr([s for s in lifter.statements if not (isinstance(s, ir.SetFlag) and s.name in "mx")])
                lifts.append((lifter.instruction.length, repr(lifter.control), text))
        if len(set(lifts)) != 1:
            raise Unsupported(f"{address:06X}: depends on a flag the analysis does not know (M {m}, X {x})")
        return (True if m is None else m), (True if x is None else x)

    def may_return(self, node):
        """Whether code from 'node' may come to a return (RTS, RTL, RTI), on the program's edges (a call's: the
        code after it)."""
        if not hasattr(self, "_returning"):
            # (the nodes a return is reached from: back from each return, on the edges reversed)
            back = self.program.predecessors()
            work = [n for n in set().union(*self.program.bodies.values()) if self.result.instructions.get(n[0]) is not None
                    and self.result.instructions[n[0]].flow == dis.FLOW_RETURN
                    and n[0] not in self.program.found.dispatch]
            self._returning = set(work)
            while work:
                for before in back.get(work.pop(), ()):
                    if before not in self._returning:
                        self._returning.add(before)
                        work.append(before)
        return node in self._returning

    def edges_of(self, node):
        """What follows 'node' in this function: the program's edges, as far as the analysis's functions this one
        is code of have them (all of them where those have none)."""
        following = self.program.edges.get(node, set())
        if len(following) < 2 or not self.keys:
            return following
        own = set()
        for key in self.keys:
            own |= self.result.edges.get(key, {}).get(node, set())
        return following & own or following

    def following_one(self, block, node):
        following = self.edges_of(node)
        return next(iter(following), None) if len(following) == 1 else self.ended(block, following)

    def ended(self, block, following):
        """A node followed by several, at the same address (a call whose callee returns with M or X set one way or
        another): a switch on the flags the runtime has (helper:mx_flags, M x 2 + X), to the code for each."""
        if len({node[0] for node in following}) != 1 or any(None in node[1:] for node in following):
            raise Unsupported(f"{block.addresses[-1]:06X}: followed by {len(following)} ways: {sorted(following, key=repr)}")
        self.flush(block)
        function = self.current
        widths = ir.op("helper:mx_flags", (), 8)
        pulled = getattr(block, "pulled_widths", {})
        last = self.result.instructions.get(block.addresses[-1])
        if last is not None and last.mnemonic == "plp" and set(pulled) == {"m", "x"}:
            # (after a PLP, the widths are those of the byte it pulled, which the C has: the runtime's are what the
            # code before it last set. MMX2's 00B28F: PHP in a loop that runs with 16-bit A once, 8-bit after)
            widths = ir.op("or", (ir.op("shl", (ir.zext(pulled["m"], 8), ir.const(1, 8)), 8),
                                  ir.zext(pulled["x"], 8)), 8)
        block.end = ir.Switch(widths,
                              {int(node[1]) * 2 + int(node[2]): self.transfer_label(function, node)
                               for node in following})
        return None

    @staticmethod
    def find(following, address):
        for node in following:
            if node[0] == address:
                return node
        return None

    def transfer_label(self, function, node):
        end = self.transfer(node)
        if isinstance(end, ir.Goto):
            return end.target
        label = ("tail", node)
        function.blocks[label] = Block(label, end=end)
        return label


def renamed(expression, prefix):
    def change(n):
        if isinstance(n, ir.Temp):
            return ir.Temp(prefix + n.name, n.bits)
        return None
    return rewrite(expression, change)


def renamed_statement(statement, prefix):
    if isinstance(statement, ir.SetTemp):
        return ir.SetTemp(ir.Temp(prefix + statement.temp.name, statement.temp.bits),
                          renamed(statement.value, prefix))
    import copy
    statement = copy.copy(statement)
    ir.map_statement(statement, lambda n: ir.Temp(prefix + n.name, n.bits) if isinstance(n, ir.Temp) else None)
    return statement


def accesses(statement):
    """The addresses a statement reads or writes memory at."""
    found = []
    if isinstance(statement, ir.Store):
        found.append(statement.address)
    for expression in ir.statement_expressions(statement):
        for node in ir.walk(expression):
            if isinstance(node, ir.Load):
                found.append(node.address)
    return found
