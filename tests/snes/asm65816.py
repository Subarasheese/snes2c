"""
Name:        asm65816.py
Description: a small 65C816 assembler for the regression tests' programs: one source, one LoROM cartridge

The encodings come from the project's own decoder (tools/core/w65816/disassembler.py, MAME's table): an
instruction is assembled to the opcode whose name and addressing mode it is written with, and the test runner
decodes every instruction back to check it. Two passes: the first sizes everything (a forward label is taken as
the size its syntax says), the second writes it.

Syntax, one statement a line, ';' starts a comment:

    label:                    a label (global); '.name' a local label, under the last global one
    NAME equ EXPR             a constant
    org EXPR                  where the next bytes go, as the CPU sees them (bank $00-$03 at $8000-$FFFF: LoROM)
    db / dw / dl EXPR, ...    bytes, words, 24-bit words ("text" in db: its characters)
    .a8 .a16 .i8 .i16         the width the assembler takes M (the accumulator) or X (the index registers) as;
                              "rep #$20" and the like set it too, when their operand is a number

    lda #$12  lda #EXPR       immediate, one or two bytes by the width of M or X
    lda $12   lda $1234       direct page, absolute, long: by the number's digits ($12, $1234, $123456);
    lda $123456               a label or an expression is absolute unless prefixed z: (direct) or f: (long)
    lda z:EXPR lda a:EXPR lda f:EXPR
    lda EXPR,x  EXPR,y  (EXPR)  (EXPR,x)  (EXPR),y  [EXPR]  [EXPR],y  EXPR,s  (EXPR,s),y
    jmp EXPR  jmp (EXPR)  jmp (EXPR,x)  jml EXPR  jml [EXPR]  jsr EXPR  jsr (EXPR,x)  jsl EXPR
    bra/beq/... LABEL  brl LABEL
    mvn SRC,DST  mvp SRC,DST  (the banks; encoded destination first, as the CPU reads them)
    pea EXPR  pei (EXPR)  per LABEL  brk #EXPR  cop #EXPR  wdm #EXPR
    asl  asl a  inc a  dec a  (the accumulator forms; ina and dea as well)

Expressions: numbers ($hex, %binary, decimal), labels, 'c' characters, + - * / & | ^ << >>, parentheses, and
lo(), hi(), bank() (the low, middle and high byte).
"""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools" / "core"))
from w65816 import disassembler as dis  # noqa: E402

M_, X_ = dis.M, dis.X
MODE = {name: value for value, name in enumerate(
    "IMP ACC RELB RELW IMM A AI AL ALX AX AXI AY D DI DIY DLI DLIY DX DXI DY S SIY SIG MVN MVP PEA PEI PER".split())}
ENCODE = {}         # (name, mode) -> (opcode, sizing flag)
for opcode, (name, flag, mode) in enumerate(dis.OPCODES):
    ENCODE[(name, mode)] = (opcode, flag)
ALIASES = {"inc a": "ina", "dec a": "dea"}
ACCUMULATOR = {"asl", "lsr", "rol", "ror"}
BRANCHES = {"bpl", "bmi", "bvc", "bvs", "bcc", "bcs", "bne", "beq", "bra"}


class AsmError(Exception):
    pass


class Expr:
    """An expression's value, None in the first pass while a label it names is not yet known"""

    TOKEN = re.compile(r"\s*(\$[0-9A-Fa-f]+|%[01]+|\d+|'.'|[A-Za-z_.@][\w.@]*|<<|>>|[-+*/&|^()~,])")

    def __init__(self, assembler):
        self.asm = assembler

    def evaluate(self, text):
        tokens = []
        position = 0
        text = text.strip()
        while position < len(text):
            match = self.TOKEN.match(text, position)
            if not match:
                raise AsmError(f"cannot read the expression {text!r}")
            tokens.append(match.group(1))
            position = match.end()
            while position < len(text) and text[position] == " ":
                position += 1
        self.tokens, self.at = tokens, 0
        value = self.binary(0)
        if self.at != len(tokens):
            raise AsmError(f"cannot read the expression {text!r}")
        return value

    LEVELS = [("|",), ("^",), ("&",), ("<<", ">>"), ("+", "-"), ("*", "/")]

    def binary(self, level):
        if level == len(self.LEVELS):
            return self.unary()
        left = self.binary(level + 1)
        while self.at < len(self.tokens) and self.tokens[self.at] in self.LEVELS[level]:
            operator = self.tokens[self.at]
            self.at += 1
            right = self.binary(level + 1)
            if left is None or right is None:
                left = None
                continue
            left = {"|": left | right, "^": left ^ right, "&": left & right, "<<": left << right,
                    ">>": left >> right, "+": left + right, "-": left - right, "*": left * right,
                    "/": left // right if right else 0}[operator]
        return left

    def unary(self):
        if self.at >= len(self.tokens):
            raise AsmError("an expression ends too soon")
        token = self.tokens[self.at]
        self.at += 1
        if token == "-":
            value = self.unary()
            return None if value is None else -value
        if token == "~":
            value = self.unary()
            return None if value is None else ~value
        if token == "(":
            value = self.binary(0)
            self.expect(")")
            return value
        if token in ("lo", "hi", "bank") and self.at < len(self.tokens) and self.tokens[self.at] == "(":
            self.at += 1
            value = self.binary(0)
            self.expect(")")
            return None if value is None else (value >> {"lo": 0, "hi": 8, "bank": 16}[token]) & 0xFF
        if token.startswith("$"):
            return int(token[1:], 16)
        if token.startswith("%"):
            return int(token[1:], 2)
        if token.isdigit():
            return int(token)
        if token.startswith("'"):
            return ord(token[1])
        return self.asm.lookup(token)

    def expect(self, token):
        if self.at >= len(self.tokens) or self.tokens[self.at] != token:
            raise AsmError(f"'{token}' expected")
        self.at += 1


def split_operands(text):
    """Operands split at the commas outside brackets"""
    parts, depth, current = [], 0, ""
    for character in text:
        if character in "([":
            depth += 1
        elif character in ")]":
            depth -= 1
        if character == "," and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += character
    parts.append(current.strip())
    return parts


class Assembler:
    def __init__(self):
        self.labels = {}
        self.final = False
        self.scope = ""

    def lookup(self, name):
        if name.startswith("."):
            name = self.scope + name
        if name in self.labels:
            return self.labels[name]
        if self.final:
            raise AsmError(f"unknown name {name}")
        return None

    def value(self, text):
        found = Expr(self).evaluate(text)
        if found is None and self.final:
            raise AsmError(f"cannot work out {text!r}")
        return found

    def define(self, name, value):
        if name.startswith("."):
            name = self.scope + name
        if not self.final and name in self.labels and self.labels[name] != value and self.pass_number > 1:
            raise AsmError(f"{name} defined twice")
        if self.pass_number == 1 and name in self.defined_this_pass:
            raise AsmError(f"{name} defined twice")
        self.defined_this_pass.add(name)
        self.labels[name] = value

    @staticmethod
    def digits_size(text):
        """1, 2 or 3 bytes for a plain number by its hexadecimal digits, None for anything else"""
        match = re.fullmatch(r"\$([0-9A-Fa-f]+)", text.strip())
        if not match:
            return None
        count = len(match.group(1))
        return 1 if count <= 2 else 2 if count <= 4 else 3

    def address_size(self, text):
        """(size, expression) of an address operand: z: a: f: say it, else its digits, else 2"""
        text = text.strip()
        for prefix, size in (("z:", 1), ("a:", 2), ("f:", 3)):
            if text.startswith(prefix):
                return size, text[2:]
        return self.digits_size(text) or 2, text

    def operand_mode(self, name, text):
        """(mode, [expressions], size of the address or None)"""
        text = text.strip()
        if text == "":
            return ("ACC" if name in ACCUMULATOR else "IMP"), [], None
        if text.lower() == "a" and name in ACCUMULATOR:
            return "ACC", [], None
        if text.startswith("#"):
            return "IMM", [text[1:]], None
        if name in ("mvn", "mvp"):
            parts = split_operands(text)
            if len(parts) != 2:
                raise AsmError(f"{name} takes two banks")
            return name.upper(), parts, None
        if name in BRANCHES or name == "brl":
            return ("RELW" if name == "brl" else "RELB"), [text], None
        if name == "per":
            return "PER", [text], None
        if name == "pea":
            return "PEA", [text], None
        if name == "pei":
            match = re.fullmatch(r"\((.*)\)", text)
            if not match:
                raise AsmError("pei (dp)")
            return "PEI", [match.group(1)], None
        match = re.fullmatch(r"\((.*),\s*s\s*\)\s*,\s*y", text, re.I)
        if match:
            return "SIY", [match.group(1)], None
        match = re.fullmatch(r"\((.*),\s*x\s*\)", text, re.I)
        if match:
            size, expression = self.address_size(match.group(1))
            if name in ("jmp", "jsr"):
                return "AXI", [expression], None
            return "DXI", [expression], None
        match = re.fullmatch(r"\((.*)\)\s*,\s*y", text, re.I)
        if match:
            return "DIY", [self.address_size(match.group(1))[1]], None
        match = re.fullmatch(r"\[(.*)\]\s*,\s*y", text, re.I)
        if match:
            return "DLIY", [self.address_size(match.group(1))[1]], None
        match = re.fullmatch(r"\[(.*)\]", text)
        if match:
            if name == "jml":
                return "AI", [match.group(1)], None
            return "DLI", [self.address_size(match.group(1))[1]], None
        match = re.fullmatch(r"\((.*)\)", text)
        if match:
            if name == "jmp":
                return "AI", [match.group(1)], None
            return "DI", [self.address_size(match.group(1))[1]], None
        parts = split_operands(text)
        if len(parts) == 2 and parts[1].lower() == "s":
            return "S", [parts[0]], None
        size, expression = self.address_size(parts[0])
        if name in ("jsl", "jml"):
            size = 3
        if name in ("jmp", "jsr") and size == 1:
            size = 2
        if len(parts) == 1:
            return {1: "D", 2: "A", 3: "AL"}[size], [expression], size
        index = parts[1].lower()
        if index == "x":
            return {1: "DX", 2: "AX", 3: "ALX"}[size], [expression], size
        if index == "y":
            if size == 1:
                return "DY", [expression], size
            return "AY", [expression], size
        raise AsmError(f"cannot read the operand {text!r}")

    def encode(self, name, mode, expressions):
        """The instruction's bytes (zeros for what is not yet known in the first pass)"""
        if name == "jml" and mode == "AL":
            name = "jmp"        # (JMP long is MAME's 'jmp $xxxxxx'; jml is JML [abs])
        if name == "jsl" and mode == "A":
            mode = "AL"
        key = (name, MODE[mode])
        if key not in ENCODE and mode == "IMM" and (name, MODE["SIG"]) in ENCODE:
            key = (name, MODE["SIG"])
            mode = "SIG"
        if key not in ENCODE and mode == "DY" and (name, MODE["AY"]) in ENCODE:
            mode = "AY"
            key = (name, MODE["AY"])
        if key not in ENCODE and mode in ("D", "DX") and (name, MODE["A" if mode == "D" else "AX"]) in ENCODE:
            mode = "A" if mode == "D" else "AX"
            key = (name, MODE[mode])
        if key not in ENCODE:
            raise AsmError(f"{name} has no {mode} form")
        opcode, flag = ENCODE[key]
        values = [self.value(expression) for expression in expressions]
        known = [0 if value is None else value for value in values]
        out = [opcode]
        if mode in ("IMP", "ACC"):
            pass
        elif mode == "IMM":
            wide = (flag == M_ and not self.m8) or (flag == X_ and not self.x8)
            out += self.little(known[0], 2 if wide else 1)
            if name in ("rep", "sep") and values[0] is not None:
                bits = values[0]
                if bits & 0x20:
                    self.m8 = name == "sep"
                if bits & 0x10:
                    self.x8 = name == "sep"
        elif mode == "SIG":
            out += self.little(known[0], 1)
        elif mode in ("D", "DX", "DY", "DI", "DXI", "DIY", "DLI", "DLIY", "S", "SIY", "PEI"):
            out += self.little(known[0], 1)
        elif mode in ("A", "AX", "AY", "AI", "AXI", "PEA"):
            out += self.little(known[0], 2)
        elif mode in ("AL", "ALX"):
            out += self.little(known[0], 3)
        elif mode == "RELB":
            offset = known[0] - (self.pc + 2) if values[0] is not None else 0
            if self.final and not -128 <= offset <= 127:
                raise AsmError(f"{name} to {values[0]:06X} is too far ({offset})")
            out += self.little(offset, 1)
        elif mode in ("RELW", "PER"):
            offset = known[0] - (self.pc + 3) if values[0] is not None else 0
            out += self.little(offset, 2)
        elif mode in ("MVN", "MVP"):
            out += [known[1] & 0xFF, known[0] & 0xFF]      # (destination, then source)
        return out

    @staticmethod
    def little(value, size):
        return [(value >> (8 * k)) & 0xFF for k in range(size)]

    def statement(self, line, number):
        line = line.split(";", 1)[0].rstrip()
        if not line.strip():
            return
        match = re.match(r"^\s*([A-Za-z_.@][\w.@]*):\s*(.*)$", line)
        if match:
            label = match.group(1)
            if not label.startswith("."):
                self.scope = label
            self.define(label, self.pc)
            line = match.group(2)
            if not line.strip():
                return
        match = re.match(r"^\s*([A-Za-z_][\w.@]*)\s+equ\s+(.*)$", line, re.I)
        if match:
            self.define(match.group(1), self.value(match.group(2)) if self.final else Expr(self).evaluate(match.group(2)))
            return
        words = line.strip().split(None, 1)
        word = words[0].lower()
        rest = words[1] if len(words) > 1 else ""
        if word in (".a8", ".a16", ".i8", ".i16"):
            if word[1] == "a":
                self.m8 = word.endswith("8")
            else:
                self.x8 = word.endswith("8")
            return
        if word == "org":
            self.pc = self.value(rest) if self.final else (Expr(self).evaluate(rest) or 0)
            return
        if word in ("db", "dw", "dl"):
            size = {"db": 1, "dw": 2, "dl": 3}[word]
            for item in split_operands(rest):
                if size == 1 and item.startswith('"') and item.endswith('"'):
                    self.emit([ord(character) for character in item[1:-1]])
                    continue
                found = self.value(item)
                self.emit(self.little(0 if found is None else found, size))
            return
        text = f"{word} {rest}".strip().lower()
        name = ALIASES.get(text, word)
        if name != word:
            rest = ""
        if name not in {entry[0] for entry in ENCODE}:
            raise AsmError(f"unknown instruction {word}")
        mode, expressions, _ = self.operand_mode(name, rest)
        self.emit(self.encode(name, mode, expressions), instruction=(name, rest, self.m8, self.x8))

    def emit(self, data, instruction=None):
        if self.final:
            offset = file_offset(self.pc)
            for k, byte in enumerate(data):
                if offset + k in self.written:
                    raise AsmError(f"{self.pc + k:06X} written twice")
                self.image[offset + k] = byte
                self.written.add(offset + k)
            if instruction is not None:
                self.instructions.append((self.pc, len(data), *instruction))
        self.pc += len(data)

    def assemble(self, source, size):
        lines = source.split("\n")
        self.pass_number = 0
        for self.final in (False, False, True):
            self.pass_number += 1
            self.defined_this_pass = set()
            self.pc, self.m8, self.x8, self.scope = 0x8000, True, True, ""
            self.image = bytearray(b"\xFF" * size)
            self.written = set()
            self.instructions = []
            for number, line in enumerate(lines, 1):
                try:
                    self.statement(line, number)
                except AsmError as problem:
                    raise AsmError(f"line {number}: {problem}: {line.strip()}") from None
        return self.image, self.labels, self.instructions


def file_offset(address):
    """The LoROM file offset of a CPU address in banks $00-$7D, $8000-$FFFF"""
    bank, offset = (address >> 16) & 0x7F, address & 0xFFFF
    if offset < 0x8000:
        raise AsmError(f"{address:06X} is not in the ROM (LoROM: $8000-$FFFF of each bank)")
    return bank * 0x8000 + (offset - 0x8000)


def assemble(source, size=0x20000):
    """(the cartridge's bytes, {label: address}, [(address, length, name, operand, m8, x8)])"""
    return Assembler().assemble(source, size)


class Cartridge:
    """The cartridge as the CPU reads it in banks $00-$7D (LoROM), for the decoder"""

    def __init__(self, image):
        self.image = image

    def read8(self, address):
        if (address & 0xFFFF) < 0x8000:
            return 0xFF
        offset = file_offset(address & 0x7FFFFF)
        return self.image[offset] if offset < len(self.image) else 0xFF


def check_instructions(image, instructions):
    """None when the project's decoder reads every assembled instruction as it was written, else what differs"""
    memory = Cartridge(image)
    for address, length, name, _, m8, x8 in instructions:
        decoded = dis.decode(memory, address, m=m8, x=x8)
        expected = {"jml": ("jmp", "jml"), "ina": ("ina",), "dea": ("dea",)}.get(name, (name,))
        if decoded.length != length or decoded.mnemonic not in expected:
            return f"{address:06X}: decoded as {decoded.text!r} ({decoded.length} bytes), written as {name} ({length})"
    return None
