# snes2c

Decompiles SNES games into readable C that runs exactly as the original does. The C is checked frame by frame
against an emulator: work RAM, VRAM, CGRAM, OAM, the picture and the sound must all be equal on every frame of a
recorded play. The same C, compiled for the PC with SDL3, runs as a native port.

Every step works from the ROM alone, for any SNES game: the analysis finds the code from the vectors. Names for
functions and variables are optional (`--names`, `--symbols`). Without them, a function is `sub_ADDRESS`.

It has been checked on Super Mario World, Mega Man X, X2 and X3 (with the Cx4 co-processor), Rock N' Roll Racing
and International Superstar Soccer Deluxe: in each, the C equals the reference on all 18,000 frames of a recorded
play. On Teenage Mutant Ninja Turtles IV: Turtles in Time it does on all 9,000 frames of one.

No ROM, no generated C and no game data are in this repository. You need your own dump of each game.

## Requirements

- Python 3 (standard library only), or PyPy 3.12 or later, which is faster (see [Speed](#speed))
- a C compiler (`cc`)
- for the ports: CMake, Ninja and SDL3

## Use

The ROM goes in `rom/`, and everything is written to `build/`. Both folders are ignored by git. Run the commands
below from the repository's root, with `GAME` standing for the game's file name.

A recorded play is a text file of lines `FRAME BUTTONS`: from that frame on, player 1 holds the buttons, letters
among `B Y s S U D L R A X l r` (s is Select, S is Start), or `-` for none. `#` starts a comment.

    # press Start at frame 300, then hold right and B
    300 S
    310 -
    400 RB

Build the reference, LakeSnes with per-frame hashes and traces:

    mkdir -p build/bin
    R=tools/core/snes/reference
    cc -O2 -std=gnu11 -w -DSNES_BOARD_ONLY -I$R/../runtime -I$R/lakesnes $R/snesref.c \
        $R/../runtime/snes_machine.c $R/lakesnes/*.c -lm -o build/bin/snesref

Run the original game on the recorded play:

    build/bin/snesref rom/GAME.sfc 18000 --input play.txt --hashes build/GAME/ref/hashes.txt \
        --trace build/GAME/ref/trace.txt

Translate the code an instruction at a time. This finds where interrupts may come (`leaders.txt`):

    python3 tools/core/snes/translate_65816.py rom/GAME.sfc build/GAME/translated --trace build/GAME/ref/trace.txt

Write the readable C:

    python3 -u tools/core/snes/decompile_65816.py rom/GAME.sfc --out build/GAME/c \
        --leaders build/GAME/translated/leaders.txt

Check it against the reference on every frame:

    python3 -u tools/core/snes/check_c.py rom/GAME.sfc --c build/GAME/c --input play.txt \
        --leaders build/GAME/translated/leaders.txt --out build/GAME/check --blank 100 1FF

`--blank FROM TO` leaves a range of work RAM out of the comparison. Leave out the stack page, and anything else the
game's interrupts save of the code they interrupt: in the C an interrupt comes only where a block starts.

To make a native port of the C, see [tools/port/README.md](tools/port/README.md).

### Speed

A large game's decompile takes some minutes. Two things shorten it:

- **PyPy.** The tools use only the standard library, so they run under [PyPy](https://pypy.org) 3.12 or later as
  they are: put `pypy3` where the commands above say `python3`. It writes the same C about twice as fast.
  `pypy3 tests/snes/run.py` runs the tests under PyPy too.
- **Worker processes.** The data flow and the banks pass solve their functions in processes forked from the
  decompiler, one per core less one, as many as the free memory holds copies of the decompiler. `SNES2C_WORKERS=N`
  sets the number (`1` for none); `SNES2C_PARALLEL_LOG=1` logs each batch they run. The C is the same either way.

## Tests

`python3 tests/snes/run.py --keep-going` runs the regression tests. They are small programs of their own, one for
each quirk a game has shown, each put through the whole of the tools and checked against the reference. See
[tests/snes/README.md](tests/snes/README.md).

## Layout

| Folder | What it holds |
|---|---|
| `tools/core/w65816/` | the 65C816: decoder, code discovery, banks, timing, lift into the decompiler's IR |
| `tools/core/snes/` | the SNES drivers: `decompile_65816.py`, `check_c.py`, `diff_functions.py`, the translator |
| `tools/core/snes/reference/` | `snesref` (LakeSnes, with the Cx4 ported from ares) and the oracles the lift is checked against |
| `tools/core/snes/runtime/` | the board the C runs on, shared by the check and the ports |
| `tools/core/decompiler/` | the decompiler: data flow, signatures, structuring (no goto), variables, the C writer |
| `tools/port/` | the ports' frontend: SDL3 window, sound, keyboard and gamepads, config, battery saves |
| `tests/snes/` | the regression tests: their cases, the skeleton they run in, the assembler and the runner |

[tools/core/README.md](tools/core/README.md) describes the tools in detail.

## Licence

The tools began as [cheviman/arcade-decomp](https://github.com/cheviman/arcade-decomp) and keep its BSD 3-Clause
licence (`tools/core/LICENSE`). LakeSnes (MIT), ares's Cx4 (ISC) and MAME's 65C816 disassembler (BSD 3-Clause)
keep their own licences. The details are in [THIRD_PARTY.md](THIRD_PARTY.md).
