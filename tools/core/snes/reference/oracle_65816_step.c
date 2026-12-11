/**
 *    Name:        oracle_65816_step.c
 *    Description: runs one instruction at a time on LakeSnes's 65816 core (lakesnes/cpu.c) from given states, and
 *                 writes what it leaves and the memory accesses it makes: the half of the lift's check
 *                 (compare_65816_lift.py) that is the reference
 *
 *    Input, one case per line:  SEED A X Y S D DB PB PC P E LINES N ADDRESS:BYTE ...
 *      (hexadecimal; P the status register; E 0 or 1; LINES bit 0 NMI pending, bit 1 IRQ line held; then N bytes
 *      the memory holds before the instruction, the instruction's own among them)
 *    Output, one line per case: A X Y S D DB PB PC P E WAITING STOPPED INT_WANTED, then every bus cycle in order:
 *      R:ADDRESS:BYTE, W:ADDRESS:BYTE, I (idle), K (the interrupt lines sampled: Cpu.onCheckInt, a hook of this
 *      project's copy of LakeSnes)
 *    Memory nothing wrote holds pattern(SEED, address), as w65816/interpreter.py computes it.
 */
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "cpu.h"

#define MAX_WRITTEN 64
#define MAX_ACCESSES 256

static uint64_t seed;
static uint32_t written_address[MAX_WRITTEN];
static uint8_t written_value[MAX_WRITTEN];
static int written_count;
static char accesses[MAX_ACCESSES * 16];
static size_t accesses_length;

static uint8_t pattern(uint64_t s, uint32_t address)
{
	uint64_t z = s * 0x9E3779B97F4A7C15ull + (uint64_t)address * 0xBF58476D1CE4E5B9ull + 0x94D049BB133111EBull;
	z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9ull;
	z = (z ^ (z >> 27)) * 0x94D049BB133111EBull;
	return (uint8_t)(z ^ (z >> 31));
}

static int find(uint32_t address)
{
	for (int i = written_count - 1; i >= 0; i--)
		if (written_address[i] == address)
			return i;
	return -1;
}

static void note(char kind, uint32_t address, uint8_t value)
{
	if (accesses_length + 16 < sizeof(accesses))
		accesses_length += (size_t)snprintf(accesses + accesses_length, sizeof(accesses) - accesses_length,
			" %c:%06X:%02X", kind, address, value);
}

static uint8_t bus_read(void *mem, uint32_t address)
{
	(void)mem;
	address &= 0xffffff;
	const int i = find(address);
	const uint8_t value = i >= 0 ? written_value[i] : pattern(seed, address);
	note('R', address, value);
	return value;
}

static void bus_write(void *mem, uint32_t address, uint8_t value)
{
	(void)mem;
	address &= 0xffffff;
	note('W', address, value);
	const int i = find(address);
	if (i >= 0)
		written_value[i] = value;
	else if (written_count < MAX_WRITTEN)
	{
		written_address[written_count] = address;
		written_value[written_count++] = value;
	}
}

static void mark(const char *text)
{
	if (accesses_length + 4 < sizeof(accesses))
		accesses_length += (size_t)snprintf(accesses + accesses_length, sizeof(accesses) - accesses_length, " %s",
			text);
}

static void bus_idle(void *mem, bool waiting)
{
	(void)mem;
	(void)waiting;
	mark("I");
}

static bool on_check_int(void *mem)
{
	(void)mem;
	mark("K");
	return false;
}

int main(void)
{
	Cpu *cpu = cpu_init(NULL, bus_read, bus_write, bus_idle);
	cpu->onCheckInt = on_check_int;
	char line[4096];
	while (fgets(line, sizeof(line), stdin))
	{
		unsigned long long s;
		unsigned a, x, y, sp, d, db, pb, pc, p, e, lines, n;
		int used = 0;
		if (sscanf(line, "%llx %x %x %x %x %x %x %x %x %x %x %x %x%n", &s, &a, &x, &y, &sp, &d, &db, &pb, &pc, &p,
			&e, &lines, &n, &used) != 13)
			continue;
		seed = s;
		written_count = 0;
		char *rest = line + used;
		for (unsigned i = 0; i < n && written_count < MAX_WRITTEN; i++)
		{
			unsigned address, value;
			int more = 0;
			if (sscanf(rest, " %x:%x%n", &address, &value, &more) != 2)
				break;
			rest += more;
			written_address[written_count] = address & 0xffffff;
			written_value[written_count++] = (uint8_t)value;
		}
		cpu->a = (uint16_t)a;
		cpu->x = (uint16_t)x;
		cpu->y = (uint16_t)y;
		cpu->sp = (uint16_t)sp;
		cpu->dp = (uint16_t)d;
		cpu->db = (uint8_t)db;
		cpu->k = (uint8_t)pb;
		cpu->pc = (uint16_t)pc;
		cpu->n = p & 0x80;
		cpu->v = p & 0x40;
		cpu->mf = p & 0x20;
		cpu->xf = p & 0x10;
		cpu->d = p & 0x08;
		cpu->i = p & 0x04;
		cpu->z = p & 0x02;
		cpu->c = p & 0x01;
		cpu->e = e != 0;
		cpu->waiting = cpu->stopped = false;
		cpu->nmiWanted = lines & 1;
		cpu->irqWanted = (lines >> 1) & 1;
		cpu->intWanted = cpu->resetWanted = false;
		accesses_length = 0;
		accesses[0] = 0;

		cpu_runOpcode(cpu);

		const unsigned flags = (cpu->n << 7) | (cpu->v << 6) | (cpu->mf << 5) | (cpu->xf << 4) | (cpu->d << 3) |
			(cpu->i << 2) | (cpu->z << 1) | cpu->c;
		printf("%04X %04X %04X %04X %04X %02X %02X %04X %02X %d %d %d %d%s\n", cpu->a, cpu->x, cpu->y, cpu->sp,
			cpu->dp, cpu->db, cpu->k, cpu->pc, flags, cpu->e, cpu->waiting, cpu->stopped, cpu->intWanted, accesses);
	}
	cpu_free(cpu);
	return 0;
}
