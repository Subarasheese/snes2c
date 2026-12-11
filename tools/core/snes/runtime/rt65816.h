/**
 *    Name:        rt65816.h
 *    Description: what the C translated from 65816 code calls: the bus cycles, the interrupt check and the
 *                 arithmetic helpers, on LakeSnes's CPU state (snes/reference/lakesnes/cpu.h)
 *
 *    The translated C (snes/translate_65816.py) keeps the CPU's registers and flags in LakeSnes's Cpu, and makes
 *    every bus cycle through the same callbacks the core uses, so the board (memory map, PPU, DMA, sound) advances
 *    exactly as when the core runs the game. The helpers are LakeSnes's cpu_adc and cpu_sbc (w65816/interpreter.py
 *    has the same in Python).
 */
#ifndef RT65816_H
#define RT65816_H

#include <stdbool.h>
#include <stdint.h>

#include "cpu.h"

static inline uint32_t rt_read(Cpu *cpu, uint32_t address)
{
	return cpu->read(cpu->mem, address & 0xffffff);
}

static inline void rt_write(Cpu *cpu, uint32_t address, uint32_t value)
{
	cpu->write(cpu->mem, address & 0xffffff, (uint8_t)value);
}

static inline void rt_fetch(Cpu *cpu, uint32_t address)
{
	(void)cpu->read(cpu->mem, address);
}

static inline void rt_idle(Cpu *cpu)
{
	cpu->idle(cpu->mem, false);
}

// cpu_checkInt, with its hook: true means the lines are not sampled here (interrupts only at block starts)
static inline void rt_check_int(Cpu *cpu)
{
	if (cpu->onCheckInt && cpu->onCheckInt(cpu->mem))
		return;
	cpu->intWanted = cpu->nmiWanted || (cpu->irqWanted && !cpu->i);
}

// The second cycle of a 2-cycle implied instruction (cpu_adrImp)
static inline void rt_implied(Cpu *cpu, uint32_t next)
{
	rt_check_int(cpu);
	if (cpu->intWanted)
		(void)cpu->read(cpu->mem, next);
	else
		rt_idle(cpu);
}

// cpu_adc and cpu_sbc: result, carry, overflow
typedef struct
{
	uint32_t result, carry, overflow;
} rt_sum;

static inline rt_sum rt_adc(uint32_t a, uint32_t value, uint32_t carry, uint32_t decimal, int bits)
{
	int result;
	rt_sum out;
	if (bits == 8)
	{
		if (decimal)
		{
			result = (a & 0xf) + (value & 0xf) + carry;
			if (result > 0x9) result = ((result + 0x6) & 0xf) + 0x10;
			result = (a & 0xf0) + (value & 0xf0) + result;
		}
		else
			result = (a & 0xff) + value + carry;
		out.overflow = (a & 0x80) == (value & 0x80) && (value & 0x80) != (result & 0x80);
		if (decimal && result > 0x9f) result += 0x60;
		out.carry = result > 0xff;
		out.result = result & 0xff;
		return out;
	}
	if (decimal)
	{
		result = (a & 0xf) + (value & 0xf) + carry;
		if (result > 0x9) result = ((result + 0x6) & 0xf) + 0x10;
		result = (a & 0xf0) + (value & 0xf0) + result;
		if (result > 0x9f) result = ((result + 0x60) & 0xff) + 0x100;
		result = (a & 0xf00) + (value & 0xf00) + result;
		if (result > 0x9ff) result = ((result + 0x600) & 0xfff) + 0x1000;
		result = (a & 0xf000) + (value & 0xf000) + result;
	}
	else
		result = a + value + carry;
	out.overflow = (a & 0x8000) == (value & 0x8000) && (value & 0x8000) != (result & 0x8000);
	if (decimal && result > 0x9fff) result += 0x6000;
	out.carry = result > 0xffff;
	out.result = result & 0xffff;
	return out;
}

static inline rt_sum rt_sbc(uint32_t a, uint32_t value, uint32_t carry, uint32_t decimal, int bits)
{
	int result;
	rt_sum out;
	if (bits == 8)
	{
		value ^= 0xff;
		if (decimal)
		{
			result = (a & 0xf) + (value & 0xf) + carry;
			if (result < 0x10) result = (result - 0x6) & ((result - 0x6 < 0) ? 0xf : 0x1f);
			result = (a & 0xf0) + (value & 0xf0) + result;
		}
		else
			result = (a & 0xff) + value + carry;
		out.overflow = (a & 0x80) == (value & 0x80) && (value & 0x80) != (result & 0x80);
		if (decimal && result < 0x100) result -= 0x60;
		out.carry = result > 0xff;
		out.result = result & 0xff;
		return out;
	}
	value ^= 0xffff;
	if (decimal)
	{
		result = (a & 0xf) + (value & 0xf) + carry;
		if (result < 0x10) result = (result - 0x6) & ((result - 0x6 < 0) ? 0xf : 0x1f);
		result = (a & 0xf0) + (value & 0xf0) + result;
		if (result < 0x100) result = (result - 0x60) & ((result - 0x60 < 0) ? 0xff : 0x1ff);
		result = (a & 0xf00) + (value & 0xf00) + result;
		if (result < 0x1000) result = (result - 0x600) & ((result - 0x600 < 0) ? 0xfff : 0x1fff);
		result = (a & 0xf000) + (value & 0xf000) + result;
	}
	else
		result = a + value + carry;
	out.overflow = (a & 0x8000) == (value & 0x8000) && (value & 0x8000) != (result & 0x8000);
	if (decimal && result < 0x10000) result -= 0x6000;
	out.carry = result > 0xffff;
	out.result = result & 0xffff;
	return out;
}

#define RT_HELPER(name, op, bits) \
	static inline uint32_t name(uint32_t a, uint32_t v, uint32_t c, uint32_t d) { return op(a, v, c, d, bits).result; } \
	static inline uint32_t name##_c(uint32_t a, uint32_t v, uint32_t c, uint32_t d) { return op(a, v, c, d, bits).carry; } \
	static inline uint32_t name##_v(uint32_t a, uint32_t v, uint32_t c, uint32_t d) { return op(a, v, c, d, bits).overflow; }
RT_HELPER(rt_adc8, rt_adc, 8)
RT_HELPER(rt_adc16, rt_adc, 16)
RT_HELPER(rt_sbc8, rt_sbc, 8)
RT_HELPER(rt_sbc16, rt_sbc, 16)
#undef RT_HELPER

// One translated instruction, and the table of them the translator writes: sorted by key,
// (24-bit address << 3) | M << 2 | X << 1 | E
typedef void (*rt_instruction)(Cpu *cpu);
typedef struct
{
	uint32_t key;
	rt_instruction run;
} rt_entry;

#endif
