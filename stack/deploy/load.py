"""Load for the pair with the mock engine (rehearse.sh's phases): chat requests to the frontend's API, each checked
against the mock's answer, which is the prompt as the mock tokenizer frames it ("<user>" + content), reversed:

    load.py [options] seq PHASE N PAUSE           N requests one after the other, PAUSE seconds after each answer
    load.py [options] conc PHASE CLIENTS SECONDS  CLIENTS processes from the same moment, each sending its requests
                                                  one after the other for SECONDS (none started after)
    load.py [options] health LABEL                the frontend's /health, its counters
    load.py [options] once PHASE CLIENTS PROMPT   CLIENTS processes from the same moment, each sending one completions
                                                  request (body {"prompt": ...}; to a --url ending in
                                                  /chat/completions a chat request, PROMPT its one user message),
                                                  request i (1 to CLIENTS) with PROMPT where {i} is i and a literal \n
                                                  a newline; for the real engine

Each request is a new connection with a 1000-character prompt naming the phase and the request. The mock's answer
is 1007 tokens with its EOS: the pair's MAX_NEW_TOKENS must be at least that, or every answer is cut and mismatches.
Writes one JSON line per request (--out, appended; else standard output): phase, client, i, t0 (UTC epoch), seconds,
status (the HTTP status, or the error with no answer), text_ok, finish_reason, tokens. Then one line on standard
error: "phase P: N requests, ok K, status {...}, text mismatches M, R ok/s over S s; seconds p10 .. median .. p90 ..
max ..", in conc mode also "; client CPU C s in W s, U cores", the clients' own CPU time against the phase's wall
time (a client starved of CPU makes a fast stack look slow). Exit status 0 when every request was answered with 200
and the expected text, 1 otherwise.
once does not check the text: its records have i, the request's number, and no client, and sha256 (of the text) in
place of text_ok; a 200 counts as ok, in its line and its exit status.
health writes /health's answer as one JSON line (with "health": LABEL) and prints "health LABEL: " with the
frontend's counters (completions, retries, lost, refused, timeouts, failures, the certificates' and not_opened) and
the clock's (locked, syncs, landed_mean/p90/max: where in the bucket packets were checked, as a fraction of it;
send_err_us_mean/max, dropped); exit status 1 when it gets no answer or a certificate mismatched
(certificates_mismatched).
Options: --url (default http://$TAP_CLIENT_NODE:8000/v1/chat/completions; once: .../v1/completions), --keys (the
directory with api.key, default $IL_KEYS), --timeout (seconds per request, default 60), --out.
"""
import argparse
import hashlib
import http.client
import json
import multiprocessing
import os
import sys
import time
import urllib.parse

FILLER = "abcdefghijklmnopqrstuvwxyz0123456789 " * 40


def request(url: str, key: str, timeout: float, phase: str, client: int, i: int) -> dict:
    """One chat request; its record."""
    content = (f"request {phase}-{client}-{i} of load.py. " + FILLER)[:1000]
    body = json.dumps({"model": "mock", "messages": [{"role": "user", "content": content}]}).encode()
    u = urllib.parse.urlsplit(url)
    rec = {"phase": phase, "client": client, "i": i, "t0": round(time.time(), 3)}
    t = time.monotonic()
    try:
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
        try:
            conn.request("POST", u.path or "/", body, {"Content-Type": "application/json",
                                                        "Authorization": f"Bearer {key}"})
            r = conn.getresponse()
            data = r.read()
        finally:
            conn.close()
        rec["status"] = r.status
        if r.status == 200:
            out = json.loads(data)
            ch = out["choices"][0]
            rec["text_ok"] = ch["message"]["content"] == ("<user>" + content)[::-1]
            rec["finish_reason"] = ch.get("finish_reason")
            rec["tokens"] = (out.get("usage") or {}).get("completion_tokens")
        else:
            rec["text_ok"] = False
            rec["error"] = data[:200].decode("utf-8", "replace")
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError) as e:
        rec["status"] = type(e).__name__
        rec["text_ok"] = False
        rec["error"] = str(e)[:200]
    rec["seconds"] = round(time.monotonic() - t, 4)
    return rec


def completion(args: tuple) -> dict:
    """One completions request of once, sent at `start` (epoch); its record."""
    url, key, timeout, phase, i, prompt, start = args
    u = urllib.parse.urlsplit(url)
    chat = u.path.endswith("/chat/completions")
    prompt = prompt.replace("{i}", str(i)).replace("\\n", "\n")
    body = json.dumps({"messages": [{"role": "user", "content": prompt}]} if chat else {"prompt": prompt}).encode()
    time.sleep(max(0.0, start - time.time()))
    rec = {"phase": phase, "i": i, "t0": round(time.time(), 3)}
    t = time.monotonic()
    try:
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
        try:
            conn.request("POST", u.path or "/", body, {"Content-Type": "application/json",
                                                        "Authorization": f"Bearer {key}"})
            r = conn.getresponse()
            data = r.read()
        finally:
            conn.close()
        rec["status"] = r.status
        if r.status == 200:
            out = json.loads(data)
            ch = out["choices"][0]
            text = ch["message"]["content"] if chat else ch["text"]
            rec["sha256"] = hashlib.sha256(text.encode()).hexdigest()
            rec["finish_reason"] = ch.get("finish_reason")
            rec["tokens"] = (out.get("usage") or {}).get("completion_tokens")
        else:
            rec["error"] = data[:200].decode("utf-8", "replace")
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError) as e:
        rec["status"] = type(e).__name__
        rec["error"] = str(e)[:200]
    rec["seconds"] = round(time.monotonic() - t, 4)
    return rec


def ok(r: dict) -> bool:
    """A request answered as it should: with 200, and the expected text where it is checked."""
    return r["status"] == 200 and r.get("text_ok", True)


def client(args: tuple) -> tuple[list[dict], float]:
    """One concurrent client: requests back to back from `start` until `end` (epoch); its records and CPU time."""
    url, key, timeout, phase, c, start, end = args
    time.sleep(max(0.0, start - time.time()))
    cpu = time.process_time()
    recs = []
    while time.time() < end:
        recs.append(request(url, key, timeout, phase, c, len(recs)))
    return recs, time.process_time() - cpu


def summary(phase: str, recs: list[dict]) -> str:
    st: dict = {}
    for r in recs:
        st[str(r["status"])] = st.get(str(r["status"]), 0) + 1     # 200, or an error's name: keys of one type to sort
    good = sum(1 for r in recs if ok(r))
    bad = sum(1 for r in recs if r["status"] == 200 and not ok(r))
    secs = sorted(r["seconds"] for r in recs)
    span = (max(r["t0"] + r["seconds"] for r in recs) - min(r["t0"] for r in recs)) if recs else 0.0

    def q(p: float) -> str:
        return f"{secs[min(len(secs) - 1, int(p * len(secs)))]:.3f}" if secs else "-"
    return (f"phase {phase}: {len(recs)} requests, ok {good}, status {json.dumps(st, sort_keys=True, default=str)}, "
            f"text mismatches {bad}, {good / span if span else 0:.1f} ok/s over {span:.2f} s; seconds p10 {q(.1)} "
            f"median {q(.5)} p90 {q(.9)} max {q(1.0)}")


FRONTEND = ("completions", "retries", "lost", "refused", "timeouts", "failures", "certificates_ok",
            "certificates_mismatched", "certificates_unsettled", "certificates_resolved", "not_opened")
CLOCK = ("locked", "syncs", "landed_mean", "landed_p90", "landed_max", "send_err_us_mean", "send_err_us_max", "dropped")


def health(url: str, timeout: float, label: str, out) -> int:
    """The frontend's /health: its counters in one line; 1 when it does not answer or a certificate mismatched."""
    u = urllib.parse.urlsplit(url)
    try:
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)
        try:
            conn.request("GET", "/health")
            r = conn.getresponse()
            h = json.loads(r.read())
        finally:
            conn.close()
        fe, clock = h["frontend"], h["clock"]
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError) as e:
        print(f"health {label}: no answer from {u.hostname}:{u.port or 80}/health ({type(e).__name__}: {e})",
              file=sys.stderr)
        return 1
    print(json.dumps({"health": label, "t": round(time.time(), 3), **h}), file=out, flush=True)
    print(f"health {label}: " + ", ".join(f"{k} {fe.get(k)}" for k in FRONTEND) + "; clock "
          + ", ".join(f"{k} {clock.get(k)}" for k in CLOCK), file=sys.stderr, flush=True)
    return 1 if fe.get("certificates_mismatched") else 0


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="load.py", description="load for the pair with the mock engine")
    ap.add_argument("--url")
    ap.add_argument("--keys", default=os.environ.get("IL_KEYS"))
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--out")
    sub = ap.add_subparsers(dest="mode", required=True)
    s = sub.add_parser("seq")
    s.add_argument("phase")
    s.add_argument("n", type=int)
    s.add_argument("pause", type=float)
    c = sub.add_parser("conc")
    c.add_argument("phase")
    c.add_argument("clients", type=int)
    c.add_argument("seconds", type=float)
    sub.add_parser("health").add_argument("label")
    o = sub.add_parser("once")
    o.add_argument("phase")
    o.add_argument("clients", type=int)
    o.add_argument("prompt")
    a = ap.parse_args(argv)
    url = a.url
    if not url:
        if not os.environ.get("TAP_CLIENT_NODE"):
            print("load.py: no --url and no TAP_CLIENT_NODE (the site file) for the frontend's", file=sys.stderr)
            return 1
        url = f"http://{os.environ['TAP_CLIENT_NODE']}:8000/v1/{'' if a.mode == 'once' else 'chat/'}completions"
    out = open(a.out, "a") if a.out else sys.stdout
    if a.mode == "health":
        return health(url, a.timeout, a.label, out)
    if not a.keys:
        print("load.py: no --keys and no IL_KEYS: the directory with api.key", file=sys.stderr)
        return 1
    try:
        with open(os.path.join(a.keys, "api.key")) as f:
            key = f.read().strip()
    except OSError as e:
        print(f"load.py: the API key: {e.strerror}: {e.filename}", file=sys.stderr)
        return 1
    cpu = None
    t = time.monotonic()
    if a.mode == "seq":
        recs = []
        for i in range(a.n):
            if i:
                time.sleep(a.pause)
            recs.append(request(url, key, a.timeout, a.phase, 0, i))
            print(json.dumps(recs[-1]), file=out, flush=True)
    elif a.mode == "once":
        start = time.time() + 1.0
        jobs = [(url, key, a.timeout, a.phase, i, a.prompt, start) for i in range(1, a.clients + 1)]
        with multiprocessing.get_context("fork").Pool(a.clients) as pool:
            recs = pool.map(completion, jobs)
        for r in recs:
            print(json.dumps(r), file=out)
        out.flush()
    else:
        start = time.time() + 1.0
        jobs = [(url, key, a.timeout, a.phase, k, start, start + a.seconds) for k in range(a.clients)]
        with multiprocessing.get_context("fork").Pool(a.clients) as pool:
            done = pool.map(client, jobs)
        recs = [r for rs, _ in done for r in rs]
        cpu = sum(c for _, c in done)
        for r in sorted(recs, key=lambda r: r["t0"]):
            print(json.dumps(r), file=out)
        out.flush()
    line = summary(a.phase, recs)
    if cpu is not None:
        wall = time.monotonic() - t - 1.0                   # less the second before the clients' common start
        line += f"; client CPU {cpu:.2f} s in {wall:.2f} s, {cpu / wall if wall > 0 else 0:.2f} cores"
    print(line, file=sys.stderr, flush=True)
    return 0 if recs and all(ok(r) for r in recs) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
