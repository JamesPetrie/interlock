"""The export of a challenged exchange, for the ZK prover.

A step on the prover's side, and local: it reads the frontend's log, which
holds each pair's key material, so it is a command and never an endpoint.
It needs no master secret. Given a challenged position,
a bucket and a slot in the output direction, it finds the response packet
there the way an opening does and follows the REFERENCEs back to the root
(`find`): the earlier packets of the same response, then the request's
packets from its last to its first. That gives two lists, the response's
packets up to the challenged one and the request's packets. The pair's key
material is the log's under the request's KEY_COMMIT (`Log.key_material`).

The prover takes one token stream and one ciphertext per direction, each
from its first byte, and charges every token of the response stream. Only
the challenged packet is to be charged, so there is one entry per proof
(`entries`):

- the challenged packet is the first of its response: one entry, the request
  and that packet;
- it is a later packet: two entries with the same request, one with the
  response up to and including the challenged packet and one with the
  response before it. The verifier charges the difference of the two
  proofs' U (`zkp.difference`).

An entry is one JSON object, named after VerInf's token-binding vectors
where they have a name:

    bucket, slot            the challenged position
    proof                   which proof the entry is for: "challenged", the response up to and including
                            the challenged packet, or "before", the response before that packet
    ids_in, ids_out         the packet IDs (DIR ‖ BUCKET ‖ SLOT, hex) of the request and of the response
                            packets the entry covers, in stream order
    tokens_in, tokens_out   the two streams' token ids
    key_material           key ‖ iv_in ‖ iv_out, hex; `key`, `iv_in`, `iv_out` give the parts
    H2                      KEY_COMMIT, hex
    ct_in, ct_out           the two streams' ciphertext: their packets' payloads as logged, joined, hex
    H1_in, H1_out           the SHA-256 of each stream's ciphertext, hex (for a stream of one packet,
                            that packet's pld_digest)

The key material is the one pair's. The master secret is in no entry.

An empty slot has no packet and nothing to export. What follows the
challenged packet in its response is not part of its chain and is left out.
A chain that does not end in a request under one key whose material the log
holds is refused with the reason (`ExportError`), never cut to fit.

The entry holds key material: `write_entry` makes a file only its owner can
read.
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass

from . import messages as M, packet as P
from .crypto import commit, crypt, split
from .log import Log


class ExportError(Exception):
    """An exchange that is not exported; the message says why."""


class Unopenable(ExportError):
    """A packet of the chain that cannot be opened: not in the log, or in a bucket no certificate covers."""


@dataclass
class Exchange:
    """A challenged response packet with its reference chain back to the root."""
    bucket: int
    slot: int
    response: list[P.Traffic]       # the response's packets, from its first to the challenged one
    request: list[P.Traffic]        # the request's packets, from its first to its last


def find(log: Log, bucket: int, slot: int) -> Exchange | None:
    """The packet in slot `slot` of bucket `bucket`'s output with its
    chain; None when the slot is empty."""
    if slot < 0:
        raise ExportError(f"no slot {slot}")
    if not any(c.covers(bucket) for c in log.certificates):
        raise Unopenable(f"no certificate covers bucket {bucket}")
    hit = next((p for p in map(P.parse, log.bucket(P.OUTBOUND, bucket)) if p.id.slot == slot), None)
    if hit is None:
        return None
    response, request = [hit], []
    pkt = hit
    while True:                                     # back along the REFERENCEs, to the packet that references itself
        if pkt.reference == P.NO_REFERENCE:
            raise ExportError(f"the packet in bucket {pkt.id.bucket} slot {pkt.id.slot} references nothing: a tunnel "
                              f"packet, which no proof covers")
        if pkt.reference == pkt.id:
            if pkt.id.dir == P.OUTBOUND:
                raise ExportError(f"the response packet in bucket {pkt.id.bucket} slot {pkt.id.slot} references no request")
            break
        if not P.reference_ok(pkt.reference, pkt.id):
            raise ExportError(f"the packet in bucket {pkt.id.bucket} slot {pkt.id.slot} references a later one")
        if pkt.id.dir == P.INBOUND and pkt.reference.dir != P.INBOUND:
            raise ExportError("the request continues an earlier exchange")
        raw = log.get(pkt.reference)
        if raw is None:
            raise Unopenable(f"the {'request' if pkt.reference.dir == P.INBOUND else 'response'} packet in bucket "
                             f"{pkt.reference.bucket} slot {pkt.reference.slot} is not in the log")
        if not any(c.covers(pkt.reference.bucket) for c in log.certificates):
            raise Unopenable(f"no certificate covers bucket {pkt.reference.bucket}")
        pkt = P.parse(raw)
        (request if pkt.id.dir == P.INBOUND else response).insert(0, pkt)
    return Exchange(bucket, slot, response, request)


def entries(log: Log, exchange: Exchange) -> list[dict]:
    """The entries the proofs of `exchange` are made from: one for a first
    packet; for a later one, the entry with the challenged packet and the
    entry before it."""
    request, response = exchange.request, exchange.response
    key_commit = request[0].key_commit
    if any(p.key_commit != key_commit for p in request):
        raise ExportError("the request's packets carry different KEY_COMMITs")
    material = log.key_material(key_commit)         # this pair's key material
    if material is None:
        raise ExportError("the log has no key material for the request's KEY_COMMIT")
    if commit(material) != key_commit:
        raise ExportError("the log's key material does not give the request's KEY_COMMIT")
    key, iv_in, iv_out = split(material)

    def stream(direction: int, packets: list[P.Traffic]) -> tuple[bytes, list[int]]:
        """A direction's ciphertext from its first byte, and its tokens."""
        ct = b"".join(p.payload for p in packets)
        try:
            return ct, M.decode(crypt(material, direction, 0, ct))
        except ValueError as e:
            raise ExportError(f"a payload is {e}")

    ct_in, tokens_in = stream(P.INBOUND, request)

    def entry(proof: str, covered: list[P.Traffic]) -> dict:
        ct_out, tokens_out = stream(P.OUTBOUND, covered)
        return {"bucket": exchange.bucket, "slot": exchange.slot, "proof": proof,
                "ids_in": [_hex_id(p.id) for p in request], "ids_out": [_hex_id(p.id) for p in covered],
                "tokens_in": tokens_in, "tokens_out": tokens_out,
                "key_material": material.hex(), "key": key.hex(), "iv_in": iv_in.hex(), "iv_out": iv_out.hex(),
                "H2": key_commit.hex(), "ct_in": ct_in.hex(), "ct_out": ct_out.hex(),
                "H1_in": hashlib.sha256(ct_in).hexdigest(), "H1_out": hashlib.sha256(ct_out).hexdigest()}

    out = [entry("challenged", response)]
    if len(response) > 1:
        out.append(entry("before", response[:-1]))
    return out


def export_entries(log: Log, bucket: int, slot: int) -> list[dict] | None:
    """The entries for the response packet in slot `slot` of bucket
    `bucket`'s output (see `entries`); None when the slot is empty."""
    exchange = find(log, bucket, slot)
    return None if exchange is None else entries(log, exchange)


def write_entry(path: str, entry: dict) -> None:
    """The entry as JSON at `path`, readable by its owner only from the
    first byte on: written under a private name, then moved into place."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=".entry-")     # mode 0600
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(entry, f)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def _hex_id(id: P.Id) -> str:
    return id.pack().to_bytes(8, "big").hex()
