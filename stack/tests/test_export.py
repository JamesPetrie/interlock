import asyncio
import dataclasses
import hashlib
import itertools
import json
import os
import stat
import time

import pytest
from harness import EOS, MAC, MASTER, SUFFIX, Stack, answer, lock_clocks, prompt, run, stream_of

from ilstack import cli, messages as M, packet as P
from ilstack.crypto import derive_key
from ilstack.engines import Engine
from ilstack.export import ExportError, Unopenable, entries, export_entries, find, write_entry
from ilstack.log import FileLog, MemoryLog
from ilstack.tokenizers import MockTokenizer
from ilstack.verifier import Chain, ChainPacket, NotOpened, Verifier, build_chain, build_opening

PARAMS = P.Params(num_slot=8, bkt_num=10, bucket_ms=10)
MATERIALS = {derive_key(MASTER, c).hex() for c in range(64)}     # the pairs' key material under MASTER
LONG = list(range(1000, 2200)) + [EOS]          # a response of several packets


class Fixed(Engine):
    """Answers every request with the same tokens."""

    def __init__(self, tokens):
        self.tokens = tokens

    async def generate(self, tokens):
        return list(self.tokens)


async def certify(s: Stack) -> Verifier:
    """An anchor, and everything sent so far under a certificate in the
    frontend's log. The certificate echoing the nonce can end one bucket
    before the one the interlock latched the nonce in, and that bucket can
    hold the last packets sent: then the next certificate covers them."""
    v = Verifier(MAC, s.params)
    nonce = v.new_nonce()
    t0 = time.time()
    assert v.anchor(nonce, await s.fe.nonce(nonce, timeout=2), t0, time.time())["ok"]
    last = max(b for d in P.DIRECTIONS for b in s.fe_log.buckets(d))
    async with asyncio.timeout(2):
        while not any(c.covers(last) for c in s.fe_log.certificates):
            await s.fe.dispatcher.next_certificate()
    return v


def packets(log, direction, since=0):
    """The log's packets in `direction`, from bucket `since` on."""
    return [P.parse(raw) for b in log.buckets(direction) if b >= since for raw in log.bucket(direction, b)]


def position(pkt):
    """The bucket and the slot of a packet."""
    return pkt.id.bucket, pkt.id.slot


def refusal(log, pkt) -> str:
    with pytest.raises(ExportError) as e:
        export_entries(log, *position(pkt))
    return str(e.value)


def ids(hexes):
    return [P.Id.unpack(int(h, 16)) for h in hexes]


def public(entry):
    """What a proof made from the entry is checked against."""
    return {k: entry[k] for k in ("H1_in", "H1_out", "H2")}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def lists(params, log, pkt) -> Chain:
    """The two lists the prover sends with the proof of response packet `pkt`, as they arrive."""
    ex = find(log, *position(pkt))
    chain = build_chain(params, log, [p.id for p in ex.response], [p.id for p in ex.request])
    return Chain.from_json(json.loads(json.dumps(chain.to_json())))


def checked(v, params, log, pkt, chain=None) -> dict:
    """The verifier's check of the lists for `pkt`, after its opening."""
    op = build_opening(params, log, P.OUTBOUND, *position(pkt))
    assert v.check(op, stream_of(log))["verified"]
    return v.check_chain(op, lists(params, log, pkt) if chain is None else chain, stream_of(log))


def failed(res) -> set:
    assert not res["verified"] and res["values"] is None
    return {k for k, ok in res["checks"].items() if not ok}


def hand_log(*pkts, start=0, params=PARAMS):
    """A hand-made log: these packets, and one certificate from bucket `start` on."""
    log = MemoryLog()
    for p in pkts:
        log.record(p.pack())
    digests = {d: P.cert_digest(P.bkt_digest(P.parse(raw).record for raw in log.bucket(d, b))
                                for b in range(start, start + params.bkt_num)) for d in P.DIRECTIONS}
    log.certificate(P.Certificate(P.VERSION, params.device, start, params.bkt_num, bytes(16),
                                  digests[P.INBOUND], digests[P.OUTBOUND], bytes(32)).signed(MAC))
    return log


def test_entry_of_a_one_packet_pair():
    async def main():
        async with Stack(PARAMS) as s:
            await s.fe.complete(prompt([7, 8, 9]))
            v = await certify(s)
            (req,), (resp,) = packets(s.fe_log, P.INBOUND), packets(s.fe_log, P.OUTBOUND)
            bucket, slot = position(resp)
            (e,) = export_entries(s.fe_log, bucket, slot)                 # a first packet: one proof
            assert e["proof"] == "challenged"
            assert e["tokens_in"] == prompt([7, 8, 9]) and e["tokens_out"] == answer([7, 8, 9])
            material = bytes.fromhex(e["key_material"])
            assert e["key_material"] in MATERIALS and e["key_material"] == e["key"] + e["iv_in"] + e["iv_out"]
            assert e["H2"] == hashlib.sha256(material).hexdigest() == req.key_commit.hex()
            assert e["ct_in"] == req.payload.hex() and e["ct_out"] == resp.payload.hex()
            assert e["H1_in"] == P.pld_digest(req.payload).hex() and e["H1_out"] == P.pld_digest(resp.payload).hex()
            assert ids(e["ids_in"]) == [req.id] and ids(e["ids_out"]) == [resp.id]
            assert (e["bucket"], e["slot"]) == (bucket, slot)
            # the values the verifier takes from the lists it has checked are the entry's
            res = checked(v, s.params, s.fe_log, resp)
            assert res["verified"] and res["values"] == [public(e)]
            json.dumps(e)
    run(main())


def test_no_packet_nothing_to_export():
    async def main():
        async with Stack(PARAMS) as s:
            await s.fe.complete(prompt([7, 8, 9]))
            await certify(s)
            (resp,) = packets(s.fe_log, P.OUTBOUND)
            bucket, slot = position(resp)
            assert export_entries(s.fe_log, bucket, slot + 1) is None                      # an empty slot
            empty = next(b for c in s.fe_log.certificates for b in range(c.bkt_start, c.bkt_start + c.bkt_num)
                         if not s.fe_log.bucket(P.OUTBOUND, b))
            assert export_entries(s.fe_log, empty, 0) is None and find(s.fe_log, empty, 0) is None
    run(main())


def test_every_packet_of_a_long_response_to_a_long_request():
    async def main():
        async with Stack(PARAMS, engine=Fixed(LONG)) as s:
            since = await lock_clocks(s)                                        # a request and a response of several packets
            asked = prompt(range(1000, 1500))
            await s.fe.complete(asked)
            v = await certify(s)
            request, response = packets(s.fe_log, P.INBOUND, since), packets(s.fe_log, P.OUTBOUND, since)
            assert len(request) == 2 and len(response) >= 3
            ct_in = b"".join(p.payload for p in request)
            for i, pkt in enumerate(response):
                made = export_entries(s.fe_log, *position(pkt))
                # a first packet: one proof. A later one: two, with the packet and before it
                assert [e["proof"] for e in made] == (["challenged", "before"] if i else ["challenged"])
                for e, covered in zip(made, (response[:i + 1], response[:i])):
                    ct_out = b"".join(p.payload for p in covered)
                    assert e["tokens_in"] == asked and e["tokens_out"] == LONG[:len(ct_out) // M.UNIT]
                    assert e["ct_in"] == ct_in.hex() and e["ct_out"] == ct_out.hex()
                    assert e["H1_in"] == sha(ct_in) and e["H1_out"] == sha(ct_out)
                    assert ids(e["ids_in"]) == [p.id for p in request] and ids(e["ids_out"]) == [p.id for p in covered]
                    assert e["key_material"] == made[0]["key_material"] and e["key_material"] in MATERIALS
                    assert e["H2"] == request[0].key_commit.hex() and (e["bucket"], e["slot"]) == position(pkt)
                # the verifier follows the lists to the same values, one set per proof
                res = checked(v, s.params, s.fe_log, pkt)
                assert res["verified"], res["checks"]
                assert res["values"] == [public(e) for e in made]
            assert response[-1].payload != response[0].payload                  # what follows a packet is not in its entry
            assert len(export_entries(s.fe_log, *position(response[0]))[0]["tokens_out"]) < len(LONG)
    run(main())


def test_with_packet_tokens_every_packet_of_a_response():
    async def main():
        fmt = MockTokenizer().format(64, packet_tokens=16)
        async with Stack(PARAMS, fmt=fmt) as s:
            since = await lock_clocks(s)                                        # a response of several packets
            body = list(range(1000, 1039))                                      # the EOS is the 40th token, in the third packet
            await s.fe.complete(prompt(body))
            await s.fe.complete(prompt([7, 8, 9]))                              # and a response of one full packet
            v = await certify(s)
            *response, short = packets(s.fe_log, P.OUTBOUND, since)
            assert [len(p.payload) for p in response + [short]] == [16 * M.UNIT] * 4
            sent = list(itertools.islice(itertools.cycle(body[::-1] + [EOS]), 48))      # past the EOS, to the packet's end
            for i, pkt in enumerate(response):
                made = export_entries(s.fe_log, *position(pkt))
                assert [e["tokens_out"] for e in made] == ([sent[:16 * (i + 1)], sent[:16 * i]] if i else [sent[:16]])
                assert all(e["tokens_in"] == prompt(body) for e in made)
                res = checked(v, s.params, s.fe_log, pkt)
                assert res["verified"] and res["values"] == [public(e) for e in made]
            (e,) = export_entries(s.fe_log, *position(short))
            assert e["tokens_out"] == list(itertools.islice(itertools.cycle([9, 8, 7, EOS]), 16))
            assert checked(v, s.params, s.fe_log, short)["values"] == [public(e)]
    run(main())


def test_exchanges_at_the_same_time_each_keep_their_own_chain():
    async def main():
        async with Stack(PARAMS) as s:
            since = await lock_clocks(s)                                        # requests and responses of several packets
            bodies = [list(range(1000 * k, 1000 * k + 700)) for k in (1, 2, 3)]
            await asyncio.gather(*(s.fe.complete(prompt(b)) for b in bodies),
                                 *(s.fe.complete(prompt([i] * 3)) for i in range(1, 5)))
            v = await certify(s)
            out = packets(s.fe_log, P.OUTBOUND, since)
            first = [p for p in out if p.reference.dir == P.INBOUND]
            assert len(first) == 7 and len(out) >= 7 + 3
            materials = set()
            for pkt in out:
                made = export_entries(s.fe_log, *position(pkt))
                assert len(made) == (1 if pkt in first else 2)
                body = made[0]["tokens_in"][:-len(SUFFIX)]
                assert body in bodies or body in [[i] * 3 for i in range(1, 5)]
                for e in made:
                    assert e["tokens_in"] == prompt(body) and e["tokens_out"] == answer(body)[:len(e["tokens_out"])]
                assert ids(made[0]["ids_out"])[-1] == pkt.id and ids(made[-1]["ids_out"])[-1].order <= pkt.id.order
                assert checked(v, s.params, s.fe_log, pkt)["values"] == [public(e) for e in made]
                materials.add(made[0]["key_material"])
            assert len(materials) == 7                                          # a key per exchange
    run(main())


def test_an_entry_holds_one_pairs_key_and_never_the_master_secret():
    async def main():
        async with Stack(PARAMS, engine=Fixed(LONG)) as s:
            await s.fe.complete(prompt([7, 8, 9]))
            await s.fe.complete(prompt([1, 2, 3]))
            await certify(s)
            made = [e for p in packets(s.fe_log, P.OUTBOUND) for e in export_entries(s.fe_log, *position(p))]
            assert len(made) > 6 and len({e["key_material"] for e in made}) == 2
            for e in made:
                assert MASTER.hex() not in json.dumps(e)
                assert e["key_material"] in MATERIALS and e["key_material"] == e["key"] + e["iv_in"] + e["iv_out"]
                assert hashlib.sha256(bytes.fromhex(e["key_material"])).hexdigest() == e["H2"]
                assert sorted(e) == sorted(["bucket", "slot", "proof", "ids_in", "ids_out", "tokens_in", "tokens_out",
                                            "key_material", "key", "iv_in", "iv_out", "H2", "ct_in", "ct_out", "H1_in", "H1_out"])
    run(main())


def test_lists_that_are_not_the_chain_fail():
    async def main():
        async with Stack(PARAMS, engine=Fixed(LONG)) as s:
            since = await lock_clocks(s)                                        # a request and a response of several packets
            await s.fe.complete(prompt(range(1000, 1500)))
            await s.fe.complete(prompt([7, 8, 9]))
            v = await certify(s)
            response = packets(s.fe_log, P.OUTBOUND, since)
            n = len(response) // 2
            assert n >= 3 and len(packets(s.fe_log, P.INBOUND, since)) == 3
            last, others = response[2], response[n]                             # the third packet of the first response
            good, other = lists(s.params, s.fe_log, last), lists(s.params, s.fe_log, others)
            r, q = good.response, good.request
            assert len(r) == 3 and len(q) == 2 and len(other.request) == 1

            def check(response_list, request_list, pkt=last):
                return failed(checked(v, s.params, s.fe_log, pkt, Chain(response_list, request_list)))

            assert checked(v, s.params, s.fe_log, last, good)["verified"]
            # a packet left out
            assert check(r[1:], q) == {"chain_links"}
            assert check(r[:1] + r[2:], q) == {"chain_links"}
            assert check(r, q[:1]) == {"chain_links"}
            assert check(r, q[1:]) == {"chain_root"}                            # the lists end before the root
            assert check(r, []) == {"chain_lists"} and check([], q) == {"chain_lists"}
            # out of order
            assert check([r[1], r[0], r[2]], q) == {"chain_links"}
            assert check(r, q[::-1]) == {"chain_links", "chain_root"}
            # the lists of another packet: the one before, and the same response to another request
            assert check(r[:2], q) == {"chain_hit"}
            assert check(r, q, pkt=response[1]) == {"chain_hit"}
            assert check(r, other.request) == {"chain_links"}
            # which list a packet is in comes from its direction
            assert check(r, q + r[:1]) == {"request2_header"}
            assert check(q[1:] + r, q[:1]) == {"response0_header"}
            # the ciphertext is the opened packet's
            flipped = ChainPacket(r[2].opening, r[2].ciphertext[:-1] + bytes([r[2].ciphertext[-1] ^ 1]))
            assert check(r[:2] + [flipped], q) == {"response2_ciphertext"}
            assert check(r[:2] + [ChainPacket(r[2].opening, r[2].ciphertext[:-M.UNIT])], q) == {"response2_ciphertext"}
            assert check([ChainPacket(r[0].opening, r[1].ciphertext), ChainPacket(r[1].opening, r[0].ciphertext), r[2]],
                         q) == {"response0_ciphertext", "response1_ciphertext"}
            assert check(r, [ChainPacket(q[0].opening, q[1].ciphertext), q[1]]) == {"request0_ciphertext"}
            # an opening that is not the packet's own
            lied = ChainPacket(Chain.from_json(good.to_json()).response[0].opening, r[0].ciphertext)
            lied.opening.pld_digest = P.pld_digest(b"another payload")
            assert "response0_pkt_digest" in check([lied] + r[1:], q)
    run(main())


def test_chains_that_are_refused():
    IN, OUT = P.INBOUND, P.OUTBOUND
    a, b = bytes([1]) * 32, bytes([2]) * 32
    v = Verifier(MAC, PARAMS)

    def pkt(direction, bucket, slot, reference=None, key=P.NO_KEY, payload=b"data"):
        id = P.Id(direction, bucket, slot)
        return P.Traffic(id, reference or id, key, payload)

    def no(log, bucket, slot) -> str:
        with pytest.raises(ExportError) as e:
            export_entries(log, bucket, slot)
        return str(e.value)

    def check(log, response, request):
        op = build_opening(PARAMS, log, OUT, *position(response[-1]))
        assert v.check(op, stream_of(log))["verified"]
        return failed(v.check_chain(op, build_chain(PARAMS, log, [p.id for p in response], [p.id for p in request]), stream_of(log)))

    # the request's packets under two keys
    q0 = pkt(IN, 1, 0, key=a)
    q1 = pkt(IN, 1, 1, q0.id, b)
    r0 = pkt(OUT, 3, 0, q1.id)
    r1 = pkt(OUT, 3, 1, r0.id)
    log = hand_log(q0, q1, r0, r1)
    found = find(log, 3, 1)
    assert found.response == [r0, r1] and found.request == [q0, q1]
    assert no(log, 3, 1) == "the request's packets carry different KEY_COMMITs"
    with pytest.raises(ExportError, match="different KEY_COMMITs"):
        entries(log, found)
    assert check(log, [r0, r1], [q0, q1]) == {"chain_key_commit"}
    # a request without a key (the opening fails on that already), and one whose key the log does not know
    q = pkt(IN, 1, 0)
    log = hand_log(q, pkt(OUT, 3, 0, q.id))
    assert no(log, 3, 0) == "the log has no key material for the request's KEY_COMMIT"
    assert not v.check(build_opening(PARAMS, log, OUT, 3, 0), stream_of(log))["checks"]["ref_key_commit"]
    q = pkt(IN, 1, 0, key=a)
    assert no(hand_log(q, pkt(OUT, 3, 0, q.id)), 3, 0) == "the log has no key material for the request's KEY_COMMIT"
    # a response that references no request
    alone = pkt(OUT, 2, 0)
    log = hand_log(alone)
    assert no(log, 2, 0) == "the response packet in bucket 2 slot 0 references no request"
    assert failed(v.check_chain(build_opening(PARAMS, log, OUT, 2, 0), build_chain(PARAMS, log, [alone.id], []), stream_of(log))) == {"chain_lists"}
    # a request that goes on from an earlier response: more than one key, not covered
    q = pkt(IN, 4, 0, alone.id, a)
    r = pkt(OUT, 6, 0, q.id)
    log = hand_log(alone, q, r)
    assert no(log, 6, 0) == "the request continues an earlier exchange"
    assert check(log, [r], [q]) == {"chain_root"}
    # a packet of the chain that is not there, is later than the one that references it, or is under no certificate
    log = hand_log(pkt(OUT, 3, 0, P.Id(IN, 1, 0)))
    assert no(log, 3, 0) == "the request packet in bucket 1 slot 0 is not in the log"
    assert build_chain(PARAMS, log, [P.Id(OUT, 3, 0)], [P.Id(IN, 1, 0)]) == NotOpened(
        "the request packet in bucket 1 slot 0 is not in the log")
    with pytest.raises(Unopenable):                             # one the prover answers "not opened" for
        find(log, 3, 0)
    q = pkt(IN, 5, 0, key=a)
    assert no(hand_log(q, pkt(OUT, 3, 0, q.id)), 3, 0) == "the packet in bucket 3 slot 0 references a later one"
    q = pkt(IN, 5, 0, key=a)
    r = pkt(OUT, 12, 0, q.id)
    log = hand_log(q, r, start=10)
    assert no(log, 12, 0) == "no certificate covers bucket 5"
    assert build_chain(PARAMS, log, [r.id], [q.id]) == NotOpened("the request packet in bucket 5 slot 0: no certificate covers bucket 5")
    with pytest.raises(Unopenable):
        find(log, 12, 0)


def exchange(other: str | None = None):
    """A hand-made log of one exchange, and its packets by name: request
    packets q0, q1 under one key, response packets r0, r1. With `other`,
    that packet carries another payload of the same length: a second stream
    of the same device, holding another exchange at the same positions under
    certificates with valid tags and the same bucket numbers."""
    IN, OUT, key = P.INBOUND, P.OUTBOUND, bytes([1]) * 32
    q0 = P.Traffic(P.Id(IN, 1, 0), P.Id(IN, 1, 0), key, b"ask!")
    q1 = P.Traffic(P.Id(IN, 1, 1), q0.id, key, b"more")
    r0 = P.Traffic(P.Id(OUT, 3, 0), q1.id, payload=b"said")
    r1 = P.Traffic(P.Id(OUT, 3, 1), r0.id, payload=b"done")
    pkts = {"q0": q0, "q1": q1, "r0": r0, "r1": r1}
    if other is not None:
        pkts[other] = dataclasses.replace(pkts[other], payload=b"else")
    return hand_log(*pkts.values()), pkts


def test_a_reference_opened_under_another_streams_certificate_fails():
    v = Verifier(MAC, PARAMS)
    ours, _ = exchange()
    theirs, _ = exchange("q1")
    assert ours.certificates[0].pack() != theirs.certificates[0].pack()
    op, their_op = (build_opening(PARAMS, log, P.OUTBOUND, 3, 0) for log in (ours, theirs))
    assert v.check(op, stream_of(ours))["verified"] and v.check(their_op, stream_of(theirs))["verified"]
    # the response's REFERENCE names (IN, 1, 1); the other stream's request there passes everything but the stream
    swapped = dataclasses.replace(op, reference=their_op.reference)
    res = v.check(swapped, stream_of(ours))
    assert not res["verified"] and {k for k, ok in res["checks"].items() if not ok} == {"ref_stream"}
    # and a reference into an interval without a certificate of the stream
    res = v.check(op, lambda bucket: None if bucket == 1 else stream_of(ours)(bucket))
    assert {k for k, ok in res["checks"].items() if not ok} == {"ref_stream"}


def test_packets_of_the_lists_opened_under_another_streams_certificate_fail():
    v = Verifier(MAC, PARAMS)
    ours, pkts = exchange()
    ids = [pkts["r0"].id, pkts["r1"].id], [pkts["q0"].id, pkts["q1"].id]
    op = build_opening(PARAMS, ours, P.OUTBOUND, 3, 1)
    good = build_chain(PARAMS, ours, *ids)
    assert v.check(op, stream_of(ours))["verified"] and v.check_chain(op, good, stream_of(ours))["verified"]
    for other, which in (("q0", "request"), ("r0", "response")):
        theirs, _ = exchange(other)
        their_chain = build_chain(PARAMS, theirs, *ids)
        assert v.check_chain(build_opening(PARAMS, theirs, P.OUTBOUND, 3, 1), their_chain, stream_of(theirs))["verified"]
        # the other stream's packet in its place: same ID, REFERENCE and KEY_COMMIT, its own ciphertext
        mixed = Chain(list(good.response), list(good.request))
        getattr(mixed, which)[0] = getattr(their_chain, which)[0]
        assert failed(v.check_chain(op, mixed, stream_of(ours))) == {f"{which}0_stream"}


def test_wrong_keys_and_uncertified_buckets_are_refused():
    async def main():
        async with Stack(PARAMS) as s:
            await s.fe.complete(prompt([7, 8, 9]))
            await certify(s)
            (resp,) = packets(s.fe_log, P.OUTBOUND)
            s.fe_log.key_material = lambda key_commit: derive_key(bytes(32), 0)    # a log whose material is not the request's
            assert refusal(s.fe_log, resp) == "the log's key material does not give the request's KEY_COMMIT"
            del s.fe_log.key_material
            assert export_entries(s.fe_log, *position(resp))
            last = s.fe_log.certificates[-1]
            with pytest.raises(ExportError, match="no certificate covers"):
                export_entries(s.fe_log, last.bkt_start + last.bkt_num + 1000, 0)
            with pytest.raises(ExportError):
                export_entries(s.fe_log, resp.id.bucket, -1)
    run(main())


def test_the_entry_file_is_its_owners_only(tmp_path):
    path = tmp_path / "entry.json"
    old = os.umask(0)
    try:
        write_entry(str(path), {"key_material": "00"})
        path.write_text("{}")                                                   # replacing one keeps it private, too
        os.chmod(path, 0o644)
        write_entry(str(path), {"key_material": "01"})
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"key_material": "01"}
    assert os.listdir(tmp_path) == ["entry.json"]


def ilstack(*argv):
    """`ilstack ...`: its exit status, or its last words."""
    try:
        cli.main(list(argv))
    except SystemExit as e:
        return e.code
    return 0


def test_export_command(tmp_path, capsys, monkeypatch):
    """The export takes the key material from the log: no key file anywhere."""
    monkeypatch.chdir(tmp_path)
    log_dir, out = str(tmp_path / "log"), tmp_path / "out" / "entry.json"
    out.parent.mkdir()
    before = out.parent / "entry.before.json"
    found = {}

    async def main():
        store = FileLog(log_dir)
        async with Stack(PARAMS, fe_log=store, engine=Fixed(list(range(1000, 1500)) + [EOS])) as s:
            await s.fe.complete(prompt([7, 8, 9]))
            await certify(s)
            *_, first, later = packets(store, P.OUTBOUND)                       # the whole send: before the lock, one packet
            found["first"], found["later"] = position(first), position(later)
            found["tokens"] = len(first.payload) // M.UNIT
            s.co.engine = Fixed([5, 6, EOS])
            await s.fe.complete(prompt([7, 8, 9]))
            await certify(s)
            resp = packets(store, P.OUTBOUND)[-1]
            found["short"] = position(resp)
            found["past"] = (resp.id.bucket, resp.id.slot + 1)                  # the slot after the bucket's last packet
            assert store.buckets(P.OUTBOUND) == sorted({p.id.bucket for p in packets(store, P.OUTBOUND)})
    run(main())

    def export(where, *more):
        return ilstack("export", "--log-dir", log_dir, "--out", str(out),
                       "--bucket", str(where[0]), "--slot", str(where[1]), *more)

    assert sorted(os.listdir(tmp_path)) == ["log", "out"]                       # no keys directory
    assert export(found["past"], "--keys", str(tmp_path)) == 2                  # and no option for one
    assert export(found["past"]) == 3 and os.listdir(out.parent) == []          # no packet: nothing written
    capsys.readouterr()
    assert export(found["short"]) == 0
    assert stat.S_IMODE(out.stat().st_mode) == 0o600 and os.listdir(out.parent) == ["entry.json"]
    entry = json.loads(out.read_text())
    assert entry["tokens_in"] == prompt([7, 8, 9]) and entry["tokens_out"] == [5, 6, EOS]
    assert entry["key_material"] in MATERIALS and "counter" not in entry
    assert hashlib.sha256(bytes.fromhex(entry["key_material"])).hexdigest() == entry["H2"]
    said = capsys.readouterr()
    assert "one proof" in said.out
    assert entry["key_material"] not in said.out + said.err and entry["key"] not in said.out + said.err
    # the first packet of a longer response: one entry, that packet's part of the response
    assert export(found["first"]) == 0 and os.listdir(out.parent) == ["entry.json"]
    entry = json.loads(out.read_text())
    assert entry["proof"] == "challenged" and entry["tokens_out"] == list(range(1000, 1000 + found["tokens"]))
    # a later packet: two entries, with the packet and before it
    assert export(found["later"]) == 0 and sorted(os.listdir(out.parent)) == ["entry.before.json", "entry.json"]
    assert stat.S_IMODE(out.stat().st_mode) == stat.S_IMODE(before.stat().st_mode) == 0o600
    whole, part = json.loads(out.read_text()), json.loads(before.read_text())
    assert (whole["proof"], part["proof"]) == ("challenged", "before")
    assert whole["tokens_out"] == list(range(1000, 1500)) + [EOS] and part["tokens_out"] == entry["tokens_out"]
    assert whole["key_material"] == part["key_material"] and MASTER.hex() not in out.read_text() + before.read_text()
    said = capsys.readouterr()
    assert "two proofs" in said.out and str(before) in said.out
    assert whole["key_material"] not in said.out + said.err and whole["key"] not in said.out + said.err
    # a directory that holds no log is refused, and left as it was
    assert "not a frontend log directory" in ilstack("export", "--log-dir", str(tmp_path / "nope"),
                                                     "--out", str(out), "--bucket", "0", "--slot", "0")
    assert not (tmp_path / "nope").exists()
    # a log whose keys.bin holds a record that does not hash to its KEY_COMMIT is refused, with nothing written
    os.remove(out)
    os.remove(before)
    with open(os.path.join(log_dir, "keys.bin"), "ab") as f:
        f.write(bytes(72))
    said = ilstack("export", "--log-dir", log_dir, "--out", str(out), "--bucket", str(found["short"][0]),
                   "--slot", str(found["short"][1]))
    assert "keys.bin: not opened" in said and os.listdir(out.parent) == []


def test_export_challenged_exports_every_response_packet_a_verify_run_opened(tmp_path, capsys):
    """deploy/export-challenged.py: verify's output read for its challenges that opened a response packet (not empty
    slots, tunnel packets or challenges without an opening; a position drawn again once), each exported as `ilstack
    export` would, the log opened once; the entries' paths in entries.txt; nothing of their content printed."""
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "export_challenged", os.path.join(os.path.dirname(__file__), "..", "deploy", "export-challenged.py"))
    xc = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(xc)
    log_dir, out = str(tmp_path / "log"), tmp_path / "out"
    found = {}

    async def main():
        store = FileLog(log_dir)
        async with Stack(PARAMS, fe_log=store, engine=Fixed(list(range(1000, 1500)) + [EOS])) as s:
            await s.fe.complete(prompt([7, 8, 9]))
            s.co.engine = Fixed([5, 6, EOS])
            await s.fe.complete(prompt([7, 8, 9]))
            await certify(s)
            *_, found["first"], found["later"], found["short"] = packets(store, P.OUTBOUND)
            found["request"] = packets(store, P.INBOUND)[-1]
    run(main())

    def line(i, pkt, said="VERIFIED; charge 6 bits"):
        return f"challenge {i}: bucket {pkt.id.bucket} slot {pkt.id.slot}: packet {pkt.id} -> {pkt.reference}: {said}\n"
    later, short = found["later"], found["short"]
    empty = (later.id.bucket, later.id.slot + 1)
    verify_out = tmp_path / "verify.out"
    verify_out.write_text(
        "anchored period: anchors 1 and 2 of the anchor log, stream 1\n"
        + line(1, later)
        + f"challenge 2: bucket {empty[0]} slot {empty[1]}: empty: VERIFIED; slot 0.02 bits\n"
        + line(3, short)
        + line(4, later)                                                        # drawn again
        + line(5, short, "VERIFIED; a tunnel packet, which no proof covers; 9 bits").replace(f"slot {short.id.slot}:",
                                                                                            f"slot {short.id.slot + 1}:")
        + "challenge 6: bucket 7 slot 1: NO CERTIFICATE (none of the stream for buckets 0..9); 9 bits\n"
        + "6/6 verified, 1 no certificate\n")
    assert xc.main([str(verify_out), log_dir, str(out)]) == 0
    said = capsys.readouterr().out
    names = [f"c1-b{later.id.bucket}-s{later.id.slot}.json", f"c1-b{later.id.bucket}-s{later.id.slot}.before.json",
             f"c3-b{short.id.bucket}-s{short.id.slot}.json"]
    assert (out / "entries.txt").read_text() == "".join(f"{out / n}\n" for n in names)
    assert sorted(os.listdir(out)) == sorted(names + ["entries.txt"])
    for n in names:
        assert stat.S_IMODE((out / n).stat().st_mode) == 0o600
    whole, part, one = (json.loads((out / n).read_text()) for n in names)
    assert (whole["proof"], part["proof"], one["proof"]) == ("challenged", "before", "challenged")
    assert whole["tokens_out"] == list(range(1000, 1500)) + [EOS] and one["tokens_out"] == [5, 6, EOS]
    assert [e["tokens_in"] for e in (whole, part, one)] == [prompt([7, 8, 9])] * 3
    assert export_entries(FileLog(log_dir), later.id.bucket, later.id.slot) == [whole, part]       # as `export` makes them
    assert said.count("challenge ") == 2 and "challenge 1: " in said and "challenge 3: " in said
    assert "export-challenged: 2 of 2 challenged response packets exported, 3 entries, in " in said
    for e in (whole, one):
        assert e["key_material"] not in said and e["key"] not in said
    # a challenged packet the log does not hold: the others exported, exit 1; none at all: 3; the input direction: 1
    verify_out.write_text(line(1, short) + line(2, short).replace(f"bucket {short.id.bucket} ", "bucket 99999 "))
    assert xc.main([str(verify_out), log_dir, str(tmp_path / "out2")]) == 1
    said = capsys.readouterr().out
    assert "challenge 2: bucket 99999 " in said and ("not exported" in said or "nothing exported" in said)
    assert "1 of 2 challenged response packets exported, 1 entries" in said
    verify_out.write_text(f"challenge 1: bucket {empty[0]} slot {empty[1]}: empty: VERIFIED; slot 0.02 bits\n")
    assert xc.main([str(verify_out), log_dir, str(tmp_path / "out3")]) == 3
    assert not (tmp_path / "out3").exists()
    verify_out.write_text("slot charges: none, an inbound slot carries none (only slots in the output direction do)\n"
                          + line(1, found["request"]))
    assert xc.main([str(verify_out), log_dir, str(tmp_path / "out4")]) == 1
    assert "challenges in the input direction" in capsys.readouterr().err
