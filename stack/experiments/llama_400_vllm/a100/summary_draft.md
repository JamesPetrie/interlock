# Llama 4 Maverick on vLLM: four A100

Status: generated

Engine, model, requests and load: `../summary_draft.md`.

## Setup

- Node `a100-1`, four A100 (80 GB each), the model split across the four cards
  (tensor parallel 4), one job of 60 minutes.
- Job 3455, 2026-12-17:
  `sbatch -J mge-vllm-a100 -w a100-1 ../job/vllm-ladder.sbatch`, the stack at
  `1f72d8b` (branch `wip/stack`).
- Logs: `run/`.

## Results

| parallel requests | responses | tokens/s in total | tokens/s per request | first packet, median s |
|---:|---:|---:|---:|---:|
| 4 | 206 | 256.5 | 64.12 | 5.59 |
| 16 | 843 | 982.2 | 61.39 | 5.87 |
| 64 | 2,180 | 2,551.8 | 39.87 | 9.01 |
| 256 | 4,081 | 4,711.1 | 18.40 | 19.65 |
| 512 | 5,237 | 5,912.4 | 11.55 | 31.52 |

- Each stage runs 360 s; tokens a second are over its last 300 s.
- No request failed.
- From 256 parallel requests on, the four cards draw 99% of their power limit
  at 96 to 97% utilisation, and the KV cache is at most 65% full
  (`run/samples.jsonl`).
- `python3 ../job/ladder_table.py run/load-summary.json` prints the table.
