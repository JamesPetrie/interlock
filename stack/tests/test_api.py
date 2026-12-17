import httpx
from harness import MAC, Stack, run, stream_of

from ilstack.engines import Engine

from ilstack import packet as P
from ilstack.api import create_app
from ilstack.tokenizers import MockTokenizer
from ilstack.verifier import NotOpened, Opening, Verifier

PARAMS = P.Params(num_slot=8, bkt_num=10, bucket_ms=10)
AUTH = {"Authorization": "Bearer k1"}


def test_api_end_to_end():
    async def main():
        async with Stack(PARAMS) as s:
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"})
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                assert (await c.get("/health")).json()["status"] == "ok"
                assert (await c.get("/v1/models")).status_code == 401
                assert (await c.get("/v1/models", headers={"Authorization": "Bearer nope"})).status_code == 401
                r = await c.get("/v1/models", headers=AUTH)
                assert r.status_code == 200 and r.json()["data"][0]["id"] == "mock-model"
                r = await c.post("/v1/chat/completions", headers=AUTH,
                                 json={"messages": [{"role": "user", "content": "abc"}], "max_tokens": 4})
                body = r.json()
                assert r.status_code == 200, body
                # the mock answers "<user>abc" reversed, then EOS; max_tokens cuts it
                assert body["choices"][0]["message"]["content"] == "cba>" and body["choices"][0]["finish_reason"] == "length"
                assert body["usage"]["completion_tokens"] == 4 and body["model"] == "mock-model"
                r = await c.post("/v1/chat/completions", headers=AUTH,                   # sampling fields are accepted, ignored
                                 json={"messages": [{"role": "user", "content": "abc"}], "temperature": 0.1, "seed": 3, "stop": "x"})
                assert r.status_code == 200 and r.json()["choices"][0] == {
                    "index": 0, "message": {"role": "assistant", "content": "cba>resu<"}, "finish_reason": "stop"}
                r = await c.post("/v1/completions", headers=AUTH, json={"prompt": "hello<assistant>", "max_tokens": 10})
                assert r.status_code == 200 and r.json()["choices"][0]["text"] == "olleh"
                assert r.json()["choices"][0]["finish_reason"] == "stop" and r.json()["usage"]["completion_tokens"] == 6   # EOS counts
                # a prompt of token ids goes to the engine as given: 0, which no text encodes to, is the answer's last
                ids = [0] + MockTokenizer().encode("hi<assistant>")
                r = await c.post("/v1/completions", headers=AUTH, json={"prompt": ids, "max_tokens": 10})
                assert r.status_code == 200 and r.json()["choices"][0]["text"] == "ih"
                assert r.json()["usage"] == {"prompt_tokens": len(ids), "completion_tokens": 4, "total_tokens": len(ids) + 4}
                assert r.json()["choices"][0]["finish_reason"] == "stop"
                # ids past the vocabulary, below 0, or without the generation prompt; ids that are no integers
                for bad in ([MockTokenizer.EOS + 1] + ids, [-1] + ids, MockTokenizer().encode("hi"), []):
                    assert (await c.post("/v1/completions", headers=AUTH, json={"prompt": bad})).status_code == 400, bad
                for bad in ([True] + ids, [1.5] + ids, ["1"] + ids, ["hi<assistant>"], None):
                    assert (await c.post("/v1/completions", headers=AUTH, json={"prompt": bad})).status_code == 422, bad
                # a prompt without the generation prompt, and limits past the deployment's
                assert (await c.post("/v1/completions", headers=AUTH, json={"prompt": "hello"})).status_code == 400
                for bad in (0, s.fmt.max_new_tokens + 1):
                    r = await c.post("/v1/chat/completions", headers=AUTH,
                                     json={"messages": [{"role": "user", "content": "abc"}], "max_tokens": bad})
                    assert r.status_code == 400
                # the verifier's side
                p = (await c.get("/verifier/params", headers=AUTH)).json()
                assert (p["num_slot"], p["bkt_num"], p["bucket_ms"], p["capacity"]) == (8, 10, 10, 8 * 1436)
                v = Verifier(MAC, s.params)
                nonce = v.new_nonce()
                r = await c.post("/verifier/nonce", headers=AUTH, json={"nonce": nonce.hex()})
                cert = P.Certificate.unpack(bytes.fromhex(r.json()["certificate"]))
                assert v.anchor(nonce, cert, 0, 0)["ok"]
                assert (await c.post("/verifier/nonce", headers=AUTH, json={"nonce": "zz"})).status_code == 400
                certs = (await c.get("/verifier/certificates", headers=AUTH)).json()["certificates"]
                assert cert.pack().hex() in certs
                later = (await c.get("/verifier/certificates", headers=AUTH, params={"after": cert.bkt_start})).json()
                assert all(P.Certificate.unpack(bytes.fromhex(h)).bkt_start > cert.bkt_start for h in later["certificates"])
                resp_bucket = next(b for b in range(cert.bkt_start + cert.bkt_num) if s.fe_log.bucket(P.OUTBOUND, b))
                resp_slot = P.parse(s.fe_log.bucket(P.OUTBOUND, resp_bucket)[0]).id.slot
                r = await c.post("/verifier/open", headers=AUTH, json={"dir": P.OUTBOUND, "bucket": resp_bucket, "slot": resp_slot})
                assert r.status_code == 200
                res = v.check(Opening.from_json(r.json()), stream_of(s.fe_log))
                assert res["verified"] and res["reference"].dir == P.INBOUND
                r = await c.post("/verifier/open", headers=AUTH, json={"dir": P.OUTBOUND, "bucket": 10 ** 6, "slot": 0})
                assert r.status_code == 200 and NotOpened.given(r.json()) == NotOpened(f"no certificate covers bucket {10 ** 6}")
                assert (await c.post("/verifier/open", headers=AUTH, json={"dir": 1, "bucket": 0, "slot": 0})).status_code == 400
                assert (await c.post("/verifier/open", json={"dir": 0, "bucket": 0, "slot": 0})).status_code == 401
    run(main(), timeout=20)


def test_health_reports_the_log_and_the_event_loop_in_windows_the_statistics_line_starts(tmp_path):
    """`/health` carries the frontend log's file times and the event loop's
    lag in their current windows, read and not reset: two read-outs see one
    window, which goes on growing. The periodic statistics line's read-out
    (`Frontend.statistics` with `reset`, the dict `/health` shows) starts
    the next window of both."""
    import asyncio
    from ilstack.frontend import LAG_PROBE
    from ilstack.log import FileLog

    async def main():
        async with Stack(PARAMS, fe_log=FileLog(str(tmp_path))) as s:
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"})
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                async def complete():
                    r = await c.post("/v1/completions", headers=AUTH, json={"prompt": "hello<assistant>", "max_tokens": 10})
                    assert r.status_code == 200

                async def health():
                    return (await c.get("/health")).json()
                await complete()
                await asyncio.sleep(3 * LAG_PROBE)
                first = await health()
                assert set(first) == {"status"} | set(s.fe.statistics())
                io, lag = first["log_io"], first["event_loop_lag"]
                assert io["record"]["n"] > 0 and io["key"]["n"] >= 1 and io["record_flush"]["n"] == io["record"]["n"]
                assert lag["n"] >= 1 and 0 <= lag["mean_us"] <= lag["max_us"]
                again = await health()                                       # no request between: the same window
                assert again["log_io"]["record"] == io["record"] and again["log_io"]["key"] == io["key"]
                assert again["event_loop_lag"]["n"] >= lag["n"]
                await complete()
                await asyncio.sleep(2 * LAG_PROBE)
                grown = await health()                                       # the window goes on
                assert grown["log_io"]["record"]["n"] > io["record"]["n"] and grown["log_io"]["key"]["n"] > io["key"]["n"]
                assert grown["log_io"]["record"]["all_n"] == grown["log_io"]["record"]["n"]
                assert grown["event_loop_lag"]["n"] > lag["n"]
                line = s.fe.statistics(reset=True)                           # the statistics line's read-out
                assert line["log_io"]["record"] == grown["log_io"]["record"]
                after = (await health())["log_io"]                           # the next window: nothing recorded yet
                for k in ("record", "key"):
                    was = line["log_io"][k]
                    assert after[k] == {"n": 0, "total_us": 0, "max_us": 0, "all_n": was["all_n"],
                                        "all_total_us": was["all_total_us"], "all_max_us": was["all_max_us"]}
                lag_after = s.fe.lag_stats()
                assert lag_after["all_n"] == line["event_loop_lag"]["all_n"] + lag_after["n"]
        s.fe_log.close()
    run(main())


def test_a_position_that_does_not_open_is_answered_so_and_counted():
    async def main():
        async with Stack(PARAMS) as s:
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"})
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                async def open_(bucket, slot):
                    r = await c.post("/verifier/open", headers=AUTH, json={"dir": P.OUTBOUND, "bucket": bucket, "slot": slot})
                    assert r.status_code == 200
                    return r.json()

                async def counted():
                    return (await c.get("/health")).json()["frontend"]["not_opened"]

                assert (await c.post("/v1/completions", headers=AUTH, json={"prompt": "hello<assistant>"})).status_code == 200
                v = Verifier(MAC, s.params)
                nonce = v.new_nonce()
                cert = P.Certificate.unpack(bytes.fromhex(
                    (await c.post("/verifier/nonce", headers=AUTH, json={"nonce": nonce.hex()})).json()["certificate"]))
                bucket = next(b for b in range(cert.bkt_start + cert.bkt_num) if s.fe_log.bucket(P.OUTBOUND, b))
                resp = P.parse(s.fe_log.bucket(P.OUTBOUND, bucket)[0])
                assert NotOpened.given(await open_(bucket, resp.id.slot)) is None and await counted() == 0
                s.fe_log.remove(resp.id)                                # after its certificate: the log no longer gives OUTWARD
                for slot in (resp.id.slot, (resp.id.slot + 1) % s.params.num_slot):     # the filled slot, and one next to it
                    reply = await open_(bucket, slot)
                    assert list(reply) == ["not_opened"]
                    assert reply["not_opened"].startswith("the log does not reproduce the outward commitment of the certificate")
                assert await open_(10 ** 6, 0) == {"not_opened": f"no certificate covers bucket {10 ** 6}"}
                assert await counted() == 3
    run(main(), timeout=20)


class Failing(Engine):
    async def generate(self, tokens):
        raise RuntimeError("boom")


def test_api_engine_error_is_a_timeout():
    async def main():
        async with Stack(PARAMS, timeout=0.3, retries=0, engine=Failing()) as s:
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"})
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                r = await c.post("/v1/chat/completions", headers=AUTH, json={"messages": [{"role": "user", "content": "abc"}]})
                assert r.status_code == 504 and s.co.stats.errors == 1 and s.fe.stats.timeouts == 1
    run(main())
