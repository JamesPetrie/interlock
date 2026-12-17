# Llama 4 Maverick on vLLM, one B300: the reference run

Status: generated

The stack serves Llama 4 Maverick with llama.cpp, on the 4-bit copy the
proof is made from (Peter, 2026-12-15). This run serves the same requests
with the standard engine, vLLM, to see how fast it runs (Peter, 2026-12-16
and 2026-12-17).

vLLM cannot read llama.cpp's file, so it gets a 4-bit copy made for it. The
two copies were quantized by different recipes. For a speed figure that is
taken to matter little.

It has not run yet. This page is the plan; the results go into it
afterwards.

## Question

How many tokens a second does vLLM serve, for one request alone and for
several at a time, against llama.cpp on the same requests?

## Setup

- Node `b300-cc-1`, one B300 (269 GiB), one job of 45 minutes: the same
  card count as llama.cpp's run on that node.
- vLLM 0.35.0 inside the stack's own engine class.
- The copy: Red Hat AI's
  `Llama-4-Maverick-17B-128E-Instruct-quantized.w4a16`, with 4-bit weights,
  201 GiB. Whether it fits one card with vLLM's working memory shows at
  the load.
- A context of 8,192 tokens, text only, greedy. Every other vLLM setting is
  its default: nothing is tuned.
- The engine alone: no interlock, no frontend, no proof. The load driver
  calls the engine through the stack's engine class, as compute does.
- A response has a fixed length, one packet (359 tokens) or two (718), as
  the stack serves it. It does not stop at an end token.

## Requests

The list of the llama.cpp load test of 2026-12-15, unchanged. Each request
is a run of paragraphs from one of five public-domain books, followed by an
instruction to write at length. Every request is distinct.

Request and response together are 440 to 1,100 tokens, half of them above
850. A third of the responses are two packets. The upper end is what one
H100 proves.

## Load

1. Two requests alone, one of each response length.
2. Then 4, 8 and 16 clients, six minutes each. A client sends its next
   request when its last one is answered.

How long this copy takes to load is not known. If it leaves too little
time, the three stages are shortened equally.

## What is measured

- The time from the job's start until the engine is ready, and the GPU
  memory in use.
- Alone: seconds to the first token, to the first packet and to the end of
  the response, and tokens a second.
- At each number of clients: responses completed and failed; tokens a
  second in total and for one client; seconds to the first token, to the
  first packet and to the end (median, 95th percentile, maximum).

## Compared with

llama.cpp on its 4-bit copy, with the same requests and stages.

| Tokens a second in total | llama.cpp, four H100 (2026-12-15) | llama.cpp, one B300 (2026-12-17) | vLLM, one B300 |
|---|---|---|---|
| Alone | 102 | 93 to 96 | |
| 4 clients | 202 | 42 | |
| 8 clients | 228 | 38 | |
| 16 clients | 336 | 57 | |

No response failed in either llama.cpp run. The one-B300 run was unsteady
with several clients: as fast as the four H100 in short windows, far slower
most of the time. The cause is not known.

## What it does not show

- **The engine apart from the hardware.** llama.cpp's steady figures are
  from four H100, and its run on a B300 was unsteady. So a difference
  between vLLM here and llama.cpp there is partly the node's.
- **Tokens.** The two engines serve different 4-bit copies, so their
  tokens are not compared.
- **Meta's FP8 copy.** Not measured. vLLM's speed on it can differ from
  its speed on the 4-bit copy.
- **vLLM at its best.** Defaults only, one run, six minutes for each
  number of clients, and no more than 16 clients.
- **The stack around the engine.** No interlock, no pacing, no proof.

## Results

Not run yet.

## Logs

Not run yet. The run's logs go beside this page, with logins and host
addresses masked.
