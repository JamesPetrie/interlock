"""The challenge flow: what the prover opens, what the verifier checks and
what it charges.

Following docs/verification-protocol.md, "Challenge", with a slot drawn where
that text draws a byte:

1. Anchor. The verifier sends a fresh nonce; the prover returns the next
   certificate echoing it. The verifier keeps its anchors, made apart from
   the challenges, and later challenges an anchored period, between two of
   them. Against the previous one, a new anchor is in the same stream when
   the bucket counter moved forward, at the bucket rate by the verifier's
   clock, and every CHAIN link the prover holds both ends of holds
   (`counter`, `links`). The first anchor of a stream is checked against the
   stream's start: every certificate from bucket zero up to and including its
   own is empty (`start`).
2. Select. An anchored period, between two anchors of one stream: the buckets
   after the first one's interval up to the end of the second one's. Uniform
   (bucket y, slot s) over its buckets, with or without a certificate of the
   stream, and [0, NUM_SLOT) (`coverage`, `select`). Between two anchors of a
   stream the device kept running, so nothing passed except in its slots: a y
   without a certificate of the stream is not opened, and the challenge is
   charged the worst case (step 6).
3. Open. The prover sends the certificate covering y, that direction's
   BKT_NUM bucket digests and bucket y's records (PLD_LEN and pkt_digest per
   packet). A filled slot: the header and pld_digest of the packet in slot
   s, and the same for the packet it references. An empty slot: the header
   and pld_digest of the records next to it, the last one below s and the
   first one above; one of them where s is before the first or after the
   last record, none in a bucket without records. Or the prover answers
   that it does not open the slot (`NotOpened`), with a reason for the
   operator: no certificate covers y, its log does not reproduce the
   certificate's commitment, or a packet the opening needs does not open.
4. Recompute. Not implemented here.
5. Verify, in order: (a) the certificates' tags and DEVICE, and each one
   is the stream's own certificate for its bucket, as `coverage` finds it
   by CHAIN from the stream's anchors, back to the stream's first anchor
   for a packet below the period (`StreamCertificates`); a bucket without
   one fails, whichever certificate it is opened under; (b) the bucket
   digests recompute the certificate's commitment; (c) the records recompute
   the bucket digest; (d) the opened header carries (direction, y, s) and
   hashes to its record, or, for an empty slot, the neighbours are adjacent
   records, hash to them, and carry slots below and above s: slots rise
   within a bucket (the interlock's rule), so no record between them holds
   s; (e) input binding: the referenced packet opens the same way, sits
   where the REFERENCE says, and passes `packet.reference_ok`: an earlier
   position in the same direction (a root references itself), an earlier
   bucket in the other.
6. Charge, in bits, from the public fields (`Verifier.charge`). An empty
   slot pays for being empty, log2 1/(1 - q) with q the chance that a slot
   is filled. A filled one pays log2 1/q, its REFERENCE (the field's whole
   width while none is predicted) and its payload's U, which a proof gives.
   A challenge that does not pass pays, part by part, what its opening
   showed as shown and what it did not show at its most. Without an
   opening that verifies, that is the most the slot can carry, the worst
   case (`Verifier.worst_case`): the larger of the two type charges,
   every header field the challenge does not fix at its full width
   (`UNOPENED_HEADER_BITS`), and every unit of the largest payload at the
   floor probability of a unit's value (`UNIT_FLOOR`,
   `Verifier.worst_payload`). A slot the prover does not open, and one in
   a bucket without a certificate of the stream, is such a challenge, and
   not a failed one; an opening that is given and does not verify is a
   failed one. A filled slot whose opening verified and whose
   payload no accepted proof explains pays its type and REFERENCE as
   opened and the worst case's payload part. So does a tunnel packet, one
   that references nothing (`packet.NO_REFERENCE`), at once: no proof
   covers it, and none is asked for.

An opening carries headers and digests, never a payload.

A challenge with a proof (`zkp`) is the exception. The reply for a filled
slot then also carries the packet's reference chain back to its root as two
lists (`Chain`): the response's packets from its first to the challenged
one, and the request's packets. Each comes with its opening and its
ciphertext. The verifier (`Verifier.check_chain`) checks every opening like
the challenged packet's, under the stream's certificate for its bucket
too, hashes each ciphertext against the opened
pld_digest, and follows the REFERENCEs itself from the challenged packet to
the root, so a packet's list is given by its direction and the lists hold
the chain and nothing else. It then joins each list's ciphertext into the
stream a proof is checked against.
"""
from __future__ import annotations

import asyncio
import bisect
import hashlib
import itertools
import math
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from . import packet as P
from .log import Log


@dataclass
class PacketOpening:
    """One packet, or a bucket's records alone (for an empty slot)."""
    dir: int
    bucket: int
    certificate: P.Certificate
    bkt_digests: list[bytes]            # the certificate interval, this direction
    pld_lens: list[int]                 # bucket's records, in slot order
    pkt_digests: list[bytes]
    index: int | None = None            # which record is the packet; None: no record is in the slot
    header: bytes | None = None
    pld_digest: bytes | None = None

    @property
    def records(self) -> list[bytes]:
        return [P.record(n, d) for n, d in zip(self.pld_lens, self.pkt_digests)]

    def to_json(self) -> dict:
        return {"dir": self.dir, "bucket": self.bucket, "certificate": self.certificate.pack().hex(),
                "bkt_digests": [d.hex() for d in self.bkt_digests], "pld_lens": self.pld_lens,
                "pkt_digests": [d.hex() for d in self.pkt_digests], "index": self.index,
                "header": None if self.header is None else self.header.hex(),
                "pld_digest": None if self.pld_digest is None else self.pld_digest.hex()}

    @classmethod
    def from_json(cls, d: dict) -> "PacketOpening":
        return cls(d["dir"], d["bucket"], P.Certificate.unpack(bytes.fromhex(d["certificate"])),
                   [bytes.fromhex(x) for x in d["bkt_digests"]], list(d["pld_lens"]),
                   [bytes.fromhex(x) for x in d["pkt_digests"]], d["index"],
                   None if d["header"] is None else bytes.fromhex(d["header"]),
                   None if d["pld_digest"] is None else bytes.fromhex(d["pld_digest"]))


@dataclass
class Neighbour:
    """A record next to an empty slot: its header and payload digest, never its payload."""
    index: int                          # which of the bucket's records
    header: bytes
    pld_digest: bytes

    def to_json(self) -> dict:
        return {"index": self.index, "header": self.header.hex(), "pld_digest": self.pld_digest.hex()}

    @classmethod
    def from_json(cls, d: dict) -> "Neighbour":
        return cls(d["index"], bytes.fromhex(d["header"]), bytes.fromhex(d["pld_digest"]))


@dataclass
class Opening:
    dir: int
    bucket: int
    slot: int
    hit: PacketOpening
    reference: PacketOpening | None = None     # absent for a root (it references itself) or an empty slot
    neighbours: list[Neighbour] = field(default_factory=list)   # an empty slot: the records just below and just above it

    def to_json(self) -> dict:
        return {"dir": self.dir, "bucket": self.bucket, "slot": self.slot, "hit": self.hit.to_json(),
                "reference": None if self.reference is None else self.reference.to_json(),
                "neighbours": [n.to_json() for n in self.neighbours]}

    @classmethod
    def from_json(cls, d: dict) -> "Opening":
        return cls(d["dir"], d["bucket"], d["slot"], PacketOpening.from_json(d["hit"]),
                   None if d["reference"] is None else PacketOpening.from_json(d["reference"]),
                   [Neighbour.from_json(n) for n in d["neighbours"]])


@dataclass
class ChainPacket:
    """A packet of a challenged packet's chain: its opening and its ciphertext."""
    opening: PacketOpening
    ciphertext: bytes

    def to_json(self) -> dict:
        return {"opening": self.opening.to_json(), "ciphertext": self.ciphertext.hex()}

    @classmethod
    def from_json(cls, d: dict) -> "ChainPacket":
        return cls(PacketOpening.from_json(d["opening"]), bytes.fromhex(d["ciphertext"]))


@dataclass
class Chain:
    """A challenged response packet's reference chain back to its root, as two lists."""
    response: list[ChainPacket]         # the response's packets, from its first to the challenged one
    request: list[ChainPacket]          # the request's packets, from its first to its last

    def to_json(self) -> dict:
        return {"response": [p.to_json() for p in self.response], "request": [p.to_json() for p in self.request]}

    @classmethod
    def from_json(cls, d: dict) -> "Chain":
        return cls([ChainPacket.from_json(p) for p in d["response"]], [ChainPacket.from_json(p) for p in d["request"]])


@dataclass
class NotOpened:
    """The prover's answer for a position it does not open, in place of an
    opening: no certificate covers the bucket, the log does not reproduce
    the covering certificate's commitment, or a packet the opening (or a
    proof's packet lists) needs does not open under its own certificate.
    `reason` is for the operator; what the verifier charges does not depend
    on it (`Verifier.worst_case`). On the wire, a reply with the key
    "not_opened" holding the reason, and nothing about the slot."""
    reason: str

    def to_json(self) -> dict:
        return {"not_opened": self.reason}

    @classmethod
    def given(cls, reply: dict) -> "NotOpened | None":
        """The answer a reply holds, if it is that one: any reply with the key."""
        return cls(str(reply["not_opened"])) if "not_opened" in reply else None


# --- prover side -------------------------------------------------------------

def _certificate_for(log: Log, bucket: int) -> P.Certificate | None:
    return next((c for c in log.certificates if c.covers(bucket)), None)


def _bucket_opening(params: P.Params, log: Log, direction: int, bucket: int,
                    known: dict | None = None) -> PacketOpening | NotOpened:
    """A bucket's records under the certificate covering it; `NotOpened`
    when no certificate covers the bucket or the log's bucket digests do
    not give that certificate's commitment for `direction`. `known`: what
    the certificate intervals worked out so far gave, for a caller that
    opens several packets."""
    cert = _certificate_for(log, bucket)
    if cert is None:
        return NotOpened(f"no certificate covers bucket {bucket}")
    digests = None if known is None else known.get((direction, cert.bkt_start))
    if digests is None:
        digests = [P.bkt_digest(P.parse(raw).record for raw in log.bucket(direction, b))
                   for b in range(cert.bkt_start, cert.bkt_start + cert.bkt_num)]
        name, committed = ("outward", cert.outward) if direction == P.OUTBOUND else ("inward", cert.inward)
        if P.cert_digest(digests) != committed:
            digests = NotOpened(f"the log does not reproduce the {name} commitment of the certificate for buckets "
                                f"{cert.bkt_start}..{cert.bkt_start + cert.bkt_num - 1}")
        if known is not None:
            known[direction, cert.bkt_start] = digests
    if isinstance(digests, NotOpened):
        return digests
    pkts = [P.parse(raw) for raw in log.bucket(direction, bucket)]
    return PacketOpening(direction, bucket, cert, list(digests), [len(p.payload) for p in pkts],
                         [P.pkt_digest(p.header, P.pld_digest(p.payload)) for p in pkts])


def _open_packet(params: P.Params, log: Log, id: P.Id, known: dict | None = None) -> PacketOpening | NotOpened:
    """One packet's opening; `NotOpened` when it is not in the log or its bucket does not open."""
    where = f"the {'request' if id.dir == P.INBOUND else 'response'} packet in bucket {id.bucket} slot {id.slot}"
    op = _bucket_opening(params, log, id.dir, id.bucket, known)
    if isinstance(op, NotOpened):
        return NotOpened(f"{where}: {op.reason}")
    raw = log.get(id)
    if raw is None:
        return NotOpened(f"{where} is not in the log")
    pkts = [P.parse(r) for r in log.bucket(id.dir, id.bucket)]
    op.index = next(i for i, p in enumerate(pkts) if p.id == id)
    op.header, op.pld_digest = raw[:P.HEADER_SIZE], P.pld_digest(raw[P.HEADER_SIZE:])
    return op


def build_opening(params: P.Params, log: Log, direction: int, bucket: int, slot: int) -> Opening | NotOpened:
    """What the prover answers a challenge with: the opening, or `NotOpened`
    when the bucket does not open (no certificate covers it, or the log
    does not reproduce that certificate's commitment) or, for a filled
    slot, the packet it references does not."""
    op = _bucket_opening(params, log, direction, bucket)
    if isinstance(op, NotOpened):
        return op
    pkts = [P.parse(raw) for raw in log.bucket(direction, bucket)]
    slots = [p.id.slot for p in pkts]
    if slot not in slots:                                       # an empty slot: the records next to it
        above = sum(s < slot for s in slots)                    # the first record above the slot, if there is one
        near = [Neighbour(i, pkts[i].header, P.pld_digest(pkts[i].payload))
                for i in (above - 1, above) if 0 <= i < len(pkts)]
        return Opening(direction, bucket, slot, op, neighbours=near)
    op.index = slots.index(slot)
    pkt = pkts[op.index]
    op.header, op.pld_digest = pkt.header, P.pld_digest(pkt.payload)
    ref = None if pkt.reference in (pkt.id, P.NO_REFERENCE) else _open_packet(params, log, pkt.reference)
    if isinstance(ref, NotOpened):
        return ref
    return Opening(direction, bucket, slot, op, ref)


def build_chain(params: P.Params, log: Log, response: list[P.Id], request: list[P.Id]) -> Chain | NotOpened:
    """The two lists of a challenged packet's chain (`export.find` gives
    the packets), each packet with its opening and its ciphertext;
    `NotOpened` when one of them does not open: not in the log, under no
    certificate, or in an interval the log does not reproduce."""
    known: dict = {}
    lists = []
    for ids in (response, request):
        packets = []
        for id in ids:
            op = _open_packet(params, log, id, known)
            if isinstance(op, NotOpened):
                return op
            packets.append(ChainPacket(op, log.get(id)[P.HEADER_SIZE:]))
        lists.append(packets)
    return Chain(*lists)


def audit(params: P.Params, log: Log, cert: P.Certificate, directions: tuple = P.DIRECTIONS,
          digests: dict[int, list[bytes]] | None = None) -> dict:
    """The prover's byte-audit of a certificate against its own log: does the
    log reproduce INWARD and OUTWARD? A mismatch means the interlock dropped
    (or saw differently) a packet in that interval which the log still holds.
    `directions` limits the audit to one log when only that one is kept.
    `digests`, when given, receives the log's bucket digests over the
    interval by direction, for a `Search` that follows."""
    result = {}
    digest_of: dict[bytes, bytes] = {}                             # payload digests, shared by identical payloads
    for name, direction in (("inward", P.INBOUND), ("outward", P.OUTBOUND)):
        if direction not in directions:
            continue
        mine = _bkt_digests(log, cert, direction, digest_of)
        if digests is not None:
            digests[direction] = mine
        result[name] = P.cert_digest(mine) == getattr(cert, name)
    return result


MAX_CHOICES = 4096             # how many ways of settling a certificate's suspects `resolve` tries at most, per direction


class TooManySuspects(Exception):
    """None of the first `MAX_CHOICES` ways of settling a certificate's
    suspects in one direction reproduces it, and there are more: the
    certificate is not settled either way."""

    def __init__(self, name: str, suspects: int, ways: int):
        super().__init__(f"too many suspects to settle ({name}: {suspects} suspects, {ways} ways, none of the first "
                         f"{MAX_CHOICES} tried matches)")
        self.name, self.suspects, self.ways = name, suspects, ways


def resolve(params: P.Params, log: Log, cert: P.Certificate, suspects: list[P.Id],
            directions: tuple = P.DIRECTIONS) -> list[P.Id] | None:
    """Which suspects the interlock did not take, as the certificate tells
    (a WORKAROUND for VM host stalls, see `Dispatcher`).
    A suspect may or may not have been accepted; the interlock accepts in
    order and anything sent after a late packet is later still, so of a
    bucket's suspects the accepted ones are the first few. Tries those
    choices in the order of `_losses` (nothing lost, then one bucket's tail,
    shortest first, then two buckets' tails, and so on), at most
    `MAX_CHOICES` of them a direction, and returns the suspects to drop for
    the first that reproduces the certificate: [] when the log does as it
    stands, None when in a direction every choice was tried and none does
    (a loss no suspect explains). `TooManySuspects` when the tries ran out
    first: not settled. All the tries at once; `Search` makes the same ones
    a few at a time on the event loop."""
    steps = _search(log, cert, suspects, directions, {})
    while True:
        try:
            next(steps)
        except StopIteration as done:
            return done.value


PIECE = 0.1                    # of a bucket's time: how long a `Search` holds the event loop in one go, one try more at
                               # most (a try's time grows with BKT_NUM, so the pieces are cut by time, not by tries);
                               # the rest of the bucket is left to building and sending


class Search:
    """`resolve` a piece at a time, on the event loop: none of the pieces
    holds it longer than `PIECE` of a bucket and one try. What the search
    needs of the log (the bucket digests over the interval, `digests` as
    `audit` leaves them or read here, and the suspects' buckets) is read when
    the search is made, so the log may change while it waits between pieces:
    the answer is `resolve`'s on the log as it was then."""

    def __init__(self, params: P.Params, log: Log, cert: P.Certificate, suspects: list[P.Id],
                 directions: tuple = P.DIRECTIONS, digests: dict[int, list[bytes]] | None = None):
        self._steps = _search(log, cert, suspects, directions, digests or {})
        next(self._steps)                                          # the log, read now
        self._piece = PIECE * params.bucket_ms / 1000.0

    async def result(self) -> list[P.Id] | None:
        """`resolve`'s answer, or its `TooManySuspects`."""
        while True:
            end = time.monotonic() + self._piece
            try:
                while time.monotonic() < end:
                    next(self._steps)
            except StopIteration as done:
                return done.value
            await asyncio.sleep(0)


def _search(log: Log, cert: P.Certificate, suspects: list[P.Id], directions: tuple,
            known: dict[int, list[bytes]]):
    """`resolve`'s tries, one a step: the first step reads what they need of
    the log (bucket digests from `known` where it has them), every later one
    makes a try that does not match; returns, or raises, what `resolve`
    does."""
    digest_of: dict[bytes, bytes] = {}
    plans = []
    for name, direction in (("inward", P.INBOUND), ("outward", P.OUTBOUND)):
        if direction not in directions:
            continue
        mine = [id for id in suspects if id.dir == direction and cert.covers(id.bucket)]
        slots: dict[int, list[int]] = {}                           # bucket -> its suspects' slots, in order
        for id in mine:
            slots.setdefault(id.bucket, []).append(id.slot)
        buckets = sorted(slots)
        for b in buckets:
            slots[b].sort()
        digests = known.get(direction) or _bkt_digests(log, cert, direction, digest_of)
        packets = {b: log.bucket(direction, b) for b in buckets}  # the suspects' buckets as they stand
        plans.append((name, direction, mine, slots, buckets, digests, packets))
    yield
    gone: list[P.Id] = []
    unsettled = None
    for name, direction, mine, slots, buckets, digests, packets in plans:
        records: dict[int, list[tuple[int, bytes]]] = {}           # bucket -> (slot, record) of its packets
        without: dict[tuple[int, int], bytes] = {}                 # (bucket, j) -> its digest without the last j suspects

        def digest(b: int, j: int) -> bytes:
            if (b, j) not in without:
                if b not in records:
                    records[b] = [(P.parse(raw).id.slot, _record(raw, digest_of)) for raw in packets[b]]
                drop = set(slots[b][-j:])
                without[b, j] = P.bkt_digest(r for s, r in records[b] if s not in drop)
            return without[b, j]

        trial, want = list(digests), getattr(cert, name)
        for choice in itertools.islice(_losses([len(slots[b]) for b in buckets]), MAX_CHOICES):
            for i, j in choice:
                trial[buckets[i] - cert.bkt_start] = digest(buckets[i], j)
            if P.cert_digest(trial) == want:
                gone.extend(P.Id(direction, buckets[i], s) for i, j in choice for s in slots[buckets[i]][-j:])
                break
            for i, _ in choice:
                trial[buckets[i] - cert.bkt_start] = digests[buckets[i] - cert.bkt_start]
            yield
        else:
            ways = math.prod(len(s) + 1 for s in slots.values())   # what `_losses` yields in all
            if ways <= MAX_CHOICES:
                return None
            unsettled = unsettled or TooManySuspects(name, len(mine), ways)
    if unsettled is not None:
        raise unsettled
    return gone


def _losses(counts: list[int]):
    """The ways of settling buckets with these numbers of suspects, as lists
    of (bucket index, j: the bucket's last j suspects not accepted), each
    once: none lost, then one bucket, then two buckets, and so on; for the
    same number of buckets the fewest suspects first, then in the order of
    the buckets. Generated as tried, so a long list costs only what is
    tried of it."""
    yield []
    m = len(counts)
    for k in range(1, m + 1):
        most = [[0]] * (m + 1)                                     # most[i][r]: the r largest counts from bucket i on, summed
        best: list[int] = []
        for i in reversed(range(m)):
            bisect.insort(best, -counts[i])
            del best[k:]
            most[i] = list(itertools.accumulate((-c for c in best), initial=0))

        def split(i: int, r: int, total: int):
            """`total` suspects over `r` buckets from bucket i on, at least one each."""
            if r == 0:
                yield []
                return
            for x in range(i, m - r + 1):
                for j in range(max(1, total - most[x + 1][r - 1]), min(counts[x], total - (r - 1)) + 1):
                    for rest in split(x + 1, r - 1, total - j):
                        yield [(x, j)] + rest

        for total in range(k, most[0][k] + 1):
            yield from split(0, k, total)


def _bkt_digests(log: Log, cert: P.Certificate, direction: int, digest_of: dict[bytes, bytes]) -> list[bytes]:
    """The log's bucket digests over the certificate's interval."""
    digests = []
    for b in range(cert.bkt_start, cert.bkt_start + cert.bkt_num):
        records = log.records(direction, b)
        if records is None:
            records = [_record(raw, digest_of) for raw in log.bucket(direction, b)]
        digests.append(P.bkt_digest(records))
    return digests


def _record(raw: bytes, digest_of: dict[bytes, bytes]) -> bytes:
    payload = raw[P.HEADER_SIZE:]
    pd = digest_of.get(payload)
    if pd is None:
        pd = digest_of[payload] = P.pld_digest(payload)
    return P.record(len(payload), P.pkt_digest(raw[:P.HEADER_SIZE], pd))


# --- verifier side -----------------------------------------------------------

DRIFT = 100e-6                 # the largest rate difference allowed between the interlock's clock and the verifier's, as
                               # a fraction of the time between two anchors; far above the difference measured between the
                               # board's and the cluster's clocks (stack/docs/stack_measurements.md)
NONCE_LAG = 2                  # in buckets: the longest time after an interval's end at which the interlock still samples a
                               # nonce into that interval's certificate. Bounded by the RTL: the drain of the interval's last
                               # bucket takes up to a bucket's length, then the hashing. On the board no lag was seen with a
                               # lightly filled last bucket (stack/docs/stack_measurements.md)

@dataclass
class Anchor:
    """A certificate that echoed one of the verifier's nonces: the end of its
    interval lies between `t_sent` - NONCE_LAG buckets and `t_received` on
    the verifier's clock. The interlock samples a nonce into an interval's
    certificate up to NONCE_LAG buckets after the interval's end, and sends
    the certificate after that."""
    nonce: bytes
    certificate: P.Certificate
    t_sent: float
    t_received: float
    stream: int = 1                     # which stream, as the verifier counts them from 1

    @property
    def end(self) -> int:
        """The last bucket of the certificate's interval."""
        return self.certificate.bkt_start + self.certificate.bkt_num - 1


@dataclass
class Coverage:
    """What challenges are drawn from: every bucket of `low`..`top`, and the
    stream's certificate for each interval that has one, as
    `Verifier.coverage` found them. A challenge in a bucket without one is
    not opened."""
    low: int
    top: int
    bkt_num: int
    certificates: dict[int, P.Certificate | None]     # BKT_START -> the stream's certificate, None where there is none

    def _clipped(self, have: bool) -> list[tuple[int, int]]:
        spans: list[tuple[int, int]] = []
        for k in sorted(self.certificates):
            if (self.certificates[k] is not None) != have:
                continue
            lo, hi = max(k, self.low), min(k + self.bkt_num - 1, self.top)
            if lo > hi:
                continue
            if spans and spans[-1][1] + 1 == lo:
                spans[-1] = (spans[-1][0], hi)
            else:
                spans.append((lo, hi))
        return spans

    @property
    def spans(self) -> list[tuple[int, int]]:
        """(first, last bucket) of each stretch with a certificate."""
        return self._clipped(True)

    @property
    def missing(self) -> list[tuple[int, int]]:
        """(first, last bucket) of each stretch without one."""
        return self._clipped(False)

    @property
    def covered(self) -> int:
        return sum(hi - lo + 1 for lo, hi in self.spans)

    def certificate(self, bucket: int) -> P.Certificate | None:
        """The stream's certificate covering `bucket`, if the range has one."""
        return next((c for k, c in self.certificates.items() if c is not None and k <= bucket < k + self.bkt_num
                     and self.low <= bucket <= self.top), None)


class StreamCertificates:
    """Stream `stream`'s certificate for a bucket, called with the bucket:
    what `Verifier.check` and `check_chain` compare every opened certificate
    with. In the anchored period challenged, the coverage's
    (`Verifier.coverage`); elsewhere, after the stream's first anchor up to
    its newest, `Verifier.stretch` between the stream's two anchors around
    the bucket,
    over the certificates `fetch(lo, hi)` returns with BKT_START in lo..hi,
    fetched once for each such pair. An anchor's interval has the anchor's
    certificate. None for a bucket at or before the stream's first anchor,
    after its newest one, or in an interval without one. What `fetch`
    raises comes through."""

    def __init__(self, verifier: Verifier, coverage: Coverage, fetch: Callable[[int, int], list[P.Certificate]],
                 stream: int):
        self.verifier, self.coverage, self.fetch = verifier, coverage, fetch
        self.anchors = [a for a in verifier.anchors if a.stream == stream]          # the stream's, oldest first
        self.stretches: dict[int, dict[int, P.Certificate | None]] = {}             # the anchor before -> its stretch

    def __call__(self, bucket: int) -> P.Certificate | None:
        first, last = self.anchors[0], self.anchors[-1]
        if not first.end < bucket <= last.end:
            return None
        k = bucket - (bucket - last.certificate.bkt_start) % self.verifier.params.bkt_num
        if k in self.coverage.certificates:
            return self.coverage.certificates[k]
        i = max(i for i, a in enumerate(self.anchors) if a.certificate.bkt_start <= k)
        before = self.anchors[i]
        if before.certificate.bkt_start == k:
            return before.certificate
        if i not in self.stretches:                             # outside the period challenged: its two anchors' stretch
            after = self.anchors[i + 1]
            held = self.fetch(before.certificate.bkt_start, after.certificate.bkt_start)
            self.stretches[i] = self.verifier.stretch(before, after, held)
        return self.stretches[i].get(k)


REFERENCE_BITS = 64            # the REFERENCE field's width
POSITION_BITS = REFERENCE_BITS  # DIR ‖ BUCKET ‖ SLOT: the position, an ID as REFERENCE holds one
# The worst case's header part (`Verifier.worst_case`), a slot not opened's among others. Every header field
# the interlock does not fix itself, at its full width: the whole header less the position, which the
# interlock sets and the challenge names.
UNOPENED_HEADER_BITS = 8 * P.HEADER_SIZE - POSITION_BITS
# The floor of a unit's value: the least probability any value of a payload unit has under the prover's
# predictions. A challenge that does not pass pays it for every unit of the largest payload. The proof
# system has no floor of its own, so this is uniform over a unit's values. A higher value is no floor: the
# values' probabilities would sum to more than one, and a prover could pay less by not passing a challenge
# than by passing it; `Verifier.worst_payload` refuses it.
UNIT_FLOOR = 2.0 ** -(8 * P.TOKEN_UNIT)


def amount(x: float) -> str:
    """A number of bits as `verify` prints every charge: whole and with
    thousands separated from a thousand on, to six significant digits
    below, never in exponent form."""
    if not math.isfinite(x) or abs(x) >= 1000:
        return f"{x:,.0f}"
    s = f"{x:.{max(0, 5 - math.floor(math.log10(abs(x))))}f}" if x else "0"
    return s.rstrip("0").rstrip(".") if "." in s else s


def bits(x: float) -> str:
    """`amount`, with its unit."""
    return amount(x) + " bits"


@dataclass
class Charge:
    """What a challenged slot is charged, in bits, part by part."""
    filled: bool | None                 # None: the worst case, no opening that verifies (`Verifier.worst_case`)
    type: float                         # for the slot being filled or empty, against its fill chance
    reference: float = 0.0              # a filled slot: for its REFERENCE, against the predicted one
    payload: float | None = None        # a filled slot: an accepted proof's U, else (a tunnel packet: always) `Verifier.worst_payload`; None: not known without a proof
    header: float = 0.0                 # the worst case: the header, in place of the reference part

    @property
    def total(self) -> float | None:
        """The parts' sum; None while a filled slot's payload part is not known."""
        if self.filled is False:
            return self.type
        return None if self.payload is None else self.type + self.reference + self.header + self.payload

    def __str__(self) -> str:
        if self.filled is None:
            return (f"charge {bits(self.total)} (type {amount(self.type)}, header {amount(self.header)}, "
                    f"payload {amount(self.payload)})")
        if not self.filled:
            return f"charge {bits(self.type)} (type)"
        parts = f"type {amount(self.type)}, reference {amount(self.reference)}"
        if self.payload is None:
            return f"charge {bits(self.type + self.reference)} without the payload ({parts})"
        return f"charge {bits(self.total)} ({parts}, payload {amount(self.payload)})"


@dataclass
class Verifier:
    mac_key: bytes
    params: P.Params
    anchors: list[Anchor] = field(default_factory=list)     # the anchors so far, oldest first, the newest placed last
    nonces: list[bytes] = field(default_factory=list)       # every nonce sent, in order, failed runs' too
    fill_chance: float = 1 / 64         # q, the chance that a slot is filled: what `predict` gives for every slot
    unit_floor: float = UNIT_FLOOR      # the floor of a unit's value the worst case pays each unit at

    # 1. anchor
    def anchor(self, nonce: bytes, cert: P.Certificate, t_sent: float, t_received: float) -> dict:
        """The certificate that echoed `nonce`, checked on its own: {"ok",
        "checks", "anchor"}, the `Anchor` when ok. Where it stands against
        the anchors before it is for `counter`, `links` and `start`."""
        checks = {"tag": cert.verify(self.mac_key), "device": cert.device == self.params.device,
                  "nonce": cert.nonce == nonce, "version": cert.version == P.VERSION,
                  "bkt_num": cert.bkt_num == self.params.bkt_num}
        ok = all(checks.values())
        return {"ok": ok, "checks": checks, "anchor": Anchor(nonce, cert, t_sent, t_received) if ok else None}

    @staticmethod
    def new_nonce() -> bytes:
        return secrets.token_bytes(16)

    def counter(self, new: Anchor) -> dict:
        """Against the last anchor: the bucket counter moved forward, and at
        the bucket rate by the verifier's clock (`elapsed`)."""
        prev = self.anchors[-1]
        certifier, low, high = self.elapsed(new)
        return {"monotonic": new.certificate.bkt_start > prev.certificate.bkt_start, "rate": low <= certifier <= high}

    def elapsed(self, new: Anchor) -> tuple[float, float, float]:
        """(certifier, low, high): the time from the end of the last anchor's
        interval to the end of `new`'s, in seconds. By the certifier it is
        exact, the BKT_START difference in buckets. By the verifier's clock,
        with each interval ending between its anchor's t_sent - lag and
        t_received (lag: NONCE_LAG buckets, `Anchor`), it lies between
        new.t_sent - lag - prev.t_received (the new anchor's lag lowers the
        low bound) and new.t_received - prev.t_sent + lag (the last anchor's
        lag raises the high bound); `low` and `high` are those bounds, each
        widened by DRIFT of itself for the two clocks' rates. The counter
        keeps the bucket rate when `certifier` lies in low..high."""
        prev = self.anchors[-1]
        bucket = self.params.bucket_ms / 1000.0
        certifier = (new.certificate.bkt_start - prev.certificate.bkt_start) * bucket
        lag = NONCE_LAG * bucket
        low, high = new.t_sent - lag - prev.t_received, new.t_received - prev.t_sent + lag
        return certifier, low - DRIFT * abs(low), high + DRIFT * abs(high)

    def links(self, new: Anchor, held: list[P.Certificate]) -> dict:
        """The CHAIN links from the last anchor's certificate to `new`'s, over
        the certificates the prover holds (`held`): {"broken", "missing",
        "between"}. `broken`: the BKT_START of each certificate that is not
        linked to the one before, where the prover holds both (several held
        for one interval: a link from any of them will do). `missing`: the
        BKT_START of each interval between the two without a certificate with
        a valid tag. `between`: how many intervals lie between the two."""
        n, prev = self.params.bkt_num, self.anchors[-1]
        start, end = prev.certificate.bkt_start, new.certificate.bkt_start
        by_start = self._by_start(held)
        broken, missing, before = [], [], [prev.certificate]
        if (end - start) % n:
            broken.append(end)                                  # not on the grid of the last anchor's stream
        else:
            for k in range(start + n, end + n, n):
                here = [new.certificate] if k == end else by_start.get(k, [])
                if not here:
                    missing.append(k)
                elif before and not any(c.chain == b.auth_tag for c in here for b in before):
                    broken.append(k)
                before = here
        return {"broken": broken, "missing": missing, "between": max(0, (end - start) // n - 1)}

    def start(self, anchor: Anchor, held: list[P.Certificate]) -> dict:
        """The start check for the first anchor of a stream: every
        certificate from bucket zero up to and including the anchor's is
        empty. {"ok", "checks", "before", "held", "linked", "traffic",
        "foreign"}.

        The certificates are walked from bucket zero in order, each carrying
        the tag of the one before as CHAIN, zero for the first. One the
        prover holds (`held`, with a valid tag) is taken where it is linked
        to the one before; it has to be empty and carry the nonce latched
        before it or one the verifier sent. One it does not hold is computed
        as empty, with the nonce carried forward (zero at the start). A log
        can hold several streams and two of them the same empty start, so
        every way through is followed. At the end, the anchor's CHAIN is the
        last tag of one of them and the anchor's certificate is empty.
        `traffic` and `foreign`: the BKT_START of the first certificate
        linked in with packets or with a nonce the verifier did not send, if
        any; `before`: the intervals before the anchor, `held`: how many of
        them the prover holds a certificate for, `linked`: how many held ones
        a way that arrives at the anchor's CHAIN took (the most, where
        several arrive); the rest of that way is computed."""
        n, cert = self.params.bkt_num, anchor.certificate
        empty = self._empty_digest()
        by_start = self._by_start(held)
        sent = set(self.nonces) | {a.nonce for a in self.anchors}
        checks = {"aligned": cert.bkt_start % n == 0, "empty": cert.inward == empty and cert.outward == empty}
        states = {(bytes(32), bytes(16)): 0}                    # (the tag before, the nonce latched) -> held ones taken
        traffic = foreign = None

        def reach(after: dict, state: tuple, linked: int) -> None:
            after[state] = max(linked, after.get(state, linked))
        for k in range(0, cert.bkt_start if checks["aligned"] else 0, n):
            after: dict[tuple[bytes, bytes], int] = {}
            for (tag, nonce), linked in states.items():
                for c in by_start.get(k, []):
                    if c.chain != tag:
                        continue
                    if c.inward != empty or c.outward != empty:
                        traffic = k if traffic is None else traffic
                    elif c.nonce != nonce and c.nonce not in sent:
                        foreign = k if foreign is None else foreign
                    else:
                        reach(after, (c.auth_tag, c.nonce), linked + 1)
                computed = P.Certificate(P.VERSION, self.params.device, k, n, nonce, empty, empty, tag).signed(self.mac_key)
                reach(after, (computed.auth_tag, nonce), linked)
            states = after
        arrived = [linked for (tag, _), linked in states.items() if cert.chain == tag]
        checks["chain"] = checks["aligned"] and bool(arrived)
        before = cert.bkt_start // n if checks["aligned"] else 0
        return {"ok": all(checks.values()), "checks": checks, "before": before,
                "held": sum(1 for k in range(0, before * n, n) if by_start.get(k)),
                "linked": max(arrived, default=0), "traffic": traffic, "foreign": foreign}

    # 2. select
    def coverage(self, before: Anchor, after: Anchor, held: list[P.Certificate]) -> Coverage:
        """The anchored period between two anchors of one stream, `before` the
        earlier: the buckets after `before`'s interval up to the end of
        `after`'s, and the stream's certificate for each interval of them,
        `after`'s interval with `after`'s certificate and the others by
        `stretch` over the certificates the prover holds (`held`). An
        interval with none (not held, invalid tag, or not told apart from
        another stream's) is in `Coverage.missing`, and
        `Coverage.certificate` is None for its buckets."""
        found = self.stretch(before, after, held)
        found[after.certificate.bkt_start] = after.certificate
        return Coverage(before.end + 1, after.end, self.params.bkt_num, found)

    def stretch(self, before: Anchor, after: Anchor, held: list[P.Certificate]) -> dict[int, P.Certificate | None]:
        """The stream's certificate for each interval between two of its
        anchors: an anchor's interval has its anchor's certificate, the
        others are found by CHAIN, forward from `before` and back from
        `after`; where a missing certificate breaks both, by its nonce: one
        the verifier sent from the stream's first anchor on (a stream's
        certificates carry the nonce latched last), held for that interval
        alone. None for an interval with none."""
        n = self.params.bkt_num
        starts = list(range(before.certificate.bkt_start + n, after.certificate.bkt_start, n))
        return self._walk(before.stream, starts, held, before.certificate.auth_tag, after.certificate.chain)

    def _walk(self, stream: int, starts: list[int], held: list[P.Certificate], tag: bytes | None,
              back: bytes) -> dict[int, P.Certificate | None]:
        """Stream `stream`'s certificate for each interval in `starts` (the
        BKT_STARTs, rising): forward by CHAIN from `tag` (None: no link to
        start from), by the stream's nonce where that is lost, an anchor's
        interval by its anchor's certificate; then back by CHAIN from
        `back`, the CHAIN of the certificate after the last interval."""
        anchors = [a for a in self.anchors if a.stream == stream]
        nonces = {a.nonce for a in anchors}                     # a stream's certificates carry the nonce latched last
        if anchors[0].nonce in self.nonces:
            nonces |= set(self.nonces[self.nonces.index(anchors[0].nonce):])
        anchored = {a.certificate.bkt_start: a.certificate for a in anchors}
        by_start = self._by_start(held)
        found: dict[int, P.Certificate | None] = {}
        for k in starts:                                        # forward: by CHAIN, by nonce where it is lost
            here = by_start.get(k, [])
            c = anchored.get(k) or next((c for c in here if tag is not None and c.chain == tag), None)
            if c is None:
                ours = {c.auth_tag: c for c in here if c.nonce in nonces}
                c = next(iter(ours.values())) if len(ours) == 1 else None
            found[k], tag = c, None if c is None else c.auth_tag
        for k in reversed(starts):                              # back: by CHAIN
            c = next((c for c in [*by_start.get(k, []), *filter(None, [anchored.get(k)])] if c.auth_tag == back), None)
            if c is None:
                break
            found[k], back = c, c.chain
        return found

    def select(self, coverage: Coverage, direction: int = P.OUTBOUND) -> tuple[int, int, int]:
        """(direction, bucket, slot): uniform over the buckets
        `coverage.low`..`coverage.top`, with or without a certificate of the
        stream, and a bucket's slots."""
        bucket = coverage.low + secrets.randbelow(coverage.top - coverage.low + 1)
        return direction, bucket, secrets.randbelow(self.params.num_slot)

    def _by_start(self, held: list[P.Certificate]) -> dict[int, list[P.Certificate]]:
        """The held certificates with a valid tag and this verifier's settings, by BKT_START."""
        out: dict[int, list[P.Certificate]] = {}
        for c in held:
            if (c.verify(self.mac_key) and c.device == self.params.device and c.version == P.VERSION
                    and c.bkt_num == self.params.bkt_num):
                out.setdefault(c.bkt_start, []).append(c)
        return out

    def _empty_digest(self) -> bytes:
        """A direction's commitment over an interval without packets."""
        return P.cert_digest([P.bkt_digest([])] * self.params.bkt_num)

    # 5. verify
    def check(self, op: Opening, stream: Callable[[int], P.Certificate | None]) -> dict:
        """{"verified", "checks", "id", "reference", "charge"}: the opened
        packet's ID and REFERENCE (None for an empty slot), and the slot's
        `Charge` when everything verified. The challenged packet and the
        one it references each count only under the stream's certificate
        for its bucket, `stream(bucket)` (`StreamCertificates`): checks
        "stream" and "ref_stream", failed where that is None."""
        checks = {"slot": 0 <= op.slot < self.params.num_slot}
        self._check_packet(checks, "", op.hit, op.dir, op.bucket, stream)
        hit = op.hit
        if hit.index is None:                                   # no record is in the slot, as its neighbours show
            checks["empty"] = self._empty(op)
            return self._result(checks, None, self.charge(op, None))
        pkt = _header(hit.header)
        checks["header"] = (pkt is not None and pkt.id == P.Id(op.dir, op.bucket, op.slot) and len(pkt.payload) == 0
                            and 0 <= hit.index < len(hit.pld_lens) and _pld_len(hit.header) == hit.pld_lens[hit.index])
        if pkt is None:
            return self._result(checks, None)
        if pkt.reference in (pkt.id, P.NO_REFERENCE):
            checks["reference"] = op.reference is None          # a root, or no reference: nothing more to open
            return self._result(checks, pkt, self.charge(op, pkt))
        ref = op.reference
        checks["reference"] = ref is not None and ref.index is not None and P.reference_ok(pkt.reference, pkt.id)
        if ref is not None and ref.index is not None:
            self._check_packet(checks, "ref_", ref, pkt.reference.dir, pkt.reference.bucket, stream)
            rp = _header(ref.header)
            checks["ref_header"] = (rp is not None and rp.id == pkt.reference and ref.index < len(ref.pld_lens)
                                    and _pld_len(ref.header) == ref.pld_lens[ref.index])
            if rp is not None and rp.id.dir == P.INBOUND:
                checks["ref_key_commit"] = rp.key_commit != P.NO_KEY
        return self._result(checks, pkt, self.charge(op, pkt))

    @staticmethod
    def _empty(op: Opening) -> bool:
        """Whether the neighbours show slot `op.slot` empty: each is bound
        to its record and in this bucket, and they are the adjacent records
        with slots below and above the slot. Before the first record or
        after the last there is one neighbour, the list's end standing for
        the other; with no records there is none."""
        hit, n = op.hit, len(op.hit.pld_lens)
        if len(hit.pkt_digests) != n:
            return False
        below, above = [], []
        for nb in op.neighbours:
            pkt = _header(nb.header)
            if (pkt is None or not 0 <= nb.index < n or (pkt.id.dir, pkt.id.bucket) != (op.dir, op.bucket)
                    or pkt.id.slot == op.slot or _pld_len(nb.header) != hit.pld_lens[nb.index]
                    or P.pkt_digest(nb.header, nb.pld_digest) != hit.pkt_digests[nb.index]):
                return False
            (below if pkt.id.slot < op.slot else above).append(nb.index)
        if len(below) > 1 or len(above) > 1:
            return False
        return (above[0] if above else n) == (below[0] if below else -1) + 1

    def check_chain(self, op: Opening, chain: Chain, stream: Callable[[int], P.Certificate | None]) -> dict:
        """The two lists that come with the proof of a filled slot whose
        opening `op` has verified: {"verified", "checks", "values"}.

        Every packet opens like the challenged one, under the stream's
        certificate for its bucket (`stream`, as for `check`: checks
        "response<i>_stream" and "request<i>_stream"), and its ciphertext
        hashes to the opened pld_digest. The REFERENCEs are followed from
        the challenged packet back: the response list is that packet and,
        before it, each one's REFERENCE in the output direction; the first
        of them references the request's last packet, and the request list
        goes on the same way to a packet that references itself. Nothing
        may be missing, added or out of order, and every request packet
        carries the same KEY_COMMIT.

        `values`, when all of that holds: what the proofs are checked
        against, {"H1_in", "H1_out", "H2"} in hex per proof, the two hashes
        being those of the joined ciphertext of the request and of the
        response. One proof for a first packet. Two for a later one: the
        response up to and including the challenged packet, then the
        response before it."""
        checks: dict = {"chain_lists": bool(chain.response) and bool(chain.request)}
        parsed = []
        for name, packets, direction in (("response", chain.response, P.OUTBOUND), ("request", chain.request, P.INBOUND)):
            for i, cp in enumerate(packets):
                po, prefix = cp.opening, f"{name}{i}_"
                pkt = _header(po.header)
                checks[prefix + "header"] = (pkt is not None and pkt.id.dir == direction and po.index is not None
                                             and 0 <= po.index < len(po.pld_lens)
                                             and _pld_len(po.header) == po.pld_lens[po.index])
                if pkt is None or po.index is None:
                    continue
                self._check_packet(checks, prefix, po, pkt.id.dir, pkt.id.bucket, stream)
                checks[prefix + "ciphertext"] = (len(cp.ciphertext) == _pld_len(po.header) and po.pld_digest is not None
                                                 and P.pld_digest(cp.ciphertext) == po.pld_digest)
                parsed.append(pkt)
        if not all(checks.values()):
            return {"verified": False, "checks": checks, "values": None}
        response, request = parsed[:len(chain.response)], parsed[len(chain.response):]
        back = response[::-1] + request[::-1]                   # from the challenged packet to the root
        hit, root = back[0], back[-1]
        checks["chain_hit"] = (op.dir == P.OUTBOUND and hit.id == P.Id(op.dir, op.bucket, op.slot)
                               and op.hit.header == chain.response[-1].opening.header)
        checks["chain_links"] = all(pkt.reference == before.id and pkt.reference != pkt.id
                                    and P.reference_ok(pkt.reference, pkt.id) for pkt, before in zip(back, back[1:]))
        checks["chain_root"] = root.reference == root.id
        checks["chain_key_commit"] = (request[0].key_commit != P.NO_KEY
                                      and all(p.key_commit == request[0].key_commit for p in request))
        if not all(checks.values()):
            return {"verified": False, "checks": checks, "values": None}
        h1_in = _stream_hash(chain.request)
        streams = [chain.response] if len(chain.response) == 1 else [chain.response, chain.response[:-1]]
        return {"verified": True, "checks": checks,
                "values": [{"H1_in": h1_in, "H1_out": _stream_hash(s), "H2": request[0].key_commit.hex()} for s in streams]}

    # 6. charge
    def predict(self, direction: int, bucket: int, slot: int) -> tuple[float, P.Id | None]:
        """What the verifier expects of a slot before it is opened: the
        chance that it is filled, and the REFERENCE its packet would carry
        (None: none predicted). The same chance for every slot and no
        reference; a schedule takes this function's place."""
        return self.fill_chance, None

    def charge(self, op: Opening, pkt: P.Traffic | None) -> Charge | None:
        """The charge for a checked slot, from its public fields. An empty
        slot (`pkt` None) pays for being empty. A filled one pays for being
        filled and for its REFERENCE: nothing when it is the predicted one,
        the field's width otherwise. Its payload's part comes with a proof,
        but for a tunnel packet (REFERENCE `packet.NO_REFERENCE`), which no
        proof covers: its payload's part is `worst_payload` at once. None in
        the input direction: egress slots are what is charged. ValueError as
        for `worst_payload`."""
        if op.dir != P.OUTBOUND:
            return None
        q, predicted = self.predict(op.dir, op.bucket, op.slot)
        if pkt is None:
            return Charge(False, _bits(1 - q))
        return Charge(True, _bits(q), 0.0 if predicted is not None and predicted == pkt.reference else float(REFERENCE_BITS),
                      self.worst_payload() if pkt.reference == P.NO_REFERENCE else None)

    def worst_payload(self) -> float:
        """The payload part for a challenge that does not pass, whatever
        the opening showed: every unit of the largest payload a slot holds,
        a part of a unit counted as a whole one, each at log2 1/floor with
        the floor of a unit's value (`unit_floor`, `UNIT_FLOOR`). An opening
        never shows a payload, so a filled slot without an accepted proof
        pays this too. ValueError for a floor above uniform over a unit's
        values, which is no floor."""
        uniform = 2.0 ** -(8 * self.params.token_unit)
        if not self.unit_floor <= uniform:
            raise ValueError(f"a floor of a unit's value above uniform over its values is no floor: {self.unit_floor}")
        units = -(-self.params.s_max // self.params.token_unit)
        return units * _bits(self.unit_floor)

    def worst_case(self, direction: int, bucket: int, slot: int) -> Charge | None:
        """The charge for a challenge without an opening that verifies: a
        slot in a bucket without a certificate of the stream, a slot the
        prover does not open (`NotOpened`), or an opening that does not
        verify. Nothing of the slot was shown, so it is the most the
        slot can carry, and asks for nothing from the prover. Its type part
        is the larger of the two, filled and empty, at the slot's predicted
        fill chance. Its header part is every header field the interlock
        does not fix itself, at its full width (`UNOPENED_HEADER_BITS`), and
        takes the reference part's place. Its payload part is
        `worst_payload`. None in the input direction, as for `charge`.
        ValueError as for `worst_payload`."""
        payload = self.worst_payload()
        if direction != P.OUTBOUND:
            return None
        q, _ = self.predict(direction, bucket, slot)
        return Charge(None, max(_bits(q), _bits(1 - q)), header=float(UNOPENED_HEADER_BITS), payload=payload)

    def _check_packet(self, checks: dict, prefix: str, po: PacketOpening, direction: int, bucket: int,
                      stream: Callable[[int], P.Certificate | None]) -> None:
        """One packet's (or one bucket's) opening, its checks named with
        `prefix`: its certificate (tag, DEVICE, covering the bucket; and the
        stream's own for the bucket, "stream"), and the digests from the
        certificate's commitment down to its record."""
        cert = po.certificate
        checks[prefix + "certificate"] = (cert.verify(self.mac_key) and cert.device == self.params.device
                                          and cert.covers(bucket) and po.dir == direction and po.bucket == bucket)
        ours = stream(bucket)
        checks[prefix + "stream"] = ours is not None and cert.pack() == ours.pack()
        committed = cert.outward if direction == P.OUTBOUND else cert.inward
        checks[prefix + "cert_digest"] = len(po.bkt_digests) == cert.bkt_num and P.cert_digest(po.bkt_digests) == committed
        i = bucket - cert.bkt_start
        checks[prefix + "bkt_digest"] = (len(po.pld_lens) == len(po.pkt_digests) and 0 <= i < len(po.bkt_digests)
                                         and P.bkt_digest(po.records) == po.bkt_digests[i])
        if po.index is not None:
            checks[prefix + "pkt_digest"] = (po.header is not None and po.pld_digest is not None
                                             and po.index < len(po.pkt_digests)
                                             and P.pkt_digest(po.header, po.pld_digest) == po.pkt_digests[po.index])

    @staticmethod
    def _result(checks: dict, pkt: P.Traffic | None, charge: Charge | None = None) -> dict:
        verified = all(checks.values())
        return {"verified": verified, "checks": checks, "id": None if pkt is None else pkt.id,
                "reference": None if pkt is None else pkt.reference, "charge": charge if verified else None}


def _bits(chance: float) -> float:
    """log2 1/chance: what an outcome of that chance costs."""
    return math.inf if chance <= 0 else max(0.0, -math.log2(chance))


def _header(header: bytes | None) -> P.Traffic | None:
    """A header parsed as a traffic packet with an empty payload, or None."""
    if header is None or len(header) != P.HEADER_SIZE:
        return None
    try:
        pkt = P.parse(bytes(4) + header[4:])                   # PLD_LEN zeroed: the header alone, no payload
    except P.FormatError:
        return None
    return pkt if isinstance(pkt, P.Traffic) else None


def _pld_len(header: bytes) -> int:
    return int.from_bytes(header[:4], "big")


def _stream_hash(packets: list[ChainPacket]) -> str:
    """The SHA-256 of the packets' ciphertext joined in order, hex: a
    direction's stream from its first byte, as a proof hashes it."""
    return hashlib.sha256(b"".join(p.ciphertext for p in packets)).hexdigest()


def now() -> float:
    return time.time()
