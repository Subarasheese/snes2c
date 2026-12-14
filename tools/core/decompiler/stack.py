"""
Name:        stack.py
Description: follows the V60 stack pointer through each function and turns stack memory into slots
Version:     0.1.0
Created:     11-10-2026
Modified:    24-11-2026
Author:      Sebastian Toyos

The game passes nothing on the stack: it saves registers there (PUSH, PUSHM) and the V60 keeps return
addresses there. Knowing how far SP is from where it stood when the function started, every push,
pop and [SP] access becomes a numbered slot (ir.Stack / ir.SetStack) that data flow treats like a
register, and SP itself drops out. Slot 0 holds the caller's return address. A call leaves SP where
it was. Code that sets SP to an address of its own (boot) starts a new stack there. A function that
drops its own return address before returning (add.w #4, SP; rsr) returns from its caller as well:
link_caller_exits makes its callers return too.
"""
import copy

from v60 import ir

from . import cpu

NEW_STACK = -0x100000    # slot offsets after code sets SP itself: far from anything the caller's stack holds
# a block that starts by setting SP to an address of its own takes any SP in: ways with SP in different places
# may meet there (The Simpsons' Z80, whose failed self test loops back to its LD SP); off by default, where such
# ways are an error (decompile_sound.py sets it from the profile's SOUND_STACK_RESTARTS)
RESTARTS = False
MEMORY_SP = 32           # the register SP becomes in a function whose stack stays in memory (the V60; the 68000's
                         # to_memory())
# the registers a frame may go through (the 68000's LINK An: An = SP, the frame's places An+n, UNLK gives SP back):
# one set to a stack address is followed as that offset, its loads and stores are slots; empty (the V60, the Z80,
# Konami's) such a register is not followed (m68000/decompile.py sets it from the profile's LINK_FRAMES)
FRAME_REGISTERS = frozenset()
# the stack's temporaries are followed where memory is read and written too, not only where a stack address is
# computed (the 68000's pushes and "($n,A7)" reads go through one); off, as before (decompiler/stackargs.py)
STACK_ARGUMENTS = False
# a function whose stack addresses serve as values (a buffer's address handed to a callee or walked with an address
# register: the marker the C writer refuses) keeps its slots for the data flow and is marked memory_frame, for
# to_memory() to put its frame in memory once the slots have served (m68000/decompile.py sets it from the profile's
# MEMORY_STACK; off, as before)
ADDRESSES_IN_MEMORY = False
UNWIND_TO = 34           # where the code a non-local exit returns to goes on (link_caller_exits), 0 where it does not
LEFT_CALLER = 33         # a register the V60 does not have: set when the function just called returned for
                         # its caller too (link_caller_exits)
# a register that holds SP's value, for code that reads it as a value (the 65816's TSC where a thread yields: the
# S it stores is the game's to see): kept as the value SP has at the function's start plus the offset it stands at,
# and at a call what the callee starts with (less what the call pushes: the call's 'pushes'); a variable of each
# function (decompile sets it preserved), so a callee's never comes back. None: SP's value is not followed
STACK_VALUE = None
# what SP is above the value STACK_VALUE follows: the 65816's lift keeps SP at the last byte pushed, one above S
STACK_VALUE_BIAS = 0
# the master cycles a byte of the stack takes to read or write (the 65816's work RAM: 8), for the accesses through a
# frame register (WRAP_BITS) that become slots
FRAME_ACCESS_CYCLES = 8
# the width the stack's addresses wrap at, where registers narrower than an address hold them (the 65816's: S is 16
# bits, TSC and TSX copy it to A and X, TCS and TXS give it back, TCD makes it the direct page; FRAME_REGISTERS are
# then A, X, Y and D): the offsets go through those registers' truncations and masks, through sums with constants
# of the registers' width, and through the ADC and SBC helpers (STACK_ARITHMETIC) where the carry and the decimal
# flags are constants the block set. None: an offset is a sum with a constant of the address's own width only
WRAP_BITS = None
# helper name -> 'add' or 'sub': the runtime's ADC and SBC (A, V, carry, decimal), which are a plain sum or difference
# where the decimal flag is clear (SBC subtracts one more when the carry is clear)
STACK_ARITHMETIC = {}
# where the decimal flag is not a constant of the block, it is taken as clear (no compiler adds to a stack address in
# decimal mode), and a check says so: a temporary DECIMAL_CHECK_n set to the flag, which the caller of the pass finds
# again once the decimal flag is known (w65816/banks.py), the value it must have being 0
ASSUMED = "?decimal"
DECIMAL_CHECK = "decimal_clear_"


# a function that sets SP to an address of its own and later gives it back from where it saved it (the 65816's TSC;
# STA $04 ... LDA #$03DF; TCS, pushes that fill a table, then LDA $04; TCS) keeps SP in memory in between: SP is
# STACK_VALUE (plus STACK_VALUE_BIAS), its pushes and pulls the console's memory, and the slots go on from where it
# was saved once it is back; off, where such code starts a stack of its own (NEW_STACK) (w65816 sets it)
MOVED_STACKS = False
MOVED = "moved"
# where SP is in memory (MOVED), what an interrupt pushes lands in the table the code fills: a function of
# STACK_VALUE's register that gives the statement to put before each point an interrupt may come at
# (cpu.current.interrupt_effects), which hands the runtime S and the registers as they are there; or None
MOVED_STATE = None         # SP where MOVED_STACKS keeps it in memory


class StackError(Exception):
    pass


# A function that stores its stack's address for other code (TSC; INA; STA $142A, and no TCS from it of its own) has
# its pushes read and written there by that code: the address of the word it pushed, through which a callee changes
# it (International Superstar Soccer Deluxe's task scheduler at 00AF06: the next task's address it pushed, PEI ($3E),
# which the code that makes a task rewrites through $142A). Its slots are then also the console's memory: each
# store to one is stored there too, at STACK_VALUE's address for it, and each read of one reads that memory. Off by
# default (the 65816's: decompile_65816.py).
REAL_FRAMES = False
_real = False       # (slots(): the function being rewritten is one of those)


def gives_stack_address(function):
    """Whether REAL_FRAMES applies: the function stores a copy of SP (or a sum with it: TSC; INA; STA) somewhere
    and never sets SP from what it reads back there."""
    if not REAL_FRAMES or STACK_VALUE is None or WRAP_BITS is None:
        return False
    saved, restored = set(), set()
    for block in function.blocks.values():
        copies, defined = set(), {}     # (the registers and temporaries, by name, that hold SP)

        def holds(value):
            # (what is read through SP is not SP: a pull)
            if any(isinstance(node, ir.Load) for node in ir.walk(value)):
                return False
            return any(isinstance(node, ir.Reg) and (node.index == cpu.current.sp or node.index in copies)
                       or isinstance(node, ir.Temp) and node.name in copies for node in ir.walk(value))

        for statement in block.statements:
            if isinstance(statement, ir.SetTemp):
                defined[statement.temp.name] = statement.value
                if holds(statement.value):
                    copies.add(statement.temp.name)
            if isinstance(statement, ir.Store) and holds(statement.value):
                saved.add(repr(statement.address))
            if isinstance(statement, ir.SetReg):
                if statement.index == cpu.current.sp:
                    held = {node.index for node in ir.walk(statement.value) if isinstance(node, ir.Reg)}
                    if len(held) == 1 and ("reg", next(iter(held))) in defined:
                        restored |= loads_in(defined[("reg", next(iter(held)))],
                                             {k: v for k, v in defined.items() if isinstance(k, str)}) or set()
                    continue
                defined[("reg", statement.index)] = statement.value
                if holds(statement.value):
                    copies.add(statement.index)
                else:
                    copies.discard(statement.index)
    return bool(saved - restored)


def real_place(offset, sp):
    """The console's address of the slot at 'offset' where SP stands at 'sp', or None where it is not one of the
    function's own stack as it found it."""
    if not _real or not isinstance(sp, int) or not -0x1000 < sp < 0x1000 or not -0x1000 < offset < 0:
        return None
    return ir.zext(real_value(offset, sp, cpu.current.register_bits[STACK_VALUE]), 32)


def moves_stack(function):
    """Whether MOVED_STACKS applies: the function sets SP to a constant, stores SP somewhere (a register copied
    from SP, then stored: TSC; STA $04) and sets SP from what it reads back there (LDA $04; TCS)."""
    if not MOVED_STACKS or STACK_VALUE is None:
        return False
    constant, saved, restored = False, set(), set()
    for block in function.blocks.values():
        copies, defined = set(), {}
        for statement in block.statements:
            if isinstance(statement, ir.SetTemp):
                defined[statement.temp.name] = statement.value
            if isinstance(statement, ir.Store):
                held = {node.index for node in ir.walk(statement.value) if isinstance(node, ir.Reg)}
                if held and held <= copies:
                    saved.add(repr(statement.address))
            if isinstance(statement, ir.SetReg):
                if statement.index == cpu.current.sp:
                    if isinstance(statement.value, ir.Const):
                        constant = True
                    held = {node.index for node in ir.walk(statement.value) if isinstance(node, ir.Reg)}
                    if len(held) == 1 and ("reg", next(iter(held))) in defined:
                        restored |= loads_in(defined[("reg", next(iter(held)))],
                                             {k: v for k, v in defined.items() if isinstance(k, str)}) or set()
                    continue
                defined[("reg", statement.index)] = statement.value
                if mentions_sp(statement.value):
                    copies.add(statement.index)
                else:
                    copies.discard(statement.index)
    return constant and bool(saved & restored)


def in_memory(node):
    """A rebuild() change for code where SP is in memory (MOVED): SP is STACK_VALUE plus STACK_VALUE_BIAS."""
    if isinstance(node, ir.Reg) and node.index == cpu.current.sp:
        register = ir.Reg(STACK_VALUE, cpu.current.register_bits[STACK_VALUE])
        return ir.op("add", (register, ir.const(STACK_VALUE_BIAS, register.bits)), register.bits)
    return None


def loads_in(expression, temps):
    """The addresses (as text) of the memory 'expression' reads, through the temporaries 'temps' defines; None where
    it reads anything but memory and constants."""
    found = set()
    for node in ir.walk(expression):
        if isinstance(node, ir.Load):
            found.add(repr(node.address))
        elif isinstance(node, ir.Temp):
            if node.name not in temps:
                return None
            inner = loads_in(temps[node.name], temps)
            if inner is None:
                return None
            found |= inner
        elif isinstance(node, ir.Reg) and not any(isinstance(n, ir.Load) and node in list(ir.walk(n.address))
                                                  for n in ir.walk(expression)):
            return None
    return found


MAX_DEPTH_COPIES = 64       # blocks copied per function where ways with SP in different places meet


def constant_of(expression, flags):
    """The value of an expression of constants (and of the flags 'flags' knows), or None."""
    if isinstance(expression, ir.Const):
        return expression.value
    if isinstance(expression, ir.Flag):
        return (flags or {}).get(expression.name)
    if not isinstance(expression, ir.Op):
        return None
    values = [constant_of(arg, flags) for arg in expression.args]
    if any(value is None for value in values):
        return None
    full = (1 << expression.bits) - 1
    name = expression.name
    if name in ("zext", "trunc"):
        return values[0] & full
    if name in ("add", "sub", "xor", "and", "or") and len(values) >= 2:
        result = values[0]
        for value in values[1:]:
            result = {"add": result + value, "sub": result - value, "xor": result ^ value, "and": result & value,
                      "or": result | value}[name]
        return result & full
    return None


def wrapped_offset(expression, sp, temps, frames, flags):
    """offset_of() where addresses wrap at WRAP_BITS (see WRAP_BITS)."""
    wrap = 1 << WRAP_BITS

    def near(offset):    # (the offset the wrapped value stands for: the one nearest SP)
        return sp + ((offset - sp + wrap // 2) % wrap) - wrap // 2

    if isinstance(expression, ir.Reg) and expression.index == cpu.current.sp:
        return sp
    if isinstance(expression, ir.Reg) and frames and expression.index in frames:
        return frames[expression.index]
    if isinstance(expression, ir.Temp) and temps:
        return temps.get(expression.name)
    if not isinstance(expression, ir.Op):
        return None
    name, args = expression.name, expression.args
    if name == "zext" or (name == "trunc" and expression.bits >= WRAP_BITS):
        inner = wrapped_offset(args[0], sp, temps, frames, flags)
        return None if inner is None else near(inner) if name == "trunc" else inner
    if name == "and" and len(args) == 2:
        mask = constant_of(args[1], flags)
        inner = wrapped_offset(args[0], sp, temps, frames, flags)
        return near(inner) if inner is not None and mask is not None and mask & (wrap - 1) == wrap - 1 else None
    if name in STACK_ARITHMETIC and len(args) == 4:
        carry, decimal = constant_of(args[2], flags), constant_of(args[3], flags)
        if carry is None or decimal not in (0, None) or expression.bits < WRAP_BITS:
            return None
        if decimal is None and flags is not None:
            flags[ASSUMED] = True    # (the decimal flag taken as clear: the slots walk has it checked)
        if STACK_ARITHMETIC[name] == "add":
            sum_ = ir.op("add", (args[0], args[1], ir.const(carry, expression.bits)), expression.bits)
        else:
            sum_ = ir.op("sub", (args[0], args[1], ir.const(1 - carry, expression.bits)), expression.bits)
        inner = wrapped_offset(sum_, sp, temps, frames, flags)
        return None if inner is None else near(inner)
    if name in ("add", "sub") and expression.bits >= WRAP_BITS:
        offset, found = 0, False
        for place, arg in enumerate(args):
            sign = -1 if name == "sub" and place else 1
            value = constant_of(arg, flags)
            if value is not None:
                offset += sign * value
                continue
            inner = wrapped_offset(arg, sp, temps, frames, flags)
            if inner is None or found or sign < 0:
                return None
            offset, found = offset + inner, True
        return near(offset) if found else None
    return None


def offset_of(expression, sp, temps=None, frames=None, flags=None):
    """The stack offset 'expression' computes when SP is 'sp' bytes from the start, or None.
    'temps' maps temporaries already known to hold stack addresses to their offsets, 'frames' the frame
    registers (FRAME_REGISTERS) that hold one, 'flags' the flags known to be constants there (WRAP_BITS)."""
    if WRAP_BITS is not None:
        return wrapped_offset(expression, sp, temps, frames, flags)
    bits = cpu.current.address_bits
    if isinstance(expression, ir.Reg) and expression.index == cpu.current.sp:
        return sp
    if isinstance(expression, ir.Reg) and frames and expression.index in frames:
        return frames[expression.index]
    if isinstance(expression, ir.Temp) and temps:
        return temps.get(expression.name)
    if isinstance(expression, ir.Op) and expression.name in ("add", "sub") and expression.bits == bits:
        base, amount = expression.args
        if isinstance(amount, ir.Const):
            inner = offset_of(base, sp, temps, frames)
            if inner is not None:
                delta = amount.value if amount.value < 1 << (bits - 1) else amount.value - (1 << bits)
                return inner + delta if expression.name == "add" else inner - delta
    return None


def stack_value_moved(change, origin):
    """STACK_VALUE moved by 'change' bytes (SP's push or pull, a call's return address)."""
    register = ir.Reg(STACK_VALUE, cpu.current.register_bits[STACK_VALUE])
    value = ir.op("add" if change > 0 else "sub", (register, ir.const(abs(change), register.bits)), register.bits)
    return stack_value_set(value, origin)


def stack_value_set(value, origin):
    statement = ir.SetReg(STACK_VALUE, value)
    if hasattr(origin, "origin"):
        statement.origin = origin.origin
    return statement


def redirect(end, old, new):
    """Sends the ways of a block end that go to 'old' to 'new' instead."""
    if isinstance(end, ir.Goto) and end.target == old:
        end.target = new
    elif isinstance(end, ir.Branch):
        end.target = new if end.target == old else end.target
        end.otherwise = new if end.otherwise == old else end.otherwise
    elif isinstance(end, ir.Switch):
        end.cases = {case: new if target == old else target for case, target in end.cases.items()}


def slot_reader(sp, frames=None, temps=None):
    """A rebuild() change that turns reads of stack memory into slots."""
    def change(node):
        if isinstance(node, ir.Load):
            offset = offset_of(node.address, sp, temps, frames)
            if offset is not None:
                place = real_place(offset, sp)
                if place is not None:
                    return ir.Load(place, node.bits)    # (REAL_FRAMES: other code may have written it)
                return ir.Stack(offset, node.bits)
        return None
    return change


def mentions_sp(expression):
    return any(isinstance(node, ir.Reg) and node.index == cpu.current.sp for node in ir.walk(expression))


def analyse(function):
    """Rewrites 'function' in place; returns the SP offset at the start of each block. A function whose
    stack addresses serve as values (an address into the frame handed on, SP set to a register that walked
    the frame) keeps its stack in memory instead: SP becomes MEMORY_SP, a register the whole program
    shares, and pushes, pops and [SP] accesses go to memory, as on the V60 (code the game never calls is
    all that does it)."""
    if MEMORY_SP not in cpu.current.registers:
        if moves_stack(function):
            # (SP kept in memory where the function moves it (MOVED_STACKS); where even that cannot be followed,
            # the slots as before)
            before = copy.deepcopy(function.blocks)
            try:
                return slots(function)
            except StackError:
                function.blocks = before
                return slots(function, moving=False)
        return slots(function)
    if ADDRESSES_IN_MEMORY:
        before = copy.deepcopy(function.blocks)
        try:
            found = slots(function)
        except StackError:
            # (SP the slots cannot follow: the whole stack in memory, from the start)
            function.blocks = before
            return whole(function)
        function.memory_frame = addresses_left(function)
        return found
    saved = copy.deepcopy(function.blocks)
    try:
        found = slots(function)
        if not leftovers(function):
            return found
    except StackError:
        pass
    function.blocks = saved
    function.exits_caller = False
    function.memory_stack = True

    def change(node):
        if isinstance(node, ir.Reg) and node.index == cpu.current.sp:
            return ir.Reg(MEMORY_SP, node.bits)
        return None
    for block in function.blocks.values():
        for index, statement in enumerate(block.statements):
            if isinstance(statement, ir.SetReg) and statement.index == cpu.current.sp:
                block.statements[index] = statement = ir.SetReg(MEMORY_SP, statement.value)
            ir.map_statement(statement, change)
        ir.map_statement(block.end, change)
    return {label: 0 for label in function.blocks}


def slots(function, moving=None):
    """The stack as slots: see analyse(). 'moving': whether MOVED_STACKS applies (moves_stack() by default)."""
    global _real
    _real = gives_stack_address(function)
    function.real_frame = _real
    try:
        return slots_of(function, moving)
    finally:
        _real = False


def slots_of(function, moving=None):
    function.exits_caller = False
    function.deepest = 0    # (the lowest SP the function's own stack reaches: to_memory())
    stacks = {}     # (where SP is set, the constant): the code's own stacks, a fresh range of slots each
    restarts = {label for label, block in function.blocks.items() if sets_sp_first(block)} if RESTARTS else set()
    start = {function.entry: 0}
    start_frames = {function.entry: {}}
    originals = {label: list(block.statements) for label, block in function.blocks.items()}
    pristine = {}           # (the blocks as they came, for a copy made after the walk has rewritten one)
    for label, block in function.blocks.items():
        pristine[label] = copy.deepcopy(block)
    pending = [function.entry]
    done = set()
    summed = False  # (SP raised past the return address by a sum, not by pulls: TSC; CLC; ADC #5; TCS)
    ends = {}       # (SP where each block ends: returns_through_slots())
    moving = moves_stack(function) if moving is None else moving
    saved_sp = {}   # (MOVED_STACKS: an address, as text, -> the offset of the SP the function stored there)
    while pending:
        label = pending.pop()
        if label in done:
            continue
        done.add(label)
        block = function.blocks[label]
        sp = start[label]
        frames = dict(start_frames[label])
        statements = []
        # the frame registers where each statement reads them: a read before the register became a frame (LINK's
        # push of the caller's A6) is the register's value, not the frame's address
        frames_at = []
        temps = {}
        known = temps if STACK_ARGUMENTS else None    # (the temporaries the 68000's lift reaches memory through)
        flags = {}      # (the flags this block has set to constants so far: WRAP_BITS's ADC and SBC)
        restored = False    # (SP set from a register in this block, and no call since: returns_through_slots)
        defined = {}        # (MOVED_STACKS: what this block's temporaries and registers were last set to)

        def at():
            """The frames where a statement reads them, and SP there (for real_value())."""
            return dict(frames, sp=sp)

        def checked(offset, statement):
            """An offset found with the decimal flag taken as clear: the check (DECIMAL_CHECK) goes in."""
            if flags.pop(ASSUMED, None) is not None and offset is not None:
                function.decimal_checks = getattr(function, "decimal_checks", 0) + 1
                check = ir.SetTemp(ir.Temp(f"{DECIMAL_CHECK}{function.decimal_checks}", 1), ir.Flag("d", 1))
                if hasattr(statement, "origin"):
                    check.origin = statement.origin
                statements.append(check)
                frames_at.append(at())
        for statement in block.statements:
            if moving:
                if isinstance(statement, ir.SetTemp):
                    defined[statement.temp.name] = statement.value
                elif isinstance(statement, ir.SetReg):
                    defined[("reg", statement.index)] = statement.value
            if sp == MOVED:
                # SP in memory: STACK_VALUE is it, pushes and pulls are the console's memory, until SP is given back
                # from where the function saved it
                if isinstance(statement, ir.SetReg) and statement.index == cpu.current.sp:
                    held = {node.index for node in ir.walk(statement.value) if isinstance(node, ir.Reg)}
                    offsets = {None}
                    if len(held) == 1 and ("reg", next(iter(held))) in defined:
                        (register,) = held
                        read = loads_in(defined[("reg", register)],
                                        {k: v for k, v in defined.items() if isinstance(k, str)})
                        offsets = {saved_sp.get(address) for address in read} if read else {None}
                    if len(offsets) == 1 and None not in offsets:
                        # (SP given back from where it was saved: the slots go on from there)
                        new = offset_of(statement.value, 0, {}, {register: next(iter(offsets))}, flags)
                        if new is not None:
                            sp = new
                            back = ir.rebuild(statement.value, in_memory)
                            back = ir.trunc(back, 16) if back.bits > 16 else back
                            statements.append(stack_value_set(ir.op("sub", (back, ir.const(STACK_VALUE_BIAS, 16)),
                                                                    16), statement))
                            frames_at.append(at())
                            continue
                    if mentions_sp(statement.value):
                        # (a push's or a pull's step, or any sum with SP: STACK_VALUE moves with it)
                        moved = ir.rebuild(statement.value, in_memory)
                        if moved.bits != 16:
                            moved = ir.trunc(moved, 16)
                        statements.append(stack_value_set(ir.op("sub", (moved, ir.const(STACK_VALUE_BIAS, 16)), 16),
                                                          statement))
                        frames_at.append(at())
                        continue
                    if not isinstance(statement.value, ir.Const):
                        raise StackError(f"{function.name}: SP set to {statement.value} where it is in memory")
                    statements.append(stack_value_set(ir.const((statement.value.value - STACK_VALUE_BIAS) & 0xFFFF,
                                                               16), statement))
                    frames_at.append(at())
                    continue
                if isinstance(statement, ir.Call):
                    raise StackError(f"{function.name}: a call where SP is in memory")
                if isinstance(statement, ir.SetReg) and statement.index in FRAME_REGISTERS:
                    frames.pop(statement.index, None)
                if MOVED_STATE is not None and isinstance(statement, ir.Effect) \
                        and statement.name in (cpu.current.interrupt_effects or ()):
                    state = MOVED_STATE(ir.Reg(STACK_VALUE, cpu.current.register_bits[STACK_VALUE]))
                    if hasattr(statement, "origin"):
                        state.origin = statement.origin
                    statements.append(state)
                    frames_at.append(at())
                ir.map_statement(statement, in_memory)
                statements.append(statement)
                frames_at.append(at())
                continue
            if moving and isinstance(statement, ir.Store) and frames:
                # (SP stored where the function will take it back from: TSC; STA $04. The C gives STACK_VALUE the
                # value read back, whatever it is; the slots go on from the offset saved, as the game's own code
                # needs them to (International Superstar Soccer Deluxe's 00957B, which also sets D on one way))
                held = {node.index for node in ir.walk(statement.value) if isinstance(node, ir.Reg)}
                if len(held) == 1 and next(iter(held)) in frames:
                    saved_sp[repr(statement.address)] = frames[next(iter(held))]
            if WRAP_BITS is not None and frames:
                # (an access through a frame register (the direct page a frame became) becomes a slot, which takes
                # no time in C: the work RAM's bytes it read or wrote take theirs here, as the stack's do)
                count = frame_accesses(statement, frames)
                if count:
                    statements.append(ir.Effect("cycles", (ir.const(FRAME_ACCESS_CYCLES * count, 32),)))
                    frames_at.append(at())
            if WRAP_BITS is not None:
                if isinstance(statement, ir.SetFlag):
                    value = constant_of(statement.value, flags)
                    flags.pop(statement.name, None)
                    if value is not None:
                        flags[statement.name] = value
                elif isinstance(statement, (ir.Call, ir.Effect)):
                    flags.clear()
            if isinstance(statement, ir.SetTemp):
                offset = offset_of(statement.value, sp, temps, frames, flags)
                checked(offset, statement)
                if offset is not None:
                    # a stack address held for a moment: followed as an offset, the temporary goes away
                    temps[statement.temp.name] = offset
                    continue
            if isinstance(statement, ir.SetReg) and statement.index in FRAME_REGISTERS:
                offset = offset_of(statement.value, sp, temps, frames, flags)
                checked(offset, statement)
                if offset is not None:
                    frames[statement.index] = offset    # (a frame: its places are slots, the register drops out)
                    if WRAP_BITS is not None and STACK_VALUE is not None:
                        # (or keeps the value it has, the S of the place, for what else reads it)
                        kept = ir.SetReg(statement.index, real_value(offset, sp, cpu.current.register_bits.get(
                            statement.index, WRAP_BITS)))
                        if hasattr(statement, "origin"):
                            kept.origin = statement.origin
                        statements.append(kept)
                        frames_at.append(at())
                    continue
                ir.map_statement(statement, slot_reader(sp, frames, known))
                statements.append(statement)
                frames_at.append(at())
                frames.pop(statement.index, None)
                continue
            if isinstance(statement, ir.SetReg) and statement.index == cpu.current.sp:
                new = offset_of(statement.value, sp, temps, frames, flags)
                checked(new, statement)
                if new is None and moving and isinstance(statement.value, ir.Const):
                    # (SP in memory from here: MOVED_STACKS)
                    statements.append(stack_value_set(ir.const((statement.value.value - STACK_VALUE_BIAS) & 0xFFFF,
                                                               16), statement))
                    frames_at.append(at())
                    sp = MOVED
                    frames.clear()
                    temps.clear()
                    continue
                if new is None:
                    if not isinstance(statement.value, ir.Const):
                        raise StackError(f"{function.name}: SP set to {statement.value}")
                    # the code's own stack: a fresh range of slots, the same one each time the pass comes to the
                    # same setting again (a loop back to the function's entry: Final Fight's 00800C, its LDX
                    # #$1FF7; TXS at 008023 reached again by a reset into its own code)
                    key = (getattr(statement, "origin", None) or id(statement), statement.value.value)
                    new = stacks.setdefault(key, NEW_STACK * (len(stacks) + 1))
                    if STACK_VALUE is not None:
                        statements.append(stack_value_set(ir.const((statement.value.value - STACK_VALUE_BIAS)
                                                                   & 0xFFFF, 16), statement))
                        frames_at.append(at())
                elif new > NEW_STACK // 2:
                    function.deepest = min(function.deepest, new)
                if not isinstance(statement.value, ir.Const) and not mentions_sp(statement.value):
                    restored = True     # (SP from a register that holds a stack address: returns_through_slots)
                    if isinstance(new, int) and new in (4, 5):
                        summed = True   # (SP raised by a sum, past the return address and more: see the returns)
                if STACK_VALUE is not None and offset_of(statement.value, sp, temps, frames, flags) is not None \
                        and new != sp:
                    statements.append(stack_value_moved(new - sp, statement))
                    frames_at.append(at())
                sp = new
                continue
            if isinstance(statement, ir.Effect) and statement.name == "return_from_interrupt":
                # RETIS to code the function pushed: the PC it pops is the jump, the PSW takes effect
                frame = statement.args[0]
                if not isinstance(frame, ir.Const):
                    raise StackError(f"{function.name}: RETIS with a computed frame")
                statements.append(ir.Effect("write_psw", (ir.Stack(sp + 4),)))
                frames_at.append(at())
                sp += 8 + frame.value
                continue
            if isinstance(statement, ir.Store):
                offset = offset_of(statement.address, sp, known, frames)
                if offset is not None:
                    value = ir.rebuild(statement.value, slot_reader(sp, frames, known))
                    slot = ir.SetStack(offset, value, statement.bits)
                    if hasattr(statement, "origin"):
                        slot.origin = statement.origin    # the instruction that stores it ("local" lines)
                    statements.append(slot)
                    frames_at.append(at())
                    place = real_place(offset, sp)
                    if place is not None:
                        # (REAL_FRAMES: the console's memory has it too, for the code that has its address)
                        mirror = ir.Store(place, ir.Stack(offset, statement.bits), statement.bits)
                        if hasattr(statement, "origin"):
                            mirror.origin = statement.origin
                        statements.append(mirror)
                        frames_at.append(at())
                    continue
            if isinstance(statement, ir.Call):
                restored = False
            if STACK_ARGUMENTS and isinstance(statement, ir.Call):
                statement.sp = sp    # where the stack stood at the call: its arguments are the slots from here up
            pushes = getattr(statement, "pushes", 0) if STACK_VALUE is not None and isinstance(statement, ir.Call) else 0
            if pushes:
                statements.append(stack_value_moved(-pushes, statement))    # (the return address the call pushes)
                frames_at.append(at())
            ir.map_statement(statement, slot_reader(sp, frames, known))
            statements.append(statement)
            frames_at.append(at())
            if pushes:
                statements.append(stack_value_moved(pushes, statement))     # (and the return pops)
                frames_at.append(at())
        block.statements = statements
        ends[label] = sp if restored else None
        if sp == MOVED:
            if isinstance(block.end, (ir.Return, ir.InterruptReturn, ir.TailCall)) \
                    and not getattr(block.end, "unreached", False):
                raise StackError(f"{function.name}: leaves where SP is in memory")
            ir.map_statement(block.end, in_memory)
            for successor in block.successors():
                if successor in start and start[successor] != MOVED:
                    raise StackError(f"{function.name}: SP {start[successor]} and in memory meet at {successor}")
                if successor in start_frames and start_frames[successor] != frames:
                    raise StackError(f"{function.name}: frames {start_frames[successor]} and {frames} meet at "
                                     f"{successor}")
                start_frames[successor] = dict(frames)
                if successor not in start:
                    start[successor] = MOVED
                    pending.append(successor)
            continue
        if STACK_ARGUMENTS and isinstance(block.end, ir.TailCall):
            block.end.sp = sp
        ir.map_statement(block.end, slot_reader(sp, frames, known))
        # a stack address that still serves as a value (the flags of "add.w #4, SP") has none in C: it
        # becomes a marker the C writer refuses, so it has to turn out unused
        def opaque(frames):
            def change(node):
                if WRAP_BITS is not None and STACK_VALUE is not None:
                    # (the value is S's, which STACK_VALUE has: the address as the code sees it)
                    if isinstance(node, ir.Temp) and node.name in temps:
                        return real_value(temps[node.name], frames["sp"], node.bits)
                    if isinstance(node, ir.Reg) and node.index in frames:
                        return real_value(frames[node.index], frames["sp"], node.bits)
                    return None
                if isinstance(node, ir.Temp) and node.name in temps:
                    return ir.op("stack_address", (ir.const(temps[node.name] & 0xFFFFFFFF),), cpu.current.address_bits)
                if isinstance(node, ir.Reg) and node.index in frames:
                    return ir.op("stack_address", (ir.const(frames[node.index] & 0xFFFFFFFF),), cpu.current.address_bits)
                return None
            return change
        for statement, where in zip(statements + [block.end], frames_at + [at()]):
            ir.map_statement(statement, opaque(where))
        if WRAP_BITS is not None:
            block.statements = statements = drop_marked_flags(statements, block.end)
        # (a CPU whose calls push nothing the C sees, the 65816's, never drops its return address this way)
        if isinstance(block.end, ir.Return) and cpu.current.return_address_bytes \
                and sp == cpu.current.return_address_bytes:
            function.exits_caller = True
            block.end.leaves_caller = True
        elif not cpu.current.return_address_bytes and sp != 0 and sp not in stacks.values() \
                and isinstance(block.end, ir.Return) and getattr(block.end, "pops", None) in (2, 3) \
                and (sp in (2, 3) or summed and sp in (4, 5) and block.end.pops == 3):
            # (a CPU whose calls push nothing the C sees, the 65816's: a function that pulled its own return address
            # (PLA PLA RTS), returns to its caller's caller; its return may be another size than its call, JSR's
            # two bytes pulled, then the RTL of a caller JSL called (MMX 01EC4D). One that drops a byte or two more
            # drops what its caller had pushed when it called, and returns for it all the same (International
            # Superstar Soccer Deluxe's 05800C, a task's state that ends its scheduler's turn: TSC; CLC; ADC #5;
            # TCS; RTL, past its own return address and the word the scheduler pushed before the call, PEI ($3E));
            # only where SP was raised by such a sum: pulls that take as much are two return addresses, below)
            function.exits_caller = True
            block.end.leaves_caller = True
        elif not cpu.current.return_address_bytes and sp in (2, 3) and isinstance(block.end, ir.TailCall):
            # (the same, by a jump to a function that returns: the callee returns for this function's caller)
            call = ir.Call(target=block.end.target)
            call.origin = getattr(block.end, "origin", None)
            block.statements.append(call)
            block.end = ir.Return()
            block.end.origin = call.origin
            block.end.leaves_caller = True
            function.exits_caller = True
        elif not cpu.current.return_address_bytes and sp in (4, 5, 6) and isinstance(block.end, ir.Goto) \
                and isinstance(block.end.target, int) and not summed:
            # (the same where the code it jumps to is part of this function too: the jump is the exit, the code
            # there runs in the caller's caller, which goes on at it)
            unwind = ir.SetReg(UNWIND_TO, ir.const(block.end.target & 0xFFFFFF))
            unwind.origin = getattr(block.end, "origin", None)
            block.statements.append(unwind)
            block.end = ir.Return()
            block.end.origin = unwind.origin
            block.end.leaves_caller = True
            function.exits_caller = True
            function.unwinds = True
        elif not cpu.current.return_address_bytes and sp in (4, 5, 6) and isinstance(block.end, ir.TailCall) \
                and isinstance(block.end.target, int) and not summed:
            # (the 65816's again: a function that pulls its own return address and its caller's, and jumps (PLX PLX
            # JMP) into code of its caller's caller: a non-local exit. It returns past its caller, and the
            # caller's caller goes on at the jump's target (UNWIND_TO; link_caller_exits))
            unwind = ir.SetReg(UNWIND_TO, ir.const(ir.function_of(block.end.target) & 0xFFFFFF))
            unwind.origin = getattr(block.end, "origin", None)
            block.statements.append(unwind)
            block.end = ir.Return()
            block.end.origin = unwind.origin
            block.end.leaves_caller = True
            function.exits_caller = True
            function.unwinds = True
        elif not cpu.current.return_address_bytes and sp != 0 and sp not in stacks.values() \
                and isinstance(block.end, ir.TailCall) and not getattr(block.end, "never_returns", False):
            raise StackError(f"{function.name}: jumps on with SP {sp:+d} from where it started")
        elif isinstance(block.end, (ir.Return, ir.InterruptReturn)) and sp != 0 and sp not in stacks.values() \
                and not getattr(block.end, "unreached", False):
            # (a block the code never leaves, marked so (w65816/function.py unreached): the stack may be anywhere)
            # (code that set up a stack of its own may hand over to its caller with that stack in place: the
            # Z80's reset gives the board its main loop)
            raise StackError(f"{function.name}: returns with SP {sp:+d} from where it started")
        for successor in block.successors():
            if successor in start and start[successor] != sp and successor in restarts:
                continue
            if successor in start and start[successor] != sp and frames                     and start_frames.get(successor) == frames and resets_sp_from_frame(function, successor, frames, originals):
                continue    # (SP where it is does not matter: the frame gives it back before anything uses it)
            if successor in start_frames and start_frames[successor] != frames:
                # (a register that is a frame one way and not the other, or another frame: no matter where the
                # code there sets it before anything reads it (International Superstar Soccer Deluxe's 00B402,
                # after TSC; INA; STA: A still S + 1 on the way down, and not after the call that comes back
                # there, whose code goes on with LDA))
                other = start_frames[successor]
                common = {index: offset for index, offset in frames.items() if other.get(index) == offset}
                differing = (set(frames) | set(other)) - set(common)
                if not all(set_before_read(pristine[successor], index) for index in differing):
                    raise StackError(f"{function.name}: frames {other} and {frames} meet at {successor}")
                frames = common
            start_frames[successor] = dict(frames)
            if successor in start and start[successor] != sp:
                target = function.blocks[successor]
                # code two ways share with SP in different places (0015C0, SMW's GetDrawInfo at 01A365: one
                # has dropped its own return address, PLA PLA, so it returns for its caller too): each SP gets a
                # copy of the block, whose successors are copied in turn where SP still differs there, down to
                # the returns
                original = successor[1] if isinstance(successor, tuple) and successor[0] == "depth" else successor
                clone = ("depth", original, sp)
                if clone not in function.blocks:
                    copies = sum(1 for label in function.blocks if isinstance(label, tuple) and label[0] == "depth")
                    if copies >= MAX_DEPTH_COPIES:
                        raise StackError(f"{function.name}: SP {start[successor]} and {sp} meet at {successor}")
                    made = copy.deepcopy(pristine[original])
                    made.label = clone
                    function.blocks[clone] = made
                    originals[clone] = list(made.statements)
                if clone == successor:
                    raise StackError(f"{function.name}: SP {start[successor]} and {sp} meet at {successor}")
                redirect(block.end, successor, clone)
                successor = clone
                start_frames[successor] = dict(frames)
                if successor in start:
                    if start[successor] != sp:
                        raise StackError(f"{function.name}: SP {start[successor]} and {sp} meet at {successor}")
                    continue
            start[successor] = sp
            pending.append(successor)
    if WRAP_BITS is not None and not cpu.current.return_address_bytes:
        returns_through_slots(function, ends)
    if getattr(function, "unwinds", False):
        # (code only a non-local exit's jump reached, the caller's caller's: no part of this function now)
        for label in [label for label in function.blocks if label not in start]:
            del function.blocks[label]
    return start


def returns_through_slots(function, ends):
    """A return used as a jump (RTS where the analysis did not know S: after TXS, the discovery's switch over the
    places it went, its 'pops' the bytes it pulls, the pull dropped as a return's is) where the block set SP back
    to where the function started, from a register that held the stack address (TSX ... TXS), with no call since
    (a callee may switch stacks: a coroutine's TCS): what it pulls is the return address of the call that entered
    the function, which the function never wrote, so the jump is its return (WRAP_BITS: the 65816's, whose calls
    push nothing the slots see). 'ends': SP at the end of each block that set it so, else None. In place."""
    written = {statement.offset for block in function.blocks.values() for statement in block.statements
               if isinstance(statement, ir.SetStack)}
    for label, block in function.blocks.items():
        end = block.end
        pops = getattr(end, "pops", None)
        if not isinstance(end, ir.Switch) or pops is None or ends.get(label) != 0 or written & set(range(pops)):
            continue
        back = ir.Return()
        back.origin = getattr(end, "origin", None)
        back.pops = pops
        back.widths = getattr(end, "widths", None)
        block.end = back


def resets_sp_from_frame(function, label, frames, originals):
    """True when the code from block 'label' on sets SP from a frame register (UNLK) before anything reads SP or
    calls: the compiler's epilogue after calls whose arguments it never popped (0F7804's movem (-$18,A6), unlk)"""
    seen = set()
    while label not in seen and label in function.blocks:
        seen.add(label)
        block = function.blocks[label]
        for statement in originals.get(label, block.statements):
            if isinstance(statement, ir.SetReg) and statement.index == cpu.current.sp:
                return offset_of(statement.value, 0, None, frames) is not None and not any(
                    isinstance(node, ir.Reg) and node.index == cpu.current.sp for node in ir.walk(statement.value))
            found = []

            def look(node):
                if isinstance(node, ir.Reg) and node.index == cpu.current.sp:
                    found.append(node)
                return None
            ir.map_statement(statement, look)
            if isinstance(statement, ir.Call) or found:
                return False
        if not isinstance(block.end, ir.Goto):
            return False
        label = block.end.target
    return False


def set_before_read(block, index):
    """True when the block sets the register before anything in it reads it, a call taken as a read."""
    for statement in block.statements:
        if isinstance(statement, ir.Call):
            return False
        if any(isinstance(node, ir.Reg) and node.index == index
               for expression in ir.statement_expressions(statement) for node in ir.walk(expression)):
            return False
        if isinstance(statement, ir.SetReg) and statement.index == index:
            return True
    return False


def sets_sp_first(block):
    """True when the block sets SP to a constant before anything in it reads SP (RESTARTS)."""
    for statement in block.statements:
        if isinstance(statement, ir.SetReg) and statement.index == cpu.current.sp:
            return isinstance(statement.value, ir.Const)
        if any(mentions_sp(expression) for expression in ir.statement_expressions(statement)):
            return False
    return False


def link_caller_exits(functions):
    """A function that drops its own return address and returns (exits_caller: "add.w #4, SP; rsr", 001544)
    goes back past its caller, to the caller's caller; so does one that ends by jumping to such a function.
    In C it sets LEFT_CALLER on that way out, and a call of it is followed by a return when it is set (the
    caller clears it before the call): {entry: function}, rewritten in place."""
    exiting = {entry for entry, function in functions.items() if getattr(function, "exits_caller", False)}
    # (and one whose return the core runs, which the runtime says it went past the caller or not: left_by_core)
    exiting |= {entry for entry, function in functions.items()
                if any(getattr(block.end, "left_by_core", False) for block in function.blocks.values())}
    changed = True
    while changed:
        changed = False
        for entry, function in functions.items():
            if entry not in exiting and any(isinstance(block.end, ir.TailCall) and ir.function_of(block.end.target) in exiting
                                            for block in function.blocks.values()):
                exiting.add(entry)
                changed = True
    for function in functions.values():
        for block in function.blocks.values():
            if getattr(block.end, "leaves_caller", False):
                leave = ir.SetReg(LEFT_CALLER, ir.const(1))
                leave.origin = getattr(block.end, "origin", None)
                block.statements.append(leave)

    def targets(call):
        return [call.target] if call.target is not None else list(call.choices)

    for function in functions.values():
        pending = list(function.blocks)
        while pending:
            label = pending.pop()
            block = function.blocks[label]
            found = next((index for index, statement in enumerate(block.statements) if isinstance(statement, ir.Call)
                          and any(ir.function_of(target) in exiting for target in targets(statement))), None)
            if found is None:
                continue
            call = block.statements[found]
            origin = getattr(call, "origin", None)
            rest = type(block)(("after", label, found), block.statements[found + 1:], block.end)
            back = type(block)(("left", label, found), [], ir.Return())
            back.end.origin = origin
            clear = ir.SetReg(LEFT_CALLER, ir.const(0))
            clear.origin = origin
            block.statements = block.statements[:found] + [clear, call]
            block.end = ir.Branch(ir.op("ne", (ir.Reg(LEFT_CALLER), ir.const(0)), 1), back.label, rest.label)
            block.end.origin = origin
            function.blocks[rest.label] = rest
            function.blocks[back.label] = back
            pending.append(rest.label)
    link_unwinding(functions, exiting)
    return exiting


def link_unwinding(functions, exiting):
    """Where a non-local exit lands (UNWIND_TO, set by a function that returns past its caller into code of its
    caller's caller: analyse): the caller it returns past hands UNWIND_TO back as it leaves at once, and a call of
    that caller is followed by a jump to the block at UNWIND_TO when it is set (cleared there)."""
    unwinding = {entry for entry, function in functions.items() if getattr(function, "unwinds", False)}
    if not unwinding:
        return

    def targets(call):
        return [call.target] if call.target is not None else list(call.choices)

    # the functions such an exit returns past: they call an unwinding function (or tail call one that does)
    carriers = {entry for entry, function in functions.items()
                if any(isinstance(statement, ir.Call) and any(ir.function_of(t) in unwinding for t in targets(statement))
                       for block in function.blocks.values() for statement in block.statements)}
    changed = True
    while changed:
        changed = False
        for entry, function in functions.items():
            if entry not in carriers and any(isinstance(block.end, ir.TailCall)
                                             and ir.function_of(block.end.target) in carriers
                                             for block in function.blocks.values()):
                carriers.add(entry)
                changed = True
    landings = {statement.value.value for entry in unwinding for block in functions[entry].blocks.values()
                for statement in block.statements if isinstance(statement, ir.SetReg) and statement.index == UNWIND_TO
                and isinstance(statement.value, ir.Const) and statement.value.value}
    for function in functions.values():
        pending = list(function.blocks)
        while pending:
            label = pending.pop()
            block = function.blocks[label]
            found = next((index for index, statement in enumerate(block.statements) if isinstance(statement, ir.Call)
                          and getattr(statement, "lands", None) is None
                          and any(ir.function_of(target) in carriers for target in targets(statement))), None)
            if found is None:
                continue
            call = block.statements[found]
            call.lands = True
            # (the blocks of this function an exit may land at: those that start at an address an exit names)
            places = {}
            for address in landings:
                here = [each for each in function.blocks if isinstance(each, int) and each & 0xFFFFFF == address]
                if len(here) == 1:
                    places[address] = here[0]
            if not places:
                continue
            origin = getattr(call, "origin", None)
            rest = type(block)(("landed", label, found), block.statements[found + 1:], block.end)
            block.statements = block.statements[:found + 1]
            function.blocks[rest.label] = rest
            pending.append(rest.label)
            otherwise = rest.label
            for address, place in sorted(places.items(), reverse=True):
                land = type(block)(("land", label, found, address), [ir.SetReg(UNWIND_TO, ir.const(0))],
                                   ir.Goto(place))
                land.statements[0].origin = origin
                test = type(block)(("unwound", label, found, address), [],
                                   ir.Branch(ir.op("eq", (ir.Reg(UNWIND_TO), ir.const(address)), 1), land.label,
                                             otherwise))
                function.blocks[land.label] = land
                function.blocks[test.label] = test
                otherwise = test.label
            block.end = ir.Goto(otherwise)
            block.end.origin = origin


def caller_exits_always_said(functions, exiting):
    """A function that may return past its caller (link_caller_exits) sets LEFT_CALLER on that way out; on its others
    it clears it, so that whether it did is a result it always hands back, not a value it passes on from its caller."""
    for entry in exiting:
        function = functions.get(entry)
        if function is None:
            continue
        for block in function.blocks.values():
            end = block.end
            if isinstance(end, ir.Return) and not getattr(end, "leaves_caller", False) \
                    and not getattr(end, "left_by_core", False) \
                    or isinstance(end, ir.TailCall) and ir.function_of(end.target) not in exiting:
                clear = ir.SetReg(LEFT_CALLER, ir.const(0))
                clear.origin = getattr(end, "origin", None)
                block.statements.append(clear)


def caller_exits_consumed(functions, exiting):
    """A call that returned past its caller (link_caller_exits' "left" blocks) returns the function it was made from
    at once, to its own caller, which goes on as after any return: there LEFT_CALLER is cleared, so that a caller
    further up never takes it for a return past itself."""
    for entry, function in functions.items():
        if entry in exiting:
            continue
        for label, block in function.blocks.items():
            if isinstance(label, tuple) and label[0] == "left":
                clear = ir.SetReg(LEFT_CALLER, ir.const(0))
                clear.origin = getattr(block.end, "origin", None)
                block.statements.insert(0, clear)


def to_memory(function):
    """A function whose stack addresses serve as values (function.memory_frame, analyse()) keeps its frame in the
    console's memory once its slots have served the data flow (its arguments, the registers it saves): it starts by
    lowering MEMORY_SP past the deepest place its stack reaches, each slot is the memory at MEMORY_SP plus the slot's
    distance from that place (the arguments' copies above the return address, as the 68000 has them), a stack address
    is that sum, and MEMORY_SP goes back up before every return. A callee's own frame goes below it."""
    sp = ir.Reg(MEMORY_SP, 32)
    places = []

    def look(node):
        if isinstance(node, ir.Stack):
            places.append((node.offset, node.bits // 8))
        elif isinstance(node, ir.Op) and node.name == "stack_address":
            offset = node.args[0].value
            places.append((offset - (1 << 32) if offset & 0x80000000 else offset, 1))
        return None
    for block in function.blocks.values():
        for statement in block.statements + [block.end]:
            if isinstance(statement, ir.SetStack):
                places.append((statement.offset, statement.bits // 8))
            ir.map_statement(statement, look)
    low = min([function.deepest] + [offset for offset, _ in places])
    high = max([cpu.current.return_address_bytes] + [offset + size for offset, size in places])
    size = (high - low + 3) & ~3

    def place(offset):
        return ir.op("add", (sp, ir.const((offset - low) & 0xFFFFFFFF)), 32)
    count = 0
    for block in function.blocks.values():
        statements = []
        for statement in block.statements + [block.end]:
            loads = []

            def change(node):
                nonlocal count
                if isinstance(node, ir.Stack):
                    count += 1
                    temp = ir.Temp(f"t{getattr(statement, 'origin', None) or 0:06X}_frame_{count}", node.bits)
                    read = ir.SetTemp(temp, ir.Load(place(node.offset), node.bits))
                    read.origin = getattr(statement, "origin", None)
                    loads.append(read)
                    return temp
                if isinstance(node, ir.Op) and node.name == "stack_address":
                    offset = node.args[0].value
                    return place(offset - (1 << 32) if offset & 0x80000000 else offset)
                return None
            if isinstance(statement, ir.SetStack):
                stored = ir.Store(place(statement.offset), ir.rebuild(statement.value, change), statement.bits)
                if hasattr(statement, "origin"):
                    stored.origin = statement.origin
                statement = stored
            else:
                ir.map_statement(statement, change)
            statements += loads
            if statement is not block.end:
                statements.append(statement)
        if isinstance(block.end, (ir.Return, ir.TailCall)):
            back = ir.SetReg(MEMORY_SP, ir.op("add", (sp, ir.const(size)), 32))
            back.origin = getattr(block.end, "origin", None)
            statements.append(back)
        block.statements = statements
    first = function.blocks[function.entry]
    down = ir.SetReg(MEMORY_SP, ir.op("sub", (sp, ir.const(size)), 32))
    down.origin = getattr(first.statements[0] if first.statements else first.end, "origin", None)
    if any(function.entry in block.successors() for block in function.blocks.values()):
        body = ("frame", function.entry)
        function.blocks[body] = type(first)(body, first.statements, first.end, list(first.addresses))
        for label, block in function.blocks.items():
            if label != function.entry and label != body:
                redirect(block.end, function.entry, body)
        first.statements = [down]
        first.end = ir.Goto(body)
    else:
        first.statements.insert(0, down)
    function.memory_frame = False
    function.memory_stack = True


def whole(function):
    """A function whose SP slots() cannot follow (bytes pushed in a loop and popped in another, a buffer of a size it
    computes, ways that meet with calls' arguments not yet popped) keeps its whole stack in memory from its start, as the
    68000 does: SP is MEMORY_SP, and every push, pop and (n,SP) access reads or writes the console's memory there. What
    its slots would have given the data flow is found where SP is known (followed from the start where every way that
    reaches a place agrees, and counted back from each way out, where SP stands where it did at the start):
      - the arguments it reads (function.stack_arguments, (offset, bytes) from SP at the start): decompiler/stackargs.py
        lowers MEMORY_SP past them as the function starts and stores their registers there, sets its callees' from
        what it pushed, and puts MEMORY_SP back before every way out;
      - a register it saves as it starts and puts back from the same place on every way out (movem, LINK's A6) keeps
        that place as a slot, which preserved.py drops as in any other function.
    Requires STACK_ARGUMENTS (the arguments' registers). A StackError where the code sets SP to something else than SP
    plus a value or a frame (FRAME_REGISTERS), or where SP is known and differs from what the ways out need."""
    if not STACK_ARGUMENTS:
        raise StackError(f"{function.name}: SP that slots cannot follow, and no stack arguments")
    states = positions(function)
    saved = saved_places(function, states)
    arguments = set()
    for label, block in function.blocks.items():
        for statement, (sp, frames, temps) in zip(block.statements + [block.end], states.get(label, ())):
            for address, size in accesses(statement):
                offset = offset_of(address, sp, temps, frames)
                if offset is None or offset + size <= 0:
                    continue
                if offset < cpu.current.return_address_bytes:
                    raise StackError(f"{function.name}: reads its return address")
                arguments.add((offset, size))

    def register(node):
        if isinstance(node, ir.Reg) and node.index == cpu.current.sp:
            return ir.Reg(MEMORY_SP, node.bits)
        return None
    for label, block in function.blocks.items():
        known = states.get(label) or [(None, {}, {})] * (len(block.statements) + 1)
        statements = []
        for statement, (sp, frames, temps) in zip(block.statements + [block.end], known):
            def slot(node):
                if isinstance(node, ir.Load):
                    offset = offset_of(node.address, sp, temps, frames)
                    if offset is not None and all(byte in saved for byte in range(offset, offset + node.bits // 8)):
                        return ir.Stack(offset, node.bits)
                return None
            if isinstance(statement, ir.Store):
                offset = offset_of(statement.address, sp, temps, frames)
                if offset is not None and all(byte in saved for byte in range(offset, offset + statement.bits // 8)):
                    stored = ir.SetStack(offset, ir.rebuild(ir.rebuild(statement.value, slot), register),
                                         statement.bits)
                    if hasattr(statement, "origin"):
                        stored.origin = statement.origin
                    statements.append(stored)
                    continue
            if isinstance(statement, ir.Call):
                statement.memory_sp = sp    # (where SP stands at the call, if known: an argument a slot holds)
            ir.map_statement(statement, slot)
            if isinstance(statement, ir.SetReg) and statement.index == cpu.current.sp:
                moved = ir.SetReg(MEMORY_SP, statement.value)
                if hasattr(statement, "origin"):
                    moved.origin = statement.origin
                statement = moved
            ir.map_statement(statement, register)
            if statement is not block.end:
                statements.append(statement)
        block.statements = statements
        if isinstance(block.end, ir.TailCall):
            block.end.sp = 0    # (where SP stands as it jumps: the callee's arguments are the function's own places)
    function.exits_caller = False
    function.memory_frame = False
    function.memory_stack = True
    function.memory_whole = True
    function.stack_arguments = sorted(arguments)
    function.saved_places = saved
    return {label: found[0][0] for label, found in states.items()}


def accesses(statement):
    """(address, bytes) of every memory access in 'statement'"""
    found = [(statement.address, statement.bits // 8)] if isinstance(statement, ir.Store) else []
    for expression in ir.statement_expressions(statement):
        found += [(node.address, node.bits // 8) for node in ir.walk(expression) if isinstance(node, ir.Load)]
    return found


def stack_derived(expression, derived, frames):
    """Whether 'expression' is SP, a frame register or a temporary that holds one, plus or minus something"""
    return any(isinstance(node, ir.Reg) and (node.index == cpu.current.sp or node.index in frames)
               or isinstance(node, ir.Temp) and node.name in derived for node in ir.walk(expression))


def walk(function, block, sp, frames):
    """[(SP's offset or None, the frame registers' offsets, the temporaries' that hold a stack address)] before each
    statement of 'block' and at its end, from SP and the frames at its start: SP set from SP plus a value the code
    computes is None from there, set from anything but SP or a frame a StackError"""
    frames = dict(frames)
    temps = {}
    derived = set()
    found = []
    for statement in block.statements:
        found.append((sp, dict(frames), dict(temps)))
        if isinstance(statement, ir.SetTemp):
            name = statement.temp.name
            offset = offset_of(statement.value, sp, temps, frames)
            if offset is None:
                temps.pop(name, None)
            else:
                temps[name] = offset
            if stack_derived(statement.value, derived, frames):
                derived.add(name)
            else:
                derived.discard(name)
        elif isinstance(statement, ir.SetReg) and statement.index in FRAME_REGISTERS:
            offset = offset_of(statement.value, sp, temps, frames)
            if offset is None:
                frames.pop(statement.index, None)
            else:
                frames[statement.index] = offset
        elif isinstance(statement, ir.SetReg) and statement.index == cpu.current.sp:
            if not stack_derived(statement.value, derived, frames):
                raise StackError(f"{function.name}: SP set to {statement.value}")
            sp = offset_of(statement.value, sp, temps, frames)
    found.append((sp, frames, temps))
    return found


def counted_back(block):
    """SP's offset before each statement of a block that leaves the function (a return, a jump to another function) and at
    its end, counted back from the end, where SP stands where it did at the start, to the last statement that sets SP
    from something else than SP plus a constant; None before that"""
    sp, temps, run = 0, {}, 0
    found = []
    for statement in block.statements:
        found.append((run, sp))
        if isinstance(statement, ir.SetTemp):
            offset = offset_of(statement.value, sp, temps)
            if offset is None:
                temps.pop(statement.temp.name, None)
            else:
                temps[statement.temp.name] = offset
        elif isinstance(statement, ir.SetReg) and statement.index == cpu.current.sp:
            new = offset_of(statement.value, sp, temps)
            if new is None:
                run, sp, temps = run + 1, 0, {}    # (a new run, relative to what SP was set to)
            else:
                sp = new
    found.append((run, sp))
    return [offset - sp if where == run else None for where, offset in found]


def positions(function):
    """{label: [(SP's offset or None, the frame registers' offsets, the temporaries' offsets)] before each statement and at
    the end}: where every way that reaches a block agrees, followed from the start; else, in a block that leaves the
    function, counted back from its end"""
    start = {function.entry: (0, {})}
    pending = [function.entry]
    while pending:
        label = pending.pop()
        sp, frames, _ = walk(function, function.blocks[label], *start[label])[-1]
        for successor in function.blocks[label].successors():
            if successor not in function.blocks:
                continue
            old = start.get(successor)
            new = (sp, dict(frames)) if old is None else (
                old[0] if old[0] == sp else None, {index: offset for index, offset in old[1].items()
                                                   if frames.get(index) == offset})
            if new != old:
                start[successor] = new
                pending.append(successor)
    found = {}
    for label, (sp, frames) in start.items():
        block = function.blocks[label]
        forward = walk(function, block, sp, frames)
        leaves = isinstance(block.end, (ir.Return, ir.TailCall))
        if leaves and forward[-1][0] is not None and forward[-1][0] != 0 \
                and not getattr(block.end, "unreached", False):
            raise StackError(f"{function.name}: returns with SP {forward[-1][0]:+d} from where it started")
        back = counted_back(block) if leaves else [None] * len(forward)
        temps = {}
        states = []
        for index, (ahead, frames, _) in enumerate(forward):
            sp = ahead if ahead is not None else back[index]
            if ahead is not None and back[index] is not None and ahead != back[index]:
                raise StackError(f"{function.name}: SP {ahead} and {back[index]} at {label}")
            states.append((sp, frames, dict(temps)))
            if index < len(block.statements) and isinstance(block.statements[index], ir.SetTemp):
                statement = block.statements[index]
                offset = offset_of(statement.value, sp, temps, frames)
                if offset is None:
                    temps.pop(statement.temp.name, None)
                else:
                    temps[statement.temp.name] = offset
        found[label] = states
    return found


def saved_places(function, states):
    """The bytes of the stack (offsets from SP at the start) where the function saves a register as it starts, from
    which every way out puts it back, and which nothing else reads or writes where SP is known"""
    predecessors = {}
    for label, block in function.blocks.items():
        for successor in block.successors():
            predecessors.setdefault(successor, []).append(label)
    prologue = [function.entry]
    while isinstance(function.blocks[prologue[-1]].end, ir.Goto):
        following = function.blocks[prologue[-1]].end.target
        if following in prologue or following not in states or predecessors.get(following) != [prologue[-1]]:
            break
        prologue.append(following)

    def place(address, size, sp, frames, temps):
        offset = offset_of(address, sp, temps, frames)
        return None if offset is None or offset >= 0 else frozenset(range(offset, offset + size))

    saves = {}           # {register: bytes}
    written = set()
    values = {}          # what the prologue's temporaries hold
    done = False
    for label in prologue:
        if done or label not in states:
            break
        for statement, (sp, frames, temps) in zip(function.blocks[label].statements, states[label]):
            if isinstance(statement, ir.Call):
                done = True
                break
            if isinstance(statement, ir.SetTemp):
                values[statement.temp.name] = ir.rebuild(statement.value, lambda node: values.get(node.name)
                                                         if isinstance(node, ir.Temp) else None)
            elif isinstance(statement, ir.Store):
                value = ir.rebuild(statement.value, lambda node: values.get(node.name)
                                   if isinstance(node, ir.Temp) else None)
                registers = {node.index for node in ir.walk(value) if isinstance(node, ir.Reg)}
                bytes_ = place(statement.address, statement.bits // 8, sp, frames, temps)
                if bytes_ and len(registers) == 1 and not any(isinstance(node, (ir.Load, ir.Temp))
                                                              for node in ir.walk(value)):
                    register = registers.pop()
                    if register not in written and register != cpu.current.sp:
                        saves[register] = saves.get(register, frozenset()) | bytes_
            elif isinstance(statement, ir.SetReg):
                written.add(statement.index)
    exits = [label for label, block in function.blocks.items()
             if isinstance(block.end, (ir.Return, ir.TailCall)) and label in states]
    restored = []
    for label in exits:
        found = {}
        loads = {}       # {temporary: bytes of the stack it read}
        for statement, (sp, frames, temps) in zip(function.blocks[label].statements, states[label]):
            read = set()
            for expression in ir.statement_expressions(statement):
                for node in ir.walk(expression):
                    if isinstance(node, ir.Load):
                        bytes_ = place(node.address, node.bits // 8, sp, frames, temps)
                        read.add(bytes_)
                    elif isinstance(node, ir.Temp) and node.name in loads:
                        read.add(loads[node.name])
            if isinstance(statement, ir.SetTemp):
                if len(read) == 1:
                    loads[statement.temp.name] = next(iter(read))
            elif isinstance(statement, ir.SetReg):
                if len(read) == 1 and None not in read:
                    found[statement.index] = next(iter(read))
                else:
                    found.pop(statement.index, None)
        restored.append(found)
    places = {register: bytes_ for register, bytes_ in saves.items()
              if exits and all(found.get(register) == bytes_ for found in restored)}
    # (and nothing else where SP is known reads or writes them)
    claimed = set().union(*places.values()) if places else set()
    for label, block in function.blocks.items():
        for statement, (sp, frames, temps) in zip(block.statements + [block.end], states.get(label, ())):
            for address, size in accesses(statement):
                bytes_ = place(address, size, sp, frames, temps)
                if bytes_ and bytes_ & claimed and not any(bytes_ <= kept for kept in places.values()):
                    for register in [register for register, kept in places.items() if kept & bytes_]:
                        del places[register]
                    claimed = set().union(*places.values()) if places else set()
    return set().union(*places.values()) if places else set()


def addresses_left(function):
    """Whether a stack address still serves as a value after slots() (its 'stack_address' marker)."""
    return any(isinstance(node, ir.Op) and node.name == "stack_address"
               for block in function.blocks.values() for statement in block.statements + [block.end]
               for expression in ir.statement_expressions(statement) for node in ir.walk(expression))


def frame_accesses(statement, frames):
    """How many bytes a statement reads or writes through a frame register (WRAP_BITS)."""
    def through(address):
        return any(isinstance(node, ir.Reg) and node.index in frames for node in ir.walk(address))
    found = statement.bits // 8 if isinstance(statement, ir.Store) and through(statement.address) else 0
    for expression in ir.statement_expressions(statement):
        for node in ir.walk(expression):
            if isinstance(node, ir.Load) and through(node.address):
                found += node.bits // 8
    return found


def real_value(offset, sp, bits):
    """The stack address at 'offset' as a value, from STACK_VALUE where SP stands at 'sp' (WRAP_BITS): SP is
    STACK_VALUE_BIAS above it."""
    register = ir.Reg(STACK_VALUE, cpu.current.register_bits[STACK_VALUE])
    value = ir.op("add", (register, ir.const((offset - sp + STACK_VALUE_BIAS) & ((1 << WRAP_BITS) - 1),
                                             register.bits)), register.bits)
    return value if bits == register.bits else ir.zext(value, bits) if bits > register.bits else ir.trunc(value, bits)


def marked(expression):
    return any(isinstance(node, ir.Op) and node.name == "stack_address" for node in ir.walk(expression))


def drop_marked_flags(statements, end):
    """The flags a stack address in a register set (TSC's and TCD's Z and N, the carry and overflow of the sum
    that made a frame), that the block sets again before anything reads them, go, and the temporaries only they
    read: the marker in them has no C (WRAP_BITS)."""
    def reads(statement, test):
        return any(test(node) for expression in ir.statement_expressions(statement) for node in ir.walk(expression))

    kept = list(statements)
    while True:
        tainted = set()     # (temporaries whose value holds a marker)
        dropped = None
        for index, statement in enumerate(kept):
            is_marked = marked_or(statement, tainted)
            if isinstance(statement, ir.SetTemp) and is_marked:
                tainted.add(statement.temp.name)
                name = statement.temp.name
                if not any(reads(later, lambda node: isinstance(node, ir.Temp) and node.name == name)
                           for later in kept[index + 1:] + [end]):
                    dropped = index
                    break
            if isinstance(statement, ir.SetFlag) and is_marked:
                flag = statement.name
                for later in kept[index + 1:] + [end]:
                    if reads(later, lambda node: isinstance(node, ir.Flag) and node.name == flag):
                        break
                    if isinstance(later, ir.SetFlag) and later.name == flag:
                        dropped = index
                        break
                if dropped is not None:
                    break
        if dropped is None:
            return kept
        del kept[dropped]


def marked_or(statement, tainted):
    return any(isinstance(node, ir.Op) and node.name == "stack_address"
               or isinstance(node, ir.Temp) and node.name in tainted
               for expression in ir.statement_expressions(statement) for node in ir.walk(expression))


def leftovers(function):
    """Statements that still read or set SP after analyse() (and, where WRAP_BITS, that still use a stack address
    as a value)."""
    found = []
    for block in function.blocks.values():
        for statement in block.statements + [block.end]:
            if isinstance(statement, ir.SetReg) and statement.index == cpu.current.sp:
                found.append(statement)
            elif any(mentions_sp(expression) for expression in ir.statement_expressions(statement)):
                found.append(statement)
            elif WRAP_BITS is not None and any(marked(expression)
                                               for expression in ir.statement_expressions(statement)):
                found.append(statement)
    return found
