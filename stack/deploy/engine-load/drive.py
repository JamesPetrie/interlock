"""The engine load test's driver: llama-server behind the stack's LlamaCppEngine, closed-loop clients at several
levels. engine-load.sbatch runs it in the job, next to the server it started:

    drive.py URL TOKENIZER REQUESTS.jsonl OUT_DIR [--levels 4,8,16] [--seconds 360] [--drain 180] [--packet 359]
             [--deadline EPOCH]

TOKENIZER: the tokenizer files' directory (mock: the stack's mock tokenizer). REQUESTS.jsonl: requests.py's list, sets
baseline, level0, level1, ... (one per level: the same shapes in the same order, texts of its own). First the
baseline requests, one at a time; then for the i-th level of C clients: C clients, each sending the next request of
set level<i> (in order, shared by the clients) once its last one has returned, for --seconds; then no new requests,
and those in flight end (at most --drain seconds more; those cut then count as failures). A level that could not end
by --deadline (epoch seconds) is not started.
Each response: greedy, packets of --packet tokens, max_new_tokens the request's response size, the adapter's cache
on, served on past end tokens as the stack serves it. Every request's ids sent and returned go to OUT_DIR/served.txt
(check-served.py reads it); each response's requests with their timings to OUT_DIR/load.json, with each level's
summary; the server's /metrics and nvidia-smi's memory per GPU (where nvidia-smi is) every 5 s to
OUT_DIR/samples.jsonl. A line per baseline request and per level on standard output, then RESULT and the levels'
summaries as JSON. table.py makes the tables.
"""
import argparse
import asyncio
import json
import os
import shutil
import statistics
import sys
import time

from ilstack.engines import LlamaCppEngine
from ilstack.tokenizers import HfTokenizer, MockTokenizer

HEAD = """# served.txt (drive.py): every response served through the stack's LlamaCppEngine (greedy), in the order they
# ended. Times in seconds from the driver's start. Per response:
# RESPONSE <n> <set>:c<clients> <name> packet <tokens> max <max_new_tokens> cache <on|off> requests <k> start <t> seconds <s>
# PROMPT <ids>                                   the request (the tokenizer's chat template)
# REQUEST <i> at <t> n_predict <n> cache <0|1> slot <named, - = none> SENT <ids>   each request: the ids sent
# REPLY <i> seconds <s> stop <type> slot <ran in> GOT <ids>                         the ids the server returned
# SERVED <ids>                                   the response as the engine returns it (fmt.finish): the packets in full
"""


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))] if xs else None


def rate(tokens, s):
    """Tokens a second, None for a response with no measurable time (s, to the microsecond, zero)."""
    return tokens / s if s > 0 else None


class Driver:
    def __init__(self, a):
        self.a = a
        os.makedirs(a.out, exist_ok=True)
        self.st = MockTokenizer() if a.tokenizer == "mock" else HfTokenizer(a.tokenizer)
        self.req = {}
        for row in open(a.requests):
            r = json.loads(row)
            self.req.setdefault(r["set"], []).append(r)
        self.fmts = {}
        self.t0 = time.monotonic()
        self.served_path = os.path.join(a.out, "served.txt")
        self.samples_path = os.path.join(a.out, "samples.jsonl")
        self.nserved = 0
        self.phase = "start"
        self.results = {"levels": {}, "baseline": [], "args": vars(a)}
        self.smi = shutil.which("nvidia-smi")

    def fmt_for(self, n):
        if n not in self.fmts:
            self.fmts[n] = self.st.format(n, self.a.packet)
        return self.fmts[n]

    def engine(self, fmt):
        """The adapter, keeping a record of each of its requests to the server."""
        drv = self

        class Rec(LlamaCppEngine):
            FIELDS = LlamaCppEngine.FIELDS + ["timings", "tokens_evaluated", "tokens_cached"]

            def __init__(self):
                super().__init__(drv.a.url, fmt)
                self.log, self.wire = [], []

            async def _http(self, method, path, body=None):
                t0 = time.monotonic()
                status, out = await super()._http(method, path, body)
                if path == "/completion":
                    tm = out.get("timings", {}) if isinstance(out, dict) else {}
                    ok = status == 200
                    self.log.append(dict(at=round(t0 - drv.t0, 3), s=round(time.monotonic() - t0, 3), status=status,
                                         sent=len(body["prompt"]), n_predict=body["n_predict"],
                                         cache=body["cache_prompt"], pin=body.get("id_slot"),
                                         got=len(out.get("tokens", [])) if ok else 0,
                                         stop=out.get("stop_type") if ok else None, slot=out.get("id_slot") if ok else None,
                                         prompt_n=tm.get("prompt_n"), cache_n=tm.get("cache_n"),
                                         prompt_ms=tm.get("prompt_ms"), predicted_n=tm.get("predicted_n"),
                                         predicted_ms=tm.get("predicted_ms")))
                    self.wire.append((list(body["prompt"]), list(out.get("tokens", [])) if ok else []))
                return status, out
        return Rec()

    def served(self, label, req, fmt, e, out, start, s):
        self.nserved += 1
        j = lambda ids: " ".join(map(str, ids))  # noqa: E731
        name = f"{req['set']}-{req['j']}-{req['book']}"
        rows = [f"RESPONSE {self.nserved} {label} {name} packet {fmt.packet_tokens or 0} max {fmt.max_new_tokens} "
                f"cache {'on' if e.cache_prompt else 'off'} requests {len(e.log)} start {start:.3f} seconds {s:.3f}",
                f"PROMPT {j(req['ids'])}"]
        for i, (r, (sent, got)) in enumerate(zip(e.log, e.wire), 1):
            pin = "-" if r["pin"] is None else r["pin"]
            rows += [f"REQUEST {i} at {r['at']:.3f} n_predict {r['n_predict']} cache {int(bool(r['cache']))} slot {pin} "
                     f"SENT {j(sent)}",
                     f"REPLY {i} seconds {r['s']:.3f} stop {r['stop']} slot {r['slot']} GOT {j(got)}"]
        rows.append(f"SERVED {j(out)}")
        new = not os.path.exists(self.served_path) or os.path.getsize(self.served_path) == 0
        with open(self.served_path, "a") as f:
            f.write((HEAD if new else "") + "\n".join(rows) + "\n")

    async def one(self, req, label):
        fmt = self.fmt_for(req["response"])
        e = self.engine(fmt)
        t0 = time.monotonic()
        rec = dict(set=req["set"], j=req["j"], label=label, request_len=req["request_len"], response=req["response"],
                   start=round(t0 - self.t0, 3))
        try:
            ids = await e.generate(req["ids"])
        except asyncio.CancelledError:
            rec.update(fail="cut at the end of the drain", log=e.log, s=round(time.monotonic() - t0, 6))
            raise
        except Exception as x:                          # noqa: BLE001 - a failure is a result here
            rec.update(fail=f"{type(x).__name__}: {str(x)[:160]}", log=e.log, s=round(time.monotonic() - t0, 6))
            return rec
        s = time.monotonic() - t0
        out = fmt.finish(ids)
        self.served(label, req, fmt, e, out, t0 - self.t0, s)
        acc, first = 0, None                            # time to the first full packet: the request that completed it
        for r in e.log:
            acc += min(r["got"], r["n_predict"])
            if first is None and acc >= self.a.packet:
                first = r["at"] + r["s"] - (t0 - self.t0)
        cut = fmt.cut(out)
        rec.update(s=round(s, 6), first_packet_s=round(first, 3) if first is not None else None, tokens=len(out),
                   requests=len(e.log), first_end=len(cut) if fmt.ended(cut) else None,
                   prompt_ms=round(sum(r["prompt_ms"] or 0 for r in e.log), 1),
                   predicted_ms=round(sum(r["predicted_ms"] or 0 for r in e.log), 1),
                   prompt_n=sum(r["prompt_n"] or 0 for r in e.log), cache_n=sum(r["cache_n"] or 0 for r in e.log),
                   log=e.log)
        rec["server_s"] = round((rec["prompt_ms"] + rec["predicted_ms"]) / 1000, 3)
        rec["wait_s"] = round(rec["s"] - rec["server_s"], 3)        # queueing, HTTP and the adapter's own time
        return rec

    async def sampler(self):
        """Every 5 s: the server's /metrics (requests processing and deferred, ...) and nvidia-smi's memory per GPU."""
        probe = LlamaCppEngine(self.a.url, self.fmt_for(self.a.packet))
        while True:
            row = {"t": round(time.monotonic() - self.t0, 1), "phase": self.phase}
            try:
                reader, writer = await asyncio.open_connection(probe.host, probe.port)
                writer.write(f"GET /metrics HTTP/1.1\r\nHost: {probe.host}\r\nConnection: close\r\n\r\n".encode())
                await writer.drain()
                body = (await reader.read()).decode(errors="replace")
                writer.close()
                for line in body.splitlines():
                    if line.startswith("llamacpp:") and " " in line:
                        k, v = line.split(" ", 1)
                        row[k[9:]] = float(v)
            except Exception as x:                      # noqa: BLE001
                row["metrics_error"] = str(x)[:80]
            if self.smi:
                try:
                    p = await asyncio.create_subprocess_exec(self.smi, "--query-gpu=index,memory.used",
                                                             "--format=csv,noheader,nounits",
                                                             stdout=asyncio.subprocess.PIPE,
                                                             stderr=asyncio.subprocess.DEVNULL)
                    o, _ = await p.communicate()
                    row["gpu_mib"] = [int(x.split(",")[1]) for x in o.decode().strip().splitlines()]
                except Exception as x:                  # noqa: BLE001
                    row["smi_error"] = str(x)[:80]
            with open(self.samples_path, "a") as f:
                f.write(json.dumps(row) + "\n")
            await asyncio.sleep(5)

    def summary(self, name, clients, rs, t_start, t_end):
        P = self.a.packet
        ok = [r for r in rs if "fail" not in r]
        fails = {}
        for r in rs:
            if "fail" in r:
                k = r["fail"].split(":")[0]
                fails[k] = fails.get(k, 0) + 1
        wall = t_end - t_start
        tok = sum(r["tokens"] for r in ok)
        d = dict(clients=clients, responses=len(ok), failures=fails, wall_s=round(wall, 1),
                 req_per_s=round(len(ok) / wall, 3) if wall > 0 else None,
                 gen_tok_per_s=round(tok / wall, 1) if wall > 0 else None,
                 gen_tok_per_s_per_stream=round(tok / wall / clients, 1) if wall > 0 else None,
                 one_packet=sum(1 for r in ok if r["response"] == P),
                 two_packet=sum(1 for r in ok if r["response"] == 2 * P),
                 requests_per_response=round(statistics.mean(r["requests"] for r in ok), 2) if ok else None,
                 ended_early=sum(1 for r in ok if r["first_end"] is not None))
        for k in ("first_packet_s", "s", "prompt_ms", "predicted_ms", "wait_s"):
            xs = [r[k] for r in ok if r.get(k) is not None]
            d[k] = dict(median=pct(xs, .5), p95=pct(xs, .95), max=max(xs) if xs else None)
        untimed = 0
        for size in (P, 2 * P):
            xs = [r for r in ok if r["response"] == size]
            rates = [x for x in (rate(r["tokens"], r["s"]) for r in xs) if x is not None]
            d[f"s_{size}"] = dict(median=pct([r["s"] for r in xs], .5), p95=pct([r["s"] for r in xs], .95),
                                  tok_per_s_median=pct(rates, .5), untimed=len(xs) - len(rates))
            untimed += len(xs) - len(rates)
        print(f"LEVEL {name} c={clients}: {len(ok)} responses"
              + (f" ({untimed} with no measurable time, left out of the tok/s medians)" if untimed else "")
              + f", {fails or 'no failures'}, {wall:.0f} s, "
              f"{d['req_per_s']} req/s, {d['gen_tok_per_s']} tok/s ({d['gen_tok_per_s_per_stream']} a stream); "
              f"first packet median {d['first_packet_s']['median']} p95 {d['first_packet_s']['p95']} max "
              f"{d['first_packet_s']['max']} s; end median {d['s']['median']} p95 {d['s']['p95']} max {d['s']['max']} "
              f"s; prompt ms median {d['prompt_ms']['median']}, gen ms median {d['predicted_ms']['median']}, wait "
              f"median {d['wait_s']['median']} p95 {d['wait_s']['p95']} s", flush=True)
        return d

    async def level(self, name, clients, reqs):
        it = iter(reqs)
        rs = []
        t_start = time.monotonic()

        async def client():
            while time.monotonic() - t_start < self.a.seconds:
                req = next(it, None)
                if req is None:
                    return
                rs.append(await self.one(req, f"{name}:c{clients}"))
        tasks = [asyncio.create_task(client()) for _ in range(clients)]
        _, pending = await asyncio.wait(tasks, timeout=self.a.seconds + self.a.drain)
        for t in pending:
            t.cancel()
        cut = len(pending)
        await asyncio.gather(*pending, return_exceptions=True)
        t_end = time.monotonic()
        if cut:
            print(f"LEVEL {name}: {cut} clients cut at the end of the drain", flush=True)
        d = self.summary(name, clients, rs, t_start, t_end)
        d["cut_clients"] = cut
        d["t_start"], d["t_end"] = round(t_start - self.t0, 1), round(t_end - self.t0, 1)
        return d, rs

    def save(self, every):
        with open(os.path.join(self.a.out, "load.json"), "w") as f:
            json.dump(dict(self.results, responses=every), f)

    async def main(self):
        a = self.a
        probe = LlamaCppEngine(a.url, self.fmt_for(a.packet))
        await probe.ready(every=1)
        _, props = await probe._http("GET", "/props")
        self.results["props"] = {k: props.get(k) for k in ("total_slots", "build_info")}
        self.results["props"]["n_ctx_slot"] = props.get("default_generation_settings", {}).get("n_ctx")
        print("props", self.results["props"], "levels", a.levels, "seconds", a.seconds, "drain", a.drain, flush=True)
        smp = asyncio.create_task(self.sampler())
        self.phase = "baseline"
        for req in self.req.get("baseline", []):        # one lone request of each response size
            r = await self.one(req, "baseline:c1")
            self.results["baseline"].append(r)
            print(f"BASELINE request {r['request_len']} + response {r['response']}: "
                  + (f"FAILED {r['fail']}" if "fail" in r else
                     f"first packet {r['first_packet_s']} s, end {r['s']} s, {r['requests']} requests, "
                     f"prompt {r['prompt_ms']} ms ({r['prompt_n']} evaluated), gen {r['predicted_ms']} ms, "
                     + (f"{rate(r['tokens'], r['s']):.1f} tok/s" if r["s"] > 0 else "no measurable time (no tok/s)")
                     + f", wait {r['wait_s']} s, first end {r['first_end']}"), flush=True)
        every = []
        for i, c in enumerate(int(x) for x in a.levels.split(",")):
            if a.deadline and time.time() + a.seconds + a.drain > a.deadline:
                print(f"LEVEL c={c} not started: it could not end by the deadline", flush=True)
                break
            if f"level{i}" not in self.req:
                print(f"LEVEL c={c} not started: the list has no set level{i}", flush=True)
                break
            self.phase = f"level{i}"
            d, rs = await self.level(f"level{i}", c, self.req[f"level{i}"])
            self.results["levels"][f"c{c}"] = d
            every += rs
            self.save(every)
        self.phase = "end"
        await asyncio.sleep(1)
        smp.cancel()
        self.save(every)
        print("RESULT", json.dumps({k: {kk: v[kk] for kk in ("responses", "req_per_s", "gen_tok_per_s",
                                                            "gen_tok_per_s_per_stream", "failures")}
                                    for k, v in self.results["levels"].items()}), flush=True)
        return 0 if all(not v["failures"] and not v["cut_clients"] for v in self.results["levels"].values()) else 1


def main(argv):
    ap = argparse.ArgumentParser(prog="drive.py", description="the engine load test's driver")
    ap.add_argument("url")
    ap.add_argument("tokenizer")
    ap.add_argument("requests")
    ap.add_argument("out")
    ap.add_argument("--levels", default="4,8,16")
    ap.add_argument("--seconds", type=float, default=360)
    ap.add_argument("--drain", type=float, default=180)
    ap.add_argument("--packet", type=int, default=359)
    ap.add_argument("--deadline", type=float, default=0, help="epoch seconds: start no level that could not end by then")
    return asyncio.run(Driver(ap.parse_args(argv)).main())


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
