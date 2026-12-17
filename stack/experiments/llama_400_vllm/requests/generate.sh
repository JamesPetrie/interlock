#!/bin/bash
# How requests.jsonl.gz was made (2026-12-17); the same file drives the H100 and the A100 runs.
#
# Inputs:
#   STACK     the interlock stack (ilstack), for HfTokenizer.chat (Meta's Llama 4 chat template) and .tok/.decode
#   TOK       Meta's Llama 4 Maverick tokenizer files (tokenizer.json sha256 172c9eb4beafc72601690da3ccfcede5c2e6806a8d5ec1fca33e22acea8023a4;
#             equal to those in RedHatAI/Llama-4-Maverick-17B-128E-Instruct-quantized.w4a16 at 68499af)
#   BOOKS     the five Project Gutenberg plain-text files of books.tsv (sha256 there)
# Step 1 (2026-12-15): gen_requests.py with its defaults (seed 1, packet 359, totals 400..1100) made the load list of
#   the llama.cpp runs; its two "baseline" requests are taken over unchanged.
# Step 2 (2026-12-17): gen_pool.py, seed 2, 50,000 pool requests (same shapes as step 1), the baseline rows of step 1
#   first. 135 s on 4 CPU cores. Its printout:
#     50002 requests (2 baseline + 50000 pool): pass 0 (texts used once) 2016, pass 1 (texts reused from random words)
#     47984; first 16 ids all distinct: True (1881 made again); fully distinct: True
#     request length off the wanted by -2..1 (exact: 44361); two-packet 16706/50000; total 439..1100, mean 831;
#     request mean 352
#   pool.jsonl: 109,168,090 bytes, md5 4bf84a80aae648e29416a757982aee2a,
#   sha256 3782f0a67163b3f4ae4971eafed58123fe9a9089fc122dda8500b71387c3c034; requests.jsonl.gz = gzip -9 -n of it.
#
# A line: {"set": "baseline"|"pool", "j": index in its set, "total": request + response tokens, "response": tokens to
#   generate (359 or 718: one or two packets), "request_len": len(ids), "book": "pg<id>", "para"/"where": where the
#   text starts ("para N" = paragraph N, "word N" = word N of the book's paragraphs joined), "ask": which of the four
#   instructions ends it, "text_pass": 0 = text used once, 1 = text reused from a random word, "ids": the request's
#   token ids, chat-formatted, BOS first}
set -euo pipefail
STACK=${STACK:?} TOK=${TOK:?} BOOKS=${BOOKS:?}
python -I gen_requests.py "$STACK" "$TOK" "$BOOKS" requests-2026-12-15.jsonl
python -I gen_pool.py "$STACK" "$TOK" "$BOOKS" requests-2026-12-15.jsonl pool.jsonl --count 50000 --seed 2
gzip -9 -n -c pool.jsonl > requests.jsonl.gz
