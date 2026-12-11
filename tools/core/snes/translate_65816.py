"""
Name:        translate_65816.py
Description: translates a SNES game's 65816 code into C, one function per instruction and flag setting, from its
             lift (w65816/lift.py): the first C of the game, checked frame by frame against the reference

Usage: python tools/core/snes/translate_65816.py ROM OUTPUT_DIR [--trace trace.txt ...] [--files N]

Which instructions: those the code discovery (w65816/discover.py) finds from the ROM alone, under every M and X
setting it predicts for them (both when it does not know), in native mode, also at their $80-$FD mirror in a
FastROM game; and every (address, M, X, E) a reference trace lists (snesref --trace), emulation mode included.
It also writes leaders.txt, where the blocks start (snesref --leaders: interrupts only there). Each instruction
becomes

    static void i_BBAAAA_mxe(Cpu *cpu)

that makes the instruction's bus cycles through LakeSnes's callbacks (snes/runtime/rt65816.h), changes the
registers and flags in LakeSnes's Cpu, and leaves PB and PC at the next instruction. The table rt_table, sorted by
key ((address << 3) | M << 2 | X << 1 | E), is what snesref runs instead of its core when it is built with
SNES_TRANSLATED (snes/reference/reference.cmake); code it does not hold (code in RAM, a mirror address) still runs
on the core, and snesref counts it.

The C is cycle-exact because the lift is (snes/reference/compare_65816_lift.py), so the board advances as with
the core and the frames' hashes match the reference's exactly.
"""
import argparse
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CORE))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from v60 import ir  # noqa: E402
from w65816 import cartridge, discover, lift  # noqa: E402
from w65816 import disassembler as dis  # noqa: E402

REGISTER_FIELDS = ("a", "x", "y", "sp", "dp", "db", "k", "pc")
FLAG_FIELDS = {"n": "n", "v": "v", "m": "mf", "x": "xf", "d": "d", "i": "i", "z": "z", "c": "c", "e": "e"}
OPERATORS = {"add": "+", "sub": "-", "and": "&", "or": "|", "xor": "^", "shl": "<<", "shr": ">>"}
COMPARISONS = {"eq": "==", "ne": "!=", "ult": "<", "ule": "<="}


def mask(bits):
    return (1 << bits) - 1


def masked(text, bits):
    return f"({text})" if bits >= 32 else f"(({text}) & 0x{mask(bits):X}u)"


def expression(node):
    """C for an IR expression: every value an uint32_t kept within its width."""
    if isinstance(node, ir.Const):
        return f"0x{node.value:X}u"
    if isinstance(node, ir.Reg):
        return f"(uint32_t)cpu->{REGISTER_FIELDS[node.index]}"
    if isinstance(node, ir.Flag):
        return f"(uint32_t)cpu->{FLAG_FIELDS[node.name]}"
    if isinstance(node, ir.Temp):
        return node.name
    if isinstance(node, ir.Load):
        return f"rt_read(cpu, {expression(node.address)})"
    if not isinstance(node, ir.Op):
        raise TypeError(f"not an expression: {node!r}")
    name, args, bits = node.name, node.args, node.bits
    if name in OPERATORS:
        return masked(f"{expression(args[0])} {OPERATORS[name]} {expression(args[1])}", bits)
    if name in COMPARISONS:
        return f"(uint32_t)({expression(args[0])} {COMPARISONS[name]} {expression(args[1])})"
    if name == "not":
        return masked(f"~{expression(args[0])}", bits)
    if name == "zext":
        return expression(args[0])
    if name == "trunc":
        return masked(expression(args[0]), bits)
    if name == "select":
        return f"({expression(args[0])} ? {expression(args[1])} : {expression(args[2])})"
    if name.startswith("helper:"):
        return f"rt_{name[7:]}({', '.join(expression(a) for a in args)})"
    raise ValueError(f"unknown operator {name}")


def statement(node):
    if isinstance(node, ir.SetTemp):
        return f"const uint32_t {node.temp.name} = {masked(expression(node.value), node.temp.bits)};"
    if isinstance(node, ir.SetReg):
        return f"cpu->{REGISTER_FIELDS[node.index]} = {expression(node.value)};"
    if isinstance(node, ir.SetFlag):
        return f"cpu->{FLAG_FIELDS[node.name]} = {expression(node.value)} & 1;"
    if isinstance(node, ir.Store):
        return f"rt_write(cpu, {expression(node.address)}, {expression(node.value)});"
    if isinstance(node, ir.Effect):
        args = [expression(a) for a in node.args]
        return {
            "fetch": lambda: f"rt_fetch(cpu, {args[0]});",
            "idle": lambda: "rt_idle(cpu);",
            "idle_if": lambda: f"if ({args[0]}) rt_idle(cpu);",
            "check_int": lambda: "rt_check_int(cpu);",
            "open_bus": lambda: "",     # (the core's fetches leave the operand's last byte on the bus)
            "check_int_if": lambda: f"if ({args[0]}) rt_check_int(cpu);",
            "implied": lambda: f"rt_implied(cpu, {args[0]});",
            "wai": lambda: "cpu->waiting = true;",
            "stp": lambda: "cpu->stopped = true;",
        }[node.name]()
    raise TypeError(f"not a statement: {node!r}")


def control(lifter):
    """C that leaves PB and PC at the next instruction."""
    c = lifter.control
    if c.kind in ("next", "halt"):
        return f"rt_goto(cpu, 0x{lifter.next_address:06X}u);"
    if c.kind in ("goto", "call") and c.target is not None:
        return f"rt_goto(cpu, 0x{c.target:06X}u);"
    if c.kind == "branch":
        return f"rt_goto(cpu, {expression(c.condition)} ? 0x{c.target:06X}u : 0x{lifter.next_address:06X}u);"
    return f"rt_goto(cpu, {expression(c.address)});"


def key(address, m, x, e):
    return address << 3 | int(m) << 2 | int(x) << 1 | int(e)


def function_name(address, m, x, e):
    return f"i_{address:06X}_{int(m)}{int(x)}{int(e)}"


def translate(mem, address, m, x, e):
    lifter = lift.lift(mem, address, m, x, e)
    lines = [f"// {address:06X} {lifter.instruction.text}",
             f"static void {function_name(address, m, x, e)}(Cpu *cpu)", "{"]
    lines += ["\t" + statement(s) for s in lifter.statements]
    lines += ["\t" + control(lifter), "}", ""]
    return "\n".join(lines)


def leaders(result, found):
    """Where blocks start, among the analysed instructions: function entries, the targets of branches, jumps,
    calls and tables, the instruction after a call or a branch, after WAI, and any instruction reached from more
    than one place or from none."""
    preds = {}
    for a, following in result.successors.items():
        for b in following:
            preds.setdefault(b, set()).add(a)
    starts = {key[0] for key in result.functions}
    for a, instruction in result.instructions.items():
        following = result.successors.get(a, ())
        if instruction.flow != dis.FLOW_NORMAL or instruction.mnemonic == "wai":
            starts.update(following)
    for a in result.instructions:
        if len(preds.get(a, ())) != 1:
            starts.add(a)
    for targets in result.tables.values():
        starts.update(targets)
    for targets in found.dispatch.values():
        starts.update(t for t, _, _ in targets)
    return starts


def instructions_to_translate(cart, traces):
    """The (address, m, x, e) to translate, and (instruction starts, block starts), canonical."""
    found = discover.discover(cart)
    result = found.result
    keys = set()
    fast = cart.rom[cart.header + 0x15] & 0x10
    for address in result.instructions:
        bank = address >> 16
        mirrors = (0, 0x800000) if fast and bank < 0x7E else (0,)
        for pm, px in result.flags.get(address) or {(None, None)}:
            for m in ((pm,) if pm is not None else (False, True)):
                for x in ((px,) if px is not None else (False, True)):
                    for mirror in mirrors:
                        keys.add((address + mirror, m, x, False))
    starts = leaders(result, found)
    inside = set(result.instructions)
    for trace in traces:
        for line in trace.read_text().splitlines():
            address, m, x, e = line.split()[:4]
            address = int(address, 16)
            where = cart.canonical(address)
            if where is not None:
                keys.add((address, m == "1", x == "1", e == "1"))
                if where not in inside:
                    inside.add(where)
                    starts.add(where)       # code only a trace found: every instruction a block of its own
    return sorted(keys, key=lambda k: key(*k)), inside, starts


HEADER = """// Generated by tools/core/snes/translate_65816.py from the game's ROM: do not edit, and do not commit
#include "rt65816.h"

static inline void rt_goto(Cpu *cpu, uint32_t address)
{
\tcpu->k = (uint8_t)(address >> 16);
\tcpu->pc = (uint16_t)address;
}

"""


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("rom", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--trace", type=Path, action="append", default=[])
    parser.add_argument("--files", type=int, default=8)
    parser.add_argument("--ram-code", type=Path, help="the code the game ran in work RAM (snesref --ram-code): "
                                                       "translated too, from the bytes it ran as")
    arguments = parser.parse_args()
    if arguments.ram_code:
        from w65816 import function
        cartridge.RAM_CODE = function.RamCode(arguments.ram_code.read_text(encoding="ascii"))

    cart = cartridge.detect(arguments.rom.read_bytes())
    mem = cartridge.Memory(cart)
    keys, inside, starts = instructions_to_translate(cart, arguments.trace)
    arguments.output.mkdir(parents=True, exist_ok=True)
    with open(arguments.output / "leaders.txt", "w") as out:
        for address in sorted(inside):
            out.write(f"{address:06X} {'L' if address in starts else '-'}\n")
    done, skipped = [], 0
    chunks = [[] for _ in range(arguments.files)]
    for i, k in enumerate(keys):
        try:
            text = translate(mem, *k)
        except lift.Unsupported:
            skipped += 1
            continue
        chunks[i * arguments.files // len(keys)].append((k, text))
        done.append(k)
    for n, chunk in enumerate(chunks):
        with open(arguments.output / f"code_{n}.c", "w") as out:
            out.write(HEADER)
            for _, text in chunk:
                out.write(text + "\n")
            out.write(f"const rt_entry rt_table_{n}[] = {{\n")
            for k, _ in chunk:
                out.write(f"\t{{ 0x{key(*k):X}u, {function_name(*k)} }},\n")
            out.write("\t{ 0xFFFFFFFFu, 0 }\n};\n")
    with open(arguments.output / "table.c", "w") as out:
        out.write('// Generated by tools/core/snes/translate_65816.py: do not edit, and do not commit\n'
                  '#include "rt65816.h"\n\n')
        for n in range(arguments.files):
            out.write(f"extern const rt_entry rt_table_{n}[];\n")
        out.write("const rt_entry *const rt_tables[] = { "
                  + ", ".join(f"rt_table_{n}" for n in range(arguments.files)) + " };\n")
        out.write(f"const int rt_table_count = {arguments.files};\n")
    print(f"{len(done)} instructions translated into {arguments.files} files, {skipped} skipped; "
          f"{len(starts & inside)} blocks over {len(inside)} instructions")


if __name__ == "__main__":
    main()
