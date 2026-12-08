"""Shared test plumbing: a hand-driven interlock clock, and two dispatchers
linked through a software interlock over memory wires."""
import asyncio
import time
from dataclasses import dataclass

from ilstack import packet as P
from ilstack.clock import ManualClock, SyncClock
from ilstack.compute import ComputeNode
from ilstack.crypto import PairKeys
from ilstack.dispatcher import Dispatcher
from ilstack.engines import MockEngine
from ilstack.frontend import Frontend
from interlock_standin import RealTicker, SoftwareInterlock, Ticker
from ilstack.log import MemoryLog
from ilstack.tokenizers import MockTokenizer
from ilstack.wire import MemoryWire, Wire

MAC = b"m" * 32
MASTER = bytes(range(32))
FORMAT = MockTokenizer().format(4096)       # the mock tokenizer's completion markers, room for long answers
SUFFIX = list(FORMAT.suffix)                # the generation prompt: ends every request
EOS = MockTokenizer.EOS


def prompt(tokens):
    """A request: `tokens`, then the generation prompt."""
    return list(tokens) + SUFFIX


def stream_of(log):
    """The stream as `log` holds it, for `Verifier.check` and `check_chain`:
    the log's certificate covering a bucket."""
    return lambda bucket: next((c for c in log.certificates if c.covers(bucket)), None)


def answer(tokens, fmt=FORMAT):
    """What the mock engine answers to `prompt(tokens)`."""
    return (list(tokens)[::-1] + [EOS])[:fmt.max_new_tokens]


class ManualTicker(Ticker):
    def __init__(self):
        self._bucket = 0
        self._delta = 0
        self._event = asyncio.Event()

    def bucket(self):
        return self._bucket

    def delta(self, bucket):
        return self._delta

    async def wait_for(self, bucket):
        while self._bucket < bucket:
            await self._event.wait()

    def advance(self):
        self._bucket += 1
        self._event.set()
        self._event = asyncio.Event()


class DelayedWire(Wire):
    """The interlock's end of a long path: what it sends (syncs among it)
    arrives `delay` seconds later, in order."""

    def __init__(self, wire: Wire, delay: float):
        self.wire, self.delay = wire, delay
        self._queue: asyncio.Queue = asyncio.Queue()
        self._task: asyncio.Task | None = None

    async def send(self, packet: bytes) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._deliver())
        self._queue.put_nowait((time.monotonic() + self.delay, packet))

    async def _deliver(self) -> None:
        while True:
            due, packet = await self._queue.get()
            await asyncio.sleep(due - time.monotonic())
            await self.wire.send(packet)

    async def recv(self) -> bytes:
        return await self.wire.recv()

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
        await self.wire.close()


async def settle(n: int = 8):
    for _ in range(n):
        await asyncio.sleep(0)


def run(coro, timeout: float = 10):
    asyncio.run(asyncio.wait_for(coro, timeout))


@dataclass
class Link:
    params: P.Params
    fe: Dispatcher                 # inbound sender (the frontend's)
    co: Dispatcher                 # outbound sender (compute's)
    il: SoftwareInterlock
    fe_wire: MemoryWire            # the frontend's end of its wire (drop hooks go here)
    co_wire: MemoryWire
    ticker: Ticker
    clocks: tuple

    async def advance(self, n: int = 1):
        """Hand-driven links only: move the interlock and both senders on by n buckets."""
        for _ in range(n):
            self.ticker.advance()
            for c in self.clocks:
                c.advance()
            await settle()

    async def stop(self):
        await self.fe.stop()
        await self.co.stop()
        await self.il.stop()


async def make_link(params: P.Params = P.Params(), manual: bool = True) -> Link:
    fe_wire, il_fe = MemoryWire.pair()
    co_wire, il_co = MemoryWire.pair()
    if manual:
        ticker = ManualTicker()
        clocks = (ManualClock(), ManualClock())
    else:
        ticker = RealTicker(params.bucket_ms)
        clocks = (SyncClock(params.bucket_ms), SyncClock(params.bucket_ms))
    il = SoftwareInterlock(params, il_fe, il_co, MAC, ticker)
    fe = Dispatcher(params, fe_wire, clocks[0], MemoryLog(), P.INBOUND)
    co = Dispatcher(params, co_wire, clocks[1], MemoryLog(), P.OUTBOUND)
    await il.start()
    await fe.start()
    await co.start()
    return Link(params, fe, co, il, fe_wire, co_wire, ticker, clocks)


class Stack:
    """Frontend and compute through a software interlock on memory wires."""

    def __init__(self, params=P.Params(num_slot=8, bkt_num=20, bucket_ms=20), real=True, timeout=2.0, retries=1,
                 engine=None, fmt=FORMAT, co_wires=None, fe_log=None, ticker=None):
        """`co_wires`: (compute's end, the interlock's end) of compute's wire, memory by default.
        `fe_log`: the frontend's log, in memory by default. `ticker`: the interlock's clock, by `real` by default."""
        self.params = params
        self.fe_wire, il_fe = MemoryWire.pair()
        self.co_wire, il_co = co_wires or MemoryWire.pair()
        self.ticker = ticker or (RealTicker(params.bucket_ms) if real else ManualTicker())
        clocks = [SyncClock(params.bucket_ms) for _ in range(2)]
        self.il = SoftwareInterlock(params, il_fe, il_co, MAC, self.ticker)
        self.fe_log = MemoryLog() if fe_log is None else fe_log
        self.fmt = fmt
        self.fe = Frontend(params, Dispatcher(params, self.fe_wire, clocks[0], self.fe_log, P.INBOUND),
                           PairKeys(MASTER), self.fe_log, fmt, timeout=timeout, retries=retries)
        self.engine = engine or MockEngine(fmt)
        self.co = ComputeNode(params, Dispatcher(params, self.co_wire, clocks[1], MemoryLog(), P.OUTBOUND),
                              PairKeys(MASTER), self.engine, fmt)

    async def __aenter__(self):
        await self.il.start()
        await self.fe.start()
        await self.co.start()
        return self

    async def __aexit__(self, *exc):
        await self.fe.stop()
        await self.co.stop()
        await self.il.stop()


async def lock_clocks(s: Stack) -> int:
    """One completion, then both clocks locked: a bucket goes whole after
    that (an unlocked sender sends only its first packet), and a packet
    dropped is a loss only (an unlocked clock reads a drop as a miss and
    steps its delay). The first bucket after what the frontend's log holds."""
    await s.fe.complete(prompt([9]))
    while not (s.fe.dispatcher.clock.locked and s.co.dispatcher.clock.locked):
        await asyncio.sleep(0.01)
    return 1 + max(b for d in P.DIRECTIONS for b in s.fe_log.buckets(d))
