"""Engine load test, vLLM, large batches: load_vllm.py (2026-12-17) for a ladder of closed-loop stages up to hundreds of
parallel requests, fed from one request list (gen_sharegpt.py), with GPU and vLLM counters sampled for the memory-or-FLOP
question.

usage: python load_vllm_ladder.py STACK_DIR MODEL TOKENIZER_DIR REQUESTS.jsonl OUT_DIR [--tp 4] [--gpu-mem 0 (vLLM's own)]
         [--engine-arg KEY=VALUE ...] [--levels 4,16,64,256,512] [--seconds 360] [--drain 120] [--packet 359]
         [--fit-until EPOCH] [--min-stage 60] [--live 620] [--every 5]

The engine: the stack's VllmEngine(MODEL, fmt, tensor_parallel_size=TP, **engine args) (gpu_memory_utilization only
with --gpu-mem above 0), greedy, built once; views of it per response size, as load_vllm.py. Changed against
load_vllm.py, for hundreds of streams in one process: vLLM returns each response's new tokens only (output_kind DELTA,
as vLLM's server streams; the tool adds them up), the format's end is checked when a packet is full (a packet
format's response can only end there), and served.txt is written at the end of each stage.
Requests: the two baseline requests alone, then the stages, all drawing the next unused request of the one list (set
"pool") in order, each request at most once: a stage with N parallel requests keeps N in flight, each slot taking the
next request when its response ends; a stage whose list runs out ends there and no further stage starts (said; nothing
is repeated). --fit-until: once the engine is up, the stages are
shortened equally so that baseline + all stages (each seconds + drain at most) end by then. Guard: once the engine
is up, a stage of more parallel requests than the KV cache holds at --live tokens a request (the mean request + half
the mean response + a part block) is replaced by one of as many as it holds (said).
Per stage: responses completed, failed and cut at the end of the drain; tokens a second over the stage with its drain
(completed responses' tokens / the stage's wall time) and over the steady window [start + min(60, seconds/4), start +
seconds] (every response's tokens spread evenly from its first token to its end, cut ones' too); both in total and per
parallel request; per response size (packets): count, median seconds and tokens a second; seconds to the first token, the first packet and the end (median, p95, max).
Every --every seconds into OUT_DIR/samples.jsonl: nvidia-smi per GPU (utilisation, memory-controller utilisation,
power, memory used, SM and memory clocks), vLLM's own counters (Prometheus registry in this process: requests running
and waiting, KV cache use, preemptions, prompt and generation tokens, tokens per iteration as the histogram's sum and
count, prefix cache queries and hits), this process's CPU (share of one core) and the requests in flight.
Records: OUT_DIR/served.txt (as load_vllm.py; holds token ids: never for the repo), OUT_DIR/load.json (per response:
set, index, stage, times, lengths; no ids), OUT_DIR/samples.jsonl.
"""
import argparse
import asyncio
import json
import os
import statistics
import sys
import time

ap = argparse.ArgumentParser()
ap.add_argument("stack")
ap.add_argument("model")
ap.add_argument("tok")
ap.add_argument("requests")
ap.add_argument("out")
ap.add_argument("--tp", type=int, default=4)
ap.add_argument("--gpu-mem", type=float, default=0, help="gpu_memory_utilization; 0: not set (vLLM's own default)")
ap.add_argument("--engine-arg", action="append", default=[])
ap.add_argument("--levels", default="4,16,64,256,512")
ap.add_argument("--seconds", type=float, default=360)
ap.add_argument("--drain", type=float, default=120)
ap.add_argument("--packet", type=int, default=359)
ap.add_argument("--fit-until", type=float, default=0, help="epoch seconds: shorten the stages equally to end by then")
ap.add_argument("--min-stage", type=float, default=60, help="no load test if the stages would be shorter (seconds)")
ap.add_argument("--live", type=float, default=700, help="KV tokens a request holds on average, for the guard")
ap.add_argument("--every", type=float, default=5)
a = ap.parse_args()
sys.path.insert(0, a.stack)
from ilstack.engines import VllmEngine  # noqa: E402
from ilstack.tokenizers import HfTokenizer  # noqa: E402
from ilstack.cli import _engine_arg, _engine_args  # noqa: E402

os.makedirs(a.out, exist_ok=True)
st = HfTokenizer(a.tok)
REQ = {}
for row in open(a.requests):
    r = json.loads(row)
    REQ.setdefault(r["set"], []).append(r)
POOL = iter(REQ["pool"])
pool_used = [0]
FMT = {}
T0 = time.monotonic()
SERVED = os.path.join(a.out, "served.txt")
HEAD = """# served.txt (load_vllm_ladder.py): every response served through the stack's VllmEngine (greedy), stage by stage
# in the order they ended. Times in seconds from the driver's start. Per response:
# RESPONSE <n> <stage>:p<parallel> <name> packet <tokens> max <max_new_tokens> cache <on|off> requests <k> start <t> seconds <s>
# PROMPT <ids>                                   the request (Meta's chat template, BOS first)
# REQUEST <i> at <t> n_predict <n> cache <0|1> slot <named, - = none> SENT <ids>   the one generate() call: the ids sent
# REPLY <i> seconds <s> stop <type> slot <ran in> GOT <ids>                         the ids vLLM returned
# SERVED <ids>                                   the response as the engine returns it (fmt.finish): the packets in full
"""
nserved = [0]
lines = []                                              # served.txt rows of the current stage
results = {"levels": {}, "baseline": [], "args": vars(a)}
ENGINE = [None]
inflight = [0]


def fmt_for(n):
    if n not in FMT:
        FMT[n] = st.format(n, a.packet)
    return FMT[n]


class Timed(VllmEngine):
    """The stack's VllmEngine.generate, with time marks (first token, first full packet), its ids kept as they come,
    vLLM's output as deltas, and the format's end checked when a packet is full."""

    async def generate(self, tokens):
        import uuid
        request_id, ids, packets = uuid.uuid4().hex, [], 0
        self.marks, self.ids = {}, ids
        seen = False
        async for out in self.engine.generate({"prompt_token_ids": tokens}, self.sampling, request_id=request_id):
            if not out.outputs:
                continue
            seen = True
            ids += out.outputs[0].token_ids               # this output's new tokens (DELTA)
            now = time.monotonic()
            if ids and "first_token" not in self.marks:
                self.marks["first_token"] = now
            if len(ids) >= a.packet and "first_packet" not in self.marks:
                self.marks["first_packet"] = now
            if self.fmt.packet_tokens:
                full = len(ids) // self.fmt.packet_tokens
                if full > packets or out.finished:
                    packets = full
                    if self.fmt.response_complete(self.fmt.finish(ids)):
                        await self.engine.abort(request_id)
                        break
            elif self.fmt.line_end and self.fmt.response_complete(self.fmt.finish(ids)):
                await self.engine.abort(request_id)
                break
        if not seen:
            raise RuntimeError("engine produced no output")
        self.got = ids
        return ids


def view(fmt):
    """The one engine, for format fmt: what VllmEngine.__init__ sets for it, without building another vLLM engine."""
    from vllm.sampling_params import RequestOutputKind
    e = Timed.__new__(Timed)
    e.engine, e.fmt = ENGINE[0].engine, fmt
    e.sampling = ENGINE[0].sampling.clone()
    e.sampling.max_tokens = fmt.max_new_tokens
    e.sampling.output_kind = RequestOutputKind.DELTA
    e.cache_prompt = True
    e.marks, e.got, e.ids = {}, [], []
    return e


def served(label, req, fmt, e, out, start, s, at):
    nserved[0] += 1
    j = lambda ids: " ".join(map(str, ids))  # noqa: E731
    name = f"{req['set']}-{req['j']}"
    lines.append("\n".join([
        f"RESPONSE {nserved[0]} {label} {name} packet {fmt.packet_tokens or 0} max {fmt.max_new_tokens} "
        f"cache on requests 1 start {start:.3f} seconds {s:.3f}",
        f"PROMPT {j(req['ids'])}",
        f"REQUEST 1 at {at:.3f} n_predict {fmt.max_new_tokens} cache 1 slot - SENT {j(req['ids'])}",
        f"REPLY 1 seconds {s:.3f} stop - slot - GOT {j(e.got)}",
        f"SERVED {j(out)}"]))


def flush_served():
    new = not os.path.exists(SERVED) or os.path.getsize(SERVED) == 0
    with open(SERVED, "a") as f:
        f.write((HEAD if new else "") + "".join(x + "\n" for x in lines))
    lines.clear()


async def one(req, label, sink):
    fmt = fmt_for(req["response"])
    e = view(fmt)
    t0 = time.monotonic()
    rec = dict(set=req["set"], j=req["j"], label=label, request_len=req["request_len"], response=req["response"],
               start=round(t0 - T0, 3))
    sink.append(rec)
    inflight[0] += 1
    try:
        ids = await e.generate(req["ids"])
    except asyncio.CancelledError:
        m = e.marks
        rec.update(fail="cut at the end of the drain", s=round(time.monotonic() - t0, 3), tokens_so_far=len(e.ids),
                   first_token_s=round(m["first_token"] - t0, 3) if "first_token" in m else None)
        raise
    except Exception as x:                               # noqa: BLE001 - a failure is a result here
        rec.update(fail=f"{type(x).__name__}: {str(x)[:160]}", s=round(time.monotonic() - t0, 3))
        return rec
    finally:
        inflight[0] -= 1
    s = time.monotonic() - t0
    out = fmt.finish(ids)
    served(label, req, fmt, e, out, t0 - T0, s, t0 - T0)
    m = e.marks
    cut = fmt.cut(out)
    rec.update(s=round(s, 3), tokens=len(out), requests=1, first_end=len(cut) if fmt.ended(cut) else None,
               first_token_s=round(m["first_token"] - t0, 3) if "first_token" in m else None,
               first_packet_s=round(m["first_packet"] - t0, 3) if "first_packet" in m else None, got=len(ids))
    return rec


SAMPLES = os.path.join(a.out, "samples.jsonl")
phase = ["start"]
SMI = "index,utilization.gpu,utilization.memory,power.draw,memory.used,clocks.sm,clocks.mem"
KEYS = ("num_requests_running", "num_requests_waiting", "kv_cache_usage", "preemption", "prompt_tokens",
        "generation_tokens", "prefix_cache")


def vllm_stats():
    from vllm.v1.metrics.reader import Counter, Gauge, Histogram, get_metrics_snapshot
    out = {}
    for m in get_metrics_snapshot():
        n = m.name.removeprefix("vllm:")
        if isinstance(m, Histogram) and "iteration_tokens" in n:
            out[n + ":sum"] = out.get(n + ":sum", 0) + m.sum
            out[n + ":count"] = out.get(n + ":count", 0) + m.count
        elif isinstance(m, (Counter, Gauge)) and any(k in n for k in KEYS):
            out[n] = out.get(n, 0) + m.value
    return out


async def sampler():
    cpu0, t0 = time.process_time(), time.monotonic()
    while True:
        await asyncio.sleep(a.every)
        now, cpu = time.monotonic(), time.process_time()
        row = {"t": round(now - T0, 1), "phase": phase[0], "inflight": inflight[0],
               "cpu_core_share": round((cpu - cpu0) / max(1e-6, now - t0), 3)}
        cpu0, t0 = cpu, now
        try:
            p = await asyncio.create_subprocess_exec("nvidia-smi", f"--query-gpu={SMI}", "--format=csv,noheader,nounits",
                                                     stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            o, _ = await p.communicate()
            cols = list(zip(*[[x.strip() for x in ln.split(",")] for ln in o.decode().strip().splitlines()]))
            for name, col in zip(SMI.split(",")[1:], cols[1:]):
                row[name] = [float(x) if x.replace(".", "", 1).isdigit() else x for x in col]
        except Exception as x:                           # noqa: BLE001
            row["smi_error"] = str(x)[:80]
        try:
            row["vllm"] = vllm_stats()
        except Exception as x:                           # noqa: BLE001
            row["vllm_error"] = f"{type(x).__name__}: {str(x)[:80]}"
        with open(SAMPLES, "a") as f:
            f.write(json.dumps(row) + "\n")


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))] if xs else None


def summary(name, clients, rs, t_start, t_end, ran_out):
    ok = [r for r in rs if "fail" not in r]
    fails = {}
    for r in rs:
        if "fail" in r:
            k = r["fail"].split(":")[0]
            fails[k] = fails.get(k, 0) + 1
    wall = t_end - t_start
    tok = sum(r["tokens"] for r in ok)
    w0 = t_start - T0 + min(60.0, a.seconds / 4)
    w1 = t_start - T0 + a.seconds
    wtok = 0.0
    for r in rs:
        n = r.get("tokens", r.get("tokens_so_far", 0))
        if not n or r.get("first_token_s") is None:
            continue
        ft, end = r["start"] + r["first_token_s"], r["start"] + r["s"]
        span = max(end - ft, 1e-6)
        wtok += n * max(0.0, min(end, w1) - max(ft, w0)) / span
    wrate = wtok / (w1 - w0) if w1 > w0 else None
    d = dict(parallel=clients, responses=len(ok), failures=fails, wall_s=round(wall, 1), list_ran_out=ran_out,
             req_per_s=round(len(ok) / wall, 3) if wall > 0 else None,
             gen_tok_per_s=round(tok / wall, 1) if wall > 0 else None,
             gen_tok_per_s_per_parallel_request=round(tok / wall / clients, 2) if wall > 0 else None,
             window_s=[round(w0, 1), round(w1, 1)],
             window_tok_per_s=round(wrate, 1) if wrate is not None else None,
             window_tok_per_s_per_parallel_request=round(wrate / clients, 2) if wrate is not None else None,
             ended_early=sum(1 for r in ok if r["first_end"] is not None))
    for k in ("first_token_s", "first_packet_s", "s"):
        xs = [r[k] for r in ok if r.get(k) is not None]
        d[k] = dict(median=pct(xs, .5), p95=pct(xs, .95), max=max(xs) if xs else None)
    d["by_packets"] = {}
    for k in sorted({r["response"] // a.packet for r in ok}):
        xs = [r for r in ok if r["response"] // a.packet == k]
        d["by_packets"][k] = dict(responses=len(xs), s_median=pct([r["s"] for r in xs], .5),
                                  tok_per_s_median=pct([r["tokens"] / r["s"] for r in xs], .5))
    print(f"STAGE {name}, {clients} parallel requests: {len(ok)} responses, {fails or 'no failures'}, {wall:.0f} s"
          f"{', REQUEST LIST RAN OUT' if ran_out else ''}; {d['gen_tok_per_s']} tok/s "
          f"({d['gen_tok_per_s_per_parallel_request']} per parallel request), steady window {d['window_tok_per_s']} "
          f"tok/s ({d['window_tok_per_s_per_parallel_request']} per parallel request); "
          f"first token median {d['first_token_s']['median']} p95 {d['first_token_s']['p95']} max "
          f"{d['first_token_s']['max']} s; first packet median {d['first_packet_s']['median']} p95 "
          f"{d['first_packet_s']['p95']} max {d['first_packet_s']['max']} s; end median {d['s']['median']} p95 "
          f"{d['s']['p95']} max {d['s']['max']} s", flush=True)
    return d


async def level(name, clients):
    rs = []
    ran_out = [False]
    t_start = time.monotonic()

    async def client():
        while time.monotonic() - t_start < a.seconds:
            req = next(POOL, None)
            if req is None:
                ran_out[0] = True
                return
            pool_used[0] += 1
            await one(req, f"{name}:p{clients}", rs)
    tasks = [asyncio.create_task(client()) for _ in range(clients)]
    done, pending = await asyncio.wait(tasks, timeout=a.seconds + a.drain)
    for t in pending:
        t.cancel()
    cut = len(pending)
    await asyncio.gather(*pending, return_exceptions=True)
    t_end = time.monotonic()
    if cut:
        print(f"STAGE {name}: {cut} requests in flight cut at the end of the drain", flush=True)
    d = summary(name, clients, rs, t_start, t_end, ran_out[0])
    d["cut_in_flight"] = cut
    d["t_start"], d["t_end"] = round(t_start - T0, 1), round(t_end - T0, 1)
    d["list_used_after"] = pool_used[0]
    flush_served()
    return d, rs


async def main():
    t = time.monotonic()
    kw = _engine_args([_engine_arg(w) for w in a.engine_arg])
    if a.gpu_mem > 0:
        kw["gpu_memory_utilization"] = a.gpu_mem
    ENGINE[0] = Timed(a.model, fmt_for(2 * a.packet), tensor_parallel_size=a.tp, **kw)
    up = time.monotonic() - t
    results["engine"] = dict(model=a.model, tp=a.tp, gpu_mem=a.gpu_mem or None, engine_args=a.engine_arg,
                             up_s=round(up, 1))
    print(f"engine up after {up:.0f} s (job time {time.monotonic() - T0:.0f} s)", flush=True)
    levels = [int(x) for x in a.levels.split(",")]
    try:
        cc = ENGINE[0].engine.vllm_config.cache_config
        cap = int(cc.num_gpu_blocks) * int(cc.block_size or 16)
    except Exception as x:                               # noqa: BLE001
        cap = None
        print(f"KV cache size not readable here ({type(x).__name__}); stages as planned", flush=True)
    results["kv_cache_tokens"] = cap
    if cap:
        holds = int(cap / a.live)
        print(f"KV cache {cap} tokens: holds about {holds} requests at {a.live:.0f} tokens each", flush=True)
        if levels[-1] > holds:
            kept = [c for c in levels if c <= holds]
            levels = kept + ([holds] if not kept or holds > kept[-1] else [])
            print(f"GUARD: stages above {holds} parallel requests replaced: stages now {levels}", flush=True)
    results["levels_run"] = levels
    if a.fit_until:
        left = a.fit_until - time.time()
        fit = int((left - 30) / len(levels) - a.drain)
        if fit < a.seconds:
            print(f"stages shortened equally: {fit} s each instead of {a.seconds:.0f} (left {left:.0f} s)", flush=True)
            a.seconds = fit
    results["seconds"] = a.seconds
    print("stages (parallel requests)", ",".join(map(str, levels)), "seconds", a.seconds, "drain", a.drain,
          "requests in the list", len(REQ["pool"]), flush=True)
    if a.seconds < a.min_stage:
        print(f"less than {a.min_stage:.0f} s a stage: no load test", flush=True)
        return
    smp = asyncio.create_task(sampler())
    phase[0] = "baseline"
    for req in REQ["baseline"]:                         # one lone request of each response size
        sink = []
        r = await one(req, "baseline:p1", sink)
        results["baseline"].append(r)
        print(f"BASELINE request {r['request_len']} + response {r['response']}: "
              + (f"FAILED {r['fail']}" if "fail" in r else
                 f"first token {r['first_token_s']} s, first packet {r['first_packet_s']} s, end {r['s']} s, "
                 f"{r['tokens'] / r['s']:.1f} tok/s, first end {r['first_end']}"), flush=True)
    flush_served()
    every = []
    for i, c in enumerate(levels):
        phase[0] = f"p{c}"
        d, rs = await level(f"stage{i}", c)
        results["levels"][f"p{c}"] = d
        every += rs
        json.dump(dict(results, responses=every), open(os.path.join(a.out, "load.json"), "w"))
        if d["list_ran_out"]:
            print("the request list ran out: no further stages", flush=True)
            break
    phase[0] = "end"
    await asyncio.sleep(a.every + 1)
    smp.cancel()
    json.dump(dict(results, responses=every), open(os.path.join(a.out, "load.json"), "w"))
    print("RESULT", json.dumps({k: {kk: v[kk] for kk in ("responses", "gen_tok_per_s",
                                                        "gen_tok_per_s_per_parallel_request", "window_tok_per_s",
                                                        "window_tok_per_s_per_parallel_request", "failures")}
                                for k, v in results["levels"].items()}), flush=True)


asyncio.run(main())
