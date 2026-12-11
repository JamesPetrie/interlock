# Stack challenges: what a slot is charged and how a payload is proven

Status: generated

A verifier challenges positions in the certified output. Each one is charged
in bits: how much the prover could have said through that slot beyond what
the verifier expected there. Part of the charge the verifier works out itself
from public header fields. The rest, the payload's part, comes from a
zero-knowledge proof made by VerInf, the ZK prover.

This document describes that side of `ilstack`: the charges and the opening
(`verifier.py`), the export of a challenged exchange (`export.py`), the hook
that runs a prover and a verify command (`zkp.py`), and the commands for
VerInf (`stack/deploy/verinf/`). It also lists what a proof does not
establish yet.

Terms are defined in [packets_draft.md](packets_draft.md#terms). The
protocol's challenge is in
[verification-protocol.md](../../docs/verification-protocol.md#challenge). The running
record of decisions and of the requests to the ZKP team is
[verinf_open_points.md](verinf_open_points.md); "point" numbers below refer
to it. What was measured is in
[stack_measurements.md](stack_measurements.md#proofs); what is not built yet,
in [stack_milestones.md](stack_milestones.md#not-built-yet).

## What a slot is charged

The verifier draws a bucket and a slot number in the output direction, every
slot with the same chance. Every slot is charged, the empty ones too: whether
a slot is filled is the prover's choice, so it says something either way.

| Part | Charges | Amount | Source |
|---|---|---|---|
| Type | the slot being filled or empty | empty: log2 1/(1 − q); filled: log2 1/q, with q the chance that a slot is filled (`--fill-chance`) | the verifier, from the opening |
| Reference | a filled slot's REFERENCE field | nothing when it is the predicted reference, the field's whole width (`REFERENCE_BITS`) otherwise | the verifier, from the opened header |
| Payload | what the packet's tokens say beyond the model's predictions | U | a proof |

`Verifier.charge` gives the first two parts, `Verifier.predict` what they are
measured against.

| Choice | Reason | Cost or assumption |
|---|---|---|
| The draw is on slots, not on payload bytes. | A packet says something by its slot, its reference and where it ends, not only by its payload. A draw on bytes looks at a short packet less often and never at one with an empty payload; a draw on slots hits every packet equally often. The bound on unseen traffic is the same either way, since it counts every slot as full. | Most draws hit empty slots. Those are cheap: no proof. |
| The slot number is drawn, not a place in the bucket's list of packets. | A charge belongs to a slot and to what was predicted for it. A place in the list does not name an empty slot. | An empty slot needs an opening of its own (below). |
| One fill chance for every slot, and no predicted reference, so every filled slot pays the reference field's whole width. | This is what a slot costs when no schedule names it. | The value of `--fill-chance` is a placeholder. It has to become very small once a schedule exists: a slot the schedule leaves empty must be empty nearly always. |
| No charge in the input direction. | The bound is on what leaves the compute side: egress slots are what is charged. | `Verifier.charge` returns nothing for an inbound slot. |
| Without `--zkp-verify` no proof is asked for, and a filled slot is reported without its payload part. | A run that checks the log against the certificates needs no prover command. | Such a run leaves the proof out of what a filled slot has to pass ([A challenge that does not pass](#a-challenge-that-does-not-pass)). |

`PLD_LEN`, a packet's length, is a public header field that nothing charges.
See [Where a response stops](#where-a-response-stops).

### A challenge that does not pass

**Rule: a challenge passes when its opening verifies and, for a filled slot,
its proof is accepted. It is then charged what it showed: type, reference
and the proven U. In every other challenge, each part is charged as shown
where a verified opening shows it, and the most it can carry where nothing
does. The run goes on.**

| The challenge | Type and header | Payload |
|---|---|---|
| passes | as the opening shows them: type and reference | the proven U; nothing for an empty slot |
| has an opening that verifies, a filled slot and no accepted proof | as the opening shows them: type and reference | the most |
| has no opening that verifies | the most | the most |

Whatever crossed in the slot is one definite packet, and stating it verbatim
is always an opening: the verifier assumes some valid opening exists that
costs at most this, and that even a prover who can reveal nothing has no
worse one. It does not need the prover to still hold it.

| Part | The most it can carry (`Verifier.worst_case`; the payload's alone: `Verifier.worst_payload`) |
|---|---|
| Type | the larger of the two type charges: the verifier does not learn whether the slot was filled |
| Header | every field the challenge does not fix, at its full width (`UNOPENED_HEADER_BITS`). The challenge names the position (DIR, BUCKET, SLOT); the length, the type, REFERENCE, KEY_COMMIT and the unused bytes are unseen. This takes the place of the reference part. |
| Payload | every unit (`TOKEN_UNIT`) of the largest payload a slot holds (`S_MAX`), each at the floor probability of a unit value (`UNIT_FLOOR`) |

`ilstack verify` tells four ways of not passing apart. Each one's line ends
with its charge.

| Printed | When | Counted as |
|---|---|---|
| `NO CERTIFICATE` | the verifier holds no certificate of the stream for the position's bucket ([verifier_draft.md](verifier_draft.md#anchors-where-a-stream-starts-and-ends)). The frontend is not asked. | no certificate; the exit status stays |
| `NOT OPENED` | the frontend answers that it does not open the slot ([below](#a-slot-the-prover-does-not-open)) | not opened; the exit status stays |
| `NOT PROVEN` | the opening verifies, the slot is filled, and the reply holds no proof, or not the second one a later packet needs. When the prover command failed, the reply says so. | not proven; the exit status stays |
| `FAILED` | something the prover gave does not check: the opening, the packet lists, or a proof that is rejected or arrives short. Also no reply: an HTTP error, or none in time. | a failed check: the exit status is 1 |

In the input direction nothing is charged, and the line says only how the
challenge ended.

A proof is accepted only when the verify command says so. Any other end of
the command rejects it: a status that is not an accept, and a command that
could not be started, was ended from outside or ran out of time. The
challenge is then `FAILED`, like any with a rejected proof.

| Choice | Reason | Cost or assumption |
|---|---|---|
| Any end of the verify command but an accept rejects the proof. | A verifier cannot tell a proof that fails the check from one the check cannot handle. Charging nothing for the second would make such a proof the cheapest answer to a challenge. | The prover is assumed to keep its proofs within what the verify command can handle. The limits (a proof's size, the time and memory its check takes) still have to be made realistic and published. A failure of the verifier's own command or queue is charged to the prover too. |
| A slot that opens and comes without an accepted proof pays the most for its payload, and for nothing else. | Its header is seen and checked, so the opening's own type and reference stand. Its payload is not: left at nothing, declining the proof would be the cheapest answer to every challenge. A prover may well prefer this price to the cost of making a proof. | The payload's most is that of a full packet, the only length a response packet has for now ([Where a response stops](#where-a-response-stops)). |
| A reply without a proof is an answer, not a failure. | The prover cannot always prove: the prover command can fail, and an exchange above the bound's range cannot be proven at all ([What is assumed of the prover today](#what-is-assumed-of-the-prover-today)). The protocol does not prescribe what the prover answers; it charges every answer. | A prover may decline any proof, at this price. |
| What is given and does not check also fails the run. | A wrong opening, packet list or proof is a false statement, not a missing one. Whoever cannot open or prove says so. | The charge is the same as for saying so: the exit status adds nothing to the bound. It tells the operator that what the prover states does not hold. A proof that cannot be fetched, or a packet list whose certificates cannot be, is charged as if nothing had opened. |
| The floor is over every value a unit can take, not over tokens. | Whether a unit is a token is the prover's claim: its predictions may give a probability to any message. A floor over tokens only would sit above uniform, and a prover could then send other values, decline to open and pay less than it sent. A floor over every value cannot be above uniform, so a unit never costs less than its width. | Today the floor is uniform over a unit's values. VerInf's measure has none of its own: a token past its range cannot be proven at all ([What is assumed of the prover today](#what-is-assumed-of-the-prover-today)). A floor set above uniform is refused. |
| Without a verified opening the header's free fields count in full. | A header that is not shown is unseen. Left out of the charge, KEY_COMMIT alone would carry its whole width for free. | |
| A full packet is assumed. | Nothing shows the length of what was not opened. | |
| Nothing but the slot's own charge depends on its opening. | Each check of a challenge supports only that slot's charge: the certificate shows what crossed, the chain of references ties it to its inputs, the proof gives U. | Has to stay true for every check added later. |

The prover cannot aim at this: traffic is sent before the verifier draws. A
slot it could open and prove for less it opens and proves; by doing
otherwise it gains nothing in bits, since each part is then charged the
largest any opening or proof could give it.

### A slot the prover does not open

The frontend answers that it does not open a slot (`NotOpened`) in place of
an opening, to a plain challenge and to one with a proof alike, when:

- no certificate covers the bucket;
- its log does not reproduce the commitment of the certificate that covers
  it;
- a packet that the opening or a proof's packet lists need does not open:
  it is not in the log, or its own bucket does not open.

The answer carries a reason for the operator. The charge does not depend on
it, and no proof is asked for. The frontend counts the answers it gave
(`not_opened` in its figures).

| Choice | Reason | Cost or assumption |
|---|---|---|
| "Not opened" is an answer, not a failure. | The prover cannot always open: the interlock can drop the last packets of a late bucket without a sign, and the log then does not reproduce the certificate ([packet_scheduling.md](packet_scheduling.md#how-a-loss-is-noticed-and-reissued)). And the protocol does not prescribe what the prover answers; it charges every answer. | The answer is open to any prover for any slot, so its charge must never be below what an opening could have cost. |
| An unopened inbound slot is reported and not charged. | No charge in the input direction. An inbound packet matters as the input of an outbound one: an outbound slot whose inputs cannot be opened is itself not opened. | |

## The opening

For a challenged position the prover opens, from its log (`build_opening`):

- the certificate covering the bucket, that direction's bucket digests over
  the certificate's interval, and the bucket's records (a payload length and
  a packet digest per packet);
- **a filled slot:** the packet's header and payload digest, and the same
  for the packet it references;
- **an empty slot:** the header and payload digest of the records next to
  it, the last one below the slot and the first one above. One of them where
  the slot is before the first or after the last record, none in a bucket
  without records.

An opening carries headers and digests, never a payload.

A position the prover does not open is answered so and charged
([A slot the prover does not open](#a-slot-the-prover-does-not-open)).

The verifier checks (`Verifier.check`), in order:

1. the certificate's tag and device, and that it is the stream's own
   certificate for the bucket
   ([verifier_draft.md](verifier_draft.md#anchors-where-a-stream-starts-and-ends));
2. the bucket digests give the certificate's commitment for that direction;
3. the records give the bucket's digest;
4. a filled slot: the header carries the drawn direction, bucket and slot,
   and hashes with the payload digest to its record;
5. an empty slot: the neighbours hash to adjacent records of this bucket and
   carry slots below and above the drawn one;
6. the referenced packet opens the same way, under the stream's certificate
   for its own bucket, sits where the REFERENCE says,
   and comes before the packet (`packet.reference_ok`): an earlier position
   in the same direction, an earlier bucket in the other. A referenced
   request carries a KEY_COMMIT.

`ilstack verify` adds one check of its own: the opening is for the position
it drew.

| Choice | Reason | Cost or assumption |
|---|---|---|
| An empty slot is shown by its neighbours' headers. | The certificate has one record per accepted packet and none for an empty slot. The interlock accepts slots in rising order only, so two adjacent records with slots below and above the drawn one leave no room for a packet in it. No change to the certificate. | Two more headers are opened. Rests on the interlock's rising-slot rule. |
| An empty bucket opens nothing. | The certificate commits a digest for every bucket of its interval. An empty bucket's digest is the hash of an empty record list, which the verifier computes itself. | None. |

## What a proof says

A proof is made for one exchange: a request, and a response from its first
token. It is checked against three values the verifier holds from the
certificates, and it gives one number.

| Value | Is |
|---|---|
| `H1_in` | the hash of the request's ciphertext |
| `H1_out` | the hash of the response's ciphertext |
| `H2` | the key commitment, the request's KEY_COMMIT |
| U | the proof's result, in bits: what the response's tokens cost under the model's predictions. The proof stops the prover from understating it. |

In words, an accepted proof says: the prover knows a key and tokens such
that the key gives the commitment `H2`; under it the request's tokens
encrypt to the request's ciphertext and the response's tokens to the
response's ciphertext; and a model run on the request's tokens followed by
the response's gives predictions under which the response's tokens cost at
most U. The key and the response's tokens stay hidden; the request's tokens
do not yet.

U is in VerInf's own measure, which is not the softmax surprisal: a token is
charged by how far its logit lies from the top token's, so a top token pays
only for close calls. A close call is another token whose logit lies within
the measure's tolerance of the top one: the choice between them is charged,
a whole bit at an exact tie. The tolerance is VerInf's allowance for the
difference between the proof's integer arithmetic and an engine's floats.
Every token also pays a small fixed amount, because the proof rounds its
bound upward at each step. The two measures differ widely on the same
response (see [stack_measurements.md](stack_measurements.md#proofs)).

A response whose tokens were drawn at random is charged for the draw. The
measure allows for the noise of the computation and for nothing wider, and a
drawn token is seldom the top one. The prover is free to draw; what it draws
is unexplained to the verifier and is paid for, and the charge has no ceiling,
so it can pass that of a packet without a proof. Randomness a workload needs
would have to come from a pseudo-random generator that the proof recomputes,
which the proof does not do today: it knows only the top token. The stack's
engine therefore decodes greedily unless told otherwise (`--temperature`).

**Rule: a proof is its input commitments, U, and the check that it verifies
on them.** A proof from which U cannot be read is rejected, like one that
does not verify.

What a proof does not say yet is listed under
[What is assumed of the prover today](#what-is-assumed-of-the-prover-today).

## A challenge with a proof

`ilstack verify --zkp-verify` asks for a proof of every filled slot it
draws. The frontend needs `--prover-cmd` for it.

| Step | Who | Does |
|---|---|---|
| 1 | verifier | sends the position, a bucket and a slot, to `/verifier/challenge`. Nothing else. |
| 2 | frontend | builds the opening. An empty slot is answered at once with the opening alone, and so is a position that does not open, with that answer alone. |
| 3 | frontend | for a filled slot: queues the proof and answers with an ID the verifier polls. |
| 4 | frontend | exports the exchange: follows the REFERENCEs from the challenged packet back to the root, which gives the response's packets up to the challenged one and the request's packets. Writes one entry per proof. |
| 5 | frontend | runs the prover command on each entry. |
| 6 | frontend | the reply: the opening, the two packet lists (each packet with its opening and its ciphertext) and the proofs' sizes; or the opening and an error; or, when a packet of the lists does not open, that the slot is not opened, and nothing else. The proofs are separate downloads. |
| 7 | verifier | checks the opening, then the lists (`Verifier.check_chain`), and works out `H1_in`, `H1_out` and `H2` itself from them. |
| 8 | verifier | runs the verify command on each proof with those values. U becomes the payload's part of the slot's charge. |

When the prover command fails, the reply says that it failed and never what
it printed. A filled slot without an accepted proof does not pass
([A challenge that does not pass](#a-challenge-that-does-not-pass)).

### The packet lists

The proof takes each direction's ciphertext as one stream from its first
byte. The certificate commits to one digest per packet. To connect the two,
the verifier gets the ciphertext of the challenged packet's chain and does
the hashing itself:

- every packet in the lists opens like the challenged one, under the
  stream's certificate for its bucket, and its ciphertext hashes to the
  opened payload digest;
- the verifier follows the REFERENCEs itself, from the challenged packet
  back to a request packet that references itself. Nothing may be missing,
  added or out of order, so the lists are fixed by the challenged packet and
  not picked by the prover;
- every request packet carries the same KEY_COMMIT;
- the joined ciphertext of each list is hashed into `H1_in` and `H1_out`.

What follows the challenged packet in its response is not part of the chain.

| Choice | Reason | Cost or assumption |
|---|---|---|
| The chain's ciphertext goes to the verifier. | The proof binds tokens to a whole stream's ciphertext and leaves hashing to the verifier; the certificate holds per-packet digests. | The verifier sees ciphertext, which the protocol text rules out for the ZKP option. It ends when the proof hashes the payloads itself (point 15). |
| The verifier derives the proof's values from its own checks. | A value taken from the prover's reply would bind the proof to nothing. | None. |

### The two commands

`ilstack` does not know what a proof is. Each side runs a command: the
prover command (`--prover-cmd`) gets one exported entry and writes a proof;
the verify command (`--zkp-verify`) gets a proof and the verifier's values
and prints U. When a proof counts is the rule under
[What a proof says](#what-a-proof-says). How the commands are called and
what they exchange is in the [README](../README.md#zkp-compatibility)
and in `ilstack/zkp.py`.

| Choice | Reason | Cost or assumption |
|---|---|---|
| Two commands, not a library call. | VerInf needs a GPU, its own environment and its own repository, and it is still changing. Tests run with stand-in commands. | The interface is files and an exit status. |
| The frontend's hook runs a set number of prover commands at once (`Prover`, `--prover-workers`): one unless told otherwise. | A proof takes minutes and a GPU. | A limited number of challenges may wait (`backlog`); beyond that the verifier is told to come back. Only the latest finished replies are kept with their proofs (`keep`), since proofs are large. One run may take `--prover-timeout`. |

### The export

`ilstack export` (and the hook, through the same code) writes one JSON entry
per proof: the challenged position, which of a later packet's two proofs it
is for ([A later packet of a response](#a-later-packet-of-a-response)), the
packets it covers, each stream's tokens and ciphertext, the pair's key
material, and the three values the proof is checked against. The fields are
listed in `ilstack/export.py`.

The export is a command on the prover's side and never an endpoint, because
it reads the log, pair keys included.

A chain that cannot be exported is refused with the reason, never cut to
fit.

### The commands for VerInf

In `stack/deploy/verinf/`, outside the `ilstack` package:

| File | Does |
|---|---|
| `zkp-prove.py` | The prover command. Checks that the entry's parts agree, turns it into the arguments of VerInf's challenge driver, submits one GPU job (`zkp-prove.sbatch`), waits for it, and delivers the proof whole or not at all. Each call works in a private directory. If the command is killed, the job is cancelled. Several calls may run at once, one job each. |
| `zkp-prove.sbatch` | The job: VerInf's driver on one GPU. The proof is written on the node's local disk and copied out when the driver accepts it. |
| `ilk_crypto.py` | The key module VerInf's driver imports. It holds no master secret and derives nothing: it hands the driver the entry's key material. The driver's nonce argument, from which VerInf's own key module derives a key, is given a fixed value and read by nothing; it is no part of the proof. |
| `zkp-verify.py` | The verify command. |
| `zkp-verify-job.sh` | The verify command in a CPU job of its own: it submits `zkp-verify.py` on the two files, waits for it, and hands on its output and exit status. If the command is stopped, the job is cancelled. A job that ends without the command's verdict is a rejection, with a line that says why. Several calls may run at once, one job each. |

The verify command accepts only when all of these hold:

- the ciphertexts the proof is bound to hash to `H1_in` and `H1_out`;
- the key commitment the proof is bound to is `H2`;
- the positions U sums over are exactly the response's, each once;
- VerInf's `verify_proof` accepts the proof.

It reads U from the proof it checked, never from anything the prover
printed: U is the one value the proof reveals, divided by its scale. It
reads these values from the proof's layout, and a proof laid out differently
is rejected. When it cannot make the check at all (`verify_proof` missing or
ended by a signal, a file it cannot read), it rejects too, and says why.

VerInf runs from a branch of its own (`vcf-integration` on our fork), kept to
the smallest set of changes on upstream (point 5).

## Where the proof is made

| Choice | Reason | Cost or assumption |
|---|---|---|
| On the frontend's side of the interlock, by a prover that works from the frontend's log; not on the compute node. The proof does not pass the interlock, in this stack or in a deployment. | A proof made on the compute side would have to leave through the interlock, as output traffic that no computation explains. The frontend already holds the log, with each pair's key material. A proof needs no certificate of its own: the verifier does not trust it, it verifies it, against values it works out itself from packets opened under certificates. | A GPU and the model's weights are needed on the frontend's side as well. The protocol text's ZKP figure has the compute node generate the proof. |
| One GPU job per proof, submitted and waited for by the prover command. | Nothing has to stay running between challenges. Several calls of the command can run at once, one job each; the frontend's hook starts as many at once as it is set to ([The two commands](#the-two-commands)). | Each job loads the model again. The entry's copy for the job sits on the cluster's shared home while the job runs, in a directory only its owner can read. |

## Keys

- A proof is tied to the key commitment, so the prover needs the key
  material of the challenged exchange and nothing else: no master secret.
  The export takes it from the log, where it is kept under its KEY_COMMIT
  ([packets_draft.md](packets_draft.md#pair-keys)), and checks that it
  hashes to the request's KEY_COMMIT.
- An entry is written for its owner only and removed when the prover command
  returns. The job's copy is removed when the driver is done.
- VerInf's key check on our branch proves the stack's commitment, the
  SHA-256 of the whole key material (point 3).
- A verifier never sees key material. It sees the chain's ciphertext and the
  commitment.

## A later packet of a response

Only the challenged packet is charged. Everything before it in its chain is
context, earlier packets of the same response included.

A proof covers a response from its first token and charges every token it
covers. So:

- **the first packet of a response:** one proof, over the request and that
  packet;
- **a later packet:** two proofs with the same request, one over the
  response up to and including the challenged packet (`challenged`) and one
  over the response before it (`before`). The packet's U is the first less
  the second (`zkp.difference`), and never below zero.

| | |
|---|---|
| Assumption | **The second proof's U is not overstated.** A proof stops the prover from understating U; overstating normally only costs the prover. In a subtraction it lowers the charge. `ilstack verify` labels such a U as resting on this assumption. **TODO, must be fixed.** |
| Fix | One proof that charges only the challenged packet's positions, with the earlier packets as context (point 11). |
| Why not one proof over the response up to the packet | Its U counts the earlier packets again for every later one. An average per byte undercounts when the content sits in the last packet. |
| Why not the whole response as the unit | The verifier cannot tell which packets continue a response: a header points back, never forward. The prover would name the continuation, and could leave out the tail or keep a second continuation without a charge. |
| When it arises | Only when a response has more than one packet. With the default `--max-new-tokens` a response fits one packet. |

## Where a response stops

Where a response ends says something. Today that is open in two places: the
proof has no charge for the end, and a packet's length is a public header
field (`PLD_LEN`) that nothing charges.

**Target.** The end is charged inside the proof like a token: the model
gives the end a probability at every position, and a packet that goes on
after an end pays for going on. A pass-or-fail check ("ends with the ending
token, or is full") is not enough: it would pass a packet that continued
after an end. This is a request to the ZKP team (point 10).

**Until then: full response packets** (`--packet-tokens`).

| Choice | Reason | Cost or assumption |
|---|---|---|
| Every response packet carries the same number of tokens. The engine goes on past the ending token to the end of that token's packet. | A packet's length then says nothing. The tokens after the end are charged by the proof like any others. | Up to a packet of tokens generated that nobody reads. `--max-new-tokens` has to be a whole number of packets. What the tokens after an end cost in U is not proven yet, only estimated ([stack_measurements.md](stack_measurements.md#proofs)). |
| Requests keep their free length. | Nothing is charged in the input direction. | None. |
| The interlock drops an outbound packet of any other length. | No packet of another length leaves, challenged or not, so the verifier needs no charge on the length. | A gateware rule. It exists on a branch (`feature/outbound-fixed-length`) and is not on the board. |
| The frontend cuts what the caller gets at the first ending token. Nothing is cut before the interlock. | The certified payload is exactly what compute produced; the cut happens after it is logged. | None. |
| Whether another packet follows is not signalled. | It is a slot filled or left empty, which the type charge covers. | None. |

`--packet-tokens` is off by default, and the board runs without the length
rule. Until both are on, a response packet's length is an uncharged channel.

## What is assumed of the prover today

Each line is something an accepted proof does not establish yet. Until it
does, an honest prover is assumed there.

| Assumed | Why it is open | Closed by |
|---|---|---|
| The model is the agreed one. | The verify command takes the weight commitment and the statement digest from the proof itself. `--model-hash` is handed to it and not checked: nothing in the proof corresponds to it. A passing run shows that the computation matches the packets, not that it ran on the agreed model. | An enrolled weight commitment the verifier holds (points 8, 9). |
| The request's tokens are what the model ran on. | On the model used, the input embedding is outside the weight commitment. | Point 7. |
| U was computed with the right scoring tables. | The tables travel with the proof and the verifier takes them as they come. One of them follows each run's data, and the driver has no argument to fix it. | Tables as public parameters committed in advance (point 9). |
| The computation has the public structure. | The statement digest would check it, but it also covers U's sum and the run-dependent table, so the verifier cannot compute it from its own copy. | U as a checked output outside the digest, and fixed tables (point 9). |
| The second proof's U is not overstated. | [A later packet of a response](#a-later-packet-of-a-response). | Point 11. |
| A response's end carries nothing. | [Where a response stops](#where-a-response-stops). | Point 10, or the length rule on the board with `--packet-tokens`. |
| Every packet of a request carries the same KEY_COMMIT. | No interlock rule; checked on a challenged packet's chain only ([packets_draft.md](packets_draft.md#messages-and-exchanges)). | An interlock rule, or the paper's key-commitment packet. |
| The proof's soundness level is enough. | The number of opened columns (`ZKP_T_QUERIES`) is a test setting. | Point 13. |
| An honest exchange stays inside the bound's range. | The scale (`ZKP_S_B`) and the range are our pick. An exchange above the range cannot be proven, and a challenge on it is charged the worst case, like any without a proof; a cheaper "out of range" would answer any challenge. | Settings fixed by the ZKP team so that an honest exchange practically never exceeds them (point 6). |

Two more limits of the current proof:

- **The request's tokens are shown to the verifier** (point 12).
- **Weight hiding is not secured** in VerInf's current code (point 16). A
  proof should not go to a party that must not learn the weights.

## Differences from the protocol text and the paper

| Protocol text | Here | Until |
|---|---|---|
| Under the ZKP option no ciphertext is sent to the verifier. | The chain's ciphertext is sent. | The proof hashes payloads itself (point 15). |
| The prompt's tokens are part of the hidden witness. | The request's tokens are shown. | Point 12. |
| The model commitment `R_W` is a public input of the proof. | Not checked. | Points 8, 9. |
| The compute node generates the proof (the ZKP figure). | A GPU job on the frontend's side. | The figure is redrawn. |
| The charges are not stated. | Type and reference as above. | The protocol text takes them up. |
| The challenge has a Recompute step. | `verifier.py` does not implement it; the proof stands in its place. | |

The differences from the paper that do not concern proofs (key commitment,
cipher, hashes, bucket number) are in
[packets_draft.md](packets_draft.md#differences-from-the-protocol-text-and-the-paper).
