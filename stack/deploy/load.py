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
    load.py [options] mix PHASE CLIENTS SECONDS LIST   CLIENTS processes from the same moment, each sending the next
                                                  request of LIST (deploy/engine-load/requests.py's list: its content
                                                  as one chat request's user message) as soon as its last is answered,
                                                  in the list's order shared by all, for SECONDS or until the list is
                                                  used up; for the real engine

Each request is a new connection with a 1000-character prompt naming the phase and the request. The mock's answer
is 1007 tokens with its EOS: the pair's MAX_NEW_TOKENS must be at least that, or every answer is cut and mismatches.
Writes one JSON line per request (--out, appended; else standard output): phase, client, i, t0 (UTC epoch), seconds,
status (the HTTP status, or the error with no answer), text_ok, finish_reason, tokens. Then one line on standard
error: "phase P: N requests, ok K, status {...}, text mismatches M, R ok/s over S s; seconds p10 .. median .. p90 ..
max ..", in conc mode also "; client CPU C s in W s, U cores", the clients' own CPU time against the phase's wall
time (a client starved of CPU makes a fast stack look slow). Exit status 0 when every request was answered with 200
and the expected text, 1 otherwise.
once does not check the text: its records have i, the request's number, and no client, and sha256 (of the text) in
place of text_ok; a 200 counts as ok, in its line and its exit status. mix neither: its records have the client, i
(the client's request number), the row's set, j and request_len, and sha256; its line also says how many of the
list's requests there were, how many were skipped, whether the list was used up, and the clients' CPU time. Through
the stack every response has the deployment's length (MAX_NEW_TOKENS), whatever the list's response field says, which
is not used: a request is skipped when its tokens with that response do not fit the context a response has (the slot's
tokens, with llama.cpp's server). mix's options: --set (only the list's rows of that set, e.g. level0; default all),
--response-tokens (default $MAX_NEW_TOKENS), --slot-tokens (default $IL_LLAMACPP_SLOT_TOKENS, the site's).
health writes /health's answer as one JSON line (with "health": LABEL) and prints "health LABEL: " with the
frontend's counters (completions, retries, lost, refused, timeouts, failures, the certificates' and not_opened) and
the clock's (locked, syncs, landed_mean/p90/max: where in the bucket packets were checked, as a fraction of it;
send_err_us_mean/max, dropped); exit status 1 when it gets no answer or a certificate mismatched
(certificates_mismatched).
Options: --url (default http://$TAP_CLIENT_NODE:8000/v1/chat/completions; once: .../v1/completions; mix: a chat
URL only), --keys (the directory with api.key, default $IL_KEYS), --timeout (seconds per request, default 60), --out.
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
    chat = urllib.parse.urlsplit(url).path.endswith("/chat/completions")
    prompt = prompt.replace("{i}", str(i)).replace("\\n", "\n")
    time.sleep(max(0.0, start - time.time()))
    return answer(url, key, timeout, {"messages": [{"role": "user", "content": prompt}]} if chat else {"prompt": prompt},
                  {"phase": phase, "i": i})


def answer(url: str, key: str, timeout: float, body: dict, rec: dict) -> dict:
    """One completions request (a chat one to a URL ending in /chat/completions), its text not checked: into rec, its
    start (t0), the HTTP status (or the error with no answer), with a 200 the text's sha256, finish_reason and tokens,
    else the error, and the seconds it took; rec returned."""
    u = urllib.parse.urlsplit(url)
    chat = u.path.endswith("/chat/completions")
    body = json.dumps(body).encode()
    rec["t0"] = round(time.time(), 3)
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


NEXT = None         # mix: the shared order's next row (a multiprocessing.Value) and the rows, both set before the fork
ROWS: list = []


def mixer(args: tuple) -> tuple[list[dict], float]:
    """One closed-loop client of mix: the shared order's next request as soon as its last is answered, from `start`
    until `end` (epoch) or the list's end; its records and CPU time."""
    url, key, timeout, phase, c, start, end = args
    time.sleep(max(0.0, start - time.time()))
    cpu = time.process_time()
    recs: list = []
    while time.time() < end:
        with NEXT.get_lock():
            n = NEXT.value
            NEXT.value += 1
        if n >= len(ROWS):
            break
        row = ROWS[n]
        recs.append(answer(url, key, timeout, {"messages": [{"role": "user", "content": row["content"]}]},
                           {"phase": phase, "client": c, "i": len(recs), "set": row["set"], "j": row["j"],
                            "request_len": row["request_len"]}))
    return recs, time.process_time() - cpu


def mix_rows(path: str, wanted: str | None, response: int, slot: int) -> tuple[list[dict], int]:
    """requests.py's list: its rows of the set wanted (all: None) in its order, those whose request with the response
    fits the slot's tokens, and how many did not. ValueError for a row that is not one of requests.py's."""
    rows, skipped = [], 0
    with open(path) as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            r = json.loads(line)
            if not isinstance(r, dict) or not isinstance(r.get("content"), str) or type(r.get("request_len")) is not int:
                raise ValueError(f"{path}:{n} is no request of requests.py's list (content, request_len)")
            if wanted is not None and r.get("set") != wanted:
                continue
            if r["request_len"] + response > slot:
                skipped += 1
                continue
            rows.append({k: r.get(k) for k in ("set", "j", "request_len", "content")})
    return rows, skipped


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


def mix_settings(a, url: str) -> str | None:
    """mix's settings checked, the list read into a.rows (a.skipped: how many did not fit); what is wrong, or None."""
    if not urllib.parse.urlsplit(url).path.endswith("/chat/completions"):
        return f"--url {url} is no chat API (.../chat/completions): the list's requests are chat messages"
    if a.clients < 1 or a.seconds <= 0:
        return "CLIENTS and SECONDS above zero, please"
    for opt, env, what in (("response_tokens", "MAX_NEW_TOKENS", "the deployment's response length"),
                           ("slot_tokens", "IL_LLAMACPP_SLOT_TOKENS", "the tokens a request with its response has")):
        v = getattr(a, opt)
        if v is None:
            return f"no --{opt.replace('_', '-')} and no {env}: {what}"
        if not v.isdigit() or int(v) < 1:
            return f"--{opt.replace('_', '-')} {v} is not a whole number above zero"
        setattr(a, opt, int(v))
    try:
        a.rows, a.skipped = mix_rows(a.list, a.set, a.response_tokens, a.slot_tokens)
    except OSError as e:
        return f"the list: {e.strerror}: {e.filename}"
    except ValueError as e:
        return str(e)
    if not a.rows:
        return (f"no request of {a.list}{f' set {a.set}' if a.set is not None else ''} fits: {a.skipped} with "
                f"{a.response_tokens} response tokens over the slot's {a.slot_tokens}")
    return None


def main(argv: list[str]) -> int:
    global NEXT, ROWS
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
    m = sub.add_parser("mix")
    m.add_argument("phase")
    m.add_argument("clients", type=int)
    m.add_argument("seconds", type=float)
    m.add_argument("list")
    m.add_argument("--set")
    m.add_argument("--response-tokens", default=os.environ.get("MAX_NEW_TOKENS"))
    m.add_argument("--slot-tokens", default=os.environ.get("IL_LLAMACPP_SLOT_TOKENS"))
    a = ap.parse_args(argv)
    url = a.url
    if not url:
        if not os.environ.get("TAP_CLIENT_NODE"):
            print("load.py: no --url and no TAP_CLIENT_NODE (the site file) for the frontend's", file=sys.stderr)
            return 1
        url = f"http://{os.environ['TAP_CLIENT_NODE']}:8000/v1/{'' if a.mode == 'once' else 'chat/'}completions"
    if a.mode == "mix":
        why = mix_settings(a, url)
        if why:
            print(f"load.py: mix: {why}", file=sys.stderr)
            return 1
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
    elif a.mode == "mix":
        ctx = multiprocessing.get_context("fork")
        NEXT, ROWS = ctx.Value("l", 0), a.rows
        start = time.time() + 1.0
        jobs = [(url, key, a.timeout, a.phase, k, start, start + a.seconds) for k in range(a.clients)]
        with ctx.Pool(a.clients) as pool:
            done = pool.map(mixer, jobs)
        recs = [r for rs, _ in done for r in rs]
        cpu = sum(c for _, c in done)
        for r in sorted(recs, key=lambda r: r["t0"]):
            print(json.dumps(r), file=out)
        out.flush()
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
    if a.mode == "mix":
        line += (f"; list {a.list}{f' set {a.set}' if a.set is not None else ''}: {len(ROWS) + a.skipped} requests,"
                 f" {a.skipped} skipped (with {a.response_tokens} response tokens over the slot's {a.slot_tokens}),"
                 f" {'used up' if NEXT.value > len(ROWS) else f'{len(ROWS) - len(recs)} not sent'}")
    if cpu is not None:
        wall = time.monotonic() - t - 1.0                   # less the second before the clients' common start
        line += f"; client CPU {cpu:.2f} s in {wall:.2f} s, {cpu / wall if wall > 0 else 0:.2f} cores"
    print(line, file=sys.stderr, flush=True)
    return 0 if recs and all(ok(r) for r in recs) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
