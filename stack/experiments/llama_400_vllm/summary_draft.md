# Llama 4 Maverick on vLLM

Status: generated

Model and engine configuration.

- Engine: vLLM 0.35.0, context 8,192 tokens, text only, greedy.
- Model: `RedHatAI/Llama-4-Maverick-17B-128E-Instruct-quantized.w4a16`,
  commit `68499af`.
- Total: request and response together are at most 4,096 tokens.
- Requests: ShareGPT; `requests/generate.sh` writes the list.
- Load: a fixed number of parallel requests. When one is answered, the next
  of the list is sent. `job/vllm-ladder.sbatch` runs it.
