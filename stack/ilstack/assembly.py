"""Reassembling messages from received packets, and decrypting them.

A message's packets are linked by reference: the first references something
outside the message, each later one its predecessor. Where a message ends
only its key holder knows, from the decrypted tokens (the completion rules
in `messages`), so this stage sits with the keys: the first packet of a
message is decrypted to learn the key (through a callback: by KEY_COMMIT on
compute, by the referenced request on the frontend), each later packet
continues the keystream where the previous one stopped, and after each
packet the `complete` callback says whether the tokens so far are the whole
message.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from . import crypto, messages, packet as P


@dataclass
class Message:
    tokens: list[int]           # the plaintext
    key: bytes
    key_commit: bytes
    first: P.Id
    last: P.Id
    reference: P.Id             # what the first packet references
    ids: list[P.Id] = field(default_factory=list)       # every packet's, first to last


@dataclass
class _Partial:
    key: bytes
    key_commit: bytes
    first: P.Id
    reference: P.Id
    tokens: list[int]
    ids: list[P.Id] = field(default_factory=list)


@dataclass
class AssemblyStats:
    messages: int = 0
    unknown_key: int = 0
    malformed: int = 0
    expired: int = 0


class Assembler:
    def __init__(self, direction: int, key_for: Callable[[P.Traffic], bytes | None],
                 complete: Callable[[list[int]], bool], max_open: int = 1024):
        """`direction` is the direction of the packets fed in; `key_for`
        gives the key of a message from its first packet, or None;
        `complete` whether the tokens received so far end the message (it
        raises ValueError for tokens no message can start with)."""
        self.direction = direction
        self.key_for = key_for
        self.complete = complete
        self.max_open = max_open
        self.stats = AssemblyStats()
        self._open: dict[P.Id, _Partial] = {}         # last packet ID -> the message it continues

    def feed(self, pkt: P.Traffic) -> Message | None:
        """A complete message, if this packet finished one."""
        partial = None
        if pkt.reference.dir == self.direction and pkt.reference != pkt.id:
            partial = self._open.pop(pkt.reference, None)
        if partial is None:
            key = self.key_for(pkt)
            if key is None:
                self.stats.unknown_key += 1
                return None
            partial = _Partial(key, pkt.key_commit, pkt.id, pkt.reference, [])
        try:
            plain = crypto.crypt(partial.key, self.direction, len(partial.tokens) * messages.UNIT, pkt.payload)
            partial.tokens += messages.decode(plain)
            done = self.complete(partial.tokens)
        except ValueError:
            self.stats.malformed += 1
            return None
        partial.ids.append(pkt.id)
        if done:
            self.stats.messages += 1
            return Message(partial.tokens, partial.key, partial.key_commit, partial.first, pkt.id, partial.reference,
                           partial.ids)
        self._open[pkt.id] = partial
        if len(self._open) > self.max_open:                      # the oldest unfinished message gives way
            self._open.pop(next(iter(self._open)))
            self.stats.expired += 1
        return None


def encrypt(key: bytes, direction: int, payloads: list[bytes]) -> list[bytes]:
    """A message's plaintext payloads (`messages.Format.*_payloads`),
    encrypted, ready for the dispatcher."""
    out, off = [], 0
    for p in payloads:
        out.append(crypto.crypt(key, direction, off, p))
        off += len(p)
    return out
