"""
Name:        survey_65816.py
Description: runs the static analysis (w65816/analysis.py) on every game, with nothing but its ROM, and scores it
             against the game's reference trace (snesref --trace)

Usage: python tools/core/snes/survey_65816.py [--games build/games] [--rom-dir rom] [--show N] [--only NAME]

For each ROM in --rom-dir whose folder in --games holds idle_trace.txt (and, optionally, more *_trace.txt):
    found      instructions and functions the analysis finds from the vectors
    missed     ROM addresses the game executed that the analysis did not find
    inside     executed addresses inside an instruction the analysis decoded (it decoded data or misaligned)
    flags      executed under M and X flags the analysis did not predict
    dynamic    of the instructions the game executed (counted every time), the share the analysis holds under
               the flags they ran with: what translated C would run without the core
The game's folder is the ROM's name with all but letters and digits dropped, cut to 24 characters.
"""
import argparse
import sys
from collections import defaultdict
from pathlib import Path

CORE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(CORE))
from w65816 import analysis, cartridge, discover  # noqa: E402


def slug(path):
    return "".join(ch for ch in path.stem if ch.isalnum())[:24]


def analyse(cart, **options):
    return analysis.analyze(cartridge.Memory(cart), cart.entries(), cart.canonical, **options)


def score(cart, result, traces, show=0, out=print):
    executed = defaultdict(lambda: defaultdict(int))     # canonical address -> (m, x) -> count
    in_ram = 0
    total = 0
    for trace in traces:
        for line in trace.read_text().splitlines():
            address, m, x, e, _, count = line.split()
            where = cart.canonical(int(address, 16))
            total += int(count)
            if where is None:
                in_ram += int(count)
                continue
            executed[where][(m == "1", x == "1")] += int(count)
    inside = result.code_bytes() - set(result.instructions)
    missed = sorted(a for a in executed if a not in result.instructions and a not in inside)
    contradicted = sorted(a for a in executed if a in inside)
    wrong, held = [], 0
    for a, states in executed.items():
        predicted = result.flags.get(a)
        for (m, x), count in states.items():
            ok = predicted and any((pm is None or pm == m) and (px is None or px == x) for pm, px in predicted)
            if ok and a in result.instructions:
                held += count
            elif predicted:
                wrong.append(a)
    out(f"  found {len(result.instructions)} instructions, {len(result.functions)} functions; "
        f"executed {len(executed)} ROM addresses")
    out(f"  missed {len(missed)}, inside {len(contradicted)}, flags {len(set(wrong))}; "
        f"dynamic {100.0 * held / total if total else 0:.2f}% (RAM {100.0 * in_ram / total if total else 0:.2f}%)")
    for label, items in (("missed", missed), ("inside", contradicted), ("flags", sorted(set(wrong)))):
        for a in items[:show]:
            origin = ""
            out(f"    {label} {a:06X}{origin}")
    return dict(missed=missed, inside=contradicted, wrong=sorted(set(wrong)), held=held, total=total)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--games", type=Path, default=Path("build/games"))
    parser.add_argument("--rom-dir", type=Path, default=Path("rom"))
    parser.add_argument("--show", type=int, default=0)
    parser.add_argument("--only")
    parser.add_argument("--plain", action="store_true", help="the analysis alone, no jumps resolved")
    arguments = parser.parse_args()
    for rom_path in sorted(arguments.rom_dir.glob("*.s[mf]c")):
        folder = arguments.games / slug(rom_path)
        traces = sorted(folder.glob("*_trace.txt"))
        if not traces or (arguments.only and arguments.only.lower() not in rom_path.stem.lower()):
            continue
        cart = cartridge.detect(rom_path.read_bytes())
        print(f"{rom_path.stem} ({cartridge.KIND_NAMES[cart.kind]})")
        if arguments.plain:
            result = analyse(cart)
        else:
            found = discover.discover(cart)
            result = found.result
            kinds = {}
            for k in found.kinds.values():
                kinds[k] = kinds.get(k, 0) + 1
            print(f"  {found.rounds} rounds; resolved {kinds}, table calls {len(found.table_calls)}, "
                  f"unresolved {len(found.unresolved)}")
        score(cart, result, traces, arguments.show)


if __name__ == "__main__":
    main()
