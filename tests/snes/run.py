"""
Name:        run.py
Description: the regression tests of the SNES tools: small programs of their own, each with a quirk a game has
             shown, run through the whole of the tools and checked frame by frame against the reference

Each case (tests/snes/cases/NAME.s) is assembled after skeleton.s (asm65816.py) into a LoROM cartridge, and then,
as for a game (README.md, "Use"):

  1. the reference runs it (snesref), with its trace, its jumps and the code it ran in work RAM;
  2. translate_65816.py and decompile_65816.py write its translated instructions and its readable C;
  3. what the decompiler said (its log) and the C it wrote are matched against the case's expectations;
  4. check_c.py runs the C against the lazy reference: every frame's hashes must be equal.

A case says what it needs in its first comment lines:

  ; quirk: what it reproduces (shown when it fails; lines of their own run on)
  ; frames: how many frames the check runs (240 by default)
  ; input: FRAME BUTTONS[, FRAME BUTTONS...] (pad 1, as snesref --input reads it; nothing pressed by default)
  ; checks: on         the decompiler writes the per-function test's C (--checks): a switch over a table stops at
                       an index past it
  ; expect-log: REGEX  a line of the decompiler's log must match (as many as wanted)
  ; forbid-log: REGEX  no line of it may
  ; expect-c: REGEX    the readable C (c/, every .c) must match somewhere
  ; forbid-c: REGEX    it must not
  ; blank: LOW HIGH     more work RAM the comparison leaves out (hexadecimal), as a game's threads' stacks
  ; vector NAME = LABEL  a vector (native: cop brk abort nmi irq; emulation: ecop eabort enmi reset eirq)

The stack page ($1F00-$1FFF, where the skeleton's S starts) is left out of the comparison, as the games' is: the C
keeps what the CPU pushes in its own variables.

Usage: python3 tests/snes/run.py [NAME...] [--keep-going] [--frames N] [--list]
Everything is written under build/tests.
"""
import argparse
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SNES = ROOT / "tools" / "core" / "snes"
OUT = ROOT / "build" / "tests"
sys.path.insert(0, str(HERE))
import asm65816  # noqa: E402

VECTORS = {"cop": (0xFFE4, "no_interrupt"), "brk": (0xFFE6, "no_interrupt"), "abort": (0xFFE8, "no_interrupt"),
           "nmi": (0xFFEA, "nmi"), "irq": (0xFFEE, "no_interrupt"), "ecop": (0xFFF4, "no_interrupt"),
           "eabort": (0xFFF8, "no_interrupt"), "enmi": (0xFFFA, "no_interrupt"), "reset": (0xFFFC, "reset"),
           "eirq": (0xFFFE, "no_interrupt")}
TITLE = "SNES2C TEST CASE"
ROM_SIZE = 0x20000      # 128 KB: four banks of LoROM


class Case:
    def __init__(self, path):
        self.path = path
        self.name = path.stem
        self.text = path.read_text(encoding="utf-8")
        self.quirk = ""
        self.frames = 240
        self.input = "0 -"
        self.checks = False
        self.blank = [("1F00", "1FFF")]
        self.expect_log, self.forbid_log, self.expect_c, self.forbid_c = [], [], [], []
        self.vectors = {name: label for name, (_, label) in VECTORS.items()}
        for line in self.text.splitlines():
            vector = re.match(r"^\s*;\s*vector\s+(\w+)\s*=\s*(.*?)\s*$", line)
            if vector:
                if vector.group(1) not in VECTORS:
                    raise SystemExit(f"{path.name}: no vector {vector.group(1)}")
                self.vectors[vector.group(1)] = vector.group(2)
                continue
            match = re.match(r"^\s*;\s*([\w-]+)\s*:\s*(.*?)\s*$", line)
            if not match:
                continue
            key, value = match.group(1).lower(), match.group(2)
            if key == "quirk":
                self.quirk = f"{self.quirk} {value}".strip()
            elif key == "frames":
                self.frames = int(value)
            elif key == "input":
                self.input = "\n".join(item.strip() for item in value.split(","))
            elif key == "blank":
                self.blank.append(tuple(value.split()))
            elif key == "checks":
                self.checks = value == "on"
            elif key == "expect-log":
                self.expect_log.append(value)
            elif key == "forbid-log":
                self.forbid_log.append(value)
            elif key == "expect-c":
                self.expect_c.append(value)
            elif key == "forbid-c":
                self.forbid_c.append(value)

    def source(self):
        """The skeleton, the case, then the header and the vectors at the end of bank $00"""
        trailer = ["", "        org $FFC0", f'        db "{TITLE:<21}"', "        db $20, $00, $07, $00, $01, $00, $00",
                   "        dw $0000, $0000"]
        for name, (address, _) in sorted(VECTORS.items(), key=lambda item: item[1][0]):
            trailer += [f"        org ${address:04X}", f"        dw {self.vectors[name]}"]
        return (HERE / "skeleton.s").read_text(encoding="utf-8") + "\n" + self.text + "\n" + "\n".join(trailer) + "\n"


def cartridge(case):
    """The case's cartridge, with its header's checksum, or raises asm65816.AsmError"""
    image, labels, instructions = asm65816.assemble(case.source(), ROM_SIZE)
    problem = asm65816.check_instructions(image, instructions)
    if problem is not None:
        raise asm65816.AsmError(f"the decoder reads it otherwise: {problem}")
    header = 0x7FC0
    image[header + 0x1C:header + 0x20] = b"\xFF\xFF\x00\x00"
    checksum = sum(image) & 0xFFFF
    image[header + 0x1C:header + 0x1E] = (checksum ^ 0xFFFF).to_bytes(2, "little")
    image[header + 0x1E:header + 0x20] = checksum.to_bytes(2, "little")
    return bytes(image)


def run(command, log=None):
    done = subprocess.run([str(part) for part in command], capture_output=True, text=True, cwd=ROOT,
                          env=dict(os.environ))
    if log is not None:
        Path(log).write_text(done.stdout + done.stderr, encoding="utf-8")
    return done


def check_case(case, frames=None):
    """None when the case passes, else what went wrong"""
    out = OUT / case.name
    out.mkdir(parents=True, exist_ok=True)
    frames = frames or case.frames
    try:
        image = cartridge(case)
    except asm65816.AsmError as problem:
        return f"does not assemble: {problem}"
    rom = out / "rom.sfc"
    rom.write_bytes(image)
    (out / "input.txt").write_text(case.input + "\n", encoding="ascii")

    # 1. the reference: its trace, its jumps, the code it ran in work RAM
    done = run([ROOT / "build" / "bin" / "snesref", rom, frames, "--input", out / "input.txt", "--hashes",
                out / "hashes.txt", "--trace", out / "trace.txt", "--jumps", out / "jumps.txt", "--ram-code",
                out / "ram_code.txt"], out / "reference.log")
    if done.returncode:
        return f"the reference does not run it: {(done.stdout + done.stderr).strip()[-300:]}"
    ram_code = ["--ram-code", out / "ram_code.txt"] if (out / "ram_code.txt").exists() \
        and (out / "ram_code.txt").stat().st_size else []

    # 2. the translation and the readable C
    done = run([sys.executable, SNES / "translate_65816.py", rom, out / "translated", "--trace", out / "trace.txt",
                *ram_code], out / "translate.log")
    if done.returncode:
        return f"translate_65816.py fails: {(done.stdout + done.stderr).strip()[-600:]}"
    checks = ["--checks"] if case.checks else []
    done = run([sys.executable, SNES / "decompile_65816.py", rom, "--out", out / "c", "--leaders",
                out / "translated" / "leaders.txt", *ram_code, *checks], out / "decompile.log")
    said = (out / "decompile.log").read_text(encoding="utf-8")
    if done.returncode:
        return f"decompile_65816.py fails:\n{said.strip()[-1500:]}"

    # 3. what the decompiler said and wrote
    lines = said.splitlines()
    for pattern in case.expect_log:
        if not any(re.search(pattern, line) for line in lines):
            return f"the decompiler's log has no line matching /{pattern}/ (build/tests/{case.name}/decompile.log)"
    for pattern in case.forbid_log:
        found = next((line for line in lines if re.search(pattern, line)), None)
        if found:
            return f"the decompiler's log matches /{pattern}/: {found.strip()}"
    c_text = "\n".join(path.read_text(encoding="utf-8") for path in sorted((out / "c").rglob("*.c")))
    for pattern in case.expect_c:
        if not re.search(pattern, c_text, re.MULTILINE):
            return f"the readable C has nothing matching /{pattern}/ (build/tests/{case.name}/c)"
    for pattern in case.forbid_c:
        found = re.search(pattern, c_text, re.MULTILINE)
        if found:
            line = c_text[:found.start()].count("\n")
            return f"the readable C matches /{pattern}/: {c_text.splitlines()[line].strip()}"

    # 4. the frame check
    done = run([sys.executable, SNES / "check_c.py", rom, "--c", out / "c", "--input", out / "input.txt",
                "--leaders", out / "translated" / "leaders.txt", "--frames", frames, "--out", out / "check",
                *[item for pair in case.blank for item in ("--blank", *pair)]], out / "check.log")
    said = (out / "check.log").read_text(encoding="utf-8")
    if done.returncode or "first frame that differs: None" not in said:
        tail = [line for line in said.splitlines() if not re.match(r"^\s+\d+ ", line)]
        return "the C differs from the reference:\n" + "\n".join(tail[-14:])
    return None


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("names", nargs="*", help="the cases to run (file names without .s); all by default")
    parser.add_argument("--keep-going", action="store_true", help="run every case, whatever fails")
    parser.add_argument("--frames", type=int, help="frames to check, in place of each case's own")
    parser.add_argument("--list", action="store_true", help="list the cases and their quirks")
    arguments = parser.parse_args()
    cases = [Case(path) for path in sorted((HERE / "cases").glob("*.s"))]
    if arguments.names:
        known = {case.name for case in cases}
        missing = [name for name in arguments.names if name not in known]
        if missing:
            parser.error(f"no such case: {', '.join(missing)}")
        cases = [case for case in cases if case.name in arguments.names]
    if arguments.list:
        for case in cases:
            print(f"{case.name:34} {case.quirk}")
        return 0
    if not (ROOT / "build" / "bin" / "snesref").exists():
        print("build the reference first (README.md, \"Use\")")
        return 2
    failed, passed = [], 0
    for case in cases:
        started = time.monotonic()
        problem = check_case(case, arguments.frames)
        seconds = time.monotonic() - started
        if problem is None:
            print(f"pass  {case.name:34} {seconds:5.1f}s", flush=True)
            passed += 1
            continue
        failed.append(case.name)
        print(f"FAIL  {case.name:34} {seconds:5.1f}s  ({case.quirk})", flush=True)
        print("      " + problem.replace("\n", "\n      "), flush=True)
        if not arguments.keep_going:
            break
    print(f"{passed} passed, {len(failed)} failed" + (f": {' '.join(failed)}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
