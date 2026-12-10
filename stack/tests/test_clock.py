import asyncio
import logging
import math
import time

import pytest

from ilstack import packet as P
from ilstack.clock import SWEEP_STEP, ManualClock, SyncClock


def test_manual_clock():
    async def main():
        c = ManualClock(3)
        assert c.bucket() == 3
        waiter = asyncio.create_task(c.wait_for(5))
        await asyncio.sleep(0)
        assert not waiter.done()
        c.advance(2)
        await asyncio.wait_for(waiter, 1)
    asyncio.run(main())


def test_sync_clock_schedule():
    async def main():
        c = SyncClock(bucket_ms=20, target=0.5)
        assert not c.synced and c.bucket() == 0
        ready = asyncio.create_task(c.ready())
        await asyncio.sleep(0.01)
        assert not ready.done()
        c.on_sync(P.Sync(P.INBOUND, 10))                   # bucket 10 closed: 11 is current, half a bucket to its middle
        await asyncio.wait_for(ready, 1)
        assert c.bucket() == 11 and c.interlock_bucket() == 11 and not c.locked
        t0 = time.monotonic()
        await c.wait_for(12)                               # 1.5 buckets after the sync
        dt = time.monotonic() - t0
        assert 0.025 <= dt <= 0.06, dt
        assert c.bucket() in (12, 13) and c.interlock_bucket() in (12, 13)   # at 12's transmit time, 12 is just closing for us
        await c.wait_for(11)                               # already past: returns at once
        c.on_sync(P.Sync(P.INBOUND, 9))                    # an older sync never moves the clock back
        assert c.bucket() >= 12
    asyncio.run(main())


def test_sync_clock_locks_to_its_own_packets():
    L = 0.010
    c = SyncClock(bucket_ms=10, delta_unit=1e-6)
    c.on_sync(P.Sync(P.INBOUND, 4))                        # provisional origin from the arrival
    bound = c._origin
    t_sent = time.monotonic()
    tol = 5 * math.ulp(t_sent)                             # each side a sum of three roundings at about t_sent, in another
                                                           # order: 4.5 float steps apart at most (one binade up included)
    c.on_sent((5, 2), t_sent)                              # our packet for bucket 5, slot 2, left now
    c.on_sync(P.Sync(P.INBOUND, 5, first_slot=2, delta=700))     # checked 0.7 ms into bucket 5
    assert c.locked and abs(c._origin - (t_sent - 0.0007 - 5 * L)) < tol
    assert abs(c.transmit_time(6) - (t_sent - 0.0007 + L + 0.25 * L)) < tol   # lands at the target next time
    assert c._origin < bound                                # the lock includes the path delay: earlier than the arrival bound
    assert c.stats()["lock_spread_us"] == 0 and c.stats()["landed_mean"] is None   # a try: not where packets land
    c.on_sent((6, 0), t_sent + L)
    c.on_sync(P.Sync(P.INBOUND, 6, first_slot=0, delta=9000))    # one slow path: the fastest path keeps the schedule
    assert abs(c._origin - (t_sent - 0.0007 - 5 * L)) < tol and c.stats()["lock_spread_us"] == 8300
    assert c.stats()["landed_mean"] == 0.9 and c.stats()["landed_p90"] is None   # sent under the lock, one landing
    c.on_sync(P.Sync(P.INBOUND, 7, first_slot=1, delta=100))     # a slot we did not record: ignored for the lock
    assert len(c._locks) == 2
    c.on_sent((8, 0), t_sent + 3 * L)
    c.on_sync(P.Sync(P.INBOUND, 8, first_slot=0, delta=200))     # a faster path than before: the schedule moves later
    assert abs(c._origin - (t_sent - 0.0002 - 5 * L)) < tol


def test_sync_clock_bootstrap_only_moves_earlier():
    L = 0.010
    c = SyncClock(bucket_ms=10)
    c.on_sync(P.Sync(P.INBOUND, 0))
    origin = c._origin
    time.sleep(0.004)
    c.on_sync(P.Sync(P.INBOUND, 0))                        # the same bucket seen 4 ms later: a delayed sync changes nothing
    assert c._origin == origin
    time.sleep(0.003)
    c.on_sync(P.Sync(P.INBOUND, 3))                        # 7 ms early against the estimate: the bound moves at once
    assert c._origin < origin - 0.005


class Elsewhere:
    """The local clock, set by the test."""
    t = 1000.0

    def monotonic(self):
        return self.t


def test_sync_clock_follows_an_interlock_that_drifts(monkeypatch):
    L, drift, late = 0.001, 7e-6, 20e-6                    # the VPK180 on as10: its buckets 7 ppm longer than the host's
    now = Elsewhere()
    monkeypatch.setattr("ilstack.clock.time", now)
    c = SyncClock(bucket_ms=1, target=0.05, delta_unit=1e-8, window=100)

    def start(b):                                          # when the interlock's bucket b starts, local time
        return 1000.0 + b * L * (1 + drift)

    def sync(b, **first):                                  # bucket b's sync arrives 20 us after b + 1 started
        now.t = start(b + 1) + late
        c.on_sync(P.Sync(P.INBOUND, b, **first))

    def send(b):                                           # a packet of ours for bucket b, checked where it lands
        t = c.transmit_time(b)
        c.on_sent((b, 0), t)
        return (t - start(b)) / L

    for b in range(30000):                                 # half a minute before the first request: 210 us of drift
        sync(b)
    assert 0 <= c._origin - (start(30000) - 30000 * L) <= late + 1e-9    # the bound is of the last 200 syncs, not of all
    landed = send(30000)
    assert 0.05 <= landed < 0.08                           # in its bucket (the all-time bound would have sent it 0.2 early)
    sync(30000, first_slot=0, delta=round(landed * L / 1e-8))
    assert c.locked and abs(send(30001) - 0.05) < 1e-3     # locked: at the target
    lock = c._origin
    for b in range(30001, 30100):
        sync(b)
        assert c.locked and c._origin == lock              # a window of syncs without a sample: the lock holds
    sync(30100)
    assert not c.locked and c._origin > lock               # then it is too old to trust: the bound again, where the syncs are now,
    for b in range(30101, 90000):                          # less the round trip found; a minute idle: 420 us more
        sync(b)
    landed = send(90000)
    assert abs(landed - 0.05) < 2e-3                       # at the target, less the drift the bound lags by (the old lock
                                                           # would have sent it 0.4 early: lost, and never corrected)
    sync(90000, first_slot=0, delta=round(landed * L / 1e-8))
    assert c.locked and abs(send(90001) - 0.05) < 1e-3
    assert len(c._locks) == 1                              # nothing of the lock before the pause


# --- the sweep of an unlocked clock ------------------------------------------------

T0 = 1000.0


def test_sync_clock_steps_once_a_try(monkeypatch):
    L = 0.001
    now = Elsewhere()
    monkeypatch.setattr("ilstack.clock.time", now)
    c = SyncClock(bucket_ms=1, window=3)

    def sync(b, **first):                                  # bucket b's sync, the moment b + 1 starts
        now.t = T0 + (b + 1) * L
        c.on_sync(P.Sync(P.INBOUND, b, **first))

    def assumed():
        return c.stats()["assumed_delay_ms"]

    sync(0)
    assert c._origin == c._bound and assumed() == 0       # the first try: the bound itself
    for b in range(2, 6):
        c.on_sent((b, 0), now.t)                           # four packets of the first try in flight
    sync(1)
    assert assumed() == 0                                  # nothing was sent into 1: no verdict
    sync(2)
    assert assumed() == 0.5 and c._origin == pytest.approx(c._bound - SWEEP_STEP * L)   # the first try missed: one step
    for b in (3, 4, 5):
        sync(b)
    assert assumed() == 0.5                                # the rest of the first try missed too: no more steps
    c.on_sent((7, 0), now.t)
    sync(6)
    sync(7, first_slot=2, delta=300)                       # a first accepted slot above ours: a miss
    assert assumed() == 1.0
    c.on_sent((9, 3), now.t)
    sync(8)
    sync(9, first_slot=1, delta=300)                       # ours above the first accepted slot: not a timing miss
    assert assumed() == 1.0
    c.on_sent((10, 0), now.t)
    sync(10, first_slot=0, delta=500)                      # landed: locked, 0.5 ms of round trip found
    assert c.locked and assumed() is None and c.stats()["found_delay_ms"] == 0.5
    c.on_sent((14, 0), now.t)                              # sent under the lock
    for b in (11, 12, 13):
        sync(b)
    assert not c.locked and assumed() == 0.5               # a window without a sample: from the delay found
    sync(14)
    assert assumed() == 0.5                                # a packet sent under the lock is not a try


class Path:
    """An interlock whose bucket b starts at local time T0 + b*L, `rtt`
    buckets of round trip away (`out` of it on the way there), and a sender
    that puts one packet into every bucket it can still reach (the clock
    reads a bucket's first accepted slot, so one packet stands for a
    bucket's)."""

    L = 0.001

    def __init__(self, monkeypatch, rtt: float, out: float = 0.5, **clock):
        self.now = Elsewhere()
        self.now.t = T0
        monkeypatch.setattr("ilstack.clock.time", self.now)
        self.c = SyncClock(bucket_ms=1, delta_unit=1e-8, **clock)
        self.out, self.back = rtt * out * self.L, rtt * (1 - out) * self.L
        self.next_sync = 0                                 # the bucket whose sync comes next
        self.last = -1                                     # the last bucket sent into
        self.first: dict[int, int] = {}                    # bucket -> DELTA of its first accepted packet
        self.sending = True
        self.sends: list[tuple[int, bool]] = []            # (bucket, accepted) of every packet
        self.tries: list[list] = []                        # [try, assumed delay ms, packets] of each try, in order

    def start(self, b: int) -> float:
        return T0 + b * self.L

    def event(self) -> None:
        """The next thing that happens: a packet leaves, or a sync arrives."""
        c = self.c
        t_sync = self.start(self.next_sync + 1) + self.back
        if self.sending and c.synced:
            b = max(self.last + 1, c.bucket())
            t = c.transmit_time(b)
            if t <= t_sync:
                self.now.t = t
                if not c.locked:
                    if not self.tries or self.tries[-1][0] != c._try:
                        self.tries.append([c._try, c.stats()["assumed_delay_ms"], 0])
                    self.tries[-1][2] += 1
                c.on_sent((b, 0), t)
                self.last = b
                arrive = t + self.out
                ok = int((arrive - T0) / self.L) == b      # checked inside the bucket it is stamped with
                if ok:
                    self.first.setdefault(b, round((arrive - self.start(b)) / 1e-8))
                self.sends.append((b, ok))
                return
        self.now.t = t_sync
        s, self.next_sync = self.next_sync, self.next_sync + 1
        delta = self.first.get(s)
        c.on_sync(P.Sync(P.INBOUND, s) if delta is None else P.Sync(P.INBOUND, s, first_slot=0, delta=delta))

    def run(self, until, limit: int = 100000) -> None:
        for _ in range(limit):
            if until():
                return
            self.event()
        raise AssertionError("never happened")


def predicted_tries(rtt: float, target: float = 0.25) -> int:
    """The first try whose packet is checked before its bucket closes."""
    k = 0
    while target + rtt - k * SWEEP_STEP >= 1:
        k += 1
    return k + 1


@pytest.mark.parametrize("rtt, tries", [(0.4, 1), (1.3, 3), (3.7, 7), (9.6, 19)])
def test_sync_clock_sweeps_to_the_round_trip(monkeypatch, rtt, tries):
    p = Path(monkeypatch, rtt)
    p.run(lambda: p.c.locked)
    assert len(p.tries) == tries == predicted_tries(rtt)
    assert [d for _, d, _ in p.tries] == pytest.approx([k * SWEEP_STEP for k in range(tries)])   # ms, on 1 ms buckets
    assert all(n >= 2 for _, d, n in p.tries if d >= 1)    # later tries had several packets in flight: one step each
    st = p.c.stats()
    assert st["found_delay_ms"] == pytest.approx(rtt, abs=1e-3) and st["sweep_passes"] == 0
    n = len(p.sends)
    p.run(lambda: len(p.sends) > n and p.next_sync > p.sends[n][0])   # the sync of the first packet sent under the lock
    assert p.c.landed[-1] == pytest.approx(0.25, abs=1e-3)   # lands at the target


def test_sync_clock_first_try_lands_as_before(monkeypatch):
    p = Path(monkeypatch, 0.4)
    p.run(lambda: p.c.synced)
    assert p.c._origin == p.c._bound == pytest.approx(T0 + p.back, abs=1e-9)   # the bound, no assumed delay
    p.run(lambda: p.c.locked)
    assert p.sends[0][1] and len(p.tries) == 1             # the first packet landed
    assert p.c._origin == pytest.approx(T0 - p.out, abs=1e-8)   # the lock: send time less DELTA, the trip out included
    assert p.c.stats()["sweep_passes"] == 0


def test_sync_clock_resumes_from_the_delay_it_found(monkeypatch):
    p = Path(monkeypatch, 3.7, window=20)
    p.run(lambda: p.c.locked)
    assert len(p.tries) == 7                               # from zero: the first six miss
    found = p.c.stats()["found_delay_ms"]
    p.sending = False
    p.run(lambda: not p.c.locked)                          # a window of syncs without a packet: the lock lapses
    assert p.c.stats()["assumed_delay_ms"] == found
    p.sending, n, tries = True, len(p.sends), len(p.tries)
    p.run(lambda: p.c.locked)
    assert p.sends[n][1] and len(p.tries) == tries + 1     # the first packet after the pause landed
    assert p.first[p.sends[n][0]] * 1e-8 / p.L == pytest.approx(0.25, abs=1e-3)   # at the target (a try: not in `landed`)
    p.sending = False
    p.run(lambda: not p.c.locked)
    p.out += 1.2 * p.L                                     # the path got longer: the delay found misses now
    p.sending, tries = True, len(p.tries)
    p.run(lambda: p.c.locked)
    assert [d for _, d, _ in p.tries[tries:]] == pytest.approx([found, found + SWEEP_STEP])   # the sweep goes on from it
    assert p.c.stats()["found_delay_ms"] == pytest.approx(3.7 + 1.2, abs=1e-3)


def test_sync_clock_warns_once_a_pass_and_starts_over(monkeypatch, caplog):
    p = Path(monkeypatch, 6.0, max_delay=0.003)            # a round trip beyond the maximum
    with caplog.at_level(logging.WARNING, logger="ilstack.clock"):
        p.run(lambda: len(p.tries) == 22)
    warnings = [r.getMessage() for r in caplog.records if r.name == "ilstack.clock"]
    assert len(warnings) == 3 and p.c.stats()["sweep_passes"] == 3 and not p.c.locked
    assert all("no packet was accepted in its bucket" in w and "up to 3 ms" in w for w in warnings)
    assert [d for _, d, _ in p.tries] == pytest.approx([k * SWEEP_STEP for k in range(7)] * 3 + [0.0])
