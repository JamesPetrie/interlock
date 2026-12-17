# Llama 4 Maverick on vLLM

Status: generated

Model and engine configuration.

- Engine: vLLM 0.35.0, context 8,192 tokens, text only, greedy.
- Model: `RedHatAI/Llama-4-Maverick-17B-128E-Instruct-quantized.w4a16`,
  commit `68499af`.
- Requests: the list written by `requests/generate.sh` from the five books
  of `requests/books.tsv`. Each request carries the length of its response.
- Load: a fixed number of parallel requests. When one is answered, the next
  of the list is sent.
