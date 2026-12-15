# VCF Software Stack Specification

Specification of a realistic inference-serving stack on the VCF
(Verifiable Studio) cluster that speaks the interlock's packet protocol end
to end.


## Summary

Requests arrive from the internet at a public Hetzner box, which terminates
TLS and forwards them through an SSH tunnel to the frontend node inside the
cluster. The frontend tokenizes and encrypts each request and sends it to the
compute node as packets in the interlock's format; the compute node runs the model and returns the response the same way. The interlock between the two nodes certifies the traffic.

![Requests enter at the Hetzner box, cross an SSH tunnel into the frontend node, and reach the compute node as packets; the FPGA later sits on that link.](../../docs/fig-vcf-stack.svg)

| Machine | Role | Standard software | Custom software |
|---|---|---|---|
| Hetzner box | public ingress | reverse proxy (Caddy or nginx) for TLS, sshd as tunnel endpoint | none, config only |
| frontend node | prover frontend | FastAPI + uvicorn (HTTP), HuggingFace tokenizers (chat template, encode/decode), request encryption, response decryption | dispatcher and release step, log |
| compute node | prover compute | vLLM engine with tensor parallelism, model weights, request decryption, response encryption | dispatcher and release step, log |
| FPGA board | interlock | none | gateware (`gateware/`) |

Note: we also use the Hetzner box as the remote verifier.

## 1. The cluster

Two nodes, each wired to one port of the FPGA board: the frontend node and
the compute node, which has the GPUs.

## 2. Topology


**The link.** Everything that crosses between the two nodes is a packet in
the interlock's format: a public header (ID, reference, key commitment) and
an encrypted payload of token ids. No text ever crosses. The packets go out
as raw ethernet frames to the interlock's port, and the
interlock forwards what it accepts out of its other port.

**The node's other traffic.** The interlock is the compute node's only
network path, so the one thing besides inference that the node needs crosses
it too: an SSH connection between the two nodes, carried in packets of the
same format. A tunnel packet's reference is all zeros, which marks it, and
its payload holds bytes of the connection and their position in the stream
in place of token ids. No proof explains such a packet, so one that leaves
the node is charged its whole payload when it is challenged. The connection
costs nothing while it is silent and is dear to use.

**Interlock.** The FPGA board: it applies the validity rules, hashes the
traffic and emits one certificate per certificate interval, and it sends the
per-bucket sync feedback to both senders.

**Verifier.** Two processes (`anchor` and `verify`), run from any machine that holds the HMAC key and reaches the frontend's API. `anchor` regularly issues and logs nonces for anchoring the certificates in real time and retroactively verifies selected anchored periods. While `verify` issues challenges to randomly picked slots of a selected anchored period and verifies the presented openings and proof.

**Ingress and TLS.** TLS is terminated at the first machine we control, the
Hetzner box, by a reverse proxy (Caddy) that holds the certificate and renews
it. The public name is the hostname Hetzner registers for the box's address;
Let's Encrypt issues for it like for any other name. The proxy forwards plain HTTP into an SSH reverse
tunnel that the frontend job opens outward, since the cluster exposes only
SSH. The tunnel logs in as a dedicated user on the box that may do nothing but
forward that one port. The tunnel is itself encrypted, so the request is
protected on every internet leg. The frontend process sees plain HTTP on its
loopback interface and can be exercised with `curl` on the node with nothing
in front of it.

## 3. The frontend

One process on the frontend node: a FastAPI server with OpenAI-style endpoints in
front of a fixed pipeline. It is the API gateway of a normal serving stack,
with tokenization and encryption moved into it. Requests flow left to right,
responses right to left through the same stages.

![Frontend pipeline, both directions: FastAPI, the tokenizer and crypto handle plaintext; the dispatcher turns messages into packets and back; the log at the wire keeps the exact bytes.](../../docs/fig-frontend-pipeline.svg)

### Stages

| Stage | Standard or custom | Does |
|---|---|---|
| **FastAPI + uvicorn** | standard | OpenAI-style endpoints, body validation, API-key auth through the framework's security dependency. |
| **Tokenizer** | standard (HuggingFace) | Chat template and encode on the way in, decode on the way out, `usage` counts. |
| **Crypto** | standard cipher | Encrypts each request under a fresh pair key, committed in the request's headers, and decrypts the response under the same key. Reassembles a response from its packets, since where a message ends is written inside the encrypted payload. Last stage that sees plaintext. |
| **Dispatcher** | custom | Payloads in, packets out. Stamps each packet of a chain with its ID, the bucket the interlock will be in when the packet arrives (tracked from the sync feedback) and the next slot, links it by reference and sends it in its bucket; on receive, hands packets over in order and reports the ones the sync reveals as dropped. Capacity is slots per bucket times bucket rate. Later holds the context index. Crypto above it never sees a packet; the wire below it never sees a message. |
| **Release** | custom (process) | The pacer process: puts each built bucket on the wire at the instant the dispatcher picked, frames in order. It also reads the link and passes on what arrives. |
| **Log** | custom | The exact bytes by ID, both directions, every certificate and the key material, kept for the challenge window. Audits each certificate against the log on arrival. |

### Drops

The interlock drops invalid or late packets and forwards nothing about it.
The frontend learns of a drop from the sync feedback, which names the first
slot accepted in each bucket, or by timeout, and sends the request again as
a new chain under a new pair key.

### The tunnel

The frontend holds the outer end of the SSH connection (§2): a local port
that an SSH client uses as its transport. Bytes for the node go out through
the dispatcher as tunnel packets, each in the first slot of a bucket, the
slot whose loss the sync shows.

A loss is handled the same way in both directions. The sender sends again by
itself what it sees lost. A receiver that finds a number missing first waits
for that, and asks for a re-send only when the gap stays open. Nothing is
sent to confirm what arrived.

The frontend's packets are not charged, so it does the watching. It follows
its last packet with a marker, which lets compute see that a last packet was
lost. It sends again the tunnel packets of an interval whose certificate
shows that the interlock dropped something of its own. And a certificate
whose outbound digest the log does not reproduce tells it that a packet from
the node is missing, the last one included, so it asks.

### Not in the frontend

Skipped: load balancing, model routing, prompt caching, moderation,
multi-tenant quotas. Delegated outside the codebase: TLS termination and
public exposure (§2).

### Later

- **Context reuse.** The first version resends the full conversation every
  turn, which the engine's prefix cache handles well. Traffic over the
  interlock must be minimal, so the next step is that a follow-up turn sends
  only the appended tokens. The frontend keeps a context index: after each
  transaction it records, by content hash, the token context compute now holds
  (request plus response) under the ID of the transaction's last packet. A new
  request whose tokens begin with a recorded context is sent as the suffix
  only, referencing that ID; otherwise in full. If compute has evicted a
  referenced context it says so with a marker inside the encrypted payload and
  the frontend resends in full. The chat template must be prefix-stable
  across turns, one test per served model.
- **Streaming responses.** Compute can emit a response as several messages as
  tokens are produced, each a whole number of tokens chained by reference, and
  the frontend forwards each as a server-sent event.
- **Scheduling.** The frontend sends plaintext schedule packets that assign
  upcoming outbound slots, in a slot kept for them in each inbound bucket.
  An outstanding request is given slots for its response, each with the
  probability that the response will be ready, and what was not ready is
  scheduled again. The tunnel is given slots at a low fixed rate. The
  verifier predicts a slot from the schedule: a slot is charged by how
  likely the schedule said it was to be filled, and a response's reference
  is the scheduled one and costs next to nothing.

## 4. The compute node

One process on the compute node: the engine, with the same pipeline
in front of it as on the frontend. Requests arrive from the wire and flow left
to right, responses right to left through the same stages. The token ids that
come out of crypto are exactly what the tokenizer would have handed vLLM in a
normal stack; the interlock path is inserted into that line.

![Compute pipeline, both directions: the dispatcher turns packets into messages and back; crypto decrypts requests and encrypts responses; vLLM consumes and produces token ids.](../../docs/fig-compute-pipeline.svg)

### Stages

| Stage | Standard or custom | Does |
|---|---|---|
| **vLLM** | standard | The engine: model loading, tensor parallelism across the GPUs, continuous batching across concurrent requests, KV cache and prefix caching. Takes token-id prompts, returns token ids that go back down the same chain. No HTTP server and no tokenizer on this node. The call into it and the reply out of it are a few lines of plumbing, as on the frontend. |
| **Crypto** | standard cipher | Finds a request's pair key by the commitment in its header, reassembles and decrypts the request, and encrypts the response under the same key. |
| **Dispatcher** | custom | Stamps response packets with outbound IDs, in a bucket later than the request they reference, and sends them in their bucket, tracking the interlock's clock from the sync feedback on this port. |
| **Release** | custom (process) | The pacer process: puts each built bucket on the wire at the instant the dispatcher picked, frames in order. It also reads the link and passes on what arrives. |
| **Log** | custom | What compute keeps, and for how long: [packet_scheduling.md](packet_scheduling.md#how-a-loss-is-noticed-and-reissued). |

### Models

vLLM with tensor parallelism across the 8 GPUs is the standard way to serve
open-weight models; the same code path serves a tiny model for bring-up and a
frontier-class one for the real testing. Any open-weight model whose weights fit in the node's GPU
memory is in reach, but a proof needs a model the ZK prover also supports. Weights are pulled once to the shared home.

### Drops

The interlock drops non-compliant response packets the same way as
requests.

### The tunnel

Compute holds the node's end of the SSH connection (§2) and joins it to the
node's own SSH server. It sends a tunnel packet when the connection has
bytes, at most one a bucket, in the bucket's first slot with the response
packets after it.

Every packet compute sends is charged, so it sends none that the stream does
not need: nothing to confirm what arrived, no repeat on a timer, and a
request for a re-send only after the frontend has had time to repair a gap
by itself. It sends again by itself only what the sync shows as lost.

Nothing limits yet how often a tunnel packet may leave. That is temporary:
once responses are scheduled (Later), a tunnel packet leaves only in a slot
the schedule gives the tunnel.

### Not on compute

No HTTP server, no tokenizer, no text, no API keys, no route to the internet.
The node sees only encrypted token messages and runs the engine. The SSH
connection of §2 is the one other thing that reaches it.

### Later

- **Context store.** Keyed by the ID of the transaction's last packet: the
  token context compute holds after each transaction (request plus response).
  A follow-up turn arrives as a suffix referencing that ID; the engine runs on
  stored context plus suffix, where the prefix cache makes it cheap. The
  stored tokens are the authoritative state, the KV cache only an accelerator.
  A reference to an evicted context is answered with a marker inside the
  encrypted payload so the frontend resends in full.
- **Streaming.** Emit the response as several messages as tokens are
  produced, each a whole number of tokens, so the frontend can stream.
- **Scheduling.** Compute queues finished response packets and fills each
  scheduled slot if its packet is ready, leaving it empty otherwise. A
  tunnel packet leaves only in a slot scheduled for the tunnel.
