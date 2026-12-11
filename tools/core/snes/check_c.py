"""
Name:        check_c.py
Description: the frame check of a game's readable C: built into snesref, run on a recorded input, compared frame by
             frame with the lazy reference
Version:     0.1.0
Created:     08-12-2026
Modified:    08-12-2026

The readable C (decompile_65816.py --out) runs in place of LakeSnes's CPU core (snesref built with SNES_READABLE).
Each frame's hashes (work RAM without the stack bytes $01DA-$01FF, VRAM, CGRAM, OAM, the picture, the sound) must
equal those of the lazy reference, which takes interrupts and advances the board where the C can: where a block
starts (snesref --leaders FILE --lazy). Where a frame differs, both are run again over it and the first block
start that differs is shown, with the CPU's time at each.

Usage: python3 tools/core/snes/check_c.py ROM --c DIR --input FILE --leaders FILE [--frames 18000]
       [--reference HASHES] [--out DIR]
Without --reference, the lazy reference's hashes are made first (OUT/reference_hashes.txt).
"""
import argparse
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import timing_sidecar  # noqa: E402  (C written with its timing apart: merged before it is compiled)

CORE = Path(__file__).resolve().parents[1]
REFERENCE = CORE / "snes" / "reference"
RUNTIME = CORE / "snes" / "runtime"
COLUMNS = ["ram", "vram", "cgram", "oam", "picture", "sound"]


def snesref(binary, out, objects=(), defines=("SNES_BOARD_ONLY",)):
    """Builds snesref (with the game's C objects, or the board only): the binary's path."""
    subprocess.run(["cc", "-O2", "-std=gnu11", "-w", *(f"-D{define}" for define in defines), f"-I{RUNTIME}",
                    f"-I{REFERENCE / 'lakesnes'}", str(REFERENCE / "snesref.c"), str(RUNTIME / "snes_machine.c"),
                    *map(str, sorted((REFERENCE / "lakesnes").glob("*.c"))), *map(str, objects), "-lm",
                    "-o", str(out / binary)], check=True)
    return out / binary


def compile_c(c_dir, out):
    """The game's C compiled, one object per file: their paths. C written with its timing in sidecars
    (timing_sidecar.py) is merged first, into OUT/merged: that is the C compiled."""
    if timing_sidecar.has_sidecars(c_dir):
        c_dir = timing_sidecar.merge_dir(c_dir, out / "merged")
    objects = out / "objects"
    objects.mkdir(parents=True, exist_ok=True)
    for old in objects.glob("*.o"):
        old.unlink()

    def one(source):
        target = objects / ("_".join(source.relative_to(c_dir).with_suffix(".o").parts))
        subprocess.run(["cc", "-O1", "-std=gnu11", "-w", f"-I{c_dir}", f"-I{RUNTIME}", f"-I{REFERENCE / 'lakesnes'}",
                        "-c", str(source), "-o", str(target)], check=True)
        return target
    with ThreadPoolExecutor() as pool:
        return list(pool.map(one, sorted(Path(c_dir).rglob("*.c"))))


def hashes(path):
    return [line.split() for line in Path(path).read_text(encoding="ascii").splitlines()]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("rom")
    parser.add_argument("--c", required=True, help="the game's readable C (decompile_65816.py --out)")
    parser.add_argument("--input", required=True, help="the recorded input")
    parser.add_argument("--leaders", required=True, help="where blocks start (translate_65816.py's leaders.txt)")
    parser.add_argument("--frames", type=int, default=18000)
    parser.add_argument("--reference", help="the lazy reference's hashes, made if not given")
    parser.add_argument("--out", default="build/check")
    parser.add_argument("--blank", nargs=2, action="append", metavar=("LOW", "HIGH"),
                        help="work RAM bytes the hashes take as zeros (hexadecimal; again for more ranges): the "
                             "stack, 1DA-1FF, if none")
    arguments = parser.parse_args()
    out = Path(arguments.out)
    out.mkdir(parents=True, exist_ok=True)
    blanks = [item for pair in (arguments.blank or [("1DA", "1FF")]) for item in ("--blank", *pair)]
    run = ["--input", arguments.input, "--leaders", arguments.leaders, "--lazy", *blanks]
    print("building snesref with the C", flush=True)
    readable = snesref("snesref_readable", out, compile_c(Path(arguments.c), out), ("SNES_READABLE",))
    board = snesref("snesref_board", out)
    reference = arguments.reference
    jobs = []
    if reference is None:
        reference = out / "reference_hashes.txt"
        jobs.append([str(board), arguments.rom, str(arguments.frames), *run, "--hashes", str(reference)])
    jobs.append([str(readable), arguments.rom, str(arguments.frames), *run, "--hashes", str(out / "c_hashes.txt")])
    print(f"running {arguments.frames} frames", flush=True)
    with ThreadPoolExecutor() as pool:
        said = list(pool.map(lambda job: subprocess.run(job, capture_output=True, text=True), jobs))
    for done in said:
        for line in done.stderr.splitlines():
            if "blocks run as C" in line or "stop" in line.lower():
                print(line)
    a, b = hashes(reference)[:arguments.frames], hashes(out / "c_hashes.txt")
    print(f"{len(b)} frames of C against the lazy reference, frames that differ: "
          + ", ".join(f"{name} {sum(1 for x, y in zip(a, b) if x[k + 1] != y[k + 1])}"
                      for k, name in enumerate(COLUMNS)))
    first = next((k for k, (x, y) in enumerate(zip(a, b)) if x[1:] != y[1:]), None)
    if first is None and len(b) < len(a):
        first = len(b)
    print("first frame that differs:", first)
    if first is None:
        return 0
    blocks = []
    for binary, name in ((board, "reference"), (readable, "c")):
        path = out / f"{name}_blocks.txt"
        blocks.append(path)
        subprocess.run([str(binary), arguments.rom, str(first + 1), *run, "--blocks", str(path), str(max(first - 1, 0)),
                        str(first)], capture_output=True)
    x, y = (path.read_text(encoding="ascii").split("\n") for path in blocks)
    at = next((k for k, (p, q) in enumerate(zip(x, y)) if p != q), None)
    print("first block that differs in that frame:", at, "of", len(x))
    if at is not None:
        for k in range(max(0, at - 5), min(at + 4, len(x), len(y))):
            print(f"{k:8} reference {x[k]:30} C {y[k]}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
