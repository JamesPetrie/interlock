"""Request list for the vLLM throughput runs from ShareGPT, read exactly as vLLM 0.35's benchmark reads it
(vllm/benchmarks/datasets/datasets.py: ShareGPTDataset with its defaults, is_valid_sequence), with what the stack forces.

usage: python -I gen_sharegpt.py STACK_DIR TOKENIZER_DIR SHAREGPT.json OUT.jsonl [--t-max 4096] [--packet 359] [--seed 0]

What differs from vLLM's loader, because the stack forces it:
- the request is the prompt in the stack's chat format (HfTokenizer.chat: Meta's template, BOS once); a request with a
  second BOS (special-token text in the prompt) is dropped;
- the response is vLLM's output length (tokenizer(reply).input_ids, as vLLM counts it) rounded up to whole packets, at
  least one; request + response within T_MAX (a request above T_MAX less one packet dropped, packets capped: both
  counted; with vLLM's filters neither should happen);
- the list holds the rows vLLM keeps, in vLLM's order, each once (vLLM's sample() would stop at num_requests and
  oversample past the end); the first one-packet and the first two-packet row are the two lone baseline requests (set
  "baseline"), the rest the pool (set "pool"), in order.
A line: set, j (index in its set), src (index in the shuffled list), conv_id, request_len, response (packets x PACKET),
packets, prompt_len and output_len (vLLM's counts), capped, total, ids. Logs and tables for the repo name requests by
set and j only (no text, no ids).
"""
import argparse
import collections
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
ap.add_argument("--t-max", type=int, default=4096)
ap.add_argument("--packet", type=int, default=359)
ap.add_argument("--seed", type=int, default=0)
a = ap.parse_args()
sys.path.insert(0, a.stack)
from ilstack.tokenizers import HfTokenizer  # noqa: E402


def is_valid_sequence(prompt_len, output_len, min_len=4, max_prompt_len=1024, max_total_len=2048):  # vLLM's
    return not (prompt_len < min_len or output_len < min_len or prompt_len > max_prompt_len
                or prompt_len + output_len > max_total_len)


T0 = time.monotonic()
st = HfTokenizer(a.tok)
BOS = st.tok("", add_special_tokens=True)["input_ids"][0]
with open(a.data, encoding="utf-8") as f:                                               # vLLM's load_data
    data = json.load(f)
n_all = len(data)
data = [e for e in data if "conversations" in e and len(e["conversations"]) >= 2]
random.seed(a.seed)
random.shuffle(data)
n_turns = len(data)
prompts = [e["conversations"][0]["value"] for e in data]                                  # vLLM's sample()
replies = [e["conversations"][1]["value"] for e in data]
PL = [len(x) for x in st.tok(prompts, add_special_tokens=True)["input_ids"]]
OL = [len(x) for x in st.tok(replies, add_special_tokens=True)["input_ids"]]
print(f"tokenized {n_turns} prompts and replies in {time.monotonic() - T0:.0f} s", flush=True)
skip = collections.Counter()
rows = []
for i, e in enumerate(data):
    if not is_valid_sequence(PL[i], OL[i]):
        skip["vllm_filter"] += 1
        continue
    req = st.chat([{"role": "user", "content": prompts[i]}])
    if req.count(BOS) != 1:
        skip["second_bos"] += 1
        continue
    if len(req) > a.t_max - a.packet:
        skip["request_above_t_max"] += 1
        continue
    want = max(1, -(-OL[i] // a.packet))
    packets = min(want, (a.t_max - len(req)) // a.packet)
    rows.append(dict(src=i, conv_id=e.get("id"), request_len=len(req), response=packets * a.packet, packets=packets,
                     prompt_len=PL[i], output_len=OL[i], capped=packets < want, total=len(req) + packets * a.packet,
                     ids=req))
base = [next(r for r in rows if r["packets"] == 1), next(r for r in rows if r["packets"] == 2)]
pool = [r for r in rows if r is not base[0] and r is not base[1]]
out = [dict(set="baseline", j=j, **r) for j, r in enumerate(base)] + [dict(set="pool", j=j, **r) for j, r in enumerate(pool)]
with open(a.out, "w") as f:
    for r in out:
        f.write(json.dumps(r) + "\n")
h = hashlib.sha256(open(a.out, "rb").read()).hexdigest()


def q(xs, ps=(0.1, 0.5, 0.9, 0.99)):
    xs = sorted(xs)
    return {f"p{int(p * 100)}": xs[min(len(xs) - 1, int(p * (len(xs) - 1)))] for p in ps} | {"max": xs[-1]}


pk = collections.Counter(min(r["packets"], 5) for r in pool)
n = len(pool)
print(f"entries {n_all}, with two or more turns {n_turns}; skipped: {dict(skip)}; vLLM keeps "
      f"{n_turns - skip['vllm_filter']}")
print(f"list: 2 baseline + {n} pool requests (T_MAX {a.t_max}, packet {a.packet}, seed {a.seed}); distinct requests "
      f"{len({tuple(r['ids']) for r in out})}; capped by T_MAX {sum(r['capped'] for r in out)}; largest total "
      f"{max(r['total'] for r in out)}")
print("request tokens", q([r["request_len"] for r in pool]), f"mean {statistics.mean(r['request_len'] for r in pool):.0f}")
print("packets per response", {(str(k) if k < 5 else "5+"): f"{pk[k] / n:.1%}" for k in sorted(pk)},
      f"mean {statistics.mean(r['packets'] for r in pool):.2f}; vLLM output length {q([r['output_len'] for r in pool])}")
print(f"mean total {statistics.mean(r['total'] for r in pool):.0f}; mean request + half the response "
      f"{statistics.mean(r['request_len'] + r['response'] / 2 for r in pool):.0f}")
print(f"{a.out}: sha256 {h}; {time.monotonic() - T0:.0f} s")
