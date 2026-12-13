# AGENTS.md

Notes for coding agents working on snes2c. Read `README.md` first: it says what the tools give, how to run them and
where the C goes. `tests/snes/README.md` covers the regression tests, and `tools/core/README.md` the tools in detail.

## Rules

- **No game code or data in the repository.** ROMs go in `rom/` and everything the tools write goes in `build/`;
  both are ignored by git. Never commit a ROM, an archive of one, a recorded play, or C, assembly or tables the
  tools wrote from a game.
- **Regression tests are original programs.** A case in `tests/snes/cases/` reproduces a quirk with code of its own.
  It is named after the quirk, never after the game, and copies no game's instructions or data.
- **Commit only when asked.** Commit on a branch unless told to commit on `main`.

## Checking a change

A change to the tools is done when:

1. `python3 tests/snes/run.py --keep-going` passes (37 cases, a few seconds each). `--list` lists the cases; give
   names to run only some. The reference, `build/bin/snesref`, has to be built first (README "Use").
2. Any game the change could affect still matches the reference: the whole pipeline (below), then `check_c.py` must
   print `frames that differ: ram 0, vram 0, ...` and `first frame that differs: None` on the whole recorded play.
   The decompile log should say `gotos: 0`.
3. A fix for a game's problem comes with a case that **fails without the fix**. Check that directly: copy `tools/`
   and `tests/` to a scratch folder, symlink `build/bin` into it, undo the fix there, and run
   `python3 SCRATCH/tests/snes/run.py CASE`. It must fail there and pass in the repo. A case that fails only on its
   own `expect-c` line proves little: remove that line in the scratch copy and check the C itself goes wrong.

A case is a `.s` file assembled over `tests/snes/skeleton.s` by `tests/snes/asm65816.py`. Its header directives
(`; quirk:`, `; frames:`, `; input:`, `; checks:`, `; expect-log:`, `; forbid-log:`, `; expect-c:`, `; forbid-c:`,
`; blank:`, `; emulation:`, `; vector NAME = LABEL`) are documented in `run.py`'s docstring. The assembler has no
macros and no repeat directive; write repeated code and data out, or generate the case with a short script and
commit the `.s`.

## Running a game

The full pipeline, with `G` the game's folder in `build/`:

    build/bin/snesref rom/GAME.sfc FRAMES --input build/G/input.txt --hashes build/G/ref/play_hashes.txt \
        --trace build/G/ref/play_trace.txt --jumps build/G/ref/play_jumps.txt --ram-code build/G/ref/play_ram_code.txt
    python3 tools/core/snes/translate_65816.py rom/GAME.sfc build/G/translated --trace build/G/ref/play_trace.txt \
        --ram-code build/G/ref/play_ram_code.txt
    python3 -u tools/core/snes/decompile_65816.py rom/GAME.sfc --out build/G/c \
        --leaders build/G/translated/leaders.txt --ram-code build/G/ref/play_ram_code.txt --checks
    python3 -u tools/core/snes/check_c.py rom/GAME.sfc --c build/G/c --input build/G/input.txt \
        --leaders build/G/translated/leaders.txt --out build/G/check --frames FRAMES --blank 100 1FF

- `--ram-code` hands over the code the game ran from work RAM, as the reference saw it. Leave it out where the
  reference wrote an empty file.
- `--checks` makes a switch over a table stop the run at an index past the table (`an index past a table at X`),
  where the C would otherwise go on silently.
- **Rerun translate after a change to discovery.** Translate runs discovery and writes `leaders.txt`; a decompile on
  old leaders gives block traces that differ where nothing is wrong.
- When the check stops early, run `build/G/check/snesref_readable` (the reference built with the C) on the same
  arguments for its message, e.g. `code the core ran changed D or DB at X` or `an index past a table at X`. With
  `SNES_CORE_REPORT=1` in the environment it also lists the instructions the core ran for each routine.

Game runs are slow: a large game's decompile takes from several minutes to over half an hour. Run them in the
background, and several at once if the machine allows. Each step imports the tools when it starts, so don't edit
`tools/` while a pipeline is running, and don't expect a running job to see a change.

## Things that have bitten before

- **Data taken for code.** A jump target is taken only if it runs as code (`discover.runs_as_code`: straight on to
  its first jump or return, without a trap, an invalid opcode or the bank's end). Inline tables after a call
  (Super Mario World's table-call routine) decode as long runs of instructions: an indirect jump is taken to return
  only for `JMP (a)` and `JMP (a,X)`, never `JML` through memory.
- **Tables read through DB.** Discovery doesn't know DB; the decompiler's banks pass does. A table read through the
  DB the callers set is found on a second discovery with each function's DB at its entry (`entry_banks`, the log
  line `tables read through the data bank callers give`). Such a table ends where the next table the same code
  reads starts.
- **Filters meant for one source of targets.** Targets a RAM pointer's writers give may land inside a table or an
  instruction; that filter must not apply to a table's own entries, whose last table may run on into code another
  table calls (Mega Man X2). Narrow such a rule to where its problem came from.
- **The stack as a pointer.** A routine that saves S (`TSC; STA dp`), moves it to fill a buffer with pushes and puts
  it back is not a jump through a RAM pointer, and the saved word is not a thread's stack slot. Such a routine runs
  on the core in the C.
- **A small change can have side effects far away.** A rule for one game has broken another more than once. After a
  change to discovery, the lifter or a dataflow pass, rerun the suite and every game you have, not only the one the
  change was for.
- **Results that change between runs.** Reproduce with a fixed `PYTHONHASHSEED`; try a few seeds. If even a fixed
  seed doesn't repeat it, look for something keyed by object identity.
- **Debugging a game.** Add prints in a scratch copy of the tools, never in the repo, and run that copy on the game.
  To see what discovery resolved for a jump, call `discover.discover(cart, ...)` and read `.dispatch`, `.kinds` and
  `.unresolved`.

## Layout

- `tools/core/snes/`: the SNES pipeline: `reference/` (LakeSnes with hashes and traces), `translate_65816.py`,
  `decompile_65816.py`, `check_c.py`, and `runtime/` (the board the C runs on, shared by the check and the ports).
- `tools/core/w65816/`: the 65816 disassembler, analysis, discovery, lifter, banks pass, function builder and C
  writer.
- `tools/core/decompiler/`: the shared passes: stack, dataflow, typing, signatures, structuring, C writer.
- `tools/port/`: native SDL3 ports built from the C.
- `tests/snes/`: the regression tests and their runner.

## Style

Comments in the tools are full sentences about what the code handles, and often end with a parenthetical naming the
game and address that called for it, for example `(Turtles in Time's 038187)`. Keep that style when adding a rule.
A case's `; quirk:` lines describe the 65816 pattern, not the game.
