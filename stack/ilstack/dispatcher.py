"""The dispatcher: payloads in, packets out; packets in, payloads out. It
builds the buckets and keeps the log; getting each bucket onto the wire in
its millisecond is the release step's job (the pacer process).

Building: a message's payloads become a chain of packets in this node's
direction. The builder places them into buckets ahead of time: the next
bucket the clock can still reach, later than a referenced packet of the
other direction, slots counting up within a bucket to the slot limit, each
later packet referencing its predecessor and the first what the caller
names (itself for a root, the request's last packet for a response, the
previous turn's last packet for a follow-up). A bucket takes later
messages while it has slots left and is still the pick; a built packet is
final: logged and tagged before it leaves. Placement is policy and
lives only here; the response direction's fixed schedule goes here later.

Launching: `ProcessDispatcher` hands a built bucket to the pacer process,
which times it from user space on a core of its own. The in-loop sender
(`Dispatcher`) times buckets from this event loop over a memory or TCP
wire; the tests run on it. Whoever releases assumes every packet can go
and drops what cannot, as the interlock would have, and while its clock has
no lock everything of a bucket after its first packet; a dropped packet leaves
the log and is reported through `lost` as refused: it was never sent, which
the nodes tell apart from a loss. A node sends a message again after a
refusal as after a loss, without counting it against its own bound, up to
`REFUSALS` refusals of the message.

Receiving: traffic packets must arrive in increasing ID order within the
direction, as the interlock guarantees; anything else is dropped and counted.
They are logged and handed over as they are, with IDs and references, since
only the holder of the keys can tell where a message ends. Syncs reveal
lost packets: a bucket this node built for whose sync reports nothing
accepted, or a first accepted slot above this node's first, names packets
that did not make it; they leave the log again, since no certificate
covers them, and go to `lost`. Losses behind the first accepted slot show
in the certificate audit; the node re-issues what gets no answer. A packet
whose send returned only after its bucket closed is a suspect: it stays in
the log, and the audit tries the certificate without it (`resolve`), so
that only random losses on the wire are left unexplained.
Suspects are a WORKAROUND for VM host stalls: on a VM the host can take the
vCPU away inside a send, at any point of the bucket (VCF: ~1 bucket in
100k). A bucket handed over in one call (TCP, sendmmsg) makes all its
packets suspects, though the first ones may have left on time; sent packet
by packet, only the one whose send spanned the close is. A stall in the
host after the send returned (its virtual NIC) that pushes a packet past
its bucket's end shows as a random loss instead; the guard (`clock.GUARD`)
leaves room for a short one. On bare metal a send does not run past its
bucket. Should exactness be needed, a sync
that names the accepted slots (a 64-bit map in its unused reference field)
would replace the suspects and the search.
Certificates go to the log, to the listeners (the frontend's audit) and to
whoever waits for one.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import signal
import socket
import struct
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Callable

from . import packet as P
from .clock import GUARD, Clock
from .log import Log
from .links import WIRE_BYTES
from .pacer import SIGNALS as PACER_SIGNALS, Framer, decode_ids, encode_bucket, frame, run_pacer
from .wire import Wire, WireClosed

log = logging.getLogger(__name__)


@dataclass
class Sent:
    """A message handed to the dispatcher; `ids` fill in as buckets are built,
    `done` is set once the whole message is built and handed to the sender."""
    payloads: list[bytes]
    key_commit: bytes
    reference: P.Id | None
    tag: object = None
    ids: list[P.Id] = field(default_factory=list)
    done: asyncio.Event = field(default_factory=asyncio.Event)

    @property
    def last(self) -> P.Id:
        return self.ids[-1]


@dataclass
class NonceSent:
    """A verifier's nonce handed to the dispatcher, and the bucket its
    packet was stamped with once the sender says it left."""
    nonce: bytes
    left: int | None = None


@dataclass
class Stats:
    sent: int = 0                      # packets built and handed to the sender
    received: int = 0
    dropped_order: int = 0
    dropped_malformed: int = 0
    lost: int = 0                      # packets that did not make it, by the sender's or the syncs' account
    refused: int = 0                   # of those, the ones the sender did not send (refusals, not losses)
    suspects: int = 0                  # packets whose send returned after their bucket closed (VM stall workaround)
    pacer_events: int = 0              # what the pacer reported going wrong (late starts, stalls, drops); the latest logged
    pacer_events_by_kind: dict = field(default_factory=dict)   # the same, per kind


@dataclass
class _Job:
    sent: Sent
    built: int = 0                     # payloads placed into buckets so far
    prev: P.Id | None = None           # the chain's last packet, for the next one's reference


@dataclass
class Bucket:
    number: int
    packets: list[tuple[P.Id, bytes, _Job]]


PACKET_US = 25.0          # what sending one packet costs a Python sender, until measured
LANDING = 0.25            # where the first packet of a bucket lands, until measured
REFUSALS = 256            # refusals of one message a node sends it again after without counting them (the frontend's
                          # retries, compute's RESENDS): more than an unlocked clock's whole sweep brings; past it
                          # something else is wrong, and a refusal counts like a loss, so the node's own bound ends it


def wire_us(link_mbps: float) -> float:
    """What one full packet takes on the wire."""
    return WIRE_BYTES * 8 / link_mbps


def slots_that_fit(params: P.Params, packet_us: float = PACKET_US, landing: float = LANDING,
                   link_mbps: float = 1000.0) -> int:
    """How many packets a sender can put into one bucket: from where its
    first packet lands to the bucket's end less the guard (where the
    pacer cuts a bucket), at the slower of its own cost per packet and the
    wire's, at most NUM_SLOT. Fewer than NUM_SLOT is an aid for the test
    setup, whose sender cannot fill the device's slots; in deployment
    NUM_SLOT is chosen so that a full bucket fits the send window."""
    window = (1 - GUARD - landing) * params.bucket_ms * 1000
    return max(1, min(params.num_slot, int(window / max(packet_us, wire_us(link_mbps)))))


class BucketBuilder:
    """Places packets into buckets: FIFO over messages, buckets in increasing
    order, `max_slots` per bucket, as far ahead as the backlog needs. The
    last bucket built stays open while it has slots left under the current
    cap and is still the pick (`now_bucket`, or later where a reference
    needs it), also when it lies further ahead than the pick: a later
    message continues it at its next free slot, and what does not fit goes
    on into the following buckets. Its slots count up from 0 in build order;
    what `build` returns for it is an addition, a `Bucket` of the same
    number holding the new packets only. The slot cap is NUM_SLOT at most
    and follows what the sender measures (`adapt`) unless fixed; a bucket at
    or over a lowered cap is full. A cap below NUM_SLOT is an aid for the
    test setup, whose sender cannot fill the device's slots in a bucket's
    send window; in deployment NUM_SLOT is chosen so that a full bucket fits
    that window."""

    def __init__(self, params: P.Params, direction: int, now_bucket: Callable[[], int], max_slots: int | None = None,
                 link_mbps: float = 1000.0):
        self.params, self.direction, self.now_bucket = params, direction, now_bucket
        self.fixed = max_slots is not None
        self.link_mbps = link_mbps
        self.max_slots = min(params.num_slot, max_slots or slots_that_fit(params, link_mbps=link_mbps))
        self._next = 0
        self._fill = 0                                             # slots taken in the last bucket built (`_next - 1`)
        self._headed = False                                       # whether a head packet began that bucket

    def adapt(self, landed_p90: float | None, packet_us: float | None) -> None:
        """The cap from the sender's measures: `landed_p90` the clock's
        (None until it has enough landings under the lock, and LANDING
        meanwhile), `packet_us` the pacer's cost per packet."""
        if not self.fixed and packet_us:
            self.max_slots = slots_that_fit(self.params, packet_us, landed_p90 if landed_p90 is not None else LANDING,
                                            self.link_mbps)

    @staticmethod
    def _needs(job: _Job, direction: int) -> int:
        """The earliest bucket the job's next packet may go into because of its reference."""
        ref = job.sent.reference
        if job.built == 0 and ref is not None and ref.dir != direction:
            return ref.bucket + 1
        return 0

    def build(self, jobs: deque[_Job], head: deque[_Job] | None = None, alone: bool = False) -> list[Bucket]:
        """`head`: messages of one packet each (the tunnel's) that go only
        into the first slot of the pick while that bucket is not started
        yet, one a bucket, ahead of what `jobs` puts into it (the first slot
        is the one the sender sees lost in the sync); otherwise they wait, so
        they never take an open bucket's room from `jobs` nor run ahead of
        the pick. `alone`: the sender sends only a bucket's first packet (its
        clock has no lock): a head packet then waits while `jobs` has
        messages, and `jobs` does not continue a bucket a head packet began."""
        out = []
        while jobs or head:
            pick = max(self.now_bucket(), self._needs(jobs[0], self.direction) if jobs else 0)
            if jobs and self._fill < self.max_slots and pick <= self._next - 1 and not (alone and self._headed):
                b, slot = self._next - 1, self._fill               # the last bucket is still open: continue it
            else:
                b, slot = max(self._next, pick), 0
            first = bool(head) and slot == 0 and b == pick and not (alone and jobs)
            if not jobs and not first:
                break                                              # a head waits for a pick not started yet
            bucket = Bucket(b, [])
            if first:
                self._place(bucket, b, 0, head)
            while jobs and slot + len(bucket.packets) < self.max_slots:
                if self._needs(jobs[0], self.direction) > b:
                    break                                          # needs a later bucket: go on to that one
                self._place(bucket, b, slot + len(bucket.packets), jobs)
            if not bucket.packets:
                break
            out.append(bucket)
            self._headed = first or (slot > 0 and self._headed)
            self._next, self._fill = b + 1, slot + len(bucket.packets)
        return out

    def _place(self, bucket: Bucket, b: int, slot: int, jobs: deque[_Job]) -> None:
        """The next packet of `jobs[0]` into slot `slot` of bucket `b`."""
        job = jobs[0]
        id = P.Id(self.direction, b, slot)
        ref = job.prev if job.prev is not None else (job.sent.reference if job.sent.reference is not None else id)
        raw = P.Traffic(id, ref, job.sent.key_commit, job.sent.payloads[job.built]).pack()
        bucket.packets.append((id, raw, job))
        job.sent.ids.append(id)
        job.prev, job.built = id, job.built + 1
        if job.built == len(job.sent.payloads):
            jobs.popleft()
            job.sent.done.set()


class Dispatcher:
    """Builds buckets and gets them onto the wire: this event loop releases
    each bucket at its instant on its own timer, frame by frame (the tests'
    wires). An addition to a bucket still queued joins it; a released bucket
    is never the pick again (`_now_bucket`), so nothing is added to it.
    `ProcessDispatcher` hands them to the pacer process instead."""

    def __init__(self, params: P.Params, wire: Wire | None, clock: Clock | None, log: Log, direction: int,
                 max_slots: int | None = None, link_mbps: float = 1000.0):
        self.params, self.wire, self.clock, self.log, self.direction = params, wire, clock, log, direction
        self.builder = BucketBuilder(params, direction, self._now_bucket, max_slots, link_mbps)
        self.incoming: asyncio.Queue[P.Traffic] = asyncio.Queue()
        self.lost: asyncio.Queue[tuple[P.Id, object, bool]] = asyncio.Queue()   # (id, tag, refused) of packets that
                                                                                # did not make it (`_lost`)
        self.tags: dict[P.Id, object] = {}                                 # what each built ID stands for
        self.suspects: set[P.Id] = set()                                   # sent as their bucket closed, not settled yet
        self.stats = Stats()
        self.certificate_listeners: list[Callable[[P.Certificate], None]] = []
        self._jobs: deque[_Job] = deque()
        self._head: deque[_Job] = deque()                                  # one-packet messages for a bucket's first slot
        self._buckets: deque[Bucket] = deque()
        self._released = -1                                                # the last bucket the in-loop sender released
        self._wake = asyncio.Event()
        self._nonces: deque[NonceSent] = deque()
        self._in_bucket: dict[int, list[P.Id]] = defaultdict(list)         # bucket -> IDs sent into it
        self._last_rx: P.Id | None = None
        self._cert_waiters: list[tuple[Callable[[P.Certificate], bool], asyncio.Future]] = []
        self._tasks: list[asyncio.Task] = []

    async def start(self) -> None:
        self._tasks = [asyncio.create_task(self._receiver()), asyncio.create_task(self._sender())]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        await self.wire.close()
        self.log.close()

    # --- building -----------------------------------------------------------

    def send(self, payloads: list[bytes], key_commit: bytes = P.NO_KEY,
             reference: P.Id | None = None, tag: object = None, head: bool = False) -> Sent:
        """Queue a message; its buckets are built at once, or at the first
        sync when none has come yet: it starts in the last bucket built while
        that one is open (`BucketBuilder`), else in the pick. `tag` is what its
        packets stand for, found again through `tags` when a reply references
        one of them or through `lost` when one did not make it. `head`: a
        message of one packet, for the first slot of a bucket not started
        yet, one such packet a bucket (`BucketBuilder.build`)."""
        if not payloads:
            raise ValueError("a message has at least one payload")
        if head and len(payloads) != 1:
            raise ValueError("a message for a bucket's first slot has one payload")
        sent = Sent(payloads, key_commit, reference, tag)
        (self._head if head else self._jobs).append(_Job(sent))
        self._build()
        return sent

    def _now_bucket(self) -> int:
        return max(self.clock.bucket(), self._released + 1)

    def _ready(self) -> bool:
        """Whether the current bucket is known, so that buckets can be built."""
        return self.clock.synced

    def _locked(self) -> bool:
        """Whether the sender's clock has a lock (without, it sends only a bucket's first packet)."""
        return self.clock.locked

    def _build(self) -> None:
        if not self._ready():
            return                                                  # built once the first sync tells the bucket
        for bucket in self.builder.build(self._jobs, self._head, alone=not self._locked()):
            for id, raw, job in bucket.packets:
                self.tags[id] = job.sent.tag
                self.log.record(raw, id)
                self._in_bucket[id.bucket].append(id)
            self.stats.sent += len(bucket.packets)
            self._dispatch(bucket)

    def _dispatch(self, bucket: Bucket) -> None:
        if self._buckets and self._buckets[-1].number == bucket.number:
            self._buckets[-1].packets.extend(bucket.packets)        # an addition: one burst with its bucket
        else:
            self._buckets.append(bucket)
        self._wake.set()

    def nonce(self, nonce: bytes) -> NonceSent:
        """The nonce packet goes out at once, in the current bucket (the
        interlock latches it in any bucket)."""
        sent = NonceSent(nonce)
        self._nonces.append(sent)
        self._wake.set()
        return sent

    def forget(self, sent: Sent) -> None:
        """The caller is done with the message (answered, or given up on):
        what of it is not built yet never will be, and its tags go."""
        for jobs in (self._jobs, self._head):
            for job in [j for j in jobs if j.sent is sent]:
                jobs.remove(job)
        for id in sent.ids:
            self.tags.pop(id, None)

    def clock_stats(self) -> dict:
        return self.clock.stats()

    def builder_stats(self) -> dict:
        return {"next_bucket": self.builder._next, "jobs_waiting": len(self._jobs) + len(self._head),
                "max_slots": self.builder.max_slots}

    # --- losses ----------------------------------------------------------------

    def _lost(self, ids: list[P.Id], refused: bool = False) -> None:
        """Packets that did not make it: out of the log, and the node is
        told, with `refused` when the sender never sent them (a refusal),
        without when a sync or the audit says the interlock did not take
        them (a loss)."""
        for id in ids:
            self.stats.lost += 1
            self.stats.refused += refused
            self.suspects.discard(id)
            self.log.remove(id)
            self.lost.put_nowait((id, self.tags.get(id), refused))

    def _suspect(self, ids: list[P.Id]) -> None:
        """Packets whose send returned only after their bucket closed: the
        interlock may or may not have taken them. They stay in the log; the
        sync settles the first of a bucket, the certificate audit the rest
        (`suspects_in`, `not_accepted`)."""
        for id in ids:
            if self.log.get(id) is not None:                       # not reported lost already
                self.suspects.add(id)
                self.stats.suspects += 1

    def suspects_in(self, cert: P.Certificate) -> list[P.Id]:
        """The unsettled suspects in the certificate's interval."""
        return sorted((id for id in self.suspects if cert.covers(id.bucket)), key=lambda i: i.order)

    def not_accepted(self, ids: list[P.Id]) -> None:
        """The certificate audit found these suspects missing: lost after all,
        those not reported lost while it searched (`verifier.Search`)."""
        self._lost([id for id in ids if self.log.get(id) is not None])

    # --- the in-loop sender ------------------------------------------------------

    async def _sender(self) -> None:
        await self.clock.ready()
        while True:
            while not self._buckets and not self._nonces:
                await self._wake.wait()
                self._wake = asyncio.Event()
            while self._nonces:
                n = self._nonces.popleft()
                b = self.clock.bucket()
                await self.wire.send(P.Nonce(P.Id(self.direction, b, 0), n.nonce).pack())
                n.left = b
            if not self._buckets:
                continue
            bucket = self._buckets[0]                               # queued while it waits: additions join it
            await self.clock.wait_for(bucket.number)
            self._buckets.popleft()
            self._released = bucket.number
            one = not self.clock.locked                            # no lock: the first packet only, as the pacer does
            gone, suspects, sent = [], [], 0
            for id, raw, job in bucket.packets:
                if gone or (one and sent) or self.clock.late(bucket.number) or not self.clock.open(bucket.number):
                    gone.append(id)                                 # too late, or after the try: dropped
                    continue
                self.clock.on_sent((id.bucket, id.slot), time.monotonic())
                await self.wire.send(raw)
                sent += 1
                if self.clock.late(bucket.number):
                    suspects.append(id)
            if suspects:
                self._suspect(suspects)
            if gone:
                self._drop(gone)

    def _drop(self, ids: list[P.Id]) -> None:
        """The sender could not send these in their bucket: refused. Only
        what no sync has reported lost already is counted (the sync of a
        bucket and the sender's verdict on it can come in either order; what
        the sync reported stays a loss); a sync that came first and took them
        for sent behind its first slot (an addition the pacer got after its
        bucket left) left them in the log."""
        gone = set(ids)
        still = []
        for bucket in {id.bucket for id in ids}:
            built = self._in_bucket.get(bucket)
            if built is not None:
                still.extend(i for i in built if i in gone)
                self._in_bucket[bucket] = [i for i in built if i not in gone]
            else:
                still.extend(i for i in ids if i.bucket == bucket and self.log.get(i) is not None)
        if still:
            self._lost(still, refused=True)

    # --- receiving ---------------------------------------------------------

    async def _receiver(self) -> None:
        while True:
            try:
                raw = await self.wire.recv()
            except WireClosed:
                return
            self._on_packet(raw)

    def _on_packet(self, raw: bytes) -> None:
        try:
            pkt = P.parse(raw)
        except P.FormatError:
            self.stats.dropped_malformed += 1
            return
        if isinstance(pkt, P.Sync):
            if pkt.dir == self.direction:
                self.clock.on_sync(pkt)
                self._on_sync(pkt)
            return
        if isinstance(pkt, P.Certificate):
            self.log.certificate(pkt)
            for listener in self.certificate_listeners:
                listener(pkt)
            end = pkt.bkt_start + pkt.bkt_num
            self.suspects = {id for id in self.suspects if id.bucket >= end}   # the audit had its say on these
            keep = []
            for pred, fut in self._cert_waiters:
                if not fut.done() and pred(pkt):
                    fut.set_result(pkt)
                elif not fut.done():
                    keep.append((pred, fut))
            self._cert_waiters = keep
            return
        if not isinstance(pkt, P.Traffic):
            self.stats.dropped_malformed += 1
            return
        if self._last_rx is not None and pkt.id.order <= self._last_rx.order:
            self.stats.dropped_order += 1
            return
        self._last_rx = pkt.id
        self.log.record(raw)
        self.stats.received += 1
        self.incoming.put_nowait(pkt)

    def _on_sync(self, sync: P.Sync) -> None:
        """The sync applied (`_apply_sync`); then what waits for the first
        sync is built."""
        self._apply_sync(sync)
        if self._jobs or self._head:
            self._build()

    def _apply_sync(self, sync: P.Sync) -> None:
        """What the sync reveals: of the packets built for the closed bucket,
        those before the first accepted slot, or all if none was accepted,
        did not make it."""
        ids = self._in_bucket.pop(sync.bucket, None)
        if ids:
            lost = [id for id in ids if sync.first_slot == P.NO_SLOT or id.slot < sync.first_slot]
            if lost:
                self._lost(lost)
        if sync.first_slot != P.NO_SLOT:
            self.suspects.discard(P.Id(self.direction, sync.bucket, sync.first_slot))   # accepted, the sync says

    async def next_certificate(self, predicate: Callable[[P.Certificate], bool] = lambda c: True) -> P.Certificate:
        fut = asyncio.get_running_loop().create_future()
        self._cert_waiters.append((predicate, fut))
        return await fut


class ProcessDispatcher(Dispatcher):
    """A dispatcher whose sending runs in a pacer process (pacer.py): the
    pacer owns the wire and the clock; this side builds the buckets, keeps
    the log and the tags, and builds into the first bucket whose transmit
    instant lies at least `ahead` buckets after it picks it, never before the
    next bucket the pacer says it can still make (relayed with every sync,
    with that bucket's instant): the lead covers the build, the log and the
    hand-over (`_now_bucket`). It builds the same way whether the pacer's
    clock is locked or not: full buckets, as far ahead as the backlog needs
    (`BucketBuilder`); without a lock the pacer sends only a bucket's first
    packet and reports the rest dropped. A message that continues a bucket
    handed over already goes as an addition when built, a 'B' frame of the
    same number: the pacer sends it with that bucket while the bucket is
    queued, and drops it whole and reports it as a late addition once the
    bucket has left. The verifier's nonce takes no bucket: the pacer
    writes it to the link at once (`nonce`). `pacer_gone` is set when the
    pacer process has exited: nothing can be sent any more, and the node
    stops."""

    def __init__(self, params: P.Params, connect: tuple[str, int], log: Log, direction: int,
                 core: int | None = None, spin: float = 50e-6,
                 max_slots: int | None = None, ahead: int = 1, link_mbps: float = 1000.0, target: float = 0.25,
                 delta_unit: float = 1e-6, pace: bool = True, max_delay: float = 0.010):
        super().__init__(params, None, None, log, direction, max_slots, link_mbps)
        self._connect, self._core, self._spin = connect, core, spin
        self._target, self._delta_unit, self._pace = target, delta_unit, pace
        self._max_delay = max_delay
        self._ahead = ahead
        self._current = 0                                          # the pacer's next reachable bucket, as last relayed
        self._current_instant = 0.0                                # its transmit instant (monotonic, as the pacer's)
        self._clock_stats: dict = {}
        self._in_pacer: deque[NonceSent] = deque()                 # nonces handed to the pacer, not reported left yet
        self.pacer_gone = asyncio.Event()
        self._proc = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None

    async def start(self) -> None:
        import multiprocessing as mp
        from multiprocessing import resource_tracker
        parent, child = socket.socketpair()
        for sk in (parent, child):
            sk.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 22)
            sk.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 22)
        host, port = self._connect
        self._proc = mp.get_context("spawn").Process(
            target=run_pacer, args=(child, host, port, self.params, self.direction,
                                    self._core, self._spin, self._target, self.builder.link_mbps, self._delta_unit,
                                    self._pace, self._max_delay),
            daemon=True, name=f"pacer-{self.direction:#06x}")
        resource_tracker.ensure_running()                                # a spawn starts it first, and it unblocks the
        held = signal.pthread_sigmask(signal.SIG_BLOCK, PACER_SIGNALS)   # signals after; then the pacer starts with
        try:                                                             # them held, until its own handling is in place
            self._proc.start()
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, held)
        child.close()
        self._reader, self._writer = await asyncio.open_unix_connection(sock=parent)
        self._tasks = [asyncio.create_task(self._receiver())]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        if self._writer is not None:
            self._writer.close()                                   # the pacer returns when its pipe closes,
            try:                                                   # its trace written out
                await asyncio.wait_for(self._writer.wait_closed(), 2)
            except Exception:
                pass
        if self._proc is not None:
            await asyncio.get_running_loop().run_in_executor(None, self._proc.join, 2)
            if self._proc.is_alive():                              # stuck: a TERM would only start its grace (pacer.py)
                self._proc.kill()
                self._proc.join(2)
        self.log.close()

    def clock_stats(self) -> dict:
        return dict(self._clock_stats)

    def builder_stats(self) -> dict:
        return {**super().builder_stats(), "current": self._current, "ahead": self._ahead,
                "receiver_alive": bool(self._tasks) and not self._tasks[0].done()}

    def _now_bucket(self) -> int:
        """The first bucket whose transmit instant lies at least `ahead`
        buckets after now, never before the pacer's next reachable bucket:
        counted from that bucket's instant as the pacer relayed it, so a
        bucket picked now leads its instant by `ahead` buckets or more, and
        by less than one bucket more unless the pacer's next bucket itself
        lies further out. A relay that comes late (behind a burst of loss
        reports) cannot make this side build buckets already past. Where the
        pacer's buckets moved earlier at a sync whose relay is not read yet,
        the lead is short by that move."""
        if not self._current_instant:
            return self._current + self._ahead
        L = self.params.bucket_ms / 1000.0
        return self._current + max(0, math.ceil((time.monotonic() + self._ahead * L - self._current_instant) / L))

    def _ready(self) -> bool:
        return self._current > 0

    def _locked(self) -> bool:
        return bool(self._clock_stats.get("locked"))        # as the pacer last said (each second): unknown is no lock

    def _dispatch(self, bucket: Bucket) -> None:
        self._writer.write(encode_bucket(bucket.number, [raw for _, raw, _ in bucket.packets]))

    def nonce(self, nonce: bytes) -> NonceSent:
        """The nonce packet goes to the pacer in a frame of its own ('O'),
        which writes it to the link at once, in no bucket: it takes no slot
        and leaves the builder's buckets as they are, since the interlock
        latches a nonce in any bucket and keeps it out of the traffic's
        order. Stamped with the pacer's next bucket as last relayed and
        slot 0. The pacer says when it left ('N')."""
        sent = NonceSent(nonce)
        self._in_pacer.append(sent)
        self._writer.write(frame(b"O", P.Nonce(P.Id(self.direction, self._current, 0), nonce).pack()))
        return sent

    async def _receiver(self) -> None:
        """The pacer's frames, a read at a time: all of a read's frames are
        applied, then what waits is built once, on the newest relay. A send
        during the yields between them builds on the relays applied so far."""
        framer = Framer()
        while True:
            try:
                data = await self._reader.read(1 << 20)
            except ConnectionResetError:                        # it left with frames of ours unread: gone all the same
                data = b""
            if not data:
                code = None
                if self._proc is not None:
                    await asyncio.get_running_loop().run_in_executor(None, self._proc.join, 5)
                    code = self._proc.exitcode
                log.error("the pacer process is gone (exit code %s): nothing can be sent, the node stops", code)
                self.pacer_gone.set()
                return
            for i, (kind, body) in enumerate(framer.feed(data)):
                try:
                    self._on_frame(kind, body)
                except Exception:                               # one bad frame must not stop the dispatcher
                    log.exception("handling a %r frame from the pacer failed", kind)
                if i % 32 == 31:
                    await asyncio.sleep(0)                      # a flood of frames must not starve the builder
            if self._jobs or self._head:
                try:
                    self._build()
                except Exception:
                    log.exception("building after the pacer's frames failed")

    def _on_frame(self, kind: bytes, body: bytes) -> None:
        body = bytes(body)
        if kind == b"D":
            self._drop(decode_ids(body))
        elif kind == b"N":
            for id in decode_ids(body):                         # the pacer sends them in the order handed over
                if self._in_pacer:
                    self._in_pacer.popleft().left = id.bucket
        elif kind == b"S":
            self._suspect(decode_ids(body))
        elif kind == b"R":
            self._on_packet(body)
        elif kind == b"Y":
            # the newest relay stands whole: a sync can move the pacer's buckets without changing its next one
            self._current, self._current_instant = struct.unpack_from("!Id", body, P.HEADER_SIZE)
            self._apply_sync(P.parse(body[:P.HEADER_SIZE]))      # built after the read (`_receiver`)
        elif kind == b"C":
            st = json.loads(body)
            if "pacer" in st:                                   # its first, sent once its link is open
                host, port = self._connect
                log.info("pacer: link to %s up (%s)", f"{host}:{port}" if port else host, st["pacer"])
            events = st.pop("events", ())
            for what, n in st.pop("event_counts", {}).items():  # all of them: the list holds the latest only
                self.stats.pacer_events += n
                self.stats.pacer_events_by_kind[what] = self.stats.pacer_events_by_kind.get(what, 0) + n
            if events:                                          # late starts, stalls, drops: to the node's log
                log.warning("pacer: %s", "; ".join(json.dumps(e) for e in events))
            self._clock_stats.update(st)
            self.builder.adapt(self._clock_stats.get("landed_p90"), self._clock_stats.get("packet_us"))
