"""
Name:        compare_trace_65816.py
Description: checks the 65816 static analysis against what the reference executed (snesref --trace, --jumps)

Usage: python tools/core/snes/compare_trace_65816.py <rom.sfc> <symbols.txt> <trace.txt> [<jumps.txt>]
       [--table-call ADDRESS:SIZE ...]
LoROM only for now. The analysis runs as in coverage_65816.py (the vectors, the table calls, the labels). Then,
for every address the CPU executed in the program ROM:
  missed       the analysis never decoded an instruction there
  inside       it lies inside an instruction the analysis decoded: one reading is wrong
  flags        the CPU ran it with M and X the analysis did not predict there (an unknown flag on the
               analysis's side matches anything); a wrong flag means a wrong length for an immediate
Executed code in RAM is counted apart. With jumps.txt, the jumps through memory are listed with where they went.
Addresses the analysis decoded with two lengths are listed with the flags the CPU used there.
"""
import argparse
import sys
from collections import defaultdict
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CORE))
from w65816 import analysis  # noqa: E402
import coverage_65816  # noqa: E402


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("rom", type=Path)
    parser.add_argument("symbols", type=Path)
    parser.add_argument("trace", type=Path)
    parser.add_argument("jumps", type=Path, nargs="?")
    parser.add_argument("--table-call", action="append", default=[], metavar="ADDRESS:SIZE")
    parser.add_argument("--show", type=int, default=12)
    arguments = parser.parse_args()

    rom = arguments.rom.read_bytes()
    symbols = coverage_65816.load(arguments.symbols)
    names = {a: n for a, (_, n) in symbols.items()}
    mem = analysis.lorom_memory(rom)
    canonical = analysis.lorom_canonical(len(rom))
    vec = analysis.vectors(rom)
    entries = [(vec["reset"], True, True)]
    entries += [(vec[n], None, None) for n in ("native_nmi", "native_irq") if vec[n] >= 0x8000]
    table_calls = {int(a, 16): (int(n), (True, True)) for a, n in (s.split(":") for s in arguments.table_call)}
    result = analysis.analyze(mem, entries, canonical, table_calls, frozenset(symbols),
                              frozenset(a for a, (k, _) in symbols.items() if k == "data"))
    inside = result.code_bytes() - set(result.instructions)

    executed = defaultdict(set)     # canonical address -> {(m, x, e)}
    in_ram = set()
    for line in arguments.trace.read_text().splitlines():
        address, m, x, e = line.split()[:4]
        address = int(address, 16)
        where = canonical(address)
        if where is None:
            in_ram.add(address)
        else:
            executed[where].add((m == "1", x == "1", e == "1"))

    def label(a):
        return f"{a:06X} {names.get(a, '')}".rstrip()

    missed = sorted(a for a in executed if a not in result.instructions and a not in inside)
    contradicted = sorted(a for a in executed if a in inside)
    wrong_flags = []
    for a, states in sorted(executed.items()):
        predicted = result.flags.get(a)
        if not predicted:
            continue
        for m, x, _ in states:
            if not any((pm is None or pm == m) and (px is None or px == x) for pm, px in predicted):
                wrong_flags.append((a, (m, x), predicted))
                break

    show = arguments.show
    print(f"executed in the ROM: {len(executed)} addresses; in RAM: {len(in_ram)}")
    print(f"missed by the analysis: {len(missed)}")
    for a in missed[:show]:
        print(f"    {label(a)}")
    print(f"inside an instruction the analysis decoded: {len(contradicted)}")
    for a in contradicted[:show]:
        print(f"    {label(a)}")
    print(f"executed under flags the analysis did not predict: {len(wrong_flags)}")
    for a, flags, predicted in wrong_flags[:show]:
        print(f"    {label(a)}: ran m={int(flags[0])} x={int(flags[1])}, predicted {sorted(predicted, key=str)}")
    print(f"decoded with two lengths: {len(result.conflicts)}")
    for a, lengths in result.conflicts[:show]:
        ran = sorted({(int(m), int(x)) for m, x, _ in executed.get(a, ())})
        print(f"    {label(a)} {lengths}: executed with (m, x) {ran or 'never'}")
    print(f"statically decoded but not executed in this run: "
          f"{len(set(result.instructions) - set(executed))} of {len(result.instructions)}")
    if arguments.jumps:
        lines = arguments.jumps.read_text().splitlines()
        sources = defaultdict(set)
        for line in lines:
            source, target, _ = line.split()
            sources[int(source, 16)].add(int(target, 16))
        print(f"jumps through memory: {len(sources)} instructions, {len(lines)} distinct targets")
        for source, targets in sorted(sources.items())[:show]:
            listed = ", ".join(f"{t:06X}" for t in sorted(targets)[:6])
            print(f"    {label(source)} -> {len(targets)}: {listed}{' ...' if len(targets) > 6 else ''}")


if __name__ == "__main__":
    main()
