/**
 *    Name:        emu.h
 *    Description: minimal stand-in for MAME's emu.h, enough to build MAME's 65C816 disassembler (g65816ds.cpp)
 *                 alone
 *
 *    The data buffer is one 64 KB bank of the CPU's 24-bit space, little endian: an address keeps only its low
 *    16 bits when it reads the image, so an instruction at the end of a bank reads its operands from the
 *    start of the same bank, as the 65816 fetches them (its program counter wraps within the program bank).
 *    A place past the image's end reads FF.
 */
#pragma once

#include <cstdint>
#include <cstdio>
#include <ostream>
#include <string>

using u8 = uint8_t;
using u16 = uint16_t;
using u32 = uint32_t;
using s8 = int8_t;
using s16 = int16_t;
using s32 = int32_t;
using offs_t = uint32_t;

namespace util {

template <typename T>
T format_argument(T value)
{
	return value;
}

inline const char *format_argument(const std::string &value)
{
	return value.c_str();
}

template <typename... Args>
std::string string_format(const char *format, Args... args)
{
	char buffer[512];
	std::snprintf(buffer, sizeof(buffer), format, format_argument(args)...);
	return buffer;
}

template <typename... Args>
void stream_format(std::ostream &stream, const char *format, Args... args)
{
	stream << string_format(format, args...);
}

class disasm_interface
{
public:
	enum : u32
	{
		PAGED = 0x00000020,
		LENGTHMASK = 0x0000ffff,
		STEP_COND = 0x10000000,
		STEP_OVER = 0x20000000,
		STEP_OUT = 0x40000000,
		SUPPORTED = 0x80000000
	};

	class data_buffer
	{
	public:
		data_buffer(const u8 *data, u32 size) : m_data(data), m_size(size) {}
		u8 r8(offs_t address) const { address &= 0xffff; return address < m_size ? m_data[address] : 0xff; }
		u16 r16(offs_t address) const { return u16(r8(address) | (r8(address + 1) << 8)); }
		u32 r32(offs_t address) const { return u32(r16(address)) | (u32(r16(address + 2)) << 16); }

	private:
		const u8 *m_data;
		u32 m_size;
	};

	virtual ~disasm_interface() = default;
	virtual u32 opcode_alignment() const = 0;
	virtual u32 interface_flags() const { return 0; }
	virtual u32 page_address_bits() const { return 0; }
	virtual offs_t disassemble(std::ostream &stream, offs_t pc, const data_buffer &opcodes, const data_buffer &params) = 0;
};

} // namespace util
