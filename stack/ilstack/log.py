"""The prover's record: every packet in both directions, every certificate,
and the key material, kept for the challenge window.

Packets are stored by ID, exact bytes. Since the interlock accepts a packet
only in the bucket its header names, a log keyed by ID reproduces the
interlock's packet-to-bucket assignment, and a bucket's records in slot
order are what its `bkt_digest` was computed over. What the log cannot know
on its own is whether the interlock dropped a packet this node sent: the
sync feedback names some of those, which are removed again, and the
certificate audit catches the rest.

The key material is each pair's 40 bytes, by KEY_COMMIT: what an export of
a challenged exchange decrypts and proves with, so the export needs no master
secret.

`MemoryLog` keeps everything in process. `FileLog` appends to files and
rebuilds its index when reopened; it times its file operations (`stats`).
"""
from __future__ import annotations

import logging
import os
from collections import deque
from time import perf_counter

from . import packet as P
from .crypto import KEY_MATERIAL_SIZE, Pair, commit

log = logging.getLogger(__name__)

KEY_RECORD_SIZE = 32 + KEY_MATERIAL_SIZE        # keys.bin: KEY_COMMIT ‖ key material, 72 bytes


class LogError(Exception):
    """A log directory that is not opened; the message says why."""


class Times:
    """How long one kind of file operation took: count, total and longest,
    in the current window and since the log was opened (`all_*`). A window
    ends at a read-out with `reset` (`read`); `all_*` keep the windows
    before the current one."""
    __slots__ = ("n", "total", "max", "all_n", "all_total", "all_max")

    def __init__(self):
        self.n = self.all_n = 0
        self.total = self.max = self.all_total = self.all_max = 0.0

    def add(self, dt: float) -> None:
        self.n += 1
        self.total += dt
        if dt > self.max:
            self.max = dt

    def read(self, reset: bool = False) -> dict:
        """The figures in us, rounded, the `all_*` ones with the current
        window; with `reset` the next window starts empty."""
        all_n, all_total, all_max = self.all_n + self.n, self.all_total + self.total, max(self.all_max, self.max)
        out = {"n": self.n, "total_us": round(self.total * 1e6), "max_us": round(self.max * 1e6),
               "all_n": all_n, "all_total_us": round(all_total * 1e6), "all_max_us": round(all_max * 1e6)}
        if reset:
            self.all_n, self.all_total, self.all_max = all_n, all_total, all_max
            self.n, self.total, self.max = 0, 0.0, 0.0
        return out


class Log:
    certificates: list[P.Certificate]

    def record(self, raw: bytes, id: P.Id | None = None) -> P.Id:
        """Store a traffic packet; `id` saves the parse when the caller built it."""
        raise NotImplementedError

    def get(self, id: P.Id) -> bytes | None:
        raise NotImplementedError

    def remove(self, id: P.Id) -> None:
        """Forget a packet the interlock did not accept."""
        raise NotImplementedError

    def bucket(self, direction: int, bucket: int) -> list[bytes]:
        """The bucket's packets in slot order."""
        raise NotImplementedError

    def buckets(self, direction: int) -> list[int]:
        """The buckets that hold a packet of that direction, in order."""
        raise NotImplementedError

    def certificate(self, cert: P.Certificate) -> None:
        raise NotImplementedError

    def key(self, pair: Pair) -> None:
        """Keep the pair's key material under its KEY_COMMIT."""
        raise NotImplementedError

    def key_material(self, key_commit: bytes) -> bytes | None:
        """The 40 bytes of key material with this KEY_COMMIT, or None."""
        raise NotImplementedError

    def records(self, direction: int, bucket: int) -> list[bytes] | None:
        """The bucket's records (PLD_LEN, packet digest) in slot order, when
        the log keeps them; None means compute them from the packets."""
        return None

    def stats(self, reset: bool = False) -> dict:
        """How long the log's file operations took, per operation (`Times`);
        a read-out with `reset` starts the next window. Empty for a log
        without files."""
        return {}

    def close(self) -> None:
        pass


class MemoryLog(Log):
    """Packets kept per bucket, in one small dictionary each: a bucket's
    entries come and go as a unit, so no dictionary ever grows large or
    rehashes (a single dictionary of every packet rehashes for milliseconds
    at each doubling, in the middle of a sender's deadline). Every packet's
    record (PLD_LEN, packet digest) is computed as it is logged, with the
    payload digests shared by identical payloads, so a certificate audit is
    a thousand bucket digests and never pauses a sender for long."""

    def __init__(self):
        self._packets: dict[tuple[int, int], dict[int, bytes]] = {}   # (direction, bucket) -> slot -> packet
        self._records: dict[tuple[int, int], dict[int, bytes]] = {}   # (direction, bucket) -> slot -> record
        self._pld: dict[bytes, bytes] = {}                            # payload -> digest, a few recent ones
        self.certificates = []
        self._keys: dict[bytes, bytes] = {}                           # KEY_COMMIT -> key material

    def _id(self, raw: bytes, id: P.Id | None) -> P.Id:
        if id is not None:
            return id
        pkt = P.parse(raw)
        if not isinstance(pkt, P.Traffic):
            raise ValueError("only traffic packets are logged")
        return pkt.id

    def _keep_record(self, raw: bytes, id: P.Id) -> None:
        payload = raw[P.HEADER_SIZE:]
        pd = self._pld.get(payload)
        if pd is None:
            if len(self._pld) >= 64:
                self._pld.clear()
            pd = self._pld[payload] = P.pld_digest(payload)
        self._records.setdefault((id.dir, id.bucket), {})[id.slot] = P.record(len(payload), P.pkt_digest(raw[:P.HEADER_SIZE], pd))

    def _drop_record(self, id: P.Id) -> None:
        b = self._records.get((id.dir, id.bucket))
        if b is not None:
            b.pop(id.slot, None)
            if not b:
                del self._records[(id.dir, id.bucket)]

    def record(self, raw: bytes, id: P.Id | None = None) -> P.Id:
        id = self._id(raw, id)
        self._packets.setdefault((id.dir, id.bucket), {})[id.slot] = raw   # an ID is logged once; the last record wins
        self._keep_record(raw, id)
        return id

    def get(self, id: P.Id) -> bytes | None:
        b = self._packets.get((id.dir, id.bucket))
        return b.get(id.slot) if b else None

    def remove(self, id: P.Id) -> None:
        b = self._packets.get((id.dir, id.bucket))
        if b is not None:
            b.pop(id.slot, None)
            if not b:
                del self._packets[(id.dir, id.bucket)]
        self._drop_record(id)

    def bucket(self, direction: int, bucket: int) -> list[bytes]:
        b = self._packets.get((direction, bucket), {})
        return [b[s] for s in sorted(b)]

    def buckets(self, direction: int) -> list[int]:
        return sorted(b for d, b in list(self._packets) if d == direction)

    def records(self, direction: int, bucket: int) -> list[bytes]:
        b = self._records.get((direction, bucket), {})
        return [b[s] for s in sorted(b)]

    def certificate(self, cert: P.Certificate) -> None:
        self.certificates.append(cert)

    def key(self, pair: Pair) -> None:
        self._keys[pair.commit] = pair.key

    def key_material(self, key_commit: bytes) -> bytes | None:
        return self._keys.get(key_commit)


class FileLog(MemoryLog):
    """`packets.bin`: packets appended as sent or received (self-delimiting);
    `dropped.bin`: IDs of packets removed again, 8 bytes each;
    `certificates.bin`: 160-byte certificates; `keys.bin`: each pair's
    KEY_COMMIT followed by its key material, 72 bytes a record. `keys.bin`
    holds secrets: it is readable and writable by its owner only (mode
    0600). It is checked whole when the directory is opened: a record whose
    key material does not hash to its KEY_COMMIT refuses the directory
    (`LogError`). In each of the four files, bytes after the last whole
    record, a record cut short by a stop in the middle of an append, are
    ignored with a warning and cut off, so that the next record follows the
    last whole one. The packet
    index stays in memory, per bucket; packet bytes are read back through
    the same descriptor they were written with: on a network filesystem a
    second descriptor may not see them yet.

    Each append (`record`, `key`, `certificate`, a `remove` that writes)
    and each read (`get`) is timed, `record` in its parts as well: the seek
    to the end, the write and the flush, any of which can be the slow call
    on a network filesystem (`stats`)."""

    def __init__(self, directory: str):
        super().__init__()
        self._io = {k: Times() for k in ("record", "record_seek", "record_write", "record_flush",
                                         "key", "certificate", "remove", "get")}
        os.makedirs(directory, exist_ok=True)
        self._ppath = os.path.join(directory, "packets.bin")
        self._cpath = os.path.join(directory, "certificates.bin")
        self._kpath = os.path.join(directory, "keys.bin")
        self._dpath = os.path.join(directory, "dropped.bin")
        self._offsets: dict[tuple[int, int], dict[int, tuple[int, int]]] = {}   # (direction, bucket) -> slot -> (offset, length)
        self._whole: dict[str, int] = {}                        # path -> where its whole records end, when a cut-short one follows
        self._load()
        for path, whole in self._whole.items():
            os.truncate(path, whole)                            # the next record right after the last whole one
        self._pf = open(self._ppath, "a+b")
        self._cf = open(self._cpath, "ab")
        kfd = os.open(self._kpath, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        os.fchmod(kfd, 0o600)                                   # an existing file, too
        self._kf = os.fdopen(kfd, "ab")
        self._df = open(self._dpath, "ab")

    def _load(self) -> None:
        if os.path.exists(self._ppath):
            with open(self._ppath, "rb") as f:
                off = 0
                while True:
                    head = f.read(8)
                    if len(head) < 8:
                        break
                    n = P.frame_length(head)
                    raw = head + f.read(n - 8)
                    if len(raw) < n:
                        break
                    self._index(P.parse(raw), raw, off, n)
                    off += n
                self._cut_short(self._ppath, off, os.fstat(f.fileno()).st_size)
        if os.path.exists(self._dpath):
            with open(self._dpath, "rb") as f:
                while len(d := f.read(8)) == 8:
                    self._forget(P.Id.unpack(int.from_bytes(d, "big")))
                size = os.fstat(f.fileno()).st_size
            self._cut_short(self._dpath, size - size % 8, size)
        if os.path.exists(self._cpath):
            with open(self._cpath, "rb") as f:
                while len(c := f.read(P.CERTIFICATE_SIZE)) == P.CERTIFICATE_SIZE:
                    self.certificates.append(P.Certificate.unpack(c))
                size = os.fstat(f.fileno()).st_size
            self._cut_short(self._cpath, size - size % P.CERTIFICATE_SIZE, size)
        if os.path.exists(self._kpath):
            with open(self._kpath, "rb") as f:
                data = f.read()
            whole = len(data) - len(data) % KEY_RECORD_SIZE
            if any(commit(data[i + 32:i + KEY_RECORD_SIZE]) != data[i:i + 32] for i in range(0, whole, KEY_RECORD_SIZE)):
                raise LogError(f"{self._kpath}: not opened: its records are not KEY_COMMIT and key material "
                               f"({KEY_RECORD_SIZE} bytes each, the material hashing to the KEY_COMMIT): "
                               f"an earlier format or a damaged file. Use a new log directory")
            self._cut_short(self._kpath, whole, len(data))
            for i in range(0, whole, KEY_RECORD_SIZE):
                self._keys[data[i:i + 32]] = data[i + 32:i + KEY_RECORD_SIZE]

    def _cut_short(self, path: str, whole: int, size: int) -> None:
        """Bytes past the whole records: ignored now, cut off before the next append."""
        if whole < size:
            log.warning("%s: the last %d bytes, a record cut short, are ignored and cut off", path, size - whole)
            self._whole[path] = whole

    def _index(self, pkt: P.Traffic, raw: bytes, off: int, n: int) -> None:
        self._index_id(pkt.id, off, n)
        self._keep_record(raw, pkt.id)

    def _index_id(self, id: P.Id, off: int, n: int) -> None:
        self._offsets.setdefault((id.dir, id.bucket), {})[id.slot] = (off, n)   # an ID is logged once; the last record wins

    def record(self, raw: bytes, id: P.Id | None = None) -> P.Id:
        t0 = perf_counter()
        self._pf.seek(0, os.SEEK_END)                           # first, so that its time is its own
        off = self._pf.tell()
        t1 = perf_counter()
        id = self._id(raw, id)
        self._index_id(id, off, len(raw))
        self._keep_record(raw, id)
        t2 = perf_counter()
        self._pf.write(raw)
        t3 = perf_counter()
        self._pf.flush()
        t4 = perf_counter()
        io = self._io
        io["record_seek"].add(t1 - t0)
        io["record_write"].add(t3 - t2)
        io["record_flush"].add(t4 - t3)
        io["record"].add(t4 - t0)
        return id

    def get(self, id: P.Id) -> bytes | None:
        b = self._offsets.get((id.dir, id.bucket))
        loc = b.get(id.slot) if b else None
        if loc is None:
            return None
        t = perf_counter()
        self._pf.flush()
        raw = os.pread(self._pf.fileno(), loc[1], loc[0])      # no shared file position: openings and exports read from other threads
        self._io["get"].add(perf_counter() - t)
        return raw

    def _forget(self, id: P.Id) -> bool:
        b = self._offsets.get((id.dir, id.bucket))
        if b is None or id.slot not in b:
            return False
        del b[id.slot]
        if not b:
            del self._offsets[(id.dir, id.bucket)]
        self._drop_record(id)
        return True

    def remove(self, id: P.Id) -> None:
        t = perf_counter()
        if self._forget(id):
            self._df.write(id.pack().to_bytes(8, "big"))
            self._df.flush()
            self._io["remove"].add(perf_counter() - t)

    def bucket(self, direction: int, bucket: int) -> list[bytes]:
        b = self._offsets.get((direction, bucket), {})
        return [self.get(P.Id(direction, bucket, s)) for s in sorted(b)]

    def buckets(self, direction: int) -> list[int]:
        return sorted(b for d, b in list(self._offsets) if d == direction)

    def certificate(self, cert: P.Certificate) -> None:
        t = perf_counter()
        self.certificates.append(cert)
        self._cf.write(cert.pack())
        self._cf.flush()
        self._io["certificate"].add(perf_counter() - t)

    def key(self, pair: Pair) -> None:
        t = perf_counter()
        self._keys[pair.commit] = pair.key
        self._kf.write(pair.commit + pair.key)
        self._kf.flush()
        self._io["key"].add(perf_counter() - t)

    def stats(self, reset: bool = False) -> dict:
        """Per operation, in us: `n`, `total_us` and `max_us` in the current
        window, `all_*` since the log was opened; `reset` starts the next
        window. `record` is the whole call, `record_seek` (seek to the end
        and tell), `record_write` and `record_flush` its file calls;
        `remove` counts only the removes that wrote. Reads from other
        threads are counted without a lock."""
        return {k: t.read(reset) for k, t in self._io.items()}

    def __len__(self) -> int:
        return sum(len(b) for b in self._offsets.values())

    def close(self) -> None:
        for f in (self._pf, self._cf, self._kf, self._df):
            f.close()


class RingLog(MemoryLog):
    """A log that keeps only the last `keep` buckets per direction: enough to
    audit certificates as they arrive, for long runs that could not hold
    every packet. The certificates themselves are kept."""

    def __init__(self, keep: int = 3000):
        super().__init__()
        self.keep = keep
        self._order: dict[int, deque] = {}                        # per direction: bucket numbers in arrival order
        self.evicted = 0

    def record(self, raw: bytes, id: P.Id | None = None) -> P.Id:
        id = super().record(raw, id)
        order = self._order.setdefault(id.dir, deque())
        if not order or id.bucket > order[-1]:
            order.append(id.bucket)
            floor = id.bucket - self.keep
            while order and order[0] < floor:
                b = order.popleft()
                gone = self._packets.pop((id.dir, b), None)
                self._records.pop((id.dir, b), None)
                self.evicted += len(gone) if gone else 0
        return id
