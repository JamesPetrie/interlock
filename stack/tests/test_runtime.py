import gc
import io
import logging
import threading
import types

from ilstack import runtime


class Lines(logging.Handler):
    """Collects the GCWATCH records and says when a full collection's arrived."""

    def __init__(self):
        super().__init__()
        self.records = []
        self.full = threading.Event()

    def emit(self, record):
        text = record.getMessage()
        if text.startswith("GCWATCH "):
            self.records.append(record)
            if text.startswith("GCWATCH gen 2 "):
                self.full.set()


def test_gc_watch_logs_through_a_thread_and_prints_to_a_given_stream(monkeypatch):
    monkeypatch.setenv("ILSTACK_GCWATCH", "1")
    lines = Lines()
    runtime.log.addHandler(lines)
    before = list(gc.callbacks)
    try:
        assert runtime.gc_watch(min_ms=0)
        gc.collect()
        assert lines.full.wait(5), "no GCWATCH record from the drain thread"
        record = lines.records[-1]
        assert record.name == "ilstack.runtime" and record.levelno == logging.WARNING
        assert record.threadName == "gcwatch"
        assert " ms, collected " in record.getMessage() and " ended at " in record.getMessage()

        for cb in [cb for cb in gc.callbacks if cb not in before]:
            gc.callbacks.remove(cb)
        drains = sum(t.name == "gcwatch" for t in threading.enumerate())
        out = io.StringIO()
        assert runtime.gc_watch(out=out, min_ms=0)
        gc.collect()
        assert any(line.startswith("GCWATCH gen 2 ") for line in out.getvalue().splitlines())
        assert sum(t.name == "gcwatch" for t in threading.enumerate()) == drains     # no thread, so no log path
    finally:
        for cb in [cb for cb in gc.callbacks if cb not in before]:
            gc.callbacks.remove(cb)
        runtime.log.removeHandler(lines)


def test_auto_keeps_every_thread_of_the_process_off_the_pacers_core(monkeypatch):
    """`pacer_core("auto")` takes the highest core and moves every thread of
    the process (each task under /proc/self/task) off it and its siblings,
    past a thread that ended meanwhile; without the task list it moves the
    calling thread only, and where the OS has no affinity calls nothing."""
    calls = []

    def setaffinity(tid, cpus):
        if tid == 102:
            raise ProcessLookupError(3, "No such process")                # ended since the listing
        calls.append((tid, set(cpus)))

    def tasks(path):
        assert path == "/proc/self/task"
        return ["100", "101", "102", "103"]
    fake = types.SimpleNamespace(sched_getaffinity=lambda pid: {0, 1, 2, 3}, sched_setaffinity=setaffinity, listdir=tasks)
    monkeypatch.setattr(runtime, "os", fake)
    monkeypatch.setattr(runtime, "_siblings", lambda core: {core, 1})
    assert runtime.pacer_core("auto") == 3
    assert calls == [(100, {0, 2}), (101, {0, 2}), (103, {0, 2})]
    calls.clear()

    def no_proc(path):
        raise FileNotFoundError(path)
    fake.listdir = no_proc
    assert runtime.pacer_core("auto") == 3 and calls == [(0, {0, 2})]
    calls.clear()
    del fake.sched_getaffinity                                            # macOS
    assert runtime.pacer_core("auto") is None and calls == []
    assert runtime.pacer_core("5") == 5 and runtime.pacer_core("none") is None
