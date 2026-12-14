"""
Name:        emit.py
Description: writes a SNES game's 65816 functions as C, through the decompiler's writer

The decompiler's FunctionWriter does the work (decompiler/emit.py); this gives it the SNES's memory and the
65816's effects. Memory, at the places w65816/banks.py and place() give (one address for all mirrors):
  - work RAM ($7E0000-$7FFFFF) holds the variables, lvalues over the console's RAM (RAM8, RAM16: the state stays
    the console's bytes, so it compares byte for byte with the reference);
  - the ROM holds the tables, read through rom();
  - the registers of the PPU, the CPU and the DMA ($2100-$21FF, $4016-$4017, $4200-$43FF) go through the bus,
    snes_read8 and snes_write8, which keep the timing model (the board catches up first);
  - an address the C cannot know goes through the bus too.
The timing model's effects (snes_block, cycles, cycles_if, fetch_cycles) and the CPU's (set_i, native_mode,
core_call, wai, stp, brk, cop) print as calls of the runtime (snes/runtime/snes_runtime.h).
"""
import re

from decompiler import cprint
from decompiler import emit
from v60 import ir

WORK_RAM = (0x7E0000, 0x800000)
HARDWARE = [(0x2100, 0x2200, "PPU"), (0x4016, 0x4018, "JOYPAD"), (0x4200, 0x4220, "CPU"), (0x4300, 0x4380, "DMA")]


# the console's registers by the names the SNES's documentation gives them, the same for every game
REGISTER_NAMES = dict(zip(range(0x2100, 0x2144), (
    "INIDISP OBSEL OAMADDL OAMADDH OAMDATA BGMODE MOSAIC BG1SC BG2SC BG3SC BG4SC BG12NBA BG34NBA BG1HOFS BG1VOFS "
    "BG2HOFS BG2VOFS BG3HOFS BG3VOFS BG4HOFS BG4VOFS VMAIN VMADDL VMADDH VMDATAL VMDATAH M7SEL M7A M7B M7C M7D M7X "
    "M7Y CGADD CGDATA W12SEL W34SEL WOBJSEL WH0 WH1 WH2 WH3 WBGLOG WOBJLOG TM TS TMW TSW CGWSEL CGADSUB COLDATA "
    "SETINI MPYL MPYM MPYH SLHV RDOAM RDVRAML RDVRAMH RDCGRAM OPHCT OPVCT STAT77 STAT78 APUIO0 APUIO1 APUIO2 "
    "APUIO3").split()))
REGISTER_NAMES.update({0x2180: "WMDATA", 0x2181: "WMADDL", 0x2182: "WMADDM", 0x2183: "WMADDH",
                       0x4016: "JOYSER0", 0x4017: "JOYSER1"})
REGISTER_NAMES.update(zip(range(0x4200, 0x4220), (
    "NMITIMEN WRIO WRMPYA WRMPYB WRDIVL WRDIVH WRDIVB HTIMEL HTIMEH VTIMEL VTIMEH MDMAEN HDMAEN MEMSEL - - RDNMI "
    "TIMEUP HVBJOY RDIO RDDIVL RDDIVH RDMPYL RDMPYH JOY1L JOY1H JOY2L JOY2H JOY3L JOY3H JOY4L JOY4H").split()))
for _channel in range(8):
    REGISTER_NAMES.update({0x4300 | _channel << 4 | offset: f"{name}{_channel}" for offset, name in enumerate(
        "DMAP BBAD A1TL A1TH A1B DASL DASH DASB A2AL A2AH NTRL".split())})
REGISTER_NAMES = {address: name for address, name in REGISTER_NAMES.items() if name != "-"}


def name_registers(names):
    """Gives the console's registers their names (REGISTER_NAMES) where the symbols name none."""
    taken = {name for name, _ in names.hardware.values()} | {name for name, _ in names.variables.values()}
    for address, name in REGISTER_NAMES.items():
        if address not in names.hardware and name not in taken:
            names.hardware[address] = (name, "u8")


def rom_areas(cart):
    """The ROM's canonical places, as ranges: a LoROM game's banks hold it at $8000-$FFFF, a HiROM game's at
    $0000-$FFFF from $40 (canonical: w65816/cartridge.py)."""
    areas = []
    for bank in range(0x7E):
        for low in (0x0000, 0x8000):
            if cart.canonical(bank << 16 | low) is not None and cart.canonical(bank << 16 | low | 0x7FFF) is not None:
                areas.append((bank << 16 | low, (bank << 16 | low) + 0x8000))
    merged = []
    for start, end in areas:
        if merged and merged[-1][1] == start:
            merged[-1] = (merged[-1][0], end)
        else:
            merged.append((start, end))
    return tuple(merged)


def use_memory_map(names, cart):
    """Makes the SNES's memory the one decompiler/memory.py and decompiler/pointers.py work on."""
    from decompiler import memory
    from decompiler import pointers
    emit.REGIONS = []                  # (the board's memories are behind the bus: snes_read8, snes_write8)
    emit.BOARD_MEMORIES = set()
    memory.WORK_RAM = WORK_RAM
    memory.ROM_AREAS = rom_areas(cart)
    memory.ADDRESS_MASK = 0xFFFFFF
    memory.ADDRESS_DIGITS = 6
    memory.RAM_MACRO, memory.ROM_MACRO = "RAM", "ROM"
    memory.RAM_FUNCTION, memory.ROM_FUNCTION = "ram", "rom"
    memory.LOADED_TABLES = False
    memory.COUNTED_FROM_ONE = False
    memory.NAMES_BEFORE_TABLES = 0
    memory.UNBOUNDED_READS = False
    memory.PAGED = True
    memory.BEFORE_ARRAYS = False   # (X or Y may be 0 where the code reads one byte before an array)
    memory.PLAYER_FIELDS = None
    memory.CANONICAL = lambda address: address
    memory.ROM_NAMES_FROM = 0x8000
    memory.VARIABLES = None
    memory.HARDWARE = list(HARDWARE)
    memory.BUS_ONLY = []
    memory.BYTE_INDEXES = True
    memory.NAMED_BASES = {}
    memory.NOTES = {
        "variables": ["/* the game's variables in work RAM ($7E0000-$7FFFFF) */"],
        "scoped": ["/* work RAM as one family of functions uses it */"],
        "tables": ["/* data in the ROM the code reads */"],
        "hardware": ["/* the console's registers (read and written through the bus) */"],
    }
    pointers.STRUCTS = dict(names.structs)
    pointers.PLAYERS = (0, 0, 0)
    pointers.VARIABLES = None
    pointers.CONTEXT_KINDS = {}
    pointers.OBJECT_REGISTERS = ()
    pointers.HANDLER_FIELD = None
    pointers.WORK_RAM = WORK_RAM
    pointers.ADDRESS_MASK = 0xFFFFFF
    pointers.POINTER_BITS = 16
    pointers.PAGE_LINKS = False
    pointers.ROM_DATA = memory.ROM_AREAS[0] if memory.ROM_AREAS else (0, 0)
    pointers.ARRAYS = {}
    pointers.INSTANCES = {}
    pointers.VARIABLE_BLOCKS = {}
    pointers.BASE_KINDS = {}
    pointers.PAGE_LINK_KINDS = {}
    pointers.NESTED = {}
    pointers.BELOW = {}
    pointers.OWN_REGISTERS = ()
    pointers.STRUCT_FUNCTION = "ram"
    pointers.ROM_STRUCTS = set(names.rom_structs)
    pointers.RUNS = set(names.rom_structs)
    pointers.ELEMENTS = dict(names.arrays)
    pointers.RECORD_TABLES = dict(names.record_tables)
    pointers.FIELD_ARRAYS = {}
    pointers.ROM_FUNCTION = "rom"
    pointers.CONSTANTS = True
    pointers.PAGED = False
    pointers.NESTED_FAMILIES = False


class SnesNames(emit.Names):
    def memory(self, load):
        found = super().memory(load)
        if found is not None:
            return found
        # a computed address, or the console's registers: over the bus
        return f"snes_read{load.bits}({self.writer.exact(load.address)})", False


HELPERS = {"i_flag": "interrupts_disabled", "v_flag": "overflow_flag", "b_reg": "accumulator_b", "m_flag": "accumulator_8bit", "x_flag": "index_8bit",
           "e_flag": "emulation_mode", "mx_flags": "width_flags", "thread_token": "thread_token",
           "thread_site": "thread_site"}


class SnesPrinter(emit.Printer):
    def __init__(self, writer):
        super().__init__(writer)
        self.names = SnesNames(writer)

    def helper(self, name, args, bits):
        values = ", ".join(self.exact(arg).text for arg in args)
        if name in HELPERS:
            return cprint.Value(f"{HELPERS[name]}()", cprint.PRIMARY, True, "u32")
        if name in ("core_register", "core_flag"):
            return cprint.Value(f"{name}({args[0].value})", cprint.PRIMARY, True, "u32")
        if name == "known_target":
            return cprint.Value(f"known_target(0x{args[0].value:06X}u, {self.exact(args[1]).text})", cprint.PRIMARY,
                                True, "u32")
        if name == "unknown_target":
            return cprint.Value("unknown_target()", cprint.PRIMARY, True, "u32")
        if name == "core_left_caller":
            return cprint.Value(f"core_left_caller({args[0].value})", cprint.PRIMARY, True, "u32")
        if name == "table_target":
            return cprint.Value(f"table_target({values})", cprint.PRIMARY, True, "u32")
        if name == "taken":
            # (a branch's condition that also pays its taken cost when it holds: snes_runtime.h taken)
            return cprint.Value(f"taken({values})", cprint.PRIMARY, True, "u32")
        # the arithmetic of ADC and SBC (binary and decimal), as the reference's core does: rt65816.h
        return cprint.Value(f"rt_{name}({values})", cprint.PRIMARY, True, "u32")


class SnesWriter(emit.FunctionWriter):
    # what C can call without letting the board run (it runs at snes_block and the bus calls only, snes_machine.c):
    # time added to the pending count, work RAM and ROM read in place, and the core's register values
    QUIET_CALLS = frozenset({"binary_stack_sum", "open_bus", "cycles", "cycles_if", "taken", "access_cycles", "AS8",
                             "AT8", "AS16", "AT16", "RAM8", "RAM16", "ROM8", "ROM16", "ram", "rom",
                             "set_overflow_flag", "overflow_flag", "set_accumulator_b", "accumulator_b",
                             "set_interrupts_disabled", "set_widths"})

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.printer = SnesPrinter(self)

    def statement(self, statement):
        if isinstance(statement, ir.Store):
            target = self.memory(statement.address, statement.bits, id(statement))
            if target is not None and target[2]:
                return [self.assignment(target[0], statement, target[1])]
            if target is not None:
                raise emit.EmitError(f"{self.function.name}: writes the ROM")
            return [f"snes_write{statement.bits}({self.exact(statement.address)}, "
                    f"{self.stored(statement.value, statement.bits, statement.bits in (8, 16))});"]
        return super().statement(statement)

    def effect(self, statement):
        name, args = statement.name, statement.args
        if name == "snes_block":
            return [f"snes_block(0x{args[0].value:06X}u, {charge(args[2].value, args[3].value)});"]
        if name == "cycles":
            return [f"cycles({charge(args[0].value, 0)});"]
        if name == "rom_cycles":
            return [f"cycles({charge(0, args[0].value)});"]
        if name == "branch_taken":
            return ["branch_taken();"]
        if name == "set_widths":
            return [f"set_widths({args[0].value});"]
        if name == "fetch_cycles":
            return [f"fetch_cycles({args[0].value}, 0x{args[1].value >> 16:02X});"]
        if name == "cycles_if":
            known = constant(args[0])
            if known is not None:
                return [f"cycles({args[1].value});"] if known else []
            return [f"cycles_if({self.exact(args[0])}, {args[1].value});"]
        if name == "access_cycles":
            return [f"access_cycles({self.exact(args[0])});"]
        if name == "set_i":
            return [f"set_interrupts_disabled({self.exact(args[0])});"]
        if name == "set_v":
            return [f"set_overflow_flag({self.exact(args[0])});"]
        if name == "set_b":
            return [f"set_accumulator_b({self.exact(args[0])});"]
        if name == "native_mode":
            return ["native_mode();"]
        if name == "core_table_call":
            values = ", ".join(self.exact(arg) for arg in args[3:13])
            return [f"core_table_call(0x{args[0].value:06X}u, {args[1].value}, {args[2].value}, {values}, "
                    f"0x{args[13].value:06X}u, 0x{args[14].value:06X}u, 0x{args[15].value:06X}u, {args[16].value}, "
                    f"{self.exact(args[17])});"]
        if name == "stack_set":
            return [f"stack_set({self.exact(args[0])});"]
        if name == "core_call":
            values = ", ".join(self.exact(arg) for arg in args[3:])
            # (core_call_d: code that leaves another D, which the C takes after it)
            call = "core_call_d" if getattr(statement, "leaves_d", False) else "core_call"
            return [f"{call}(0x{args[0].value:06X}u, {args[1].value}, {args[2].value}, {values});"]
        if name == "core_jump":
            values = ", ".join(self.exact(arg) for arg in args[3:])
            return [f"core_jump({self.exact(args[0])}, {args[1].value}, {args[2].value}, {values});"]
        if name == "core_interrupt_state":
            return [f"core_interrupt_state({', '.join(self.exact(arg) for arg in args)});"]
        if name == "thread_yield":
            values = ", ".join(self.exact(arg) for arg in args[1:])
            return [f"thread_yield(0x{args[0].value:06X}u, {values});"]
        if name == "thread_switch":
            values = ", ".join(self.exact(arg) for arg in args[2:])
            return [f"thread_switch({self.exact(args[0])}, 0x{args[1].value:06X}u, {values});"]
        if name == "open_bus":
            return [f"open_bus(0x{args[0].value:02X}u);"]
        if name == "binary_stack_sum":
            return [f"binary_stack_sum({self.exact(args[0])}, 0x{args[1].value:06X}u);"]
        if name == "invalid_flags":
            return [f"invalid_flags(0x{args[0].value:06X}u);"]
        if name in ("wai", "stp"):
            return [f"{ {'wai': 'wait_for_interrupt', 'stp': 'stop'}[name] }();"]
        if name in ("brk", "cop"):
            return [f"software_interrupt_{name}(0x{args[0].value:06X}u);"]
        raise emit.EmitError(f"{self.function.name}: effect {name}")


def charge(cycles, fast):
    """The argument that charges a segment's time: its master cycles, and its reads of the fast ROM banks."""
    if not fast:
        return str(cycles)
    return f"{cycles} + fast_reads({fast})" if cycles else f"fast_reads({fast})"


COMPARE = {"eq": lambda a, b: a == b, "ne": lambda a, b: a != b, "ult": lambda a, b: a < b,
           "ule": lambda a, b: a <= b, "ugt": lambda a, b: a > b, "uge": lambda a, b: a >= b}


def constant(expression):
    """The value of an expression of constants (a page crossing of a constant index), or None."""
    from decompiler import structure
    if isinstance(expression, ir.Op) and expression.name in COMPARE:
        values = [constant(arg) for arg in expression.args]
        return None if None in values else int(COMPARE[expression.name](*values))
    return structure.evaluate(expression, lambda load: None)


class SnesEmitter(emit.Emitter):
    def __init__(self, functions, signatures, names, memory_, always, layouts, context=()):
        # (a function that reads its own return address, PLA then a jump, gets it from its callers: decompile.py)
        import decompile
        super().__init__(functions, signatures, names, tuple(context), decompile.needs_return_address(functions),
                         memory_, always, lambda address: 0)
        self.layouts = layouts
        self.saved_locals = True
        self.reroll = True
        self.flow = None

    def restores_current(self, entry):
        return None, None


def drop_unchanged_copies(text):
    """A function's C without the copies back of what it was handed and kept: 'uint16_t x = (uint16_t)*p_x;' that
    nothing assigns (nor takes &x of), with *p_x a uint16_t, makes '*p_x = x;' write what is there already, until p_x
    goes on to a callee: a copy after that puts back what the callee changed, and stays (in a function with a loop,
    where a later line may run first, every copy stays where p_x goes on at all). A local the function then never
    reads goes too. Returns the text."""
    lines = text.split("\n")
    prototype = next((line for line in lines if "(" in line and not line.startswith(("/*", "\t"))), "")
    for match in re.finditer(r"\b(u?int(?:8|16|32)_t) \*p_(\w+)", prototype):
        kind, name = match.groups()
        local = re.compile(rf"^\t{kind} {name} = (?:\({kind}\))?\*p_{name};$")
        copy_back = f"*p_{name} = {name};"
        declared = [index for index, line in enumerate(lines) if local.match(line)]
        if len(declared) != 1:
            continue
        body = [line for index, line in enumerate(lines) if index != declared[0] and line.strip() != copy_back
                and line is not prototype]
        joined = "\n".join(body)
        if re.search(rf"(?<![\w.>])(?:\+\+|--){name}\b|&{name}\b|\b{name}\s*(?:[-+*/%&|^]|<<|>>)?=(?!=)|\b{name}\s*(?:\+\+|--)",
                     joined):
            continue
        mention = re.compile(rf"\bp_{name}\b")
        handed = [index for index, line in enumerate(lines) if index > declared[0] and line.strip() != copy_back
                  and mention.search(line)]
        if handed and re.search(r"\b(?:while|for|do)\b", text):
            continue
        first = handed[0] if handed else len(lines)
        lines = [line for index, line in enumerate(lines) if index >= first or line.strip() != copy_back]
        if not re.search(rf"\b{name}\b", "\n".join(line for index, line in enumerate(lines)
                                                    if not local.match(line) and line is not prototype)):
            lines = [line for line in lines if not local.match(line)]
    return "\n".join(lines)
