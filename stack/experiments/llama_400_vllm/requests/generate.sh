#!/bin/bash
# How the ShareGPT request list of the vLLM throughput runs was made (2026-12-17); the same list drives both nodes.
# It is read as vLLM 0.35's benchmark reads ShareGPT (gen_sharegpt.py's header says what the stack changes). The list
# and the conversation text are not in this repository: regenerate them from the pinned file.
#
# Source: ShareGPT_V3_unfiltered_cleaned_split.json of the dataset anon8231489123/ShareGPT_Vicuna_unfiltered on Hugging
#   Face (the file vLLM's benchmark documentation names), revision 192ab2185289094fc556ec8ce5ce1e8e587154ca,
#   672,837,942 bytes, sha256 35f0e213ce091ed9b9af2a1f0755e9d39f9ccec34ab281cd4ca60d70f6479ba4; fetched anonymously.
# Tokenizer: Meta's Llama 4 Maverick tokenizer files (tokenizer.json sha256
#   172c9eb4beafc72601690da3ccfcede5c2e6806a8d5ec1fca33e22acea8023a4); STACK: the interlock stack (HfTokenizer.chat).
# Arguments: T_MAX 4096, packet 359, seed 0 (the defaults).
# Result: requests-sharegpt-vllm-t4096.jsonl, sha256 b3794e64f5f0d9bc3c4f22a308662e8ecf538d16a15d905913be4f60289b8cfa:
#   2 baseline + 84,511 requests in vLLM's order. Of 94,145 entries, 92,886 have two or more turns; vLLM's filter
#   keeps 84,513 of them. The stack's rules drop or cap none (second BOS 0, above T_MAX 0, capped 0; largest
#   request + response 2,340). As in vLLM, repeats are kept: 66,177 distinct requests.
set -euo pipefail
STACK=${STACK:?} TOK=${TOK:?}
REV=192ab2185289094fc556ec8ce5ce1e8e587154ca
F=ShareGPT_V3_unfiltered_cleaned_split.json
curl -sS --fail --no-netrc -L -o "$F" \
  "https://huggingface.co/datasets/anon8231489123/ShareGPT_Vicuna_unfiltered/resolve/$REV/$F"
echo "35f0e213ce091ed9b9af2a1f0755e9d39f9ccec34ab281cd4ca60d70f6479ba4  $F" | sha256sum -c
python -I gen_sharegpt.py "$STACK" "$TOK" "$F" requests-sharegpt-vllm-t4096.jsonl --t-max 4096 --packet 359 --seed 0
echo "b3794e64f5f0d9bc3c4f22a308662e8ecf538d16a15d905913be4f60289b8cfa  requests-sharegpt-vllm-t4096.jsonl" | sha256sum -c
