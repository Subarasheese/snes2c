"""
Name:        compare_65816_lift.py
Description: runs every 65816 opcode on LakeSnes's core (oracle_65816_step) and on its lift (w65816/lift.py, run
             by w65816/interpreter.py) from random states, and compares what they leave and the accesses they make

Usage: python tools/core/snes/reference/compare_65816_lift.py [--cases N] [--seed S] [--opcode XX]
Needs build/bin/oracle_65816_step (snes/reference/reference.cmake).

For every opcode, under each setting the lift is made for (M and X: 8/8, 8/16, 16/8, 16/16 in native mode; and
emulation mode, M and X set), N cases: random registers (X and Y 8 bits when X is set; S in page 1 in emulation
mode; D 0 for a quarter of the cases), a random status register around M and X (D, the decimal flag, included), a
random program address, the opcode followed by three random bytes, and memory that holds a pattern of a random
seed; an NMI pending or an IRQ line held in some of them. Compared after the instruction: every register, every
flag, E, whether the CPU waits (WAI) or stopped (STP), whether an interrupt is wanted, and every bus cycle in
order: reads (the instruction's own fetches too) and writes with their address and byte, idle cycles, and where
the interrupt lines were sampled.
"""
import argparse
import random
import subprocess
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CORE))
from w65816 import interpreter, lift  # noqa: E402
from w65816 import disassembler as dis  # noqa: E402

ROOT = CORE.parents[1]
ORACLE = ROOT / "build" / "bin" / ("oracle_65816_step.exe" if sys.platform == "win32" else "oracle_65816_step")
SETTINGS = ((True, True, False), (True, False, False), (False, True, False), (False, False, False),
            (True, True, True))


class Memory:
    def __init__(self, seed, written):
        self.seed, self.written = seed, written

    def read8(self, address):
        address &= 0xFFFFFF
        value = self.written.get(address)
        return value if value is not None else interpreter.pattern(self.seed, address)


def make_case(rng, opcode, m, x, e):
    a = rng.getrandbits(16)
    xr, yr = rng.getrandbits(16), rng.getrandbits(16)
    if x:
        xr &= 0xFF
        yr &= 0xFF
    s = rng.getrandbits(16)
    if e:
        s = 0x100 | (s & 0xFF)
    d = 0 if rng.random() < 0.25 else rng.getrandbits(16)
    db, pb, pc = rng.getrandbits(8), rng.getrandbits(8), rng.getrandbits(16)
    p = rng.getrandbits(8) & ~0x30 | (0x20 if m else 0) | (0x10 if x else 0)
    seed = rng.getrandbits(63)
    code = [opcode] + [rng.getrandbits(8) for _ in range(3)]
    written = {(pb << 16) | ((pc + i) & 0xFFFF): b for i, b in enumerate(code)}
    lines = rng.choice((0, 0, 0, 1, 2, 3))
    return dict(seed=seed, a=a, x=xr, y=yr, s=s, d=d, db=db, pb=pb, pc=pc, p=p, e=int(e), lines=lines,
                written=written)


def oracle_line(case):
    cells = [f"{case['seed']:x}"] + [f"{case[k]:x}" for k in ("a", "x", "y", "s", "d", "db", "pb", "pc", "p", "e",
                                                               "lines")]
    cells.append(f"{len(case['written']):x}")
    cells += [f"{a:x}:{v:x}" for a, v in case["written"].items()]
    return " ".join(cells)


def run_lift(case, m, x, e):
    memory = Memory(case["seed"], case["written"])
    address = (case["pb"] << 16) | case["pc"]
    lifter = lift.lift(memory, address, m, x, e)
    regs = [case["a"], case["x"], case["y"], case["s"], case["d"], case["db"], case["pb"], case["pc"]]
    flags = {name: case["p"] >> lift.FLAG_BITS[name] & 1 for name in lift.FLAGS}
    flags["e"] = case["e"]
    machine = interpreter.Machine(regs, flags, case["seed"], case["written"], nmi=bool(case["lines"] & 1),
                                  irq=bool(case["lines"] & 2))
    machine.run(lifter)
    p = sum(machine.flags[name] << lift.FLAG_BITS[name] for name in lift.FLAGS)
    fetched = {(case["pb"] << 16) | ((case["pc"] + i) & 0xFFFF) for i in range(lifter.instruction.length)}
    state = (f"{machine.regs[0]:04X} {machine.regs[1]:04X} {machine.regs[2]:04X} {machine.regs[3]:04X} "
             f"{machine.regs[4]:04X} {machine.regs[5]:02X} {machine.regs[6]:02X} {machine.regs[7]:04X} {p:02X} "
             f"{machine.flags['e']} {int('wai' in machine.effects)} {int('stp' in machine.effects)} "
             f"{int(machine.int_wanted)}")
    accesses = [k if k in "IK" else f"{k}:{a:06X}:{v:02X}" for k, a, v in machine.accesses]
    return state, accesses, fetched, lifter


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--cases", type=int, default=200)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--opcode", type=lambda v: int(v, 16), action="append")
    parser.add_argument("--show", type=int, default=3, help="differences to print per opcode and setting")
    arguments = parser.parse_args()
    if not ORACLE.exists():
        sys.exit(f"{ORACLE} is missing: build the reference tools first")

    rng = random.Random(arguments.seed)
    opcodes = arguments.opcode or range(256)
    jobs = []
    for opcode in opcodes:
        for m, x, e in SETTINGS:
            for _ in range(arguments.cases):
                jobs.append((opcode, m, x, e, make_case(rng, opcode, m, x, e)))
    result = subprocess.run([str(ORACLE)], input="\n".join(oracle_line(job[4]) for job in jobs) + "\n",
                            capture_output=True, text=True, check=True)
    answers = result.stdout.splitlines()
    if len(answers) != len(jobs):
        sys.exit(f"the oracle answered {len(answers)} of {len(jobs)} cases")

    failures = {}
    for (opcode, m, x, e, case), answer in zip(jobs, answers):
        fields = answer.split()
        state_theirs = " ".join(fields[:13])
        try:
            state_ours, accesses_ours, fetched, lifter = run_lift(case, m, x, e)
        except lift.Unsupported as error:
            failures.setdefault((opcode, m, x, e), []).append(f"unsupported: {error}")
            continue
        accesses_theirs = fields[13:]
        if state_ours != state_theirs or accesses_ours != accesses_theirs:
            failures.setdefault((opcode, m, x, e), []).append(
                f"{lifter.instruction.text}  from {oracle_line(case).split(' 4 ')[0]}\n"
                f"        core: {state_theirs} {' '.join(accesses_theirs)}\n"
                f"        lift: {state_ours} {' '.join(accesses_ours)}")

    total = len(jobs)
    failed = sum(len(v) for v in failures.values())
    for (opcode, m, x, e), lines in sorted(failures.items()):
        name = dis.OPCODES[opcode][0]
        print(f"{opcode:02X} {name} m={int(m)} x={int(x)} e={int(e)}: {len(lines)} of {arguments.cases} differ")
        for line in lines[:arguments.show]:
            print("    " + line)
    print(f"{total} cases, {len(opcodes)} opcodes x {len(SETTINGS)} settings: {failed} differ "
          f"({len(failures)} opcode settings)")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
