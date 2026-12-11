# Third-party code

This repository is self-contained: the tools it builds on are copied in, not linked as submodules. From the
moment they were copied, they are this project's code, changed here as the project needs.

| Folder | Origin | Commit | Licence |
|---|---|---|---|
| `tools/core/` | [cheviman/arcade-decomp](https://github.com/cheviman/arcade-decomp), branch `simpsons` (the 68000's decompiler) | `3a214410495eca3d2062ce715e12be05742f812d` | BSD-3-Clause (`tools/core/LICENSE`) |

Only the parts the SNES tools use are kept: the decompiler (`decompiler/`), the driver it runs under
(`decompile.py`, `disassemble.py`, `recompile.py`, `v60/`) and the BSD-3-Clause licence; the arcade boards'
frontends and references are left out.

Inside them, each with its own LICENSE and built only into the reference tools, never into a game:

- MAME 0.289's 65C816 disassembler, `g65816ds.cpp` and `g65816ds.h` (BSD-3-Clause, Karl Stenerud), copied
  unchanged into `tools/core/snes/reference/mame/g65816/` for the oracle `oracle_g65816`;
  `tools/core/w65816/disassembler.py` is a Python port of it.
- [LakeSnes](https://github.com/elzo-d/LakeSnes) at `9db90b8` (MIT, angelo_wf and contributors): its emulator core
  (`snes/`) copied into `tools/core/snes/reference/lakesnes/` with its `LICENSE.txt`, for the reference tool
  `snesref`. Five changes, marked `SNES_TO_C`: hooks called before each instruction (`Cpu.onOpcode`, for traces),
  where the CPU samples its interrupt lines (`Cpu.onCheckInt`, for the lift's oracle), in place of the core's
  next instruction (`Cpu.runTranslated`, to run a game's translated C), and before an interrupt is taken
  (`Cpu.mayInterrupt`, to take interrupts only where a block of the C starts); and `snes_catchupApu` exported,
  for frames that end where the readable C catches the board up. A sixth, also marked `SNES_TO_C`: the Cx4
  co-processor of Mega Man X2 and X3 (`cx4.c`, from ares, below), found from the header and wired into the
  cartridge (`cart.c`, `snes_other.c`) and the bus (`snes.c`: caught up in `snes_runCycles`, its IRQ line kept
  when the PPU's is cleared).
  The same copy is linked into the native ports (`tools/port/`) as their PPU, APU and board; a port's
  distribution carries its `LICENSE.txt`.
- [ares](https://github.com/ares-emulator/ares) at `99a40a4` (ISC licence, ares team, Near et al): its Hitachi
  HG51B169 core (`ares/component/processor/hg51b/`) and the Cx4's cartridge side
  (`ares/sfc/coprocessor/hitachidsp/`), ported to C in `tools/core/snes/reference/lakesnes/cx4.c`, which keeps
  ares's copyright and permission notice. ares's dumped data ROM is not used: `cx4.c` computes its tables
  (or reads a dump given in `SNES_CX4_DATA_ROM`).
- [SDL3](https://github.com/libsdl-org/SDL) (zlib licence): the ports' window, sound and input, linked from the
  system's installation (not copied).

Not in this repository: ROMs, community disassemblies and reimplementations (they hold game data, and their
licences may forbid commercial use), and anything made from them, such as names files for
`decompile_65816.py --names` and `--symbols`.
