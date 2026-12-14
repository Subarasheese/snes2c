"""
Name:        decompile_65816.py
Description: decompiles a SNES game's 65816 code into readable C, one C function per original function, through
             the decompiler the other CPUs go through (tools/core/decompiler/)

Usage: python tools/core/snes/decompile_65816.py ROM (--check | --out DIR)

  --check   build every function's IR (w65816/function.py) and run the stack, data-flow and signature passes,
            reporting what does not go through, without writing anything
  --out     write the C into DIR (game.h and the functions' files)

The code is what the code discovery finds from the ROM alone (w65816/discover.py), split into functions by
w65816/function.py, with the timing model the reference keeps with --leaders --lazy (snesref): the blocks start
where translate_65816.py's leaders say.
"""
import argparse
import copy
import re
import sys
import time
from collections import Counter
from pathlib import Path

import types

CORE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CORE))
sys.path.insert(0, str(Path(__file__).resolve().parent))
# the shared drivers read the game's profile (an arcade game's tools/game_profile.py); a SNES game has nothing of
# its own for them: this one says so
profile = types.ModuleType("game_profile")
profile.ROOT = CORE.parents[1]
profile.GUARD = "SNES"
profile.GAME = "snes"
profile.CPU = "65816"
profile.ROM_SET_TITLE = "SNES"
profile.rom = types.SimpleNamespace(PROGRAM_AREAS=())    # (the arcade boards' ROM chips: none here)
sys.modules.setdefault("game_profile", profile)
from decompiler import cleanup, conditions, cpu, dataflow, expressions, knownbits, memory, pointers  # noqa: E402
from decompiler import cprint, preserved, signatures, stack, stackargs, structure  # noqa: E402
from decompiler.gotos import GotoError  # noqa: E402
from decompiler.emit import register_bits  # noqa: E402
import decompile  # noqa: E402  (the shared driver's helpers)
import disassemble  # noqa: E402
from w65816 import emit  # noqa: E402
from v60 import ir  # noqa: E402
from w65816 import banks, cartridge, discover, flags, timing  # noqa: E402
from w65816 import disassembler as dis  # noqa: E402
from w65816 import function as functions  # noqa: E402
from w65816 import ramwords, words  # noqa: E402
import timing_sidecar  # noqa: E402  (the readable C and its timing apart)
import translate_65816  # noqa: E402
import domains  # noqa: E402


class NoPointers:
    """What the data flow asks of the analysis: the code addresses the program writes to memory slots (the V60's
    handlers in records; none here yet)."""
    pointer_writes = ()


STARTED = time.monotonic()


def log(*parts):
    """A line of the run's log, with the minutes and seconds since it started, written at once (a run takes half
    an hour: its log says where it is)."""
    seconds = int(time.monotonic() - STARTED)
    print(f"[{seconds // 60:3}:{seconds % 60:02}]", *parts, flush=True)


# Telemetry: where the run is. 'stage' names the step (set by Stage), 'item' what it works on (a function's
# address); a heartbeat thread logs them every HEARTBEAT seconds while a stage lasts longer than that, so a
# step that takes long, or never ends, says which one it is and on what, even inside a call that logs nothing.
HEARTBEAT = 60
SLOW_ITEM = 10           # (an item that takes longer than this many seconds is logged on its own)
PROGRESS_EVERY = 30      # (a loop over the functions says how far it is at most this often)
CURRENT = {"stage": None, "since": 0.0, "item": None, "item_since": 0.0}


def heartbeat():
    while True:
        time.sleep(HEARTBEAT)
        stage, since = CURRENT["stage"], CURRENT["since"]
        if stage is None or time.monotonic() - since < HEARTBEAT:
            continue
        item = CURRENT["item"]
        on = f", on {item} for {int(time.monotonic() - CURRENT['item_since'])} s" if item is not None else ""
        log(f"(still in {stage}: {int(time.monotonic() - since)} s{on})")


class Stage:
    """A step of the run, for the telemetry: 'with Stage("data flow"):' logs its start and end (with the time it
    took) and names it to the heartbeat; .items(sequence) goes through the items, says how far it is every
    PROGRESS_EVERY seconds, and logs any one that took longer than SLOW_ITEM."""

    def __init__(self, name, quiet=False):
        self.name = name
        self.quiet = quiet

    def __enter__(self):
        self.started = time.monotonic()
        self.outer = (CURRENT["stage"], CURRENT["since"])
        CURRENT.update(stage=self.name, since=self.started, item=None)
        if not self.quiet:
            log(f"{self.name}: started")
        return self

    def __exit__(self, kind, value, traceback):
        took = time.monotonic() - self.started
        if not self.quiet or took >= SLOW_ITEM:
            log(f"{self.name}: {'done' if kind is None else 'stopped by ' + kind.__name__} in {took:.0f} s")
        CURRENT.update(stage=self.outer[0], since=self.outer[1], item=None)
        return False

    def items(self, sequence, name=lambda item: item):
        sequence = list(sequence)
        said = time.monotonic()
        for number, item in enumerate(sequence):
            started = time.monotonic()
            CURRENT.update(item=describe(name(item)), item_since=started)
            yield item
            now = time.monotonic()
            if now - started >= SLOW_ITEM:
                log(f"{self.name}: {describe(name(item))} took {now - started:.0f} s")
            if now - said >= PROGRESS_EVERY:
                log(f"{self.name}: {number + 1} of {len(sequence)}")
                said = now
        CURRENT["item"] = None


def describe(item):
    """A function's node or id as its address (008168, or 008168 m1 x1 for a node with its widths)."""
    if isinstance(item, tuple) and item and isinstance(item[0], int):
        widths = " ".join(f"{flag}{int(value)}" for flag, value in zip("mx", item[1:3]) if value is not None)
        return f"{item[0] & 0xFFFFFF:06X}" + (f" {widths}" if widths else "")
    if isinstance(item, int):
        return f"{item & 0xFFFFFF:06X}" + (f"#{item >> 24}" if item >> 24 else "")
    return str(item)


def start_heartbeat():
    import threading
    threading.Thread(target=heartbeat, daemon=True).start()


def configure():
    cpu.use(cpu.W65816)
    # (the passes and the writer recurse through expressions, and a long run of arithmetic on one register is one
    # expression hundreds deep: with or without the cache (tests/snes/cases/stack_saved_far_from_its_load.s))
    sys.setrecursionlimit(100000)
    stack.STACK_VALUE = functions.STACK_VALUE    # (S's value, where a yield stores it: w65816/function.py)
    stack.STACK_VALUE_BIAS = 1                   # (SP, the lift's, is the last byte pushed: S + 1)
    stack.MOVED_STACKS = True                    # (S moved to fill a table, then given back: stack.py)
    timing.STACK_VALUE = functions.STACK_VALUE   # (its accesses, the stack's, already counted: timing.on_stack)
    stack.REAL_FRAMES = True    # (a function that gives its stack's address to other code keeps it in memory too)
    # (an interrupt there pushes into the table, and so does its handler: the runtime runs it on the core, from S and
    # the registers the C has where each block starts (snes_runtime.h core_interrupt_state))
    stack.MOVED_STATE = lambda value: ir.Effect("core_interrupt_state", functions.register_arguments() + (value,))
    # (S copied to A or X and back: a C compiler's arguments dropped; not D, the direct page a frame becomes, which
    # the callees are handed and read the frame through: it keeps the stack address as its value (stack.real_value),
    # and the frame its bytes in work RAM, where the CPU has them)
    stack.WRAP_BITS = 16
    stack.FRAME_REGISTERS = frozenset({0, 1, 2})
    stack.STACK_ARITHMETIC = {"helper:adc16": "add", "helper:sbc16": "sub"}
    # (and the arguments it passes on the stack: bytes the callee reads past its return address)
    stack.STACK_ARGUMENTS = True
    stackargs.BYTES = True
    stackargs.BITS = 8
    ir.FUNCTION_BITS = (1 << 64) - 1    # (a function's id: its address and its flags' variant, w65816/function.py)
    cleanup.EFFECT_READS = timing.register  # (reading the board's registers does something: $4210 acknowledges the NMI)
    # (the timing model's effects count cycles, and set none of the CPU's flags: a flag set to a constant before one
    # still reads as it after, "CLC" ... "ADC")
    expressions.FLAG_KEEPING_EFFECTS = {"snes_block", "cycles", "cycles_if", "fetch_cycles", "rom_cycles",
                                        "access_cycles", "branch_taken", "fetch", "idle", "idle_if", "implied"}
    # (the readable C: (x >> 1) >> 1 is x >> 2, and a read of work RAM goes into its use past what only counts time)
    expressions.MERGED_SHIFTS = True
    expressions.SUBTRACTIONS = True
    cprint.NARROW_SHIFTS = True
    expressions.TIME_EFFECTS = frozenset(timing.TIME_ONLY)
    expressions.PLAIN_ADDRESS = work_ram_address
    conditions.DIRECT_FLAGS = True
    conditions.DIRECT_FLAGS_ANY_READS = True
    signatures.CONTEXT = ()
    signatures.SCRATCH_CONTEXT = {}
    signatures.CONSTANT = {}
    # (functions that hand a register or a flag back to each other keep it with no caller that reads it: SMW's
    # sprite routines handed back V, X and Y to their dispatchers, about 2,900 copies each; the least outputs are
    # those some caller does read)
    dataflow.LEAST_OUTPUTS = True
    dataflow.WORKLIST = True        # (a function solved again only when what its summary reads changed)
    # what a function hands back is known part by part (A's low byte from its high byte): a caller that reads only the
    # low byte a callee works out in 8-bit code does not hand it the high byte the callee only passes on; and an
    # and/or/xor with a constant writes only the parts it changes (the 68000's TMNT options, dataflow.py)
    dataflow.PASSES_BY_PART = True
    dataflow.UNCHANGED_PARTS = True
    structure.MINOR_EFFECTS = frozenset({"branch_taken"})
    expressions.STATE_HELPERS = frozenset({"helper:i_flag", "helper:v_flag", "helper:b_reg"})


def work_ram_address(address):
    """True if a read at 'address' (an IR expression) is of the work RAM whatever its index: a constant there, or a
    constant there plus an index that cannot take it out (to the board's registers, a read the bus times)."""
    base, rest = address, None
    if isinstance(address, ir.Op) and address.name == "add":
        for one, other in (address.args, address.args[::-1]):
            if isinstance(one, ir.Const):
                base, rest = one, other
                break
    if not isinstance(base, ir.Const):
        return False
    start = base.value & 0xFFFFFF
    end = start + (memory.offset_bound(rest) if rest is not None else 0) + 1    # (a word's second byte)
    if 0x7E0000 <= start and end <= 0x7FFFFF:
        return True
    return (start >> 16) & 0x7F < 0x40 and end < (start & 0xFF0000) + 0x2000


def load(rom_path, entry_banks=None):
    """The program split into functions, each through the stack pass: a place where functions meet whose code the
    stack pass refuses alone (it pulls what they pushed) stays inside each of them, and the split is made again.
    'entry_banks': the data banks functions are called with, for discovery (prepare)."""
    cart = cartridge.detect(Path(rom_path).read_bytes())
    with Stage("discovery"):
        found = discover.discover(cart, entry_banks=entry_banks)
    log(f"discovery: {len(found.result.functions)} functions, {len(found.result.instructions)} instructions")
    with Stage("block leaders"):
        leaders = translate_65816.leaders(found.result, found)
    kept_inside = set()
    for round_ in range(1, 1000):
        with Stage(f"split into functions, round {round_}"):
            program = functions.Program.build(cart, found, kept_inside)
        builder = functions.Builder(program, leaders)
        refused = set()
        # (and the targets of jumps through tables that nothing else enters: a jump may leave its pushes to them)
        heads = program.shared_heads() | {target for node, targets in program.tail_switches.items()
                                          for target in targets if target in program.entries
                                          and target not in found.result.functions
                                          and found.result.instructions[node[0]].flow in (
                                              discover.dis.FLOW_JUMP, discover.dis.FLOW_RETURN)}
        log(f"split, round {round_}: {len(program.entries)} functions, {len(heads)} places where they meet")
        stage = Stage(f"stack pass on the places where functions meet, round {round_}")
        with stage:
            for head in stage.items(heads):
                try:
                    function = builder.build(head)
                    stack.analyse(function)
                    # (a place where functions meet is run into, not called: bytes it pulls before it returns are
                    # what the code before it pushed (PHP PHD ... PLD PLP RTL), not a return address of its own)
                    if stack.leftovers(function) or getattr(function, "exits_caller", False):
                        refused.add(head)
                except stack.StackError:
                    refused.add(head)
                except functions.Unsupported:
                    # (code that cannot be built alone, a PLP of flags its own code did not push: the functions
                    # that run into it know them, so it stays part of each)
                    refused.add(head)
        # (a switch's targets before a refused one in a run of code it enters part way run into it: they pull what
        # it pulls, and stay inside as it does (Turtles in Time's 0091FC: 129 stores in work RAM, then PLB, RTL))
        for node, targets in program.tail_switches.items():
            if found.kinds.get(node[0]) != "into code in work RAM":
                continue
            last = max((target[0] for target in targets if target in refused), default=None)
            if last is not None:
                refused |= {target for target in targets if target in program.entries
                            and target[0] >> 16 == last >> 16 and target[0] < last}
        new = refused - kept_inside
        log(f"split, round {round_}: {len(refused)} places the stack pass refuses alone, {len(new)} of them new, "
            f"kept inside their callers")
        if not new:
            # (the rest cannot be kept inside: a place something also calls, say. They stay functions of their own,
            # which the stack pass refuses again later: they run on the core)
            if refused:
                log(f"split: {len(refused)} places stay functions the stack pass refuses: "
                    + " ".join(describe(head) for head in sorted(refused, key=repr)[:12]))
            return program, builder
        kept_inside |= refused
    raise SystemExit("the split into functions does not settle")


def build_all(program, builder):
    built, failures = {}, []
    stage = Stage("building the functions")
    with stage:
        for entry in stage.items(sorted(program.entries, key=lambda k: (k[0], str(k[1:])))):
            try:
                function = builder.build(entry)
                built[function.entry] = function
            except (functions.Unsupported, Exception) as problem:        # noqa: B014 (every problem, listed)
                failures.append((entry, f"{type(problem).__name__}: {problem}"))
    return built, failures


def check(rom_path):
    configure()
    program, builder = load(rom_path)
    built, failures = build_all(program, builder)
    log(f"functions:  {len(program.entries)}, {len(built)} built")
    ends = Counter(type(block.end).__name__ for function in built.values() for block in function.blocks.values())
    log("block ends: " + ", ".join(f"{kind} {count}" for kind, count in ends.most_common()))
    reasons = Counter(problem.split(":")[0] + ":" + problem.split(":")[-1][:60] for _, problem in failures)
    log(f"not built:  {len(failures)}")
    for (entry, problem) in failures[:15]:
        log(f"  {entry[0]:06X} {entry[1:]}  {problem[:150]}")
    stack_problems = []
    opaque = {}
    for entry, function in list(built.items()):
        before = copy.deepcopy(function)
        try:
            stack.analyse(function)
        except Exception as problem:                                    # noqa: BLE001
            stack_problems.append((entry, f"{type(problem).__name__}: {problem}"))
            del built[entry]
            opaque[entry] = before
            continue
        left = stack.leftovers(function)
        if left:
            stack_problems.append((entry, f"{len(left)} statements still use S, the first: {left[0]}"))
            del built[entry]
            opaque[entry] = before
    log(f"stack:      {len(stack_problems)} functions the stack pass refuses")
    for entry, problem in stack_problems[:15]:
        log(f"  {entry:06X}  {problem[:160]}")
    handlers = [entry for entry in built if (entry & 0xFFFFFF) in set(program.cart.vectors().values())]
    starts = thread_entries(program.found.result.thread_starts, built)
    found_banks = banks.Banks(built, handlers + starts, opaque, program.cart.place,
                              reset=program.cart.vectors()["reset"]).run()
    known = Counter(tuple("unknown" if value is None else "one of several" if value[0] == "set" else "known"
                          for value in found_banks.entries[entry].values()) for entry in built)
    log("entered with DB, D:       " + ", ".join(f"{k}: {v}" for k, v in known.most_common()))
    kept = Counter(tuple("unknown" if value is None else "kept" if value == {("entry", r)} else "changed"
                         for r, value in found_banks.summaries[entry].items()) for entry in built)
    log("DB, D where they return:  " + ", ".join(f"{k}: {v}" for k, v in kept.most_common()))
    log(f"DB and D reads now constants: {found_banks.substitute()}")
    stack_value_kept(built)
    flow = dataflow.Program(built, NoPointers(), handlers, signatures.CONTEXT)
    signatures.OPEN = set(starts)
    signatures.GIVEN = {entry: {("r", functions.STACK_VALUE)} for entry in handlers}
    flow.solve()
    while sum(len(preserved.analyse(function, flow.call_writes, context=signatures.CONTEXT))
              for function in built.values()):
        flow.solve()
    found = signatures.compute(flow)
    params = Counter(len(found[entry].params) for entry in built)
    results = Counter(len(found[entry].results) for entry in built)
    log("parameters per function: " + ", ".join(f"{k}: {v}" for k, v in sorted(params.items())))
    log("results per function:    " + ", ".join(f"{k}: {v}" for k, v in sorted(results.items())))
    return 0


def stack_arguments(built, refused, readers):
    """The arguments the code passes on the stack, the bytes a callee reads past its return address (a C compiler's:
    PEA, PHA, JSR, then LDA n,S), as registers of the data flow (decompiler/stackargs.py): where a function's start
    is the bytes its returns pop. A function the pass cannot give its arguments goes to those the core runs, with
    its original body ('readers', as they came, go to 'refused'). Returns the pass's Model."""
    for function in built.values():
        pops = {getattr(block.end, "pops", None) for block in function.blocks.values()
                if isinstance(block.end, ir.Return)} - {None}
        function.argument_start = pops.pop() if len(pops) == 1 else 2
    model = stackargs.apply(built)
    for entry in model.problems:
        if entry in readers:
            refused[entry] = readers[entry]
            del built[entry]
    return model


def decimal_checked(built):
    """The checks the stack pass left where it took the decimal flag as clear (stack.DECIMAL_CHECK), now that the
    banks pass knows the flag: one that found it 0 goes; one that did not becomes binary_stack_sum, the runtime's
    check, which stops where the flag is set. In place; returns (proven, left to the runtime)."""
    proven = runtime = 0
    for function in built.values():
        for block in function.blocks.values():
            kept = []
            for statement in block.statements:
                if isinstance(statement, ir.SetTemp) and statement.temp.name.startswith(stack.DECIMAL_CHECK):
                    if statement.value == ir.const(0, 1):
                        proven += 1
                        continue
                    runtime += 1
                    check = ir.Effect("binary_stack_sum", (statement.value,
                                                           ir.const(getattr(statement, "origin", 0) or 0)))
                    check.origin = getattr(statement, "origin", None)
                    statement = check
                kept.append(statement)
            block.statements = kept
    return proven, runtime


def called_banks(built):
    """{function: DB} for the functions the core runs that every call hands one constant data bank (the banks pass
    made it a constant in their core_call)."""
    place = 3 + functions.CORE_REGISTERS.index(functions.lift.DB)
    seen = {}
    for function in built.values():
        for block in function.blocks.values():
            for statement in block.statements:
                if isinstance(statement, ir.Effect) and statement.name == "core_call" \
                        and isinstance(statement.args[0], ir.Const):
                    bank = statement.args[place]
                    seen.setdefault(statement.args[0].value & 0xFFFFFF, set()).add(
                        bank.value & 0xFF if isinstance(bank, ir.Const) else None)
    return {entry: banks_.pop() for entry, banks_ in seen.items() if len(banks_) == 1 and None not in banks_}


def prepare(rom_path, entry_banks=None):
    """The program's functions through the stack pass, DB and D, the data flow and the signatures:
    (program, built, refused, flow, found)."""
    configure()
    program, builder = load(rom_path, entry_banks)
    built, failures = build_all(program, builder)
    if failures:
        # (by kind: the message with its addresses and widths taken out)
        kinds = Counter(re.sub(r"\[.*\]|\([^)]*\)|[0-9A-F]{6}", "_", problem) for _, problem in failures)
        for kind, count in kinds.most_common(10):
            example = next((entry, problem) for entry, problem in failures
                           if re.sub(r"\[.*\]|\([^)]*\)|[0-9A-F]{6}", "_", problem) == kind)
            log(f"  {count:5}  {kind[:110]}   (e.g. {describe(example[0])}: {example[1][:160]})")
        # (each runs on the core instead, from a C function that calls it there: the rest are C)
        for entry, _ in failures:
            stub = builder.core_stub(entry)
            built[stub.entry] = stub
        log(f"{len(failures)} functions do not build: the core runs them")
    builder.by_id = {builder.function_id(node): node for node in program.entries}
    log(f"paths cut where widths read the bytes as other instructions: {cut_misread(built, builder, program.cart)}")
    log(f"functions that hand back their widths: {len(functions.exit_widths(built))}")
    refused = {}
    readers = {}        # (the functions that read their caller's stack, as they came: stack_arguments())
    for entry, function in list(built.items()):
        before = copy.deepcopy(function)
        try:
            stack.analyse(function)
            if not stack.leftovers(function):
                if caller_reads(function):
                    readers[entry] = before
                continue
        except stack.StackError:
            pass
        refused[entry] = before
        del built[entry]
    functions.exit_widths(built)       # (again: the stack pass's returns, stack.returns_through_slots)
    arguments = stack_arguments(built, refused, readers)
    taking = sum(1 for regions in arguments.layouts.values() if regions)
    log(f"stack arguments: {taking} functions take them, {len(arguments.problems)} refused for them")
    log(f"flags PLP gives back unchanged: {sum(flags.drop_restores(function) for function in built.values())}")
    log(f"flags PHP stores for nothing: {sum(flags.prune_packs(function) for function in built.values())}")
    exiting = stack.link_caller_exits(built)       # (PLA PLA RTS: a return past the caller)
    stack.caller_exits_always_said(built, exiting)
    stack.caller_exits_consumed(built, exiting)
    log(f"functions that return past their caller: {len(exiting)}")
    by_id = {builder.function_id(node): node for node in program.entries}
    wrong = misdecoded(refused, built, by_id, program.cart)
    log(f"widths no call brings, the bytes read wrongly with them: {len(wrong)}")
    leaving = {by_id[entry] for entry in refused if entry in by_id and builder.leaves_d(by_id[entry])}
    log(f"calls the core runs instead: {through_core(built, refused, by_id, wrong, leaving)}")
    handlers = [entry for entry in built if (entry & 0xFFFFFF) in set(program.cart.vectors().values())]
    with Stage("DB and D (banks pass)", quiet=True):
        starts = thread_entries(program.found.result.thread_starts, built)
        found_banks = banks.Banks(built, handlers + starts, refused, program.cart.place,
                                  reset=program.cart.vectors()["reset"]).run()
    found_banks.substitute()
    if entry_banks is None:
        # the functions the core runs, with the data bank their calls give them: discovery again with those, for
        # their tables read through DB; where it then finds jump targets it did not have, everything again with
        # them (Turtles in Time's 038187, LDA table,Y; PHA; RTS, called with DB 1 in bank 3)
        called = called_banks(built)
        if called:
            with Stage("discovery with the banks functions are called with", quiet=True):
                again = discover.discover(program.cart, entry_banks=called)
            if again.dispatch != program.found.dispatch:
                log(f"tables read through the data bank callers give: {len(called)} functions; again with them")
                return prepare(rom_path, called)
    proven, runtime = decimal_checked(built)
    log(f"stack addresses summed with the decimal flag taken as clear: {proven} proven so, {runtime} checked as "
        f"they run")
    log(f"ADC and SBC with the decimal flag clear: {sum(flags.binary_arithmetic(f) for f in built.values())}")
    tally = Counter()
    taken = 0
    for function in built.values():
        tally.update(timing.count(function, program.cart.fast_code()))
        taken += timing.taken_edges(function)
    log("accesses timed: " + ", ".join(f"{kind} {number}" for kind, number in tally.most_common()))
    log(f"branches whose taken cost goes on their way: {taken}")
    log("data flow: solving")
    stack_value_kept(built)
    flow = dataflow.Program(built, NoPointers(), handlers, signatures.CONTEXT)
    signatures.OPEN = set(starts)
    signatures.GIVEN = {entry: {("r", functions.STACK_VALUE)} for entry in handlers}
    with Stage("data flow", quiet=True):
        flow.solve()
    log("data flow: solved; registers put back")
    # (an 8-bit index register is all in its low byte: PHX and PLX of a byte put it back whole)
    preserved.NARROW = {entry: {index: 8 for index in zero} for entry, zero in
                        index_bytes_zero(rom_path, program).items()}
    with Stage("registers put back (preserved)", quiet=True):
        # (and the masks of SEP #$10 that keep an 8-bit X or Y as it is: they write nothing)
        while sum(len(preserved.analyse(function, flow.call_writes, context=signatures.CONTEXT))
                  + preserved.drop_identity_masks(function, flow.call_writes) for function in built.values()):
            flow.solve()
    log("data flow: least outputs")
    with Stage("data flow: least outputs", quiet=True):
        flow.shrink_outputs()
    log("V as a global")
    made = [flags.overflow_global(function, flow, entry) for entry, function in built.items()]
    log(f"V as the CPU's global: {sum(d for d, _ in made)} writes nothing reads went, {sum(k for _, k in made)} left")
    took, gave = flags.accumulator_b_global(built, flow)
    log(f"B as the CPU's global: {took} functions take it as they start, {gave} places give it back")
    moved = sum(flags.branch_conditions(function) for function in built.values())
    recovered = sum(conditions.recover(function, flow) for function in built.values())
    log(f"branch conditions: {moved} on their flags, {recovered} of them read as comparisons")
    with Stage("data flow, last", quiet=True):
        flow.reset()
        flow.solve()
        flow.shrink_outputs()
    # (after the branch conditions: a branch they leave on a flag reads it, so a restore that looked dead before
    # them may not be: MMX 048F07's PLP, whose Z the BEQ before 02823E's PHP reads)
    for round_ in range(4):
        log(f"dead PLP restores, round {round_ + 1}")
        # (PLP's restores nothing reads, then PHP's bits nothing reads: fewer flags handed around; solved again)
        dead = sum(flags.drop_dead_restores(function, flow, entry) for entry, function in built.items())
        log(f"PLP restores nothing reads: {dead}")
        if not dead:
            break
        log(f"  and PHP's bits for them: {sum(flags.prune_packs(function) for function in built.values())}")
        with Stage(f"data flow again, round {round_ + 1}", quiet=True):
            flow.reset()
            flow.solve()
            flow.shrink_outputs()
    flow.conditions_recovered = 0
    log("signatures")
    with Stage("signatures", quiet=True):
        found = signatures.compute(flow)
    log("analysis done")
    return program, built, refused, flow, found, handlers, set(program.found.result.thread_starts)


REGISTER_ARGUMENTS = 6     # (the arguments a call hands over in registers: x86-64's System V ABI)
TAIL_CALL = re.compile(r"(\t+)(sub_\w+)\(([^&;]*)\);")


def tail_call_cycles(texts):
    """Tail calls that go round between functions ("sub_0080B9(x, dp, db, p_y, p_carry); return;", where
    sub_0080B9 comes back to this function the same way: the scheduler's loop over the tasks, which the split
    spreads over the places where its ways meet) become tail_call(...) (the runtime's: musttail return), in place:
    C then runs them as the jumps they were, whatever the compiler's options, and the loop takes no stack. Only a
    call that ends the function (a return after it, or the function's end), with no address of the caller's own
    variables among its arguments, and between functions that return nothing. Returns how many."""
    by_name, counts = {}, {}
    for entry, text in texts.items():
        found = re.search(r"^void (sub_\w+)\(([^)]*)\)$", text, re.M)
        if found:
            by_name[found.group(1)] = entry
            counts[entry] = 0 if found.group(2) in ("", "void") else found.group(2).count(",") + 1
    edges, places = {}, {}
    for entry, text in texts.items():
        lines = text.split("\n")
        start = next((k for k, line in enumerate(lines) if line.startswith("void sub_")), None)
        if start is None:
            continue
        for k in range(start + 1, len(lines) - 1):
            match = TAIL_CALL.fullmatch(lines[k])
            if match is None or match.group(2) not in by_name:
                continue
            indent, following = match.group(1), lines[k + 1]
            if following == f"{indent}return;" or (indent == "\t" and following == "}"):
                callee = by_name[match.group(2)]
                edges.setdefault(entry, set()).add(callee)
                places.setdefault(entry, []).append((k, callee))
    # the cycles: strongly connected parts of the tail-call graph (Tarjan's, without recursion)
    index, low, on, stack, part, counter = {}, {}, set(), [], {}, [0]
    for root in edges:
        if root in index:
            continue
        work = [(root, iter(sorted(edges.get(root, ()))))]
        index[root] = low[root] = counter[0]; counter[0] += 1; stack.append(root); on.add(root)
        while work:
            node, children = work[-1]
            child = next(children, None)
            if child is not None:
                if child not in index:
                    index[child] = low[child] = counter[0]; counter[0] += 1; stack.append(child); on.add(child)
                    work.append((child, iter(sorted(edges.get(child, ())))))
                elif child in on:
                    low[node] = min(low[node], index[child])
                continue
            work.pop()
            if work:
                low[work[-1][0]] = min(low[work[-1][0]], low[node])
            if low[node] == index[node]:
                while True:
                    member = stack.pop(); on.discard(member); part[member] = node
                    if member == node:
                        break
    made = 0
    for entry, found in places.items():
        lines = texts[entry].split("\n")
        for k, callee in sorted(found, reverse=True):
            if part.get(callee) != part.get(entry):     # (not in a cycle with this function)
                continue
            if counts.get(callee, 99) > max(REGISTER_ARGUMENTS, counts.get(entry, 0)):
                continue        # (arguments on the stack past the caller's own: no jump can hand them over)
            match = TAIL_CALL.fullmatch(lines[k])
            indent = match.group(1)
            lines[k] = f"{indent}tail_call({match.group(2)}({match.group(3)}));"
            if lines[k + 1] == f"{indent}return;":
                del lines[k + 1]
            made += 1
        texts[entry] = "\n".join(lines)
    return made


def linear_starts(mem, address, m, x, limit=24):
    """The instruction starts from 'address' with widths 'm' and 'x', straight on (REP and SEP followed) to the
    first jump, branch, call or return: (set of starts, set of bytes they cover)."""
    from w65816 import disassembler as dis
    starts, covered = set(), set()
    for _ in range(limit):
        instruction = dis.decode(mem, address, m, x)
        starts.add(address)
        covered.update(range(address, address + instruction.length))
        if instruction.flow != dis.FLOW_NORMAL:
            break
        if instruction.mnemonic in ("rep", "sep"):
            bits = instruction.operand.value or 0
            if bits & 0x20:
                m = instruction.mnemonic == "sep"
            if bits & 0x10:
                x = instruction.mnemonic == "sep"
        elif instruction.mnemonic in ("plp", "xce", "rti"):
            break
        address = (address & 0xFF0000) | ((address + instruction.length) & 0xFFFF)
    return starts, covered


def misdecoded(refused, built, by_id, cart):
    """Functions the stack pass refuses with widths at which their bytes read as other instructions than at the
    widths of the same code the pass takes (MMX 07F24F: LDX #$00 LDY #$0B read with a 16-bit X as LDX #$A000
    PHD, a push nothing pulls). The analysis brings those widths in on a path the game never takes (after a
    call that set X to 16 bits, a test of a value the call cleared): the code is no code with them. Their calls
    stop the run with the address (invalid_flags), as an index past a table does. Returns their ids."""
    mem = cartridge.Memory(cart)
    taken = {}
    for entry in built:
        node = by_id.get(entry)
        if node is not None:
            taken.setdefault(node[0] & 0xFFFFFF, []).append(node)
    wrong = set()
    for entry in refused:
        node = by_id.get(entry)
        if node is None or node[1] is None or node[2] is None:
            continue
        starts, covered = linear_starts(mem, node[0], node[1], node[2])
        for other in taken.get(node[0] & 0xFFFFFF, ()):
            if other[1] is None or other[2] is None:
                continue
            other_starts, other_covered = linear_starts(mem, other[0], other[1], other[2])
            both = covered & other_covered
            if {a for a in starts if a in both} != {a for a in other_starts if a in both}:
                wrong.add(entry)
                break
    return wrong


def caller_reads(function):
    """How many reads of the caller's stack (at or past the return address) the function has, after the stack
    pass."""
    found = 0
    for block in function.blocks.values():
        for statement in block.statements + ([block.end] if block.end is not None else []):
            for expression in ir.statement_expressions(statement):
                found += sum(1 for node in ir.walk(expression) if isinstance(node, ir.Stack) and node.offset >= 0)
    return found


def stack_clean(function):
    """Whether the stack pass takes a copy of the function with no read of its caller's stack."""
    trial = copy.deepcopy(function)
    try:
        stack.analyse(trial)
    except stack.StackError:
        return False
    return not stack.leftovers(trial) and not caller_reads(trial)


def cut_misread(built, builder, cart):
    """A function the stack pass refuses, or that reads its caller's stack, where code is reached with two widths
    whose bytes read as different instructions: the path that brings the widths the bytes are no code with (after
    a call that set X to 16 bits, a test of a value that call cleared: MMX2 078FA8, after 00DB4B, LDY #$08 JSL
    read as LDY #$2208 PLD) is cut, its node stopping the run (invalid_flags), where cutting it alone makes the
    function one the pass takes whole. Returns how many functions changed."""
    mem = cartridge.Memory(cart)
    builder.cut = {}
    changed = 0
    for entry, function in list(built.items()):
        if stack_clean(function):
            continue
        body = builder.program.bodies.get(builder.by_id.get(entry)) if hasattr(builder, "by_id") else None
        if body is None:
            continue
        by_address = {}
        for node in body:
            if node[1] is not None and node[2] is not None:
                by_address.setdefault(node[0], []).append(node)
        candidates = []
        for address, nodes in by_address.items():
            if len(nodes) < 2:
                continue
            decoded = {node: linear_starts(mem, *node) for node in nodes}
            for node in nodes:
                starts, covered = decoded[node]
                for other in nodes:
                    other_starts, other_covered = decoded[other]
                    both = covered & other_covered
                    if other != node and {a for a in starts if a in both} != {a for a in other_starts if a in both}:
                        candidates.append(node)
                        break
        key = builder.by_id[entry]
        # (a node whose widths its own code has just set, SEP or REP a few instructions before on the one way to it,
        # is read rightly: it is the other reading of its bytes that is cut, though cutting either would leave a
        # function the pass takes (Goof Troop's 009D5C after SEP #$30 at 009D56))
        before = {}
        for node in body:
            for following in builder.program.edges.get(node, ()):
                before.setdefault(following, set()).add(node)

        def anchored(node):
            for _ in range(8):
                ways = before.get(node, ())
                if len(ways) != 1:
                    return False
                node = next(iter(ways))
                instruction = builder.program.found.result.instructions.get(node[0])
                if instruction is None or instruction.flow != dis.FLOW_NORMAL:
                    return False
                if instruction.mnemonic in ("sep", "rep") and instruction.operand.value & 0x30:
                    return True
            return False

        rightly = {}        # (widths -> how many candidates are read rightly with them)
        for node in candidates:
            if anchored(node):
                rightly[node[1:]] = rightly.get(node[1:], 0) + 1
        candidates = [node for node in candidates if not anchored(node)]
        good = []
        for node in sorted(candidates, key=repr)[:8]:
            builder.cut[key] = {node}
            try:
                trial = builder.build(key)
            except functions.Unsupported:
                continue
            if stack_clean(trial):
                good.append(node)
        builder.cut.pop(key, None)
        if not good and candidates:
            # no one path alone: the widths come back from a call and the misread code goes round, entered at
            # several places and with several widths (Goof Troop's 009D5C: a callee far down, 018629, returns with
            # a 16-bit A on a way its counter rules out, and the loop after the call at 009D87 then reads as other
            # instructions that branch into the middle of 009D56's). All the candidates of other widths than one
            # are cut together: the widths of the code read rightly first, then the function's own, then those
            # most of its code has
            counts = {}
            for node in body:
                counts[node[1:]] = counts.get(node[1:], 0) + 1
            for kept in sorted(counts, key=lambda widths: (-rightly.get(widths, 0), widths != key[1:],
                                                           -counts[widths], repr(widths))):
                group = {node for node in candidates if node[1:] != kept}
                if not group or len(group) == len(candidates) and kept != key[1:]:
                    continue
                builder.cut[key] = group
                try:
                    trial = builder.build(key)
                except functions.Unsupported:
                    builder.cut.pop(key, None)
                    continue
                if stack_clean(trial):
                    good = sorted(group, key=repr)
                    break
                builder.cut.pop(key, None)
        if good:
            builder.cut[key] = set(good)
            built[entry] = builder.build(key)
            changed += 1
    return changed


def through_core(built, refused, by_id, wrong=frozenset(), leaves_d=frozenset()):
    """Calls of functions the stack pass refuses become calls of the reference's core (function.core_call), which
    runs them as the CPU would: a tail call then returns. Calls of those 'wrong' lists (misdecoded) stop the run
    instead. 'leaves_d': the nodes of those that return with another D (Builder.leaves_d). Returns how many."""
    changed = 0
    for function in built.values():
        for block in function.blocks.values():
            out = []
            for statement in block.statements:
                if isinstance(statement, ir.Call) and statement.target in wrong:
                    stop = ir.Effect("invalid_flags", (ir.const(by_id[statement.target][0] & 0xFFFFFF, 32),))
                    stop.origin = getattr(statement, "origin", None)
                    out.append(stop)
                    changed += 1
                    continue
                if isinstance(statement, ir.Call) and statement.target in refused:
                    node = by_id[statement.target]
                    # (S as the callee starts: the stack pass has lowered it by the call's return address)
                    for made in functions.core_call(node[0], node[1], node[2], leaves_d=node in leaves_d):
                        made.origin = getattr(statement, "origin", None)
                        out.append(made)
                    changed += 1
                    continue
                out.append(statement)
            block.statements = out
            if isinstance(block.end, ir.TailCall) and block.end.target in wrong:
                block.statements.append(ir.Effect("invalid_flags", (ir.const(
                    by_id[block.end.target][0] & 0xFFFFFF, 32),)))
                block.end = ir.Return()
                changed += 1
            elif isinstance(block.end, ir.TailCall) and block.end.target in refused:
                node = by_id[block.end.target]
                block.statements.extend(functions.core_call(node[0], node[1], node[2], leaves_d=node in leaves_d))
                block.end = ir.Return()
                changed += 1
    return changed


def placed_address(address, cart):
    """'address' at its one place for all mirrors (cartridge.place), or None: a constant, or a constant plus an
    index whose whole range stays in one memory and keeps its order there (the work RAM the system banks show at
    $0000-$1FFF is $7E0000's; a table in a ROM bank)."""
    if isinstance(address, ir.Const):
        where = cart.place(address.value)
        return ir.const(where, address.bits) if where is not None and where != address.value else None
    if not (isinstance(address, ir.Op) and address.name == "add" and isinstance(address.args[0], ir.Const)):
        return None
    base = address.args[0].value
    found = timing.interval(address.args[1], {})
    if found is None or found[0] != 0 or found[1] > 0xFFFF:
        return None
    high = base + found[1]
    low_place, high_place = cart.place(base), cart.place(high)
    if low_place is None or high_place is None or high_place - low_place != found[1] or base == low_place:
        return None
    region = (lambda a: "ram" if 0x7E0000 <= a < 0x800000 else "registers" if a < 0x10000 else "rom")
    if region(low_place) != region(high_place) or region(low_place) == "registers" \
            or timing.register(base) or timing.register(high):
        return None
    if region(low_place) == "rom" and (low_place >> 16) != (high_place >> 16):
        return None
    return ir.op("add", (ir.const(low_place, address.args[0].bits), address.args[1]), address.bits)


def placed(function, cart):
    """Every memory access's address at its one place for all mirrors (placed_address)."""
    def change(node):
        if isinstance(node, ir.Load):
            where = placed_address(node.address, cart)
            if where is not None:
                return ir.Load(where, node.bits)
        return None
    for block in function.blocks.values():
        for statement in block.statements:
            if isinstance(statement, ir.Store):
                where = placed_address(statement.address, cart)
                if where is not None:
                    statement.address = where
            ir.map_statement(statement, change)
        if block.end is not None and not isinstance(block.end, (ir.Goto, ir.Return, ir.TailCall)):
            ir.map_statement(block.end, change)


def prepared(rom_path, cache):
    """prepare(), kept in 'cache' (a pickle, rebuilt when the ROM or the tools are newer): writing the C again
    does not take the analysis's minutes."""
    import pickle
    if cache is not None:
        cache = Path(cache)
        # (the writer's own modules, this file, which holds the writing too, and the per-function test and frame
        # check, which only run the C, do not make it stale; nor do the reference tools of snes/reference, which
        # check the lift and run the ROM)
        writing = {"emit.py", "cprint.py", "memory.py", "pointers.py", "decompile_65816.py", "expressions.py",
                   "cleanup.py", "structure.py", "gotos.py", "knownbits.py", "bytesplit.py", "variables.py",
                   "domains.py", "diff_functions.py", "check_c.py", "words.py", "ramwords.py", "timing_sidecar.py"}
        tools = [path for path in CORE.rglob("*.py")
                 if path.name not in writing and "reference" not in path.relative_to(CORE).parts[:2]]
        newest = max(path.stat().st_mtime for path in tools + [Path(rom_path)]
                     + ([Path(functions.RAM_CODE_PATH)] if functions.RAM_CODE_PATH else []))
        if cache.exists() and cache.stat().st_mtime > newest:
            configure()
            sys.setrecursionlimit(100000)
            with cache.open("rb") as handle:
                kept = pickle.load(handle)
            program = types.SimpleNamespace(cart=cartridge.detect(Path(rom_path).read_bytes()))
            # (the stack arguments' registers, which the pass made the CPU's as it ran: stackargs.declare)
            stackargs.declare(sorted({node.index for function in kept[0].values()
                                      for block in function.blocks.values()
                                      for statement in block.statements + [block.end]
                                      for expression in ir.statement_expressions(statement)
                                      for node in ir.walk(expression)
                                      if isinstance(node, ir.Reg) and node.index >= stackargs.BASE}
                                     | {statement.index for function in kept[0].values()
                                        for block in function.blocks.values() for statement in block.statements
                                        if isinstance(statement, ir.SetReg) and statement.index >= stackargs.BASE}))
            return (program,) + kept
    made = prepare(rom_path)
    if cache is not None:
        # (the program's discovery holds the ROM's readers: the cartridge is read again instead)
        sys.setrecursionlimit(100000)
        cache.parent.mkdir(parents=True, exist_ok=True)
        try:
            with cache.open("wb") as handle:
                pickle.dump(made[1:], handle, protocol=pickle.HIGHEST_PROTOCOL)
        except (pickle.PicklingError, TypeError, AttributeError) as error:
            cache.unlink(missing_ok=True)
            log(f"the analysis is not kept: {error}")
    return made


def stack_value_kept(built):
    """S's value (stack.STACK_VALUE) a variable of each function: a callee's changes to it are its own (its pushes,
    the calls it makes), the caller's stays as it was (dataflow.py: function.preserved)."""
    for function in built.values():
        if not hasattr(function, "preserved"):
            function.preserved = set()
        function.preserved.add(functions.STACK_VALUE)


def thread_entries(thread_starts, built):
    """The functions a thread starts at (analysis.analyze, threads): the CPU enters them from the scheduler's switch,
    with the registers it had there, so, like the interrupt handlers, they have no caller in the C to say what they
    take (signatures.OPEN) and their DB and D are not known (banks.Banks roots)."""
    places = {address for address, _, _ in thread_starts}
    return sorted(entry for entry in built if entry & 0xFFFFFF in places)


def stack_return_address(s):
    """C for the three bytes above S 's' (a C expression) on the board's stack: the return address there, for a
    function the runtime enters that reads its own (a thread's first code that hands its return address's bytes on
    to a callee that reads them, Mega Man X3's 008148)."""
    return " | ".join(f"((uint32_t)snes_read8((uint16_t)({s} + {1 + byte}u)) << {8 * byte})" for byte in range(3))


def vectors_c(cart, built, handlers, emitter, thread_starts=()):
    """vectors.c: the entries the runtime calls (snes_runtime.h), each the C of the function at its vector, called
    with what it takes as zeros (a handler's registers are the interrupted code's, which it does not read); and the
    threads' first code (analysis.analyze, threads), each called with the registers its switch hands over."""
    vectors = cart.vectors()
    lines = ["/* Generated by tools/core/snes/decompile_65816.py from the game's ROM: do not edit, and do not commit */",
             "#include \"game.h\"", ""]
    for entry_name, vector in (("game_reset", "reset"), ("game_nmi", "native_nmi"), ("game_irq", "native_irq")):
        place = cart.canonical(vectors[vector])
        found = sorted(entry for entry in built if entry & 0xFFFFFF == place and (vector == "reset" or entry in handlers))
        lines.append(f"void {entry_name}(void)")
        lines.append("{")
        if not found:
            lines.append(f"\tnot_decompiled(0x{vectors[vector]:06X}u);")
        else:
            entry = found[0]
            # (S: the interrupted code's, less what the interrupt pushed; the rest the handler does not read)
            arguments = ["interrupt_stack()" if value == ("r", functions.STACK_VALUE) and vector != "reset" else "0"
                         for value in emitter.by_value(entry)]
            if entry in emitter.needs_return_address:
                arguments.insert(0, "0" if vector == "reset" else stack_return_address("interrupt_stack()"))
            pointers_ = emitter.by_pointer(entry)
            if pointers_:
                lines.append(f"\tuint32_t scratch[{len(pointers_)}];")
                arguments += [f"(void *)&scratch[{number}]" for number in range(len(pointers_))]
            lines.append(f"\t{emitter.names[entry]}({', '.join(arguments)});")
        lines += ["}", ""]
    lift = functions.lift
    registers = {lift.A: 0, lift.X: 1, lift.Y: 2, lift.D: 3, lift.DB: 4}
    entries = []
    for address, m, x in sorted(thread_starts, key=repr):
        found = sorted(entry for entry in built if entry & 0xFFFFFF == address)
        lines.append(f"static void thread_{address:06X}(void)")
        lines.append("{")
        if found:
            entry = found[0]
            arguments = []
            for kind, which in emitter.by_value(entry):
                if kind == "r" and which in registers:
                    arguments.append(f"core_register({registers[which]})")
                elif kind == "r" and which == functions.STACK_VALUE:
                    arguments.append("thread_token()")      # (the S its switch gave it: snes_runtime.h)
                elif kind == "f" and which in functions.CORE_FLAGS:
                    arguments.append(f"core_flag({functions.CORE_FLAGS.index(which)})")
                else:
                    arguments.append("0")
            if entry in emitter.needs_return_address:
                arguments.insert(0, stack_return_address("thread_token()"))
            pointers_ = emitter.by_pointer(entry)
            if pointers_:
                lines.append(f"\tuint32_t scratch[{len(pointers_)}];")
                arguments += [f"(void *)&scratch[{number}]" for number in range(len(pointers_))]
            lines.append(f"\t{emitter.names[entry]}({', '.join(arguments)});")
        else:
            values = ", ".join([f"core_register({n})" for n in range(5)] + [f"core_flag({n})" for n in range(5)])
            # (S: the core's, which the switch gave it)
            lines.append(f"\tcore_call(0x{address:06X}u, {int(bool(m))}, {int(bool(x))}, {values}, CORE_STACK);")
        lines += ["}", ""]
        entries.append(f"\t{{0x{address:06X}u, thread_{address:06X}}},")
    lines.append("/* the code after a thread switch that starts a thread (snes_runtime.h thread_switch) */")
    lines.append("const SnesThreadEntry snes_thread_entries[] = {")
    lines += entries or ["\t{0, 0},"]
    lines += ["};", f"const unsigned snes_thread_entries_count = {len(entries)};", ""]
    # the targets the C has cases for at each jump through a pointer the game keeps in work RAM (known_target)
    known = []
    sites = {}
    for function in built.values():
        for site, targets in getattr(function, "known_targets", {}).items():
            sites.setdefault(site, set()).update(targets)
    for site in sorted(sites):
        known += [site, len(sites[site])] + sorted(sites[site])
    lines.append("/* jumps through pointers kept in work RAM: the jump, how many targets the C knows, the targets */")
    lines.append("const uint32_t snes_known_targets[] = {")
    for start in range(0, len(known), 8):
        lines.append("\t" + " ".join(f"0x{value:06X}u," for value in known[start:start + 8]))
    lines += ["\t0," if not known else "", "};", f"const unsigned snes_known_targets_count = {len(known)};", ""]
    # the widths each block starts with, for the runtime to give a handler entered there (snes_runtime.h); a block
    # entered with them unknown, or one way and another, is left out (the runtime keeps the last it had)
    widths = {}
    for function in built.values():
        for block in function.blocks.values():
            for statement in block.statements:
                if isinstance(statement, ir.Effect) and statement.name == "snes_block":
                    widths.setdefault(statement.args[0].value, set()).add(statement.args[1].value)
    known = sorted((address, values.pop()) for address, values in widths.items() if len(values) == 1 and values != {4})
    log(f"blocks with their widths known: {len(known)} of {len(widths)}")
    lines.append("/* the widths (M x 2 + X) each block of the C starts with, by address: where an interrupt takes them */")
    lines.append("const uint32_t snes_block_widths[] = {")
    for start in range(0, len(known), 6):
        lines.append("\t" + " ".join(f"0x{address << 2 | value:08X}u," for address, value in known[start:start + 6]))
    lines += ["};", f"const unsigned snes_block_widths_count = {len(known)};", ""]
    return "\n".join(lines)


def read_names(path):
    """A names file: lines 'ADDRESS NAME' (the address in hex, as the CPU sees it), '#' comments. Any game may have
    one (made from what a community found); a function without a name keeps sub_ADDRESS."""
    given = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].split()
        if len(line) == 2 and re.fullmatch(r"[A-Za-z_]\w*", line[1]):
            given[int(line[0], 16)] = line[1]
    return given


def give_names(functions, given):
    """Renames the functions 'given' names (in place), each name once: a second function of one name, or one whose
    name the runtime has, keeps sub_ADDRESS. Returns how many."""
    taken = set()
    count = 0
    for entry in sorted(functions):
        name = given.get(entry)
        if name is None or name in taken or name.startswith(("snes_", "core_", "game_", "rt_", "sub_")):
            continue
        taken.add(name)
        functions[entry].name = name
        count += 1
    return count


def leaders_c(leaders_path=None):
    """leaders.c: where blocks start among the instructions (the file snesref --leaders reads, translate_65816.py's
    leaders.txt), as the runtime's table: an interrupt comes only there, in code the core runs too (snes_machine.c),
    as in the reference the C is checked with. Without a file the table is empty: an interrupt may come at any
    instruction the core runs."""
    entries = []
    if leaders_path:
        for line in Path(leaders_path).read_text().split("\n"):
            if line.strip():
                address, kind = line.split()
                entries.append(int(address, 16) << 1 | (kind == "L"))
    lines = ["/* Generated by tools/core/snes/decompile_65816.py: do not edit, and do not commit */",
             "#include \"snes_runtime.h\"", "",
             "/* address << 1 | 1 where a block starts, 0 inside one (sorted) */",
             "const uint32_t snes_leaders[] = {"]
    for i in range(0, len(entries), 8):
        lines.append("\t" + ", ".join(f"0x{e:07X}" for e in entries[i:i + 8]) + ",")
    if not entries:
        lines.append("\t0")
    lines += ["};", f"const unsigned snes_leaders_count = {len(entries)};", ""]
    return "\n".join(lines)


ACCESS_TIME = re.compile(r"^(\t+)access_cycles\((.*)\);$")
PAGE_COST = re.compile(r"^(\t+)cycles_if\(\((\w+) & 0xFFu\) != 0u, 6\);$")
CYCLES = re.compile(r"^(\t+)cycles\((.*)\);$")


STACK_MOVE = re.compile(r"^(\t+)stack_pointer ([-+])= (\d+)u;$")
STACK_ARGUMENT = re.compile(r"(?<=[(,] )stack_pointer(?=[,)])|(?<=\()stack_pointer(?=[,)])")


def fold_stack_calls(text):
    """A call's return address written into the S it passes (stack.STACK_VALUE): "stack_pointer -= 2u;", a call that
    passes stack_pointer, "stack_pointer += 2u;" become the call with "stack_pointer - 2u" (a parameter: the callee
    cannot change the caller's). Without the "+=" (nothing reads stack_pointer after: the data flow dropped it) only
    where the function does not mention stack_pointer again. (text, how many)"""
    lines = text.split("\n")
    out = []
    count = 0
    at = 0
    while at < len(lines):
        line = lines[at]
        moved = STACK_MOVE.match(line)
        if moved and moved.group(2) == "-" and at + 1 < len(lines):
            pad, size = moved.group(1), moved.group(3)
            call = lines[at + 1]
            back = lines[at + 2] if at + 2 < len(lines) else ""
            if call.startswith(pad) and not call.startswith(pad + "\t") and len(STACK_ARGUMENT.findall(call)) == 1 \
                    and call.count("stack_pointer") == 1 and call.rstrip().endswith(");"):
                returned = STACK_MOVE.match(back)
                if returned and returned.group(1) == pad and returned.group(2) == "+" \
                        and int(returned.group(3)) <= int(size):
                    # (pushes before the call and its return address in one: what stays pushed stays a move)
                    kept = int(size) - int(returned.group(3))
                    if kept:
                        out.append(f"{pad}stack_pointer -= {kept}u;")
                    out.append(STACK_ARGUMENT.sub(f"stack_pointer - {returned.group(3)}u", call))
                    count += 1
                    at += 3
                    continue
                if not any("stack_pointer" in later for later in lines[at + 2:]):
                    out.append(STACK_ARGUMENT.sub(f"stack_pointer - {size}u", call))
                    count += 1
                    at += 2
                    continue
            # (a push and its pull round one statement that does not read S and opens no block: both go)
            if call.startswith(pad) and not call.startswith(pad + "\t") and "stack_pointer" not in call \
                    and call.rstrip().endswith(";") and "{" not in call and "}" not in call \
                    and not call.lstrip().startswith(("return", "break", "continue", "goto", "tail_call")) \
                    and back == f"{pad}stack_pointer += {size}u;":
                out.append(call)
                count += 1
                at += 3
                continue
        out.append(line)
        at += 1
    return "\n".join(out), count


def fold_accesses(text):
    """The timing of each access written with it (the time is the same: the runtime adds it as the separate calls
    did, in the same order, snes_runtime.h): access_cycles(X) on the line before the access to X makes it
    bus_read8(X) or bus_write8(X, ...); the direct page's cost (cycles_if on D's low byte) on the line before a
    bus access to (D + offset) & 0xFFFF makes it direct_read8(D, offset) or direct_write8(D, offset, ...).
    Returns the text and how many lines went."""
    lines = text.split("\n")
    out, folded = [], 0
    k = 0
    while k < len(lines):
        line = lines[k]
        found = ACCESS_TIME.match(line)
        if found and k + 1 < len(lines):
            address = found.group(2)
            following = lines[k + 1]
            for kind in ("read8", "write8"):
                call = f"snes_{kind}({address}" + (")" if kind == "read8" else ", ")
                if following.count(call) == 1 and following.count(f"snes_{kind}(") == 1:
                    lines[k + 1] = following.replace(call, f"bus_{kind}({address}" + (")" if kind == "read8" else ", "))
                    folded += 1
                    break
            else:
                out.append(line)
            k += 1
            continue
        out.append(line)
        k += 1
    lines, out = out, []
    k = 0
    while k < len(lines):
        line = lines[k]
        found = PAGE_COST.match(line)
        if found and k + 1 < len(lines):
            register = found.group(2)
            following = lines[k + 1]
            access = re.search(r"bus_(read8|write8)\(\(" + re.escape(register) + r" \+ ([^;]*?)\) & 0xFFFFu(\)|, )",
                               following)
            first = re.search(r"\b(bus|snes)_(read|write)\d+\(", following)
            if access and first and first.start() == access.start() and following.count("bus_") == 1:
                kind, offset, tail = access.group(1), access.group(2), access.group(3)
                lines[k + 1] = following[:access.start()] + f"direct_{kind}({register}, {offset}" + tail \
                    + following[access.end():]
                folded += 1
                k += 1
                continue
        out.append(line)
        k += 1
    # (cycles(a); cycles(b); on adjacent lines: one cycles(a + b), the same time)
    lines, out = out, []
    for line in lines:
        found = CYCLES.match(line)
        if found and out:
            before = CYCLES.match(out[-1])
            if before and before.group(1) == found.group(1):
                out[-1] = f"{found.group(1)}cycles({before.group(2)} + {found.group(2)});"
                folded += 1
                continue
        out.append(line)
    return "\n".join(out), folded


def fold_taken(functions):
    """A branch whose taken way is a block that only pays the taken cost (timing.taken_edges): the cost goes into
    the condition, taken(condition), which adds it when the condition holds, and the way goes straight on. The
    time is the same (the cost is added before the next point the board runs at, as before), and the C structures
    as it would without it (a loop's do ... while). In place; returns how many."""
    count = 0
    for function in functions:
        predecessors = Counter(target for block in function.blocks.values() for target in block.successors())
        for label, block in list(function.blocks.items()):
            end = block.end
            if not isinstance(end, ir.Branch) or end.target == end.otherwise:
                continue
            edge = function.blocks.get(end.target)
            if edge is None or edge is block or predecessors[end.target] != 1 or not isinstance(edge.end, ir.Goto) \
                    or len(edge.statements) != 1 or not isinstance(edge.statements[0], ir.Effect) \
                    or edge.statements[0].name != "branch_taken":
                continue
            if edge.end.target == end.otherwise:
                continue        # (a branch to the instruction after it: both ways meet, and the cost is the taken one's)
            end.condition = ir.op("helper:taken", (end.condition,), 1)
            end.target = edge.end.target
            del function.blocks[edge.label]
            count += 1
    return count


def index_bytes_zero(rom_path, program):
    """{function: {X: the high byte, Y: the high byte}} for each function that starts with 8-bit index registers:
    the CPU holds their high bytes at 0 then (knownbits.ENTRY_ZERO), so a function's 'x' is a byte from its
    start, whoever calls it. (A program read from the cache has no discovery: it is made again, in seconds.)"""
    if not hasattr(program, "entries"):
        program, _ = load(rom_path)
    builder = functions.Builder(program, None)
    high = knownbits.FULL & ~0xFF
    return {builder.function_id(node): {functions.lift.X: high, functions.lift.Y: high}
            for node in program.entries if node[2]}


# A kept in C as its two bytes, a and b, in the functions that write its low byte alone (decompiler/bytesplit.py)
SPLIT_ACCUMULATOR = True
LOW_A, HIGH_A = 40, 41


def split_accumulator(built, found, flow):
    """decompiler/bytesplit.py on A, in every function that writes A's low byte alone: how many."""
    import dataclasses
    from decompiler import bytesplit
    profile = cpu.current
    if LOW_A not in profile.registers:
        cpu.use(dataclasses.replace(
            profile, registers=profile.registers + (LOW_A, HIGH_A),
            register_bits={**profile.register_bits, LOW_A: 8, HIGH_A: 8},
            register_names={**profile.register_names, LOW_A: "a", HIGH_A: "b"},
            variable_names={**profile.variable_names, LOW_A: "a", HIGH_A: "b"}))
    a = functions.lift.A

    def mentions(variables):
        return any(variable[0] == "r" and variable[1] == a for variable in variables)

    def targets(statement):
        if isinstance(statement, ir.TailCall):
            return [statement.target]
        if statement.slot is not None:
            return []
        return [statement.target] if statement.target is not None else list(statement.choices)

    def passes(statement, both):
        """Whether the C of a call hands A over (a parameter, or a result, which it copies in too): what its
        prototype says."""
        for target in targets(statement):
            signature = found.get(target)
            if signature is None:
                return True
            if mentions(signature.results) or (both and mentions(signature.params)):
                return True
        return False

    def reads(entry):
        def check(statement):
            if isinstance(statement, ir.Call):
                return passes(statement, True)
            if isinstance(statement, ir.TailCall):
                # (what the function hands back is copied back after the call it ends in, too)
                return passes(statement, True) or mentions(found[entry].results)
            if isinstance(statement, ir.Effect):
                return mentions(flow.effect(statement)[0]) or mentions(flow.effect(statement)[1])
            if isinstance(statement, ir.Return):
                return mentions(found[entry].results)
            return False
        return check

    def writes(statement):
        """The bytes of A (parts 0 and 1) a call or an effect may change."""
        if isinstance(statement, ir.Call):
            if not passes(statement, False):
                return set()
            written = flow.call_effect(statement)[1]
        elif isinstance(statement, ir.Effect):
            written = flow.effect(statement)[1]
        else:
            return set()
        parts = {variable[2] if len(variable) > 2 else None for variable in written
                 if variable[0] == "r" and variable[1] == a}
        return {0, 1} if None in parts else parts & {0, 1}

    count = 0
    for entry, function in built.items():
        if bytesplit.low_writes(function, a) and bytesplit.split(function, a, LOW_A, HIGH_A, reads(entry), writes):
            count += 1
    return count


# ---- the per-function test (snesref --diff): each function run on the core and as C, from the same state ----

# where the test hands a function its registers and flags and takes back what it hands back (snesref.c's TestRegisters):
# A, X, Y, D, DB, then N, V, Z, C, D's flag; A's bytes on their own are A's slot, their bits in the mask 10 and 11
TEST_SLOTS = {("r", 0): 0, ("r", 1): 1, ("r", 2): 2, ("r", 4): 3, ("r", 5): 4, ("f", "s"): 5, ("f", "ov"): 6,
              ("f", "z"): 7, ("f", "cy"): 8, ("f", "d"): 9}


def test_entries(built, program, handlers, refused):
    """{entry: (M x 2 + X it starts with or None, DB, D it is entered with)}: the widths of its first block, and
    the values the banks pass finds for DB and D (one of them where they may be several), its own bank and 0 where
    nothing says."""
    found_banks = banks.Banks(built, handlers, refused, program.cart.place,
                              reset=program.cart.vectors()["reset"]).run()
    entries = {}
    for entry, function in built.items():
        widths = None
        for statement in function.blocks[function.entry].statements:
            if isinstance(statement, ir.Effect) and statement.name == "snes_block":
                widths = statement.args[1].value if statement.args[1].value < 4 else None
                break
        values = []
        for register, default in ((functions.lift.DB, (entry >> 16) & 0xFF), (functions.lift.D, 0)):
            value = found_banks.entries[entry][register]
            if value is not None and value[0] == "const":
                values.append(value[1])
            elif value is not None and value[0] == "set" and all(v and v[0] == "const" for v in value[1]):
                values.append(min(v[1] for v in value[1]))
            else:
                values.append(default)
        entries[entry] = (widths, values[0], values[1])
    return entries


def test_calls_c(emitter, texts, problems, entries, handlers=(), passed=None):
    """The C of game_test_call(number, registers): the function 'number' of game_tests[] called with what the
    registers hold, its results put back in them; it returns the mask of the slots it hands back (TEST_SLOTS),
    -1 for a function the test leaves out (it takes its return address, or returns for its caller too); the
    interrupt handlers ('handlers': they return by RTI, which a call does not set up) are not listed. Where its
    callers read only some bytes of a register it hands back (cleanup.RESULT_BITS, RESULT_PARTS: the C works out
    only those), r[10 + slot] says which bits to compare."""
    lines = ["/* Generated by tools/core/snes/decompile_65816.py --test-calls: the per-function test's calls (snesref",
             "   --diff); do not edit, and do not commit */", '#include "game.h"', "",
             "/* each function: address << 8 | M x 2 + X << 4 | 1 where they are known, DB << 16 | D */",
             "const uint32_t game_tests[][2] = {"]
    listed = []
    for entry in sorted(texts):
        widths, db, dp = entries.get(entry, (None, 0, 0))
        if entry in dict(problems) or widths is None or entry in handlers:
            continue
        listed.append(entry)
        lines.append(f"	{{0x{(entry & 0xFFFFFF) << 8 | widths << 4 | 1:08X}u, 0x{db << 16 | dp & 0xFFFF:06X}u}},"
                     f"    /* {emitter.names[entry]} */")
    lines += ["};", f"const unsigned game_test_count = {len(listed)};", "",
              "int game_test_call(unsigned number, uint32_t *r)", "{", "	switch (number)", "	{"]

    def read(value, bits):
        if value == ("r", LOW_A):
            return "(r[0] & 0xFFu)"
        if value == ("r", HIGH_A):
            return "(r[0] >> 8)"
        slot = TEST_SLOTS[value]
        return f"r[{slot}]" if bits >= 32 else f"(uint{bits}_t)r[{slot}]"

    def back(value, text, bits):
        """(the C that puts 'text' back where 'value' goes, its bit in the mask)"""
        if value == ("r", LOW_A) or (value == ("r", 0) and bits <= 8):
            return f"r[0] = (r[0] & 0xFF00u) | ((uint32_t){text} & 0xFFu);", 1 << 10
        if value == ("r", HIGH_A):
            return f"r[0] = (r[0] & 0xFFu) | (((uint32_t){text} & 0xFFu) << 8);", 1 << 11
        slot = TEST_SLOTS[value]
        if value[0] == "f":
            return f"r[{slot}] = {text} != 0;", 1 << slot
        return f"r[{slot}] = (uint32_t){text};", 1 << slot

    def kept(entry, value, bits):
        """The bits of a result the callers read, or None for all of them."""
        if value[0] != "r" or value[1] not in (0, 1, 2):
            return None
        parts = cleanup.RESULT_PARTS.get(entry, {}).get(value[1])
        if parts is None:
            return 0xFF if bits <= 8 else None
        return sum(0xFF << (8 * part) for part in parts if part < 2) or None

    for number, entry in enumerate(listed):
        values = list(emitter.by_value(entry)) + list(emitter.by_pointer(entry))
        returned = emitter.returned(entry)
        known = set(TEST_SLOTS) | {("r", LOW_A), ("r", HIGH_A)}
        if emitter.second_entries.get(entry) or entry in emitter.needs_return_address \
                or any(value not in known for value in values + ([returned] if returned else [])):
            lines.append(f"	case {number}: return -1;")
            continue
        body, arguments, mask = [], [], 0
        widths = emitter.param_widths.get(entry, {})
        for value in emitter.by_value(entry):
            bits = widths.get(value[1], register_bits(value[1])) if value[0] == "r" else 32
            arguments.append(read(value, bits))
        for k, value in enumerate(emitter.by_pointer(entry)):
            bits = register_bits(value[1]) if value[0] == "r" else 32
            body.append(f"uint{bits}_t v{k} = {read(value, bits)};")
            arguments.append(f"&v{k}")
        call = f"{emitter.names[entry]}({', '.join(arguments)})"
        if returned is not None:
            bits = emitter.result_bits.get(entry, register_bits(returned[1])) \
                if returned[0] == "r" else 32
            body.append(f"uint{bits}_t result = {call};")
            text, bit = back(returned, "result", bits)
            body.append(text)
            mask |= bit
            keep = kept(entry, returned, bits)
            if keep is not None:
                body.append(f"r[{10 + TEST_SLOTS[returned]}] = 0x{keep:X}u;")
        else:
            body.append(f"{call};")
        for k, value in enumerate(emitter.by_pointer(entry)):
            bits = register_bits(value[1]) if value[0] == "r" else 32
            text, bit = back(value, f"v{k}", bits)
            body.append(text)
            mask |= bit
            keep = kept(entry, value, bits)
            if keep is not None:
                body.append(f"r[{10 + TEST_SLOTS[value]}] = 0x{keep:X}u;")
        lines.append(f"	case {number}:")
        lines.append("	{")
        lines += ["		" + line for line in body]
        lines.append(f"		return 0x{mask:X};")
        lines.append("	}")
    lines += ["	default: return -1;", "	}", "}", ""]
    # (the registers a trial starts from keep to what the function's callers pass: bits every call passes as
    # zero (knownbits.across) are zero in them, on the core and in the C alike, since the C counts on them)
    lines += ["void game_test_registers(unsigned number, uint32_t *r)", "{", "	switch (number)", "	{"]
    for number, entry in enumerate(listed):
        cuts = []
        for index, zero in sorted((passed or {}).get(entry, {}).items()):
            if index == LOW_A:
                cuts.append(f"r[0] &= ~0x{zero & 0xFF:X}u;")
            elif index == HIGH_A:
                cuts.append(f"r[0] &= ~0x{(zero & 0xFF) << 8:X}u;")
            elif ("r", index) in TEST_SLOTS and zero & 0xFFFF:
                cuts.append(f"r[{TEST_SLOTS[('r', index)]}] &= ~0x{zero & 0xFFFF:X}u;")
        if cuts:
            lines.append(f"	case {number}: " + " ".join(cuts) + " break;")
    lines += ["	default: break;", "	}", "}", ""]
    return "\n".join(lines), len(listed)


def write_c(rom_path, out_dir, cache=None, names_path=None, symbols_path=None, leaders_path=None,
            test_calls=None, fields_path=None):
    program, built, refused, flow, found, handlers, thread_starts = prepared(rom_path, cache)
    tests = test_entries(built, program, handlers, refused) if test_calls else None
    knownbits.ENTRY_ZERO = index_bytes_zero(rom_path, program)
    log(f"functions that start with 8-bit index registers: {len(knownbits.ENTRY_ZERO)}")
    if names_path:
        log(f"functions named from {Path(names_path).name}: {give_names({**built, **refused}, read_names(names_path))}")
    names = {entry: function.name for entry, function in built.items()}
    names.update({entry: function.name for entry, function in refused.items()})
    before = sum(len(block.statements) for function in built.values() for block in function.blocks.values())
    arguments = {}
    for entry, signature in found.items():
        registers = {value[1] for value in signature.params - signature.results if value[0] == "r"}
        returned = next(iter(signature.results)) if len(signature.results) == 1 else None
        if returned is not None and returned[0] == "r" and returned in signature.params:
            registers.add(returned[1])
        arguments[entry] = registers
    whole, live_after, live_at_start = set(), {}, {}
    # how much of a register it hands back its callers read (cleanup.RESULT_BITS, RESULT_PARTS): a function whose
    # callers read only A's low byte returns that byte, and the high byte it keeps in 8-bit code is dead; the
    # interrupt handlers have a second way in (their callers are not known): they hand back all of it
    closed = set(handlers) | set(thread_entries(thread_starts, built))
    cleanup.RESULT_BITS, cleanup.RESULT_PARTS = decompile.result_widths(built, found, flow, closed)
    log(f"results narrower than their register: {len(cleanup.RESULT_BITS)} single, "
        f"{len(cleanup.RESULT_PARTS)} of several")
    if SPLIT_ACCUMULATOR:
        log(f"functions with A kept as two bytes: {split_accumulator(built, found, flow)}")
    for entry, function in built.items():
        expressions.drop_repacks(function, flow)
        after, start = cleanup.eliminate(flow, function, found[entry].results, signatures.CONTEXT, arguments)
        expressions.tidy(function, flow, after, whole)
        results_of_calls = decompile.call_results(function, found, flow)
        if expressions.propagate_constants(function, results_of_calls, signatures.CONTEXT) \
                | expressions.fold_kept_constants(function, results_of_calls, signatures.CONTEXT):
            after, start = cleanup.eliminate(flow, function, found[entry].results, signatures.CONTEXT, arguments)
            expressions.tidy(function, flow, after, whole)
        if expressions.inline_registers(function, flow, after, whole):
            expressions.simplify_function(function)
            # (a temporary that the two bytes of A read, put back together by the inlining, is read once now)
            if expressions.inline_temporaries(function, flow):
                expressions.simplify_function(function)
        if expressions.switch_values(function, flow):
            after, start = cleanup.eliminate(flow, function, found[entry].results, signatures.CONTEXT, arguments)
            expressions.tidy(function, flow, after, whole)
        knownbits.simplify(function, found[entry], signatures.CONTEXT, results_of_calls)
        expressions.simplify_function(function)
        placed(function, program.cart)
        live_after[entry] = after
        live_at_start[entry] = start
    # the bits known zero across calls: what every call passes, what every way back hands back (knownbits.across)
    results_of_calls = {entry: decompile.call_results(function, found, flow) for entry, function in built.items()}
    passed, handed = knownbits.across(built, found, signatures.CONTEXT, results_of_calls, closed)
    for entry, function in built.items():
        knownbits.simplify(function, found[entry], signatures.CONTEXT, results_of_calls[entry], passed.get(entry),
                           handed)
        expressions.simplify_function(function)

    if symbols_path is None:
        symbols_path = CORE.parents[1] / "build" / "empty_symbols.txt"
        symbols_path.parent.mkdir(parents=True, exist_ok=True)
        symbols_path.write_text("")
    known = disassemble.load_names(Path(symbols_path), {})
    emit.name_registers(known)
    emit.use_memory_map(known, program.cart)
    typing = pointers.Program(built, flow, found,
                              {entry: decompile.call_results(function, found, flow) for entry, function in built.items()},
                              signatures.CONTEXT, known.targets, {}, {})
    fields, accesses = typing.run()
    through = [(hit[1], hit[2]) for found_fields in fields.values() for hit in found_fields.values()
               if hit[0] == "global"]
    # (work RAM's 16-bit values as 16-bit accesses: its variables then have the widths the code gives them)
    log(f"16-bit values of work RAM read and written as such: {ramwords.pair_all(built.values())}")
    # (a temporary both of whose bytes went into one such access is read once now: it goes into its use)
    for function in built.values():
        if expressions.inline_temporaries(function, flow):
            expressions.simplify_function(function)
    named = memory.Memory(known, memory.accesses_of(built.values()) + through, {})
    always = {entry: set(summary.always) for entry, summary in flow.summaries.items()}
    def emitted():
        """The C of every function as the analysis left it: (texts, problems, emitter)."""
        emitter = emit.SnesEmitter(built, found, names, named, always, pointers.Layouts(accesses, known))
        emitter.register_names = {}
        emitter.writes = {entry: set(summary.writes) for entry, summary in flow.summaries.items()}
        emitter.param_pointers = {}
        emitter.result_bits = dict(cleanup.RESULT_BITS)
        emitter.flow = flow
        emitter.data_labels = {}
        emitter.code_labels = {}
        emitter.comments = {}
        emitter.constants = {}
        emitter.replaced = {}
        emitter.param_names, emitter.result_names, emitter.local_sites, emitter.local_names = {}, {}, {}, {}
        from decompiler import emit as decompiler_emit
        emitter.flag_names = decompiler_emit.inherited_flag_names(built, found, flow, {}, live_after)
        emitter.flag_names_given = set()
        for entry, function in built.items():
            structure.split_loop_entries(function, (live_after[entry], fields[entry]))
        writers = {entry: emit.SnesWriter(emitter, function, live_after[entry], fields[entry], live_at_start[entry])
                   for entry, function in built.items()}
        texts, problems = {}, []
        for entry, writer in writers.items():
            try:
                texts[entry] = writer.write()
            except (decompiler_emit.EmitError, GotoError) as problem:
                problems.append((entry, str(problem)))
            except Exception as problem:                                    # noqa: BLE001 (listed, not hidden)
                problems.append((entry, f"{type(problem).__name__}: {problem}"))
        for entry, problem in problems:
            # (the functions the C could not be written for still have their prototype, which their callers use)
            returned = emitter.returned(entry)
            texts[entry] = (f"/* {problem[:150].replace('*/', '* /')} */\n{emitter.prototype(entry)}\n{{\n"
                            f"\tnot_decompiled(0x{entry & 0xFFFFFF:06X}u);\n"
                            + ("\treturn 0;\n" if returned is not None else "") + "}\n")
        emitter.shared_results = decompiler_emit.shared_results(texts.values())
        for entry in texts:
            if entry in writers and entry not in dict(problems) and emitter.shared_results.get(emitter.names.get(entry)):
                texts[entry] = writers[entry].write()
        texts = {entry: emit.drop_unchanged_copies(text) for entry, text in texts.items()}
        return texts, problems, emitter

    # (each function's folder: what part of the game it is, by the hardware it touches, domains.py)
    domain_of = domains.classify(built, handlers)
    log("domains: " + ", ".join(f"{domain} {count}" for domain, count in
                                 Counter(domain_of.values()).most_common()))

    def write_tree(out_dir, texts, emitter, vectors_text):
        out_dir = Path(out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        for stale in [*out_dir.rglob("*.c"), *out_dir.rglob("*" + timing_sidecar.SUFFIX)]:
            stale.unlink()
        for folder in domains.DOMAINS:
            if (out_dir / folder).is_dir() and not any((out_dir / folder).iterdir()):
                (out_dir / folder).rmdir()
        files = {}
        for entry in sorted(texts):
            bank = (entry & 0xFF0000) >> 16
            files.setdefault(f"{domain_of.get(entry, 'game')}/bank_{bank:02X}.c", []).append(entry)
        prototypes = []
        for name, entries in sorted(files.items(), key=lambda item: (domains.DOMAINS.index(item[0].split("/")[0]),
                                                                     item[0])):
            prototypes.append(f"/* {name} */")
            prototypes += [emitter.prototype(entry) + ";" for entry in entries]
            (out_dir / name).parent.mkdir(exist_ok=True)
            (out_dir / name).write_text(
                "/* Generated by tools/core/snes/decompile_65816.py from the game's ROM: do not edit, and do not commit */\n"
                + "#include \"game.h\"\n\n" + "\n".join(texts[entry] for entry in entries) + "\n", encoding="ascii")
        (out_dir / "vectors.c").write_text(vectors_text, encoding="ascii")
        (out_dir / "leaders.c").write_text(leaders_c(leaders_path), encoding="ascii")
        (out_dir / "game.h").write_text(
            "/* Generated by tools/core/snes/decompile_65816.py from the game's ROM: do not edit, and do not commit */\n"
            "#ifndef SNES_GAME_H\n#define SNES_GAME_H\n\n#include \"snes_runtime.h\"\n\n"
            + "\n".join(named.declarations()) + "\n\n" + "\n".join(emitter.layouts.declarations()) + "\n\n"
            + words.fields_enum(fields) + "\n".join(prototypes) + "\n\n#endif\n", encoding="ascii")

    log(f"taken costs folded into their branch's condition: {fold_taken(built.values())}")
    texts, problems, emitter = emitted()
    folded = 0
    for entry in texts:
        texts[entry], count = fold_accesses(texts[entry])
        folded += count
    log(f"timing calls written with the access they time: {folded}")
    # (the board's registers by their names, as the addresses the emitter writes say them)
    registers = {name: address for address, (name, _) in known.hardware.items()}
    joined = 0
    for entry in texts:
        texts[entry], count = words.fold_words(texts[entry], registers)
        joined += count
    log(f"bytes read or written one at a time, written as one 16- or 24-bit access: {joined}")
    fields = words.read_fields(fields_path) if fields_path else []
    if fields:
        named_fields = 0
        for entry in texts:
            texts[entry], count = words.name_fields(texts[entry], fields)
            named_fields += count
        log(f"direct page accesses written by the field they reach: {named_fields}")
        named_fields = 0
        for entry in texts:
            texts[entry], count = words.name_field_temporaries(texts[entry])
            named_fields += count
        log(f"temporaries named by the field they hold: {named_fields}")
        given = 0
        while True:
            found = words.dispatch_names(texts, emitter.names, program.cart.read8)
            if not found:
                break
            old_names = {emitter.names[entry]: name for entry, name in found.items()}
            pattern = re.compile(r"\b(" + "|".join(old_names) + r")\b")
            for entry in texts:
                texts[entry] = pattern.sub(lambda match: old_names[match.group(1)], texts[entry])
            for entry, name in found.items():
                emitter.names[entry] = name
                (built.get(entry) or refused[entry]).name = name
            given += len(found)
        log(f"functions named by the function that dispatches to them on a field: {given}")
    moved = 0
    for entry in texts:
        texts[entry], count = fold_stack_calls(texts[entry])
        moved += count
    log(f"return addresses written into the S a call passes: {moved}")
    log(f"tail calls that go round between functions, made jumps: {tail_call_cycles(texts)}")
    vectors_text = vectors_c(program.cart, built, handlers, emitter, thread_starts)
    write_tree(out_dir, texts, emitter, vectors_text)
    # (the timing out of the C one reads, into NAME.timing beside each file: the builds merge it back)
    log(f"lines of timing moved to the sidecars: {timing_sidecar.split_dir(out_dir)}")
    if test_calls:
        text, count = test_calls_c(emitter, texts, problems, tests, set(handlers), passed)
        Path(test_calls).write_text(text, encoding="ascii")
        log(f"per-function test: {count} functions in {test_calls}")
    left = sum(len(block.statements) for function in built.values() for block in function.blocks.values())
    gotos = sum(text.count("goto ") for text in texts.values())
    # (a function read with widths no call brings, misdecoded(): its calls stop the run, it is no code to write)
    stopping = {int(found, 16) for text in texts.values() for found in re.findall(r"invalid_flags\(0x([0-9A-F]{6})u\)", text)}
    misread = sum(1 for entry in refused if entry & 0xFFFFFF in stopping)
    log(f"functions:  {len(texts)} written in {out_dir}, {len(problems)} not, {len(refused) - misread} the stack pass "
        f"refuses, {misread} read with widths no call brings")
    kinds = Counter(re.sub(r"0x[0-9A-Fa-f]+|\b[0-9A-F]{6}\b|[+-]\d+", "N", problem.split(": ", 1)[-1])[:90]
                    for entry, problem in problems)
    for kind, number in kinds.most_common(30):
        example = next(names[entry] for entry, problem in problems
                       if re.sub(r"0x[0-9A-Fa-f]+|\b[0-9A-F]{6}\b|[+-]\d+", "N", problem.split(": ", 1)[-1])[:90] == kind)
        log(f"  {number:5}  {kind}   ({example})")
    log(f"statements: {left} ({before - left} dead ones removed)")
    log(f"gotos:      {gotos}")
    log(f"lines:      {sum(text.count(chr(10)) for text in texts.values())}")
    return 0


def main():
    start_heartbeat()
    parser = argparse.ArgumentParser()
    parser.add_argument("rom")
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--out")
    parser.add_argument("--cache", help="keeps the analysis in this file (a pickle) between runs")
    parser.add_argument("--names", help="names for functions: lines 'ADDRESS NAME' (see read_names)")
    parser.add_argument("--symbols", help="names for memory: symbols.txt's var lines (disassemble.load_names)")
    parser.add_argument("--fields", help="names for the fields of the record D points at in the code that takes D: "
                        "lines 'OFFSET NAME BYTES' (words.read_fields)")
    parser.add_argument("--leaders", help="where blocks start (translate_65816.py's leaders.txt): leaders.c")
    parser.add_argument("--leaders-only", action="store_true", help="only (re)write leaders.c in --out")
    parser.add_argument("--checks", action="store_true",
                        help="a switch over a table stops at an index past it (invalid_jump), where the original "
                             "would jump to what follows the table: the C the per-function test builds")
    parser.add_argument("--test-calls", help="also writes the per-function test's calls (snesref --diff) to this file")
    parser.add_argument("--ram-code", help="the code the game ran in work RAM (snesref --ram-code): what the code "
                                           "it builds there uses (w65816/function.py: ram_routine_uses)")
    arguments = parser.parse_args()
    if arguments.check:
        return check(arguments.rom)
    if arguments.out and arguments.leaders_only:
        return (Path(arguments.out) / "leaders.c").write_text(leaders_c(arguments.leaders), encoding="ascii") and 0
    if arguments.ram_code:
        functions.RAM_CODE = functions.RamCode(Path(arguments.ram_code).read_text(encoding="ascii"))
        cartridge.RAM_CODE = functions.RAM_CODE      # (that code is code like the ROM's: decompiled too)
        functions.RAM_CODE_PATH = arguments.ram_code
    from decompiler import emit as decompiler_emit
    decompiler_emit.CHECKED_JUMPS = arguments.checks
    if arguments.out:
        return write_c(arguments.rom, arguments.out, arguments.cache, arguments.names, arguments.symbols,
                       arguments.leaders, arguments.test_calls, arguments.fields)
    raise SystemExit("only --check so far")


if __name__ == "__main__":
    sys.exit(main())
