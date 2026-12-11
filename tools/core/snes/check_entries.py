"""
Name:        check_entries.py
Description: the readable C's function entries against the instructions the reference ran: an entry inside one
             is code that never was (a table read too far, a guess), for any game

Usage: python3 tools/core/snes/check_entries.py ROM TRACE C_DIR
TRACE is snesref's --trace file: each instruction the reference ran, 'ADDRESS M X E FIRST_FRAME COUNT'. Each is
decoded with the M and X it ran with (w65816/disassembler.py), which gives the bytes it covers. A function of the C
(sub_ADDRESS, or one renamed by --names, whose address is its first snes_block's) whose entry lies past the first
byte of one of them is an error: no way into the game's code starts there (SMW's $01F4F8, read from past the end of
the Koopa Kids' table at $01FAC7, lies inside AND #$0F at $01FBFF). BIT's operand is left out: a skip jumps into it.
Entries the trace never ran are counted (the recording reaches only part of a game: no error). Code that ran from
RAM is not in the ROM and is left out. Exits with 1 when there is an error.
"""
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from w65816 import cartridge, disassembler  # noqa: E402


def executed(cart, trace_path):
    """({first byte of each instruction run}, {each later byte of one: its first byte}), canonical addresses."""
    memory = cartridge.Memory(cart)
    starts, inside = set(), {}
    for line in Path(trace_path).read_text(encoding="ascii").splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        address, m, x = int(parts[0], 16), parts[1] == "1", parts[2] == "1"
        canonical = cart.canonical(address)
        if canonical is None or cart.rom_offset(canonical) is None:
            continue                    # (code in RAM)
        instruction = disassembler.decode(memory, address, m, x)
        starts.add(canonical)
        if instruction.mnemonic == "bit":
            continue
        for offset in range(1, instruction.length):
            byte = cart.canonical((address & 0xFF0000) | ((address + offset) & 0xFFFF))
            if byte is not None:
                inside.setdefault(byte, canonical)
    return starts, inside


def entries(c_dir):
    """{address: name} of the functions the C defines (the address from the name, else its first snes_block)."""
    found = {}
    for path in sorted(Path(c_dir).rglob("bank_*.c")):
        text = path.read_text(encoding="ascii")
        for match in re.finditer(r"^\w[\w ]*?\b(\w+)\([^;\n]*\)\n\{\n(.*?)^\}", text, re.M | re.S):
            name, body = match.groups()
            if re.fullmatch(r"sub_[0-9A-F]{6}", name):
                found[int(name[4:], 16)] = name
                continue
            block = re.search(r"snes_block\(0x([0-9A-F]{6})u", body)
            if block:
                found[int(block.group(1), 16)] = name
    return found


def main():
    if len(sys.argv) != 4:
        raise SystemExit(__doc__)
    cart = cartridge.detect(Path(sys.argv[1]).read_bytes())
    starts, inside = executed(cart, sys.argv[2])
    functions = entries(sys.argv[3])
    errors, never = [], 0
    for address, name in sorted(functions.items()):
        canonical = cart.canonical(address)
        if canonical is None:
            continue
        if canonical in inside and canonical not in starts:
            errors.append(f"{address:06X} {name}: inside the instruction the reference ran at {inside[canonical]:06X}")
        elif canonical not in starts:
            never += 1
    print(f"instructions run: {len(starts)}; functions: {len(functions)}, {never} of them never run by the trace")
    for error in errors:
        print("error:", error)
    print(f"{len(errors)} errors")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
