"""How a process that has a deadline sets itself up: a core of its own and
real-time priority where the OS allows (`pin`), its own sources of pauses
removed (`low_jitter`), and the choice of the pacer's core (`pacer_core`).
"""
from __future__ import annotations

import gc
import logging
import os

log = logging.getLogger(__name__)


def low_jitter(touch_mb: int = 64) -> str:
    """Remove the process's own sources of pauses as far as the OS allows:
    freeze and stop the cyclic garbage collector, keep freed memory in the
    heap instead of returning it to the kernel, lock the memory where the
    limits allow, and pre-touch `touch_mb` of heap, so that growing into it
    takes no page faults. A pacer process under ILSTACK_LOWJITTER=1."""
    import ctypes
    notes = []
    gc.collect()
    gc.freeze()
    gc.disable()
    notes.append("gc off")
    try:
        libc = ctypes.CDLL(None)
        M_TRIM_THRESHOLD, M_MMAP_THRESHOLD = -1, -3
        libc.mallopt(M_TRIM_THRESHOLD, 1 << 30)
        libc.mallopt(M_MMAP_THRESHOLD, 1 << 30)
        notes.append("no trim")
        MCL_CURRENT, MCL_FUTURE = 1, 2
        if libc.mlockall(MCL_CURRENT | MCL_FUTURE) == 0:
            notes.append("mlockall")
    except (OSError, AttributeError):
        pass
    buf = bytearray(touch_mb << 20)
    for i in range(0, len(buf), 4096):
        buf[i] = 1
    del buf
    notes.append(f"{touch_mb} MB touched")
    return ", ".join(notes)


def gc_watch(out=None, min_ms: float = 1.0) -> bool:
    """Diagnostic, under ILSTACK_GCWATCH=1: report each garbage collection
    that takes `min_ms` or more, with its end on CLOCK_MONOTONIC (the clock
    of the traces), so a pause can be matched to late buckets. The line is
    printed to `out` when one is given, else logged as a WARNING by this
    module's logger: the gc callback only puts it on a queue and a thread of
    its own logs it, because a log call made from a gc callback can deadlock
    against logging.config.dictConfig or logging.shutdown, which take
    logging's locks in the other order."""
    if not os.environ.get("ILSTACK_GCWATCH"):
        return False
    import time
    began = [0.0]
    if out is None:
        import queue
        import threading
        pending = queue.SimpleQueue()

        def drain():
            while True:
                log.warning("%s", pending.get())
        threading.Thread(target=drain, name="gcwatch", daemon=True).start()
        report = pending.put
    else:
        def report(line):
            print(line, file=out, flush=True)

    def watch(phase, info):
        now = time.monotonic()
        if phase == "start":
            began[0] = now
        elif now - began[0] >= min_ms / 1e3:
            report(f"GCWATCH gen {info['generation']} {(now - began[0]) * 1e3:.2f} ms, collected {info['collected']}, "
                   f"ended at {now:.6f}")
    gc.callbacks.append(watch)
    return True


def pin(core: int | None, realtime: bool = True) -> str:
    """Pin this process to a core and raise its priority where the OS allows.
    `realtime=False` for a loop that busy-polls: the kernel lets real-time
    tasks run 95 % of each second (sched_rt_runtime_us) and parks one that
    never sleeps for the other 50 ms, which is worse than normal priority on
    a core of its own."""
    notes = []
    if os.environ.get("ILSTACK_LOWJITTER"):
        notes.append(low_jitter())
    if core is not None and hasattr(os, "sched_setaffinity"):
        try:
            os.sched_setaffinity(0, {core})
            notes.append(f"pinned to core {core}")
        except OSError as e:
            notes.append(f"could not pin to core {core}: {e}")
    if not realtime:
        notes.append("normal priority (busy-polls)")
    elif hasattr(os, "sched_setscheduler"):
        try:
            os.sched_setscheduler(0, os.SCHED_FIFO, os.sched_param(50))
            notes.append("SCHED_FIFO")
        except (OSError, AttributeError):
            pass
    return ", ".join(notes) or "no pinning available"


def pacer_core(spec) -> int | None:
    """The core for a pacer process. `auto` takes the highest core this
    process may run on and keeps every thread of this (main) process off it
    and off its SMT siblings where any other core is left, so that the
    sender never shares the pacer's physical core; threads started later
    inherit that. A number names the core; `none` leaves it to the OS."""
    if spec in (None, "none"):
        return None
    if spec != "auto":
        return int(spec)
    if not hasattr(os, "sched_getaffinity"):
        return None
    cpus = os.sched_getaffinity(0)
    core = max(cpus)
    rest = cpus - {core} - _siblings(core) or cpus - {core}
    if rest:
        _all_threads_onto(rest)
    return core


def _all_threads_onto(cpus: set[int]) -> None:
    """Every thread of this process onto `cpus`: each task under
    /proc/self/task (Linux), past one that has ended since the listing;
    without that list the calling thread only."""
    try:
        tasks = [int(t) for t in os.listdir("/proc/self/task")]
    except OSError:
        os.sched_setaffinity(0, cpus)
        return
    for tid in tasks:
        try:
            os.sched_setaffinity(tid, cpus)
        except ProcessLookupError:
            pass


def _siblings(core: int) -> set[int]:
    """The core's SMT siblings from sysfs (Linux); empty where unknown."""
    try:
        with open(f"/sys/devices/system/cpu/cpu{core}/topology/thread_siblings_list") as f:
            text = f.read().strip()
    except OSError:
        return set()
    out = set()
    for part in text.split(","):
        a, _, b = part.partition("-")
        out.update(range(int(a), int(b or a) + 1))
    return out
