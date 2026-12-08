"""Listens on this node's tap for SECONDS and reports what the board sends out of the port behind it; it sends
nothing. check.sh runs it on both tap nodes (tap.sh: the client side at the board's port 0, the server side at port 1):

    listen.py client|server SECONDS

Reads from the environment (check.sh exports them from tap.sh): TAP_DEV, the tap; TAP_MAC_CLIENT and TAP_MAC_SERVER,
the board's MAC pair; MAC_KEY, the image's MAC key (64 hex digits); DEVICE, the image's device id.

Prints the frames by MAC pair (source>destination) and kind; per sync direction the syncs per second, their buckets
and how many of them came; per certificate its buckets, whether its tag holds under MAC_KEY, its DEVICE, whether its
CHAIN is the tag of the certificate before it, and whether its two logs are empty. The board's frames to this side
come from the other side's MAC. The last line is the verdict, "<side> side OK: ..." with exit status 0, or "<side>
side FAILED: ..." with 1: it fails when this side's syncs (client DIR 0x0000, server 0xffff) do not come, when a
certificate's tag, DEVICE or link does not hold, and on the client side when no certificate comes (one a second).
"""
import collections
import os
import select
import socket
import sys
import time

from ilstack import packet as P
from ilstack.links import format_mac, open_tap, parse_mac

ETH = 14                                                    # destination, source, LENGTH
DIRECTION = {"client": P.INBOUND, "server": P.OUTBOUND}


def kind(frame: bytes) -> tuple[str, object]:
    """What a frame carries: the kind of its packet and the packet, or why it holds none."""
    n = int.from_bytes(frame[12:14], "big")
    if not P.HEADER_SIZE <= n <= P.FRAME_DATA or len(frame) < ETH + n:
        return f"no packet (LENGTH {n:#06x}, {len(frame)} bytes)", None
    try:
        p = P.parse(bytes(frame[ETH:ETH + n]))
    except P.FormatError as e:
        return f"no packet ({e.reason})", None
    if isinstance(p, P.Sync):
        return f"sync dir={p.dir:#06x}", p
    if isinstance(p, P.Traffic):
        return f"traffic dir={p.id.dir:#06x}", p
    return ("certificate" if isinstance(p, P.Certificate) else "nonce"), p


def listen(fd: int, seconds: float, side: str, key: bytes, device: int, client: bytes,
           server: bytes) -> tuple[list[str], bool]:
    """Reads frames from `fd` for `seconds`: the report's lines and whether the side passed."""
    own, other = (client, server) if side == "client" else (server, client)
    kinds: collections.Counter = collections.Counter()
    syncs: dict[int, list] = {}                             # DIR -> [count, first bucket, last bucket, with a first slot]
    certs: list[str] = []
    bad: list[str] = []
    prev = None
    end = time.monotonic() + seconds
    while (left := end - time.monotonic()) > 0:
        if not select.select([fd], [], [], left)[0]:
            continue
        while True:
            try:
                frame = os.read(fd, 2048)
            except BlockingIOError:
                break
            what, p = kind(frame)
            kinds[(frame[6:12], frame[0:6], what)] += 1
            if (frame[6:12], frame[0:6]) != (other, own):
                continue                                    # not the board's frames to this side
            if isinstance(p, P.Sync):
                s = syncs.setdefault(p.dir, [0, p.bucket, p.bucket, 0])
                s[0] += 1
                s[1], s[2] = min(s[1], p.bucket), max(s[2], p.bucket)
                s[3] += p.first_slot != P.NO_SLOT
            elif isinstance(p, P.Certificate):
                tag = p.verify(key)
                linked = None if prev is None or p.bkt_start != prev.bkt_start + prev.bkt_num else p.chain == prev.auth_tag
                link = ("the first seen" if prev is None else
                        "not right after the one before: link not checked" if linked is None else
                        "linked to the one before" if linked else "NOT linked to the one before")
                empty = P.cert_digest([P.bkt_digest([])] * p.bkt_num)
                certs.append(f"  certificate for buckets {p.bkt_start}..{p.bkt_start + p.bkt_num - 1}: tag "
                             f"{'holds' if tag else 'DOES NOT HOLD'}, device {p.device:#x}"
                             f"{'' if p.device == device else ' (NOT the image DEVICE)'}, {link}, inward "
                             f"{'empty' if p.inward == empty else 'with packets'}, outward "
                             f"{'empty' if p.outward == empty else 'with packets'}")
                wrong = [w for w, b in (("tag", not tag), ("DEVICE", p.device != device), ("link", linked is False)) if b]
                if wrong:
                    bad.append(f"certificate for buckets {p.bkt_start}..: {', '.join(wrong)} does not hold")
                prev = p

    lines = [f"{socket.gethostname()} {os.environ.get('TAP_DEV', 'the tap')}, {side} side: "
             f"{sum(kinds.values())} frames in {seconds:g} s"]
    for (src, dst, what), n in sorted(kinds.items()):
        lines.append(f"  {n:7d}  {format_mac(src)}>{format_mac(dst)}  {what}")
    for d, (n, first, last, hit) in sorted(syncs.items()):
        lines.append(f"  syncs dir={d:#06x}: {n / seconds:.0f}/s, buckets {first}..{last}, {n} of {last - first + 1} "
                     f"seen, {hit} with a first slot")
    lines += certs
    want = DIRECTION[side]
    if want not in syncs:
        theirs = [(s, d, w) for (s, d, w) in kinds if w == f"sync dir={P.other(want):#06x}"]
        if theirs:
            s, d, _ = theirs[0]
            why = (f"the other side's syncs (dir={P.other(want):#06x}, {format_mac(s)}>{format_mac(d)}) and not this "
                   f"side's: the cabling is the other way round from the site file's (TAP_CLIENT_NODE, TAP_SERVER_NODE)")
        elif not kinds:
            why = f"silent, no frame in {seconds:g} s"
        else:
            why = f"no sync with dir={want:#06x} from {format_mac(other)}>{format_mac(own)}"
        bad.insert(0, why)
    if side == "client" and not certs:
        bad.append(f"no certificate in {seconds:g} s")
    if bad:
        lines.append(f"{side} side FAILED: " + "; ".join(bad))
    else:
        n = syncs[want][0]
        lines.append(f"{side} side OK: syncs dir={want:#06x} at {n / seconds:.0f}/s"
                     + (f", {len(certs)} certificates, every tag and link holds" if certs else ""))
    return lines, not bad


def main(argv: list[str]) -> int:
    if len(argv) != 2 or argv[0] not in DIRECTION:
        print("usage: listen.py client|server SECONDS", file=sys.stderr)
        return 1
    try:
        seconds = float(argv[1])
        tap, key = os.environ["TAP_DEV"], bytes.fromhex(os.environ["MAC_KEY"])
        device = int(os.environ["DEVICE"], 0)
        client, server = parse_mac(os.environ["TAP_MAC_CLIENT"]), parse_mac(os.environ["TAP_MAC_SERVER"])
    except KeyError as e:
        print(f"listen.py: {e.args[0]} is not set; check.sh exports it from tap.sh", file=sys.stderr)
        return 1
    except ValueError as e:
        print(f"listen.py: {e}; check.sh exports the settings from tap.sh", file=sys.stderr)
        return 1
    if len(key) != 32:
        print("listen.py: MAC_KEY is not 64 hex digits (tap.sh)", file=sys.stderr)
        return 1
    try:
        fd = open_tap(tap)
    except OSError as e:
        why = e.strerror or str(e)
        print(f"listen.py: {why if tap in why else f'{tap}: {why}'}", file=sys.stderr)
        return 1
    lines, ok = listen(fd, seconds, argv[0], key, device, client, server)
    print("\n".join(lines))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
