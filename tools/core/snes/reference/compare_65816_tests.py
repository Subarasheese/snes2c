"""
Name:        compare_65816_tests.py
Description: runs the lift of every 65816 opcode (w65816/lift.py, by w65816/interpreter.py) on the single-step
             tests of the SingleStepTests/65816 set, and compares what it leaves with what they say

Usage: python tools/core/snes/reference/compare_65816_tests.py [--tests DIR] [--cases N] [--opcode XX] [--show N]
The tests are not part of the project: git clone https://github.com/SingleStepTests/65816 build/hwtests/cpu65816
(MIT licence). Each file (v1/XX.n.json, native mode, v1/XX.e.json, emulation mode) holds 10,000 cases: a state
before one instruction (registers, flags, the bytes of memory it touches), the state after, and its bus cycles.

The check against LakeSnes's core (compare_65816_lift.py) finds where the lift and the emulator the C runs on
differ; this one checks both against a third account of the CPU. Compared after the instruction: every register,
the flags, E, every byte the test lists, and the number of bus cycles (the interpreter's accesses and idle cycles;
its samples of the interrupt lines take none).
"""
import argparse
import json
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CORE))
from w65816 import interpreter, lift  # noqa: E402
from w65816 import disassembler as dis  # noqa: E402

ROOT = CORE.parents[1]
TESTS = ROOT / "build" / "hwtests" / "cpu65816" / "v1"
REGISTERS = ("a", "x", "y", "s", "d", "dbr", "pbr", "pc")


class Memory:
    """The bytes a case lists; any other read is a byte the test did not expect the CPU to read (0)."""

    def __init__(self, written):
        self.written = written

    def read8(self, address):
        return self.written.get(address & 0xFFFFFF, 0)


class MachineMemory:
    """The interpreter's memory as the lifter reads it (a block move may have written over its own code)."""

    def __init__(self, machine):
        self.machine = machine

    def read8(self, address):
        return self.machine.byte(address & 0xFFFFFF)


def run(case):
    """(what the lift leaves, what the test says, the instruction's text) for one case."""
    before, after = case["initial"], case["final"]
    written = {address: value for address, value in before["ram"]}
    e = bool(before["e"])
    p = before["p"]
    m, x = (True, True) if e else (bool(p & 0x20), bool(p & 0x10))
    lifter = lift.lift(Memory(written), (before["pbr"] << 16) | before["pc"], m, x, e)
    flags = {name: p >> lift.FLAG_BITS[name] & 1 for name in lift.FLAGS}
    flags["e"] = before["e"]
    registers = [before[name] for name in REGISTERS]
    # (a state the CPU cannot be in, as the files give it: S's high byte is 1 in emulation mode, and X's and Y's
    # high bytes 0 with 8-bit index registers)
    if e:
        registers[3] = 0x100 | registers[3] & 0xFF
    if x:
        registers[1] &= 0xFF
        registers[2] &= 0xFF
    machine = interpreter.Machine(registers, flags, 0, dict(written))
    machine.run(lifter)
    start = (before["pbr"], before["pc"])
    for _ in range(0x10000):
        # (MVN and MVP move one byte and run again until A is $FFFF; the tests give the whole move)
        if lifter.instruction.opcode not in (0x44, 0x54) or (machine.regs[6], machine.regs[7]) != start:
            break
        lifter = lift.lift(MachineMemory(machine), (before["pbr"] << 16) | before["pc"], m, x, e)
        machine.run(lifter)
    p_ours = sum(machine.flags[name] << lift.FLAG_BITS[name] for name in lift.FLAGS)
    if machine.flags["e"]:
        p_ours |= 0x30      # (M and X read as set in emulation mode)
    ours = {name: machine.regs[k] for k, name in enumerate(REGISTERS)}
    ours.update(p=p_ours, e=machine.flags["e"])
    ours["ram"] = sorted((address, machine.byte(address)) for address, _ in after["ram"])
    ours["cycles"] = sum(1 for kind, _, _ in machine.accesses if kind != "K")
    theirs = {name: after[name] for name in REGISTERS}
    theirs.update(p=after["p"], e=after["e"], ram=sorted(tuple(pair) for pair in after["ram"]),
                  cycles=len(case["cycles"]))
    if theirs["e"]:
        theirs["p"] |= 0x30
    return ours, theirs, lifter.instruction.text


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--tests", default=str(TESTS), help="the folder of XX.n.json and XX.e.json")
    parser.add_argument("--cases", type=int, default=500, help="cases of each file (10,000 in all)")
    parser.add_argument("--opcode", type=lambda v: int(v, 16), action="append")
    parser.add_argument("--show", type=int, default=2, help="differences to print per file")
    arguments = parser.parse_args()
    folder = Path(arguments.tests)
    if not folder.is_dir():
        sys.exit(f"{folder} is missing: git clone https://github.com/SingleStepTests/65816 build/hwtests/cpu65816")

    total = failed = 0
    bad_files = 0
    for opcode in arguments.opcode or range(256):
        for mode in ("n", "e"):
            path = folder / f"{opcode:02x}.{mode}.json"
            if not path.exists():
                continue
            cases = json.loads(path.read_text())[:arguments.cases]
            differ = []
            for case in cases:
                total += 1
                try:
                    ours, theirs, text = run(case)
                except lift.Unsupported as error:
                    differ.append(f"{case['name']}: unsupported: {error}")
                    continue
                fields = [name for name in theirs if ours[name] != theirs[name]]
                if fields:
                    differ.append(f"{case['name']} {text}: " + ", ".join(
                        f"{name} {ours[name]!r} not {theirs[name]!r}" for name in fields))
            if differ:
                bad_files += 1
                failed += len(differ)
                print(f"{opcode:02X} {dis.OPCODES[opcode][0]} {'emulation' if mode == 'e' else 'native'}: "
                      f"{len(differ)} of {len(cases)} differ")
                for line in differ[:arguments.show]:
                    print("    " + line[:400])
    print(f"{total} cases: {failed} differ, in {bad_files} files")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
