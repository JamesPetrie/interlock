# Llama 4 Maverick on vLLM

Status: generated

What the runs in this folder share. Each node's folder holds its own setup
and results.

- Engine: vLLM 0.35.0, context 8,192 tokens, text only, greedy. The engine
  alone, called through the stack's engine class.
- Model: `RedHatAI/Llama-4-Maverick-17B-128E-Instruct-quantized.w4a16`,
  commit `68499af`.
- Requests: paragraphs from five public-domain books, each followed by an
  instruction to write at length. Request and response together are 440 to
  1,100 tokens. Responses have a fixed length of 359 or 718 tokens.
- Load: two requests alone, then 4, 16, 64, 256 and 512 clients, each
  sending its next request when its last one is answered.
