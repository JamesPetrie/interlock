"""The tunnel: the stream mechanism over a simulated link (loss on each of
the four legs, delay, jitter, repeats), the head slot in the bucket
builder, the tunnel through the stack and the tests' stand-in interlock, real
nodes end to end, and a verify over tunnel packets."""
import ast
import asyncio
import contextlib
import dataclasses
import os
import random
import signal
import socket
import struct
import sys
import time
import types
from collections import deque
from pathlib import Path

import pytest
from harness import MAC, Stack, lock_clocks, prompt, run
from interlock_standin import RealTicker, SoftwareInterlock

from ilstack import packet as P
from ilstack.dispatcher import Bucket, BucketBuilder, Dispatcher, Sent, _Job
from ilstack.log import MemoryLog
from ilstack.tunnel import (ANY, ASK, CERT_ASKS, CHUNK, COMPUTE_GATHER, FIN, GATHER, HEADER, LAST_SEQ, LOSSES,
                            LOST_WAIT, LOST_WAIT_MAX, MARK, MARKS, OPEN, RST, RST_AGAIN, RST_ANSWERS, TRIP, ComputeTunnel,
                            Endpoint, FrontendTunnel, Segment, Settings, Stream, TunnelStats, _ranges, clock_search,
                            own_bound)
from ilstack.wire import TcpServerWire

DT = 0.001                      # the simulation's bucket
CAP = P.S_MAX - HEADER          # data a full tunnel packet carries
OWN = own_bound(1.0)            # the bound on one item's own-leg losses in a row, at the simulation's bucket
SEARCH = clock_search(1.0)      # ... of them that go again at once: what a clock search can cost


# --- the mechanism over a simulated link ---------------------------------------------

class Sim:
    """The frontend's and compute's `Endpoint` on a link of 1 ms buckets:
    each side sends at most one tunnel packet a bucket (its first slot).
    `fate(side, seg)` says what becomes of a packet: None (delivered),
    "own" (the interlock did not take it: the sender's sync reports it a
    bucket later), "last" (taken, lost on the way to the receiver: in the
    certificate, unseen by the receiver), "dup" (delivered twice),
    "unreported" (the frontend's: not taken and its sync lost, so the
    certificate's inward digest shows it), "silent" (compute's: not taken
    and its sync lost: nothing shows it). `log[side]`: (time, segment,
    fate) of each packet sent. Delivery takes `delay` plus up to `jitter`,
    in order (as the interlock keeps it). A packet waits
    `build_delay[side]` between leaving the endpoint (its ACK and BOUND set)
    and its bucket, as one does in a dispatcher's builder, two at most. A
    certificate every `interval` buckets covers them for the frontend's
    BOUND and tells it whether it saw every packet the interlock took
    (outward) and whether the interlock took every inbound packet not
    reported lost (inward)."""

    def __init__(self, fate=None, delay=0.003, jitter=0.0, seed=0, gap_fe=0.108, gap_co=0.5, marks=MARKS,
                 interval=100, build_delay=None):
        self.fe = Endpoint(CAP, Settings(gap_fe, marks, rst_again=RST_AGAIN, own_losses=OWN, lost_at_once=SEARCH),
                           opener=True)
        self.co = Endpoint(CAP, Settings(gap_co, own_losses=OWN, lost_at_once=SEARCH), opener=False)
        self.fate = fate or (lambda side, seg: None)
        self.delay, self.jitter, self.rng, self.interval = delay, jitter, random.Random(seed), interval
        self.build_delay = build_delay or {}
        self.t, self.bucket = 0.0, 1
        self.flight: list = []                  # (arrival, n, endpoint, payload, bucket)
        self.arrives = {"fe": 0.0, "co": 0.0}   # the last arrival on the way to each side: in order
        self.waiting = {"fe": [], "co": []}     # (when it may be built, segment, tag)
        self.reports: list = []                 # (time, endpoint, tag)
        self.certs: list = []                   # (time, first, last, inward, outward)
        self.sent = {"fe": [], "co": []}        # what each side sent: Segments
        self.log = {"fe": [], "co": []}         # (time, Segment, fate)
        self.unseen = {"fe": set(), "co": set()}   # buckets with a packet taken but not received / not taken unreported
        self._n = 0

    def step(self):
        now = self.t
        for item in sorted(i for i in self.flight if i[0] <= now):
            self.flight.remove(item)
            item[2].receive(item[3], now, item[4])
        for item in [r for r in self.reports if r[0] <= now]:
            self.reports.remove(item)
            item[1].lost(item[2], False, now)
        for item in [c for c in self.certs if c[0] <= now]:     # the frontend acts on a certificate once the
            self.certs.remove(item)                             # packets before it have come
            _, first, last, inward, outward = item
            self.fe.covered(last)
            if not (inward and outward):
                self.fe.certificate(first, last, inward, outward, now)
        if self.bucket % self.interval == 0:     # a certificate for the interval that just closed
            first, last = self.bucket - self.interval, self.bucket - 1
            outward = not any(first <= b <= last for b in self.unseen["co"])
            inward = not any(first <= b <= last for b in self.unseen["fe"])
            self.certs.append((now + self.delay + self.jitter + DT, first, last, inward, outward))
        for side, me, other in (("fe", self.fe, self.co), ("co", self.co, self.fe)):
            wait = self.waiting[side]
            if len(wait) < 2:
                wait += [(now + self.build_delay.get(side, 0.0), seg, tag) for seg, tag in me.due(now, 1)]
            if not wait or wait[0][0] > now + DT / 2:
                continue
            _, seg, tag = wait.pop(0)
            me.built(tag, self.bucket)
            self.sent[side].append(seg)
            payload = seg.pack(P.S_MAX if side == "co" else None)
            fate = self.fate(side, seg)
            self.log[side].append((now, seg, fate))
            if fate == "silent":
                pass
            elif fate == "own":
                self.reports.append((now + 2 * DT, me, tag))
            elif fate == "unreported":       # not taken, and no sync says so: the audit's inward digest
                self.unseen["fe"].add(self.bucket)
            elif fate == "last":
                self.unseen["co"].add(self.bucket) if side == "co" else None
            else:
                to = "co" if side == "fe" else "fe"
                for _ in range(2 if fate == "dup" else 1):
                    self._n += 1
                    at = max(now + self.delay + self.rng.random() * self.jitter, self.arrives[to])
                    self.arrives[to] = at
                    self.flight.append((at, self._n, other, payload, self.bucket))
        self.t += DT
        self.bucket += 1

    def run(self, seconds):
        for _ in range(round(seconds / DT)):
            self.step()

    def until(self, done, limit=60.0):
        end = self.t + limit
        while not done():
            assert self.t < end, "the simulation did not get there"
            self.step()

    def count(self, side, flags=None):
        return sum(1 for s in self.sent[side] if flags is None or s.flags & flags)

    def times(self, side, flags):
        return [t for t, s, _ in self.log[side] if s.flags & flags]


def once(side_, flags, seq=None, fate="last", n=1):
    """A fate: the first `n` packets of `side_` with `flags` (and chunk `seq`) get `fate`."""
    left = [n]

    def f(side, seg):
        if side == side_ and seg.flags & flags and (seq is None or seg.seq == seq) and left[0] > 0:
            left[0] -= 1
            return fate
        return None
    return f


def peer(sim):
    """Compute's stream (there is one)."""
    (st,) = sim.co.streams.values()
    return st


def transfer(sim, up=b"", down=b"", sink=False):
    """`up` from the frontend's local connection, `down` from compute's
    target once the stream is there (or an echo of what comes in); both
    ends close when done. What each side received."""
    st = sim.fe.open()
    st.write(up, sim.t)
    st.end(sim.t)
    got_co, sent_down, ended_down = bytearray(), False, False
    while True:
        sim.step()
        if sim.co.streams:
            co = peer(sim)
            got_co += co.inbox
            if not sink and not down:
                co.write(bytes(co.inbox), sim.t)     # an echo
            co.inbox.clear()
            if down and not sent_down:
                co.write(down, sim.t)
                sent_down = True
            if co.fin_in and not ended_down:
                co.end(sim.t)
                ended_down = True
        if st.finished and sim.co.streams and peer(sim).finished:
            break
        assert sim.t < 120, "the transfer did not end"
    return bytes(got_co), bytes(st.inbox)


def data(n, seed=1):
    return random.Random(seed).randbytes(n)


def test_no_loss_sends_nothing_but_the_data():
    """Into the node with nothing back (a byte sink): the frontend sends the
    chunks and its markers, compute nothing at all. Both ways (an echo):
    compute sends its chunks only, and its counter riding on them spares
    the frontend's markers."""
    sim = Sim()
    up = data(200_000)
    got, back = transfer(sim, up, sink=True)
    assert got == up and back == b""
    chunks = -(-len(up) // CAP)
    assert sim.count("co") == 1                                 # its FIN: the sink closed its side
    assert sim.count("co", CHUNK) == 1 and sim.count("co", ASK) == 0
    assert sim.count("fe", CHUNK) == chunks and sim.count("fe") - chunks <= len(MARKS)
    sim = Sim()
    got, back = transfer(sim, up)
    assert got == back == up
    assert sim.count("co") == sim.count("co", CHUNK)             # nothing but chunks out
    assert sim.count("fe", ASK) == 0 and sim.count("co", ASK) == 0
    assert sim.fe.stats.resent_lost == sim.co.stats.resent_lost == sim.fe.stats.resent_asked == 0


def test_an_idle_tunnel_sends_nothing():
    sim = Sim()
    sim.run(5)
    assert sim.sent == {"fe": [], "co": []}                     # no stream: nothing
    st = sim.fe.open()
    st.write(b"hello", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox == b"hello")
    peer(sim).write(b"hi", sim.t)
    sim.until(lambda: st.inbox == b"hi")
    sim.run(3)                                                  # the markers' time
    before = {k: len(v) for k, v in sim.sent.items()}
    sim.run(30)
    assert {k: len(v) for k, v in sim.sent.items()} == before   # open, idle: nothing either way


def test_a_loss_on_the_frontends_leg_costs_no_outbound_packet():
    """The interlock does not take an inbound chunk: the frontend sees it in
    the sync and sends it again; compute holds what comes past the gap and
    asks nothing."""
    hit = {5, 6, 40}
    sim = Sim(fate=lambda side, seg: "own" if side == "fe" and seg.flags & CHUNK and seg.seq in hit and
              not hit.discard(seg.seq) else None)
    up = data(100_000)
    got, _ = transfer(sim, up, sink=True)
    assert got == up
    assert sim.fe.stats.resent_lost == 3
    assert sim.count("co", ASK) == 0 and sim.count("co") == 1  # the FIN only


@pytest.mark.parametrize("where", ["middle", "end"])
def test_a_loss_between_the_interlock_and_compute_costs_one_request(where):
    """The interlock takes an inbound chunk that compute never gets: compute
    waits for the frontend's own repair, which does not come, and asks once.
    In the middle the next chunk shows the gap; at the end the frontend's
    marker does."""
    up = data(60_000)
    last = -(-len(up) // CAP) - 1                               # the last chunk's number (it carries FIN)
    lost = 20 if where == "middle" else last
    sim = Sim(fate=once("fe", CHUNK, lost))
    got, _ = transfer(sim, up, sink=True)
    assert got == up
    (asked,) = sim.times("co", ASK)                             # one request
    assert sim.count("co") == 2                                 # the request and the FIN
    assert sim.fe.stats.resent_asked >= 1                       # the lost chunk and what followed it (free)
    shown = sim.times("fe", CHUNK)[lost + 1] if where == "middle" else sim.times("fe", MARK)[0]
    assert 0.5 <= asked - (shown + sim.delay) <= 0.5 + 2 * DT   # gap_co after the gap showed (next chunk, or marker)
    if where == "end":
        assert MARKS[0] <= shown - sim.times("fe", CHUNK)[last] <= MARKS[0] + 2 * DT


def test_a_lost_last_outbound_chunk_comes_back_through_the_certificate():
    """Compute's last chunk is taken and never reaches the frontend: no gap
    shows; the certificate's outward digest does, the frontend asks (free)
    and compute sends that chunk again: one outbound packet more."""
    down = data(30_000)
    last = -(-len(down) // CAP) - 1
    hit = {last}
    sim = Sim(fate=lambda side, seg: "last" if side == "co" and seg.flags & CHUNK and seg.seq in hit and
              not hit.discard(seg.seq) else None)
    st = sim.fe.open()
    st.write(b"get", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox)
    peer(sim).write(down, sim.t)
    sim.until(lambda: len(st.inbox) == len(down), limit=5)
    assert bytes(st.inbox) == down
    assert sim.count("co") == last + 2                          # every chunk once, the lost one twice
    assert sim.co.stats.resent_asked == 1 and sim.count("fe", ASK) == 1


def test_a_lost_outbound_chunk_seen_in_the_sync_goes_again_at_once():
    hit = {3}
    sim = Sim(fate=lambda side, seg: "own" if side == "co" and seg.flags & CHUNK and seg.seq in hit and
              not hit.discard(seg.seq) else None)
    st = sim.fe.open()
    st.write(b"get", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox)
    down = data(20_000)
    peer(sim).write(down, sim.t)
    t0 = sim.t
    sim.until(lambda: len(st.inbox) == len(down))
    assert bytes(st.inbox) == down and sim.t - t0 < 0.05        # no wait for the frontend's request
    assert sim.co.stats.resent_lost == 1 and sim.count("fe", ASK) == 0


def test_an_unreported_inbound_loss_is_sent_again_on_the_inward_digest():
    """A chunk the interlock did not take and no sync reported (a lost
    sync): the certificate's inward digest shows the interval, and the
    frontend sends that interval's chunks again, before compute asks."""
    hit = {7}
    sim = Sim(fate=lambda side, seg: "unreported" if side == "fe" and seg.flags & CHUNK and seg.seq in hit and
              not hit.discard(seg.seq) else None, gap_co=1.0)
    up = data(30_000)
    got, _ = transfer(sim, up, sink=True)
    assert got == up
    assert sim.fe.stats.resent_audit >= 1 and sim.count("co", ASK) == 0


def test_repeats_are_delivered_once():
    sim = Sim(fate=lambda side, seg: "dup")
    up, down = data(50_000), data(40_000, 2)
    got, back = transfer(sim, up, down)
    assert got == up and back == down
    assert sim.fe.stats.repeats > 0 and sim.co.stats.repeats > 0


@pytest.mark.parametrize("seed", range(4))
def test_both_ways_over_a_bad_link(seed):
    """Loss on all four legs, repeats and jitter, a large transfer each
    way at once: byte-exact, and compute sends again only what was lost or
    asked for."""
    rng = random.Random(seed)

    def fate(side, seg):
        x = rng.random()
        return "own" if x < 0.03 else "last" if x < 0.05 else "dup" if x < 0.07 else None
    sim = Sim(fate=fate, jitter=0.004, seed=seed, gap_co=0.3)
    up, down = data(300_000, seed), data(250_000, seed + 10)
    got, back = transfer(sim, up, down)
    assert got == up and back == down
    co = sim.co.stats
    assert sim.count("co") == co.chunks + co.resent_lost + co.resent_asked + co.resent_ack + co.asks
    last_fate = {}                                              # compute sends a chunk again only after it was lost
    for t, seg, fate in sim.log["co"]:
        if seg.flags & CHUNK:
            if seg.seq in last_fate:
                assert last_fate[seg.seq] in ("own", "last"), f"chunk {seg.seq} sent again at {t:.3f} unlost"
            last_fate[seg.seq] = fate


def test_a_gap_never_repaired_closes_the_stream():
    """The frontend's chunk never reaches compute, however often it goes:
    compute asks a bounded number of times, then closes the stream (RST) and
    says why."""
    sim = Sim(fate=lambda side, seg: "last" if side == "fe" and seg.flags & CHUNK and seg.seq == 2 else None,
              gap_co=0.2)
    st = sim.fe.open()
    st.write(data(10_000), sim.t)
    sim.until(lambda: st.reset is not None, limit=60)
    assert st.reset == "reset by the other side"
    assert peer(sim).reset == "chunk 2 is still missing after 4 re-send requests"
    assert sim.count("co", ASK) == 4 and sim.count("co", RST) == 1


def test_a_request_for_a_chunk_no_longer_kept_closes_the_stream():
    st = Endpoint(CAP, Settings(0.1, keep=3 * CAP), opener=True).open()
    st.write(data(10 * CAP), 0.0)
    st.end(0.0)
    while st.due(0.0):
        pass
    st.receive(Segment(ASK, st.conn, ack=0, end=5), 0.0)
    assert st.reset.startswith("the other side asks for chunk 0 again, which is no longer kept")


def test_segment_round_trip_and_padding():
    seg = Segment(CHUNK | MARK, 0xDEADBEEF, 7, 9, b"abc", 11, 13)
    assert Segment.unpack(seg.pack()) == seg
    assert len(seg.pack()) % P.TOKEN_UNIT == 0 and len(seg.pack(P.S_MAX)) == P.S_MAX
    for bad in (b"", b"T" * 10, bytes(HEADER)):
        with pytest.raises(ValueError):
            Segment.unpack(bad)


# --- the head slot in the bucket builder -----------------------------------------------

def job(n=1):
    return _Job(Sent([b"x" * 4] * n, P.NO_KEY, None))


def test_the_builder_puts_a_head_packet_first_one_a_bucket():
    now = [10]
    b = BucketBuilder(P.Params(num_slot=8), P.INBOUND, lambda: now[0], max_slots=8)
    jobs, head = deque([job(3)]), deque([job(), job()])
    out = b.build(jobs, head)
    assert [(x.number, [i.slot for i, _, j in x.packets]) for x in out] == [(10, [0, 1, 2, 3])]
    assert out[0].packets[0][2].sent is not jobs and len(head) == 1      # the first head packet in slot 0, the rest
    # after
    assert b.build(deque(), head) == []                         # the open bucket is no head: it waits
    now[0] = 11
    out = b.build(deque([job(2)]), head)
    assert [(x.number, [i.slot for i, _, _ in x.packets]) for x in out] == [(11, [0, 1, 2])] and not head


def test_the_builder_without_head_packets_builds_as_before():
    for head in (None, deque()):
        b = BucketBuilder(P.Params(num_slot=4), P.INBOUND, lambda: 5, max_slots=4)
        out = b.build(deque([job(3), job(3)]), head)
        assert [(x.number, [i.slot for i, _, _ in x.packets]) for x in out] == [(5, [0, 1, 2, 3]), (6, [0, 1])]


class _OldBuilder(BucketBuilder):
    """The builder's loop before the tunnel's head packets, as it was: kept
    for the test below."""

    def build(self, jobs):
        out = []
        while jobs:
            pick = max(self.now_bucket(), self._needs(jobs[0], self.direction))
            if self._fill < self.max_slots and pick <= self._next - 1:
                b, slot = self._next - 1, self._fill
            else:
                b, slot = max(self._next, pick), 0
            bucket = Bucket(b, [])
            while jobs and slot + len(bucket.packets) < self.max_slots:
                job = jobs[0]
                if self._needs(job, self.direction) > b:
                    break
                id = P.Id(self.direction, b, slot + len(bucket.packets))
                ref = job.prev if job.prev is not None else (job.sent.reference if job.sent.reference is not None else id)
                raw = P.Traffic(id, ref, job.sent.key_commit, job.sent.payloads[job.built]).pack()
                bucket.packets.append((id, raw, job))
                job.sent.ids.append(id)
                job.prev, job.built = id, job.built + 1
                if job.built == len(job.sent.payloads):
                    jobs.popleft()
                    job.sent.done.set()
            if not bucket.packets:
                break
            out.append(bucket)
            self._next, self._fill = b + 1, slot + len(bucket.packets)
        return out


@pytest.mark.parametrize("alone", [False, True])
@pytest.mark.parametrize("seed", range(4))
def test_without_head_packets_the_builder_builds_as_it_did(alone, seed):
    """No head packet, the clock locked or not: the same buckets, ids and
    bytes as the builder before the tunnel, over random sends (references
    included) and clock steps."""
    rng = random.Random(seed)
    for direction in P.DIRECTIONS:
        other = P.OUTBOUND if direction == P.INBOUND else P.INBOUND
        now = [rng.randrange(1, 50)]
        slots = rng.choice([1, 3, 8])
        old = _OldBuilder(P.Params(num_slot=8), direction, lambda: now[0], max_slots=slots)
        new = BucketBuilder(P.Params(num_slot=8), direction, lambda: now[0], max_slots=slots)
        jobs_old, jobs_new = deque(), deque()
        for _ in range(400):
            for _ in range(rng.choice([0, 0, 0, 1, 2])):
                payloads = [bytes([rng.randrange(256)]) * 4 * rng.randrange(1, 5) for _ in range(rng.randrange(1, 12))]
                ref = rng.choice([None, P.Id(other, max(0, now[0] + rng.randrange(-3, 12)), rng.randrange(8))])
                jobs_old.append(_Job(Sent(list(payloads), P.NO_KEY, ref)))
                jobs_new.append(_Job(Sent(list(payloads), P.NO_KEY, ref)))
            a = old.build(jobs_old)
            b = new.build(jobs_new, deque(), alone=alone)
            assert [(x.number, [p[:2] for p in x.packets]) for x in a] == [(x.number, [p[:2] for p in x.packets])
                                                                          for x in b]
            assert len(jobs_old) == len(jobs_new)
            now[0] += rng.choice([0, 1, 1, 2, 5])


# --- through the stack ---------------------------------------------------------------------

FAST = P.Params(num_slot=8, bkt_num=20, bucket_ms=10)


async def echo(reader, writer):
    while chunk := await reader.read(1 << 16):
        writer.write(chunk)
        await writer.drain()
    writer.close()


def sink(into: bytearray):
    async def handler(reader, writer):
        while chunk := await reader.read(1 << 16):
            into.extend(chunk)
        writer.close()
    return handler


@contextlib.asynccontextmanager
async def tunneled(handler, params=FAST, gap_fe=0.3, gap_co=0.6, trip=TRIP, rate=None, unix=None, gather=GATHER,
                   **kw):
    """A stack with the tunnel, to a target server running `handler`; `.port` the frontend's tunnel (TCP), or
    with `unix` its Unix socket there. Compute gathers bytes for `gather` (the frontend's wait unless a test says
    otherwise: quick replies)."""
    target = await asyncio.start_server(handler, "127.0.0.1", 0)
    s = Stack(params, **kw)
    s.fe.tunnel = FrontendTunnel(s.fe.dispatcher, params, gap_fe, rate=rate, trip=trip)
    s.co.tunnel = ComputeTunnel(s.co.dispatcher, params, ("127.0.0.1", target.sockets[0].getsockname()[1]),
                                params.s_max, gap_co, gather=gather)
    s.target = target
    try:
        async with s:
            if unix is None:
                s.port = await s.fe.tunnel.listen("127.0.0.1", 0)
            else:
                await s.fe.tunnel.listen_unix(unix)
            yield s
    finally:
        target.close()


async def through(s, up: bytes, expect: int) -> bytes:
    """`up` through the tunnel, the connection half-closed after it; `expect` bytes back, then the end."""
    reader, writer = await asyncio.open_connection("127.0.0.1", s.port)
    writer.write(up)
    await writer.drain()
    writer.write_eof()
    back = await asyncio.wait_for(reader.readexactly(expect), 20)
    assert await asyncio.wait_for(reader.read(), 20) == b""
    writer.close()
    return back


def tunnel_packets(log, direction):
    return [p for b in log.buckets(direction) for p in map(P.parse, log.bucket(direction, b))
            if p.reference == P.NO_REFERENCE]


def test_zero_reference_packets_pass_the_standin_and_reach_the_tunnel():
    """Both directions: every tunnel packet references nothing (all zeros),
    the stand-in interlock takes it (inbound: the same log and not later;
    outbound: the other log and an earlier bucket) and each node hands it to
    the tunnel, never to the assembler, while a request goes through beside
    it. Each sits in the first slot of its bucket, one a bucket, with the
    request's or response's packets after it in a bucket they share."""
    async def main():
        async with tunneled(echo) as s:
            up = data(40_000)
            done = asyncio.create_task(through(s, up, len(up)))
            await asyncio.sleep(0.05)
            r = await s.fe.complete(prompt(list(range(2000))))   # a request of several packets, during the transfer
            assert r.tokens
            assert await done == up
            for d in P.DIRECTIONS:
                mine = tunnel_packets(s.fe_log, d)
                assert mine and all(p.id.slot == 0 for p in mine)
                assert len({p.id.bucket for p in mine}) == len(mine)
                assert all(p.key_commit == P.NO_KEY for p in mine)
            assert len(tunnel_packets(s.fe_log, P.OUTBOUND)[0].payload) == P.S_MAX     # full length outbound
            shared = [b for b in {p.id.bucket for p in tunnel_packets(s.fe_log, P.INBOUND)}
                      if len(s.fe_log.bucket(P.INBOUND, b)) > 1]
            assert shared                                           # a bucket with the request after the tunnel packet
            assert all(s.il.counters[d].dropped.get("reference", 0) == 0 for d in P.DIRECTIONS)
            assert s.co.assembler.stats.unknown_key == 0 and s.fe.assembler.stats.unknown_key == 0
            assert s.fe.stats.unknown_responses == 0
            assert s.co.tunnel.stats.received == len(tunnel_packets(s.fe_log, P.INBOUND))
            assert s.fe.tunnel.stats.received == len(tunnel_packets(s.fe_log, P.OUTBOUND))
            assert s.fe.statistics()["tunnel"]["open"] == 0
    run(main(), timeout=30)


def drop_once(match):
    """A wire's drop hook that loses the first packet `match` accepts."""
    state = {"done": False}

    def drop(raw):
        if state["done"]:
            return False
        try:
            pkt = P.parse(raw)
        except Exception:
            return False
        if isinstance(pkt, P.Traffic) and pkt.reference == P.NO_REFERENCE and match(Segment.unpack(pkt.payload)):
            state["done"] = True
            return True
        return False
    drop.state = state
    return drop


@pytest.mark.parametrize("leg", ["frontend", "interlock"])
def test_an_inbound_loss_through_the_stack(leg):
    """Into a byte sink. Lost on the frontend's leg: the sync shows it, the
    frontend sends it again, compute sends nothing. Lost between the
    interlock and compute: compute asks once, after its wait. (Compute's
    wait is long against the frontend's repair, a few buckets, so that a
    slow test machine does not make it ask.)"""
    async def main():
        got = bytearray()
        async with tunneled(sink(got), gap_co=2.0) as s:
            await lock_clocks(s)
            out0 = s.il.counters[P.OUTBOUND].accepted
            drop = drop_once(lambda seg: seg.flags & CHUNK and seg.seq == 5)
            if leg == "frontend":
                s.fe_wire.drop = drop
            else:
                s.il.wires[P.OUTBOUND].drop = drop
            up = data(30_000)
            reader, writer = await asyncio.open_connection("127.0.0.1", s.port)
            writer.write(up)
            await writer.drain()
            async with asyncio.timeout(15):
                while bytes(got) != up:
                    await asyncio.sleep(0.01)
            assert drop.state["done"]
            asks = s.co.tunnel.stats.asks
            assert s.il.counters[P.OUTBOUND].accepted - out0 == asks == (0 if leg == "frontend" else 1)
            assert (s.fe.tunnel.stats.resent_lost >= 1) == (leg == "frontend")
            assert (s.fe.tunnel.stats.resent_asked >= 1) == (leg == "interlock")
            writer.close()
    run(main(), timeout=40)


def test_a_lost_last_outbound_chunk_through_the_stack():
    """Compute's last chunk is lost between the interlock and the frontend:
    the certificate for its interval does not match the frontend's log
    (outward), the frontend asks, compute sends it again: one outbound
    packet more than the data. A loss on compute's own leg is sent again at
    once, the same data."""
    down = data(20_000)

    async def serve(reader, writer):
        await reader.read(3)
        writer.write(down)
        await writer.drain()
        await reader.read()
        writer.close()

    async def main():
        async with tunneled(serve, trip=1.0) as s:
            await lock_clocks(s)
            seen, sizes = [], {}
            own = drop_once(lambda seg: seg.flags & CHUNK and seg.seq == 2)
            s.co_wire.drop = lambda raw: (seen.append(raw), own(raw))[1]

            def last(seg):                                      # the chunk with the last byte, however the reads split
                if seg.flags & CHUNK:
                    sizes[seg.seq] = len(seg.data)
                return seg.flags & CHUNK and sum(sizes.values()) == len(down)
            s.il.wires[P.INBOUND].drop = drop_once(last)
            asks = []
            s.il.wires[P.OUTBOUND].drop = lambda raw: (asks.extend(
                x for x in [_segment(raw)] if x is not None and x.flags & ASK), False)[1]
            reader, writer = await asyncio.open_connection("127.0.0.1", s.port)
            writer.write(b"get")
            back = await asyncio.wait_for(reader.readexactly(len(down)), 15)
            assert back == down
            co = s.co.tunnel.stats
            assert co.resent_lost == 1 and co.resent_asked == 1
            assert asks and all(_ranges(a.data)[-1][1] == ANY for a in asks)   # the certificate's request (it
            # names what may lie past the last chunk that came), not a gap's
            assert co.packets == co.chunks + 2
            twice = [Segment.unpack(P.parse(r).payload) for r in seen if isinstance(P.parse(r), P.Traffic)]
            twice = [x for x in twice if x.flags & CHUNK and x.seq == 2]
            assert len(twice) == 2 and twice[0].data == twice[1].data   # the same data again
            assert s.fe.stats.certificates_mismatched >= 1
            writer.close()
    run(main(), timeout=30)


def _segment(raw):
    """A tunnel packet's segment, None for anything else."""
    try:
        pkt = P.parse(raw)
    except Exception:
        return None
    return Segment.unpack(pkt.payload) if isinstance(pkt, P.Traffic) and pkt.reference == P.NO_REFERENCE else None


def test_an_idle_tunnel_through_the_stack_sends_nothing():
    async def main():
        async with tunneled(echo) as s:
            reader, writer = await asyncio.open_connection("127.0.0.1", s.port)
            writer.write(b"ping")
            assert await asyncio.wait_for(reader.readexactly(4), 10) == b"ping"
            await asyncio.sleep(2.5)                            # past the markers
            counts = [s.il.counters[d].accepted for d in P.DIRECTIONS]
            await asyncio.sleep(2)
            assert [s.il.counters[d].accepted for d in P.DIRECTIONS] == counts
            writer.close()
    run(main(), timeout=30)


def test_a_second_connection_is_refused_while_one_sends_and_a_dead_target_resets():
    """A second connection is refused (reset) while the first still sends;
    once the first has half-closed (it only waits for what comes back), the
    next is taken. A target that refuses the connection resets the stream, and the
    local connection is reset too (TCP), so its user can tell."""
    async def main():
        async with tunneled(echo) as s:
            r1, w1 = await asyncio.open_connection("127.0.0.1", s.port)
            w1.write(b"x")
            assert await asyncio.wait_for(r1.readexactly(1), 10) == b"x"
            r2, w2 = await asyncio.open_connection("127.0.0.1", s.port)
            with pytest.raises(ConnectionResetError):               # refused: reset at once (TCP)
                await asyncio.wait_for(r2.read(), 5)
            assert s.fe.tunnel.stats.refused_connections == 1
            w1.write(b"yz")
            w1.write_eof()                                      # half-closed: the echo of "yz" is still to come
            await asyncio.sleep(0.05)
            r3, w3 = await asyncio.open_connection("127.0.0.1", s.port)
            w3.write(b"second")
            assert await asyncio.wait_for(r3.readexactly(6), 10) == b"second"
            assert await asyncio.wait_for(r1.read(), 10) == b"yz"
            assert s.fe.tunnel.stats.refused_connections == 1
            w3.close()
        async with tunneled(echo) as s:
            s.co.tunnel.target = ("127.0.0.1", 1)              # nothing listens there
            r, w = await asyncio.open_connection("127.0.0.1", s.port)
            w.write(b"x")
            with pytest.raises(ConnectionResetError):
                await asyncio.wait_for(r.read(), 10)
            assert s.co.tunnel.stats.resets == 1
    run(main(), timeout=40)


# --- compute's gather wait ---------------------------------------------------------------

def test_computes_partial_chunk_waits_for_more_bytes_and_a_full_one_does_not():
    """Compute's gather wait (COMPUTE_GATHER by default): a chunk that is not
    full goes `gather` after its first byte came, with the bytes that came
    meanwhile; a full one goes at once, and the rest waits from when its own
    first byte came, not the full chunk's; the stream's end goes at once."""
    assert COMPUTE_GATHER == 1.0 and GATHER == 0.002
    st = Stream(1, CAP, Settings(1.5, gather=COMPUTE_GATHER), TunnelStats(), opener=False)
    st.write(b"a" * 10, 0.0)
    assert st.due(0.5) == [] and st.wake(0.5) == 1.0
    st.write(b"b" * 10, 0.6)                                    # comes during the wait: joins the chunk
    assert st.due(0.99) == []
    (seg, _), = st.due(1.0)
    assert (seg.flags, seg.seq, seg.data) == (CHUNK, 0, b"a" * 10 + b"b" * 10) and st.wake(1.0) is None
    st.write(b"c" * (CAP - 5), 2.0)
    st.write(b"d" * 10, 2.7)                                    # fills a chunk: it goes at once
    (seg, _), = st.due(2.7)
    assert seg.data == b"c" * (CAP - 5) + b"d" * 5 and st.backlog() == 5
    assert st.due(3.0) == [] and st.wake(3.0) == pytest.approx(3.7)    # the rest: from 2.7, its first byte's time
    (seg, _), = st.due(3.7)
    assert seg.data == b"d" * 5
    st.write(b"e" * 3, 5.0)
    st.end(5.0)                                                 # the end: at once
    (seg, _), = st.due(5.0)
    assert (seg.flags, seg.data) == (CHUNK | FIN, b"eee")


def test_bytes_gathering_on_compute_hold_back_no_resend_request_or_rst():
    """While bytes wait to fill a chunk, what goes anyway goes as before: a
    chunk lost on compute's own leg again at once, a re-send request once the
    gap wait has passed, an RST at once; the waiting bytes go in one chunk at
    their time, and no packet goes for them before."""
    st = Stream(1, CAP, Settings(0.05, gather=COMPUTE_GATHER, own_losses=OWN, lost_at_once=SEARCH), TunnelStats(),
                opener=False)
    st.write(b"x" * CAP, 0.0)
    (seg, tag), = st.due(0.0)
    st.write(b"y" * 7, 0.1)
    st.lost(tag, False, 0.2)                                    # its packet not taken: again at once, alone
    assert [(s.flags, s.seq, s.data) for s, _ in st.due(0.2)] == [(CHUNK, 0, b"x" * CAP)] and st.backlog() == 7
    st.receive(Segment(CHUNK, 1, 1, data=b"q"), 0.3)            # the frontend's chunk 1 before its chunk 0: a gap
    assert st.due(0.34) == [] and [s.flags for s, _ in st.due(0.35)] == [ASK] and st.backlog() == 7
    assert st.wake(0.35) == pytest.approx(1.1)
    (seg, _), = st.due(1.1)
    assert (seg.seq, seg.data) == (1, b"y" * 7)
    st.write(b"z", 1.2)
    st.abort("a test's")
    assert [s.flags for s, _ in st.due(1.2)] == [RST]


def test_compute_gathers_a_replys_bytes_into_one_packet_through_the_stack():
    """Through the stack and the stand-in, with compute's wait at half a
    second: the target's two writes, 0.1 s apart, come back in one outbound
    packet, no sooner than the wait."""
    async def main():
        async with tunneled(echo, gather=0.5) as s:
            reader, writer = await asyncio.open_connection("127.0.0.1", s.port)
            out0 = s.il.counters[P.OUTBOUND].accepted
            t0 = time.monotonic()
            writer.write(b"ab")
            await asyncio.sleep(0.1)
            writer.write(b"cd")
            assert await asyncio.wait_for(reader.readexactly(4), 10) == b"abcd"
            took = time.monotonic() - t0
            await asyncio.sleep(0.3)
            assert s.il.counters[P.OUTBOUND].accepted - out0 == 1 and took >= 0.5
            assert s.co.tunnel.stats.chunks == 1 and s.co.tunnel.stats.packets == 1
            writer.close()
    run(main(), timeout=30)


def test_computes_gather_wait_is_not_negative():
    from ilstack import cli
    with pytest.raises(SystemExit, match=r"^--tunnel-gather-ms -1: a wait, 0 or more$"):
        cli.main(["compute", "--interlock", "127.0.0.1:1", "--tunnel", "--tunnel-gather-ms", "-1"])


# --- real nodes end to end ---------------------------------------------------------------

def test_the_tunnel_between_real_nodes(tmp_path):
    """`ilstack frontend --tunnel-listen PATH` (a Unix socket, mode 0600)
    and `ilstack compute --tunnel` against the stand-in interlock, an echo
    server as the target, and `ilstack tunnel-connect` as the ProxyCommand:
    the bytes come back whole, the pipe ends when they have (exit status
    0), and compute sent its chunks and nothing else. Then the target is
    gone: the stream ends in RST and tunnel-connect exits with status 1.
    (Compute's gap wait is long, so that a slow machine's late repairs do
    not make it ask.)"""
    from ilstack import cli
    params = P.Params(num_slot=8, bkt_num=20, bucket_ms=10)
    cli.main(["keygen", str(tmp_path)])
    up = data(100_000)
    out = {}

    async def main():
        target = await asyncio.start_server(echo, "127.0.0.1", 0)
        fe_port = await TcpServerWire.listen("127.0.0.1", 0)
        co_port = await TcpServerWire.listen("127.0.0.1", 0)
        il = SoftwareInterlock(params, fe_port, co_port, MAC, RealTicker(params.bucket_ms))
        await il.start()
        common = ["--keys", str(tmp_path), "--core", "none", "--num-slot", "8", "--bkt-num", "20", "--bucket-ms", "10"]
        cwd = Path(__file__).resolve().parents[1]
        procs = {}
        try:
            procs["co"] = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "ilstack.cli", "compute", *common, "--interlock", f"127.0.0.1:{co_port.port}",
                "--tunnel", "--tunnel-target", f"127.0.0.1:{target.sockets[0].getsockname()[1]}",
                "--tunnel-gap-ms", "10000", stderr=asyncio.subprocess.PIPE, cwd=cwd, start_new_session=True)
            sock = str(tmp_path / "tunnel.sock")
            procs["fe"] = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "ilstack.cli", "frontend", *common, "--interlock", f"127.0.0.1:{fe_port.port}",
                "--http", "127.0.0.1:0", "--api-keys", "k", "--tunnel-listen", sock,
                stderr=asyncio.subprocess.PIPE, cwd=cwd, start_new_session=True)
            logs = {k: [] for k in procs}

            async def wait_for(k, text):
                while not any(text in line for line in logs[k]):
                    line = (await asyncio.wait_for(procs[k].stderr.readline(), 30)).decode()
                    assert line, "".join(logs[k])
                    logs[k].append(line)
                return next(line for line in logs[k] if text in line)
            await wait_for("co", "compute: tunnel to")
            assert f"frontend: tunnel on {sock} " in await wait_for("fe", "frontend: tunnel on ")
            out["mode"] = os.stat(sock).st_mode & 0o777
            await wait_for("fe", "Uvicorn running on")
            pipe = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "ilstack.cli", "tunnel-connect", sock,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, cwd=cwd)
            back, _ = await asyncio.wait_for(pipe.communicate(up), 60)
            out["back"], out["pipe"] = back, pipe.returncode
            out["outbound"] = il.counters[P.OUTBOUND].accepted
            target.close()                                      # gone: the next stream is reset
            await target.wait_closed()
            pipe = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "ilstack.cli", "tunnel-connect", sock,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, cwd=cwd)
            pipe.stdin.write(b"x")                              # and it keeps sending: stdin stays open
            out["reset"] = await asyncio.wait_for(pipe.wait(), 30)
            out["reset_err"] = (await pipe.stderr.read()).decode()
            pipe.stdin.close()
            out["outbound_reset"] = il.counters[P.OUTBOUND].accepted - out["outbound"]
            for k in ("fe", "co"):
                os.killpg(procs[k].pid, signal.SIGTERM)
            for k in ("fe", "co"):
                rest = await asyncio.wait_for(procs[k].stderr.read(), 30)
                out[k] = "".join(logs[k]) + rest.decode()
                out[k + "_code"] = await procs[k].wait()
        finally:
            for p in procs.values():
                if p.returncode is None:
                    os.killpg(p.pid, signal.SIGKILL)
                    await p.wait()
            await il.stop()
            target.close()
    run(main(), timeout=120)
    assert out["back"] == up and out["pipe"] == 0 and out["mode"] == 0o600
    assert out["reset"] == 1 and "the stream ended in RST" in out["reset_err"]
    assert out["fe_code"] == 0 and out["co_code"] == 0, out["fe"] + out["co"]
    assert "re-send requests after a gap of 10000 ms, bytes gathered for up to 1000 ms" in out["co"]
    line = [x for x in out["co"].splitlines() if " tunnel {" in x][-1]
    stats = ast.literal_eval(line.split(" tunnel ", 1)[1])
    assert stats["asks"] == 0 and stats["ended"] == 1 and stats["reset"] == 1
    assert stats["packets"] == (stats["chunks"] + stats["resent_lost"] + stats["resent_asked"] + stats["resent_ack"] +
                                stats["resets"])
    assert out["outbound"] + out["outbound_reset"] == stats["packets"] - stats["lost"]   # all the tunnel's
    assert stats["chunks"] >= -(-len(up) // CAP)


# --- verify over tunnel packets -----------------------------------------------------------

CHECKED = """
    import os, sys
    open(os.path.join(os.path.dirname(__file__), "checked"), "a").write(sys.argv[1] + "\\n")
    sys.exit(1)
"""                                                         # a verify command that says it ran, and accepts nothing


def test_verify_charges_a_tunnel_packet_the_worst_case_without_failing(tmp_path, monkeypatch, capsys):
    """A challenged outbound tunnel packet opens (it references nothing:
    nothing more to open) and verifies, and no proof covers it: with
    --zkp-verify or without, no proof is counted or checked (neither the
    prover command nor the verify command runs), it is charged its type and
    REFERENCE as opened and the most a payload carries, and it passes. The
    frontend, asked all the same, refuses to export it. An opening of it
    that does not verify FAILS, charged the most the slot carries. An
    inbound one opens and verifies, and carries no charge."""
    from test_zkp import NO_PROOF, PARAMS, PROVE, WORST, anchored, choose, seen, serving, stub, verify

    from ilstack import api, verifier, zkp
    from ilstack.api import create_app
    from ilstack.tokenizers import MockTokenizer
    from ilstack.zkp import Prover
    check = " ".join(stub(tmp_path, "check.py", CHECKED))
    zkp_args = ("--zkp-verify", check, "--model-hash", "model-1")

    async def main():
        async with tunneled(echo, params=PARAMS) as s:
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"))
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
            async with serving(app) as url:
                await anchored(url, tmp_path)
                up = data(5_000)
                assert await through(s, up, len(up)) == up
                await asyncio.sleep(2.5)                        # the markers, then idle
                await anchored(url, tmp_path)
                out_pkt = tunnel_packets(s.fe_log, P.OUTBOUND)[0]
                in_pkt = tunnel_packets(s.fe_log, P.INBOUND)[0]
                pos = (out_pkt.id.bucket, out_pkt.id.slot)
                said = (f"challenge 1: bucket {pos[0]} slot 0: packet {out_pkt.id} -> {P.NO_REFERENCE}: VERIFIED; "
                        f"a tunnel packet, which no proof covers; " + NO_PROOF)
                assert NO_PROOF == "charge 11,558 bits (type 6, reference 64, payload 11,488)"
                capsys.readouterr()
                for more, summary in ((zkp_args, "1/1 verified; 0 of 0 packets proven"), ((), "1/1 verified")):
                    choose(monkeypatch, pos)
                    assert await verify(url, tmp_path, "-n", "1", *more) == 0
                    lines = capsys.readouterr().out.splitlines()
                    assert lines[-2:] == [said, summary], (more, lines)
                    assert seen(tmp_path) == [] and not (tmp_path / "checked").exists()    # no prover, no verify command
                # the frontend's answer when a proof is asked for all the same: the export's refusal
                job = await asyncio.to_thread(prover.submit, *pos)
                while (reply := prover.reply(job["id"]))["status"] != "done":
                    await asyncio.sleep(0.01)
                assert reply["error"] == (f"no export: the packet in bucket {pos[0]} slot 0 references nothing: a "
                                          f"tunnel packet, which no proof covers") and reply["proof_bytes"] is None
                assert seen(tmp_path) == []
                # an opening of it that does not verify fails, and pays the most the slot can carry
                real = verifier.build_opening

                def tampered(params, log, d, bucket, slot):
                    op = real(params, log, d, bucket, slot)
                    return dataclasses.replace(op, hit=dataclasses.replace(op.hit, pld_digest=bytes(32)))
                monkeypatch.setattr(api, "build_opening", tampered)       # /verifier/open
                monkeypatch.setattr(zkp, "build_opening", tampered)       # /verifier/challenge
                for more, summary in ((zkp_args, "0/1 verified; 0 of 0 packets proven"), ((), "0/1 verified")):
                    choose(monkeypatch, pos)
                    assert await verify(url, tmp_path, "-n", "1", *more) == 1
                    lines = capsys.readouterr().out.splitlines()
                    assert lines[-3] == (f"challenge 1: bucket {pos[0]} slot 0: packet {out_pkt.id} -> "
                                         f"{P.NO_REFERENCE}: FAILED {{'pkt_digest': False}}; " + WORST), (more, lines)
                    assert lines[-2].endswith(": 1 challenge, check pkt_digest") and lines[-1] == summary, lines
                    assert seen(tmp_path) == [] and not (tmp_path / "checked").exists()
                monkeypatch.undo()
                assert await verify(url, tmp_path, "--direction", "inbound", "--position",
                                    f"{in_pkt.id.bucket}:{in_pkt.id.slot}") == 0
                lines = capsys.readouterr().out.splitlines()
                assert lines[-2:] == [f"challenge 1: bucket {in_pkt.id.bucket} slot {in_pkt.id.slot}: packet "
                                      f"{in_pkt.id} -> {P.NO_REFERENCE}: VERIFIED", "1/1 verified"], lines
            prover.close()
    run(main(), timeout=60)


# --- review fixes: the mechanism ---------------------------------------------------------

def lose(side_, seqs, fate="last"):
    """A fate: the first send of each chunk in `seqs` from `side_` gets `fate`."""
    left = set(seqs)

    def f(side, seg):
        if side == side_ and seg.flags & CHUNK and seg.seq in left:
            left.discard(seg.seq)
            return fate
        return None
    return f


def either(*fates):
    return lambda side, seg: next((f for f in (g(side, seg) for g in fates) if f), None)


def test_one_request_from_compute_repairs_every_gap():
    """Two inbound chunks lost past the interlock: compute's one (charged)
    request names the first missing chunk and the end of what it has seen,
    and the frontend sends again all it keeps in that range (free; compute
    drops the repeats by number)."""
    sim = Sim(fate=lose("fe", {5, 12}))
    up = data(40_000)
    got, _ = transfer(sim, up, sink=True)
    assert got == up
    assert sim.count("co", ASK) == 1 and sim.count("co") == 2   # one request and the FIN
    assert sim.co.stats.repeats > 0


def test_the_frontends_request_names_every_missing_chunk():
    """Two outbound chunks lost past the interlock: the frontend's one (free)
    request lists both, and compute sends exactly those again."""
    sim = Sim(fate=lose("co", {5, 12}), interval=10**9)        # no certificate: the gap's request
    st = sim.fe.open()
    st.write(b"get", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox)
    down = data(40_000)
    peer(sim).write(down, sim.t)
    sim.until(lambda: len(st.inbox) == len(down), limit=5)
    assert bytes(st.inbox) == down
    (ask,) = [s for s in sim.sent["fe"] if s.flags & ASK]
    assert _ranges(ask.data) == [(5, 6), (12, 13)]
    assert sim.co.stats.resent_asked == 2 and sim.count("co") == -(-len(down) // CAP) + 2


def test_compute_sends_again_only_a_send_the_frontends_bound_shows_lost():
    """The frontend's request or counter lacking a chunk makes compute send
    it again only when its last send went in a bucket up to the packet's
    BOUND (the frontend has seen that far): a request or counter set before
    a send could have come in sends nothing, however late it comes (a slow
    round trip, a wait in the builder); one whose BOUND covers the re-send's
    bucket (lost too) sends it again."""
    co = Endpoint(CAP, Settings(1.5), opener=False)
    co.receive(Segment(CHUNK | OPEN, 7, 0, 0, b"a", bound=0).pack(), 0.0, 1)
    st = co.streams[7]
    st.write(b"x" * 10, 0.0)
    ((_, tag),) = co.due(0.01)
    co.built(tag, 10)

    def ask(bound):
        return Segment(ASK, 7, ack=0, data=struct.pack(">II", 0, ANY), bound=bound).pack()
    co.receive(ask(9), 0.5)                                     # set before bucket 10 came in: nothing
    assert co.due(0.5) == []
    co.receive(ask(10), 0.5)
    ((seg, tag),) = co.due(0.5)
    assert seg.seq == 0 and seg.flags & CHUNK
    co.built(tag, 50)
    co.receive(ask(10), 0.51)                                   # the same request again (a certificate's repeat)
    co.receive(ask(49), 5.0)                                    # late, set before the re-send came in
    co.receive(Segment(CHUNK, 7, 1, ack=0, data=b"b", bound=49).pack(), 5.0)   # a counter set as long before
    assert co.due(5.0) == []
    co.receive(Segment(CHUNK, 7, 2, ack=0, data=b"c", bound=50).pack(), 5.1)   # past the re-send: lost as well
    assert [s.seq for s, _ in co.due(5.1)] == [0]
    assert co.stats.resent_asked == 1 and co.stats.resent_ack == 1


def test_compute_sends_a_chunk_again_on_request_a_bounded_number_of_times(caplog):
    """The frontend's requests and counters may ask for a chunk again and
    again (each such send charged): `losses` sends of one chunk at most, the
    counter's among them; past that the stream closes (RST), with a log
    line."""
    co = Endpoint(CAP, Settings(1.5), opener=False)
    co.receive(Segment(CHUNK | OPEN, 7, 0, 0, b"a", bound=0).pack(), 0.0, 1)
    st = co.streams[7]
    st.write(b"x" * 3 * CAP, 0.0)
    for i, (_, tag) in enumerate(co.due(0.01)):
        co.built(tag, 10 + i)
    ask = Segment(ASK, 7, ack=0, data=struct.pack(">II", 0, ANY), bound=ANY).pack()
    sends = 0
    for k in range(LOSSES):
        if k == 0:                                              # a counter lacking chunk 0: it goes again
            co.receive(Segment(CHUNK, 7, 1, ack=0, data=b"b", bound=ANY).pack(), 1.0)
        else:                                                   # a request for all three
            co.receive(ask, 1.0 + k)
        out = co.due(1.0 + k)
        sends += len(out)
        for i, (_, tag) in enumerate(out):
            co.built(tag, 100 + 10 * k + i)
    assert sends == 1 + 3 * (LOSSES - 1) and st.reset is None
    co.receive(ask, 50.0)
    assert [x.flags for x, _ in co.due(50.0)] == [RST]
    assert st.reset == f"chunk 0 was asked for again {LOSSES + 1} times, the most is {LOSSES}"
    assert [r for r in caplog.records if "asked for again" in r.getMessage() and r.levelname == "WARNING"]


def test_the_frontend_keeps_one_request_out_at_a_time():
    """A gap's request and a certificate's fall due together: one goes; the
    other waits `trip`."""
    fe = Endpoint(CAP, Settings(0.1, trip=0.2), opener=True)
    st = fe.open()
    st.write(b"x", 0.0)
    for _, tag in fe.due(0.01):
        fe.built(tag, 1)
    fe.receive(Segment(CHUNK, st.conn, 0, 1, b"a").pack(), 0.02)
    fe.receive(Segment(CHUNK, st.conn, 2, 1, b"c").pack(), 0.02)    # chunk 1 missing
    fe.certificate(0, 99, True, False, 0.12)                       # and the certificate's view
    first = [s for s, _ in fe.due(0.12) if s.flags & ASK]
    assert len(first) == 1 and first[0].bound == 99
    assert not [s for s, _ in fe.due(0.25) if s.flags & ASK]
    assert len([s for s, _ in fe.due(0.33) if s.flags & ASK]) == 1


def test_computes_request_lost_on_its_own_leg_every_time_is_bounded():
    co = Endpoint(CAP, Settings(1.5), opener=False)                 # a node's of 1 ms buckets: OWN
    co.receive(Segment(CHUNK | OPEN, 7, 0, 0, b"a").pack(), 0.0)
    co.receive(Segment(CHUNK, 7, 2, 0, b"c").pack(), 0.0)          # chunk 1 missing
    st = co.streams[7]
    t, asks = 0.0, 0
    while t < 5 and st.reset is None:
        t += 0.001
        for seg, tag in co.due(t, 1):
            if seg.flags & ASK:
                asks += 1
                co.lost(tag, False, t + 0.002)                      # the sync: the interlock did not take it
    assert asks == OWN + 1 and Settings(1.5).own_losses == OWN
    assert st.reset.startswith("re-send requests and markers were not taken by the interlock")


def test_a_request_or_marker_lost_on_its_senders_leg_goes_again():
    """The frontend's last chunk is lost past the interlock and its first
    marker on its own leg: the marker goes again at once, compute sees the
    gap; compute's request is lost on its own leg and goes again at once."""
    up = data(20_000)
    last = -(-len(up) // CAP) - 1
    sim = Sim(fate=either(lose("fe", {last}), once("fe", MARK, fate="own"), once("co", ASK, fate="own")))
    got, _ = transfer(sim, up, sink=True)
    assert got == up
    marks, asks = sim.times("fe", MARK), sim.times("co", ASK)
    assert len(marks) >= 2 and marks[1] - marks[0] <= 4 * DT     # after the loss report, not the next marker time
    assert len(asks) == 2 and asks[1] - asks[0] <= 4 * DT
    assert sim.count("co") == 3                                  # the two sends of the request, the FIN


def test_the_certificates_request_goes_again_while_nothing_comes():
    """Compute's last chunk is lost past the interlock, and the frontend's
    request from the certificate is lost too (it cannot see that): it goes
    again after `trip`."""
    down = data(30_000)
    last = -(-len(down) // CAP) - 1
    sim = Sim(fate=either(lose("co", {last}), once("fe", ASK)))
    st = sim.fe.open()
    st.write(b"get", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox)
    peer(sim).write(down, sim.t)
    sim.until(lambda: len(st.inbox) == len(down), limit=5)
    asks = sim.times("fe", ASK)
    assert len(asks) == 2 and TRIP <= asks[1] - asks[0] <= TRIP + 2 * DT
    assert sim.co.stats.resent_asked == 1


# --- outages of a sender's own leg --------------------------------------------------------

def dead(sim, side_, start, end=float("inf")):
    """A fate: every packet `side_` sends from `start` to `end` (simulated
    seconds) is not taken by the interlock, its own leg's loss."""
    return lambda side, seg: "own" if side == side_ and start <= sim.t < end else None


def lost_sends(sim, side):
    """Each item's sends lost on `side`'s own leg, in order: {(flags, seq): [times]}."""
    out = {}
    for t, seg, fate in sim.log[side]:
        if fate == "own":
            out.setdefault((seg.flags & (CHUNK | ASK | MARK | RST), seg.seq if seg.flags & CHUNK else None), []).append(t)
    return out


def test_repeats_after_own_leg_losses_are_spaced():
    """At once as often as one search of the node's clock can cost an item
    (42 at 1 ms buckets and 10 ms: 21 steps, two losses a step at most),
    then a bucket doubled after each further loss, a quarter of a second at
    most, LOSSES of them: past the search they span about 2.3 s."""
    assert (LOST_WAIT, LOST_WAIT_MAX) == (0.001, 0.25)
    assert SEARCH == 42 and OWN == SEARCH + LOSSES == 58
    assert clock_search(10.0) == 6 and clock_search(1.0, 0.005) == 22 and own_bound(10.0) == 6 + LOSSES
    st = Stream(1, CAP, Settings(0.1, own_losses=OWN, lost_at_once=SEARCH), TunnelStats(), opener=False)
    waits = [st._lost_wait(n) for n in range(1, OWN + 1)]
    assert waits[:SEARCH] == [0.0] * SEARCH and waits[SEARCH:SEARCH + 2] == [LOST_WAIT, 2 * LOST_WAIT]
    assert max(waits) == LOST_WAIT_MAX and all(b >= a for a, b in zip(waits, waits[1:])) and 2 < sum(waits) < 2.5
    slow = Stream(1, CAP, Settings(0.1, lost_at_once=clock_search(10.0), lost_wait=0.01), TunnelStats(), opener=False)
    assert slow._lost_wait(6) == 0 and slow._lost_wait(7) == 0.01 and slow._lost_wait(6 + LOSSES) == LOST_WAIT_MAX


def test_a_burst_of_losses_on_the_frontends_own_leg_does_not_end_the_stream():
    """The probe's case: compute's chunk is lost past the interlock, and from
    the frontend's first request on its own leg takes nothing for 150 ms.
    Its requests and markers go again, spaced after their first losses, far
    fewer times than the bound: the stream stays and the download completes
    byte for byte."""
    down = data(200_000)
    sim = Sim()
    outage, hit = [], {40}

    def fate(side, seg):
        if side == "co" and seg.flags & CHUNK and seg.seq in hit and not hit.discard(seg.seq):
            return "last"                                       # its first send: past the interlock, unseen
        if side == "fe" and seg.flags & ASK and not outage:
            outage.append(sim.t)
        return "own" if side == "fe" and outage and sim.t < outage[0] + 0.15 else None
    sim.fate = fate
    _, back = transfer(sim, b"get", down)
    assert back == down and outage
    assert all(st.reset is None for ep in (sim.fe, sim.co) for st in ep.streams.values())
    lost = lost_sends(sim, "fe")
    assert sum(map(len, lost.values())) >= 5 and max(map(len, lost.values())) < OWN    # at once only: some fifty


@pytest.mark.parametrize("side", ["fe", "co"])
def test_an_outage_of_a_senders_own_leg_of_a_second_is_survived(side):
    """One side's own leg takes nothing for a second in the middle of a
    transfer each way: what it sent goes again, spaced, and nothing is
    charged twice (compute's chunks are each taken once); the stream stays
    and both ways arrive byte for byte."""
    sim = Sim()
    sim.fate = dead(sim, side, 0.05, 1.05)
    up, down = data(300_000), data(300_000, 2)
    got, back = transfer(sim, up, down)
    assert got == up and back == down
    assert all(st.reset is None for ep in (sim.fe, sim.co) for st in ep.streams.values())
    lost = lost_sends(sim, side)
    assert lost and max(len(v) for v in lost.values()) < OWN
    for times in lost.values():                                 # the spacing: never longer than its ceiling
        assert all(b - a <= LOST_WAIT_MAX + 5 * DT for a, b in zip(times, times[1:]))
    taken = [seg.seq for _, seg, fate in sim.log["co"] if fate != "own" and seg.flags & CHUNK]
    assert len(taken) == len(set(taken)) == sim.co.stats.chunks                # each chunk taken (charged) once


@pytest.mark.parametrize("side", ["fe", "co"])
def test_a_dead_own_leg_ends_the_stream_after_the_bound(side):
    """One side's own leg takes nothing from some point on: an item lost
    there is sent OWN + 1 times, past a search's at once then spaced, over
    about 2.4 s; then the
    stream closes and its RST goes (lost as well) a bounded number of
    times, spaced too; after that the side sends nothing."""
    sim = Sim()
    start = 0.05
    sim.fate = dead(sim, side, start)
    st = sim.fe.open()
    st.write(data(100_000), sim.t)
    sim.until(lambda: sim.co.streams)
    peer(sim).write(data(100_000, 2), sim.t)
    me = st if side == "fe" else peer(sim)
    sim.until(lambda: me.reset is not None, limit=15)
    assert me.reset.endswith(f"not taken by the interlock in {OWN + 1} sends"), me.reset
    took = sim.t - start
    print(f"dead {side} leg: the stream closed {took:.3f} s after the leg died")
    assert 1 < took < 4                 # one item's: about 2.4 s; requests and markers share a count, two of them faster
    sim.run(10)
    rsts = sim.times(side, RST)
    assert 1 <= len(rsts) <= OWN + len(RST_AGAIN) and max((b - a for a, b in zip(rsts, rsts[1:])), default=0) <= max(RST_AGAIN) + DT
    before = len(sim.sent[side])
    sim.run(20)
    assert len(sim.sent[side]) == before                        # nothing more: no spinning


def test_no_loss_no_wait_and_no_extra_outbound_packet():
    """Without loss nothing waits or goes again: compute sends its chunks
    only, each once."""
    sim = Sim()
    up, down = data(100_000), data(150_000, 2)
    got, back = transfer(sim, up, down)
    assert got == up and back == down
    co = sim.co.stats
    assert sim.count("co") == co.chunks <= -(-len(down) // CAP) + 1 and co.resent_lost == co.resent_asked == 0
    assert not any(c.now for ep in (sim.fe, sim.co) for s in ep.streams.values() for c in s.kept.values())


def test_a_lone_packet_lost_after_an_idle_spell_outlives_the_clocks_search():
    """The stand-in, 1 ms buckets. After an idle spell compute's clock has
    no lock; its reply, the one item it sends, is lost on its own leg. Its
    clock then searches its round trip anew, and every try of the search
    misses but the last (the probe's case; here every packet until the
    search has gone round is dropped, as its early tries are on a real
    link): more than LOSSES losses in a row. The bound on own-leg losses
    covers that search, and the reply arrives."""
    params = P.Params(num_slot=8, bkt_num=100, bucket_ms=1.0)

    async def main():
        async with tunneled(echo, params=params) as s:
            assert await through(s, b"warm", 4) == b"warm"
            await asyncio.sleep(0.6)                            # more than 256 syncs without a sample of its own
            clock = s.co.dispatcher.clock
            assert not clock.locked
            passes, lost = clock.passes, s.co.dispatcher.stats.lost
            s.co_wire.drop = lambda raw: clock.passes == passes and P.parse(raw).reference == P.NO_REFERENCE
            t0 = time.monotonic()
            assert await through(s, b"hello", 5) == b"hello"
            took = time.monotonic() - t0
            print(f"the reply through a whole clock search: {took * 1000:.0f} ms, "
                  f"{s.co.dispatcher.stats.lost - lost} compute packets lost")
            assert clock.passes == passes + 1 and took < 1.0     # the search went round at its own pace (spaced: seconds)
            assert s.co.dispatcher.stats.lost - lost > LOSSES
            assert s.co.tunnel.stats.reset == s.fe.tunnel.stats.reset == 0
    run(main(), timeout=60)


def test_a_silent_loss_of_computes_last_chunk_waits_for_a_later_byte():
    """Compute's last chunk is not taken and its sync is lost: nothing shows
    it (a known limit: compute does not send again on a timer). The next byte
    either way repairs it: here the frontend's, whose counter lacks it."""
    down = data(10_000)
    last = -(-len(down) // CAP) - 1
    sim = Sim(fate=lose("co", {last}, fate="silent"))
    st = sim.fe.open()
    st.write(b"get", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox)
    peer(sim).write(down, sim.t)
    sim.run(5)
    assert len(st.inbox) < len(down)
    st.write(b"more", sim.t)
    sim.until(lambda: len(st.inbox) == len(down), limit=2)
    assert bytes(st.inbox) == down
    assert sim.co.stats.resent_ack == 1 and sim.count("co") == last + 2


def test_a_packet_that_waited_before_its_bucket_makes_compute_send_nothing_twice():
    """The frontend's packets wait 300 ms in the builder after their ACK
    and BOUND are set, while compute's chunks come: they reach compute long
    after those chunks went, with a counter that lacks them. Their BOUND,
    set with the counter, shows those chunks not yet seen: compute sends
    nothing again."""
    sim = Sim(build_delay={"fe": 0.3})
    st = sim.fe.open()
    st.write(b"get", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox)
    down = data(30 * CAP)
    peer(sim).write(down, sim.t)
    for _ in range(20):                                         # the frontend keeps writing meanwhile
        sim.run(0.03)
        st.write(b"k", sim.t)
    sim.until(lambda: len(st.inbox) == len(down), limit=10)
    assert bytes(st.inbox) == down
    co = sim.co.stats
    assert co.resent_ack == co.resent_asked == co.resent_lost == 0 and sim.count("co", CHUNK) == co.chunks


@pytest.mark.parametrize("delay", [0.06, 0.15, 0.3])
@pytest.mark.parametrize("where", ["middle", "end"])
def test_a_slow_round_trip_sends_each_lost_chunk_again_once(delay, where):
    """One way takes longer than `trip` (a cluster that lags): the
    certificate's request goes again before the answer can come, and the
    frontend's counter lags behind compute's chunks; compute sends the lost
    chunk again once, and no other chunk twice."""
    down = data(30_000)
    lost = 5 if where == "middle" else -(-len(down) // CAP) - 1
    sim = Sim(fate=lose("co", {lost}), delay=delay)
    st = sim.fe.open()
    st.write(b"get", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox)
    peer(sim).write(down, sim.t)
    sim.until(lambda: len(st.inbox) == len(down), limit=20)
    sim.run(2)
    seqs = [x.seq for x in sim.sent["co"] if x.flags & CHUNK]
    assert {q: seqs.count(q) for q in seqs if seqs.count(q) > 1} == {lost: 2}
    assert sim.fe.stats.asks >= 1


def test_the_certificates_request_repeats_at_doubling_waits():
    """Compute's last chunk lost past the interlock, and every request the
    certificate brings lost too: they go `trip`, then twice that apart, and
    stop. The next byte from the frontend repairs it: its counter lacks the
    chunk, and its BOUND shows it lost (a later certificate covered it)."""
    down = data(10_000)
    last = -(-len(down) // CAP) - 1
    sim = Sim(fate=either(lose("co", {last}), once("fe", ASK, n=CERT_ASKS)))
    st = sim.fe.open()
    st.write(b"get", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox)
    peer(sim).write(down, sim.t)
    sim.run(3)
    asks = sim.times("fe", ASK)
    assert len(asks) == CERT_ASKS and len(st.inbox) < len(down)
    gaps = [b - a for a, b in zip(asks, asks[1:])]
    assert all(TRIP * 2 ** i <= g <= TRIP * 2 ** i + 2 * DT for i, g in enumerate(gaps)), gaps
    st.write(b"more", sim.t)
    sim.until(lambda: len(st.inbox) == len(down), limit=2)
    assert sim.co.stats.resent_ack == 1 and sim.co.stats.resent_asked == 0


def test_after_a_restart_the_other_end_closes_the_stream():
    """The frontend restarted: compute's next packet gets an RST (free) and
    compute closes its end. Compute restarted: the frontend's next bytes
    make it ask (once) for chunk 0, which the frontend knows it had: the
    frontend resets the stream."""
    sim = Sim()
    st = sim.fe.open()
    st.write(b"hello", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox == b"hello")
    co_st = peer(sim)
    sim.fe = Endpoint(CAP, Settings(0.108, MARKS), opener=True)
    co_st.write(data(5000), sim.t)
    sim.until(lambda: co_st.reset is not None, limit=2)
    assert co_st.reset == "reset by the other side" and 1 <= sim.fe.stats.resets <= RST_ANSWERS

    sim = Sim()
    st = sim.fe.open()
    st.write(b"hello", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox == b"hello")
    peer(sim).write(b"hi", sim.t)
    sim.until(lambda: st.inbox == b"hi")
    sim.co = Endpoint(CAP, Settings(0.5), opener=False)
    st.write(b"more", sim.t)
    sim.until(lambda: st.reset is not None, limit=5)
    assert st.reset.startswith("the other side asks for chunk 0 again after it had counted")
    sim.run(1)
    assert sim.count("co", ASK) == 1 and peer(sim).reset == "reset by the other side"


def test_the_frontends_rst_goes_again():
    """The frontend's RST is lost past the interlock (it cannot see that): it
    goes again (free) and compute closes its end."""
    sim = Sim(fate=once("fe", RST))
    st = sim.fe.open()
    st.write(b"hello", sim.t)
    sim.until(lambda: sim.co.streams and peer(sim).inbox == b"hello")
    st.abort("the local connection failed: a test")
    t0 = sim.t
    sim.until(lambda: peer(sim).reset is not None, limit=3)
    assert RST_AGAIN[0] <= sim.t - t0 <= RST_AGAIN[0] + 0.02
    assert sim.count("co") == 0


def test_a_stream_closes_before_its_counter_wraps():
    fe = Endpoint(CAP, Settings(0.1), opener=True)
    st = fe.open()
    st.next_seq = LAST_SEQ - 1
    st.write(data(3 * CAP), 0.0)
    out = fe.due(0.0) + fe.due(0.0)
    assert [s.flags for s, _ in out] == [CHUNK | OPEN, RST]
    for s, _ in out:
        s.pack()                                                # every counter fits its field
    assert st.reset.startswith("the stream has sent")


def test_an_error_closes_its_stream_alone_and_is_logged_once(monkeypatch, caplog):
    fe = Endpoint(CAP, Settings(0.1), opener=True)
    a, b = fe.open(), fe.open()
    a.write(b"x", 0.0)
    b.write(b"y", 0.0)
    real = Stream.due

    def due(self, now, limit=None):
        if self is a and self.reset is None:
            raise RuntimeError("boom")
        return real(self, now, limit)
    monkeypatch.setattr(Stream, "due", due)
    out = fe.due(0.01) + fe.due(0.01)
    assert [(s.conn, s.flags) for s, _ in out] == [(b.conn, CHUNK | OPEN), (a.conn, RST)]
    assert a.reset == "an error: RuntimeError('boom')" and b.reset is None and fe.stats.errors == 1
    assert len([r for r in caplog.records if "boom" in r.getMessage()]) == 1


def test_a_range_parse():
    assert _ranges(struct.pack(">4I", 1, 2, 5, ANY)) == [(1, 2), (5, ANY)] and _ranges(b"abc") == []


# --- review fixes: the head slot -----------------------------------------------------------

def test_a_head_packet_goes_only_into_the_pick():
    """With one slot a bucket, the tunnel's packets do not run ahead of the
    pick: one there, the rest wait; a response goes into the next bucket."""
    now = [10]
    b = BucketBuilder(P.Params(num_slot=8), P.INBOUND, lambda: now[0], max_slots=1)
    placed = [x.number for _ in range(50) for x in b.build(deque(), deque([job(), job()]))]
    assert placed == [10]
    assert [x.number for x in b.build(deque([job()]), deque())] == [11]


def test_without_a_lock_a_head_packet_never_shares_a_bucket():
    """An unlocked sender sends only a bucket's first packet: a waiting
    request goes first and the tunnel's packet waits; a request after the
    tunnel's packet does not join its bucket."""
    now = [10]
    b = BucketBuilder(P.Params(num_slot=8), P.INBOUND, lambda: now[0], max_slots=8)
    head = deque([job()])
    out = b.build(deque([job(2)]), head, alone=True)
    assert [(x.number, [i.slot for i, _, _ in x.packets]) for x in out] == [(10, [0, 1])] and len(head) == 1
    now[0] = 11
    assert [(x.number, [i.slot for i, _, _ in x.packets]) for x in b.build(deque(), head, alone=True)] == [(11, [0])]
    assert [(x.number, [i.slot for i, _, _ in x.packets]) for x in b.build(deque([job()]), deque(), alone=True)] == \
        [(12, [0])]
    now[0] = 13                                                 # locked: they share, the head first
    out = b.build(deque([job()]), deque([job()]))
    assert [(x.number, [i.slot for i, _, _ in x.packets]) for x in out] == [(13, [0, 1])]


def test_the_dispatcher_keeps_the_tunnel_apart_while_its_clock_has_no_lock():
    class Clock:
        synced, locked = True, False

        def bucket(self):
            return 100
    d = Dispatcher(P.Params(num_slot=8), None, Clock(), MemoryLog(), P.INBOUND)
    d._dispatch = lambda bucket: None
    head = d.send([b"t" * 4], reference=P.NO_REFERENCE, head=True)
    req = d.send([b"r" * 4] * 3)
    head2 = d.send([b"t" * 4], reference=P.NO_REFERENCE, head=True)
    heads = {i.bucket for s in (head, head2) for i in s.ids}
    assert heads.isdisjoint(i.bucket for i in req.ids)


def test_a_tunnel_packet_that_waits_for_the_first_sync_is_not_forgotten(monkeypatch):
    """Sent before the first sync and kept past TAG_KEEP: still built once
    the sync comes, and the tunnel goes on sending."""
    import ilstack.tunnel as T
    monkeypatch.setattr(T, "TAG_KEEP", 0.05)

    class Clock:
        synced, locked = False, True

        t0 = time.monotonic()

        def bucket(self):
            return 100 + int((time.monotonic() - self.t0) * 1000)   # 1 ms buckets

    async def main():
        params = P.Params()
        clock = Clock()
        d = Dispatcher(params, None, clock, MemoryLog(), P.INBOUND)
        d._dispatch = lambda bucket: None
        tun = FrontendTunnel(d, params, 0.1)
        await tun.start()
        st = tun.endpoint.open()
        st.write(b"hello", tun._now())
        tun._kick.set()
        await asyncio.sleep(0.2)                                # past TAG_KEEP, no sync yet
        clock.synced = True
        d._build()                                              # the first sync
        for i in range(3):
            await asyncio.sleep(0.05)
            st.write(b"more", tun._now())
            tun._kick.set()
        await asyncio.sleep(0.1)
        assert d.stats.sent >= st.next_seq >= 2 and not tun._queued       # every chunk built (and a marker)
        await tun.stop()
    run(main(), timeout=10)


# --- review fixes: through the stack ----------------------------------------------------------

def test_computes_log_keeps_no_tunnel_packet(monkeypatch):
    """Compute's log keeps no inbound tunnel packet, and its own only until
    their loss reports are past (TAG_KEEP); the frontend's log keeps them."""
    import ilstack.tunnel as T
    monkeypatch.setattr(T, "TAG_KEEP", 0.3)

    async def main():
        async with tunneled(echo) as s:
            up = data(20_000)
            assert await through(s, up, len(up)) == up
            assert tunnel_packets(s.co.dispatcher.log, P.INBOUND) == []
            assert tunnel_packets(s.co.dispatcher.log, P.OUTBOUND)
            await asyncio.sleep(0.6)
            s.co.tunnel._kick.set()
            await asyncio.sleep(0.05)
            assert tunnel_packets(s.co.dispatcher.log, P.OUTBOUND) == []
            assert tunnel_packets(s.fe_log, P.OUTBOUND) and tunnel_packets(s.fe_log, P.INBOUND)
    run(main(), timeout=30)


def test_a_tunnel_packet_among_the_suspects_goes_again_when_the_search_finds_it_lost():
    """An inbound tunnel packet sent as its bucket closed (a suspect), not
    taken by the interlock, and its bucket's sync lost: the certificate does
    not match, the search finds it lost, and the frontend sends the chunk
    again as a loss (not from the digest), before compute would ask."""
    async def main():
        got = bytearray()
        async with tunneled(sink(got), gap_co=5.0) as s:
            await lock_clocks(s)
            where = {}

            def drop(raw):
                seg = _segment(raw)
                if seg is not None and seg.flags & CHUNK and seg.seq == 3 and not where:
                    where["id"] = P.parse(raw).id
                    s.fe.dispatcher._suspect([where["id"]])     # its send returned after the bucket closed
                    return True                                 # and the interlock did not take it
                return False
            s.fe_wire.drop = drop

            def no_sync(raw):
                try:
                    pkt = P.parse(raw)
                except Exception:
                    return False
                return isinstance(pkt, P.Sync) and "id" in where and pkt.dir == P.INBOUND and \
                    pkt.bucket == where["id"].bucket
            s.il.wires[P.INBOUND].drop = no_sync
            up = data(20_000)
            r, w = await asyncio.open_connection("127.0.0.1", s.port)
            w.write(up)
            await w.drain()
            async with asyncio.timeout(15):
                while bytes(got) != up:
                    await asyncio.sleep(0.01)
            fe = s.fe.tunnel.stats
            assert fe.resent_lost == 1 and fe.resent_audit == 0 and s.co.tunnel.stats.asks == 0
            assert s.fe.stats.certificates_resolved >= 1
            w.close()
    run(main(), timeout=30)


def test_the_rate_limit_spaces_the_tunnels_packets():
    """At most `rate` tunnel packets a second go to the dispatcher (a late
    build may bring two buckets closer: the hand-overs are what is spaced)."""
    async def main():
        got = bytearray()
        async with tunneled(sink(got), rate=20) as s:          # 20 a second: one in 50 ms
            handed, send = [], s.fe.dispatcher.send

            def timed(*a, head=False, **kw):
                if head:
                    handed.append(asyncio.get_running_loop().time())
                return send(*a, head=head, **kw)
            s.fe.dispatcher.send = timed
            up = data(8 * CAP)
            r, w = await asyncio.open_connection("127.0.0.1", s.port)
            w.write(up)
            await w.drain()
            async with asyncio.timeout(15):
                while bytes(got) != up:
                    await asyncio.sleep(0.01)
            assert len(handed) >= 8 and min(b - a for a, b in zip(handed, handed[1:])) >= 0.05 - 0.002
            w.close()
    run(main(), timeout=30)


def test_local_ends_reset_or_closed_early():
    """A local connection reset at the frontend resets compute's connection
    to the target; the target resetting its connection resets the local
    one; an OPEN that comes with FIN and nothing else dials nothing, and the
    connects leave no task behind."""
    async def main():
        closed, dialed, got = asyncio.Event(), [], asyncio.Event()

        async def target(reader, writer):
            dialed.append(1)
            try:
                data_ = await reader.read(1)
                got.set()
                if data_ == b"r":                               # reset by the target
                    writer.transport.get_extra_info("socket").setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    writer.transport.abort()
                    return
                await reader.read()
            except ConnectionError:
                pass
            closed.set()
            writer.close()
        async with tunneled(target) as s:
            r, w = await asyncio.open_connection("127.0.0.1", s.port)
            w.write(b"k")
            await w.drain()
            await asyncio.wait_for(got.wait(), 10)              # the stream is up: compute dialled, the byte came
            w.transport.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                                            struct.pack("ii", 1, 0))
            w.transport.abort()                                 # the local end resets
            await asyncio.wait_for(closed.wait(), 10)           # compute's connection to the target is closed
            assert s.fe.tunnel.stats.resets >= 1

            r, w = await asyncio.open_connection("127.0.0.1", s.port)
            w.write(b"r")
            with pytest.raises(ConnectionResetError):
                await asyncio.wait_for(r.read(), 10)
            assert s.co.tunnel.stats.reset >= 2

            n = len(dialed)
            pkt = P.Traffic(P.Id(P.INBOUND, 1, 0), P.NO_REFERENCE, P.NO_KEY, Segment(CHUNK | OPEN | FIN, 99).pack())
            s.co.tunnel.receive(pkt)
            await asyncio.sleep(0.3)
            assert len(dialed) == n and s.co.tunnel.endpoint.streams[99].finished
            assert not s.co.tunnel._side and not s.co.tunnel._connecting
    run(main(), timeout=30)


def test_the_frontends_end_is_a_unix_socket_for_this_user(tmp_path, monkeypatch):
    """The socket is mode 0600 from the moment anyone can reach it: it is
    made, set and served in a directory only this user reaches, then moved
    into place. A running frontend is told by its lock (nothing connects to
    it: its tunnel opens no stream); a socket left behind is replaced,
    another file is not."""
    from ilstack.cli import _tunnel_address
    import ilstack.tunnel as T
    assert _tunnel_address("127.0.0.1:2222") == ("127.0.0.1", 2222)
    assert _tunnel_address("tunnel.sock") == "tunnel.sock" and _tunnel_address("/a/b:c") == "/a/b:c"
    for bad in (":2222", "2222", "host:"):
        with pytest.raises(SystemExit):
            _tunnel_address(bad)
    moved, box = [], {}
    rename = os.rename

    def watched(src, dst):
        moved.append((os.lstat(src).st_mode & 0o777, os.stat(os.path.dirname(src)).st_mode & 0o777,
                      os.path.lexists(dst), box["tun"]._server.is_serving()))
        rename(src, dst)
    monkeypatch.setattr(T.os, "rename", watched)

    async def main():
        params = FAST
        d = Dispatcher(params, None, None, MemoryLog(), P.INBOUND)
        path = str(tmp_path / "t.sock")
        listener = socket.socket(socket.AF_UNIX)               # one left behind by a stopped frontend
        listener.bind(path)
        listener.close()
        tun = box["tun"] = FrontendTunnel(d, params, 0.1)
        assert await tun.listen_unix(path) == path and os.stat(path).st_mode & 0o777 == 0o600
        assert moved == [(0o600, 0o700, False, True)]           # 0600 and served in a 0700 directory, then moved
        assert sorted(os.listdir(tmp_path)) == ["t.sock", "t.sock.lock"]
        other = FrontendTunnel(d, params, 0.1)
        with pytest.raises(OSError, match="listens there already"):
            await other.listen_unix(path)
        await asyncio.sleep(0.05)
        assert tun.stats.connections == tun.stats.refused_connections == 0
        (tmp_path / "file").write_text("x")
        with pytest.raises(OSError, match="not a socket"):
            await other.listen_unix(str(tmp_path / "file"))
        await tun.stop()
        assert not os.path.exists(path)
        again = box["tun"] = FrontendTunnel(d, params, 0.1)     # the lock is free again
        await again.listen_unix(path)
        await again.stop()
        named = FrontendTunnel(d, params, 0.1)
        await named.listen("localhost", 0)
        assert len(named._server.sockets) == 1                  # one port, on one address
        await named.stop()
    run(main(), timeout=10)
    from ilstack import cli
    with pytest.raises(SystemExit) as e:
        cli.main(["tunnel-connect", str(tmp_path / "none.sock")])
    assert "no connection" in str(e.value.code)


def test_the_bound_waits_for_the_packets_before_the_certificate():
    """A certificate covers its buckets for the frontend's BOUND only once
    the packets that came before it have reached the tunnel: while the
    dispatcher's queue still holds one, BOUND stays."""
    async def main():
        d = Dispatcher(FAST, None, None, MemoryLog(), P.INBOUND)
        tun = FrontendTunnel(d, FAST, 0.1)
        st = tun.endpoint.open()
        d.incoming.put_nowait(object())                         # a packet from before the certificate, not yet in
        tun.covered(types.SimpleNamespace(bkt_start=100, bkt_num=20))
        tun._before_send(0.0)
        st.write(b"x", 0.0)
        ((seg, _),) = tun.endpoint.due(0.0)
        assert tun.endpoint.seen == 0 and seg.bound == 0 and tun._waiting()
        d.incoming.get_nowait()                                 # it is in
        tun._before_send(0.0)
        st.write(b"y", 0.0)
        ((seg, _),) = tun.endpoint.due(1.0)
        assert tun.endpoint.seen == 119 and seg.bound == 119 and not tun._waiting()
    run(main(), timeout=10)


def test_a_socket_path_too_long_is_said_plainly(tmp_path):
    """A path the system takes as a Unix socket's (at the limit) works,
    the private directory's included; one byte more is refused before
    anything is made, saying so."""
    from ilstack.tunnel import UNIX_PATH
    pad = UNIX_PATH - len(str(tmp_path)) - len("/") - len("/tunnel.sock")
    if pad < 1:
        pytest.skip("the test directory's path is too long already")
    where = tmp_path / ("d" * pad)
    where.mkdir()
    fits = str(where / "tunnel.sock")
    assert len(fits) == UNIX_PATH

    async def main():
        d = Dispatcher(FAST, None, None, MemoryLog(), P.INBOUND)
        tun = FrontendTunnel(d, FAST, 0.1)
        assert await tun.listen_unix(fits) == fits
        await tun.stop()
        with pytest.raises(OSError, match=f"the socket path is too long: {UNIX_PATH + 1} bytes, where a Unix "
                                          f"socket's path takes {UNIX_PATH} at most"):
            await FrontendTunnel(d, FAST, 0.1).listen_unix(fits + "x")
        assert sorted(os.listdir(where)) == ["tunnel.sock.lock"]
    run(main(), timeout=10)


def test_a_connection_that_says_nothing_costs_nothing():
    """A local connection opens its stream with its first bytes: one that
    closes, or only waits, sends no packet either way."""
    async def main():
        dialed = []

        async def target(reader, writer):
            dialed.append(1)
            writer.close()
        async with tunneled(target) as s:
            r, w = await asyncio.open_connection("127.0.0.1", s.port)
            w.close()
            r2, w2 = await asyncio.open_connection("127.0.0.1", s.port)    # stays, says nothing
            await asyncio.sleep(0.5)
            assert s.fe.tunnel.stats.connections == s.fe.tunnel.stats.packets == 0 and not dialed
            assert tunnel_packets(s.fe_log, P.INBOUND) == [] and tunnel_packets(s.fe_log, P.OUTBOUND) == []
            w2.close()
    run(main(), timeout=20)


def test_tunnel_connect_says_how_the_stream_ended(tmp_path):
    """`ilstack tunnel-connect` on the frontend's Unix socket: a clean end
    exits 0; a stream reset after stdin had ended, and a connection refused
    while another one sends, exit 1 with a line that says which."""
    cwd = Path(__file__).resolve().parents[1]
    holding = asyncio.Event()

    async def target(reader, writer):
        first = await reader.read(4)
        if first == b"hold":
            holding.set()
        rest = await reader.read()
        if first == b"rst!":                                    # read it all, then reset
            writer.transport.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                                                                 struct.pack("ii", 1, 0))
            writer.transport.abort()
            return
        writer.write(first + rest)
        await writer.drain()
        writer.close()

    async def connect(path, stdin=None):
        p = await asyncio.create_subprocess_exec(sys.executable, "-m", "ilstack.cli", "tunnel-connect", path,
                                                 stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                                                 stderr=asyncio.subprocess.PIPE, cwd=cwd)
        if stdin is None:
            return p
        out, err = await asyncio.wait_for(p.communicate(stdin), 30)
        return p.returncode, out, err.decode()

    async def main():
        path = str(tmp_path / "t.sock")
        async with tunneled(target, unix=path):
            assert await connect(path, b"echo this") == (0, b"echo this", "")
            code, out, err = await connect(path, b"rst!")      # stdin ends at once; the reset comes after
            assert code == 1 and out == b"" and "the stream ended in RST" in err
            first = await connect(path)
            first.stdin.write(b"hold")
            await first.stdin.drain()
            await asyncio.wait_for(holding.wait(), 10)
            code, out, err = await connect(path, b"x")
            assert code == 1 and "refused: the tunnel takes one connection at a time" in err
            first.stdin.close()
            assert await asyncio.wait_for(first.wait(), 30) == 0 and await first.stdout.read() == b"hold"
    run(main(), timeout=90)


def test_measure_a_response_lost_behind_a_tunnel_packet(capsys):
    """Measurement for the owner, not a rule: compute answers a request
    while its tunnel sends a download, so the response's packet sits in a
    bucket behind an accepted tunnel packet (slot 0); the interlock does not
    take the response. The sync names slot 0 accepted, so compute is not
    told, and the certificate matches the frontend's log (it never had the
    packet): only the frontend's request timeout repairs it (here 2 s; 60 s
    by default). The same loss in slot 0 (the tunnel idle) is in the sync:
    compute sends the response again at once."""
    async def download(reader, writer):
        await reader.read(1)
        writer.write(data(3_000_000))
        await writer.drain()
        await reader.read()
        writer.close()

    def dropper(heads, hit, behind):
        def drop(raw):
            try:
                pkt = P.parse(raw)
            except Exception:
                return False
            if not isinstance(pkt, P.Traffic):
                return False
            if pkt.reference == P.NO_REFERENCE:
                heads.add(pkt.id.bucket)
                return False
            if not hit and (pkt.id.slot >= 1 and pkt.id.bucket in heads if behind else pkt.id.slot == 0):
                hit["id"] = pkt.id
                return True
            return False
        return drop

    async def main(behind):
        async with tunneled(download, timeout=2.0, retries=1) as s:
            await lock_clocks(s)
            if behind:
                r, w = await asyncio.open_connection("127.0.0.1", s.port)
                w.write(b"g")
                await r.readexactly(100_000)                    # the download runs: a tunnel packet a bucket
            heads, hit = set(), {}
            s.co_wire.drop = dropper(heads, hit, behind)
            t0 = asyncio.get_running_loop().time()
            resp = await s.fe.complete(prompt([5, 6, 7]))
            took = asyncio.get_running_loop().time() - t0
            fe, co = dict(s.fe.stats.__dict__), dict(s.co.stats.__dict__)
            print(f"MEASURE {'behind a tunnel packet' if behind else 'in slot 0'}: lost {hit.get('id')}, completed "
                  f"in {took:.3f} s; frontend timeouts {fe['timeouts']} retries {fe['retries']} certificates "
                  f"mismatched {fe['certificates_mismatched']}; compute lost_responses {co['lost_responses']} "
                  f"resent {co['resent']}")
            assert resp.tokens
            if behind:                                          # only the request's timeout repairs it
                assert not hit or (fe["timeouts"] >= 1 and co["lost_responses"] == 0)
                w.close()
            else:                                               # the sync shows it: compute sends it again
                assert not hit or co["lost_responses"] >= 1
    run(main(True), timeout=60)
    run(main(False), timeout=60)
