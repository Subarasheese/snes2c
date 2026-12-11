"""
Name:        cartridge.py
Description: a SNES cartridge's ROM as the CPU sees it: which mapping (LoROM, HiROM, ExHiROM), what each 24-bit
             address reads, and which addresses are the same code

The mapping is chosen the way LakeSnes (the reference, snes/reference/lakesnes/snes_other.c) chooses it: each
place a header can be (LoROM $7FC0, HiROM $FFC0, ExHiROM $40FFC0, each also after a 512-byte copier header) is
scored on its fields, its checksum, its reset vector and the first opcode there, and the best one wins (the
later place on a tie). What the CPU reads is LakeSnes's cart_readLorom, cart_readHirom and cart_readExHirom, for
the ROM only (save RAM and everything else read as None).

Canonical addresses: banks $80-$FD are the same as $00-$7D in every mapping (the 'fast' half), so code there is
keyed by its address in $00-$7D; nothing else is merged. Two addresses that read the same ROM byte in different
banks (HiROM's $00:8000 and $C0:8000) are not the same code: an absolute address in an instruction means
something else in each bank (RAM and registers below $8000 in $00-$3F, ROM in $40-$7D).
"""
from dataclasses import dataclass

from . import disassembler as dis

LOROM, HIROM, EXHIROM = 1, 2, 3
KIND_NAMES = {LOROM: "LoROM", HIROM: "HiROM", EXHIROM: "ExHiROM"}
VECTOR_OFFSETS = {0x24: "native_cop", 0x26: "native_brk", 0x2A: "native_nmi", 0x2E: "native_irq",
                  0x34: "emulation_cop", 0x3C: "reset", 0x3A: "emulation_nmi", 0x3E: "emulation_irq"}


def _score(data, location):
    """LakeSnes's readHeader score for the header at 'location' (the $xxC0 of the header)."""
    speed, kind = data[location + 0x15] >> 4, data[location + 0x15] & 0xF
    coprocessor, chips = data[location + 0x16] >> 4, data[location + 0x16] & 0xF
    region = data[location + 0x19]
    complement = data[location + 0x1C] | data[location + 0x1D] << 8
    checksum = data[location + 0x1E] | data[location + 0x1F] << 8
    score = 5 if speed in (2, 3) else -4
    score += 5 if kind <= 3 or kind == 5 else -2
    score += 5 if coprocessor <= 5 or coprocessor >= 0xE else -2
    score += 5 if chips <= 6 or chips in (9, 0xA) else -2
    score += 5 if region <= 0x14 else -2
    score += 8 if checksum + complement == 0xFFFF else -6
    reset = data[location + 0x3C] | data[location + 0x3D] << 8
    score += 8 if reset >= 0x8000 else -20
    opcode_at = location + 0x40 - 0x8000 + (reset & 0x7FFF)
    if opcode_at < len(data):
        opcode = data[opcode_at]
    else:
        opcode = 0xFF
        score -= 14
    if opcode in (0x78, 0x18):
        score += 6
    if opcode in (0x4C, 0x5C, 0x9C):
        score += 3
    if opcode in (0x00, 0xFF, 0xDB):
        score -= 6
    return score


@dataclass
class Cartridge:
    rom: bytes          # without a copier header
    kind: int           # LOROM, HIROM, EXHIROM
    header: int         # the header's offset in 'rom' ($7FC0, $FFC0 or $40FFC0)

    @property
    def name(self):
        return self.rom[self.header:self.header + 21].decode("ascii", "replace").rstrip()

    def rom_offset(self, address):
        """The ROM offset the CPU reads at the 24-bit 'address', or None (not the ROM)."""
        bank, low = (address >> 16) & 0xFF, address & 0xFFFF
        size = len(self.rom)
        if self.kind == LOROM:
            if ((0x70 <= bank < 0x7E) or bank >= 0xF0) and low < 0x8000:
                return None                     # save RAM (or open bus)
            if 0x7E <= bank <= 0x7F:
                return None
            b = bank & 0x7F
            if low >= 0x8000 or b >= 0x40:
                return ((b << 15) | (low & 0x7FFF)) % size if size else None
            return None
        if 0x7E <= bank <= 0x7F:
            return None
        b = bank & 0x7F
        if low >= 0x8000 or b >= 0x40:
            offset = ((b & 0x3F) << 16) | low
            if self.kind == EXHIROM and bank < 0x80:
                offset |= 0x400000
            return offset % size if size else None
        return None

    def read8(self, address):
        offset = self.rom_offset(address & 0xFFFFFF)
        if offset is None and RAM_CODE is not None:
            try:
                return RAM_CODE.read8(address & 0xFFFFFF)
            except LookupError:
                found = self.ram_source(address & 0xFFFFFF)
                if found is not None:
                    return self.rom[found]
        return 0xFF if offset is None else self.rom[offset]

    def ram_source(self, address):
        """The ROM offset of the byte the game copied to work RAM at 'address', or None: each run of the code in
        work RAM (RAM_CODE: bytes 64 or fewer apart) whose bytes are all at one place in the ROM, and only there, is
        that copy, its data too (MMX2's $7E:2000-$7E:25DB, a copy of $08:8000: a jump table in it)."""
        from .function import ram_offset
        place = ram_offset(address)
        if place is None:
            return None
        sources = getattr(RAM_CODE, "sources", None)
        if sources is None:
            sources = RAM_CODE.sources = []
            known = sorted(offset for offset in RAM_CODE.bytes if offset not in RAM_CODE.changed)
            runs, run = [], []
            for offset in known:
                if run and offset - run[-1] > 8:
                    runs.append(run)
                    run = []
                run.append(offset)
            if run:
                runs.append(run)
            for run in runs:
                first = run[0]
                if len(run) < 8 or run[7] != first + 7:
                    continue
                head = bytes(RAM_CODE.bytes[first + k] for k in range(8))
                bases, at = [], self.rom.find(head)
                while at != -1 and len(bases) < 2:
                    if all(at + (o - first) < len(self.rom) and self.rom[at + (o - first)] == RAM_CODE.bytes[o]
                           for o in run):
                        bases.append(at)
                    at = self.rom.find(head, at + 1)
                if len(bases) != 1:
                    continue
                low, high, base = first, run[-1], bases[0]
                if sources and sources[-1][2] - sources[-1][0] == base - low:
                    # (the same copy as the run before: the bytes between, data no instruction ran, are in it)
                    low, base = sources[-1][0], sources[-1][2]
                    sources.pop()
                sources.append((low, high, base))
        for low, high, base in sources:
            if low <= place <= high:
                return base + (place - low)
        return None

    def canonical(self, address):
        """The address code at 'address' is keyed by, or None when it is not in the ROM nor code the game ran
        in work RAM (RAM_CODE): that keeps its bank, $80-$BF as $00-$3F (the bank the code runs in matters to
        JSR, RTS and RTL)."""
        address &= 0xFFFFFF
        bank = address >> 16
        if 0x80 <= bank <= 0xFD:
            address -= 0x800000
        if self.rom_offset(address) is not None:
            return address
        if ram_code_at(address) or (RAM_CODE is not None and self.ram_source(address) is not None):
            return address
        return None

    def place(self, address):
        """The memory 'address' reaches, as one address for all its mirrors, or None: the low 8 KB of work RAM in
        the system banks ($00-$3F, $80-$BF) are $7E0000-$7E1FFF, their registers ($2000-$5FFF) bank $00's, the ROM its
        canonical address; work RAM ($7E-$7F) itself."""
        address &= 0xFFFFFF
        bank, low = address >> 16, address & 0xFFFF
        system = bank < 0x40 or 0x80 <= bank < 0xC0
        if system and low < 0x2000:
            return 0x7E0000 | low
        if system and low < 0x6000:
            return low
        if bank in (0x7E, 0x7F):
            return address
        return self.canonical(address)

    def fast_code(self):
        """Whether the header says the game is made for the fast ROM (its map mode's bit 4): its code then runs in
        banks $80-$FF, whose reads cost 6 or 8 by $420D, as the frames the C is checked on confirm."""
        return bool(self.rom[self.header + 0x15] & 0x10)

    def vectors(self):
        """The interrupt and reset vectors: name -> 16-bit address in bank 0."""
        return {name: self.rom[self.header + offset] | self.rom[self.header + offset + 1] << 8
                for offset, name in VECTOR_OFFSETS.items()}

    def entries(self):
        """The analysis's entry points from the vectors: (address, m, x); reset in emulation mode, the native
        interrupts with the flags unknown."""
        vec = self.vectors()
        entries = [(vec["reset"], True, True)]
        for name in ("native_nmi", "native_irq", "native_brk", "native_cop", "emulation_irq", "emulation_nmi"):
            address = vec[name]
            if (address >= 0x8000 or ram_code_at(address)) and address != vec["reset"] \
                    and self.canonical(address) is not None:
                # (a vector into work RAM: code the game put there, MMX2's NMI at $1FEF, JML $7E:2000)
                emulation = name.startswith("emulation")
                entries.append((address, True if emulation else None, True if emulation else None))
        return entries


def detect(data):
    """The Cartridge of a ROM file's bytes (a copier header dropped)."""
    places = [(0x7FC0, LOROM, 0), (0x81C0, LOROM, 0x200), (0xFFC0, HIROM, 0), (0x101C0, HIROM, 0x200),
              (0x40FFC0, EXHIROM, 0), (0x4101C0, EXHIROM, 0x200)]
    best, best_score = None, -50
    for location, kind, copier in reversed(places):
        if len(data) >= location + 0x40:
            score = _score(data, location)
            if score > best_score:
                best, best_score = (location, kind, copier), score
    if best is None:
        raise ValueError("no SNES header found")
    location, kind, copier = best
    return Cartridge(bytes(data[copier:]), kind, location - copier)


# the code the game ran in work RAM, as the reference found it there (w65816.function.RamCode, from snesref
# --ram-code), or None: with it, that code is code like the ROM's, read from the bytes it ran as
RAM_CODE = None


def ram_code_at(address):
    """Whether an instruction of the code in work RAM (RAM_CODE) started at 'address', with bytes it never
    changed."""
    if RAM_CODE is None:
        return False
    try:
        RAM_CODE.read8(address)
    except LookupError:
        return False
    return RAM_CODE.starts_at(address)


class Memory:
    """The 24-bit space of a Cartridge for the disassembler (read8)."""

    def __init__(self, cartridge):
        self.cartridge = cartridge

    def read8(self, address):
        return self.cartridge.read8(address)


def disassembly_memory(cartridge):
    return Memory(cartridge)


__all__ = ["Cartridge", "detect", "disassembly_memory", "LOROM", "HIROM", "EXHIROM", "dis"]
