# Stack packets: what crosses the interlock, the keys and the prover log

Status: generated

The two halves of `ilstack`, the frontend and compute, talk to each other
only through the interlock, in the packets of the verification protocol.
This document says how the stack fills those packets: the header fields and
how packets form messages (`dispatcher.py`, `assembly.py`), what a payload
holds (`messages.py`), the keys and the cipher (`crypto.py`), the log the
prover keeps of it all (`log.py`), and what each side does when a packet is
lost.

Which machine runs what is in [stack_specification.md](stack_specification.md). How a
packet reaches the interlock inside its bucket is in
[packet_scheduling.md](packet_scheduling.md); what the verifier does with
the certificates, in [verifier_draft.md](verifier_draft.md); how
a challenged slot is charged and its payload proven, in
[zkp_draft.md](zkp_draft.md). The protocol itself, with the
packet layouts and the interlock's rules, is
[verification-protocol.md](../../docs/verification-protocol.md). What is not built yet
is in [stack_milestones.md](stack_milestones.md#not-built-yet).

## Terms

- **Interlock**: the FPGA board on the link between the two halves. It checks
  each packet's header, forwards and hashes what it accepts, drops the rest
  without a trace, and reports back in sync and certificate packets. Its
  gateware is in `gateware/`.
- **Bucket**: the interlock's unit of time, `--bucket-ms` long, numbered
  upwards. The interlock accepts a packet only during the bucket its header
  names.
- **Slot**: a packet's place within its bucket, below `NUM_SLOT`
  (`--num-slot`). Slots rise within a bucket.
- **Direction**: inbound is a request (frontend to compute), outbound a
  response. A packet's **ID** is its direction, bucket and slot.
- **Message**: one request or one response, as a chain of packets: each
  packet names its predecessor in the header field REFERENCE.
- **Exchange**: a request and its response. The response's first packet
  references the request's last.
- **Pair key**: the key of one exchange, derived from a master secret and a
  counter. Every packet of the request carries its commitment, KEY_COMMIT, in
  the header.
- **Sync**: a control packet the interlock sends to a direction's sender
  after each bucket closes. It names the bucket, the first slot accepted in
  it, and how far into the bucket that packet arrived (DELTA).
- **Certificate**: a control packet the interlock sends to the frontend every
  `--bkt-num` buckets: a digest over what it accepted in them in each
  direction, tagged with a key only the interlock and the verifier hold.
- **Prover**: the operator's side (frontend and compute), which keeps a
  log and answers challenges. **Verifier**: checks certificates and
  challenges positions in them.

## What crosses the interlock

A packet is a public header and a payload. The interlock reads the header;
at a challenge, so does the verifier. The payload is encrypted token ids and
nothing else. The layouts are in
[verification-protocol.md](../../docs/verification-protocol.md#packet-formats); this
section says how the stack fills them.

### Header

| Field | In a request packet | In a response packet |
|---|---|---|
| PLD_LEN | the payload's length | the same |
| DIR, BUCKET, SLOT (the ID) | the next bucket the sender's clock can still reach; slots count up within it | the same, and the first packet's bucket is later than the bucket of the request's last packet |
| REFERENCE | first packet: its own ID (a root). Later packets: the packet before | first packet: the request's last packet. Later packets: the packet before |
| KEY_COMMIT | the pair key's commitment, the same in every packet of the request | zero |
| RESERVED | zero | zero |

Placement (which bucket, which slot) is the dispatcher's alone; nothing else
in the stack chooses an ID. How it picks a bucket the packet can still reach
is in [packet_scheduling.md](packet_scheduling.md).

### Messages and exchanges

A message that does not fit one packet is split into several, chained by
REFERENCE. A response hangs on its request the same way.

```
request:    Q0 <- Q1 <- Q2          Q0 references itself (the root)
                         ^
response:                R0 <- R1   R0 references Q2, the request's last packet
```

A receiver takes packets in increasing ID order, as the interlock forwards
them; a packet out of order is dropped and counted. A packet that references
the last packet of an open message in its own direction continues that
message. Any other packet starts a message, and the receiver has to find its
key first: compute by the packet's KEY_COMMIT, the frontend by the request
packet the response references. A packet whose key is not found is counted
and ignored. The number of unfinished messages is bounded (`max_open`); the
oldest gives way.

| Choice | Reason | Cost or assumption |
|---|---|---|
| Packets of a message are linked by REFERENCE, with no message ID or sequence field. | The interlock only hashes the field. From a challenged response packet the verifier walks the references back to the request, each step through a certified packet. | A lost packet breaks the chain behind it; the whole message is sent again. |
| A response references the request's last packet. | The reference is the input binding: it names the request the response answers, and the frontend finds the response's key through it. | The first response packet has to be in a later bucket than that request packet (the interlock's rule for a reference across directions). |
| A response packet carries no KEY_COMMIT. | The exchange's key is committed in the request, before the response exists. | The verifier reaches the commitment through the chain. |
| Every packet of a request carries the same KEY_COMMIT. | Compute finds the key from the first packet; the proof needs one commitment per exchange. | The interlock does not enforce it. The verifier checks it on the chain it opens. |

A request can also start with a reference to an earlier exchange (a
follow-up turn that sends only its new tokens). The dispatcher can build such
a chain; nothing else uses it yet (context reuse, under Later in
[stack_specification.md](stack_specification.md)).

### Payload

A payload is a whole number of token units: token ids, `TOKEN_UNIT` bytes
each, little-endian. That is the serialization the ZK prover's token-binding
circuit encrypts and hashes. A request's payloads are the prompt's token ids,
a response's the generated ones. There is no prefix, no metadata and no
length field.

| Choice | Reason | Cost or assumption |
|---|---|---|
| Token ids alone. | A proof has to explain every byte of the stream it is checked against. | Sampling parameters cannot travel with a request; they are the deployment's. Compute has no way to send an error. |
| Where a message ends is read from its tokens. | An end marker in the header would be a field nothing explains; in the payload it is an ordinary token. | The frontend refuses a prompt that does not end with the generation prompt. |
| Packets are filled to `S_max` except the last of a message. | Fewest packets per message. | A response's last packet shows its length in PLD_LEN (see full response packets, below). |

**Where a request ends.** A request is complete when its tokens so far end
with the chat template's generation prompt at a packet boundary. That token
sequence also occurs inside a multi-turn prompt, so the frontend never lets a
packet other than the last end right after it: such a boundary is moved
earlier.

**Where a response ends.** A response is complete when its last token is an
end-of-sequence token (EOS) or when it has `--max-new-tokens` tokens. The EOS
is an ordinary generated token and stays in the payload. A base model
without a chat template gets plain question-and-answer prompts, and its
response also ends at the first line end after text.

**Full response packets** (`--packet-tokens`, off by default). With it every
response packet carries the same number of tokens: the engine goes on
generating past the token that ends the response, to the end of that token's
packet, and the response is complete at a whole number of such packets. The
reason, what the caller then gets and what the interlock does with other
lengths are in [zkp_draft.md](zkp_draft.md#where-a-response-stops).

What of this shows through to a caller of the API (sampling, `max_tokens`,
the end of a prompt, a failure on the compute side), and how the API answers
in each case, is in the [README](../README.md#parameters).

The rules as code are in `ilstack/messages.py`. Frontend and compute
have to agree on them; the settings that fix them are listed in the
[README](../README.md#parameters).

### Control packets

| Packet | From, to | What the stack does with it |
|---|---|---|
| Nonce | frontend to interlock, when the verifier sends a nonce | Goes out at once, outside the buckets: the interlock keeps a nonce whatever position its header names. It drops the packet, and the next certificate echoes the nonce. |
| Sync | interlock to each direction's sender, once per bucket | The sender's clock: where the interlock's buckets are in local time. Also the first sign of a loss ([packet_scheduling.md](packet_scheduling.md)). |
| Certificate | interlock to the frontend, every `--bkt-num` buckets | Logged, then audited against the log ([The prover log](#the-prover-log)). The verifier fetches certificates from the frontend. |

## Keys and the cipher

The byte layouts of this section (key material, commitment, counter blocks)
are in `ilstack/crypto.py`.

### Key files

`ilstack keygen` writes the key files into a keys directory (`--keys`). No
key file has to be carried from one location to another: the keys a start
finds missing are written again.

| File | Held by | Used for |
|---|---|---|
| `master.key` | frontend, compute | The master secret every pair key is derived from. It serves one session ([Pair keys](#pair-keys)); `keygen --new-master` writes the next one. |
| `mac.key` | interlock, verifier | The certificate's tag. No prover node holds it. The key is part of the interlock's image, so the verifier's file is written from the image's value (`keygen --mac-key`). |
| `api.key` | frontend, its clients, the verifier | Bearer token of the HTTP API, the verifier's endpoints included. |

### Pair keys

Each exchange has its own key. The frontend derives it from the master
secret and a counter that goes up by one per request sent (HKDF-Expand with
SHA-256). The result is the pair's key material: a cipher key and one IV per
direction. KEY_COMMIT is the SHA-256 of the whole key material.

Nothing about keys crosses the wire except that commitment. Compute holds
the same master secret and recognises a request's key by its KEY_COMMIT: it
derives the keys of the counters ahead of the highest one it has matched
(`lookahead` of them) and looks the commitment up among them. Requests may
therefore arrive out of order, and a request lost on the way leaves a gap
that costs nothing.

A master secret serves one session: one start of the frontend, with compute
started on the same secret. The counter starts from zero with the process,
so a second start on the same master secret would derive the same keys and
IVs again. When it starts, the frontend marks the master secret as used
(`master.used` in the keys directory, a fingerprint of the secret) and
refuses to start on one that already carries its mark. The next session
begins with `ilstack keygen --new-master` and a start of both nodes.

Each pair's key material goes into the frontend's log
([The prover log](#the-prover-log)), so a challenge to a packet of an
earlier session is answered from that session's log, without its master
secret.

| Choice | Reason | Cost or assumption |
|---|---|---|
| One key per exchange, not per deployment. | A proof job is handed the key material of the one challenged exchange and can open nothing else ([zkp_draft.md](zkp_draft.md#keys)). | Compute keeps a table of the keys ahead. |
| A request sent again gets a new key. | Each exchange in the log has its own key and keystream, also when the first try was lost or timed out. | None. |
| The commitment travels in the request's header. | It is certified with the request, before the response exists, so a key cannot be chosen afterwards to fit a payload. | A header field, visible to the interlock and the verifier. The paper does this another way ([Differences](#differences-from-the-protocol-text-and-the-paper)). |
| A new master secret per session, not a counter kept across starts. | Nothing has to survive a restart on either node, and the two cannot fall out of step: both count from zero under a secret that has derived nothing yet. | A node that stops ends the session for both: the frontend does not start again on a used secret, and a compute node started again looks for keys from counter zero. |
| The frontend logs each pair's key material, not its counter. | The export for a proof reads the key from the log and needs no master secret, so a master secret can be discarded when its session ends. The protocol text has the frontend log key material as well. | The log holds secrets: whoever can read the log directory can decrypt its packets. |

### Cipher

AES-128 in the counter layout of GCM, without the tag. Each direction has
its own IV, so a request and its response never share keystream. Byte `i` of
a message's plaintext meets byte `i` of its keystream: a later packet of a
message continues where the one before stopped, and one token's ciphertext
can be addressed without the rest.

| Choice | Reason | Cost or assumption |
|---|---|---|
| This cipher and this key layout. | They are what the ZK prover's token-binding circuit proves: the same key material, counter layout and commitment. | The paper describes another cipher ([Differences](#differences-from-the-protocol-text-and-the-paper)). |
| No authentication tag. | The certificate already binds the exact ciphertext, and a tag would be payload bytes no proof explains. | A receiver cannot tell a changed payload from the one sent. Outsiders do not reach it: what arrives came through the interlock from the other half, and what a payload decrypts to is checked by the message rules. The interlock itself is the open question below. |

**Open: how the prover knows that a payload was not changed on the way.** A
payload changed between the two halves decrypts to changed text, and
nothing in the packet shows it. The interlock is the one device on that
path, and it is the verifier's. A tag would show a change, but its bytes are
payload that the proof has to account for. VerInf's design note
(`analysis/token-binding.md`) names two ways and defers both: the tag
charged at its full size as bytes no proof explains, or computed inside the
proof.

## The prover log

The frontend keeps what a challenge can ask for: every packet in both
directions, exact bytes, under its ID; every certificate; and the key
material of each exchange, under its KEY_COMMIT.

Packets are stored by ID because the interlock accepts a packet only in the
bucket its header names. A log keyed by ID therefore reproduces the
interlock's assignment of packets to buckets, and a bucket's packets in slot
order are what the interlock hashed into that bucket's digest. No boundary
markers from the interlock are needed.

What the log cannot know by itself is whether the interlock dropped a packet
the node sent. A packet is logged before it leaves; one that turns out lost
is removed again. The **audit** closes the gap: when a certificate arrives,
the frontend recomputes both of its digests from the log. A certificate the
log reproduces confirms every packet in its interval. One it does not
reproduce means the interlock dropped something no sync revealed; the
frontend then tries to find the lost packets among those it had doubts about
([packet_scheduling.md](packet_scheduling.md#how-a-loss-is-noticed-and-reissued)), and
counts the certificate as mismatched when it cannot. A challenge into a
mismatched interval is answered as not opened and charged in full
([zkp_draft.md](zkp_draft.md#a-slot-the-prover-does-not-open)).

| Variant | Used by | Keeps |
|---|---|---|
| In memory | compute; the frontend without `--log-dir`; the tests | everything, for the life of the process |
| On disk (`--log-dir`) | the frontend on the cluster | append-only files of packets, of the IDs removed again, of certificates and of pair keys; the index is in memory and rebuilt when the directory is opened again. The file of pair keys is readable by its owner only. `ilstack export` reads the same directory. |
| Ring | the timing tools | the last buckets only, enough to audit certificates on long runs |

The log is cheap on the sender's path: a packet's record is computed as it
is logged and packets are indexed per bucket, so that neither a growing
index nor a certificate audit holds up a sender in the middle of a bucket.
Nothing ages out of it
([Not built yet](stack_milestones.md#not-built-yet)). What each variant
stores is laid out in `ilstack/log.py`.

## Drops and reissue

The interlock drops an invalid or late packet and says nothing about it.
How a node learns of a loss, and what each way misses, is in
[packet_scheduling.md](packet_scheduling.md#how-a-loss-is-noticed-and-reissued). What
it then does:

| Side | Loss noticed | What it does |
|---|---|---|
| Frontend | a request packet lost, or no response within `--timeout` | Sends the whole request again as a new chain under a new pair key, up to `--retries` more times; then answers with a gateway timeout. |
| Compute | a packet of a response's latest send lost | Sends the whole response again under new IDs, up to `RESENDS` times, and builds no more of the send that lost the packet. After that it gives the response up, and the request runs into the frontend's timeout. |
| Either | a packet its own sender refused: without a lock all of a bucket but its first packet, or one too late for its bucket | Sends the message again as after a loss, without counting it against `--retries` or `RESENDS`, for up to `REFUSALS` refusals of the message; after that a refusal counts as a loss. |
| Either | a packet lost or refused | Removes it from the log, since no certificate covers it. |

Reason for the split: only the frontend holds the request, so it is the one
that starts over. The frontend is not told of a lost response packet, so
compute, which learns of each from its own sender, is the one that sends a
response again; that saves the frontend's timeout when only the response
was lost. One resend is not enough: a resend leaves a few buckets after the
send it replaces and tends to meet the same overload. The bound keeps a
response that cannot get through from adding load without end. The
frontend takes the first whole copy and counts what else arrives of a
response as unknown.

## Differences from the protocol text and the paper

The paper is the protocol's reference and is still being revised. Where it
has moved and the stack, the gateware and the protocol text have not, ours
stays as it is until the paper has its final version. The differences that
concern proofs are in
[zkp_draft.md](zkp_draft.md#differences-from-the-protocol-text-and-the-paper).

| Topic | The paper | Here |
|---|---|---|
| Key commitment | A chain starts with an ingress packet of type key commitment, and later packets use the latest one before them. The paper gives this as one option; what it requires is that a key is committed before it is used. | A KEY_COMMIT field in the header of every request packet. |
| Cipher | The prover's choice. The option the paper describes, for recomputation by the prover, rules out AES-GCM and names AES-SIV. | AES-128 in GCM's counter layout without the tag: the cipher the ZK prover's circuit proves. |
| Packet hash | Includes the certifier ID. | Over the header and the payload digest. The device is named in the certificate. |
| Bucket hash | One per bucket, over both directions. | Bucket and certificate digests per direction. |
| Bucket number | "does not roll over". | A field of fixed width, which rolls over. |

The paper also has no nonce from the verifier. Nonce packets and anchors
here follow the protocol text, with one difference: the protocol text makes
an anchor at every challenge and draws from the last `window` buckets before
it, and here anchors are made on their own and a challenge draws from a
period between two of them
([verifier_draft.md](verifier_draft.md#the-verifier)).
