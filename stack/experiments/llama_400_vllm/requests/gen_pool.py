"""Request pool for the large-batch vLLM load tests (load_vllm.py --pool): gen_requests.py's shapes and asks, many more
requests, drawn in order by all stages from one pool.

usage: python -I gen_pool.py STACK_DIR TOKENIZER_DIR BOOKS_DIR OLD_REQUESTS.jsonl OUT.jsonl [--count 50000]
         [--packet 359] [--tmin 400] [--tmax 1100] [--lmin 80] [--two 0.333] [--seed 2]

Shapes as gen_requests.py: a response of one packet (two thirds) or two (one third); the total uniform in
[max(tmin, packet + lmin), tmax] for one packet and [2 packets + lmin, tmax] for two; the request is the total less the
response, in the stack's chat format (HfTokenizer.chat), its text cut to the exact length (or within 3); the asks in
turn. The two baseline requests are taken unchanged from OLD_REQUESTS.jsonl (set "baseline"). The pool (set "pool"):
  pass 0: gen_requests.py's texts: the next unused paragraphs of the next book (books in turn), no text used twice,
          until the books are used up;
  pass 1: texts reused: each further request starts at a random word of a random book (seeded) and runs on from there.
Every request's first 16 ids (vLLM's KV block; its prefix cache matches whole blocks, chained from the start) differ
from every other request's: a request whose first 16 ids were taken already is made again from the next word. So no
request can find any of its blocks in vLLM's prefix cache.
"""
import argparse
import glob
import json
import os
import random
import re
import sys
import time

ap = argparse.ArgumentParser()
ap.add_argument("stack")
ap.add_argument("tok")
ap.add_argument("books")
ap.add_argument("old")
ap.add_argument("out")
ap.add_argument("--count", type=int, default=50000)
ap.add_argument("--packet", type=int, default=359)
ap.add_argument("--tmin", type=int, default=400)
ap.add_argument("--tmax", type=int, default=1100)
ap.add_argument("--lmin", type=int, default=80)
ap.add_argument("--two", type=float, default=1 / 3)
ap.add_argument("--seed", type=int, default=2)
a = ap.parse_args()
sys.path.insert(0, a.stack)
from ilstack.tokenizers import HfTokenizer  # noqa: E402

T0 = time.monotonic()
st = HfTokenizer(a.tok)
ASKS = [
    "Write a detailed commentary on the passage above, of at least 800 words. Write plain prose paragraphs only: "
    "no title, headings, lists or bullet points.",
    "Explain in detail, in at least 800 words, what the passage above says and why it matters. Write plain prose "
    "paragraphs only: no title, headings, lists or bullet points.",
    "Write a detailed critique of the passage above, of at least 800 words. Write plain prose paragraphs only: no "
    "title, headings, lists or bullet points.",
    "Continue the text above in the same style for at least 800 words. Write plain prose paragraphs only: no title "
    "or headings.",
]
BLOCK = 16


def paragraphs(path):                                   # as gen_requests.py
    text = open(path, encoding="utf-8", errors="replace").read().replace("\r\n", "\n")
    s = re.search(r"^\*\*\* START OF .*$", text, re.M)
    e = re.search(r"^\*\*\* END OF .*$", text, re.M)
    body = text[s.end():e.start()] if s and e else text
    out = []
    for p in re.split(r"\n\s*\n", body):
        p = " ".join(p.split())
        if len(p) >= 200 and not p.isupper():
            out.append(p)
    return out


books = {os.path.basename(p)[:-4]: paragraphs(p) for p in sorted(glob.glob(os.path.join(a.books, "*.txt")))}
order = list(books)
cursor = {b: 0 for b in books}
turn = [0]
words = {b: "\n\n".join(ps).split(" ") for b, ps in books.items()}   # paragraph breaks stay inside words


def text_ids(text):
    return st.tok(text, add_special_tokens=False)["input_ids"]


def fit(text_or_ids, length, ask):
    """gen_requests.py's cut: the chat-formatted request of `length` ids from the start of the text."""
    ids = text_or_ids
    k, best = length - 60, None
    for _ in range(8):
        k = max(1, min(k, len(ids)))
        text = st.decode(ids[:k]).rstrip("�").strip()
        req = st.chat([{"role": "user", "content": text + "\n\n" + ask}])
        d = length - len(req)
        if best is None or abs(d) < abs(best[0]):
            best = (d, req, text)
        if d == 0:
            break
        k += d
    return best[1], best[2]


def make0(length, ask):
    """Pass 0, gen_requests.py's make(): the next unused paragraphs of the next book; None when all are used up."""
    for _ in range(len(order)):
        b = order[turn[0] % len(order)]
        turn[0] += 1
        ps, i = books[b], cursor[b]
        chunk, ids = [], []
        while i < len(ps) and len(ids) < length + 50:
            chunk.append(ps[i])
            i += 1
            ids = text_ids("\n\n".join(chunk))
        if len(ids) < length:
            continue
        req, _ = fit(ids, length, ask)
        cursor[b] = i
        return b, f"para {cursor[b] - len(chunk)}", req
    return None


rng = random.Random(a.seed)


def make1(length, ask):
    """Pass 1: from a random word of a random book on."""
    b = rng.choice(order)
    w = words[b]
    i = rng.randrange(0, max(1, len(w) - 2 * length))
    n = int(length * 0.9) + 60                          # words; English prose is about 1.3 tokens a word
    ids = text_ids(" ".join(w[i:i + n]).strip())
    while len(ids) < length + 20 and i + n < len(w):
        n += 100
        ids = text_ids(" ".join(w[i:i + n]).strip())
    req, _ = fit(ids, length, ask)
    return b, f"word {i}", req


old = [json.loads(r) for r in open(a.old)]
rows = [r for r in old if r["set"] == "baseline"]
seen = {tuple(r["ids"][:BLOCK]) for r in rows}
P = a.packet
srng = random.Random(a.seed)
shapes = []
for j in range(a.count):
    r = 2 * P if srng.random() < a.two else P
    lo = max(a.tmin, r + a.lmin)
    shapes.append((srng.randint(lo, a.tmax), r))
passes = [0, 0]
retries = 0
pass_ = 0
for j, (t, r) in enumerate(shapes):
    ask = j % len(ASKS)
    while True:
        got = make0(t - r, ASKS[ask]) if pass_ == 0 else make1(t - r, ASKS[ask])
        if got is None:
            pass_ = 1
            continue
        b, where, req = got
        key = tuple(req[:BLOCK])
        if key in seen:
            retries += 1
            continue
        seen.add(key)
        break
    passes[pass_] += 1
    rows.append(dict(set="pool", j=j, total=t, response=r, request_len=len(req), book=b, where=where, ask=ask,
                     text_pass=pass_, ids=req))
    if j % 5000 == 4999:
        print(f"{j + 1} made, {time.monotonic() - T0:.0f} s", flush=True)
with open(a.out, "w") as f:
    for row in rows:
        f.write(json.dumps(row) + "\n")
pool = [r for r in rows if r["set"] == "pool"]
off = [r["request_len"] - (r["total"] - r["response"]) for r in pool]
print(f"{len(rows)} requests (2 baseline + {len(pool)} pool): pass 0 (texts used once) {passes[0]}, pass 1 (texts "
      f"reused from random words) {passes[1]}; first {BLOCK} ids all distinct: {len(seen) == len(rows)} "
      f"({retries} made again); fully distinct: {len({tuple(r['ids']) for r in rows}) == len(rows)}")
print(f"request length off the wanted by {min(off)}..{max(off)} (exact: {off.count(0)}); two-packet "
      f"{sum(1 for r in pool if r['response'] == 2 * P)}/{len(pool)}; total {min(r['total'] for r in pool)}.."
      f"{max(r['total'] for r in pool)}, mean {sum(r['total'] for r in pool) / len(pool):.0f}; request mean "
      f"{sum(r['request_len'] for r in pool) / len(pool):.0f}")
print("books used in pass 0 (paragraphs):", {b: f"{cursor[b]}/{len(books[b])}" for b in books})
print(f"done in {time.monotonic() - T0:.0f} s")
