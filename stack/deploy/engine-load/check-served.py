"""Checks a served.txt of drive.py: each request sends the prompt and all the replies so far (as far as asked), the
first request the prompt alone, the response served is what the replies gave, in whole packets (of PACKET tokens when
given). One line, then a line per problem (at most 20); exit status 1 when there is one.

    check-served.py served.txt [PACKET]
"""
import sys
from collections import Counter

path, packet = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else None
bad, kinds, n = [], Counter(), 0
resp = None


def ids(row, key):
    return [int(t) for t in row.split(f" {key} ", 1)[1].split()] if f" {key} " in row else []


def close(r):
    global n
    if r is None:
        return
    n += 1
    head, prompt, reqs, served = r["head"], r["prompt"], r["reqs"], r["served"]
    f = head.split()
    kinds[f[2]] += 1
    p = int(f[5])
    gen = []
    for i, (req, rep) in enumerate(reqs, 1):
        npred = int(req.split()[5])                    # REQUEST i at t n_predict N ...
        if ids(req, "SENT") != prompt + gen:
            bad.append(f"response {f[1]} request {i}: SENT is not the prompt and the replies so far")
        gen += ids(rep, "GOT")[:npred]
    if not reqs:
        bad.append(f"response {f[1]}: no request")
    if served != gen[:len(served)]:
        bad.append(f"response {f[1]}: SERVED is not what the replies gave")
    if p and len(served) % p:
        bad.append(f"response {f[1]}: SERVED has {len(served)} ids, not whole packets of {p}")
    if packet is not None and p and p != packet:
        bad.append(f"response {f[1]}: packet {p}, not {packet}")


for row in open(path):
    row = row.rstrip("\n")
    if row.startswith("#") or not row:
        continue
    key = row.split(" ", 1)[0]
    if key == "RESPONSE":
        close(resp)
        resp = {"head": row, "prompt": [], "reqs": [], "served": None}
    elif key == "PROMPT":
        resp["prompt"] = [int(t) for t in row.split()[1:]]
    elif key == "REQUEST":
        resp["reqs"].append([row, None])
    elif key == "REPLY":
        resp["reqs"][-1][1] = row
    elif key == "SERVED":
        resp["served"] = [int(t) for t in row.split()[1:]]
    else:
        bad.append(f"unknown row {row[:40]}")
close(resp)
print(f"served.txt: {n} responses {dict(kinds)}; {'all consistent' if not bad else f'{len(bad)} problems'}")
for b in bad[:20]:
    print("  ", b)
sys.exit(1 if bad else 0)
