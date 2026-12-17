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
    load.py [options] sessions PHASE SESSIONS SECONDS LIST   SESSIONS chat sessions at once (threads of this
                                                  process), each sending the turns of the next session of LIST
                                                  (gen_wildchat.py's chat replay: a line per session, each turn's
                                                  request as token ids) one after the other, each turn's ids as a
                                                  completions request's prompt as soon as the turn before is answered;
                                                  sessions in the list's order, shared by all, for SECONDS (no turn is
                                                  started after; those sent run to their end) or until the list is used
                                                  up; for the real engine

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
sessions neither: its records have the client, set, j (the list's session), pass, k (the turn), request_len,
prompt_tokens (the API's count, which must be request_len), sha256, finish_reason, tokens and, with --packet-tokens
(default $PACKET_TOKENS), packets (the response's packets on the wire). A turn whose request with --response-tokens
(default $MAX_NEW_TOKENS) is longer than --total-tokens (default 4096) ends its session, unsent, as does a turn not
answered with 200; a turn not yet sent when SECONDS are over is left. --start N begins at the list's N-th session (a
phase after another: the number the one before printed); --passes 2 goes through the list once more from its start
when it is used up (default 1: the phase ends there and says so); --set as mix's. A progress line on standard error
every --report seconds (default 60), then the line as above with the sessions' counts, the packets, the prompt
length mismatches, where the list stands (the next --start, or used up) and the clients' CPU time; exit status 0 when
every request was answered with 200 and its prompt length matched.
health writes /health's answer as one JSON line (with "health": LABEL) and prints "health LABEL: " with the
frontend's counters (completions, retries, lost, refused, timeouts, failures, the certificates' and not_opened) and
the clock's (locked, syncs, landed_mean/p90/max: where in the bucket packets were checked, as a fraction of it;
send_err_us_mean/max, dropped); exit status 1 when it gets no answer or a certificate mismatched
(certificates_mismatched).
Options: --url (default http://$TAP_CLIENT_NODE:8000/v1/chat/completions; once and sessions: .../v1/completions; mix:
a chat URL only; sessions: no chat URL), --keys (the directory with api.key, default $IL_KEYS), --timeout (seconds per
request, default 60), --out.
"""
import argparse
import hashlib
import http.client
import json
import multiprocessing
import os
import sys
import threading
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


def answer(url: str, key: str, timeout: float, body: dict, rec: dict, prompt_tokens: bool = False) -> dict:
    """One completions request (a chat one to a URL ending in /chat/completions), its text not checked: into rec, its
    start (t0), the HTTP status (or the error with no answer), with a 200 the text's sha256, finish_reason and tokens
    (and prompt_tokens when asked), else the error, and the seconds it took; rec returned."""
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
            if prompt_tokens:
                rec["prompt_tokens"] = (out.get("usage") or {}).get("prompt_tokens")
        else:
            rec["error"] = data[:200].decode("utf-8", "replace")
    except (OSError, http.client.HTTPException, ValueError, KeyError, IndexError, TypeError) as e:
        rec["status"] = type(e).__name__
        rec["error"] = str(e)[:200]
    rec["seconds"] = round(time.monotonic() - t, 4)
    return rec


class Sessions:
    """sessions' list, read line by line in its order by all clients (a lock): the next session of the set wanted
    (all: None), with its number in the set and the pass; at the list's end, again from its start while passes are
    left. A line that is no session of gen_wildchat.py's list ends the list (`error`)."""

    def __init__(self, path: str, wanted: str | None, start: int, passes: int):
        self.path, self.wanted, self.passes = path, wanted, passes
        self.f = open(path)
        self.lock = threading.Lock()
        self.pass_, self.n, self.line, self.taken = 1, 0, 0, 0
        self.used_up, self.error = False, None
        while self.n < start and self._next() is not None:
            pass
        self.first = self._next() if self.n == start else None     # read ahead: the list checked before any is sent

    @property
    def next_start(self) -> int:
        """The --start of a phase after this one: the sessions of the set read in this pass, less one read ahead."""
        return self.n - (self.first is not None)

    def _next(self) -> tuple[int, int, dict] | None:
        while not self.used_up:
            line = self.f.readline()
            if not line:
                if self.pass_ >= self.passes or self.n == 0:
                    self.used_up = True
                    break
                self.pass_, self.n, self.line = self.pass_ + 1, 0, 0
                self.f.seek(0)
                continue
            self.line += 1
            if not line.strip():
                continue
            try:
                r = json.loads(line)
                ok = isinstance(r, dict) and isinstance(r.get("turns"), list) and r["turns"] and all(
                    isinstance(t, dict) and type(t.get("request_len")) is int and isinstance(t.get("ids"), list)
                    and len(t["ids"]) == t["request_len"] for t in r["turns"])
            except ValueError:
                ok = False
            if not ok:
                self.error = (f"{self.path}:{self.line} is no session of gen_wildchat.py's list (turns, each with "
                              f"request_len and as many ids)")
                self.used_up = True
                break
            if self.wanted is not None and r.get("set") != self.wanted:
                continue
            self.n += 1
            return self.n - 1, self.pass_, r
        return None

    def take(self) -> tuple[int, int, dict] | None:
        with self.lock:
            got, self.first = self.first or self._next(), None
            self.taken += got is not None
            return got


def sessions_settings(a, url: str) -> str | None:
    """sessions' settings checked, the list opened at --start (a.list_): what is wrong, or None."""
    if urllib.parse.urlsplit(url).path.endswith("/chat/completions"):
        return f"--url {url} is a chat API: the list's requests are token ids, for .../v1/completions"
    if a.sessions < 1 or a.seconds <= 0:
        return "SESSIONS and SECONDS above zero, please"
    if a.start < 0 or a.passes < 1:
        return "--start from 0 and --passes from 1, please"
    for opt, env, what in (("response_tokens", "MAX_NEW_TOKENS", "the deployment's response length"),):
        v = getattr(a, opt)
        if v is None:
            return f"no --{opt.replace('_', '-')} and no {env}: {what}"
        if not v.isdigit() or int(v) < 1:
            return f"--{opt.replace('_', '-')} {v} is not a whole number above zero"
        setattr(a, opt, int(v))
    if a.packet_tokens in (None, ""):
        a.packet_tokens = "0"
    if not a.packet_tokens.isdigit():
        return f"--packet-tokens {a.packet_tokens} is not a whole number"
    a.packet_tokens = int(a.packet_tokens)
    try:
        a.list_ = Sessions(a.list, a.set, a.start, a.passes)
    except OSError as e:
        return f"the list: {e.strerror}: {e.filename}"
    if a.list_.error:
        return a.list_.error
    if a.list_.first is None:
        return (f"no session of {a.list}{f' set {a.set}' if a.set is not None else ''} from --start {a.start}: "
                f"{a.list_.n} in all")
    return None


def run_sessions(a, url: str, key: str, out) -> tuple[list[dict], dict]:
    """sessions: the clients, a thread each, from one moment; their records (written as they come) and the counts."""
    lst, lock = a.list_, threading.Lock()
    recs: list = []
    counts = dict.fromkeys(("done", "cut", "failed", "left", "unsent", "open"), 0)
    start = time.time() + 1.0
    end = start + a.seconds

    def add(k: str, n: int = 1) -> None:
        with lock:
            counts[k] += n

    def client(c: int) -> None:
        time.sleep(max(0.0, start - time.time()))
        while time.time() < end:
            got = lst.take()
            if got is None:
                return
            n, pss, row = got
            for i, turn in enumerate(row["turns"]):
                if time.time() >= end:
                    add("left")
                    break
                if turn["request_len"] + a.response_tokens > a.total_tokens:
                    add("cut")
                    add("unsent", len(row["turns"]) - i)
                    break
                add("open")
                rec = answer(url, key, a.timeout, {"prompt": turn["ids"]},
                             {"phase": a.phase, "client": c, "set": row.get("set"), "j": row.get("j"), "pass": pss,
                              "k": turn.get("k", i), "request_len": turn["request_len"]}, prompt_tokens=True)
                add("open", -1)
                if a.packet_tokens and isinstance(rec.get("tokens"), int):
                    rec["packets"] = -(-rec["tokens"] // a.packet_tokens)
                with lock:
                    recs.append(rec)
                    print(json.dumps(rec), file=out, flush=True)
                if rec["status"] != 200:
                    add("failed")
                    break
            else:
                add("done")

    threads = [threading.Thread(target=client, args=(c,), daemon=True) for c in range(a.sessions)]
    for th in threads:
        th.start()
    due = time.monotonic() + a.report
    while alive := [th for th in threads if th.is_alive()]:
        alive[0].join(timeout=max(0.0, due - time.monotonic()))
        if time.monotonic() < due:
            continue
        due += a.report
        with lock:
            good = sum(1 for r in recs if ok(r))
            line = (f"phase {a.phase} +{time.time() - start:.0f} s: {len(recs)} answered, ok {good}, open "
                    f"{counts['open']}, sessions taken {lst.taken}, cut {counts['cut']}, failed {counts['failed']}")
        print(line, file=sys.stderr, flush=True)
    return recs, counts


def sessions_line(a, recs: list[dict], counts: dict) -> str:
    """sessions' part of the summary line."""
    lst = a.list_
    pk = [r["packets"] for r in recs if "packets" in r]
    bad = sum(1 for r in recs if r["status"] == 200 and r.get("prompt_tokens") != r["request_len"])
    where = ("used up" if lst.used_up and lst.error is None else
             f"next --start {lst.next_start}" if lst.error is None else lst.error)
    return (f"; sessions of {a.list}{f' set {a.set}' if a.set is not None else ''} from --start {a.start}: "
            f"{lst.taken} taken, {counts['done']} with every turn answered, {counts['cut']} ended at a turn over "
            f"{a.total_tokens} tokens with {a.response_tokens} response tokens ({counts['unsent']} turns not sent), "
            f"{counts['failed']} at a turn not answered with 200, {counts['left']} left at the end of the time; "
            + (f"response packets {sum(pk)} (mean {sum(pk) / len(pk):.2f}); " if pk else "")
            + f"prompt length mismatches {bad}; list {where} (pass {lst.pass_} of {a.passes})")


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
    n = sub.add_parser("sessions")
    n.add_argument("phase")
    n.add_argument("sessions", type=int)
    n.add_argument("seconds", type=float)
    n.add_argument("list")
    n.add_argument("--set")
    n.add_argument("--start", type=int, default=0)
    n.add_argument("--passes", type=int, default=1)
    n.add_argument("--response-tokens", default=os.environ.get("MAX_NEW_TOKENS"))
    n.add_argument("--total-tokens", type=int, default=4096)
    n.add_argument("--packet-tokens", default=os.environ.get("PACKET_TOKENS"))
    n.add_argument("--report", type=float, default=60.0)
    a = ap.parse_args(argv)
    url = a.url
    if not url:
        if not os.environ.get("TAP_CLIENT_NODE"):
            print("load.py: no --url and no TAP_CLIENT_NODE (the site file) for the frontend's", file=sys.stderr)
            return 1
        url = (f"http://{os.environ['TAP_CLIENT_NODE']}:8000/v1/"
               f"{'' if a.mode in ('once', 'sessions') else 'chat/'}completions")
    if a.mode == "mix":
        why = mix_settings(a, url)
        if why:
            print(f"load.py: mix: {why}", file=sys.stderr)
            return 1
    if a.mode == "sessions":
        why = sessions_settings(a, url)
        if why:
            print(f"load.py: sessions: {why}", file=sys.stderr)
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
    elif a.mode == "sessions":
        cpu = time.process_time()                           # the clients are this process's threads
        recs, counts = run_sessions(a, url, key, out)
        cpu = time.process_time() - cpu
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
    if a.mode == "sessions":
        line += sessions_line(a, recs, counts)
    if cpu is not None:
        wall = time.monotonic() - t - 1.0                   # less the second before the clients' common start
        line += f"; client CPU {cpu:.2f} s in {wall:.2f} s, {cpu / wall if wall > 0 else 0:.2f} cores"
    print(line, file=sys.stderr, flush=True)
    if a.mode == "sessions" and (a.list_.error or any(r.get("prompt_tokens") != r["request_len"]
                                                      for r in recs if r["status"] == 200)):
        return 1
    return 0 if recs and all(ok(r) for r in recs) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
