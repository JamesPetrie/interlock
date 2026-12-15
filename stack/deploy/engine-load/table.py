"""The tables of a run of drive.py, from its OUT_DIR (load.json, samples.jsonl):

    table.py OUT_DIR

The baseline requests; per level its responses, rates, the times to the first packet and to the end with prompt
processing and generation apart, the wait outside the server, the server's slots in use and requests deferred, the
busy slots and the time of a decode (differences of the server's counters over the level: its own
n_busy_slots_per_decode is a ratio since the server started), the GPUs' memory; then one markdown table of the levels.
"""
import json
import os
import sys

d = sys.argv[1]
L = json.load(open(os.path.join(d, "load.json")))
S = [json.loads(x) for x in open(os.path.join(d, "samples.jsonl"))]
P = L["args"]["packet"]


def q(xs, p):
    xs = sorted(x for x in xs if x is not None)
    return xs[min(len(xs) - 1, int(round(p * (len(xs) - 1))))] if xs else None


def f(x, n=1):
    return "-" if x is None else f"{x:.{n}f}"


print("BASELINE (one request alone)")
for r in L["baseline"]:
    if "fail" in r:
        print("  FAILED", r["fail"])
        continue
    re_eval = r["prompt_n"] - r["request_len"]
    gen = (f"{r['tokens'] / (r['predicted_ms'] / 1000):.1f} tok/s while generating" if r["predicted_ms"] > 0 else
           "no generation time reported, no tok/s")
    print(f"  request {r['request_len']} + response {r['response']}: first packet {r['first_packet_s']:.2f} s, end "
          f"{r['s']:.2f} s, {r['requests']} requests, prompt {r['prompt_ms']:.0f} ms, generation {r['predicted_ms']:.0f}"
          f" ms ({gen}), evaluated beyond the request {re_eval}, first end token {r['first_end']}")
print()
rows = []
for name, v in L["levels"].items():
    rs = [r for r in L["responses"] if r["label"].endswith(":" + name) and "fail" not in r]
    t0, t1 = v["t_start"], v["t_end"]
    sm = [s for s in S if t0 <= s["t"] <= t1]
    g = [s["gpu_mib"] for s in sm if s.get("gpu_mib")]
    gpu = [max(x[i] for x in g) for i in range(len(g[0]))] if g else []
    re_eval = [r["prompt_n"] - r["request_len"] for r in rs]
    one = [r for r in rs if r["response"] == P]
    two = [r for r in rs if r["response"] == 2 * P]
    rows.append((name, v, rs, sm, gpu, re_eval, one, two))
    print(f"LEVEL {name}: {v['clients']} clients, {v['responses']} responses ({v['one_packet']} one-packet, "
          f"{v['two_packet']} two), failures {v['failures'] or 'none'}, cut clients {v['cut_clients']}, wall "
          f"{v['wall_s']} s")
    print(f"  {v['req_per_s']} responses/s; generated {v['gen_tok_per_s']} tok/s in all, {v['gen_tok_per_s_per_stream']} "
          f"a client")
    for k, lab in (("first_packet_s", "first packet s"), ("s", "end s"), ("prompt_ms", "prompt ms"),
                   ("predicted_ms", "generation ms"), ("wait_s", "wait s (end - server time)")):
        x = v[k]
        print(f"  {lab:<28} median {f(x['median'], 2)}  p95 {f(x['p95'], 2)}  max {f(x['max'], 2)}")
    print(f"  end s one-packet median {f(q([r['s'] for r in one], .5), 2)} p95 {f(q([r['s'] for r in one], .95), 2)}; "
          f"two-packet median {f(q([r['s'] for r in two], .5), 2)} p95 {f(q([r['s'] for r in two], .95), 2)}")
    print(f"  requests per response {v['requests_per_response']}; responses with an end token inside "
          f"{v['ended_early']}; evaluated beyond the request median {q(re_eval, .5)} max {max(re_eval) if re_eval else '-'}")
    fr = [r["log"][0] for r in rs if r.get("log")]
    print(f"  first packet split: prompt ms median {f(q([x['prompt_ms'] for x in fr], .5), 0)} p95 "
          f"{f(q([x['prompt_ms'] for x in fr], .95), 0)} max {f(max((x['prompt_ms'] for x in fr), default=None), 0)}; "
          f"generation ms median {f(q([x['predicted_ms'] for x in fr], .5), 0)} p95 "
          f"{f(q([x['predicted_ms'] for x in fr], .95), 0)} max {f(max((x['predicted_ms'] for x in fr), default=None), 0)}")
    if sm:
        # the server's n_busy_slots_per_decode is a ratio of counters kept since the server started:
        # per level, take the difference of busy slots (ratio x decodes) over the difference of decodes
        a, b = sm[0], sm[-1]
        dd = b["n_decode_total"] - a["n_decode_total"]
        busy = (b["n_busy_slots_per_decode"] * b["n_decode_total"] - a["n_busy_slots_per_decode"] * a["n_decode_total"])
        v["busy_per_decode"] = busy / dd if dd else None
        v["step_ms"] = 1000 * (b["t"] - a["t"]) / dd if dd else None
        gen = (b["tokens_predicted_total"] - a["tokens_predicted_total"]) / dd if dd else None
        print(f"  server: requests processing max {max(s.get('requests_processing', 0) for s in sm):.0f}, deferred max "
              f"{max(s.get('requests_deferred', 0) for s in sm):.0f}, busy slots per decode {f(v['busy_per_decode'], 2)}, "
              f"generated tokens per decode {f(gen, 2)}, time per decode {f(v['step_ms'], 1)} ms; GPU MiB max {gpu}")
print()
print("| clients | responses | resp/s | tok/s all | tok/s a client | first packet s med/p95/max | end s med/p95/max | "
      "prompt ms med/p95 | wait s med/p95 | failures | deferred max | busy slots a decode | ms a decode |")
print("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
for name, v, rs, sm, gpu, re_eval, one, two in rows:
    fp, e, pm, w = v["first_packet_s"], v["s"], v["prompt_ms"], v["wait_s"]
    dm = max((s.get("requests_deferred", 0) for s in sm), default=0)
    print(f"| {v['clients']} | {v['responses']} | {v['req_per_s']} | {v['gen_tok_per_s']} | {v['gen_tok_per_s_per_stream']} | "
          f"{f(fp['median'], 1)}/{f(fp['p95'], 1)}/{f(fp['max'], 1)} | {f(e['median'], 1)}/{f(e['p95'], 1)}/{f(e['max'], 1)} | "
          f"{f(pm['median'], 0)}/{f(pm['p95'], 0)} | {f(w['median'], 2)}/{f(w['p95'], 2)} | "
          f"{sum(v['failures'].values()) if v['failures'] else 0} | {dm:.0f} | {f(v.get('busy_per_decode'), 2)} | "
          f"{f(v.get('step_ms'), 1)} |")
