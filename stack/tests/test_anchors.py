"""`ilstack anchor` and `ilstack verify` from run to run: the anchor log,
the start check of a stream's first anchor, same stream or new, the period
between two anchors that challenges are drawn from, challenges in buckets
without a certificate, and what time outside an anchored stream is charged;
against the interlock stand-in."""
import asyncio
import copy
import dataclasses
import json
import re
import signal
import socket
import sys
import time
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.responses import JSONResponse
from harness import EOS, MAC, Stack, prompt
from test_export import certify, ilstack, packets, position
from test_zkp import EMPTY, INTERLOCK, PARAMS, UNPROVEN, anchor, choose, keys_dir, serving, verify

from ilstack import api, cli, packet as P
from ilstack.api import create_app
from ilstack.engines import Engine
from ilstack.tokenizers import MockTokenizer
from ilstack.verifier import DRIFT, NONCE_LAG, Anchor, Opening, PacketOpening, StreamCertificates, Verifier

N = PARAMS.bkt_num
SECONDS = PARAMS.bucket_ms / 1000.0
MBPS = 1000.0


def run(coro, timeout: float = 15):
    """The coroutine's result."""
    return asyncio.run(asyncio.wait_for(coro, timeout))


def full_rate(s: float) -> str:
    """How `anchor` states a stretch of `s` seconds charged at the link's full rate (`--link-mbps 1000`)."""
    return f"{s:.3f} s charged at the link's full rate, {s * MBPS * 1e6:,.0f} bits"


def uncovered(lo: int, hi: int) -> str:
    """How `verify` names buckets lo..hi of its range without a certificate of the stream."""
    return f"no certificate for buckets {lo}..{hi}: in the draw, a challenge there is charged the most its slot can carry"


def period(first: int, second: int, x: Anchor, y: Anchor, without: int = 0) -> list[str]:
    """How `verify` states the anchored period between anchors `first` and
    `second` of the log, `x` and `y`, with `without` buckets lacking a
    certificate."""
    return [f"anchored period: anchors {first} and {second} of the anchor log, stream {y.stream}",
            f"range: buckets {x.end + 1}..{y.end}, {y.end - x.end - without} of them with a certificate of the stream"]


def no_certificate(bucket: int, slot: int, direction: int = P.OUTBOUND) -> str:
    """What `verify` says of a challenge in a bucket without a certificate of the stream."""
    k = bucket - bucket % N                                     # the stand-in's intervals start at bucket zero
    charge = Verifier(MAC, PARAMS).worst_case(direction, bucket, slot)
    return (f"NO CERTIFICATE (none of the stream for buckets {k}..{k + N - 1})"
            + ("" if charge is None else f"; {charge}"))


def started(before: int, linked: int) -> str:
    """How `anchor` states a start check that passed."""
    return (f"start check: {before} certificate{'' if before == 1 else 's'} from bucket zero to the anchor's: {linked} "
            f"held and linked in, each checked to be empty, the other {before - linked} computed as empty; the chain "
            f"arrives at the anchor's CHAIN and the anchor's certificate is empty: OK")


def app_for(s: Stack):
    return create_app(s.fe, MockTokenizer(), "mock-model", {"k1"})


def said(capsys) -> list[str]:
    return capsys.readouterr().out.splitlines()


def logged(tmp_path) -> list[dict]:
    return [json.loads(line) for line in open(tmp_path / "anchors.jsonl")]


def anchors(tmp_path) -> list[Anchor]:
    return cli.AnchorLog(str(tmp_path / "anchors.jsonl")).anchors


def buckets(a: Anchor) -> str:
    return f"{a.certificate.bkt_start}..{a.end}"


def drawing(monkeypatch) -> list:
    """Every draw `verify` makes: (the coverage, the position drawn)."""
    drawn, real = [], Verifier.select

    def select(self, coverage, direction=P.OUTBOUND):
        drawn.append((coverage, real(self, coverage, direction)))
        return drawn[-1][1]
    monkeypatch.setattr(Verifier, "select", select)
    return drawn


async def anchor_now(v: Verifier, s: Stack) -> Anchor:
    nonce = v.new_nonce()
    v.nonces.append(nonce)
    t0 = time.time()
    res = v.anchor(nonce, await s.fe.nonce(nonce, timeout=2), t0, time.time())
    assert res["ok"], res
    return res["anchor"]


# --- a stream's first anchor ---------------------------------------------------

def test_an_idle_start_passes(tmp_path, capsys):
    async def main():
        async with Stack(PARAMS) as s:
            await asyncio.sleep(0.3)
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
    run(main())
    a, = anchors(tmp_path)
    before = a.certificate.bkt_start // N
    assert a.stream == 1 and before >= 2
    assert said(capsys) == [f"anchor 1: certificate for buckets {buckets(a)}: stream 1, the first anchor",
                            started(before, before)]
    assert [d["kind"] for d in logged(tmp_path)] == ["nonce", "anchor"]                 # the nonce logged before it is sent
    assert logged(tmp_path)[0]["nonce"] == a.nonce.hex()


def test_a_start_check_over_one_certificate_says_certificate(tmp_path, capsys):
    async def main():
        async with Stack(PARAMS) as s:
            await past(s, N)                                            # the nonce latches in the second interval
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
    run(main())
    a, = anchors(tmp_path)
    assert a.certificate.bkt_start == N
    assert said(capsys)[1].startswith("start check: 1 certificate from bucket zero to the anchor's: 1 held ")


def test_a_packet_before_the_first_anchor_fails_and_is_charged(tmp_path, capsys):
    async def main():
        async with Stack(PARAMS) as s:
            await s.fe.complete(prompt([7, 8, 9]))
            sent = min(b for b, _ in map(position, packets(s.fe_log, P.INBOUND)))
            await asyncio.sleep(0.25)                                   # under a certificate before the anchor's
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 1
                first = said(capsys)
                await asyncio.sleep(0.25)
                assert await anchor(url, tmp_path) == 0                  # the failed anchor is still the stream's first
                second = said(capsys)
                assert await verify(url, tmp_path) == 0
                return sent, first, second, said(capsys)
    sent, first, second, challenged = run(main())
    a, b = anchors(tmp_path)
    assert first == [f"anchor 1: certificate for buckets {buckets(a)}: stream 1, the first anchor",
                     f"start check FAILED: the anchor's CHAIN is not that of an empty stream from bucket zero; a "
                     f"certificate with packets held for buckets {sent - sent % N}..",
                     f"stream 1 before the anchor: {full_rate((a.end + 1) * SECONDS)}"]
    assert b.stream == 1 and second[0] == (f"anchor 2: certificate for buckets {buckets(b)}: stream 1, the bucket counter "
                                           f"moved forward at the bucket rate")
    assert challenged[:2] == period(1, 2, a, b)


def test_a_frontend_started_after_the_device_passes(tmp_path, capsys):
    async def main():
        async with Stack(PARAMS) as s:
            await asyncio.sleep(0.35)
            del s.fe_log.certificates[:2]                               # what a frontend started later never saw
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
    run(main())
    a, = anchors(tmp_path)
    before = a.certificate.bkt_start // N
    assert said(capsys)[1] == started(before, before - 2)
    none = Verifier(MAC, PARAMS).start(a, [])
    assert none["ok"] and (none["held"], none["linked"]) == (0, 0)      # none held: all of them computed


def test_a_failed_runs_nonce_does_not_break_the_start_check(tmp_path, capsys):
    async def main():
        async with Stack(PARAMS) as s:
            app, lost = app_for(s), [True]

            @app.middleware("http")
            async def lose(request, call_next):                         # the nonce reaches the device, its reply is lost
                response = await call_next(request)
                if request.url.path == "/verifier/nonce" and lost:
                    lost.pop()
                    return JSONResponse({"detail": "the reply was lost"}, status_code=504)
                return response

            async with serving(app) as url:
                assert await anchor(url, tmp_path) == 1
                assert said(capsys) == ["anchor: no certificate echoed the nonce (HTTP 504: the reply was lost)",
                                        "no earlier anchor to count the time from"]
                await asyncio.sleep(0.25)
                assert await anchor(url, tmp_path) == 0
            return list(s.fe_log.certificates)
    held = run(main())
    out = said(capsys)
    assert out[1].startswith("start check: ") and out[1].endswith("the anchor's certificate is empty: OK")
    first, second = [d["nonce"] for d in logged(tmp_path) if d["kind"] == "nonce"]
    assert any(c.nonce.hex() == first for c in held)                    # the failed run's nonce was latched
    a, = anchors(tmp_path)
    without = Verifier(MAC, PARAMS).start(a, held)                      # had it not been logged: not the verifier's
    assert not without["ok"] and without["foreign"] is not None


# --- same stream or new --------------------------------------------------------

def test_a_period_draws_only_between_its_anchors(tmp_path, monkeypatch, capsys):
    """Traffic between the two anchors is in the period; traffic after the
    second, before the challenges run, is not."""
    drawn = drawing(monkeypatch)

    async def main():
        async with Stack(PARAMS) as s:
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
                said(capsys)
                await s.fe.complete(prompt([7, 8, 9]))
                await s.fe.complete(prompt([1, 2, 3]))
                between = packets(s.fe_log, P.OUTBOUND)
                await asyncio.sleep(0.15)
                assert await anchor(url, tmp_path) == 0
                second = said(capsys)
                await s.fe.complete(prompt([4, 5, 6]))
                await certify(s)
                later = [p for p in packets(s.fe_log, P.OUTBOUND) if p not in between]
                assert await verify(url, tmp_path, "-n", "60") == 0
            return between, later, second
    between, later, second = run(main())
    a, b = anchors(tmp_path)
    assert b.stream == 1 and len(drawn) == 60
    assert all(a.end < bucket <= b.end for _, (_, bucket, _) in drawn)
    assert all(a.end < pkt.id.bucket <= b.end for pkt in between)
    assert later and all(pkt.id.bucket > b.end for pkt in later)
    assert second == [f"anchor 2: certificate for buckets {buckets(b)}: stream 1, the bucket counter moved forward at "
                      f"the bucket rate",
                      f"chain: {(b.certificate.bkt_start - a.certificate.bkt_start) // N - 1} certificates between "
                      f"the anchors, every link holds"]
    out = said(capsys)
    assert out[:2] == period(1, 2, a, b)
    assert out[-1] == "60/60 verified"


def test_a_restarted_device_is_a_new_stream(tmp_path, capsys):
    """The frontend keeps its log across the restart: the old stream's
    certificates, the same as the new one's up to its first nonce, sit next
    to the new stream's. The anchors on either side of the restart are no
    period."""
    async def main():
        async with Stack(PARAMS) as s:
            await asyncio.sleep(0.15)
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
            await s.fe.complete(prompt([7, 8, 9]))
            await asyncio.sleep(0.2)
        said(capsys)
        async with Stack(PARAMS, fe_log=s.fe_log) as s:                 # the device restarted: buckets from zero again
            await asyncio.sleep(1.0)
            async with serving(app_for(s)) as url:
                code = await anchor(url, tmp_path)
                return code, await verify(url, tmp_path), await verify(url, tmp_path, "--between", "1", "2")
    code, last_two, named = run(main())
    assert code == 0
    a, b = anchors(tmp_path)
    assert (a.stream, b.stream) == (1, 2)
    out = said(capsys)
    assert re.fullmatch(rf"anchor 2: certificate for buckets {buckets(b)}: a new stream, stream 2 \(the bucket counter "
                        r"(went back|moved at another rate than the verifier's clock: .* behind)\)", out[0]), out[0]
    assert out[1] == f"stream 1 ended: from its last anchor to this one, {full_rate(b.t_received - a.t_sent)}"
    assert out[2].startswith("start check: ") and out[2].endswith("the anchor's certificate is empty: OK")
    assert len(out) == 3
    assert last_two == ("verify: the anchor log's last two anchors, 1 and 2, are of streams 1 and 2; an anchored "
                        "period lies within one stream, --between names one; nothing challenged")
    assert named == ("verify: --between 1 2: anchors 1 and 2 are of streams 1 and 2; an anchored period lies within "
                     "one stream; nothing challenged")


def test_links_counter_and_range_over_the_stand_ins_certificates():
    async def main():
        async with Stack(PARAMS) as s:
            v = Verifier(MAC, PARAMS)
            await asyncio.sleep(0.05)
            v.anchors.append(await anchor_now(v, s))
            await asyncio.sleep(0.5)
            new = await anchor_now(v, s)
            return v, new, list(s.fe_log.certificates)
    v, new, held = run(main())
    first = v.anchors[0]
    between = (new.certificate.bkt_start - first.certificate.bkt_start) // N - 1
    k = first.certificate.bkt_start + 2 * N
    assert between >= 3
    assert v.counter(new) == {"monotonic": True, "rate": True}
    assert v.links(new, held) == {"broken": [], "missing": [], "between": between}
    # a certificate not held, or held with a tag that does not verify: missing, the links on either side unchecked
    assert v.links(new, [c for c in held if c.bkt_start != k]) == {"broken": [], "missing": [k], "between": between}
    bad = [dataclasses.replace(c, auth_tag=bytes(32)) if c.bkt_start == k else c for c in held]
    assert v.links(new, bad)["missing"] == [k]
    # one with a valid tag that is not linked to the one before: a broken link, and the next one is not linked to it
    other = next(dataclasses.replace(c, chain=bytes(32)).signed(MAC) for c in held if c.bkt_start == k)
    swapped = [other if c.bkt_start == k else c for c in held]
    assert v.links(new, swapped)["broken"] == [k, k + N]
    assert v.links(new, held + [other])["broken"] == []                  # held next to the stream's own: a link from either
    # off the last anchor's grid
    off = Anchor(new.nonce, dataclasses.replace(new.certificate, bkt_start=new.certificate.bkt_start + 1).signed(MAC),
                 new.t_sent, new.t_received)
    assert v.links(off, held)["broken"] == [off.certificate.bkt_start]
    # the bucket counter back, or at another rate than the verifier's clock
    assert not v.counter(dataclasses.replace(new, certificate=first.certificate))["monotonic"]
    assert not v.counter(dataclasses.replace(new, t_sent=new.t_sent + 10, t_received=new.t_received + 10))["rate"]
    # the period: the buckets after the first anchor's interval up to the end of the second one's
    v.anchors.append(new)
    cov = v.coverage(first, new, held)
    assert (cov.low, cov.top) == (first.end + 1, new.end)
    assert cov.spans == [(first.end + 1, new.end)] and cov.missing == []
    assert all(cov.certificate(b) in held + [new.certificate] for b in range(first.end + 1, new.end + 1))
    assert cov.certificate(first.end) is None and cov.certificate(new.end + 1) is None
    # a certificate missing: none for its interval, the chain picked up again past it by the stream's nonce
    cov = v.coverage(first, new, [c for c in held if c.bkt_start != k])
    assert cov.missing == [(k, k + N - 1)] and cov.covered == new.end - first.end - N
    assert cov.certificate(k + N) is not None
    # another stream's certificate (another nonce latched) where the stream's own is missing: not taken for it
    elsewhere = dataclasses.replace(other, nonce=bytes(16)).signed(MAC)
    cov = v.coverage(first, new, [c for c in held if c.bkt_start != k] + [elsewhere])
    assert cov.missing == [(k, k + N - 1)]


HOUR = 3600.0
LAG = NONCE_LAG * SECONDS


def counted(certifier: float, prev: tuple[float, float], new: tuple[float, float]) -> dict:
    """`Verifier.counter` for two anchors whose intervals lie `certifier`
    seconds of buckets apart, each (sent, received) at the given times."""
    def anchor(bkt_start: int, times: tuple[float, float]) -> Anchor:
        cert = P.Certificate(P.VERSION, PARAMS.device, bkt_start, N, bytes(16), bytes(32), bytes(32), bytes(32))
        return Anchor(bytes(16), cert, *times)
    return Verifier(MAC, PARAMS, [anchor(N, prev)]).counter(anchor(N + round(certifier / SECONDS), new))


def test_the_counter_passes_an_anchor_pair_inside_the_range():
    """An hour apart, each interval ended between its anchor's two times."""
    assert counted(HOUR, (1000.0, 1000.3), (4599.9, 4600.4)) == {"monotonic": True, "rate": True}


def test_a_counter_seconds_behind_over_an_hour_is_another_rate():
    """A board restarted and led through its old stream again is behind by
    the stream's age at the restart: 4 s over an hour, well inside a tenth
    of the time, is outside the range."""
    assert counted(HOUR - 4, (1000.0, 1000.3), (4599.9, 4600.4)) == {"monotonic": True, "rate": False}
    assert counted(HOUR + 4, (1000.0, 1000.3), (4599.9, 4600.4))["rate"] is False


def test_a_slow_reply_widens_the_range_by_exactly_its_time():
    """The new anchor's reply time r raises the top of the range by r, the
    last anchor's lowers the bottom by r (each with the nonce lag and the
    drift on top)."""
    t = HOUR / (1 + DRIFT) - LAG - 0.5                              # quick replies: the counter 0.5 s too far ahead
    for r, ok in ((0.0, False), (0.5 - 1e-6, False), (0.5 + 1e-6, True)):
        assert counted(HOUR, (1000.0, 1000.0), (1000.0 + t, 1000.0 + t + r))["rate"] is ok, r
    t = HOUR / (1 - DRIFT) + LAG + 0.5                              # quick replies: the counter 0.5 s behind
    for r, ok in ((0.0, False), (0.5 - 1e-6, False), (0.5 + 1e-6, True)):
        assert counted(HOUR, (1000.0, 1000.0 + r), (1000.0 + t, 1000.0 + t))["rate"] is ok, r


def test_drift_up_to_the_constant_either_way_and_no_further():
    """With no reply time the verifier's range is the time between the two
    sends, widened by the nonce lag at each end: the new interval may have
    ended NONCE_LAG buckets before its nonce was sent, the last one just as
    its nonce was sent. The counter's hour may lie DRIFT of the time beyond
    that either way, and no further."""
    for t, ok in ((HOUR / (1 + DRIFT) - LAG + 1e-6, True), (HOUR / (1 + DRIFT) - LAG - 1e-6, False),
                  (HOUR / (1 - DRIFT) + LAG - 1e-6, True), (HOUR / (1 - DRIFT) + LAG + 1e-6, False)):
        assert counted(HOUR, (1000.0, 1000.0), (1000.0 + t, 1000.0 + t))["rate"] is ok, t


def test_a_counter_behind_the_verifiers_clock_is_a_new_stream_and_says_by_how_much(tmp_path, capsys):
    """The last anchor's times logged 0.3 s early: by the verifier's clock
    that much more passed than the bucket counter shows. Inside an interval
    and a tenth of the time between the anchors, outside the range: a new
    stream, with the counter's time and the range it had to fall in."""
    async def main():
        async with Stack(PARAMS) as s:
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
                said(capsys)
                path = tmp_path / "anchors.jsonl"
                entries = logged(tmp_path)
                for d in entries:
                    if d["kind"] == "anchor":
                        d["t_sent"], d["t_received"] = d["t_sent"] - 0.3, d["t_received"] - 0.3
                path.write_text("".join(json.dumps(d) + "\n" for d in entries))
                await asyncio.sleep(2.5)
                return await anchor(url, tmp_path)
    assert run(main()) == 0
    a, b = anchors(tmp_path)
    assert (a.stream, b.stream) == (1, 2)
    certifier, low, high = Verifier(MAC, PARAMS, [a]).elapsed(b)
    assert certifier < low
    assert said(capsys)[0] == (
        f"anchor 2: certificate for buckets {buckets(b)}: a new stream, stream 2 (the bucket counter moved at another "
        f"rate than the verifier's clock: {certifier:.6f} s by the buckets from the last anchor's interval to this "
        f"one's, {low:.6f} to {high:.6f} s by the verifier's clock (the anchors' times, a nonce lag of {NONCE_LAG:g} "
        f"buckets and {DRIFT * 1e6:g} ppm drift allowed): {low - certifier:.6f} s behind)")


def holding_nonces(s: Stack) -> list[int]:
    """Holds each nonce on its way into `s`'s stand-in until the first half
    of a bucket right after an interval's end; the buckets they came in."""
    wire, came, tk = s.il.wires[P.INBOUND], [], s.ticker
    recv = wire.recv

    async def held():
        raw = await recv()
        try:
            nonce = isinstance(P.parse(raw), P.Nonce)
        except P.FormatError:
            nonce = False
        while nonce and ((b := tk.bucket()) % N or tk.delta(b) * tk.DELTA_UNIT > SECONDS / 2):
            await tk.wait_for((b // N + 1) * N)
        if nonce:
            came.append(tk.bucket())
        return raw                                                  # checked at once: no await in between
    wire.recv = held
    return came


def test_a_nonce_that_came_in_the_first_bucket_after_an_interval_keeps_the_stream(tmp_path, capsys):
    """Each nonce reaches the stand-in in a bucket right after an interval's
    end: that interval's certificate echoes it, and the second anchor is the
    same stream as the first."""
    async def main():
        s = Stack(PARAMS)
        came = holding_nonces(s)
        async with s:
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
                await asyncio.sleep(0.3)
                return came, await anchor(url, tmp_path)
    came, code = run(main())
    assert code == 0
    a, b = anchors(tmp_path)
    assert came == [a.certificate.bkt_start + N, b.certificate.bkt_start + N]
    assert (a.stream, b.stream) == (1, 1)
    assert (f"anchor 2: certificate for buckets {buckets(b)}: stream 1, the bucket counter moved forward at the bucket "
            f"rate") in said(capsys)


def test_a_missing_certificate_in_the_range_is_drawn_from(tmp_path, monkeypatch, capsys):
    """A certificate missing in the range: the run names its buckets, the
    draw reaches them, and a challenge there is NO CERTIFICATE with the
    worst case's charge; the others verify, and the exit status is 0."""
    drawn = drawing(monkeypatch)

    async def main():
        async with Stack(PARAMS) as s:
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
                said(capsys)
                await asyncio.sleep(0.5)
                k = anchors(tmp_path)[0].certificate.bkt_start + 2 * N
                s.fe_log.certificates[:] = [c for c in s.fe_log.certificates if c.bkt_start != k]
                assert await anchor(url, tmp_path) == 0
                second = said(capsys)
                assert await verify(url, tmp_path, "-n", "100") == 0
                return k, second
    k, second = run(main())
    a, b = anchors(tmp_path)
    assert b.stream == 1
    out = said(capsys)
    between = (b.certificate.bkt_start - a.certificate.bkt_start) // N - 1
    assert second[1] == (f"chain: 1 of the {between} certificates between the anchors not held, the first of them for "
                         f"buckets {k}..{k + N - 1}; links checked where both ends are held, the rest rests on the "
                         f"bucket counter")
    assert out[:3] == [*period(1, 2, a, b, without=N), uncovered(k, k + N - 1)]
    assert not any("full rate" in x for x in second + out)
    lines = [x for x in out if x.startswith("challenge ")]
    assert len(drawn) == len(lines) == 100 and all(a.end < bucket <= b.end for _, (_, bucket, _) in drawn)
    there = [i for i, (_, (_, bucket, _)) in enumerate(drawn) if k <= bucket < k + N]
    assert there                                                # 100 draws over the range: some land in its gap
    for i, (_, (_, bucket, slot)) in enumerate(drawn):
        assert lines[i].startswith(f"challenge {i + 1}: bucket {bucket} slot {slot}: ")
        assert (lines[i].endswith(": " + no_certificate(bucket, slot)) if i in there else ": VERIFIED; " in lines[i]), lines[i]
    assert out[-1] == f"{100 - len(there)}/100 verified, {len(there)} no certificate"


def test_a_named_position_without_a_certificate_is_not_sent_to_the_frontend(tmp_path, capsys):
    """--position in a bucket of the range without a certificate of the
    stream: NO CERTIFICATE, charged the worst case in the output direction
    and nothing in the input direction, the frontend not asked to open it,
    exit status 0."""
    async def main():
        async with Stack(PARAMS) as s:
            app, asked = app_for(s), []

            @app.middleware("http")
            async def record(request, call_next):
                if request.url.path in ("/verifier/open", "/verifier/challenge"):
                    asked.append(json.loads(await request.body()))
                return await call_next(request)

            async with serving(app) as url:
                assert await anchor(url, tmp_path) == 0
                await asyncio.sleep(0.5)
                k = anchors(tmp_path)[0].certificate.bkt_start + 2 * N
                s.fe_log.certificates[:] = [c for c in s.fe_log.certificates if c.bkt_start != k]
                assert await anchor(url, tmp_path) == 0
                said(capsys)
                out = await verify(url, tmp_path, "--position", f"{k + 3}:5", "--position", f"{k + N}:0"), said(capsys)
                inbound = await verify(url, tmp_path, "--direction", "inbound", "--position", f"{k}:1"), said(capsys)
                return k, out, inbound, asked
    k, (code, out), (in_code, in_out), asked = run(main())
    assert code == 0 and in_code == 0
    assert uncovered(k, k + N - 1) in out and uncovered(k, k + N - 1) in in_out
    assert out[-3:] == [f"challenge 1: bucket {k + 3} slot 5: {no_certificate(k + 3, 5)}",
                        f"challenge 2: bucket {k + N} slot 0: empty: VERIFIED; {EMPTY}",
                        "1/2 verified, 1 no certificate"]
    assert no_certificate(k + 3, 5).endswith(f"); {worst(k + 3, 5)}")
    assert in_out[-2:] == [f"challenge 1: bucket {k} slot 1: NO CERTIFICATE (none of the stream for buckets "
                           f"{k}..{k + N - 1})", "0/1 verified, 1 no certificate"]
    assert asked == [{"dir": P.OUTBOUND, "bucket": k + N, "slot": 0}]      # the position with a certificate alone


def test_a_missing_stretch_is_named_by_every_period_that_holds_it(tmp_path, capsys):
    """A missing certificate between the first two anchors: the period of
    those two names it, and so does the period from the first anchor to the
    third, over the second; the period after it does not. None of them
    charges its time, and the anchor log records no charge."""
    async def main():
        async with Stack(PARAMS) as s:
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
                await asyncio.sleep(0.5)
                k = anchors(tmp_path)[0].certificate.bkt_start + 2 * N
                s.fe_log.certificates[:] = [c for c in s.fe_log.certificates if c.bkt_start != k]
                assert await anchor(url, tmp_path) == 0
                await asyncio.sleep(0.2)
                assert await anchor(url, tmp_path) == 0
                said(capsys)
                outs = []
                for between in (("1", "2"), ("1", "3"), ("2", "3")):
                    assert await verify(url, tmp_path, "-n", "5", "--between", *between) == 0
                    outs.append(said(capsys))
                return k, outs
    k, (first, both, after) = run(main())
    a, b, c = anchors(tmp_path)
    assert c.stream == 1
    assert first[:3] == [*period(1, 2, a, b, without=N), uncovered(k, k + N - 1)]
    assert both[:3] == [*period(1, 3, a, c, without=N), uncovered(k, k + N - 1)]
    assert after[:2] == period(2, 3, b, c) and after[2].startswith("challenge 1: ")
    assert not any("full rate" in x for x in first + both + after)
    assert not any("charged" in d for d in logged(tmp_path))


# --- the period: two anchors of one stream ---------------------------------------

def test_anchor_challenges_nothing_and_verify_anchors_nothing(tmp_path, capsys):
    """`anchor` logs its nonce and its anchor and asks for no opening;
    `verify` sends no nonce and writes nothing, so that two runs on the
    same period both verify it."""
    async def main():
        async with Stack(PARAMS) as s:
            app, asked = app_for(s), []

            @app.middleware("http")
            async def record(request, call_next):
                asked.append((request.method, request.url.path))
                return await call_next(request)

            async with serving(app) as url:
                assert await anchor(url, tmp_path) == 0
                await s.fe.complete(prompt([7, 8, 9]))
                await asyncio.sleep(0.2)
                assert await anchor(url, tmp_path) == 0
                anchoring = asked[:]
                del asked[:]
                log = (tmp_path / "anchors.jsonl").read_bytes()
                said(capsys)
                runs = []
                for _ in range(2):
                    assert await verify(url, tmp_path, "-n", "5") == 0
                    runs.append(said(capsys))
                return anchoring, asked, log, runs
    anchoring, verifying, log, runs = run(main())
    params, nonce, certificates = ("GET", "/verifier/params"), ("POST", "/verifier/nonce"), ("GET", "/verifier/certificates")
    assert set(anchoring) == {params, nonce, certificates}
    assert nonce not in verifying and set(verifying) == {params, certificates, ("POST", "/verifier/open")}
    assert (tmp_path / "anchors.jsonl").read_bytes() == log and [d["kind"] for d in logged(tmp_path)] == [
        "nonce", "anchor", "nonce", "anchor"]
    a, b = anchors(tmp_path)
    for out in runs:
        assert out[:2] == period(1, 2, a, b) and out[-1] == "5/5 verified"
        assert all(not line.startswith("challenge ") or ": VERIFIED; " in line for line in out)


def test_the_default_period_is_the_last_two_anchors_and_between_names_another(tmp_path, monkeypatch, capsys):
    """Three anchors: by default the period between the second and the
    third; --between names the first two, which the third follows, or the
    first and the third, over the second one's interval. Each run's draws
    lie in its period, and a position outside it is refused."""
    drawn = drawing(monkeypatch)

    async def main():
        async with Stack(PARAMS) as s:
            async with serving(app_for(s)) as url:
                for i in range(3):
                    assert await anchor(url, tmp_path) == 0
                    if i < 2:
                        await s.fe.complete(prompt([7, 8, 9]))
                        await asyncio.sleep(0.2)
                said(capsys)
                outs = []
                for between in ((), ("--between", "1", "2"), ("--between", "1", "3")):
                    assert await verify(url, tmp_path, "-n", "20", *between) == 0
                    outs.append(said(capsys))
                third = anchors(tmp_path)[2]
                return outs, await verify(url, tmp_path, "--between", "1", "2", "--position", f"{third.end}:0")
    outs, refused = run(main())
    a, b, c = anchors(tmp_path)
    for i, (out, (first, second, x, y)) in enumerate(zip(outs, [(2, 3, b, c), (1, 2, a, b), (1, 3, a, c)])):
        draws = drawn[20 * i:20 * (i + 1)]
        assert out[:2] == period(first, second, x, y) and out[-1] == "20/20 verified"
        assert len(draws) == 20 and all(x.end < bucket <= y.end for _, (_, bucket, _) in draws)
    assert len(drawn) == 60 and drawn[40][0].certificate(b.end) == b.certificate   # over the second anchor: its own
    assert refused == (f"--position {c.end}:0: not a position a draw could give, whose bucket lies in the range; the "
                       f"range: buckets {a.end + 1}..{b.end}; nothing challenged")


def test_a_period_is_two_anchors_of_one_stream_the_first_before_the_second(tmp_path, capsys):
    """Refused before any certificate is asked for, nothing challenged: an
    anchor log without two anchors, --between outside the log or not in
    order. (Two anchors of different streams:
    test_a_restarted_device_is_a_new_stream.)"""
    async def main():
        async with Stack(PARAMS) as s:
            app, asked = app_for(s), []

            @app.middleware("http")
            async def record(request, call_next):
                asked.append(request.url.path)
                return await call_next(request)

            async with serving(app) as url:
                refused = [await verify(url, tmp_path)]
                assert await anchor(url, tmp_path) == 0
                refused.append(await verify(url, tmp_path))
                await asyncio.sleep(0.2)
                assert await anchor(url, tmp_path) == 0
                said(capsys)
                del asked[:]
                for between in (("0", "2"), ("1", "3"), ("2", "1"), ("2", "2")):
                    refused.append(await verify(url, tmp_path, "--between", *between))
                return refused, asked
    refused, asked = run(main())
    holds = ("verify: the anchor log holds {}; an anchored period lies between two anchors of one stream (ilstack "
             "anchor makes them); nothing challenged")
    assert refused == [holds.format("0 anchors"), holds.format("1 anchor"),
                       "verify: --between 0 2: the anchor log holds anchors 1..2; nothing challenged",
                       "verify: --between 1 3: the anchor log holds anchors 1..2; nothing challenged",
                       "verify: --between 2 1: the first anchor has to come before the second; nothing challenged",
                       "verify: --between 2 2: the first anchor has to come before the second; nothing challenged"]
    assert asked == ["/verifier/params"] * 4 and said(capsys) == []


# --- what an anchor or a challenge can meet ------------------------------------

def test_an_anchor_with_another_interval_length_is_refused(tmp_path, capsys):
    async def main():
        async with Stack(PARAMS) as s:
            real = s.fe.nonce

            async def other(nonce, timeout=None):                       # a certificate over another number of buckets
                c = await real(nonce, timeout=timeout)
                return dataclasses.replace(c, bkt_num=2 * N).signed(MAC)
            s.fe.nonce = other
            async with serving(app_for(s)) as url:
                return await anchor(url, tmp_path)
    assert run(main()) == 1
    out = said(capsys)
    assert re.fullmatch(r"anchor: certificate for buckets (\d+)\.\.(\d+): FAILED \{'bkt_num': False\}", out[0]), out
    assert out[1:] == ["no earlier anchor to count the time from"]
    assert anchors(tmp_path) == []


def test_no_echo_of_the_nonce_charges_the_time_since_the_last_anchor(tmp_path, capsys):
    async def main():
        async with Stack(PARAMS) as s:
            app, dropped = app_for(s), []

            @app.middleware("http")
            async def drop(request, call_next):
                if request.url.path == "/verifier/nonce" and dropped:
                    return JSONResponse({"detail": "no certificate echoed the nonce in time"}, status_code=504)
                return await call_next(request)

            async with serving(app) as url:
                assert await anchor(url, tmp_path) == 0
                said(capsys)
                dropped.append(True)
                await asyncio.sleep(0.2)
                assert await anchor(url, tmp_path) == 1
    run(main())
    out = said(capsys)
    assert out[0] == "anchor: no certificate echoed the nonce (HTTP 504: no certificate echoed the nonce in time)"
    assert re.fullmatch(r"stream 1, from its last anchor to now: (\d+\.\d{3}) s charged at the link's full rate, \S+ bits",
                        out[1]), out[1]
    assert float(out[1].split(": ")[1].split()[0]) >= 0.2
    assert [d["kind"] for d in logged(tmp_path)] == ["nonce", "anchor", "nonce"]


def test_an_http_error_during_a_challenge_is_a_failed_line(tmp_path, monkeypatch, capsys):
    async def main():
        async with Stack(PARAMS) as s:
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
                await asyncio.sleep(0.3)
                assert await anchor(url, tmp_path) == 0
                said(capsys)

                def busy(*args):
                    raise HTTPException(503, "the log is busy")
                monkeypatch.setattr(api, "build_opening", busy)
                code = await verify(url, tmp_path, "-n", "3")
                out = said(capsys)
                # in the input direction: failed, and no charge
                return code, out, await verify(url, tmp_path, "-n", "1", "--direction", "inbound"), said(capsys)
    code, out, in_code, in_out = run(main())
    assert code == 1 and in_code == 1
    lines = [line for line in out if line.startswith("challenge ")]
    assert len(lines) == 3, out
    for i, line in enumerate(lines):                        # each charged the worst case
        m = re.fullmatch(rf"challenge {i + 1}: bucket (\d+) slot (\d+): FAILED \(HTTP 503: the log is busy\); (.*)", line)
        assert m and m[3] == worst(int(m[1]), int(m[2])), line
    (line,) = [line for line in in_out if line.startswith("challenge ")]
    assert re.fullmatch(r"challenge 1: bucket \d+ slot \d+: FAILED \(HTTP 503: the log is busy\)", line), in_out
    assert in_out[-1] == "0/1 verified"
    a, b = anchors(tmp_path)
    starts = [int(line.split()[3]) - (int(line.split()[3]) - b.certificate.bkt_start) % N for line in lines]
    counts = {k: starts.count(k) for k in sorted(set(starts))}
    assert out[out.index(lines[-1]) + 1:] == [
        *(f"failed under the certificate for buckets {k}..{k + N - 1}: {c} challenge{'s' if c > 1 else ''}, HTTP 503: the "
          f"log is busy" for k, c in counts.items()),
        "0/3 verified"]


def test_an_interval_the_log_does_not_reproduce_is_charged_and_the_run_goes_on(tmp_path, monkeypatch, capsys):
    """The frontend's log no longer reproduces the certificates over an
    exchange (the interlock took packets the log has since lost). A
    challenge there is answered "not opened": in the output direction it is
    charged the most its slot can carry, in the input direction nothing,
    and the run goes on with exit status 0, the other challenges as before.
    An opening given there anyway fails, and is charged the same."""
    def drawn(*positions):
        it = iter(positions)
        monkeypatch.setattr(Verifier, "select", lambda self, coverage, direction: next(it))

    async def main():
        async with Stack(PARAMS) as s:
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
                await s.fe.complete(prompt([7, 8, 9]))
                await asyncio.sleep(3 * N * SECONDS)                       # the second exchange in a later interval
                await s.fe.complete(prompt([4, 5, 6]))
                await certify(s)
                assert await anchor(url, tmp_path) == 0
                (q1, q2), (r1, r2) = packets(s.fe_log, P.INBOUND), packets(s.fe_log, P.OUTBOUND)
                under = {name: next(c for c in s.fe_log.certificates if c.covers(p.id.bucket))
                         for name, p in (("q1", q1), ("r1", r1), ("q2", q2), ("r2", r2))}
                assert under["r1"] not in (under["q2"], under["r2"]) and under["q1"] != under["q2"]
                latest = s.fe_log.certificates[-1]
                empty = next(b for b in range(latest.bkt_start, latest.bkt_start + latest.bkt_num)
                             if not s.fe_log.bucket(P.OUTBOUND, b))
                s.fe_log.remove(r1.id)                                      # after their certificates
                s.fe_log.remove(q1.id)
                x = under["r1"]
                said(capsys)
                # outbound: the lost packet's slot, another slot of its interval, and two that open
                drawn((P.OUTBOUND, *position(r1)), (P.OUTBOUND, x.bkt_start, 5), (P.OUTBOUND, *position(r2)),
                      (P.OUTBOUND, empty, 0))
                outbound = await verify(url, tmp_path, "-n", "4"), said(capsys)
                # inbound: the lost request's slot and one that opens
                drawn((P.INBOUND, *position(q1)), (P.INBOUND, *position(q2)))
                inbound = await verify(url, tmp_path, "-n", "2", "--direction", "inbound"), said(capsys)
                # an opening given for the lost packet's slot anyway, from the log as it stands: no answer
                real = api.build_opening

                def anyway(params, log, d, bucket, slot):
                    if not x.covers(bucket):
                        return real(params, log, d, bucket, slot)
                    digests = [P.bkt_digest(P.parse(raw).record for raw in log.bucket(d, b))
                               for b in range(x.bkt_start, x.bkt_start + x.bkt_num)]
                    return Opening(d, bucket, slot, PacketOpening(d, bucket, x, digests, [], []))
                monkeypatch.setattr(api, "build_opening", anyway)
                assert not s.fe_log.bucket(P.OUTBOUND, r1.id.bucket)          # no records: no neighbours to show
                drawn((P.OUTBOUND, *position(r1)))
                given = await verify(url, tmp_path, "-n", "1"), said(capsys)
                return outbound, inbound, given, x, under["q1"], r1, r2, q1, q2, empty
    (code, out), (in_code, in_out), (given_code, given_out), x, xi, r1, r2, q1, q2, empty = run(main(), timeout=30)
    assert code == 0, out
    v = Verifier(MAC, PARAMS)
    lost = f"NOT OPENED (the log does not reproduce the outward commitment of the certificate for buckets {buckets_of(x)})"
    lines = [line for line in out if line.startswith("challenge ")]
    assert lines[:2] == [
        f"challenge 1: bucket {r1.id.bucket} slot {r1.id.slot}: {lost}; {v.worst_case(P.OUTBOUND, *position(r1))}",
        f"challenge 2: bucket {x.bkt_start} slot 5: {lost}; {v.worst_case(P.OUTBOUND, x.bkt_start, 5)}"]
    assert lines[2] == (f"challenge 3: bucket {r2.id.bucket} slot {r2.id.slot}: packet {r2.id} -> {q2.id}: VERIFIED; "
                        f"{UNPROVEN}")
    assert lines[3] == f"challenge 4: bucket {empty} slot 0: empty: VERIFIED; {EMPTY}"
    assert out[out.index(lines[-1]) + 1:] == ["2/4 verified, 2 not opened"]          # no failure lines
    # inbound: said, not charged
    assert in_code == 0, in_out
    lines = [line for line in in_out if line.startswith("challenge ")]
    assert lines == [f"challenge 1: bucket {q1.id.bucket} slot {q1.id.slot}: NOT OPENED (the log does not reproduce the "
                     f"inward commitment of the certificate for buckets {buckets_of(xi)})",
                     f"challenge 2: bucket {q2.id.bucket} slot {q2.id.slot}: packet {q2.id} -> {q2.id}: VERIFIED"]
    assert in_out[-1] == "1/2 verified, 1 not opened"
    # an opening that does not verify is a failed challenge, as ever, and charged the worst case
    assert given_code == 1 and given_out[-3].endswith(f"bucket {r1.id.bucket} slot {r1.id.slot}: empty: FAILED "
                                                      f"{{'cert_digest': False}}; {worst(*position(r1))}"), given_out
    assert given_out[-1] == "0/1 verified"


def buckets_of(c: P.Certificate) -> str:
    return f"{c.bkt_start}..{c.bkt_start + c.bkt_num - 1}"


def worst(bucket: int, slot: int) -> str:
    """What `ilstack verify` ends the line of an output slot's challenge that does not pass with."""
    return str(Verifier(MAC, PARAMS).worst_case(P.OUTBOUND, bucket, slot))


def test_failed_challenges_are_summed_up_by_interval_and_cause(tmp_path, monkeypatch, capsys):
    """After the challenges' own lines: one line per certificate interval and
    what failed, with how many challenges."""
    real_check = Verifier.check
    picks = iter(range(3))

    def select(self, cov, direction):                       # two challenges in one interval, one in the next
        k = cov.certificate(cov.spans[0][0]).bkt_start
        k += N if k < cov.spans[0][0] else 0
        return [(direction, k, 0), (direction, k + 3, 5), (direction, k + N, 2)][next(picks)]

    def check(self, op, stream):
        res = real_check(self, op, stream)
        res["checks"] = dict(res["checks"], certificate=False, **({"tag": False} if op.slot == 2 else {}))
        return dict(res, verified=False)

    async def main():
        async with Stack(PARAMS) as s:
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
                await asyncio.sleep(0.5)
                assert await anchor(url, tmp_path) == 0
                said(capsys)
                monkeypatch.setattr(Verifier, "select", select)
                monkeypatch.setattr(Verifier, "check", check)
                return await verify(url, tmp_path, "-n", "3")
    assert run(main()) == 1                                 # the exit status: a check failed
    out = said(capsys)
    lines = [line for line in out if line.startswith("challenge ")]
    k = int(lines[0].split()[3])
    assert [line.split(": ")[1] for line in lines] == [f"bucket {k} slot 0", f"bucket {k + 3} slot 5",
                                                       f"bucket {k + N} slot 2"]
    assert [line[line.index("FAILED"):] for line in lines] == [
        f"FAILED {{'certificate': False}}; {worst(k, 0)}", f"FAILED {{'certificate': False}}; {worst(k + 3, 5)}",
        f"FAILED {{'certificate': False, 'tag': False}}; {worst(k + N, 2)}"]
    assert out[out.index(lines[-1]) + 1:] == [
        f"failed under the certificate for buckets {k}..{k + N - 1}: 2 challenges, check certificate",
        f"failed under the certificate for buckets {k + N}..{k + 2 * N - 1}: 1 challenge, checks certificate, tag",
        "0/3 verified"]


# --- every opened packet under the stream's certificate, below the period too -------

def test_the_streams_certificate_for_a_bucket_below_the_coverage():
    async def main():
        async with Stack(PARAMS) as s:
            v = Verifier(MAC, PARAMS)
            await asyncio.sleep(0.05)
            for wait in (0.5, 0.5, 0):
                v.anchors.append(await anchor_now(v, s))
                await asyncio.sleep(wait)
            return v, list(s.fe_log.certificates)
    v, held = run(main())
    a, b, c = v.anchors
    k = a.certificate.bkt_start + 2 * N
    by_start = {x.bkt_start: x for x in held}
    fetched = []

    def fetch(lo, hi):
        fetched.append((lo, hi))
        return [x for x in held if lo <= x.bkt_start <= hi]
    cov = v.coverage(b, c, held)
    assert cov.low == b.end + 1 and k + N < b.certificate.bkt_start    # the period: after b
    stream = StreamCertificates(v, cov, fetch, 1)
    # at or before the stream's first anchor, after its newest: none; an anchor's interval: its certificate
    assert stream(a.end) is None and stream(c.end + 1) is None
    assert stream(b.end) == b.certificate and stream(c.end) == c.certificate
    assert stream(b.end + 1) == cov.certificates[b.end + 1] == by_start[b.end + 1] and fetched == []
    # between a and b: by CHAIN, the certificates fetched once for the pair
    assert all(stream(x) == by_start[x - (x - k) % N] for x in range(a.end + 1, b.certificate.bkt_start))
    assert fetched == [(a.certificate.bkt_start, b.certificate.bkt_start)]
    # one the prover no longer holds, or one off the stream's chain in its place: none for that interval
    without = StreamCertificates(v, cov, lambda lo, hi: [x for x in fetch(lo, hi) if x.bkt_start != k], 1)
    assert without(k) is None and without(k + N) == by_start[k + N]
    off = dataclasses.replace(by_start[k], chain=bytes(32), nonce=bytes(16)).signed(MAC)
    assert StreamCertificates(v, cov, lambda lo, hi: [off if x.bkt_start == k else x for x in fetch(lo, hi)], 1)(k) is None


class Gated(Engine):
    """Answers once let go: a request and its response on either side of an anchor."""

    def __init__(self):
        self.asked, self.go = asyncio.Event(), asyncio.Event()

    async def generate(self, tokens):
        self.asked.set()
        await self.go.wait()
        return [7, 8, 9, EOS]


def gated() -> Stack:
    """A stack whose engine answers once let go."""
    return Stack(PARAMS, engine=Gated(), timeout=60.0)


async def past(s: Stack, bucket: int) -> None:
    """Until the stand-in's bucket count is past `bucket`: a nonce sent from then on latches after it."""
    while s.ticker.bucket() <= bucket:
        await s.ticker.wait_for(bucket + 1)


async def answered_across_an_anchor(s: Stack, url, tmp_path) -> tuple[P.Traffic, P.Traffic]:
    """The stream's first anchor, a request, a second anchor in an interval
    after the request's, then the response: (the request's last packet, the
    response's first)."""
    assert await anchor(url, tmp_path) == 0
    asked = asyncio.create_task(s.fe.complete(prompt([1, 2, 3])))
    await s.engine.asked.wait()
    q = packets(s.fe_log, P.INBOUND)[-1]
    await past(s, interval(q.id.bucket, tmp_path)[1] + 1)     # a nonce in the next interval's first bucket goes with q's
    assert await anchor(url, tmp_path) == 0
    s.engine.go.set()
    await asked
    r = packets(s.fe_log, P.OUTBOUND)[0]
    assert r.reference == q.id
    return q, r


async def challenged_after(s: Stack, url, tmp_path, r: P.Traffic) -> int:
    """A third anchor after the response, then `verify -n 1` on the period
    between the last two anchors: its exit status."""
    await past(s, r.id.bucket)
    assert await anchor(url, tmp_path) == 0
    return await verify(url, tmp_path, "-n", "1")


def interval(bucket, tmp_path) -> tuple[int, int]:
    """The first and last bucket of the stream's interval holding `bucket`."""
    start = bucket - (bucket - anchors(tmp_path)[0].certificate.bkt_start) % N
    return start, start + N - 1


def below_the_period(tmp_path, q, r) -> None:
    """The period, between the last two anchors, holds the response's first
    packet; the interval of the request packet it references lies below it,
    between the first two anchors' intervals."""
    a, b, c = anchors(tmp_path)
    first, last = interval(q.id.bucket, tmp_path)
    assert b.end < r.id.bucket <= c.end
    assert a.end < first and last < b.certificate.bkt_start


def test_a_reference_below_the_period_in_the_stream_verifies(tmp_path, monkeypatch, capsys):
    walked = []
    real = Verifier.stretch

    def stretch(self, before, after, held):
        walked.append((before.certificate.bkt_start, after.certificate.bkt_start))
        return real(self, before, after, held)

    async def main():
        async with gated() as s:
            async with serving(app_for(s)) as url:
                q, r = await answered_across_an_anchor(s, url, tmp_path)
                said(capsys)
                choose(monkeypatch, position(r))
                monkeypatch.setattr(Verifier, "stretch", stretch)
                return q, r, await challenged_after(s, url, tmp_path, r)
    q, r, code = run(main())
    out = said(capsys)
    below_the_period(tmp_path, q, r)
    a, b, c = anchors(tmp_path)
    assert code == 0 and out[-1] == "1/1 verified", out
    assert walked == [(b.certificate.bkt_start, c.certificate.bkt_start),            # the period
                      (a.certificate.bkt_start, b.certificate.bkt_start)]            # the referenced packet's


class Kept:
    """The frontend's log, with a certificate it no longer lists still at hand for its openings."""

    def __init__(self, log, cert):
        self.log, self.certificates = log, log.certificates + [cert]

    def __getattr__(self, name):
        return getattr(self.log, name)


def test_a_reference_into_an_interval_without_the_streams_certificate_fails(tmp_path, monkeypatch, capsys):
    real = api.build_opening

    async def main():
        async with gated() as s:
            async with serving(app_for(s)) as url:
                q, r = await answered_across_an_anchor(s, url, tmp_path)
            said(capsys)
            gone = next(c for c in s.fe_log.certificates if c.covers(q.id.bucket))
            s.fe_log.certificates.remove(gone)                  # not listed from the restart on, still opened under
            monkeypatch.setattr(api, "build_opening", lambda params, log, *at: real(params, Kept(log, gone), *at))
            choose(monkeypatch, position(r))
            async with serving(app_for(s)) as url:
                return q, r, gone, await challenged_after(s, url, tmp_path, r)
    q, r, gone, code = run(main())
    out = said(capsys)
    below_the_period(tmp_path, q, r)
    assert code == 1
    assert out[-3].endswith(f"bucket {r.id.bucket} slot {r.id.slot}: packet {r.id} -> {q.id}: FAILED {{'ref_stream': False}}; "
                            f"{worst(*position(r))}")
    assert gone.bkt_start == interval(q.id.bucket, tmp_path)[0]
    assert out[-2:] == ["failed under the certificate for buckets {}..{}: 1 challenge, check ref_stream".format(
        *interval(r.id.bucket, tmp_path)), "0/1 verified"]


def test_an_inbound_run_says_once_that_its_slots_carry_no_charge(tmp_path, capsys):
    note = "slot charges: none, an inbound slot carries none (only slots in the output direction do)"

    async def main():
        async with Stack(PARAMS) as s:
            async with serving(app_for(s)) as url:
                assert await anchor(url, tmp_path) == 0
                await s.fe.complete(prompt([7, 8, 9]))
                await asyncio.sleep(0.2)
                assert await anchor(url, tmp_path) == 0
                said(capsys)
                assert await verify(url, tmp_path, "-n", "20", "--direction", "inbound") == 0
                inbound = said(capsys)
                assert await verify(url, tmp_path, "-n", "5") == 0
                return inbound, said(capsys)
    inbound, outbound = run(main())
    lines = [line for line in inbound if line.startswith("challenge ")]
    assert inbound.count(note) == 1 and inbound.index(note) < inbound.index(lines[0])
    assert len(lines) == 20 and not any("charge" in line for line in lines)
    assert note not in outbound and all("; charge " in line for line in outbound if line.startswith("challenge "))


# --- the anchor log ------------------------------------------------------------

def test_the_anchor_log_survives_a_cut_last_line(tmp_path):
    path = tmp_path / "anchors.jsonl"
    nonce = bytes(range(16))
    cert = P.Certificate(P.VERSION, PARAMS.device, 40, N, nonce, bytes(32), bytes(32), bytes(32)).signed(MAC)
    log = cli.AnchorLog(str(path))                                      # no file yet: no anchors
    assert (log.anchors, log.nonces) == ([], [])
    log.nonce(nonce)
    log.anchor(Anchor(nonce, cert, 1.0, 2.0, 3))
    with open(path, "a") as f:
        f.write('{"kind": "nonce", "non')                               # a run killed while writing
    log = cli.AnchorLog(str(path))
    assert log.nonces == [nonce] and log.anchors == [Anchor(nonce, cert, 1.0, 2.0, 3)]
    log.nonce(bytes(16))                                                # on a line of its own
    assert cli.AnchorLog(str(path)).nonces == [nonce, bytes(16)]
    with open(path, "a") as f:
        f.write("not json\n")
    log.nonce(bytes(16))
    with pytest.raises(SystemExit, match="line 4: not a line of an anchor log"):         # the cut one is gone
        cli.AnchorLog(str(path))


def test_an_anchor_line_with_charged_loads_and_a_written_one_has_none(tmp_path):
    """An anchor line that carries "charged" loads, the key ignored; an
    anchor written carries none."""
    path = tmp_path / "anchors.jsonl"
    nonce = bytes(range(16))
    cert = P.Certificate(P.VERSION, PARAMS.device, 40, N, nonce, bytes(32), bytes(32), bytes(32)).signed(MAC)
    cli.AnchorLog(str(path)).anchor(Anchor(nonce, cert, 1.0, 2.0, 3))
    written = json.loads(path.read_text())
    assert written == {"kind": "anchor", "nonce": nonce.hex(), "certificate": cert.pack().hex(), "t_sent": 1.0,
                       "t_received": 2.0, "stream": 3}
    with open(path, "a") as f:
        f.write(json.dumps(dict(written, charged=[[0, 49], [60, 69]])) + "\n")
        f.write(json.dumps(dict(written, charged=[])) + "\n")
    assert cli.AnchorLog(str(path)).anchors == [Anchor(nonce, cert, 1.0, 2.0, 3)] * 3


def test_anchor_and_verify_ask_for_their_arguments(tmp_path):
    common = ("--frontend", "http://127.0.0.1:9", "--keys", keys_dir(tmp_path), "--api-key", "k1", *INTERLOCK)
    log = ("--anchor-log", str(tmp_path / "a"))
    assert ilstack("anchor", *common, "--link-mbps", "1000") == 2       # argparse: --anchor-log is required
    assert ilstack("anchor", *common, *log) == 2                        # and so is the link rate
    assert ilstack("anchor", *common, *log, "--link-mbps", "0") == "--link-mbps must be above 0"
    assert ilstack("anchor", *common, *log, "--link-mbps", "1000", "-n", "1") == 2         # it challenges nothing
    assert ilstack("verify", *common) == 2                              # --anchor-log is required
    assert ilstack("verify", *common, *log, "--link-mbps", "1000") == 2  # it charges no time
    assert ilstack("verify", *common, *log, "--between", "1") == 2      # two anchors
    assert ilstack("verify", *common, *log, "--window", "15") == 2


# --- a standing anchor: one each anchoring interval ------------------------------

ROUND = re.compile(r"round at \d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d{3} UTC")      # a round's first line


class Waits:
    """`cli._Waits` stood in for, as the worker thread a test runs `anchor`
    in takes no signals: each wait is slept, and the one after round
    `rounds` stops the run as a TERM would. Each wait records when it was
    asked for and how long, and the anchors the log then holds."""

    def __init__(self, rounds: int, tmp_path):
        self.rounds, self.tmp_path, self.signal = rounds, tmp_path, None
        self.asked: list[tuple[float, float]] = []
        self.logged: list[int] = []

    def __call__(self, seconds: float) -> bool:
        self.asked.append((time.monotonic(), seconds))
        self.logged.append(len(anchors(self.tmp_path)))
        if len(self.asked) == self.rounds:
            self.signal = "SIGTERM"
        else:
            time.sleep(max(seconds, 0.0))
        return self.signal is not None

    def close(self) -> None:
        pass


async def standing(url, tmp_path, monkeypatch, rounds: int, interval: float):
    """`ilstack anchor --anchoring-interval`, stopped after `rounds` rounds: its exit status and its waits."""
    waits = Waits(rounds, tmp_path)
    monkeypatch.setattr(cli, "_Waits", lambda: waits)
    return await anchor(url, tmp_path, "--anchoring-interval", str(interval)), waits


def by_round(out: list[str]) -> list[list[str]]:
    """A standing run's output round by round, each without its first line."""
    assert ROUND.fullmatch(out[0]), out[0]
    rounds = []
    for line in out:
        if ROUND.fullmatch(line):
            rounds.append([])
        else:
            rounds[-1].append(line)
    return rounds


def same_stream(i: int, a: list[Anchor]) -> list[str]:
    """How `anchor` states anchor `i` of the log (`a[i - 1]`), in the stream of the one before, every certificate held."""
    x, y = a[i - 2], a[i - 1]
    return [f"anchor {i}: certificate for buckets {buckets(y)}: stream {y.stream}, the bucket counter moved forward "
            f"at the bucket rate",
            f"chain: {(y.certificate.bkt_start - x.certificate.bkt_start) // N - 1} certificates between the anchors, "
            f"every link holds"]


def test_a_standing_anchor_makes_one_each_round_numbered_in_order_in_one_stream(tmp_path, monkeypatch, capsys):
    """Each round's anchor is in the log when the round ends, for a `verify` beside it."""
    async def main():
        async with Stack(PARAMS) as s:
            await asyncio.sleep(0.3)
            async with serving(app_for(s)) as url:
                return await standing(url, tmp_path, monkeypatch, 4, 0.3)
    code, waits = run(main())
    a = anchors(tmp_path)
    before = a[0].certificate.bkt_start // N
    assert code == 0 and [x.stream for x in a] == [1] * 4 and waits.logged == [1, 2, 3, 4]
    assert by_round(said(capsys)) == [[f"anchor 1: certificate for buckets {buckets(a[0])}: stream 1, the first anchor",
                                       started(before, before)]] + [same_stream(i, a) for i in (2, 3, 4)]
    assert [d["kind"] for d in logged(tmp_path)] == ["nonce", "anchor"] * 4


def test_a_slow_round_is_followed_at_the_next_grid_point_ahead_with_no_burst(tmp_path, monkeypatch, capsys):
    """The second round's nonce is held up past two grid points: the next
    round waits for the grid point after the slow one's end, not one
    passed, and every round keeps to the grid of the first one's start."""
    interval = 0.2

    async def main():
        async with Stack(PARAMS) as s:
            app, nonces = app_for(s), []

            @app.middleware("http")
            async def slow(request, call_next):
                if request.url.path == "/verifier/nonce":
                    nonces.append(time.monotonic())
                    if len(nonces) == 2:
                        await asyncio.sleep(2.5 * interval)
                return await call_next(request)

            await asyncio.sleep(0.3)
            async with serving(app) as url:
                return await standing(url, tmp_path, monkeypatch, 4, interval)
    code, waits = run(main())
    assert code == 0 and len(anchors(tmp_path)) == 4
    assert all(seconds > 0 for _, seconds in waits.asked)              # no round late, none to catch up
    due = [t + seconds for t, seconds in waits.asked]                   # rounds 2.. were to start then
    steps = [(y - x) / interval for x, y in zip(due, due[1:])]
    assert all(abs(k - round(k)) < 0.01 and round(k) >= 1 for k in steps), steps       # on the grid
    assert round(steps[0]) >= 3, steps                                  # the grid points the slow round ran past: skipped


def test_a_round_without_the_frontend_charges_from_the_last_anchor_and_the_next_round_anchors(
        tmp_path, monkeypatch, capsys):
    """Rounds 1 and 3 find no frontend (a port that refuses): the first has
    no anchor to count from, the third charges the time since round 2's
    anchor; round 4 anchors in the same stream, and the run ends with
    status 1."""
    interval = 0.3
    rounds, real = [], cli._Frontend.__call__

    async def main():
        async with Stack(PARAMS) as s:
            await asyncio.sleep(0.3)
            async with serving(app_for(s)) as url:
                return await standing(url, tmp_path, monkeypatch, 4, interval)
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        gone = f"http://127.0.0.1:{closed.getsockname()[1]}"            # a port nothing listens on once closed

    def call(self, path, body=None):
        if path == "/verifier/params":                                  # a round's first request
            rounds.append(path)
        if len(rounds) in (1, 3):
            self = copy.copy(self)
            self.url = gone
        return real(self, path, body)
    monkeypatch.setattr(cli._Frontend, "__call__", call)
    code, waits = run(main())
    a = anchors(tmp_path)
    before = a[0].certificate.bkt_start // N
    first, second, third, fourth = by_round(said(capsys))
    refused = re.compile(r"anchor: no settings from the frontend \(URLError: .+\)")
    assert code == 1 and [x.stream for x in a] == [1, 1] and waits.logged == [0, 1, 1, 2]
    assert refused.fullmatch(first[0]) and first[1:] == ["no earlier anchor to count the time from"]
    assert second == [f"anchor 1: certificate for buckets {buckets(a[0])}: stream 1, the first anchor",
                      started(before, before)]
    assert refused.fullmatch(third[0]) and len(third) == 2
    charged = re.fullmatch(r"stream 1, from its last anchor to now: (\d+\.\d{3}) s charged at the link's full rate, "
                           r"\S+ bits", third[1])
    assert charged and float(charged[1]) >= interval - 0.05, third[1]
    assert fourth == same_stream(2, a)
    assert [d["kind"] for d in logged(tmp_path)] == ["nonce", "anchor"] * 2       # no nonce without the frontend


def test_a_restarted_standing_anchor_numbers_on_from_the_log(tmp_path, monkeypatch, capsys):
    async def main():
        async with Stack(PARAMS) as s:
            await asyncio.sleep(0.3)
            async with serving(app_for(s)) as url:
                first = await standing(url, tmp_path, monkeypatch, 2, 0.3)
                said(capsys)
                await asyncio.sleep(0.2)
                return first, await standing(url, tmp_path, monkeypatch, 2, 0.3)
    (first, _), (second, waits) = run(main())
    a = anchors(tmp_path)
    assert (first, second) == (0, 0) and [x.stream for x in a] == [1] * 4 and waits.logged == [3, 4]
    assert by_round(said(capsys)) == [same_stream(3, a), same_stream(4, a)]


def test_the_anchoring_interval_has_to_be_above_zero(tmp_path):
    common = ("--frontend", "http://127.0.0.1:9", "--keys", keys_dir(tmp_path), "--api-key", "k1", *INTERLOCK,
              "--anchor-log", str(tmp_path / "a"), "--link-mbps", "1000")
    for seconds in ("0", "-1", "nan"):
        assert ilstack("anchor", *common, "--anchoring-interval", seconds) == "--anchoring-interval must be above 0"
    assert ilstack("anchor", *common, "--anchoring-interval", "soon") == 2                 # argparse: not a number
    assert not (tmp_path / "a").exists()


def test_without_an_anchoring_interval_a_run_makes_one_anchor_and_waits_for_nothing(tmp_path, monkeypatch, capsys):
    def waits():
        raise AssertionError("a run of one anchor waits for no signal")
    monkeypatch.setattr(cli, "_Waits", waits)

    async def main():
        async with Stack(PARAMS) as s:
            await asyncio.sleep(0.3)
            async with serving(app_for(s)) as url:
                return await anchor(url, tmp_path)
    assert run(main()) == 0
    a, = anchors(tmp_path)
    before = a.certificate.bkt_start // N
    assert said(capsys) == [f"anchor 1: certificate for buckets {buckets(a)}: stream 1, the first anchor",
                            started(before, before)]                    # no round line


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_a_standing_anchor_process_flushes_each_round_and_stops_on_a_signal(tmp_path, sig):
    """As a process, its output a pipe: the first round's lines come out as
    the round ends, and TERM or INT while it waits for the next ends the
    run with status 0."""
    async def main():
        async with Stack(PARAMS) as s:
            await asyncio.sleep(0.3)
            async with serving(app_for(s)) as url:
                proc = await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "ilstack.cli", "anchor", "--frontend", url, "--keys", keys_dir(tmp_path),
                    "--api-key", "k1", "--anchor-log", str(tmp_path / "anchors.jsonl"), "--link-mbps", "1000",
                    *INTERLOCK, "--anchoring-interval", "60", stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE, cwd=Path(cli.__file__).resolve().parents[1])
                try:
                    lines = [(await proc.stdout.readline()).decode().rstrip("\n") for _ in range(3)]
                    proc.send_signal(sig)
                    rest, err = await proc.communicate()
                finally:
                    if proc.returncode is None:
                        proc.kill()
                        await proc.wait()
                return lines, rest.decode(), err.decode(), proc.returncode
    lines, rest, err, code = run(main())
    a, = anchors(tmp_path)
    before = a.certificate.bkt_start // N
    assert by_round(lines) == [[f"anchor 1: certificate for buckets {buckets(a)}: stream 1, the first anchor",
                                started(before, before)]]
    assert (rest, code) == ("", 0)
    assert f"anchor: {sig.name}, stopped" in err and "Traceback" not in err, err
