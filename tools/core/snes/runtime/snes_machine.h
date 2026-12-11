/**
 *    Name:        snes_machine.h
 *    Description: the SNES board (LakeSnes's PPU, APU, DMA and timers, lakesnes/, MIT) and the runtime a game's
 *                 readable C runs on (snes_runtime.h), as one library: what the reference tool checks (snesref,
 *                 SNES_READABLE) is what a port runs (tools/port/)
 *
 *    The timing model is snesref's lazy mode (see snesref.c): the board catches up where a block of the C starts
 *    and before an access to its registers, and a frame ends where the board, catching up, enters the vertical
 *    blank. The game's C never returns (its reset function is its main loop): the host learns of each frame from
 *    MachineHost.frame_done, which runs on the game's own stack, deep inside the C. A host that has to get its
 *    thread back (a port's window and sound) runs the game on a thread of its own and waits there.
 *
 *    Code the C does not hold (code the game writes to RAM, functions the decompiler refused) runs on LakeSnes's
 *    65816 core from core_call: the same core the reference runs, from the same state.
 */
#ifndef SNES_MACHINE_H
#define SNES_MACHINE_H

#include <stdbool.h>
#include <stddef.h>
#include <stdio.h>
#include <stdint.h>

#define MACHINE_WIDTH 512           /* the picture as LakeSnes draws it: 512x480, bytes X B G R a pixel (SDL: RGBX8888) */
#define MACHINE_HEIGHT 480

/* the pads' buttons, bit by bit (snesref's input scripts use the same order: B Y s S U D L R A X l r) */
enum
{
	MACHINE_B, MACHINE_Y, MACHINE_SELECT, MACHINE_START, MACHINE_UP, MACHINE_DOWN, MACHINE_LEFT, MACHINE_RIGHT,
	MACHINE_A, MACHINE_X, MACHINE_L, MACHINE_R, MACHINE_BUTTONS
};

typedef struct MachineHost
{
	void (*frame_done)(void *user);                    /* a frame ended: picture and sound are ready */
	void (*block)(void *user, uint32_t address);       /* a block of the C starts (may be NULL: traces only) */
	void (*stopped)(void *user, const char *why, uint32_t address);   /* the run cannot go on: must not return */
	void *user;
} MachineHost;

bool machine_load(const uint8_t *rom, size_t size);    /* a copy of the ROM is kept */
void machine_set_host(const MachineHost *host);
void machine_run_readable(void);                       /* the game's C from its reset: never returns */
void machine_set_buttons(int pad, uint16_t buttons);   /* pad 1 or 2, bits as above */
void machine_picture(uint8_t *pixels);                 /* MACHINE_WIDTH x MACHINE_HEIGHT x 4 bytes */
void machine_sound(int16_t *stereo, int samples);      /* the frame's sound, resampled to 'samples' pairs */
size_t machine_battery(uint8_t *data);                 /* the cartridge's battery RAM (NULL: its size only) */
bool machine_load_battery(const uint8_t *data, size_t size);
void machine_counts(uint64_t *c_blocks, uint64_t *core_instructions, uint64_t *table_instructions);
void machine_core_report(FILE *out);   /* with SNES_CORE_REPORT set: the routines the core ran most */
/* the reference's checks of a frame (snesref --hashes): 64-bit FNV-1a of work RAM (its bytes blank_low to blank_high
   as zeros, none if blank_low < 0), VRAM, CGRAM, OAM, the picture and the frame's sound (534 stereo samples) */
void machine_hashes(uint64_t hashes[6], long blank_low, long blank_high);

/* ---- for the reference tool (snesref.c): the board's insides and the core in the lazy model ---- */
struct Snes;
struct Snes *machine_snes(void);
bool machine_load_leaders(const char *path);           /* where blocks of the C start (--leaders): interrupts
                                                          only there (after machine_load) */
void machine_lazy_core(void);                          /* the core's accesses in the lazy model (--lazy) */
void machine_run_core(void);                           /* the original game on the core, lazily: never returns */
uint64_t machine_cycles(void);                         /* master cycles, the ones the board owes included */
void machine_stack_range(unsigned *low, unsigned *high);   /* S at the core's instructions, lowest and highest */
/* the per-function test (snesref --diff): a run that stops, or that runs past 'budget' blocks and instructions,
   longjmps to 'escape' (a jmp_buf: 2 past its budget, 3 stopped); the runtime's own state, saved and put back; a
   function on the core from the CPU as it is, until it returns */
void machine_test_begin(void *escape, uint64_t budget);
void machine_test_end(void);
void machine_test_runtime(uint32_t saved[2], bool save);
void machine_test_core(uint32_t address);

#endif
