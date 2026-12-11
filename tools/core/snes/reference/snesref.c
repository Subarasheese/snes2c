/**
 *    Name:        snesref.c
 *    Description: the SNES reference: runs the original game on LakeSnes (lakesnes/, MIT) for a number of frames
 *                 and writes what the decompiled game is checked against
 *
 *    Usage: snesref <rom.sfc> <frames> [--input script.txt] [--hashes hashes.txt] [--trace trace.txt] [--leaders FILE]
 *                   [--jumps jumps.txt] [--ram-at FRAME ram.bin] [--ram-code code.txt]
 *
 *    --input    the pads: lines "FRAME BUTTONS" ('#' starts a comment); from that frame on, player 1 holds BUTTONS,
 *               letters among B Y s(elect) S(tart) U D L R A X l r, or '-' for none
 *    --hashes   one line per frame, after the frame ran: the frame number, then 64-bit FNV-1a hashes of work RAM
 *               (128 KB), VRAM, CGRAM, OAM, the picture (512x480 RGBX as LakeSnes draws it) and the frame's sound
 *               (534 stereo samples)
 *    --d-trace  D FILE: as --trace, the instructions the CPU executed while D was D (hex): the code of the record
 *               D points at (an object's)
 *    --trace    every instruction address the CPU executed, with the flags it ran under:
 *               "BBAAAA m x e FIRST_FRAME COUNT", sorted by address
 *    --ram-code the code the CPU ran in work RAM, as it found it there: "BBAAAA m x e BYTES FIRST_FRAME COUNT",
 *               BYTES the 4 bytes at the address (hexadecimal) when it ran them, one line for each that ran there
 *               (code the game writes again runs as other bytes at the same place), sorted by address
 *    --jumps    where the jumps and calls through memory went (JMP (abs), JMP (abs,x), JML [abs], JSR (abs,x)):
 *               "FROM TO COUNT"
 *    --ram-at   writes work RAM after the given frame
 *    --video-at FRAMES PREFIX: the PPU's memories after each frame of the list, PREFIX_FRAME.video: VRAM (64 KB),
 *               CGRAM (512 bytes), OAM (512 + 32 bytes), then the sprites' settings, objSize and the two tile
 *               bases as 16-bit word addresses (5 bytes), then work RAM (128 KB): what a tool needs to draw the
 *               frame's sprites, and to find where the game keeps what they show
 *    --picture  FRAMES PREFIX: the picture after each frame of the list (FRAMES: "100,200,300"), PREFIX_FRAME.ppm,
 *               256x240 (every other pixel of LakeSnes's 512x480): to see where a recorded input has the game
 *    --leaders  interrupts only where a block of the translated C starts: the file's lines "BBAAAA L" (a block
 *               starts there) or "BBAAAA -" (an instruction inside a block), canonical addresses (banks $80-$FD as
 *               $00-$7D); an interrupt that comes inside a block waits for the next instruction that is not
 *               inside one (Cpu.mayInterrupt): the reference the C with blocks is compared with
 *    --lazy     with --leaders: the board advances only where a block starts and before an access to the
 *               board's registers (banks $00-$3F and $80-$BF, $2000-$5FFF), all the cycles since at once; the
 *               accesses to work RAM, ROM and cartridge RAM in between only count theirs; an interrupt is wanted
 *               at a block start when the board has one (NMI, or IRQ and the I flag clear). Waiting (WAI) and
 *               stopped, the board runs as the CPU idles. The board catches up in steps of 2 master cycles,
 *               each with the DMA and HDMA a CPU access would have started; a write that starts a DMA ($420B)
 *               runs it at once (a DMA halts the CPU). Inside a block the CPU does not sample its interrupt
 *               lines (Cpu.onCheckInt): an implied instruction's second cycle is always an idle one. A frame ends
 *               where the board enters the vertical blank as it catches up (the readable C cannot stop inside a
 *               block, but catches up at the same places). The timing the readable C keeps (cycles per block)
 *    --blank    LOW HIGH: the hashes of work RAM take its bytes LOW to HIGH (offsets, hexadecimal) as zeros: the
 *               stack, which the readable C keeps in its variables (given again, for more ranges: a game's
 *               threads' stacks, and where each thread's saved S is kept, which the C keeps as a token)
 *    --stack-range  says on stderr the lowest and highest S the CPU had at an instruction (with --leaders)
 *
 *    Built with SNES_READABLE and a game's readable C (tools/core/snes/decompile_65816.py), the C runs instead of
 *    the core: main calls its reset function (game_reset), which never returns; the runtime below (snes_block,
 *    cycles, snes_read8...) is the lazy mode's, and the frames end in it.
 *
 *    Built with SNES_TRANSLATED and the C translate_65816.py writes, it runs that C instead of the core wherever
 *    the C holds the instruction (Cpu.runTranslated), and says on stderr how many instructions the core still ran:
 *    its hashes must equal the reference's.
 *
 *    Built with SNES_DIFF too, and the test's calls the decompiler writes (decompile_65816.py --test-calls),
 *    --diff FRAME FILE [TRIALS] tests each function on its own once FRAME has ended: from that frame's state, with
 *    registers each trial sets, the function runs on the core and then, from the same state again, as C; work RAM
 *    (but for the stack page, which the C keeps in its variables), VRAM, CGRAM, OAM and the registers and flags
 *    the C hands back must be the same. FILE gets a line per function and trial: its address, the trial, and
 *    "same", what differs, or why it could not be compared.
 *
 *    LakeSnes's changes for this project are hooks, marked SNES_TO_C (cpu.h, cpu.c).
 */
#include <setjmp.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "dma.h"
#include "snes.h"
#include "snes_machine.h"

#define SAMPLES_PER_FRAME 534

static uint64_t fnv(const void *data, size_t size)
{
	const uint8_t *bytes = data;
	uint64_t hash = 0xcbf29ce484222325ull;
	for (size_t i = 0; i < size; i++)
	{
		hash ^= bytes[i];
		hash *= 0x100000001b3ull;
	}
	return hash;
}

// An open-addressing table of 64-bit keys with a first frame and a count
typedef struct
{
	uint64_t key;
	uint32_t first;
	uint64_t count;
} Entry;

typedef struct
{
	Entry *entries;
	size_t capacity;
	size_t used;
} Table;

static void table_add(Table *table, uint64_t key, uint32_t frame);

static void table_grow(Table *table)
{
	Table bigger = { calloc(table->capacity * 2, sizeof(Entry)), table->capacity * 2, 0 };
	for (size_t i = 0; i < table->capacity; i++)
	{
		Entry *entry = &table->entries[i];
		if (entry->count)
		{
			size_t slot = (entry->key * 0x9e3779b97f4a7c15ull) & (bigger.capacity - 1);
			while (bigger.entries[slot].count)
				slot = (slot + 1) & (bigger.capacity - 1);
			bigger.entries[slot] = *entry;
			bigger.used++;
		}
	}
	free(table->entries);
	*table = bigger;
}

static void table_add(Table *table, uint64_t key, uint32_t frame)
{
	if ((table->used + 1) * 2 > table->capacity)
		table_grow(table);
	size_t slot = (key * 0x9e3779b97f4a7c15ull) & (table->capacity - 1);
	while (table->entries[slot].count && table->entries[slot].key != key)
		slot = (slot + 1) & (table->capacity - 1);
	Entry *entry = &table->entries[slot];
	if (!entry->count)
	{
		entry->key = key;
		entry->first = frame;
		table->used++;
	}
	entry->count++;
}

static int compare_entries(const void *a, const void *b)
{
	const Entry *x = a, *y = b;
	return x->key < y->key ? -1 : x->key > y->key;
}

static Entry *table_sorted(Table *table)
{
	Entry *list = malloc((table->used + 1) * sizeof(Entry));
	size_t n = 0;
	for (size_t i = 0; i < table->capacity; i++)
		if (table->entries[i].count)
			list[n++] = table->entries[i];
	qsort(list, n, sizeof(Entry), compare_entries);
	return list;
}

static Table executed = { NULL, 0, 0 };
static Table jumps = { NULL, 0, 0 };
static Table ram_code = { NULL, 0, 0 };
static Table d_executed = { NULL, 0, 0 };      // --d-trace: the instructions run while D is d_value
static long d_value = -1;
static const char *d_trace_path;
static const char *ram_code_path;     // --ram-code
static uint32_t current_frame;
static uint32_t pending_jump;       // the address of the last instruction if it jumped through memory, plus 1
static Snes *snes;
// --blocks: each block start of frames FROM to TO, "FRAME ADDRESS CPU_TIME" (the board's cycles plus the CPU's
// it has not run yet): where the C and the reference part
static FILE *blocks_file;
static long blocks_from = -1, blocks_to = -1;
static bool blocks_stack;           // --blocks-stack: the CPU's S too (the reference's only: the C keeps none)
static void log_block(uint32_t address)
{
	if (blocks_file && (long)current_frame >= blocks_from && (long)current_frame <= blocks_to)
		fprintf(blocks_file, "%u %06X %llu%s%04X\n", current_frame, (unsigned)address,
			(unsigned long long)machine_cycles(), blocks_stack ? " S=" : "",
			blocks_stack ? snes->cpu->sp : 0);
}

static void on_opcode(void *mem, Cpu *cpu)
{
	(void)mem;
	const uint32_t address = ((uint32_t)cpu->k << 16) | cpu->pc;
	if (pending_jump)
	{
		table_add(&jumps, ((uint64_t)(pending_jump - 1) << 24) | address, current_frame);
		pending_jump = 0;
	}
	table_add(&executed, ((uint64_t)address << 3) | (cpu->mf << 2) | (cpu->xf << 1) | cpu->e, current_frame);
	if (d_trace_path && cpu->dp == d_value)
		table_add(&d_executed, ((uint64_t)address << 3) | (cpu->mf << 2) | (cpu->xf << 1) | cpu->e, current_frame);
	const uint8_t opcode = snes_read(snes, address);
	const uint8_t bank = address >> 16;
	if (ram_code_path && (bank == 0x7e || bank == 0x7f || ((bank & 0x7f) < 0x40 && cpu->pc < 0x2000)))
	{
		uint32_t bytes = 0;
		for (int i = 0; i < 4; i++)
			bytes = bytes << 8 | snes_read(snes, (address & 0xff0000) | ((address + i) & 0xffff));
		table_add(&ram_code, ((uint64_t)address << 35) | ((uint64_t)bytes << 3) | (cpu->mf << 2) | (cpu->xf << 1)
			| cpu->e, current_frame);
	}
	if (opcode == 0x6c || opcode == 0x7c || opcode == 0xdc || opcode == 0xfc)
		pending_jump = address + 1;
}

#ifdef SNES_TRANSLATED
#include "rt65816.h"

extern const rt_entry *const rt_tables[];
extern const int rt_table_count;
static uint64_t translated_count, core_count;
static Table core_ran = { NULL, 0, 0 };

static bool run_translated(void *mem, Cpu *cpu)
{
	(void)mem;
	const uint32_t key = (((uint32_t)cpu->k << 16 | cpu->pc) << 3) | (cpu->mf << 2) | (cpu->xf << 1) | cpu->e;
	static size_t lengths[64];
	if (!lengths[0])
		for (int t = 0; t < rt_table_count && t < 64; t++)
			while (rt_tables[t][lengths[t]].run)
				lengths[t]++;
	for (int t = 0; t < rt_table_count && t < 64; t++)
	{
		const rt_entry *table = rt_tables[t];
		size_t low = 0, high = lengths[t];
		if (high == 0 || key < table[0].key || key > table[high - 1].key)
			continue;
		while (low < high)
		{
			const size_t middle = (low + high) / 2;
			if (table[middle].key < key)
				low = middle + 1;
			else
				high = middle;
		}
		if (table[low].run && table[low].key == key)
		{
			translated_count++;
			table[low].run(cpu);
			return true;
		}
		break;
	}
	core_count++;
	table_add(&core_ran, key, current_frame);
	return false;
}
#endif

static uint8_t *read_file(const char *path, long *size)
{
	FILE *file = fopen(path, "rb");
	if (!file)
		return NULL;
	fseek(file, 0, SEEK_END);
	*size = ftell(file);
	fseek(file, 0, SEEK_SET);
	uint8_t *data = malloc(*size);
	if (fread(data, 1, *size, file) != (size_t)*size)
	{
		fclose(file);
		free(data);
		return NULL;
	}
	fclose(file);
	return data;
}

typedef struct
{
	uint32_t frame;
	uint16_t buttons;
} Press;

static int read_input(const char *path, Press **presses)
{
	FILE *file = fopen(path, "r");
	if (!file)
		return -1;
	const char *letters = "BYsSUDLRAXlr";
	int n = 0, capacity = 64;
	*presses = malloc(capacity * sizeof(Press));
	char line[256];
	while (fgets(line, sizeof(line), file))
	{
		char *hash = strchr(line, '#');
		if (hash)
			*hash = 0;
		unsigned frame;
		char buttons[64];
		if (sscanf(line, "%u %63s", &frame, buttons) != 2)
			continue;
		uint16_t mask = 0;
		for (char *c = buttons; *c && *c != '-'; c++)
		{
			const char *at = strchr(letters, *c);
			if (!at)
			{
				fprintf(stderr, "%s: unknown button '%c'\n", path, *c);
				fclose(file);
				return -1;
			}
			mask |= 1 << (at - letters);
		}
		if (n == capacity)
			*presses = realloc(*presses, (capacity *= 2) * sizeof(Press));
		(*presses)[n++] = (Press){ frame, mask };
	}
	fclose(file);
	return n;
}

#ifdef SNES_READABLE
// the game's readable C runs on the machine's runtime (snes_machine.c): the same file a port runs
static void finish(void);
static void stopped(void *user, const char *why, uint32_t address)
{
	(void)user;
	fprintf(stderr, "frame %u: %s at %06X\n", current_frame, why, (unsigned)address);
	finish();
	exit(2);
}
#endif

static bool lazy;                    // --lazy
static FILE *hashes_file;
static Press *presses;
static int press_count, next_press;
static uint16_t held;
static long frames_total, ram_frame = -1;
static const char *picture_frames, *picture_prefix, *video_frames, *video_prefix;

/* whether 'frame' is in the comma-separated 'list' */
static bool listed_frame(const char *list, unsigned frame)
{
	for (const char *at = list; *at; )
	{
		char *end;
		const long listed = strtol(at, &end, 10);
		if (listed == (long)frame)
			return true;
		if (end == at)
			return false;
		at = *end == ',' ? end + 1 : end;
	}
	return false;
}
static const char *ram_path, *trace_path, *jumps_path;
#define BLANKS 32
static long blank_low[BLANKS], blank_high[BLANKS];
static int blanks;
static bool stack_range;
static uint8_t *rom_image;

static void start_frame(void)
{
	while (next_press < press_count && presses[next_press].frame <= current_frame)
		held = presses[next_press++].buttons;
	for (int button = 0; button < 12; button++)
		snes_setButtonState(snes, 1, button, (held >> button) & 1);
}

static uint64_t ram_hash(void)
{
	if (!blanks)
		return fnv(snes->ram, sizeof(snes->ram));
	static uint8_t copy[sizeof(snes->ram)];
	memcpy(copy, snes->ram, sizeof(copy));
	for (int i = 0; i < blanks; i++)
		memset(copy + blank_low[i], 0, (size_t)(blank_high[i] - blank_low[i] + 1));
	return fnv(copy, sizeof(copy));
}

static void finish(void);

// after the frame ran: its hashes, then the next frame's pads; the last frame ends the run
static void end_frame(void)
{
	static uint8_t pixels[512 * 480 * 4];
	static int16_t samples[SAMPLES_PER_FRAME * 2];
	snes_setPixels(snes, pixels);
	snes_setSamples(snes, samples, SAMPLES_PER_FRAME);
	if (hashes_file)
		fprintf(hashes_file, "%u %016llx %016llx %016llx %016llx %016llx %016llx\n", current_frame,
			(unsigned long long)ram_hash(),
			(unsigned long long)fnv(snes->ppu->vram, sizeof(snes->ppu->vram)),
			(unsigned long long)fnv(snes->ppu->cgram, sizeof(snes->ppu->cgram)),
			(unsigned long long)fnv(snes->ppu->oam, sizeof(snes->ppu->oam)),
			(unsigned long long)fnv(pixels, sizeof(pixels)),
			(unsigned long long)fnv(samples, sizeof(samples)));
	if (picture_frames)
	{
		// is this frame in the list?
		for (const char *at = picture_frames; *at; )
		{
			char *end;
			const long listed = strtol(at, &end, 10);
			if (listed == (long)current_frame)
			{
				char path[1024];
				snprintf(path, sizeof path, "%s_%u.ppm", picture_prefix, current_frame);
				FILE *picture = fopen(path, "wb");
				fprintf(picture, "P6\n256 240\n255\n");
				for (int y = 0; y < 240; y++)
					for (int x = 0; x < 256; x++)
					{
						// (LakeSnes's "BGRX" puts B at byte 1: X B G R)
						const uint8_t *xbgr = pixels + (y * 2) * 2048 + x * 8;
						fputc(xbgr[3], picture), fputc(xbgr[2], picture), fputc(xbgr[1], picture);
					}
				fclose(picture);
			}
			at = *end == ',' ? end + 1 : end;
			if (end == at && *at != ',')
				break;
		}
	}
	if (video_frames && listed_frame(video_frames, current_frame))
	{
		char path[1024];
		snprintf(path, sizeof path, "%s_%u.video", video_prefix, current_frame);
		FILE *video = fopen(path, "wb");
		const Ppu *ppu = snes->ppu;
		fwrite(ppu->vram, 1, sizeof(ppu->vram), video);
		fwrite(ppu->cgram, 1, sizeof(ppu->cgram), video);
		fwrite(ppu->oam, 1, sizeof(ppu->oam), video);
		fwrite(ppu->highOam, 1, sizeof(ppu->highOam), video);
		const uint8_t settings[5] = { ppu->objSize, ppu->objTileAdr1 & 0xFF, ppu->objTileAdr1 >> 8,
		                              ppu->objTileAdr2 & 0xFF, ppu->objTileAdr2 >> 8 };
		fwrite(settings, 1, sizeof settings, video);
		fwrite(snes->ram, 1, sizeof(snes->ram), video);
		fclose(video);
	}
	if ((long)current_frame == ram_frame && ram_path)
	{
		FILE *ram = fopen(ram_path, "wb");
		fwrite(snes->ram, 1, sizeof(snes->ram), ram);
		fclose(ram);
	}
	current_frame++;
	if ((long)current_frame >= frames_total)
	{
		finish();
		exit(0);
	}
	start_frame();
}


// the machine's host: frames end (lazy modes) and blocks start where the machine says
#ifdef SNES_DIFF
// ---- the per-function test (--diff) ----
extern const uint32_t game_tests[][2];
extern const unsigned game_test_count;
int game_test_call(unsigned number, uint32_t *r);
void game_test_registers(unsigned number, uint32_t *r);   // (bits every caller passes as zero: zero)

static long diff_frame = -1;
static const char *diff_path;
static int diff_trials = 4;
static bool in_test;

typedef struct
{
	uint8_t ram[0x20000];
	uint16_t vram[0x8000], cgram[0x100], oam[0x100];
	uint8_t high_oam[0x20];
	uint32_t r[10];
} Snapshot;

static void snapshot(Snapshot *out)
{
	memcpy(out->ram, snes->ram, sizeof out->ram);
	memcpy(out->vram, snes->ppu->vram, sizeof out->vram);
	memcpy(out->cgram, snes->ppu->cgram, sizeof out->cgram);
	memcpy(out->oam, snes->ppu->oam, sizeof out->oam);
	memcpy(out->high_oam, snes->ppu->highOam, sizeof out->high_oam);
}

static uint32_t rng_state;
static uint32_t rng(void)
{
	rng_state ^= rng_state << 13;
	rng_state ^= rng_state >> 17;
	rng_state ^= rng_state << 5;
	return rng_state;
}

// the CPU as a trial starts it: the snapshot's state, no interrupt to come, the function's widths, the registers
static void enter_cpu(const uint32_t *r, unsigned widths)
{
	Cpu *cpu = snes->cpu;
	snes->nmiEnabled = snes->hIrqEnabled = snes->vIrqEnabled = false;
	cpu->nmiWanted = cpu->irqWanted = cpu->intWanted = false;
	cpu->e = false;
	cpu->mf = (widths >> 1) & 1;
	cpu->xf = widths & 1;
	cpu->i = true;
	cpu->sp = 0x01ff;
	cpu->a = (uint16_t)r[0];
	cpu->x = (uint16_t)(cpu->xf ? r[1] & 0xff : r[1]);
	cpu->y = (uint16_t)(cpu->xf ? r[2] & 0xff : r[2]);
	cpu->dp = (uint16_t)r[3];
	cpu->db = (uint8_t)r[4];
	cpu->n = r[5] & 1;
	cpu->v = r[6] & 1;
	cpu->z = r[7] & 1;
	cpu->c = r[8] & 1;
	cpu->d = r[9] & 1;
}

static int differences(FILE *out, const Snapshot *a, const Snapshot *b)
{
	int found = 0;
	for (unsigned i = 0; i < sizeof a->ram; i++)
		if (a->ram[i] != b->ram[i] && !(i >= 0x100 && i < 0x200))
		{
			if (!found++)
				fprintf(out, " ram@%05X:%02X/%02X", i, a->ram[i], b->ram[i]);
		}
	if (found > 1)
		fprintf(out, " (%d ram bytes)", found);
	if (found && getenv("SNES_DIFF_ONLY"))      // (one function looked at alone: every byte)
		for (unsigned i = 0; i < sizeof a->ram; i++)
			if (a->ram[i] != b->ram[i] && !(i >= 0x100 && i < 0x200))
				fprintf(stderr, "ram@%05X: core %02X, C %02X\n", i, a->ram[i], b->ram[i]);
	unsigned vram = 0, cgram = 0, oam = 0;
	for (unsigned i = 0; i < 0x8000; i++)
		vram += a->vram[i] != b->vram[i];
	for (unsigned i = 0; i < 0x100; i++)
	{
		cgram += a->cgram[i] != b->cgram[i];
		oam += a->oam[i] != b->oam[i];
	}
	for (unsigned i = 0; i < 0x20; i++)
		oam += a->high_oam[i] != b->high_oam[i];
	if (vram)
		fprintf(out, " vram:%u", vram);
	if (cgram)
		fprintf(out, " cgram:%u", cgram);
	if (oam)
		fprintf(out, " oam:%u", oam);
	return found + (int)(vram + cgram + oam);
}

// A run of the test, on the core or as C, under its budget: 0, or how it was cut short (2: past the budget, 3:
// stopped). Its own function, so that nothing the trial's loop holds in registers lives across the longjmp.
#define TEST_BUDGET 3000000
static int guarded_core(uint32_t address)
{
	jmp_buf escape;
	int why = setjmp(escape);
	if (why == 0)
	{
		machine_test_begin(&escape, TEST_BUDGET);
		machine_test_core(address);
	}
	machine_test_end();
	return why;
}

static int guarded_c(unsigned number, uint32_t *r, int *mask)
{
	jmp_buf escape;
	int why = setjmp(escape);
	if (why == 0)
	{
		machine_test_begin(&escape, TEST_BUDGET);
		*mask = game_test_call(number, r);
	}
	machine_test_end();
	return why;
}

static void run_diff(void)
{
	static Snapshot reference, readable;
	FILE *out = fopen(diff_path, "w");
	const int size = snes_saveState(snes, NULL);
	uint8_t *state = malloc((size_t)size);
	snes_saveState(snes, state);
	uint32_t runtime[2];
	machine_test_runtime(runtime, true);
	in_test = true;
	uint32_t sum = 0;
	for (unsigned i = 0; i < sizeof snes->ram; i++)
		sum = sum * 31u + snes->ram[i];
	fprintf(stderr, "per-function test: the state after frame %u, work RAM's checksum %08X\n", current_frame,
		(unsigned)sum);
	static const char *const slots[] = { "A", "X", "Y", "D", "DB", "N", "V", "Z", "C", "decimal" };
	unsigned same = 0, differ = 0, other = 0, opened = 0;
	for (unsigned number = 0; number < game_test_count; number++)
	{
		const uint32_t address = game_tests[number][0] >> 8, widths = (game_tests[number][0] >> 4) & 3;
		const char *only = getenv("SNES_DIFF_ONLY");    // (one function's address, to look at it alone)
		if (only && strtoul(only, NULL, 16) != address)
			continue;
		for (int trial = 0; trial < diff_trials; trial++)
		{
			uint32_t r[10] = { 0 };
			rng_state = (address * 2654435761u) ^ (uint32_t)(trial + 1) * 40503u;
			if (trial > 0)
			{
				r[0] = rng() & 0xffff;
				r[1] = rng() & 0xff;
				r[2] = rng() & 0xff;
				for (int k = 5; k < 9; k++)
					r[k] = rng() & 1;
			}
			r[3] = game_tests[number][1] & 0xffff;
			r[4] = game_tests[number][1] >> 16;
			game_test_registers(number, r);
			fprintf(out, "%06X %u %d", (unsigned)address, (unsigned)widths, trial);
			// on the core
			snes_loadState(snes, state, size);
			machine_test_runtime(runtime, false);
			enter_cpu(r, widths);
			snes->openBusReads = 0;
			int why = guarded_core(address);
			if (why)
			{
				fprintf(out, " core-%s\n", why == 2 ? "runs-on" : "stopped");
				other++;
				continue;       // (other registers may not)
			}
			Cpu *cpu = snes->cpu;
			snapshot(&reference);
			const uint64_t core_open = snes->openBusReads;
			const uint32_t done[10] = { cpu->a, cpu->x, cpu->y, cpu->dp, cpu->db, cpu->n, cpu->v, cpu->z, cpu->c, cpu->d };
			// (the widths it returns with: an 8-bit accumulator's high byte is B, the C's global, not A's; 8-bit
			// index registers have none)
			const bool narrow_a = cpu->mf, narrow_index = cpu->xf;
			if (only)
				fprintf(stderr, "%06X trial %d: the core returns with A %04X X %04X Y %04X (DB %02X)\n",
					(unsigned)address, trial, (unsigned)done[0], (unsigned)done[1], (unsigned)done[2], (unsigned)done[4]);
			// as C
			uint32_t c[16] = { 0 };     // (10-12: the bits of A, X, Y the callers read, where not all of them)
			memcpy(c, r, sizeof r);
			snes_loadState(snes, state, size);
			machine_test_runtime(runtime, false);
			enter_cpu(r, widths);
			if (cpu->xf)
				c[1] &= 0xff, c[2] &= 0xff;
			int mask = -1;
			snes->openBusReads = 0;
			why = guarded_c(number, c, &mask);
			if (why || mask < 0)
			{
				fprintf(out, " %s\n", why == 2 ? "c-runs-on" : why == 3 ? "c-stopped" : "left-out");
				other++;
				if (mask < 0 && !why)
					break;      // (left out: so in every trial)
				continue;
			}
			snapshot(&readable);
			int wrong = differences(out, &reference, &readable);
			for (int k = 0; k < 10; k++)
			{
				uint32_t keep = (k == 0 && narrow_a) || (k > 0 && k < 3 && narrow_index) ? 0xff : 0xffff;
				if (k < 3 && c[10 + k])
					keep &= c[10 + k];
				if (mask & (1 << k) && (done[k] & keep) != (c[k] & keep))
				{
					fprintf(out, " %s:%X/%X", slots[k], (unsigned)done[k], (unsigned)c[k]);
					wrong++;
				}
			}
			if (mask & (1 << 10) && (done[0] & 0xff) != (c[0] & 0xff))
				fprintf(out, " A.low:%X/%X", (unsigned)(done[0] & 0xff), (unsigned)(c[0] & 0xff)), wrong++;
			if (mask & (1 << 11) && (done[0] >> 8 & 0xff) != (c[0] >> 8 & 0xff))
				fprintf(out, " B:%X/%X", (unsigned)(done[0] >> 8 & 0xff), (unsigned)(c[0] >> 8 & 0xff)), wrong++;
			// a read of the open bus gives the last byte on the bus: on the core an instruction's, which the C does
			// not fetch; a trial that differs after one (a pointer the state leaves to nothing, say) says so
			const bool open = core_open || snes->openBusReads;
			if (wrong && open)
				fprintf(out, " open-bus:%llu/%llu", (unsigned long long)core_open,
					(unsigned long long)snes->openBusReads), opened++;
			else if (wrong)
				differ++;
			else
				same++;
			fprintf(out, wrong ? "\n" : " same\n");
		}
	}
	fclose(out);
	fprintf(stderr, "per-function test at frame %ld: %u trials the same, %u differ, %u differ after reading the "
		"open bus, %u not compared\n", diff_frame, same, differ, opened, other);
	free(state);
}
#endif

static void frame_ended(void *user)
{
	(void)user;
#ifdef SNES_DIFF
	if (in_test)
		return;
	if (diff_frame >= 0 && (long)current_frame + 1 == diff_frame)
	{
		run_diff();
		finish();
		exit(0);
	}
#endif
	end_frame();
}
static void block_started(void *user, uint32_t address) { (void)user; log_block(address); }

int main(int argc, char **argv)
{
	if (argc < 3)
	{
		fprintf(stderr, "Usage: snesref <rom.sfc> <frames> [--input script.txt] [--hashes hashes.txt] "
			"[--trace trace.txt] [--jumps jumps.txt] [--ram-at FRAME ram.bin] [--ram-code code.txt] [--leaders leaders.txt]\n");
		return 1;
	}
	const char *input_path = NULL, *hashes_path = NULL;
	const char *leaders_path = NULL;
	for (int i = 3; i < argc; i++)
	{
		if (!strcmp(argv[i], "--input") && i + 1 < argc)
			input_path = argv[++i];
		else if (!strcmp(argv[i], "--hashes") && i + 1 < argc)
			hashes_path = argv[++i];
		else if (!strcmp(argv[i], "--d-trace") && i + 2 < argc)
		{
			d_value = strtol(argv[++i], NULL, 16);
			d_trace_path = argv[++i];
		}
		else if (!strcmp(argv[i], "--trace") && i + 1 < argc)
			trace_path = argv[++i];
		else if (!strcmp(argv[i], "--ram-code") && i + 1 < argc)
			ram_code_path = argv[++i];
		else if (!strcmp(argv[i], "--jumps") && i + 1 < argc)
			jumps_path = argv[++i];
		else if (!strcmp(argv[i], "--leaders") && i + 1 < argc)
			leaders_path = argv[++i];
		else if (!strcmp(argv[i], "--lazy"))
			lazy = true;
#ifdef SNES_DIFF
		else if (!strcmp(argv[i], "--diff") && i + 2 < argc)
		{
			diff_frame = strtol(argv[++i], NULL, 0);
			diff_path = argv[++i];
			if (i + 1 < argc && argv[i + 1][0] != '-')
				diff_trials = (int)strtol(argv[++i], NULL, 0);
		}
#endif
		else if (!strcmp(argv[i], "--blocks") && i + 3 < argc)
		{
			blocks_file = fopen(argv[++i], "w");
			blocks_from = strtol(argv[++i], NULL, 0);
			blocks_to = strtol(argv[++i], NULL, 0);
		}
		else if (!strcmp(argv[i], "--blocks-stack"))
			blocks_stack = true;
		else if (!strcmp(argv[i], "--stack-range"))
			stack_range = true;
		else if (!strcmp(argv[i], "--blank") && i + 2 < argc && blanks < BLANKS)
		{
			blank_low[blanks] = strtol(argv[++i], NULL, 16);
			blank_high[blanks++] = strtol(argv[++i], NULL, 16);
		}
		else if (!strcmp(argv[i], "--picture") && i + 2 < argc)
		{
			picture_frames = argv[++i];
			picture_prefix = argv[++i];
		}
		else if (!strcmp(argv[i], "--video-at") && i + 2 < argc)
		{
			video_frames = argv[++i];
			video_prefix = argv[++i];
		}
		else if (!strcmp(argv[i], "--ram-at") && i + 2 < argc)
		{
			ram_frame = strtol(argv[++i], NULL, 0);
			ram_path = argv[++i];
		}
		else
		{
			fprintf(stderr, "Unknown argument: %s\n", argv[i]);
			return 1;
		}
	}

	long rom_size;
	uint8_t *rom = read_file(argv[1], &rom_size);
	rom_image = rom;
	if (!rom)
	{
		fprintf(stderr, "Cannot read %s\n", argv[1]);
		return 1;
	}
	frames_total = strtol(argv[2], NULL, 0);
	if (input_path && (press_count = read_input(input_path, &presses)) < 0)
	{
		fprintf(stderr, "Cannot read %s\n", input_path);
		return 1;
	}

	if (!machine_load(rom, (size_t)rom_size))
	{
		fprintf(stderr, "LakeSnes does not take this ROM\n");
		return 1;
	}
	snes = machine_snes();
	const MachineHost host = { frame_ended, block_started,
#ifdef SNES_READABLE
		stopped,
#else
		NULL,
#endif
		NULL };
	machine_set_host(&host);
	if (leaders_path)
	{
		if (!machine_load_leaders(leaders_path))
		{
			fprintf(stderr, "Cannot read %s\n", leaders_path);
			return 1;
		}
		if (lazy)
			machine_lazy_core();
	}
	else if (lazy)
	{
		fprintf(stderr, "--lazy needs --leaders\n");
		return 1;
	}
	if (d_trace_path)
		d_executed = (Table){ calloc(1 << 14, sizeof(Entry)), 1 << 14, 0 };
	if (trace_path || jumps_path || ram_code_path || d_trace_path)
	{
		executed = (Table){ calloc(1 << 16, sizeof(Entry)), 1 << 16, 0 };
		ram_code = (Table){ calloc(1 << 12, sizeof(Entry)), 1 << 12, 0 };
		jumps = (Table){ calloc(1 << 10, sizeof(Entry)), 1 << 10, 0 };
		snes->cpu->onOpcode = on_opcode;
	}

#ifdef SNES_TRANSLATED
	core_ran = (Table){ calloc(1 << 12, sizeof(Entry)), 1 << 12, 0 };
	snes->cpu->runTranslated = run_translated;
#endif
	hashes_file = hashes_path ? fopen(hashes_path, "w") : NULL;
	current_frame = 0;
	if (frames_total <= 0)
	{
		finish();
		return 0;
	}
	start_frame();
#ifdef SNES_READABLE
	if (!lazy)
	{
		fprintf(stderr, "the readable C runs with --leaders and --lazy\n");
		return 1;
	}
	machine_run_readable();
#else
	if (lazy)
		machine_run_core();
	for (;;)
	{
		snes_runFrame(snes);
		end_frame();
	}
#endif
}

static void finish(void)
{
	if (hashes_file)
		fclose(hashes_file);
	if (blocks_file)
		fclose(blocks_file);
	if (stack_range)
	{
		unsigned s_low, s_high;
		machine_stack_range(&s_low, &s_high);
		fprintf(stderr, "S from %04X to %04X\n", s_low, s_high);
	}
#ifdef SNES_READABLE
	uint64_t c_blocks, core_instructions, table_instructions;
	machine_counts(&c_blocks, &core_instructions, &table_instructions);
	if (getenv("SNES_CORE_REPORT"))
		machine_core_report(stderr);
	fprintf(stderr, "blocks run as C: %llu; instructions the core ran: %llu in calls, %llu in table calls\n",
		(unsigned long long)c_blocks, (unsigned long long)core_instructions, (unsigned long long)table_instructions);
#endif

	if (d_trace_path)
	{
		FILE *trace = fopen(d_trace_path, "w");
		Entry *list = table_sorted(&d_executed);
		for (size_t i = 0; i < d_executed.used; i++)
			fprintf(trace, "%06X %d %d %d %u %llu\n", (unsigned)(list[i].key >> 3), (int)(list[i].key >> 2) & 1,
				(int)(list[i].key >> 1) & 1, (int)list[i].key & 1, list[i].first, (unsigned long long)list[i].count);
		fclose(trace);
		free(list);
	}
	if (trace_path)
	{
		FILE *trace = fopen(trace_path, "w");
		Entry *list = table_sorted(&executed);
		for (size_t i = 0; i < executed.used; i++)
			fprintf(trace, "%06X %d %d %d %u %llu\n", (unsigned)(list[i].key >> 3), (int)(list[i].key >> 2) & 1,
				(int)(list[i].key >> 1) & 1, (int)list[i].key & 1, list[i].first, (unsigned long long)list[i].count);
		fclose(trace);
		free(list);
	}
	if (ram_code_path)
	{
		FILE *out = fopen(ram_code_path, "w");
		Entry *list = table_sorted(&ram_code);
		for (size_t i = 0; i < ram_code.used; i++)
			fprintf(out, "%06X %d %d %d %08X %u %llu\n", (unsigned)(list[i].key >> 35), (int)(list[i].key >> 2) & 1,
				(int)(list[i].key >> 1) & 1, (int)list[i].key & 1, (unsigned)(list[i].key >> 3),
				list[i].first, (unsigned long long)list[i].count);
		fclose(out);
		free(list);
	}
	if (jumps_path)
	{
		FILE *out = fopen(jumps_path, "w");
		Entry *list = table_sorted(&jumps);
		for (size_t i = 0; i < jumps.used; i++)
			fprintf(out, "%06X %06X %llu\n", (unsigned)(list[i].key >> 24), (unsigned)(list[i].key & 0xffffff),
				(unsigned long long)list[i].count);
		fclose(out);
		free(list);
	}
#ifdef SNES_TRANSLATED
	fprintf(stderr, "instructions run as C: %llu, on the core: %llu (%zu distinct)\n",
		(unsigned long long)translated_count, (unsigned long long)core_count, core_ran.used);
	Entry *list = table_sorted(&core_ran);
	for (size_t i = 0; i < core_ran.used && i < 20; i++)
		fprintf(stderr, "    core ran %06X m=%d x=%d e=%d %llu times\n", (unsigned)(list[i].key >> 3),
			(int)(list[i].key >> 2) & 1, (int)(list[i].key >> 1) & 1, (int)list[i].key & 1,
			(unsigned long long)list[i].count);
	free(list);
#endif
	snes_free(snes);
	free(rom_image);
}
