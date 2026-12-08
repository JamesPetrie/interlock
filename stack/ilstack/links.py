"""The links a sender puts packets on, outside the event loop: a TCP
connection (the timing stub, the tests), the FPGA's raw 802.3 LENGTH frames
on an interface, and the same frames through a tap device. All take a whole
bucket in one call; the raw link asks for a send buffer large enough to hold
one.

Link specs, as given to `--interlock`, `--stub`, `--listen-*`:

    host:port                       the TCP tunnel
    raw:<iface>                     raw frames on an interface (CAP_NET_RAW), the bench's fixed MACs
    tap:<tap>,dst=<MAC>,src=<MAC>   raw frames through a tap device (the cluster's rawether0); dst is the peer
                                    node's NIC, src this node's NIC: one fixed pair, like the FPGA's MAC constants.
                                    `--peer-mac` and `--nic` fill them in (`tap_spec`)
"""
from __future__ import annotations

import errno
import fcntl
import logging
import os
import socket
import struct
import time

from . import packet as P

log = logging.getLogger(__name__)

WIRE_BYTES = 1538              # one full packet on an Ethernet wire: frame, preamble, gap
SO_SNDBUFFORCE = 32            # Linux: a send buffer beyond wmem_max, for a privileged socket
MAC_FE = bytes([0x02, 0, 0, 0, 0, 0x01])      # the frontend's address on the raw link
MAC_CP = bytes([0x02, 0, 0, 0, 0, 0x02])      # compute's



class PacketFramer:
    """Splits a byte stream into protocol packets."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data: bytes) -> list[bytes]:
        self.buf += data
        out = []
        while len(self.buf) >= 8:
            n = P.frame_length(self.buf[:8])
            if len(self.buf) < n:
                break
            out.append(bytes(self.buf[:n]))
            del self.buf[:n]
        return out


class TcpLink:
    """The TCP tunnel: packets framed by their own length field, writes buffered.
    A whole bucket is one write."""

    def __init__(self, host: str, port: int):
        self.sock = _connect(host, port)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 20)
        self.sock.setblocking(False)
        self.out = bytearray()
        self.framer = PacketFramer()

    def fileno(self) -> int:
        return self.sock.fileno()

    @property
    def pending(self) -> bool:
        return bool(self.out)

    def send(self, data: bytes) -> None:
        self.out.extend(data)
        self.flush()

    def send_many(self, packets: list[bytes]) -> None:
        self.send(b"".join(packets))

    def flush(self) -> None:
        while self.out:
            try:
                n = self.sock.send(self.out)
            except BlockingIOError:
                return
            del self.out[:n]

    def recv_packets(self) -> list[bytes] | None:
        """Packets that arrived; None once the other end has closed."""
        data = self.sock.recv(1 << 20)
        if not data:
            return None
        return self.framer.feed(data)


class RawLink:
    """Raw 802.3 LENGTH frames on an interface, the FPGA's wire: destination
    and source are the two fixed addresses, LENGTH is the packet's length, the
    packet follows. Needs CAP_NET_RAW. One frame per read, our own
    transmissions skipped."""

    ETH = 14
    OUTGOING = 4

    def __init__(self, iface: str, direction: int):
        self.sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0003))
        self.sock.bind((iface, 0))
        try:                                                       # a whole bucket in one call, and room to spare
            self.sock.setsockopt(socket.SOL_SOCKET, SO_SNDBUFFORCE, 64 << 20)
        except OSError:                                            # not root: the capped buffer (a few buckets)
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 22)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 22)
        self.sock.setblocking(False)
        self.head = (MAC_CP + MAC_FE) if direction == P.INBOUND else (MAC_FE + MAC_CP)
        self.pending = False

    def fileno(self) -> int:
        return self.sock.fileno()

    def send(self, packet: bytes) -> None:
        parts = [self.head, len(packet).to_bytes(2, "big"), packet]      # no copy of the packet
        while True:
            try:
                self.sock.sendmsg(parts)
                return
            except BlockingIOError:
                pass

    def send_many(self, packets: list[bytes]) -> None:
        """A whole bucket in one system call (sendmmsg). The frames leave at
        once: fine on a link that serializes them at the receiver's rate (a
        1 GbE link), never onto a 25 G link straight into a 1 G device, which
        needs `send` packet by packet a wire time apart."""
        global _sendmmsg
        if _sendmmsg is None:
            try:
                _sendmmsg = _Sendmmsg()
            except AttributeError:                                 # no sendmmsg on this platform: one call per packet
                _sendmmsg = False
        if not _sendmmsg:
            for p in packets:
                self.send(p)
            return
        head = self.head
        _sendmmsg.send(self.sock, [head + len(p).to_bytes(2, "big") + p for p in packets])

    def flush(self) -> None:
        pass

    def recv_packets(self) -> list[bytes] | None:
        out = []
        while True:
            try:
                data, addr = self.sock.recvfrom(2048)
            except BlockingIOError:
                return out
            if addr[2] == self.OUTGOING or len(data) < self.ETH + P.HEADER_SIZE:
                continue
            length = int.from_bytes(data[12:14], "big")
            if length < P.HEADER_SIZE or length > 1500 or len(data) < self.ETH + length:
                continue
            out.append(data[self.ETH:self.ETH + length])


class _Sendmmsg:
    """sendmmsg(2) through libc, for a link that takes a whole bucket in one
    call. The frames are joined into one buffer (one copy of the bucket) and
    the iovec/mmsghdr arrays are reused, so a call costs one join and the
    system call, not a Python object per packet."""

    def __init__(self, capacity: int = 256):
        import ctypes

        class iovec(ctypes.Structure):
            _fields_ = [("iov_base", ctypes.c_void_p), ("iov_len", ctypes.c_size_t)]

        class msghdr(ctypes.Structure):
            _fields_ = [("msg_name", ctypes.c_void_p), ("msg_namelen", ctypes.c_uint32), ("msg_iov", ctypes.POINTER(iovec)),
                        ("msg_iovlen", ctypes.c_size_t), ("msg_control", ctypes.c_void_p), ("msg_controllen", ctypes.c_size_t),
                        ("msg_flags", ctypes.c_int)]

        class mmsghdr(ctypes.Structure):
            _fields_ = [("msg_hdr", msghdr), ("msg_len", ctypes.c_uint)]
        self.ctypes = ctypes
        self.libc = ctypes.CDLL(None, use_errno=True)
        self.libc.sendmmsg.restype = ctypes.c_int                  # AttributeError here where the platform has none
        self.iovs = (iovec * capacity)()
        self.msgs = (mmsghdr * capacity)()
        for i in range(capacity):
            self.msgs[i].msg_hdr.msg_iov = ctypes.pointer(self.iovs[i])
            self.msgs[i].msg_hdr.msg_iovlen = 1
        self.buf = bytearray()

    def send(self, sock: socket.socket, frames: list[bytes]) -> None:
        ctypes, n = self.ctypes, len(frames)
        if n > len(self.msgs):
            raise ValueError(f"more than {len(self.msgs)} frames in one call")
        self.buf = bytearray().join(frames)                        # one copy of the bucket, kept until the call returns
        base = ctypes.addressof((ctypes.c_char * len(self.buf)).from_buffer(self.buf))
        off, iovs = 0, self.iovs
        for i, f in enumerate(frames):
            iovs[i].iov_base, iovs[i].iov_len = base + off, len(f)
            off += len(f)
        done = 0
        while done < n:
            r = self.libc.sendmmsg(sock.fileno(), ctypes.byref(self.msgs[done]), n - done, 0)
            if r < 0:
                err = ctypes.get_errno()
                if err == 11:                                      # EAGAIN: the queue is full for a moment
                    continue
                raise OSError(err, os.strerror(err))
            done += r


_sendmmsg: _Sendmmsg | None = None


# --- the tap link --------------------------------------------------------------

TUNSETIFF = 0x400454CA                         # Linux: attach a /dev/net/tun file to a tun/tap device
IFF_TAP, IFF_NO_PI = 0x0002, 0x1000            # ethernet frames, no packet-information prefix


def parse_mac(text: str) -> bytes:
    parts = text.strip().split(":")
    if len(parts) != 6 or not all(1 <= len(p) <= 2 for p in parts):
        raise ValueError(f"not a MAC address: {text!r}")
    return bytes(int(p, 16) for p in parts)


def format_mac(mac: bytes) -> str:
    return ":".join(f"{b:02x}" for b in mac)


def nic_mac(nic: str) -> bytes:
    """An interface's own address, from sysfs."""
    with open(f"/sys/class/net/{nic}/address") as f:
        return parse_mac(f.read())


def parse_tap(spec: str) -> tuple[str, bytes | None, bytes | None]:
    """`tap:<tap>[,dst=MAC][,src=MAC]` -> (tap, dst, src)."""
    if not spec.startswith("tap:"):
        raise ValueError(f"not a tap spec: {spec!r}")
    name, *opts = spec[4:].split(",")
    if not name:
        raise ValueError(f"{spec}: no tap device named")
    macs: dict[str, bytes] = {}
    for o in opts:
        k, _, v = o.partition("=")
        if k not in ("dst", "src"):
            raise ValueError(f"{spec}: unknown option {k!r} (dst=MAC, src=MAC)")
        macs[k] = parse_mac(v)
    return name, macs.get("dst"), macs.get("src")


def tap_spec(spec: str, nic: str | None = None, peer_mac: str | None = None) -> str:
    """Complete a `tap:<tap>` spec with `--peer-mac` (dst) and `--nic` (src:
    that interface's own address) into `tap:<tap>,dst=..,src=..`, the whole
    fixed pair, as the processes it is handed to need it. dst=/src= in the
    spec win. Any other spec comes back unchanged."""
    if not spec.startswith("tap:"):
        return spec
    try:
        tap, dst, src = parse_tap(spec)
        if dst is None and peer_mac:
            dst = parse_mac(peer_mac)
        if src is None and nic:
            src = nic_mac(nic)
    except (OSError, ValueError) as e:
        raise SystemExit(f"{spec}: {e}") from e
    if dst is None or src is None:
        raise SystemExit(f"{spec}: a tap link needs the peer node's NIC MAC (--peer-mac or dst=) and this node's NIC "
                         f"(--nic or src=): the fixed pair every frame carries")
    return f"tap:{tap},dst={format_mac(dst)},src={format_mac(src)}"


def open_tap(name: str) -> int:
    """Attach to an existing tap device: a non-blocking file that reads and
    writes whole ethernet frames, one per call. A tap takes one file at a
    time: a second attacher gets EBUSY."""
    fd = os.open("/dev/net/tun", os.O_RDWR | os.O_NONBLOCK)
    try:
        fcntl.ioctl(fd, TUNSETIFF, struct.pack("16sH", name.encode(), IFF_TAP | IFF_NO_PI))
    except OSError as e:
        os.close(fd)
        if e.errno == errno.EBUSY:
            raise OSError(e.errno, f"{name} is attached by another process (a tap takes one process per node)") from e
        raise
    return fd


class TapLink:
    """802.3 LENGTH frames through a tap device, the cluster's raw-frame path
    (rawether0). Every frame carries one fixed pair, `dst` the peer node's
    NIC and `src` this node's NIC, as the FPGA forces its MAC constants;
    LENGTH is the packet's exact length, the packet follows. One frame per
    read() and write(). Frames from another source, or that do
    not carry a whole packet, are skipped and counted. `fd`: for tests, any
    file that keeps message boundaries (a datagram socketpair)."""

    ETH = 14
    MTU = 1500

    def __init__(self, tap: str, dst: bytes, src: bytes, fd: int | None = None):
        if len(dst) != 6 or len(src) != 6:
            raise ValueError("a tap link needs both MACs")
        self.tap, self.dst, self.src = tap, dst, src
        self.fd = open_tap(tap) if fd is None else fd
        self.head = dst + src
        self.pending = False
        self.buf = bytearray(2048)
        self.skipped = 0

    @classmethod
    def from_spec(cls, spec: str, fd: int | None = None) -> "TapLink":
        tap, dst, src = parse_tap(spec)
        if dst is None or src is None:
            raise ValueError(f"{spec}: needs dst=MAC and src=MAC (--peer-mac, --nic)")
        return cls(tap, dst, src, fd)

    def fileno(self) -> int:
        return self.fd

    def frame(self, packet: bytes) -> list[bytes]:
        n = len(packet)
        if n > self.MTU:
            raise ValueError(f"a {n}-byte packet does not fit a frame ({self.MTU})")
        return [self.head, n.to_bytes(2, "big"), packet]

    def send(self, packet: bytes) -> None:
        parts = self.frame(packet)                                 # gathered: no copy of the packet
        give_up = None
        while True:
            try:
                os.writev(self.fd, parts)
                return
            except BlockingIOError:                                # a tap drops rather than blocks; a test's fd can block
                now = time.monotonic()
                give_up = give_up or now + 1.0
                if now > give_up:
                    raise
                time.sleep(0)

    def send_many(self, packets: list[bytes]) -> None:
        for p in packets:
            self.send(p)

    def flush(self) -> None:
        pass

    def recv_packets(self) -> list[bytes] | None:
        """Packets that arrived; None once the file has closed (a tap does
        not; a test's socketpair does)."""
        out, buf, peer, me, eth = [], self.buf, self.dst, self.src, self.ETH
        while True:
            try:
                n = os.readv(self.fd, [buf])
            except BlockingIOError:
                return out
            except ConnectionResetError:                           # a test's socketpair, closed (macOS)
                n = 0
            if n == 0:
                return out or None
            length = int.from_bytes(buf[12:14], "big")
            if (n < eth + P.HEADER_SIZE or buf[6:12] != peer or buf[0:6] != me
                    or length < P.HEADER_SIZE or length > self.MTU or n < eth + length):
                self.skipped += 1
                continue
            out.append(bytes(buf[eth:eth + length]))

    def close(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1


def open_link(host: str, port: int, direction: int):
    """`raw:<iface>` for the FPGA's wire, `tap:<tap>,dst=..,src=..` for its
    frames through a tap device, otherwise a TCP host."""
    if host.startswith("raw:"):
        return RawLink(host[4:], direction)
    if host.startswith("tap:"):
        return TapLink.from_spec(host)
    return TcpLink(host, port)


def _connect(host: str, port: int, retries: int = 300, delay: float = 0.2) -> socket.socket:
    """The TCP link, tried every `delay` seconds up to `retries` times; a
    first try that fails is logged once, with what it waits for."""
    for attempt in range(retries):
        try:
            s = socket.create_connection((host, port))
            s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            return s
        except OSError as e:
            if attempt == retries - 1:
                raise
            if not attempt:
                log.warning("no link to %s:%d yet (%s): waiting for it to take the connection, a try every %g s for up "
                            "to %g s", host, port, e, delay, retries * delay)
            time.sleep(delay)
    raise AssertionError("unreachable")
