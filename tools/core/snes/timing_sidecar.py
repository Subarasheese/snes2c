"""
Name:        timing_sidecar.py
Description: the readable C without its timing, and the timing beside it in a file of its own, merged back for the build
Version:     0.1.0
Created:     09-12-2026
Modified:    09-12-2026

The C decompile_65816.py writes runs the game as the console does, to the cycle: where a block of the timing model
starts (snes_block), what each stretch of code costs (cycles, cycles_if, access_cycles), what the data bus holds
before a read of nothing (open_bus), the widths the runtime keeps (set_widths), the checks of what the passes took
as given (binary_stack_sum), around a branch's condition the cost of taking it (taken), and which of the direct
page's accesses pay its cost and which order a read-modify-write writes in (page_read16 and the like,
w65816/words.py). None of it is the game's logic, and it fills a function's lines.

split() takes it out: each line that is one of those calls leaves the file, each "taken(condition)" becomes the
condition, and the accesses are spelled as what they read and write (direct_write16 for page_write16 and
direct_write16_high_first: the C one reads compiles as it is, without the timing). What it took goes to a sidecar, NAME.timing beside NAME.c, function by function: for each line it left
out, the place it goes back to (before the n-th line the readable function keeps), and for each line it changed,
that line as it was. merge() puts it all back, the C the build compiles, and refuses where the readable file no
longer has what a line of the sidecar names (a line it changed, edited since: the timing there has to be placed
again by hand).

The writer splits what it writes and checks that merging gives back, byte for byte, the C it wrote; the builds
(check_c.py, diff_functions.py, the ports' port.cmake) compile the merged C.

    python3 tools/core/snes/timing_sidecar.py split DIR            (in place: NAME.c readable, NAME.timing)
    python3 tools/core/snes/timing_sidecar.py merge DIR OUT        (OUT: the C to build, DIR's other files copied)
"""
import argparse
import hashlib
import re
import shutil
import sys
from pathlib import Path

# the calls a line of timing is made of (the whole statement, alone on its line)
TIMING_CALLS = ("snes_block", "cycles", "cycles_if", "access_cycles", "open_bus", "set_widths", "binary_stack_sum",
                "branch_taken", "fetch_cycles")
TIMING_LINE = re.compile(r"^\s*(?:" + "|".join(TIMING_CALLS) + r")\(.*\);\s*$")
FUNCTION_START = re.compile(r"^[A-Za-z_][^;()]*\b([A-Za-z_]\w*)\(.*\)\s*$")
TAKEN = "taken("
SUFFIX = ".timing"
HEADER = ("# the timing the readable C leaves out (timing_sidecar.py): per function, \"+ N\" a line that goes before "
          "the function's line N (0: the line that names it), \"= N MARK\" the function's line N as the build has it, "
          "MARK a hash of the line one reads there")


# the accesses whose spelling says their time and nothing more (w65816/words.py): the C one reads names what they
# read and write, as the direct page's accesses that pay its cost do
RESPELL = re.compile(r"\bpage_(read16|read24|write16)\(|\b(\w+_write16)_high_first\(")


class MergeError(Exception):
    pass


EQUALITY = (" == ", " != ")
RELATION = {" < ": " >= ", " >= ": " < ", " > ": " <= ", " <= ": " > "}
LOWER = (" & ", " | ", " ^ ", " && ", " || ", " ? ", " = ")      # what binds looser than == (or is no comparison)


def top_level(text):
    """The places of 'text' outside any parentheses: (index, operator) of each operator above that is there."""
    found, depth = [], 0
    k = 0
    while k < len(text):
        c = text[k]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif depth == 0 and c == " ":
            for operator in EQUALITY + tuple(RELATION) + LOWER:
                if text.startswith(operator, k):
                    found.append((k, operator))
                    break
        k += 1
    return found


def whole_parens(text):
    text = text.strip()
    while text.startswith("(") and text.endswith(")"):
        depth = 0
        for k, c in enumerate(text):
            depth += {"(": 1, ")": -1}.get(c, 0)
            if depth == 0 and k < len(text) - 1:
                return text
        text = text[1:-1].strip()
    return text


def negated(text):
    """The C condition that holds where 'text' does not: the comparison the other way round where that says it,
    else !(text)."""
    text = whole_parens(text)
    operators = top_level(text)
    if not operators or any(operator in LOWER for _, operator in operators):
        return f"!({text})" if operators or not re.fullmatch(r"[\w.\[\]]+", text) else f"!{text}"
    equalities = [(k, operator) for k, operator in operators if operator in EQUALITY]
    if equalities:
        k, operator = equalities[-1]        # (== and != group from the left: the last one is the outermost)
        left, right = text[:k], text[k + len(operator):]
        if operator == " == " and right == "0u" and top_level(whole_parens(left)) \
                and all(o in EQUALITY or o in RELATION for _, o in top_level(whole_parens(left))):
            return left     # (a comparison that is 0: the comparison not 0)
        return f"{left}{' != ' if operator == ' == ' else ' == '}{right}"
    if len(operators) == 1:
        k, operator = operators[0]
        return f"{text[:k]}{RELATION[operator]}{text[k + len(operator):]}"
    return f"!({text})"


def untaken(line):
    """The line with each taken(condition) the condition alone, and taken(condition) == 0u the condition's
    opposite."""
    out = []
    position = 0
    while True:
        start = line.find(TAKEN, position)
        if start < 0 or (start > 0 and (line[start - 1].isalnum() or line[start - 1] == "_")):
            if start < 0:
                out.append(line[position:])
                return "".join(out)
            out.append(line[position:start + len(TAKEN)])
            position = start + len(TAKEN)
            continue
        depth, end = 1, start + len(TAKEN)
        while depth:
            depth += {"(": 1, ")": -1}.get(line[end], 0)
            end += 1
        out.append(line[position:start])
        inner = untaken(line[start + len(TAKEN):end - 1])
        if line.startswith(" == 0u", end) and not line.startswith(" == 0u ==", end):
            out.append(negated(inner))
            end += len(" == 0u")
        else:
            out.append(inner)
        position = end


CONDITION = re.compile(r"^(\s*(?:if|else if|while|\} while) \()(.*)(\);?)$")


def plain_condition(line):
    """A condition that is a comparison said to be 0 ("if (a >= 0x10u == 0u)") as the comparison the other way
    round ("if (a < 0x10u)")."""
    found = CONDITION.match(line)
    if not found or not found.group(2).endswith(" == 0u"):
        return line
    condition = found.group(2)
    operators = top_level(condition)
    if not operators or operators[-1] != (len(condition) - len(" == 0u"), " == ") \
            or any(operator in LOWER for _, operator in operators):
        return line
    left = condition[:-len(" == 0u")]
    inner = top_level(whole_parens(left))
    if not inner or any(operator in LOWER for _, operator in inner):
        return line
    return found.group(1) + negated(left) + found.group(3)


def readable(line):
    """The line as the C one reads has it."""
    if TAKEN in line:
        line = untaken(line)
    if line.endswith((" == 0u)", " == 0u);")):
        line = plain_condition(line)
    if "page_" in line or "_high_first(" in line:
        line = RESPELL.sub(lambda found: f"direct_{found.group(1)}(" if found.group(1) else
                           f"{found.group(2).replace('page_', 'direct_')}(", line)
    return line


def functions_of(lines):
    """(name, first line, last line) of each function: from the line that names it to its closing brace."""
    found = []
    index = 0
    while index < len(lines):
        match = FUNCTION_START.match(lines[index])
        if match and index + 1 < len(lines) and lines[index + 1] == "{":
            end = lines.index("}", index + 1)
            found.append((match.group(1), index, end))
            index = end
        index += 1
    return found


CONTROL = re.compile(r"^\s*(?:if|while|for|else if|switch)\b")


def braceless(lines, gone):
    """A body of one statement without braces that is timing: after 'else', the 'else' goes with it; after an if,
    a loop or a switch, the line stays (the C one reads would otherwise take the next statement for the body)."""
    for index in sorted(gone):
        if index == 0 or index - 1 in gone:
            continue
        before = lines[index - 1]
        if before.strip() == "else":
            gone.add(index - 1)
        elif CONTROL.match(before) and not before.rstrip().endswith(("{", ";")):
            gone.discard(index)


def empty_blocks(lines, gone):
    """The 'else { }' that hold nothing but timing: they go too (indices into 'lines', added to 'gone')."""
    changed = True
    while changed:
        changed = False
        for index, line in enumerate(lines):
            if index in gone or line.strip() != "else" or index + 1 >= len(lines) or lines[index + 1].strip() != "{":
                continue
            indent = lines[index + 1][:len(lines[index + 1]) - len(lines[index + 1].lstrip())]
            close = next((k for k in range(index + 2, len(lines)) if lines[k] == indent + "}"), None)
            if close is not None and all(k in gone for k in range(index + 2, close)):
                gone.update((index, index + 1, close))
                changed = True


def split(text):
    """(readable C, sidecar) of the C the writer wrote."""
    lines = text.split("\n")
    sidecar = [HEADER]
    gone = {index for index, line in enumerate(lines) if TIMING_LINE.match(line)}
    braceless(lines, gone)
    empty_blocks(lines, gone)
    kept = []
    for name, first, last in functions_of(lines):
        entries = []
        number = 0
        kept_lines = []
        for index in range(first, last + 1):
            if index in gone:
                entries.append(f"+ {number} {lines[index]}")
                continue
            if readable(lines[index]) != lines[index]:
                entries.append(f"= {number} {mark(readable(lines[index]))} {lines[index]}")
            kept_lines.append(readable(lines[index]))
            number += 1
        if entries:
            sidecar.append(f"function {name} {mark(chr(10).join(kept_lines))}")
            sidecar += entries
    for index, line in enumerate(lines):
        if index not in gone:
            kept.append(readable(line))
    stray = [lines[index] for index in gone
             if not any(first <= index <= last for _, first, last in functions_of(lines))]
    if stray:
        raise MergeError(f"timing outside a function: {stray[0]!r}")
    return "\n".join(kept), "\n".join(sidecar) + "\n"


def mark(line):
    """A short mark of a line of the C one reads: where a sidecar's line stands for it, merge() checks that the line
    is still the one it was written for (not edited since) whatever the rules that wrote it (readable())."""
    return hashlib.sha1(line.encode("utf-8")).hexdigest()[:8]


MARKED = re.compile(r"^([0-9a-f]{8}) (.*)$", re.S)


def merge(text, sidecar, where="the file"):
    """The C the build compiles: the readable C 'text' with its sidecar's timing put back."""
    lines = text.split("\n")
    wanted = {}
    marks = {}          # (each function's mark of its lines as one reads them, where the sidecar has it)
    current = None
    for line in sidecar.split("\n"):
        if not line or line.startswith("#"):
            continue
        if line.startswith("function "):
            name, _, function_mark = line[len("function "):].partition(" ")
            current = wanted.setdefault(name, [])
            if function_mark:
                marks[name] = function_mark
            continue
        kind, number, rest = line[0], int(line[2:].split(" ", 1)[0]), line[2:].split(" ", 1)[1] if " " in line[2:] \
            else ""
        current.append((kind, number, rest))
    out = list(lines)
    # (from the last function up, so that each one's lines stand where functions_of found them)
    for name, first, last in reversed(functions_of(lines)):
        entries = wanted.pop(name, [])
        if not entries:
            continue
        body = lines[first:last + 1]
        if name in marks and mark("\n".join(body)) != marks[name]:
            raise MergeError(f"{where}: {name} is not the function its timing was written for (edited since?): "
                             f"write the C again, or place its timing again by hand")
        before = {}
        changed = {}
        for kind, number, rest in entries:
            if kind == "+":
                before.setdefault(number, []).append(rest)
            else:
                changed[number] = rest
        merged = []
        for number, line in enumerate(body):
            merged += before.pop(number, [])
            if number in changed:
                timed = changed.pop(number)
                marked = MARKED.match(timed)
                if marked:      # (a sidecar that marks the line it stands for)
                    timed = marked.group(2)
                    if mark(line) != marked.group(1):
                        raise MergeError(f"{where}: {name}: its line {number} is not the one the timing was "
                                         f"written for (edited since?): {line.strip()!r}")
                elif readable(timed) != line:
                    raise MergeError(f"{where}: {name}: its line {number} is not the one the timing was written "
                                     f"for: {line.strip()!r}, not {readable(timed).strip()!r}")
                line = timed
            merged.append(line)
        if before or changed:
            raise MergeError(f"{where}: {name}: the timing names lines past its end ({len(body)} lines)")
        out[first:last + 1] = merged
    if wanted:
        raise MergeError(f"{where}: no function {sorted(wanted)[0]} for its timing")
    return "\n".join(out)


def split_dir(directory):
    """Splits each .c of 'directory' in place, checking that merging gives back what it was. Returns how many
    lines went to the sidecars."""
    moved = 0
    for path in sorted(Path(directory).rglob("*.c")):
        text = path.read_text(encoding="utf-8")
        plain, sidecar = split(text)
        if merge(plain, sidecar, str(path)) != text:
            raise MergeError(f"{path}: merging does not give back the C written")
        path.write_text(plain, encoding="utf-8")
        timing = path.with_suffix(SUFFIX)
        if sidecar.count("\n") > 1:
            timing.write_text(sidecar, encoding="utf-8")
            moved += sum(1 for line in sidecar.split("\n") if line.startswith("+ "))
        elif timing.exists():
            timing.unlink()
    return moved


def merge_dir(directory, out):
    """The C to build from 'directory' into 'out': each .c merged with its sidecar, the other files copied.
    Files 'out' has that are not 'directory''s go; one whose merged text is the same is not written again (the
    build's times stay)."""
    directory, out = Path(directory), Path(out)
    written = set()
    for path in sorted(directory.rglob("*")):
        if path.is_dir() or path.suffix == SUFFIX:
            continue
        target = out / path.relative_to(directory)
        target.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".c" and path.with_suffix(SUFFIX).exists():
            text = merge(path.read_text(encoding="utf-8"), path.with_suffix(SUFFIX).read_text(encoding="utf-8"),
                         str(path))
        else:
            text = path.read_text(encoding="utf-8")
        if not target.exists() or target.read_text(encoding="utf-8") != text:
            target.write_text(text, encoding="utf-8")
        written.add(target)
    for path in sorted(out.rglob("*"), reverse=True):
        if path.is_file() and path not in written:
            path.unlink()
    return out


def has_sidecars(directory):
    return any(Path(directory).rglob("*" + SUFFIX))


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1].strip())
    commands = parser.add_subparsers(dest="command", required=True)
    one = commands.add_parser("split")
    one.add_argument("directory")
    two = commands.add_parser("merge")
    two.add_argument("directory")
    two.add_argument("out")
    arguments = parser.parse_args()
    try:
        if arguments.command == "split":
            print(f"{split_dir(arguments.directory)} lines of timing moved to the sidecars")
        else:
            merge_dir(arguments.directory, arguments.out)
    except MergeError as problem:
        sys.exit(str(problem))


if __name__ == "__main__":
    main()
