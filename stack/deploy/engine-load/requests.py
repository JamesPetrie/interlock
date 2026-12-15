"""The request list of the engine load test (engine-load.sbatch, drive.py): coherent text of a wanted length in
tokens, ending in an instruction for long plain prose, every request distinct.

    requests.py [options] BOOKS_DIR OUT.jsonl

BOOKS_DIR holds the books (books.sh fetches them). The tokenizer is --tokenizer (default the site's
IL_LLAMACPP_TOKENIZER; mock: the stack's mock tokenizer). It is light work, but not for a login node; in a CPU job:

    deploy/cpu-job.sh ~/ilstack/env/bin/python deploy/engine-load/requests.py BOOKS_DIR OUT.jsonl

Shapes: a response of one packet (--packet, two thirds) or two (--two of them); the total, request and response,
uniform in [max(--tmin, packet + --lmin), --tmax] for one packet and [two packets + --lmin, --tmax] for two; the
request's length is the total less the response. One list of shapes, shuffled once (--seed), the same for every level;
each level gets texts of its own. Texts: the books (BOOKS_DIR/*.txt, in the order of their names), their body between
the START and END lines, split into paragraphs (at least 200 characters, not all capitals); each request takes the next
unused paragraphs of the next book in turn (no text used twice, no two books joined), cut to the token count that makes
the request, in the stack's chat format (the tokenizer's chat template, one user message: the text, a blank line and
one of four instructions), the wanted length or within a few tokens of it. First two baseline requests, one of each
response size, a total in the middle of its range; then --levels sets of --per-level.
Each line of OUT.jsonl: set (baseline, level0, level1, ...), j (its place in the set), total and response (the wanted
lengths), request_len (the request's tokens), book, para (its first paragraph), ask (the instruction's number), content
(the user message, for a driver through the frontend's chat API) and ids (the request's tokens, for drive.py). Then
lines on standard output: whether all are distinct, how far the lengths are off, the shapes, the books' use. Exit
status 1 when the books run out.
With the defaults and the books of 2026-12-15 this is the list of the load test of that day (four H100).
"""
import argparse
import glob
import json
import os
import random
import re
import sys

from ilstack.tokenizers import HfTokenizer, MockTokenizer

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


class Maker:
    def __init__(self, tok, books_dir):
        self.st = tok
        self.books = {os.path.basename(p)[:-4]: paragraphs(p) for p in sorted(glob.glob(os.path.join(books_dir, "*.txt")))}
        self.cursor = {b: 0 for b in self.books}
        self.order = list(self.books)
        self.turn = 0

    def text_ids(self, text):
        if isinstance(self.st, HfTokenizer):
            return self.st.tok(text, add_special_tokens=False)["input_ids"]
        return self.st.encode(text)

    def make(self, length, ask):
        """The next unused paragraphs of the next book, cut so that the chat-formatted request has `length` ids."""
        for _ in range(len(self.order)):
            b = self.order[self.turn % len(self.order)]
            self.turn += 1
            ps, i = self.books[b], self.cursor[b]
            chunk, ids = [], []
            while i < len(ps) and len(ids) < length + 50:
                chunk.append(ps[i])
                i += 1
                ids = self.text_ids("\n\n".join(chunk))
            if len(ids) < length:
                continue                                # this book is used up
            k, best = length - 60, None
            for _ in range(8):
                k = max(1, min(k, len(ids)))
                text = self.st.decode(ids[:k]).rstrip("�").strip()
                content = text + "\n\n" + ask
                req = self.st.chat([{"role": "user", "content": content}])
                d = length - len(req)
                if best is None or abs(d) < abs(best[0]):
                    best = (d, req, content)
                if d == 0:
                    break
                k += d
            self.cursor[b] = i
            return b, self.cursor[b] - len(chunk), best[1], best[2]
        raise SystemExit("requests.py: the books are used up")


def main(argv):
    ap = argparse.ArgumentParser(prog="requests.py", description="the engine load test's request list")
    ap.add_argument("books")
    ap.add_argument("out")
    ap.add_argument("--tokenizer", default=os.environ.get("IL_LLAMACPP_TOKENIZER"))
    ap.add_argument("--packet", type=int, default=359)
    ap.add_argument("--tmin", type=int, default=400)
    ap.add_argument("--tmax", type=int, default=1100)
    ap.add_argument("--lmin", type=int, default=80)
    ap.add_argument("--two", type=float, default=1 / 3)
    ap.add_argument("--levels", type=int, default=3)
    ap.add_argument("--per-level", type=int, default=400)
    ap.add_argument("--high", type=int, default=850, help="the total the summary counts the shapes above")
    ap.add_argument("--seed", type=int, default=1)
    a = ap.parse_args(argv)
    if not a.tokenizer:
        print("requests.py: no --tokenizer and no IL_LLAMACPP_TOKENIZER (the site's)", file=sys.stderr)
        return 1
    if not glob.glob(os.path.join(a.books, "*.txt")):
        print(f"requests.py: no books in {a.books} (books.sh fetches them)", file=sys.stderr)
        return 1
    m = Maker(MockTokenizer() if a.tokenizer == "mock" else HfTokenizer(a.tokenizer), a.books)
    rng = random.Random(a.seed)
    P = a.packet
    shapes = []
    for _ in range(a.per_level):
        r = 2 * P if rng.random() < a.two else P
        lo = max(a.tmin, r + a.lmin)
        shapes.append((rng.randint(lo, a.tmax), r))
    rows = []
    base = [((P + a.lmin + a.tmax) // 2, P), ((2 * P + a.lmin + a.tmax) // 2, 2 * P)]
    for j, (t, r) in enumerate(base):
        b, para, req, content = m.make(t - r, ASKS[j % len(ASKS)])
        rows.append(dict(set="baseline", j=j, total=t, response=r, request_len=len(req), book=b, para=para,
                         ask=j % len(ASKS), content=content, ids=req))
    for lv in range(a.levels):
        for j, (t, r) in enumerate(shapes):
            ask = j % len(ASKS)
            b, para, req, content = m.make(t - r, ASKS[ask])
            rows.append(dict(set=f"level{lv}", j=j, total=t, response=r, request_len=len(req), book=b, para=para,
                             ask=ask, content=content, ids=req))
    with open(a.out, "w") as f:
        for row in rows:
            f.write(json.dumps(row) + "\n")
    seen = {tuple(r["ids"]) for r in rows}
    off = [r["request_len"] - (r["total"] - r["response"]) for r in rows]
    two = sum(1 for t, r in shapes if r == 2 * P)
    high = sum(1 for t, r in shapes if t > a.high)
    print(f"{len(rows)} requests ({a.levels} levels x {a.per_level} + 2 baseline), all distinct: "
          f"{len(seen) == len(rows)}; request length off the wanted by {min(off)}..{max(off)} (exact: {off.count(0)})")
    print(f"shapes: two-packet {two}/{len(shapes)}, total above {a.high}: {high}/{len(shapes)}, total "
          f"{min(t for t, _ in shapes)}..{max(t for t, _ in shapes)}, request "
          f"{min(t - r for t, r in shapes)}..{max(t - r for t, r in shapes)}")
    print("books used (paragraphs):", {b: f"{m.cursor[b]}/{len(m.books[b])}" for b in m.books})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
