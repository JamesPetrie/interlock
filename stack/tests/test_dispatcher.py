import asyncio

from harness import make_link, run, settle

from ilstack import packet as P
from ilstack.verifier import audit, resolve

KC = bytes(range(32))


async def recv(dispatcher, n):
    return [await asyncio.wait_for(dispatcher.incoming.get(), 2) for _ in range(n)]


def test_request_and_response_by_hand():
    async def main():
        link = await make_link(P.Params(num_slot=8, bkt_num=4))
        sent = link.fe.send([b"aaaa", b"bbbb"], KC, tag="r1")
        await settle()
        assert sent.done.is_set() and sent.ids == [P.Id(P.INBOUND, 0, 0), P.Id(P.INBOUND, 0, 1)]
        assert link.fe.log.get(sent.ids[0]) is not None
        a, b = await recv(link.co, 2)
        assert (a.id, a.reference, a.key_commit, a.payload) == (sent.ids[0], sent.ids[0], KC, b"aaaa")
        assert (b.id, b.reference, b.payload) == (sent.ids[1], sent.ids[0], b"bbbb")
        link.co.send([b"cccc"], reference=sent.last, tag="a1")
        await settle()
        assert link.fe.incoming.empty()                             # a response needs a later bucket than its request
        await link.advance()
        (r,) = await recv(link.fe, 1)
        assert r.id == P.Id(P.OUTBOUND, 1, 0) and r.reference == sent.last and r.key_commit == P.NO_KEY
        assert link.fe.tags[r.reference] == "r1" and link.co.tags[r.id] == "a1"
        await link.advance(2)                                       # both buckets' syncs are in: nothing lost
        assert link.fe.lost.empty() and link.co.lost.empty()
        assert link.fe.stats.sent == 2 and link.fe.stats.received == 1 and link.co.stats.received == 2
        assert link.il.counters[P.INBOUND].drops == 0 and link.il.counters[P.OUTBOUND].drops == 0
        assert link.fe.log.get(sent.ids[1]) is not None and link.co.log.get(r.id) is not None
        link.fe.forget(sent)
        assert sent.ids[0] not in link.fe.tags
        await link.stop()
    run(main())


def test_slots_roll_into_the_next_bucket():
    async def main():
        link = await make_link(P.Params(num_slot=2, bkt_num=100))
        sent = link.fe.send([bytes(4)] * 5, KC)
        await settle()
        assert len(sent.ids) == 5 and sent.done.is_set()             # built at once, sent bucket by bucket
        assert link.fe.stats.sent == 5 and link.co.stats.received == 2
        await link.advance()
        await link.advance()
        assert [i.order for i in sent.ids] == [(0, 0), (0, 1), (1, 0), (1, 1), (2, 0)]
        got = await recv(link.co, 5)
        assert [p.id for p in got] == sent.ids and [p.reference for p in got] == [sent.ids[0]] + sent.ids[:4]
        later = link.fe.send([bytes(4)], KC)
        await settle()
        assert later.ids == [P.Id(P.INBOUND, 3, 0)]                 # bucket 2 has left: the next one
        await link.stop()
    run(main())


def test_a_bucket_takes_later_messages_until_it_leaves():
    """The in-loop sender: a message sent while its bucket waits joins it at
    the next free slot and leaves with it; once the bucket has left, the next
    message goes into the next bucket."""
    async def main():
        link = await make_link(P.Params(num_slot=8, bkt_num=100))
        link.fe.send([b"aaaa"], KC)                                 # bucket 0 leaves at once
        await settle()
        a = link.fe.send([b"bbbb", b"cccc"], KC, tag="a")           # bucket 1 waits for its instant
        await settle()
        b = link.fe.send([b"dddd"], KC, tag="b")
        assert a.ids + b.ids == [P.Id(P.INBOUND, 1, s) for s in range(3)]
        await link.advance()
        got = await recv(link.co, 4)
        assert [p.id for p in got[1:]] == a.ids + b.ids and got[3].reference == b.ids[0]
        c = link.fe.send([b"eeee"], KC)
        assert c.ids == [P.Id(P.INBOUND, 2, 0)]                     # bucket 1 has left: the next one
        await link.advance(2)
        await recv(link.co, 1)
        assert link.fe.lost.empty() and link.il.counters[P.INBOUND].drops == 0 and link.fe.stats.sent == 5
        await link.stop()
    run(main())


def test_lost_packets_are_reported_from_the_sync():
    async def main():
        link = await make_link(P.Params(num_slot=8, bkt_num=100))
        link.fe_wire.drop = lambda raw: raw[14:16] == b"\x00\x00"      # lose slot 0 of every bucket
        first = link.fe.send([b"aaaa", b"bbbb"], KC, tag="first")
        await settle()
        assert len(await recv(link.co, 1)) == 1                     # slot 1 still gets through
        await link.advance()
        assert await asyncio.wait_for(link.fe.lost.get(), 1) == (first.ids[0], "first", False)
        assert link.fe.lost.empty() and link.fe.stats.lost == 1
        link.fe_wire.drop = lambda raw: True                        # now everything is lost
        gone = link.fe.send([b"cccc", b"dddd"], KC, tag="gone")
        await settle()
        await link.advance()
        assert [await link.fe.lost.get() for _ in range(2)] == [(gone.ids[0], "gone", False), (gone.ids[1], "gone", False)]
        link.fe_wire.drop = None
        fine = link.fe.send([b"eeee"], KC, tag="fine")
        await settle()
        await link.advance()
        assert link.fe.lost.empty() and fine.done.is_set()
        await link.stop()
    run(main())


def test_receive_order_and_malformed():
    async def main():
        link = await make_link(P.Params(num_slot=8, bkt_num=100))
        d = link.co
        a = P.Traffic(P.Id(P.INBOUND, 3, 1), P.Id(P.INBOUND, 3, 1), KC, b"aaaa")
        d._on_packet(a.pack())
        d._on_packet(P.Traffic(P.Id(P.INBOUND, 3, 0), P.Id(P.INBOUND, 3, 0), KC, b"").pack())   # earlier than the last
        d._on_packet(a.pack())                                                                   # repeated
        d._on_packet(a.pack()[:-1])
        d._on_packet(P.Sync(P.INBOUND, 3).pack())                                                # not our direction: ignored
        assert d.stats.received == 1 and d.stats.dropped_order == 2 and d.stats.dropped_malformed == 1
        assert (await recv(d, 1))[0].id == a.id
        await link.stop()
    run(main())


def test_nonce_and_certificate():
    async def main():
        link = await make_link(P.Params(num_slot=8, bkt_num=3))
        nonce = b"n" * 16
        link.fe.nonce(nonce)
        await settle()
        assert link.il.nonce == nonce
        waiting = asyncio.create_task(link.fe.next_certificate(lambda c: c.nonce == nonce))
        await link.advance(4)                                      # 0..3 close: the interval 0..2 with bucket 3
        cert = await asyncio.wait_for(waiting, 1)
        assert cert.bkt_start == 0 and cert.verify(b"m" * 32) and link.fe.log.certificates == [cert]
        assert link.co.log.certificates == []
        await link.stop()
    run(main())


def test_real_time_round_trips():
    async def main():
        link = await make_link(P.Params(num_slot=8, bkt_num=20, bucket_ms=20), manual=False)
        link.fe.send([b"lock"], KC)                                 # one packet: an unlocked sender sends no more
        await recv(link.co, 1)
        while not link.clocks[0].locked:
            await asyncio.sleep(0.005)
        for i in range(5):
            req = link.fe.send([bytes([i]) * 4] * 2, KC, tag=i)
            (a, b) = await recv(link.co, 2)
            assert a.payload == b.payload == bytes([i]) * 4
            link.co.send([bytes([i]) * 8], reference=b.id, tag=i)
            (r,) = await recv(link.fe, 1)
            assert r.reference == req.last and link.fe.tags[r.reference] == i
        await asyncio.sleep(0.1)
        assert link.fe.stats.lost == 0 and link.co.stats.lost == 0
        assert link.il.counters[P.INBOUND].accepted == 11 and link.il.counters[P.OUTBOUND].accepted == 5
        assert link.il.counters[P.INBOUND].drops == 0 and link.il.counters[P.OUTBOUND].drops == 0
        assert link.clocks[0].syncs > 5
        await link.stop()
    run(main())


def test_an_unlocked_sender_sends_only_a_buckets_first_packet():
    """Without a lock the sender sends a bucket's first packet, the sweep's
    try, and drops the rest, reported refused; once locked a bucket goes whole."""
    async def main():
        link = await make_link(P.Params(num_slot=8, bkt_num=20, bucket_ms=20), manual=False)
        tried = link.fe.send([b"aaaa", b"bbbb", b"cccc"], KC, tag="r1")
        (a,) = await recv(link.co, 1)
        lost = [await asyncio.wait_for(link.fe.lost.get(), 2) for _ in range(2)]
        assert len({i.bucket for i in tried.ids}) == 1                   # built as one bucket
        assert a.id == tried.ids[0] and lost == [(id, "r1", True) for id in tried.ids[1:]]
        assert link.fe.log.get(tried.ids[0]) is not None and all(link.fe.log.get(id) is None for id in tried.ids[1:])
        while not link.clocks[0].locked:                                 # the try's sync: the lock
            await asyncio.sleep(0.005)
        whole = link.fe.send([b"dddd", b"eeee", b"ffff"], KC, tag="r2")
        assert [p.id for p in await recv(link.co, 3)] == whole.ids
        await asyncio.sleep(0.1)
        assert link.fe.stats.lost == link.fe.stats.refused == 2 and link.fe.lost.empty()
        assert link.il.counters[P.INBOUND].accepted == 4 and link.il.counters[P.INBOUND].drops == 0
        await link.stop()
    run(main())


def test_a_bucket_too_late_is_dropped_and_reported_lost():
    """Refused when the sender's verdict comes first; a loss when the
    bucket's sync (nothing accepted) comes first."""
    async def main(sender_first):
        link = await make_link(P.Params(num_slot=8, bkt_num=100))
        sent = link.fe.send([b"aaaa", b"bbbb", b"cccc"], KC, tag="r1")
        link.clocks[0].advance()                                    # bucket 0 is over before the sender runs
        if sender_first:
            await settle()
        link.ticker.advance()
        await settle()
        assert sent.done.is_set() and sent.ids == [P.Id(P.INBOUND, 0, i) for i in range(3)]
        assert link.fe.stats.lost == 3 and link.fe.stats.refused == 3 * sender_first and link.fe.stats.sent == 3
        assert [await link.fe.lost.get() for _ in range(3)] == [(id, "r1", sender_first) for id in sent.ids]
        assert all(link.fe.log.get(id) is None for id in sent.ids)   # dropped: out of the log
        assert link.co.incoming.empty()
        again = link.fe.send([b"dddd"], KC, tag="r2")                 # the node re-issues; the next bucket is fine
        await settle()
        assert (await recv(link.co, 1))[0].id == again.ids[0] == P.Id(P.INBOUND, 1, 0)
        await link.stop()
    for sender_first in (True, False):
        run(main(sender_first))

def _settling(link):
    """Resolve each certificate's suspects as the frontend does; the results, in order."""
    results = []

    def on_certificate(cert):
        suspects = link.fe.suspects_in(cert)
        gone = resolve(link.params, link.fe.log, cert, suspects)
        results.append((suspects, gone))
        if gone:
            link.fe.not_accepted(gone)
    link.fe.certificate_listeners.append(on_certificate)
    return results


def test_a_send_returning_after_its_bucket_closed_is_a_suspect():
    async def main():
        link = await make_link(P.Params(num_slot=8, bkt_num=4))
        results = _settling(link)

        def stall_in_send(raw):                                     # slot 1's send stalls past the bucket and is lost
            if raw[14:16] == b"\x00\x01":
                link.clocks[0].advance()
                return True
            return False
        link.fe_wire.drop = stall_in_send
        sent = link.fe.send([b"aaaa", b"bbbb", b"cccc"], KC, tag="r1")
        await settle()
        a, b, c = sent.ids
        assert link.fe.suspects == {b} and link.fe.stats.suspects == 1
        assert await asyncio.wait_for(link.fe.lost.get(), 1) == (c, "r1", True)   # after the stall: dropped, not sent late
        assert link.fe.log.get(b) is not None                       # a suspect stays in the log
        link.fe_wire.drop = None
        await link.advance()
        assert link.fe.suspects == {b}                              # the sync names slot 0: slot 1 stays open
        await link.advance(4)
        cert = link.fe.log.certificates[0]
        assert results == [([b], [b])]                              # the certificate matches without it
        assert await asyncio.wait_for(link.fe.lost.get(), 1) == (b, "r1", False)
        assert link.fe.log.get(b) is None and not link.fe.suspects
        assert all(audit(link.params, link.fe.log, cert).values())
        await link.stop()
    run(main())


def test_a_suspect_the_interlock_took_is_settled_by_the_sync():
    async def main():
        link = await make_link(P.Params(num_slot=8, bkt_num=4))
        results = _settling(link)

        def stall_in_send(raw):                                     # slot 0's send stalls past the bucket but gets there
            if raw[14:16] == b"\x00\x00":
                link.clocks[0].advance()
            return False
        link.fe_wire.drop = stall_in_send
        sent = link.fe.send([b"aaaa", b"bbbb"], KC, tag="r1")
        await settle()
        assert link.fe.suspects == {sent.ids[0]}
        link.fe_wire.drop = None
        await link.advance()
        assert not link.fe.suspects and link.fe.log.get(sent.ids[0]) is not None
        await link.advance(4)
        assert results == [([], [])]                                # nothing left to settle: the log matches as it is
        assert all(audit(link.params, link.fe.log, link.fe.log.certificates[0]).values())
        await link.stop()
    run(main())


def test_a_loss_no_suspect_explains_stays_a_mismatch():
    async def main():
        link = await make_link(P.Params(num_slot=8, bkt_num=4))
        results = _settling(link)
        link.fe_wire.drop = lambda raw: raw[14:16] == b"\x00\x01"     # a random loss behind the first accepted slot
        sent = link.fe.send([b"aaaa", b"bbbb", b"cccc"], KC, tag="r1")
        await settle()
        link.fe._suspect([sent.ids[2]])                             # the wrong one is suspected
        link.fe_wire.drop = None
        await link.advance(5)
        assert results == [([sent.ids[2]], None)] and link.fe.lost.empty()
        assert not link.fe.suspects                                 # settled with the certificate either way
        assert not audit(link.params, link.fe.log, link.fe.log.certificates[0])["inward"]
        await link.stop()
    run(main())

