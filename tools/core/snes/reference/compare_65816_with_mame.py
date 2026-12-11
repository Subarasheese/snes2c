"""
Name:        compare_65816_with_mame.py
Description: decodes every offset of a SNES program, bank by bank as the CPU sees it, with our 65816
             disassembler and MAME's, and diffs them, under all four settings of the M and X flags

Usage: python tools/core/snes/reference/compare_65816_with_mame.py [--opcodes] [rom.sfc ...]
Needs build/bin/oracle_g65816 (snes/reference/reference.cmake): MAME's own g65816_disassembler.

A ROM is mapped as the cartridge header says by where it is: LoROM (header at $7FC0) puts each 32 KB of the ROM
in the upper half of banks $80 up, HiROM (header at $FFC0) each 64 KB in banks $C0 up; the lower half of a
LoROM bank (RAM and registers for the CPU) reads FF on both sides. Every offset of the ROM is decoded, the ones
inside another instruction's operands too, so every byte is taken once as an opcode.

--opcodes adds an image built here: every opcode followed by operand bytes of each kind (small positive
values, values with the sign bit set, the -128 and -32768 that MAME prints as '-$0', all zeros, all ones),
filling a whole bank, so that the instructions and operands no program uses are compared too, and the ones that
run past the end of the bank (wrapping to its start) as well.
"""
import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

CORE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CORE))
from w65816 import disassembler  # noqa: E402

ROOT = CORE.parents[1]
ORACLE = ROOT / "build" / "bin" / ("oracle_g65816.exe" if sys.platform == "win32" else "oracle_g65816")
FLAGS = ((True, True), (True, False), (False, True), (False, False))
TAILS = (bytes((0x34, 0x12, 0x56)), bytes((0x88, 0xF8, 0xD0)), bytes((0x80, 0x00, 0x80)),
         bytes((0x00, 0x80, 0x00)), bytes((0x00, 0x00, 0x00)), bytes((0xFF, 0xFF, 0xFF)))


def checksum_ok(rom, offset):
    if offset + 0x40 > len(rom):
        return False
    complement = rom[offset + 0x1C] | rom[offset + 0x1D] << 8
    checksum = rom[offset + 0x1E] | rom[offset + 0x1F] << 8
    return checksum ^ complement == 0xFFFF


def banks_of(rom):
    """The ROM's banks as the CPU sees them: (bank number, 64 KB image, first offset, end offset)."""
    if checksum_ok(rom, 0xFFC0) and not checksum_ok(rom, 0x7FC0):
        return [(0xC0 + i, rom[o:o + 0x10000], 0x0000, min(0x10000, len(rom) - o))
                for i, o in enumerate(range(0, len(rom), 0x10000))]
    return [(0x80 + i, b"\xFF" * 0x8000 + rom[o:o + 0x8000], 0x8000, 0x8000 + min(0x8000, len(rom) - o))
            for i, o in enumerate(range(0, len(rom), 0x8000))]


def opcode_image():
    records = bytearray()
    for tail in TAILS:
        for opcode in range(256):
            records += bytes((opcode,)) + tail
    return bytes(records[:0x10000]).ljust(0x10000, b"\xEA")


def compare(name, bank, image, first, end, work):
    """Diffs every offset from 'first' to 'end' of one bank under each setting of M and X; returns (offsets,
    differences)."""
    path = work / "bank.bin"
    path.write_bytes(image)
    mem = disassembler.FlatMemory(banks={bank: image})
    differences = 0
    for m, x in FLAGS:
        out = work / "mame.txt"
        subprocess.run([str(ORACLE), str(path), hex(bank), hex(first), hex(end), str(int(m)), str(int(x)),
                        str(out)], check=True)
        theirs = out.read_text().splitlines()
        for offset, line in zip(range(first, end), theirs):
            instruction = disassembler.decode(mem, (bank << 16) | offset, m, x)
            ours = f"{instruction.address:06X} {instruction.length} {instruction.text}"
            if ours != line:
                differences += 1
                if differences <= 20:
                    print(f"  {name} m={int(m)} x={int(x)}\n    mame: {line}\n    ours: {ours}")
        if len(theirs) != end - first:
            print(f"  {name}: MAME wrote {len(theirs)} lines for {end - first} offsets")
            differences += 1
    return (end - first) * len(FLAGS), differences


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--opcodes", action="store_true", help="compare an image of every opcode too")
    parser.add_argument("roms", nargs="*", type=Path)
    arguments = parser.parse_args()
    if not ORACLE.exists():
        sys.exit(f"{ORACLE} is missing: build the reference tools first")

    total_offsets = total_differences = 0
    with tempfile.TemporaryDirectory() as folder:
        work = Path(folder)
        if arguments.opcodes:
            offsets, differences = compare("opcodes", 0x80, opcode_image(), 0, 0x10000, work)
            print(f"every opcode: {offsets} decodes, {differences} differences")
            total_offsets += offsets
            total_differences += differences
        for rom_path in arguments.roms:
            rom = rom_path.read_bytes()
            if len(rom) % 0x8000 == 0x200:
                rom = rom[0x200:]           # a copier's header
            offsets = differences = 0
            for bank, image, first, end in banks_of(rom):
                o, d = compare(f"{rom_path.stem} bank {bank:02X}", bank, image, first, end, work)
                offsets += o
                differences += d
            print(f"{rom_path.stem}: {offsets} decodes, {differences} differences")
            total_offsets += offsets
            total_differences += differences
    print(f"total: {total_offsets} decodes, {total_differences} differences")
    return 1 if total_differences else 0


if __name__ == "__main__":
    sys.exit(main())
