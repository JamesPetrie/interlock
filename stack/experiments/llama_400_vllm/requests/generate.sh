#!/bin/bash
# How the ShareGPT request list of the vLLM throughput runs was made (2026-12-17); the same list drives both nodes.
# The list itself and the conversation text are not in this repository: regenerate them from the pinned file.
#
# Source: ShareGPT_V3_unfiltered_cleaned_split.json of the dataset anon8231489123/ShareGPT_Vicuna_unfiltered on Hugging
#   Face (the file vLLM's benchmark documentation names), revision 192ab2185289094fc556ec8ce5ce1e8e587154ca,
#   672,837,942 bytes, sha256 35f0e213ce091ed9b9af2a1f0755e9d39f9ccec34ab281cd4ca60d70f6479ba4; fetched anonymously.
# Tokenizer: Meta's Llama 4 Maverick tokenizer files (tokenizer.json sha256
#   172c9eb4beafc72601690da3ccfcede5c2e6806a8d5ec1fca33e22acea8023a4); STACK: the interlock stack (HfTokenizer.chat).
# Arguments: T_MAX 2048, packet 359, seed 0, maximum request T_MAX - 359 = 1689 (the defaults).
# Result: requests-sharegpt-t2048.jsonl, 61,092,499 bytes,
#   sha256 df223db2e67f91121b0847e996dcb9b6153ef7ca94c0933d1255d57c8bc27162: 2 baseline + 54,786 requests in order.
#   Of 94,145 entries: 92,886 with two or more turns (vLLM's filter); dropped: 34,099 not human-then-model in turns
#   0-1, 1,945 shorter than 4 tokens (vLLM's rule), 2,054 requests above 1,689 tokens; 353 responses capped at T_MAX.
#   As in vLLM's sample, 10,741 rows repeat an earlier row's first turn exactly (the first at pool index 358);
#   --distinct drops them.
set -euo pipefail
STACK=${STACK:?} TOK=${TOK:?}
REV=192ab2185289094fc556ec8ce5ce1e8e587154ca
F=ShareGPT_V3_unfiltered_cleaned_split.json
curl -sS --fail --no-netrc -L -o "$F" \
  "https://huggingface.co/datasets/anon8231489123/ShareGPT_Vicuna_unfiltered/resolve/$REV/$F"
echo "35f0e213ce091ed9b9af2a1f0755e9d39f9ccec34ab281cd4ca60d70f6479ba4  $F" | sha256sum -c
python -I gen_sharegpt.py "$STACK" "$TOK" "$F" requests-sharegpt-t2048.jsonl --t-max 2048 --packet 359 --seed 0
echo "df223db2e67f91121b0847e996dcb9b6153ef7ca94c0933d1255d57c8bc27162  requests-sharegpt-t2048.jsonl" | sha256sum -c
