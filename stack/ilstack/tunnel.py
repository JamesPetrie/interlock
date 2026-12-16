"""The tunnel: a TCP connection at the frontend carried through the interlock
to a local address at compute (by default the node's sshd), for the node's
traffic that is not inference.

Its packets travel beside requests and responses through the same
dispatchers, each in the first slot of a bucket, one a bucket and direction
(`Dispatcher.send(head=True)`): the slot the sender sees lost in the sync,
the one sent earliest, and the one an unlocked sender still sends. Each one
carries REFERENCE all zeros (`packet.NO_REFERENCE`), and that alone marks it:
no request or response packet references inbound 0:0, as none sits there.
Both directions carry KEY_COMMIT zero: no key, and the field is reserved on
outbound packets. A challenged outbound tunnel packet then opens and
verifies with nothing referenced to open, the prover has nothing to prove
(the export refuses it: NOT PROVEN), and the verifier charges it the most a
payload can carry. An outbound tunnel packet is full length (`size`, the
deployment's outbound length); the byte count is inside.

What a packet carries (`Segment`, big-endian, 24 bytes ahead of the data):
KIND, FLAGS, the data's length, the stream's number (`conn`), SEQ, ACK, END,
BOUND. One mechanism serves both directions:

- A stream's bytes go as numbered chunks (SEQ). A chunk goes once it is
  full, at the stream's end, and else `gather` after the first of its bytes
  came: on the frontend GATHER, on compute, where every packet is charged,
  COMPUTE_GATHER by default, so that a reply's bytes go in few packets at
  the cost of that wait. The receiver hands them on in order, holds those
  that come early and drops repeats.
- No packet confirms anything: ACK, the chunks received in order from the
  other side, rides along on every packet, and lets the sender let go of
  what it keeps for resending. The frontend's packets also carry BOUND: the
  last outbound bucket up to which every tunnel packet the interlock passed
  has come in or never will (the interlock keeps the order, a dispatcher
  drops what comes out of it; a certificate covers its
  buckets once the packets before it have come in). A chunk compute last
  sent in a bucket up to BOUND that the frontend lacks is lost: compute
  sends it again for the frontend's ACK or request only then, so neither a
  packet that waited before it was built nor a slow round trip makes it
  send one twice.
- The sender repairs what it sees lost on its own leg to the interlock: a
  chunk whose packet the dispatcher reports lost or refused (the sync, the
  pacer's drop report; the frontend also the suspects the audit settles as
  lost) goes again at once, as do requests, markers and RSTs, as many
  times as one search of the node's clock can cost (`clock_search`: the
  search needs a packet for each of its tries), then at growing waits
  (`LOST_WAIT`, `LOST_WAIT_MAX`), LOSSES more times at most (`own_bound`):
  a stream outlives a short outage of that leg and still closes when the
  leg stays dead; such a loss is not charged, the wait costs time only.
  The frontend also sends again the
  chunks it sent in a certificate's interval whose INWARD digest its log
  does not reproduce and no suspect explains.
- The receiver notices a loss on the leg from the interlock to it: a chunk
  numbered past the next one expected, or (compute) the frontend's marker
  (MARK, SEQ the chunks it has sent), which follows the frontend's last
  chunk after a short quiet time, a few times; or (frontend) a certificate
  whose OUTWARD digest its log does not reproduce. For a gap it waits
  `gap_wait` for the sender's own repair, then sends a re-send request (ASK:
  compute's from ACK up to END; the frontend's lists the ranges it lacks),
  repeated more slowly a bounded number of times, and closes the stream
  past that. For a certificate it asks at once, and again a few times at
  doubling waits while nothing comes in. The sender answers an ASK with the
  chunks it still keeps, and with nothing when it has none in that range.
- Compute never sends a packet on a timer: an outbound packet goes for
  bytes, for a loss the sync reports, for the frontend's ASK or ACK (as
  above), or as compute's own ASK or RST. With no loss on the frontend's
  legs, bytes into the node cost no outbound packet, and an idle tunnel
  sends nothing either way.

A stream opens with the frontend's chunk 0 (OPEN) and ends when both sides'
last chunks (FIN) have come in order; RST ends it at once, for an error
(the target refused the connection, a bound reached). The frontend takes
one connection at a time, and opens its stream when the connection's first
bytes come (a connection that says nothing costs nothing). `Endpoint` and
`Stream` are the mechanism without I/O; `FrontendTunnel` and
`ComputeTunnel` connect them to the dispatcher and the sockets.
"""
from __future__ import annotations

import asyncio
import bisect
import contextlib
import fcntl
import logging
import math
import os
import secrets
import socket
import stat
import struct
import sys
from collections import OrderedDict, deque
from dataclasses import dataclass

from . import packet as P
from .clock import SWEEP_STEP
from .dispatcher import REFUSALS, Dispatcher, Sent

log = logging.getLogger(__name__)

KIND = 0x54                     # 'T': the first byte of every tunnel payload
CHUNK, OPEN, FIN, RST, MARK, ASK = 0x01, 0x02, 0x04, 0x08, 0x10, 0x20
_FLAGS = CHUNK | OPEN | FIN | RST | MARK | ASK
ANY = 0xFFFFFFFF                # END or BOUND without a limit
_HEAD = struct.Struct(">BBHIIIII")   # KIND, FLAGS, length, conn, SEQ, ACK, END, BOUND
HEADER = _HEAD.size

GATHER = 0.002                  # s: bytes that come within this of the first are sent as one chunk
COMPUTE_GATHER = 1.0            # s: compute's by default (--tunnel-gather-ms): a chunk that is not full waits this
                                # long for more bytes, each packet being charged
MARKS = (0.25, 0.5, 2.0)        # s after the frontend's last new chunk: its markers (past an ssh round trip's wait)
ASKS = 4                        # re-send requests for one gap; one more wait past the last, then the stream closes
ASK_EVERY = 1.0                 # s: the least wait between two of them, doubled after each
TRIP = 0.1                      # s: the frontend's re-send requests go one at a time, this far apart at least
CERT_ASKS = 3                   # sends of the frontend's re-send request for a certificate while nothing comes in,
                                # `trip`, then twice and four times that apart
RST_AGAIN = (0.5, 2.0)          # s after the frontend's own RST: it goes again (free); it cannot see it lost
                                # past the interlock
RST_ANSWERS = 3                 # RSTs the frontend sends in answer to the packets of a stream it does not know
LAST_SEQ = ANY - 1              # the highest chunk number: a stream that gets there closes (RST) rather than wrap
LOSSES = 16                     # compute's sends of one chunk again on the other side's request (each charged): past
                                # that the stream closes. Also the losses of one item on its sender's own leg past
                                # those one search of the node's clock can cost (`own_bound`)
LOST_WAIT = 0.001               # s: the wait of an item lost on its own leg past what a clock search can cost
                                # (`clock_search`), a bucket (the node's own), doubled after each further loss
LOST_WAIT_MAX = 0.25            # s: ... up to this: at 1 ms buckets LOSSES such waits span about 2.3 s
CLOCK_MAX_DELAY = 0.010         # s: the longest round trip the node's clock tries (--max-delay-ms's default)
KEEP_BYTES = 16 << 20           # what a sender keeps for resending: the newest chunks the other side has not
                                # counted as received, up to this many bytes
AHEAD = 8192                    # chunks a receiver holds past a gap
PENDING = 1 << 20               # bytes read from the local connection and not yet sent: reading pauses above this
KEEP_STREAMS = 16               # ended streams kept, to answer re-send requests
MAX_QUEUED = 2                  # tunnel packets handed to the dispatcher and not built yet, per node
TAG_KEEP = 30.0                 # s: how long a sent packet's tag stays with the dispatcher for its loss report
UNIX_PATH = 107 if sys.platform.startswith("linux") else 103   # bytes a Unix socket's path takes at most

# What the frontend writes to a connection on its Unix socket (`ilstack tunnel-connect` reads it): frames of a kind
# and the data's length ahead of the data. LOCAL_DATA: bytes; LOCAL_EOF: the far end's sending ended; LOCAL_END: the
# stream's end, no data when it ended cleanly, else what closed it (RST, a refusal), and the connection closes.
LOCAL_FRAME = struct.Struct(">BI")
LOCAL_DATA, LOCAL_EOF, LOCAL_END = 0, 1, 2


@dataclass
class Segment:
    """A tunnel packet's payload."""
    flags: int
    conn: int
    seq: int = 0
    ack: int = 0
    data: bytes = b""
    end: int = ANY
    bound: int = ANY

    def pack(self, size: int | None = None, unit: int = P.TOKEN_UNIT) -> bytes:
        """The payload, padded with zeros to `size` bytes, or else to a whole number of `unit`s."""
        body = _HEAD.pack(KIND, self.flags, len(self.data), self.conn, self.seq, self.ack, self.end, self.bound)
        body += self.data
        if size is None:
            size = -(-len(body) // unit) * unit
        if len(body) > size:
            raise ValueError(f"a tunnel payload of {len(body)} bytes does not fit {size}")
        return body + bytes(size - len(body))

    @classmethod
    def unpack(cls, payload: bytes) -> "Segment":
        if len(payload) < HEADER:
            raise ValueError("shorter than a tunnel header")
        kind, flags, length, conn, seq, ack, end, bound = _HEAD.unpack_from(payload)
        if kind != KIND or not flags or flags & ~_FLAGS or HEADER + length > len(payload):
            raise ValueError("not a tunnel payload")
        return cls(flags, conn, seq, ack, bytes(payload[HEADER:HEADER + length]), end, bound)


def clock_search(bucket_ms: float, max_delay: float = CLOCK_MAX_DELAY) -> int:
    """The losses in a row one search of the node's clock can cost an item
    it sends, on a leg that works. A clock whose lock has lapsed (no packet
    of its own for a while) and whose try then misses searches its round
    trip anew (`clock.SyncClock`): SWEEP_STEP of a bucket more after each
    miss up to `max_delay`, then from zero, and every try misses until
    then: 1 + max_delay / (SWEEP_STEP of a bucket) misses that step it (21
    at 1 ms buckets and 10 ms). The item's sends are the tries; it has one
    send in flight at a time, and the one in flight when the clock steps
    belongs to the try before and misses as well: two losses a step at
    most, 42. An item lost that often goes again at once
    (`Stream._lost_wait`), so the search goes at its own pace (a try a
    round trip to the sync: some 0.3 s at 1 ms buckets)."""
    return 2 * (1 + math.ceil(max_delay / (SWEEP_STEP * bucket_ms / 1000) - 1e-9))


def own_bound(bucket_ms: float, max_delay: float = CLOCK_MAX_DELAY) -> int:
    """The bound on one item's losses in a row on its sender's own leg: a
    clock search's (`clock_search`), and LOSSES at growing waits past it."""
    return clock_search(bucket_ms, max_delay) + LOSSES


def _ranges(data: bytes) -> list[tuple[int, int]]:
    """A re-send request's ranges, (first, end) pairs of u32: none when the data is not that."""
    if len(data) % 8:
        return []
    v = struct.unpack(f">{len(data) // 4}I", data)
    return list(zip(v[::2], v[1::2]))


@dataclass(eq=False)
class TunnelTag:
    """What a tunnel packet stands for, the dispatcher's tag: the stream,
    the chunk (None for a packet without one) and which send of the stream
    it was."""
    conn: int
    seq: int | None
    flags: int
    number: int
    bound: int = ANY


@dataclass
class Settings:
    gap_wait: float                 # s a receiver waits for the sender's own repair before it asks
    marks: tuple = ()               # s after the last new chunk: the markers (the frontend's)
    trip: float = TRIP              # s: the frontend's re-send requests go one at a time, this far apart at least,
                                    # and its certificate request goes again after it (then doubled)
    rst_again: tuple = ()           # s after this side's own RST: it goes again (the frontend's)
    gather: float = GATHER
    asks: int = ASKS
    ask_every: float = ASK_EVERY
    losses: int = LOSSES            # compute's re-sends of one chunk on request
    own_losses: int = own_bound(1.0)    # one item's losses in a row on this side's own leg (`own_bound`)
    lost_at_once: int = clock_search(1.0)   # ... that go again at once (`clock_search`)
    lost_wait: float = LOST_WAIT    # s: a bucket
    lost_wait_max: float = LOST_WAIT_MAX
    keep: int = KEEP_BYTES
    ahead: int = AHEAD


@dataclass
class TunnelStats:
    connections: int = 0
    packets: int = 0                # tunnel packets sent, every kind: on compute, each one a charged slot
    chunks: int = 0                 # chunks sent the first time
    resent_lost: int = 0            # chunks sent again for a loss or refusal the dispatcher reported
    resent_asked: int = 0           # ... for the other side's re-send request
    resent_audit: int = 0           # ... for a certificate whose inward digest the log did not reproduce
    resent_ack: int = 0             # ... for the other side's counter, which lacked it long after it went (compute)
    asks: int = 0                   # re-send requests sent
    marks: int = 0                  # markers sent
    resets: int = 0                 # RSTs sent
    received: int = 0
    repeats: int = 0                # chunks that came again, dropped
    early: int = 0                  # chunks that came past a gap, held
    unknown: int = 0                # packets of no stream kept
    malformed: int = 0
    bytes_out: int = 0              # from the local connection, sent
    bytes_in: int = 0               # received in order, for the local connection
    lost: int = 0                   # loss reports
    refused: int = 0                # ... of them refusals
    ended: int = 0                  # streams that ended with both FINs
    reset: int = 0                  # streams that ended with a reset, either side's
    refused_connections: int = 0    # local connections refused: one at a time
    errors: int = 0                 # unexpected errors, each logged: the stream it hit closed


@dataclass(eq=False)
class _Chunk:
    seq: int
    flags: int
    data: bytes
    number: int = 0                 # the stream's send that carried it last
    bucket: int | None = None       # the bucket of that send, once built
    now: bool = False               # to go again, at once or from `at`
    at: float = 0.0                 # when it may go again (after own-leg losses: `Stream._lost_wait`)
    why: str = ""                   # what for: a TunnelStats counter
    losses: int = 0
    refusals: int = 0
    asked: int = 0                  # sends again the other side asked for (compute's: `losses` at most)


class Stream:
    """One stream's two directions at one end, without I/O: `write` and
    `end` take the local connection's bytes, `inbox` holds what has come in
    order for it; `receive`, `lost` and `built` take what the dispatcher
    says; `due` gives the packets to send now, `wake` when to ask again."""

    def __init__(self, conn: int, capacity: int, settings: Settings, stats: TunnelStats, opener: bool,
                 seen=lambda: 0):
        self.conn, self.capacity, self.s, self.stats = conn, capacity, settings, stats
        self.opener = opener                # the frontend's end
        self.seen = seen                    # the frontend's BOUND (`Endpoint.seen`)
        # sending
        self.pending = bytearray()
        self.pending_since: float | None = None # when the first byte still waiting came
        self.arrivals: deque[list] = deque()    # [bytes, when] of each write still (partly) waiting, oldest first
        self.eof = False
        self.open_cut = not opener          # the opener's chunk 0 carries OPEN
        self.fin_cut = False
        self.next_seq = 0
        self.kept: OrderedDict[int, _Chunk] = OrderedDict()
        self.kept_bytes = 0
        self.confirmed = 0                  # the other side's ACK: chunks it has in order
        self.dropped = 0                    # chunks below this were let go unconfirmed, for room
        self.marks_at: list[float] = []
        self.cert_bound: int | None = None  # the certificate re-send request out (the frontend's): its BOUND
        self.cert_at = 0.0                  # when it goes (again)
        self.cert_left = 0                  # sends of it left
        self.ask_sent_at: float | None = None   # the last re-send request, either kind
        self.control_losses = 0             # own-leg losses of re-send requests and markers since the last progress
        self.control_refusals = 0
        # receiving
        self.expected = 0
        self.held: dict[int, Segment] = {}
        self.marked = 0                     # the other side's chunk count, from its marker
        self.inbox = bytearray()
        self.opened = False                 # chunk 0 with OPEN came (the other side opened the stream)
        self.fin_in = False
        self.gap_since: float | None = None
        self.ask_at = 0.0
        self.asks_sent = 0
        # the end
        self.reset: str | None = None
        self.rst_out = False
        self.rst_sends = 0
        self.rst_losses = 0                 # own-leg losses of this side's RST
        self.rst_at = 0.0
        self.rst_again_at: list[float] | None = None   # this side's RST: when it goes again (None: not scheduled yet)
        self.number = 0

    @property
    def finished(self) -> bool:
        return self.reset is not None or (self.fin_cut and self.fin_in)

    def backlog(self) -> int:
        return len(self.pending)

    # --- the local side ------------------------------------------------------

    def write(self, data: bytes, now: float) -> None:
        if self.reset is None and not self.eof and data:
            if not self.pending:
                self.pending_since = now
            self.pending += data
            self.arrivals.append([len(data), now])

    def _taken(self, n: int) -> None:
        """`n` bytes left `pending` in a chunk: what waits now waits from
        when its own first byte came, not the chunk's before it."""
        while n and self.arrivals:
            if self.arrivals[0][0] <= n:
                n -= self.arrivals.popleft()[0]
            else:
                self.arrivals[0][0] -= n
                n = 0
        self.pending_since = self.arrivals[0][1] if self.arrivals else None

    def end(self, now: float) -> None:
        self.eof = True

    def abort(self, reason: str) -> None:
        """The stream ends now; the other side is told (RST)."""
        if self.reset is None:
            self.reset = reason
            self.rst_out = True
            self.stats.reset += 1
            self._clear()

    def _clear(self) -> None:
        self.kept.clear()
        self.kept_bytes = 0
        self.pending.clear()
        self.arrivals.clear()
        self.pending_since = None
        self.held.clear()
        self.marks_at.clear()
        self.cert_bound = None
        self.gap_since = None

    # --- what comes in ---------------------------------------------------------

    def receive(self, seg: Segment, now: float) -> None:
        self.stats.received += 1
        if seg.flags & RST:
            if not self.finished:
                self.reset = "reset by the other side"
                self.rst_again_at = []
                self.stats.reset += 1
                self._clear()
            return
        if self.reset is not None:                              # the other side missed the RST: again, a few times, not
            if self.rst_sends < 3 and now >= self.rst_at + self.s.gap_wait:   # for what crossed it on the way
                self.rst_out = True
            return
        confirmed = self.confirmed
        self._confirm(seg.ack)
        if seg.flags & ASK:
            self._asked(seg, now)
            return
        if not self.opener:
            self._behind(seg.ack, seg.bound)
        advanced = new = False
        if seg.flags & MARK:
            self.marked = max(self.marked, seg.seq)
        if seg.flags & CHUNK:
            if seg.seq < self.expected or seg.seq in self.held:
                self.stats.repeats += 1
            elif seg.seq - self.expected < self.s.ahead:
                new = True
                if seg.seq != self.expected:
                    self.stats.early += 1
                self.held[seg.seq] = seg
                while not self.fin_in and (c := self.held.pop(self.expected, None)) is not None:
                    if c.flags & OPEN and c.seq == 0:
                        self.opened = True
                    self.inbox += c.data
                    self.stats.bytes_in += len(c.data)
                    self.fin_in = bool(c.flags & FIN)
                    self.expected += 1
                    advanced = True
                if self.fin_in:
                    self.held.clear()
        if new:
            self.cert_bound = None                              # something came: what the certificate's request is
                                                                # for, or a gap that shows it
        if advanced or self.confirmed > confirmed:
            self.control_losses = self.control_refusals = 0
        self._gap(now, advanced)

    def _confirm(self, ack: int) -> None:
        """The other side has the chunks below `ack`: no need to keep them."""
        if self.confirmed < ack <= self.next_seq:
            self.confirmed = ack
            while self.kept and next(iter(self.kept)) < ack:
                self.kept_bytes -= len(self.kept.popitem(last=False)[1].data)

    def _asked(self, seg: Segment, now: float) -> None:
        """A re-send request. Compute's (no data) names the first chunk it
        lacks (ACK) and the end of what it has seen (END): the frontend sends
        again every chunk it keeps in that range, so that one request repairs
        every gap (compute drops the repeats by number). The frontend's lists
        the ranges it lacks (its data): compute sends again those whose last
        send went in a bucket up to BOUND, lost; one sent later is on its way."""
        first = seg.ack
        if first < self.dropped:
            self.abort(f"the other side asks for chunk {first} again, which is no longer kept (the newest "
                       f"{self.s.keep} bytes are)")
            return
        if first < self.confirmed:
            self.abort(f"the other side asks for chunk {first} again after it had counted chunks up to "
                       f"{self.confirmed} received: it has lost the stream")
            return
        ranges = _ranges(seg.data) if seg.data else [(first, seg.end)]
        for c in list(self.kept.values()):
            if c.bucket is None or c.now or c.bucket > seg.bound or not any(a <= c.seq < b for a, b in ranges):
                continue
            if not self._again(c, "resent_asked"):
                return

    def _behind(self, ack: int, bound: int) -> None:
        """Compute: the frontend's counter (`ack`) lacks a chunk whose last
        send went in a bucket up to the frontend's BOUND: it went missing
        unseen (lost on this side's leg and its sync lost too), and goes
        again. The only re-send without a loss report or a request."""
        c = self.kept.get(ack)
        if c is not None and c.bucket is not None and not c.now and c.bucket <= bound:
            self._again(c, "resent_ack")

    def _again(self, c: _Chunk, why: str) -> bool:
        """A chunk the other side asks for again (its request or counter)
        goes again; on compute, where each send is charged, `losses` times at
        most: past that the stream closes (False)."""
        if not self.opener:
            c.asked += 1
            if c.asked > self.s.losses:
                reason = f"chunk {c.seq} was asked for again {c.asked} times, the most is {self.s.losses}"
                log.warning("tunnel stream %08x: %s; the stream closes", self.conn, reason)
                self.abort(reason)
                return False
        c.now, c.why = True, why
        return True

    def _seen_end(self) -> int:
        """Past the last chunk known to exist: the highest held, or the other side's marker."""
        return max(max(self.held, default=self.expected - 1) + 1, self.marked)

    def _missing(self, tail: bool) -> bytes:
        """The chunks this side lacks, as ranges (first, end) packed: the
        holes up to the highest held, with `tail` everything past the
        highest too; as many as a packet takes."""
        ranges, at = [], self.expected
        for seq in sorted(self.held):
            if seq > at:
                ranges.append((at, seq))
            at = seq + 1
        if tail:
            ranges.append((at, ANY))
        ranges = ranges[:self.capacity // 8]
        return struct.pack(f">{2 * len(ranges)}I", *(x for r in ranges for x in r))

    def _gap_end(self) -> int | None:
        """The first chunk past the gap, None without one."""
        if self.held:
            return min(self.held)
        if self.marked > self.expected and not self.fin_in:
            return self.marked
        return None

    def _gap(self, now: float, advanced: bool) -> None:
        if self._gap_end() is None:
            self.gap_since = None
        elif self.gap_since is None or advanced:                # a new gap, or the old one partly repaired: wait again
            self.gap_since, self.asks_sent, self.ask_at = now, 0, now + self.s.gap_wait

    def lost(self, tag: TunnelTag, refused: bool, now: float) -> None:
        """The dispatcher's report that one of this stream's packets did not
        make it: it goes again, at once after its first losses on this
        side's own leg and spaced after more (`_lost_wait`); a refusal (never
        sent) goes again at once."""
        if self.reset is not None:
            if tag.flags & RST and tag.number == self.number and self.rst_sends < self.s.own_losses:
                wait = 0.0
                if not refused:
                    self.rst_losses += 1
                    wait = self._lost_wait(self.rst_losses)
                if wait <= 0:
                    self.rst_out = True
                else:
                    if self.rst_again_at is None:
                        self.rst_again_at = []
                    bisect.insort(self.rst_again_at, now + wait)
            return
        if tag.seq is not None:
            c = self.kept.get(tag.seq)
            if c is None or c.number != tag.number:
                return                                          # confirmed meanwhile, or an earlier send of it
            wait = 0.0
            if refused and c.refusals < REFUSALS:
                c.refusals += 1
            else:
                c.losses += 1
                if c.losses > self.s.own_losses:
                    self.abort(f"chunk {c.seq} was not taken by the interlock in {c.losses} sends")
                    return
                wait = self._lost_wait(c.losses)
            c.now, c.why, c.at = True, "resent_lost", now + wait
        elif tag.flags & ASK:
            wait = self._control_lost(refused)
            if wait is None:
                return
            self.ask_sent_at = None                             # it did not go: the next one need not wait for it
            if tag.bound != ANY:
                if self.cert_bound is not None:                 # a certificate's request: again
                    self.cert_at, self.cert_left = now + wait, self.cert_left + 1
            elif self.gap_since is not None:
                self.ask_at, self.asks_sent = now + wait, max(0, self.asks_sent - 1)
        elif tag.flags & MARK and tag.number == self.number:
            wait = self._control_lost(refused)
            if wait is not None:
                bisect.insort(self.marks_at, now + wait)

    def _lost_wait(self, losses: int) -> float:
        """How long an item lost on this side's own leg `losses` times in a
        row waits before it goes again: not at all the first `lost_at_once`
        times (what a search of the node's clock can cost, whose tries are
        its sends: `clock_search`), then `lost_wait` (a bucket), doubled after
        each further loss, `lost_wait_max` at most. A loss there is not
        charged (the interlock did not take the packet): the wait costs time
        only, and spreads the `own_losses` bound over seconds of a dead leg
        instead of milliseconds."""
        k = losses - self.s.lost_at_once
        return 0.0 if k <= 0 else min(self.s.lost_wait_max, self.s.lost_wait * 2.0 ** min(k - 1, 64))

    def _control_lost(self, refused: bool) -> float | None:
        """A re-send request or marker the interlock did not take, bounded as
        a chunk's sends are and spaced the same way, by the losses since the
        last progress: how long it waits before it goes again; None when past
        the bound: the stream closed."""
        if refused and self.control_refusals < REFUSALS:
            self.control_refusals += 1
            return 0.0
        self.control_losses += 1
        if self.control_losses > self.s.own_losses:
            self.abort(f"re-send requests and markers were not taken by the interlock in {self.control_losses} "
                       f"sends")
            return None
        return self._lost_wait(self.control_losses)

    def built(self, tag: TunnelTag, bucket: int) -> None:
        c = self.kept.get(tag.seq) if tag.seq is not None else None
        if c is not None and c.number == tag.number:
            c.bucket = bucket

    def certificate(self, first: int, last: int, inward: bool, outward: bool, now: float) -> None:
        """A certificate for buckets `first`..`last` that the log does not
        reproduce and no suspect explains: the chunks sent in it go again
        when INWARD fails; a re-send request goes when OUTWARD fails, for
        what this side lacks from chunks sent up to `last`, and again at
        doubling waits from `trip` while nothing comes in, a bounded number of
        times (it may be lost past the interlock)."""
        if self.reset is not None:
            return
        if not inward:
            for c in self.kept.values():
                if c.bucket is not None and first <= c.bucket <= last and not c.now:
                    c.now, c.why = True, "resent_audit"
        if not outward and not self.fin_in:
            self.cert_bound = last if self.cert_bound is None else max(self.cert_bound, last)
            self.cert_at, self.cert_left = now, CERT_ASKS

    # --- what goes out ----------------------------------------------------------

    def _emit(self, seg: Segment, out: list, bound: int = ANY) -> TunnelTag:
        seg.ack = self.expected
        if self.opener:                                         # what this side has seen of the outbound buckets
            seg.bound = self.seen() if seg.bound == ANY else max(seg.bound, self.seen())
        self.number += 1
        tag = TunnelTag(self.conn, seg.seq if seg.flags & CHUNK else None, seg.flags, self.number, bound)
        out.append((seg, tag))
        self.stats.packets += 1
        return tag

    def _send_chunk(self, c: _Chunk, out: list) -> None:
        self._emit(Segment(c.flags, self.conn, c.seq, data=c.data), out)
        c.number, c.bucket = self.number, None

    def _can_cut(self, now: float) -> bool:
        if self.fin_cut:
            return False
        if not self.open_cut or self.eof or len(self.pending) >= self.capacity:
            return True
        return bool(self.pending) and now >= self.pending_since + self.s.gather

    def due(self, now: float, limit: int | None = None) -> list[tuple[Segment, TunnelTag]]:
        """The packets to send now, at most `limit`: an RST; chunks to send
        again; re-send requests; new chunks; a marker."""
        out: list[tuple[Segment, TunnelTag]] = []

        def room() -> bool:
            return limit is None or len(out) < limit
        if self.reset is not None and self.rst_again_at and now >= self.rst_again_at[0]:
            self.rst_again_at.pop(0)
            self.rst_out = True
        if self.rst_out:
            if room():
                self.rst_out = False
                self.rst_sends += 1
                self.rst_at = now
                if self.rst_again_at is None:                   # this side's own: again later, a few times
                    self.rst_again_at = [now + t for t in self.s.rst_again]
                self._emit(Segment(RST, self.conn), out)
                self.stats.resets += 1
            return out
        if self.reset is not None:
            return out
        for c in [c for c in self.kept.values() if c.now and c.at <= now]:
            if not room():
                return out
            c.now = False
            self._send_chunk(c, out)
            setattr(self.stats, c.why, getattr(self.stats, c.why) + 1)
        if self.cert_bound is not None and now >= max(self.cert_at, self._ask_free()) and room():
            if self.cert_left <= 0:
                self.cert_bound = None                          # asked often enough: nothing came, nothing lacks
            else:
                self.cert_left -= 1
                self.ask_sent_at = now
                self.cert_at = now + self.s.trip * 2 ** max(0, CERT_ASKS - 1 - self.cert_left)
                self._emit(Segment(ASK, self.conn, data=self._missing(True), bound=self.cert_bound), out,
                           self.cert_bound)
                self.stats.asks += 1
        if self.gap_since is not None and now >= max(self.ask_at, self._ask_free()) and room():
            if self.asks_sent >= self.s.asks:
                self.abort(f"chunk {self.expected} is still missing after {self.asks_sent} re-send requests")
                return out + self.due(now, None if limit is None else limit - len(out))
            seg = Segment(ASK, self.conn, data=self._missing(False)) if self.opener else \
                Segment(ASK, self.conn, end=self._seen_end())
            self._emit(seg, out)
            self.stats.asks += 1
            self.asks_sent += 1
            self.ask_sent_at = now
            self.ask_at = now + max(self.s.gap_wait, self.s.ask_every) * 2 ** (self.asks_sent - 1)
        while room() and self._can_cut(now):
            if self.next_seq >= LAST_SEQ:
                self.abort(f"the stream has sent {self.next_seq} chunks, the most their counter takes")
                return out + self.due(now, None if limit is None else limit - len(out))
            data = bytes(self.pending[:self.capacity])
            del self.pending[:self.capacity]
            self._taken(len(data))
            flags = CHUNK | (0 if self.open_cut else OPEN) | (FIN if self.eof and not self.pending else 0)
            self.open_cut = True
            self.fin_cut = bool(flags & FIN)
            c = _Chunk(self.next_seq, flags, data)
            self.next_seq += 1
            self.kept[c.seq] = c
            self.kept_bytes += len(data)
            while self.kept_bytes > self.s.keep and len(self.kept) > 1:
                old = self.kept.popitem(last=False)[1]
                self.kept_bytes -= len(old.data)
                self.dropped = old.seq + 1
            self._send_chunk(c, out)
            self.stats.chunks += 1
            self.stats.bytes_out += len(data)
            self.marks_at = [now + m for m in self.s.marks]
        if self.marks_at and now >= self.marks_at[0] and room():
            self.marks_at.pop(0)
            if self.confirmed < self.next_seq:                  # the other side's ACK does not show them all
                self._emit(Segment(MARK, self.conn, self.next_seq), out)
                self.stats.marks += 1
        return out

    def _ask_free(self) -> float:
        """When the next re-send request may go: one at a time, `trip` apart."""
        return -math.inf if self.ask_sent_at is None else self.ask_sent_at + self.s.trip

    def wake(self, now: float) -> float | None:
        """When `due` may have something next; None: only what comes in can change that."""
        if self.rst_out:
            return now
        if self.reset is not None:
            return self.rst_again_at[0] if self.rst_again_at else None
        times = []
        again = min((c.at for c in self.kept.values() if c.now), default=None)
        if again is not None:
            if again <= now:
                return now
            times.append(again)
        if self.cert_bound is not None:
            times.append(max(self.cert_at, self._ask_free()))
        if self.gap_since is not None:
            times.append(max(self.ask_at, self._ask_free()))
        if not self.fin_cut:
            if not self.open_cut or self.eof or len(self.pending) >= self.capacity:
                return now
            if self.pending:
                times.append(self.pending_since + self.s.gather)
        if self.marks_at:
            times.append(self.marks_at[0])
        return min(times, default=None)


class Endpoint:
    """One end's streams, by number, without I/O. The opener (the frontend)
    opens them; the other end (compute) takes a stream it does not know from
    its first chunk or marker."""

    def __init__(self, capacity: int, settings: Settings, opener: bool):
        self.capacity, self.settings, self.opener = capacity, settings, opener
        self.stats = TunnelStats()
        self.streams: dict[int, Stream] = {}
        self.seen = 0                                           # the last outbound bucket up to which every tunnel
        # packet the interlock passed has come in or never will (the frontend's): from the packets, in order, and the
        # certificates
        self._gone: deque[int] = deque(maxlen=256)              # numbers of streams let go: their packets are stale
        self._answered: OrderedDict[int, int] = OrderedDict()   # the frontend: RSTs sent for a stream it does not know
        self._answers: deque[int] = deque()                     # ... to send

    def open(self) -> Stream:
        conn = 0
        while conn == 0 or conn in self.streams or conn in self._gone:
            conn = secrets.randbits(32)
        return self._add(conn)

    def _add(self, conn: int) -> Stream:
        st = Stream(conn, self.capacity, self.settings, self.stats, self.opener, lambda: self.seen)
        self.streams[conn] = st
        self.stats.connections += 1
        ended = [c for c, s in self.streams.items() if s.finished]
        for c in ended[:max(0, len(ended) - KEEP_STREAMS)]:
            del self.streams[c]
            self._gone.append(c)
        return st

    def receive(self, payload: bytes, now: float, bucket: int | None = None) -> Stream | None:
        """A tunnel packet's payload; `bucket` the packet's."""
        if bucket is not None:
            self.seen = max(self.seen, bucket)
        try:
            seg = Segment.unpack(payload)
        except ValueError:
            self.stats.malformed += 1
            return None
        st = self.streams.get(seg.conn)
        if st is None:
            if self.opener or seg.conn in self._gone or not seg.flags & (CHUNK | MARK):
                self.stats.unknown += 1
                if self.opener and not seg.flags & RST:
                    self._answer(seg.conn)
                return None
            st = self._add(seg.conn)
        was = st.finished
        try:
            st.receive(seg, now)
        except Exception as e:
            self.failed(st, e)
        if st.finished and not was:
            self.stats.ended += st.reset is None
        return st

    def _answer(self, conn: int) -> None:
        """The frontend: a packet of a stream it does not know (it was
        restarted, or the stream's RST was lost on the way to compute) gets
        an RST (free), a few times for one stream at most: compute closes
        its end, which would otherwise stay, and send what its target writes."""
        n = self._answered.pop(conn, 0)
        self._answered[conn] = n + 1
        while len(self._answered) > 256:
            self._answered.popitem(last=False)
        if n < RST_ANSWERS:
            self._answers.append(conn)

    def failed(self, st: Stream, e: Exception) -> None:
        """An unexpected error on this stream: logged once, and the stream closes (RST)."""
        if st.reset is None:
            self.stats.errors += 1
            log.error("tunnel stream %08x: %r; the stream closes", st.conn, e, exc_info=e)
            st.abort(f"an error: {e!r}")

    def lost(self, tag: TunnelTag, refused: bool, now: float) -> None:
        self.stats.lost += 1
        self.stats.refused += refused
        st = self.streams.get(tag.conn)
        if st is not None:
            st.lost(tag, refused, now)

    def built(self, tag: TunnelTag, bucket: int) -> None:
        st = self.streams.get(tag.conn)
        if st is not None:
            st.built(tag, bucket)

    def covered(self, last: int) -> None:
        """The frontend: a certificate for buckets up to `last` came, and
        the packets that came before it have: every outbound tunnel packet up
        to `last` that the interlock passed has come in or never will."""
        self.seen = max(self.seen, last)

    def certificate(self, first: int, last: int, inward: bool, outward: bool, now: float) -> None:
        for st in self.streams.values():
            st.certificate(first, last, inward, outward, now)

    def due(self, now: float, limit: int | None = None) -> list[tuple[Segment, TunnelTag]]:
        out = []
        while self._answers and (limit is None or len(out) < limit):
            conn = self._answers.popleft()
            out.append((Segment(RST, conn), TunnelTag(conn, None, RST, 0)))
            self.stats.packets += 1
            self.stats.resets += 1
        for st in list(self.streams.values()):
            if limit is not None and len(out) >= limit:
                break
            was = st.finished
            try:
                out += st.due(now, None if limit is None else limit - len(out))
            except Exception as e:
                self.failed(st, e)
            if st.finished and not was:
                self.stats.ended += st.reset is None
        return out

    def wake(self, now: float) -> float | None:
        if self._answers:
            return now
        return min((w for st in self.streams.values() if (w := st.wake(now)) is not None), default=None)


# --- the nodes' ends: dispatcher and sockets -----------------------------------------

@dataclass(eq=False)
class _Local:
    reader: asyncio.StreamReader | None = None
    writer: asyncio.StreamWriter | None = None
    task: asyncio.Task | None = None
    eof_sent: bool = False
    framed: bool = False                # the frontend's Unix socket: LOCAL_FRAME


class Tunnel:
    """A node's end: `Endpoint` with the dispatcher and the local
    connections. The node hands it its tunnel packets (`owns_packet`,
    `receive`) and their loss reports (`owns_tag`, `lost`). `rate`: at most
    that many tunnel packets a second from this node (default: no limit but
    one a bucket)."""

    name = "tunnel"

    def __init__(self, dispatcher: Dispatcher, params: P.Params, direction: int, settings: Settings,
                 size: int | None = None, rate: float | None = None):
        self.dispatcher, self.params, self.direction, self.rate = dispatcher, params, direction, rate
        self.size = size if direction == P.OUTBOUND else None
        if direction == P.OUTBOUND and size is None:
            raise ValueError("an outbound tunnel packet has the fixed outbound length: give it")
        capacity = (self.size or params.s_max) - HEADER
        capacity -= capacity % params.token_unit
        if capacity <= 0:
            raise ValueError(f"a packet of {self.size or params.s_max} bytes leaves no room past the tunnel's "
                             f"{HEADER}-byte header")
        self.endpoint = Endpoint(capacity, settings, opener=direction == P.INBOUND)
        self.stats = self.endpoint.stats
        self._kick = asyncio.Event()
        self._locals: dict[int, _Local] = {}
        self._queued: list[tuple[Sent, TunnelTag]] = []         # handed to the dispatcher, not built yet
        self._kept: deque[tuple[float, Sent]] = deque()         # their tags stay with the dispatcher a while
        self._next_send = 0.0
        self._tasks: list[asyncio.Task] = []
        self._side: set[asyncio.Task] = set()                   # tasks of one stream (compute's connects)
        self._errors: set[str] = set()                          # errors outside a stream, logged once each
        # Compute's log keeps no tunnel packet past what the loss reports need: nothing there reads them back
        # (the frontend's log keeps them, as a challenge opens them)
        self._unlog = direction == P.OUTBOUND

    # --- what the node hands over ---------------------------------------------

    @staticmethod
    def owns_packet(pkt: P.Traffic) -> bool:
        return pkt.reference == P.NO_REFERENCE

    @staticmethod
    def owns_tag(tag: object) -> bool:
        return isinstance(tag, TunnelTag)

    def receive(self, pkt: P.Traffic) -> None:
        if self._unlog:
            self.dispatcher.log.remove(pkt.id)
        st = self.endpoint.receive(pkt.payload, self._now(), pkt.id.bucket)
        if st is not None:
            self._flush(st)
        self._kick.set()

    def lost(self, id: P.Id, tag: TunnelTag, refused: bool) -> None:
        self.endpoint.lost(tag, refused, self._now())
        self._kick.set()

    def statistics(self) -> dict:
        return {**vars(self.stats), "open": sum(not st.finished for st in self.endpoint.streams.values())}

    # --- running ----------------------------------------------------------------

    async def start(self) -> None:
        self._tasks.append(asyncio.create_task(self._run()))

    async def stop(self) -> None:
        tasks = self._tasks + list(self._side) + [l.task for l in self._locals.values() if l.task is not None]
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except asyncio.CancelledError:
                pass
            except Exception:
                log.exception("%s: a task had failed", self.name)
        for local in self._locals.values():
            if local.writer is not None:
                local.writer.close()
        self._locals.clear()

    @staticmethod
    def _now() -> float:
        return asyncio.get_running_loop().time()

    def _spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self._side.add(t)
        t.add_done_callback(self._side.discard)

    def _error(self, e: Exception) -> None:
        """An unexpected error outside a stream: logged once (each kind), and the tunnel goes on."""
        self.stats.errors += 1
        what = f"{type(e).__name__}: {e}"
        if what not in self._errors:
            self._errors.add(what)
            log.error("%s: %s; it goes on", self.name, what, exc_info=e)

    async def _run(self) -> None:
        bucket = self.params.bucket_ms / 1000
        while True:
            self._kick.clear()
            try:
                delay = self._turn(bucket)
            except Exception as e:
                self._error(e)
                delay = bucket
            try:
                await asyncio.wait_for(self._kick.wait(), delay)
            except asyncio.TimeoutError:
                pass

    def _turn(self, bucket: float) -> float | None:
        """One round: what is due goes to the dispatcher; how long to wait for the next."""
        now = self._now()
        self._settle_queued()
        self._before_send(now)
        room = MAX_QUEUED - len(self._queued)
        if self.rate is not None:
            room = min(room, 1) if now >= self._next_send else 0
        went = False
        if room > 0:
            for seg, tag in self.endpoint.due(now, room):
                try:
                    self._send(seg, tag, now)
                except Exception as e:
                    st = self.endpoint.streams.get(tag.conn)
                    self.endpoint.failed(st, e) if st is not None else self._error(e)
                went = True
            self._settle_queued()
        for st in list(self.endpoint.streams.values()):
            self._flush(st)
        while self._kept and now - self._kept[0][0] > TAG_KEEP and self._kept[0][1].done.is_set():
            sent = self._kept.popleft()[1]                      # built and long settled (one not built yet stays:
            self.dispatcher.forget(sent)                        # it waits for the first sync, in `_queued`)
            if self._unlog:
                for id in sent.ids:
                    self.dispatcher.log.remove(id)
        wake = self.endpoint.wake(now)
        if room <= 0:
            delay = max(self._next_send - now, 0.0) if self.rate is not None and self._queued == [] else bucket
        elif wake is None:
            delay = None
        else:
            delay = max(0.0, wake - now)
            if delay == 0 and not went:
                delay = bucket                                  # due but nothing went: do not spin
        if self._queued or self._waiting():
            delay = bucket if delay is None else min(delay, bucket)
        return delay

    def _waiting(self) -> bool:
        return False

    def _before_send(self, now: float) -> None:
        pass

    def _settle_queued(self) -> None:
        still = []
        for sent, tag in self._queued:
            if sent.done.is_set():
                self.endpoint.built(tag, sent.ids[0].bucket)
            else:
                still.append((sent, tag))
        self._queued = still

    def _send(self, seg: Segment, tag: TunnelTag, now: float) -> None:
        payload = seg.pack(self.size, self.params.token_unit)
        sent = self.dispatcher.send([payload], reference=P.NO_REFERENCE, tag=tag, head=True)
        self._queued.append((sent, tag))
        self._kept.append((now, sent))
        if self.rate is not None:
            self._next_send = now + 1 / self.rate

    # --- the local connections ---------------------------------------------------

    def _flush(self, st: Stream) -> None:
        """What has come in order to the local connection; closed once the stream has ended."""
        local = self._locals.get(st.conn)
        if local is None:
            self._no_local(st)
            return
        if local.writer is None:
            return
        try:
            if st.inbox:
                _out(local, LOCAL_DATA, bytes(st.inbox))
                st.inbox.clear()
            if st.fin_in and not local.eof_sent:
                local.eof_sent = True
                _out(local, LOCAL_EOF)
        except (OSError, RuntimeError) as e:
            st.abort(f"the local connection failed: {e}")
            self._kick.set()
        if st.finished:
            del self._locals[st.conn]
            if local.task is not None and not local.task.done():
                local.task.cancel()
            _close(local.writer, None if st.reset is None else f"the stream ended in RST: {st.reset}", local.framed)
            log.info("%s stream %08x %s", self.name, st.conn, "ended" if st.reset is None else f"closed: {st.reset}")

    def _no_local(self, st: Stream) -> None:
        pass

    def _attach(self, st: Stream, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                framed: bool = False) -> None:
        local = _Local(reader, writer, framed=framed)
        self._locals[st.conn] = local
        local.task = asyncio.create_task(self._read(st, local))
        self._flush(st)
        self._kick.set()

    async def _read(self, st: Stream, local: _Local) -> None:
        bucket = self.params.bucket_ms / 1000
        try:
            while st.reset is None:
                while st.backlog() > PENDING and st.reset is None:
                    await asyncio.sleep(4 * bucket)
                data = await local.reader.read(1 << 16)
                if st.reset is not None:
                    return
                if not data:
                    st.end(self._now())
                    self._kick.set()
                    return
                st.write(data, self._now())
                self._kick.set()
        except (OSError, ConnectionError) as e:
            st.abort(f"the local connection failed: {e}")
            self._kick.set()
        except Exception as e:
            self.endpoint.failed(st, e)
            self._kick.set()


def _private_dir(path: str) -> str:
    """A new directory beside `path`, mode 0700, its name ("." and hex
    digits) no longer than `path`'s own less two where it can be: the socket
    made in it fits wherever `path` does."""
    where, name = os.path.split(path)
    for _ in range(1000):
        private = "." + secrets.token_hex(8)[:max(1, len(name) - 3)]
        if private == name:
            continue
        try:
            os.mkdir(os.path.join(where, private), 0o700)
        except FileExistsError:
            continue
        return os.path.join(where, private)
    raise OSError(f"{path}: no free name for a private directory beside it")


def _out(local: _Local, kind: int, data: bytes = b"") -> None:
    """Bytes (LOCAL_DATA) or the end of sending (LOCAL_EOF) to a local connection."""
    if local.framed:
        local.writer.write(LOCAL_FRAME.pack(kind, len(data)) + data)
    elif kind == LOCAL_DATA:
        local.writer.write(data)
    elif local.writer.can_write_eof():
        local.writer.write_eof()


def _close(writer: asyncio.StreamWriter, why: str | None, framed: bool) -> None:
    """Closes a local connection so that its user can tell how it ended
    (`why`: None for a clean end): on the frontend's Unix socket with a
    LOCAL_END frame that says it; over TCP, an end that is not clean with a
    reset (no linger)."""
    if framed:
        msg = (why or "").encode()
        writer.write(LOCAL_FRAME.pack(LOCAL_END, len(msg)) + msg)
        writer.close()
        return
    if why is None:
        writer.close()
        return
    sock = writer.get_extra_info("socket")
    if sock is not None and sock.family in (socket.AF_INET, socket.AF_INET6):
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        except OSError:
            pass
    writer.transport.abort()


class FrontendTunnel(Tunnel):
    """The frontend's end: a listener for local connections (an ssh
    ProxyCommand: `ilstack tunnel-connect`), one at a time: a Unix socket
    (`listen_unix`, this user's only), or TCP on one address (`listen`). A
    connection's stream opens with its first bytes."""

    name = "tunnel (frontend)"

    def __init__(self, dispatcher: Dispatcher, params: P.Params, gap_wait: float, rate: float | None = None,
                 marks: tuple = MARKS, trip: float = TRIP, max_delay: float = CLOCK_MAX_DELAY):
        super().__init__(dispatcher, params, P.INBOUND,
                         Settings(gap_wait, marks, trip, RST_AGAIN, own_losses=own_bound(params.bucket_ms, max_delay),
                                  lost_at_once=clock_search(params.bucket_ms, max_delay),
                                  lost_wait=params.bucket_ms / 1000), rate=rate)
        self._server: asyncio.base_events.Server | None = None
        self._path: str | None = None
        self._lock: int | None = None                           # the lock file's descriptor, held while listening
        self._mismatched: deque[tuple[P.Certificate, dict]] = deque()
        self._covered = 0                                       # the last bucket of the certificates that came

    async def listen(self, host: str, port: int) -> int:
        """Listens on TCP, on the first address `host` resolves to (a name
        may stand for several: one port on one of them); the port it listens
        on (`port` 0: one the system picks)."""
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        self._server = await asyncio.start_server(self._accept, infos[0][4][0], port)
        return self._server.sockets[0].getsockname()[1]

    async def listen_unix(self, path: str) -> str:
        """Listens on a Unix socket at `path`, mode 0600 from its first
        moment there: for this user only. A lock on `path`.lock, held while
        this listens (the file stays), tells a running frontend from a socket
        one left behind, which is replaced; a running one, or another file at
        `path`, stops this (OSError)."""
        where, name = os.path.split(path)
        short = max(1, len(name) - 3)                           # the private directory's name: "." and this many
        size = len(os.fsencode(path))
        need = max(size, len(os.fsencode(os.path.join(where, "." + "x" * short, "s"))))
        if need > UNIX_PATH:
            raise OSError(f"{path}: the socket path is too long: {size} bytes, where a Unix socket's path takes "
                          f"{UNIX_PATH} at most" + (f" ({need} while it is set up)" if need > size else ""))
        lock = os.open(path + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise OSError(f"{path}: a tunnel listens there already (it holds {path}.lock)") from None
            if os.path.lexists(path):
                if not stat.S_ISSOCK(os.lstat(path).st_mode):
                    raise OSError(f"{path} exists and is not a socket")
                os.unlink(path)                                 # left behind: no frontend holds the lock
            private = _private_dir(path)
            made = os.path.join(private, "s")
            try:
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                try:
                    sock.bind(made)
                    os.chmod(made, 0o600)                       # in a directory no one else reaches
                    self._server = await asyncio.start_unix_server(self._accept, sock=sock)
                except BaseException:
                    sock.close()
                    raise
                try:
                    os.rename(made, path)                       # reachable from here on, mode 0600
                except BaseException:
                    self._server.close()
                    self._server = None
                    raise
            finally:
                with contextlib.suppress(OSError):
                    os.unlink(made)
                os.rmdir(private)
        except BaseException:
            os.close(lock)
            raise
        self._lock, self._path = lock, path
        return path

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        if self._path is not None:
            with contextlib.suppress(OSError):
                os.unlink(self._path)
        if self._lock is not None:
            os.close(self._lock)
            self._lock = None
        await super().stop()

    def _busy(self) -> bool:
        """A stream still reads its local side: a stream that only waits for
        the other side's end does not hold the next connection back."""
        return any(not st.eof and st.reset is None for st in self.endpoint.streams.values())

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        sock = writer.get_extra_info("socket")
        framed = sock is not None and sock.family == socket.AF_UNIX
        if self._busy():
            self._refuse(writer, framed)
            return
        me = asyncio.current_task()
        self._side.add(me)
        me.add_done_callback(self._side.discard)
        try:
            first = await reader.read(1 << 16)                  # the stream opens with the first bytes
        except (OSError, ConnectionError):
            first = b""
        except asyncio.CancelledError:
            writer.close()
            raise
        if not first:                                           # it said nothing: no stream, no packet
            _close(writer, None, framed)
            return
        if self._busy():                                        # another one said something first
            self._refuse(writer, framed)
            return
        st = self.endpoint.open()
        st.write(first, self._now())
        log.info("%s stream %08x opened", self.name, st.conn)
        self._attach(st, reader, writer, framed)

    def _refuse(self, writer: asyncio.StreamWriter, framed: bool) -> None:
        self.stats.refused_connections += 1
        log.warning("%s: a second connection refused, the tunnel takes one at a time", self.name)
        _close(writer, "refused: the tunnel takes one connection at a time", framed)

    def certificate(self, cert: P.Certificate, result: dict) -> None:
        """A certificate the log does not reproduce and no suspect explains
        (`Frontend._settle`): acted on once the packets that came before it
        have reached the tunnel."""
        self._mismatched.append((cert, result))
        self._kick.set()

    def covered(self, cert: P.Certificate) -> None:
        """Any certificate as it arrives: once the packets that came before
        it have reached the tunnel, every outbound tunnel packet in its
        buckets that the interlock passed has come in or never will (`Endpoint.covered`)."""
        self._covered = max(self._covered, cert.bkt_start + cert.bkt_num - 1)
        self._kick.set()

    def _waiting(self) -> bool:
        return bool(self._mismatched) or self._covered > self.endpoint.seen

    def _before_send(self, now: float) -> None:
        if self._covered > self.endpoint.seen and self.dispatcher.incoming.empty():
            self.endpoint.covered(self._covered)
        if self._mismatched and self.dispatcher.incoming.empty():
            while self._mismatched:
                cert, result = self._mismatched.popleft()
                self.endpoint.certificate(cert.bkt_start, cert.bkt_start + cert.bkt_num - 1,
                                          result.get("inward", True), result.get("outward", True), now)


class ComputeTunnel(Tunnel):
    """Compute's end: each stream the frontend opens is a connection to
    `target`, made once the stream's chunk 0 has come."""

    name = "tunnel (compute)"

    def __init__(self, dispatcher: Dispatcher, params: P.Params, target: tuple[str, int], size: int,
                 gap_wait: float, rate: float | None = None, max_delay: float = CLOCK_MAX_DELAY,
                 gather: float = COMPUTE_GATHER):
        super().__init__(dispatcher, params, P.OUTBOUND,
                         Settings(gap_wait, gather=gather, own_losses=own_bound(params.bucket_ms, max_delay),
                                  lost_at_once=clock_search(params.bucket_ms, max_delay),
                                  lost_wait=params.bucket_ms / 1000), size=size, rate=rate)
        self.target = target
        self._connecting: set[int] = set()

    def _no_local(self, st: Stream) -> None:
        if not st.opened or st.finished or st.conn in self._connecting:
            return
        if st.fin_in and not st.inbox:                          # opened and closed with nothing sent: no connection,
            st.end(self._now())                                 # this side's end at once
            self._kick.set()
            return
        self._connecting.add(st.conn)
        self._spawn(self._connect(st))

    async def _connect(self, st: Stream) -> None:
        host, port = self.target
        try:
            try:
                reader, writer = await asyncio.open_connection(host, port)
            except OSError as e:
                st.abort(f"no connection to {host}:{port}: {e}")
                log.warning("%s stream %08x: no connection to %s:%d: %s", self.name, st.conn, host, port, e)
                self._kick.set()
                return
            if st.reset is not None:
                writer.close()
                return
            log.info("%s stream %08x connected to %s:%d", self.name, st.conn, host, port)
            self._attach(st, reader, writer)
        except Exception as e:
            self.endpoint.failed(st, e)
            self._kick.set()
        finally:
            self._connecting.discard(st.conn)
