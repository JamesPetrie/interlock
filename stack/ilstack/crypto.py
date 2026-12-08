"""Keys and the payload cipher: the only code that touches keys.

One key per request/response pair (protocol spec decision 1). The pair's
"key" is 40 bytes of key material, laid out as in VerInf's token-binding
circuit (prover/ref/token_recorder.py):

    key (16) ‖ iv_in (12) ‖ iv_out (12)

The frontend derives it from the master secret it shares with compute and a
counter (HKDF-Expand, SHA-256), and commits to it in every packet of the
request: KEY_COMMIT = H2 = SHA-256 of all 40 bytes. Compute recognises the
key by its commitment, deriving keys for the counters ahead of the last one
it matched. Nothing about keys crosses the wire. Both nodes count from 0 on
every start, so a master secret serves one session: the frontend refuses
one that has served a session already (`cli.claim_master`).

The cipher is AES-128 in the counter layout of GCM, without the tag, over a
fixed 4-byte token unit (spec decision 3). Each direction of a pair has its
own IV: iv_in for the request (INBOUND), iv_out for the response (OUTBOUND),
so a request and its response never share keystream. Keystream block j of a
message is AES(key, iv_dir ‖ BE32(2 + j)) (GCM's J0 = IV ‖ 1, its first
ciphertext block inc32(J0)), so the ciphertext equals AES-GCM's without the
tag. Byte i of a message's plaintext meets byte i of its keystream, so one
token's ciphertext can be addressed without decrypting the rest, and a later
packet of the same message continues where the previous one stopped. CTR
authenticates nothing: the ciphertext's integrity is the certificate's job,
and what it decrypts to is checked by the message format.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDFExpand

from . import packet as P

MASTER_SIZE = 32
AES_KEY_SIZE = 16
IV_SIZE = 12
KEY_MATERIAL_SIZE = AES_KEY_SIZE + 2 * IV_SIZE   # 40: key ‖ iv_in ‖ iv_out
BLOCK = 16
CTR_START = 2                                    # counter of a message's first block: inc32(J0), J0 = IV ‖ 1
MAX_BLOCKS = 2**32 - CTR_START                   # the 32-bit counter must not wrap (GCM's own limit)
MAX_MESSAGE = MAX_BLOCKS * BLOCK                 # bytes per direction of a pair, ~64 GiB
_INFO = b"interlock pair key v2"
_FINGERPRINT = b"interlock master fingerprint v1\0"


def fingerprint(master: bytes) -> str:
    """The master secret's fingerprint, hex: SHA-256 over a label of its
    own and the secret. It names a master secret without giving it away
    (the frontend's `master.used` mark)."""
    if len(master) != MASTER_SIZE:
        raise ValueError("master secret must be 32 bytes")
    return hashlib.sha256(_FINGERPRINT + master).hexdigest()


def _expand(master: bytes, info: bytes) -> bytes:
    return HKDFExpand(hashes.SHA256(), KEY_MATERIAL_SIZE, info).derive(master)


def split(material: bytes) -> tuple[bytes, bytes, bytes]:
    """(key, iv_in, iv_out) of a pair's key material."""
    if len(material) != KEY_MATERIAL_SIZE:
        raise ValueError(f"key material must be {KEY_MATERIAL_SIZE} bytes")
    key, iv_in, iv_out = (material[:AES_KEY_SIZE], material[AES_KEY_SIZE:AES_KEY_SIZE + IV_SIZE],
                          material[AES_KEY_SIZE + IV_SIZE:])
    if iv_in == iv_out:
        raise ValueError("iv_in and iv_out must differ")
    return key, iv_in, iv_out


def derive_key(master: bytes, counter: int) -> bytes:
    """The key material of pair `counter`."""
    if len(master) != MASTER_SIZE:
        raise ValueError("master secret must be 32 bytes")
    if counter < 0:
        raise ValueError("counter must be non-negative")
    material = _expand(master, _INFO + counter.to_bytes(8, "big"))
    split(material)                              # equal IVs (2^-96) would share keystream across directions
    return material


def commit(material: bytes) -> bytes:
    """KEY_COMMIT (H2): the hash of all 40 bytes of key material."""
    if len(material) != KEY_MATERIAL_SIZE:
        raise ValueError(f"key material must be {KEY_MATERIAL_SIZE} bytes")
    return hashlib.sha256(material).digest()


def crypt(material: bytes, direction: int, offset: int, data: bytes) -> bytes:
    """Encrypt or decrypt `data` sitting at byte `offset` of a message in
    `direction` (the operation is its own inverse)."""
    key, iv_in, iv_out = split(material)
    if direction == P.INBOUND:
        iv = iv_in
    elif direction == P.OUTBOUND:
        iv = iv_out
    else:
        raise ValueError(f"unknown direction {direction:#x}")
    if offset < 0:
        raise ValueError("offset must be non-negative")
    if offset + len(data) > MAX_MESSAGE:
        # cryptography's CTR carries into all 128 bits, GCM's inc32 wraps the low 32: they part here
        raise ValueError("message beyond 2^32 - 2 blocks")
    block, skip = divmod(offset, BLOCK)
    counter = iv + (CTR_START + block).to_bytes(4, "big")
    enc = Cipher(algorithms.AES(key), modes.CTR(counter)).encryptor()
    return (enc.update(bytes(skip) + data) + enc.finalize())[skip:]


@dataclass(frozen=True)
class Pair:
    """One request/response pair's key."""
    counter: int
    key: bytes                  # the 40 bytes of key material

    @property
    def commit(self) -> bytes:
        return commit(self.key)


class PairKeys:
    """The key table of one node.

    The frontend calls `new_pair()` per request. Compute calls `lookup()`
    with the KEY_COMMIT from a request header; it derives keys up to
    `lookahead` counters beyond the highest one matched so far, so requests
    may arrive out of order and a request lost on the way leaves a gap that
    costs nothing.
    """

    def __init__(self, master: bytes, next_counter: int = 0, lookahead: int = 256):
        if len(master) != MASTER_SIZE:
            raise ValueError("master secret must be 32 bytes")
        self._master = master
        self._next = next_counter
        self._lookahead = lookahead
        self._by_commit: dict[bytes, Pair] = {}
        self._derived_to = next_counter          # counters in [low, _derived_to) are in the table
        self._low = next_counter

    def new_pair(self) -> Pair:
        pair = Pair(self._next, derive_key(self._master, self._next))
        self._next += 1
        return pair

    def pair(self, counter: int) -> Pair:
        return Pair(counter, derive_key(self._master, counter))

    def lookup(self, key_commit: bytes) -> Pair | None:
        self._extend(self._low + self._lookahead)
        pair = self._by_commit.get(key_commit)
        if pair is None:
            return None
        if pair.counter >= self._low:
            self._low = pair.counter + 1            # nothing older than the newest match stays in view
            self._extend(self._low + self._lookahead)
            self._prune()
        return pair

    def _extend(self, upto: int) -> None:
        for c in range(self._derived_to, upto):
            pair = Pair(c, derive_key(self._master, c))
            self._by_commit[pair.commit] = pair
        self._derived_to = max(self._derived_to, upto)

    def _prune(self) -> None:
        floor = self._low - self._lookahead
        for k in [k for k, p in self._by_commit.items() if p.counter < floor]:
            del self._by_commit[k]
