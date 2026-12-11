"""
Name:        diff_functions.py
Description: the per-function test of a game's readable C: each function run on the 65816 core and as C, from
             the same states, compared
Version:     0.1.0
Created:     07-12-2026
Modified:    07-12-2026

The frame check compares the whole game with the reference, but only on the code its recorded input reaches. This
tests every function on its own, reached or not: snesref built with the game's C and the test's calls
(decompile_65816.py --test-calls) plays the input to a frame, saves the machine's state there, and for each
function and trial starts it from that state with the trial's registers (zeros, then random ones; DB and D the
values the decompiler's banks pass gives the function), once on the core and once as C, and compares work RAM
(the stack page aside), VRAM, CGRAM, OAM and what the C hands back. Several frames give several states (a title
screen, a level, the overworld).

Usage: python3 tools/core/snes/diff_functions.py ROM --c DIR --tests FILE --leaders FILE --input FILE
       [--frames 3000,9000] [--trials 4] [--out DIR]
It writes OUT/diff_FRAME.txt (snesref's lines) and says, for all frames together, how many functions were the same
in every trial, how many differed (the first few, with what differed), and how many could not be compared and why
(the core or the C ran past its budget, or stopped: an index past a table among them, with the C written with
--checks; a function the test leaves out). A trial that differs after reading the open bus is counted apart
("open-bus"): the open bus holds the last byte on the bus, on the core often an instruction's, which the C does not
fetch, so a pointer the state leaves to nothing reads differently there.
"""
import argparse
import re
import subprocess
import sys
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import timing_sidecar  # noqa: E402  (C written with its timing apart: merged before it is compiled)

CORE = Path(__file__).resolve().parents[1]
REFERENCE = CORE / "snes" / "reference"
RUNTIME = CORE / "snes" / "runtime"


def build(c_dir, tests, out):
    """snesref with the game's C and the test's calls: the binary's path. C written with its timing in sidecars
    (timing_sidecar.py) is merged first, into OUT/merged."""
    if timing_sidecar.has_sidecars(c_dir):
        c_dir = timing_sidecar.merge_dir(c_dir, out / "merged")
    objects = out / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    for old in objects.glob("*.o"):
        old.unlink()
    flags = ["-O1", "-std=gnu11", "-w", f"-I{c_dir}", f"-I{RUNTIME}", f"-I{REFERENCE / 'lakesnes'}"]
    sources = sorted(Path(c_dir).rglob("*.c")) + [Path(tests)]

    def compile_one(source):
        name = "_".join(source.relative_to(source.parents[1] if source == Path(tests) else c_dir).with_suffix(".o").parts)
        target = objects / name
        subprocess.run(["cc", *flags, "-c", str(source), "-o", str(target)], check=True)
        return target
    with ThreadPoolExecutor() as pool:
        built = list(pool.map(compile_one, sources))
    binary = out / "snesref_diff"
    subprocess.run(["cc", "-O2", "-std=gnu11", "-w", "-DSNES_READABLE", "-DSNES_DIFF", f"-I{RUNTIME}",
                    f"-I{REFERENCE / 'lakesnes'}", str(REFERENCE / "snesref.c"), str(RUNTIME / "snes_machine.c"),
                    *map(str, sorted((REFERENCE / "lakesnes").glob("*.c"))), *map(str, built), "-lm",
                    "-o", str(binary)], check=True)
    return binary


def names_of(tests):
    """{address: name} from the test's calls' list (its comments)."""
    found = {}
    for line in Path(tests).read_text(encoding="ascii").splitlines():
        match = re.match(r"\s*\{0x([0-9A-F]{8})u, 0x[0-9A-F]+u\},\s*/\* (\w+) \*/", line)
        if match:
            found[int(match.group(1), 16) >> 8] = match.group(2)
    return found


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("rom")
    parser.add_argument("--c", required=True, help="the game's readable C, written with --checks (decompile_65816.py "
                                                    "--checks --out): an index past a table stops")
    parser.add_argument("--tests", required=True, help="the test's calls (decompile_65816.py --test-calls)")
    parser.add_argument("--leaders", required=True, help="where blocks start (translate_65816.py's leaders.txt)")
    parser.add_argument("--input", required=True, help="the recorded input that brings the game to the frames")
    parser.add_argument("--frames", default="3000,9000")
    parser.add_argument("--trials", type=int, default=4)
    parser.add_argument("--out", default="build/diff")
    arguments = parser.parse_args()
    out = Path(arguments.out)
    out.mkdir(parents=True, exist_ok=True)
    print("building snesref with the C and the test's calls", flush=True)
    binary = build(Path(arguments.c), arguments.tests, out)
    frames = [int(frame) for frame in arguments.frames.split(",")]

    def run(frame):
        result = out / f"diff_{frame}.txt"
        done = subprocess.run([str(binary), arguments.rom, str(frame + 1), "--input", arguments.input,
                               "--leaders", arguments.leaders, "--lazy", "--diff", str(frame), str(result),
                               str(arguments.trials)], capture_output=True, text=True)
        said = [line for line in done.stderr.splitlines() if "per-function test" in line or "frame" in line]
        print(f"frame {frame}: {said[-1] if said else done.stderr.strip()[-200:]}", flush=True)
        return result
    with ThreadPoolExecutor(len(frames)) as pool:
        results = list(pool.map(run, frames))
    names = names_of(arguments.tests)
    outcome = defaultdict(set)       # address -> {"same", "differs", reasons}
    examples = {}
    for result in results:
        if not result.exists():
            continue
        for line in result.read_text(encoding="ascii").splitlines():
            parts = line.split()
            address = int(parts[0], 16)
            rest = parts[3:]
            if rest == ["same"]:
                outcome[address].add("same")
            elif rest and rest[0] in ("core-runs-on", "core-stopped", "c-runs-on", "c-stopped", "left-out"):
                outcome[address].add(rest[0])
            elif any(part.startswith("open-bus:") for part in rest):
                outcome[address].add("open-bus")
            else:
                outcome[address].add("differs")
                examples.setdefault(address, f"frame {result.stem[5:]} trial {parts[2]}: {' '.join(rest)}")
    differs = sorted(address for address, seen in outcome.items() if "differs" in seen)
    same = sorted(address for address, seen in outcome.items() if seen == {"same"})
    # the same in the trials that could be compared, the others not compared (or differing after the open bus)
    partly = sorted(address for address, seen in outcome.items() if "same" in seen and "differs" not in seen
                    and seen != {"same"})
    other = Counter(next(iter(sorted(seen))) for address, seen in outcome.items() if "same" not in seen
                    and "differs" not in seen)
    print(f"functions tested: {len(outcome)}; the same in every trial: {len(same)}; the same in the trials compared "
          f"(the others not): {len(partly)}; differ: {len(differs)}; never compared: "
          + (", ".join(f"{reason} {count}" for reason, count in other.most_common()) or "none"))
    for address in differs[:40]:
        print(f"  {address:06X} {names.get(address, ''):50} {examples[address][:150]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
