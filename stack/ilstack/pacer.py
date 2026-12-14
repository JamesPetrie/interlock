"""The pacer: sends buckets at the right time, nothing else.

Which packet goes into which bucket and slot is decided by the dispatcher
(the bucket builder) in the main process. The pacer receives whole buckets,
already stamped and logged, and transmits each one at its instant: it owns
the wire and the clock, sleeps until shortly before a bucket's transmit
time and spins for the rest, paces the bucket's packets onto the wire,
reads the wire and timestamps syncs the moment they arrive. The verifier's
nonce, which the interlock latches in any bucket, it writes to the link at
once, between buckets. A packet it
cannot send inside its bucket, for whatever reason, it drops, as the
interlock would have, and says so; a packet whose send returns only after
its bucket closed (a stall inside the send) may or may not have made it,
and it reports that one as a suspect (a workaround for VM host stalls, see
`Dispatcher`). While its clock has no lock it sends only a bucket's first
packet, the sweep's try (`SyncClock`), and drops the rest of the bucket the
same way: placed by a guessed delay, the rest could land past the bucket's
end, where the interlock drops it unreported. The dispatcher learns of every other
loss the way the protocol provides, from the syncs and the certificates,
and the node re-issues what got no answer. It runs as its own process,
pinned to a core where the OS allows, so nothing else delays it.

The two processes talk over a socketpair in framed messages:

    main -> pacer   'B' bucket n (len raw)*n       a bucket to send: its number and its packets in slot order; one of
                                                   the same number as the last bucket queued adds its packets to it (one
                                                   burst), one whose bucket has left already is dropped whole, reported
                                                   as a late addition
                    'O' raw                       a nonce packet: to the link at once, in no bucket
    pacer -> main   'D' (id)*n                     packets the pacer dropped
                    'N' (id)*n                     nonce packets that left
                    'S' (id)*n                     suspects: sent, but the send returned after the bucket closed
                    'R' raw                        a packet received (traffic, certificate)
                    'Y' raw next at                a sync received, the next bucket a packet handed over now can make,
                                                   and that bucket's transmit instant on the monotonic clock (shared with
                                                   the main process, which counts a bucket's lead from it: `relay`)
                    'C' json                       clock statistics
"""
from __future__ import annotations

import json
import logging
import math
import os
import select
import signal
import socket
import struct
import sys
import time
from collections import deque

from . import packet as P
from .clock import SyncClock
from .links import WIRE_BYTES, open_link
from .runtime import pin

SPIN = 50e-6                   # busy-wait this long before the transmit instant: short, so that a real-time
                               # pacer sending full buckets stays under the kernel's 95 % real-time budget
STATS_EVERY = 1.0
ROOM = 100e-6                  # housekeeping between buckets needs this much time before the next transmit instant
CHUNK = 160 << 10              # bytes taken from the main process per read: about one full bucket
EVENT = 30e-6                  # a bucket starting, or a packet leaving, later than this is reported as an event
TERM_GRACE = 5.0               # after a TERM the pacer goes on this long at most, for the main process to stop it
SIGNALS = (signal.SIGINT, signal.SIGTERM)   # the pacer's own handling (`_signals`); held while it starts


# --- framing -------------------------------------------------------------------

def frame(kind: bytes, body: bytes) -> bytes:
    return kind + struct.pack("!I", len(body)) + body


def encode_bucket(bucket: int, raws: list[bytes]) -> bytes:
    return frame(b"B", struct.pack("!IH", bucket, len(raws)) + b"".join(struct.pack("!I", len(r)) + r for r in raws))


def decode_bucket(body: bytes) -> tuple[int, list[bytes]]:
    bucket, n = struct.unpack_from("!IH", body)
    off, raws = 6, []
    for _ in range(n):
        (ln,) = struct.unpack_from("!I", body, off)
        raws.append(body[off + 4:off + 4 + ln])
        off += 4 + ln
    return bucket, raws


def encode_ids(kind: bytes, ids: list[P.Id]) -> bytes:
    return frame(kind, b"".join(i.pack().to_bytes(8, "big") for i in ids))


def decode_ids(body: bytes) -> list[P.Id]:
    return [P.Id.unpack(int.from_bytes(body[i:i + 8], "big")) for i in range(0, len(body), 8)]


def relay(clock: SyncClock) -> bytes:
    """What a 'Y' frame adds to the sync, taken right after it: the next
    bucket a packet handed over now can make, and that bucket's transmit
    instant. The clock's buckets move only at a sync, so the instant stands
    until the next relay."""
    nxt = clock.bucket()
    return struct.pack("!Id", nxt, clock.transmit_time(nxt))


def id_of(raw: bytes) -> P.Id:
    """A traffic packet's ID from its header bytes."""
    dir, bucket, slot = struct.unpack_from("!HIH", raw, 8)
    return P.Id(dir, bucket, slot)


def fitting(clock, bucket: int, start: float, n: int, wire: float) -> int:
    """How many of `n` packets leaving back to back from `start`, a wire
    time apart, still land inside the bucket."""
    while n and not clock.open(bucket, start + (n - 1) * wire):
        n -= 1
    return n


class Framer:
    """Splits a byte stream into frames (kind, body). Bodies are views into
    the chunks as received: no copy per frame, and no shuffling of what is
    left in a buffer, so a backlog of large frames costs no more than reading
    it. Only a frame cut by a read boundary is joined (one copy, that frame)."""

    def __init__(self):
        self.rest = b""

    def feed(self, data: bytes) -> list[tuple[bytes, memoryview]]:
        if self.rest:
            data = self.rest + data
            self.rest = b""
        view = memoryview(data)
        out, off, n = [], 0, len(data)
        while n - off >= 5:
            (ln,) = struct.unpack_from("!I", data, off + 1)
            if n - off < 5 + ln:
                break
            out.append((bytes(view[off:off + 1]), view[off + 5:off + 5 + ln]))
            off += 5 + ln
        if off < n:
            self.rest = bytes(view[off:])
        return out


# --- the pacer process -----------------------------------------------------------

class _MainGone(Exception):
    """The main process's end of the pipe is closed: the pacer leaves."""


def _signals() -> list[float]:
    """The pacer leaves when the main process closes its end of the pipe,
    once the main process's own shutdown gets there; until then it goes on
    sending what is still in flight, and it leaves with its trace written
    out. Slurm's scancel signals the batch step's first process only (the
    main process), so that is how a job's pacer ends. This handling is for
    the signals that do reach the pacer: INT (Ctrl+C in a terminal goes to
    the whole foreground process group) is ignored, and TERM (sent to the
    pacer itself or to its process group) only noted; after a TERM that the
    main process does not follow, the pacer leaves by itself after
    `TERM_GRACE`. The main process starts the pacer with both signals held,
    so that one sent while it starts waits for this handling instead of
    ending it. Returns the list the time of the TERM goes into. Signals can
    be set from a process's main thread only: a pacer run in a thread (a
    test) keeps the ones it finds."""
    term: list[float] = []

    def on_term(sig, frame) -> None:
        if not term:
            term.append(time.monotonic())
    try:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, on_term)
    except ValueError:
        return term
    signal.pthread_sigmask(signal.SIG_UNBLOCK, SIGNALS)
    return term


def run_pacer(conn: socket.socket, host: str, port: int, params: P.Params, direction: int,
              core: int | None, spin: float = SPIN, target: float = 0.25,
              link_mbps: float = 0.0, delta_unit: float = 1e-6, paced: bool = False,
              max_delay: float = 0.010) -> None:
    """The pacer process. `conn` is its end of the socketpair to the main
    process; `spin` how long before a transmit instant it stops sleeping and
    busy-waits (longer defeats timer coalescing, at the cost of the core),
    an infinite one never sleeps and so runs at normal priority (`pin`);
    `link_mbps` the rate the receiver can take: a burst sends only what
    lands inside the bucket at that wire time, and with `paced` the packets
    of a bucket are spaced at it instead of handed over as one burst (a 25 G
    link into a 1 G device needs this); `delta_unit` the interlock's timer
    unit in seconds (a property of the image on the board); `max_delay` the longest round trip
    in seconds the clock tries before it locks (`SyncClock`). The clock's
    warnings go to stderr in the nodes' log format.

    Between two buckets the loop does its housekeeping (taking buckets and
    nonces from the main process, sending the nonces, the statistics) only
    when the next transmit instant
    is at least `ROOM` away, in bounded pieces, so that nothing it does can
    make a bucket start late."""
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    term = _signals()
    note = pin(core, realtime=math.isfinite(spin))
    link = open_link(host, port, direction)
    wire = WIRE_BYTES * 8 / link_mbps / 1e6 if link_mbps else 0.0  # one packet on the wire, seconds
    pace = wire if paced else 0.0
    try:
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 22)
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 22)
    except OSError:                                                # the main process has closed its end already (macOS
        pass                                                       # refuses then): the first frame to it finds that out
    conn.setblocking(False)
    out = bytearray()                                              # to the main process, flushed as it drains

    def to_main(data: bytes) -> None:
        out.extend(data)
        flush(conn, out)

    def flush(sk: socket.socket, buf: bytearray) -> None:
        while buf:
            try:
                n = sk.send(buf)
            except BlockingIOError:
                return
            except (BrokenPipeError, ConnectionResetError):
                raise _MainGone from None
            del buf[:n]

    clock = SyncClock(params.bucket_ms, target=target, delta_unit=delta_unit, max_delay=max_delay)
    buckets: deque[tuple[int, list[bytes]]] = deque()
    popped = -1                                                    # the last bucket taken off the queue
    nonces: deque[bytes] = deque()                                # nonce packets from the main process, not sent yet
    pending: deque[bytes] = deque()                                # packets off the wire, not handled yet
    dropped = 0
    cmds = Framer()
    errs: deque[float] = deque(maxlen=200)                         # actual minus scheduled transmit time, seconds
    per_packet: deque[float] = deque(maxlen=200)                   # seconds per packet within a bucket
    events: deque[dict] = deque(maxlen=64)                         # what went wrong since the last statistics, the latest
    counts: dict[str, int] = {}                                    # of all of it, how many of each kind (`event`)
    work = {"link": 0.0, "conn": 0.0, "stats": 0.0}                # the longest piece of housekeeping of each kind, seconds
    sends = [0.0]                                                  # the longest send call since the last statistics
    moved = 0.0                                                    # when a sync last moved the clock's buckets earlier

    def event(e: dict) -> None:
        """Into the list, and counted by kind, so that a flood of one
        kind does not hide how many of the others there were."""
        events.append(e)
        counts[e["what"]] = counts.get(e["what"], 0) + 1

    def transmit(bucket: int, raws: list[bytes], due: float) -> None:
        """The bucket's packets in slot order: spaced at the link's wire
        time when paced, otherwise as one write that the kernel serializes
        back to back. What would no longer land inside the bucket is dropped;
        what was handed over but returned only after the bucket closed is
        reported as a suspect. Without a lock only the first packet goes, the
        sweep's try, and the rest of the bucket is dropped.

        The trace's line at its end, where the time went from the loop's
        last sleep to the send:

            TRACE tx <bucket> <n> <asked> <from> <back> <ready> <polls> <spin> <gap> <gap end> <in> <prep> <send> <post>

        `n`: the packets handed to the link. `asked`: the timeout of the
        last select that slept since the previous transmit, `from` and
        `back` when it was called and returned, `ready` what was readable
        then (l link, c conn, t neither); `polls`: the selects without a
        timeout after it. `spin`: when the final busy-wait started, `gap` its
        longest step between two clock readings (from `spin` on), `gap end`
        when that step ended. `in`: this function's start; `prep`, `send`,
        `post`: up to the send call, in it, after it to here. Times in us
        from `due`, durations in us, `-` for none."""
        nonlocal dropped
        t = time.monotonic()
        late = t - max(due, moved)                                 # how late the bucket starts leaving; a sync that moved it
        errs.append(late)                                          # earlier after its time came: late from then (no own step)
        if late > EVENT:
            event({"what": "late start", "bucket": bucket, "us": round(late * 1e6)})
        one = not clock.locked                                     # no lock: the bucket's first packet only
        sent, gone, cut, chunks, chunk_ids, suspects, send_took = 0, [], [], [], [], [], 0.0
        if trace:
            start, spans = t, []                                   # TRACE tx: `t` before a stall moves it; each send call
        for id, raw in zip(map(id_of, raws), raws):
            if one and sent:                                       # the try has gone: the rest are dropped
                cut.append(id)
                continue
            if gone or not clock.open(bucket, t + sent * wire):    # the bucket runs out before it leaves: the rest are dropped
                gone.append(id)
                continue
            if pace:
                tk = t + sent * pace
                while time.monotonic() < tk:
                    pass
                ts = time.monotonic()
                if ts > tk + pace:                                 # fell behind (a stall): shift the schedule, never catch up
                    if ts - tk > EVENT:                            # by sending closer than the wire time allows
                        event({"what": "stall", "bucket": bucket, "slot": id.slot, "us": round((ts - tk) * 1e6),
                               "send_us": round(send_took * 1e6)})           # how much of it was the previous send call
                    t += ts - tk
                    if not clock.open(bucket):                     # the stall ran the bucket out: dropped, not sent late
                        gone.append(id)
                        continue
                link.send(raw)
                send_took = time.monotonic() - ts
                if clock.late(bucket):                             # the send returned after the bucket closed: may or may
                    suspects.append(id)                            # not have been taken
                if send_took > sends[0]:
                    sends[0] = send_took
                clock.on_sent((bucket, id.slot), ts)
                if trace:
                    spans.append((ts, send_took))
                    print(f"TRACE send {id.pack()} {ts:.6f} {(ts - due) * 1e6:.0f}", file=trace)
            else:
                chunks.append(raw)
                chunk_ids.append(id)
            sent += 1
        if chunks:                                                 # the burst leaves now: what would land in the guard
            fit = fitting(clock, bucket, time.monotonic(), len(chunks), wire)   # is dropped, not sent late (a stall since
            gone[:0] = chunk_ids[fit:]                             # the checks above)
            sent -= len(chunks) - fit
            del chunks[fit:], chunk_ids[fit:]
        if chunks:
            ts = time.monotonic()
            link.send_many(chunks)
            if trace:
                spans.append((ts, time.monotonic() - ts))
            if clock.late(bucket):                                 # the send returned after the bucket closed: any of it
                suspects.extend(chunk_ids)                         # may or may not have been taken
            for id in chunk_ids:                                   # only what left is a try of the clock's sweep; entered
                clock.on_sent((bucket, id.slot), ts)               # after the send, so the burst does not wait for it
            if trace:
                for id in chunk_ids:
                    print(f"TRACE send {id.pack()} {ts:.6f} {(ts - due) * 1e6:.0f}", file=trace)
        if suspects:
            event({"what": "suspect", "bucket": bucket, "slot": suspects[0].slot, "n": len(suspects),
                   "us": round((time.monotonic() - due) * 1e6)})
            to_main(encode_ids(b"S", suspects))
        if sent > 1:
            per_packet.append((time.monotonic() - t) / sent)
        if gone:
            dropped += len(gone)
            event({"what": "drop", "bucket": bucket, "slot": gone[0].slot, "n": len(gone),
                   "us": round((time.monotonic() - due) * 1e6)})
        if cut:
            dropped += len(cut)
            event({"what": "no lock", "bucket": bucket, "n": len(cut)})
        if gone or cut:
            to_main(encode_ids(b"D", gone + cut))                  # in slot order: what was cut follows the try
        if trace:                                                  # TRACE tx, last: its `post` takes in all of the above
            end = time.monotonic()
            asked, called, back, ready = slept or (None, None, None, "-")
            entered, gap, gap_end = spun
            prep, took, post = ((spans[0][0] - start, sum(s for _, s in spans), end - spans[-1][0] - spans[-1][1])
                                if spans else (None, None, None))
            print(f"TRACE tx {bucket} {sent} {_us(asked)} {_us(called, due)} {_us(back, due)} {ready} {polls} "
                  f"{_us(entered, due)} {_us(gap)} {_us(gap_end, due)} {_us(start, due)} {_us(prep)} {_us(took)} "
                  f"{_us(post)}", file=trace)

    def trace_sync(sync: P.Sync, arrived: float, was: tuple) -> None:
        """The trace's lines for a sync the clock took: the sync, and the
        clock's state when that changed.

            TRACE sync <bucket> <first slot|-> <DELTA|-> <DELTA in buckets|-> <read off the wire> <taken by the clock>
            TRACE clock <what> <taken> <bucket> <locked|unlocked> <origin> <missed|-> <assumed delay us|->

        `what`: lock (gained), lapse (cleared: no sample for a window of
        syncs), step (a sweep step: the try missed), pass (the sweep from
        zero again), origin (only the origin moved). `missed`: the tries
        that missed since the clock's last lock sample (since the start
        before the first), 0 on a lapse. A bucket's transmit instant is
        origin + (bucket + target) * L with the origin of the last clock
        line before it."""
        delta = sync.delta != P.NO_DELTA
        print(f"TRACE sync {sync.bucket} {'-' if sync.first_slot == P.NO_SLOT else sync.first_slot} "
              f"{sync.delta if delta else '-'} {f'{sync.delta * clock.delta_unit / clock.L:.4f}' if delta else '-'} "
              f"{arrived:.6f} {clock.heard:.6f}", file=trace)
        now = clock.state()
        if now == was:
            return
        locked, missed, delay, origin, passes = now
        what = ("lock" if locked and not was[0] else "lapse" if was[0] and not locked else
                "pass" if passes != was[4] else "step" if missed != was[1] else "origin")
        print(f"TRACE clock {what} {clock.heard:.6f} {sync.bucket} {'locked' if locked else 'unlocked'} {origin:.6f} "
              f"{'-' if locked else missed} {'-' if locked else round(delay * 1e6)}", file=trace)

    final = min(spin, ROOM)                                        # the last stretch before a transmit instant: pure spin

    trace = _trace_file()                                          # per-packet timestamps, for diagnosis
    arrivals: deque[float] = deque()                               # tracing: when each packet in `pending` was read
    slept, polls, spun = None, 0, None                             # tracing: the waits before the next transmit (TRACE tx)
    try:
        to_main(frame(b"C", json.dumps({"pacer": note, "pace_us": round(pace * 1e6, 1)}).encode()))
        last_stats = time.monotonic()
        while True:
            due = clock.deadline(buckets[0][0]) if buckets and clock.synced else None
            now = time.monotonic()
            if due is not None and due - now <= final:
                if not trace:
                    while time.monotonic() < due:
                        pass
                else:                                              # the same spin, keeping its longest step between two
                    last, gap, gap_end = now, 0.0, None            # readings: a preemption inside it shows there
                    while last < due:
                        c = time.monotonic()
                        if c - last >= gap:
                            gap, gap_end = c - last, c
                        last = c
                    spun = (now, None if gap_end is None else gap, gap_end)
                bucket, raws = buckets.popleft()
                popped = bucket
                if clock.late(bucket):                            # too late for the whole bucket: dropped
                    dropped += len(raws)
                    event({"what": "late bucket", "bucket": bucket, "n": len(raws),
                           "us": round((time.monotonic() - due) * 1e6)})
                    to_main(encode_ids(b"D", [id_of(r) for r in raws]))
                else:
                    transmit(bucket, raws, due)
                if trace:                                          # the next bucket's waits start here
                    slept, polls = None, 0
                continue
            until = 0.5 if due is None else min(0.5, due - now)    # time to the next transmit instant
            room = due is None or until >= ROOM                    # time for housekeeping before it
            busy = pending or nonces and room                      # work waiting: poll
            timeout = 0.0 if busy or until <= spin else until - spin   # sleep until the spin window, or poll
            want = ([conn] if out else []) + ([link] if link.pending else [])
            if trace and timeout > 0:
                called = time.monotonic()
            readable, writable, _ = select.select([link, conn] if room else [link], want, [], max(0.0, timeout))
            if trace:                                              # TRACE tx: the last sleep, and the polls after it
                if timeout > 0:
                    back = time.monotonic()
                    ready = ("l" if link in readable else "") + ("c" if conn in readable else "")
                    slept, polls = (timeout, called, back, ready or "t"), 0
                else:
                    polls += 1
            if conn in writable:
                flush(conn, out)
            if link in writable:
                link.flush()
            if link in readable:
                packets = link.recv_packets()
                if packets is None:
                    return                                         # the interlock closed the wire: nothing more to do
                pending.extend(packets)
                if trace:
                    arrivals.extend([time.monotonic()] * len(packets))
            if pending:                                            # handled until the next transmit instant is near,
                t = time.monotonic()                               # relayed in one write: a burst of syncs cannot stall a bucket
                limit = None if due is None else due - final
                while pending and (limit is None or time.monotonic() < limit):
                    raw = pending.popleft()
                    arrived = arrivals.popleft() if trace else 0.0
                    try:
                        pkt = P.parse(raw)
                    except P.FormatError:
                        out.extend(frame(b"R", raw))
                        continue
                    if isinstance(pkt, P.Sync):
                        if pkt.dir == direction:
                            before = clock.deadline(0)
                            was = clock.state() if trace else None
                            clock.on_sync(pkt)
                            if trace:
                                trace_sync(pkt, arrived, was)
                            if before is not None and clock.deadline(0) < before:   # the buckets moved earlier (a sweep
                                moved = time.monotonic()                            # step, a lock, a lapse): see transmit
                            out.extend(frame(b"Y", raw + relay(clock)))
                    else:
                        out.extend(frame(b"R", raw))
                flush(conn, out)
                work["link"] = max(work["link"], time.monotonic() - t)
            if conn in readable:
                t = time.monotonic()
                try:
                    data = conn.recv(CHUNK)                        # about one bucket at a time
                except ConnectionResetError:                       # it left with the pacer's frames unread
                    data = b""
                if not data:
                    return                                         # the main process is gone
                for kind, body in cmds.feed(data):
                    if kind == b"B":
                        b, raws = decode_bucket(body)
                        if b <= popped:                            # an addition to a bucket that has left: dropped
                            dropped += len(raws)
                            d = clock.deadline(b)
                            event({"what": "late addition", "bucket": b, "n": len(raws),
                                   "us": None if d is None else round((time.monotonic() - d) * 1e6)})
                            to_main(encode_ids(b"D", [id_of(r) for r in raws]))
                        elif buckets and buckets[-1][0] == b:
                            buckets[-1][1].extend(raws)            # an addition to the last bucket queued
                        else:
                            buckets.append((b, raws))
                        if trace:                                  # when the main process's bucket got here, and how far
                            d = clock.deadline(b)                  # ahead of its transmit instant (negative: late)
                            print(f"TRACE got {b} {len(raws)} {t:.6f} {'-' if d is None else round((d - t) * 1e6)}",
                                  file=trace)
                    elif kind == b"O":
                        nonces.append(bytes(body))
                work["conn"] = max(work["conn"], time.monotonic() - t)
            if nonces:                                             # the verifier's nonce: to the link at once, in no
                d = clock.deadline(buckets[0][0]) if buckets and clock.synced else None   # bucket, while the next
                if d is None or d - time.monotonic() >= ROOM:                              # bucket is far enough off
                    ids = [id_of(r) for r in nonces]
                    for raw in nonces:
                        link.send(raw)
                    if trace:                                      # TRACE nonce <id> <sent>
                        ts = time.monotonic()
                        for id in ids:
                            print(f"TRACE nonce {id.pack()} {ts:.6f}", file=trace)
                    nonces.clear()
                    to_main(encode_ids(b"N", ids))
            if term and time.monotonic() - term[0] >= TERM_GRACE:
                return                                             # a TERM the main process did not follow
            if room and time.monotonic() - last_stats >= STATS_EVERY and (due is None or due - time.monotonic() >= ROOM):
                t = last_stats = time.monotonic()
                st = clock.stats()
                st["queued_buckets"] = len(buckets)
                st["dropped"] = dropped
                st["next_bucket"] = buckets[0][0] if buckets else None
                st["current"] = clock.interlock_bucket() if clock.synced else None
                if per_packet:
                    st["packet_us"] = round(sorted(per_packet)[len(per_packet) // 2] * 1e6, 1)
                if errs:
                    st["send_err_us_mean"] = round(sum(errs) / len(errs) * 1e6)
                    st["send_err_us_max"] = round(max(errs) * 1e6)
                st["work_us"] = {k: round(v * 1e6) for k, v in work.items()}
                st["send_us_max"] = round(sends[0] * 1e6)
                sends[0] = 0.0
                for k in work:
                    work[k] = 0.0
                if events:
                    st["events"] = list(events)
                    st["event_counts"] = dict(counts)
                    events.clear()
                    counts.clear()
                to_main(frame(b"C", json.dumps(st).encode()))
                work["stats"] = time.monotonic() - t
    except _MainGone:
        return
    finally:
        if trace is not None and trace is not sys.stderr:
            trace.close()                                      # its last lines too, however the pacer leaves


def _trace_file():
    """ILSTACK_TRACE=<path>: trace lines go there (local disk, buffered);
    ILSTACK_TRACE=1 means stderr."""
    path = os.environ.get("ILSTACK_TRACE", "")
    if not path:
        return None
    return sys.stderr if path == "1" else open(path + f".{os.getpid()}", "a", buffering=1 << 16)


def _us(s: float | None, since: float = 0.0) -> str:
    """A trace field: `s` from `since` in whole microseconds, `-` for none."""
    return "-" if s is None else str(round((s - since) * 1e6))
