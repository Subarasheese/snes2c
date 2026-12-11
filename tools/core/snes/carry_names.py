"""Names one game has, carried to another made with the same code (a sequel on the same engine), only where the
code says so:

- a function: where the first WINDOW bytes of its code occur once in the other ROM (the same instructions, the
  same addresses in them), and not where they do not or occur more than once;
- a field of the record D points at (decompile_65816.py --fields): when a carried function reaches it, as the
  direct page operand of one of its instructions (decoded from its start to its first return, following REP and
  SEP), or when both games dispatch on it, LDX at its offset then JSR or JMP through a table indexed by X
  (an object's state), each at least DISPATCHES times; an array field carries whole.

What is not carried keeps sub_ADDRESS, or its offset. Prints what it carried.

Usage: python tools/core/snes/carry_names.py FROM_ROM FROM_NAMES TO_ROM TO_NAMES [--fields FROM TO]
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from w65816 import cartridge, disassembler, words   # noqa: E402

WINDOW = 24
DISPATCHES = 10
RETURNS = {"rts", "rtl", "rti", "jmp", "jml", "bra", "brl"}


def read_names(path):
    """[(address, name)] of a names file ('ADDRESS NAME', '#' comments)."""
    found = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        parts = line.split("#", 1)[0].split()
        if len(parts) == 2:
            found.append((int(parts[0], 16), parts[1]))
    return found


def address_of(cart, offset):
    """The address the decompiler keys code at ROM 'offset' by (its canonical one)."""
    if cart.kind == cartridge.LOROM:
        address = ((offset >> 15) << 16) | 0x8000 | (offset & 0x7FFF)
    else:
        address = (0xC00000 | offset) if offset < 0x400000 else (0x400000 | (offset & 0x3FFFFF))
    return cart.canonical(address)


def direct_operands(cart, address):
    """The direct page offsets the instructions from 'address' to the first return reach."""
    m, x, found = True, True, set()
    for _ in range(64):
        instruction = disassembler.decode(cart, address, m, x)
        if instruction.operand.mode.startswith("direct") and isinstance(instruction.operand.value, int):
            found.add(instruction.operand.value & 0xFF)
        if instruction.mnemonic in ("rep", "sep"):
            bits = instruction.operand.value
            m = (m and not bits & 0x20) if instruction.mnemonic == "rep" else (m or bool(bits & 0x20))
            x = (x and not bits & 0x10) if instruction.mnemonic == "rep" else (x or bool(bits & 0x10))
        if instruction.mnemonic in RETURNS:
            break
        address = (address & 0xFF0000) | ((address + instruction.length) & 0xFFFF)
    return found


def dispatches(rom, offset):
    """How many times the code dispatches on the direct page byte at 'offset': LDX dp, JSR/JMP (TABLE,X)."""
    return rom.count(bytes((0xA6, offset, 0xFC))) + rom.count(bytes((0xA6, offset, 0x7C)))


def main():
    arguments = sys.argv[1:]
    fields = None
    if "--fields" in arguments:
        at = arguments.index("--fields")
        fields = arguments[at + 1:at + 3]
        del arguments[at:at + 3]
    from_rom, from_names, to_rom, to_names = arguments
    source = cartridge.detect(Path(from_rom).read_bytes())
    target = cartridge.detect(Path(to_rom).read_bytes())
    carried, reached = [], set()
    for address, name in read_names(from_names):
        offset = source.rom_offset(address)
        if offset is None:
            continue
        pattern = source.rom[offset:offset + WINDOW]
        at = target.rom.find(pattern)
        if len(pattern) < WINDOW or at < 0 or target.rom.find(pattern, at + 1) >= 0:
            continue
        where = address_of(target, at)
        if where is not None:
            carried.append((where, name))
            reached |= direct_operands(source, address)
    Path(to_names).write_text(f"# carried from {Path(from_names).name} by identical code "
                              "(tools/core/snes/carry_names.py; generated, never committed)\n"
                              + "".join(f"{address:06X} {name}\n" for address, name in sorted(carried)),
                              encoding="ascii")
    print(f"functions carried: {len(carried)}: {', '.join(name for _, name in sorted(carried))}")
    if fields:
        kept = []
        for offset, name, size, count in words.read_fields(fields[0]):
            span = range(offset, offset + size * count)
            if any(byte in reached for byte in span) or all(
                    dispatches(rom, offset) >= DISPATCHES for rom in (source.rom, target.rom)):
                kept.append((offset, name, size, count))
        Path(fields[1]).write_text(f"# carried from {Path(fields[0]).name} (tools/core/snes/carry_names.py; "
                                   "generated, never committed)\n" + "".join(
                                       f"{offset:02X} {name} {size}" + (f" {count}" if count > 1 else "") + "\n"
                                       for offset, name, size, count in kept), encoding="ascii")
        print(f"fields carried: {len(kept)}: {', '.join(name for _, name, _, _ in kept)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
