"""What the encrypted payloads carry: token ids, and nothing else.

A payload is a whole number of 4-byte little-endian token units, VerInf's
token serialization: the bytes its token-binding circuit encrypts and
hashes. There is no prefix, no metadata, no length: a zero-knowledge proof
has to explain every byte of a stream, so the stream is the prompt's or the
generation's token ids alone. Sampling parameters are the deployment's
(compute's flags), not the request's.

Where a message ends is read from its tokens, as the protocol requires
(completion markers are ordinary payload tokens, never header fields):

- A request (the prompt) is complete when the tokens received so far end
  with the chat template's generation-prompt suffix, at a packet boundary.
  The suffix also occurs mid-prompt in multi-turn history, so the frontend
  never lets a packet other than the last end right after an occurrence.
- A response (the generated tokens) is complete when its last token is one
  of the model's EOS ids or when it has `max_new_tokens` tokens, a
  deployment-wide limit frontend and compute agree on. EOS is an ordinary
  generated token and stays in the payload. A format may also name line
  ends (a base model's newline): one ends the response once the response
  has text, so leading newlines and whitespace do not. It stays in the
  payload too, as do the leading ones.
- With `packet_tokens` set, every response packet carries that many tokens,
  so a packet's length says nothing: the generation goes on past the first
  token that ends the response, to the end of the packet that token is in.
  The response is complete when it is a whole number of such packets and
  has an ending token (or `max_new_tokens` tokens, a whole number of
  packets too). The frontend cuts what the caller gets after the first
  ending token; what follows it stays in the payload.

The packet headers around the payload stay big-endian.
"""
from __future__ import annotations

from dataclasses import dataclass

UNIT = 4
MAX_TOKEN = (1 << 32) - 1


@dataclass
class Response:
    """What the frontend makes of a response."""
    tokens: list[int]
    finish_reason: str = "stop"                     # "stop" (ended on EOS) | "length"


def encode(tokens: list[int]) -> bytes:
    """Token ids as units, little-endian."""
    if any(not 0 <= t <= MAX_TOKEN for t in tokens):
        raise ValueError("token id out of range")
    return b"".join(t.to_bytes(UNIT, "little") for t in tokens)


def decode(units: bytes) -> list[int]:
    if len(units) % UNIT:
        raise ValueError("not a whole number of token units")
    return [int.from_bytes(units[i:i + UNIT], "little") for i in range(0, len(units), UNIT)]


def split(tokens: list[int], s_max: int, avoid: tuple[int, ...] = ()) -> list[list[int]]:
    """Tokens as packet payloads of at most `s_max` bytes each, the last one
    shorter; at least one payload. No payload but the last ends with
    `avoid`: such a boundary moves earlier until it does not."""
    n = s_max // UNIT
    if n <= 0:
        raise ValueError("s_max smaller than a token unit")
    out, start = [], 0
    while len(tokens) - start > n:
        end = start + n
        while avoid and _ends_with(tokens, end, avoid):
            end -= 1
            if end == start:
                raise ValueError("no packet boundary avoids the generation prompt")
        out.append(tokens[start:end])
        start = end
    out.append(tokens[start:])
    return out


def _ends_with(tokens: list[int], end: int, suffix: tuple[int, ...]) -> bool:
    return end >= len(suffix) and tuple(tokens[end - len(suffix):end]) == suffix


@dataclass(frozen=True)
class Format:
    """The completion rules of one deployment. The markers come from the
    model's tokenizer (see `tokenizers.Tokenizer.format`), on both sides."""
    suffix: tuple[int, ...]                         # the generation prompt: ends a request
    eos: frozenset[int]                             # end a response...
    max_new_tokens: int                             # ...or this many tokens do...
    line_end: frozenset[int] = frozenset()          # ...or one of these, once a token outside `blank` has come
    blank: frozenset[int] = frozenset()             # the tokens that are no text (whitespace); has the line ends
    packet_tokens: int = 0                          # every response packet has this many tokens; 0: as many as it needs

    def __post_init__(self):
        if not self.suffix or not self.eos or self.max_new_tokens < 1:
            raise ValueError("a format needs a suffix, EOS ids and max_new_tokens >= 1")
        if not self.line_end <= self.blank:
            raise ValueError("a line end is a blank token")
        if self.packet_tokens < 0 or (self.packet_tokens and self.max_new_tokens % self.packet_tokens):
            raise ValueError("max_new_tokens must be a whole number of packets of packet_tokens")

    def request_complete(self, tokens: list[int]) -> bool:
        return _ends_with(tokens, len(tokens), self.suffix)

    def response_complete(self, tokens: list[int]) -> bool:
        if len(tokens) > self.max_new_tokens:
            raise ValueError("response longer than max_new_tokens")
        if self.packet_tokens:
            return len(tokens) % self.packet_tokens == 0 and (
                len(tokens) == self.max_new_tokens or self.ended(self.cut(tokens)))
        return len(tokens) == self.max_new_tokens or self.ended(tokens)

    def ended(self, tokens: list[int]) -> bool:
        """Whether the last token ends the response: an EOS id, or a line
        end with text somewhere before it."""
        if not tokens:
            return False
        return tokens[-1] in self.eos or (tokens[-1] in self.line_end and any(t not in self.blank for t in tokens[:-1]))

    def cut(self, tokens: list[int]) -> list[int]:
        """`tokens` up to and including the first one that ends the
        response; all of them if none does."""
        text = False
        for i, t in enumerate(tokens):
            if t in self.eos or (text and t in self.line_end):
                return list(tokens[:i + 1])
            text = text or t not in self.blank
        return list(tokens)

    def finish(self, generated: list[int]) -> list[int]:
        """What an engine generated, cut after the first token that ends
        it and at max_new_tokens: the response as it goes on the wire.
        With `packet_tokens` the cut is at the end of that token's packet."""
        out = self.cut(generated[:self.max_new_tokens])
        if self.packet_tokens and self.ended(out):
            out = list(generated[:-(-len(out) // self.packet_tokens) * self.packet_tokens])
        return out

    def finish_reason(self, tokens: list[int]) -> str:
        return "stop" if self.ended(tokens) else "length"

    def request_payloads(self, tokens: list[int], s_max: int) -> list[bytes]:
        if not self.request_complete(tokens):
            raise ValueError("the prompt must end with the generation prompt")
        return [encode(c) for c in split(tokens, s_max, self.suffix)]

    def response_payloads(self, tokens: list[int], s_max: int) -> list[bytes]:
        if not self.response_complete(tokens):
            raise ValueError("a response ends with an EOS id, a line end after text, or at max_new_tokens"
                             + (", in full packets" if self.packet_tokens else ""))
        if self.packet_tokens * UNIT > s_max:
            raise ValueError("packet_tokens tokens do not fit a packet")
        return [encode(c) for c in split(tokens, self.packet_tokens * UNIT or s_max)]
