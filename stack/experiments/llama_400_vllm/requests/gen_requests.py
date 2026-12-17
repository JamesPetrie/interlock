"""Request list for the engine load test (load_engine.py): coherent text of a wanted token length, ending in an
instruction for long plain prose, every request distinct.

usage: python -I gen_requests.py STACK_DIR TOKENIZER_DIR BOOKS_DIR OUT.jsonl [--packet 359] [--tmin 400] [--tmax 1100]
         [--lmin 80] [--two 0.333] [--levels 3] [--per-level 400] [--seed 1]

Shapes: a response of one packet (two thirds) or two (one third); the total (request + response) uniform in
[max(tmin, packet + lmin), tmax] for one packet and [2 packets + lmin, tmax] for two; the request's length is the total
less the response. One list of shapes, shuffled once (seed), the same for every level; each level gets its own texts.
Texts: Project Gutenberg books (BOOKS_DIR/*.txt), their body between the START and END lines, split into paragraphs;
each request takes the next unused paragraphs of the next book (books in turn, no text used twice), cut to the token
count that makes the request, in the stack's chat format (HfTokenizer.chat), exactly the wanted length (or within 3).
Two baseline requests: one of each response size, a total near the middle of its range.
"""
import argparse
import glob
import json
import os
import random
import re
import sys

ap = argparse.ArgumentParser()
ap.add_argument("stack")
ap.add_argument("tok")
ap.add_argument("books")
ap.add_argument("out")
ap.add_argument("--packet", type=int, default=359)
ap.add_argument("--tmin", type=int, default=400)
ap.add_argument("--tmax", type=int, default=1100)
ap.add_argument("--lmin", type=int, default=80)
ap.add_argument("--two", type=float, default=1 / 3)
ap.add_argument("--levels", type=int, default=3)
ap.add_argument("--per-level", type=int, default=400)
ap.add_argument("--high", type=int, default=850)
ap.add_argument("--seed", type=int, default=1)
a = ap.parse_args()
sys.path.insert(0, a.stack)
from ilstack.tokenizers import HfTokenizer  # noqa: E402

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


def paragraphs(path):
    text = open(path, encoding="utf-8", errors="replace").read().replace("\r\n", "\n")
    s = re.search(r"^\*\*\* START OF .*$", text, re.M)
    e = re.search(r"^\*\*\* END OF .*$", text, re.M)
    body = text[s.end():e.start()] if s and e else text
    out = []
    for p in re.split(r"\n\s*\n", body):
        p = " ".join(p.split())
        if len(p) >= 200 and not p.isupper():           # prose, not headings or contents lines
            out.append(p)
    return out


books = {os.path.basename(p)[:-4]: paragraphs(p) for p in sorted(glob.glob(os.path.join(a.books, "*.txt")))}
cursor = {b: 0 for b in books}
order = list(books)
turn = [0]


def text_ids(text):
    return st.tok(text, add_special_tokens=False)["input_ids"]


def make(length, ask):
    """The next unused paragraphs of the next book, cut so that the chat-formatted request has `length` ids."""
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
            continue                                    # this book is used up
        k, best = length - 60, None
        for _ in range(8):
            k = max(1, min(k, len(ids)))
            text = st.decode(ids[:k]).rstrip("�").strip()
            req = st.chat([{"role": "user", "content": text + "\n\n" + ask}])
            d = length - len(req)
            if best is None or abs(d) < abs(best[0]):
                best = (d, req)
            if d == 0:
                break
            k += d
        cursor[b] = i
        return b, cursor[b] - len(chunk), best[1]
    raise SystemExit("the books are used up")


rng = random.Random(a.seed)
P = a.packet
shapes = []
for j in range(a.per_level):
    r = 2 * P if rng.random() < a.two else P
    lo = max(a.tmin, r + a.lmin)
    t = rng.randint(lo, a.tmax)
    shapes.append((t, r))
rows = []
base = [((P + a.lmin + a.tmax) // 2, P), ((2 * P + a.lmin + a.tmax) // 2, 2 * P)]
for j, (t, r) in enumerate(base):
    b, para, req = make(t - r, ASKS[j % len(ASKS)])
    rows.append(dict(set="baseline", j=j, total=t, response=r, request_len=len(req), book=b, para=para, ask=j % len(ASKS),
                     ids=req))
for lv in range(a.levels):
    for j, (t, r) in enumerate(shapes):
        ask = j % len(ASKS)
        b, para, req = make(t - r, ASKS[ask])
        rows.append(dict(set=f"level{lv}", j=j, total=t, response=r, request_len=len(req), book=b, para=para, ask=ask,
                         ids=req))
with open(a.out, "w") as f:
    for row in rows:
        f.write(json.dumps(row) + "\n")
seen = {tuple(r["ids"]) for r in rows}
off = [r["request_len"] - (r["total"] - r["response"]) for r in rows]
two = sum(1 for t, r in shapes if r == 2 * P)
high = sum(1 for t, r in shapes if t > a.high)
print(f"{len(rows)} requests ({a.levels} levels x {a.per_level} + 2 baseline), all distinct: {len(seen) == len(rows)}; "
      f"request length off the wanted by {min(off)}..{max(off)} (exact: {off.count(0)})")
print(f"shapes: two-packet {two}/{len(shapes)}, total above {a.high}: {high}/{len(shapes)}, total "
      f"{min(t for t, _ in shapes)}..{max(t for t, _ in shapes)}, request "
      f"{min(t - r for t, r in shapes)}..{max(t - r for t, r in shapes)}")
print("books used (paragraphs):", {b: f"{cursor[b]}/{len(books[b])}" for b in books})
