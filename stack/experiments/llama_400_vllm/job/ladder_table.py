"""load.json of load_vllm_ladder.py -> the result table (stdout) and a per-response CSV (indices only, no text, no ids).

usage: python3 -I ladder_table.py LOAD.json [RESPONSES.csv]
Table per stage: parallel requests; responses; tokens a second in total and per parallel request (steady window, and
over the stage with its drain); seconds to the first packet (median, p95); failures, cut in flight.
"""
import csv
import json
import sys

d = json.load(open(sys.argv[1]))
print(f"KV cache (tool's figure) {d.get('kv_cache_tokens')}; stages run {d.get('levels_run')}; seconds a stage "
      f"{d.get('seconds')}")
for b in d.get("baseline", []):
    print(f"baseline (one request alone): request {b['request_len']} + response {b['response']}: "
          + (f"FAILED {b['fail']}" if "fail" in b else f"first packet {b['first_packet_s']} s, {b['tokens'] / b['s']:.1f} tok/s"))
print("| parallel requests | responses | tok/s total (steady window) | tok/s per request (steady window) | tok/s total "
      "(stage + drain) | first packet median s | first packet p95 s | failures | cut in flight |")
print("|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
for k, v in d["levels"].items():
    print(f"| {v['parallel']} | {v['responses']} | {v['window_tok_per_s']} | {v['window_tok_per_s_per_parallel_request']} "
          f"| {v['gen_tok_per_s']} | {v['first_packet_s']['median']} | {v['first_packet_s']['p95']} | "
          f"{sum(v['failures'].values()) if v['failures'] else 0} | {v.get('cut_in_flight', 0)} |")
if len(sys.argv) > 2:
    cols = ["label", "set", "j", "request_len", "response", "start", "s", "first_token_s", "first_packet_s", "tokens",
            "fail", "tokens_so_far"]
    with open(sys.argv[2], "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        for r in d.get("baseline", []) + d.get("responses", []):
            w.writerow(r)
