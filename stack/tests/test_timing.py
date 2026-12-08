import asyncio
import multiprocessing as mp
import socket
import time

from ilstack import packet as P
from ilstack.timing import Stub, run_send, run_stub


def test_stub_judges_and_syncs():
    t0 = 100.0
    s = Stub(P.Params(bucket_ms=1), P.INBOUND, t0)
    kc = bytes(32)

    def pkt(b, slot):
        return P.Traffic(P.Id(P.INBOUND, b, slot), P.Id(P.INBOUND, b, slot), kc, bytes(4)).pack()
    s.feed(pkt(3, 0), t0 + 0.0031)                    # bucket 3, 100 us in
    s.feed(pkt(3, 1), t0 + 0.0035)
    s.feed(pkt(2, 0), t0 + 0.0036)                    # late by one
    s.feed(pkt(5, 0), t0 + 0.0037)                    # early
    s.feed(P.Sync(P.INBOUND, 1).pack(), t0 + 0.0038)  # not traffic
    assert (s.accepted, s.late, s.early, s.other) == (2, 1, 1, 1) and s.lateness == {1: 1}
    assert P.parse(s.close(2)) == P.Sync(P.INBOUND, 2)
    sync = P.parse(s.close(3))
    assert sync.first_slot == 0 and 90 <= sync.delta <= 110
    assert s.counts == {2: 1} and all(390 <= v <= 410 for v in s.spans) and "late 1" in s.report()


def test_stub_logs_exceptions():
    t0 = 100.0
    s = Stub(P.Params(bucket_ms=1), P.INBOUND, t0, expect=2)
    kc = bytes(32)

    def pkt(b, slot):
        return P.Traffic(P.Id(P.INBOUND, b, slot), P.Id(P.INBOUND, b, slot), kc, bytes(4)).pack()
    s.feed(pkt(1, 0), t0 + 0.0011, t0 + 0.00105)
    s.feed(pkt(1, 1), t0 + 0.0012, t0 + 0.00115)
    s.close(1)                                                        # full
    s.feed(pkt(2, 0), t0 + 0.0021, t0 + 0.00205)
    s.close(2)                                                        # short
    s.feed(pkt(2, 1), t0 + 0.0031, t0 + 0.0029)                       # unread since before bucket 2 closed
    s.feed(pkt(3, 0), t0 + 0.0041, t0 + 0.00408)                      # the stub read just before: it arrived late
    s.close(3)                                                        # empty
    s.close(4)                                                        # empty
    s.feed(pkt(5, 0), t0 + 0.0051, t0 + 0.00505)
    s.close(5)
    s.pause(0.0003, t0 + 0.0052)
    ev = s.drain().splitlines()
    assert ev[0] == "EV short b=2 n=1 first=0 last=0"
    assert ev[1].startswith("EV late b=2 slot=1 by_us=100 cause=receiver unread_us=200")
    assert ev[2].startswith("EV late b=3 slot=0 by_us=100 cause=flight unread_us=20")
    assert ev[3:] == ["EV empty b=3 n=2", "EV short b=5 n=1 first=0 last=0", "EV pause b=5 us=300"]
    assert s.late_cause == {"receiver": 1, "flight": 1} and s.drain() is None


def _stub(port):
    run_stub("127.0.0.1", port, P.INBOUND, 10.0, None, None, report_every=1000)


def test_send_against_stub():
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    proc = mp.get_context("spawn").Process(target=_stub, args=(port,), daemon=True)
    proc.start()
    try:
        time.sleep(0.5)
        params = P.Params(bucket_ms=10, bkt_num=10)
        for pacer, pace in ((True, True), (True, False), (False, True)):
            stats = asyncio.run(asyncio.wait_for(run_send("127.0.0.1", port, params, 8, 20, rate_limit=pace), 60))
            cut = stats["dispatcher"]["pacer_events_by_kind"].get("no lock", 0)   # a bucket before the lock: its first packet
            assert stats["dispatcher"]["sent"] == 160 and stats["dispatcher"]["lost"] == 7 * cut, stats
            assert stats["clock"]["landed_max"] is not None and stats["clock"]["landed_max"] < 0.9, stats
            if pacer:
                assert stats["clock"]["pace_us"] == (12.3 if pace else 0.0), stats["clock"]
    finally:
        proc.terminate()
        proc.join(2)
