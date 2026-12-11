"""
Name:        domains.py
Description: which part of the game each function belongs to, for the folders of the C: graphics, audio, input,
             system or game
Version:     0.1.0
Created:     07-12-2026
Modified:    07-12-2026

The SNES says it by its hardware, the same for any game, so the functions are sorted by what they touch:
  - graphics: the PPU's registers ($2100-$213F), a DMA to the PPU (its B-bus address, $43x1, one of the PPU's),
    and the work RAM a DMA copies to VRAM, CGRAM or OAM (the buffers the code draws into: SMW's OAM table at $0200);
  - audio: the APU's ports ($2140-$217F), a DMA to them;
  - input: the pads ($4016, $4017, $4218-$421F);
  - system: the rest of the CPU's registers (interrupts, DMA and HDMA, the multiplier and divider, timers, the work
    RAM port), and the code the CPU enters by itself (reset, NMI, IRQ);
  - game: work RAM, the game's own state.
A function that touches the PPU, the APU or the pads goes where most of those accesses are, however much work RAM it
writes besides (a pad reader stores what it read); else one that touches the CPU's registers is system (the multiplier
and divider count for nothing: game code uses them for its sums); else one whose work RAM stores go mostly to the
buffers a DMA sends to the PPU is graphics; else game. The code the CPU enters by itself is always system. A function
that touches nothing (it only computes, or only calls) goes where all the functions it calls are, else where all its
callers are, else to game. The names of the functions play no part: a game without any is sorted the same.
"""
from collections import Counter

from v60 import ir

DOMAINS = ("graphics", "audio", "input", "system", "game")
PPU_TARGETS = {0x04, 0x18, 0x19, 0x22}     # DMA B-bus addresses whose data ends in OAM, VRAM, CGRAM


def register(address):
    """The CPU-bus register (offset $2100-$5FFF) a 24-bit address reaches, or None."""
    bank, offset = (address >> 16) & 0xFF, address & 0xFFFF
    if (bank & 0x7F) < 0x40 and 0x2100 <= offset < 0x6000:
        return offset
    return None


def work_ram(address):
    """The place in work RAM ($7E0000-$7FFFFF) a 24-bit address reaches, or None."""
    bank, offset = (address >> 16) & 0xFF, address & 0xFFFF
    if bank in (0x7E, 0x7F):
        return address & 0xFFFFFF
    if (bank & 0x7F) < 0x40 and offset < 0x2000:
        return 0x7E0000 | offset
    return None


def register_domain(offset, value=None):
    """The domain of an access to a register ('value': what a store writes, where it is a constant)."""
    if 0x2100 <= offset < 0x2140:
        return "graphics"
    if 0x2140 <= offset < 0x2180:
        return "audio"
    if offset in (0x4016, 0x4017) or 0x4218 <= offset < 0x4220:
        return "input"
    if 0x4300 <= offset < 0x4380 and offset & 0xF == 1 and value is not None:
        # (a DMA channel's B-bus address: where its data goes)
        if value < 0x40:
            return "graphics"
        if value < 0x80:
            return "audio"
    return "system"


MATH = set(range(0x4202, 0x4207)) | set(range(0x4214, 0x4218))     # the multiplier and divider
OPERATIONS = {"add": lambda a, b: a + b, "sub": lambda a, b: a - b, "and": lambda a, b: a & b,
              "or": lambda a, b: a | b, "xor": lambda a, b: a ^ b, "shl": lambda a, b: a << b,
              "shr": lambda a, b: a >> b}


def folded(node, known):
    """The value of an expression where it is a constant ('known': the registers and temporaries the block set to
    one before), else None."""
    if isinstance(node, ir.Const):
        return node.value
    if isinstance(node, ir.Reg):
        return known.get(("r", node.index))
    if isinstance(node, ir.Temp):
        return known.get(("t", node.name))
    if not isinstance(node, ir.Op):
        return None
    args = [folded(arg, known) for arg in node.args]
    if any(arg is None for arg in args):
        return None
    mask = (1 << node.bits) - 1
    if node.name in ("zext", "trunc"):
        return args[0] & mask
    if node.name in OPERATIONS and len(args) == 2:
        return OPERATIONS[node.name](*args) & mask
    return None


def base(address, known):
    """The constant an address is, or starts from (plus an index), or None."""
    value = folded(address, known)
    if value is not None:
        return value
    if isinstance(address, ir.Op) and address.name == "add":
        for arg in address.args:
            value = folded(arg, known)
            if value is not None:
                return value
    return None


def accesses(function):
    """[(kind 'load' or 'store', the address's constant base, bits, the stored constant or None)], with what each
    block sets to constants followed through it."""
    found = []
    for block in function.blocks.values():
        known = {}
        for statement in block.statements + ([block.end] if block.end is not None else []):
            if isinstance(statement, ir.Store):
                where = base(statement.address, known)
                if where is not None:
                    found.append(("store", where, statement.bits, folded(statement.value, known)))
            for expression in ir.statement_expressions(statement):
                for node in ir.walk(expression):
                    if isinstance(node, ir.Load):
                        where = base(node.address, known)
                        if where is not None:
                            found.append(("load", where, node.bits, None))
            if isinstance(statement, ir.SetReg):
                known[("r", statement.index)] = folded(statement.value, known)
            elif isinstance(statement, ir.SetTemp):
                known[("t", statement.temp.name)] = folded(statement.value, known)
            elif isinstance(statement, (ir.Call, ir.Effect)):
                known = {}
    return found


def dma_buffers(functions):
    """[(first, last)]: the work RAM a DMA copies to OAM, VRAM or CGRAM, where a function sets one up with
    constants (its B-bus address, its source and its size)."""
    found = []
    for function in functions.values():
        channels = {}
        for kind, where, bits, value in accesses(function):
            offset = register(where)
            if kind != "store" or offset is None or not 0x4300 <= offset < 0x4380 or value is None:
                continue
            channel = channels.setdefault(offset >> 4 & 0xF, {})
            for number in range(bits // 8):
                channel[(offset & 0xF) + number] = (value >> (8 * number)) & 0xFF
        for channel in channels.values():
            if channel.get(1) not in PPU_TARGETS or not all(k in channel for k in (2, 3, 4, 5, 6)):
                continue
            source = work_ram(channel[4] << 16 | channel[3] << 8 | channel[2])
            size = channel[6] << 8 | channel[5] or 0x10000
            if source is not None:
                found.append((source, source + size - 1))
    return found


def classify(functions, roots):
    """{entry: domain} for every function of 'functions' (entry -> decompiler Function); 'roots' the functions the
    CPU enters by itself."""
    buffers = dma_buffers(functions)
    domains = {}
    for entry, function in functions.items():
        counts = Counter()
        for kind, where, bits, value in accesses(function):
            offset = register(where)
            if offset is not None:
                if offset not in MATH:
                    counts[register_domain(offset, value)] += 1
                continue
            place = work_ram(where)
            if place is not None and kind == "store":
                drawn = any(first <= place <= last for first, last in buffers)
                counts["drawn" if drawn else "game"] += 1
        if entry in roots:
            domains[entry] = "system"
        elif counts:
            hardware = {domain: counts[domain] for domain in ("graphics", "audio", "input") if counts[domain]}
            if hardware:
                domains[entry] = max(hardware, key=hardware.get)
            elif counts["system"]:
                domains[entry] = "system"
            elif counts["drawn"] >= counts["game"]:
                domains[entry] = "graphics"
            else:
                domains[entry] = "game"
        else:
            domains[entry] = None
    callers = {entry: set() for entry in functions}
    callees = {entry: set() for entry in functions}
    for entry, function in functions.items():
        for block in function.blocks.values():
            for statement in block.statements + ([block.end] if block.end is not None else []):
                targets = []
                if isinstance(statement, ir.Call) and statement.slot is None:
                    targets = [statement.target] if statement.target is not None else list(statement.choices or ())
                elif isinstance(statement, ir.TailCall):
                    targets = [statement.target]
                for target in targets:
                    target = ir.function_of(target) if target not in callers else target
                    if target in callers and target != entry:
                        callers[target].add(entry)
                        callees[entry].add(target)
    # (a function that touches nothing goes where all it calls is, else where its callers all are, once those are
    # known)
    for links in (callees, callers):
        changed = True
        while changed:
            changed = False
            for entry in functions:
                if domains[entry] is not None:
                    continue
                theirs = {domains[other] for other in links[entry]}
                if len(theirs) == 1 and None not in theirs:
                    domains[entry] = theirs.pop()
                    changed = True
    return {entry: domain or "game" for entry, domain in domains.items()}
