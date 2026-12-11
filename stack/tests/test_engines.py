"""The engine link: an engine on another machine behind `serve`, used through `RemoteEngine`."""
import argparse
import asyncio
import json
import sys
import types

import pytest
from harness import EOS, FORMAT, Stack, answer, prompt, run

from ilstack import cli, messages as M
from ilstack.engines import Engine, LinkRefused, MockEngine, RemoteEngine, VllmEngine, _frame, _read_frame, _tag, serve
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
