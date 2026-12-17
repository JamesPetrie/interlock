"""Request list for the vLLM throughput runs from ShareGPT, read the way vLLM's benchmark reads it (vLLM 0.35,
vllm/benchmarks/datasets/datasets.py: ShareGPTDataset, is_valid_sequence), in the stack's chat format with responses in
whole packets.

usage: python -I gen_sharegpt.py STACK_DIR TOKENIZER_DIR SHAREGPT.json OUT.jsonl [--t-max 2048] [--packet 359]
         [--seed 0] [--max-request T_MAX-PACKET] [--distinct]

As vLLM's loader: entries with "conversations" of at least two turns; random.seed(SEED) and random.shuffle of them (the
same calls, so the same order as vLLM's benchmark with that seed); the prompt is turn 0, the recorded reply turn 1;
both measured as vLLM does (tokenizer(text).input_ids, BOS included) and dropped if either is shorter than 4.
Different from vLLM's loader: turn 0 must be the human's and turn 1 the model's (vLLM takes them whoever speaks); the
request is turn 0 alone in the stack's chat format (HfTokenizer.chat: Meta's template, BOS first; a request with a
second BOS, from special-token text in the turn, is dropped); the response is the reply's length (no BOS) rounded up
to whole packets, at least one, capped so that request + response <= T_MAX (vLLM drops prompt + reply > 2048 and a
prompt above 1024 instead); a request longer than --max-request (default T_MAX less one packet) is dropped, not cut.
Every entry at most once, in the shuffled order (vLLM keeps entries whose first turn repeats an earlier one: so does
this list unless --distinct, which drops a request equal to an earlier one); the first one-packet and the first two-packet request are the two
lone baseline requests (set "baseline"), the rest the pool (set "pool"), in order.
A line: set, j (index in its set), src (index in the shuffled list), conv_id (ShareGPT's id), request_len, response
(tokens: packets x PACKET), packets, reply_tokens, capped, vllm_keeps (vLLM's own filter keeps it), total, ids.
Logs and tables for the repo name requests by set and j only (no text, no ids).
"""
import argparse
import hashlib
import json
import random
import statistics
import sys
import time

ap = argparse.ArgumentParser()
ap.add_argument("stack")
ap.add_argument("tok")
ap.add_argument("data")
ap.add_argument("out")
ap.add_argument("--t-max", type=int, default=2048)
ap.add_argument("--packet", type=int, default=359)
ap.add_argument("--seed", type=int, default=0)
ap.add_argument("--max-request", type=int, default=0, help="default: T_MAX less one packet")
ap.add_argument("--distinct", action="store_true", help="drop a request equal to an earlier one")
a = ap.parse_args()
a.max_request = a.max_request or a.t_max - a.packet
sys.path.insert(0, a.stack)
from ilstack.tokenizers import HfTokenizer  # noqa: E402

T0 = time.monotonic()
st = HfTokenizer(a.tok)
BOS = st.tok("", add_special_tokens=True)["input_ids"][0]
with open(a.data, encoding="utf-8") as f:
    data = json.load(f)
n_all = len(data)
data = [e for e in data if "conversations" in e and len(e["conversations"]) >= 2]      # vLLM's
random.seed(a.seed)                                                                     # vLLM's
random.shuffle(data)
n_turns = len(data)
skip = dict(not_human_then_model=0, vllm_min_len=0, second_bos=0, request_too_long=0, repeat=0)
seen = set()
cand = []
for i, e in enumerate(data):
    c0, c1 = e["conversations"][0], e["conversations"][1]
    if c0.get("from") != "human" or c1.get("from") != "gpt":
        skip["not_human_then_model"] += 1
        continue
    cand.append((i, e.get("id"), c0["value"], c1["value"]))
P = st.tok([c[2] for c in cand], add_special_tokens=True)["input_ids"]                    # vLLM's measure
R = st.tok([c[3] for c in cand], add_special_tokens=True)["input_ids"]
print(f"tokenized {len(cand)} prompts and replies in {time.monotonic() - T0:.0f} s", flush=True)
rows, nonascii = [], 0
for (i, cid, prompt, reply), p, r in zip(cand, P, R):
    if len(p) < 4 or len(r) < 4:                                                        # vLLM's min_len
        skip["vllm_min_len"] += 1
        continue
    req = st.chat([{"role": "user", "content": prompt}])
    if req.count(BOS) != 1:
        skip["second_bos"] += 1
        continue
    if len(req) > a.max_request:
        skip["request_too_long"] += 1
        continue
    if a.distinct and tuple(req) in seen:
        skip["repeat"] += 1
        continue
    seen.add(tuple(req))
    reply_tokens = len(r) - (1 if r and r[0] == BOS else 0)
    want = max(1, -(-reply_tokens // a.packet))
    packets = min(want, (a.t_max - len(req)) // a.packet)
    letters = [ch for ch in prompt if ch.isalpha()]
    nonascii += bool(letters) and sum(1 for ch in letters if ord(ch) > 127) >= 0.2 * len(letters)
    rows.append(dict(src=i, conv_id=cid, request_len=len(req), response=packets * a.packet, packets=packets,
                     reply_tokens=reply_tokens, capped=packets < want,
                     vllm_keeps=len(p) <= 1024 and len(p) + len(r) <= 2048,
                     total=len(req) + packets * a.packet, ids=req))
base = [next(r for r in rows if r["packets"] == 1), next(r for r in rows if r["packets"] == 2)]
pool = [r for r in rows if r is not base[0] and r is not base[1]]
out = [dict(set="baseline", j=j, **r) for j, r in enumerate(base)] + [dict(set="pool", j=j, **r) for j, r in enumerate(pool)]
with open(a.out, "w") as f:
    for r in out:
        f.write(json.dumps(r) + "\n")
h = hashlib.sha256(open(a.out, "rb").read()).hexdigest()


def q(xs, ps=(0.1, 0.25, 0.5, 0.75, 0.9, 0.99)):
    xs = sorted(xs)
    return {f"p{int(p * 100)}": xs[min(len(xs) - 1, int(p * (len(xs) - 1)))] for p in ps} | {"max": xs[-1]}


pk = {}
for r in pool:
    pk[r["packets"]] = pk.get(r["packets"], 0) + 1
print(f"entries {n_all}, with two or more turns {n_turns} (vLLM's filter); skipped: {skip}")
print(f"list: 2 baseline + {len(pool)} pool requests (T_MAX {a.t_max}, packet {a.packet}, max request {a.max_request}, "
      f"seed {a.seed}{', distinct' if a.distinct else ''}); distinct requests {len({tuple(r['ids']) for r in out})}")
print("request length", q([r["request_len"] for r in pool]), f"mean {statistics.mean(r['request_len'] for r in pool):.0f}")
print("packets per response", dict(sorted(pk.items())), f"mean {statistics.mean(r['packets'] for r in pool):.2f}; "
      f"capped {sum(r['capped'] for r in pool)}; reply tokens {q([r['reply_tokens'] for r in pool])}")
print(f"mean total {statistics.mean(r['total'] for r in pool):.0f}; vLLM's own filter would keep "
      f"{sum(r['vllm_keeps'] for r in pool)} of them; prompts with >= 20% non-ASCII letters {nonascii} "
      f"({nonascii / len(rows):.1%})")
print(f"{a.out}: sha256 {h}; {time.monotonic() - T0:.0f} s")
