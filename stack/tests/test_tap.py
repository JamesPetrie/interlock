"""The tap link and wire, on a datagram socketpair standing in for the tap's
file (one frame per read and write, as /dev/net/tun gives them)."""
import asyncio
import socket

import pytest

from harness import MAC, Stack, answer, prompt, run

from ilstack import links
from ilstack import messages as M
from ilstack import packet as P
from ilstack.cli import _complete_taps
from ilstack.links import TapLink, format_mac, open_link, parse_mac, parse_tap, tap_spec
from ilstack.wire import TapWire

KC = bytes(range(32))
PACKETS = [
    P.Traffic(P.Id(P.INBOUND, 1, 0), P.Id(P.INBOUND, 1, 0), KC, bytes(range(256)) * 5 + b"xy").pack(),
    P.Traffic(P.Id(P.INBOUND, 1, 1), P.Id(P.INBOUND, 1, 0), KC, b"").pack(),
    P.Sync(P.INBOUND, 1, 0, 42).pack(),
    P.Nonce(P.Id(P.INBOUND, 1, 2), bytes(16)).pack(),
    P.Certificate(6, 0, 0, 10, bytes(16), bytes(32), bytes(32), bytes(32)).packet(),
    P.Traffic(P.Id(P.OUTBOUND, 2, 0), P.Id(P.INBOUND, 1, 1), payload=bytes(1436)).pack(),   # a full frame
]
SXM = parse_mac("5c:ff:35:fb:dd:8e")                     # the cluster's two NICs
CC = parse_mac("52:54:00:cc:01:21")


def fds():
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    for s in (a, b):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
        s.setblocking(False)
    return a, b


def pair():
    """Two tap links facing each other: compute's on sxm, the interlock's on cc."""
    a, b = fds()
    return (TapLink("rawether0", CC, SXM, a.detach()), TapLink("rawether0", SXM, CC, b.detach()))


def test_specs():
    assert format_mac(parse_mac("5C:FF:35:FB:DD:8E")) == "5c:ff:35:fb:dd:8e"
    for bad in ("5c:ff:35:fb:dd", "5c:ff:35:fb:dd:8e:00", "5c-ff-35-fb-dd-8e", "5c:ff:35:fb:dd:8g", "5c:ff:35:fb:dd:"):
        with pytest.raises(ValueError):
            parse_mac(bad)
    assert parse_tap("tap:rawether0") == ("rawether0", None, None)
    assert parse_tap("tap:rawether0,dst=52:54:00:cc:01:21,src=5c:ff:35:fb:dd:8e") == ("rawether0", CC, SXM)
    for bad in ("tap:", "tap:x,via=1", "rawether0"):
        with pytest.raises(ValueError):
            parse_tap(bad)


def test_spec_completed_from_nic_and_peer(monkeypatch):
    monkeypatch.setattr(links, "nic_mac", lambda nic: {"eno3": SXM, "enp0s1": CC}[nic])
    full = "tap:rawether0,dst=52:54:00:cc:01:21,src=5c:ff:35:fb:dd:8e"
    assert tap_spec("tap:rawether0", "eno3", "52:54:00:cc:01:21") == full
    assert tap_spec(full, "enp0s1", "00:00:00:00:00:01") == full                 # dst=, src= in the spec win
    assert tap_spec("10.0.0.1:7002", "eno3", None) == "10.0.0.1:7002"          # other links untouched
    for nic, peer in ((None, "52:54:00:cc:01:21"), ("eno3", None)):
        with pytest.raises(SystemExit, match="needs"):
            tap_spec("tap:rawether0", nic, peer)

    class A:
        nic, peer_mac = "enp0s1", "5c:ff:35:fb:dd:8e"
        listen, stub = "0.0.0.0:7001", "tap:rawether0"
    _complete_taps(A, "interlock", "listen", "stub")
    assert A.stub == "tap:rawether0,dst=5c:ff:35:fb:dd:8e,src=52:54:00:cc:01:21"
    assert A.listen == "0.0.0.0:7001"
    A.listen = "tap:rawether0"
    with pytest.raises(SystemExit, match="one tap"):                           # one attacher per node
        _complete_taps(A, "listen", "stub")


def test_frames_on_the_wire():
    """dst, src, LENGTH = the packet's exact length, the packet: nothing else."""
    a, b = fds()
    link = TapLink("rawether0", CC, SXM, a.detach())
    for p in PACKETS:
        link.send(p)
    link.send_many(PACKETS[:2])
    for p in PACKETS + PACKETS[:2]:
        frame = b.recv(4096)
        assert frame == CC + SXM + len(p).to_bytes(2, "big") + p
        assert len(p) <= 1500 and frame[12:14] != b"\xff\xff"
    with pytest.raises(BlockingIOError):
        b.recv(4096)
    with pytest.raises(ValueError):
        link.send(bytes(1501))
    link.close()
    b.close()


def test_roundtrip_and_filtering():
    co, il = pair()
    for p in PACKETS:
        co.send(p)
    assert il.recv_packets() == PACKETS and il.recv_packets() == [] and il.skipped == 0
    il.send_many(PACKETS[::-1])
    assert co.recv_packets() == PACKETS[::-1]
    # what the receiving side skips: another source, another destination, LENGTH outside a packet, a cut frame
    raw = socket.socket(fileno=co.fileno())
    p = PACKETS[0]
    head = CC + SXM                                                                             # to cc, from sxm
    bad = [CC + parse_mac("02:00:00:00:00:09") + len(p).to_bytes(2, "big") + p,                 # not from the peer
           parse_mac("02:00:00:00:00:09") + SXM + len(p).to_bytes(2, "big") + p,                 # not to us
           head + (63).to_bytes(2, "big") + p,                                                   # shorter than a header
           head + (1501).to_bytes(2, "big") + p + bytes(300),                                    # beyond the MTU
           head + (len(p) + 1).to_bytes(2, "big") + p,                                           # cut short
           head[:10]]
    for f in bad:
        raw.send(f)
    raw.send(head + len(p).to_bytes(2, "big") + p + bytes(4))                                   # padded: trimmed to LENGTH
    assert il.recv_packets() == [p] and il.skipped == len(bad)
    raw.detach()
    co.close()
    assert il.recv_packets() in (None, [])                       # the test's file closed: EOF on macOS, EAGAIN on Linux
    il.close()


def test_a_tap_link_needs_both_macs():
    with pytest.raises(ValueError, match="dst=MAC"):
        open_link("tap:rawether0", 0, P.INBOUND)


def test_wire_pair():
    async def main():
        a, b = fds()
        co = TapWire("tap:rawether0,dst=52:54:00:cc:01:21,src=5c:ff:35:fb:dd:8e", a.detach())
        il = TapWire("tap:rawether0,dst=5c:ff:35:fb:dd:8e,src=52:54:00:cc:01:21", b.detach())
        for p in PACKETS:
            await co.send(p)
        assert [await asyncio.wait_for(il.recv(), 2) for _ in PACKETS] == PACKETS
        for p in PACKETS:
            await il.send(p)
        assert [await asyncio.wait_for(co.recv(), 2) for _ in PACKETS] == PACKETS
        assert co.skipped == il.skipped == 0
        await co.close()
        await il.close()
    run(main())


def test_stack_over_a_tap():
    """Frontend -> interlock over memory, interlock <-> compute through a tap
    pair: requests answered, certificates recomputed and matching."""
    async def main():
        a, b = fds()
        co_end = TapWire("tap:rawether0,dst=52:54:00:cc:01:21,src=5c:ff:35:fb:dd:8e", a.detach())
        il_end = TapWire("tap:rawether0,dst=5c:ff:35:fb:dd:8e,src=52:54:00:cc:01:21", b.detach())
        async with Stack(co_wires=(co_end, il_end)) as s:
            resp = await s.fe.complete(prompt([1, 2, 3, 4]))
            assert resp == M.Response(answer([1, 2, 3, 4]), "stop")
            long = list(range(1000, 4000))                                    # several full frames each way
            assert await s.fe.complete(prompt(long)) == M.Response(answer(long), "stop")
            results = await asyncio.gather(*(s.fe.complete(prompt([i] * 5)) for i in range(1, 9)))
            assert [r.tokens for r in results] == [answer([i] * 5) for i in range(1, 9)]
            assert s.fe.stats.failures == 0 and s.fe.stats.certificates_mismatched == 0
            await asyncio.sleep(s.params.bucket_ms * s.params.bkt_num / 1000 * 1.5)   # a certificate closes
            assert s.fe_log.certificates and all(c.verify(MAC) for c in s.fe_log.certificates)
            assert s.fe.stats.certificates_mismatched == 0
            assert co_end.skipped == il_end.skipped == 0
        await co_end.close()
        await il_end.close()
    run(main(), timeout=30)


def test_blocking_stub(monkeypatch):
    """The timing stub sleeping on the tap: it takes what arrives in time,
    sends a sync every bucket, and a frame that arrives late while it sleeps
    is judged late in flight, not late for want of reading."""
    import threading
    import time
    from ilstack.timing import Stub, _run_stub_tap
    stub_end, sender = pair()
    monkeypatch.setattr(links.TapLink, "from_spec", classmethod(lambda cls, spec, fd=None: stub_end))
    L = 0.002
    stub = Stub(P.Params(bucket_ms=L * 1000), P.INBOUND, time.monotonic(), expect=2)
    th = threading.Thread(target=_run_stub_tap, args=("tap:x", stub, None, 1000.0, 0.3), kwargs={"block": True})
    th.start()

    def pkt(b, slot):
        return P.Traffic(P.Id(P.INBOUND, b, slot), P.Id(P.INBOUND, b, slot), KC, bytes(4)).pack()
    first = stub.bucket_at(time.monotonic()) + 2
    for b in range(first, first + 60):
        while time.monotonic() < stub.t0 + (b + 0.3) * L:
            time.sleep(0.0001)
        sender.send(pkt(b, 0))
        sender.send(pkt(b, 1))
    time.sleep(0.01)
    sender.send(pkt(first + 50, 0))                                          # long after its bucket
    th.join()
    syncs = [P.parse(r) for r in sender.recv_packets() or []]
    assert stub.accepted >= 100 and len(syncs) >= 100 and all(isinstance(s, P.Sync) for s in syncs)
    assert stub.late_cause.get("flight", 0) >= 1 and "receiver" not in stub.late_cause
