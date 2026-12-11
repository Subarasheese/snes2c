# license:BSD-3-Clause
# copyright-holders:Karl Stenerud
"""
Name:        disassembler.py
Description: WDC 65C816 (the SNES's CPU, the 5A22's core) instruction decoder with structured operands

Ported from MAME src/devices/cpu/g65816/g65816ds.cpp (g65816_disassembler; snes/reference/mame/g65816/). The
text of every instruction matches MAME's output exactly: snes/reference/compare_65816_with_mame.py runs MAME's
own disassembler (oracle_g65816) and diffs both, at every offset of every bank of a ROM as the CPU sees it, and
of an image of every opcode with operands of each kind, under all four settings of the M and X flags. On top of
the text, every instruction carries its decoded operand and its control flow, which is what the tools that
analyze the program work with.

The 65816 defines all 256 opcodes; nothing decodes as invalid. How long an instruction is depends on the
status register: an immediate operand is one byte when the flag that sizes it is set (M for the accumulator's
and memory instructions, X for the index registers'), two when it is clear. decode() takes both flags (True: 8
bits, as after reset and always in emulation mode); the caller tracks them (REP, SEP, PLP, XCE, RTI).

Addresses are 24 bits: the bank in bits 16-23. The program counter wraps within its bank: the operand bytes of
an instruction at the end of a bank are read from the start of the same bank, and a relative branch's target
stays in the bank. That is what the CPU does, and the oracle reads its bank the same way, so the two agree at
every offset.

MAME's text, reproduced as it is (it is what the comparison checks):
- mnemonics in lower case; 'ina' and 'dea' for INC A and DEC A (1A, 3A); 'jml' only for JML [abs] (DC):
  JMP long (5C) is 'jmp $xxxxxx';
- the accumulator form of the shifts has no space: 'asla', 'lsra', 'rola', 'rora';
- relative branches print the 24-bit target, then the signed offset in brackets; an offset of -128 or -32768
  prints as '-$0';
- stack-relative offsets print signed the same way ('-$4,s');
- MVN and MVP print the source bank (the operand's second byte) first, then the destination bank (the first);
- BRK, COP and WDM print their signature byte as an immediate.

Control flow (Instruction.flow and Instruction.target):
- BRA and BRL are jumps; the other relative branches are branches; their target is in the program bank.
- JMP abs (4C) is a jump to the program bank's address, JMP long (5C) a jump to its 24-bit address. JSR abs
  (20) and JSL (22) are calls the same way.
- JMP (abs) (6C, the pointer in bank 0), JMP (abs,x) (7C, the pointer in the program bank), JML [abs] (DC,
  the 24-bit pointer in bank 0) are jumps with no target; JSR (abs,x) (FC) is a call with no target.
- RTS, RTL and RTI are returns.
- BRK and COP are traps: the CPU goes through a vector and an RTI comes back past the signature byte.
- STP stops the CPU until a reset: it never falls through (halt).
- Everything else is normal: WAI resumes past itself on an interrupt; MVN and MVP repeat themselves until the
  count runs out and then go on; WDM is a two-byte no-op.

Operand modes (Operand.mode, with MAME's addressing mode in brackets):
    implied         (IMP) no operand
    accumulator     (ACC) the accumulator
    relative        (RELB, RELW) 'value' the signed offset, 'size' 1 or 2, 'target' the 24-bit address
    immediate       (IMM, SIG) 'value', 'size' 1 or 2
    absolute        (A) 'value' the 16-bit address, in the data bank (the program bank for JMP and JSR)
    absolute_x      (AX), absolute_y (AY) the same, indexed
    absolute_ind    (AI) 'value': JMP (abs), JML [abs]: the pointer in bank 0
    absolute_x_ind  (AXI) 'value': JMP (abs,x), JSR (abs,x): the pointer in the program bank
    long            (AL) 'value' the 24-bit address
    long_x          (ALX) the same, indexed by X
    direct          (D) 'value' the offset from the direct page register
    direct_x        (DX), direct_y (DY) the same, indexed
    direct_ind      (DI) (dp), direct_x_ind (DXI) (dp,x), direct_ind_y (DIY) (dp),y
    direct_ind_long (DLI) [dp], direct_ind_long_y (DLIY) [dp],y
    stack           (S) 'value' the offset from S (unsigned, as the CPU adds it)
    stack_ind_y     (SIY) (offset,s),y
    block           (MVN, MVP) 'source', 'destination' the banks
    pea             (PEA) 'value' the 16-bit word pushed
    pei             (PEI) 'value' the direct page offset whose word is pushed
    per             (PER) 'value' the signed offset, 'target' the 16-bit word pushed (the address it gives,
                    in the program bank)
"""
from dataclasses import dataclass, field

FLOW_NORMAL = "normal"
FLOW_JUMP = "jump"            # unconditional, never falls through
FLOW_BRANCH = "branch"        # falls through or goes to the target
FLOW_CALL = "call"            # goes to the target and comes back to the next instruction
FLOW_RETURN = "return"
FLOW_TRAP = "trap"            # BRK, COP: through a vector, and back past the signature byte
FLOW_HALT = "halt"            # STP
FLOW_INVALID = "invalid"      # never on the 65816; kept so that the tools shared with the other CPUs see it

# MAME's addressing modes
(IMP, ACC, RELB, RELW, IMM, A, AI, AL, ALX, AX, AXI,
 AY, D, DI, DIY, DLI, DLIY, DX, DXI, DY, S, SIY,
 SIG, MVN, MVP, PEA, PEI, PER) = range(28)

# What sizes an immediate: I nothing (one byte), M the accumulator flag, X the index flag
I, M, X = range(3)

# MAME's s_opcodes: opcode -> (name, flag, mode)
_TABLE = """
brk I SIG  ora M DXI  cop I SIG  ora M S    tsb M D    ora M D    asl M D    ora M DLI
php I IMP  ora M IMM  asl M ACC  phd I IMP  tsb M A    ora M A    asl M A    ora M AL
bpl I RELB ora M DIY  ora M DI   ora M SIY  trb M D    ora M DX   asl M DX   ora M DLIY
clc I IMP  ora M AY   ina I IMP  tcs I IMP  trb M A    ora M AX   asl M AX   ora M ALX
jsr I A    and M DXI  jsl I AL   and M S    bit M D    and M D    rol M D    and M DLI
plp I IMP  and M IMM  rol M ACC  pld I IMP  bit M A    and M A    rol M A    and M AL
bmi I RELB and M DIY  and M DI   and M SIY  bit M DX   and M DX   rol M DX   and M DLIY
sec I IMP  and M AY   dea I IMP  tsc I IMP  bit M AX   and M AX   rol M AX   and M ALX
rti I IMP  eor M DXI  wdm I SIG  eor M S    mvp I MVP  eor M D    lsr M D    eor M DLI
pha I IMP  eor M IMM  lsr M ACC  phk I IMP  jmp I A    eor M A    lsr M A    eor M AL
bvc I RELB eor M DIY  eor M DI   eor M SIY  mvn I MVN  eor M DX   lsr M DX   eor M DLIY
cli I IMP  eor M AY   phy I IMP  tcd I IMP  jmp I AL   eor M AX   lsr M AX   eor M ALX
rts I IMP  adc M DXI  per I PER  adc M S    stz M D    adc M D    ror M D    adc M DLI
pla I IMP  adc M IMM  ror M ACC  rtl I IMP  jmp I AI   adc M A    ror M A    adc M AL
bvs I RELB adc M DIY  adc M DI   adc M SIY  stz M DX   adc M DX   ror M DX   adc M DLIY
sei I IMP  adc M AY   ply I IMP  tdc I IMP  jmp I AXI  adc M AX   ror M AX   adc M ALX
bra I RELB sta M DXI  brl I RELW sta M S    sty X D    sta M D    stx X D    sta M DLI
dey I IMP  bit M IMM  txa I IMP  phb I IMP  sty X A    sta M A    stx X A    sta M AL
bcc I RELB sta M DIY  sta M DI   sta M SIY  sty X DX   sta M DX   stx X DY   sta M DLIY
tya I IMP  sta M AY   txs I IMP  txy I IMP  stz M A    sta M AX   stz M AX   sta M ALX
ldy X IMM  lda M DXI  ldx X IMM  lda M S    ldy X D    lda M D    ldx X D    lda M DLI
tay I IMP  lda M IMM  tax I IMP  plb I IMP  ldy X A    lda M A    ldx X A    lda M AL
bcs I RELB lda M DIY  lda M DI   lda M SIY  ldy X DX   lda M DX   ldx X DY   lda M DLIY
clv I IMP  lda M AY   tsx I IMP  tyx I IMP  ldy X AX   lda M AX   ldx X AY   lda M ALX
cpy X IMM  cmp M DXI  rep I IMM  cmp M S    cpy X D    cmp M D    dec M D    cmp M DLI
iny I IMP  cmp M IMM  dex I IMP  wai I IMP  cpy X A    cmp M A    dec M A    cmp M AL
bne I RELB cmp M DIY  cmp M DI   cmp M SIY  pei I PEI  cmp M DX   dec M DX   cmp M DLIY
cld I IMP  cmp M AY   phx I IMP  stp I IMP  jml I AI   cmp M AX   dec M AX   cmp M ALX
cpx X IMM  sbc M DXI  sep I IMM  sbc M S    cpx X D    sbc M D    inc M D    sbc M DLI
inx M IMP  sbc M IMM  nop I IMP  xba I IMP  cpx X A    sbc M A    inc M A    sbc M AL
beq I RELB sbc M DIY  sbc M DI   sbc M SIY  pea I PEA  sbc M DX   inc M DX   sbc M DLIY
sed I IMP  sbc M AY   plx I IMP  xce I IMP  jsr I AXI  sbc M AX   inc M AX   sbc M ALX
"""
_MODES = {name: value for value, name in enumerate(
    "IMP ACC RELB RELW IMM A AI AL ALX AX AXI AY D DI DIY DLI DLIY DX DXI DY S SIY SIG MVN MVP PEA PEI PER"
    .split())}
_FLAGS = {"I": I, "M": M, "X": X}
_words = _TABLE.split()
OPCODES = tuple((_words[i], _FLAGS[_words[i + 1]], _MODES[_words[i + 2]]) for i in range(0, len(_words), 3))
assert len(OPCODES) == 256
del _words

# Operand.mode's names for MAME's modes
MODE_NAMES = {
    IMP: "implied", ACC: "accumulator", RELB: "relative", RELW: "relative", IMM: "immediate", SIG: "immediate",
    A: "absolute", AX: "absolute_x", AY: "absolute_y", AI: "absolute_ind", AXI: "absolute_x_ind",
    AL: "long", ALX: "long_x", D: "direct", DX: "direct_x", DY: "direct_y", DI: "direct_ind",
    DXI: "direct_x_ind", DIY: "direct_ind_y", DLI: "direct_ind_long", DLIY: "direct_ind_long_y",
    S: "stack", SIY: "stack_ind_y", MVN: "block", MVP: "block", PEA: "pea", PEI: "pei", PER: "per",
}

CONDITIONAL_BRANCHES = {"bpl", "bmi", "bvc", "bvs", "bcc", "bcs", "bne", "beq"}


@dataclass
class Operand:
    mode: str
    value: int = None
    size: int = None
    target: int = None
    source: int = None
    destination: int = None


@dataclass
class Instruction:
    address: int              # 24 bits
    opcode: int
    length: int
    mnemonic: str
    text: str                 # MAME's
    operand: Operand
    flow: str = FLOW_NORMAL
    target: int = None        # 24 bits, where flow goes when it is known from the instruction alone
    m: bool = True            # the flags it was decoded with
    x: bool = True
    raw: bytes = field(default=b"", repr=False)


class FlatMemory:
    """The CPU's 24-bit space from a dict of banks (bank number -> 64 KB bytes as the CPU sees them), or one
    image laid at 'base'. A place nothing maps reads FF."""

    def __init__(self, image=b"", base=0, banks=None):
        self.banks = dict(banks or {})
        for offset in range(0, len(image), 0x10000):
            address = base + offset
            self.banks[address >> 16] = image[offset:offset + 0x10000]

    def read8(self, address):
        data = self.banks.get((address >> 16) & 0xFF)
        offset = address & 0xFFFF
        return data[offset] if data is not None and offset < len(data) else 0xFF


def _signed(value, bits):
    sign = 1 << (bits - 1)
    return value - (sign << 1) if value & sign else value


def _int_str(value, bits):
    """MAME's int_8_str and int_16_str: a negative value is printed as '-$' and its magnitude's low 7 (15)
    bits, so -128 (-32768) prints as '-$0'."""
    mask = (1 << (bits - 1)) - 1
    if value & (1 << (bits - 1)):
        return f"-${(-value) & mask:x}"
    return f"${value & mask:x}"


def decode(mem, address, m=True, x=True):
    """Decode the instruction at the 24-bit 'address'; 'm' and 'x' are the status register's M and X flags
    (True: 8 bits)."""
    bank = address & 0xFF0000
    pc = address & 0xFFFF

    def byte(i):
        return mem.read8(bank | ((pc + i) & 0xFFFF))

    def word(i):
        return byte(i) | (byte(i + 1) << 8)

    def long(i):
        return word(i) | (byte(i + 2) << 16)

    opcode = byte(0)
    name, flag, mode = OPCODES[opcode]
    length = 1
    operand = Operand(MODE_NAMES[mode])
    text = name
    flow = FLOW_NORMAL
    target = None

    if mode == ACC:
        text += "a"
    elif mode == RELB or mode == RELW or mode == PER:
        size = 1 if mode == RELB else 2
        raw = byte(1) if size == 1 else word(1)
        offset = _signed(raw, 8 * size)
        length += size
        destination = bank | ((pc + length + offset) & 0xFFFF)
        operand.value, operand.size = offset, size
        operand.target = destination if mode != PER else destination & 0xFFFF
        text += f" {destination:06x} ({_int_str(raw, 8 * size)})"
        if mode != PER:
            target = destination
            if name in ("bra", "brl"):
                flow = FLOW_JUMP
            else:
                flow = FLOW_BRANCH
    elif mode == IMM:
        wide = (flag == M and not m) or (flag == X and not x)
        if wide:
            operand.value, operand.size = word(1), 2
            text += f" #${operand.value:04x}"
            length += 2
        else:
            operand.value, operand.size = byte(1), 1
            text += f" #${operand.value:02x}"
            length += 1
    elif mode == SIG:
        operand.value, operand.size = byte(1), 1
        text += f" #${operand.value:02x}"
        length += 1
    elif mode in (A, PEA, AI, AX, AXI, AY):
        operand.value = word(1)
        length += 2
        text += {A: " ${:04x}", PEA: " ${:04x}", AI: " (${:04x})", AX: " ${:04x},x", AXI: " (${:04x},x)",
                 AY: " ${:04x},y"}[mode].format(operand.value)
    elif mode in (AL, ALX):
        operand.value = long(1)
        length += 3
        text += f" ${operand.value:06x}" + (",x" if mode == ALX else "")
    elif mode in (D, DI, PEI, DIY, DLI, DLIY, DX, DXI, DY):
        operand.value = byte(1)
        length += 1
        text += {D: " ${:02x}", DI: " (${:02x})", PEI: " (${:02x})", DIY: " (${:02x}),y", DLI: " [${:02x}]",
                 DLIY: " [${:02x}],y", DX: " ${:02x},x", DXI: " (${:02x},x)", DY: " ${:02x},y"}[mode].format(
            operand.value)
    elif mode in (S, SIY):
        operand.value = byte(1)
        length += 1
        offset = _int_str(operand.value, 8)
        text += f" {offset},s" if mode == S else f" ({offset},s),y"
    elif mode in (MVN, MVP):
        operand.destination, operand.source = byte(1), byte(2)
        length += 2
        text += f" ${operand.source:02x}, ${operand.destination:02x}"

    # control flow that is not a relative branch
    if name in ("jmp", "jml"):
        flow = FLOW_JUMP
        if mode == A:
            target = bank | operand.value
        elif mode == AL:
            target = operand.value
    elif name in ("jsr", "jsl"):
        flow = FLOW_CALL
        if mode == A:
            target = bank | operand.value
        elif mode == AL:
            target = operand.value
    elif name in ("rts", "rtl", "rti"):
        flow = FLOW_RETURN
    elif name in ("brk", "cop"):
        flow = FLOW_TRAP
    elif name == "stp":
        flow = FLOW_HALT

    raw = bytes(byte(i) for i in range(length))
    return Instruction(address, opcode, length, name, text, operand, flow, target, m, x, raw)
