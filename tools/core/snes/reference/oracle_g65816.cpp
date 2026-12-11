/**
 *    Name:        oracle_g65816.cpp
 *    Description: runs MAME's own 65C816 disassembler over one 64 KB bank, one line per address
 *
 *    Usage: oracle_g65816 <bank.bin> <bank> <first> <end> <m> <x> <output.txt>
 *    The image is one bank of the CPU's space as the CPU sees it (64 KB from $xx0000); <bank> is its number,
 *    which the relative targets print. <m> and <x> are the status register's M and X bits (1: 8-bit
 *    accumulator, 8-bit index registers), which decide how long an immediate is. Output: "BBAAAA LEN TEXT"
 *    for every address from <first> to <end> (16-bit, end excluded).
 */
#include "emu.h"
#include "g65816ds.h"

#include <cstdlib>
#include <fstream>
#include <sstream>
#include <vector>

namespace {

class flags : public g65816_disassembler::config
{
public:
	flags(bool m, bool x) : m_m(m), m_x(x) {}
	bool get_m_flag() const override { return m_m; }
	bool get_x_flag() const override { return m_x; }

private:
	bool m_m;
	bool m_x;
};

} // namespace

int main(int argc, char **argv)
{
	if (argc != 8)
	{
		std::fprintf(stderr, "Usage: oracle_g65816 <bank.bin> <bank> <first> <end> <m> <x> <output.txt>\n");
		return 1;
	}

	std::ifstream input(argv[1], std::ios::binary);
	std::vector<u8> image((std::istreambuf_iterator<char>(input)), std::istreambuf_iterator<char>());
	if (image.empty())
	{
		std::fprintf(stderr, "The image is empty\n");
		return 1;
	}

	const u32 bank = u32(std::strtoul(argv[2], nullptr, 0)) & 0xff;
	const u32 first = u32(std::strtoul(argv[3], nullptr, 0));
	const u32 end = u32(std::strtoul(argv[4], nullptr, 0));
	const flags status(std::atoi(argv[5]) != 0, std::atoi(argv[6]) != 0);
	const util::disasm_interface::data_buffer buffer(image.data(), u32(image.size()));
	g65816_disassembler disassembler(&status);

	std::ofstream output(argv[7], std::ios::binary);
	char prefix[32];
	for (u32 address = first; address < end; address++)
	{
		const offs_t pc = (bank << 16) | (address & 0xffff);
		std::ostringstream text;
		const u32 result = disassembler.disassemble(text, pc, buffer, buffer);
		std::snprintf(prefix, sizeof(prefix), "%06X %u ", pc, result & util::disasm_interface::LENGTHMASK);
		output << prefix << text.str() << '\n';
	}
	return 0;
}
