"""
Name:        parallel.py
Description: work spread over the machine's cores: an object's method run on many items in forked worker processes

The passes that take longest work on one function at a time, each from what the others' last results were (the data
flow's summaries, the banks pass's). Workers forked from the decompiler as such a pass starts hold the program as it
stands, IR and all; then each batch sends them only what changed since the last (the entries of the object's dicts
that are new objects, and its other attributes that are) and the items, and only the results come back (pickled:
values, never IR nodes, whose identity the notes keyed by id() rely on).

A worker's memory is the parent's until it writes it, and a garbage collection writes much of it, so a worker may come
to hold a copy of all of it: how many run is bounded by the memory the system has free as well as by its cores.
SNES2C_WORKERS sets the number (1: none, every batch in the decompiler's own process); SNES2C_PARALLEL_LOG logs each
batch.
"""
import multiprocessing
import os
import sys
import time
import traceback
import warnings

MINIMUM = 48            # (items in a batch below which sending them costs more than it saves)
_MISSING = object()


def _memory_available():
    """Bytes the system can still give, and this process's resident size, from /proc (None where not known)."""
    try:
        with open("/proc/meminfo") as meminfo:
            fields = dict(line.split(":", 1) for line in meminfo)
        available = int(fields["MemAvailable"].split()[0]) * 1024
        with open("/proc/self/statm") as statm:
            resident = int(statm.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        return available, resident
    except (OSError, KeyError, ValueError, IndexError):
        return None, None


def workers():
    """How many workers to start now: SNES2C_WORKERS, else the cores less one, as many as 60% of the free memory
    holds copies of this process."""
    asked = os.environ.get("SNES2C_WORKERS")
    if asked:
        return max(1, int(asked))
    count = max(1, (os.cpu_count() or 1) - 1)
    available, resident = _memory_available()
    if available and resident:
        count = min(count, max(1, int(available * 0.6 // resident)))
    return count


def _snapshot(value):
    return (value, dict(value)) if isinstance(value, dict) else (value, None)


def _serve(owner, connection):
    """A worker's loop: each message is (changes, method, items); it answers with the method's results, or with
    ("error", text)."""
    while True:
        message = connection.recv()
        if message is None:
            return
        changes, method, items = message
        try:
            for name, change in changes.items():
                if change[0] == "dict":
                    held = getattr(owner, name)
                    held.update(change[1])
                    for key in change[2]:
                        held.pop(key, None)
                else:
                    setattr(owner, name, change[1])
            connection.send(("ok", [getattr(owner, method)(item) for item in items]))
        except Exception:                   # noqa: BLE001 (sent to the decompiler, which raises it)
            connection.send(("error", traceback.format_exc()))


class Workers:
    """Workers forked from 'owner' as they start, which run its methods on batches of items; 'synced' names the
    attributes whose changes each batch sends them first. Use as a context manager: the workers stop as it ends."""

    def __init__(self, owner, synced):
        self.owner, self.synced = owner, tuple(synced)
        self.connections, self.processes = [], []
        count = workers()
        self.sent = {name: _snapshot(getattr(owner, name)) for name in self.synced}
        if count <= 1 or "fork" not in multiprocessing.get_all_start_methods():
            return
        context = multiprocessing.get_context("fork")
        with warnings.catch_warnings():
            # (the decompiler's heartbeat thread: the workers never print, so its lock is never theirs to wait on)
            warnings.simplefilter("ignore", DeprecationWarning)
            for _ in range(count):
                mine, theirs = context.Pipe()
                process = context.Process(target=_serve, args=(owner, theirs), daemon=True)
                process.start()
                theirs.close()
                self.connections.append(mine)
                self.processes.append(process)

    def __enter__(self):
        return self

    def __exit__(self, *exception):
        self.close()

    def close(self):
        for connection in self.connections:
            try:
                connection.send(None)
            except (BrokenPipeError, OSError):
                pass
        for process in self.processes:
            process.join(timeout=5)
            if process.is_alive():
                process.kill()
        self.connections, self.processes = [], []

    def changes(self):
        """What changed in the synced attributes since the workers last heard: {name: ("dict", changed entries,
        removed keys) or ("whole", value)}."""
        found = {}
        for name in self.synced:
            value = getattr(self.owner, name)
            before, entries = self.sent[name]
            if isinstance(value, dict) and entries is not None:
                changed = {key: item for key, item in value.items() if entries.get(key, _MISSING) is not item}
                removed = [key for key in entries if key not in value]
                if changed or removed:
                    found[name] = ("dict", changed, removed)
            elif value is not before:
                found[name] = ("whole", value)
            self.sent[name] = _snapshot(value)
        return found

    def run(self, method, items):
        """[owner.method(item) for item in items], in the workers when the batch is large enough: the results in the
        items' order."""
        items = list(items)
        if not self.processes or len(items) < MINIMUM:
            return [getattr(self.owner, method)(item) for item in items]
        began = time.monotonic()
        changes = self.changes()
        count = len(self.connections)
        for number, connection in enumerate(self.connections):
            connection.send((changes, method, items[number::count]))
        results = [None] * len(items)
        for number, connection in enumerate(self.connections):
            status, found = connection.recv()
            if status != "ok":
                raise RuntimeError(f"a worker failed:\n{found}")
            results[number::count] = found
        if os.environ.get("SNES2C_PARALLEL_LOG"):
            print(f"parallel: {method} on {len(items)} items, {count} workers, {time.monotonic() - began:.2f} s",
                  file=sys.stderr, flush=True)
        return results


class Serial:
    """Workers' interface with no workers: every batch in this process (a pass run where none were started)."""

    def __init__(self, owner):
        self.owner = owner

    def run(self, method, items):
        return [getattr(self.owner, method)(item) for item in items]
