# Interlock Verification Protocol: Logs, Certificates, and Recomputation (v6)

## Two invariants

The whole design rests on two statements:

1. **Everything that passes through is bound by certificates.** Every byte in either direction lands in a time bucket, is hashed, and is committed by an HMAC certificate within one second. This is a hard guarantee, enforced by interlock hardware.
2. **Almost everything bound by certificates is reproducible from the prover's records.** The prover logs the traffic so it can answer challenges — but this is best-effort, not guaranteed.

The asymmetry is the point. **The certificate is the sole authority; the prover record is a convenience replica.** A challenge the record cannot satisfy *consistently with the certificate* is simply a failed challenge, charged as unexplained information. So the prover's logging only needs to be good *enough* to keep its U-rate under budget: a missing or corrupt record degrades gracefully into a U charge rather than breaking soundness, which is why "almost" is the honest word in invariant 2. (This is distinct from interlock-*dropped* packets, which are bound by neither certificate nor record — see Validity rules.)

## Properties

More precisely, the protocol gives the verifier four properties about a compute node's network traffic, and gives the prover one:

- **P1 — Complete attribution.** Every byte leaving the node belongs to exactly one packet in one time bucket; there is no unattributed wire traffic.
- **P2 — No rewriting.** What the prover can later claim about past traffic is fixed at the time the traffic occurred, before any challenge is known.
- **P3 — Measurable explanation.** For any randomly sampled output, the verifier obtains a sound upper bound U on the information in it that is not explained by a declared computation on committed inputs.
- **P4 — Timeline integrity.** Traffic volume and bucket numbering are anchored to wall-clock time; history cannot be stretched, replayed, or run ahead.
- **P5 (prover) — Confidentiality.** The verifier learns packet lengths, positions and references, timing, and U — never payloads, keys, or weights.

Scope: single-shot pairs and multi-part exchanges (multi-turn, long inputs, long outputs) via the reference structure below; size/time-distribution accounting deferred.

<!-- REVISIT have we reviewed this? -->
**Interlock assumptions:**
1. **Reset-free by construction** — the HMAC key and bucket counter share a battery-backed volatile domain, so state loss permanently ends the certificate stream rather than restarting it (re-commissioning with a new key required). Availability-for-simplicity trade: battery failure bricks verification, not traffic.
2. **Speedup resistant** beyond ~2× — slowdown needs no assumption; it is directly visible in the verifier's anchor log.
3. The HMAC key `k` (shared with the verifier) stays secret.
4. Its working memory is tamper-proof.

## The two objects

The protocol is built from two objects:

- a **log** — the traffic itself, stored by the prover;
- a **certificate** — a once-per-second commitment to the log, emitted by the interlock.

The interlock processes the log on the fly and stores none of it. The prover frontend logs everything. The certificate is a deterministic function of the log (plus the latched nonce), so anyone holding a slice of the log can recompute the corresponding hashes: the prover uses this to byte-audit every certificate as it arrives, and the verifier uses it to check any sampled piece of the prover's log at challenge time.


### Roles

- **Interlock:** processes both streams on the fly — enforce validity rules, hash, latch nonces, emit one certificate per second. Processes traffic bucket-by-bucket (~100 KB) and stores no history.
- **Prover frontend:** logs everything — both packet logs with boundary markers, key material, and every certificate — for the challenge window (~30 days). Derived hashes are not stored; digests are recomputed from the log on demand (rehashing one second of traffic is at most ~100 MB of hashing).
- **Verifier:** keeps an anchor log of nonce→certificate round trips, samples challenges, and recomputes hashes over the log slices the prover supplies.

## Packet formats

All layout tables in this document read in **transmission order** — left to right, top to bottom, cell widths proportional to field sizes and column widths as labeled (packet and certificate tables: 16 bytes per row). Every multi-octet field is big-endian (first octet = MSB).

### Log format

A log is a time-ordered sequence of packets; there is one log per direction. Time is divided into 1 ms buckets, and the interlock emits a boundary marker each millisecond (excluded from all hashes) so the prover's log reproduces the interlock's packet→bucket assignment exactly.

**Input (request) packet 64 bytes:**

```
         32 bit     32 bit  16 bit  32 bit   16 bit
      +----------+----------+----+-----------+----+
      | PLD_LEN  |   TYPE   |DIR |   BUCKET  |SLOT|
      +----------+----------+----+-----------+----+
      |      REFERENCE      |       RESERVED      |
      +---------------------+---------------------+
      |                                           |
      +-                KEY_COMMIT               -+
      |                                           |
      +-------------------------------------------+
```

**Output (response) packet 64 bytes:**


```
         32 bit     32 bit  16 bit  32 bit   16 bit
      +----------+----------+----+-----------+----+
      | PLD_LEN  |   TYPE   |DIR |   BUCKET  |SLOT|
      +----------+----------+----+-----------+----+
      |      REFERENCE      |       RESERVED      |
      +---------------------+---------------------+
      |                                           |
      +-                 RESERVED                -+
      |                                           |
      +-------------------------------------------+
```

#### Common HEADER fields

These fields sit at the top of both frames, at the same byte offsets.

**PLD_LEN** \
Length of the ciphertext payload.

**TYPE** (word 2) \
What kind of packet this is, encoded in the low nibble of the word; the upper bits are zero. A Traffic packet is a request or a response according to its `DIR`.

| TYPE | Packet |
|---|---|
| 0x0 | Certificate (control) |
| 0x1 | Nonce (control) |
| 0x2 | Sync (control) |
| 0xF | Traffic |
| other | RESERVED |

**DIR** \
The log the packet belongs to:
| DIR | Packet |
|---|---|
| 0x0000 | Inbound (Request) |
| 0xFFFF | Outbound (Response) |
| other | RESERVED |

<!-- REVISIT a 32-bit BUCKET at 1 ms rolls over after ~49.7 days; the paper's bucket number does not roll over -->
**BUCKET** \
Index of the time bucket the packet is targeting.

**SLOT** \
The packet's slot within the bucket; strictly increasing across the packets the sender places in that bucket.

**REFERENCE** \
`ID` (`DIR ‖ BUCKET ‖ SLOT`) of an earlier *packet* \
The REFERENCE feature provides support for multi-turn conversations and multi-packet messages. See [References and multi-part exchanges](#references-and-multi-part-exchanges). \
A root packet references itself. REFERENCE must not be later than the packet: in the same direction `REFERENCE <= ID`, across directions `REFERENCE.BUCKET < BUCKET` (see the validity rules).

#### Request Only HEADER fields

**KEY_COMMIT** \
Cryptographic commitment to the key material used for this request and its response.


The cleartext header carries only what a trusted party must act on without decrypting during a challenge. Everything else compute or the frontend needs — completion markers, role hints — rides inside the encrypted payload, cert-bound via `pld_digest` but opaque to the interlock and verifier and reproduced naturally by recomputation.

**Validity rules**, enforced by the interlock on the fly (violating packets are dropped — never forwarded, never hashed): \
- the packet carries a complete header
- `PLD_LEN ≤ S_max`; `S_max` is fixed by construction — a packet must fit one Ethernet frame, so it is the frame's DATA field minus the header
- `TYPE` is Traffic
- `DIR` matches the port
- `BUCKET` equals the interlock's current bucket when the header is checked (the sender tracks it from the sync packets)
- `SLOT < NUM_SLOT`, the slot capacity of a bucket (a build parameter)
- `SLOT` strictly increasing within each bucket, in both directions; the comparator resets at every tick
- `REFERENCE` is not later than the packet: same direction `REFERENCE <= ID`, other direction `REFERENCE.BUCKET < BUCKET`
- `RESERVED` fields zero
- payloads carry a whole number of token units (for recomputation)
- Drops leave no trace in commitments
  - A dropped packet never exits the node, so it carries no exfiltration risk
  - The prover initiates each transaction and notices drops via timeout

```
TODO relax the whole-number-of-token-units rule (canon_proc's PLD_LEN
remainder check) if payloads move to compression.
```

### Control packets

Three control packets ride on the wire next to the traffic packets, identified by their `TYPE` at the same offset as a traffic packet's. The nonce and sync packets are header-only; the certificate packet carries a body.

**Nonce packet** — sent inbound by the prover frontend whenever the verifier issues a nonce. The interlock latches `NONCE` and drops the packet; it is never forwarded (the recomputation interlock instead forwards it as the challenge start marker, see Option 1). Nothing is authenticated (see [Nonce latch](#nonce-latch)).

```
         32 bit     32 bit  16 bit  32 bit   16 bit
      +----------+----------+----+-----------+----+
      | RESERVED |   TYPE   |DIR |   BUCKET  |SLOT|
      +----------+----------+----+-----------+----+
      |                                           |
      +-                 RESERVED                -+
      |                                           |
      +-------------------------------------------+
      |                   NONCE                   |
      +-------------------------------------------+
```

**TYPE** \
1 — Nonce.

**DIR, BUCKET and SLOT** \
The packet's position. (Only used in the recomputation interlock.)

**NONCE** \
The verifier-supplied nonce, 128 bits.

**Sync packet** — emitted by the interlock once per bucket tick, on each direction, and routed back toward that direction's *own* sender (the request-side sync reaches the frontend, the response-side sync reaches the compute node). It is the sender's time reference for stamping `BUCKET` in its traffic packets.

```
         32 bit     32 bit  16 bit  32 bit   16 bit
      +----------+----------+----+-----------+----+
      | RESERVED |   TYPE   |DIR |   BUCKET  |SLOT|
      +----------+----------+----+-----------+----+
      |       RESERVED      |        DELTA        |
      +---------------------+---------------------+
      |                                           |
      +-                 RESERVED                -+
      |                                           |
      +-------------------------------------------+
```

**TYPE** \
2 — Sync.

**DIR** \
The log this sync reports on — the same value the sender is using.

**BUCKET** \
The bucket the sync feeds back on — the one that just closed.

**SLOT** \
The slot of the first accepted packet in the bucket. All-ONES if none.

**DELTA** \
Interlock timer value (fabric-clock cycles since the bucket started) of the first accepted header in the bucket; all-ONES if none. The reported packet may later be dropped for its payload.

### Certificate packet 224 bytes

Every second the interlock emits a certificate packet toward the frontend, committing to the last 1000 buckets of both logs, computed incrementally as packets stream through. It is not itself committed. The packet is a 64-byte header followed by the 160-byte certificate.

**Header 64 bytes** — all zero; `TYPE = 0` (Certificate) identifies the packet. The value is chosen so that the format-unaware builder's all-zero header is well-formed.

```
TODO (dev): give the certificate header a proper PLD_LEN = 160 (the
certificate body) and keep the rest of the header all zero. Today the whole
header is zero, so PLD_LEN reads 0. Changes with it: cert_build's header, the
header text and diagram here, and the stack's certificate parser, which
rejects any non-zero certificate header.
```

```
         32 bit     32 bit          64 bit
      +----------+----------+---------------------+
      | RESERVED |  TYPE=0  |      RESERVED       |
      +----------+----------+---------------------+
      |                                           |
      +-                                         -+
      |                  RESERVED                 |
      +-                                         -+
      |                                           |
      +-------------------------------------------+
```

**Certificate 160 bytes** — the signed message body `m` followed by its tag:

```
         32 bit     32 bit     32 bit     32 bit
      +----------+----------+----------+----------+
      | VERSION  |  DEVICE  | BKT_START| BKT_NUM  |
      +----------+----------+----------+----------+
      |                   NONCE                   |
      +---------------------+---------------------+
      |                                           |
      +-                 INWARD                  -+
      |                                           |
      +-------------------------------------------+
      |                                           |
      +-                 OUTWARD                 -+
      |                                           |
      +-------------------------------------------+
      |                                           |
      +-                  CHAIN                  -+
      |                                           |
      +-------------------------------------------+
      |                                           |
      +-                AUTH_TAG                 -+
      |                                           |
      +-------------------------------------------+
```

#### Certificate message body (m)

**VERSION** \
Bind the certificate to the protocol version.

**DEVICE** \
Bind the certificate to the logging device.

**BKT_START** \
Index of the first time bucket in the certified interval. \
Must be equal to the previous *built* certificate's BKT_START + BKT_NUM.

**BKT_NUM** \
Number of buckets observed in the certified interval. \
Fixed 1000 in the current version.

**NONCE** \
Verifier supplied nonce for recency check.
See [Nonce latch](#nonce-latch)

**INWARD** \
Cryptographic commitment to the input (request) traffic observed during the certificate interval. \
See [Traffic commitment generation](#traffic-commitment-generation).

**OUTWARD** \
Cryptographic commitment to the output (response) traffic observed during the certificate interval. \
See [Traffic commitment generation](#traffic-commitment-generation).

**CHAIN** \
AUTH_TAG (τ) of the previous certificate the interlock *built*. \
Advances on every built certificate, binding the certificate stream into a single chain. \
See [Certificate authentication tag (τ)](#certificate-authentication-tag-τ).

#### Certificate authentication tag (τ)

**AUTH_TAG** \
Cryptographic authentication tag (τ) of the certificate message body (m). \
Produced using the pre-shared key `k`.

#### Traffic commitment generation

The packet level is structured such that:
- The ciphertext hash is a separable leaf: a challenge can reveal a packet's header and `pld_digest` without the ciphertext.
- `PLD_LEN` is also captured in the record alongside pkt_digest so the prover can reveal only length for the rest of the packets in the bucket.

The packet level records are then combined into a bucket level digest, then bucket level digests are combined into a certificate level digest (one in each direction).

```
1. per packet:   pld_digest   = H(PAYLOAD)
                 pkt_digest   = H(HEADER ‖ pld_digest)
                 record       = PLD_LEN[15:0] ‖ pkt_digest              (34 bytes)

2. per bucket:   bkt_digest   = H(record₁ ‖ record₂ ‖ …)              (H(ε) if empty)

3. per cert:     cert_digest  = H(bkt_digest₁ ‖ … ‖ bkt_digest₁₀₀₀)   one per direction
```

```
TODO (dev): make the record carry the full 4-byte PLD_LEN (36-byte record) and
widen the length register in the commit path to 32 bits.
```

#### Nonce latch
The verifier occasionally sends a plaintext nonce inbound; the interlock latches the latest and echoes it in every certificate. No authentication needed: the verifier credits only nonces it generated, so injecting or replaying nonces is indistinguishable from dropping them — both read as staleness. The interlock generates MACs but never verifies one. Every certificate field is exactly prover-predictable, so the interlock's total covert-output surface is the nonce-latch timing (≤1 bit per nonce update) plus the AUTH_TAG itself (coverable by cut-and-choose, below).

### Recomputation challenge frames
```
TODO review these. Checked against recomp_feed.sv on 2026-12-08: the
INDEX ‖ TOKEN reveal layout, the (VALUE, PROBABILITY) pairs, the catch-all and
dangling-VALUE rules and the PROBABILITY format all match the RTL. Still open:
1. Say where a 2-byte token VALUE sits in its 32-bit word: recomp_feed
   compares it zero-extended (wire bytes 0-1 zero, the token in bytes 2-3).
2. Say that a missing estimate is retried, so the node must accept a repeated
   reveal and a replayed challenge (recomp_feed.md, Challenge retry mechanisms).
3. The LENGTH and TIMING value encodings are still marked REVISIT in
   recomp_feed.sv.
```

During a challenge the recomputation interlock and the recomputation node exchange two frame types over the enclosure link. Both ride as plain Ethernet DATA with no canonical header; the scoring semantics live in [Prover-recomputation instantiation (Option 1)](#prover-recomputation-instantiation-option-1-mediated-by-a-recomputation-interlock).

**Reveal (TOKEN) frame, 4 bytes** — sent by the interlock, one per revealed position:

```
              16 bit                16 bit
      +---------------------+---------------------+
      |        INDEX        |        TOKEN        |
      +---------------------+---------------------+
```

`INDEX` is the token position; `TOKEN` the revealed ciphertext unit.

**Estimate frame** — sent by the node, one frame per estimated position, as a list of `(VALUE, PROBABILITY)` pairs:

```
              32 bit                32 bit
      +---------------------+---------------------+
      |        VALUE        |     PROBABILITY     |
      +---------------------+---------------------+
      |          …          |          …          |
      +---------------------+---------------------+
      |        VALUE        |     PROBABILITY     |   final entry — catch-all
      +---------------------+---------------------+
```

- Token `VALUE`s are the raw ciphertext-unit bytes; numeric `VALUE`s — length (in tokens) and timing (in buckets) — are big-endian.
- The **final** pair is the catch-all — `VALUE` ignored, its probability charged per unlisted value. A frame ending on a dangling `VALUE` word reads as a bare catch-all probability.
- Sequence per challenge, after the forwarded context: one length estimate, one timing estimate, then one token estimate per position, the interlock answering each non-terminal token estimate with a reveal.

**PROBABILITY** is an unsigned custom float in one big-endian 32-bit word — exponent in the top 6 bits, mantissa in the low 26, value = `1.MANT × 2^(−EXP)` (implicit leading 1). The minimum representable probability, `2^−63`, is the charge for a malformed estimate; values above 1.0 (`EXP = 0`, `MANT ≠ 0`) are representable and simply fail normalization.

## References and multi-part exchanges

A single request→response pair handles a one-shot prompt that fits in one packet. Everything larger — a multi-turn conversation, a prompt too big for one packet, a response too big for one packet — is built from the same primitive: a packet carries a `REFERENCE` pointing at an earlier packet whose context it extends. The chain of references is the assembled context.

This costs the interlock nothing. A `REFERENCE` is just bytes in the header that it hashes like any other field; all the chaining logic lives in the (untrusted) frontend and compute and is *verified* after the fact by the verifier walking references through cert-bound records.

**Context assembly.** To recompute the response with reference `q`: walk back from `q` along `REFERENCE`, and for each packet in the chain include its payload. The root (self-reference) bottoms out the recursion; its payload is genuine external input. The rule is uniform — *context = the cert-bound chain* — and it covers every case below.

**The three applications, one mechanism:**

- **Multi-turn.** Turn *n*'s request references turn *n−1*'s response; the chain pulls in every prior turn's prompt and response.
- **Long input.** The frontend (or customer) splits a large prompt into chunks sent as a reference chain, all but the last carrying no response. They can be sent in a burst. The final chunk is the one that draws a response.
- **Long output.** A response is capped at `S_max`; compute emits a bounded chunk and the frontend schedules a continuation using the last response chunk as the reference.

**Completion markers live in the encrypted payload.** Whether a request is the final chunk ("compute now") and whether a response is complete (EOS) vs. truncated are decided by compute and the frontend, who hold the keys — not by the interlock or verifier. So these markers are payload tokens, not header fields: cert-bound via `pld_digest`, reproduced by recomputation as ordinary prompt/output tokens, and invisible to the trusted parties. The verifier never needs them — it identifies the response-triggering request through the response's `REFERENCE`.

**Integrity rules** (checked at challenge time, when the chain is opened):

- *Causality / acyclicity.* `REFERENCE` must be an earlier packet:
  - if `DIR == REFERENCE.DIR`: `REFERENCE <= ID`
  - else: `REFERENCE.BUCKET < BUCKET`
- *No fabricated links.* Every packet in the chain must itself open against a certificate, so a prover cannot splice in a fabricated prior to launder covert output — the generalization of the single-pair fabricated-input defense.

**Graceful degradation, again.** If a referenced request or response was cert-bound but is missing from the prover's record, recomputation assembles a short context, mispredicts, and the gap surfaces as U — the same "certificates are authority, records are best-effort" behavior, with no special handling for chains.

## Challenge

1. **Anchor.** Verifier sends a fresh nonce; prover returns the next certificate echoing it, stamping current bucket `B` within `[t_nonce, t_receipt]`. Verifier logs the anchor and checks counter monotonicity and counter rate vs. wall clock.
2. **Select.** Uniform `(bucket y, slot s)` over `[B − window, B] × [0, NUM_SLOT)`, in the output direction. Each slot is one sampled block, filled or empty, and equally likely whatever it carries. The bound is exact by construction — the interlock cannot pass more than `NUM_SLOT` packets in a bucket, and whether a slot is filled is up to the prover, so an empty slot is charged too.
3. **Open.** From its log, the prover derives and sends the smallest slice sufficient for the verifier to recompute the certificate: the stored certificate covering `y`, the 1000 output `bkt_digest` from that second and bucket `y`'s records. For a filled slot it adds the hit packet's header and `pld_digest` — plus the same opening for the reference packet in bucket `w` (certificate, 1000 `bkt_digest`, records, HEADER, `pld_digest`, `KEY_COMMIT`). For an empty slot it adds the header and `pld_digest` of the neighbouring records, the last below `s` and the first above it; a bucket without records needs neither, its `bkt_digest` being that of an empty list. Under the ZKP option no ciphertext is ever sent to the verifier.
4. **Recompute.** For a filled slot the prover supplies a recomputation certificate (next section) binding to the opened values. An empty slot needs none.
5. **Verify**, in order: (a) both certificates' AUTH_TAGs and `DEVICE` against the anchor log; (b) the supplied 1000 `bkt_digest` recompute each certificate's `cert_digest` (INWARD and OUTWARD); (c) the records recompute the two `bkt_digest`; (d) the hit header's `ID` is `(Outbound, y, s)`; for an empty slot, the neighbours' headers hash into adjacent records of bucket `y` (or its first or last record) with `SLOT` strictly below and above `s`; (e) input binding — the response's context chain (References) opens against certificates, each link earlier than the next, each `REFERENCE` resolving to the opened position; (f) the recomputation certificate verifies against `(H1_in, H2, H1_out)`, yielding U.

Input binding closes the fabricated-input cheat (a "request" containing the covert output would recompute with zero surprisal). For a single-shot pair the chain is one link; for multi-part exchanges it is the full reference chain, opened the same way.

## Recomputation certificate

A recomputation certificate attests, for one challenged pair: *"the response tokens whose ciphertext hashes to `H1_out`, decrypted under keys hashing to `H2`, carry at most U bits not explained by the declared computation D applied to the prompt tokens whose ciphertext hashes to `H1_in`."* All three recomputation options (prover recomputation, verifier recomputation, ZKP) implement this same interface; what differs is who is trusted for faithful execution.

### ZKP instantiation (per the infproof implementation)

![ZKP option: the workload path is unchanged (verifier — prover frontend — interlock — prover compute); at challenge time the prover compute generates the proof π, which the frontend forwards to the verifier alongside the interlock certificates. No additional hardware.](fig-zkp.png){ width=100% }

- **Public inputs:** U (in bits), `H1_in`, `H1_out`, `H2`, the model-weight commitment `R_W`, and the claim structure from which the verifier *compiles its own constraint system* — it never trusts prover-supplied constraints.
- **Hidden witness:** weights, prompt tokens, response tokens, logits, all intermediate activations (committed behind Merkle roots `R_W`, `R_p1`, `R_p2`).
- **Proven statement:** `SHA256(AES(tokens_in, key)) = H1_in`, `SHA256(AES(tokens_out, key)) = H1_out`, `SHA256(key) = H2`; the same committed tokens feed the embedding lookup and the hidden output selection (MaxClaim), so the bound applies to the *transmitted* tokens, not free-floating ones; logits = D(W, x) for the declared architecture; per-token probabilities follow the pinned hardware-noise model `Q_t(o_t) ∝ exp(−(v* − ℓ_{o_t})²/s_c)` with all rounding pushed upward, so `U_proved ≥ U_true`.
- **Why (H1, H2) suffice:** they are the only bridge needed between the interlock's world (hashes of wire bytes) and the circuit's world (token values). H1 values are leaves of interlock-committed packet hashes; H2 is the `KEY_COMMIT` committed inside the input packet at request time — before the response existed, so keys cannot be chosen retroactively to fit a covert payload.
- **Parameters (current implementation):** Ligero over the Goldilocks field with Reed–Solomon + BLAKE3 Merkle commitments — hash-based throughout, no trusted setup, post-quantum. Proof ≈ 150 MB, verification ≈ 13 min for a 32-layer 7B model; the token-binding constraints add ~10⁶ constraints (~0.01% of the proof).

### Prover-recomputation instantiation (Option 1, mediated by a recomputation interlock)

The prover's own hardware recomputes inside a verifier enclosure; a second, simpler interlock mediates all data crossing the enclosure boundary and emits the certificate.

![Prover recomputation option: the same workload track, plus a parallel recomputation track — the frontend stages the challenged pair through a second interlock to the recomputation compute inside the verifier enclosure.](fig-prover-recomp.png){ width=100% }

**Setup (before the workload phase):** the recomputation node enters the enclosure loaded only with pre-committed data (weights, execution engine). It must not be — or share state with — the node that ran the workload: a node that remembers the challenged response can replay any covert payload at probability 1 and launder it as "explained." If hardware is reused across challenge sessions, memory is wiped between them.

**Challenge-time ingress is committed.** The recomputation interlock feeds the enclosure exactly three things, folding every byte that crosses the boundary through the same traffic-commitment hierarchy as the production interlock (the **challenge-slice commitment**). The verifier later checks that commitment against the packets opened from the network certificates; a mismatch fails the challenge, and a failed challenge is charged as unexplained:
1. the input-packet ciphertext (the verifier checks the committed bytes against `H1_in`);
2. the cryptographic material (key, nonces; checked against `H2`). This is what keeps H2 load-bearing here: the node needs the key to decrypt the prompt and to compute per-position encrypted output units, but the key material enters *after* the response exists — unpinned, the staged blob could smuggle the answers in (e.g., contain the response itself alongside the true key). H2 was fixed in the input packet at request time, before the response existed, so staged material chosen retroactively to fit a covert payload cannot match the commitment — the smuggling challenge fails and is charged;
3. the challenged output ciphertext, one unit at a time, each revealed only after the node commits its prediction for that position.

The checks the earlier design ran at the interlock's ingress thus migrate to the verifier: the interlock attests what crossed the boundary; the verifier compares.

**Scoring runs in ciphertext space** — the interlock never decrypts. At each position the node commits a table of `(ciphertext_unit → probability)` entries; the interlock checks the table is a sub-distribution (`Σ q ≤ 1`, with the residual mass defined as uniform over unlisted unit values, so misses score ~32+ bits rather than ∞ and Q stays a valid distribution — without this check the node could commit probability ≈1 for everything); then it looks up the actual unit, records the surprisal, and reveals the unit. Predicting ciphertext units well requires the true key and the true computation, so the scoring itself needs no key check. A hardware-friendly variant restricts probabilities to dyadic values: the node commits integer (or quarter-bit) surprisals `s_j`, the interlock checks `Σ 2^(−s_j) ≤ 1` by shift-and-add, and U accumulates without any log circuit, costing the honest prover ≤1 bit/token. Optionally, tables have a fixed size every step (dummy entries at floor probability, randomized order) so the interlock learns nothing from distribution shape.

**Certificate:** the current instantiation **reuses the production certificate builder and format** unchanged: `m = (VERSION, DEVICE, BKT_START, BKT_NUM, NONCE, INWARD, OUTWARD/RECOMP, CHAIN)` with INWARD carrying the challenge-slice commitment (recomputed from the bytes that actually crossed the boundary — none trusted from the prover) and RECOMP carrying the INWARD slice's release decision in its MSB and the last dispatched recomputation result `(challenged ID ‖ Û)` in its low bits; `τ = HMAC_k(m)`. The device consequently keeps the production timeline machinery — buckets, sync packets, certificate tiling — rather than being stateless. Every field is prover-predictable, so the byte-audit and slot-bound cut-and-choose carry over. There is no duration field — a measured-time value has slack the prover cannot predict (the same covert-channel reasoning that removed drop counters); the verifier times the challenge on its own clock.

Both instantiations end at the same interface. The ZKP binds `(H1_in, H2, H1_out)` directly inside the circuit; Option 1 binds the challenge-time bytes via the slice commitment, which the verifier checks against the same triple opened from the network certificates — H2 still pins what may enter the enclosure after the response exists, checked by the verifier instead of the interlock.

**End-to-end chain:** wire bytes → log → certificate (fixed within 1 s of transmission) → H1/H2 → tokens → U. The verifier needs nothing but its anchor log, the opened log slices, and the recomputation certificate.

**Certificate-release audit (optional):** since every certificate field is prover-predictable, a prover worried about covert bits in AUTH_TAGs can release challenge-time tags via slot-bound cut-and-choose: the verifier binds one commitment per certificate slot *before* revealing its own τ′ — it must never act as an unrestricted HMAC oracle.

## Spec decisions

1. **One key commitment per pair.** `KEY_COMMIT` (`H2 = H(key material)`) covers both the request and its response, carried in the input packet (matching the paper's packet format). Per-direction keys would require a second commitment field.
2. **Hash alignment.** `pld_digest` (`H(PAYLOAD)`) must be the hash the ZKP circuit proves — SHA-256 — so the interlock's payload-hashing block is SHA-256. The log/certificate levels never enter the circuit and could differ, but everything stays SHA-256 for one gateware core.
3. **AES mode.** The cipher must allow position-addressable fixed-width token units (e.g., AES-CTR with fixed bytes-per-token serialization) so recomputation options can address individual token ciphertexts without decrypting the stream.

## Suggested parameters

`H` = SHA-256; MAC = HMAC-SHA-256 (pre-shared `k`); bucket = 1 ms; certificate period = 1 s; `ID` = 64-bit `NUM_SLOT` = 64; `S_max` = one Ethernet frame's DATA field minus the header (fixed by construction); challenge window = 30 days (prover-side log storage).
