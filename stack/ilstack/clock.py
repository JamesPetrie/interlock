"""The bucket clock a sender stamps BUCKET from.

The interlock accepts a packet only if its BUCKET equals the interlock's
current bucket when the header is checked, and the sync packets are what
the sender has to find that bucket with. A sync names the bucket that just
closed, so the sender always knows the current bucket number. It also
reports where in that bucket the first accepted packet was checked (DELTA),
and the sender knows when it sent that packet, which pins the interlock's
timeline to the local clock exactly, path delay included. `SyncClock` is
that lock, scheduling every packet a fixed fraction into its bucket.

`ManualClock` is for tests.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import deque

from .packet import NO_DELTA, NO_SLOT, Sync

log = logging.getLogger(__name__)

SWEEP_STEP = 0.5               # buckets: how much the assumed path delay of an unlocked clock grows a missed try
GUARD = 0.25                   # of a bucket, kept free at its end: packets that would land in it are not sent. The clock
                               # is anchored to the fastest path, so a real packet can arrive a little later than computed,
                               # and a stall after its hand-over to the link (a VM host's) can push it later still
LANDED_SAMPLES = 20            # landings under the lock before their 90th percentile is reported (`landed_p90`, which the
                               # slot count takes over its default): with fewer it is their largest or next to it, so one
                               # late landing would set it


class Clock:
    def bucket(self) -> int:
        """The earliest bucket a packet sent now can still be stamped with."""
        raise NotImplementedError

    async def wait_for(self, bucket: int) -> None:
        """Return when it is time to transmit a packet stamped `bucket`."""
        raise NotImplementedError

    async def ready(self) -> None:
        """Return once the clock can be read."""

    @property
    def synced(self) -> bool:
        return True

    @property
    def locked(self) -> bool:
        """Whether a sender may send a whole bucket; without a lock it sends
        only the bucket's first packet (`SyncClock`)."""
        return True

    def deadline(self, bucket: int) -> float | None:
        """Monotonic time to transmit a packet stamped `bucket`, or None if
        that is not known yet (wait for a sync)."""
        raise NotImplementedError

    def late(self, bucket: int) -> bool:
        """Whether a packet stamped `bucket` sent now would arrive after the bucket closed."""
        return False

    def open(self, bucket: int, at: float | None = None) -> bool:
        """Whether a packet sent now (or at monotonic time `at`) can still be
        stamped `bucket`: the bucket has not started, or it has and the packet
        would land early enough."""
        raise NotImplementedError

    def on_sent(self, id: tuple[int, int], t: float) -> None:
        """A packet stamped (bucket, slot) left at local time t."""

    def stats(self) -> dict:
        return {}

    def on_sync(self, sync: Sync) -> None:
        """Feedback from the interlock."""


class ManualClock(Clock):
    def __init__(self, bucket: int = 0):
        self._bucket = bucket
        self._event = asyncio.Event()

    def bucket(self) -> int:
        return self._bucket

    def advance(self, n: int = 1) -> None:
        self._bucket += n
        self._event.set()
        self._event = asyncio.Event()

    async def wait_for(self, bucket: int) -> None:
        while self._bucket < bucket:
            await self._event.wait()

    def deadline(self, bucket: int) -> float | None:
        return time.monotonic() if self._bucket >= bucket else None

    def late(self, bucket: int) -> bool:
        return self._bucket > bucket

    def open(self, bucket: int, at: float | None = None) -> bool:
        return bucket >= self._bucket


class SyncClock(Clock):
    """Locks the local clock to the interlock's buckets through the syncs.

    A sync says bucket b has closed, which slot was accepted first in it and
    how far into the bucket (DELTA) that packet was checked. The sender knows
    at what local time it sent that very packet, so the three together pin
    the interlock's timeline to the local clock, path delay included: a
    packet sent at local time origin + b*L + x is checked x into bucket b.
    The schedule then puts every packet `target` into its bucket, counted
    from the fastest path seen among recent lock samples: delay only ever
    adds, so anchored to the fastest path a packet can never arrive before
    its bucket opens, and only the slow tail can miss.

    Until a packet is accepted there is no lock. The syncs' arrival times
    give a bound (bucket b+1 had started when b's sync arrived): the earliest
    among recent syncs, late by the sync's trip back. A packet sent from it
    takes the trip out as well, so it would land a round trip after
    `target`. The clock sends from the bound less an assumed delay instead,
    found by trial: zero first, then `SWEEP_STEP` of a bucket more for each
    try that misses, up to `max_delay`, and from zero again (with a warning)
    once that missed too. A sender sends only a bucket's first packet as a
    try and drops the rest of the bucket, which a guessed delay could put
    past the bucket's end unseen. A try misses when the sync of a bucket it sent
    into accepted nothing, or a first slot above the packet's. A sync comes
    back a round trip and a bucket after its packet left, so other packets
    of the same try are in flight by then; each sent packet remembers the
    try it belonged to, and only a miss of the current try steps. A miss
    that is a random loss steps too; the sweep comes round again. A packet
    that lands is the lock and ends the sweep, and the clock records the
    delay it found: the bound less the locked origin, the least round trip.

    The two clocks drift apart (the VPK180 against its host: 7 us a second),
    and only what is recent says where the interlock's buckets are now. So
    the bound forgets syncs older than two windows, and a lock that got no
    sample for a window of syncs (no traffic) is dropped: the sender goes
    back to the bound, which the syncs keep current, less the recorded
    delay, until its next packet is accepted; if that one misses, the sweep
    goes on from the recorded delay. Under traffic the lock renews every
    bucket and nothing changes.
    """

    def __init__(self, bucket_ms: float, target: float = 0.25,
                 delta_unit: float = 1e-6, samples: int = 32, window: int = 256, max_delay: float = 0.010):
        """`target` where in the bucket a packet on the fastest path lands;
        `delta_unit` the interlock's timer unit in seconds; `samples` how
        many lock samples the fastest-path window spans; `window` how many
        syncs a lock holds without a new sample, and the bound remembers
        (one to two of them); `max_delay` the longest round trip, in
        seconds, an unlocked clock tries before it starts again from zero."""
        self.L = bucket_ms / 1000.0
        self.target = target
        self.delta_unit = delta_unit
        self.window = window
        self.max_delay = max_delay
        self._bound: float | None = None                  # origin from recent sync arrivals: the true one plus their least delay
        self._older: float | None = None                  # the bound's two halves: the least arrival of the window before,
        self._newer: float | None = None                  # and of the one filling now
        self._idle = 0                                    # syncs since the last lock sample
        self._delay = 0.0                                 # unlocked: the assumed round trip, sent ahead of the bound by it
        self._try = 0                                     # unlocked: which try the packets now sent belong to
        self._found: float | None = None                  # the round trip the last lock found
        self._locks: deque[float] = deque(maxlen=samples)  # origin samples from our own packets' DELTA
        self._origin: float | None = None
        self._sent: dict[tuple[int, int], tuple[float, int | None]] = {}   # (bucket, slot) -> local send time, try (None: locked)
        self._closed = -1
        self._event = asyncio.Event()
        self.syncs = 0
        self.heard: float | None = None                   # the local time the last sync was taken
        self.passes = 0                                   # sweeps that reached `max_delay` without a packet landing
        self.missed = 0                                   # tries that missed since the last lock sample
        self.landed: deque[float] = deque(maxlen=200)    # where packets sent under the lock were checked, of a bucket

    @property
    def synced(self) -> bool:
        return self._origin is not None

    @property
    def locked(self) -> bool:
        return bool(self._locks)

    def state(self) -> tuple[bool, int, float, float | None, int]:
        """(locked, missed, assumed delay, origin, passes): where the clock
        stands, for a trace of where that changes."""
        return bool(self._locks), self.missed, self._delay, self._origin, self.passes

    def transmit_time(self, bucket: int) -> float:
        return self._origin + (bucket + self.target) * self.L

    def deadline(self, bucket: int) -> float | None:
        return self.transmit_time(bucket) if self.synced else None

    def bucket(self) -> int:
        if self._origin is None:
            return 0
        behind = (time.monotonic() - self._origin) / self.L - self.target
        return max(self._closed + 1, math.ceil(behind))

    def interlock_bucket(self) -> int:
        """The bucket a packet sent now would be checked in."""
        return int((time.monotonic() - self._origin) / self.L)

    def late(self, bucket: int) -> bool:
        return self.synced and self.interlock_bucket() > bucket

    def open(self, bucket: int, at: float | None = None) -> bool:
        t = time.monotonic() if at is None else at
        return self.synced and (t - self._origin) / self.L - bucket < 1 - GUARD

    def on_sent(self, id: tuple[int, int], t: float) -> None:
        self._sent[id] = (t, None if self._locks else self._try)
        if len(self._sent) > 4096:
            for k in sorted(self._sent)[:2048]:
                del self._sent[k]

    def on_sync(self, sync: Sync) -> None:
        self.syncs += 1
        now = self.heard = time.monotonic()
        self._closed = max(self._closed, sync.bucket)
        bound = now - (sync.bucket + 1) * self.L
        if (self.syncs - 1) % self.window == 0:                   # a new window: the one before the last is forgotten
            self._older, self._newer = self._newer, bound
        else:
            self._newer = min(self._newer, bound)
        self._bound = self._newer if self._older is None else min(self._older, self._newer)
        self._idle += 1
        if sync.first_slot != NO_SLOT and sync.delta != NO_DELTA:
            delta = sync.delta * self.delta_unit
            sent = self._sent.get((sync.bucket, sync.first_slot))
            if sent is not None:
                if sent[1] is None:                               # a try lands where its guessed delay put it
                    self.landed.append(delta / self.L)
                self._locks.append(sent[0] - delta - sync.bucket * self.L)
                self._origin = max(self._locks)                   # the fastest path: origin_true minus the least delay
                self._found = max(0.0, self._bound - self._origin)   # the least trip back plus the least trip out
                self._idle = 0
                self.missed = 0
        missed = not self._locks and any(                         # a packet of the current try did not make it
            tried == self._try and (sync.first_slot == NO_SLOT or slot < sync.first_slot)
            for (b, slot), (_, tried) in self._sent.items() if b == sync.bucket)
        for k in [k for k in self._sent if k[0] <= sync.bucket]:
            del self._sent[k]
        if self._locks and self._idle >= self.window:             # the lock has drifted by now: back to the bound,
            self._locks.clear()                                   # less the round trip it found
            self._delay = self._found
            self._try += 1
        elif missed:
            self._step()
        if not self._locks:
            self._origin = self._bound - self._delay
        self._event.set()
        self._event = asyncio.Event()

    def _step(self) -> None:
        """The current try missed: the next one assumes `SWEEP_STEP` of a
        bucket more delay, or after `max_delay` none again."""
        self._try += 1
        self.missed += 1
        step = SWEEP_STEP * self.L
        if self._delay + step > self.max_delay + 1e-6 * step:
            self.passes += 1
            self._delay = 0.0
            log.warning("no packet was accepted in its bucket with an assumed round trip of up to %g ms (the maximum): "
                        "trying again from zero (pass %d)", round(self.max_delay * 1e3, 3), self.passes)
        else:
            self._delay += step

    async def ready(self) -> None:
        while self._origin is None:
            await self._event.wait()

    async def wait_for(self, bucket: int) -> None:
        await self.ready()
        while True:
            remaining = self.transmit_time(bucket) - time.monotonic()
            if remaining <= 0:
                return
            try:
                await asyncio.wait_for(self._event.wait(), remaining)   # a sync may move the estimate
            except asyncio.TimeoutError:
                return

    def stats(self) -> dict:
        """Where the clock stands. `landed_*` cover the packets sent under
        the lock only; `landed_p90` is None until there are `LANDED_SAMPLES`."""
        recent = list(self.landed)
        locks = list(self._locks)
        return {"syncs": self.syncs, "locked": self.locked, "target": self.target,
                "assumed_delay_ms": None if self.locked else round(self._delay * 1e3, 3),
                "found_delay_ms": None if self._found is None else round(self._found * 1e3, 3),
                "sweep_passes": self.passes,
                "landed_mean": round(sum(recent) / len(recent), 3) if recent else None,
                "landed_max": round(max(recent), 3) if recent else None,
                "landed_min": round(min(recent), 3) if recent else None,
                "landed_p90": round(sorted(recent)[int(0.9 * len(recent))], 3) if len(recent) >= LANDED_SAMPLES else None,
                "lock_spread_us": round((max(locks) - min(locks)) * 1e6) if locks else None}
