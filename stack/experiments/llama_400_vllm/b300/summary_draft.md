# Llama 4 Maverick on vLLM, two B300: the reference run

Status: generated

The stack serves Llama 4 Maverick with llama.cpp, on the 4-bit copy the
proof is made from (Peter, 2026-12-15). This run serves the same requests
with the standard engine, vLLM on Meta's FP8 copy, to note the difference
(Peter, 2026-12-16).

It has not run yet. This page is the plan; the results go into it
afterwards.

## Question

What changes when the engine is vLLM on the FP8 copy and not llama.cpp on
the 4-bit copy?

1. **Speed.** Tokens a second, for one request alone and for several at a
   time.
2. **Tokens.** How often the two engines pick a different token for the
   same request.

## Setup

- Node `b300-cc-1`, two B300 (269 GB each), one job of 45 minutes.
- vLLM 0.35.0 inside the stack's own engine class. The model is split over
  the two GPUs. Meta's FP8 copy (388 GiB), a context of 8,192 tokens, text
  only, greedy. Every other vLLM setting is its default: nothing is tuned.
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

The model took 14 minutes to load on 2026-12-14, which leaves room for the
three stages. If the load takes longer, the stages are shortened equally.

## What is measured

Speed:

- The time from the job's start until the engine is ready, and the GPU
  memory in use.
- Alone: seconds to the first packet and to the end of the response, and
  tokens a second.
- At each number of clients: responses completed and failed; tokens a
  second in total and for one client; seconds to the first packet and to
  the end (median, 95th percentile, maximum).

Tokens, over every request that both engines answered:

- The share of responses whose first packet is the same in every token.
- For the others, the position of the first different token (median and
  range).

Only the first difference is counted. After it the two texts go their own
ways, so later positions say nothing about the engines.

## Compared with

llama.cpp on the 4-bit copy, with the same requests and stages.

| Tokens a second in total | llama.cpp, four H100 (2026-12-15) | llama.cpp, one B300 | vLLM, two B300 |
|---|---|---|---|
| Alone | 102 | | |
| 4 clients | 202 | | |
| 8 clients | 228 | | |
| 16 clients | 336 | | |

The one-B300 column comes from a run of the same day as this one.

## What it does not show

- **The cause of a token difference.** The two sides differ in the copy
  (FP8 against 4-bit) and in the engine. This run cannot tell the two
  apart.
- **Batch effects.** The same request may be computed in a different batch
  in each run, and that alone can change a token now and then. Not
  measured.
- **The cost of a difference in the protocol.** The proof is of the 4-bit
  copy, so a token served from the FP8 copy is charged where it differs.
  That charge takes the proof side's pass over the served tokens, on a GPU,
  and is not part of this run. The served tokens are kept, so it can be
  worked out later.
- **vLLM at its best.** Defaults only, one run, six minutes for each
  number of clients, and no more than 16 clients.
- **The stack around the engine.** No interlock, no pacing, no proof.

## Results

Not run yet.

## Logs

Not run yet. The run's logs go beside this page, with logins and host
addresses masked.
