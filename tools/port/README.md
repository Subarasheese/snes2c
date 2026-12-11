# SNES port toolkit

A game's readable C (from `tools/core/snes/decompile_65816.py`) as a native program. The game logic is the
decompiled C, compiled for the PC; the frontend uses SDL3 for the window, sound, keyboard and gamepads. SDL3's
gamepad API uses XInput for Xbox controllers on Windows.

The same frontend serves every SNES game. A game adds two small files.

## How it fits together

| Part | File | What it does |
|---|---|---|
| Game logic | the game's generated C (`build/<game>/c`) | the decompiled game, not in git |
| Board | `tools/core/snes/runtime/snes_machine.c` + LakeSnes (`tools/core/snes/reference/lakesnes`, MIT) | PPU (picture), APU (sound), DMA, timers; the runtime the C calls (`snes_runtime.h`) |
| Frontend | `tools/port/src/port_main.c`, `port_config.c` | SDL3 window, sound, input, config file, battery saves |
| Game layer | a folder with the game's `game.c` and `CMakeLists.txt` | the title, file names, and which ROM is the right one |

`snes_machine.c` is also what the reference tool (`snesref`) runs the C on. The frame-by-frame check therefore
covers the code the port ships.

The game runs on its own thread, because its reset function never returns. At the end of each frame it hands over
the picture and the sound, then waits for the main thread to let the next frame run.

## Porting a new game

1. Generate its C:
   `python3 -u tools/core/snes/decompile_65816.py ROM --out build/<game>/c --leaders build/<game>/translated/leaders.txt`.
   `leaders.c` holds where interrupts may come in code the CPU fallback still runs; without it the port drifts
   from the reference.
2. Make a folder for it, for example `ports/<game>/`, with two files. `game.c` defines the `PortGame` of
   `src/port.h`:

   ```c
   #include "port.h"

   const PortGame port_game = {
       .title = "Game Title", .short_name = "game", .rom_name = "Game (USA).sfc",
       .header_title = "GAME TITLE", .rom_size = 0x100000,
   };
   ```

   `CMakeLists.txt` hands `port.cmake` the generated C and that file:

   ```cmake
   cmake_minimum_required(VERSION 3.20)
   project(game_port C)
   get_filename_component(ROOT ${CMAKE_CURRENT_LIST_DIR}/../.. ABSOLUTE)
   include(${ROOT}/tools/port/port.cmake)
   snes_port(game C_DIR ${ROOT}/build/<game>/c GAME ${CMAKE_CURRENT_LIST_DIR}/game.c)
   ```
3. Build:
   `cmake -S ports/<game> -B build/<game>/port -G Ninja -DCMAKE_BUILD_TYPE=Release && cmake --build build/<game>/port`.
4. Check it against the reference:
   `SDL_VIDEO_DRIVER=dummy SDL_AUDIO_DRIVER=dummy build/<game>/port/<game> ROM --input INPUT --hashes out.txt --fast --frames N`.
   Then compare `out.txt` with `snesref ROM N --input INPUT --leaders ... --lazy --hashes ref.txt`. They must be
   equal.

## Running

`<game> [ROM]`. Without an argument, the ROM comes from the config file, else from the default file name next to the
program. The player supplies their own ROM; nothing copyrighted is shipped. A copier header is removed, and the
ROM's size and internal name are checked.

The first run writes `<game>.ini` next to the program, with these sections:

| Section | Settings |
|---|---|
| `[General]` | `rom` |
| `[Graphics]` | `scale`, `fullscreen`, `vsync`, `aspect` (4:3 or square), `filter` (nearest or linear) |
| `[Sound]` | `enabled`, `frequency`, `latency_frames` |
| `[Keyboard]` | one SDL key name per SNES button, plus Quit and Fullscreen |
| `[Gamepad]` | `enabled`, `layout`, `deadzone` |

The gamepad `layout` setting is either `positional`, where SNES B is the bottom face button, or `labels`. The left
stick also works as the D-pad. The cartridge's battery RAM is saved to `<game>.srm`.

Default keys:

| SNES | Key |
|---|---|
| D-pad | arrows |
| B | X |
| A | S |
| Y | Z |
| X | A |
| L | Q |
| R | W |
| Start | Enter |
| Select | Right Shift |

F11 or Alt+Enter toggles fullscreen; Esc quits.

The pace is NTSC's, 60.0988 frames a second. It follows the sound queue, or a timer when sound is off.

### Check options

| Option | What it does |
|---|---|
| `--frames N` | quit after N frames |
| `--screenshot FRAME file.bmp` | save the picture after FRAME frames |
| `--input script.txt` | replay player 1's pads (snesref's format) |
| `--record script.txt` | write player 1's pads as played, in the same format (snesref replays it) |
| `--hashes file.txt [--blank LOW HIGH]` | write snesref's per-frame hashes |
| `--fast` | no pacing, no sound |
| `--leaders file` | use this leaders file instead of `leaders.c` |

A check never loads or saves the battery file.

## Platforms

Linux for now (CMake, Ninja, SDL3 3.4). The CMake already copies `SDL3.dll` beside the program on Windows. A
Windows build (MinGW) is planned but not set up.
