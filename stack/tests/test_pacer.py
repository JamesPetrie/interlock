import asyncio
import errno
import json
import logging
import multiprocessing as mp
import os
import signal
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from harness import FORMAT, MAC, MASTER, DelayedWire, prompt, run

from ilstack import packet as P
from ilstack.dispatcher import ProcessDispatcher
from interlock_standin import RealTicker, SoftwareInterlock
from ilstack.log import MemoryLog
from ilstack.links import PacketFramer
from ilstack.pacer import Framer, decode_bucket, decode_ids, encode_bucket, encode_ids, fitting, frame, id_of, run_pacer
from ilstack.wire import TcpServerWire

KC = bytes(range(32))


async def pacer_locked(d: ProcessDispatcher) -> None:
    """One packet, then until the pacer's clock holds a lock: an unlocked
    pacer sends only a bucket's first packet. Its statistics come once a
    second."""
    d.send([b"lock"], KC)
    until = time.monotonic() + 10
    while not d.clock_stats().get("locked"):
        assert time.monotonic() < until, d.clock_stats()
        await asyncio.sleep(0.05)


def test_framing_roundtrips():
    ids = [P.Id(P.INBOUND, 1, 0), P.Id(P.INBOUND, 1, 1)]
    raws = [P.Traffic(ids[0], ids[0], KC, b"abcd").pack(), P.Traffic(ids[1], ids[0], KC, b"").pack()]
    raw = encode_bucket(7, raws)
    f = Framer()
    assert f.feed(raw[:3]) == []
    ((kind, body),) = f.feed(raw[3:])
    assert kind == b"B" and decode_bucket(body) == (7, raws)
    kind, body = f.feed(encode_ids(b"L", ids))[0]
    assert kind == b"L" and decode_ids(body) == ids
    two = f.feed(frame(b"R", raws[0]) + frame(b"C", b"{}"))
    assert [k for k, _ in two] == [b"R", b"C"]
    assert [id_of(r) for r in raws] == ids
    pf = PacketFramer()
    assert pf.feed(raws[0][:10]) == [] and pf.feed(raws[0][10:] + raws[1] + bytes(64)[:7]) == raws
    cert = P.Certificate(6, 0, 0, 10, bytes(16), bytes(32), bytes(32), bytes(32)).packet()
    assert pf.feed(cert[7:]) == [cert]


def test_bucket_builder():
    from collections import deque
    from ilstack.dispatcher import BucketBuilder, Sent, _Job
    now = [4]
    b = BucketBuilder(P.Params(num_slot=4), P.OUTBOUND, lambda: now[0], max_slots=3)
    jobs = deque([_Job(Sent([b"a", b"b", b"c", b"d"], P.NO_KEY, P.Id(P.INBOUND, 4, 1), tag="r1")),
                  _Job(Sent([b"e"], P.NO_KEY, None, tag="r2"))])
    out = b.build(jobs)
    assert [(x.number, [p[0].slot for p in x.packets]) for x in out] == [(5, [0, 1, 2]), (6, [0, 1])]   # later than the reference; 3 slots
    ids = [p[0] for x in out for p in x.packets]
    refs = [P.parse(p[1]).reference for x in out for p in x.packets]
    assert refs == [P.Id(P.INBOUND, 4, 1), ids[0], ids[1], ids[2], ids[4]]                            # chain, then a root
    assert not jobs
    jobs.append(_Job(Sent([b"f"], P.NO_KEY, P.Id(P.INBOUND, 20, 0))))
    jobs.append(_Job(Sent([b"g"], P.NO_KEY, None)))
    out = b.build(jobs)
    assert [(x.number, len(x.packets)) for x in out] == [(21, 2)]                                       # both wait for the later bucket
    now[0] = 30
    assert b.build(deque([_Job(Sent([b"h"], P.NO_KEY, None))]))[0].number == 30
    from ilstack.clock import GUARD
    from ilstack.dispatcher import LANDING, PACKET_US, slots_that_fit, wire_us
    assert round(wire_us(1000), 2) == 12.3

    def fits(n: int, landing: float, per_packet_us: float) -> bool:
        """n packets fit into a 1 ms bucket between the landing point and the guard; n + 1 do not."""
        window = (1 - GUARD - landing) * 1000
        return n * per_packet_us <= window < (n + 1) * per_packet_us
    assert fits(slots_that_fit(P.Params(bucket_ms=1)), LANDING, PACKET_US) and slots_that_fit(P.Params(bucket_ms=10)) == 64
    assert fits(slots_that_fit(P.Params(bucket_ms=1), packet_us=30, landing=0.6), 0.6, 30)
    assert fits(slots_that_fit(P.Params(bucket_ms=1), packet_us=5, landing=0.42), 0.42, wire_us(1000))  # the wire, not the sender, bounds it
    assert slots_that_fit(P.Params(bucket_ms=1), packet_us=5, landing=0.42, link_mbps=10000) == 64
    assert slots_that_fit(P.Params(bucket_ms=0.01)) == 1
    b.adapt(0.5, 50.0)
    assert b.max_slots == 3                                                                          # capped by the builder's own limit
    fixed = BucketBuilder(P.Params(), P.INBOUND, lambda: 0, max_slots=10)
    fixed.adapt(0.9, 100.0)
    assert fixed.max_slots == 10


def test_bucket_builder_fills_buckets_while_the_clock_is_not_locked():
    """A backlog fills its buckets up to the slot cap, as far ahead as it
    needs, all built at once, whether the clock is locked or not."""
    from collections import deque
    from ilstack.clock import SyncClock
    from ilstack.dispatcher import BucketBuilder, Sent, _Job
    c = SyncClock(bucket_ms=10, window=10)
    b = BucketBuilder(P.Params(num_slot=8), P.INBOUND, lambda: c._closed + 2, max_slots=4)
    c.on_sync(P.Sync(P.INBOUND, 4))
    assert c.synced and not c.locked                                          # the sweep has not found the round trip
    jobs = deque([_Job(Sent([bytes([i]) for i in range(7)], P.NO_KEY, None)), _Job(Sent([b"d", b"e"], P.NO_KEY, None))])
    out = b.build(jobs)
    assert [(x.number, [p[0].slot for p in x.packets]) for x in out] == [(6, [0, 1, 2, 3]), (7, [0, 1, 2, 3]), (8, [0])]
    assert not jobs
    ids = [P.parse(p[1]).id for x in out for p in x.packets]
    refs = [P.parse(p[1]).reference for x in out for p in x.packets]
    assert refs == [ids[0]] + ids[:6] + [ids[7], ids[7]]                      # a chain each, roots referencing themselves
    c.on_sent((8, 0), time.monotonic())
    c.on_sync(P.Sync(P.INBOUND, 8, first_slot=0, delta=300))                 # a packet landed: locked
    assert c.locked
    out = b.build(deque([_Job(Sent([b"x"] * 9, P.NO_KEY, None))]))
    assert [(x.number, len(x.packets)) for x in out] == [(10, 4), (11, 4), (12, 1)]   # the same when locked


def test_the_slot_cap_follows_the_landings_of_enough_packets_sent_under_the_lock():
    """The landing the cap follows (`landed_p90`) counts only packets sent
    under the lock: a try that lands late, as the sweep's last one can,
    leaves the default. Fewer than LANDED_SAMPLES landings leave it too,
    one late among them; enough of them set it."""
    from ilstack.clock import LANDED_SAMPLES, SyncClock
    from ilstack.dispatcher import LANDING, BucketBuilder, slots_that_fit
    params = P.Params(num_slot=64, bucket_ms=1)
    c = SyncClock(bucket_ms=1)
    b = BucketBuilder(params, P.INBOUND, lambda: 0)
    default = slots_that_fit(params, 10.0, LANDING)

    def landing(bucket: int, us: int) -> int:
        """A packet into `bucket`, checked `us` into it; the cap after its sync."""
        c.on_sent((bucket, 0), time.monotonic())
        c.on_sync(P.Sync(P.INBOUND, bucket, first_slot=0, delta=us))
        b.adapt(c.stats()["landed_p90"], 10.0)
        return b.max_slots

    c.on_sync(P.Sync(P.INBOUND, 4))
    assert not c.locked and landing(5, 848) == default and c.locked      # a try lands late: the lock, not a landing
    assert c.stats()["landed_max"] is None
    assert landing(6, 848) == default                                    # a late one under the lock: too few to count
    for k in range(LANDED_SAMPLES - 2):
        assert landing(7 + k, 400) == default and c.stats()["landed_p90"] is None
    assert landing(5 + LANDED_SAMPLES, 400) == slots_that_fit(params, 10.0, 0.4) != default   # enough: the late one is the tail
    assert c.stats()["landed_p90"] == 0.4 and c.stats()["landed_max"] == 0.848


class Writes:
    """The pacer's end of the socketpair, as far as the main process writes
    to it: the buckets ('B') and the nonce packets ('O')."""
    def __init__(self):
        self.framer, self.buckets, self.nonces = Framer(), [], []

    def write(self, data):
        for kind, body in self.framer.feed(data):
            if kind == b"B":
                self.buckets.append(decode_bucket(bytes(body)))
            elif kind == b"O":
                self.nonces.append(bytes(body))


def _dispatcher_on_writes(direction: int = P.INBOUND):
    d = ProcessDispatcher(P.Params(num_slot=8, bucket_ms=1000), ("127.0.0.1", 0), MemoryLog(), direction, max_slots=4)
    d._writer = w = Writes()

    def sync(bucket, **first):                                             # the next bucket's instant half a bucket away
        d._on_frame(b"Y", P.Sync(direction, bucket, **first).pack() + struct.pack("!Id", bucket + 1, time.monotonic() + 0.5))
    return d, w, sync


def test_process_dispatcher_builds_full_buckets_while_the_pacer_is_not_locked():
    """No sync has reported a landed packet (the pacer's clock still
    sweeps): a backlog still fills its buckets up to the slot cap, all built
    at once, and a later sync builds nothing more."""
    d, w, sync = _dispatcher_on_writes()
    sync(4)                                                                # nothing landed: not locked
    sent = d.send([bytes([i]) for i in range(10)], KC)
    assert [(n, len(r)) for n, r in w.buckets] == [(6, 4), (7, 4), (8, 2)] and sent.done.is_set()
    assert [(i.bucket, i.slot) for i in sent.ids] == [(6, s) for s in range(4)] + [(7, s) for s in range(4)] + [(8, 0), (8, 1)]
    assert all(d.log.get(i) is not None for i in sent.ids) and d.stats.sent == 10 and d.stats.lost == 0
    assert [id_of(r) for _, raws in w.buckets for r in raws] == sent.ids   # stamped as logged
    sync(5)
    assert len(w.buckets) == 3 and not d._jobs


def test_forget_drops_what_is_not_built_yet():
    d, w, sync = _dispatcher_on_writes()
    sent = d.send([bytes([i]) for i in range(6)], KC, tag="first")      # no sync yet: nothing is built
    assert sent.ids == [] and d.builder_stats()["jobs_waiting"] == 1
    d.forget(sent)
    assert d.builder_stats()["jobs_waiting"] == 0
    sync(4)
    assert w.buckets == []                                                 # nothing of it is built
    later = d.send([b"x", b"y"], KC, tag="later")
    assert later.ids == [P.Id(P.INBOUND, 6, 0), P.Id(P.INBOUND, 6, 1)] and later.done.is_set()
    assert d.tags == {i: "later" for i in later.ids}
    d.forget(later)
    assert d.tags == {}                                                    # its tags go


def test_a_bucket_stays_open_for_later_messages_while_it_is_the_pick():
    """A later message continues the last bucket built at its next free
    slot while that bucket has slots left and is still the pick, also when
    it lies further ahead than the pick; what does not fit goes on into the
    next bucket. Each addition goes to the pacer when built, a 'B' frame of
    the same number. A full bucket, one at a lowered cap, or one no longer
    the pick takes nothing more."""
    d, w, sync = _dispatcher_on_writes()
    sync(4)                                                                # the pick: bucket 6
    a = d.send([b"a", b"b"], KC, tag="a")
    time.sleep(0.01)                                                       # a moment later, the same pick
    b = d.send([b"c"], KC, tag="b")
    assert a.ids + b.ids == [P.Id(P.INBOUND, 6, s) for s in range(3)]
    assert [(n, [id_of(r) for r in raws]) for n, raws in w.buckets] == [(6, a.ids), (6, b.ids)]
    assert P.parse(w.buckets[1][1][0]).reference == b.ids[0]               # a root of its own
    c = d.send([b"d", b"e", b"f"], KC, tag="c")                            # one slot left: the rest goes on
    assert c.ids == [P.Id(P.INBOUND, 6, 3), P.Id(P.INBOUND, 7, 0), P.Id(P.INBOUND, 7, 1)]
    assert [(n, len(raws)) for n, raws in w.buckets] == [(6, 2), (6, 1), (6, 1), (7, 2)]
    assert [P.parse(raws[0]).reference for _, raws in w.buckets[2:]] == [c.ids[0], c.ids[0]]   # one chain
    d.builder.max_slots = 2                                                # a lowered cap: bucket 7 is full
    assert d.send([b"g"], KC).ids == [P.Id(P.INBOUND, 8, 0)]
    d.builder.max_slots = 4
    backlog = d.send([bytes([i]) for i in range(6)], KC)                   # bucket 8 fills, 9 is built ahead
    assert backlog.ids[-1] == P.Id(P.INBOUND, 9, 2)
    assert d.send([b"h"], KC).ids == [P.Id(P.INBOUND, 9, 3)]               # ahead of the pick, still open
    assert d.send([b"i"], KC).ids == [P.Id(P.INBOUND, 10, 0)]              # full: the next one
    ids = [i for n, raws in w.buckets for i in map(id_of, raws)]
    assert d.stats.sent == len(ids) == 15 and all(d.log.get(i) is not None for i in ids)
    assert sorted(ids, key=lambda i: i.order) == ids and len(set(ids)) == len(ids)
    assert {i for b, built in d._in_bucket.items() for i in built} == set(ids)
    d, w, sync = _dispatcher_on_writes()
    sync(4)
    assert d.send([b"x"], KC).ids == [P.Id(P.INBOUND, 6, 0)]
    sync(5)                                                                # the pick moves on to bucket 7
    assert d.send([b"y"], KC).ids == [P.Id(P.INBOUND, 7, 0)]


def test_an_addition_the_pacer_drops_is_lost_like_any_dropped_packet():
    """The pacer drops an addition whose bucket has left ('D'): its packets
    leave the log and go to `lost` with their tag, refused, for the node to send
    again, whether the drop report comes before the bucket's sync or after a
    sync that took the bucket's first slot as accepted."""
    for after_sync in (False, True):
        d, w, sync = _dispatcher_on_writes()
        sync(4)
        first = d.send([b"a"], KC, tag="first")
        late = d.send([b"b", b"c"], KC, tag="late")
        assert [n for n, _ in w.buckets] == [6, 6]
        if after_sync:
            sync(5)
            sync(6, first_slot=0, delta=300)
        d._on_frame(b"D", _ids_body(b"D", late.ids))
        if not after_sync:
            sync(5)
            sync(6, first_slot=0, delta=300)
        lost = [d.lost.get_nowait() for _ in range(d.lost.qsize())]
        assert lost == [(i, "late", True) for i in late.ids] and d.stats.lost == d.stats.refused == 2, after_sync
        assert d.log.get(first.ids[0]) is not None and all(d.log.get(i) is None for i in late.ids)
        d._on_frame(b"D", _ids_body(b"D", late.ids))                       # a second report counts nothing
        assert d.lost.empty() and d.stats.lost == 2
        again = d.send([b"b", b"c"], KC, tag="late")                       # sent again: in the pick, after the bucket
        assert again.ids == [P.Id(P.INBOUND, 8, 0), P.Id(P.INBOUND, 8, 1)]


def test_what_a_sync_reported_lost_before_the_drop_report_stays_a_loss():
    d, w, sync = _dispatcher_on_writes()
    sync(4)
    sent = d.send([b"a", b"b"], KC, tag="r")
    sync(5)
    sync(6)                                                                # nothing accepted in bucket 6
    d._on_frame(b"D", _ids_body(b"D", sent.ids[1:]))                       # the pacer's report on the second, after it
    lost = [d.lost.get_nowait() for _ in range(d.lost.qsize())]
    assert lost == [(i, "r", False) for i in sent.ids] and d.stats.lost == 2 and d.stats.refused == 0


def test_a_response_never_joins_the_bucket_of_the_request_packet_it_references():
    """An open bucket takes a response's first packet only when it lies
    after the bucket of the request packet the response references;
    otherwise the response starts in the bucket after that one."""
    d, w, sync = _dispatcher_on_writes(P.OUTBOUND)
    sync(4)                                                                # the pick: bucket 6
    sends = [(ref, d.send([b"r"], reference=ref)) for ref in
             (P.Id(P.INBOUND, 3, 0), P.Id(P.INBOUND, 5, 2), P.Id(P.INBOUND, 6, 0), P.Id(P.INBOUND, 9, 1),
              P.Id(P.INBOUND, 8, 0))]
    assert [s.ids[0] for _, s in sends] == [P.Id(P.OUTBOUND, 6, 0), P.Id(P.OUTBOUND, 6, 1),    # 6 open: the third
                                            P.Id(P.OUTBOUND, 7, 0), P.Id(P.OUTBOUND, 10, 0),   # needs 7, the fourth 10
                                            P.Id(P.OUTBOUND, 10, 1)]
    for ref, s in sends:
        assert s.ids[0].bucket > ref.bucket and P.parse(d.log.get(s.ids[0])).reference == ref


@pytest.mark.parametrize("ahead", [1, 2, 5])
def test_a_bucket_picked_leads_its_instant_by_ahead_buckets_and_less_than_one_more(monkeypatch, ahead):
    """The pacer relays, with each sync, its next bucket and that bucket's
    transmit instant. Wherever in the bucket cycle the relay falls, and
    however long after it the main process picks a bucket, the bucket's
    instant lies `ahead` buckets or more after the pick, and less than one
    bucket more."""
    from ilstack.clock import SyncClock
    from ilstack.pacer import relay
    params = P.Params(num_slot=8, bucket_ms=1)
    L = params.bucket_ms / 1000
    now = [0.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    clock = SyncClock(bucket_ms=params.bucket_ms)
    clock._origin, clock._closed = 100.0, 40                               # synced, bucket 40 closed
    leads = []
    for phase in range(20):                                                # where in the bucket cycle the relay falls
        relayed = clock._origin + (41 + phase / 20 + 0.013) * L
        now[0] = relayed
        d = ProcessDispatcher(params, ("127.0.0.1", 0), MemoryLog(), P.INBOUND, ahead=ahead)
        d._on_frame(b"Y", P.Sync(P.INBOUND, 40).pack() + relay(clock))
        for after in range(31):                                            # the pick: up to three buckets after the relay
            now[0] = relayed + (after / 10 + 0.0071) * L
            leads.append((clock.transmit_time(d._now_bucket()) - now[0]) / L)
    assert all(ahead <= x < ahead + 1 for x in leads), (min(leads), max(leads))


def _ids_body(kind: bytes, ids: list[P.Id]) -> bytes:
    ((_, body),) = Framer().feed(encode_ids(kind, ids))
    return bytes(body)


def _nonce_ids(w: Writes) -> list[P.Id]:
    return [P.parse(r).id for r in w.nonces]


def test_a_nonce_goes_to_the_pacer_at_once_in_no_bucket():
    """With buckets built ahead, the nonce goes to the pacer in a frame of
    its own, stamped with the pacer's next bucket and slot 0: it takes no
    bucket and no slot, and the next message's IDs go on from the buckets
    built. The pacer's report that it left gives its bucket."""
    d, w, sync = _dispatcher_on_writes()
    sync(4)
    d.send([bytes([i]) for i in range(10)], KC)
    assert [(n, len(r)) for n, r in w.buckets] == [(6, 4), (7, 4), (8, 2)]
    sent = d.nonce(b"n" * 16)
    (raw,) = w.nonces
    pkt = P.parse(raw)
    assert isinstance(pkt, P.Nonce) and pkt.nonce == b"n" * 16 and pkt.id == P.Id(P.INBOUND, 5, 0)
    assert len(w.buckets) == 3 and d.builder._next == 9 and sent.left is None
    assert d.send([b"x"], KC).ids == [P.Id(P.INBOUND, 8, 2)]               # IDs go on as if no nonce had gone
    d._on_frame(b"D", _ids_body(b"D", [pkt.id]))                           # a drop report of that ID: not the nonce's
    assert sent.left is None and len(w.nonces) == 1                        # business (no drop, no retry)
    d._on_frame(b"N", _ids_body(b"N", [pkt.id]))
    assert sent.left == 5


def test_the_nonce_timeout_says_whether_the_nonce_left():
    """No certificate in time: the error tells a nonce that left and was not
    echoed from one the pacer never reported sent."""
    from ilstack.crypto import PairKeys
    from ilstack.frontend import Frontend, NoEcho

    async def main():
        d, w, sync = _dispatcher_on_writes()
        sync(4)
        fe = Frontend(d.params, d, PairKeys(MASTER), d.log, FORMAT)
        for leaves in (True, False):
            call = asyncio.create_task(fe.nonce(bytes([leaves]) * 16, timeout=0.3))
            await asyncio.sleep(0.05)
            if leaves:
                d._on_frame(b"N", _ids_body(b"N", [_nonce_ids(w)[-1]]))
            with pytest.raises(NoEcho) as e:
                await call
            if leaves:
                assert str(e.value) == f"no certificate echoed the nonce in time (it left in bucket {_nonce_ids(w)[-1].bucket})"
            else:
                assert str(e.value) == "the nonce never left the sender: none reported sent"
            assert isinstance(e.value, asyncio.TimeoutError)
        assert len(w.nonces) == 2                                          # one frame a nonce, nothing goes again
    run(main())


def test_the_verifier_nonce_504_carries_the_reason():
    import httpx
    from ilstack.api import create_app
    from ilstack.frontend import NoEcho
    from ilstack.tokenizers import MockTokenizer

    class Silent:
        params, fmt = P.Params(bkt_num=10, bucket_ms=10), FORMAT

        async def nonce(self, nonce, timeout=None):
            raise NoEcho("the nonce never left the sender: none reported sent")

    async def main():
        app = create_app(Silent(), MockTokenizer(), "m")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/verifier/nonce", json={"nonce": "00" * 16})
        assert r.status_code == 504 and r.json()["detail"] == "the nonce never left the sender: none reported sent"
    run(main())


def test_pacer_events_reach_the_log_and_the_counters(caplog):
    d, _, _ = _dispatcher_on_writes()
    with caplog.at_level(logging.WARNING, logger="ilstack.dispatcher"):
        d._on_frame(b"C", json.dumps({"pace_us": 0.0, "events": [{"what": "late start", "bucket": 7, "us": 120},
                                                                  {"what": "drop", "bucket": 8, "slot": 3, "n": 2}],
                                      "event_counts": {"late start": 1, "drop": 1}}).encode())
        d._on_frame(b"C", json.dumps({"pace_us": 0.0}).encode())
    assert d.stats.pacer_events == 2 and "events" not in d.clock_stats() and "event_counts" not in d.clock_stats()
    assert d.stats.pacer_events_by_kind == {"late start": 1, "drop": 1}
    msgs = [r.getMessage() for r in caplog.records if r.name == "ilstack.dispatcher"]
    assert len(msgs) == 1 and msgs[0].startswith("pacer: ") and '"late start"' in msgs[0] and '"drop"' in msgs[0]


def test_the_pacers_counts_per_kind_survive_more_events_than_it_lists(monkeypatch):
    """Buckets handed to the pacer after they are over: each is dropped as a
    late bucket, more of them than the pacer lists in detail between two
    statistics. The count per kind keeps them all, and the dispatcher adds
    the counts up."""
    from ilstack import pacer
    monkeypatch.setattr(pacer, "pin", lambda core, realtime=True: "not pinned (a test thread)")
    L, n = 0.005, 100
    params = P.Params(num_slot=8, bkt_num=20, bucket_ms=L * 1000)
    il = socket.socket()
    il.bind(("127.0.0.1", 0))
    il.listen()
    il.settimeout(10)
    main, child = socket.socketpair()
    th = threading.Thread(target=run_pacer, args=(child, "127.0.0.1", il.getsockname()[1], params, P.INBOUND, None),
                          kwargs={"max_delay": 0.5}, daemon=True)
    th.start()
    framer, frames = Framer(), []

    def read_until(done) -> None:
        main.settimeout(10)
        until = time.monotonic() + 10
        while not done() and time.monotonic() < until:
            frames.extend((k, bytes(b)) for k, b in framer.feed(main.recv(1 << 16)))

    def stats():
        return [json.loads(b) for k, b in frames if k == b"C"]

    def counted():
        return sum(st.get("event_counts", {}).get("late bucket", 0) for st in stats())
    link = None
    try:
        link, _ = il.accept()
        link.sendall(P.Sync(P.INBOUND, 0).pack())
        read_until(lambda: any(k == b"Y" for k, _ in frames))
        time.sleep((n + 20) * L)                                           # buckets 1..n are over
        main.sendall(b"".join(encode_bucket(b, [P.Traffic(P.Id(P.INBOUND, b, 0), P.Id(P.INBOUND, b, 0), KC, b"").pack()])
                              for b in range(1, n + 1)))
        read_until(lambda: counted() >= n)
        listed = [e for st in stats() for e in st.get("events", []) if e["what"] == "late bucket"]
        assert counted() == n and len(listed) < n                          # the list overflowed, the counts did not
        assert listed and all(set(e) == {"what", "bucket", "n", "us"} and 1 <= e["bucket"] <= n and e["n"] == 1
                              and e["us"] > 0 for e in listed)             # each dropped at its transmit instant, past it
        assert not any(st.get("event_counts", {}).get("late addition") for st in stats())   # queued, none an addition
        d, _, _ = _dispatcher_on_writes()
        for st in stats():
            d._on_frame(b"C", json.dumps(st).encode())
        assert d.stats.pacer_events_by_kind["late bucket"] == n
        assert d.stats.pacer_events == sum(d.stats.pacer_events_by_kind.values())
    finally:
        if link is not None:
            link.close()                                                   # the interlock closes the wire: the pacer returns
        main.close()
        il.close()
        th.join(5)
    assert not th.is_alive()


def test_a_pacer_that_exits_is_noticed(caplog):
    async def main():
        conns = []                                                         # the interlock: takes the link, says nothing
        server = await asyncio.start_server(lambda r, w: conns.append(w), "127.0.0.1", 0)
        d = ProcessDispatcher(P.Params(bucket_ms=10), ("127.0.0.1", server.sockets[0].getsockname()[1]), MemoryLog(),
                              P.INBOUND)
        await d.start()
        try:
            await asyncio.sleep(0.5)
            assert not d.pacer_gone.is_set()
            d._proc.kill()
            await asyncio.wait_for(d.pacer_gone.wait(), 10)
        finally:
            await d.stop()
            server.close()
    with caplog.at_level(logging.ERROR, logger="ilstack.dispatcher"):
        run(main(), timeout=30)
    assert any("the pacer process is gone (exit code -9)" in r.getMessage() for r in caplog.records)


def test_requests_fail_at_once_when_the_pacer_is_gone():
    """A waiting request fails without its timeout and retry, and a new one
    fails at once."""
    from ilstack.crypto import PairKeys
    from ilstack.frontend import Frontend, PacerGone
    async def main():
        conns = []                                                         # the interlock: takes the link, says nothing
        server = await asyncio.start_server(lambda r, w: conns.append(w), "127.0.0.1", 0)
        params, store = P.Params(bucket_ms=10), MemoryLog()
        d = ProcessDispatcher(params, ("127.0.0.1", server.sockets[0].getsockname()[1]), store, P.INBOUND)
        fe = Frontend(params, d, PairKeys(MASTER), store, FORMAT, timeout=60.0, retries=1)
        await fe.start()
        try:
            waiting = asyncio.create_task(fe.complete(prompt([5, 6, 7])))
            await asyncio.sleep(0.5)
            assert not waiting.done()
            d._proc.kill()
            t0 = time.monotonic()
            with pytest.raises(PacerGone, match="the pacer process is gone"):
                await asyncio.wait_for(waiting, 5)
            assert time.monotonic() - t0 < 1.5
            with pytest.raises(PacerGone):
                await asyncio.wait_for(fe.complete(prompt([5])), 0.1)
            assert fe.stats.retries == 0 and fe.stats.timeouts == 0 and fe.stats.failures == 2
        finally:
            await fe.stop()
            server.close()
    run(main(), timeout=30)


def test_a_stop_lets_the_pacer_write_out_its_trace(tmp_path, monkeypatch):
    """The trace to a file is buffered: a stop closes the pipe and lets the
    pacer leave by itself, so the last packet's line is in the file."""
    monkeypatch.setenv("ILSTACK_TRACE", str(tmp_path / "trace"))
    seen = {}

    async def main():
        params = P.Params(num_slot=8, bkt_num=20, bucket_ms=10)
        fe_port = await TcpServerWire.listen("127.0.0.1", 0)
        co_port = await TcpServerWire.listen("127.0.0.1", 0)
        il = SoftwareInterlock(params, fe_port, co_port, MAC, RealTicker(params.bucket_ms))
        await il.start()
        fe = ProcessDispatcher(params, ("127.0.0.1", fe_port.port), MemoryLog(), P.INBOUND)
        await fe.start()
        try:
            await pacer_locked(fe)
            sent = fe.send([bytes([i]) * 4 for i in range(3)], KC)
            for _ in range(100):
                if il.counters[P.INBOUND].accepted >= 4:
                    break
                await asyncio.sleep(0.05)
            assert il.counters[P.INBOUND].accepted >= 4 and fe.stats.lost == 0
        finally:
            await fe.stop()
            await il.stop()
        seen.update(last=sent.last, pid=fe._proc.pid, exitcode=fe._proc.exitcode)
    run(main(), timeout=30)
    assert seen["exitcode"] == 0                                          # it left by itself, not terminated
    assert f"TRACE send {seen['last'].pack()} " in (tmp_path / f"trace.{seen['pid']}").read_text()


def _closing_interlock() -> socket.socket:
    """A TCP interlock that closes every link it takes: the pacer then exits."""
    sk = socket.socket()
    sk.bind(("127.0.0.1", 0))
    sk.listen()

    def serve():
        while True:
            try:
                c, _ = sk.accept()
            except OSError:
                return
            c.close()
    threading.Thread(target=serve, daemon=True).start()
    return sk


@pytest.mark.parametrize("cmd", ["compute", "frontend"])
def test_a_node_whose_pacer_exits_stops_with_an_error(cmd, tmp_path):
    from ilstack import cli
    sk = _closing_interlock()
    try:
        cli.main(["keygen", str(tmp_path)])
        extra = ["--http", "127.0.0.1:0"] if cmd == "frontend" else []
        with pytest.raises(SystemExit) as e:
            cli.main([cmd, "--keys", str(tmp_path), "--interlock", f"127.0.0.1:{sk.getsockname()[1]}", "--core", "none",
                      *extra])
        assert "the pacer process exited" in str(e.value.code)        # a message: exit status 1
    finally:
        sk.close()


@pytest.mark.parametrize("cmd", [["frontend", "--interlock", "127.0.0.1:1"], ["compute", "--interlock", "127.0.0.1:1"],
                                 ["timing-send"]])
def test_a_target_at_the_guard_is_refused_at_start_up(cmd):
    """At a target at or past the line the pacer cuts a bucket at, no packet
    would ever leave: refused before anything starts, the limit named."""
    from ilstack import cli
    from ilstack.clock import GUARD
    for target in (1 - GUARD, 1.0):
        with pytest.raises(SystemExit) as e:
            cli.main(cmd + ["--target", repr(target)])
        assert str(e.value.code).startswith(f"--target must be below {1 - GUARD:g}: the pacer cuts a bucket at")
    cli._check_target(1 - GUARD - 1e-6)                                # just below it: accepted


def test_the_nodes_lead_by_five_buckets_unless_told_and_timing_send_by_one(monkeypatch):
    """compute and frontend build at least five buckets ahead without
    `--ahead`: their main process is no real-time one, and a lead of one
    bucket cannot ride out a stall of a few. timing-send keeps its own
    default of one, so that its recorded measurements keep their meaning."""
    from ilstack import cli
    got = {}

    async def took(a):
        got[a.cmd] = a.ahead
    for name in ("compute", "frontend", "timing_send"):
        monkeypatch.setattr(cli, name, took)
    for cmd in (["compute", "--interlock", "127.0.0.1:1"], ["frontend", "--interlock", "127.0.0.1:1"], ["timing-send"]):
        cli.main(cmd)
    assert got == {"compute": 5, "frontend": 5, "timing-send": 1}


def test_a_link_whose_port_refuses_at_first_is_waited_for_with_one_line(caplog):
    """The pacer's TCP link: the first try that fails says what it waits for,
    the tries after it say nothing, and the link opens once the port takes
    it."""
    from ilstack import links
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()                                                       # nothing there: refused
    sk = socket.socket()
    sk.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)

    def listen_later():
        time.sleep(0.3)
        sk.bind(("127.0.0.1", port))
        sk.listen()
    threading.Thread(target=listen_later, daemon=True).start()
    try:
        with caplog.at_level(logging.WARNING, logger="ilstack.links"):
            link = links._connect("127.0.0.1", port, retries=100, delay=0.05)
        link.close()
    finally:
        sk.close()
    msgs = [r.getMessage() for r in caplog.records if r.name == "ilstack.links"]
    assert len(msgs) == 1 and msgs[0].startswith(f"no link to 127.0.0.1:{port} yet (") and msgs[0].endswith(
        "): waiting for it to take the connection, a try every 0.05 s for up to 5 s"), msgs


def test_timing_send_refuses_more_packets_per_bucket_than_it_has_slots():
    """Refused before anything starts, in one line: the pacer would send
    fewer packets per bucket than asked. Without --slots, or with as many as
    there are, it goes on (here to a stub address it cannot read)."""
    from ilstack import cli
    with pytest.raises(SystemExit) as e:
        cli.main(["timing-send", "--num-slot", "64", "--slots", "65"])
    assert e.value.code == "--slots must be at most --num-slot (64): a bucket has no more slots"
    for slots in ([], ["--slots", "64"]):
        with pytest.raises(ValueError, match="invalid literal for int"):
            cli.main(["timing-send", "--num-slot", "64", *slots, "--stub", "127.0.0.1:no-port"])


@pytest.mark.parametrize("cmd,sig", [("frontend", signal.SIGTERM), ("frontend", signal.SIGINT), ("compute", signal.SIGTERM)])
def test_a_node_stopped_by_a_signal_shuts_down_and_exits_0(cmd, sig, tmp_path):
    """TERM or INT (Ctrl+C), sent to the node's whole process group, which
    reaches its pacer too: the node runs its own shutdown to the end, logs
    its statistics line for the time since the last one (here: since the
    start, shorter than a period) and exits with status 0, and its pacer
    leaves when the main process closes the pipe, its trace written out (the
    frontend has sent a nonce, so its pacer's trace has lines to lose)."""
    from ilstack import cli
    params = P.Params(num_slot=8, bkt_num=20, bucket_ms=10)
    cli.main(["keygen", str(tmp_path)])
    out = {}

    def post_nonce(url: str) -> int:
        req = urllib.request.Request(url + "/verifier/nonce", data=json.dumps({"nonce": "00" * 16}).encode(),
                                     headers={"Authorization": "Bearer k", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return r.status
        except urllib.error.HTTPError as e:                              # no certificate echoed it in time: 504
            return e.code

    async def main():
        fe_port = await TcpServerWire.listen("127.0.0.1", 0)
        co_port = await TcpServerWire.listen("127.0.0.1", 0)
        il = SoftwareInterlock(params, fe_port, co_port, MAC, RealTicker(params.bucket_ms))
        await il.start()
        port = out["port"] = (fe_port if cmd == "frontend" else co_port).port
        extra = ["--http", "127.0.0.1:0", "--api-keys", "k"] if cmd == "frontend" else []
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "ilstack.cli", cmd, "--keys", str(tmp_path), "--interlock", f"127.0.0.1:{port}",
            "--core", "none", "--num-slot", "8", "--bkt-num", "20", "--bucket-ms", "10", *extra,
            stderr=asyncio.subprocess.PIPE, cwd=Path(__file__).resolve().parents[1],
            env={**os.environ, "ILSTACK_TRACE": str(tmp_path / "trace")}, start_new_session=True)
        lines = []
        try:
            while not any(s in lines[-1:][0] for s in ("Uvicorn running on", "compute: mock engine") if lines):
                line = (await asyncio.wait_for(proc.stderr.readline(), 30)).decode()
                assert line, "".join(lines)
                lines.append(line)
            if cmd == "frontend":
                url = lines[-1].split("Uvicorn running on ")[1].split()[0]
                out["nonce"] = await asyncio.get_running_loop().run_in_executor(None, post_nonce, url)
            os.killpg(proc.pid, sig)
            rest = await asyncio.wait_for(proc.stderr.read(), 30)
            out["code"] = await proc.wait()
            out["log"] = "".join(lines) + rest.decode()
        finally:
            if proc.returncode is None:
                os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
            await il.stop()
    run(main(), timeout=60)
    log = out["log"]
    assert out["code"] == 0, log
    assert f"{cmd}: {sig.name}, stopping" in log and f"{cmd}: stopped" in log, log
    assert "the pacer process is gone" not in log and "Traceback" not in log, log
    if cmd == "frontend":                                               # its nonce went: the link was up
        assert f"pacer: link to 127.0.0.1:{out['port']} up (" in log, log
    stats = [i for i, line in enumerate(log.splitlines()) if f" {cmd} {{'" in line and " dispatcher {'" in line]
    assert len(stats) == 1, log                                         # the last one, between the two
    assert log.index(f"{cmd}: {sig.name}, stopping") < log.index(log.splitlines()[stats[0]]) < log.index(f"{cmd}: stopped")
    traces = list(tmp_path.glob("trace.*"))
    assert len(traces) == 1, traces
    if cmd == "frontend":
        assert out["nonce"] in (200, 504) and "TRACE nonce " in traces[0].read_text()


def test_a_pacer_whose_main_process_resets_the_pipe_leaves_quietly():
    """A main process that dies with the pacer's frames unread resets the
    pipe rather than closing it (AF_UNIX on Linux; a socketpair on macOS
    closes). The pacer takes a reset as the main process gone, the same as
    an end of file, and leaves with exit code 0. A TCP pipe, which the test
    resets, stands in for the socketpair: that resets on every OS."""
    params = P.Params(num_slot=8, bkt_num=20, bucket_ms=10)
    il = socket.socket()                                               # the interlock: takes the link, says nothing
    il.bind(("127.0.0.1", 0))
    il.listen()
    ls = socket.socket()
    ls.bind(("127.0.0.1", 0))
    ls.listen()
    child = socket.create_connection(ls.getsockname())
    main, _ = ls.accept()
    ls.close()
    proc = mp.get_context("spawn").Process(target=run_pacer, args=(child, "127.0.0.1", il.getsockname()[1], params,
                                                                    P.INBOUND, None), daemon=True)
    proc.start()
    child.close()
    try:
        main.settimeout(10)
        assert main.recv(1)                                            # the pacer is up; the rest of its frames stay unread
        main.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        main.close()                                                   # no linger: a reset
        proc.join(10)
        assert proc.exitcode == 0
    finally:
        il.close()
        if proc.is_alive():
            proc.kill()


def test_a_reset_from_the_pacer_is_the_pacer_gone(caplog):
    """The mirror case: a pacer that dies with frames of the main process
    unread resets the pipe (Linux). The dispatcher takes that as the pacer
    gone, the same as an end of file, and the node stops. A reader that
    raises the reset stands in for the pipe, as a socketpair on macOS
    closes instead."""
    class Resetting:
        async def read(self, n):
            raise ConnectionResetError(errno.ECONNRESET, os.strerror(errno.ECONNRESET))

    async def main():
        d = ProcessDispatcher(P.Params(bucket_ms=10), ("127.0.0.1", 9), MemoryLog(), P.INBOUND)
        d._reader = Resetting()
        await asyncio.wait_for(d._receiver(), 5)
        assert d.pacer_gone.is_set()
    with caplog.at_level(logging.ERROR, logger="ilstack.dispatcher"):
        run(main(), timeout=10)
    assert any("the pacer process is gone" in r.getMessage() for r in caplog.records)


def test_a_read_of_several_syncs_builds_once_on_the_newest_relay():
    """A message waits for the pacer's first relay. One read brings more
    syncs than the receiver applies between two yields: the message is
    built once, after all of them, on the newest relay."""
    class OneRead:
        def __init__(self, data):
            self.data = [data, b""]                                        # then the end: the pacer gone

        async def read(self, n):
            return self.data.pop(0)

    async def main():
        d, w, _ = _dispatcher_on_writes()
        sent = d.send([b"a", b"b"], KC)
        assert sent.ids == []                                              # no relay yet
        now = time.monotonic()
        d._reader = OneRead(b"".join(frame(b"Y", P.Sync(P.INBOUND, b).pack() + struct.pack("!Id", b + 1, now + 0.5))
                                     for b in range(4, 44)))
        await asyncio.wait_for(d._receiver(), 5)
        assert d._current == 44 and [(n, len(r)) for n, r in w.buckets] == [(45, 2)]   # the pick of the last relay
    run(main(), timeout=10)


class OpenUntil:
    """A clock whose bucket takes packets sent before `end`."""
    def __init__(self, end):
        self.end = end

    def open(self, bucket, at=None):
        return at < self.end


def test_a_burst_sends_only_what_lands_inside_the_bucket():
    wire = 12.3e-6                                                  # a full packet at 1 Gb/s
    assert fitting(OpenUntil(1.0), 0, 0.5, 40, wire) == 40          # room for all
    assert fitting(OpenUntil(1.0), 0, 1.0 - 10.5 * wire, 40, wire) == 11   # a late start: the first 11
    assert fitting(OpenUntil(1.0), 0, 1.0, 40, wire) == 0           # nothing left
    assert fitting(OpenUntil(1.0), 0, 0.99, 40, 0.0) == 40          # no wire time known: all or nothing
    assert fitting(OpenUntil(1.0), 0, 0.99, 0, wire) == 0


def test_the_slot_count_and_the_pacers_cut_use_the_same_line():
    """`slots_that_fit` plans up to the line the pacer cuts at (the bucket's
    end less the guard): a bucket of that many packets that starts at the
    landing point goes whole, and loses its last packet when it starts two
    wire times late."""
    from ilstack.clock import GUARD, SyncClock
    from ilstack.dispatcher import LANDING, slots_that_fit, wire_us
    L, wire = 1e-3, wire_us(1000) * 1e-6
    n = slots_that_fit(P.Params(bucket_ms=1), packet_us=5)
    assert n == int((1 - GUARD - LANDING) * L / wire)                       # the wire bounds it
    c = SyncClock(bucket_ms=1)
    c.on_sync(P.Sync(P.INBOUND, 9))
    start = c._origin + (10 + LANDING) * L                                  # bucket 10, at the landing point
    assert fitting(c, 10, start, n, wire) == n                              # on time: the whole bucket goes
    assert fitting(c, 10, start + 2 * wire, n, wire) == n - 1               # later: the last one would land in the guard


@pytest.mark.parametrize("paced", [False, True])
def test_a_late_bucket_is_cut_at_the_guard(paced):
    """Buckets handed to the pacer process after their transmit instant: one
    that starts a little late goes whole, a later one loses its tail (dropped
    and reported), one that starts in the guard is dropped whole. A packet
    leaves a wire time after the one before it and goes only if it would
    land before the bucket's end less the guard; what goes is no suspect,
    however close to that line it is due to land (each send returns long
    before its bucket closes). As one burst or paced at the wire time."""
    from ilstack.clock import GUARD
    from ilstack.links import WIRE_BYTES
    L, wire, n, target = 0.4, 0.04, 4, 0.25                    # 400 ms buckets; a packet takes 0.1 of one on the wire
    params = P.Params(num_slot=8, bkt_num=20, bucket_ms=L * 1000)
    il = socket.socket()
    il.bind(("127.0.0.1", 0))
    il.listen()
    il.settimeout(30)
    main, child = socket.socketpair()
    proc = mp.get_context("spawn").Process(target=run_pacer, args=(child, "127.0.0.1", il.getsockname()[1], params, P.INBOUND,
                                                                    None), kwargs={"target": target, "link_mbps": WIRE_BYTES * 8 / (wire * 1e6),
                                                                                   "paced": paced},
                                           daemon=True)
    proc.start()
    child.close()
    framer, frames = Framer(), []

    def read(until: float) -> None:
        main.settimeout(max(0.01, until - time.monotonic()))
        try:
            data = main.recv(1 << 16)
        except socket.timeout:
            return
        frames.extend((k, bytes(b)) for k, b in framer.feed(data))

    def wait_until(t: float) -> None:
        while t - time.monotonic() > 0.002:
            time.sleep(t - time.monotonic() - 0.002)
        while time.monotonic() < t:
            pass

    def relay(n: int) -> tuple[int, float]:
        """The n-th relayed sync's next bucket and its transmit instant."""
        until = time.monotonic() + 10
        while len(ys := [b for k, b in frames if k == b"Y"]) < n and time.monotonic() < until:
            read(until)
        return struct.unpack("!Id", ys[n - 1][-12:])

    link = None
    try:
        link, _ = il.accept()
        link.settimeout(1)
        link.sendall(P.Sync(P.INBOUND, 0).pack())                # bucket 0 closed: 1 starts now, as far as the pacer knows
        start1 = relay(1)[1] - target * L                        # bucket 1's transmit instant, less the target: its start
        # first the lock, without which only a bucket's first packet goes: a packet in bucket 1, checked at the target
        first = P.Id(P.INBOUND, 1, 0)
        main.sendall(encode_bucket(1, [P.Traffic(first, first, KC, b"").pack()]))
        got, pf = [], PacketFramer()
        while not got:
            got += [id_of(r) for r in pf.feed(link.recv(1 << 16))]
        wait_until(start1 + L)
        link.sendall(P.Sync(P.INBOUND, 1, 0, round(target * L / 1e-6)).pack())
        nb, instant = relay(2)
        start1 = instant - (nb - 1 + target) * L                 # the same start, from the lock
        line = 1 - GUARD                                         # where the pacer cuts, of a bucket
        handed = {2: 0.35, 3: line - 0.25, 4: line + 0.005}      # bucket: how far into it it is handed over
        for b, x in handed.items():
            wait_until(start1 + (b - 1 + x) * L)
            main.sendall(encode_bucket(b, [P.Traffic(P.Id(P.INBOUND, b, s), P.Id(P.INBOUND, b, s), KC, b"").pack()
                                          for s in range(n)]))
        events = []
        until = time.monotonic() + 10
        while time.monotonic() < until and len([e for e in events if e["what"] == "late start"]) < 3:
            read(until)
            events = [e for k, b in frames if k == b"C" for e in json.loads(b).get("events", [])]
        starts = {e["bucket"]: target + e["us"] * 1e-6 / L for e in events if e["what"] == "late start"}
        assert 0.35 <= starts[2] < 0.45 and handed[3] - 0.05 <= starts[3] < handed[3] + 0.05 and line <= starts[4] < 1, starts
        # 2 starts 0.35 in: 0.35 .. 0.65, whole; 3 starts 0.25 before the line: three go, the fourth would land
        # 0.05 past it; 4 starts in the guard: nothing goes
        dropped = [i for k, b in frames if k == b"D" for i in decode_ids(b)]
        assert dropped == [P.Id(P.INBOUND, 3, 3)] + [P.Id(P.INBOUND, 4, s) for s in range(n)]
        drops = [(e["bucket"], e["slot"], e["n"]) for e in events if e["what"] == "drop"]
        assert drops == [(3, 3, 1), (4, 0, n)]                                              # and reported
        # what went is no suspect, 3's third packet (due 0.05 before the line) included
        assert not [i for k, b in frames if k == b"S" for i in decode_ids(b)]
        assert not [e for e in events if e["what"] == "suspect"]
        while len(got) < 8:
            got += [id_of(r) for r in pf.feed(link.recv(1 << 16))]
        assert got == [first] + [P.Id(P.INBOUND, 2, s) for s in range(n)] + [P.Id(P.INBOUND, 3, s) for s in range(3)]
    finally:
        if link is not None:
            link.close()                                             # the interlock closes the wire: the pacer exits
        main.close()
        il.close()
        proc.join(5)
        if proc.is_alive():
            proc.terminate()


def test_a_cut_burst_does_not_move_the_sweep(monkeypatch):
    """A burst the pacer cuts whole (a stall between its checks and the send)
    never left: the sync that shows its bucket empty is no miss of the
    clock's current try, and the assumed round trip stays. A packet that did
    leave and is missing from its sync steps it. The pacer runs in a thread
    here, so that the test can stall the cut and look at the clock."""
    from ilstack import pacer
    from ilstack.clock import SWEEP_STEP, SyncClock
    clocks, cut = [], {}
    real_fitting = pacer.fitting

    def stalled(clock, bucket, start, n, wire):                       # the first burst stalls past its line
        if not cut:
            cut[bucket] = n
            return 0
        return real_fitting(clock, bucket, start, n, wire)

    def capture(*args, **kwargs):
        clocks.append(SyncClock(*args, **kwargs))
        return clocks[-1]
    monkeypatch.setattr(pacer, "fitting", stalled)
    monkeypatch.setattr(pacer, "SyncClock", capture)
    monkeypatch.setattr(pacer, "pin", lambda core, realtime=True: "not pinned (a test thread)")
    L = 0.05
    params = P.Params(num_slot=8, bkt_num=20, bucket_ms=L * 1000)
    il = socket.socket()
    il.bind(("127.0.0.1", 0))
    il.listen()
    il.settimeout(10)
    main, child = socket.socketpair()
    th = threading.Thread(target=run_pacer, args=(child, "127.0.0.1", il.getsockname()[1], params, P.INBOUND, None),
                          kwargs={"max_delay": 0.5}, daemon=True)
    th.start()
    framer, frames, seen = Framer(), [], [0]

    def next_frame(kind: bytes) -> bytes:
        main.settimeout(10)
        while True:
            for i in range(seen[0], len(frames)):
                if frames[i][0] == kind:
                    seen[0] = i + 1
                    return frames[i][1]
            seen[0] = len(frames)
            frames.extend((k, bytes(b)) for k, b in framer.feed(main.recv(1 << 16)))

    link = None
    try:
        link, _ = il.accept()
        link.settimeout(10)
        link.sendall(P.Sync(P.INBOUND, 0).pack())
        y = next_frame(b"Y")
        clock, pf = clocks[0], PacketFramer()
        assert clock.stats()["assumed_delay_ms"] == 0
        for leaves in (False, True):
            b = struct.unpack("!Id", y[-12:])[0] + 1                  # a bucket well ahead: one packet, unlocked
            i = P.Id(P.INBOUND, b, 0)
            main.sendall(encode_bucket(b, [P.Traffic(i, i, KC, b"").pack()]))
            if leaves:
                got = []
                while not got:
                    got = [id_of(r) for r in pf.feed(link.recv(1 << 16))]
                assert got == [i]
            else:
                assert decode_ids(next_frame(b"D")) == [i] and cut == {b: 1}   # cut whole, reported dropped
            link.sendall(P.Sync(P.INBOUND, b).pack())                  # nothing was accepted in it
            y = next_frame(b"Y")
            assert clock.stats()["assumed_delay_ms"] == (round(SWEEP_STEP * L * 1e3, 3) if leaves else 0), leaves
    finally:
        if link is not None:
            link.close()                                               # the interlock closes the wire: the pacer returns
        main.close()
        il.close()
        th.join(5)
    assert not th.is_alive()


@pytest.mark.parametrize("paced", [False, True])
def test_an_unlocked_pacer_sends_only_a_buckets_first_packet(monkeypatch, paced):
    """Without a lock the pacer sends a bucket's first packet, the sweep's
    try, and reports the rest dropped ('D'), with one event for the bucket.
    Once the try's sync brings the lock, a bucket goes whole. As one burst or
    paced. The pacer runs in a thread here, so that the test can look at the
    clock."""
    from ilstack import pacer
    from ilstack.clock import SyncClock
    clocks = []

    def capture(*args, **kwargs):
        clocks.append(SyncClock(*args, **kwargs))
        return clocks[-1]
    monkeypatch.setattr(pacer, "SyncClock", capture)
    monkeypatch.setattr(pacer, "pin", lambda core, realtime=True: "not pinned (a test thread)")
    L, n, target = 0.05, 3, 0.25
    params = P.Params(num_slot=8, bkt_num=20, bucket_ms=L * 1000)
    il = socket.socket()
    il.bind(("127.0.0.1", 0))
    il.listen()
    il.settimeout(10)
    main, child = socket.socketpair()
    th = threading.Thread(target=run_pacer, args=(child, "127.0.0.1", il.getsockname()[1], params, P.INBOUND, None),
                          kwargs={"target": target, "link_mbps": 1000.0, "paced": paced}, daemon=True)
    th.start()
    framer, frames, seen = Framer(), [], [0]

    def next_frame(kind: bytes) -> bytes:
        main.settimeout(10)
        while True:
            for i in range(seen[0], len(frames)):
                if frames[i][0] == kind:
                    seen[0] = i + 1
                    return frames[i][1]
            seen[0] = len(frames)
            frames.extend((k, bytes(b)) for k, b in framer.feed(main.recv(1 << 16)))

    def ids(b: int) -> list[P.Id]:
        return [P.Id(P.INBOUND, b, s) for s in range(n)]

    def hand(b: int) -> None:
        main.sendall(encode_bucket(b, [P.Traffic(i, i, KC, b"").pack() for i in ids(b)]))

    link = None
    try:
        link, _ = il.accept()
        link.sendall(P.Sync(P.INBOUND, 0).pack())
        b = struct.unpack("!Id", next_frame(b"Y")[-12:])[0] + 1        # a bucket well ahead
        hand(b)
        assert decode_ids(next_frame(b"D")) == ids(b)[1:]              # all but the try: dropped
        got, pf = [], PacketFramer()
        link.settimeout(0.2)
        try:
            while True:
                got += [id_of(r) for r in pf.feed(link.recv(1 << 16))]
        except socket.timeout:
            pass
        assert got == ids(b)[:1] and not clocks[0].locked               # only the try left
        events = []
        while not any(e["what"] == "no lock" for e in events):         # the statistics come once a second
            events += json.loads(next_frame(b"C")).get("events", [])
        assert [e for e in events if e["what"] in ("no lock", "drop")] == [{"what": "no lock", "bucket": b, "n": n - 1}]
        link.sendall(P.Sync(P.INBOUND, b, 0, round(target * L / 1e-6)).pack())   # the try was accepted: the lock
        b = struct.unpack("!Id", next_frame(b"Y")[-12:])[0] + 1
        assert clocks[0].locked
        hand(b)
        link.settimeout(10)
        got = []
        while len(got) < n:
            got += [id_of(r) for r in pf.feed(link.recv(1 << 16))]
        assert got == ids(b)                                           # the whole bucket
    finally:
        if link is not None:
            link.close()                                               # the interlock closes the wire: the pacer returns
        main.close()
        il.close()
        th.join(5)
    assert not th.is_alive()


def test_an_addition_leaves_with_its_bucket_and_one_too_late_is_dropped(monkeypatch):
    """A 'B' frame of the same number as the last bucket queued adds its
    packets to that bucket, which leaves as one: without a lock they are
    the rest of the bucket after the try, dropped ('D') with one event for
    the bucket; under the lock they go with it. An addition whose bucket has
    left already is dropped whole ('D') and reported as a late addition."""
    from ilstack import pacer
    from ilstack.clock import SyncClock
    clocks = []

    def capture(*args, **kwargs):
        clocks.append(SyncClock(*args, **kwargs))
        return clocks[-1]
    monkeypatch.setattr(pacer, "SyncClock", capture)
    monkeypatch.setattr(pacer, "pin", lambda core, realtime=True: "not pinned (a test thread)")
    L, target = 0.05, 0.25
    params = P.Params(num_slot=8, bkt_num=20, bucket_ms=L * 1000)
    il = socket.socket()
    il.bind(("127.0.0.1", 0))
    il.listen()
    il.settimeout(10)
    main, child = socket.socketpair()
    th = threading.Thread(target=run_pacer, args=(child, "127.0.0.1", il.getsockname()[1], params, P.INBOUND, None),
                          kwargs={"target": target, "link_mbps": 1000.0}, daemon=True)
    th.start()
    framer, frames = Framer(), []

    def next_frame(kind: bytes) -> bytes:
        main.settimeout(10)
        while not any(k == kind for k, _ in frames):
            frames.extend((k, bytes(b)) for k, b in framer.feed(main.recv(1 << 16)))
        i = next(i for i, (k, _) in enumerate(frames) if k == kind)
        return frames.pop(i)[1]

    def ids(b: int, slots) -> list[P.Id]:
        return [P.Id(P.INBOUND, b, s) for s in slots]

    def hand(b: int, slots) -> None:
        main.sendall(encode_bucket(b, [P.Traffic(i, i, KC, b"").pack() for i in ids(b, slots)]))

    link = None
    try:
        link, _ = il.accept()
        link.sendall(P.Sync(P.INBOUND, 0).pack())
        b = struct.unpack("!Id", next_frame(b"Y")[-12:])[0] + 1        # a bucket well ahead
        hand(b, [0])
        hand(b, [1, 2])                                                # an addition to it
        assert decode_ids(next_frame(b"D")) == ids(b, [1, 2])          # all but the try: dropped
        got, pf = [], PacketFramer()
        link.settimeout(0.2)
        try:
            while True:
                got += [id_of(r) for r in pf.feed(link.recv(1 << 16))]
        except socket.timeout:
            pass
        assert got == ids(b, [0]) and not clocks[0].locked             # only the try left: one bucket, not two
        hand(b, [3])                                                   # an addition to a bucket that has left
        assert decode_ids(next_frame(b"D")) == ids(b, [3])
        events = []
        while not any(e["what"] == "late addition" for e in events):   # the statistics come once a second
            events += json.loads(next_frame(b"C")).get("events", [])
        assert [(e["what"], e["bucket"], e["n"]) for e in events
                if e["what"] in ("no lock", "late bucket", "late addition", "drop")] == [
            ("no lock", b, 2), ("late addition", b, 1)]                # not a late bucket: that is one queued too late
        late = next(e for e in events if e["what"] == "late addition")
        assert set(late) == {"what", "bucket", "n", "us"} and isinstance(late["us"], int)
        link.sendall(P.Sync(P.INBOUND, b, 0, round(target * L / 1e-6)).pack())   # the try was accepted: the lock
        b = struct.unpack("!Id", next_frame(b"Y")[-12:])[0] + 1
        assert clocks[0].locked
        hand(b, [0, 1])
        hand(b, [2])
        link.settimeout(10)
        got = []
        while len(got) < 3:
            got += [id_of(r) for r in pf.feed(link.recv(1 << 16))]
        assert got == ids(b, [0, 1, 2])                                # the bucket with its addition
        assert not any(k == b"D" for k, _ in frames)
    finally:
        if link is not None:
            link.close()                                               # the interlock closes the wire: the pacer returns
        main.close()
        il.close()
        th.join(5)
    assert not th.is_alive()


def test_a_nonce_is_no_try_of_the_sweep(monkeypatch):
    """A nonce packet from the main process ('O') goes to the link at once,
    in no bucket, and the pacer reports it as left ('N'). The interlock
    latches it and never names it a bucket's first slot, so it is no try of
    the unlocked clock's sweep: the sync of the bucket it was stamped with,
    showing nothing accepted, is no miss, and the assumed round trip stays.
    A traffic packet in the same place, missing from its sync, steps it."""
    from ilstack import pacer
    from ilstack.clock import SWEEP_STEP, SyncClock
    clocks = []

    def capture(*args, **kwargs):
        clocks.append(SyncClock(*args, **kwargs))
        return clocks[-1]
    monkeypatch.setattr(pacer, "SyncClock", capture)
    monkeypatch.setattr(pacer, "pin", lambda core, realtime=True: "not pinned (a test thread)")
    L = 0.05
    params = P.Params(num_slot=8, bkt_num=20, bucket_ms=L * 1000)
    il = socket.socket()
    il.bind(("127.0.0.1", 0))
    il.listen()
    il.settimeout(10)
    main, child = socket.socketpair()
    th = threading.Thread(target=run_pacer, args=(child, "127.0.0.1", il.getsockname()[1], params, P.INBOUND, None),
                          kwargs={"max_delay": 0.5}, daemon=True)
    th.start()
    framer, frames = Framer(), []

    def next_frame(kind: bytes) -> bytes:
        main.settimeout(10)
        while not any(k == kind for k, _ in frames):
            frames.extend((k, bytes(b)) for k, b in framer.feed(main.recv(1 << 16)))
        i = next(i for i, (k, _) in enumerate(frames) if k == kind)
        return frames.pop(i)[1]

    link = None
    try:
        link, _ = il.accept()
        link.settimeout(10)
        link.sendall(P.Sync(P.INBOUND, 0).pack())
        y = next_frame(b"Y")
        clock, pf = clocks[0], PacketFramer()
        for traffic in (False, True):
            b = struct.unpack("!Id", y[-12:])[0] + 1                  # a bucket well ahead, unlocked
            i = P.Id(P.INBOUND, b, 0)
            if traffic:
                main.sendall(encode_bucket(b, [P.Traffic(i, i, KC, b"").pack()]))
            else:
                main.sendall(frame(b"O", P.Nonce(i, b"n" * 16).pack()))
            got = []
            while not got:
                got = [id_of(r) for r in pf.feed(link.recv(1 << 16))]
            assert got == [i]
            link.sendall(P.Sync(P.INBOUND, b).pack())                  # no first slot: the interlock reports none for a nonce
            y = next_frame(b"Y")
            assert clock.stats()["assumed_delay_ms"] == (round(SWEEP_STEP * L * 1e3, 3) if traffic else 0), traffic
            assert [decode_ids(body) for k, body in frames if k == b"N"] == ([] if traffic else [[i]])
            frames.clear()
    finally:
        if link is not None:
            link.close()
        main.close()
        il.close()
        th.join(5)
    assert not th.is_alive()


def test_a_nonce_leaves_at_once_while_buckets_wait_ahead(monkeypatch):
    """Buckets built ahead wait for their transmit instants; a nonce handed
    over after them goes to the link at once, before them, and is reported
    as left before the first of them is due."""
    from ilstack import pacer
    monkeypatch.setattr(pacer, "pin", lambda core, realtime=True: "not pinned (a test thread)")
    L = 0.05
    params = P.Params(num_slot=8, bkt_num=20, bucket_ms=L * 1000)
    il = socket.socket()
    il.bind(("127.0.0.1", 0))
    il.listen()
    il.settimeout(10)
    main, child = socket.socketpair()
    th = threading.Thread(target=run_pacer, args=(child, "127.0.0.1", il.getsockname()[1], params, P.INBOUND, None),
                          kwargs={"max_delay": 0.5}, daemon=True)
    th.start()
    framer, frames = Framer(), []

    def next_frame(kind: bytes) -> bytes:
        main.settimeout(10)
        while not any(k == kind for k, _ in frames):
            frames.extend((k, bytes(b)) for k, b in framer.feed(main.recv(1 << 16)))
        i = next(i for i, (k, _) in enumerate(frames) if k == kind)
        return frames.pop(i)[1]

    link = None
    try:
        link, _ = il.accept()
        link.settimeout(10)
        link.sendall(P.Sync(P.INBOUND, 0).pack())
        nxt, due = struct.unpack("!Id", next_frame(b"Y")[-12:])
        ahead = [P.Id(P.INBOUND, nxt + k, 0) for k in (4, 5)]          # buckets four and five buckets off
        for i in ahead:
            main.sendall(encode_bucket(i.bucket, [P.Traffic(i, i, KC, b"").pack()]))
        n = P.Id(P.INBOUND, nxt, 0)
        main.sendall(frame(b"O", P.Nonce(n, b"n" * 16).pack()))
        assert decode_ids(next_frame(b"N")) == [n]
        assert time.monotonic() < due + 3 * L                          # well before the first bucket ahead is due
        pf, got = PacketFramer(), []
        while len(got) < 3:
            got += [id_of(r) for r in pf.feed(link.recv(1 << 16))]
        assert got == [n] + ahead
    finally:
        if link is not None:
            link.close()
        main.close()
        il.close()
        th.join(5)
    assert not th.is_alive()


def test_the_trace_records_each_sync_and_the_clocks_changes(tmp_path, monkeypatch):
    """With ILSTACK_TRACE: a line for each sync the clock takes, and one
    where the clock's state changes (the origin set, a sweep step, a lock
    gained, the lock lapsed after a window of syncs without a sample: no
    try missed since the lock), next to the send and got lines as they were."""
    from ilstack import pacer
    from ilstack.clock import SWEEP_STEP, SyncClock
    window = 4
    monkeypatch.setenv("ILSTACK_TRACE", str(tmp_path / "trace"))
    monkeypatch.setattr(pacer, "pin", lambda core, realtime=True: "not pinned (a test thread)")
    monkeypatch.setattr(pacer, "SyncClock", lambda *args, **kwargs: SyncClock(*args, window=window, **kwargs))
    L = 0.05
    params = P.Params(num_slot=8, bkt_num=20, bucket_ms=L * 1000)
    il = socket.socket()
    il.bind(("127.0.0.1", 0))
    il.listen()
    il.settimeout(10)
    main, child = socket.socketpair()
    th = threading.Thread(target=run_pacer, args=(child, "127.0.0.1", il.getsockname()[1], params, P.INBOUND, None),
                          kwargs={"max_delay": 0.5}, daemon=True)
    th.start()
    framer, frames = Framer(), []

    def next_frame(kind: bytes) -> bytes:
        main.settimeout(10)
        while not any(k == kind for k, _ in frames):
            frames.extend((k, bytes(b)) for k, b in framer.feed(main.recv(1 << 16)))
        i = next(i for i, (k, _) in enumerate(frames) if k == kind)
        return frames.pop(i)[1]

    link, sent = None, []
    try:
        link, _ = il.accept()
        link.settimeout(10)
        link.sendall(P.Sync(P.INBOUND, 0).pack())
        y = next_frame(b"Y")
        pf = PacketFramer()
        for delta in (None, 12500):                                     # missed: a sweep step; accepted: the lock
            b = struct.unpack("!Id", y[-12:])[0] + 1
            i = P.Id(P.INBOUND, b, 0)
            main.sendall(encode_bucket(b, [P.Traffic(i, i, KC, b"").pack()]))
            got = []
            while not got:
                got = [id_of(r) for r in pf.feed(link.recv(1 << 16))]
            sent.append(i)
            link.sendall((P.Sync(P.INBOUND, b) if delta is None else P.Sync(P.INBOUND, b, 0, delta)).pack())
            y = next_frame(b"Y")
        for k in range(1, window + 1):                                  # no traffic: the lock lapses
            link.sendall(P.Sync(P.INBOUND, sent[-1].bucket + k).pack())
            y = next_frame(b"Y")
    finally:
        if link is not None:
            link.close()
        main.close()
        il.close()
        th.join(5)
    assert not th.is_alive()
    text = (tmp_path / f"trace.{os.getpid()}").read_text()
    lines = text.splitlines()
    missed, locked = (i.bucket for i in sent)
    syncs = [line.split() for line in lines if line.startswith("TRACE sync ")]
    assert [s[2:6] for s in syncs] == [["0", "-", "-", "-"], [str(missed), "-", "-", "-"],
                                       [str(locked), "0", "12500", "0.2500"]   # DELTA 12.5 ms of a 50 ms bucket
                                       ] + [[str(locked + k), "-", "-", "-"] for k in range(1, window + 1)]
    assert all(float(s[6]) <= float(s[7]) for s in syncs)            # read off the wire, then taken by the clock
    changes = [line.split() for line in lines if line.startswith("TRACE clock ")]
    assert [(c[2], c[4], c[5], c[7]) for c in changes] == [
        ("origin", "0", "unlocked", "0"),
        ("step", str(missed), "unlocked", "1"),
        ("lock", str(locked), "locked", "-"),
        ("lapse", str(locked + window), "unlocked", "0")]               # no try missed since the lock
    assert [c[8] for c in changes[:3]] == ["0", str(round(SWEEP_STEP * L * 1e6)), "-"]
    assert changes[3][8] != "-"                                      # the round trip the lock found
    assert [c[3] for c in changes] == [syncs[i][7] for i in (0, 1, 2, 2 + window)]   # each when its sync was taken
    send = next(line for line in lines if line.startswith(f"TRACE send {sent[1].pack()} "))
    ts = float(send.rsplit(" ", 2)[1])
    assert abs(float(changes[2][6]) - (ts - 0.0125 - locked * L)) < 2e-6   # the lock's origin: from the packet's DELTA
    # the lines there were before, unchanged: what the trace readers parse
    assert all(f"TRACE send {i.pack()} " in text for i in sent)
    assert sum(line.startswith("TRACE got ") for line in lines) == 2
    txs = [line.split() for line in lines if line.startswith("TRACE tx ")]   # one per bucket sent, every field there
    assert [(x[2], x[3]) for x in txs] == [(str(i.bucket), "1") for i in sent] and all(len(x) == 16 for x in txs)
    assert all(x[7] in ("l", "c", "lc", "t", "-") and int(x[12]) >= 0 for x in txs)   # transmit starts at its instant
    assert {line.split()[1] for line in lines} == {"send", "got", "sync", "clock", "tx"}


def test_pacer_processes_end_to_end():
    async def main():
        params = P.Params(num_slot=8, bkt_num=20, bucket_ms=10)
        fe_port = await TcpServerWire.listen("127.0.0.1", 0)
        co_port = await TcpServerWire.listen("127.0.0.1", 0)
        il = SoftwareInterlock(params, fe_port, co_port, MAC, RealTicker(params.bucket_ms))
        await il.start()
        fe = ProcessDispatcher(params, ("127.0.0.1", fe_port.port), MemoryLog(), P.INBOUND)
        co = ProcessDispatcher(params, ("127.0.0.1", co_port.port), MemoryLog(), P.OUTBOUND)
        await fe.start()
        await co.start()
        try:
            await pacer_locked(fe)
            await asyncio.wait_for(co.incoming.get(), 1)
            t0 = time.monotonic()
            for i in range(5):
                sent = fe.send([bytes([i]) * 4, bytes([i]) * 8], KC, tag=i)
                a = await asyncio.wait_for(co.incoming.get(), 10)
                b = await asyncio.wait_for(co.incoming.get(), 10)
                await asyncio.wait_for(sent.done.wait(), 1)
                assert (a.id, b.id) == tuple(sent.ids) and a.reference == a.id and b.reference == a.id
                assert a.key_commit == KC and b.payload == bytes([i]) * 8
                reply = co.send([bytes([i]) * 4], reference=sent.last, tag=i)
                r = await asyncio.wait_for(fe.incoming.get(), 10)
                await asyncio.wait_for(reply.done.wait(), 1)
                assert r.id == reply.ids[0] and r.reference == sent.last and fe.tags[r.reference] == i
                assert r.id.bucket > sent.last.bucket
            assert time.monotonic() - t0 < 5
            big = fe.send([bytes(1436)] * 40, KC, tag="big")             # a message of many packets fills buckets
            got = [await asyncio.wait_for(co.incoming.get(), 10) for _ in range(40)]
            await asyncio.wait_for(big.done.wait(), 1)
            assert [p.id for p in got] == big.ids and len({i.bucket for i in big.ids}) <= 6, big.ids   # 8 slots per bucket
            assert max(i.slot for i in big.ids) == 7                                                 # buckets were filled
            nonce = b"n" * 16
            waiter = asyncio.create_task(fe.next_certificate(lambda c: c.nonce == nonce))
            fe.nonce(nonce)
            cert = await asyncio.wait_for(waiter, 5)
            assert cert.verify(MAC) and fe.log.certificates[-1] == cert
            await asyncio.sleep(0.1)
            assert fe.stats.lost == 0 and co.stats.lost == 0 and fe.stats.sent == 51 and co.stats.sent == 5
            assert all(fe.log.get(i) is not None for i in big.ids)
            assert fe.log.get(fe.tags and list(fe.tags)[0]) is not None
            await asyncio.sleep(1.1)
            assert "syncs" in fe.clock_stats() and fe.clock_stats()["syncs"] > 10
        finally:
            await fe.stop()
            await co.stop()
            await il.stop()
    run(main(), timeout=60)


def test_a_pacer_that_never_sleeps_sends_on_time_and_the_statistics_stay_json():
    """An infinite `spin` (`--spin-us inf`): the pacer polls without sleeping,
    at normal priority, and its buckets leave at their instants: every packet
    lands. The node's statistics, as `/health` serves them, hold no
    non-finite number."""
    from ilstack.crypto import PairKeys
    from ilstack.frontend import Frontend

    async def main():
        params = P.Params(num_slot=8, bkt_num=20, bucket_ms=10)
        fe_port = await TcpServerWire.listen("127.0.0.1", 0)
        co_port = await TcpServerWire.listen("127.0.0.1", 0)
        il = SoftwareInterlock(params, fe_port, co_port, MAC, RealTicker(params.bucket_ms))
        await il.start()
        store = MemoryLog()
        d = ProcessDispatcher(params, ("127.0.0.1", fe_port.port), store, P.INBOUND, spin=float("inf"))
        fe = Frontend(params, d, PairKeys(MASTER), store, FORMAT)
        co = ProcessDispatcher(params, ("127.0.0.1", co_port.port), MemoryLog(), P.OUTBOUND)
        await fe.start()
        await co.start()
        try:
            await pacer_locked(d)
            await asyncio.wait_for(co.incoming.get(), 1)
            lost, before = d.stats.lost, d.stats.sent
            sent = []
            for i in range(30):                                            # a message every bucket or so
                sent.append(d.send([bytes([i]) * 4, bytes([i]) * 8], KC))
                await asyncio.sleep(params.bucket_ms / 1000)
            got = [await asyncio.wait_for(co.incoming.get(), 10) for _ in range(60)]
            assert [p.id for p in got] == [i for s in sent for i in s.ids]
            await asyncio.sleep(1.1)                                       # the pacer's statistics come once a second
            assert d.stats.lost == lost and d.stats.sent - before == 60     # all landed: none late
            assert "normal priority" in d.clock_stats()["pacer"], d.clock_stats()
            json.dumps({"status": "ok", **fe.statistics()}, allow_nan=False)
        finally:
            await fe.stop()
            await co.stop()
            await il.stop()
    run(main(), timeout=60)


def test_the_pacers_clock_sweeps_a_round_trip_of_several_buckets(caplog):
    """Syncs 3.3 buckets late: a packet sent from the bound lands two buckets
    late, and the pacer's clock steps its assumed delay until one lands. The
    traffic fills a bucket with several packets, every bucket, so several
    buckets of a try are in flight. A step that moves a bucket's transmit
    instant into the past makes the bucket late from the step, not from its
    instant: counted from the instant, it would start the step less the
    target late, or more. The check takes only such buckets and half that
    bound, so the Mac's scheduling of the pacer does not fail it."""
    from ilstack.clock import SWEEP_STEP
    L, target = 0.010, 0.25
    locked_from = []                                                   # the first bucket the pacer sends under its lock
    moved = set()                                                      # buckets a move may have put behind their instants

    async def main():
        params = P.Params(num_slot=8, bkt_num=20, bucket_ms=L * 1000)
        fe_port = await TcpServerWire.listen("127.0.0.1", 0)
        co_port = await TcpServerWire.listen("127.0.0.1", 0)
        il = SoftwareInterlock(params, DelayedWire(fe_port, 0.033), co_port, MAC, RealTicker(params.bucket_ms))
        await il.start()
        fe = ProcessDispatcher(params, ("127.0.0.1", fe_port.port), MemoryLog(), P.INBOUND, max_delay=0.050,
                               spin=0.005, target=target)              # no oversleep before a transmit instant (macOS)
        on_frame = fe._on_frame
        origins = []

        def spy(kind, body):                                           # each relayed sync: the next bucket, its instant
            if kind == b"Y":
                nxt, at = struct.unpack_from("!Id", body, P.HEADER_SIZE)
                origins.append(at - (nxt + target) * L)                # the clock's origin after the sync
                if len(origins) > 1 and origins[-1] < origins[-2] - 1e-6:
                    moved.add(nxt - 1)                                 # the bucket before the next may be behind now
                if not locked_from and P.parse(body[:P.HEADER_SIZE]).first_slot != P.NO_SLOT:
                    locked_from.append(nxt)                            # the one that brings the lock: the first that
            on_frame(kind, body)                                       # names an accepted slot
        fe._on_frame = spy
        await fe.start()
        try:
            until = time.monotonic() + 20
            while not locked_from and time.monotonic() < until:        # a message of three packets each bucket
                fe.send([bytes([i]) * 4 for i in range(3)], KC)
                await asyncio.sleep(params.bucket_ms / 1000)
            for _ in range(50):                                        # the pacer's statistics come once a second
                if fe.clock_stats().get("locked"):
                    break
                await asyncio.sleep(0.1)
            st = fe.clock_stats()
            assert st["locked"] and st["sweep_passes"] == 0 and 33 <= st["found_delay_ms"] < 45, st
            assert fe.stats.lost > 0 and il.counters[P.INBOUND].accepted > 0   # the first tries missed, then packets landed
        finally:
            await fe.stop()
            await il.stop()
    with caplog.at_level(logging.WARNING, logger="ilstack.dispatcher"):
        run(main(), timeout=60)
    events = [json.loads(e) for r in caplog.records if r.getMessage().startswith("pacer: ")
              for e in r.getMessage()[len("pacer: "):].split("; ")]
    assert locked_from and locked_from[0] > 3, locked_from                # a sweep of several steps came first
    assert any(b < locked_from[0] for b in moved), moved
    step_us = (SWEEP_STEP - target) * L * 1e6                             # late from the instant, at least
    sweep = [e for e in events if e["what"] == "late start" and e["bucket"] < locked_from[0] and e["bucket"] in moved]
    assert all(e["us"] < step_us / 2 for e in sweep), sweep
