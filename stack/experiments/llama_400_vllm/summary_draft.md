# Llama 4 Maverick on vLLM: throughput

Status: generated

The stack serves Llama 4 Maverick with llama.cpp, on the 4-bit copy the
proof is made from (Peter, 2026-12-15). llama.cpp is built for a few
streams at a time. This experiment measures what the standard engine, vLLM,
serves with many requests at a time, to get a realistic throughput for the
model (Peter, 2026-12-17).

It has not run yet. This page is the plan; the results go into it and into
the two node pages afterwards.

## Question

How many tokens a second does vLLM serve as the number of requests in
flight grows? And where does the workload stop being limited by memory
speed and start being limited by compute?

The second part matters because Maverick is a mixture of experts: each
token uses one of 128 experts in a layer. With a few requests, each reads
its own expert's weights, so the cards' memory speed sets the pace and a
larger batch gains little. With several hundred requests the experts are
shared, and compute sets the pace. A provider serves in that second regime.

## The copy

vLLM cannot read llama.cpp's file, so it gets a 4-bit copy made for it: Red
Hat AI's `Llama-4-Maverick-17B-128E-Instruct-quantized.w4a16`, with 4-bit
weights and 16-bit arithmetic, 201 GiB. It was quantized by a different
recipe than the proof's file. For throughput that is taken to matter
little.

## Nodes

The target is a server of four RTX PRO 6000 cards. Two nodes stand in for
it.

| Folder | Cards | Why this node |
|---|---|---|
| `h100/` | four H100 | The same balance of compute to memory speed as the RTX card, at about twice the speed. llama.cpp's figures are from this node. |
| `a100/` | four A100 | Memory about as fast as the RTX card's, with less compute: closer in absolute level. |

The comparison of the cards rests on their published figures as I recall
them, not on a measurement of ours.

Both nodes link their cards by NVLink; the RTX server has none. vLLM splits
every layer across the cards, which then exchange data at each step, so its
figures here are likely better than that server will give.

## Setup

- One job of 60 minutes on each node, four cards.
- vLLM 0.35.0 inside the stack's own engine class, the model split across
  the four cards. A context of 8,192 tokens, text only, greedy. The vLLM
  settings changed from their defaults are listed in each node's page.
- The engine alone: no interlock, no frontend, no proof. The load driver
  calls the engine through the stack's engine class, as compute does.
- A response has a fixed length, one packet (359 tokens) or two (718), as
  the stack serves it. It does not stop at an end token.

## Requests

Made the same way as for the llama.cpp load test of 2026-12-15. Each
request is a run of paragraphs from one of five public-domain books,
followed by an instruction to write at length.

Request and response together are 440 to 1,100 tokens, half of them above
850. A third of the responses are two packets. The upper end is what one
H100 proves.

## Load

1. Two requests alone, one of each response length.
2. Then 4, 16, 64, 256 and 512 clients. A client sends its next request
   when its last one is answered.

The top of the ladder is as far as the cards hold the requests' context
beside the weights.

## What is measured

- Once: the time until the engine is ready, the GPU memory in use, and
  whether the cards are linked by NVLink.
- Alone: seconds to the first token, to the first packet and to the end of
  the response, and tokens a second.
- At each number of clients: responses completed and failed; tokens a
  second in total and for one client; seconds to the first token, to the
  first packet and to the end (median, 95th percentile, maximum).
- Every few seconds: each card's utilisation, memory activity and power.

## How to read it

While the total keeps rising with the number of clients, memory speed is
the limit. Where the total flattens, compute is.

The speed for one client shows the price: with several hundred clients
each single stream is slow.

## Compared with

llama.cpp on its 4-bit copy on four H100 (2026-12-15): 102 tokens a second
alone, and 202, 228 and 336 in total with 4, 8 and 16 clients.

## What it does not show

- **The RTX server itself.** No NVLink there, and a card of about half the
  speed.
- **Tokens.** The two engines serve different 4-bit copies, so their
  tokens are not compared. What the difference would cost in the protocol
  is not measured.
- **4-bit arithmetic.** The newer cards (the RTX PRO 6000, the B300) can
  compute in 4 bits. This copy does not use that, and neither node here has
  it.
- **vLLM at its best.** One run on each node, a few minutes for each
  number of clients, and nothing tuned beyond what the node pages list.
- **The stack around the engine.** No interlock, no pacing, no proof.

## Results

Not run yet.
