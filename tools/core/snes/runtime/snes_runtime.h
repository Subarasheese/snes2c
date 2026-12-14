/*
 * snes_runtime.h: what a SNES game's readable C (tools/core/snes/decompile_65816.py) runs on.
 *
 * The console's memory stays the console's: work RAM is the 128 KB LakeSnes keeps (RAM8, RAM16: lvalues over its
 * bytes, so the state compares byte for byte with the reference), the ROM is the cartridge's (rom()), and the
 * registers go through the bus (snes_read8, snes_write8), which catches the board up first.
 *
 * The timing is the reference's with --leaders --lazy (snesref): the CPU's cycles accumulate (cycles, fetch_cycles,
 * rom_cycles, access_cycles), the board runs them where a block of the timing model starts (snes_block, which
 * also takes a pending interrupt: its handler runs as a call of its C) and before an access to its registers.
 */
#ifndef SNES_RUNTIME_H
#define SNES_RUNTIME_H

#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

/* the console, as the runtime keeps it (snesref.c built with SNES_READABLE) */
extern uint8_t *snes_work_ram;              /* 128 KB: $7E0000-$7FFFFF */
const uint8_t *rom(uint32_t address);       /* the ROM at a canonical address (w65816/cartridge.py) */
static inline uint8_t *ram(uint32_t address) { return snes_work_ram + ((address - 0x7E0000u) & 0x1FFFFu); }

/* a call that is the function's last act and goes round between functions (the scheduler's loop over its
   tasks): a jump, whatever the compiler's options, so the loop takes no stack */
#define tail_call(call) __attribute__((musttail)) return call
#define RAM8(address) (*(uint8_t *)ram(address))
#define RAM16(address) (*(uint16_t *)ram(address))
/* a part of a wider variable (the writer's AS8(x): its first byte, AT8(x, 1): its second), as a place to read or
   write: the SNES is little-endian, as the hosts the runtime builds on are */
#define AS8(variable) (*(uint8_t *)&(variable))
#define AT8(variable, offset) (((uint8_t *)&(variable))[offset])
#define AS16(variable) (*(uint16_t *)&(variable))
#define AT16(variable, offset) (*(uint16_t *)((uint8_t *)&(variable) + (offset)))
#define ROM8(address) (*(const uint8_t *)rom(address))
#define ROM16(address) (*(const uint16_t *)rom(address))

/* the bus: the board's registers and any address the C cannot know. They take no time of their own (the timing
 * effects before them gave it): a register's access catches the board up first. */
uint8_t snes_read8(uint32_t address);
void snes_write8(uint32_t address, uint8_t value);
static inline uint16_t snes_read16(uint32_t address)
{
	uint8_t low = snes_read8(address);
	return (uint16_t)(low | snes_read8(address + 1) << 8);
}
static inline void snes_write16(uint32_t address, uint16_t value)
{
	snes_write8(address, (uint8_t)value);
	snes_write8(address + 1, (uint8_t)(value >> 8));
}

/* the timing model */
/* A block starts at 'address': the board catches up, a pending interrupt is taken (its handler's C runs), then the
 * CPU spends 'cycles' master cycles, what the code up to the next point the board may run costs whatever happens
 * (w65816/timing.py). Each such point (a call, an access to the board's registers) is followed by cycles(n) for
 * the code after it; what depends on the values is cycles_if(condition, n) where it happens. */
void snes_block(uint32_t address, unsigned cycles);
void cycles(unsigned count);
static inline void cycles_if(unsigned condition, unsigned count)
{
	if (condition)
		cycles(count);
}
static inline void branch_taken(void) { cycles(6); }     /* a branch taken: its idle cycle */
/* a branch's condition, which pays the branch's taken cost when it holds: if (taken(x == 0)) is BEQ taken */
static inline unsigned taken(unsigned condition) { if (condition) cycles(6); return condition; }
void access_cycles(uint32_t address);       /* an access whose region only the running code knows */
/* an access with its time (access_cycles, then the access: the time as the CPU spends it on that address), and
   one through the direct page with its cost too (a direct page whose low byte is not 0: one more cycle) */
static inline uint8_t bus_read8(uint32_t address) { access_cycles(address); return snes_read8(address); }
static inline void bus_write8(uint32_t address, uint8_t value) { access_cycles(address); snes_write8(address, value); }
static inline uint8_t direct_read8(uint32_t d, uint32_t offset)
{
	cycles_if((d & 0xFFu) != 0u, 6);
	return bus_read8((d + offset) & 0xFFFFu);
}
static inline void direct_write8(uint32_t d, uint32_t offset, uint8_t value)
{
	cycles_if((d & 0xFFu) != 0u, 6);
	bus_write8((d + offset) & 0xFFFFu, value);
}
/* a value of 16 or 24 bits the CPU reads or writes a byte at a time, the bytes' accesses as the CPU makes them
 * (w65816/words.py), each with its time: direct_* at D + offset, the direct page's cost first; page_* the same
 * without it; bus_* at an address of 24 bits; bank0_* at one that wraps at 16 bits. A read-modify-write writes
 * the high byte first (*_high_first). */
static inline uint16_t direct_read16(uint32_t d, uint32_t offset)
{
	uint8_t low = direct_read8(d, offset);
	return (uint16_t)(low | bus_read8((d + offset + 1u) & 0xFFFFu) << 8);
}
static inline uint16_t page_read16(uint32_t d, uint32_t offset)
{
	uint8_t low = bus_read8((d + offset) & 0xFFFFu);
	return (uint16_t)(low | bus_read8((d + offset + 1u) & 0xFFFFu) << 8);
}
static inline uint32_t direct_read24(uint32_t d, uint32_t offset)
{
	uint16_t low = direct_read16(d, offset);
	return low | (uint32_t)bus_read8((d + offset + 2u) & 0xFFFFu) << 16;
}
static inline uint32_t page_read24(uint32_t d, uint32_t offset)
{
	uint16_t low = page_read16(d, offset);
	return low | (uint32_t)bus_read8((d + offset + 2u) & 0xFFFFu) << 16;
}
static inline uint16_t bus_read16(uint32_t address)
{
	uint8_t low = bus_read8(address);
	return (uint16_t)(low | bus_read8((address + 1u) & 0xFFFFFFu) << 8);
}
static inline uint32_t bus_read24(uint32_t address)
{
	uint16_t low = bus_read16(address);
	return low | (uint32_t)bus_read8((address + 2u) & 0xFFFFFFu) << 16;
}
static inline uint16_t bank0_read16(uint32_t address)
{
	uint8_t low = bus_read8(address);
	return (uint16_t)(low | bus_read8((address + 1u) & 0xFFFFu) << 8);
}
static inline uint32_t bank0_read24(uint32_t address)
{
	uint16_t low = bank0_read16(address);
	return low | (uint32_t)bus_read8((address + 2u) & 0xFFFFu) << 16;
}
static inline void direct_write16(uint32_t d, uint32_t offset, uint16_t value)
{
	direct_write8(d, offset, (uint8_t)value);
	bus_write8((d + offset + 1u) & 0xFFFFu, (uint8_t)(value >> 8));
}
static inline void page_write16(uint32_t d, uint32_t offset, uint16_t value)
{
	bus_write8((d + offset) & 0xFFFFu, (uint8_t)value);
	bus_write8((d + offset + 1u) & 0xFFFFu, (uint8_t)(value >> 8));
}
static inline void bus_write16(uint32_t address, uint16_t value)
{
	bus_write8(address, (uint8_t)value);
	bus_write8((address + 1u) & 0xFFFFFFu, (uint8_t)(value >> 8));
}
static inline void bank0_write16(uint32_t address, uint16_t value)
{
	bus_write8(address, (uint8_t)value);
	bus_write8((address + 1u) & 0xFFFFu, (uint8_t)(value >> 8));
}
static inline void direct_write16_high_first(uint32_t d, uint32_t offset, uint16_t value)
{
	direct_write8(d, offset + 1u, (uint8_t)(value >> 8));
	bus_write8((d + offset) & 0xFFFFu, (uint8_t)value);
}
static inline void page_write16_high_first(uint32_t d, uint32_t offset, uint16_t value)
{
	bus_write8((d + offset + 1u) & 0xFFFFu, (uint8_t)(value >> 8));
	bus_write8((d + offset) & 0xFFFFu, (uint8_t)value);
}
static inline void bus_write16_high_first(uint32_t address, uint16_t value)
{
	bus_write8((address + 1u) & 0xFFFFFFu, (uint8_t)(value >> 8));
	bus_write8(address, (uint8_t)value);
}
static inline void bank0_write16_high_first(uint32_t address, uint16_t value)
{
	bus_write8((address + 1u) & 0xFFFFu, (uint8_t)(value >> 8));
	bus_write8(address, (uint8_t)value);
}
unsigned fast_reads(unsigned reads);        /* reads of the ROM's fast banks ($80-$FF): 6 or 8 cycles each, by $420D */

/* the CPU's state the C does not keep in variables */
bool interrupts_disabled(void);
void set_interrupts_disabled(unsigned disabled);
/* the overflow flag V, one for all the code as the CPU keeps it (w65816/flags.py: overflow_global) */
bool overflow_flag(void);
void set_overflow_flag(unsigned set);
unsigned accumulator_b(void);           // B, A's high byte: one for all the C (w65816/flags.py accumulator_b_global)
void set_accumulator_b(unsigned value);
unsigned width_flags(void);                 /* M x 2 + X, where code returns with them set either way */
void set_widths(unsigned widths);           /* a function such code calls says which, before it returns */
extern const uint32_t snes_block_widths[];  /* address << 2 | M x 2 + X of each block (vectors.c), sorted */
extern const unsigned snes_block_widths_count;
extern const uint32_t snes_leaders[];        /* address << 1 | 1 where a block starts, 0 inside one (leaders.c) */
extern const unsigned snes_leaders_count;
unsigned accumulator_8bit(void);
unsigned index_8bit(void);
unsigned emulation_mode(void);
void native_mode(void);
/* code the C does not hold (code in RAM, a function the decompiler refuses): the core runs it from the registers
 * and flags given (A X Y D DB, then N V Z C D) and S (the C's stack_pointer, as the code starts: past the return
 * address its call pushed; CORE_STACK, the core's own, where a thread starts), until it returns; A, X, Y and the
 * flags are then the core's */
#define CORE_STACK 0x10000u
/* S where the C sets it (TCS, TXS): the board keeps it, and with it the S an interrupt handler's C starts with,
 * interrupt_stack(): the interrupted code's less the 4 bytes the interrupt pushed (K, PC, P), so that code the core
 * runs from the handler pushes where the console's would */
void stack_set(uint32_t s);
uint32_t interrupt_stack(void);
void core_call(uint32_t address, unsigned m, unsigned x, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d,
	uint32_t db, uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal, uint32_t s);
/* a table call's routine (Super Mario World's ExecutePtr): the core runs it from the call, S 's' (the C's
 * stack_pointer at the call), the return address 'following' - 1 pushed as the call pushed it ('pushed' bytes),
 * until it leaves its code [first, end) */
void core_table_call(uint32_t address, unsigned m, unsigned x, uint32_t a, uint32_t x_register, uint32_t y,
	uint32_t d, uint32_t db, uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal,
	uint32_t first, uint32_t end, uint32_t following, unsigned pushed, uint32_t s);
uint32_t core_register(unsigned number);    /* 0 A, 1 X, 2 Y, 3 D, 4 DB (DB: what code in work RAM left) */
uint32_t core_flag(unsigned number);        /* 0 N, 1 V, 2 Z, 3 C, 4 D */
void not_decompiled(uint32_t address);      /* a function the C could not be written for: stops */
/* what the data bus holds before an operation reads an operand outside work RAM and the ROM (the operand's last
 * byte, which the CPU fetched last): what a read of nothing (the open bus) gives, and parts of some registers */
void open_bus(uint8_t value);
/* where the C sums a stack address (S copied to A or X, or made the direct page) as binary and nothing proves the
 * decimal flag clear there: stops if it is set (the code at 'address' would have summed in decimal) */
void binary_stack_sum(uint32_t decimal, uint32_t address);
void invalid_jump(uint32_t target);         /* an index past a table (the C written with --checks): stops */
void invalid_flags(uint32_t target);        /* a call with widths its code cannot run with: stops */
void wait_for_interrupt(void);
void stop(void);
void software_interrupt_brk(uint32_t address);
void software_interrupt_cop(uint32_t address);
uint32_t table_target(uint32_t routine, unsigned index);    /* a table call the decompiler cannot number: stops */

/* threads: a cooperative scheduler in the game (w65816/analysis.py), whose threads each have a stack of their own,
 * which the scheduler switches between (LDA slot, TCS). In the C each thread runs in a C stack of its own, and the
 * S its slot holds names it: the C keeps S's value where a yield reads it (stack_pointer), so the slot holds what it
 * holds on the console. thread_switch, the scheduler's TCS: when 'after' (the code after it) is a thread's first
 * code (snes_thread_entries), a new thread starts there with the registers given (A X Y D DB, then N V Z C D:
 * core_register and core_flag hand them over) and 'token', the S it is given (thread_token(), its stack_pointer);
 * else the thread waiting with S 'token' goes on. thread_switch comes back when a thread yields: thread_site() is the
 * yield's address, core_register and core_flag the registers it had. thread_yield, a thread's yield (its TSC stored
 * to its slot), with the S 's' it stores: it waits until a switch with that S resumes it. A thread whose code goes on
 * into the scheduler's (it has ended) and comes to a switch hands that switch to the first C stack, and stops. */
/* a jump through a pointer the game keeps in work RAM, whose targets the ROM does not all show: known_target gives
 * 'target' where it is one the C has a case for at the jump 'site' (snes_known_targets, vectors.c: site, count, the
 * targets; again for each site), else UNKNOWN_TARGET, the switch's case that runs it on the core: core_jump with
 * unknown_target(), the target itself, until a return takes S above 's'. 'back', the return address the code finds
 * above 's' ('size' bytes, none for 0): the core writes it there. */
/* core_call for code that sets D and leaves it so: the C takes the D it left (core_register(3)) */
void core_call_d(uint32_t address, unsigned m, unsigned x, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d,
	uint32_t db, uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal, uint32_t s);
#define UNKNOWN_TARGET 0xFFFFFFFFu
/* whether the last core_jump's code went back past the function it stood for the return of: its last return took S
 * further above where it started than that return pulled (it pulled its caller's return address before) */
uint32_t core_left_caller(uint32_t pops);
uint32_t known_target(uint32_t site, uint32_t target);
uint32_t unknown_target(void);
void core_jump(uint32_t address, unsigned m, unsigned x, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d,
	uint32_t db, uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal, uint32_t s,
	uint32_t back, uint32_t size);
extern const uint32_t snes_known_targets[];
extern const unsigned snes_known_targets_count;

/* where the code has S in a table it fills with pushes (decompiler/stack.py MOVED): before each block there, S and
 * the registers as the console has them. An interrupt at that block then runs on the core from them, so that what
 * it and its handler push land in the table as on the console; stack_set (S given back) ends it. */
void core_interrupt_state(uint32_t a, uint32_t x_register, uint32_t y, uint32_t d, uint32_t db, uint32_t negative,
	uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal, uint32_t s);
void thread_switch(uint32_t token, uint32_t after, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d,
	uint32_t db, uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal);
void thread_yield(uint32_t site, uint32_t a, uint32_t x_register, uint32_t y, uint32_t d, uint32_t db,
	uint32_t negative, uint32_t overflow, uint32_t zero, uint32_t carry, uint32_t decimal, uint32_t s);
uint32_t thread_token(void);
uint32_t thread_site(void);
typedef struct
{
	uint32_t address;       /* the code after a switch's TCS that starts a thread */
	void (*run)(void);      /* its function, from the registers the switch hands over */
} SnesThreadEntry;
extern const SnesThreadEntry snes_thread_entries[];      /* vectors.c */
extern const unsigned snes_thread_entries_count;

/* the game's C the runtime calls: the reset and the interrupts' handlers (vectors.c) */
void game_reset(void);
void game_nmi(void);
void game_irq(void);

/* ADC and SBC as the reference's core computes them (binary and decimal): rt65816.h */
#include "rt65816.h"

#endif
