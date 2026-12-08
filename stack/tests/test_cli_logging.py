"""The commands' log lines: written by a thread of their own (`cli._log_off_the_loop`)."""
import contextlib
import io
import logging
import time
import traceback
from datetime import datetime

from ilstack import cli

SLOW = 0.2                                              # s: how long a write to the stalling stream takes


class Stalling(io.StringIO):
    def write(self, s):
        time.sleep(SLOW)
        return super().write(s)


@contextlib.contextmanager
def bare_root():
    """The root logger without pytest's handlers, which it adds for each phase of a test, and as it was after."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    root.handlers.clear()
    try:
        yield
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)


def _split(line: str) -> tuple[float, str]:
    """A written line's time stamp, and the rest of it."""
    day, clock, rest = line.split(" ", 2)
    return datetime.strptime(f"{day} {clock}", "%Y-%m-%d %H:%M:%S,%f").timestamp(), rest


def test_a_line_is_logged_at_once_while_the_stream_stalls_and_is_written_out_at_the_stop():
    """Logging does not wait for the stream; the stop writes out what is
    queued, with the times the lines were logged at, and later lines are
    written directly."""
    stream = Stalling()
    with bare_root():
        done = cli._log_off_the_loop(stream)
        log = logging.getLogger("ilstack.frontend")
        t = time.time()
        log.info("first %d", 1)
        log.info("second")
        took = time.time() - t
        done()
        queued = stream.getvalue()
        done()                                          # a second stop does nothing
        log.info("third")
    assert took < SLOW / 2
    lines = [_split(line) for line in queued.splitlines()]
    assert [rest for _, rest in lines] == ["ilstack.frontend INFO first 1", "ilstack.frontend INFO second"]
    assert all(abs(stamp - t) < SLOW / 2 for stamp, _ in lines)                  # logged then, written later
    later = stream.getvalue()[len(queued):]
    assert stream.getvalue().startswith(queued) and _split(later)[1] == "ilstack.frontend INFO third\n"


def test_a_traceback_logged_with_a_line_arrives_whole():
    stream = io.StringIO()
    with bare_root():
        done = cli._log_off_the_loop(stream)
        try:
            raise RuntimeError("boom")
        except RuntimeError as e:
            logging.getLogger("ilstack.dispatcher").exception("the builder failed at bucket %d", 7)
            raised = e
        done()
    _, rest = _split(stream.getvalue())
    assert rest == f"ilstack.dispatcher ERROR the builder failed at bucket 7\n{''.join(traceback.format_exception(raised)).rstrip()}\n"
