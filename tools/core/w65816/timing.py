"""
Name:        timing.py
Description: the master cycles of a function's memory accesses, counted where the C cannot count them itself

The timing model (snesref --leaders --lazy; w65816/function.py) has the board run where a block starts and before
the CPU touches its registers. In readable C most accesses are plain variables of work RAM and tables of the ROM,
which take no time of their own: their time is added here to the block's cycles, once it is known which memory
each reaches. After the data bank and the direct page are known (w65816/banks.py), every access's address is
followed as a range of addresses, through the constants, the temporaries and the registers' widths:
  - a range the access costs the same in everywhere (work RAM 8, the ROM's slow banks 8, ...) adds that to its
    segment's cost;
  - a range in the fast banks ($80-$FF) of a ROM costs 6 or 8 by the console's setting at $420D: the segment's
    fast reads, which the runtime counts (fast_reads, with the fetches of code a cart.fast_code() game runs there);
  - a range in the board's registers ($2000-$5FFF of the system banks) is the bus's: snes_read8 and snes_write8
    catch the board up to the cycles before them, then run the access with its time (LakeSnes's snes_cpuRead);
  - any other range costs what the runtime finds at run time: Effect access_cycles(address), before the access,
    which counts nothing for a register (the bus does).
A segment runs from a block's start, or from just after a point the board looks (a call, an access over the bus or
whose place the runtime finds, an effect of the runtime's), to the next such point. All its fixed cost, the fetches,
idle cycles and accesses alike, is counted at its start: snes_block(address, cycles) at a block's start, cycles(n)
after such a point. Only a cost that hangs on data stays where it is (cycles_if(condition, n): a page crossed, a
16-bit access); a branch's taken cost goes on its way (taken_edges: branch_taken()), so the condition serves the
branch alone. Nothing in a segment can see the board, so its time may be counted anywhere in it, and the start is
where the C reads best. It runs before anything takes a statement away (a read whose value nothing uses still takes
its time).
"""
from v60 import ir


def access_time(address):
    """LakeSnes's snes_getAccessTime, without the fast ROM: (cycles, fast) where fast says a ROM bank of $80-$FF
    (6 or 8 by $420D)."""
    bank, low = (address >> 16) & 0xFF, address & 0xFFFF
    if (bank < 0x40 or 0x80 <= bank < 0xC0) and low < 0x8000:
        if low < 0x2000 or low >= 0x6000:
            return 8, False
        if low < 0x4000 or low >= 0x4200:
            return 6, False
        return 12, False
    return 8, bank >= 0x80


def register(address):
    bank, low = (address >> 16) & 0xFF, address & 0xFFFF
    return (bank < 0x40 or 0x80 <= bank < 0xC0) and 0x2000 <= low < 0x6000


def interval(node, temps):
    """(low, high) of the values 'node' may have, or None when it may be anything of its width."""
    if isinstance(node, ir.Const):
        return node.value, node.value
    if isinstance(node, ir.Temp):
        return temps.get(node.name) or (0, (1 << node.bits) - 1)
    if isinstance(node, (ir.Reg, ir.Flag, ir.Load, ir.Stack)):
        return 0, (1 << node.bits) - 1
    if not isinstance(node, ir.Op):
        return None
    top = (1 << node.bits) - 1
    args = [interval(arg, temps) for arg in node.args]
    if any(arg is None for arg in args):
        return 0, top
    if node.name == "zext":
        return args[0]
    if node.name == "trunc":
        low, high = args[0]
        return (low, high) if high <= top else (0, top)
    if node.name == "add":
        low, high = args[0][0] + args[1][0], args[0][1] + args[1][1]
        return (low, high) if high <= top else (0, top)
    if node.name == "sub" and args[1][0] == args[1][1]:
        low, high = args[0][0] - args[1][0], args[0][1] - args[1][0]
        return (low, high) if low >= 0 else (0, top)
    if node.name == "and" and args[1][0] == args[1][1]:
        mask = args[1][0]
        low, high = args[0]
        if high <= mask and (mask + 1) & mask == 0:
            return low, high                    # (a mask that keeps every value of the range)
        if args[0][0] == args[0][1]:
            return low & mask, low & mask
        return 0, mask
    if node.name == "or" and all(a[0] == a[1] for a in args):
        return args[0][0] | args[1][0], args[0][0] | args[1][0]
    if node.name == "or":
        # a bank and an address in it: (bank << 16) | low, the bank one value
        (a_low, a_high), (b_low, b_high) = args
        for (c_low, c_high), (r_low, r_high) in (((a_low, a_high), (b_low, b_high)), ((b_low, b_high), (a_low, a_high))):
            if c_low == c_high and c_low & 0xFFFF == 0 and r_high <= 0xFFFF:
                return c_low | r_low, c_low | r_high
        return 0, top
    if node.name == "shl" and args[1][0] == args[1][1]:
        low, high = args[0][0] << args[1][0], args[0][1] << args[1][0]
        return (low, high) if high <= top else (0, top)
    if node.name == "shr" and args[1][0] == args[1][1]:
        return args[0][0] >> args[1][0], args[0][1] >> args[1][0]
    return 0, top


def cost(address, temps):
    """('fixed', n), ('fast',), ('bus',) or ('runtime',) for an access at 'address' (an expression)."""
    found = interval(address, temps)
    low, high = found if found is not None else (0, 0xFFFFFFFF)
    high = min(high, 0xFFFFFF)
    if high - low > 0x10000:
        return ("runtime",)
    if register(low) and register(high) and (low >> 16) == (high >> 16) \
            and len({access_time(low)[0], access_time(high)[0]}) == 1 \
            and not (low <= ((low & ~0xFFFF) | 0x4200) <= high and low < ((low & ~0xFFFF) | 0x4200)) \
            and not (low <= ((low & ~0xFFFF) | 0x4000) <= high and low < ((low & ~0xFFFF) | 0x4000)):
        return ("bus", access_time(low)[0])
    # the same cost all along the range: its ends and every edge of the map in between
    edges = {low, high} | {a for a in range(low & ~0x1FFF, high + 1, 0x2000) if low <= a <= high} \
        | {a for a in (low | 0x41FF, low | 0x4200) if low <= a <= high}
    costs = {access_time(a) for a in edges}
    if any(register(a) for a in edges):
        return ("runtime",)
    if len(costs) != 1:
        return ("runtime",)
    cycles, fast = costs.pop()
    return ("fast",) if fast else ("fixed", cycles)


# the register S's value is in (decompiler/stack.py's STACK_VALUE), set by the driver
STACK_VALUE = None


def on_stack(address):
    """Whether an access's address is S's value moved: the stack pass's for code that moved S into memory to fill a
    table with pushes (stack.MOVED), whose pushes and pulls stay accesses. They were the stack's, which
    w65816/function.py counted (International Superstar Soccer Deluxe's 0090F2, PHY PHY into the OAM buffer)."""
    return STACK_VALUE is not None and any(isinstance(node, ir.Reg) and node.index == STACK_VALUE
                                           for node in ir.walk(address))


def accesses(statement):
    """The addresses of a statement's accesses besides the stack's (w65816/function.py counts those)."""
    found = []
    for expression in ir.statement_expressions(statement):
        for node in ir.walk(expression):
            if isinstance(node, ir.Load) and not on_stack(node.address):
                found += [node.address] * (node.bits // 8)   # (each byte takes its time)
    if isinstance(statement, ir.Store) and not on_stack(statement.address):
        found.append(statement.address)
        if statement.bits == 16:
            found.append(statement.address)    # (two bytes: both take their time)
    return found


# effects that only add to the CPU's time (or change nothing the board sees): the others are points where the board
# may run (a catch-up), as are calls and the accesses that go over the bus
TIME_ONLY = {"cycles", "fetch_cycles", "cycles_if", "rom_cycles", "access_cycles", "set_i", "native_mode",
             "set_widths"}


class Segment:
    """The code between two points where the board may run: what it costs whatever happens in it (master cycles,
    and reads of the fast ROM banks, 6 or 8 each), charged where it starts."""

    def __init__(self, charge):
        self.charge = charge        # the snes_block effect it starts with, or a placeholder in the statements
        self.cycles = 0
        self.fast = 0


def count(function, fast_code=False):
    """Puts the time of the function's code where each segment starts (in place): in the block's snes_block
    effect, as Effect("snes_block", (address, widths, cycles, fast reads)), or as Effect cycles (and rom_cycles)
    after a point where the board may run. Inside a segment nothing sees the CPU's time, so its fixed cost can be
    charged at once; what depends on the values (a branch taken, an index crossing a page) stays where it is
    (cycles_if), and so does the time of an access only the running code can place (access_cycles). An
    instruction's fetches cost 8 each, or are reads of the fast banks where the game's code runs there
    ('fast_code'). Returns {kind of access: how many}."""
    tally = {}
    for block in function.blocks.values():
        temps = {}
        out = []
        segments = []

        def begin(charge):
            segment = Segment(charge)
            segments.append(segment)
            if charge is None:
                segment.charge = ("slot", len(out))
                out.append(None)
            return segment

        segment = begin(None)
        for statement in block.statements:
            if isinstance(statement, ir.Effect) and statement.name == "cycles":
                segment.cycles += statement.args[0].value
                continue
            if isinstance(statement, ir.Effect) and statement.name == "fetch_cycles":
                if fast_code:
                    segment.fast += statement.args[0].value
                else:
                    segment.cycles += 8 * statement.args[0].value
                continue
            if isinstance(statement, ir.Effect) and statement.name == "snes_block":
                if out == [None] and not segment.cycles and not segment.fast:
                    out.clear()
                    segments.pop()
                out.append(statement)
                segment = begin(statement)
                continue
            observes = isinstance(statement, ir.Call) \
                or (isinstance(statement, ir.Effect) and statement.name not in TIME_ONLY)
            after = None
            for address in accesses(statement):
                kind = cost(address, temps)
                tally[kind[0]] = tally.get(kind[0], 0) + 1
                target = segment if after is None else after
                if kind[0] == "fixed":
                    target.cycles += kind[1]
                elif kind[0] == "fast":
                    target.fast += 1
                else:
                    if kind[0] == "runtime":
                        out.append(ir.Effect("access_cycles", (address,)))
                    observes = True
                    after = after or Segment(None)      # (what the statement does after the access: the next one's)
            if isinstance(statement, ir.SetTemp):
                temps[statement.temp.name] = interval(statement.value, temps)
            out.append(statement)
            if observes:
                carried = after
                segment = begin(None)
                if carried is not None:
                    segment.cycles += carried.cycles
                    segment.fast += carried.fast
        # the charges, where each segment starts
        for segment in segments:
            if isinstance(segment.charge, ir.Effect):
                effect = segment.charge
                effect.args = tuple(effect.args[:2]) + (ir.const(segment.cycles, 32), ir.const(segment.fast, 32))
            else:
                made = []
                if segment.cycles:
                    made.append(ir.Effect("cycles", (ir.const(segment.cycles, 32),)))
                if segment.fast:
                    made.append(ir.Effect("rom_cycles", (ir.const(segment.fast, 32),)))
                out[segment.charge[1]] = made
        block.statements = [statement for item in out
                            for statement in (item if isinstance(item, list) else [item] if item is not None else [])]
    return tally


def taken_edges(function):
    """A branch's taken cost (6 cycles: cycles_if on the branch's own condition, the last of its block) goes on the
    way it is taken: a block of its own there, Effect("branch_taken"), so that the condition serves the branch
    alone. In place; returns how many."""
    count = 0
    for label, block in list(function.blocks.items()):
        end = block.end
        if not isinstance(end, ir.Branch) or not block.statements:
            continue
        last = block.statements[-1]
        if not (isinstance(last, ir.Effect) and last.name == "cycles_if" and last.args[0] == end.condition
                and last.args[1] == ir.const(6, last.args[1].bits)):
            continue
        block.statements.pop()
        edge = ("taken", label)
        made = type(block)(edge, [ir.Effect("branch_taken", ())], ir.Goto(end.target))
        made.end.origin = getattr(end, "origin", None)
        function.blocks[edge] = made
        end.target = edge
        count += 1
    return count
