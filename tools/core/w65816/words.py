"""
Name:        words.py
Description: a 16- or 24-bit value the 65816 reads or writes a byte at a time, written as one access in the C

The 65816 reads a 16-bit value as two bytes, the low one first, and the C the writer prints does so too: where the
address is not work RAM's (the direct page, the ROM, the board's registers, an address only the running code
knows), each byte is a call of its own, with its time,

    t5 = direct_read8(dp, 0xBu);
    t6 = bus_read8((dp + 0xCu) & 0xFFFFu);
    t7 = t5 | ((uint32_t)t6 << 8);

fold_words() writes it as one access, t7 = direct_read16(dp, 0xBu), and two writes of a value's bytes as one
write. The runtime's 16-bit access (snes_runtime.h) is the same two accesses in the same order, the time of each
with it: the C runs as it did. Two accesses go together only on adjacent lines, the second at the first's address
plus one (the same terms, the constant one more), wrapping where the second wraps; the bytes read go together
only where they are each used once, in the value made of them. A read-modify-write instruction writes its high
byte first: those writes are the *_high_first accesses. 24-bit pointers (three reads) are read the same way.

The board's registers read or written as a pair go together too (snes_read16(APUIO0): the runtime's 16-bit
access is the two byte accesses, low first, as the code made them). Where the bytes' value is used inside an
expression, the 16-bit read stands for it only where the types make that the same: a cast to 16 bits, or a sum or
comparison with an unsigned number that is the whole statement's value or condition.

Two more things the bytes leave: a temporary read only to go into a variable, with nothing but timing between
('t1 = direct_read8(dp, 0x12u); x = t1;'), is read into the variable; and a flag set from a constant, a comparison
of two numbers ('zero = 0x50u == 0u;'), is the number it comes to.

The spellings: direct_* at D + offset, the direct page's cost first (the direct page's low byte not 0); page_* the
same without that cost (the instruction's later accesses); bus_* at an address of 24 bits; bank0_* at one that
wraps at 16 bits that is not the direct page's. Where the timing is apart from the C one reads
(snes/timing_sidecar.py), that C says direct_* for the page_* ones and leaves out _high_first: what is read and
written is the same.
"""
import re
from pathlib import Path

# the address terms that are numbers by their name: the ROM's tables and the board's registers
NAMED = re.compile(r"^rom_([0-9A-F]{6})_ADDRESS$")
LITERAL = re.compile(r"^(0x[0-9A-Fa-f]+|\d+)u?$")
DIRECT_REGISTER = re.compile(r"^dp(_\d+)?$")

READ = re.compile(r"\b(direct|bus|snes)_read8\(")
WRITE = re.compile(r"^(\s*)(direct|bus|snes)_write8\((.*)\);$")
# the access that may come second, after one of each kind: the direct page's cost is paid once, by the first
SECOND = {"direct": "bus", "bus": "bus", "snes": "snes"}
# (a value made of the two bytes, "(lo | ((uint32_t)hi << 8))", the one operand of a sum or comparison with an
# unsigned number that is a whole statement's value or a whole condition: the 16 bits alone are the same there,
# converted to unsigned as the bytes' value was)
OPERATOR = r"(?:[-+&|^]|==|!=|<=|>=|<|>)"
NUMBER = r"(?:0x[0-9A-Fa-f]+|\d+)u"


def with_unsigned(line, value):
    """Whether 'value' (parenthesized) is in 'line' only as such an operand."""
    v = re.escape(value)
    return bool(re.fullmatch(rf"\s*\w+ = {v} {OPERATOR} {NUMBER};", line)
                or re.fullmatch(rf"\s*(?:if|while|\}} while) \({v} {OPERATOR} {NUMBER}\)\)?;?", line)
                or re.fullmatch(rf"\s*(?:if|while|\}} while) \({NUMBER} {OPERATOR} {v}\)\)?;?", line))
ASSIGN = re.compile(r"^(\s*)(\w+) = (.*);$")
# a call in an address or a value: a function's (lower case), which the access's two bytes would make twice and
# the 16-bit access once; the memory's macros (RAM16(...), upper case) only read
CALL = re.compile(r"\b(?!uint\d+_t\b)[a-z_]\w*\(")
DECLARATION = re.compile(r"^\t(uint8_t|uint16_t|uint32_t) (.*);$")


def balanced(text, start):
    """The index just past the parenthesis that closes the one open at 'start' - 1."""
    depth = 1
    k = start
    while depth:
        depth += {"(": 1, ")": -1}.get(text[k], 0)
        k += 1
    return k


def top_split(text, separator):
    """'text' split at 'separator' where no parenthesis is open."""
    parts, depth, start, k = [], 0, 0, 0
    while k < len(text):
        c = text[k]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
        elif depth == 0 and text.startswith(separator, k):
            parts.append(text[start:k])
            k += len(separator)
            start = k
            continue
        k += 1
    parts.append(text[start:])
    return parts


def strip_parens(text):
    text = text.strip()
    while text.startswith("(") and balanced(text, 1) == len(text):
        text = text[1:-1].strip()
    return text


class Address:
    """An access's address: its terms other than numbers (sorted), the numbers' sum, and where it wraps
    (0xFFFF, 0xFFFFFF, None: the writer saw it could not)."""

    def __init__(self, terms, constant, mask):
        self.terms, self.constant, self.mask = terms, constant, mask

    def follows(self, low):
        """Whether this is the address of the byte after 'low''s, wrapping as 'low''s would: at 16 bits as the
        direct page does (the low byte's address written without the wrap only where it is D itself), or as the
        bus does, at 24 bits (the bus keeps 24 bits of any address: written with the wrap or without, the same)."""
        if self.terms != low.terms or self.constant != low.constant + 1:
            return False
        if self.mask == 0xFFFF:
            return low.mask == 0xFFFF or (low.mask is None and low.constant == 0 and len(low.terms) == 1
                                          and DIRECT_REGISTER.match(low.terms[0]) is not None)
        return low.mask != 0xFFFF


def value_of(term, registers):
    term = strip_parens(term)
    found = LITERAL.match(term)
    if found:
        return int(found.group(1), 0)
    found = NAMED.match(term)
    if found:
        return int(found.group(1), 16)
    return registers.get(term)


def address_of(text, registers):
    """Address of a bus access's argument, or None."""
    text = strip_parens(text)
    mask = None
    parts = top_split(text, " & ")
    if len(parts) == 2 and parts[1].strip() in ("0xFFFFu", "0xFFFFFFu"):
        mask = int(parts[1].strip().rstrip("u"), 16)
        text = strip_parens(parts[0])
    elif len(parts) != 1:
        return None
    terms, constant = [], 0
    for term in top_split(text, " + "):
        value = value_of(term, registers)
        if value is None:
            terms.append(strip_parens(term))
        else:
            constant += value
    return Address(sorted(terms), constant, mask)


def access(text, start, registers):
    """The access whose call starts at 'start' in 'text' (at its name): (kind, its arguments' text, its address,
    the index past its call)."""
    open_at = text.index("(", start) + 1
    end = balanced(text, open_at)
    arguments = text[open_at:end - 1]
    kind = text[start:text.index("_", start)]
    if CALL.search(arguments):
        return kind, arguments, None, end
    if kind == "direct":
        register, offset = top_split(arguments, ", ")[:2]
        address = address_of(f"{register} + {offset}", registers)
        address.mask = 0xFFFF
        return kind, arguments, address, end
    return kind, arguments, address_of(top_split(arguments, ", ")[0], registers), end


def spelling(kind, address, wrap):
    """The 16/24-bit access's prefix, for a first access of 'kind' whose address is 'address', the next byte's
    wrapping at 'wrap': (prefix, the direct page's register for page_*), or (None, None) where there is no such
    access (the board's registers', snes_*, have none that wraps at 16 bits)."""
    if kind == "direct":
        return "direct", None
    if kind == "snes":
        return ("snes", None) if wrap != 0xFFFF else (None, None)
    if wrap == 0xFFFF:
        registers = [term for term in address.terms if DIRECT_REGISTER.match(term)]
        if len(registers) == 1:
            return "page", registers[0]
        return "bank0", None
    return "bus", None


def first_address(kind, arguments, address, prefix, register):
    """The arguments that say the 16-bit access's address, from the first access's."""
    if prefix == "direct":
        return ", ".join(top_split(arguments, ", ")[:2])
    if prefix == "page":
        rest = [term for term in address.terms if term != register]
        offset = " + ".join(rest + ([number(address.constant)] if address.constant or not rest else []))
        return f"{register}, {offset}"
    return top_split(arguments, ", ")[0]


def pair_spellings(low, high):
    """The ways the printer writes the 16-bit value of the bytes 'low' and 'high', each with what stands for it once
    'low' holds the 16 bits: unsigned ((uint32_t)high << 8: the same as (uint32_t)low), or an int (high << 8, when
    it cannot overflow one: the uint16_t low, which C makes the same int)."""
    return ((f"{low} | ((uint32_t){high} << 8)", f"(uint32_t){low}"), (f"{low} | ({high} << 8)", low))


def shifted_in(value, low, count):
    """INNER where 'value' is low | ((uint32_t)INNER << count) or low | (INNER << count), else None."""
    for head in (f"{low} | ((uint32_t)", f"{low} | ("):
        if value.startswith(head) and value.endswith(f" << {count})"):
            inner = value[len(head):-len(f" << {count})")]
            if not inner.startswith("(uint32_t)"):
                return inner
    return None


def declared_types(lines):
    """name -> its type, from the function's declarations."""
    types = {}
    for line in lines:
        found = DECLARATION.match(line)
        if found:
            for part in top_split(found.group(2), ", "):
                types[part.split(" = ")[0].strip()] = found.group(1)
    return types


def retype(lines, name, kind):
    """The declaration of 'name' moved to a 'kind' one (None: removed)."""
    for k, line in enumerate(lines):
        found = DECLARATION.match(line)
        if not found:
            continue
        parts = top_split(found.group(2), ", ")
        kept = [part for part in parts if part.split(" = ")[0].strip() != name]
        if len(kept) != len(parts):
            if kept:
                lines[k] = f"\t{found.group(1)} {', '.join(kept)};"
            else:
                del lines[k]
            break
    if kind is None:
        return
    for k, line in enumerate(lines):
        found = DECLARATION.match(line)
        if found and found.group(1) == kind:
            lines[k] = f"\t{kind} {found.group(2)}, {name} = 0;"
            return
    at = next(k for k, line in enumerate(lines) if line == "{") + 1
    lines.insert(at, f"\t{kind} {name} = 0;")


def uses(lines, name):
    """How many times the code (not the declarations) names 'name'."""
    pattern = re.compile(r"\b" + re.escape(name) + r"\b")
    return sum(len(pattern.findall(line)) for line in lines if not DECLARATION.match(line))


def number(value):
    """A number as the writer prints it."""
    return f"0x{value:X}u" if value > 9 else f"{value}u"


def lone_read(line, registers):
    """'tA = READ8(...);': (indent, tA, kind, arguments, address), or None."""
    found = ASSIGN.match(line)
    if not found:
        return None
    value = found.group(3)
    read = READ.match(value)
    if not read:
        return None
    kind, arguments, address, end = access(value, 0, registers)
    if end != len(value) or address is None:
        return None
    return found.group(1), found.group(2), kind, arguments, address


def fold_reads(lines, registers):
    """One pass of the reads' folds; returns how many."""
    count = 0
    k = 0
    while k + 1 < len(lines):
        first = lone_read(lines[k], registers)
        if first is None:
            k += 1
            continue
        indent, low, kind, arguments, address = first
        following = lines[k + 1]
        # (tB = tA | ((uint32_t)READ8(next) << 8);  then perhaps  tC = tB | ((uint32_t)READ8(next) << 16);)
        found = ASSIGN.match(following)
        inner = shifted_in(found.group(3), low, 8) if found and found.group(1) == indent else None
        if inner is not None and uses(lines, low) == 2:
            if READ.match(inner) and inner.startswith(SECOND[kind] + "_"):
                _, _, high, end = access(inner, 0, registers)
                prefix, register = spelling(kind, address, high.mask if high is not None else None)
                if end == len(inner) and high is not None and high.follows(address) and prefix is not None \
                        and (prefix != "snes" or found.group(3).count("<<") == 1):
                    where = first_address(kind, arguments, address, prefix, register)
                    word = found.group(2)
                    size, span = 16, 2
                    if k + 2 < len(lines):
                        third = ASSIGN.match(lines[k + 2])
                        inner = shifted_in(third.group(3), word, 16) if third and third.group(1) == indent else None
                        if inner is not None and uses(lines, word) == 2:
                            if READ.match(inner) and inner.startswith(SECOND[kind] + "_") and prefix != "snes":
                                _, _, top, end = access(inner, 0, registers)
                                if end == len(inner) and top is not None and top.follows(high):
                                    size, span, word = 24, 3, third.group(2)
                    lines[k:k + span] = [f"{indent}{word} = {prefix}_read{size}({where});"]
                    retype(lines, low, None)
                    if span == 3:
                        retype(lines, found.group(2), None)
                    count += 1
                    continue
        # (tA = READ8(a); tB = READ8(a + 1); ... the value tA | ((uint32_t)tB << 8) once)
        second = lone_read(following, registers)
        prefix = None
        if second is not None:
            prefix, register = spelling(kind, address, second[4].mask)
        if second is not None and second[0] == indent and second[2] == SECOND[kind] and prefix is not None \
                and second[4].follows(address) and uses(lines, low) == 2 and uses(lines, second[1]) == 2:
            where = first_address(kind, arguments, address, prefix, register)
            high = second[1]
            rest = "\n".join(lines[k + 2:])
            # (the value of the two bytes as the printer has it: unsigned, or an int where the shift cannot
            # overflow one, whose place a uint16_t takes as the same int)
            bare, widened = next(((text, kept) for text, kept in pair_spellings(low, high) if rest.count(text) == 1),
                                 (None, None))
            cast = f"(uint16_t)({bare})"
            if bare is not None:
                at = next(j for j in range(k + 2, len(lines)) if bare in lines[j])
                whole = ASSIGN.match(lines[at])
                if whole and whole.group(1) == indent and whole.group(3) in (bare, cast) \
                        and whole.group(2) in declared_types(lines) \
                        and not any(re.search(r"\b" + re.escape(whole.group(2)) + r"\b", lines[j])
                                    for j in range(k, at)):
                    # (the value is a statement of its own: its variable gets the read, where the first byte was)
                    word = whole.group(2)
                    del lines[at]
                    lines[k:k + 2] = [f"{indent}{word} = {prefix}_read16({where});"]
                    retype(lines, low, None)
                    retype(lines, high, None)
                elif lines[at].endswith(f" = {bare};") or lines[at].endswith(f" = {cast};"):
                    # (the value is all that is stored: the 16 bits are the same in a uint16_t)
                    lines[at] = lines[at][:lines[at].rindex(" = ")] + f" = {low};"
                    lines[k:k + 2] = [f"{indent}{low} = {prefix}_read16({where});"]
                    retype(lines, high, None)
                    retype(lines, low, "uint16_t")
                elif cast in lines[at] or with_unsigned(lines[at], f"({bare})"):
                    # (a 16-bit value in an expression: the first byte's variable holds the 16 bits; the value
                    # made of the bytes is unsigned, and a uint16_t alone would be an int, so only where it was
                    # cast, or where an unsigned number beside it makes it unsigned again)
                    lines[at] = lines[at].replace(cast, low).replace(f"({bare})", low)
                    lines[k:k + 2] = [f"{indent}{low} = {prefix}_read16({where});"]
                    retype(lines, high, None)
                    retype(lines, low, "uint16_t")
                elif f"({bare})" in lines[at]:
                    # (elsewhere in an expression: the 16 bits as the value the bytes made, of its type)
                    lines[at] = lines[at].replace(f"({bare})", widened)
                    lines[k:k + 2] = [f"{indent}{low} = {prefix}_read16({where});"]
                    retype(lines, high, None)
                    retype(lines, low, "uint16_t")
                else:
                    k += 1
                    continue
                count += 1
                continue
        k += 1
    return count


def lone_write(line, registers):
    """'WRITE8(address, value);': (indent, kind, arguments, address, value), or None."""
    found = WRITE.match(line)
    if not found:
        return None
    text = line.strip()[:-1]
    kind, arguments, address, end = access(text, 0, registers)
    if end != len(text) or address is None:
        return None
    parts = top_split(arguments, ", ")
    return found.group(1), kind, ", ".join(parts[:-1]), address, parts[-1].strip()


def word_value(low, high, types):
    """The 16-bit value whose low byte is written as 'low' and high byte as 'high', or None."""
    if not re.fullmatch(r"\w+", low):
        return None         # (a value the write of each byte works out again: two of it are not one)
    a, b = value_of(low, {}), value_of(high, {})
    if a is not None and b is not None and a < 0x100 and b < 0x100:
        return number(a | b << 8)
    if strip_parens(high) in (f"{low} >> 8", f"({low}) >> 8"):
        return low
    if types.get(low) == "uint8_t" and re.fullmatch(r"\w+", high):
        return f"{low} | {high} << 8"
    return None


def high_byte_of(lines, k, indent, low, high):
    """'low' when the variable 'high' was set to low >> 8 earlier in the run of statements that ends at line k, and
    neither changed since; else None."""
    for j in range(k - 1, -1, -1):
        line = lines[j]
        if not line.startswith(indent) or line[len(indent):len(indent) + 1] in ("\t", "}", "{") \
                or line.rstrip().endswith(":"):
            return None
        found = ASSIGN.match(line)
        if found and found.group(2) == high:
            return low if strip_parens(found.group(3)) in (f"{low} >> 8", f"({low}) >> 8") else None
        if changes(line, low) or changes(line, high):
            return None
    return None


def fold_writes(lines, registers):
    count = 0
    types = declared_types(lines)
    k = 0
    while k + 1 < len(lines):
        first, second = lone_write(lines[k], registers), lone_write(lines[k + 1], registers)
        if first is None or second is None or first[0] != second[0]:
            k += 1
            continue
        indent = first[0]
        if second[3].follows(first[3]) and second[1] == SECOND[first[1]]:
            low, high, order = first, second, ""
        elif first[3].follows(second[3]) and second[1] == "bus" and first[1] != "snes":
            low, high, order = second, first, "_high_first"
        else:
            k += 1
            continue
        value = word_value(low[4], high[4], types)
        if value is None and re.fullmatch(r"\w+", low[4]) and re.fullmatch(r"\w+", high[4]):
            value = high_byte_of(lines, k, indent, low[4], high[4])
        if value is None:
            k += 1
            continue
        # (the first access says whether the direct page's cost is paid: high first, the high byte's)
        if first[1] == "direct":
            prefix = "direct"
            register, offset = top_split(first[2], ", ")[:2]
            where = f"{register}, {offset_minus_one(offset) if order else offset}"
        else:
            prefix, register = spelling(first[1] if first[1] == "snes" else "bus", low[3], high[3].mask)
            if prefix is None:
                k += 1
                continue
            where = first_address("bus", low[2], low[3], prefix, register)
        lines[k:k + 2] = [f"{indent}{prefix}_write16{order}({where}, {strip_parens(value)});"]
        count += 1
    return count


def offset_minus_one(offset):
    value = value_of(offset, {})
    if value is not None and value > 0:
        return number(value - 1)
    return f"{offset} - 1u"


def fold_saved(lines):
    """A 16-bit register pushed and pulled (PHX ... PLX) is two byte variables, the stack slots its bytes go to:
    'stack = x >> 8; saved_x = x;' and, where it is pulled, 'saved_x | ((uint32_t)stack << 8)'. Where the two are
    only ever set together from one value and only ever read together, they are one 16-bit variable (the low
    byte's): 'saved_x = x;' and 'saved_x'. Returns how many."""
    types = declared_types(lines)
    pairs = {}
    for k in range(len(lines) - 1):
        for one, two in ((lines[k], lines[k + 1]), (lines[k + 1], lines[k])):
            high, low = ASSIGN.match(one), ASSIGN.match(two)
            if not high or not low or high.group(1) != low.group(1) or high.group(2) == low.group(2):
                continue
            value = low.group(3)
            if high.group(3) not in (f"{value} >> 8", f"({value}) >> 8") or CALL.search(value) \
                    or high.group(2) not in types or low.group(2) not in types:
                continue
            pairs.setdefault((high.group(2), low.group(2)), []).append(k)
    count = 0
    for (high, low), starts in pairs.items():
        text = "\n".join(lines)
        bare, widened = next(((one, kept) for one, kept in pair_spellings(low, high) if one in text),
                             pair_spellings(low, high)[0])
        cast = f"(uint16_t)({bare})"
        set_lines = {k for start in starts for k in (start, start + 1)}
        high_pattern = re.compile(r"\b" + re.escape(high) + r"\b")
        low_pattern = re.compile(r"\b" + re.escape(low) + r"\b")
        reads = [k for k, line in enumerate(lines) if k not in set_lines and not DECLARATION.match(line)
                 and (high_pattern.search(line) or low_pattern.search(line))]
        if not reads or len(set_lines) != 2 * len(starts):
            continue
        # (each read is the two together, and nothing else names either)
        if any(high_pattern.search(rest) or low_pattern.search(rest)
               for rest in (lines[k].replace(cast, "").replace(bare, "") for k in reads)):
            continue
        for k in reads:
            line = lines[k].replace(cast, low)
            whole = ASSIGN.match(line)
            if whole and whole.group(3) == bare:
                line = f"{whole.group(1)}{whole.group(2)} = {low};"
            lines[k] = line.replace(bare, widened)
        for start in sorted(starts, reverse=True):
            one = ASSIGN.match(lines[start])
            keep = lines[start + 1] if one.group(2) == high else lines[start]
            lines[start:start + 2] = [keep]
        retype(lines, high, None)
        retype(lines, low, "uint16_t")
        count += 1
        return count        # (the lines moved: the caller looks again)
    return count


# a line of the timing model's (snes/timing_sidecar.py: the C one reads leaves it out)
TIMING = re.compile(r"^\s*(?:snes_block|cycles|cycles_if|access_cycles|open_bus|set_widths|binary_stack_sum|"
                    r"branch_taken|fetch_cycles)\(.*\);\s*$")
CONSTANT_TEST = re.compile(r"^(\s*\w+ = )(0x[0-9A-Fa-f]+|\d+)u (==|!=|<=|>=|<|>) (0x[0-9A-Fa-f]+|\d+)u;$")
TESTS = {"==": lambda a, b: a == b, "!=": lambda a, b: a != b, "<=": lambda a, b: a <= b,
         ">=": lambda a, b: a >= b, "<": lambda a, b: a < b, ">": lambda a, b: a > b}
READ_CALL = re.compile(r"^(\s*)(t\d+) = ((?:direct|page|bus|bank0|snes)_read(?:8|16|24)\(.*\));$")
COPY = re.compile(r"^(\s*)(\w+) = (t\d+);$")


def fold_constant_tests(lines):
    """A comparison of two numbers, the value of a flag the code sets from a constant ("zero = 0x50u == 0u;"),
    as the number it is. Returns how many."""
    count = 0
    for k, line in enumerate(lines):
        found = CONSTANT_TEST.match(line)
        if found:
            value = TESTS[found.group(3)](int(found.group(2), 0), int(found.group(4), 0))
            lines[k] = f"{found.group(1)}{int(value)}u;"
            count += 1
    return count


def fold_read_copies(lines):
    """A read into a temporary that only goes on into a variable, 't1 = direct_read8(dp, 0x12u); x = t1;', with
    nothing but the timing between: the read goes into the variable ('x = direct_read8(dp, 0x12u);' where the
    read was; the variable is what the temporary's value was, converted to its type the same way). Returns how
    many."""
    count = 0
    k = 0
    while k < len(lines):
        found = READ_CALL.match(lines[k])
        if not found:
            k += 1
            continue
        indent, temp, read = found.groups()
        j = k + 1
        while j < len(lines) and TIMING.match(lines[j]):
            j += 1
        copy = COPY.match(lines[j]) if j < len(lines) else None
        # (into a variable of the function only: work RAM's, written earlier, could be read between, by an
        # interrupt where a block starts)
        if copy and copy.group(1) == indent and copy.group(3) == temp and uses(lines, temp) == 2 \
                and copy.group(2) in declared_types(lines) \
                and not any(re.search(r"\b" + re.escape(copy.group(2)) + r"\b", lines[i]) for i in range(k + 1, j)):
            lines[k] = f"{indent}{copy.group(2)} = {read};"
            del lines[j]
            retype(lines, temp, None)
            count += 1
            continue
        k += 1
    return count


PURE = re.compile(r"^[\w\s()<>&|^~+\-*/!=]*$")
CALLED = re.compile(r"\b\w+\s*\(")
WRITE_CALL = re.compile(r"^\s*\w+_write(8|16)(?:_high_first)?\(.*, (\w+)\);$")
TEMP = re.compile(r"^t\d+$")


def changes(line, name):
    """True if 'line' may change the variable 'name' (an assignment to it, ++, --, or its address taken)."""
    word = re.escape(name)
    return bool(re.search(r"\b" + word + r"\s*(?:[-+*/&|^]|<<|>>)?=(?!=)", line)
                or re.search(r"(?:\+\+|--)\s*" + word + r"\b|\b" + word + r"\s*(?:\+\+|--)", line)
                or re.search(r"&\s*" + word + r"\b", line))


def fold_pure_temps(lines):
    """tN = V; with V made of the function's own variables, numbers and operators (no read, no call), used once
    later in the same straight run of statements: V goes into that use where the use takes tN's width anyway (the
    whole value of a variable of tN's type, or the value a write of tN's width stores). Returns how many."""
    count = 0
    types = declared_types(lines)
    signature = next((line for line in lines if re.match(r"^[a-z].*\(", line)), "")
    params = set(re.findall(r"(\w+)(?:,|\)$)", signature.split("(", 1)[1])) if "(" in signature else set()
    k = 0
    while k < len(lines):
        found = ASSIGN.match(lines[k])
        if not (found and TEMP.match(found.group(2)) and types.get(found.group(2)) in ("uint8_t", "uint16_t")):
            k += 1
            continue
        indent, name, value = found.groups()
        kind = types[name]
        names = set(re.findall(r"\b[A-Za-z_]\w*\b", value)) - {"uint8_t", "uint16_t", "uint32_t", "int8_t",
                                                                    "int16_t", "int32_t"}
        if not PURE.match(value) or CALLED.search(value) or not names <= (set(types) | params) or name in names \
                or uses(lines, name) != 2:
            k += 1
            continue
        j = k + 1
        use = None
        while j < len(lines):
            line = lines[j]
            if re.search(r"\b" + name + r"\b", line):
                use = j
                break
            if not line.startswith(indent) or line[len(indent):len(indent) + 1] in ("\t", "}", "{") \
                    or line.rstrip().endswith(":") or any(changes(line, other) for other in names):
                break
            j += 1
        if use is None:
            k += 1
            continue
        line = lines[use]
        same = line.startswith(indent) and line[len(indent):len(indent) + 1] not in ("\t", "}", "{")
        whole = ASSIGN.match(line)
        written = WRITE_CALL.match(line)
        if same and whole and whole.group(3) == name and types.get(whole.group(2)) == kind:
            lines[use] = f"{whole.group(1)}{whole.group(2)} = {value};"
        elif same and written and written.group(2) == name and (written.group(1) == "16") == (kind == "uint16_t"):
            lines[use] = line[:line.rindex(", ")] + f", {value});"
        else:
            k += 1
            continue
        del lines[k]
        retype(lines, name, None)
        types = declared_types(lines)
        count += 1
    return count


# ---- the fields of the record D points at ----

FIELD_ACCESS = re.compile(r"\b(?:direct|page)_(?:read|write)(8|16|24)(?:_high_first)?\(dp, (0x[0-9A-F]+u|\d+u)")
ASSIGNS_DP = re.compile(r"(?:^|[^\w.>])dp\s*(?:[-+*/&|^]|<<|>>)?=(?!=)|\+\+dp\b|--dp\b|\bdp\s*(?:\+\+|--)|&dp\b")


def read_fields(path):
    """A fields file: lines 'OFFSET NAME BYTES [COUNT]' (hex offset; COUNT for an array of BYTES-wide elements),
    '#' comments: [(offset, name, bytes, count)]."""
    found = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        parts = line.split("#", 1)[0].split()
        if len(parts) in (3, 4) and re.fullmatch(r"[A-Za-z_]\w*", parts[1]):
            found.append((int(parts[0], 16), parts[1], int(parts[2]), int(parts[3]) if len(parts) == 4 else 1))
    return found


def fields_enum(fields):
    """game.h's names for the fields' offsets (obj_speed_y = 0x1C), or nothing."""
    if not fields:
        return ""
    names = ", ".join(f"obj_{name} = 0x{offset:02X}" for offset, name, _, _ in fields)
    return f"/* the fields of the record D points at in the code that takes D (--fields) */\nenum {{ {names} }};\n\n"


def name_fields(text, fields):
    """In a function that takes D as 'dp' and never changes it, an access through D at a field's start (or an
    element of an array field), no wider than the field, says the offset by the field's name: the same number.
    Returns the text and how many."""
    lines = text.split("\n")
    signature = next((line for line in lines if re.match(r"^[a-z].*\(", line)), "")
    # (D taken, by value or by pointer: then its copy is the one assignment)
    if not re.search(r"\buint16_t (?:dp|\*p_dp)[,)]", signature) \
            or any(ASSIGNS_DP.search(line) for line in lines[1:] if line != "\tuint16_t dp = *p_dp;"):
        return text, 0
    places = {}
    for offset, name, size, number in fields:
        # (an array: each element's start, the first's by the name alone)
        places.update({offset + k * size: (f"obj_{name}" if k == 0 else f"obj_{name} + {k * size}u", size)
                       for k in range(number)})
    count = 0

    def change(match):
        nonlocal count
        offset = int(match.group(2).rstrip("u"), 0)
        found = places.get(offset)
        if found is None or int(match.group(1)) // 8 > found[1]:
            return match.group(0)
        count += 1
        return match.group(0)[:match.start(2) - match.start(0)] + found[0]
    lines = [line if DECLARATION.match(line) else FIELD_ACCESS.sub(change, line) for line in lines]
    return "\n".join(lines), count


FIELD_LOAD = re.compile(r"^\s*(t\d+) = direct_read(?:8|16|24)\(dp, obj_(\w+)\);$")


def name_field_temporaries(text):
    """A temporary whose every assignment reads one field through D (name_fields) takes the field's name, when
    no other word in the function is that name and no other temporary takes it. Returns the text and how many."""
    lines = text.split("\n")
    assigned = {}
    for line in lines:
        match = re.match(r"^\s*(t\d+) = ", line)
        if match:
            load = FIELD_LOAD.match(line)
            assigned.setdefault(match.group(1), set()).add(load.group(2) if load else None)
    chosen = {}
    for temporary, fields in assigned.items():
        if len(fields) == 1 and None not in fields:
            chosen.setdefault(next(iter(fields)), []).append(temporary)
    words_used = set(re.findall(r"\b[A-Za-z_]\w*\b", text))
    renames = {temporaries[0]: field for field, temporaries in chosen.items()
               if len(temporaries) == 1 and field not in words_used}
    if not renames:
        return text, 0
    pattern = re.compile(r"\b(" + "|".join(renames) + r")\b")
    return pattern.sub(lambda match: renames[match.group(1)], text), len(renames)


DISPATCH = re.compile(r"^\s*switch \(\(uint16_t\)\(snes_read8\(0x([0-9A-F]{2})0000u \+ \(\(0x([0-9A-F]{4})u \+ (\w+)\) "
                      r"& 0xFFFFu\)\)")


def index_load(lines, at, index):
    """The field load that gives 'index' its value at line 'at': its last assignment before, with only plain
    statements at the same depth between (no label, no block, none that assigns it or takes its address)."""
    indent = len(lines[at]) - len(lines[at].lstrip("\t"))
    for back in range(at - 1, 0, -1):
        line = lines[back]
        if len(line) - len(line.lstrip("\t")) != indent or not line.rstrip().endswith(";") \
                or re.match(r"^\s*(?:case\b|default\b|\w+:)", line) or "&" + index in line:
            return None
        if re.match(r"^\s*" + index + r" (?:[-+*/&|^]|<<|>>)?= ", line):
            return re.match(r"^\s*" + index + r" = direct_read8\(dp, obj_(\w+)(?: \+ (\d+)u)?\);$", line)
        if re.search(r"\b(?:\+\+|--)" + index + r"\b|\b" + index + r"(?:\+\+|--)", line):
            return None
    return None


def dispatch_names(texts, names, read8):
    """The functions a function dispatches to by a field's value: a switch on the 16-bit entry of a ROM
    table at the field's value (JSR (TABLE,X) with X the field: an object's state), each case calling the
    function its entry gives, which is named FUNCTION_FIELD_VALUE (x_buster_state_2), the value as the game
    stores it; a dispatcher without a name gives its sub_ADDRESS (sub_08CF51_state_2: still says whose state it
    is). A field past a named one's start says its name and how far (state1: obj_state + 1). Only a function
    still sub_ADDRESS, given one name only. Run again with the names given, it names the next level.
    Returns {entry: name}."""
    proposed = {}
    for entry, text in texts.items():
        caller = names.get(entry, "")
        if not caller:
            continue
        lines = text.split("\n")
        for line in lines:
            match = DISPATCH.match(line)
            if not match:
                continue
            bank, table, index = int(match.group(1), 16), int(match.group(2), 16), match.group(3)
            load = index_load(lines, lines.index(line), index)
            if load is None:
                continue
            field = load.group(1) + (load.group(2) or "")
            cases = set(int(case, 16) for case in re.findall(r"^\s*case 0x([0-9A-F]+)u:", text, re.M))
            value = 0
            while value < 0x100:
                target = read8((bank << 16) | ((table + value) & 0xFFFF)) \
                    | read8((bank << 16) | ((table + value + 1) & 0xFFFF)) << 8
                if target not in cases:
                    break
                callee = ((bank & 0x7F) << 16) | target
                if names.get(callee, "").startswith("sub_"):
                    proposed.setdefault(callee, set()).add(f"{caller}_{field}_{value}")
                value += 2
    taken = set(names.values())
    # (a name two functions would take, as from two tables on one field, goes to neither)
    wanted = {}
    for callee, given in proposed.items():
        if len(given) == 1:
            wanted.setdefault(next(iter(given)), []).append(callee)
    return {callees[0]: name for name, callees in wanted.items() if len(callees) == 1 and name not in taken}


def fold_words(text, registers):
    """The function's byte accesses that make a 16- or 24-bit value folded into one access: the text and how
    many."""
    lines = text.split("\n")
    count = 0
    while True:
        more = fold_reads(lines, registers) + fold_writes(lines, registers) + fold_saved(lines) \
            + fold_constant_tests(lines) + fold_read_copies(lines) + fold_pure_temps(lines)
        if not more:
            return "\n".join(lines), count
        count += more
