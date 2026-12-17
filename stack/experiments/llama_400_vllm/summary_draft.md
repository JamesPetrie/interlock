# Llama 4 Maverick on vLLM

Status: generated

Model and engine configuration.

- Engine: vLLM 0.35.0, context 8,192 tokens, text only, greedy.
- Model: `RedHatAI/Llama-4-Maverick-17B-128E-Instruct-quantized.w4a16`,
  commit `68499af`.
- Total: request and response together are at most 4,096 tokens.
- Requests: ShareGPT, read as vLLM's benchmark reads it: an entry's first
  turn is the prompt, its second gives the length of the response, taken in
  whole packets. `requests/generate.sh` fetches the pinned file and writes
  the list.
- Load: a fixed number of parallel requests. When one is answered, the next
  of the list is sent.
