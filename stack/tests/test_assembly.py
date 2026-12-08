from ilstack import crypto, messages as M, packet as P
from ilstack.assembly import Assembler, encrypt

MASTER = bytes(range(32))
KEYS = crypto.PairKeys(MASTER)
FMT = M.Format((90, 91), frozenset({99}), 50)                   # suffix 90 91 ends a request; EOS 99 or 50 tokens a response


def chain(direction, bucket, payloads, key_commit=P.NO_KEY, reference=None):
    """Packets of one message, consecutive slots in one bucket."""
    out, prev = [], reference
    for slot, payload in enumerate(payloads):
        id = P.Id(direction, bucket, slot)
        out.append(P.Traffic(id, prev if prev is not None else id, key_commit, payload))
        prev = id
    return out


def request(pair, bucket, tokens, s_max):
    return chain(P.INBOUND, bucket, encrypt(pair.key, P.INBOUND, FMT.request_payloads(tokens, s_max)), pair.commit)


def test_single_and_multi_packet_messages():
    pair = KEYS.new_pair()
    co = Assembler(P.INBOUND, lambda pkt: KEYS.lookup(pkt.key_commit).key, FMT.request_complete)
    (pkt,) = request(pair, 1, [7, 8, 9, 90, 91], 1436)
    msg = co.feed(pkt)
    assert msg is not None and msg.tokens == [7, 8, 9, 90, 91]
    assert (msg.first, msg.last, msg.reference, msg.key, msg.key_commit) == (pkt.id, pkt.id, pkt.id, pair.key, pair.commit)
    big = list(range(100, 2100)) + [90, 91]
    pkts = request(pair, 2, big, 1436)
    assert len(pkts) == 6
    assert all(co.feed(p) is None for p in pkts[:-1])
    msg = co.feed(pkts[-1])
    assert msg.tokens == big and msg.first == pkts[0].id and msg.last == pkts[-1].id
    assert co.stats.messages == 2 and not co._open


def test_request_completes_at_the_generation_prompt_on_a_packet_boundary():
    pair = KEYS.new_pair()
    co = Assembler(P.INBOUND, lambda pkt: pair.key, FMT.request_complete)
    # by hand, three packets: the suffix split across the first two, then whole at the end of the third
    payloads = [M.encode([1, 2, 90]), M.encode([91, 3]), M.encode([4, 90, 91])]
    pkts = chain(P.INBOUND, 1, encrypt(pair.key, P.INBOUND, payloads), pair.commit)
    assert [co.feed(p) for p in pkts[:2]] == [None, None]       # 90 | 91 3: no packet ends with the suffix
    assert co.feed(pkts[2]).tokens == [1, 2, 90, 91, 3, 4, 90, 91]
    # a packet ending with the suffix ends the message, even if more was meant to follow
    early = chain(P.INBOUND, 2, encrypt(pair.key, P.INBOUND, [M.encode([1, 90, 91]), M.encode([5, 90, 91])]), pair.commit)
    assert co.feed(early[0]).tokens == [1, 90, 91]
    assert FMT.request_complete([90, 91]) and not FMT.request_complete([91, 90]) and not FMT.request_complete([])


def test_response_completes_on_eos_or_at_max_new_tokens():
    pair = KEYS.new_pair()
    req_last = P.Id(P.INBOUND, 5, 3)
    fe = Assembler(P.OUTBOUND, lambda pkt: pair.key if pkt.reference == req_last else None, FMT.response_complete)
    pkts = chain(P.OUTBOUND, 6, encrypt(pair.key, P.OUTBOUND, FMT.response_payloads([1, 2, 3, 99], 8)), reference=req_last)
    assert len(pkts) == 2
    assert fe.feed(pkts[0]) is None
    msg = fe.feed(pkts[1])
    assert msg.tokens == [1, 2, 3, 99] and msg.reference == req_last
    at_max = list(range(200, 250))                              # 50 tokens, no EOS
    pkts = chain(P.OUTBOUND, 7, encrypt(pair.key, P.OUTBOUND, FMT.response_payloads(at_max, 64)), reference=req_last)
    assert len(pkts) == 4 and [fe.feed(p) for p in pkts[:-1]] == [None] * 3 and fe.feed(pkts[-1]).tokens == at_max
    # past the max is malformed
    over = chain(P.OUTBOUND, 8, encrypt(pair.key, P.OUTBOUND, [M.encode(list(range(200, 251)))]), reference=req_last)
    assert fe.feed(over[0]) is None and fe.stats.malformed == 1
    stray = chain(P.OUTBOUND, 9, [bytes(16)], reference=P.Id(P.INBOUND, 5, 2))[0]
    assert fe.feed(stray) is None and fe.stats.unknown_key == 1


def test_interleaved_chains_and_malformed():
    p1, p2 = KEYS.new_pair(), KEYS.new_pair()
    co = Assembler(P.INBOUND, lambda pkt: KEYS.lookup(pkt.key_commit).key, FMT.request_complete)
    t1, t2 = list(range(10)) + [90, 91], list(range(20, 30)) + [90, 91]
    c1, c2 = request(p1, 1, t1, 20), request(p2, 2, t2, 20)
    assert len(c1) == 3 and len(c2) == 3
    order = [c1[0], c2[0], c1[1], c2[1], c2[2], c1[2]]
    got = [co.feed(p) for p in order]
    assert [m.tokens if m else None for m in got] == [None, None, None, None, t2, t1]
    # a payload that is not a whole number of token units
    bad = chain(P.INBOUND, 3, [bytes(6)], p1.commit)[0]
    assert co.feed(bad) is None and co.stats.malformed == 1
    # one token per packet works
    tiny = request(p2, 5, t2, 4)
    assert len(tiny) == len(t2)
    assert [co.feed(p) for p in tiny[:-1]] == [None] * (len(tiny) - 1) and co.feed(tiny[-1]).tokens == t2


def test_open_messages_are_bounded():
    pair = KEYS.new_pair()
    co = Assembler(P.INBOUND, lambda pkt: pair.key, FMT.request_complete, max_open=2)
    for b in range(4):
        co.feed(request(pair, b, list(range(10)) + [90, 91], 20)[0])
    assert len(co._open) == 2 and co.stats.expired == 2
