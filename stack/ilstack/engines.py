"""Inference engines: token ids in, generated token ids out.

Sampling is the deployment's, fixed when the engine is made (compute's
`--temperature`, `--top-p`, `--seed`, `--max-new-tokens`); nothing about it
travels with a request. It is greedy unless set otherwise: the setting a
proof explains. An engine stops on the format's EOS ids or at its
`max_new_tokens`, and an EOS it stopped on is part of what it returns. With
the format's `packet_tokens` set it goes on past the EOS, at least to the
end of the response packet the EOS is in.
`MockEngine` for tests and dry runs; `VllmEngine` wraps vLLM's asynchronous
engine, fed with token ids directly, since tokenization happens on the
frontend; `LlamaCppEngine` is llama.cpp's server, for a model in a GGUF
file. `RemoteEngine` is any of them on another machine, behind
`serve` there: for a compute node that has to sit at the interlock while
the model runs elsewhere.

The engine link is one TCP connection of frames, each a 4-byte big-endian
length and a body. It opens with both sides proving they hold the link's
key (`engine.key`): compute sends a nonce; the engine answers with its
format, a nonce of its own and HMAC-SHA-256(key, "engine" ‖ compute's
nonce), as JSON; compute answers HMAC(key, "client" ‖ the engine's nonce).
Then requests, `id(8) ‖ token units`, and responses in any order,
`id(8) ‖ 0 ‖ token units`, or `id(8) ‖ 1 ‖ the error's text`. The link
carries token ids in the clear and does not encrypt: it belongs inside a
tunnel that does.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import itertools
import json
import logging
import secrets
import urllib.parse
import uuid

from . import messages as M
from .messages import Format

log = logging.getLogger(__name__)
MAX_FRAME = 1 << 26


class Engine:
    async def generate(self, tokens: list[int]) -> list[int]:
        raise NotImplementedError


class MockEngine(Engine):
    """Answers with the prompt's tokens before the generation prompt,
    reversed, then EOS, capped at max_new_tokens. With the format's
    `packet_tokens` it goes on after the EOS with the same answer over
    again, up to max_new_tokens. `delay`: seconds it takes for each packet
    of the answer as compute sends it (`Format.finish`), or for each answer
    without `packet_tokens`, so that concurrency is observable and a test
    can have an engine's pace under load. `spread` (with `packet_tokens`):
    the answer's EOS comes in its first, second or third packet (fewer when
    max_new_tokens has fewer) in about `SPREAD`'s shares, chosen by a hash of
    the prompt, so a prompt sent again gets the same answer; before the EOS
    the reversed body without the tokens that end a response, over again
    as needed. A prompt whose reversed body starts with an EOS (a chat
    format's end-of-turn) would otherwise always get a one-token answer."""

    SPREAD = (65, 28, 7)                # in a hundred: answers of one, two and three packets

    def __init__(self, fmt: Format, delay: float = 0.0, spread: bool = False):
        if spread and not fmt.packet_tokens:
            raise ValueError("spread needs the format's packet_tokens")
        self.fmt = fmt
        self.delay = delay
        self.spread = spread
        self.calls = 0

    def _spread(self, body: list[int]) -> list[int]:
        """The answer before its EOS, as `spread` has it."""
        P, fmt = self.fmt.packet_tokens, self.fmt
        h = int.from_bytes(hashlib.sha256(" ".join(map(str, body)).encode()).digest()[:8], "big")
        share, k = h % 100, 1
        while k < len(self.SPREAD) and share >= sum(self.SPREAD[:k]):
            k += 1
        k = min(k, fmt.max_new_tokens // P)
        text = [t for t in body[::-1] if t not in fmt.eos and t not in fmt.line_end] or [max(fmt.eos) + 1]
        n = (k - 1) * P + (h >> 8) % P                       # the EOS at index n: in packet k
        return list(itertools.islice(itertools.cycle(text), n))

    async def generate(self, tokens: list[int]) -> list[int]:
        self.calls += 1
        body = tokens[:-len(self.fmt.suffix)] if self.fmt.request_complete(tokens) else tokens
        out = (self._spread(body) if self.spread else body[::-1]) + [min(self.fmt.eos)]
        if self.fmt.packet_tokens:
            out = list(itertools.islice(itertools.cycle(out), self.fmt.max_new_tokens))
        out = out[:self.fmt.max_new_tokens]
        if self.delay:
            packets = len(self.fmt.finish(out)) // self.fmt.packet_tokens if self.fmt.packet_tokens else 1
            await asyncio.sleep(self.delay * packets)
        return out


class VllmEngine(Engine):
    def __init__(self, model: str, fmt: Format, tensor_parallel_size: int = 1, temperature: float = 0.0,
                 top_p: float = 1.0, seed: int | None = None, **engine_kwargs):
        from vllm import AsyncEngineArgs, SamplingParams
        from vllm.engine.async_llm_engine import AsyncLLMEngine
        self.engine = AsyncLLMEngine.from_engine_args(
            AsyncEngineArgs(model=model, tensor_parallel_size=tensor_parallel_size, **engine_kwargs))
        self.fmt = fmt
        # stop on exactly the format's EOS ids (vLLM stops on the tokenizer's EOS and these); the stop
        # token stays in CompletionOutput.token_ids (only stop *strings* are trimmed, and only from the text).
        # With packet_tokens no token stops vLLM: generate() ends the generation at the end of the EOS's packet
        stops = {"ignore_eos": True} if fmt.packet_tokens else {"stop_token_ids": sorted(fmt.eos)}
        self.sampling = SamplingParams(max_tokens=fmt.max_new_tokens, temperature=temperature, top_p=top_p,
                                       seed=seed, **stops)

    async def generate(self, tokens: list[int]) -> list[int]:
        request_id, ids = uuid.uuid4().hex, None
        async for out in self.engine.generate({"prompt_token_ids": tokens}, self.sampling, request_id=request_id):
            if not out.outputs:
                continue
            ids = list(out.outputs[0].token_ids)     # cumulative
            # a line end after text is no stop_token_id (leading ones do not stop), and with packet_tokens
            # nothing is: the format's rule, checked as the tokens come, ends the generation
            if (self.fmt.line_end or self.fmt.packet_tokens) and self.fmt.response_complete(self.fmt.finish(ids)):
                await self.engine.abort(request_id)
                break
        if ids is None:
            raise RuntimeError("engine produced no output")
        return ids


class LlamaCppEngine(Engine):
    """llama.cpp's `llama-server` at `url`, started on its own with the GGUF
    file (the form the proof reads the model from), fed with token ids
    through its `/completion` endpoint. Greedy unless set otherwise.
    llama.cpp stops on its own end-of-generation tokens and cannot be told
    to go on past one, so a generation it stopped before the format ends it
    (with `packet_tokens` set, or on a token that is no EOS of the format)
    goes on in another request: the prompt and all generated so far. With
    `packet_tokens` a request asks for no more than the rest of the current
    packet. The first request of a response evaluates its whole prompt;
    with `cache_prompt` the requests that go on take up the state the
    server kept for the response (its slot's cache): only the tokens it has
    not evaluated yet, as one generation without the stops would have them.
    They name that slot (`id_slot`), so that another response's request
    whose prompt begins the same is not given it in their place; the
    server is to be started with `-sps 0` and more slots than responses at
    once, so that it does not hand such a slot to a new response either.
    Without `cache_prompt` they evaluate the prompt and all generated so
    far again, in any slot."""

    FIELDS = ["tokens", "stop_type", "truncated", "id_slot"]

    def __init__(self, url: str, fmt: Format, temperature: float = 0.0, top_p: float = 1.0, seed: int | None = None,
                 cache_prompt: bool = True):
        u = urllib.parse.urlsplit(url)
        if u.scheme != "http" or not u.hostname:
            raise ValueError(f"llama-server address {url!r}: http://host:port")
        self.host, self.port, self.fmt, self.cache_prompt = u.hostname, u.port or 80, fmt, cache_prompt
        greedy = temperature <= 0                          # top-k 1 last: llama.cpp's greedy sampler
        self.sampling = {"samplers": ["top_k"], "top_k": 1} if greedy else {
            "samplers": ["temperature", "top_p"], "temperature": temperature, "top_p": top_p}
        if seed is not None:
            self.sampling["seed"] = seed

    async def _http(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
        reader, writer = await asyncio.open_connection(self.host, self.port)
        try:                                               # a cancelled request closes the connection: the server drops it
            data = b"" if body is None else json.dumps(body).encode()
            writer.write(f"{method} {path} HTTP/1.1\r\nHost: {self.host}:{self.port}\r\nContent-Type: application/json"
                         f"\r\nContent-Length: {len(data)}\r\nConnection: close\r\n\r\n".encode() + data)
            await writer.drain()
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
            fields = dict(h.lower().split(":", 1) for h in head[1:] if ":" in h)
            n = fields.get("content-length")
            payload = await (reader.readexactly(int(n)) if n is not None else reader.read())
        finally:
            writer.close()
        return int(head[0].split()[1]), json.loads(payload or b"{}")

    async def ready(self, every: float = 2.0) -> None:
        """Wait until llama-server has loaded its model (`/health` is 200), then log what it serves."""
        waited = 0.0
        while True:
            try:
                status, _ = await self._http("GET", "/health")
                if status == 200:
                    break
            except (OSError, asyncio.IncompleteReadError, ValueError):
                pass
            if waited % 60 < every:
                log.info("engine: llama-server at %s:%d not ready yet (%.0f s)", self.host, self.port, waited)
            await asyncio.sleep(every)
            waited += every
        _, props = await self._http("GET", "/props")
        log.info("engine: llama-server %s, %s slots, %s tokens of context each, %s", props.get("model_path"),
                 props.get("total_slots"), props.get("default_generation_settings", {}).get("n_ctx"),
                 props.get("build_info"))

    async def generate(self, tokens: list[int]) -> list[int]:
        ids: list[int] = []
        slot = None                                        # where the server keeps this response's state
        while (want := self._wanted(ids)) > 0:
            body = dict(self.sampling, prompt=tokens + ids, n_predict=want, return_tokens=True, stream=False,
                        cache_prompt=self.cache_prompt and bool(ids), response_fields=self.FIELDS)
            if body["cache_prompt"] and slot is not None:
                body["id_slot"] = slot
            status, out = await self._http("POST", "/completion", body)
            if status != 200:
                raise RuntimeError(f"llama-server: {status} {out.get('error', {}).get('message', out)}")
            if out["truncated"]:
                raise RuntimeError(f"llama-server: the context is full after {len(tokens) + len(ids)} tokens")
            if out["stop_type"] not in ("eos", "limit") or not out["tokens"]:
                raise RuntimeError(f"llama-server stopped with {out['stop_type']!r} after {len(out['tokens'])} tokens")
            slot = out.get("id_slot") if isinstance(out.get("id_slot"), int) else None
            ids += out["tokens"][:want]
        return ids

    def _wanted(self, ids: list[int]) -> int:
        """How many more tokens the next request asks for: to the response's
        end where the format ends it, to the end of that token's packet with
        `packet_tokens`; before its end, to the end of the current packet
        with `packet_tokens`, otherwise to max_new_tokens."""
        cut = self.fmt.cut(ids[:self.fmt.max_new_tokens])
        p, left = self.fmt.packet_tokens, self.fmt.max_new_tokens - len(ids)
        if self.fmt.ended(cut):
            return -(-len(cut) // p) * p - len(ids) if p else 0
        return min(p - len(ids) % p, left) if p else left


# --- the engine link ---------------------------------------------------------

class LinkRefused(Exception):
    """The far side does not hold the link's key, or its format is not ours."""


def _frame(body: bytes) -> bytes:
    return len(body).to_bytes(4, "big") + body


async def _read_frame(reader: asyncio.StreamReader) -> bytes:
    n = int.from_bytes(await reader.readexactly(4), "big")
    if n > MAX_FRAME:
        raise ValueError(f"a frame of {n} bytes")
    return await reader.readexactly(n)


def _tag(key: bytes, role: bytes, nonce: bytes) -> bytes:
    return hmac.new(key, role + nonce, hashlib.sha256).digest()


def _describe(fmt: Format) -> dict:
    """The format as the link's two ends compare it. `packet_tokens` is in
    it only when set, so an end without it greets as it always did."""
    d = {"suffix": list(fmt.suffix), "eos": sorted(fmt.eos), "max_new_tokens": fmt.max_new_tokens,
         "line_end": sorted(fmt.line_end), "blank": sorted(fmt.blank)}
    return dict(d, packet_tokens=fmt.packet_tokens) if fmt.packet_tokens else d


_BROKEN = (asyncio.IncompleteReadError, ConnectionError, ValueError, KeyError, IndexError, TypeError)


async def serve(engine: Engine, fmt: Format, key: bytes, host: str, port: int) -> asyncio.Server:
    """`engine` for `RemoteEngine`s elsewhere: a listener on host:port that
    answers every request of a connection that proved it holds `key`, as
    many at a time as arrive. A connection that goes away takes its
    unfinished requests with it."""

    async def answer(writer: asyncio.StreamWriter, turn: asyncio.Lock, id: bytes, tokens: list[int]) -> None:
        try:
            body = b"\x00" + M.encode(await engine.generate(tokens))
        except Exception as e:
            log.warning("engine: a request of %d tokens failed: %s", len(tokens), e)
            body = b"\x01" + str(e).encode()
        async with turn:
            writer.write(_frame(id + body))
            await writer.drain()

    async def connection(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer, jobs, turn = writer.get_extra_info("peername"), set(), asyncio.Lock()
        try:
            nonce = secrets.token_bytes(16)
            hello = dict(_describe(fmt), nonce=nonce.hex(), tag=_tag(key, b"engine", await _read_frame(reader)).hex())
            writer.write(_frame(json.dumps(hello).encode()))
            if not hmac.compare_digest(await _read_frame(reader), _tag(key, b"client", nonce)):
                log.warning("engine link: %s does not hold the key, refused", peer)
                return
            log.info("engine link: compute connected from %s", peer)
            while True:
                body = await _read_frame(reader)
                if len(body) < 8:
                    raise ValueError("a request without an id")
                job = asyncio.create_task(answer(writer, turn, body[:8], M.decode(body[8:])))
                jobs.add(job)
                job.add_done_callback(jobs.discard)
        except _BROKEN as e:
            log.info("engine link: %s gone (%s)", peer, e or type(e).__name__)
        finally:
            for job in jobs:
                job.cancel()
            writer.close()

    return await asyncio.start_server(connection, host, port)


class RemoteEngine(Engine):
    """The engine behind `serve` at `address`. The link opens with the
    first request, and again after a break; a far side without the key or
    with another format is refused (`LinkRefused`): both ends must cut a
    response alike. A request that outlives `timeout` or the link raises,
    which compute logs, and the frontend asks again."""

    def __init__(self, address: tuple[str, int], fmt: Format, key: bytes, timeout: float = 60.0,
                 connect_timeout: float = 10.0):
        self.address, self.fmt, self.key = address, fmt, key
        self.timeout, self.connect_timeout = timeout, connect_timeout
        self._writer: asyncio.StreamWriter | None = None
        self._reader: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._ids = itertools.count()
        self._opening = asyncio.Lock()

    async def connect(self) -> None:
        """Open the link, unless it is open."""
        async with self._opening:
            if self._writer is None:
                reader, writer = await asyncio.wait_for(asyncio.open_connection(*self.address), self.connect_timeout)
                try:
                    await asyncio.wait_for(self._greet(reader, writer), self.connect_timeout)
                except BaseException:
                    writer.close()
                    raise
                self._writer = writer
                self._reader = asyncio.create_task(self._responses(reader, writer))

    async def _greet(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        where, nonce = "the engine at %s:%d" % self.address, secrets.token_bytes(16)
        writer.write(_frame(nonce))
        try:
            hello = json.loads(await _read_frame(reader))
            tag = bytes.fromhex(hello["tag"])
            theirs = {k: hello[k] for k in _describe(self.fmt) if k != "packet_tokens"}
            if self.fmt.packet_tokens or hello.get("packet_tokens"):     # set on either end: compared
                theirs["packet_tokens"] = hello.get("packet_tokens", 0)
            reply = _tag(self.key, b"client", bytes.fromhex(hello["nonce"]))
        except _BROKEN as e:
            raise ConnectionError(f"{where} did not greet: {e or type(e).__name__}") from None
        if not hmac.compare_digest(tag, _tag(self.key, b"engine", nonce)):
            raise LinkRefused(f"{where} does not hold the link's key (engine.key)")
        if theirs != _describe(self.fmt):
            raise LinkRefused(f"{where} has another format: {theirs}, here {_describe(self.fmt)}")
        writer.write(_frame(reply))

    async def _responses(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        why = "closed"
        try:
            while True:
                body = await _read_frame(reader)
                waiter = self._pending.pop(int.from_bytes(body[:8], "big"), None)
                if waiter is None or waiter.done():             # timed out here in the meantime
                    continue
                if body[8]:
                    waiter.set_exception(RuntimeError("engine: " + body[9:].decode(errors="replace")))
                else:
                    waiter.set_result(M.decode(body[9:]))
        except _BROKEN as e:
            why = str(e) or type(e).__name__
        finally:                                                # in one step: the next request opens a new link
            self._writer = None
            writer.close()
            for waiter in self._pending.values():
                if not waiter.done():
                    waiter.set_exception(ConnectionError(f"the engine link broke: {why}"))
            self._pending.clear()

    async def generate(self, tokens: list[int]) -> list[int]:
        await self.connect()
        id, waiter = next(self._ids), asyncio.get_running_loop().create_future()
        self._pending[id] = waiter
        try:
            self._writer.write(_frame(id.to_bytes(8, "big") + M.encode(tokens)))
            return await asyncio.wait_for(waiter, self.timeout)
        finally:
            self._pending.pop(id, None)

    async def close(self) -> None:
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except asyncio.CancelledError:
                pass
