# SNES tools

The tools that decompile a SNES game into readable C that does exactly what the original does, checked frame
by frame against LakeSnes: the 65C816's frontend, the decompiler, the reference and the checks. They began
as [cheviman/arcade-decomp](https://github.com/cheviman/arcade-decomp) (see `THIRD_PARTY.md`); only what
the SNES tools use is kept here. Nothing here is a game's: no ROM, no names, no data.

## What is here

- `w65816/`: the WDC 65C816's (the SNES's CPU) decoder and disassembler, ported from MAME's (`g65816ds.cpp`)
  and checked against it at every offset of a ROM as the CPU maps it and of an image of every opcode, under all
  four settings of the M and X flags (`snes/reference/compare_65816_with_mame.py`, with `oracle_g65816` from
  `snes/reference/reference.cmake`), with each instruction's operand and control flow.
  `w65816/analysis.py` finds the code from the vectors with the M and X flags at every instruction (table calls
  such as Super Mario World's ExecutePtr included); `w65816/lift.py` lifts every opcode into the IR as LakeSnes's
  core runs it, and `w65816/interpreter.py` runs that IR: `snes/reference/compare_65816_lift.py` checks both
  against the core (`oracle_65816_step`) access by access. `snes/reference/snesref.c` runs a game on LakeSnes for
  per-frame hashes and traces, which `snes/compare_trace_65816.py` checks the analysis against.
  It can also dump what a game shows, for studying it: `--video-at FRAMES PREFIX` writes VRAM, CGRAM, OAM, the
  sprite settings and work RAM after the listed frames, and `--d-trace D FILE` lists the instructions run while
  D holds a value (the code of one object, in games that point D at it).
  `w65816/cartridge.py` maps any ROM as LakeSnes does (LoROM, HiROM, ExHiROM); `w65816/discover.py` finds a
  game's code from the ROM alone, resolving jumps through memory by running the code before them symbolically
  (`w65816/values.py`: jump tables, table calls, pointers the game writes in RAM, computed jumps);
  `snes/survey_65816.py` scores it on every game against its reference trace.
  `snes/translate_65816.py` writes a game's code as C, one function per instruction and flag setting, on the
  runtime `snes/runtime/rt65816.h`; snesref built with it (`SNES_TRANSLATED`) runs that C in place of the core.
  The readable C goes through the decompiler: `w65816/function.py` splits the discovered code into functions (one
  per flag setting it is entered with; where functions meet, a function of its own unless the stack pass refuses
  that code alone) and lifts them for it (calls push nothing, M, X, E and PB constants, the timing model's effects);
  `w65816/banks.py` works out the data bank and direct page across the whole program (summaries of what each
  function leaves them as, what each is entered with, a register every write sets to its reset value constant
  everywhere, mirrors of one place: an indexed access, where every value DB may have takes the index's whole range
  to the same places in the same order); `snes/decompile_65816.py ROM --check` runs it all as far as the
  signatures.
  `w65816/timing.py` adds the time of the accesses the C makes as plain variables to the block's cycles (each
  address followed as a range: work RAM and slow ROM 8, the fast banks by `$420D`, the registers the bus's, the
  rest at run time); `w65816/emit.py` gives the decompiler's writer the SNES's memory (the ROM's areas, each bank's
  half of it for a LoROM game: its tables read by name, `rom_03B2A7[y]`), the console's registers by the names its
  documentation gives them (`VMDATAL`, `MDMAEN`, `DASL7`, where the symbols name none) and the runtime's effects;
  `decompile_65816.py ROM --out DIR [--cache FILE] [--ram-code FILE]` writes the C (`game.h`, `vectors.c`, and
  `DOMAIN/bank_XX.c` for each part of the game: `snes/domains.py` files each function under graphics, audio,
  input, system or game by the hardware it touches, the same for any game), which
  snesref built with `SNES_READABLE` runs on `snes/runtime/snes_runtime.h`: the lazy reference's timing, call for
  call (`snesref --blocks FILE FROM TO` writes each block start with the CPU's time, for both, to find where they
  part). Code the game runs in work RAM runs on the core; with `--ram-code` (`snesref --ram-code`: each
  instruction that ran there, with the bytes the CPU found), a call of it hands over and takes back only the
  registers and flags that code uses, every way through it read from what ran (`function.ram_routine_uses`;
  anything else, or bytes the game wrote again, and the call takes them all). A function that pulls its own return address and returns (PLA PLA RTS) returns past its caller
  (`stack.link_caller_exits`, the 65816's way); a table call (ExecutePtr) is a switch on the entry number the
  routine works out, the routine itself run on the core.
  The frame check only covers the code the recorded input reaches. `snes/diff_functions.py` tests every function
  on its own: `decompile_65816.py --test-calls FILE` writes a dispatcher that calls each function with registers
  set from an array, together with the widths, DB and D the banks pass gives it. With `--checks` the C stops
  (`invalid_jump`) at an index past a jump table, where the original would run on into whatever follows. snesref
  built with `SNES_DIFF` (`--diff FRAME FILE TRIALS`) saves the state at a frame. For each function and trial
  (zeros first, then random A, X, Y and flags) it runs the function on the core and then as C from that state, and
  compares work RAM (without the stack page), VRAM, CGRAM, OAM and the registers the C hands back, each at the
  width its callers read. Interrupt handlers are left out, since they return by RTI. A differing trial that read
  the open bus is counted apart, since the core's open bus holds instruction bytes the C never fetches; LakeSnes
  counts those reads (`OPEN_BUS`, `openBusReads`). `SNES_DIFF_ONLY=ADDRESS` tests a single function and lists every
  byte that differs.
  What one reads and what is built are the same C, kept in two parts: `snes/timing_sidecar.py` takes the time
  (`snes_block`, `cycles`, `taken`, which accesses pay the direct page's cost) out of each `NAME.c` into
  `NAME.timing` beside it, and merges the two back for `check_c.py`, `diff_functions.py` and the ports
  (`tools/port/port.cmake`); the writer checks that merging gives back the C it wrote, byte for byte. A branch
  whose condition pays its taken cost reads as the condition alone, and its opposite as the comparison the other
  way round. `w65816/words.py` writes a value the CPU reads or writes a byte at a time outside work RAM as one
  access (`direct_read16(dp, 0xB)`, the runtime making the same accesses in the same order) and a 16-bit register
  pushed and pulled as one variable; `w65816/ramwords.py` makes work RAM's 16-bit values 16-bit loads and stores
  before the variables are named, so they have the widths the code gives them. The decompiler's switches for the
  65816 make it read more as written: a temporary goes into its use again after A's bytes and work RAM's words
  meet, and a read of work RAM moves past what only counts time (`expressions.TIME_EFFECTS`; a read through a
  pointer stays, as it may reach the board's registers); `(x >> 1) >> 1` is `x >> 2` (`MERGED_SHIFTS`); SBC's
  `A + (B ^ 0xFFFF) + 1` is `A - B` and its carry `B <= A` (`SUBTRACTIONS`); a byte shifted by a few is no
  `(uint32_t)` (`cprint.NARROW_SHIFTS`: it cannot overflow an int). What cannot change and stay exact: the direct
  page's slots stay accesses (each pays the page's cost, D may point anywhere, and the check compares all of
  work RAM every frame), and a flag a function hands back unchanged (PHP ... PLP) stays its callers' parameter.
  `snes/reference/compare_65816_tests.py` checks the lift against the SingleStepTests 65816 cases. A test ROM
  goes through the same steps as a game: PeterLemon's `CPUADC.sfc` (SNES/CPUTest/CPU/ADC in his SNES
  repository: ADC in binary and decimal, 8 and 16 bits) shows its eight PASS rows on the reference, and its C
  (121 functions) equals the reference for 600 frames with no buttons, its stack page ($1F00-$1FFF, S starts
  at $1FFF) blanked as the games' are:

      build/bin/snesref CPUADC.sfc 600 --trace build/cpuadc/ref/trace.txt --picture 599 build/cpuadc/ref/pic
      python3 tools/core/snes/translate_65816.py CPUADC.sfc build/cpuadc/translated --trace build/cpuadc/ref/trace.txt
      python3 -u tools/core/snes/decompile_65816.py CPUADC.sfc --out build/cpuadc/c --leaders \
          build/cpuadc/translated/leaders.txt
      python3 -u tools/core/snes/check_c.py CPUADC.sfc --c build/cpuadc/c --input NO_BUTTONS --leaders \
          build/cpuadc/translated/leaders.txt --out build/cpuadc/check --frames 600 --blank 1F00 1FFF
- `v60/`: the NEC V60 and V70's decoder, disassembler and lift into the decompiler's IR (the V70's extra
  instructions too); `v60/ir.py` is the IR every CPU's lift writes, the 65C816's included.
- `decompiler/`: the decompiler, from the IR to C with no CPU left in it: data flow, signatures, the
  structuring of loops and branches (no goto), variables, the types of pointers (structures, families of
  objects, records of the program ROM, fixed instances), the program's memory by name, and the C writer.
- `decompile.py`: the decompiler's driver, whose passes and writer `snes/decompile_65816.py` runs.
- `disassemble.py`: the static analysis of the main program from `symbols.txt` (no traces), and its listing.
- `recompile.py`: the translation scaffold the decompiler grew from (the program an instruction at a time):
  the V60's and V70's, or the one the profile's `TRANSLATOR` names.

## Legal

BSD 3-Clause License (see `LICENSE`). `snes/reference/mame/` is MAME's code (BSD 3-Clause, `mame/LICENSE`) and
`snes/reference/lakesnes/` LakeSnes's (MIT, `lakesnes/LICENSE.txt`; `cx4.c` ported from ares, ISC, its notice
kept in the file): they go into the reference tools and the ports' board, never into a game's C.
