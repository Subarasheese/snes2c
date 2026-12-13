# The SNES regression tests

Each case is a small program of its own, written in 65816 assembly to reproduce a quirk a game has shown. The runner
puts it through the whole of the tools, the same way as a game, and checks the C frame by frame against the
reference:

    python3 tests/snes/run.py --keep-going      # every case
    python3 tests/snes/run.py --list            # the cases and their quirks
    python3 tests/snes/run.py NAME...           # only these

The reference has to be built first (`build/bin/snesref`, see the main README). A case takes a few seconds.
Everything goes in `build/tests/NAME`: the cartridge, the reference's files, the translated code, the C, the logs.

## The files

| File | What it is |
|---|---|
| `run.py` | the runner: assemble, run the reference, translate, decompile, match the expectations, check |
| `asm65816.py` | an assembler for the cases, built on the disassembler's opcode table, which checks everything it wrote decodes back |
| `skeleton.s` | the program around a case: reset, the frame loop, the NMI, and the routines a case provides |
| `cases/NAME.s` | the cases, named after their quirk |

## The skeleton

The skeleton sets native mode, S = $1FFF, D = 0 and DB = 0. It clears work RAM below $1F00 and calls the case's
`case_init` while the screen is blanked. It then turns on the screen, the NMI and the pad reading. Each frame:

- the main loop waits for the NMI's flag, then calls `case_frame`;
- the NMI counts frames, calls `case_nmi`, and writes `STATE` to color 0, so a wrong value shows in the picture as
  well as in RAM.

The case's routines are called with 8-bit A, 16-bit X and Y, D = 0 and DB = 0, and return with RTS.

| Name | Address | What it is |
|---|---|---|
| `FLAG` | $0000 | set by the NMI, cleared by the main loop |
| `FRAMES` | $0002 | the frame count (a word) |
| `STATE` | $0004 | the case's result (a word), shown as color 0 |
| `WORK` | $0100 | free work RAM for the case |

A case can put code and data in other banks with `org` (the cartridge is LoROM, 128 KB). It can also set
interrupt vectors with `; vector NAME = LABEL`.

## The assembler

The syntax follows the disassembler's output:

- labels, `.local` labels, `NAME equ VALUE`, `org`, `db`/`dw`/`dl`;
- `.a8 .a16 .i8 .i16` set the widths for immediates; `rep` and `sep` with a constant change them too;
- `z:`, `a:` and `f:` force direct page, absolute or long addressing; a plain number is sized by its digits, and a
  label is absolute;
- `mvn SRC,DST` in the source order, and `lo()`, `hi()` and `bank()`.

The assembler has no macros and no repeat directive.

## A case's header

The first comment lines of a case say what it checks. `run.py`'s docstring lists the directives: `quirk`,
`frames`, `input`, `checks`, `expect-log`, `forbid-log`, `expect-c`, `forbid-c`, `blank` and `vector`. A case
passes when:

- every expectation holds;
- the check of the C prints `first frame that differs: None`.

## Writing a case

- Reproduce the quirk with code of your own. Never copy a game's instructions or data, and never name a case after a
  game.
- Make the quirk change `STATE` or work RAM every frame, preferably through `FRAMES`, so wrong C shows in the
  check.
- Add an `expect-c` or `forbid-c` line for the shape the C must have when an equal check alone can't tell. For
  example, code the core runs instead of C is equal too.
- A case for a fix must fail without the fix. Check this in a scratch copy of `tools/` and `tests/`: undo the fix
  there, symlink `build/bin` into the copy, and run that copy's `run.py` on the case.
