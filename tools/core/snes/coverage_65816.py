"""
Name:        coverage_65816.py
Description: measures the 65816 static analysis against a disassembly's labels: how much of the labelled code
             it finds from the vectors alone, and whether anything it decodes contradicts the labels

Usage: python tools/core/snes/coverage_65816.py <rom.sfc> <symbols.txt> [--entries symbols]
       [--table-call ADDRESS:SIZE ...]
LoROM only for now. The analysis starts at the header's vectors (RESET in emulation mode, M and X 8 bits; the
interrupts with M and X unknown); --entries symbols adds every func label too, with M and X unknown, to see
what the flags alone allow once the entry points are given.

Reported, against symbols.txt ('ADDRESS func|code|data NAME'):
  found        code and func labels the analysis decodes an instruction at
  inside       code and func labels that fall inside an instruction the analysis decoded: one of the two
               readings is wrong
  over data    data labels inside or at the start of a decoded instruction
plus the paths that stopped (unknown flags, BRK, STP), the jumps and calls through memory, the calls whose
routine never returned, and the addresses decoded with two lengths.
"""
import argparse
import sys
from collections import Counter
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CORE))
from w65816 import analysis  # noqa: E402


def load(path):
    symbols = {}
    for line in path.read_text().splitlines():
        line = line.split("#", 1)[0].split()
        if len(line) >= 3:
            symbols[int(line[0], 16)] = (line[1], line[2])
    return symbols


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("rom", type=Path)
    parser.add_argument("symbols", type=Path)
    parser.add_argument("--entries", choices=("vectors", "symbols"), default="vectors")
    parser.add_argument("--table-call", action="append", default=[], metavar="ADDRESS:SIZE",
                        help="a routine that jumps through the table after its call (entries of SIZE bytes; "
                             "8-bit A, X, Y at the targets)")
    parser.add_argument("--no-labels", action="store_true",
                        help="do not give the analysis the labels (table ends) and data labels (never code)")
    parser.add_argument("--show", type=int, default=10, help="examples to print per list")
    arguments = parser.parse_args()

    rom = arguments.rom.read_bytes()
    symbols = load(arguments.symbols)
    mem = analysis.lorom_memory(rom)
    canonical = analysis.lorom_canonical(len(rom))
    vec = analysis.vectors(rom)
    entries = [(vec["reset"], True, True)]
    entries += [(vec[name], None, None) for name in ("native_nmi", "native_irq") if vec[name] >= 0x8000]
    if arguments.entries == "symbols":
        entries += [(address, None, None) for address, (kind, _) in symbols.items() if kind == "func"]

    table_calls = {int(a, 16): (int(n), (True, True))
                   for a, n in (spec.split(":") for spec in arguments.table_call)}
    labels = data_labels = frozenset()
    if not arguments.no_labels:
        labels = frozenset(symbols)
        data_labels = frozenset(a for a, (k, _) in symbols.items() if k == "data")
    result = analysis.analyze(mem, entries, canonical, table_calls, labels, data_labels)
    starts = set(result.instructions)
    covered = result.code_bytes()
    inside_bytes = covered - starts

    code = {a: n for a, (k, n) in symbols.items() if k in ("code", "func")}
    data = {a: n for a, (k, n) in symbols.items() if k == "data"}
    found = [a for a in code if a in starts]
    inside = [a for a in code if a in inside_bytes]
    over_data = [a for a in data if a in covered]

    show = arguments.show
    print(f"entries: {len(entries)}   instructions: {len(starts)}   code bytes: {len(covered)} "
          f"({100 * len(covered) / len(rom):.1f}% of the ROM)   functions (entry, flags): {len(result.functions)}")
    print(f"code labels found: {len(found)} of {len(code)} ({100 * len(found) / max(1, len(code)):.1f}%)")
    funcs = [a for a, (k, _) in symbols.items() if k == "func"]
    print(f"  func labels found: {sum(a in starts for a in funcs)} of {len(funcs)}")
    print(f"code labels inside a decoded instruction: {len(inside)}")
    for a in sorted(inside)[:show]:
        print(f"    {a:06X} {code[a]}")
    print(f"data labels under decoded code: {len(over_data)}")
    for a in sorted(over_data)[:show]:
        print(f"    {a:06X} {data[a]}")
    print(f"addresses decoded with two lengths: {len(result.conflicts)}")
    for a, lengths in result.conflicts[:show]:
        print(f"    {a:06X} {lengths}")
    print(f"stopped paths: {len(result.stops)}  " + str(Counter(
        'unknown flag' if 'unknown' in why else why for why in result.stops.values()).most_common()))
    for a, why in sorted(result.stops.items())[:show]:
        print(f"    {a:06X} {why}")
    print(f"jumps and calls through memory: {len(result.indirect)}")
    for a, ins in sorted(result.indirect.items())[:show]:
        print(f"    {a:06X} {ins.text}")
    print(f"refused (would go to a data label): {len(result.refused)}")
    for a, t in sorted(result.refused.items())[:show]:
        print(f"    {a:06X} -> {t:06X} {data.get(t, '?')}")
    print(f"table calls: {len(result.tables)} tables, {sum(map(len, result.tables.values()))} entries")
    print(f"calls whose routine never returned: {len(result.unreturned)} at "
          f"{len(set(result.unreturned.values()))} routines")
    for callee, count in Counter(k[0] for k in result.unreturned.values()).most_common(show):
        print(f"    {callee:06X} {code.get(callee, '?')} called {count} times")
    print(f"calls and jumps out of the ROM: {len(result.external)}")
    for a, t in sorted(result.external.items())[:show]:
        print(f"    {a:06X} -> {t:06X}")
    missed = Counter(a >> 16 for a in code if a not in starts)
    print("code labels not found, by bank: " + " ".join(f"{b:02X}:{n}" for b, n in sorted(missed.items())))


if __name__ == "__main__":
    main()
