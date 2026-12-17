"""The engine link: an engine on another machine behind `serve`, used through `RemoteEngine`."""
import argparse
import asyncio
import json
import sys
import threading
import types

import pytest
from harness import EOS, FORMAT, Stack, answer, prompt, run

from ilstack import cli, messages as M
from ilstack.engines import (Engine, LinkRefused, LlamaCppEngine, MockEngine, RemoteEngine, VllmEngine, _frame,
                             _read_frame, _tag, serve)
from ilstack.tokenizers import MockTokenizer

KEY = b"e" * 32


def port_of(server):
    return server.sockets[0].getsockname()[1]


class Link:
    """A served engine and a RemoteEngine connected to it."""

    def __init__(self, engine=None, key=KEY, fmt=FORMAT, **remote):
        self.engine, self.key, self.fmt, self.remote_args = engine or MockEngine(FORMAT), key, fmt, remote

    async def __aenter__(self):
        self.server = await serve(self.engine, FORMAT, KEY, "127.0.0.1", 0)
        self.remote = RemoteEngine(("127.0.0.1", port_of(self.server)), self.fmt, self.key, **self.remote_args)
        return self

    async def __aexit__(self, *exc):
        await self.remote.close()
        self.server.close()
        await self.server.wait_closed()


class Slow(Engine):
    """Answers [n] to a prompt [n] after n hundredths of a second; counts what it was cancelled in."""

    def __init__(self):
        self.cancelled = 0

    async def generate(self, tokens):
        try:
            await asyncio.sleep(tokens[0] / 100)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        if tokens[0] == 13:
            raise RuntimeError("out of memory")
        return tokens


def test_requests_are_answered_through_the_link():
    async def main():
        async with Link() as l:
            assert await l.remote.generate(prompt([1, 2, 3])) == [3, 2, 1, EOS]
            long = list(range(1000, 30000))                              # far more than one read
            assert await l.remote.generate(prompt(long)) == answer(long)
            assert l.engine.calls == 2
    run(main())


def test_concurrent_requests_come_back_in_any_order_each_to_its_caller():
    async def main():
        async with Link(Slow()) as l:
            done = []

            async def ask(n):
                out = await l.remote.generate([n])
                done.append(n)
                return out
            assert await asyncio.gather(*(ask(n) for n in (9, 1, 5, 3))) == [[9], [1], [5], [3]]
            assert done == [1, 3, 5, 9]                                  # one link, no request waiting for another
    run(main())


def test_an_engine_error_fails_that_request_only():
    async def main():
        async with Link(Slow()) as l:
            ok, failed = await asyncio.gather(l.remote.generate([2]), l.remote.generate([13]), return_exceptions=True)
            assert ok == [2]
            assert isinstance(failed, RuntimeError) and "out of memory" in str(failed)
            assert await l.remote.generate([1]) == [1]
    run(main())


def test_a_request_past_the_timeout_fails_and_the_link_stays():
    async def main():
        async with Link(Slow(), timeout=0.05) as l:
            with pytest.raises(asyncio.TimeoutError):
                await l.remote.generate([20])
            assert await l.remote.generate([1]) == [1]
            await asyncio.sleep(0.25)                                    # the late answer arrives and is dropped
            assert await l.remote.generate([2]) == [2]
    run(main())


def test_compute_without_the_key_is_refused_by_the_engine():
    async def main():
        async with Link() as l:                                          # by hand: a client that does not check the engine
            reader, writer = await asyncio.open_connection("127.0.0.1", port_of(l.server))
            writer.write(_frame(b"n" * 16))
            hello = json.loads(await _read_frame(reader))
            writer.write(_frame(_tag(b"x" * 32, b"client", bytes.fromhex(hello["nonce"])))   # one write: what the
                         + _frame((0).to_bytes(8, "big") + M.encode(prompt([1, 2, 3]))))  # server leaves unread is
            assert await reader.read() == b""                            # in its buffer, not the socket's (that would
                                                                         # reset); closed, the request unanswered
            assert l.engine.calls == 0
            writer.close()
    run(main())


def test_an_engine_without_the_key_is_refused_by_compute():
    async def main():
        async with Link(key=b"x" * 32) as l:
            with pytest.raises(LinkRefused, match="key"):
                await l.remote.generate(prompt([1]))
            assert l.engine.calls == 0
    run(main())


def test_an_engine_with_another_format_is_refused():
    async def main():
        async with Link(fmt=MockTokenizer().format(FORMAT.max_new_tokens - 1)) as l:
            with pytest.raises(LinkRefused, match="format"):
                await l.remote.connect()
    run(main())


def test_a_broken_link_fails_what_was_in_flight_and_the_next_request_reconnects():
    async def main():
        slow = Slow()
        async with Link(slow) as l:
            waiting = asyncio.create_task(l.remote.generate([50]))
            await asyncio.sleep(0.05)
            l.remote._writer.transport.abort()                           # the tunnel under the link goes away
            with pytest.raises(ConnectionError):
                await waiting
            assert await l.remote.generate([1]) == [1]                   # a new link, by itself
            await asyncio.sleep(0.05)
            assert slow.cancelled == 1                                   # the engine dropped the request with its link
    run(main())


def test_no_engine_listening_fails_the_request():
    async def main():
        server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
        port = port_of(server)
        server.close()
        await server.wait_closed()
        with pytest.raises(OSError):
            await RemoteEngine(("127.0.0.1", port), FORMAT, KEY).generate(prompt([1]))
    run(main())


def test_the_stack_answers_with_a_remote_engine():
    async def main():
        async with Link() as l, Stack(engine=l.remote) as s:
            resp = await s.fe.complete(prompt([1, 2, 3, 4]))
            assert resp == M.Response([4, 3, 2, 1, EOS], "stop")
            results = await asyncio.gather(*(s.fe.complete(prompt([i] * 5)) for i in range(1, 9)))
            assert [r.tokens for r in results] == [[i] * 5 + [EOS] for i in range(1, 9)]
            assert s.co.stats.errors == 0 and s.fe.stats.certificates_mismatched == 0
    run(main())


def test_packet_tokens_is_part_of_the_format_both_ends_compare():
    async def main():
        packed = MockTokenizer().format(FORMAT.max_new_tokens, packet_tokens=64)
        async with Link(fmt=packed) as l:                                # set on compute's end only
            with pytest.raises(LinkRefused, match="format"):
                await l.remote.connect()
        server = await serve(MockEngine(packed), packed, KEY, "127.0.0.1", 0)
        try:
            with pytest.raises(LinkRefused, match="format"):             # set on the engine's end only
                await RemoteEngine(("127.0.0.1", port_of(server)), FORMAT, KEY).connect()
            remote = RemoteEngine(("127.0.0.1", port_of(server)), packed, KEY)
            out = await remote.generate(prompt([1, 2, 3]))               # the mock goes on past its EOS, to the max
            assert out == ([3, 2, 1, EOS] * packed.max_new_tokens)[:packed.max_new_tokens]
            await remote.close()
        finally:
            server.close()
            await server.wait_closed()
    run(main())


def test_the_vllm_engine_ends_a_generation_where_the_format_does():
    class Out:
        def __init__(self, ids):
            self.outputs = [type("O", (), {"token_ids": ids})()]

    class Fake:                                         # vLLM's AsyncLLMEngine: cumulative outputs, one token a step
        aborted = None

        def __init__(self, stream):
            self.stream = stream

        async def generate(self, prompt, sampling, request_id):
            for n in range(1, len(self.stream) + 1):
                yield Out(self.stream[:n])

        async def abort(self, request_id):
            self.aborted = request_id

    def generate(fmt, stream):
        e = VllmEngine.__new__(VllmEngine)
        e.engine, e.fmt, e.sampling = Fake(stream), fmt, None
        return asyncio.run(e.generate([1, 90])), e.engine.aborted

    plain = M.Format((90,), frozenset({99}), 8, frozenset({10}), frozenset({10, 11}))
    out, aborted = generate(plain, [10, 11, 5, 6, 10, 7, 7])
    assert out == [10, 11, 5, 6, 10] and aborted                # the leading line end did not end it
    out, aborted = generate(plain, [10, 5, 99])                 # vLLM stopped on EOS by itself
    assert out == [10, 5, 99] and aborted
    out, aborted = generate(M.Format((90,), frozenset({99}), 8), [10, 5, 10, 7])
    assert out == [10, 5, 10, 7] and not aborted                # no line ends: vLLM's own stops only
    packed = M.Format((90,), frozenset({99}), 12, packet_tokens=4)
    out, aborted = generate(packed, [5, 99, 6, 7, 8, 9])        # past the EOS, to the end of its packet
    assert out == [5, 99, 6, 7] and aborted
    out, aborted = generate(packed, [5, 6, 7, 8, 9, 99, 4, 99, 2, 1])
    assert out == [5, 6, 7, 8, 9, 99, 4, 99] and aborted        # an EOS in the second packet: both packets full


def test_the_vllm_engine_is_greedy_by_default(monkeypatch):
    """What reaches vLLM's SamplingParams when no sampling flag is given:
    temperature 0, which vLLM takes as greedy; a flag still overrides it."""
    made = []
    vllm = types.ModuleType("vllm")
    vllm.AsyncEngineArgs = dict
    vllm.SamplingParams = lambda **kw: made.append(kw) or kw
    engine = types.ModuleType("vllm.engine.async_llm_engine")
    engine.AsyncLLMEngine = types.SimpleNamespace(from_engine_args=lambda args: args)
    for name, module in (("vllm", vllm), ("vllm.engine", types.ModuleType("vllm.engine")),
                         ("vllm.engine.async_llm_engine", engine)):
        monkeypatch.setitem(sys.modules, name, module)
    p = argparse.ArgumentParser()
    cli._add_engine(p, ["mock", "vllm"])
    for flags, temperature in (([], 0.0), (["--temperature", "0.7"], 0.7)):
        a = p.parse_args(["--engine", "vllm", *flags])
        cli._engine(a, FORMAT)
        assert (made[-1]["temperature"], made[-1]["top_p"], made[-1]["seed"]) == (temperature, 1.0, None)
    VllmEngine("model", FORMAT)
    assert made[-1]["temperature"] == 0.0


def test_the_vllm_engine_takes_engine_arguments_from_the_command_line(monkeypatch):
    """--engine-arg KEY=VALUE, repeatable: each reaches vLLM's AsyncEngineArgs, the value as JSON reads it and
    otherwise the string; none given, the engine arguments are the flags' alone. A key with a flag of its own, or
    given twice, is refused."""
    vllm = types.ModuleType("vllm")
    vllm.AsyncEngineArgs = dict
    vllm.SamplingParams = lambda **kw: kw
    engine = types.ModuleType("vllm.engine.async_llm_engine")
    engine.AsyncLLMEngine = types.SimpleNamespace(from_engine_args=lambda args: args)
    for name, module in (("vllm", vllm), ("vllm.engine", types.ModuleType("vllm.engine")),
                         ("vllm.engine.async_llm_engine", engine)):
        monkeypatch.setitem(sys.modules, name, module)
    p = argparse.ArgumentParser()
    cli._add_engine(p, ["mock", "vllm"])
    plain = cli._engine(p.parse_args(["--engine", "vllm", "--model", "m"]), FORMAT).engine
    assert plain == {"model": "m", "tensor_parallel_size": 1, "gpu_memory_utilization": 0.5}
    a = p.parse_args(["--engine", "vllm", "--model", "m", "--tensor-parallel", "8", "--gpu-mem", "0.9",
                      "--engine-arg", "max_model_len=8192", "--engine-arg=language_model_only=true",
                      "--engine-arg", "tokenizer_mode=auto", "--engine-arg", "limit_mm_per_prompt={\"image\": 0}"])
    assert cli._engine(a, FORMAT).engine == dict(plain, tensor_parallel_size=8, gpu_memory_utilization=0.9,
                                                 max_model_len=8192, language_model_only=True, tokenizer_mode="auto",
                                                 limit_mm_per_prompt={"image": 0})
    for given, refusal in ((["gpu_memory_utilization=0.9"], "--engine-arg gpu_memory_utilization: set by --gpu-mem"),
                           (["seed=1"], "--engine-arg seed: the sampling's, set by --seed"),
                           (["max_model_len=1", "max_model_len=2"], "--engine-arg max_model_len: given twice")):
        a = p.parse_args(["--engine", "vllm", *[f"--engine-arg={g}" for g in given]])
        with pytest.raises(SystemExit, match=refusal):
            cli._engine(a, FORMAT)
    for bad in ("max_model_len", "=1", "max-model-len=1"):
        with pytest.raises(SystemExit):                                   # argparse's usage error
            p.parse_args(["--engine-arg", bad])
    # --gpu-mem vllm: no share given, vLLM's own setting; anything else that is no number is refused
    own = cli._engine(p.parse_args(["--engine", "vllm", "--model", "m", "--gpu-mem", "vllm"]), FORMAT).engine
    assert own == {"model": "m", "tensor_parallel_size": 1}
    with pytest.raises(SystemExit):
        p.parse_args(["--gpu-mem", "default"])


def test_the_mock_engine_takes_a_tokenizers_format_and_an_engines_pace(monkeypatch):
    """Test aids of --engine mock: --mock-tokenizer, the completion markers of those tokenizer files in place of the
    mock tokenizer's (and compute's --model names them behind a remote engine); --mock-delay, seconds for each packet
    of the answer as compute sends it, or for each answer without packets."""
    from test_messages import _HfStub
    from ilstack import tokenizers as T
    monkeypatch.setattr(T, "_load", lambda name: (_HfStub("a template"), {2}))
    slept = []

    async def sleep(s):
        slept.append(s)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    p = argparse.ArgumentParser()
    cli._add_engine(p, ["mock", "vllm", "remote"])
    mine = MockTokenizer().format(8, 4)
    a = p.parse_args(["--engine", "mock", "--max-new-tokens", "8", "--packet-tokens", "4"])
    assert cli._engine_format(a) == mine and cli._engine(a, mine).delay == 0.0      # the defaults: as before
    hf = ["--max-new-tokens", "12", "--packet-tokens", "4"]
    a = p.parse_args(["--engine", "mock", "--mock-tokenizer", "tok", "--mock-delay", "2.5", *hf])
    fmt = cli._engine_format(a)
    assert list(fmt.suffix) == [b + 3 for b in b"<assistant>"] and fmt.eos == {2} and fmt.packet_tokens == 4
    assert cli._engine_format(p.parse_args(["--engine", "remote", "--model", "tok", *hf])) == fmt
    eng = cli._engine(a, fmt)
    body = [1, 5, 6, 7, 8, 9]
    out = asyncio.run(eng.generate(body + list(fmt.suffix)))       # the body reversed and EOS: 7 tokens, 2 packets
    assert fmt.cut(fmt.finish(out)) == body[::-1] + [2] and slept == [5.0]
    asyncio.run(eng.generate([5] + list(fmt.suffix)))               # 2 tokens: one packet
    asyncio.run(eng.generate(list(range(3, 30)) + list(fmt.suffix)))  # past max_new_tokens: its 3 packets
    assert slept == [5.0, 2.5, 7.5]
    plain = MockEngine(MockTokenizer().format(8), delay=1.5)        # no packets: per answer
    asyncio.run(plain.generate(MockTokenizer().encode("abcdefghij<assistant>")))
    assert slept[-1] == 1.5


def test_the_mock_engines_spread_gives_answers_of_one_two_and_three_packets(monkeypatch):
    """--mock-spread, a test aid: under a chat format whose prompt ends with an end-of-turn (the reversed body starts
    with EOS), answers whose EOS comes in their first, second or third packet, about 65/28/7 in a hundred, by a hash
    of the prompt: the same prompt, the same answer; nothing before the EOS ends the response; the pace per packet."""
    slept = []

    async def sleep(s):
        slept.append(s)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    tok = MockTokenizer()
    fmt = tok.format(12, 4)
    p = argparse.ArgumentParser()
    cli._add_engine(p, ["mock"])
    a = p.parse_args(["--engine", "mock", "--max-new-tokens", "12", "--packet-tokens", "4", "--mock-delay", "2",
                      "--mock-spread"])
    eng = cli._engine(a, fmt)
    assert eng.spread and not cli._engine(p.parse_args(["--engine", "mock"]), fmt).spread
    eos = min(fmt.eos)
    counts = {1: 0, 2: 0, 3: 0}
    for i in range(2000):
        prompt = [eos] + tok.encode(f"q{i}\nx") + list(fmt.suffix)    # the body ends... reversed, it starts with EOS
        out = asyncio.run(eng.generate(prompt))
        assert out == asyncio.run(eng.generate(prompt)) and len(out) == 12
        resp = fmt.finish(out)
        k = len(resp) // 4
        counts[k] += 1
        cut = fmt.cut(resp)
        assert cut[-1] == eos and (k - 1) * 4 < len(cut) <= k * 4 and fmt.response_complete(resp)
        assert all(t not in fmt.eos and t not in fmt.line_end for t in cut[:-1])
        assert slept[-1] == 2 * k
    assert 1200 < counts[1] < 1400 and 460 < counts[2] < 660 and 80 < counts[3] < 200, counts
    two = MockEngine(tok.format(8, 4), spread=True)                  # two packets at most: the third's share in two
    assert {len(two.fmt.finish(asyncio.run(two.generate([eos, 70, 71] + [i] + list(fmt.suffix))))) // 4
            for i in range(3, 200)} == {1, 2}
    with pytest.raises(ValueError):
        MockEngine(tok.format(8), spread=True)


class FakeLlamaServer:
    """llama-server's /completion as the engine uses it: the model's greedy tokens after a prompt of PROMPT tokens are
    `stream`, it stops on its own end-of-generation ids `eog` (kept in what it returns) or at n_predict, and names the
    slot it ran in (`slot`, None: not named); /health is 503 for the first `loading` calls."""
    PROMPT = [1, 90]

    def __init__(self, stream, eog, loading=0, reply=None, slot=3):
        self.stream, self.eog, self.loading, self.reply, self.bodies = stream, set(eog), loading, reply, []
        self.slot = {} if slot is None else {"id_slot": slot}

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.http, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.server.wait_closed()

    @property
    def url(self):
        return f"http://127.0.0.1:{port_of(self.server)}"

    async def http(self, reader, writer):
        head = (await reader.readuntil(b"\r\n\r\n")).decode().split("\r\n")
        n = int(next(h.split(":")[1] for h in head if h.lower().startswith("content-length")))
        method, path = head[0].split()[:2]
        status, out = self.answer(method, path, json.loads(await reader.readexactly(n)) if n else None)
        data = json.dumps(out).encode()
        writer.write(f"HTTP/1.1 {status} X\r\nContent-Length: {len(data)}\r\n\r\n".encode() + data)
        await writer.drain()
        writer.close()

    def answer(self, method, path, body):
        if path == "/health":
            self.loading -= 1
            return (503, {"error": {"message": "Loading model"}}) if self.loading >= 0 else (200, {"status": "ok"})
        if path == "/props":
            return 200, {"model_path": "m.gguf", "total_slots": 4, "default_generation_settings": {"n_ctx": 4096}}
        self.bodies.append(body)
        if self.reply:
            return self.reply
        start = len(body["prompt"]) - len(self.PROMPT)
        assert body["prompt"] == self.PROMPT + self.stream[:start]          # the prompt and all generated so far
        out = []
        for t in self.stream[start:start + body["n_predict"]]:
            out.append(t)
            if t in self.eog:
                return 200, {"tokens": out, "stop_type": "eos", "truncated": False, **self.slot}
        return 200, {"tokens": out, "stop_type": "limit", "truncated": False, **self.slot}


def llamacpp_generate(fmt, stream, eog, slot=3, **engine):
    """The engine's response from a FakeLlamaServer, the n_predict of each request, and the requests."""
    async def main():
        async with FakeLlamaServer(stream, eog, slot=slot) as s:
            out = await LlamaCppEngine(s.url, fmt, **engine).generate(FakeLlamaServer.PROMPT)
            return out, [b["n_predict"] for b in s.bodies], s.bodies
    return asyncio.run(asyncio.wait_for(main(), 10))


def test_the_llamacpp_engine_goes_on_where_llama_cpp_stops_before_the_format_ends():
    """llama.cpp stops on its own end-of-generation ids and cannot go on past one: the engine asks again, with the
    prompt and what came so far, until the response is complete as the format has it."""
    def generate(fmt, stream, eog):
        out, asked, bodies = llamacpp_generate(fmt, stream, eog)
        return out, asked, bodies[0]

    plain = M.Format((90,), frozenset({99}), 8)
    out, asked, body = generate(plain, [5, 99, 6, 7], {99})
    assert out == [5, 99] and asked == [8]                                 # an EOS both stop on: one request
    assert body["samplers"] == ["top_k"] and body["top_k"] == 1            # llama.cpp's greedy sampler
    assert body["cache_prompt"] is False and body["return_tokens"] is True and body["stream"] is False
    assert generate(plain, list(range(10, 20)), {99})[:2] == ([10, 11, 12, 13, 14, 15, 16, 17], [8])
    out, asked, _ = generate(plain, [5, 98, 6, 99, 7], {98, 99})           # llama.cpp's 98 is no EOS of the format
    assert out == [5, 98, 6, 99] and asked == [8, 6]
    out, asked, _ = generate(M.Format((90,), frozenset({97, 99}), 8), [5, 97, 6, 99], {99})
    assert plain.finish(out) == out and asked == [8]                       # 97 does not stop llama.cpp...
    assert M.Format((90,), frozenset({97, 99}), 8).finish(out) == [5, 97]  # ...compute cuts there
    packed = M.Format((90,), frozenset({99}), 12, packet_tokens=4)
    out, asked, _ = generate(packed, [5, 99, 99, 6, 8, 9], {99})           # past the EOS, to the end of its packet
    assert out == [5, 99, 99, 6] and asked == [4, 2, 1]
    out, asked, _ = generate(packed, [5, 6, 7, 99, 1, 2], {99})            # the EOS ends a packet: done
    assert out == [5, 6, 7, 99] and asked == [4]
    out, asked, _ = generate(packed, list(range(10, 22)), {99})            # no EOS: a request a packet
    assert out == list(range(10, 22)) and asked == [4, 4, 4]


def test_the_llamacpp_engine_asks_a_server_that_does_not_stop_once_a_packet():
    """A llama-server that does not stop on an end-of-generation id gives each packet in one request, and nothing past
    the packet the response ends in."""
    packed = M.Format((90,), frozenset({99}), 12, packet_tokens=4)
    out, asked, _ = llamacpp_generate(packed, [5, 99, 7, 99, 1, 2, 3, 4, 5, 6, 7, 8], set())
    assert out == [5, 99, 7, 99] and asked == [4]
    out, asked, _ = llamacpp_generate(packed, [1, 2, 3, 4, 5, 99, 6, 7, 8, 9, 10, 11], set())
    assert out == [1, 2, 3, 4, 5, 99, 6, 7] and asked == [4, 4]
    out, asked, _ = llamacpp_generate(packed, list(range(10, 22)), set())
    assert out == list(range(10, 22)) and asked == [4, 4, 4]
    plain = M.Format((90,), frozenset({99}), 8)                            # without packets: one request, as before
    out, asked, _ = llamacpp_generate(plain, [5, 6, 99, 7, 8, 9, 10, 11], set())
    assert out == [5, 6, 99, 7, 8, 9, 10, 11] and plain.finish(out) == [5, 6, 99] and asked == [8]


def test_the_llamacpp_engine_takes_up_the_servers_cache_in_the_requests_that_go_on():
    """The first request of a response evaluates its whole prompt; the requests that go on ask llama-server for its
    cache (`cache_prompt`) in the slot the server named, unless the engine is told not to."""
    packed = M.Format((90,), frozenset({99}), 12, packet_tokens=4)
    for engine, cached, slots in (({}, [False, True, True], [None, 3, 3]),
                                  ({"cache_prompt": False}, [False, False, False], [None, None, None])):
        out, _, bodies = llamacpp_generate(packed, [5, 99, 99, 6, 8, 9], {99}, **engine)
        assert out == [5, 99, 99, 6] and [b["cache_prompt"] for b in bodies] == cached
        assert [b.get("id_slot") for b in bodies] == slots
    out, _, bodies = llamacpp_generate(packed, [5, 99, 99, 6, 8, 9], {99}, slot=None)   # a server naming no slot
    assert out == [5, 99, 99, 6] and [b.get("id_slot") for b in bodies] == [None, None, None]


def test_the_llamacpp_engine_fails_a_request_llama_cpp_refuses_or_cuts():
    async def fails(reply, match):
        async with FakeLlamaServer([], {99}, reply=reply) as s:
            with pytest.raises(RuntimeError, match=match):
                await LlamaCppEngine(s.url, FORMAT).generate(prompt([1]))

    async def main():
        await fails((400, {"error": {"message": "invalid token"}}), "400 invalid token")
        await fails((200, {"tokens": [5], "stop_type": "limit", "truncated": True}), "context is full")
        await fails((200, {"tokens": [], "stop_type": "none", "truncated": False}), "stopped with 'none'")
    run(main())


def test_the_llamacpp_engine_takes_its_flags_and_waits_for_the_model():
    """The llamacpp engine's flags reach it; `ready` waits for llama-server's /health."""
    async def main():
        async with FakeLlamaServer([], {99}, loading=2) as s:
            p = argparse.ArgumentParser()
            cli._add_engine(p, ["mock", "vllm", "llamacpp"])
            a = p.parse_args(["--engine", "llamacpp", "--engine-url", s.url, "--temperature", "0.5", "--seed", "3"])
            e = cli._engine(a, FORMAT)
            assert (e.host, e.port) == ("127.0.0.1", port_of(s.server))
            assert e.sampling == {"samplers": ["temperature", "top_p"], "temperature": 0.5, "top_p": 1.0, "seed": 3}
            await e.ready(every=0.01)
            assert s.loading < 0
    run(main())
    with pytest.raises(ValueError):
        LlamaCppEngine("127.0.0.1:8080", FORMAT)


@pytest.mark.parametrize("cmd,starts", [("compute", "_dispatcher"), ("engine", "serve")])
def test_a_node_with_the_llamacpp_engine_starts_once_the_model_is_loaded(cmd, starts, tmp_path, monkeypatch):
    """`compute --engine llamacpp` waits for llama-server's /health before its dispatcher starts, `engine --engine
    llamacpp` before it listens for compute."""
    from ilstack import engines

    class Started(Exception):
        pass

    seen = []
    loaded = threading.Event()

    def start(*args, **kwargs):
        seen.append(server.loading)                                        # the /health calls left: < 0, it said 200
        raise Started

    async def fake():
        async with FakeLlamaServer([], {99}, loading=3) as s:
            box.update(s=s, loop=asyncio.get_running_loop(), stop=asyncio.Event())
            loaded.set()
            await box["stop"].wait()

    box = {}
    thread = threading.Thread(target=asyncio.run, args=(fake(),), daemon=True)
    thread.start()
    assert loaded.wait(10)
    server = box["s"]
    try:
        cli.main(["keygen", str(tmp_path)])
        ready = LlamaCppEngine.ready
        monkeypatch.setattr(LlamaCppEngine, "ready", lambda self, every=2.0: ready(self, 0.01))
        monkeypatch.setattr(cli, "_engine_format", lambda a: FORMAT)
        monkeypatch.setattr(cli if cmd == "compute" else engines, starts, start)
        where = ["--interlock", "127.0.0.1:9"] if cmd == "compute" else ["--listen", "127.0.0.1:0"]
        with pytest.raises(Started):
            cli.main([cmd, "--keys", str(tmp_path), *where, "--engine", "llamacpp", "--engine-url", server.url])
        assert seen == [-1]                                                # three times 503, then 200, then the start
    finally:
        box["loop"].call_soon_threadsafe(box["stop"].set)
        thread.join(10)
