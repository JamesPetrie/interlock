import asyncio
import dataclasses
import logging
import math
import time

import pytest

from harness import MAC, Stack, prompt, run, stream_of

from ilstack import packet as P, verifier
from ilstack.log import MemoryLog
from ilstack.verifier import (MAX_CHOICES, Charge, Coverage, Opening, Search, TooManySuspects, Verifier, bits,
                              build_opening, resolve)
from ilstack.verifier import POSITION_BITS, REFERENCE_BITS, UNIT_FLOOR, UNOPENED_HEADER_BITS, NotOpened, amount

PARAMS =P.Params(num_slot=8, bkt_num=10, bucket_ms=10)
BUCKET = 3                                  # the bucket `gapped_log` fills


async def certified_stack(s: Stack) -> Verifier:
    """Some traffic, then an anchor so that everything so far is certified."""
    await s.fe.complete(prompt(range(1000, 3000)))                             # several packets each way
    await asyncio.gather(*(s.fe.complete(prompt([i] * 3)) for i in range(1, 5)))
    v = Verifier(MAC, s.params)
    nonce = v.new_nonce()
    t0 = time.time()
    cert = await s.fe.nonce(nonce, timeout=2)
    res = v.anchor(nonce, cert, t0, time.time())
    assert res["ok"], res
    v.anchors.append(res["anchor"])
    return v


def all_packets(log, direction):
    out = []
    for cert in log.certificates:
        for b in range(cert.bkt_start, cert.bkt_start + cert.bkt_num):
            out += [P.parse(raw) for raw in log.bucket(direction, b)]
    return out


def gapped_log(slots, params=PARAMS, tunnel=()):
    """A hand-made log: one certificate, and root response packets in these
    slots of bucket BUCKET, tunnel packets (referencing nothing) in those of
    them in `tunnel`. The stack fills slots from the first on; this leaves
    gaps."""
    log = MemoryLog()
    for s in slots:
        id = P.Id(P.OUTBOUND, BUCKET, s)
        log.record(P.Traffic(id, P.NO_REFERENCE if s in tunnel else id, payload=bytes([s]) * 8).pack())
    digests = {d: P.cert_digest(P.bkt_digest(P.parse(raw).record for raw in log.bucket(d, b)) for b in range(params.bkt_num))
               for d in P.DIRECTIONS}
    log.certificate(P.Certificate(P.VERSION, params.device, 0, params.bkt_num, bytes(16),
                                  digests[P.INBOUND], digests[P.OUTBOUND], bytes(32)).signed(MAC))
    return log


def test_every_logged_packet_opens_by_its_slot_and_verifies():
    async def main():
        async with Stack(PARAMS) as s:
            v = await certified_stack(s)
            for direction in P.DIRECTIONS:
                pkts = all_packets(s.fe_log, direction)
                assert len(pkts) >= 5
                seen_ref = False
                for pkt in pkts:
                    op = build_opening(s.params, s.fe_log, direction, pkt.id.bucket, pkt.id.slot)
                    res = v.check(Opening.from_json(op.to_json()), stream_of(s.fe_log))
                    assert res["verified"], (pkt.id, res)
                    assert res["id"] == pkt.id and res["reference"] == pkt.reference and op.neighbours == []
                    seen_ref |= op.reference is not None
                assert seen_ref                                              # continuations and responses open their reference
            # responses reference requests across directions; the reference opening carries the KEY_COMMIT
            resp = all_packets(s.fe_log, P.OUTBOUND)[0]
            op = build_opening(s.params, s.fe_log, P.OUTBOUND, resp.id.bucket, resp.id.slot)
            assert op.reference.dir == P.INBOUND and v.check(op, stream_of(s.fe_log))["checks"]["ref_key_commit"]
    run(main())


def test_empty_proofs_and_random_challenges():
    async def main():
        async with Stack(PARAMS) as s:
            v = await certified_stack(s)
            latest = v.anchors[-1].certificate
            empty_bucket = next(b for b in range(latest.bkt_start, latest.bkt_start + latest.bkt_num)
                                if not s.fe_log.bucket(P.OUTBOUND, b))
            op = build_opening(s.params, s.fe_log, P.OUTBOUND, empty_bucket, 5)
            res = v.check(op, stream_of(s.fe_log))
            assert res["verified"] and res["checks"]["empty"] and op.hit.index is None and op.reference is None
            assert op.neighbours == []                                       # no records: nothing to show
            last = all_packets(s.fe_log, P.OUTBOUND)[-1]                        # the last packet of its bucket
            beyond = build_opening(s.params, s.fe_log, P.OUTBOUND, last.id.bucket, last.id.slot + 1)
            assert v.check(beyond, stream_of(s.fe_log))["checks"]["empty"] and len(beyond.neighbours) == 1
            assert isinstance(build_opening(s.params, s.fe_log, P.OUTBOUND, 10 ** 6, 0), NotOpened)     # not certified
            everything = Coverage(0, latest.bkt_start + latest.bkt_num - 1, s.params.bkt_num,
                                  {c.bkt_start: c for c in s.fe_log.certificates})
            for _ in range(40):
                d, bucket, slot = v.select(everything)
                assert d == P.OUTBOUND and 0 <= bucket < latest.bkt_start + latest.bkt_num and 0 <= slot < s.params.num_slot
                res = v.check(Opening.from_json(build_opening(s.params, s.fe_log, d, bucket, slot).to_json()), stream_of(s.fe_log))
                assert res["verified"], res
    run(main())


def test_the_draw_is_over_buckets_and_slots():
    log = gapped_log([2, 3, 6])
    v = Verifier(MAC, PARAMS)
    cert = log.certificates[0]
    draws = [v.select(Coverage(0, 9, PARAMS.bkt_num, {0: cert})) for _ in range(600)]
    assert {d for d, _, _ in draws} == {P.OUTBOUND}                             # the output direction unless asked otherwise
    assert {b for _, b, _ in draws} == set(range(PARAMS.bkt_num))
    assert {s for _, _, s in draws} == set(range(PARAMS.num_slot))              # every slot, filled or not
    assert {b for _, b, _ in (v.select(Coverage(7, 9, PARAMS.bkt_num, {0: cert})) for _ in range(100))} == {7, 8, 9}
    # an interval without a certificate is drawn from like the others
    gap = Coverage(5, 24, PARAMS.bkt_num, {0: cert, 10: None, 20: cert})
    assert gap.spans == [(5, 9), (20, 24)] and gap.missing == [(10, 19)] and gap.covered == 10
    assert {b for _, b, _ in (v.select(gap) for _ in range(600))} == set(range(5, 25))
    assert v.select(Coverage(9, 9, PARAMS.bkt_num, {0: cert}), direction=P.INBOUND)[:2] == (P.INBOUND, 9)


def test_the_draw_can_give_a_bucket_without_a_certificate(monkeypatch):
    """`select` draws the bucket uniformly over low..top, whatever its
    certificate, then the slot: every value `secrets.randbelow` can give maps
    to one bucket of the range, in order."""
    cert = gapped_log([2, 3, 6]).certificates[0]
    gap = Coverage(5, 24, PARAMS.bkt_num, {0: cert, 10: None, 20: cert})
    asked, given = [], iter([0, 3, 7, 5, 19, 1])

    def randbelow(k):
        asked.append(k)
        return next(given)
    monkeypatch.setattr(verifier.secrets, "randbelow", randbelow)
    v = Verifier(MAC, PARAMS)
    draws = [v.select(gap) for _ in range(3)]
    assert asked == [20, PARAMS.num_slot] * 3
    assert draws == [(P.OUTBOUND, 5, 3), (P.OUTBOUND, 12, 5), (P.OUTBOUND, 24, 1)]
    assert gap.certificate(12) is None and gap.certificate(5) is cert and gap.certificate(24) is cert


def opened(log, slot, bucket=BUCKET, direction=P.OUTBOUND):
    """The opening of a slot, as it arrives."""
    return Opening.from_json(build_opening(PARAMS, log, direction, bucket, slot).to_json())


def test_an_empty_slot_is_shown_by_the_records_next_to_it():
    log = gapped_log([2, 3, 6])
    v = Verifier(MAC, PARAMS)
    # before the first record: that record; between two: the adjacent pair; after the last: that record
    for slot, near in ((0, [0]), (1, [0]), (4, [1, 2]), (5, [1, 2]), (7, [2])):
        op = opened(log, slot)
        res = v.check(op, stream_of(log))
        assert res["verified"] and res["checks"]["empty"] and res["id"] is None, (slot, res)
        assert op.hit.index is None and op.hit.header is None and op.hit.pld_digest is None and op.reference is None
        assert [n.index for n in op.neighbours] == near
        assert all(len(n.header) == P.HEADER_SIZE and len(n.pld_digest) == 32 for n in op.neighbours)   # no payload
    # a filled slot: the record whose header carries it, and no neighbours
    for index, slot in enumerate((2, 3, 6)):
        op = opened(log, slot)
        res = v.check(op, stream_of(log))
        assert res["verified"] and "empty" not in res["checks"] and res["id"] == P.Id(P.OUTBOUND, BUCKET, slot)
        assert op.hit.index == index and op.neighbours == []
    # a bucket without records: nothing is shown
    op = opened(log, 4, bucket=BUCKET + 1)
    assert op.hit.pld_lens == [] and op.neighbours == [] and v.check(op, stream_of(log))["verified"]
    # a single record is the first and the last
    one = gapped_log([4])
    assert [[n.index for n in opened(one, slot).neighbours] for slot in (0, 3, 5, 7)] == [[0]] * 4
    assert all(v.check(opened(one, slot), stream_of(one))["verified"] for slot in (0, 3, 5, 7))


def test_wrong_neighbours_are_refused():
    log = gapped_log([2, 3, 6])
    v = Verifier(MAC, PARAMS)
    (n0,), (n1, n2) = opened(log, 0).neighbours, opened(log, 4).neighbours
    hit = opened(log, 4).hit                                                    # the bucket's records, no packet opened

    def refused(slot, near, bucket=BUCKET, hit=hit):
        res = v.check(Opening(P.OUTBOUND, bucket, slot, hit, neighbours=list(near)), stream_of(log))
        assert res["charge"] is None
        return not res["verified"] and [k for k, ok in res["checks"].items() if not ok] == ["empty"]

    assert all(v.check(Opening(P.OUTBOUND, BUCKET, slot, hit, neighbours=near), stream_of(log))["verified"]
               for slot, near in ((1, [n0]), (4, [n1, n2]), (7, [n2])))
    # a filled slot is not shown empty, whichever records are put next to it
    for slot in (2, 3, 6):
        for near in ([], [n0], [n1], [n2], [n0, n1], [n1, n2], [n0, n2]):
            assert refused(slot, near), (slot, near)
    # an empty slot between two records needs the adjacent pair below and above it
    for near in ([], [n1], [n2], [n0, n2], [n0, n1], [n1, n1], [n0, n1, n2]):
        assert refused(4, near), near
    # before the first record: the first one; after the last: the last one
    assert refused(1, []) and refused(1, [n1]) and refused(1, [n2]) and refused(1, [n0, n1])
    assert refused(7, []) and refused(7, [n1]) and refused(7, [n0]) and refused(7, [n1, n2])
    # a neighbour must be bound to the record it is shown for
    assert refused(4, [dataclasses.replace(n1, pld_digest=bytes(32)), n2])
    assert refused(4, [dataclasses.replace(n1, index=0), n2])                   # another record's place
    assert refused(4, [dataclasses.replace(n0, index=1), n2])                   # another record's header
    assert refused(4, [n1, dataclasses.replace(n2, index=3)])                   # no such record
    assert refused(4, [dataclasses.replace(n1, index=-1), n2])
    moved = P.Traffic(P.Id(P.OUTBOUND, BUCKET, 5), P.Id(P.OUTBOUND, BUCKET, 5), payload=bytes([6]) * 8)
    assert refused(4, [n1, dataclasses.replace(n2, header=moved.header)])       # a header that names another slot
    assert refused(4, [n1, dataclasses.replace(n2, header=n2.header[:-1])])
    # a bucket without records has no neighbours to show, and one with records cannot pass for it
    nothing = opened(log, 4, bucket=BUCKET + 1).hit
    assert v.check(Opening(P.OUTBOUND, BUCKET + 1, 4, nothing), stream_of(log))["verified"]
    assert refused(4, [n1, n2], bucket=BUCKET + 1, hit=nothing)
    res = v.check(Opening(P.OUTBOUND, BUCKET, 4, dataclasses.replace(hit, pld_lens=[], pkt_digests=[])), stream_of(log))
    assert not res["verified"] and not res["checks"]["bkt_digest"]              # the records are bound to the bucket digest
    # a slot the bucket does not have
    for slot in (-1, PARAMS.num_slot):
        res = v.check(opened(log, slot), stream_of(log))
        assert not res["verified"] and not res["checks"]["slot"]


def test_charges():
    log = gapped_log([2, 3, 6])
    v = Verifier(MAC, PARAMS)
    assert v.fill_chance == 1 / 64 and v.predict(P.OUTBOUND, BUCKET, 3) == (1 / 64, None)
    # an empty slot pays for being empty, and nothing else
    empty = v.check(opened(log, 4), stream_of(log))["charge"]
    assert not empty.filled and math.isclose(empty.type, math.log2(64 / 63)) and empty.total == empty.type
    assert (empty.reference, empty.payload) == (0.0, None) and str(empty) == f"charge {math.log2(64 / 63):g} bits (type)"
    # a filled one pays for being filled, for the whole REFERENCE, and for its payload once a proof gives U
    filled = v.check(opened(log, 3), stream_of(log))["charge"]
    assert filled.filled and (filled.type, filled.reference, filled.payload) == (6.0, 64.0, None) and filled.total is None
    assert str(filled) == "charge 70 bits without the payload (type 6, reference 64)"
    filled.payload = 12.5
    assert filled.total == 82.5 and str(filled) == "charge 82.5 bits (type 6, reference 64, payload 12.5)"
    # every charge in one form: no exponent, whole bits with thousands separated from a thousand on
    assert str(Charge(True, 6.0, 64.0, 1.27867e11)) == "charge 127,867,000,070 bits (type 6, reference 64, payload 127,867,000,000)"
    assert [bits(x) for x in (0, 3e-7, 0.25, 999.5, 1234.5)] == ["0 bits", "0.0000003 bits", "0.25 bits", "999.5 bits",
                                                                 "1,234 bits"]
    # the fill chance is the verifier's setting
    quarter = Verifier(MAC, PARAMS, fill_chance=0.25)
    assert quarter.check(opened(log, 3), stream_of(log))["charge"].type == 2.0
    assert math.isclose(quarter.check(opened(log, 4), stream_of(log))["charge"].type, math.log2(4 / 3))
    # nothing is charged for an opening that did not verify, or in the input direction
    assert v.check(dataclasses.replace(opened(log, 3), slot=4), stream_of(log))["charge"] is None
    inbound = v.check(opened(log, 0, direction=P.INBOUND), stream_of(log))
    assert inbound["verified"] and inbound["charge"] is None

    class Scheduled(Verifier):                                                  # `predict` is where a schedule comes in
        def predict(self, direction, bucket, slot):
            return (0.5, P.Id(P.OUTBOUND, BUCKET, 3)) if slot in (3, 6) else (0.0, None)

    s = Scheduled(MAC, PARAMS)
    told = [s.check(opened(log, slot), stream_of(log))["charge"] for slot in (3, 6, 2, 4)]
    assert [(c.type, c.reference) for c in told] == [(1.0, 0.0), (1.0, 64.0), (math.inf, 64.0), (0.0, 0.0)]


def test_a_tunnel_packet_is_charged_the_most_its_payload_carries():
    """A tunnel packet references nothing, and no proof covers it: once its
    opening verifies, its charge is whole, its type and REFERENCE as opened
    and the worst case's payload part. An opening of it that does not
    verify is charged nothing here (`verify` charges it the worst case)."""
    log = gapped_log([2, 3, 6], tunnel={3})
    v = Verifier(MAC, PARAMS)
    res = v.check(opened(log, 3), stream_of(log))
    assert res["verified"] and res["reference"] == P.NO_REFERENCE and res["checks"]["reference"]
    c = res["charge"]
    assert c.filled and (c.type, c.reference, c.header, c.payload) == (6.0, REFERENCE_BITS, 0.0, v.worst_payload())
    assert c.total == 6 + 64 + 11_488 and str(c) == "charge 11,558 bits (type 6, reference 64, payload 11,488)"
    assert c.total < v.worst_case(P.OUTBOUND, BUCKET, 3).total                 # the opened header is not charged whole
    # a root next to it: its payload's part still comes with a proof
    assert v.check(opened(log, 2), stream_of(log))["charge"].payload is None
    op = opened(log, 3)
    res = v.check(dataclasses.replace(op, hit=dataclasses.replace(op.hit, pld_digest=bytes(32))), stream_of(log))
    assert not res["verified"] and not res["checks"]["pkt_digest"] and res["charge"] is None


def test_the_worst_case_is_the_most_a_slot_can_carry():
    log = gapped_log([2, 3, 6])
    v = Verifier(MAC, PARAMS)
    units = math.ceil(PARAMS.s_max / PARAMS.token_unit)
    c = v.worst_case(P.OUTBOUND, BUCKET, 4)
    q = v.fill_chance
    # type: the larger of filled and empty at the slot's fill chance, so at least what either opening pays
    assert c.filled is None and c.type == max(math.log2(1 / q), math.log2(1 / (1 - q)))
    assert c.type >= max(v.check(opened(log, slot), stream_of(log))["charge"].type for slot in (3, 4))
    likely = Verifier(MAC, PARAMS, fill_chance=0.75).worst_case(P.OUTBOUND, BUCKET, 4)
    assert math.isclose(likely.type, math.log2(1 / (1 - 0.75)))             # the empty side is the larger there
    # header: every field but the position, at full width, in place of the reference part
    assert UNOPENED_HEADER_BITS == 8 * P.HEADER_SIZE - POSITION_BITS and POSITION_BITS == REFERENCE_BITS
    assert (c.header, c.reference) == (UNOPENED_HEADER_BITS, 0.0) and c.header > REFERENCE_BITS
    # payload: every unit of the largest payload at the floor, a part of a unit as a whole one
    assert c.payload == units * math.log2(1 / UNIT_FLOOR) and UNIT_FLOOR == 2.0 ** -(8 * PARAMS.token_unit)
    assert v.worst_payload() == c.payload                   # the one figure, for a filled slot opened without a proof too
    short = Verifier(MAC, dataclasses.replace(PARAMS, s_max=PARAMS.s_max - 1))
    assert PARAMS.s_max % PARAMS.token_unit == 0                                     # its last unit is a part of one
    assert short.worst_case(P.OUTBOUND, BUCKET, 4).payload == short.worst_payload() == c.payload
    # a filled slot opened, its payload at its most: its type and REFERENCE as shown, so below the worst case
    filled = v.check(opened(log, 3), stream_of(log))["charge"]
    filled.payload = v.worst_payload()
    assert filled.total == filled.type + REFERENCE_BITS + c.payload < c.total
    assert c.total == c.type + c.header + c.payload
    assert str(c) == f"charge {bits(c.total)} (type {amount(c.type)}, header {amount(c.header)}, payload {amount(c.payload)})"
    # the slot's own prediction is what the type part is charged against
    assert v.worst_case(P.OUTBOUND, BUCKET, 3) == c and v.worst_case(P.OUTBOUND, BUCKET + 1, 0) == c
    # a lower floor charges more for each unit; a floor above uniform is no floor and is refused
    lower = Verifier(MAC, PARAMS, unit_floor=UNIT_FLOOR / 2)
    assert lower.worst_case(P.OUTBOUND, BUCKET, 4).payload == lower.worst_payload() == units * (math.log2(1 / UNIT_FLOOR) + 1)
    above = Verifier(MAC, PARAMS, unit_floor=UNIT_FLOOR * 2)
    with pytest.raises(ValueError, match="no floor"):
        above.worst_payload()
    for direction in P.DIRECTIONS:
        with pytest.raises(ValueError, match="no floor"):
            above.worst_case(direction, BUCKET, 4)
    # the input direction is not charged, as for an opened slot
    assert v.worst_case(P.INBOUND, BUCKET, 4) is None


def test_a_log_that_does_not_reproduce_its_certificate_is_not_opened():
    log = gapped_log([2, 3, 6])
    log.remove(P.Id(P.OUTBOUND, BUCKET, 3))                 # after its certificate: the log no longer gives OUTWARD
    lost = NotOpened(f"the log does not reproduce the outward commitment of the certificate for buckets "
                     f"0..{PARAMS.bkt_num - 1}")
    for bucket, slot in ((BUCKET, 3), (BUCKET, 2), (BUCKET, 4), (BUCKET + 1, 0)):   # anywhere in that interval
        op = build_opening(PARAMS, log, P.OUTBOUND, bucket, slot)
        assert op == lost and NotOpened.given(op.to_json()) == lost
    # the other direction's commitment still holds, and opens
    assert Verifier(MAC, PARAMS).check(opened(log, 0, direction=P.INBOUND), stream_of(log))["verified"]
    # beyond every certificate
    assert build_opening(PARAMS, log, P.OUTBOUND, PARAMS.bkt_num, 0) == NotOpened(f"no certificate covers bucket {PARAMS.bkt_num}")
    # an opening is no such answer
    assert NotOpened.given(build_opening(PARAMS, gapped_log([2]), P.OUTBOUND, BUCKET, 2).to_json()) is None


def test_a_reference_that_does_not_open_is_not_opened():
    async def main():
        async with Stack(PARAMS) as s:
            v = await certified_stack(s)
            resp = next(p for p in all_packets(s.fe_log, P.OUTBOUND) if p.reference.dir == P.INBOUND)
            assert v.check(build_opening(s.params, s.fe_log, P.OUTBOUND, resp.id.bucket, resp.id.slot),
                           stream_of(s.fe_log))["verified"]
            req = P.parse(s.fe_log.get(resp.reference))
            s.fe_log.remove(req.id)                                     # the request's packet, after its certificate
            op = build_opening(s.params, s.fe_log, P.OUTBOUND, resp.id.bucket, resp.id.slot)
            assert isinstance(op, NotOpened) and op.reason.startswith(
                f"the request packet in bucket {req.id.bucket} slot {req.id.slot}: the log does not reproduce the inward")
    run(main())


def test_tampering_is_caught():
    async def main():
        async with Stack(PARAMS) as s:
            v = await certified_stack(s)
            resp = all_packets(s.fe_log, P.OUTBOUND)[0]
            good = build_opening(s.params, s.fe_log, P.OUTBOUND, resp.id.bucket, resp.id.slot)
            assert v.check(good, stream_of(s.fe_log))["verified"]

            def failing(op):
                res = v.check(op, stream_of(s.fe_log))
                assert not res["verified"]
                return [k for k, ok in res["checks"].items() if not ok]

            h = good.hit
            bad_cert = dataclasses.replace(h.certificate, auth_tag=bytes(32))
            assert "certificate" in failing(dataclasses.replace(good, hit=dataclasses.replace(h, certificate=bad_cert)))
            digests = list(h.bkt_digests); digests[0] = bytes(32)
            assert "cert_digest" in failing(dataclasses.replace(good, hit=dataclasses.replace(h, bkt_digests=digests)))
            lens = list(h.pld_lens); lens[h.index] += 4
            assert "bkt_digest" in failing(dataclasses.replace(good, hit=dataclasses.replace(h, pld_lens=lens)))
            assert "pkt_digest" in failing(dataclasses.replace(good, hit=dataclasses.replace(h, pld_digest=bytes(32))))
            other = h.header[:3] + bytes([h.header[3] ^ 1]) + h.header[4:]      # a different PLD_LEN in the header
            assert "pkt_digest" in failing(dataclasses.replace(good, hit=dataclasses.replace(h, header=other)))
            assert "header" in failing(dataclasses.replace(good, slot=resp.id.slot + 1))    # a packet of another slot
            assert "slot" in failing(dataclasses.replace(good, slot=s.params.num_slot))
            assert "reference" in failing(dataclasses.replace(good, reference=None))     # a response must open its request
            r = good.reference
            assert "ref_pkt_digest" in failing(dataclasses.replace(good, reference=dataclasses.replace(r, pld_digest=bytes(32))))
            wrong = dataclasses.replace(r, index=r.index + 1)                        # not the record the ID names
            assert failing(dataclasses.replace(good, reference=wrong))
            # a certificate from another device, or with a bad nonce, is not an anchor
            assert not v.anchor(b"x" * 16, v.anchors[-1].certificate, 0, 1)["ok"]
            assert not Verifier(MAC, P.Params(device=9)).anchor(v.anchors[-1].nonce, v.anchors[-1].certificate, 0, 1)["ok"]
    run(main())


def suspect_log(n: int, taken, bkt_num: int | None = None, bucket_ms: float = 10):
    """A hand-made log of `n` buckets with one request packet each, every one
    of them a suspect, and a certificate over those the interlock `taken`
    (a bucket -> bool), and over empty buckets after them up to `bkt_num`."""
    bkt_num = bkt_num or n
    params = P.Params(num_slot=8, bkt_num=bkt_num, bucket_ms=bucket_ms)
    log = MemoryLog()
    suspects = [P.Id(P.INBOUND, b, 0) for b in range(n)]
    for id in suspects:
        log.record(P.Traffic(id, id, bytes(32), bytes([id.bucket % 256]) * 8).pack())
    inward = P.cert_digest(P.bkt_digest(P.parse(raw).record for raw in log.bucket(P.INBOUND, b) if taken(b))
                           for b in range(bkt_num))
    outward = P.cert_digest(P.bkt_digest([]) for _ in range(bkt_num))
    cert = P.Certificate(P.VERSION, params.device, 0, bkt_num, bytes(16), inward, outward, bytes(32)).signed(MAC)
    return params, log, cert, suspects


def test_resolve_tries_up_to_max_choices_ways():
    """One suspect a bucket gives two ways each. With 2 ** 12 = MAX_CHOICES
    ways, the one that settles it (none of them taken: every bucket lost)
    comes last and is found; one bucket more and the tries run out before
    it."""
    n = int(math.log2(MAX_CHOICES))
    assert 2 ** n == MAX_CHOICES
    params, log, cert, suspects = suspect_log(n, lambda b: False)
    assert resolve(params, log, cert, suspects) == suspects
    params, log, cert, suspects = suspect_log(n + 1, lambda b: False)
    with pytest.raises(TooManySuspects) as e:
        resolve(params, log, cert, suspects)
    assert (e.value.name, e.value.suspects, e.value.ways) == ("inward", n + 1, 2 * MAX_CHOICES)


def test_resolve_with_far_too_many_suspects_returns_at_once():
    """2 ** 64 ways: generated as tried, not built, so this returns at
    once, with nothing lost at the first try, with everything lost once
    MAX_CHOICES tries are used up."""
    t0 = time.monotonic()
    params, log, cert, suspects = suspect_log(64, lambda b: True)
    assert resolve(params, log, cert, suspects) == []
    params, log, cert, suspects = suspect_log(64, lambda b: False)
    with pytest.raises(TooManySuspects) as e:
        resolve(params, log, cert, suspects)
    assert e.value.ways == 2 ** 64
    assert time.monotonic() - t0 < 1.0


def tail_log(n: int, per: int, lost: dict[int, int]):
    """A hand-made log of `n` buckets of `per` request packets each, every
    one of them a suspect, and a certificate over what the interlock took:
    all of each bucket but the last `lost[b]` packets of bucket b."""
    params = P.Params(num_slot=8, bkt_num=n, bucket_ms=10)
    log = MemoryLog()
    suspects = [P.Id(P.INBOUND, b, s) for b in range(n) for s in range(per)]
    for id in suspects:
        log.record(P.Traffic(id, id, bytes(32), bytes([id.bucket % 256, id.slot]) * 8).pack())
    inward = P.cert_digest(P.bkt_digest(P.parse(raw).record for raw in log.bucket(P.INBOUND, b)[:per - lost.get(b, 0)])
                           for b in range(n))
    outward = P.cert_digest(P.bkt_digest([]) for _ in range(n))
    cert = P.Certificate(P.VERSION, params.device, 0, n, bytes(16), inward, outward, bytes(32)).signed(MAC)
    return params, log, cert, suspects


def test_resolve_finds_lost_tails_among_many_suspect_buckets():
    """20 buckets of 4 suspects each: 5 ** 20 ways, far more than
    MAX_CHOICES. Tried one bucket's tail first, then two buckets' tails,
    one bucket's lost tail is found, and so are two buckets' lost tails."""
    n, per = 20, 4
    assert (per + 1) ** n > 10 ** 6 * MAX_CHOICES
    params, log, cert, suspects = tail_log(n, per, {7: 2})
    assert resolve(params, log, cert, suspects) == [P.Id(P.INBOUND, 7, 2), P.Id(P.INBOUND, 7, 3)]
    params, log, cert, suspects = tail_log(n, per, {3: 1, 11: 3})
    assert resolve(params, log, cert, suspects) == [P.Id(P.INBOUND, 3, 3)] + [P.Id(P.INBOUND, 11, s) for s in (1, 2, 3)]


def test_resolve_stops_after_max_choices_tries(monkeypatch):
    """When the choice that settles a certificate lies beyond MAX_CHOICES
    tries (every one of 20 buckets lost all its packets), `resolve` tries
    exactly MAX_CHOICES and gives up: not settled. A loss no suspect
    explains is the same when there are more choices than that, and a
    mismatch (None) once every choice has been tried."""
    import ilstack.verifier as V
    tries = []
    digest = P.cert_digest
    monkeypatch.setattr(V.P, "cert_digest", lambda d: tries.append(1) or digest(d))
    params, log, cert, suspects = tail_log(20, 4, {b: 4 for b in range(20)})
    tries.clear()
    with pytest.raises(TooManySuspects) as e:
        resolve(params, log, cert, suspects, (P.INBOUND,))
    assert len(tries) == MAX_CHOICES and (e.value.suspects, e.value.ways) == (80, 5 ** 20)
    params, log, cert, suspects = tail_log(20, 4, {5: 1})               # bucket 5's last packet is lost,
    with pytest.raises(TooManySuspects):                                # but it is no suspect
        resolve(params, log, cert, [i for i in suspects if i != P.Id(P.INBOUND, 5, 3)], (P.INBOUND,))
    params, log, cert, suspects = tail_log(3, 4, {1: 1})                # 5 * 4 * 5 ways: all tried
    tries.clear()
    assert resolve(params, log, cert, [i for i in suspects if i != P.Id(P.INBOUND, 1, 3)], (P.INBOUND,)) is None
    assert len(tries) == 5 * 4 * 5


def test_a_mismatch_in_one_direction_outweighs_running_out_in_the_other():
    """Inward the tries run out before the choice that settles it; outward
    nothing reproduces the certificate at all: the certificate does not
    match (None), whatever the inward suspects did."""
    n = int(math.log2(MAX_CHOICES)) + 1
    params, log, cert, suspects = suspect_log(n, lambda b: False)
    with pytest.raises(TooManySuspects):
        resolve(params, log, cert, suspects)
    assert resolve(params, log, dataclasses.replace(cert, outward=bytes(32)), suspects) is None


def test_the_audit_tells_too_many_suspects_from_a_mismatch(caplog):
    """A certificate whose suspects allow more ways than are tried, none of
    the tried ones settling it, is not settled, and its warning says so; one
    that no choice of suspects reproduces does not match the log. Both count
    as mismatched."""
    from types import SimpleNamespace
    from harness import FORMAT, MASTER
    from ilstack.crypto import PairKeys
    from ilstack.frontend import Frontend
    n = int(math.log2(MAX_CHOICES))
    stats = []
    with caplog.at_level(logging.WARNING, logger="ilstack.frontend"):
        for buckets, kept in ((n + 1, n + 1), (2, 1)):            # too many ways; bucket 1's loss is no suspect's
            params, log, cert, suspects = suspect_log(buckets, lambda b: False)
            dispatcher = SimpleNamespace(certificate_listeners=[], suspects_in=lambda c, s=suspects[:kept]: s)
            fe = Frontend(params, dispatcher, PairKeys(MASTER), log, FORMAT)

            async def audited():
                fe._audit(cert)
                await fe.settled()
            asyncio.run(audited())
            stats.append((fe.stats.certificates_ok, fe.stats.certificates_mismatched, fe.stats.certificates_unsettled))
    msgs = [r.getMessage() for r in caplog.records if r.name == "ilstack.frontend"]
    assert msgs == [f"certificate for buckets 0..{n} not settled: too many suspects to settle (inward: {n + 1} suspects, "
                    f"{2 * MAX_CHOICES} ways, none of the first {MAX_CHOICES} tried matches)",
                    "certificate for buckets 0..1 does not match the log: ['inward']"]
    assert stats == [(0, 1, 1), (0, 1, 0)]


def test_the_main_loop_runs_on_while_a_certificate_is_settled():
    """A certificate whose search uses its whole budget at BKT_NUM 1000 (13
    buckets of one suspect each, 2 ** 13 ways): a task paced by the 1 ms
    bucket keeps its times while the frontend settles it, late by a small
    part of what the search takes in all, not by all of it."""
    from types import SimpleNamespace
    from harness import FORMAT, MASTER
    from ilstack.crypto import PairKeys
    from ilstack.frontend import Frontend
    n = int(math.log2(MAX_CHOICES)) + 1
    params, log, cert, suspects = suspect_log(n, lambda b: False, bkt_num=1000, bucket_ms=1)
    fe = Frontend(params, SimpleNamespace(certificate_listeners=[], suspects_in=lambda c: suspects),
                  PairKeys(MASTER), log, FORMAT)
    bucket = params.bucket_ms / 1000.0

    async def paced():
        late = []
        t0 = t = time.monotonic()
        asyncio.get_running_loop().call_soon(fe._audit, cert)            # as the dispatcher's receiver would
        while not fe.stats.certificates_mismatched:
            t += bucket
            await asyncio.sleep(max(0.0, t - time.monotonic()))
            late.append(time.monotonic() - t)
        return late, time.monotonic() - t0
    late, took = asyncio.run(paced())
    assert fe.stats.certificates_unsettled == 1                            # the whole budget tried
    assert took > 20 * bucket and max(late) < took / 5


def test_a_search_answers_for_the_log_as_it_was_when_made():
    """The log changes before a `Search` makes its tries (packets of the
    interval removed, in a suspect's bucket and in another): its answer is
    the one `resolve` gives on the log as it was when the search was made."""
    params, log, cert, suspects = tail_log(20, 4, {7: 2})
    want = resolve(params, log, cert, suspects)
    assert want == [P.Id(P.INBOUND, 7, 2), P.Id(P.INBOUND, 7, 3)]
    search = Search(params, log, cert, suspects)
    log.remove(P.Id(P.INBOUND, 7, 1))
    log.remove(P.Id(P.INBOUND, 3, 0))
    assert asyncio.run(search.result()) == want
