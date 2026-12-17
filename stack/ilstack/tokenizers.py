"""Tokenizers: text and chat messages to token ids, and back. Standard
components. The frontend tokenizes; both frontend and compute take the
payload format's completion markers from the same tokenizer (`format`): the
generation-prompt suffix that ends a request and the EOS ids that end a
response, so no token id is typed in by hand.

A base model's tokenizer has no chat template. Its chats go out as plain
text (`plain_prompt`: `Question:` and `Answer:` lines, `Answer:` left open
as the generation prompt), and since such a model seldom emits EOS, a
response also ends at its first newline after text: the answer is one
line, and newlines and whitespace ahead of it do not end it. All of these
are generated tokens and stay in the payload; the format names the newline
(`line_end`) and the whitespace tokens (`blank`).
"""
from __future__ import annotations

import logging

from .messages import Format

log = logging.getLogger(__name__)

_PROBE = [{"role": "user", "content": "hi"}]
_PLAIN = {"system": "", "user": "Question: ", "assistant": "Answer: "}


def plain_prompt(messages: list[dict], add_generation_prompt: bool = True) -> str:
    """A chat as plain text for a model without a chat template: a system
    message as it is, each turn on a line of its own."""
    lines = []
    for m in messages:
        if m["role"] not in _PLAIN:
            raise ValueError(f"no plain prompt for role {m['role']!r}")
        lines.append(f"{_PLAIN[m['role']]}{m['content'].strip()}\n")
    return "".join(lines) + ("Answer:" if add_generation_prompt else "")


class Tokenizer:
    def encode(self, text: str) -> list[int]:
        raise NotImplementedError

    def decode(self, tokens: list[int]) -> str:
        """Text of token ids, special tokens (EOS) left out."""
        raise NotImplementedError

    def chat(self, messages: list[dict], add_generation_prompt: bool = True) -> list[int]:
        """Token ids of a chat prompt, generation prompt included unless told otherwise."""
        raise NotImplementedError

    def eos_ids(self) -> frozenset[int]:
        raise NotImplementedError

    def vocab_size(self) -> int:
        """How many token ids there are, from 0."""
        raise NotImplementedError

    def line_end_ids(self) -> frozenset[int]:
        """The tokens that end a response once it has text; none with a chat template."""
        return frozenset()

    def blank_ids(self) -> frozenset[int]:
        """The tokens that are no text, the line ends among them."""
        return frozenset()

    def generation_suffix(self) -> tuple[int, ...]:
        """The tokens the chat template appends for the generation prompt:
        the template with it, less the template without it."""
        with_, without = self.chat(_PROBE, True), self.chat(_PROBE, False)
        if len(with_) <= len(without) or with_[:len(without)] != without:
            raise ValueError("the chat template's generation prompt is not a plain suffix")
        return tuple(with_[len(without):])

    def format(self, max_new_tokens: int, packet_tokens: int = 0) -> Format:
        return Format(self.generation_suffix(), self.eos_ids(), max_new_tokens, self.line_end_ids(), self.blank_ids(),
                      packet_tokens)


class MockTokenizer(Tokenizer):
    """One token per UTF-8 byte, offset so that 0 stays unused; EOS is the
    id after the bytes."""
    EOS = 257

    def encode(self, text: str) -> list[int]:
        return [b + 1 for b in text.encode()]

    def decode(self, tokens: list[int]) -> str:
        return bytes(t - 1 for t in tokens if 1 <= t <= 256).decode(errors="replace")

    def chat(self, messages: list[dict], add_generation_prompt: bool = True) -> list[int]:
        return self.encode("".join(f"<{m['role']}>{m['content']}" for m in messages)
                           + ("<assistant>" if add_generation_prompt else ""))

    def eos_ids(self) -> frozenset[int]:
        return frozenset({self.EOS})

    def vocab_size(self) -> int:
        return self.EOS + 1


class HfTokenizer(Tokenizer):
    def __init__(self, name: str):
        self.tok, eos = _load(name)
        self._eos = frozenset(eos)
        self.plain = not getattr(self.tok, "chat_template", None)
        self._line_end = self._blank = frozenset()
        if self.plain:
            self._line_end = frozenset({self._newline_id()})
            self._blank = frozenset(i for i in range(len(self.tok)) if not self.tok.decode([i]).strip())
            log.info("%s has no chat template: plain Question:/Answer: prompts, a newline (token %d) after text "
                     "ends a response, %d whitespace tokens are no text", name, *self._line_end, len(self._blank))

    def _newline_id(self) -> int:
        ids = _ids(self.tok("\n", add_special_tokens=False))   # Llama-2: a prefix space, then the newline
        if not ids or self.tok.decode(ids[-1:]) != "\n":
            raise ValueError("no chat template and no newline token to end a response on")
        return ids[-1]

    def encode(self, text: str) -> list[int]:
        return _ids(self.tok(text, add_special_tokens=True))

    def decode(self, tokens: list[int]) -> str:
        text = self.tok.decode(tokens, skip_special_tokens=True)
        return text.strip() if self.plain else text  # a plain answer is its line: the whitespace around it is no text

    def chat(self, messages: list[dict], add_generation_prompt: bool = True) -> list[int]:
        if self.plain:
            return self.encode(plain_prompt(messages, add_generation_prompt))
        return _ids(self.tok.apply_chat_template(messages, add_generation_prompt=add_generation_prompt, tokenize=True))

    def eos_ids(self) -> frozenset[int]:
        return self._eos

    def vocab_size(self) -> int:
        return len(self.tok)

    def line_end_ids(self) -> frozenset[int]:
        return self._line_end

    def blank_ids(self) -> frozenset[int]:
        return self._blank


def _load(name: str):
    """The HuggingFace tokenizer and the model's EOS ids."""
    from transformers import AutoTokenizer, GenerationConfig
    tok = AutoTokenizer.from_pretrained(name)
    eos = {tok.eos_token_id} - {None}
    try:                                             # Qwen2.5-Instruct: <|im_end|> here, <|endoftext|> as well
        g = GenerationConfig.from_pretrained(name).eos_token_id
        eos |= set(g if isinstance(g, list) else [g]) - {None}
    except OSError:                                  # no generation_config.json
        pass
    return tok, eos


def _ids(encoded) -> list[int]:
    """transformers returns a list or a BatchEncoding depending on the version."""
    if isinstance(encoded, dict) or hasattr(encoded, "keys"):
        return list(encoded["input_ids"])
    return list(encoded)
