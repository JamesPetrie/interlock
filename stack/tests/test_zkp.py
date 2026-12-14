"""The ZKP hook with stub commands: a "prover" that writes the entry's public
values, its token count and some bytes as its proof, a "verifier" that
compares the values with the ones it is handed and reports a U that grows
with the token count."""
import asyncio
import contextlib
import dataclasses
import json
import logging
import math
import os
import sys
import textwrap
import threading
import time
import weakref

import httpx
import pytest
import uvicorn
from fastapi import FastAPI
from harness import EOS, MAC, MASTER, Stack, lock_clocks, prompt, run, stream_of
from test_export import MATERIALS, Fixed, certify, ilstack, packets, position

from ilstack import api, cli, messages as M, packet as P, zkp
from ilstack.api import create_app
from ilstack.tokenizers import MockTokenizer
from ilstack.export import find
from ilstack.verifier import Chain, NotOpened, Opening, Verifier
from ilstack.zkp import Prover, Verdict, check_proof, difference

PARAMS = P.Params(num_slot=8, bkt_num=10, bucket_ms=10)
AUTH = {"Authorization": "Bearer k1"}
PADDING = bytes(range(256)) * 400                           # a proof is binary, and not small
EMPTY = f"charge {math.log2(64 / 63):g} bits (type)"        # what `ilstack verify` says an empty slot is charged
UNPROVEN = "charge 70 bits without the payload (type 6, reference 64)"      # and a filled one, without --zkp-verify
WORST = str(Verifier(MAC, PARAMS).worst_case(P.OUTBOUND, 0, 0))     # and one without an opening that verifies: any slot
NO_PROOF = "charge 11,558 bits (type 6, reference 64, payload 11,488)"  # a filled one opened, its proof not accepted
PER_TOKEN = 3.125                                           # the stub verifier's U per token
ASSUMED = " as the difference of the two, ASSUMING the second proof's U is not overstated"

PROVE = """
    import json, os, stat, sys
    entry_path, proof_path = sys.argv[1:]
    entry = json.load(open(entry_path))
    with open(os.path.join(os.path.dirname(__file__), "seen.jsonl"), "a") as f:
        f.write(json.dumps({"path": entry_path, "mode": stat.S_IMODE(os.stat(entry_path).st_mode),
                            "proof_existed": os.path.exists(proof_path), "entry": entry}) + "\\n")
    with open(proof_path, "wb") as f:
        f.write(json.dumps({k: entry[k] for k in ("H1_in", "H1_out", "H2")}).encode() + b"\\n"
                + b"%d\\n" % len(entry["tokens_out"]) + bytes(range(256)) * 400)
"""
FAIL = """
    import sys
    print("what went wrong, with a secret in it", file=sys.stderr)
    sys.exit(2)
"""
FAIL_BEFORE = """
    import json, sys
    if json.load(open(sys.argv[1]))["proof"] == "before":
        sys.exit(2)
    open(sys.argv[2], "wb").write(b"proof")
"""
CHECK = """
    import json, sys
    proof, values = sys.argv[1:]
    with open(proof, "rb") as f:
        public, tokens = json.loads(f.readline()), int(f.readline())
    values = json.load(open(values))
    if values.pop("model_hash") != "model-1" or values != public:
        sys.exit(1)
    print("U=99 tokens=1")
    print(f"U={3.125 * tokens} tokens={tokens}")
    print("checked")
"""
SLOW = """
    import json, os, sys, time
    start = time.time()
    time.sleep(0.8)
    with open(os.path.join(os.path.dirname(__file__), "times.jsonl"), "a") as f:
        f.write(json.dumps({"run": os.path.basename(__file__), "arg": os.path.basename(sys.argv[1]),
                            "start": start, "end": time.time()}) + "\\n")
"""                                                         # ahead of a stub: a run that takes a while, and says when
FIRST_FAILS = """
    import json, os, sys, time
    entry = json.load(open(sys.argv[1]))
    with open(os.path.join(os.path.dirname(__file__), "seen.jsonl"), "a") as f:
        f.write(json.dumps({"path": sys.argv[1], "entry": entry}) + "\\n")
    if entry["proof"] == "challenged":
        time.sleep(0.3)
        sys.exit(3)
    time.sleep(30)
    open(sys.argv[2], "wb").write(b"proof")
"""


def stub(tmp_path, name, body) -> list[str]:
    path = tmp_path / name
    path.write_text(textwrap.dedent(body))
    return [sys.executable, str(path)]


def seen(tmp_path) -> list[dict]:
    """What the stub prover was run on since the last look, a record per run."""
    path = tmp_path / "seen.jsonl"
    runs = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    path.unlink(missing_ok=True)
    return runs


def timed(tmp_path, run: str) -> list[dict]:
    """The runs of stub `run` with SLOW ahead since the last look, by their start."""
    path = tmp_path / "times.jsonl"
    runs = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
    path.write_text("".join(json.dumps(r) + "\n" for r in runs if r["run"] != run))
    return sorted((r for r in runs if r["run"] == run), key=lambda r: r["start"])


def most_at_once(runs: list[dict]) -> int:
    return max(sum(r["start"] <= t["start"] < r["end"] for r in runs) for t in runs)


def public(proof: bytes) -> dict:
    """The values a stub proof was made for."""
    return json.loads(proof.split(b"\n", 1)[0])


def proven(u: float, tokens: int, two: bool = False) -> str:
    """What `ilstack verify` says of a packet the stub commands proved."""
    def b(x):                                                   # whole bits, thousands separated, from a thousand on
        return f"{x:,.0f}" if x >= 1000 else f"{x:g}"
    return (f"{'2 proofs' if two else 'proof'} ACCEPTED, U {b(u)} bits over {tokens} tokens ({u / tokens:.4f} bits/token)"
            f"{ASSUMED if two else ''}; charge {b(70 + u)} bits (type 6, reference 64, payload {b(u)})")


async def traffic(s: Stack):
    """One short exchange and one whose response takes two packets, certified:
    (the verifier, the position of the short response, of the long one's
    first packet and of its second, an empty position)."""
    await s.fe.complete(prompt([7, 8, 9]))
    s.co.engine = Fixed(list(range(1000, 1500)) + [EOS])
    await s.fe.complete(prompt([1, 2, 3]))
    v = await certify(s)
    short, long_, later = packets(s.fe_log, P.OUTBOUND)
    empty = max(b for c in s.fe_log.certificates for b in range(c.bkt_start, c.bkt_start + c.bkt_num)
                if not s.fe_log.bucket(P.OUTBOUND, b))                           # the latest: after any earlier anchor
    return v, position(short), position(long_), position(later), (empty, 0)


async def reply_to(c: httpx.AsyncClient, where) -> dict:
    """Submit a position, poll for the reply."""
    r = await c.post("/verifier/challenge", headers=AUTH, json={"bucket": where[0], "slot": where[1]})
    assert r.status_code == 200, r.text
    reply = r.json()
    while reply["status"] != "done":
        assert reply == {"id": reply["id"], "status": "pending"}
        await asyncio.sleep(0.01)
        reply = (await c.get(f"/verifier/challenge/{reply['id']}", headers=AUTH)).json()
    return reply


def test_challenge_with_a_proof(tmp_path):
    async def main():
        async with Stack(PARAMS) as s:
            v, short, long_, later, empty = await traffic(s)
            first = len(s.fe_log.bucket(P.OUTBOUND, long_[0])[long_[1]][P.HEADER_SIZE:]) // M.UNIT   # tokens in the long response's first packet
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"))
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                assert (await c.post("/verifier/challenge", json={"bucket": short[0], "slot": short[1]})).status_code == 401
                # a packet: the opening, the packet lists and the proof, together, once the proof is there
                reply = await reply_to(c, short)
                assert reply["error"] is None and reply["proof_before_bytes"] is None
                op = Opening.from_json(reply["opening"])
                assert v.check(op, stream_of(s.fe_log))["verified"] and (op.dir, op.bucket, op.slot) == (P.OUTBOUND, *short)
                r = await c.get(f"/verifier/challenge/{reply['id']}/proof", headers=AUTH)
                assert r.status_code == 200 and r.headers["content-type"] == "application/octet-stream"
                assert len(r.content) == reply["proof_bytes"] and r.content.endswith(PADDING)
                assert (await c.get(f"/verifier/challenge/{reply['id']}/proof")).status_code == 401
                assert (await c.get(f"/verifier/challenge/{reply['id']}/proof-before", headers=AUTH)).status_code == 404
                # the lists check out, and give the values the proof was made for
                lists = v.check_chain(op, Chain.from_json(reply["chain"]), stream_of(s.fe_log))
                assert lists["verified"] and lists["values"] == [public(r.content)]
                # the command got the export, once, in a file for its owner only that is gone again
                (run_,) = seen(tmp_path)
                assert run_["mode"] == 0o600 and not run_["proof_existed"] and not os.path.exists(run_["path"])
                entry = run_["entry"]
                assert entry["proof"] == "challenged" and entry["tokens_out"] == [9, 8, 7, EOS]
                # with that one exchange's key, and not the master secret
                assert entry["key_material"] in MATERIALS and "counter" not in entry and MASTER.hex() not in json.dumps(run_)
                assert os.listdir(tmp_path / "proofs") == [reply["id"] + ".proof"]
                # no packet: the opening alone, at once
                r = (await c.post("/verifier/challenge", headers=AUTH, json={"bucket": empty[0], "slot": empty[1]})).json()
                assert r["status"] == "done" and r["error"] is None
                assert r["proof_bytes"] is None and r["proof_before_bytes"] is None and r["chain"] is None
                op = Opening.from_json(r["opening"])
                assert op.hit.index is None and v.check(op, stream_of(s.fe_log))["verified"]
                assert (await c.get(f"/verifier/challenge/{r['id']}/proof", headers=AUTH)).status_code == 404
                assert seen(tmp_path) == []
                # the first packet of a longer response: one proof, of that packet
                reply = await reply_to(c, long_)
                assert reply["error"] is None and reply["proof_bytes"] and reply["proof_before_bytes"] is None
                (run_,) = seen(tmp_path)
                assert run_["entry"]["proof"] == "challenged" and run_["entry"]["tokens_out"] == list(range(1000, 1000 + first))
                assert len(Chain.from_json(reply["chain"]).response) == 1
                # a later packet: two proofs, of the response with the packet and of the response before it
                reply = await reply_to(c, later)
                assert reply["error"] is None
                op = Opening.from_json(reply["opening"])
                assert v.check(op, stream_of(s.fe_log))["verified"] and (op.bucket, op.slot) == later
                whole, before = seen(tmp_path)
                assert (whole["entry"]["proof"], before["entry"]["proof"]) == ("challenged", "before")
                assert whole["entry"]["tokens_out"] == list(range(1000, 1500)) + [EOS]
                assert before["entry"]["tokens_out"] == list(range(1000, 1000 + first))
                assert whole["entry"]["tokens_in"] == before["entry"]["tokens_in"] == prompt([1, 2, 3])
                assert whole["path"] != before["path"] and not os.path.exists(whole["path"]) and not os.path.exists(before["path"])
                assert before["mode"] == 0o600 and not before["proof_existed"] and MASTER.hex() not in json.dumps([whole, before])
                proofs = [await c.get(f"/verifier/challenge/{reply['id']}/{name}", headers=AUTH) for name in ("proof", "proof-before")]
                assert [r.status_code for r in proofs] == [200, 200]
                assert [len(r.content) for r in proofs] == [reply["proof_bytes"], reply["proof_before_bytes"]]
                assert (await c.get(f"/verifier/challenge/{reply['id']}/proof-before")).status_code == 401
                lists = v.check_chain(op, Chain.from_json(reply["chain"]), stream_of(s.fe_log))
                assert lists["verified"] and lists["values"] == [public(r.content) for r in proofs]
                assert lists["values"][0]["H1_out"] != lists["values"][1]["H1_out"]
                assert {reply["id"] + ".proof", reply["id"] + ".before.proof"} < set(os.listdir(tmp_path / "proofs"))
                assert len(os.listdir(tmp_path / "proofs")) == 4                # and no entry
                # what cannot be asked
                for where in ((short[0], -1), (short[0], s.params.num_slot), (-1, 0)):
                    r = await c.post("/verifier/challenge", headers=AUTH, json={"bucket": where[0], "slot": where[1]})
                    assert r.status_code == 400, r.text
                assert (await c.get("/verifier/challenge/nope", headers=AUTH)).status_code == 404
                assert (await c.get("/verifier/challenge/nope/proof", headers=AUTH)).status_code == 404
                assert (await c.get("/verifier/challenge/nope/proof-before", headers=AUTH)).status_code == 404
            prover.close()
    run(main())


def test_a_challenge_that_does_not_open_is_answered_so(tmp_path):
    async def main():
        async with Stack(PARAMS) as s:
            v, short, long_, later, _ = await traffic(s)
            (first,) = find(s.fe_log, *later).request                   # the long exchange's request: a packet
            raw = s.fe_log.get(first.id)
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"))
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                async def counted():
                    return (await c.get("/health")).json()["frontend"]["not_opened"]

                def answered(reply, reason):
                    """A finished reply that is the not-opened answer alone."""
                    assert reply == {"id": reply["id"], "status": "done", "not_opened": reply["not_opened"]}
                    assert reply["not_opened"].startswith(reason), reply["not_opened"]
                    return True

                async def at_once(where) -> dict:
                    r = await c.post("/verifier/challenge", headers=AUTH, json={"bucket": where[0], "slot": where[1]})
                    assert r.status_code == 200, r.text
                    return r.json()

                # beyond every certificate: at once
                last = s.fe_log.certificates[-1]
                far = last.bkt_start + last.bkt_num + 1000
                assert answered(await at_once((far, 0)), f"no certificate covers bucket {far}") and await counted() == 1
                # a packet of the request changed in the log after its certificate: the log no longer gives INWARD.
                # The second packet of the response opens, and the lists do not: the reply comes in place of proofs
                changed = bytearray(raw)
                changed[-1] ^= 1
                s.fe_log.record(bytes(changed))
                where = f"the request packet in bucket {first.id.bucket} slot {first.id.slot}"
                assert answered(await reply_to(c, later), f"{where}: the log does not reproduce the inward commitment")
                assert await counted() == 2
                # the first packet of the response references that packet itself: at once
                assert answered(await at_once(long_), f"{where}: the log does not reproduce the inward commitment")
                assert await counted() == 3
                # that packet gone from the log: in place of proofs
                s.fe_log.remove(first.id)
                assert answered(await reply_to(c, later), f"{where} is not in the log") and await counted() == 4
                # no prover run, no proof; and the log as it was opens and proves again
                assert seen(tmp_path) == [] and os.listdir(tmp_path / "proofs") == []
                s.fe_log.record(raw)
                reply = await reply_to(c, later)
                assert reply["error"] is None and v.check(Opening.from_json(reply["opening"]), stream_of(s.fe_log))["verified"]
                assert await counted() == 4 and len(seen(tmp_path)) == 2
                # an empty or filled position that opens is no such answer
                assert NotOpened.given(reply) is None
            prover.close()
    run(main())


def test_prover_command_that_fails(tmp_path):
    async def main():
        async with Stack(PARAMS) as s:
            v, short, _, later, _ = await traffic(s)
            for name, body, where, error in (
                    ("fail.py", FAIL, short, "the prover command failed (exit status 2)"),
                    ("idle.py", "pass", short, "the prover command wrote no proof"),
                    ("fail.py", FAIL, later, "the prover command failed (exit status 2)"),
                    # the second of two runs: no proof of the two is left
                    ("half.py", FAIL_BEFORE, later, "the prover command failed (exit status 2), for the response before the packet")):
                prover = Prover(s.params, s.fe_log, stub(tmp_path, name, body), str(tmp_path / "proofs"))
                app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                    reply = await reply_to(c, where)
                    assert reply["error"] == error and reply["proof_bytes"] is None      # and nothing the command said
                    assert reply["proof_before_bytes"] is None and reply["chain"] is None
                    assert v.check(Opening.from_json(reply["opening"]), stream_of(s.fe_log))["verified"]
                    assert (await c.get(f"/verifier/challenge/{reply['id']}/proof", headers=AUTH)).status_code == 404
                    assert (await c.get(f"/verifier/challenge/{reply['id']}/proof-before", headers=AUTH)).status_code == 404
                prover.close()
                assert os.listdir(tmp_path / "proofs") == []                             # no entry and no proof left behind
            # a first packet needs no second run
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "half.py", FAIL_BEFORE), str(tmp_path / "proofs"))
            reply = await asyncio.to_thread(prover.submit, *short)
            while reply["status"] != "done":
                await asyncio.sleep(0.01)
                reply = prover.reply(reply["id"])
            assert reply["error"] is None and reply["proof_bytes"] == 5
            prover.close()
            os.unlink(tmp_path / "proofs" / (reply["id"] + ".proof"))
            prover = Prover(s.params, s.fe_log, [str(tmp_path / "no-such-command")], str(tmp_path / "proofs"))
            reply = await asyncio.to_thread(prover.submit, *short)
            while reply["status"] != "done":
                await asyncio.sleep(0.01)
                reply = prover.reply(reply["id"])
            assert reply["error"] == "the prover command could not be run"
            prover.close()
            assert os.listdir(tmp_path / "proofs") == []                                 # no entry left behind
    run(main())


async def answered(prover: Prover, where) -> dict:
    """Submit a position to the prover, wait for the reply."""
    reply = await asyncio.to_thread(prover.submit, *where)
    while reply["status"] != "done":
        await asyncio.sleep(0.01)
        reply = prover.reply(reply["id"])
    return reply


def test_prover_runs_side_by_side(tmp_path):
    """`workers`: how many runs of the prover command go at once. With one,
    one after the other in the order sent; with two, the entries of a
    challenge side by side, and those of the challenges after it; the
    replies are the same."""
    async def main():
        async with Stack(PARAMS) as s:
            _, short, long_, later, _ = await traffic(s)
            replies = {}
            for workers in (1, 2):
                prover = Prover(s.params, s.fe_log, stub(tmp_path, "slow.py", SLOW + PROVE),
                                str(tmp_path / f"proofs-{workers}"), workers=workers)
                ids = [(await asyncio.to_thread(prover.submit, *where))["id"] for where in (later, short, long_)]
                while not all(prover.reply(i)["status"] == "done" for i in ids):
                    await asyncio.sleep(0.01)
                replies[workers] = [{k: v for k, v in prover.reply(i).items() if k != "id"} for i in ids]
                prover.close()
                runs = timed(tmp_path, "slow.py")
                assert len(runs) == 4 and most_at_once(runs) == workers
                made = [(r["entry"]["proof"], len(r["entry"]["tokens_out"])) for r in seen(tmp_path)]
                if workers == 1:                                    # in the order sent, the packet's entry first
                    order = made
                    assert [p for p, _ in made] == ["challenged", "before", "challenged", "challenged"]
                else:
                    assert sorted(made) == sorted(order)
                    # the challenges after the first: theirs side by side too
                    a, b = (next(r for r in runs if r["arg"] == i + ".entry.json") for i in ids[1:])
                    assert a["start"] < b["end"] and b["start"] < a["end"]
            assert replies[1] == replies[2] and all(r["error"] is None for r in replies[2])
            assert replies[2][0]["proof_before_bytes"] and replies[2][1]["proof_before_bytes"] is None
            with pytest.raises(ValueError):
                Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"), workers=0)
    run(main(), timeout=60)


def test_prover_one_of_two_runs_failing_side_by_side(tmp_path):
    async def main():
        async with Stack(PARAMS) as s:
            v, _, _, later, _ = await traffic(s)

            async def reply(name, body, workers) -> dict:
                prover = Prover(s.params, s.fe_log, stub(tmp_path, name, body), str(tmp_path / "proofs"), workers=workers)
                r = await answered(prover, later)
                prover.close()
                assert r["proof_bytes"] is None and r["proof_before_bytes"] is None and r["chain"] is None
                assert v.check(Opening.from_json(r["opening"]), stream_of(s.fe_log))["verified"]
                assert os.listdir(tmp_path / "proofs") == []                         # no entry and no proof left behind
                return r

            # the second fails: the error is the same, one after the other or side by side
            for workers in (1, 2):
                r = await reply("half.py", FAIL_BEFORE, workers)
                assert r["error"] == "the prover command failed (exit status 2), for the response before the packet"
            # the first fails: one after the other, the second is not run; side by side, it is stopped, and the
            # error is the first's own
            for workers in (1, 2):
                started = time.monotonic()
                r = await reply("first.py", FIRST_FAILS, workers)
                assert r["error"] == "the prover command failed (exit status 3)"
                assert time.monotonic() - started < 15                          # the second's run would take 30 s
                made = [e["entry"]["proof"] for e in seen(tmp_path)]
                assert made == ["challenged"] if workers == 1 else "challenged" in made
    run(main(), timeout=60)


@pytest.mark.parametrize("workers", [1, 2])
def test_finished_replies_are_kept_up_to_a_number(tmp_path, workers):
    async def main():
        async with Stack(PARAMS) as s:
            _, short, _, later, _ = await traffic(s)
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"), keep=2,
                            workers=workers)
            ids = []
            for where in (short, later, later, short):
                reply = await asyncio.to_thread(prover.submit, *where)
                while prover.reply(reply["id"])["status"] != "done":
                    await asyncio.sleep(0.01)
                ids.append(reply["id"])
            assert [prover.reply(i) is not None for i in ids] == [False, False, True, True]
            assert [prover.proof(i, before=True) is not None for i in ids] == [False, False, True, False]
            # an old reply's proofs go with it, both of them
            assert sorted(os.listdir(tmp_path / "proofs")) == sorted([ids[2] + ".proof", ids[2] + ".before.proof", ids[3] + ".proof"])
            prover.close()
    run(main())


def test_without_a_prover_command():
    async def main():
        async with Stack(PARAMS) as s:
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"})
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
                assert (await c.post("/verifier/challenge", headers=AUTH, json={"bucket": 0, "slot": 0})).status_code == 501
                assert (await c.get("/verifier/challenge/abc", headers=AUTH)).status_code == 404
                assert (await c.get("/verifier/challenge/abc/proof-before", headers=AUTH)).status_code == 404
    run(main())


def test_verify_command_verdict_and_u(tmp_path):
    proof = tmp_path / "a.proof"
    proof.write_bytes(b"proof")
    values = {"H1_in": "aa", "H1_out": "bb", "H2": "cc", "model_hash": "m"}

    def check(body):
        return check_proof(stub(tmp_path, "check.py", body), str(proof), values, timeout=20)

    handed = f"""
        import json, sys
        assert sys.argv[1] == {str(proof)!r} and json.load(open(sys.argv[2])) == {values!r}
    """
    v = check(handed + "    print('U=3 tokens=2')\n        print('U=7 tokens=4')\n        print('done')")
    assert v.accepted and (v.u_bits, v.tokens) == (7.0, 4) and str(v) == "proof ACCEPTED, U 7 bits over 4 tokens (1.7500 bits/token)"
    v = check("print('U=0.25')")
    assert v.accepted and (v.u_bits, v.tokens) == (0.25, None) and str(v) == "proof ACCEPTED, U 0.25 bits"
    for silent in ("pass", "print('U = 7')", "print('U=many tokens=4')", "print('U=nan')", "print('the U=7 of it')"):
        v = check(silent)                                                       # exit status 0 without U: no proof
        assert not v.accepted and v.u_bits is None and str(v) == "proof REJECTED (the verify command reported no U)"
    v = check("import sys\nprint('U=7 tokens=4')\nsys.exit(3)")                # the exit status decides, whatever is printed
    assert not v.accepted and v.u_bits is None and str(v) == "proof REJECTED (exit status 3)"
    # a command that cannot be run, is ended by a signal or runs out of time: rejected too, with the reason
    v = check_proof([str(tmp_path / "no-such-command")], str(proof), values)
    assert not v.accepted and v.status is None and str(v).startswith("proof REJECTED (the verify command could not be run: ")
    v = check("import os, signal\nos.kill(os.getpid(), signal.SIGKILL)")
    assert not v.accepted and v.status is None and str(v) == "proof REJECTED (the verify command was ended by signal 9)"
    start = time.monotonic()
    v = check_proof(stub(tmp_path, "slow.py", "import time\ntime.sleep(30)"), str(proof), values, timeout=0.5)
    assert not v.accepted and v.status is None and str(v) == "proof REJECTED (the verify command did not end in 0.5 s)"
    assert time.monotonic() - start < 10


def test_the_u_of_two_proofs_is_their_difference():
    whole, before = Verdict(True, 0, 40.0, 16), Verdict(True, 0, 27.5, 12)
    d = difference(whole, before)
    assert d.accepted and (d.u_bits, d.tokens) == (12.5, 4)
    assert str(d) == "2 proofs ACCEPTED, U 12.5 bits over 4 tokens (3.1250 bits/token)" + ASSUMED      # and says what it rests on
    d = difference(whole, Verdict(True, 0, 27.5))                               # no token count from one: none
    assert (d.u_bits, d.tokens) == (12.5, None) and str(d) == "2 proofs ACCEPTED, U 12.5 bits" + ASSUMED
    d = difference(before, whole)                                               # never below nothing
    assert d.accepted and (d.u_bits, d.tokens) == (0, None)
    with pytest.raises(ValueError):                                             # an accepted proof always has a U
        Verdict(True, 0)
    # both have to be accepted
    assert difference(Verdict(False, 3), before) == Verdict(False, 3)
    d = difference(whole, Verdict(False, 3))
    assert not d.accepted and d.u_bits is None
    assert str(d) == "proof REJECTED (the proof of the response before the packet: exit status 3)"
    d = difference(whole, Verdict(False, 0, problem="the verify command reported no U"))
    assert str(d) == "proof REJECTED (the proof of the response before the packet: the verify command reported no U)"


# --- `ilstack verify` against a frontend over HTTP ---------------------------------

@contextlib.asynccontextmanager
async def serving(app):
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
        if task.done():
            task.result()
    try:
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        await task


def choose(monkeypatch, *positions):
    """The verifier's next challenges: these positions, in the output direction."""
    it = iter(positions)
    monkeypatch.setattr(Verifier, "select", lambda self, coverage, direction: (P.OUTBOUND, *next(it)))


def keys_dir(tmp_path):
    (tmp_path / "keys").mkdir(exist_ok=True)
    (tmp_path / "keys" / "mac.key").write_text(MAC.hex() + "\n")
    return str(tmp_path / "keys")


INTERLOCK = ("--num-slot", str(PARAMS.num_slot), "--bkt-num", str(PARAMS.bkt_num), "--bucket-ms", str(PARAMS.bucket_ms),
             "--device", str(PARAMS.device))                                   # the verifier's own settings: the test stack's


async def verify(url, tmp_path, *more):
    return await asyncio.to_thread(ilstack, "verify", "--frontend", url, "--keys", keys_dir(tmp_path), "--api-key", "k1",
                                   "--poll", "0.02", "--anchor-log", str(tmp_path / "anchors.jsonl"), *INTERLOCK, *more)


async def anchor(url, tmp_path, *more):
    return await asyncio.to_thread(ilstack, "anchor", "--frontend", url, "--keys", keys_dir(tmp_path), "--api-key", "k1",
                                   "--anchor-log", str(tmp_path / "anchors.jsonl"), "--link-mbps", "1000",
                                   *INTERLOCK, *more)


async def anchored(url, tmp_path):
    """An anchor by `ilstack anchor`: the first one made while the stack is
    idle, so that the start check passes; the next one closes the period
    `verify` challenges by default."""
    assert await anchor(url, tmp_path) == 0


def test_ilstack_verify_with_proofs(tmp_path, monkeypatch, capsys):
    check = " ".join(stub(tmp_path, "check.py", CHECK))

    async def main():
        async with Stack(PARAMS) as s:
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"))
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
            sent = []

            @app.middleware("http")
            async def record(request, call_next):
                if request.method == "POST" and request.url.path.startswith("/verifier/"):
                    sent.append((request.url.path, json.loads(await request.body())))
                return await call_next(request)

            async with serving(app) as url:
                await anchored(url, tmp_path)
                _, short, long_, later, empty = await traffic(s)
                await anchored(url, tmp_path)
                first = len(s.fe_log.bucket(P.OUTBOUND, long_[0])[long_[1]][P.HEADER_SIZE:]) // M.UNIT   # tokens in the long response's first packet
                rest = 501 - first
                # a packet and an empty position: opening and proof for the one, the opening for the other
                choose(monkeypatch, short, empty)
                capsys.readouterr()
                assert await verify(url, tmp_path, "-n", "2", "--zkp-verify", check, "--model-hash", "model-1") == 0
                out = capsys.readouterr().out.splitlines()
                assert out[-3].startswith(f"challenge 1: bucket {short[0]} slot {short[1]}: packet ")
                assert out[-3].endswith(": VERIFIED; proof ACCEPTED, U 12.5 bits over 4 tokens (3.1250 bits/token); "
                                        "charge 82.5 bits (type 6, reference 64, payload 12.5)")
                assert out[-2] == f"challenge 2: bucket {empty[0]} slot {empty[1]}: empty: VERIFIED; {EMPTY}"
                assert out[-1] == "2/2 verified; 1 of 1 packets proven"
                # the prover was sent the positions and nothing else
                assert [b for path, b in sent if path == "/verifier/challenge"] == [
                    {"bucket": short[0], "slot": short[1]}, {"bucket": empty[0], "slot": empty[1]}]
                assert not any(path == "/verifier/open" for path, _ in sent)
                # another model hash: the verify command says no, and that is the verdict
                choose(monkeypatch, short)
                assert await verify(url, tmp_path, "-n", "1", "--zkp-verify", check, "--model-hash", "model-2") == 1
                out = capsys.readouterr().out.splitlines()
                assert out[-3].endswith(": VERIFIED; proof REJECTED (exit status 1); " + NO_PROOF)  # failed, the payload at its most
                assert out[-1] == "0/1 verified; 0 of 1 packets proven"
                assert out[-2].endswith(": 1 challenge, proof REJECTED (exit status 1)")          # the failures summed up
                # a verify command that says yes without a U: no proof, and the packet is not proven
                choose(monkeypatch, short)
                mute = " ".join(stub(tmp_path, "mute.py", "print('ACCEPT')"))
                assert await verify(url, tmp_path, "-n", "1", "--zkp-verify", mute, "--model-hash", "model-1") == 1
                out = capsys.readouterr().out.splitlines()
                assert out[-3].endswith(": VERIFIED; proof REJECTED (the verify command reported no U); " + NO_PROOF)
                assert out[-2].endswith(": 1 challenge, proof REJECTED (the verify command reported no U)")
                assert out[-1] == "0/1 verified; 0 of 1 packets proven"
                # a response of two packets. Its first: one proof, charged for that packet's tokens. Its second: two
                # proofs, charged the difference, which is that packet's tokens again, and the report says what it assumes
                seen(tmp_path)
                choose(monkeypatch, long_, later)
                assert await verify(url, tmp_path, "-n", "2", "--zkp-verify", check, "--model-hash", "model-1") == 0
                out = capsys.readouterr().out.splitlines()
                assert out[-3].endswith(": VERIFIED; " + proven(PER_TOKEN * first, first))
                assert out[-2].endswith(": VERIFIED; " + proven(PER_TOKEN * rest, rest, two=True))
                assert out[-1] == "2/2 verified; 2 of 2 packets proven"
                assert [r["entry"]["proof"] for r in seen(tmp_path)] == ["challenged", "challenged", "before"]
                assert [b for path, b in sent[-2:]] == [{"bucket": long_[0], "slot": long_[1]}, {"bucket": later[0], "slot": later[1]}]
                # with the second proof refused, the packet is not proven
                choose(monkeypatch, later)
                refuse = " ".join(stub(tmp_path, "refuse.py", f"""
                    import sys
                    if open(sys.argv[1], "rb").read().split(b"\\n")[1] == b"{first}":
                        sys.exit(4)
                    print("U=7 tokens=2")
                """))
                assert await verify(url, tmp_path, "-n", "1", "--zkp-verify", refuse, "--model-hash", "model-1") == 1
                out = capsys.readouterr().out.splitlines()
                assert out[-3].endswith(": VERIFIED; proof REJECTED (the proof of the response before the packet: exit status 4); "
                                        + NO_PROOF)
                assert out[-2].endswith(": 1 challenge, proof REJECTED (the proof of the response before the packet: exit status 4)")
                assert out[-1] == "0/1 verified; 0 of 1 packets proven"
                # proofs are kept where asked, with the values they were checked against
                choose(monkeypatch, short, later)
                kept = tmp_path / "kept"
                assert await verify(url, tmp_path, "-n", "2", "--zkp-verify", check, "--model-hash", "model-1",
                                    "--proof-dir", str(kept)) == 0
                name = f"challenge-1-bucket-{short[0]}-slot-{short[1]}.proof"
                two = [f"challenge-2-bucket-{later[0]}-slot-{later[1]}{part}.proof" for part in ("", ".before")]
                assert sorted(os.listdir(kept)) == sorted(n + end for n in [name] + two for end in ("", ".values.json"))
                assert (kept / name).read_bytes().endswith(PADDING)
                assert sorted(json.loads((kept / (name + ".values.json")).read_text())) == ["H1_in", "H1_out", "H2", "model_hash"]
                whole, before = (json.loads((kept / (n + ".values.json")).read_text()) for n in two)
                assert whole["H1_out"] != before["H1_out"] and {k: v for k, v in whole.items() if k != "H1_out"} == {
                    k: v for k, v in before.items() if k != "H1_out"}
                assert [dict(public((kept / n).read_bytes()), model_hash="model-1") for n in two] == [whole, before]
                # the two flags go together, and with the output direction
                assert "--model-hash" in await verify(url, tmp_path, "--zkp-verify", check)
                assert "output direction" in await verify(url, tmp_path, "--zkp-verify", check, "--model-hash", "m",
                                                          "--direction", "inbound")
            prover.close()
    run(main(), timeout=60)


def test_ilstack_verify_polls_for_a_reply_before_it_waits(tmp_path, monkeypatch, capsys):
    """A reply that is finished at the first poll is taken then, not a
    --poll later."""
    check = " ".join(stub(tmp_path, "check.py", CHECK))
    real = Prover.submit

    def submit(self, bucket, slot):                             # sent back once the reply is finished
        r = real(self, bucket, slot)
        while r["status"] == "pending" and self.reply(r["id"])["status"] != "done":
            time.sleep(0.01)
        return r

    async def main():
        async with Stack(PARAMS) as s:
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"))
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
            async with serving(app) as url:
                await anchored(url, tmp_path)
                _, short, _, _, _ = await traffic(s)
                await anchored(url, tmp_path)
                choose(monkeypatch, short)
                monkeypatch.setattr(Prover, "submit", submit)
                capsys.readouterr()
                start = time.monotonic()
                assert await verify(url, tmp_path, "-n", "1", "--zkp-verify", check, "--model-hash", "model-1",
                                    "--poll", "60") == 0
                assert time.monotonic() - start < 30
                assert capsys.readouterr().out.splitlines()[-1] == "1/1 verified; 1 of 1 packets proven"
            prover.close()
    run(main(), timeout=120)


def test_ilstack_verify_checks_side_by_side(tmp_path, monkeypatch, capsys):
    """--zkp-jobs: how many runs of the verify command go at once. Every
    challenge is sent before a reply is waited for; with two, a later
    packet's two proofs are checked side by side; the lines are those of one
    after the other, in the challenges' order."""
    check = " ".join(stub(tmp_path, "slow-check.py", SLOW + CHECK))

    async def main():
        async with Stack(PARAMS) as s:
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"), workers=2)
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
            asked = []

            @app.middleware("http")
            async def record(request, call_next):
                if request.url.path.startswith("/verifier/challenge"):
                    asked.append(request.method)
                return await call_next(request)

            async def lines(jobs, *where, command=check, model="model-1", status=0) -> list[str]:
                """The report of challenges at `where`, with `jobs` runs of the verify command at once."""
                choose(monkeypatch, *where)
                capsys.readouterr()
                del asked[:]
                assert await verify(url, tmp_path, "-n", str(len(where)), "--zkp-verify", command, "--model-hash", model,
                                    "--zkp-jobs", str(jobs)) == status
                assert asked[:len(where)] == ["POST"] * len(where)              # all sent before a reply is asked for
                return [line for line in capsys.readouterr().out.splitlines()
                        if line.startswith(("challenge ", "failed under ")) or " verified" in line]

            async with serving(app) as url:
                await anchored(url, tmp_path)
                _, short, long_, later, empty = await traffic(s)
                await anchored(url, tmp_path)
                first = len(s.fe_log.bucket(P.OUTBOUND, long_[0])[long_[1]][P.HEADER_SIZE:]) // M.UNIT
                rest = 501 - first
                # a later packet's two proofs: side by side with two
                out = {}
                for jobs in (1, 2):
                    out[jobs] = await lines(jobs, later)
                    runs = timed(tmp_path, "slow-check.py")
                    assert len(runs) == 2 and most_at_once(runs) == jobs
                assert out[1] == out[2] and out[2][0].endswith(": VERIFIED; " + proven(PER_TOKEN * rest, rest, two=True))
                # several challenges: the lines in the challenges' order, whichever check ended first
                for jobs in (1, 2):
                    out[jobs] = await lines(jobs, later, short, empty, long_)
                    runs = timed(tmp_path, "slow-check.py")
                    assert len(runs) == 4 and most_at_once(runs) == jobs
                assert out[1] == out[2]
                assert [": ".join(line.split(": ")[:2]) for line in out[2][:4]] == [
                    f"challenge {i}: bucket {b} slot {sl}" for i, (b, sl) in enumerate((later, short, empty, long_), 1)]
                assert out[2][0].endswith(": VERIFIED; " + proven(PER_TOKEN * rest, rest, two=True))
                assert out[2][1].endswith(": VERIFIED; " + proven(12.5, 4))
                assert out[2][2].endswith(f": empty: VERIFIED; {EMPTY}")
                assert out[2][3].endswith(": VERIFIED; " + proven(PER_TOKEN * first, first))
                assert out[2][4:] == ["4/4 verified; 3 of 3 packets proven"]
                # one of the two proofs not accepted: the same verdict and charge, one after the other or side by side
                refuse = " ".join(stub(tmp_path, "refuse.py", f"""
                    import sys
                    if open(sys.argv[1], "rb").read().split(b"\\n")[1] == b"{first}":
                        sys.exit(4)
                    print("U=7 tokens=2")
                """))
                for command, model, why in (
                        (refuse, "model-1", "the proof of the response before the packet: exit status 4"),
                        (check, "model-2", "exit status 1")):                   # both refused: the first's
                    for jobs in (1, 2):
                        out[jobs] = await lines(jobs, later, command=command, model=model, status=1)
                    assert out[1] == out[2]
                    assert out[2][0].endswith(f": VERIFIED; proof REJECTED ({why}); " + NO_PROOF)
                    assert out[2][1].endswith(f": 1 challenge, proof REJECTED ({why})")
                    assert out[2][2] == "0/1 verified; 0 of 1 packets proven"
                timed(tmp_path, "slow-check.py")
                # the prover's run for the response before the packet fails, the other's side by side: the reply's error
                prover.command = stub(tmp_path, "half.py", FAIL_BEFORE)
                out[2] = await lines(2, later)
                assert out[2][0].endswith(": VERIFIED; NOT PROVEN (the prover command failed (exit status 2), for the "
                                          "response before the packet); " + NO_PROOF)
                assert out[2][1] == "0/1 verified, 1 not proven; 0 of 1 packets proven"
            prover.close()
    run(main(), timeout=120)


def test_ilstack_verify_keeps_no_reply_it_has_checked(tmp_path, monkeypatch, capsys):
    """Many challenges: a reply that comes whole (an empty slot) is checked
    as it comes and not kept, so the replies held at once stay a few however
    many challenges there are (an opening's reply carries the digests of its
    certificate's every bucket: a hundred KB with a thousand)."""
    check = " ".join(stub(tmp_path, "check.py", CHECK))
    real, lock = cli._Frontend.__call__, threading.Lock()
    held = [0, 0]                                               # challenge replies held now, the most at once

    class Reply(dict):                                          # a dict that can be watched for its end
        pass

    def gone():
        with lock:
            held[0] -= 1

    def call(self, path, body=None):
        got = real(self, path, body)
        if path == "/verifier/challenge" and isinstance(got, dict):
            got = Reply(got)
            weakref.finalize(got, gone)
            with lock:
                held[0] += 1
                held[1] = max(held)
        return got

    async def main():
        async with Stack(PARAMS) as s:
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"))
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
            async with serving(app) as url:
                await anchored(url, tmp_path)
                start = len(s.fe_log.certificates)
                await traffic(s)
                await anchored(url, tmp_path)
                empty = [(b, slot) for c in s.fe_log.certificates[start:] for b in range(c.bkt_start, c.bkt_start + c.bkt_num)
                         if not s.fe_log.bucket(P.OUTBOUND, b) for slot in range(PARAMS.num_slot)]
                assert len(empty) >= 100
                choose(monkeypatch, *empty)
                monkeypatch.setattr(cli._Frontend, "__call__", call)
                capsys.readouterr()
                assert await verify(url, tmp_path, "-n", str(len(empty)), "--zkp-verify", check, "--model-hash", "model-1") == 0
                assert capsys.readouterr().out.splitlines()[-1] == f"{len(empty)}/{len(empty)} verified; 0 of 0 packets proven"
                assert 0 < held[1] <= 4, held
            prover.close()
    run(main(), timeout=60)


def test_ilstack_verify_challenges_a_position_drawn_again_once(tmp_path, monkeypatch, capsys):
    """A position drawn more than once is challenged once, its proof made
    once; each of its draws is a line and a count of its own, with that
    challenge's outcome."""
    check = " ".join(stub(tmp_path, "check.py", CHECK))

    async def main():
        async with Stack(PARAMS) as s:
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"))
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
            sent = []

            @app.middleware("http")
            async def record(request, call_next):
                if request.method == "POST" and request.url.path in ("/verifier/challenge", "/verifier/open"):
                    sent.append((request.url.path, json.loads(await request.body())))
                return await call_next(request)

            async def lines(n, *more, status=0) -> list[str]:
                """The challenges' lines and what follows them, each line without its "challenge N: " first."""
                capsys.readouterr()
                del sent[:]
                assert await verify(url, tmp_path, "-n", str(n), *more) == status
                out = capsys.readouterr().out.splitlines()
                first = next(k for k, line in enumerate(out) if line.startswith("challenge "))
                assert [line.split(": ", 1)[0] for line in out[first:first + n]] == [f"challenge {i}" for i in range(1, n + 1)]
                return [line.split(": ", 1)[1] for line in out[first:first + n]] + out[first + n:]

            async with serving(app) as url:
                await anchored(url, tmp_path)
                _, short, _, _, empty = await traffic(s)
                await anchored(url, tmp_path)
                zkp_ = ("--zkp-verify", check, "--model-hash", "model-1")
                # a packet drawn three times and an empty position twice: two challenges, one proof
                seen(tmp_path)
                choose(monkeypatch, short, empty, short, empty, short)
                out = await lines(5, *zkp_)
                assert out[0] == out[2] == out[4] and out[1] == out[3]
                assert out[0].startswith(f"bucket {short[0]} slot {short[1]}: packet ")
                assert out[0].endswith(": VERIFIED; " + proven(12.5, 4))
                assert out[1] == f"bucket {empty[0]} slot {empty[1]}: empty: VERIFIED; {EMPTY}"
                assert out[5:] == ["5/5 verified; 3 of 3 packets proven"]
                assert sent == [("/verifier/challenge", {"bucket": short[0], "slot": short[1]}),
                                ("/verifier/challenge", {"bucket": empty[0], "slot": empty[1]})]
                assert [r["entry"]["proof"] for r in seen(tmp_path)] == ["challenged"]
                # a proof not accepted: each draw fails and pays, and counts among the failures
                choose(monkeypatch, short, short)
                out = await lines(2, *zkp_[:-1], "model-2", status=1)
                assert out[0] == out[1] and out[0].endswith(": VERIFIED; proof REJECTED (exit status 1); " + NO_PROOF)
                assert out[2].endswith(": 2 challenges, proof REJECTED (exit status 1)")
                assert out[3:] == ["0/2 verified; 0 of 2 packets proven"]
                assert len(sent) == 1
                # without --zkp-verify: one opening asked for
                choose(monkeypatch, short, short)
                out = await lines(2)
                assert out[0] == out[1] and out[0].endswith(": VERIFIED; " + UNPROVEN) and out[2:] == ["2/2 verified"]
                assert sent == [("/verifier/open", {"dir": P.OUTBOUND, "bucket": short[0], "slot": short[1]})]
            prover.close()
    run(main(), timeout=60)


KILLED_CHECK = """
    import json, os, signal, sys
    with open(os.path.join(os.path.dirname(__file__), "checked.jsonl"), "a") as f:
        f.write(json.dumps(sys.argv[1]) + "\\n")
    os.kill(os.getpid(), signal.SIGKILL)
"""


def test_ilstack_verify_rejects_a_proof_its_check_does_not_accept(tmp_path, monkeypatch, capsys):
    """A check that ends without an accept, here a verify command ended by a
    signal, rejects the proof: the line says why, the charge is a rejected
    proof's, and the run goes on. A verify command whose program is not
    found is refused before any challenge is sent."""
    check = " ".join(stub(tmp_path, "check.py", KILLED_CHECK))
    why = "the verify command was ended by signal 9"

    async def main():
        async with Stack(PARAMS) as s:
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"))
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
            sent = []

            @app.middleware("http")
            async def record(request, call_next):
                if request.method == "POST" and request.url.path.startswith("/verifier/"):
                    sent.append(request.url.path)
                return await call_next(request)

            async with serving(app) as url:
                await anchored(url, tmp_path)
                _, short, long_, later, empty = await traffic(s)
                await anchored(url, tmp_path)
                first = len(s.fe_log.bucket(P.OUTBOUND, long_[0])[long_[1]][P.HEADER_SIZE:]) // M.UNIT
                # both packets' checks are ended by a signal: each rejected and charged so, every challenge checked
                choose(monkeypatch, empty, short, later)
                capsys.readouterr()
                assert await verify(url, tmp_path, "-n", "3", "--zkp-verify", check, "--model-hash", "model-1") == 1
                out = [line for line in capsys.readouterr().out.splitlines()
                       if line.startswith("challenge ") or " verified" in line]
                assert out[0] == f"challenge 1: bucket {empty[0]} slot {empty[1]}: empty: VERIFIED; {EMPTY}"
                for k, (b, sl) in ((2, short), (3, later)):
                    assert out[k - 1].startswith(f"challenge {k}: bucket {b} slot {sl}: packet ")
                    assert out[k - 1].endswith(f": VERIFIED; proof REJECTED ({why}); " + NO_PROOF)
                assert out[3] == "1/3 verified; 0 of 2 packets proven"
                assert len((tmp_path / "checked.jsonl").read_text().splitlines()) == 2
                # the proof of the response before the packet: the same, one after the other or side by side
                before = " ".join(stub(tmp_path, "before.py", f"""
                    import os, signal, sys
                    if open(sys.argv[1], "rb").read().split(b"\\n")[1] == b"{first}":
                        os.kill(os.getpid(), signal.SIGKILL)
                    print("U=7 tokens=2")
                """))
                for jobs in ("1", "2"):
                    choose(monkeypatch, later)
                    capsys.readouterr()
                    assert await verify(url, tmp_path, "-n", "1", "--zkp-verify", before, "--model-hash", "model-1",
                                        "--zkp-jobs", jobs) == 1
                    out = capsys.readouterr().out.splitlines()
                    assert out[-3].endswith(f": VERIFIED; proof REJECTED (the proof of the response before the packet: "
                                            f"{why}); " + NO_PROOF)
                    assert out[-2].endswith(f": 1 challenge, proof REJECTED (the proof of the response before the "
                                            f"packet: {why})")
                    assert out[-1] == "0/1 verified; 0 of 1 packets proven"
                # a program that is not found: refused at the start, nothing challenged
                del sent[:]
                missing = str(tmp_path / "no-such-check")
                said = await verify(url, tmp_path, "-n", "1", "--zkp-verify", f"{missing} --flag", "--model-hash", "m")
                assert isinstance(said, str) and repr(missing) in said and said.endswith("; nothing challenged")
                assert "is not found or not executable" in await verify(url, tmp_path, "--zkp-verify", " ",
                                                                        "--model-hash", "m")
                assert sent == []
            prover.close()
    run(main(), timeout=120)


def test_the_verinf_verify_command_rejects_what_it_does_not_accept(tmp_path, monkeypatch, capsys):
    """zkp-verify.py: exit status 1 and one line saying why, both when
    verify_proof does not accept the proof and when the proof could not be
    checked."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("zkp_verify", os.path.join(VERINF, "zkp-verify.py"))
    zv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(zv)
    for k in ("LIGERO_VERIFY_PROOF", "IL_VERINF"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(zv.Reject, match="^verify_proof is not known: "):
        zv.verify_proof("p", None, "d")
    monkeypatch.setenv("LIGERO_VERIFY_PROOF", str(tmp_path / "no-such-command"))
    with pytest.raises(zv.Reject, match="^verify_proof could not be run: "):
        zv.verify_proof("p", None, "d")
    exe = tmp_path / "verify_proof"
    monkeypatch.setenv("LIGERO_VERIFY_PROOF", str(exe))
    for body, outcome in (("print('rust_verify: ACCEPT')", None),
                          ("print('[XX ] the opening')\nraise SystemExit(1)", "^verify_proof does not accept the proof "
                                                                               r"\(exit status 1; failed: the opening\)$"),
                          ("import os, signal\nos.kill(os.getpid(), signal.SIGKILL)", "^verify_proof was ended by signal 9$")):
        exe.write_text(f"#!{sys.executable}\n{body}\n")
        exe.chmod(0o755)
        if outcome is None:
            assert zv.verify_proof("p", None, "d") is None
        else:
            with pytest.raises(zv.Reject, match=outcome):
                zv.verify_proof("p", None, "d")
    # the command: its exit status and its one line
    def main(*argv):
        status = zv.main(list(argv))
        return status, capsys.readouterr().err
    assert main("a") == (1, "zkp-verify: REJECT: the command line is not two files (usage: zkp-verify.py <proof> "
                            "<values.json>)\n")
    status, err = main(str(tmp_path / "none.proof"), str(tmp_path / "none.json"))
    assert status == 1 and err.startswith("zkp-verify: REJECT: the files cannot be read (") and err.count("\n") == 1
    (tmp_path / "v.json").write_text("[]")
    assert main("p", str(tmp_path / "v.json")) == (1, "zkp-verify: REJECT: the values are not an object\n")

    def broken(*_):
        raise RuntimeError("a bug")
    monkeypatch.setattr(zv, "check", broken)
    assert main("p", "v") == (1, "zkp-verify: REJECT: an error of zkp-verify.py's own (RuntimeError: a bug)\n")


def test_ilstack_verify_with_replies_that_do_not_hold(tmp_path, monkeypatch, capsys):
    check = " ".join(stub(tmp_path, "check.py", CHECK))
    real = zkp._Job.reply

    def replies(change):
        """The prover's finished replies, changed."""
        def reply(job):
            r = real(job)
            if r["chain"] is not None:
                change(r)
            return r
        monkeypatch.setattr(zkp._Job, "reply", reply)

    async def main():
        async with Stack(PARAMS) as s:
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"))
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)

            async def last(where) -> str:
                """A challenge that fails after its opening verified: its line, without the charge, which is the
                opened slot's with its payload at its most."""
                choose(monkeypatch, where)
                assert await verify(url, tmp_path, "-n", "1", "--zkp-verify", check, "--model-hash", "model-1") == 1
                out = capsys.readouterr().out.splitlines()
                assert out[-1] == "0/1 verified; 0 of 1 packets proven"
                assert out[-2].startswith("failed under the certificate for buckets ") and ": 1 challenge, " in out[-2]
                assert out[-3].endswith("; " + NO_PROOF)
                return out[-3].removesuffix("; " + NO_PROOF)

            async def unproven(*where) -> list[str]:
                """Challenges whose replies hold no proof: neither verified nor failed, the exit status theirs not to
                change. Their lines."""
                choose(monkeypatch, *where)
                assert await verify(url, tmp_path, "-n", str(len(where)), "--zkp-verify", check, "--model-hash",
                                    "model-1") == 0
                out = capsys.readouterr().out.splitlines()
                assert not any(line.startswith("failed under ") for line in out)
                return out[-1 - len(where):]

            async with serving(app) as url:
                await anchored(url, tmp_path)
                _, short, long_, later, _ = await traffic(s)
                await anchored(url, tmp_path)
                # a later packet with one proof only: not proven, charged as opened with its payload at its most; the
                # first packet of a response needs one, and is proven
                replies(lambda r: r.update(proof_before_bytes=None))
                *lines, summary = await unproven(short, later)
                assert lines[0].endswith(": VERIFIED; " + proven(12.5, 4))
                assert lines[1].endswith(": VERIFIED; NOT PROVEN (no proof of the response before the packet in the reply); "
                                         + NO_PROOF)
                assert summary == "1/2 verified, 1 not proven; 1 of 2 packets proven"
                # no proof named in the reply, and the prover's error
                replies(lambda r: r.update(proof_bytes=None, proof_before_bytes=None))
                line, summary = await unproven(short)
                assert line.endswith(": VERIFIED; NOT PROVEN (no proof in the reply); " + NO_PROOF)
                assert summary == "0/1 verified, 1 not proven; 0 of 1 packets proven"
                replies(lambda r: r.update(chain=None, proof_bytes=None, proof_before_bytes=None, error="the prover failed"))
                line, summary = await unproven(later)
                assert line.endswith(": VERIFIED; NOT PROVEN (the prover failed); " + NO_PROOF)
                assert summary == "0/1 verified, 1 not proven; 0 of 1 packets proven"
                # lists that are not the packet's chain: the earlier packet of the response left out, so that one
                # proof would do and the whole response be charged as... nothing the verifier accepts
                replies(lambda r: r.update(chain=dict(r["chain"], response=r["chain"]["response"][1:])))
                assert (await last(later)).endswith(": VERIFIED; packet lists FAILED {'chain_links': False}")
                # the request's list from another exchange
                other = {}
                replies(lambda r: other.update(r["chain"]))
                choose(monkeypatch, short)
                assert await verify(url, tmp_path, "-n", "1", "--zkp-verify", check, "--model-hash", "model-1") == 0
                replies(lambda r: r.update(chain=dict(r["chain"], request=other["request"])))
                assert (await last(long_)).endswith(": VERIFIED; packet lists FAILED {'chain_links': False}")
                # no lists, or something else in their place
                for chain in ({"response": []}, "lists", {"response": [{}], "request": []}):
                    replies(lambda r: r.update(chain=chain))
                    assert (await last(short)).endswith(": VERIFIED; no packet lists with the proof")
                # a ciphertext that is not the opened packet's
                def flip(r):
                    packet = r["chain"]["response"][-1]
                    packet["ciphertext"] = packet["ciphertext"][:-2] + ("00" if packet["ciphertext"][-2:] != "00" else "01")
                replies(flip)
                assert (await last(later)).endswith(": VERIFIED; packet lists FAILED {'response1_ciphertext': False}")
                # a proof that is shorter than the reply says
                replies(lambda r: r.update(proof_bytes=r["proof_bytes"] + 1))
                line = await last(short)
                assert ": VERIFIED; proof download cut short (" in line and line.endswith(" bytes)")
                # the two proofs the other way round: each is checked against its own values
                monkeypatch.setattr(zkp._Job, "reply", real)
                way = Prover.proof
                monkeypatch.setattr(Prover, "proof", lambda self, id, before=False: way(self, id, not before))
                replies(lambda r: r.update(proof_bytes=r["proof_before_bytes"], proof_before_bytes=r["proof_bytes"]))
                assert (await last(later)).endswith(": VERIFIED; proof REJECTED (exit status 1)")
            prover.close()
    run(main(), timeout=60)


def test_ilstack_verify_with_full_packets(tmp_path, monkeypatch, capsys):
    check = " ".join(stub(tmp_path, "check.py", CHECK))

    async def main():
        fmt = MockTokenizer().format(64, packet_tokens=16)                      # --packet-tokens: every response packet is full
        async with Stack(PARAMS, fmt=fmt) as s:
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"))
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
            async with serving(app) as url:
                await anchored(url, tmp_path)
                since = await lock_clocks(s)                                    # a response of several packets
                await s.fe.complete(prompt(range(1000, 1039)))                  # the EOS is in the third packet
                await certify(s)
                await anchored(url, tmp_path)
                response = [position(p) for p in packets(s.fe_log, P.OUTBOUND, since)]
                assert len(response) == 3
                choose(monkeypatch, *response)
                capsys.readouterr()
                assert await verify(url, tmp_path, "-n", "3", "--zkp-verify", check, "--model-hash", "model-1") == 0
                out = capsys.readouterr().out.splitlines()
                # every packet is charged for its own tokens, whichever packet of the response it is
                assert out[-4].endswith(": VERIFIED; " + proven(50, 16))
                assert out[-3].endswith(": VERIFIED; " + proven(50, 16, two=True))
                assert out[-2].endswith(": VERIFIED; " + proven(50, 16, two=True))
                assert out[-1] == "3/3 verified; 3 of 3 packets proven"
                assert [(r["entry"]["proof"], len(r["entry"]["tokens_out"])) for r in seen(tmp_path)] == [
                    ("challenged", 16), ("challenged", 32), ("before", 16), ("challenged", 48), ("before", 32)]
            prover.close()
    run(main(), timeout=60)


def test_ilstack_verify_at_named_positions(tmp_path, monkeypatch, capsys, caplog):
    """`--position`: the positions a tester names, taken from the frontend's
    line for the exchange, are the challenges; nothing is drawn."""
    caplog.set_level(logging.INFO, logger="ilstack.frontend")
    check = " ".join(stub(tmp_path, "check.py", CHECK))

    def drawn(self, coverage, direction):
        raise AssertionError("a position drawn")

    async def main():
        async with Stack(PARAMS) as s:
            prover = Prover(s.params, s.fe_log, stub(tmp_path, "prove.py", PROVE), str(tmp_path / "proofs"))
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"}, prover=prover)
            sent = []

            @app.middleware("http")
            async def record(request, call_next):
                if request.method == "POST" and request.url.path in ("/verifier/challenge", "/verifier/open"):
                    sent.append((request.url.path, json.loads(await request.body())))
                return await call_next(request)

            async with serving(app) as url:
                await anchored(url, tmp_path)
                _, short, long_, later, empty = await traffic(s)
                await anchored(url, tmp_path)
                # the frontend names each exchange's positions
                asked = [position(p) for p in packets(s.fe_log, P.INBOUND)]
                lines = [r.getMessage() for r in caplog.records if r.getMessage().startswith("exchange under pair ")]
                assert [line.split(": ", 1)[1] for line in lines] == [
                    f"request at {asked[0][0]}:{asked[0][1]} (inbound), response at {short[0]}:{short[1]} (outbound)",
                    f"request at {asked[1][0]}:{asked[1][1]} (inbound), response at {long_[0]}:{long_[1]} "
                    f"{later[0]}:{later[1]} (outbound)"]
                named = lines[0].split("response at ")[1].split()[0]
                monkeypatch.setattr(Verifier, "select", drawn)
                capsys.readouterr()
                # a packet and an empty position, in that order: the packet's proof is the one asked for
                seen(tmp_path)
                assert await verify(url, tmp_path, "--position", named, "--position", f"{empty[0]}:{empty[1]}",
                                    "--zkp-verify", check, "--model-hash", "model-1") == 0
                out = capsys.readouterr().out.splitlines()
                assert out[-4] == "positions: the 2 named with --position, not drawn: a test aid, no sample of the stream"
                assert out[-3].startswith(f"challenge 1: bucket {short[0]} slot {short[1]}: packet ")
                assert out[-3].endswith(": VERIFIED; " + proven(12.5, 4))
                assert out[-2] == f"challenge 2: bucket {empty[0]} slot {empty[1]}: empty: VERIFIED; {EMPTY}"
                assert out[-1] == "2/2 verified; 1 of 1 packets proven"
                assert sent == [("/verifier/challenge", {"bucket": short[0], "slot": short[1]}),
                                ("/verifier/challenge", {"bucket": empty[0], "slot": empty[1]})]
                assert [(r["entry"]["proof"], len(r["entry"]["tokens_out"])) for r in seen(tmp_path)] == [("challenged", 4)]
                # in the run's direction
                assert await verify(url, tmp_path, "--direction", "inbound", "--position", f"{asked[0][0]}:{asked[0][1]}") == 0
                out = capsys.readouterr().out.splitlines()
                assert out[-2].startswith(f"challenge 1: bucket {asked[0][0]} slot {asked[0][1]}: packet ")
                assert out[-2].endswith(": VERIFIED") and out[-1] == "1/1 verified"
                assert sent[-1] == ("/verifier/open", {"dir": P.INBOUND, "bucket": asked[0][0], "slot": asked[0][1]})
                # a bucket no draw could give, after the newest anchor or before the period: refused, nothing challenged
                del sent[:]
                for before, where, later in (([f"{empty[0]}:{empty[1]}"], f"{short[0] + 10 ** 6}:0", False),
                                             ([], named, True)):
                    if later:                                                   # the next period: after the exchanges
                        await anchored(url, tmp_path)
                    refused = await verify(url, tmp_path, *(x for b in before for x in ("--position", b)), "--position", where)
                    out = capsys.readouterr().out.splitlines()
                    low, top = map(int, next(line for line in out if line.startswith("range: buckets ")).split()[2]
                                   .rstrip(",").split(".."))
                    assert refused == (f"--position {where}: not a position a draw could give, whose bucket lies in the "
                                       f"range; the range: buckets {low}..{top}; nothing challenged")
                    assert not any(line.startswith("challenge ") for line in out)
                assert sent == []
                # a slot past the bucket's, and the two ways of choosing at once
                assert await verify(url, tmp_path, "--position", f"{empty[0]}:{PARAMS.num_slot}") == (
                    f"--position {empty[0]}:{PARAMS.num_slot}: a bucket has slots 0..{PARAMS.num_slot - 1} (--num-slot)")
                capsys.readouterr()
                assert await verify(url, tmp_path, "-n", "1", "--position", named) == 2
                assert "not allowed with argument" in capsys.readouterr().err
                assert await verify(url, tmp_path, "--position", "7") == 2
                assert "not BUCKET:SLOT" in capsys.readouterr().err
                assert sent == []
            prover.close()
    run(main(), timeout=60)


def test_ilstack_verify_without_a_verify_command(tmp_path, monkeypatch, capsys):
    async def main():
        async with Stack(PARAMS) as s:
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"})         # and a frontend without a prover command
            async with serving(app) as url:
                await anchored(url, tmp_path)
                _, short, long_, _, empty = await traffic(s)
                await anchored(url, tmp_path)
                choose(monkeypatch, short, long_, empty)
                capsys.readouterr()
                assert await verify(url, tmp_path, "-n", "3") == 0
                out = capsys.readouterr().out.splitlines()
                assert out[-4].startswith(f"challenge 1: bucket {short[0]} slot {short[1]}: packet ")
                assert out[-4].endswith(": VERIFIED; " + UNPROVEN) and out[-3].endswith(": VERIFIED; " + UNPROVEN)
                assert out[-2].endswith(": empty: VERIFIED; " + EMPTY) and out[-1] == "3/3 verified"
                # the fill chance is the verifier's to set
                choose(monkeypatch, short, empty)
                assert await verify(url, tmp_path, "-n", "2", "--fill-chance", "0.25") == 0
                out = capsys.readouterr().out.splitlines()
                assert out[-3].endswith(": VERIFIED; charge 66 bits without the payload (type 2, reference 64)")
                assert out[-2].endswith(f": empty: VERIFIED; charge {math.log2(4 / 3):g} bits (type)")
                assert "--fill-chance" in await verify(url, tmp_path, "--fill-chance", "0")
                assert "--fill-chance" in await verify(url, tmp_path, "--fill-chance", "1")
                # asking this frontend for proofs says what is missing
                choose(monkeypatch, short)
                check = " ".join(stub(tmp_path, "check.py", CHECK))
                assert "no prover command" in await verify(url, tmp_path, "-n", "1", "--zkp-verify", check, "--model-hash", "m")
                # an opening of another position is no answer to the challenge
                real = api.build_opening
                monkeypatch.setattr(api, "build_opening", lambda params, log, d, bucket, slot: real(params, log, d, *empty))
                choose(monkeypatch, short)
                assert await verify(url, tmp_path, "-n", "1") == 1
                out = capsys.readouterr().out.splitlines()
                assert out[-3].endswith("empty: FAILED {'position': False}; " + WORST) and out[-1] == "0/1 verified"
                assert out[-2].endswith(": 1 challenge, check position")
    run(main(), timeout=60)


def reporting(report):
    """A frontend that answers /verifier/params with `report` and nothing
    else, and the requests it was sent."""
    app, asked = FastAPI(), []

    @app.middleware("http")
    async def record(request, call_next):
        asked.append((request.method, request.url.path))
        return await call_next(request)

    @app.get("/verifier/params")
    async def params():
        return report
    return app, asked


@pytest.mark.parametrize("name, theirs", [("num_slot", 4), ("bkt_num", 20), ("bucket_ms", 1.0), ("device", 7)])
def test_anchor_and_verify_stop_on_other_interlock_settings(tmp_path, name, theirs):
    """A frontend that reports other interlock settings than the verifier's
    own: `anchor` and `verify` say which, and ask for nothing more."""
    ours = dict(num_slot=PARAMS.num_slot, bkt_num=PARAMS.bkt_num, bucket_ms=PARAMS.bucket_ms, device=PARAMS.device)
    report = dict(ours, s_max=PARAMS.s_max, token_unit=PARAMS.token_unit, capacity=PARAMS.capacity, version=P.VERSION)
    report[name] = theirs
    flag = "--" + name.replace("_", "-")

    async def main():
        app, asked = reporting(report)
        async with serving(app) as url:
            for command, cmd, nothing in ((anchor, "anchor", "anchored"), (verify, "verify", "challenged")):
                said = await command(url, tmp_path)
                assert said == (f"{cmd}: the frontend reports other interlock settings than this verifier's; nothing "
                                f"{nothing}:\n  {name}: this verifier's "
                                f"{float(ours[name]) if name == 'bucket_ms' else ours[name]} ({flag}), the frontend's {theirs}")
            # the same with the verifier's own value set to the frontend's: on to the anchor (which this one cannot
            # make), and to the anchor log (which holds no period)
            assert await anchor(url, tmp_path, flag, str(theirs)) == 1
            assert (await verify(url, tmp_path, "-n", "4", flag, str(theirs))).startswith("verify: the anchor log holds 0 ")
            params, nonce = ("GET", "/verifier/params"), ("POST", "/verifier/nonce")
            assert asked == [params, params, params, nonce, params]
            # a reply without the settings
            app, asked = reporting([])
        async with serving(app) as url:
            said = await verify(url, tmp_path)
            assert said.count("the frontend's None") == 4 and asked == [("GET", "/verifier/params")]
    run(main(), timeout=30)


def test_a_frontend_cannot_narrow_the_slots_drawn(tmp_path, monkeypatch, capsys):
    """The slot drawn is below the verifier's own NUM_SLOT. A frontend that
    reports fewer slots, and opens no others, is stopped before an anchor
    or a challenge."""
    real, drawn = Verifier.select, []

    def select(self, coverage, direction):
        drawn.append((self.params, real(self, coverage, direction)))
        return P.OUTBOUND, *empty
    monkeypatch.setattr(Verifier, "select", select)

    async def main():
        nonlocal empty
        async with Stack(PARAMS) as s:
            app = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"})
            async with serving(app) as url:
                await anchored(url, tmp_path)
            *_, empty = await traffic(s)
            honest = s.fe.params
            s.fe.params = dataclasses.replace(honest, num_slot=4)                # fewer slots, reported and opened
            narrow = create_app(s.fe, MockTokenizer(), "mock-model", {"k1"})
            s.fe.params = honest
            posted = []

            @narrow.middleware("http")
            async def record(request, call_next):
                if request.method == "POST":
                    posted.append(request.url.path)
                return await call_next(request)
            async with serving(narrow) as url:
                for said in (await anchor(url, tmp_path), await verify(url, tmp_path, "-n", "8")):
                    assert "num_slot: this verifier's 8 (--num-slot), the frontend's 4" in said
                assert posted == [] and drawn == []                             # no anchor, no draw, no challenge
            async with serving(app) as url:
                await anchored(url, tmp_path)
                capsys.readouterr()
                assert await verify(url, tmp_path, "-n", "32") == 0
                assert capsys.readouterr().out.splitlines()[-1] == "32/32 verified"
            assert {params for params, _ in drawn} == {PARAMS}                   # the verifier's own
            slots = {slot for _, (_, _, slot) in drawn}
            assert max(slots) >= 4 and slots <= set(range(PARAMS.num_slot))
    empty = None
    run(main(), timeout=60)


# --- deploy/verinf: the key module and the prover command for VerInf ---------

VERINF = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy", "verinf")
SBATCH = """\
    import json, os, sys, time
    # a stand-in for `sbatch --wait`: the job's work, done here; a proof that tells what it was run on
    export = dict(kv.split("=", 1) for kv in next(a for a in sys.argv if a.startswith("--export=ALL,"))[13:].split(","))
    print(4242, flush=True)
    time.sleep(0.5)
    with open(os.path.join(export["ZKP_DIR"], "driver.args"), "rb") as f:
        args = [a.decode() for a in f.read().split(b"\\0")[:-1]]
    with open(os.path.join(export["ZKP_DIR"], "proof.json"), "w") as f:
        json.dump({"argv": sys.argv[1:], "export": export, "args": args, "submitted": os.environ.get("IL_SUBMITTED"),
                   "entry": json.load(open(os.path.join(export["ZKP_DIR"], "entry.json")))}, f)
    """


def test_the_verinf_key_module_and_prover_command(tmp_path, monkeypatch):
    """The key module answers the entry's key material, whatever the nonce. The
    prover command turns an entry into the driver's arguments and one
    `sbatch --wait` with the site's GPU options (deploy/submit.sh), in a
    directory of its own per call, and hands the proof over."""
    import importlib.util
    import shlex
    import subprocess

    from ilstack.export import export_entries, write_entry

    entries = []

    async def main():
        async with Stack(PARAMS) as s:
            await s.fe.complete(prompt([7, 8, 9]))
            await certify(s)
            (resp,) = packets(s.fe_log, P.OUTBOUND)
            entries.extend(export_entries(s.fe_log, *position(resp)))
    run(main())
    (entry,) = entries
    path = tmp_path / "entry.json"
    write_entry(str(path), entry)
    assert "counter" not in entry
    # the key module: the entry's key material, whatever the nonce
    spec = importlib.util.spec_from_file_location("ilk_crypto", os.path.join(VERINF, "ilk_crypto.py"))
    ic = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(ic)
    monkeypatch.setenv("ILK_ENTRY", str(path))
    km, key, iv_in, iv_out = ic.derive(ic.load_psk(), bytes(8))
    assert km.hex() == entry["key_material"] and km.hex() in MATERIALS and (key + iv_in + iv_out) == km
    assert ic.key_commit(km).hex() == entry["H2"]
    for nonce in (bytes.fromhex("0000000000000001"), b"\xff" * 8, bytes(4)):
        assert ic.derive(ic.load_psk(), nonce) == (km, key, iv_in, iv_out)
    # and it still refuses an entry whose key material is short, has equal IVs, or does not give its H2
    for bad in (dict(entry, key_material=entry["key_material"][:-2]),
                dict(entry, key_material=km[:16].hex() + km[16:28].hex() * 2, H2=ic.key_commit(km[:16] + km[16:28] * 2).hex()),
                dict(entry, H2="00" * 32)):
        write_entry(str(path), bad)
        with pytest.raises(ValueError):
            ic.load_psk()
    write_entry(str(path), entry)
    # the prover command's checks take an entry without a counter
    spec = importlib.util.spec_from_file_location("zkp_prove", os.path.join(VERINF, "zkp-prove.py"))
    zp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(zp)
    assert zp.driver_args(entry)[zp.driver_args(entry).index("--nonce") + 1] == "00" * 8
    # the prover command, dry: the driver's arguments and the submission
    (tmp_path / "bin").mkdir()
    fake = tmp_path / "bin" / "sbatch"
    fake.write_text(f"#!{sys.executable}\n" + textwrap.dedent(SBATCH))
    fake.chmod(0o755)
    work = tmp_path / "work"
    site = tmp_path / "site.sh"
    site.write_text("IL_GPU_PARTITION=gpu-part\nIL_GPU_NODE=gpu-0\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith("IL_")}
    env.update(ZKP_WORK=str(work), PATH=f"{fake.parent}{os.pathsep}{os.environ['PATH']}", IL_SITE=str(site))
    prove = [sys.executable, os.path.join(VERINF, "zkp-prove.py")]
    job_file = os.path.join(VERINF, "zkp-prove.sbatch")
    done = subprocess.run(prove + ["--dry-run", str(path), str(tmp_path / "p")], env=env, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    driver, submit = done.stdout.splitlines()[1], done.stdout.splitlines()[2]
    args = ["--request", ",".join(map(str, entry["tokens_in"])), "--response", ",".join(map(str, entry["tokens_out"])),
            "--t-queries", "10", "--ui-s-b", "64", "--nonce", "00" * 8,
            "--key-commit", entry["H2"], "--ct-in", entry["ct_in"], "--ct-out", entry["ct_out"]]
    assert shlex.split(driver)[2:] == args + ["--proof-out", "<node-local>/proof.json"]
    assert shlex.split(submit)[:4] == ["submit:", os.path.join(os.path.dirname(VERINF), "submit.sh"), job_file, "--wait"]
    assert not os.path.exists(tmp_path / "p") and os.listdir(work) == ["logs"]
    # two calls at once: a directory each, the proofs handed over, nothing left behind
    calls = [subprocess.Popen(prove + [str(path), str(tmp_path / f"proof{i}")], env=env, stderr=subprocess.PIPE, text=True)
             for i in range(2)]
    assert [c.wait(30) for c in calls] == [0, 0]
    proofs = [json.loads((tmp_path / f"proof{i}").read_text()) for i in range(2)]
    assert all(p["args"] == args and p["entry"] == entry and p["export"]["ILK_APP"] == VERINF for p in proofs)
    assert all(p["argv"][:3] == ["--partition=gpu-part", "--nodelist=gpu-0", "--wait"] and p["argv"][-1] == job_file
               and p["submitted"] == "zkp-prove.sbatch" for p in proofs)                   # the site's options first
    assert proofs[0]["export"]["ZKP_DIR"] != proofs[1]["export"]["ZKP_DIR"]
    lines = [line for c in calls for line in c.stderr.read().splitlines() if line.startswith("zkp-prove: job 4242 (")]
    assert len(lines) == 2 and all(", with the packet), log " in line for line in lines)     # it names the entry's proof
    assert os.listdir(work) == ["logs"]
    # without a site nothing is submitted, and the line says why
    done = subprocess.run(prove + [str(path), str(tmp_path / "p")], env=dict(env, IL_SITE=""), capture_output=True,
                          text=True)
    assert done.returncode == 1 and "site.sh: IL_SITE is not set; " in done.stderr and not os.path.exists(tmp_path / "p")
    assert "the job failed" in done.stderr and os.listdir(work) == ["logs"]
    # an entry whose parts disagree is no work for the GPU
    bad = dict(entry, H1_out="00" * 32)
    write_entry(str(path), bad)
    done = subprocess.run(prove + [str(path), str(tmp_path / "p")], env=env, capture_output=True, text=True)
    assert done.returncode == 1 and "H1_out" in done.stderr and not os.path.exists(tmp_path / "p")


SRUN = """\
    import json, os, signal, subprocess, sys
    # a stand-in for srun: its options up to the command, the command run here as the job, which scancel finds by name
    args, opts = sys.argv[1:], {}
    while args and args[0].startswith("-"):
        k, _, v = args.pop(0).partition("=")
        opts[k] = v
    jobs = os.environ["FAKE_JOBS"]
    with open(os.path.join(jobs, "srun.jsonl"), "a") as f:
        f.write(json.dumps({"opts": opts, "cmd": args, "slurm": sorted(k for k in os.environ if k.startswith("SLURM_"))}) + "\\n")
    if os.environ.get("FAKE_NO_JOB"):
        print("srun: error: Unable to allocate resources: Invalid node name specified", file=sys.stderr)
        sys.exit(1)
    child = subprocess.Popen(args, cwd=opts["--chdir"])
    with open(os.path.join(jobs, opts["--job-name"]), "w") as f:
        f.write(str(child.pid))
    stopped = []
    def stop(signum, _frame):           # as srun: the signal on to the job, then the end with it, waited for below (a
        stopped.append(signum)          # wait in here can run inside that wait, which holds the lock it would take)
        child.terminate()
    signal.signal(signal.SIGTERM, stop)
    rc = child.wait()
    if stopped:
        sys.exit(128 + stopped[0])
    if rc:
        print("srun: error: node-1: task 0: Exited with exit code %d" % rc, file=sys.stderr)
    sys.exit(rc if rc > 0 else 1 if rc else 0)
    """
SCANCEL = """\
    import os, signal, sys
    jobs = os.environ["FAKE_JOBS"]
    with open(os.path.join(jobs, "scancel.log"), "a") as f:
        f.write(" ".join(sys.argv[1:]) + "\\n")
    for a in sys.argv[1:]:
        if a.startswith("--name="):
            try:
                os.kill(int(open(os.path.join(jobs, a[7:])).read()), signal.SIGTERM)
            except (OSError, ValueError):
                pass
    """
JOB_CHECK = """\
    import json, os, sys, time
    # a stand-in for zkp-verify.py: what it was run on, then a verdict
    with open(os.path.join(os.environ["FAKE_JOBS"], "check.json"), "w") as f:
        json.dump([os.getcwd()] + sys.argv[1:], f)
    time.sleep(float(os.environ.get("FAKE_CHECK", "0")))
    if os.environ.get("FAKE_REJECT"):
        print("zkp-verify: REJECT: the proof does not verify", file=sys.stderr)
        sys.exit(1)
    print("U=12.5 tokens=3")
    """


def test_the_check_in_a_slurm_job(tmp_path):
    """zkp-verify-job.sh: zkp-verify.py in a job of its own with zkp-verify.py's verdict, a job that ends without
    zkp-verify.py's line, which is a reject, and a stop of the command that cancels the job."""
    import shutil
    import signal
    import subprocess
    app, bin_, jobs, proofs, tmp, sites = (tmp_path / d for d in ("app", "bin", "jobs", "proofs", "tmp", "sites"))
    for d in (app, bin_, jobs, proofs, tmp, sites):
        d.mkdir()
    shutil.copy(os.path.join(VERINF, "zkp-verify-job.sh"), app)
    shutil.copy(os.path.join(os.path.dirname(VERINF), "site.sh"), tmp_path)      # the site, as deploy/ has it
    (sites / "test-site.sh").write_text("# the partition of the check jobs\nIL_CPU_PARTITION=cpu-part\n")
    for where, body in ((app / "zkp-verify.py", JOB_CHECK), (bin_ / "srun", SRUN), (bin_ / "scancel", SCANCEL)):
        where.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        where.chmod(0o755)
    (proofs / "c.proof").write_bytes(b"x")
    (proofs / "c.proof.values.json").write_text("{}\n")
    real = os.path.realpath
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SLURM_", "ZKP_VERIFY_", "IL_"))}
    env.update(FAKE_JOBS=str(jobs), TMPDIR=str(tmp), PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}", IL_SITE="test-site")
    wrapper = [str(app / "zkp-verify-job.sh")]

    def check(*args, cwd=None, **extra):
        return subprocess.run(wrapper + list(args), env=dict(env, **extra), cwd=cwd, capture_output=True, text=True,
                              timeout=30)

    def last_srun():
        return json.loads((jobs / "srun.jsonl").read_text().splitlines()[-1])

    def soon(cond, wait=10):
        end = time.monotonic() + wait
        while not cond():
            assert time.monotonic() < end
            time.sleep(0.05)

    def gone(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False

    # the verdict: zkp-verify.py's line, alone; the defaults, the site's partition; a job of its own, inside an
    # allocation too
    done = check("c.proof", "c.proof.values.json", cwd=proofs, SLURM_JOB_ID="7", SLURM_NTASKS="4", SLURM_CONF="/c")
    assert (done.returncode, done.stdout, done.stderr) == (0, "U=12.5 tokens=3\n", "")
    srun = last_srun()
    opts = srun["opts"]
    assert {k: opts.get(k) for k in ("--cpus-per-task", "--mem", "--time", "--partition", "--nodelist", "--nodes",
                                      "--ntasks", "--quiet")} == {
        "--cpus-per-task": "16", "--mem": "16G", "--time": "15", "--partition": "cpu-part",
        "--nodelist": None, "--nodes": "1", "--ntasks": "1", "--quiet": ""}
    assert opts["--job-name"].startswith("zkp-check-") and srun["slurm"] == ["SLURM_CONF"]
    assert real(srun["cmd"][0]) == real(app / "zkp-verify.py")
    assert [real(p) for p in json.loads((jobs / "check.json").read_text())] == [
        real(proofs), real(proofs / "c.proof"), real(proofs / "c.proof.values.json")]
    assert os.listdir(tmp) == []
    # the settings; outside an allocation the SLURM_* variables stay
    done = check(str(proofs / "c.proof"), str(proofs / "c.proof.values.json"), ZKP_VERIFY_CORES="4",
                 ZKP_VERIFY_MEM="8G", ZKP_VERIFY_TL="30", ZKP_VERIFY_PARTITION="", ZKP_VERIFY_NODE="cpu-7",
                 ZKP_VERIFY_NAME="zkp-check-x", SLURM_ACCOUNT="a")
    assert done.returncode == 0, done.stderr
    srun = last_srun()
    opts = srun["opts"]
    assert (opts["--cpus-per-task"], opts["--mem"], opts["--time"], opts["--nodelist"]) == ("4", "8G", "30", "cpu-7")
    assert "--partition" not in opts and srun["slurm"] == ["SLURM_ACCOUNT"]
    assert opts["--job-name"].startswith("zkp-check-x-") and opts["--chdir"] == str(proofs)
    # no job, and a reject, for a usage error, a setting that is not a whole number, or without a site (the line
    # lists the sites)
    runs = len((jobs / "srun.jsonl").read_text().splitlines())
    for args, extra, why in ((["c.proof"], {}, "usage: "), (["a", "b", "c"], {}, "usage: "),
                             (["a", "b"], {"ZKP_VERIFY_CORES": "0"}, "ZKP_VERIFY_CORES=0 "),
                             (["a", "b"], {"ZKP_VERIFY_TL": "1.5"}, "ZKP_VERIFY_TL=1.5 "),
                             (["a", "b"], {"IL_SITE": ""}, "site.sh: IL_SITE is not set; "),
                             (["a", "b"], {"IL_SITE": "elsewhere"}, "site.sh: IL_SITE=elsewhere names no site file; ")):
        done = check(*args, **extra)
        assert done.returncode == 1 and done.stdout == "" and why in done.stderr
        assert done.stderr.splitlines() == [done.stderr.strip()]
        assert done.stderr.startswith("site.sh: " if "IL_SITE" in why else "zkp-verify-job: REJECT: ")
        assert "IL_SITE" not in why or "(test-site)" in done.stderr
    assert len((jobs / "srun.jsonl").read_text().splitlines()) == runs
    # a reject: zkp-verify.py's exit status and its one line, without srun's own
    done = check(str(proofs / "c.proof"), str(proofs / "c.proof.values.json"), FAKE_REJECT="1")
    assert (done.returncode, done.stdout, done.stderr) == (1, "", "zkp-verify: REJECT: the proof does not verify\n")
    # a job that ends without zkp-verify.py's line: srun's lines and one that says so, and a reject
    done = check(str(proofs / "c.proof"), str(proofs / "c.proof.values.json"), FAKE_NO_JOB="1")
    assert done.returncode == 1 and done.stdout == ""
    first, last = done.stderr.splitlines()
    assert first.startswith("srun: error: Unable to allocate")
    assert last.startswith("zkp-verify-job: REJECT: job zkp-check-") and last.endswith("(srun exit status 1)")
    # TERM while the job runs: the job cancelled, the check stopped, nothing left behind
    p = subprocess.Popen(wrapper + [str(proofs / "c.proof"), str(proofs / "c.proof.values.json")],
                         env=dict(env, FAKE_CHECK="30"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    name = f"zkp-check-{p.pid}"
    soon(lambda: (jobs / name).exists() and (jobs / name).read_text())
    job = int((jobs / name).read_text())
    p.send_signal(signal.SIGTERM)
    out, err = p.communicate(timeout=10)
    assert (p.returncode, out) == (1, "")
    assert err.splitlines()[-1] == f"zkp-verify-job: REJECT: stopped by TERM, job {name} cancelled"
    assert f"--name={name}" in (jobs / "scancel.log").read_text().splitlines()
    soon(lambda: gone(job))
    assert os.listdir(tmp) == []
    # KILL: the watchdog cancels the job
    p = subprocess.Popen(wrapper + [str(proofs / "c.proof"), str(proofs / "c.proof.values.json")],
                         env=dict(env, FAKE_CHECK="30"), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    name = f"zkp-check-{p.pid}"
    soon(lambda: (jobs / name).exists() and (jobs / name).read_text())
    job = int((jobs / name).read_text())
    p.kill()
    p.wait(5)
    soon(lambda: f"--name={name}" in (jobs / "scancel.log").read_text().splitlines())
    soon(lambda: gone(job))
    soon(lambda: os.listdir(tmp) == [])


# --- zkp-verify.py on a proof of Maverick's driver (ZKP_DRIVER=maverick) ----------------------------------------

FIELD = (1 << 64) - (1 << 32) + 1
SHA_H0 = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]


def driver_proof(path, ct_in, ct_out, key_hash, root_w, digest, positions=(1, 2), seq=4, sz=29761, s_b=4096,
                 blocks=("blind", "w", "p1", "p2", "p3")):
    """A proof file in proof_dump's layout, as the driver of job 2253's toy proof wrote it (the claims document
    with cfg, claims and table_order; seeds, statement_digest, the proof with its blocks and roots first): of its
    claims only those zkp-verify.py reads, the two AES streams' pins, the SHA-256 output's and the revealed sum of
    the surprisals at `positions`; the toy's Sz and s_b by default (U 10.4824 bits over 2 tokens, as job 2253's)."""
    def var(i):
        return {"var": [i, 0]}

    def scalars(xs):
        return {"list": [{"scalar": x} for x in xs]}

    def pin(data):
        return {"op": "LinCombClaim", "fields": {"xs": {"list": [var(0)]}, "coefs": scalars([1]),
                                                 "rhs": scalars(list(data)), "length": {"scalar": len(data)}}}
    none = {"none": True}
    claims = []
    for ct in (ct_in, ct_out):
        claims += [pin(b"".join((2 + j).to_bytes(4, "big") for j in range(-(-len(ct) // 16)))),
                   pin([1, 2, 4, 8, 16, 32, 64, 128, 27, 54]), pin(ct)]
    for h0, k in zip(SHA_H0, range(0, 32, 4)):
        claims.append({"op": "LinCombClaim", "fields": {
            "xs": {"list": [var(1), var(2)]}, "coefs": scalars([1 << 32, FIELD - 1]),
            "rhs": scalars([(h0 - int.from_bytes(key_hash[k:k + 4], "big")) % FIELD]), "length": {"scalar": 1}}})
    claims.append({"op": "InfoFinalizeClaim", "fields": {"surprisal": var(9), "s_b": {"scalar": s_b},
                                                         "T": {"scalar": seq}}})
    terms = [100 + i for i in range(len(positions))]
    for t, p in zip(terms, positions):
        claims.append({"op": "EmbeddingLookupClaim", "fields": {"x": var(t), "E": var(9), "d": {"scalar": 1},
                                                                "token_ids": scalars([p])}})
    acc = terms[0]
    for k, t in enumerate(terms[1:]):
        claims.append({"op": "AddClaim", "fields": {"a": var(acc), "b": var(t), "c": var(200 + k),
                                                    "length": {"scalar": 1}, "public_rhs": none}})
        acc = 200 + k
    claims.append({"op": "AddClaim", "fields": {"a": var(acc), "b": none, "c": none, "length": {"scalar": 1},
                                                "public_rhs": {"scalar": sz}}})
    proof = {"blocks": list(blocks), **{"root_" + b: (root_w if b == "w" else "%064x" % i)
                                        for i, b in enumerate(blocks)}, "q_irs": [], "p_0": []}
    with open(path, "w") as f:
        json.dump({"claims": {"cfg": {"ELL": 8192}, "claims": claims, "table_order": []},
                   "seeds": {"s_op": "00", "s_bind": "00"}, "statement_digest": digest, "proof": proof,
                   "python_accept": True}, f)


VERIFY_PROOF = """\
    import json, os, sys
    # a stand-in for VerInf's verify_proof: its arguments kept; ACCEPT unless the root it is given is not the one
    # the proof was made with (FAKE_ROOT): then its lines as verify_proof's own check of the weight root prints
    # them (job 2296), and its exit status, as the real one's, 0 (FAKE_EXIT: another)
    with open(os.environ["FAKE_CALLS"], "a") as f:
        f.write(json.dumps(sys.argv[1:]) + "\\n")
    if sys.argv[2] != os.environ["FAKE_ROOT"]:
        print("  [OK ] statement_digest = trusted policy digest")
        print("  [XX ] weight root = trusted enrolled root")
        print("rust_verify: REJECT")
        sys.exit(int(os.environ.get("FAKE_EXIT", "0")))
    print("rust_verify: ACCEPT")
    """


def test_the_verinf_verify_command_on_a_maverick_proof(tmp_path):
    """zkp-verify.py with ZKP_DRIVER=maverick: the proof's weight root held to the enrolled one (the first line of
    $IL_MAVERICK_ENROL/root) and verify_proof given that root and the proof's digest; accepted, U and the number of
    tokens; each of the verifier's own values changed in turn (H1_in, H1_out, H2, the enrolled root) rejected by
    its own check, before verify_proof runs; a proof without a weight block, no or a bad enrolment, an unknown
    driver: rejects that say so. Llama-2-7b's reading (no ZKP_DRIVER) as before: verify_proof gets the proof's own
    root."""
    import hashlib
    import subprocess
    ct_in, ct_out, key = bytes(range(1, 9)), bytes(range(11, 19)), hashlib.sha256(b"a test key").digest()
    root, digest = "2a" * 32, "ad" * 32
    proof, values, enrol, calls_ = (tmp_path / n for n in ("proof.json", "values.json", "enrol", "calls.jsonl"))
    driver_proof(proof, ct_in, ct_out, key, root, digest)
    enrol.mkdir()
    (enrol / "root").write_text(root + "\n")
    exe = tmp_path / "verify_proof"
    exe.write_text(f"#!{sys.executable}\n" + textwrap.dedent(VERIFY_PROOF))
    exe.chmod(0o755)
    honest = {"H1_in": hashlib.sha256(ct_in).hexdigest(), "H1_out": hashlib.sha256(ct_out).hexdigest(),
              "H2": key.hex()}
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IL_", "ZKP_", "LIGERO_"))}
    env.update(LIGERO_VERIFY_PROOF=str(exe), FAKE_CALLS=str(calls_), FAKE_ROOT=root, IL_MAVERICK_ENROL=str(enrol),
               ZKP_DRIVER="maverick")

    def check(vals=honest, path=proof, **extra):
        values.write_text(json.dumps(vals))
        n = len(calls_.read_text().splitlines()) if calls_.exists() else 0
        done = subprocess.run([sys.executable, os.path.join(VERINF, "zkp-verify.py"), str(path), str(values)],
                              env={k: v for k, v in dict(env, **extra).items() if v is not None}, capture_output=True,
                              text=True, timeout=30)
        ran = [json.loads(line) for line in calls_.read_text().splitlines()[n:]] if calls_.exists() else []
        return done.returncode, done.stdout, done.stderr, ran

    # accepted: U = Sz / (s_b ln 2) over the 2 response positions; verify_proof given the enrolled root
    assert check() == (0, "U=10.482433376927842 tokens=2\n", "", [[str(proof), root, digest]])
    # each of the verifier's own values changed: its own check rejects, verify_proof is not run
    other = "ff" * 32
    for vals, extra, why in (
            (dict(honest, H1_in=other), {}, "the proof's request ciphertext is not the one of H1_in"),
            (dict(honest, H1_out=other), {}, "the proof's response ciphertext is not the one of H1_out"),
            (dict(honest, H2=other), {}, "the proof's key commitment is not H2"),
            (honest, {"IL_MAVERICK_ENROL": str(tmp_path / "enrol2")},
             "the proof's weight root is not the enrolled one")):
        if "IL_MAVERICK_ENROL" in extra:
            (tmp_path / "enrol2").mkdir()
            (tmp_path / "enrol2" / "root").write_text(other + "\n")
        assert check(vals, **extra) == (1, "", f"zkp-verify: REJECT: {why}\n", [])
    # a proof made under another weight root, the enrolment unchanged: the same check, before verify_proof
    driver_proof(tmp_path / "other.json", ct_in, ct_out, key, other, digest)
    assert check(path=tmp_path / "other.json", FAKE_ROOT=other) == (
        1, "", "zkp-verify: REJECT: the proof's weight root is not the enrolled one\n", [])
    # no weight block; no enrolment, or one whose root is not 64 hex digits; another driver
    driver_proof(tmp_path / "no-w.json", ct_in, ct_out, key, root, digest, blocks=("blind", "p1"))
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "root").write_text(root.upper() + "\n")
    for path, extra, why in (
            (tmp_path / "no-w.json", {},
             "the proof has no weight block, so no weight root to hold to the enrolled one"),
            (proof, {"IL_MAVERICK_ENROL": None},
             "no enrolled weight root to hold the proof to: IL_MAVERICK_ENROL (deploy/site.sh) is not set"),
            (proof, {"IL_MAVERICK_ENROL": str(tmp_path / "none")},
             f"the enrolled weight root cannot be read ([Errno 2] No such file or directory: "
             f"'{tmp_path / 'none' / 'root'}')"),
            (proof, {"IL_MAVERICK_ENROL": str(tmp_path / "bad")},
             f"the enrolled weight root {tmp_path / 'bad' / 'root'} is not one line of 64 hex digits"),
            (proof, {"ZKP_DRIVER": "gguf"}, "ZKP_DRIVER=gguf is neither llama7b nor maverick")):
        assert check(path=path, **extra) == (1, "", f"zkp-verify: REJECT: {why}\n", [])
    # verify_proof's own reject (here: the proof says the enrolled root, its columns do not hash to it), its first
    # failed check in the line: with exit status 0, as the real one's, and with another
    for status in ("0", "1"):
        assert check(FAKE_ROOT=other, FAKE_EXIT=status) == (
            1, "", f"zkp-verify: REJECT: verify_proof does not accept the proof (exit status {status}; failed: weight "
                   f"root = trusted enrolled root)\n", [[str(proof), root, digest]])
    # Llama-2-7b's reading: no enrolment read, verify_proof given the proof's own root (here: another than enrolled)
    assert check(path=tmp_path / "other.json", ZKP_DRIVER=None, IL_MAVERICK_ENROL=None, FAKE_ROOT=other) == (
        0, "U=10.482433376927842 tokens=2\n", "", [[str(tmp_path / "other.json"), other, digest]])
    assert check(path=tmp_path / "other.json", ZKP_DRIVER="llama7b", FAKE_ROOT=other)[:2] == (
        0, "U=10.482433376927842 tokens=2\n")


def test_the_check_job_of_a_maverick_proof(tmp_path):
    """zkp-verify-job.sh with ZKP_DRIVER=maverick: Maverick's defaults (32 cores, 128G, 180 min), the settings
    given still first; the driver in the check's environment; another driver: a reject and no job."""
    import shutil
    import subprocess
    app, bin_, jobs, tmp, sites = (tmp_path / d for d in ("app", "bin", "jobs", "tmp", "sites"))
    for d in (app, bin_, jobs, tmp, sites):
        d.mkdir()
    shutil.copy(os.path.join(VERINF, "zkp-verify-job.sh"), app)
    shutil.copy(os.path.join(os.path.dirname(VERINF), "site.sh"), tmp_path)
    (sites / "test-site.sh").write_text("IL_CPU_PARTITION=cpu-part\n")
    check_ = JOB_CHECK.replace("json.dump([os.getcwd()] + sys.argv[1:], f)",
                               'json.dump([os.getcwd(), os.environ.get("ZKP_DRIVER")] + sys.argv[1:], f)')
    for where, body in ((app / "zkp-verify.py", check_), (bin_ / "srun", SRUN), (bin_ / "scancel", SCANCEL)):
        where.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        where.chmod(0o755)
    (tmp_path / "c.proof").write_bytes(b"x")
    (tmp_path / "c.json").write_text("{}\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SLURM_", "ZKP_", "IL_"))}
    env.update(FAKE_JOBS=str(jobs), TMPDIR=str(tmp), PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}",
               IL_SITE="test-site", ZKP_DRIVER="maverick")

    def check(**extra):
        done = subprocess.run([str(app / "zkp-verify-job.sh"), str(tmp_path / "c.proof"), str(tmp_path / "c.json")],
                              env=dict(env, **extra), capture_output=True, text=True, timeout=30)
        runs = (jobs / "srun.jsonl").read_text().splitlines() if (jobs / "srun.jsonl").exists() else []
        return done, [json.loads(r)["opts"] for r in runs]

    done, (opts,) = check()
    assert (done.returncode, done.stdout, done.stderr) == (0, "U=12.5 tokens=3\n", "")
    assert (opts["--cpus-per-task"], opts["--mem"], opts["--time"], opts["--partition"]) == (
        "32", "128G", "180", "cpu-part")
    assert json.loads((jobs / "check.json").read_text())[1] == "maverick"
    done, (_, opts) = check(ZKP_VERIFY_CORES="30", ZKP_VERIFY_MEM="200G", ZKP_VERIFY_TL="240")
    assert done.returncode == 0 and (opts["--cpus-per-task"], opts["--mem"], opts["--time"]) == ("30", "200G", "240")
    done, runs = check(ZKP_DRIVER="gguf")
    assert (done.returncode, done.stdout, done.stderr, len(runs)) == (
        1, "", "zkp-verify-job: REJECT: ZKP_DRIVER=gguf is neither llama7b nor maverick\n", 2)
