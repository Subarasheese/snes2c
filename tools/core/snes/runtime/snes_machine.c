/**
 *    Name:        snes_machine.c
 *    Description: the SNES board and the runtime of a game's readable C (snes_machine.h, snes_runtime.h): the
 *                 reference tool (snesref.c) and every port run this same file
 *
 *    The lazy model (snesref.c's --lazy): the CPU's cycles go into 'pending'; the board runs them (catch_up) where
 *    a block of the C starts and before an access to its registers (banks $00-$3F and $80-$BF, $2000-$5FFF), in
 *    steps of 2 master cycles, each with the DMA and HDMA a CPU access would have started; a write that starts a DMA
 *    ($420B) runs it at once. An interrupt is taken where a block starts, when the board has one. A frame ends where
 *    the board enters the vertical blank as it catches up.
 */
#include <setjmp.h>
#include <ucontext.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "dma.h"
#include "snes.h"

#include "snes_machine.h"
#include "snes_runtime.h"

static Snes *snes;
static uint8_t *rom_copy;
static int pending;                     // master cycles the CPU spent that the board has not run yet
static MachineHost host;
static bool was_vblank, vblank_seen;    // (vblank_seen: since the frame counter last moved)
static uint32_t was_frames;
static uint8_t *leader_bits, *inside_bits;     // 1 bit per canonical address (machine_load_leaders)
static unsigned s_low = 0xffff, s_high = 0;
static bool lazy;                       // machine_lazy_core: the board catches up where blocks start
static uint64_t core_instructions, table_instructions, c_blocks;

uint8_t *snes_work_ram;

// the per-function test (machine_test_begin): where a run that stops, or that runs past its budget of blocks and
// instructions, goes back to; NULL outside the test
static jmp_buf *test_escape;
static uint64_t test_budget;

static void test_step(void)
{
	if (test_escape && test_budget-- == 0)
		longjmp(*test_escape, 2);
}

static void stop_run(const char *why, uint32_t address)
{
	if (test_escape)
		longjmp(*test_escape, 3);
	if (host.stopped)
		host.stopped(host.user, why, address);
	fprintf(stderr, "%s at %06X\n", why, (unsigned)address);    // (a host whose stopped returned)
	exit(2);
}

static void board_ran(void)
{
	bool ends = false;
	if (snes->inVblank && !was_vblank)
	{
		ends = true;
		vblank_seen = true;
	}
	if (snes->frames != was_frames)
	{
		ends |= !vblank_seen;       // (a frame a DMA took the vertical blank of)
		vblank_seen = false;
	}
	was_vblank = snes->inVblank;
	was_frames = snes->frames;
	if (ends)
	{
		snes_catchupApu(snes);
		if (host.frame_done)
			host.frame_done(host.user);
	}
}

static void log_block(uint32_t address)
{
	if (host.block)
		host.block(host.user, address);
}

static uint32_t canonical_address(uint32_t address)
{
	const uint32_t bank = address >> 16;
	return bank >= 0x80 && bank <= 0xfd ? address - 0x800000 : address;
}

static bool board_register(uint32_t address)
{
	const uint32_t bank = (address >> 16) & 0xff, low = address & 0xffff;
	return (bank < 0x40 || (bank >= 0x80 && bank < 0xc0)) && low >= 0x2000 && low < 0x6000;
}

static uint32_t code_banks;            // $800000 for a game whose code runs in the fast ROM's banks (machine_load)

static int access_time(uint32_t address)
{
	// LakeSnes's snes_getAccessTime
	const uint32_t bank = (address >> 16) & 0xff, low = address & 0xffff;
	if ((bank < 0x40 || (bank >= 0x80 && bank < 0xc0)) && low < 0x8000)
	{
		if (low < 0x2000 || low >= 0x6000)
			return 8;
		if (low < 0x4000 || low >= 0x4200)
			return 6;
		return 12;
	}
	return (snes->fastMem && bank >= 0x80) ? 6 : 8;
}

static void catch_up(void)
{
	// what the board does does not depend on how the CPU's cycles were grouped, only on how many
	while (pending > 0)
	{
		const int cycles = pending >= 2 ? 2 : pending;
		pending -= cycles;
		dma_handleDma(snes->dma, cycles);
		snes_runCycles(snes, cycles);
	}
	board_ran();
}

static void register_write(uint32_t address, uint8_t value)
{
	catch_up();
	snes_cpuWrite(snes, address, value);
	if ((address & 0xffff) == 0x420b && value)
	{
		// a DMA halts the CPU: it runs now, before what the CPU does next; the cycles the board runs to
		// start it are the next accesses' (pending goes below 0, paid back by them)
		while (snes->dma->dmaState != 0)
		{
			dma_handleDma(snes->dma, 2);
			snes_runCycles(snes, 2);
			pending -= 2;
		}
	}
}

// ---- the core in the lazy model ----

static uint8_t lazy_read(void *mem, uint32_t address)
{
	if (board_register(address))
	{
		catch_up();
		return snes_cpuRead(mem, address);
	}
	pending += access_time(address);
	return snes_read(snes, address);
}

static void lazy_write(void *mem, uint32_t address, uint8_t value)
{
	(void)mem;
	if (board_register(address))
	{
		register_write(address, value);
		return;
	}
	pending += access_time(address);
	snes_write(snes, address, value);
}

static void lazy_idle(void *mem, bool waiting)
{
	if (waiting)
	{
		catch_up();
		snes_cpuIdle(mem, waiting);
		board_ran();
		return;
	}
	pending += 6;
}

static bool no_sampling(void *mem)
{
	(void)mem;
	return true;                    // the lines are sampled where a block starts, not inside one
}

static bool may_interrupt(void *mem, Cpu *cpu)
{
	(void)mem;
	const uint32_t a = canonical_address(((uint32_t)cpu->k << 16) | cpu->pc);
	// (without leaders every instruction is a block's start)
	const bool start = !inside_bits || !((inside_bits[a >> 3] >> (a & 7)) & 1) || ((leader_bits[a >> 3] >> (a & 7)) & 1);
	if (cpu->sp < s_low)
		s_low = cpu->sp;
	if (cpu->sp > s_high)
		s_high = cpu->sp;
	if (lazy && start)
	{
		log_block(a);
		catch_up();
		cpu->intWanted = cpu->nmiWanted || (cpu->irqWanted && !cpu->i);
	}
	return start;
}

bool machine_load_leaders(const char *path)
{
	FILE *file = fopen(path, "r");
	if (!file)
		return false;
	leader_bits = calloc(1 << 21, 1);
	inside_bits = calloc(1 << 21, 1);
	unsigned address;
	char kind;
	while (fscanf(file, "%x %c", &address, &kind) == 2)
	{
		address &= 0xffffff;
		inside_bits[address >> 3] |= (uint8_t)(1 << (address & 7));
		if (kind == 'L')
			leader_bits[address >> 3] |= (uint8_t)(1 << (address & 7));
	}
	fclose(file);
	snes->cpu->mayInterrupt = may_interrupt;     // (interrupts only where blocks start)
	return true;
}

void machine_lazy_core(void)
{
	lazy = true;
	snes->cpu->mayInterrupt = may_interrupt;
	snes->cpu->read = lazy_read;
	snes->cpu->write = lazy_write;
	snes->cpu->idle = lazy_idle;
	snes->cpu->onCheckInt = no_sampling;
}

void machine_run_core(void)
{
	machine_lazy_core();
	was_vblank = snes->inVblank;
	was_frames = snes->frames;
	for (;;)
		cpu_runOpcode(snes->cpu);
}

#ifndef SNES_BOARD_ONLY   // (the reference without a game's C builds the board only)
// ---- the runtime of a game's readable C (snes_runtime.h) ----

const uint8_t *rom(uint32_t address)
{
	const Cart *cart = snes->cart;
	const uint32_t bank = (address >> 16) & 0xff, low = address & 0xffff;
	const uint32_t offset = cart->type == 1 ? ((bank & 0x7f) << 15) | (low & 0x7fff) : ((bank & 0x3f) << 16) | low;
	return cart->rom + (offset & (cart->romSize - 1));
}

uint8_t snes_read8(uint32_t address)
{
	if (board_register(address))
	{
		catch_up();
		return snes_cpuRead(snes, address);
	}
	// (a read of the stack page, $0100-$01FF, by the C: the core keeps its stack there and the C does not, so
	// what it reads there is whatever the core's calls left, like the open bus; the per-function test counts it
	// with the open bus reads, which nothing else uses)
	const uint32_t bank = address >> 16, offset = address & 0xFFFF;
	if ((offset & 0xFF00) == 0x0100 && ((bank & 0x40) == 0 || bank == 0x7E))
		snes->openBusReads++;
	return snes_read(snes, address);
}

void snes_write8(uint32_t address, uint8_t value)
{
	if (board_register(address))
		register_write(address, value);
	else
		snes_write(snes, address, value);
}

void cycles(unsigned count) { pending += (int)count; }
unsigned fast_reads(unsigned reads) { return reads * (snes->fastMem ? 6 : 8); }
void access_cycles(uint32_t address)
{
	if (!board_register(address))
		pending += access_time(address);
}

bool interrupts_disabled(void) { return snes->cpu->i; }
void set_interrupts_disabled(unsigned disabled) { snes->cpu->i = disabled != 0; }
bool overflow_flag(void) { return snes->cpu->v; }
void set_overflow_flag(unsigned set) { snes->cpu->v = set != 0; }
// B, A's high byte, is the C's global too: the high byte of the CPU's A
unsigned accumulator_b(void) { return snes->cpu->a >> 8; }
void set_accumulator_b(unsigned value) { snes->cpu->a = (uint16_t)((snes->cpu->a & 0xff) | (value & 0xff) << 8); }
unsigned accumulator_8bit(void) { return snes->cpu->mf; }
unsigned index_8bit(void) { return snes->cpu->xf; }
unsigned width_flags(void) { return (unsigned)snes->cpu->mf << 1 | snes->cpu->xf; }
void set_widths(unsigned widths)
{
	snes->cpu->mf = widths >> 1;
	snes->cpu->xf = widths & 1;
}

// the widths the block at 'address' starts with (vectors.c's table), where an interrupt is taken
static void widths_at(uint32_t address)
{
	unsigned low = 0, high = snes_block_widths_count;
	while (low < high)
	{
		const unsigned middle = (low + high) / 2;
		if ((snes_block_widths[middle] >> 2) < address)
			low = middle + 1;
		else
			high = middle;
	}
	if (low < snes_block_widths_count && (snes_block_widths[low] >> 2) == address)
		set_widths(snes_block_widths[low] & 3);
}
unsigned emulation_mode(void) { return snes->cpu->e; }
void native_mode(void) { snes->cpu->e = false; }

// an interrupt where a block starts, as LakeSnes takes it (cpu_runOpcode, cpu_doInterrupt): the read of the
// interrupted instruction, an idle cycle, K, PC and P pushed, the vector read; then the handler's C, and RTI's I
// and V (the C keeps V in the CPU, a global)
static bool exact_stack;                // S is in a table the code fills: core_interrupt_state
static uint32_t exact_state[10];
static void core_enter(unsigned m, unsigned x, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d, uint32_t db,
	uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal);
static uint32_t running_bank(uint32_t address);

static void take_interrupt(uint32_t address)
{
	Cpu *cpu = snes->cpu;
	const bool nmi = cpu->nmiWanted;
	widths_at(address);
	if (exact_stack)
	{
		// the interrupt and its handler on the core, from the registers the C has: K, PC, P and the handler's
		// pushes go where S points, in the table; RTI brings the core back to this block with S where it was
		const uint32_t *r = exact_state;
		core_enter(cpu->mf, cpu->xf, r[0], r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9]);
		const uint8_t bank = (uint8_t)(running_bank(address) >> 16);
		const uint16_t start = cpu->sp;
		cpu->k = bank;
		cpu->pc = (uint16_t)address;
		cpu->intWanted = true;
		do
		{
			cpu_runOpcode(cpu);
			core_instructions++;
			test_step();
		} while (!(cpu->pc == (uint16_t)address && cpu->k == bank && cpu->sp == start));
		return;
	}
	pending += access_time(address | code_banks) + 6 + 4 * access_time(0x000100) + 2 * access_time(nmi ? 0xffea : 0xffee);
	const bool i = cpu->i, mf = cpu->mf, xf = cpu->xf, v = cpu->v;    // (RTI's P; V: the C's global, w65816/flags.py)
	const uint16_t a = cpu->a;      // (B, the C's global: the interrupted code's, which the handler's C does not keep)
	// (S as the interrupt found it, which RTI leaves: the handler's C may set the board's S (stack_set) and not put
	// it back, where its code moved S and took it back from memory (International Superstar Soccer Deluxe's
	// 00957B, called from its NMI); the next interrupt's handler takes its S from the board's (interrupt_stack))
	const uint16_t sp = cpu->sp;
	cpu->i = true;
	cpu->d = false;
	cpu->intWanted = false;
	if (nmi)
	{
		cpu->nmiWanted = false;
		game_nmi();
	}
	else
		game_irq();
	cpu->i = i;
	cpu->v = v;
	cpu->a = a;
	cpu->sp = sp;
	cpu->mf = mf;
	cpu->xf = xf;
}

void snes_block(uint32_t address, unsigned cost)
{
	Cpu *cpu = snes->cpu;
	// (after the handler's RTI the CPU is at this block's start again: another interrupt may come there)
	c_blocks++;
	test_step();
	log_block(address);
	catch_up();
	while (cpu->nmiWanted || (cpu->irqWanted && !cpu->i))
	{
		take_interrupt(address);
		log_block(address);
		catch_up();
	}
	pending += (int)cost;
}

void wait_for_interrupt(void)
{
	// LakeSnes's waiting CPU: it idles with the board until a line is up, then two idle cycles
	Cpu *cpu = snes->cpu;
	catch_up();
	while (!(cpu->irqWanted || cpu->nmiWanted))
	{
		test_step();
		snes_cpuIdle(snes, true);
		board_ran();
	}
	pending += 12;
}

void stop(void)
{
	for (;;)
	{
		test_step();
		snes_cpuIdle(snes, true);
		board_ran();
	}
}

void software_interrupt_brk(uint32_t address) { stop_run("BRK", address); }
void software_interrupt_cop(uint32_t address) { stop_run("COP", address); }
uint32_t table_target(uint32_t routine, unsigned index) { (void)index; stop_run("a table call not numbered", routine); return 0; }
void not_decompiled(uint32_t address) { stop_run("a function the C was not written for", address); }
void invalid_jump(uint32_t target) { stop_run("an index past a table", target); }
void invalid_flags(uint32_t target) { stop_run("a call with widths its code cannot run with", target); }
void open_bus(uint8_t value) { snes->openBus = value; }

void binary_stack_sum(uint32_t decimal, uint32_t address)
{
	if (decimal)
		stop_run("a stack address summed in decimal mode", address);
}

// code the C does not hold: the core runs it from a call of its own (a return address it never runs, $FFFF in the
// code's bank, pushed without time: the C's call counted its push), until RTS or RTL comes back to it
static uint32_t core_registers[5], core_flags[5];

static void core_enter(unsigned m, unsigned x, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d, uint32_t db,
	uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal)
{
	Cpu *cpu = snes->cpu;
	cpu->a = (uint16_t)((a & 0xff) | (cpu->a & 0xff00));     // (B: the C's global, in the CPU already)
	cpu->x = (uint16_t)x_register;
	cpu->y = (uint16_t)y;
	cpu->dp = (uint16_t)d;
	cpu->db = (uint8_t)db;
	cpu->n = negative;
	(void)overflow;     // (V is the C's global, in the CPU already: w65816/flags.py overflow_global)
	cpu->z = zero;
	cpu->c = carry;
	cpu->d = decimal;
	cpu->mf = m;
	cpu->xf = x;
	cpu->e = false;
}

static void core_leave(uint32_t address, uint32_t d, uint32_t db, uint32_t decimal)
{
	Cpu *cpu = snes->cpu;
	core_registers[0] = cpu->a;
	core_registers[1] = cpu->x;
	core_registers[2] = cpu->y;
	core_flags[0] = cpu->n;
	core_flags[1] = cpu->v;
	core_flags[2] = cpu->z;
	core_flags[3] = cpu->c;
	core_flags[4] = cpu->d;
	core_registers[3] = cpu->dp;
	core_registers[4] = cpu->db;
	// (code in work RAM, which the decompiler does not see, may leave another DB: the C takes it, core_register(4);
	// International Superstar Soccer Deluxe's routine at $0008, a block move its caller puts DB back after)
	const uint32_t bank = (address >> 16) & 0xff, low = address & 0xffff;
	const bool in_work_ram = bank == 0x7e || bank == 0x7f || ((bank & 0x7f) < 0x40 && low < 0x2000);
	if (cpu->dp != (uint16_t)d || (cpu->db != (uint8_t)db && !in_work_ram))
		stop_run("code the core ran changed D or DB", address);
	if (cpu->d != (decimal & 1))
		stop_run("code the core ran changed the decimal flag", address);
}

static void push_byte(uint8_t value)
{
	Cpu *cpu = snes->cpu;
	snes->ram[cpu->sp] = value;
	cpu->sp--;
}

// the bank the game runs a ROM routine in: its fast mirror for a game made for the fast ROM (the C names code by its
// banks $00-$7D)
static uint32_t running_bank(uint32_t address)
{
	return (address >> 16) < 0x7e ? address | code_banks : address;
}

// with SNES_CORE_REPORT in the environment: the instructions the core ran for each routine, the most at the end (what
// is still to be written as C)
#define REPORTED 4096
static uint32_t reported_address[REPORTED];
static uint64_t reported_count[REPORTED], reported_calls[REPORTED];

static void report_core(uint32_t address, uint64_t instructions)
{
	static int asked = -1;
	if (asked < 0)
		asked = getenv("SNES_CORE_REPORT") != NULL;
	if (!asked)
		return;
	unsigned i = (address * 2654435761u) % REPORTED;
	while (reported_calls[i] && reported_address[i] != address)
		i = (i + 1) % REPORTED;
	reported_address[i] = address;
	reported_count[i] += instructions;
	reported_calls[i]++;
}

void machine_core_report(FILE *out)
{
	for (int shown = 0; shown < 40; shown++)
	{
		int best = -1;
		for (int i = 0; i < REPORTED; i++)
			if (reported_calls[i] && (best < 0 || reported_count[i] > reported_count[best]))
				best = i;
		if (best < 0)
			break;
		fprintf(out, "core %06X: %llu instructions in %llu calls\n", reported_address[best],
			(unsigned long long)reported_count[best], (unsigned long long)reported_calls[best]);
		reported_calls[best] = 0;
	}
}

// the S the board keeps where the C sets it (a C function's own pushes stay in its variables); a call the core runs
// from an S the C gives leaves it as the call found it (core_call, core_table_call)
void stack_set(uint32_t s) { snes->cpu->sp = (uint16_t)s; exact_stack = false; }
void core_interrupt_state(uint32_t a, uint32_t x_register, uint32_t y, uint32_t d, uint32_t db, uint32_t negative,
	uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal, uint32_t s)
{
	const uint32_t state[10] = {a, x_register, y, d, db, negative, overflow, zero, carry, decimal};
	memcpy(exact_state, state, sizeof exact_state);
	snes->cpu->sp = (uint16_t)s;
	exact_stack = true;
}
uint32_t interrupt_stack(void) { return (uint16_t)(snes->cpu->sp - 4); }

static void core_run(uint32_t address, unsigned m, unsigned x, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d,
	uint32_t db, uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal, uint32_t s,
	bool leaves_d)
{
	Cpu *cpu = snes->cpu;
	const uint16_t kept = cpu->sp;      // (the board's S: stack_set)
	core_enter(m, x, a, x_register, y, d, db, negative, overflow, zero, carry, decimal);
	// (the code starts with S as the C has it: the return address that brings it back is pushed above it, three
	// bytes for RTL or RTS; the highest is the caller's where the code returns with RTS, and is put back)
	if (s != CORE_STACK)
		cpu->sp = (uint16_t)(s + 3);
	const uint16_t start = cpu->sp;
	const uint8_t above = snes->ram[start & 0x1fff];
	const uint8_t bank = (uint8_t)(running_bank(address) >> 16);
	const uint64_t before = core_instructions;
	push_byte(bank);
	push_byte(0xff);
	push_byte(0xfe);
	cpu->k = bank;
	cpu->pc = (uint16_t)address;
	for (;;)
	{
		cpu_runOpcode(cpu);
		core_instructions++;
		test_step();
		if (cpu->pc == 0xffff && cpu->k == bank && (cpu->sp == start || cpu->sp == (uint16_t)(start - 1)))
			break;
	}
	if (cpu->sp == (uint16_t)(start - 1) && start < 0x2000)
		snes->ram[start] = above;
	cpu->sp = s == CORE_STACK ? start : kept;
	report_core(address, core_instructions - before);
	core_leave(address, leaves_d ? cpu->dp : d, db, decimal);
}

void core_call(uint32_t address, unsigned m, unsigned x, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d,
	uint32_t db, uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal, uint32_t s)
{
	core_run(address, m, x, a, x_register, y, d, db, negative, overflow, zero, carry, decimal, s, false);
}

void core_call_d(uint32_t address, unsigned m, unsigned x, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d,
	uint32_t db, uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal, uint32_t s)
{
	core_run(address, m, x, a, x_register, y, d, db, negative, overflow, zero, carry, decimal, s, true);
}

static uint16_t last_jump_above;        // (how far above its start the last core_jump's code returned)
static uint16_t last_jump_pulled;       // (and how many bytes that return pulled: 2 for RTS, 3 for RTL)
// (more than its return pulled: the code had pulled bytes before it, its caller's return address. 'pops', what the
// function's own return would pull, is not known for every function: one called by JSL ends with RTL)
uint32_t core_left_caller(uint32_t pops) { (void)pops; return last_jump_above > last_jump_pulled; }

// a jump the core runs from an S the C gives: the return address it goes back through is on the stack already (a
// task's state jumped to by its scheduler, which pushed where the state returns to by hand), and the code may read
// it (a script that sleeps reads its caller's return address and the bytes above it: International Superstar Soccer
// Deluxe's 05865A). Nothing is pushed over it: the code runs until a return takes S above where it started with an
// address that was there when it started (not one a call the code made pushed: a state that pulls before it calls,
// whose callee's return takes S that high, International Superstar Soccer Deluxe's 04FDD6), and the C goes on from
// there as the return would
void core_jump(uint32_t address, unsigned m, unsigned x, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d,
	uint32_t db, uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal, uint32_t s,
	uint32_t back, uint32_t size)
{
	if (s == CORE_STACK)
	{
		core_call(address, m, x, a, x_register, y, d, db, negative, overflow, zero, carry, decimal, s);
		return;
	}
	Cpu *cpu = snes->cpu;
	const uint16_t kept = cpu->sp;
	core_enter(m, x, a, x_register, y, d, db, negative, overflow, zero, carry, decimal);
	const uint16_t start = (uint16_t)s;
	const uint64_t before = core_instructions;
	for (uint32_t i = 0; i < size; i++)     // (the return address the C kept in its variables)
		if (((start + 1 + i) & 0xffff) < 0x2000)
			snes->ram[(start + 1 + i) & 0xffff] = (uint8_t)(back >> (8 * i));
	enum { SEEN = 0x40 };
	uint8_t found[SEEN];                    // (the stack above S as the code finds it)
	for (unsigned i = 0; i < SEEN; i++)
		found[i] = snes->ram[(start + 1 + i) & 0x1fff];
	cpu->sp = start;
	cpu->k = (uint8_t)(running_bank(address) >> 16);
	cpu->pc = (uint16_t)address;
	for (;;)
	{
		const uint8_t opcode = snes_read(snes, ((uint32_t)cpu->k << 16) | cpu->pc);
		cpu_runOpcode(cpu);
		core_instructions++;
		test_step();
		const uint16_t above = (uint16_t)(cpu->sp - start);
		if ((opcode == 0x60 || opcode == 0x6b || opcode == 0x40) && above >= 1 && above <= SEEN)
		{
			// (the bytes the return pulled, as they were when the code started)
			const unsigned pulled = opcode == 0x60 ? 2 : opcode == 0x6b ? 3 : 4;
			bool same = above >= pulled;
			for (unsigned i = 0; same && i < pulled; i++)
				same = snes->ram[(cpu->sp - i) & 0x1fff] == found[above - 1 - i];
			if (same)
			{
				last_jump_above = above;
				last_jump_pulled = (uint16_t)pulled;
				break;
			}
		}
	}
	cpu->sp = kept;
	report_core(address, core_instructions - before);
	core_leave(address, d, db, decimal);
}

// (C written before such jumps were known has no table: weak references, null there)
extern const uint32_t snes_known_targets[] __attribute__((weak));
extern const unsigned snes_known_targets_count __attribute__((weak));

static uint32_t last_unknown_target;
uint32_t unknown_target(void) { return last_unknown_target; }

uint32_t known_target(uint32_t site, uint32_t target)
{
	const unsigned count = &snes_known_targets_count ? snes_known_targets_count : 0;
	const uint32_t wanted = canonical_address(target);
	for (unsigned i = 0; i + 1 < count; i += 2 + snes_known_targets[i + 1])
	{
		if (snes_known_targets[i] != site)
			continue;
		for (unsigned k = 0; k < snes_known_targets[i + 2 - 1]; k++)
			if (snes_known_targets[i + 2 + k] == wanted || snes_known_targets[i + 2 + k] == target)
				return snes_known_targets[i + 2 + k];
		break;
	}
	last_unknown_target = target;
	return UNKNOWN_TARGET;
}

// a table call: the routine runs from the call, S as the C has it there, its return address (the table's) on the
// stack as the call pushed it, until it leaves its own code [first, end) with the stack where it was before the
// call (an interrupt inside it runs on the core and comes back). The bytes it pushes and pulls are where the
// console's would be: work RAM below S (a stack page the check compares, a test whose S starts at $1FFF)
void core_table_call(uint32_t address, unsigned m, unsigned x, uint32_t a, uint32_t x_register, uint32_t y,
	uint32_t d, uint32_t db, uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal,
	uint32_t first, uint32_t end, uint32_t following, unsigned pushed, uint32_t s)
{
	Cpu *cpu = snes->cpu;
	const uint16_t kept = cpu->sp;      // (the board's S: stack_set)
	core_enter(m, x, a, x_register, y, d, db, negative, overflow, zero, carry, decimal);
	if (s != CORE_STACK)
		cpu->sp = (uint16_t)s;
	const uint16_t start = cpu->sp;
	const uint32_t back = following - 1;
	if (pushed == 3)
		push_byte((uint8_t)(running_bank(following) >> 16));
	push_byte((uint8_t)(back >> 8));
	push_byte((uint8_t)back);
	cpu->k = (uint8_t)(running_bank(address) >> 16);
	cpu->pc = (uint16_t)address;
	for (;;)
	{
		cpu_runOpcode(cpu);
		table_instructions++;
		test_step();
		const uint32_t at = canonical_address((uint32_t)cpu->k << 16 | cpu->pc);
		if ((at < first || at >= end) && cpu->sp == start)
			break;
	}
	if (s != CORE_STACK)
		cpu->sp = kept;
	core_leave(address, d, db, decimal);
}

uint32_t core_register(unsigned number) { return core_registers[number]; }

// (C written before threads were known has no table of their first code: weak references, null there)
extern const SnesThreadEntry snes_thread_entries[] __attribute__((weak));
extern const unsigned snes_thread_entries_count __attribute__((weak));

// threads (snes_runtime.h): each a C stack of its own (ucontext); threads[0] is the first C stack, the scheduler's
#define THREADS 32
#define THREAD_STACK (512 * 1024)
typedef struct
{
	ucontext_t context;
	void *stack;
	bool used, waiting, ended;
	uint32_t start;         // the S its switch started it with
	uint32_t token;         // the S it has where it waits: what its yield stored, which the switch that resumes it loads
	void (*run)(void);
} Thread;
static Thread threads[THREADS];
static unsigned running;                    // the thread whose code runs now
static uint32_t yield_site;
static bool switch_asked;                   // an ended thread's switch, for the first C stack to make
static uint32_t asked_token, asked_after;

static void hand_over(uint32_t a, uint32_t x_register, uint32_t y, uint32_t d, uint32_t db, uint32_t negative,
	uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal)
{
	core_registers[0] = a;
	core_registers[1] = x_register;
	core_registers[2] = y;
	core_registers[3] = d;
	core_registers[4] = db;
	core_flags[0] = negative;
	core_flags[1] = overflow;
	core_flags[2] = zero;
	core_flags[3] = carry;
	core_flags[4] = decimal;
}

static void thread_body(void)
{
	threads[running].run();
	stop_run("a thread returned from its first code", 0);
}

static void free_ended(void)
{
	for (unsigned i = 1; i < THREADS; i++)
		if (threads[i].used && threads[i].ended && i != running)
		{
			free(threads[i].stack);
			threads[i].used = false;
		}
}

// the first C stack makes the switch: start or resume, then wait for a yield (or an ended thread's switch)
static void make_switch(uint32_t token, uint32_t after)
{
	for (;;)
	{
		unsigned to = 0;
		void (*run)(void) = NULL;
		const unsigned count = &snes_thread_entries_count ? snes_thread_entries_count : 0;
		for (unsigned i = 0; i < count; i++)
			if (snes_thread_entries[i].address == after)
				run = snes_thread_entries[i].run;
		free_ended();
		if (run)
		{
			// a new thread: one started with the same S before has ended (its stack is the new one's)
			for (unsigned i = 1; i < THREADS; i++)
				if (threads[i].used && threads[i].start == token)
					threads[i].ended = true, threads[i].waiting = false;
			free_ended();
			for (to = 1; to < THREADS && threads[to].used; to++)
				;
			if (to == THREADS)
				stop_run("too many threads", after);
			Thread *thread = &threads[to];
			memset(thread, 0, sizeof *thread);
			thread->used = true;
			thread->start = token;
			thread->token = token;
			thread->run = run;
			thread->stack = malloc(THREAD_STACK);
			getcontext(&thread->context);
			thread->context.uc_stack.ss_sp = thread->stack;
			thread->context.uc_stack.ss_size = THREAD_STACK;
			thread->context.uc_link = NULL;
			makecontext(&thread->context, thread_body, 0);
		}
		else
		{
			for (to = 1; to < THREADS; to++)
				if (threads[to].used && threads[to].waiting && threads[to].token == token)
					break;
			if (to == THREADS)
				stop_run("a switch to a thread that is not waiting", after - 1);
			threads[to].waiting = false;
		}
		running = to;
		swapcontext(&threads[0].context, &threads[to].context);
		running = 0;
		if (!switch_asked)
			return;
		switch_asked = false;
		token = asked_token;
		after = asked_after;
	}
}

void thread_switch(uint32_t token, uint32_t after, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d,
	uint32_t db, uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal)
{
	hand_over(a, x_register, y, d, db, negative, overflow, zero, carry, decimal);
	if (running != 0)
	{
		// an ended thread's code: the first C stack makes its switch
		Thread *thread = &threads[running];
		thread->ended = true;
		switch_asked = true;
		asked_token = token & 0xffff;
		asked_after = after;
		swapcontext(&thread->context, &threads[0].context);
		stop_run("an ended thread went on", after);
	}
	threads[0].used = true;
	make_switch(token & 0xffff, after);
}

void thread_yield(uint32_t site, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d, uint32_t db,
	uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal, uint32_t s)
{
	if (running == 0)
		stop_run("a yield outside a thread", site);
	hand_over(a, x_register, y, d, db, negative, overflow, zero, carry, decimal);
	yield_site = site;
	Thread *thread = &threads[running];
	thread->token = s & 0xffff;
	thread->waiting = true;
	swapcontext(&thread->context, &threads[0].context);
}

uint32_t thread_token(void) { return threads[running].token; }
uint32_t thread_site(void) { return yield_site; }

// ---- the per-function test (snesref --diff) ----

void machine_test_begin(void *escape, uint64_t budget)
{
	test_escape = (jmp_buf *)escape;
	test_budget = budget;
}

void machine_test_end(void) { test_escape = NULL; }

void machine_test_runtime(uint32_t saved[2], bool save)
{
	if (save)
	{
		saved[0] = (uint32_t)pending;
		saved[1] = was_frames;
	}
	else
	{
		pending = (int)saved[0];
		was_frames = saved[1];
	}
}

// the function at 'address' on the core, from the CPU as it is (its registers set by the caller), until its RTS or
// RTL comes back: like core_call, but the CPU's registers are all the caller's and D, DB and the decimal flag may
// change
void machine_test_core(uint32_t address)
{
	Cpu *cpu = snes->cpu;
	const uint16_t start = cpu->sp;
	const uint8_t bank = (uint8_t)(address >> 16);
	push_byte(bank);
	push_byte(0xff);
	push_byte(0xfe);
	cpu->k = bank;
	cpu->pc = (uint16_t)address;
	for (;;)
	{
		cpu_runOpcode(cpu);
		test_step();
		if (cpu->pc == 0xffff && cpu->k == bank && (cpu->sp == start || cpu->sp == (uint16_t)(start - 1)))
			break;
	}
	cpu->sp = start;
}
uint32_t core_flag(unsigned number) { return core_flags[number]; }

#endif

// ---- the machine (snes_machine.h) ----

bool machine_load(const uint8_t *data, size_t size)
{
	free(rom_copy);
	rom_copy = malloc(size);
	memcpy(rom_copy, data, size);
	if (!snes)
		snes = snes_init();
	if (!snes_loadRom(snes, rom_copy, (int)size))
		return false;
	// (a game made for the fast ROM, its header's map mode says: its code runs in banks $80-$FF)
	const size_t header = (snes->cart->type == 2 ? 0xffc0 : 0x7fc0) + (size % 0x8000 == 0x200 ? 0x200 : 0);
	code_banks = header + 0x15 < size && (rom_copy[header + 0x15] & 0x10) ? 0x800000 : 0;
	return true;
}

void machine_set_host(const MachineHost *given) { host = *given; }

#ifndef SNES_BOARD_ONLY
void machine_run_readable(void)
{
	if (!inside_bits && snes_leaders_count)
	{
		// the game's own table (leaders.c), unless a file was given (machine_load_leaders)
		leader_bits = calloc(1 << 21, 1);
		inside_bits = calloc(1 << 21, 1);
		for (unsigned i = 0; i < snes_leaders_count; i++)
		{
			const uint32_t address = (snes_leaders[i] >> 1) & 0xffffff;
			inside_bits[address >> 3] |= (uint8_t)(1 << (address & 7));
			if (snes_leaders[i] & 1)
				leader_bits[address >> 3] |= (uint8_t)(1 << (address & 7));
		}
		snes->cpu->mayInterrupt = may_interrupt;
	}
	machine_lazy_core();            // (for the code the core still runs)
	snes_work_ram = snes->ram;
	was_vblank = snes->inVblank;
	was_frames = snes->frames;
	cpu_runOpcode(snes->cpu);       // the reset's own cycles (LakeSnes: resetWanted)
	game_reset();
	stop_run("the reset function returned", 0);
}
#endif

void machine_set_buttons(int pad, uint16_t buttons)
{
	for (int button = 0; button < MACHINE_BUTTONS; button++)
		snes_setButtonState(snes, pad, button, (buttons >> button) & 1);
}

void machine_picture(uint8_t *pixels) { snes_setPixels(snes, pixels); }
void machine_sound(int16_t *stereo, int samples) { snes_setSamples(snes, stereo, samples); }

size_t machine_battery(uint8_t *data)
{
	if (!data)
		return snes->cart->ram ? snes->cart->ramSize : 0;
	return (size_t)snes_saveBattery(snes, data);
}

bool machine_load_battery(const uint8_t *data, size_t size)
{
	return snes_loadBattery(snes, (uint8_t *)data, (int)size);
}

void machine_counts(uint64_t *blocks, uint64_t *core, uint64_t *table)
{
	*blocks = c_blocks;
	*core = core_instructions;
	*table = table_instructions;
}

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

void machine_hashes(uint64_t hashes[6], long blank_low, long blank_high)
{
	static uint8_t pixels[MACHINE_WIDTH * MACHINE_HEIGHT * 4], ram[sizeof(snes->ram)];
	static int16_t samples[534 * 2];
	snes_setPixels(snes, pixels);
	snes_setSamples(snes, samples, 534);
	memcpy(ram, snes->ram, sizeof(ram));
	if (blank_low >= 0)
		memset(ram + blank_low, 0, (size_t)(blank_high - blank_low + 1));
	hashes[0] = fnv(ram, sizeof(ram));
	hashes[1] = fnv(snes->ppu->vram, sizeof(snes->ppu->vram));
	hashes[2] = fnv(snes->ppu->cgram, sizeof(snes->ppu->cgram));
	hashes[3] = fnv(snes->ppu->oam, sizeof(snes->ppu->oam));
	hashes[4] = fnv(pixels, sizeof(pixels));
	hashes[5] = fnv(samples, sizeof(samples));
}

struct Snes *machine_snes(void) { return snes; }
uint64_t machine_cycles(void) { return snes->cycles + (uint64_t)(int64_t)pending; }
void machine_stack_range(unsigned *low, unsigned *high)
{
	*low = s_low;
	*high = s_high;
}
