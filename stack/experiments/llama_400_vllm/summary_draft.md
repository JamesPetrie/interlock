# Llama 4 Maverick on vLLM

Status: generated

Model and engine configuration.

- Engine: vLLM 0.35.0, context 8,192 tokens, text only, greedy.
- Model: `RedHatAI/Llama-4-Maverick-17B-128E-Instruct-quantized.w4a16`,
  commit `68499af`.
- Requests: `requests.jsonl` in this folder, each with the length of its
  response.
- Load: closed-loop clients. A client sends its next request when its last
  one is answered.
