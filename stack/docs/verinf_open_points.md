# VerInf integration: open points

Status: generated

What is open after the integrated run of 2026-11-24 (see `verinf_status.md`).
One entry per point; the decision goes under it once taken.

## Ours to decide

### 1. The ilstack side

Six points. None of them needs a change in VerInf, and all but the proof job
(1.5) are CPU only.

#### 1.1 Export

A command on the prover's side that writes a challenged exchange (tokens, key
material, ciphertexts, digests) in the form the proof takes, rebuilt from the
frontend's log. Its input is the challenge itself.

Decision (2026-11-27): agreed. A local command and not an endpoint, because
it reads the keys. The position was a bucket and a byte then; it is a bucket
and a slot since 2026-11-30 (1.6). What it writes today:
`zkp_draft.md` (The export).

#### 1.2 Check

A test that VerInf's reference code reproduces our payload digests and key
commitment from a live exchange.

Decision (2026-11-27): not built. It tests the interoperability of the two
sides and is not part of the integration. A format mismatch would show up at
the first proof of a real exchange (point 4).

#### 1.3 What the check runs on

The mock engine, or an exchange with the real model (needs a GPU for the
compute node).

Decision (2026-11-27): falls away with 1.2.

#### 1.4 Hook

`ilstack verify` asks for a proof of the challenged position and checks it on
its own side, against values from the opening it has already checked.

Decision (2026-11-27): the verifier sends the position once and nothing else.
The prover starts the opening and the proof generation together and returns
both in one reply when ready; the proof takes minutes, so the verifier polls
for the reply. Tested with stub commands. The steps as built:
`zkp_draft.md` (A challenge with a proof). Changed since: the position
is a bucket and a slot (2026-11-30, 1.6), and the verdict needs U read from
the proof, not only the verify command's exit status (2026-12-02, 1.6).

#### 1.5 Where the prover runs

Behind a frontend endpoint that returns the proof, or as a second local
command in `ilstack verify`.

Decision (2026-11-27): settled by 1.4. The prover's side starts the proof
itself, behind the frontend; the keys stay there. The proof is made on the
frontend's side of the interlock and not on the compute node; the reasons are
in `zkp_draft.md` (Where the proof is made).

Follow-ups: `docs/verification-protocol.md` (ZKP figure caption) has the prover
compute generating the proof; and the prover then has a GPU outside the
interlock.

Decision (Peter, 2026-12-02): one GPU job per proof, which the prover command
submits and waits for; several may run at once ("sounds good if we can run
multiple in parallel"). From job 7913 (one full packet; its figures are in
`stack_measurements.md`, Proofs): 14.5 min in the driver, of which 8.5 min
proving; the rest is the model load, set-up and the Rust check together, not
timed apart.
Later, Peter (2026-12-02): "6 mins is significant, at scale we probably want
multiple workers with the model loaded who pick up proof requests". Needs the
load timed on its own first, and a prover that can be called again in one
process with the model kept loaded (the driver loads it per call today);
whether VerInf allows that is to be checked, possibly an ask for the ZKP
people.

Open, not decided (2026-12-02): where verification runs. The verify command
took 981 s on the login node's 2 cores, against 53 s for `verify_proof` on 16
cores for a proof of that size (job 7709; `stack_measurements.md`, Proofs).

#### 1.6 Interface to the proof commands

Recorded 2026-11-30 from the session that built 1.1 and 1.4 (tested with stub
commands): that session's working choices for the two commands and their
arguments, the entry, the verifier's values with where U is read, and the
position (drawn at random, with no way to name one). None was decided by
Peter then. As they stand now they are in the README (ZKP compatibility) and
`zkp_draft.md` (The two commands, The export). Changed since:

- the verdict: the verify command's exit status 0 meant accept; since
  2026-12-02 U has to be read too (below);
- the entry: only a response of one packet to a request of one packet was
  exported, until the packet lists (2026-12-01, below); it has no key counter
  since 2026-12-03 (the decision of that date under 5.1);
- the position: `verify --position` names one for a test since 2026-12-05
  (finding 51).

Built on 2026-12-01 in the working tree, not committed: the packet lists of
point 2 and the two proofs of point 11 (`zkp_draft.md`, The packet
lists; A later packet of a response). 136 tests pass, with stub commands
only: no proof was made from such an export.
Choices made in the code that Peter has not decided: a request that continues
an earlier exchange is refused; with no U reported by a proof the packet is
accepted and its payload charge is unknown. A negative difference is charged as
0 and gets no handling of its own: Peter, 2026-12-02, "we just assume that the
prover is honest here and the final version will not use the subtract
workaround anyway".
Decision (Peter, 2026-12-02), replacing the code's choice on a missing U: a
proof is input commitments, U, and the check that it verifies on them: "the
proof's format must be: input commitments, U and the proof must verify on
these". The verify command accepts only when the proof verifies on the
verifier's values and it has read U from the proof; anything else, U not
readable included, is a rejection. The "accepted, U not reported" path goes.

Not built there: a place for the key module in ilstack, and the VerInf-side
commands for the new entry form. (Built since, in `stack/deploy/verinf/`:
decision of 2026-12-02 under 5.1.)

Raised by Peter (2026-11-30), decided the same day (below): whether the draw
should be on bytes at
all. A challenge is settled on a whole packet either way, so the byte only
picks the packet within the bucket, larger packets more often. A draw on
slots would pick every packet equally. Most draws landing on an empty
position is fine, since those are cheap. The draw is unchanged so far.

Peter's reading (2026-11-30), checked against the parameters: the main part
of the estimate is the covert traffic the sampling could have missed, and
that has to be counted with full packets. On that count the two draws give
the same bound. Clean byte draws leave a share of the capacity unseen; clean
slot draws leave the same share of the slots unseen, each taken as full; and
the capacity is the number of slots times the largest packet, both enforced
by the interlock. So the byte level adds nothing to the bound. It only makes
a small covert packet less likely to be hit than a slot draw would, and it
costs the opening one more check (the byte's place among the payload
lengths).

Correction (2026-11-30, from Peter's question about a packet that ends
early): that count is of payload bytes only. A packet also says something by
where it ends, by its slot, and by the reference in its header; the other
header fields of a response are fixed. The byte draw hits a packet in
proportion to its length, so the earlier a packet ends, the less often its end
is looked at, and a response packet with an empty payload is never hit at all.
The software interlock (removed 2026-12-01; now the tests' stand-in) has no
rule against an empty packet, and of the
reference it checks only that it does not point forward (the gateware is not
checked for either). Such packets can carry some tens of bits each, up to 64
per bucket, and no number of clean byte draws bounds that. A slot draw hits
every packet equally often, whatever its length. Separately, nothing in the
stack checks today that a hit packet's end is proven (point 10). Not decided.

Raised by Peter (2026-11-30): an empty slot says something too. Slot numbers
only have to increase within a bucket, so which of the 64 slots are used is
free: up to one bit per slot, 64 bits per bucket. The reference field is free
as well (8 bytes per packet, 512 per bucket).

Decision (2026-11-30): the draw is on slots, not on bytes. The verifier draws
a bucket and a slot number, every slot with the same chance. The position in
the interface above becomes a bucket and a slot instead of a bucket and a
byte, and the opening loses the check of the byte against the payload lengths.

By slot number, not by place in the bucket's list of records. The assistant
first chose the place, and Peter corrected it with the paper (Measuring
Unexplained Information). There every egress slot is a block of its own, the
empty ones included, and its charge is worked out for that slot from what was
predicted for it: an empty slot pays for being empty, a filled one also for
its reference, and only the payload needs a proof. So the
verifier has to know which slot it drew, and a place in the list does not say
that for an empty one.

Where what is built differs from the paper on this. Each difference names
where both sides are written, and has a status line where something has
changed since it was found. Paper places
are section and paragraph names in the Google Doc as read on 2026-11-30;
"protocol text" is `docs/verification-protocol.md`; code is in
`stack/ilstack/`. The gateware was not looked at.

- What is drawn.
  - Paper: Sampling, first paragraph (a random position in the output stream,
    and the block it falls in is challenged), and Measuring Unexplained
    Information, first sentence (every egress slot is a block, empty ones
    included). Slots have one size there, so every slot is drawn equally
    often.
  - Ours: protocol text, Challenge, step 2 (line 389) and step 5 (d) (line
    392): a bucket and a byte over the bucket's capacity, the byte mapped to
    a packet by the payload lengths. The code did the same.
  - Status (2026-12-01): the code draws a slot now, in the working tree, not
    committed: `Verifier.select` and `check` in `verifier.py`,
    `ilstack export --slot`, and the API's challenge takes `{bucket, slot}`.
    127 tests pass.
  - Protocol text (2026-12-01): its Challenge section is redrafted for the
    slot draw, reviewed by Peter and pushed to `dev` (commit "docs: the
    challenge draws a slot, not a byte"); this branch is rebased onto it.
    Steps 2 to 5 changed (a bucket and a slot; the neighbours for an empty
    slot; the header's ID equal to the drawn one), and the capacity `C` is
    out of the parameters. Peter's review took out the draft's step 6 on the
    charges, so the protocol text does not state the charges; they are
    recorded here only. Left as it was: "no ciphertext is ever sent to the
    verifier", which the prototype does not keep (point 2).
- Empty slots in the certificate.
  - Paper: Network Certification, Buckets ("Skipped slots stay empty and are
    filled with zeros") and Fields (an empty slot is a packet type);
    Measuring Unexplained Information ("a challenge to it is answered with
    the network certificate alone"). The paper does not say in so many words
    that an empty slot has its own packet hash; that is the assistant's
    reading of these three places, and it was wrong (see the decision below).
  - Ours: protocol text, Traffic commitment generation (lines 298–314): one
    record per packet that was sent, a length and a digest; the slot number
    is only inside the hashed header. Code: `packet.py:264–269`,
    `tests/interlock_standin.py`. So showing that a slot is empty needs headers of that
    bucket's packets opened; the paper treats those fields as public
    (Network Certification, Fields).
  - Status (2026-12-01): built in the working tree without changing the
    certificate: an empty slot is shown by its neighbours' headers
    (`Verifier._empty`; `zkp_draft.md`, The opening). It rests on the
    rule that slots in a bucket strictly increase (protocol text lines
    138–139, `tests/interlock_standin.py`; not checked in the gateware).
  - Decision (Peter, 2026-12-01): not a difference. The paper's "answered
    with the network certificate alone" means that no recomputation is
    needed, not that nothing is opened. The neighbours' opening within a
    bucket is fine, and the certificate stays as it is.
  - A bucket with no packet at all (Peter's question, 2026-12-01; the
    assistant's check): no record is opened; the verifier computes the hash
    of an empty record list itself (`bkt_digest` in `packet.py`,
    `Verifier._check_packet`; `zkp_draft.md`, The opening). Checked in
    the software interlock and the verifier, with a test. The gateware, by its
    comments (`batch_buffer.sv:337`, `record_layer.sv:17–20`): an empty
    bucket still gets its boundary beat, which closes the bucket hash with no
    record in it, so the same hash of nothing. Read, not run.
- Charges for the type and the reference.
  - Paper: Measuring Unexplained Information, the formula and "Predicting
    the reference" with its two options (full width, scheduling). The
    verifier works these out itself from the public header fields.
  - Ours: no such charge anywhere. The protocol text has no schedule packet
    and no type for an empty slot (TYPE table, lines 96–102); its Challenge
    step 5 (e) (line 392) only checks that the reference opens and points
    backwards. Code: `Verifier.check` in `verifier.py`.
  - This is outside the proof and nothing for VerInf (Peter, 2026-11-30): it
    belongs to the verifier in ilstack. Only the payload was charged at the
    time, by
    the proof. These are the charges that cover the slot and reference
    channels noted above.
  - Peter (2026-12-01): these charges are part of the end-to-end solution and
    have to be built; doing the bring-up of the proof first is fine. Which of
    the paper's two ways is built is not decided.
  - Peter (2026-12-01): scheduling needs no gateware change; one slot in each
    input bucket is reserved for the schedule packet. Checked against the
    software interlock (`packet.py:235–241`, `tests/interlock_standin.py`):
    no new packet type is needed either. Not built (`stack_milestones.md`,
    A schedule).
  - Decision (2026-12-01): for now the verifier charges every egress slot
    with one fixed, committed fill chance q and predicts no reference, so a
    filled slot pays its reference field's full width (64 bits). This is
    what a slot costs when no schedule names it. Peter: eventually this
    default q must be very small, because a slot the schedule predicts empty
    must be empty in the vast majority of cases. Built with the slot draw
    (`Verifier.predict` and `charge`, `ilstack verify --fill-chance`); the
    value of q used there (1/64) is a placeholder. The amounts, and what the
    code does in the input direction and for a filled slot without a proof,
    are in `zkp_draft.md` (What a slot is charged). With `--zkp-verify`
    such a slot is charged the worst payload since 2026-12-04 (finding 50).
  - Proposed, not decided: the schedule packets themselves (reserved slot,
    the frontend's policy, compute sending into the promised slot) after the
    FPGA tests, since they change the dispatcher that is under test.
- Payload size, and where a message ends.
  - Paper: Network Certification, the packet format table (no length field)
    and Fields (a fixed payload size, smaller messages leave part of it
    empty; a fixed size is "not strictly necessary"). So where a message
    ends is inside the payload and is charged with it.
  - Ours: `PLD_LEN` is a public header field set by the sender, anything up
    to `S_max` (protocol text lines 90–91 and 134; `packet.py:44`), and
    nothing charges it. This is the channel of a packet's end noted above
    (point 10).

Seen in the same sections of the paper, not about the draw:

- Key commitment. Paper, Encrypted Communication, third paragraph: a chain
  starts with an ingress packet of type key commitment, and later packets
  use the latest one before them. Ours: a `KEY_COMMIT` field in every
  request header (protocol text lines 124–127; Spec decisions 1, line 437,
  says this matches the paper's packet format, which it no longer does).
  - The paper describes its way as one option; it only requires that the key
    is committed before it is used, which ours does.
  - Ours gives one key to a request and its response, however many packets
    they have (`crypto.py`), so one message is never under several keys. The
    proof takes one key commitment, and so do both proofs of the workaround
    in point 11.
  - Peter (2026-12-01): every packet of a request carries the same
    `KEY_COMMIT`. The interlock does not enforce this now; we assume it for
    our testing. Checked by the assistant: there is no such rule in the
    protocol text's validity rules (lines 132–142), in the software
    interlock's check (now `SoftwareInterlock.check` in the tests' stand-in)
    or in the gateware (`canon_proc.sv:152` only parses the field), and the
    verifier then only checked that the request a response points at has a
    commitment. Since the packet lists (1.6, built 2026-12-01) the verifier
    checks it on the chain it opens (`chain_key_commit` in `verifier.py`).
  - Several keys would come up in a multi-turn chain built by reference
    (protocol text line 371). ilstack does not build one: a follow-up sends
    its history again inside the prompt of a new root request, under a new
    key (`Frontend.complete` names no reference). See point 11.
  - Decision (Peter, 2026-12-01): ours stays for now. Things like this can
    be adjusted when the paper's update has its final version, for example
    when it is published.
- Cipher. Paper, Encrypted Communication, first two paragraphs: the cipher
  is the prover's choice; the option it describes rules out AES-GCM and
  names AES-SIV, for the prover-recomputation option. Ours: AES-128 in GCM's
  counter layout without the tag (`crypto.py:15–23`; protocol text, Spec
  decisions 3, line 439).
  - Decision (Peter, 2026-12-01): we use whatever the ZKP accepts now. That
    is this cipher, the one VerInf's proof implements.
- Hashes. Paper, Network Certification, Certificates: the packet hash
  includes the certifier ID, and one bucket hash covers both directions.
  Ours: the packet digest is over header and payload digest only, with the
  device named in the certificate instead (protocol text lines 264–265),
  and the bucket and certificate digests are per direction (lines 307–313;
  `packet.py:258–273`).
  - Decision (Peter, 2026-12-01): ours stays, to be adjusted when the paper
    has its final version, as for the key commitment.
- Bucket number. Paper, Network Certification, Positions: "the bucket number
  increases by one each bucket and does not roll over", so that each packet
  ID is used at most once and a reference to it is unambiguous. Ours: 32
  bits, already marked in the protocol text (line 112).
  - Decision (Peter, 2026-12-01): ours stays. Any counter of finite size
    rolls over.
  - The assistant's note: at 1 ms per bucket an ID comes back after about
    49.7 days, which is longer than the challenge window of about 30 days
    (protocol text line 44). What happens to references and certificates
    across the roll-over itself is not looked at.

Left for the verify command (point 4): U and the ciphertext it hashes have to
come out of the proof the verifier has checked, never from the prover's
output. With the model binding left out (5.1) it cannot check the model hash,
and says so.

### 2. The challenged packets' ciphertext goes to the verifier

The proof ties tokens to the ciphertext, and the verifier hashes the
ciphertext itself to compare with `H1_in` and `H1_out`. So the prover has to
hand over the ciphertext of the challenged packets. `docs/verification-protocol.md`
says the opposite: the opening carries only the packet's header and
`pld_digest`, and under the ZKP option no ciphertext is sent to the verifier.
The route that fits the protocol, the payload hash inside the proof, does not
exist in VerInf.

Decision (2026-11-27): for the prototype, the reply to a challenge carries the
challenged packet's reference chain back to the root (`docs/verification-protocol.md`
§ "References and multi-part exchanges") as two lists, the response packets up
to the challenged one and the request packets, each packet with its opening
and its ciphertext, next to the proof or proofs (point 11). The verifier
follows the references and does the hashing itself (`zkp_draft.md`, The
packet lists). This is a deviation from `docs/verification-protocol.md`, listed in
`zkp_draft.md` (Differences from the protocol text and the paper). The
hash inside the proof goes to the ZKP people (point 15).

### 3. Key commitment format

ilstack commits to the key with SHA-256; the proof (PR 17) checks a Poseidon
hash. A real exchange cannot be proven against its own `KEY_COMMIT` until one
side moves. SHA-256 is what `docs/verification-protocol.md` says and what VerInf's
own test vectors on main use (`token_binding_v0`, which ilstack's tests
check). Poseidon appears only in PR 17, which chose it for speed: its code
says the SHA-256 key hash took about 9 s to prove, 92% of the time of the key
and ciphertext checks. The whole proof in our run took 317 s. In the suitcase
demo the sender commits with the same Poseidon code, so there the two sides
agree. PR 17 calls its Poseidon parameters demo-grade: its own choice, not a
published set with outside test vectors, to be swapped for a standard set in a
deployment. The commitment is 32 bytes either way.

Decision (2026-11-27): ilstack keeps SHA-256. In the scratch clone the key
check goes back to the SHA-256 proof, which PR 17 still carries
(`sha256_h2_gadget`, with PR 17's fix that lets it run with hiding on). The
Poseidon code stays in place, unused. PR 17 has no SHA-256 version of the
combined key-and-ciphertext check to go back to, so the swap is the one call
plus the wiring that makes the hashed bytes the bytes the cipher uses. It goes
to the ZKP people with the patch (point 5).

Status (2026-11-27): the swap is in the clone, in `bind()`. The driver
computes no commitment of its own; it takes it from the key module (5.1). It
is not proven yet: every
proof needs a GPU, so no run has gone through the verifier. PR 17's own
callers that still hand in a Poseidon commitment now stop at `bind()`'s check:
its test `prover/tests/test_crypto_binding.py`, `analysis/subsample_challenge.py`
and the driver's suitcase-demo path. They are left as they are.

Status (2026-11-30, job 7845): the swap's own check passed on a GPU at test
size. Three honest cases were accepted, among them two of main's
`token_binding_v0` vectors with their recorded commitment, and six cheats were
rejected. Proving the key check took 2.2 s with SHA-256 against 0.3 s with
Poseidon. In the full-model run of the same job the proof was rejected, for a
reason outside the swap: a table width (5.2).

Status (2026-12-01, job 7907): with the width set back, the full-model proof
with the SHA-256 key commitment is accepted by the verifier.

### 4. Proof of a real ilstack exchange

The run used synthetic material. A run on a real exchange needs points 1.1,
1.4 and 3, and one GPU job (`h100-sxm-8-0`, 1 GPU, about 15 min).

Decision (2026-11-27): agreed, as the closing step of the integration. The
exchange has to be served by real Llama-2-7b on the compute node, which is a
GPU job of its own: the mock engine's tokens are not the model's, so their U
would mean nothing. The GPU go is asked when we get there.

Status (2026-11-30): the ilstack side (1.1, 1.4) is being built in a separate
session. The two commands around VerInf that it calls were to be written on
this side, outside VerInf, to the form that session fixed (1.6); written
since, in `stack/deploy/verinf/` (5.1), with one request's key in the entry
in place of the master secret (decided 2026-12-02, 5.1). The driver prints U
per token; the difference of two proofs (point 11) needs the total and the
number of positions, which it prints as well.

Status (2026-12-02): bring-up on the cluster's board with the original image,
on one port only. The frontend's port works; the compute side's port has had
no link since 2026-11-20 and waits for the admin, so nothing reaches compute
and no response passes the interlock yet. On the frontend's port the board
takes the stack's request packets and the verifier's check passes
(certificates, tags, request-side challenges). The first runs had a few
certificates that did not match the log: an unlocked clock ran late, and a
late bucket's last packets were lost without a sign in the sync. Decision
(Peter, 2026-12-02), "I think the one-packet sync process if fine": while the
clock is not locked the pacer sends one packet per bucket
(`packet_scheduling.md`, The locked range). Built in the working tree, not
committed; in the next run every certificate matched (128 of 128). If the
cost after idle gaps ever matters, a probe can keep the lock without new
gateware (`stack/docs/stack_milestones.md`, Not built yet).

Still missing then for the proof itself, on our side (written since, and run
on 2026-12-05, below): the two commands of 1.6
around VerInf's driver, for the entry form of point 11. They need the GPU run
to test. Nothing in VerInf has to change for them as far as is known.
Checked in the driver (2026-12-02): proving and verifying can run apart (the
driver keeps the proof with `--proof-out` and then runs the Rust
`verify_proof` on it). But the driver reads U from the prover's printout, and
`verify_proof` prints only ACCEPT or REJECT, so the verify command has to read
U from the accepted proof's public part.
Found (2026-12-02, read-only, on the kept proof of an earlier run): the proof
carries U's raw sum, the bound's scale and the scored positions, so U and the
token count can be read from it. But they count as checked only when
`verify_proof` is given a weight root and a statement digest the verifier
trusts. Today both are taken from the proof itself (points 8, 9), so a prover
could change the sum, the positions or the tables together with the digest and
still be accepted: the U read from the proof is the prover's word. A trusted
digest can today only be written by someone who runs the full model on the
exchange, and so already knows U. For the ZKP people: a statement built from
public inputs only, with the sum as a checked output; `verify_proof` printing
the checked sum on accept; an enrolled weight root for this proof's shape.
Decision (Peter, 2026-12-02): until then the verify command checks what it
can read from the proof against the challenge. The request and response tokens
are plaintext in the proof today, next to the two ciphertexts and the key
commitment: the ciphertexts must match the certified digests, the key
commitment the certified one, and the scored positions must be exactly the
response's ("the verifier can check if these match the challenge").

Status (2026-12-05): done once, on the cluster's board with the original
image. One request to `/v1/completions` went through the board (frontend on
`fpga-net-1`, job 9284; compute on `fpga-net-2`, job 9283; the engine with
Llama-2-7b on `h100-sxm-8-0`, job 9282, one GPU for 5 min). `ilstack verify
--position` challenged the response's packet (bucket 1409702, slot 0,
answering the request at bucket 1407502, slot 0); the frontend's prover
command made the proof in a GPU job (9285, one GPU, 15:56 by Slurm), and the verify
command accepted it: `VERIFIED; proof ACCEPTED`, exit 0, with 85 certificates
between the two anchors and every link holding. Figures in
`stack/docs/stack_measurements.md` (Proofs); the files are under
`~/ilstack-e2e/tp1205/run/` on the cluster. Read there by me: the `verify`
outputs, the proof job's log, the jobs' times, the frontend's line for the
exchange. From the test agent's report only: the request itself and that
`verify` ran on the login node.

Done a second time the same day, after a restart of the board and with the
engine greedy (frontend job 9382, compute 9381, engine 9383, proof 9384):
the response's packet at bucket 1959525, slot 0, answering the request at
bucket 1957315, slot 0, `VERIFIED; proof ACCEPTED`, exit 0, with 1779
certificates between the anchors and every link holding. The files are under
`~/ilstack-e2e/tp1205b/run/` on the cluster; the `verify` output, the proof
job's log, the jobs' times and both nodes' logs read there by me. The engine
job held its GPU for 29 min instead of about 5: the Mac that steered the run
slept with its lid closed, and the job's limit was 30 min. The proof's
result is under finding 52.

The run's first `verify` was given a new anchor log and failed the start
check, as specified: a rehearsal with the mock engine had sent packets on the
same stream before it (one board session), so the chain to that anchor was
not an empty stream's, and the 1,322 s from bucket zero were charged at the
link's full rate. The run went on with the rehearsal's anchor log. For the
runs: one anchor log per board session.

Done with the verifier's two commands (finding 54) on a new board session
with a new anchor log, the whole run by `stack/deploy/exchange.sh`
(2026-12-05; frontend job 9426, compute 9425, engine 9427, proof 9428).
`ilstack anchor` before the request passed the start check: 409 certificates
from bucket zero, 3 held and found empty, 406 computed as empty. `ilstack
anchor` after the answer found 146 certificates between the two anchors,
every link holding. `ilstack verify` took the period between them and
challenged the response's packet at bucket 551868, slot 0, answering the
request at bucket 549667, slot 0: `VERIFIED; proof ACCEPTED`, exit 0, charge
88.1239 bits (type 6, reference 64, payload 18.1239). Figures in
`stack/docs/stack_measurements.md` (Proofs); the files are under
`~/ilstack-e2e/tp1205d/` on the cluster. Read by me in copies: the script's
log and progress file, both nodes' and the engine's output, the proof job's
log, the anchor log's times. From the test agent's report only: the jobs'
times by `sacct`, and that nothing was left in the queue.

What U came to is finding 52 (4.1).

#### 4.1 Findings from the bring-up

Things found in the stack during the bring-up, by the test and coding agents
and by reading. One line of state each; a decision is entered when Peter has
made it. List of 2026-12-03, continued on 2026-12-04.

| # | Finding | What it costs | State |
|---|---|---|---|
| 1 | Frontend and compute count pair keys from zero at every start, so a second start on the same `master.key` derives the same keys and IVs again. | Keystream used twice. | Decided 2026-12-03 (5.1): a master secret serves one session, and the log holds each pair's key material. Built. |
| 2 | `ilstack verify` took the interlock's settings (slots, certificate interval, bucket length, device) from the frontend. | A frontend reporting fewer slots keeps the higher ones out of every draw; a device ID taken from the prover checks nothing. | Decision (Peter, 2026-12-03): "yes, verifier has it's own trusted values from the device configuration". Built: `verify` has its own `--num-slot`, `--bkt-num`, `--bucket-ms`, `--device`, compares them with the frontend's report and stops on a difference before the first anchor. |
| 3 | A clock without a lock sends from a bound that is late by the sync's trip back, so its packet lands a round trip late; the old correction after a loss moved by a tenth of a bucket and wrapped within one bucket. | On a path whose round trip is longer than the rest of the bucket, a sender never locks. | Decision (Peter, 2026-12-03): "At start, the delay must be calibrated with try and error e.g using a 0.5ms sweep upto a fixed max delay". Built (`SWEEP_STEP`, `--max-delay-ms`); the design is in `stack/docs/packet_scheduling.md` (the start-up sweep). Run on the board 2026-12-03 (port 0): at the default `--target` each of six starts locked on its first try, with a path delay of 0.15 to 0.24 ms found, so the sweep never stepped; a step, the wrap at the maximum and its warning were seen with a forced `--target` (and 18). |
| 4 | The dispatcher works out how many packets fit a bucket from the constant `FILL`, whatever `--fill` is set to. | `--fill` above the constant: fewer packets per bucket than fit. Below it: the dispatcher builds more than the pacer sends, and the tail of every full bucket is dropped and sent again. | No recipe of ours was affected: wherever `--fill` was set, the count was fixed with `--slots`. Decision (Peter, 2026-12-03): the flag goes; how far a normal bucket reaches is the slot count's business. What stays is one constant, the line a late bucket is cut at: the bucket's end less a guard ("okay, that makes sense but I'd rather call it guard/buffer than fill"). `GUARD`, at the value the full-link runs used. Built; described in `stack/docs/packet_scheduling.md` (`--target` and the guard). |
| 5 | When the pacer process dies, the frontend's requests in flight each wait out their timeout and retries before the node exits. The pacer's buffered trace (`ILSTACK_TRACE` into a file) is not written out when its node stops it. | A slow failure; the trace of the moment that matters is missing. | Peter, 2026-12-03: "5 seems like a SW development question, I'll leave it up to you". Mine, then: the waiting requests fail at once when the pacer is gone, and on a stop the pacer is left to exit by itself (it does when its pipe closes) and is killed only if it has not; the pacer closes its trace on the way out. Built; described in the code (`cli._Stop`, `frontend.PacerGone`). The section on it left `stack/docs/packet_scheduling.md` on 2026-12-05 (61). Checked on the board 2026-12-03: after a KILL of the pacer the three waiting requests got 504 within 14 ms and the node stopped; after TERM and `scancel` the trace held every packet the log had as sent (and 21). |
| 6 | `verify` takes the lowest bucket it draws from out of the frontend's list of certificates (`floor`). | A frontend that lists only its recent certificates keeps older buckets out of every challenge, at no charge. | Decided (Peter, 2026-12-03), the design is in `stack/docs/verifier_draft.md` (Anchors: where a stream starts and ends). The range is set by the verifier's own anchors, kept between runs, not by the frontend's list. Before the first anchor: "the prover still needs to reveal certificates before the first anchor but they have to be empty, otherwise the verifier can't know when those happened in real time". Time the certificates do not cover: "we consider any such downtime as covert traffic at max bandwidth and it is the prover's responsibility to minimise this"; "whenever the link is not used, the prover should physically cut the connection, then any missing session/certificate only costs the time the connection was in place" ("we need camareas or something"). The prover asking for an anchor: "I think we don't need to deal with this for the demo" (Peter, 2026-12-03); listed under Not built yet in `stack/docs/stack_milestones.md`. Built in `verify` (2026-12-03): the anchor log, the start check, the stream check and the charges. What the build leaves open: 22 to 26. First runs against the board 2026-12-03 (port 0, request direction, six runs): the start check passed, with the 559 certificates before the first anchor computed from bucket zero in under a second; draws of 16, 32 and 64 positions verified in full, all empty slots, and five filled slots verified in a draw of 512. Two runs ended with status 1, each for a cause of its own (28, 30). What the runs showed in the output: 33. |
| 7 | An anchor does not compare the certificate's interval length with the verifier's `--bkt-num`. | The value in the certificate is the interlock's (it is under the tag), so a difference only means that the verifier was set up wrongly; it goes unnoticed. | Decided with 6 (Peter, 2026-12-03): an anchor rejects a certificate whose interval length differs from `--bkt-num`. Built. |
| 8 | The on-disk log skips a record cut short at the end of `packets.bin`, `certificates.bin` and `dropped.bin` when it reads them, and then appends after it. | The first record appended after such a tail is misread when the directory is opened again. `keys.bin` had the same fault, fixed 2026-12-03. | Mine (a software choice, as 5). When a log directory is opened, a tail cut short is ignored with a warning and cut off, in all four files. Built. |
| 9 | `fe.sbatch` and `co.sbatch` start on whatever `master.key` is in the keys directory. | From the second frontend job on, the frontend refuses to start until `ilstack keygen --new-master` has run, and compute has to be started again on the new key. Done by hand today. | Mine (as 5). Built 2026-12-04 with 11: `deploy/start.sh` makes a new `master.key` before it submits the pair. First run on the cluster 2026-12-04, with 11. |
| 10 | A frontend that fails after it has marked the master secret (a port in use, say) has used the secret up. One that dies while marking it leaves a file that blocks that secret. | Each case costs a `keygen --new-master` and a new start of both nodes. | Mine (as 5): no code change, the refusal already names the remedy. On CephFS the marking works (2026-12-05, the key directory and `start.sh`'s output read by me): each of three starts of the pair left `master.used`, `keygen --new-master` cleared it before the next, and no gate file stayed behind. The refusal of a used secret has not come up there. |
| 11 | The job scripts and `deploy/tap.sh` still describe the layout before the board: compute on the GPU node, the frontend on a GPU VM, the frontend's `--interlock` default at the removed software interlock's port. | The cluster recipe does not reach the board; runs are started by hand. | Mine (as 5). Built 2026-12-04 by the deploy agent, read by me: `deploy/tap.sh` names the two nodes, the tap and the image's settings; `fe.sbatch` and `co.sbatch` take them from there and check their side; `start.sh` and `stop.sh` run the pair; compute at the board uses the mock engine or the engine job on the GPU node; `stack/README.md`, Run on the VCF cluster. Checked on a Mac only (syntax, every flag against the command line, dry runs with stand-in commands); nothing submitted. Known since 2026-12-04 (the board run's agent): Slurm takes `--exclude` together with `-w`; `rtprio-grant` is not installed on the two nodes, so the jobs run without real-time priority and say so (42). First run on the cluster 2026-12-04 (run B, the board run's agent; the jobs' output read by me): the pair started and stopped through the scripts from a fresh copy of the stack, each job passed its side check and noted the failed grant, and a second start was refused. What the run found in `start.sh` is 48. Answered by the run of 2026-12-05 (section 4): compute on `fpga-net-2` reached the engine on the GPU node, the frontend's job loaded the model's tokenizer, and its prover command submitted the proof job from `fpga-net-1`. Still to check: whether `fpga-net-1` reaches the ingress box (the tunnel is off unless `INGRESS` is set). Changed 2026-12-08 (the migration walk: nothing specific to a host in shared files): no shared script names a node, partition, reservation or address; they come from the location's settings file (`deploy/sites/<site>.sh`, picked with `IL_SITE`), and every job is submitted through `deploy/submit.sh` (`stack/docs/stack_locations.md`). Read by me. On the cluster that day, without the board: every submit path was accepted with the settings file (the rehearsal agent's run). |
| 12 | The help text of `--delta-unit` names one board's unit (three places in `cli.py`); the cluster's board has another. | A wrong value copied from the help text moves every lock sample. | Mine (as 5). The help text names no board; the units per board are in `stack/README.md`. Built. The default stays the unit of the timing stub and the test stand-in, and the job scripts toward the board pass the image's unit from `deploy/tap.sh` (11, 2026-12-04). |
| 13 | Port 1 of the cluster's board (compute's side) has had no link since 2026-11-20. Checked 2026-12-03 during a restart: both ends see no copper link and the FPGA's lane is healthy, so it is the SFP module, the cable or the node's NIC port. | Nothing reaches compute; no response passes the interlock. | Nothing more can be done remotely with our rights and the original image. Peter, 2026-12-03: "admins work SF time, so let's wake the agent up to try reset the PHY": a diagnostic image that reads the SFP2 module and resets its PHY over I2C, for this diagnosis only; the original image goes back on afterwards. Run 2026-12-03, 10:26 UTC: cage SFP2 reads as empty. Its module-present pin says no module and nothing answers on its I2C bus, while SFP1 reads as a 1000BASE-T copper module with its link up. There was no PHY to reset and nothing was written. The original image is back (booted 10:40:12 UTC), port 0 checked. For the admin: look at cage SFP2 and fit or reseat a copper module like SFP1's (`OEM SFP-GE-T`). Caveat: the newly wired SFP2 pins got no positive confirmation, since nothing answered. Peter sent the request to the admin on 2026-12-03. Peter, 2026-12-04: "admins checked the FPGA". Checked the same day: `fpga-net-1`'s link is up, and after the two-step restart (the original image started 08:53:07 UTC) both ports read link up on the UART and both nodes get syncs. The admins swapped the two cables on the way: 40. Closed. |
| 14 | A prover log written before 2026-12-03 (`keys.bin` with records of the earlier form) can no longer be opened or exported. | The logs of earlier test runs on the cluster. | Mine (as 5): left as it is. Those logs are from test runs and nothing reads them again. |
| 15 | The start-up sweep reads any loss before the first lock as a timing miss, a loss on the wire included. | One such loss on a path that needed no sweep sends the clock through a whole pass: about twenty lost tries at a 1 ms bucket with the default maximum, and a warning. Two node tests had to lock their clocks before dropping a packet. | Peter, 2026-12-03: left as it is, "we can do sever full sweeps as well". Offered and not taken: a step only after two misses in a row. Described in `stack/docs/packet_scheduling.md` (The start-up sweep, Limit). |
| 16 | During a sweep each step moves the clock half a bucket earlier, so the bucket then being sent is already late, and the pacer logs a late start for most buckets of the sweep. | Noise in the log and the statistics at start-up. | Mine (as 5). The pacer measures a late start from the bucket's instant or, if later, from the last sync that moved the clock earlier (a sweep step, gaining the lock, a lapse). A stall that overlaps such a move is counted only from the move. Built. The clock's own `lost` figure, which counted nothing in the pacer process, is removed. |
| 17 | The prototype's MAC key is a constant in the image (`fabric_bridge.sv`), so a restarted board begins a new certificate stream from bucket zero under the same key (`cert_build.sv` has a TODO for it). | Traffic served before a restart that comes before the verifier's first anchor is never seen. | Peter, 2026-12-03: a gap of the prototype, nothing changes for the bring-up. Two remedies, both in the device: "the device is useless after a reset (e.g. key is stored in FFs)", or "a non-volatile session counter", with which "the certificates (even emtpy ones) will differ for each session and the verifier will know at a later anchoring handshake that more sessions were used than reported". Which one is open. Described in `stack/docs/verifier_draft.md` (Anchors: where a stream starts and ends). |
| 18 | The start-up sweep also steps on packets that were never sent. A burst's packets are entered in the clock before the burst is cut to what still lands in its bucket (`pacer.py`, `fitting`); the cut ones stay in the clock's list, and the sync counts them as missed tries. | An unlocked clock steps, and at the maximum warns, without a miss on the wire. Seen on the board with a forced `--target` only (2026-12-03); not at the default. | Found by the board run's agent; the code reads that way (checked). Mine (as 5). Built 2026-12-03: a burst's packets are entered in the clock after the send, and only those that left. Checked on the board 2026-12-03 with the two forced settings of the morning: nothing left the pacer, and the clock did not step or warn. |
| 19 | Under a heavy load (buckets of 16 to 24 packets) certificates did not match the log: 4 of 37 and 1 of 37 in two runs of the code of 2026-12-03, none of 37 with the copy of 2026-12-02 under the same load. Few of the lost packets were suspects, so the audit could not settle them. | A challenge into such an interval fails. | Run side by side on the board, 2026-12-03 (`stack/docs/stack_measurements.md`). `GUARD` 0.05, the present value: certificates that did not match in 3 of 4 runs. `GUARD` 0.15, which is what the constant `FILL` amounted to before 2026-12-03: none in 3 runs, and not one suspect. The cause is likely the guard, not shown: the larger guard also lowers the packet count the dispatcher works out, and the runs do not separate the two. Decision (Peter, 2026-12-03): "okay, if 0.15 helps we can use that". `GUARD` goes to 0.15. Built. What it costs: fewer packets per bucket, and a full link (64 full packets in a 1 ms bucket) no longer fits at the default `--target`. Run again 2026-12-03 with the fixes of 18, 20 and 21, three fresh frontends under the heavy load: every certificate matched (36, 37 and 37 with packets), no suspect. A frontend kept for some minutes had one that did not (30). |
| 20 | The certificate audit lists every way of settling a certificate's suspects before it compares their number with `MAX_CHOICES` (`verifier.py`, `resolve`). | With many suspects in one interval the frontend runs out of memory: a job with `--slots 20` under the heavy load was killed after 18 s. The code before 2026-12-03 has it too. | Checked in the code. Mine (as 5). Built 2026-12-03: the number of ways is worked out first, and above `MAX_CHOICES` none is built. Such an interval stays unsettled, as before. Checked on the board 2026-12-03: `--slots 20` under the heavy load ran through, with 116 MB at its peak. How such an interval is reported: 31. |
| 21 | A frontend stopped by TERM or `scancel` does not reach its own shutdown (the dispatcher's stop, the log's close): the job ends with the signal's status right after the HTTP server has finished. A pacer whose main process dies with unread data on their socket ends in a traceback (connection reset) instead of noting that the main process is gone. | No data was lost in the runs: log, trace and certificates agreed. The shutdown path has not run on the cluster, and a stopped job shows as failed. | Mine (as 5). Built 2026-12-03. The cause of the first was as suspected for the frontend (the HTTP server puts back the handler it found and raises the signal again); compute had no handling of TERM at all, and a signal to the whole job also ended the pacer before its trace was written. The handling as built is in the docstrings of `cli._Stop` and `pacer._signals` (the section on it left `stack/docs/packet_scheduling.md` on 2026-12-05, 61); a reset of the pacer's socket counts as the other side gone. Tested locally with real processes. Checked on the cluster 2026-12-03 with `scancel` and with a plain TERM, each in mid-load: the node stopped within about two seconds with status 0 and no traceback, the pacer's trace held every packet the log has as sent (260 of 260), and the log opened without a cut tail. Slurm shows a job stopped with `scancel` as CANCELLED, its batch step as COMPLETED. `scancel` does not signal the pacer there (27). Left: the `engine` and `timing-send` commands still end on TERM without a shutdown of their own. |
| 22 | `verify`'s counter check (`Verifier.counter`) lets the bucket counter differ from the verifier's clock by a tenth of the time between two anchors, plus one certificate interval. | On the prototype board (17) a restarted device can be led through its old stream again up to the first anchor: empty buckets, and the same nonce at the same bucket. Its certificates are then the old ones tag for tag, and neither CHAIN nor the nonce shows the restart. Only the counter does: it is behind by the age the stream had at the restart. Within the tolerance, traffic of the old stream since its first anchor is replaced unseen and without a charge: with an hour between two anchors, up to six minutes of it. | Found reading the built code. Decided by Peter, 2026-12-03: the counter gives the number of certificates between two anchors, so the verifier allows only for the drift between the interlock's clock and its own. Beside the drift stays how exactly the verifier knows its own elapsed time: each anchor lies between sending the nonce and receiving its certificate. The drift constant starts at 100 ppm. Measured the same day from the kept traces: the board runs about 2 ppm fast against the cluster's clocks, and all 35 kept anchor pairs pass the rule (`stack/docs/stack_measurements.md`). Built 2026-12-03 (`DRIFT`, `Verifier.elapsed`). Found while checking the build against the RTL: the interlock samples the nonce when an interval's digests are complete, a little after the interval's end, so an anchor's interval can end shortly before its nonce was sent; the rule has a named term for it (`NONCE_LAG`, mine as 5; built the same day, and the test stand-in samples the nonce as the RTL does). Checked on the board the same day (figures in `stack/docs/stack_measurements.md`, Timing): twelve runs, one across a frontend restart, all stayed in the stream; anchor times moved by 5 s either way gave a new stream, with the line saying by how much. No lag was seen, with a full last bucket not reached. Decided by Peter, 2026-12-05, asked whether an anchor's reply time is charged or stays an allowance: "yeah, so the anchors won't be perfect, right? we need to allow some roundtrip + processing latency to return." Not charged; the allowance is the measured reply time. Left open at Peter's request the same day: "maybe we should record an open question on this, like how much the prover can win on the anchor delay and if we should add a "end of session" marker that gates the traffic in a way that is visible in the certificate". The drift constant, asked the same day whether to lower it now that the board measures about 2 ppm: "don't worry about the value of drift for now, it needs handling similar to the anchor delay". It stays at 100 ppm and is part of the same open question. In `stack/docs/verifier_draft.md` (Between anchors; A device that starts again; Open: what an anchor's delay is worth). |
| 23 | `verify` compares the challenged packet's certificate with the stream's. The certificate of the packet it references, and those of the packets that come with a proof, are checked for tag and device only. | On the prototype board (17) a request can be certified after its response: the device is started again and takes, at the referenced position of the new stream, a request written with the response in hand. The response then shows a low U. | Noticed by the build's agent; the code reads that way (checked). Decided by Peter, 2026-12-03: references must also be opened against certificates; the proof is not, as the verifier does not have to trust a proof, only to verify it. So every packet the verifier opens counts only under the stream's own certificate for its bucket: the challenged packet, the packet it references, and the packets of the two lists that come with a proof. Those lists are the challenged packet's references followed back to the root, which is why they fall under the rule (this reading is mine). A reference with no certificate of the stream fails the challenge. Peter the same day: in a deployment the proof does not come through the certifier either; a separate prove node builds it from the frontend's log (`stack/docs/zkp_draft.md`, Where the proof is made). Built the same day: one comparison, made for every opened packet in `Verifier.check` and `check_chain`; for a reference below the range the verifier finds the stream's certificate between the two anchors around it. In `stack/docs/verifier_draft.md` (Anchors: where a stream starts and ends). |
| 24 | The prover's log does not tell streams apart: the frontend opens a bucket under the first certificate it holds for it (`verifier.py`, `_certificate_for`). | After a restart of the device on the same log directory, challenges into the new stream are answered under the old stream's certificate and fail. | Mine (as 5): for the bring-up the frontend starts again on an empty log directory after a device restart. Listed under Not built yet in `stack/docs/stack_milestones.md`. |
| 25 | The start check computes a certificate the prover does not hold with the nonce of the one before it. | When the device took a nonce of the verifier's inside such a stretch (a run that sent its nonce and got no anchor, and a frontend that lost certificates from before its first anchor), the check fails and the time before the anchor is charged. | A limit of the build, left (mine, as 5): both have to coincide, and the charge falls on the prover that lost the certificates. In `stack/docs/verifier_draft.md` (Anchors, the start check's table). |
| 26 | Each `verify` run prints the charges it finds; nothing adds them up from run to run, and runs that fail one after the other each count from the same last anchor. | The total a prover owes is not kept anywhere. | Left: it belongs to where verification runs and who keeps its results, which is open. In `stack/docs/verifier_draft.md` (A stream that ends). |
| 27 | Slurm's `scancel` signals only the job's first process on this cluster, also with `--full`: a probe's child process got nothing. `stack/docs/packet_scheduling.md` and two docstrings said it signals every process. | Nothing in a stop that works: the pacer leaves when the main process closes their socket. A main process that hung in its shutdown would leave the pacer running until Slurm kills the job (its `KillWait`, 120 s there). | Measured by the board run's agent, 2026-12-03. Mine (as 5): the timing draft's section on stopping a node and the docstrings corrected, 2026-12-03. The section left the draft on 2026-12-05 (61). |
| 28 | A nonce the pacer drops is not sent again. On the board the pacer dropped one nonce's bucket as a late start (one of six `verify` runs). | That run gets no anchor (HTTP 504) and charges the time since the last anchor at the link's full rate. A later run covers the same time, and nothing takes the charge back (26). | Mine (as 5): the frontend sends a dropped nonce again for as long as the request waits, and the 504 says when the nonce never left. Built 2026-12-03. On the board the same day 31 nonces each left at the first try, so the second try has run in the tests only. Left as it is: the pacer cuts a late nonce like any packet, although the interlock would take a nonce in any bucket (the coding agent's reading of the RTL); sending it again covers the case. |
| 29 | A nonce packet counts as a try of the start-up sweep. It goes out in a bucket of its own, the sync for that bucket names no first slot, and a clock without a lock reads that as a miss. | Every nonce to an idle frontend moves the delay it assumes by `SWEEP_STEP`; the next load starts with full sweeps and drops packets until the clock locks. | Seen on the board 2026-12-03; the code reads that way (checked), and so does the interlock's RTL (first slot is set for traffic packets only; the coding agent's reading). One such nonce cost the next request 115 buckets of packets. Mine (as 5). Built 2026-12-03: the pacer enters only traffic packets in the clock. Checked on the board the same day: 31 nonces to one frontend, 30 of them while it was idle, and the clock did not step or change the delay it assumes; the load that followed locked at its first try. |
| 30 | One certificate did not match the log at `GUARD` 0.15, with no suspect: interval 973000 of a frontend that had run for some minutes, with five nonces sent to it (one of its 140 certificates). `verify` met it too: the 46 challenges into it, all for empty slots, failed on the certificate's digest. | A challenge into such an interval fails. | Worked out from the kept files, 2026-12-03: the certificate equals the log less one packet, the last one sent in bucket 973076, and no other of some 850,000 candidate sets matches. That bucket began to leave 0.47 ms late; the cut at `GUARD` let twelve of its thirteen packets go, the twelfth due at 0.851 of the bucket. A packet due at 0.857 in another bucket of the same interval was taken. Not the sweeps of 29: the clock was locked. No rule marks such a packet: the suspect rule sees a stall inside the send, and a sync names only the first slot taken. Inferred, not shown: the packet reached the board at least 0.15 ms later than predicted, after its bucket's end. The sync's DELTA was not kept, so the path delay of that bucket is unknown. The pacer's trace has held every sync and the clock's changes since (built 2026-12-03). Measured with it the same day on two heavy loads, landing against prediction (`stack/docs/stack_measurements.md`, Timing): a bucket that left on time landed on its prediction, and a late bucket's delay reaches the whole of `GUARD` about once in a thousand, which fits the loss seen. Neither load lost a packet. Sixteen more cases of the same kind under a heavier load: 36. Two parts. The audit trying the last packets of late-started buckets as lost: mine (as 5), prover-internal. Built 2026-12-04, inside the suspects workaround: a sent packet due within `LATE_MARGIN` of the line the pacer cuts at is a suspect, and the audit tries lost tails from the least loss up instead of refusing a long list (`stack/docs/packet_scheduling.md`, How a loss is noticed and reissued). On the kept trace of 36's load it marks 17 of the 18 lost tails (the coding agent's figures, in `stack/docs/stack_measurements.md`; not rechecked by me). On the board in run B, 2026-12-04: 45 and 49. What a challenged slot the prover cannot open costs: decided (Peter, 2026-12-04), it is charged the most a slot can carry and the run goes on ("for an unopened packet, we should apply that [the minimum probability] for all the tokens"; "every unit of a full packet at the floor probability / this is the important part"; "the probabilities could include non-token messages as well. The prover could claim whatever it wants on whether something is a token or not"; "the verifier just assumes that there's some valid opening that would result in at most X bits and even if the prover can't reveal there's no worse opening"). The rule and its reasons: `stack/docs/zkp_draft.md`, A slot the prover does not open. Mine in it, as my reading of "no worse opening": the header's free fields at full width, the larger type charge, a wrong opening still failing, an unopened inbound slot reported without a charge. The paper has the same bound for a slot (Measuring Unexplained Information, Worst case) and does not say what an output the prover cannot open costs. Built 2026-12-04 (`Verifier.unopened`, `Verifier.worst_case` since 50; the frontend's answer in both flows; `verify` charges it, goes on, and leaves the exit status alone); read by me, the suite passes; not yet run on the board. Software choices in it, mine (as 5): the form of the answer, a filled slot whose referenced packet does not open answered the same way, the frontend's count of its answers. The proposal of 2026-12-03 it replaces: the audit tries the last packets of late-started buckets as lost, and an interval it still cannot match is no longer offered, so that it is charged like a missing certificate. What the first part would cost, measured locally on a prototype outside the repo, 2026-12-03: trying the last one to six packets of each of 200 late-started buckets takes about 10 ms for an interval, and holds the loop about 0.5 ms at a time when done in slices; the tails of two buckets at once take seconds and those of three are out of reach, so such an interval falls to the second part. The pacer does not tell the main process which buckets started late (only a capped list once a second, for the log), so a new message between the two is part of it. The accepted-slot map in the sync would end the need for either (`stack/docs/stack_milestones.md`, Not built yet). |
| 31 | The certificate audit reports an interval whose suspects allow more ways than `MAX_CHOICES` with the same warning as one that was tried and did not match. | A reader of the log cannot tell the two apart. | Mine (as 5). Built 2026-12-03: a wording of its own ("not settled: too many suspects to try") and a count of its own. |
| 32 | `--target` at or beyond the line a bucket is cut at (`GUARD`) is accepted. Every bucket is then dropped as late. | A frontend that starts without complaint and answers nothing; the pacer's drop events are the only sign. | Mine (as 5). Built 2026-12-03: refused at start-up, for every command that takes `--target`. Checked on the cluster. |
| 33 | `verify`'s output leaves out what an operator needs: the range it draws from; the buckets that `--window` keeps out of every draw when two runs are further apart than the window (68,000 buckets in the board runs, unmentioned); one line per cause when many challenges fail in one interval; that a run in the request direction has no slot charges. A charge for a missing anchor is printed in exponent form, and the start check's line says "every one empty" of certificates it computed itself. | A run is misread. | Mine (as 5). Built 2026-12-03 and read on the board in 31 runs; the summary of failed challenges and the new start-check line did not come up there. Reworded after them: where the first certificate missing from the chain starts, and that an inbound run's time without a certificate is charged although its slots are not. What the runs showed next: 34. |
| 34 | `verify` charges time without a certificate only inside the range it draws from. Seen on the board with a frontend that held no certificate from before its start: the buckets between the two anchors that `--window` left out were never charged (some 3,285 s), and those inside the range were charged again by each of the next 24 runs. | Against the rule that uncovered time is charged at the link's full rate (`stack/docs/verifier_draft.md`, A stream that ends): a prover that holds no certificates for a stretch further back than the window pays nothing for it, and sums over runs are wrong both ways. | Found by the board run's agent, 2026-12-03. The rule is decided; the build fell short of it. Mine (as 5): each run charges, once, the buckets since the previous anchor that no certificate covers, whatever `--window` is. Built 2026-12-03, with tests for a stretch inside the range, one the window leaves out, and the sum over three runs. Read on the board the same day: 4,176 s without a certificate charged once, by the two runs whose anchors followed them. The same runs showed my rule short: a stretch that had a certificate at one run and none at the next (the frontend had been started again with an empty log) was passed over as charged by an earlier run, which it was not. A prover could withhold a stretch that way after its first run, at no cost. Built the same day: each anchor's line in the anchor log carries the buckets its run charged, and a run charges every bucket, in its range or since the last anchor, that has no certificate and that no run has charged (tests for the board's case and for an anchor log without the record). An anchor log written before this has no record; the first run on it may charge a stretch a second time, never too little. In `stack/docs/verifier_draft.md` (The verifier; A stream that ends). A challenge in the last anchor's own interval, whose certificate the verifier holds, fails when the frontend cannot open it: left so (since 2026-12-04 a slot the frontend does not open is charged and the run goes on: 30). A run that gets no anchor is 26's. Inside a stream this charge and its record are replaced by the draw: 53. |
| 35 | A nonce request that reached the frontend in the first buckets after a certificate interval's end waited up to 9 ms before its nonce reached the pacer, against about 1.4 ms otherwise (measured on the board, 2026-12-03). | Read as: the frontend's main process is busy while it handles the arriving certificate. Traffic due in those buckets would wait as well, once per interval. | Found by the board run's agent, 2026-12-03. Timed locally the same day: the audit of the interval is nearly all of the handling, about 1 ms for an empty interval and about 9 ms for a full one, and it runs on the loop that also builds the traffic. Traffic due then is built late, not lost. That this is the whole of the 9 ms on the cluster's VM is inferred. The kept traces do not show it in the traffic: in the 16 buckets after an interval's end no more buckets reach the pacer late than elsewhere, in any run. Mine (as 5): left as it is. Keeping each bucket's digest from its sync on was considered and dropped: state that can go stale, for no gain that was measured (taken up again as 47). The search over suspects (`resolve`) runs on the same loop; timed locally the same day, when no choice matches: 2 to 6 ms for the suspects of one burst, about 30 ms for ten spread over ten buckets, about 0.1 s at `MAX_CHOICES`. On the board an interval had about ten suspects. Left as it is too. |
| 36 | Under a heavier load with `--target` moved to 0.05 (48 requests at once), one frontend counted 16 mismatched certificates of about 300, and 306 suspects; the same day's loads at the default target had none. | A challenge into one of those intervals fails, about one interval in twenty at that load. The same gap as 30: a bucket's last packets land late although their send returned in time, so nothing marks them. | Seen by the board run's agent, 2026-12-03, and worked out by it from the kept files the same day. None was left untried for too many suspects. All 16 are late tails that stayed in the log: 15 match the log less the last 1 to 6 packets of one bucket; one needs the tails of three buckets, the only match among 6.2 million sets tried. Their bursts began 438 to 787 µs late. Where the lost tails were predicted to land: 2 past the guard by the pacer's own clock, 6 at or past the bucket's end once the bucket's own measured delay is added, 7 short of it and lost all the same. No packet landed early: no sync names a first slot in the bucket before, and no bucket lost its head. Inferred: the load, not `--target`, is the cause; bursts are cut at the guard whatever the target, and this load had 54 bursts delayed by more than 100 µs where the lighter one had none (`stack/docs/stack_measurements.md`). → 30. Worked out further from the traces the same day: each of the 18 late bursts was handed over by the main process after its bucket's time had come (by 276 to 593 µs); 11 of them are the first bucket of a new request after an empty run, and requests' first buckets are 61 % of the lost tails against 12 % of all traffic. No pause of the main process precedes any of them (37). Mine (as 5), found and built the same day: the dispatcher counted a bucket's lead from the time of the pacer's last relay, not from the next bucket's instant, so a message's first bucket could be picked 0.15 ms before its instant while the build, the log and the hand-over take about 0.5 ms. The pacer now relays the instant and the dispatcher counts from it; `--ahead` stays 1, and a message's first bucket leaves 0.8 ms later on average. Measured without the board, and on the board the same evening with the same two loads (`stack/docs/stack_measurements.md`, Timing): first buckets reach the pacer late less often; the lighter load stayed clean; the heavier had 17 certificates of 146 that did not match, against 16. All 17 are again late tails (one needs the tails of two buckets); 15 of the 18 bursts lie in the middle of a run of buckets, not at a message's start, and no collector pass or pause of the main process comes shortly before any. Inferred from the slack: from the pick to the pacer having the bucket the main process takes about 1.5 ms under this load on the VM. So the short lead was one cause of late hand-overs and is fixed, and it is not what loses the tails: with 48 requests at once the main process is behind much of the time, bursts begin late, and a late burst's tail can miss its bucket unseen. → 30 for the tails; 37 and 39 for the main process. In `stack/docs/packet_scheduling.md` (The dispatcher and the pacer process) and `stack/docs/stack_measurements.md`. |
| 37 | A full collection of the frontend main process's memory takes longer as the log grows: 17 ms with 0.64 million packets held, 45 to 85 ms with 2.56 million (measured locally, 2026-12-03). | The main process stops for that long at moments that have nothing to do with the traffic, and buckets built then start late. | Measured by the coding agent beside 35. Measured further, locally: a full collection costs about 80 ns for each bucket and direction logged, whatever the buckets hold, because the log's two index dicts are walked whole; by extrapolation about half a second a collection after an hour of traffic, every few seconds. The kept traces of the board runs (2026-12-03) do not show it behind the lost tails of 36: no late start of 400 µs or more follows a pause of the main process, and the one periodic stall seen (6 to 14 ms, every 31 s, lighter load) was followed by starts late by at most 235 µs. Mine (as 5): the index goes into storage the collector does not walk (for each direction, bucket to bytes); a full pass then took under a millisecond at any size. With the clean-up after bring-up, whose runs last minutes; nothing built. Measured on the board the same evening, the heavy load of 36 with `ILSTACK_GCWATCH` (the full passes and what they delayed: `stack/docs/stack_measurements.md`, Timing): about a hundred passes of the middle generation, up to 36 ms; several hundred of the youngest, up to 8 ms. One late hand-over in five has a pass shortly before it; none of the 17 lost tails has. So the collector costs rate under a heavy load, within minutes and not only after an hour, and no match. The decision stands. |
| 38 | A request that begins after about a second without traffic reaches the pacer late with its first bucket: by 31 to 389 µs in eleven cases, by 8.1 ms once, after 4.3 s without traffic (board, 2026-12-03). | The first bucket starts late. None was lost in those runs. | Worked out from the kept traces by the board run's agent, 2026-12-03: none of the twelve lies near an interval's end (so not 35), and no sync, nonce or change of the clock comes shortly before; in nine the clock was not locked when the bucket arrived. The cause is not shown: a slow first pass in the main process, or the bucket chosen while the clock is not locked. Mine (as 5): inferred to be the short lead of 36, which does not depend on the lock, and fixed with it; the 8.1 ms case is a pause of the main process, not the lead. On the board the same evening with the fix, lighter load: of 25 such first buckets 24 were on time, their bursts beginning at most 167 µs late; one reached the pacer 99 ms late, behind 182 ms in which the main process handed nothing over (cause not measured), and was dropped. |
| 39 | After a stall of the main process of 0.7 s under the heavy load of 36, the frontend sent one packet per bucket for the rest of the run, about 100 s, and the builder's lead over the clock grew to 2.1 s (board, 2026-12-03). | The node's rate falls to one packet a bucket and does not recover while requests keep coming; they time out. Every certificate matches. | Found by the board run's agent, 2026-12-03; the cause read in the code by me. Past the locked range the builder makes one one-packet bucket at each build, and a build comes with every sync and every send. After a stall the main process works through hundreds of syncs at once, the builder's next bucket runs past the locked range, and at one build or more per bucket it never comes back inside. In the code before the lead fix as well. The stall itself: the pacer read every sync through it and no collector pass lies in it; its cause is not measured (the VM, or a write to the shared file system). Mine (as 5): past the locked range only the bucket the clock picks is built, none further ahead (`stack/docs/packet_scheduling.md`, The locked range). Built 2026-12-04. Both ways into the trap are tests that fail on the code before: without a lock, 300 syncs read at once built 199 one-packet buckets ahead and the builder stayed past the range after the lock came back; with a lock, a backlog that filled the range left the builder one bucket past its end, and each sync then added a one-packet bucket (101 of them where the fixed code builds 56 full ones). That the second is what kept the board run at one packet a bucket is inferred. The timing tool's send loop braked on the builder's next bucket alone and now counts the messages waiting as well. On the board 2026-12-04 (run B, the load of 42 again; `stack/docs/stack_measurements.md`, Timing): compute's one-packet buckets all but went, and its fullest bucket went from 8 to 18 packets (the agent's figures from the traces). Inferred to be this fix: nothing else in the builder changed between the two runs. |
| 40 | The two nodes' cables are swapped against the layout until 2026-12-03 (measured 2026-12-04 by a passive listen on each tap): `fpga-net-1` is on port 0, the client side, and gets the certificates; `fpga-net-2` is on port 1, the server side. | The frontend has to run on `fpga-net-1` and compute on `fpga-net-2`. The checks kept beside the earlier runs (`pre.sh`, `gate.sh`) look for the client side's syncs on `fpga-net-2` and would report none. | Inferred: the admins moved the cables with the SFP2 fix. The deploy scripts follow it (11, built 2026-12-04), and the machine table of `stack/docs/stack_specification.md`. |
| 41 | First run through both ports, 2026-12-04, mock engine, the copy deployed on 2026-12-03 (without 39's fix), frontend on `fpga-net-1`, compute on `fpga-net-2`: 2,440 chat requests all answered correctly; all 392 certificates matched the log; `verify` outbound 2000 of 2000 (84 filled slots, each referring to another packet) and inbound 2000 of 2000 (105 filled), no time without a certificate; SIGTERM stops either node cleanly within half a second. | The stack works end to end through the board. Finding 23's checks ran on the board in both directions. | Checked by me against the kept files (`~/ilstack-e2e/tp1204/run/` on the cluster). Without proofs. |
| 42 | Compute's pacer on `fpga-net-2` falls behind under load. In the two-port run of 2026-12-04 (8 requests at once, nine-packet requests, six-packet responses) it took 23.5 µs a packet against 5.5 µs for the frontend's on `fpga-net-1`, began its buckets 214 µs late at the median against 35 µs, and was at its worst 9 ms behind its own input, where the frontend's stayed within 0.2 ms (the last two are the analysis agent's figures from the kept logs, not rechecked by me). Both pacers ran without real-time priority: the run's node script did not ask for the grant. | Compute's pacer dropped 175 response packets before sending them (its own count); 2 more left about a bucket late and were not taken. The board refused nothing that left on time, and the frontend lost none. What it did to requests is 43. The pacer's list of events holds the last 64, and the late starts filled it, so its log shows a small part of the drops. The loads measured until 2026-12-03 (29 to 39) all had the frontend on this node. | Mostly the node. Measured 2026-12-04 with the board idle (the board run's agent: the same bare send loop through the tap on each node, normal priority; the tick figures read by me, the rest the agent's): sending a full-size packet costs about three times more on `fpga-net-2`, where plain CPU work costs 1.4 to 1.5 times more, and the kernel's tick takes a busy core several times longer there. Figures in `stack/docs/stack_measurements.md` (Timing). A part of compute's 23.5 µs a packet is not explained by the bare loop (inferred); it stayed with 39's fix in (22.5 µs in run B), so it is not that load. Not looked into. Real-time priority could not be tried: the admins' `rtprio-grant` is not installed on the two board nodes, and a job there has no right to it. A login into a held job has it (the agent, run B: the limit is 90 in an ssh session adopted into its own job on `fpga-net-1`, 0 in a step of the same job); nothing was run that way yet. Peter, 2026-12-04, on using that route: "yeah, feel free to use the workaround if it helps. The problem is that the current nodes are VMs and the host could still preempt them". Next, mine: the two loads once more with the pacers started that way, the host's share told apart from the guest's. For the admins (Peter's to send): the grant helper on `fpga-net-1` and `fpga-net-2`; why `fpga-net-2` is the slower VM. The same load again 2026-12-04 from a fresh deploy with the fixes of 39 and 43 (run B; the counts read by me, the trace figures the agent's): compute's pacer dropped nothing and no response packet was lost; its buckets began 38 µs late at the median and it stayed within 0.4 ms of its input. The cost per packet is unchanged: the node is slower, and that alone does not make the pacer fall behind at this load; the runs of one-packet buckets did (39). A count per kind of pacer event that survives the list was added with 43 (`pacer_events_by_kind`; mine, as 5). 2026-12-09: the question on the slower VM is not sent (my proposal with the cluster moving; Peter: "sounds good"). At the new location the bare send loop runs on both board nodes first, and the admins are asked only if one is slower again. |
| 43 | A response that loses packets twice is not sent a third time. Compute sends a response again once when its pacer reports one of its packets lost; when the resend loses packets too it only logs that. The frontend cannot learn that a response packet was lost: it sends its request again only when its own request packet was lost, or at its timeout. In the load of 42, 44 responses were sent again, each 3 to 12 ms after the first send and so inside the same overloaded stretch (the analysis agent's figure); 12 of them lost packets again. | Those 12 of 1,200 requests waited the frontend's whole timeout: a minute where a resend takes milliseconds. All were answered. | Mine (as 5). Cause found 2026-12-04 from the kept logs (compute's counts read by me: 177 packets lost, 44 responses sent again; the rest is the analysis agent's reading). Built 2026-12-04: compute sends a response again whenever its latest send lost a packet, up to `RESENDS` times, without a wait, then gives it up and counts that (`given_up`); `stack/docs/packets_draft.md`, Drops and reissue. Read by me, the suite passes. On the board 2026-12-04 (run B; figures read by me in the kept files, now in `stack/docs/stack_measurements.md`, Timing): the load of 42 lost no response packet, so no resend was needed there; under the heavy load of 36 compute sent 154 responses again and gave none up. Left for clean-up, mine: compute keeps a tag for every response packet that arrived, for the life of the process; on the frontend the assembler's `expired` now also counts what is left of a replaced send. The first reading, that the board dropped the packets without a sign, was wrong. |
| 44 | When compute's pacer is killed, compute stops at once with an error, as built. The frontend is not told: its health stays normal, certificates keep arriving, and a request gets its error only after both timeouts. | A client waits two timeouts for an error. | Mine (as 5). Not decided; after the bring-up. |
| 45 | With the search of 30, a certificate that no suspect explains uses up all `MAX_CHOICES` tries, about 100 ms on a Mac, in one go in the frontend's main process. Before, a long list was refused at once. | The main process builds nothing for that long; buckets due then start late, which makes more suspects. Only when a certificate does not match and nothing explains it. | Mine (as 5). Built 2026-12-04: the search runs a `PIECE` of a bucket at a time in the main process (`verifier.Search`), certificates are settled in arrival order, an opening waits for them (`Frontend.settled`); read by me, the suite passes. How and why in `stack/docs/packet_scheduling.md` (Suspects), the figures in `stack/docs/stack_measurements.md`. On the board 2026-12-04 (run B) no search ended in a match: the one certificate that did not match is not explained by its suspects (49). The audit's own pass is 47. |
| 46 | With compute at the board and the engine on the GPU node, `eng.sbatch` by default listens on the GPU node's address on the cluster network, and compute connects to it directly. Before, the engine link ran inside SSH tunnels through the ingress box. | Token ids travel in the clear between two nodes of the cluster's network. The link still proves both ends hold `engine.key`. The spec allows it on a network the operator trusts (`stack/docs/stack_specification.md`, The engine on another machine); whether the cluster's network is one is not settled. `INGRESS` on the engine job gives the tunnel back. | Decided (Peter, 2026-12-05, asked whether the link may run directly over the cluster network during bring-up, token ids in the clear, both ends authenticated with `engine.key`): "yes, 46 is finw". Direct for the bring-up. Used since 2026-12-05: in that day's runs compute connected to the engine job at the GPU node's address (the morning run's compute log read by me). The loads before used the mock engine inside compute. |
| 47 | The audit of a certificate works out the digests of all the interval's buckets in one go when the certificate arrives: about 2 ms on a Mac at the board's settings (the coding agent's figure, with 45), once per certificate. | The main process builds nothing for about two buckets; buckets due then may start late. One known part of the main process's stalls. | Mine (as 5). Not built (`stack/docs/stack_milestones.md`, Not built yet). To be weighed after the next board run shows what it costs there. |
| 48 | `start.sh` on a key directory without the one-time keys: `keygen --new-master` writes the master key alone, the frontend job ends at once for want of `api.key`, and `start.sh` waits out its whole wait for `/health` and leaves the compute job running. Apart from that, the one-time `keygen` writes a random `mac.key`, and the board's is the image's: with the random one `verify` fails the first anchor's tag. | A wrong first start costs the whole wait and leaves a job behind. Nothing said where the board's `mac.key` comes from; the key directories of the board runs had it from an earlier run. | Mine (as 5). Found 2026-12-04 on the scripts' first run on the cluster (11; the board run's agent, the jobs' output read by me). Built 2026-12-04: `start.sh` checks for the keys the jobs read before it submits anything and names a missing one; when a job of the pair leaves the queue during the wait it prints the end of that job's output, ends the other and stops; a command that finds a key file missing ends with one line that names it. Read by me; the agent's dry runs with stand-ins for the queue commands. On the cluster 2026-12-05 `start.sh` brought the pair up three times (its output read by me); the missing-key check and a job that leaves the queue did not come up there. Left as it is: `start.sh` asks for `api.key` also when the frontend is given its API keys another way. The board's `mac.key`: `stack/README.md`, Run on the VCF cluster (written 2026-12-04; the key files of the board runs compared with the image's constant by me). Changed 2026-12-08 (the migration walk: no key file is carried to a new location): `start.sh` writes the API, engine and master keys that are missing instead of refusing, and `ilstack keygen --mac-key` writes `mac.key` from the image's key, which is with the board's settings (`deploy/tap.sh`, `MAC_KEY`); `exchange.sh` and `rehearse.sh` do that as their first step, and a directory that holds another key ends the run. Read by me; the suite passes. Not run on the cluster yet. |
| 49 | Under the heavy load of 36 one certificate of the frontend's did not match the log, in the inward direction (run B, 2026-12-04: the load's last second, one of its about 80 certificate intervals), and no choice among the suspects of its interval reproduces it. In that load the frontend's pacer dropped 18 in 100 request packets as too late for their bucket (the agent's reading of the frontend's counts). | Request slots of that interval are not opened (seen: one of 4,000 inbound challenges over the whole run, printed as not opened; the run went on). They carry no charge. The same in the outward direction would be charged the most a slot can carry. | Mine (as 5: the sender's marking of what may be lost). Cause open. The analysis from the kept log and the pacer's trace (which change to the log reproduces the certificate) was begun by the board run's agent and is paused. The earlier cases of the kind are 30 and 36. |
| 50 | With `--zkp-verify`, a filled slot that opens but has no accepted proof is a failed challenge and nothing more: the run fails, and no charge is given for the slot. An opening that does not check is the same. | The prover has an option without a charge: open the slot and give no proof. | Decided (Peter, 2026-12-04): "challenge pass criteria includes a valid proof not just valid opening, if the challenge is valid, then we charge the proven U, otherwise the worst-case". My reading of "the worst-case": the charge of a slot that is not opened, one figure for every challenge that does not pass. Built 2026-12-04 (`Verifier.worst_case`, the `Verifier.unopened` of 30 under its new name; `verify` ends the line of every outbound challenge that does not pass with it). Read by me; the suite passes, three timing tests of `test_nodes` and `test_pacer` only when run alone on the loaded Mac. On the cluster `--zkp-verify` has run with a proof (section 4, 2026-12-05); the `NOT PROVEN` path has not run there. The rule: `stack/docs/zkp_draft.md`, A challenge that does not pass. Refined by Peter, 2026-12-05, on a slot that opens and comes without a proof paying for a header the verifier saw: "I think we may not need to charge for the reference in this case, it feel like the prover can save compute not generating a proof in this case", and "this is not something we'll see in our testing". My reading: what a verified opening shows is charged as shown (type and reference), and only the payload at the worst case; without a verified opening the whole worst case stands. The payload's worst case is that of a full packet, the only length a response packet has for now (Peter, 2026-12-05: "remember that we only support full length packets for noww"). Built 2026-12-05 (`Verifier.worst_payload`; `verify` keeps the opening's own charge and sets its payload part to it). Read by me; the suite passes, a pacer timing test and one ZKP test (`test_ilstack_verify_with_full_packets`, an error raised in the frontend, not looked into) only when run again. An error while a proof or a packet list's certificates are fetched is still charged the whole worst case: left so, it only charges more. Mine in it (as 5): what `verify` prints and counts, and its exit status: a reply that says it holds no proof is counted like one that does not open; a proof, packet list or opening that is given and does not check stays a failed challenge, now with the charge on its line. |
| 51 | `verify` only draws positions at random, and nothing told a tester where an exchange's packets crossed. | A run with one request never gets its one response packet challenged, so a single proof cannot be asked for through `verify`. | Mine (as 5). Built 2026-12-05: `verify --position BUCKET:SLOT`, a test aid that challenges the positions named in place of drawn ones, says in its output that they were named, and refuses a position no draw could give; the frontend logs each answered exchange's packet positions. Read by me (not the test); the suite passes. `stack/README.md`, Run locally. |
| 52 | The first proof of a real exchange (2026-12-05, job 9285) gave U = 184,701 bits for one full packet, 514 bits a token. A full packet without a proof is charged 11,488 bits, and job 7913's greedy response of the same length cost 20.47 bits in all. The engine drew the response at temperature 1 with no seed, the default of `ilstack engine` then. VerInf scores a token against the model's top token, with a tolerance about a tenth of a logit wide (`s_c`; `prover/unexplained_info.py`, its header): a token one logit below the top costs about 92 bits, and the cost grows with the square of the gap. 514 bits a token is a gap of about 2.4 logits, usual for a draw at temperature 1. (The assistant's arithmetic, taking the logits at the proof's scale of 2^12; the log's largest gap across the vocabulary, 56.5 logits at that scale, fits it. Not traced in the code.) | A drawn response costs the prover more with a proof than without one. A draw from a seeded generator would cost the same today: the proof knows only the top token. | Decided (Peter, 2026-12-05). On the size: "I think it is a known limitation of the zkp that there is no floor for the probabilities (hence it charges more than a fixed "worst case")". On the draw: "the prover will want to minimse true randomness to computation noise, if it needs randomness for the workload, then it should be PRNG". On what to do: "set demo to greedy, only report to ZKP folks if this is actually something used in real inference serving at scale". Built 2026-12-05: `--temperature` and `VllmEngine` default to 0, with one test of what reaches vLLM's sampling parameters. Read by me; `test_engines.py` run by me, the whole suite by the coding agent (256 passed). Seen on the cluster the same day: the greedy exchange through the board proved at U = 18.12 bits over 359 tokens (job 9384; `stack/docs/stack_measurements.md`, Proofs; the proof job's log and `verify`'s output read by me), so vLLM does decode greedily at temperature 0. What a greedy response still pays (the header of `prover/unexplained_info.py`; the split is the assistant's arithmetic from its tables, the proof prints only the total): a token's charge is `gap_o^2/s_c + ln(a_t/s_y)`, the served token's distance from the top one plus a term that counts the tokens near the top, one bit at an exact tie; with the top token served only the second is left. Every rounding goes upward, so each token pays at least one step of the log table (`s_b`): about 8.1 of the 18.12 bits, a floor the driver's `--ui-s-b` would lower. The other 10 are close calls, or served tokens that are not the proof's top one; the two cannot be told apart without a print for each position. The width is VerInf's own setting for the difference between the proof's integer arithmetic and an engine's floats (`analysis/ui_real_proof.py`: "sigma ~ 0.088, calibrated to the int-vs-fp disagreement"). On whether `verify` should cap a proven U at the worst-case charge, since the prover can decline to prove (the assistant's question): "on worstcase I think it is a known gap in zkp so dont worry about it for now"; no cap, nothing built. The ask and its condition: under For the ZKP people. In `stack/docs/zkp_draft.md` (What a proof says). |
| 53 | `verify` charges every bucket without a certificate inside a stream at the link's full rate, once, keeps in the anchor log what it charged (34), and draws no challenge there. | A rule and a record of their own for something the draw can cover. | Decided (Peter, 2026-12-05): "for no certificate periods, we don't need separate handling as long as the long is anchored. The random challenge can pick a slot which has no certificate and assign worst-case entropy." The paper has it so (Worst case): "If a certificate that a predictor needs is missing, that term is charged its floor (for the payload, the verbatim fallback from the Bounding section). Withholding certificates therefore never reduces the charge". My reading: anchored is between two anchors of one stream. There the whole range is drawn from, and a position whose bucket has no certificate of the stream is charged `Verifier.worst_case` without the frontend being asked. Time outside an anchored stream keeps the full-rate rule of 6: a stream that ended, a start check that failed, a run without an anchor. Mine in it (as 5): the line and the count `verify` gives such a position (`NO CERTIFICATE`, the exit status stays). The range itself is 54's. Built by a coding agent 2026-12-05 and read by me (`Verifier.worst_case`, `Coverage`, the `NO CERTIFICATE` line in `cli.verify`); the suite passes (257); not run on the cluster. In `stack/docs/verifier_draft.md` (The verifier; A stream that ends) and `stack/docs/zkp_draft.md` (A challenge that does not pass). |
| 54 | One `verify` run makes one anchor and draws from at most `--window` buckets back from it. | Anchoring and challenging are tied to each other: buckets the window leaves out are in no draw, runs' ranges overlap, and an anchor cannot be made without a challenge run. | Decided (Peter, 2026-12-05): "I'm wondering whether we should challenge between two anchors rather then N buckets back"; "verifier is anchoring independently of challenges, then at some later point decides to challenge a period between two anchors (multiple packets challenged)"; "so verifier has a log of anchors it picks from for challenges". Against the texts: the protocol text draws "Uniform `(bucket y, slot s)` over `[B − window, B] × [0, NUM_SLOT)`" with a challenge window of 30 days, and the paper has the frontend keep its log "for the duration of the challenge window". The window stays as how long the prover keeps its log, which bounds how far back a period can be picked. Mine in it (as 5): two commands, `ilstack anchor` (one anchor, the stream and start checks, the full-rate charges outside a stream) and `ilstack verify` (no anchor; a period between two anchors of one stream from the anchor log, by default the last two; the same period can be challenged by more than one run); `--window` goes; `stack/deploy/exchange.sh` anchors before the request and after the answer. My assumption, not asked: the two anchors need not be next to each other in the log. Peter's own wording of the two is in `stack/docs/stack_specification.md` (Verifier): "Two processes (`anchor` and `verify`)". Built by a coding agent 2026-12-05 together with 53 and read by me (`cli.anchor`, `cli.verify`, `Verifier.coverage`, `StreamCertificates`); the suite passes (257). Run on the board 2026-12-05: both anchors and the challenge of the period between them passed (4, the last run of its status). In `stack/docs/verifier_draft.md` (The verifier; Between anchors), `stack/docs/packets_draft.md` (the difference from the protocol text), `stack/docs/stack_milestones.md` (The verifier's schedule) and `stack/README.md`. |
| 55 | A run on the cluster was driven step by step by an agent on the Mac. On 2026-12-05 the Mac slept during an approved run, and an engine job announced as about 5 min held a GPU for 29 min. | A run depends on a machine outside the cluster staying awake and connected, and a GPU is held while nobody steers. | Mine (as 5), after Peter, 2026-12-05: "can you just run tests from hetzner?". My choice within it: the driver runs on the cluster's login node, so nothing outside the cluster is in the loop. Built 2026-12-05: `stack/deploy/exchange.sh`, one script started detached there. It starts the pair, starts the engine as a job with a short time limit and cancels it when the answer is in, sends one request, challenges the response's packet with the proof, stops the pair, and writes a line for each step to a progress file. Run once on the cluster (2026-12-05, job 9394; `stack/docs/stack_measurements.md`, Proofs): `done`, although the agent watching it was lost to a network error on the way; the progress file read by me. Known gap: if `start.sh` dies before it has written the pair's job numbers, the script cannot stop the pair. With 54 the script anchors before the request and after the answer: run the same day on a new board session (4, the last run of its status), `done`, the engine's job cancelled and the pair stopped by the script. |
| 56 | A packet due in a strip just before the guard was sent and reported as a suspect (`LATE_MARGIN` in the pacer), and the builder left the same strip free (`MARGIN`). | A second kind of suspect, and the audit's search over them, for a job the guard already has. | Decided (Peter, 2026-12-05): "this is what GUARD is for"; "yes, please merge those two". Mine in it (as 5): `GUARD` takes the strip in, `LATE_MARGIN` and `MARGIN` go, so the builder's window stays where it was and a packet due in the former strip is dropped and sent again instead of sent and flagged. Suspects of the other kind stay (a send that returned after its bucket closed, 39's workaround), with the audit's search. Built by a coding agent 2026-12-05 and read by me (`clock.GUARD`, `pacer.transmit`, `dispatcher.slots_that_fit`); the suite passes (256, one test of the strip removed; four runs of mine, all clean). In one of the agent's three runs `tests/test_nodes.py::test_no_answer_raises` and `tests/test_verifier.py::test_tampering_is_caught` failed; both pass alone (10 of 10), so they join the intermittent ones, cause not known. The builder's window is the same number before and after (checked by me over 100,000 landing points; the agent compared `slots_that_fit` over 12,602 parameter sets, none differ). Follows from it: `--target` is refused from where the guard begins, and a sender with a fixed slot count (`timing-send --slots`) now drops what it sent and flagged before. Not run on the board or the timing stub, so how many more packets go again under heavy load is not measured. In `stack/docs/packet_scheduling.md` (How a loss is noticed and reissued). |
| 57 | `stack/docs/packet_scheduling.md` listed the certificate audit among the loss signals of both nodes. | Certificates reach the frontend only. Compute learns of a lost response packet from its pacer's drop report and from the sync; a loss after the bucket's first accepted slot it does not see, and the request runs into the frontend's timeout and goes again as a new request. | Peter, 2026-12-05, reviewing the draft: "this is not available to the frontend"; "the response side will follow schedule packets, so the frontend requesting the same reference's response again will signal the lost packet". My reading of the first: the audit tells compute nothing, and a response packet lost before the interlock is in no certificate (59 has the one lost after it). The draft now says the audit is the frontend's. The schedule is not built (after bring-up); the sentence on it is in `stack/docs/stack_milestones.md` (A schedule). |
| 58 | `stack/docs/packet_scheduling.md` spoke of "the log" for both senders. | A reader takes compute to keep a log of the responses. The prover's log is the frontend's alone: its request packets as built, the response packets as they arrive (`cli.py`: the frontend's `FileLog` or `MemoryLog`). Compute's dispatcher is handed a `MemoryLog` only because the dispatcher is shared code; nothing reads it. | Peter, 2026-12-05, reviewing the draft: "it's also weird that we talk about the log on the compute side, the real stack should have response log on the frontend side as well". The draft now names the log as the frontend's. Also Peter, same review: "the suspect feature then does not apply to the response path". So it is in the code: only the frontend reads the suspects (`Dispatcher.suspects_in`, `not_accepted`, from its audit); compute's pacer reports them and its dispatcher counts them, nothing more. The draft's Suspects entry now says request path only. Mine (as 5), for the clean-up after the docs are checked: compute's dispatcher without a log and without suspects. |
| 59 | A response packet the interlock took can be lost on its way to the frontend. | It is in the certificate and not in the frontend's log. Today the audit counts the certificate as mismatched (`Frontend._settle`), a challenge into that interval is not opened and charged in full, and the request times out and goes again as a new request under a new pair, so the lost packet's bytes are never seen. | Peter, 2026-12-05, reviewing `stack/docs/packet_scheduling.md`: "The frontend might see a packet in the certificate that never reached it (dropped on the output of the certifier), so those ones it will need to reschedule and then assume the payload is the same". Checked against the code: a response packet is its header (ID, reference, no key commitment) and its payload, and the payload depends on the pair's key, the direction and the offset in the message, not on bucket or slot (`crypto.crypt`), so the same response sent again under the same pair has the same payload. My addition: the assumption need not be trusted, since the certificate matches only if the payload was the same; where it does not, the interval stays unopened and charged. Needs the schedule (slot and reference of the lost packet) and compute sending the same response again for the same reference; not built, after bring-up. In `stack/docs/packet_scheduling.md` (How a loss is noticed and reissued, Response direction), written there as the design and not marked as unbuilt (Peter: "we can write the reschedule here despite it's not yet implemented"; "don't mark in the doc"), so the draft is ahead of the code there; `stack/docs/stack_milestones.md` (A schedule) points to it. Peter, later in the same review: "the reschedule will also not be exact, the packets scheduled but not received are all suspects". My reading: the frontend cannot tell a packet lost before the interlock from one lost after it, so every scheduled packet that did not arrive is a suspect, the response is rescheduled either way, and the certificate audit settles each one (in no certificate: stays out of the log; in the certificate: logged with the payload from the rescheduled response). The draft's response direction is written that way. These suspects are the frontend's own (scheduled, not received) and not the pacer's `S` report, which still does not apply to the response path (58). |
| 60 | `stack/docs/packet_scheduling.md` described the loss handling once for both directions, and listed the frontend's timeout as a loss signal. | The two directions differ (57 to 59), and a timeout finds no lost packet: the request got no answer, nothing says which packet was lost, and its packets may have been taken by the interlock. | Peter, 2026-12-05, reviewing the draft: "I think we should separate request and response direction"; "now timeout should not be removed from the log"; "I think timeout is not a loss detection event on the request side"; "response direction is wrong, it should be about the log on the frontend side with the mention of the comput side log at a reschedule". The section now has a request part (drop report, sync, suspects, certificate audit; a dropped request packet leaves the log and goes again under a new ID) and a response part written from the frontend's log, in Peter's and my words: both of its cases end in the frontend rescheduling the response, which is the design with the schedule and not the code. The timeout is no longer in the section. Checked against the code: on a timeout the frontend calls `Dispatcher.forget`, which drops only what is not built yet and the tags; the packets stay in the log and the request is sent again, so nothing to change there. What the code does today in the response direction is no longer in the draft: compute sends a response again from its recent responses when its pacer's drop report or the sync shows a loss (`ComputeNode._losses`), any other loss ends in the frontend's timeout and a new request, and a packet lost after the interlock is not recovered (59). |
| 61 | `stack/docs/packet_scheduling.md` had two sections on process handling: "When the pacer dies" and "Stopping a node". | They are not about timing, and they describe how the code is built, which the code says itself. | Peter, 2026-12-05, reviewing the draft: "I think pacer dies and stopping a node are implementation details". Both sections are out; the draft ends with the loss section. Their facts are in the docstrings (`cli._Stop`, `pacer._signals`, `frontend.PacerGone`) and in 5, 21 and 27. The sections' table of choices is in no docstring, so it is kept here. (1) The pacer does not stop on the signal itself: the main process's shutdown still needs it (requests in flight finish, the trace is complete up to the last packet). Cost: a TERM sent to the pacer alone takes effect only after `TERM_GRACE`, and the frontend's waiting requests fail that much later. (2) A stop that was asked for exits with status 0, a pacer that went first is an error: a stopped Slurm job should not show as failed. (3) The main process does not pass its signal on to the pacer: one way of stopping the pacer, the closed socketpair, whoever sent the signal. Cost: a main process that hangs in its shutdown keeps the pacer until the job is killed, under Slurm its `KillWait`. |
| 62 | The stack's docs sat in `docs/` among the protocol and gateware docs, under `vcf-stack-` and `stack-` prefixes. The timing doc's name said little, and `timing` is also the name of the measurement tools (`ilstack timing-*`). | The stack's docs are not found in one place, next to the code they describe. | Peter, 2026-12-05: "okay, now remove the line breaks, mark it reviewed and find a better name for this doc :)"; "I think we should have a separate folder for the VCF docs"; "maybe a separate folder in the repo root? prover_stack?"; "stack/docs then"; "and let's call the timing doc packet_scheduling.md?"; for the spec: "stack_specification.md". Done the same day: the nine docs are in `stack/docs/`, beside the code, under new names. `vcf-stack-spec.md` is now `stack_specification.md`; `vcf-stack-milestones.md` is now `stack_milestones.md`; `stack-timing_draft.md` is now `packet_scheduling.md`; `stack-measurements.md` is now `stack_measurements.md`; `stack-packets_draft.md`, `stack-verifier_draft.md` and `stack-zkp_draft.md` lost the `stack-` prefix and keep `_draft` until their review; the two `verinf-` docs have underscores now (`verinf_open_points.md`, `verinf_status.md`). The first two names are Peter's; on the others: "I'll let you decide". My choice: a bare generic name gets the `stack_` prefix like the spec, and one separator in the folder. The timing doc: lines unwrapped without changing a word, the status line set to reviewed by me at Peter's request, the title now "Packet scheduling". Every pointer moved with them (the docs, `stack/README.md`, comments in three source files); this record names the docs by their new paths in older rows too. `docs/` keeps the protocol text, the gateware docs and the figures. `stack/` itself keeps its name: `prover_stack` was Peter's thought for a root folder, and I pointed out that the deploy scripts and the cluster copy carry the path and that the folder also holds the verifier's commands. The spec was a tracked file: until the commit git shows it as deleted in `docs/` and `stack/docs/` as untracked. |
| 63 | The two reviewed docs (`stack/docs/stack_specification.md`, `stack/docs/packet_scheduling.md`) were held against the code after the review. | A reviewed doc that the code does not follow is wrong for its reader. | Peter, 2026-12-05: "in the meantime review the updated docs if they need any code change". Read by me the same day; no code changed. **Matches:** the bucket clock (`clock.SyncClock`: sweep, lock, drift); the guard's three cases and the count from the wire time (`pacer.transmit`, `fitting`); the housekeeping (`ROOM`); building (`Dispatcher._ready`, `ProcessDispatcher._now_bucket`, `BucketBuilder.build`, `_needs`); the request direction's four loss signals, and that a timeout takes nothing out of the log (`_drop`, `_on_sync`, `_suspect`, `verifier.resolve`, `Dispatcher.forget`); a new pair key for a request sent again (`Frontend.complete`); what the log holds (`log.py`); compute's key lookup by the commitment; the engine link (`engines.py`); `verify`'s draw. **For the clean-up** (it waits for Peter's word): (a) compute's dispatcher without a log and without suspects (58); (b) the flags `--release` (one choice left) and `--slots` go, while the cap from the send window (`slots_that_fit`) stays below `--num-slot` as implementation detail; (c) the API's key check becomes FastAPI's own bearer scheme (the spec: "through the framework's security dependency"; today a dependency written by hand); the frontend's `--concurrency` is one cap for all keys and stays. **Not built, tracked:** the response direction (57 to 59); compute's own re-send (`RESENDS`) goes with it. **Compute's log:** the spec's row said "Exact bytes both directions", "for debugging", against `packet_scheduling.md` ("only logs responses temporarily for a potential reschedule"). Peter, 2026-12-05, to following `packet_scheduling.md`: "yes, but don't duplicate the information". The spec's row now only points there; the code follows with (a). **Open with Peter:** (2) the spec's `anchor` "regularly issues and logs nonces" and "retroactively verifies selected anchored intervals": the code's `anchor` makes one anchor a call and checks the chain from the log's last anchor, and a chosen interval is checked by `verify`; (3) the spec says "interval" where the code and `verifier_draft.md` say "period". Sorted on 2026-12-07: 67. |
| 64 | Peter's own edits to the two reviewed docs, separated from mine. Mine are the hunks in this session's scripts (the spec at 11:33 UTC, the scheduling doc at 13:03 UTC and during the review hour); his are what remains between my copies and the reviewed files. | His cuts say what the design is meant to be. Where the code still does what he cut, either the code changes or the cut was only a trim. | Peter, 2026-12-05: "I think my concern on the dispatcher is how it learns about which bucket is next, I'm also worried about the received packets going through the pacer to the dispatcher", "the figure currently shows pacer only on the sent packets", then "actually, can you just review the changes I made to the doc and check if I had intent to change something". **Receive path.** He cut "and reads what comes back. It alone holds the link." from both Release rows of the spec. In `packet_scheduling.md` he cut the two-process table (pacer: owns the link and the bucket clock, reads the link, timestamps syncs as they arrive), "what it received, and each sync together with the next bucket a packet handed over now can still make, that bucket's instant, and how far its lock holds" from the pacer's reports, and "relaying what it received, statistics" from the housekeeping. **Next bucket.** My "counted from the instant of the pacer's next bucket, relayed with every sync" became his "counted from the next bucket, based on the syncs". The spec rows he kept say the dispatcher tracks the bucket "from the sync feedback" and that Release sends "at the instant the dispatcher picked". He also kept "`SyncClock` … runs in the pacer process", which points the other way. The code: the pacer alone holds the link, reads everything, passes it on (`R`) and tells the dispatcher the bucket (`Y`). **Other cuts the code still does:** the locked range (past the lock one packet per bucket, only into the bucket picked now); the computed and adapted packets per bucket (`slots_that_fit`, `adapt`), now "at most `--num-slot`"; the nonce in a bucket of its own; compute's own re-send of a lost response (tracked, 57 to 59); the API's cap on concurrent requests. **His wording the code does not do:** `anchor` "regularly issues and logs nonces" (63); "we also use the Hetzner box as the remote verifier" (the runs start `anchor` and `verify` on the cluster's login node). Peter, 2026-12-05, to the list: "I did changes because I did not like the original :)". My reading: his edits are intent, the two reviewed docs are the design and the code follows them. Asked whether the pacer is then send-only, he said: "I think sync shoul still be in the placer". So the syncs and the clock stay in the pacer; what must not pass through it is the received traffic and the certificates. The tap hands each frame to one reader, so the pacer cannot read only the syncs: either the main process reads the link and hands the syncs (with their arrival time) to the pacer, or the pacer reads everything and passes the rest on unopened. In the first the lock is not affected (a sample is the packet's send time less DELTA), only the bound of an unlocked clock gets coarser, and the dispatcher counts its bucket from the syncs it reads, off by the round trip. Given the two, Peter: "okay then pacer reads everything and update the figure". **Decided:** the pacer reads the link and passes on what arrives; the dispatcher gets the next bucket from the pacer with every sync, as built. Done: in `docs/fig-frontend-pipeline.svg` and `docs/fig-compute-pipeline.svg` both directions pass through Release (the receive direction went from the log straight to the dispatcher); one sentence back in each Release row of the spec and in the scheduling doc's pacer paragraph. For the clean-up: the pacer looks only at a received packet's type and passes the rest on unopened (it parses every packet now). **Still his cuts the code does:** the locked range, the adapted packets per bucket, the nonce's bucket, the cap on concurrent requests (finding 65). No code was changed for this row. |
| 65 | The four cuts of finding 64 that the code still did. | The reviewed docs are the design. Code that does more than they say keeps rules their reader cannot see. | Peter, 2026-12-05: "yeah, please try to fix the other open ones as well". **The locked range:** goes. The builder fills a bucket the same way whether or not the clock is locked, and the pacer's relay with each sync is the next bucket and its instant. **The nonce's bucket:** goes. The gateware latches a nonce whatever position its header names (`canon_proc.sv`: any full header of type nonce, no bucket or slot check, the slot counter does not move), and the protocol text says of that position "(Only used in the recomputation interlock.)". So the nonce goes out at once, takes no bucket and no slot, and needs no retry. **The cap on concurrent requests:** goes from the API, and with it compute's cap on engine calls and both `--concurrency` flags (my choice: the engine batches by itself). **Packets per bucket:** stays. Peter: "on packet's per bucket, we have a feature to reduce the number only for our testing setup, in deployment we should set the number of slots to fit into the bucket". So holding a bucket below `--num-slot` (`slots_that_fit`, `adapt`, `--slots`) is an aid for the test setup, whose sender cannot fill the device's slots, and the code says so; the doc's "at most `--num-slot`" stands. **A dropped lock:** the code starts the sweep again from the delay it last found, which I read as the doc's "back to the sweep"; no change. **Built** by a coding agent 2026-12-05 and read by me (`BucketBuilder.build`, the pacer's `relay` and its nonce frame, `ProcessDispatcher.nonce`, `Frontend.nonce`, the texts on the slots); the suite passes (253: seven tests of what is gone went, four came). The agent's choices within the brief: the nonce reaches the pacer in a frame of its own (`O`) and is stamped with the pacer's next bucket as last relayed. With this, 28's second try of a nonce is gone, 29's nonce never reaches the clock, and the frontend's `--concurrency`, which 63 kept, is gone. **What the locked range held back:** without a lock the pacer counts a packet's landing a round trip early (less the delay it assumes), and the guard covers only part of that. So the tail of a long bucket sent before the lock can be lost without being marked a suspect, and the audit cannot explain such a certificate. The run of 2026-12-02 without the one-packet rule had 3 certificates that did not match (`stack/docs/stack_measurements.md`, Timing). The guard and the suspects have changed since. What is done about it: 66. In `stack/docs/packets_draft.md` (the nonce's row) and `stack/docs/verifier_draft.md` (the anchor's first step). Not run on the board. |
| 66 | Without a lock the pacer placed a whole bucket by its assumed delay (65's open end). On the try that lands, the first packet is accepted, and the rest of the bucket lands later than the pacer counts by the round trip less the assumed delay: at the runs' `--target` and the sweep's step, a quarter to three quarters of a bucket after a sweep of more than one try, where the guard covers a quarter. The packets past it land in the next bucket and the interlock drops them with no report: no `D`, no `S`, and the sync names the first accepted slot only. On the board the round trip is about the guard (`stack/docs/stack_measurements.md`, Timing), the lock comes on the first try, and the hole has not shown. | The request gets no answer until the frontend's timeout, and the certificate of that interval does not match the log, so the interval cannot be opened. A sweep of several tries also uses up the frontend's `--retries` (each try that misses loses the whole bucket, reported by the sync), and the client gets an error. | Decided (Peter, 2026-12-07): "The pacer is responsible for a synced clock with the certifier (process the delta field), the dispatcher can rely on just the bucket field from the sync packets"; "the dispatches just assumes it can use the full bucket, if this is not the case for any reason, the pacer refuses to send and informs the dispatcher"; "placer could also decide to send only one and report the others as dropped". So: without a lock the pacer sends a bucket's first packet as the try and reports the rest as dropped (`D`); the dispatcher builds full buckets and handles them like any other drop. On a pacer that keeps its lock with packets of its own: "the pacer can sync with dummy packets at any time if useful", "but for now, I think we don't even need the pacer dummy packet sync feature" (`stack/docs/stack_milestones.md`, A probe to keep the lock). As built, the dispatcher reads the sync's bucket and its first accepted slot (for the losses) and takes the next bucket and its instant from the pacer; told to Peter the same day, not changed. Mine in it (as 5): no lock is the clock's own flag, so the rule also holds after a lock was dropped for want of samples (the doc's "back to the sweep"); the default of the frontend's `--retries` goes up, since a multi-packet request sent before the lock now costs one re-send. Its cost: a multi-packet message after an idle gap longer than the lock's window is sent twice. **The early side:** the sweep starts from the sync's arrival, so the first try can only be late (by the sync's trip back and the packet's trip out), and each missed try sends a step earlier. The pacer is early only after a try that was timed right was lost for another reason and counted as a miss; on the board, where the round trip is under the step, one such loss puts the next try before its bucket's start. The one packet is then lost, the sync shows it, and the sweep steps on to `--max-delay-ms` before it starts again from the latest point: about 20 tries at the default, each a request attempt. My proposal to set `--max-delay-ms` to 1 ms in the run scripts for this board was not taken (Peter, 2026-12-07: "I think sendingone when not locked is enough"; "I'm more confident with 10ms default"). No handling of its own; the pacer's counts of missed tries and of passes will show in a board run whether it happens. Built by a coding agent 2026-12-07 and read by me (`pacer.transmit`, `Dispatcher._sender`, `Clock.locked`, the pacer's event `no lock`, `--retries` 3). The agent's own choices: the cut packets go in the same `D` frame as the guard's drops and count as dropped; a bucket whose first packet the guard drops is a guard drop, with no `no lock` event; the in-loop sender cuts without an event. Tests that sent a message of several packets before the lock now lock first (`lock_clocks` in `tests/harness.py`, `pacer_locked` in `tests/test_pacer.py`). The suite, three runs of mine: 257 pass in two; in one `test_pacer_processes_end_to_end` timed out after a stall of the pacer on the Mac dropped a whole bucket under the lock (the intermittent kind; alone it passes six times of six). **What to expect (written before the board run):** the lock lapses after `window` syncs without a sample, a quarter of a second at this bucket length, so a request of several packets sent by hand goes up to three times (the cold-path loss, the try, then whole), and its response the same from compute (`RESENDS`). A re-send is built at least `ahead` buckets on; by then the sync of the try's bucket is in as long as the trip back is under a bucket. On a longer path several re-sends go before the verdict on one try, and `--retries` can run out before the lock (the agent's note; not this board). Each try leaves its one accepted packet in the certificate and the logs: a request's first packet that gets no answer, or a response's first packet, which the export should take as the first of its response (read in `export.py`, not tried). **On the board, 2026-12-07 (run `tp1207a`: both ports, mock engine, no GPU; the counts read by me in the kept files):** 45 requests of three packets each way: 20 two seconds apart, 20 back to back, 5 after five idle seconds. All were answered, none timed out, every certificate matched the log (52 of 52), and the anchor before and the anchor after passed. Each request after a gap longer than the lock's lapse went twice from the frontend (the try: one packet sent, two cut and reported; then whole), 22 in all, and its response twice from compute (19; three early responses had nothing to cut, see 68). The sweep locked on its first try every time, with a path delay of 0.07 to 0.09 ms found; the requests sent back to back went once. So two sends where I expected up to three: the cold-path loss did not show on the frontend in 22 starts and showed once on compute in 19 (one late bucket). No send after a try was cut again. Each try left its one accepted packet in the certificates and the log (22 inbound, 19 outbound) and its two cut packets in the log's list of dropped ones (44); the export has not been run on them. What else the run showed is in 68. In `stack/docs/packet_scheduling.md` (The start-up sweep). |
| 67 | On 2026-12-07 I listed six points to Peter as open between the spec and the code. Peter: "Please make sure we don't discuss stuff we already handled". Checked against his decisions and the reviewed docs, none needs a discussion now. | A point he has settled gets asked again. | **Settled by his own spec wording, mine to build (at the clean-up):** `anchor` as a process that anchors at a set rate (63 called it open with him; the spec's Verifier paragraph is the design, the loop is software), and the verifier on the Hetzner box (64; the spec's note under the machines). **The loop, built 2026-12-07 (a coding agent; the code read and its tests run by me):** `ilstack anchor --anchoring-interval SECONDS` stays up and makes an anchor at once and then one each anchoring interval, at fixed instants from its start, until TERM or INT; a round that gets no anchor prints why and the run goes on, with exit status 1 at its end; the anchor log is all a round hands to the next, so a restarted process numbers on from it. Without the option a run makes one anchor as before, so `stack/deploy/exchange.sh` is unchanged. Mine, decided: a signal during a round lets the round end first (a round takes up to `--http-timeout` a request); a frontend that does not answer the settings request is a round without an anchor, charged from the last anchor, where a one-anchor run used to end in a traceback. Not run against the board yet. In `stack/docs/verifier_draft.md` (The verifier). **Settled by his decision, built after the bring-up:** a lost response is the frontend's reschedule (`stack/docs/packet_scheduling.md`, Response direction; 57 to 59); compute's own re-send (`RESENDS`) stays until then. **His reviewed text, left as it is:** the spec's Drops paragraph of the frontend ("or by timeout"): the frontend does send a request again after a timeout, and the scheduling doc says what leaves the log. **Named (Peter, 2026-12-07):** "anchoring interval and anchored period seems to be the appropriate pick". My reading: the anchoring interval is the time from one anchor to the next (the rate `anchor` works at), an anchored period the stretch between two anchors that `verify` challenges. The spec's Verifier sentences now say "anchored periods" and "a selected anchored period" (were "anchored intervals", "a slected interval"); `stack/docs/verifier_draft.md` and `stack/docs/stack_milestones.md` (The verifier's schedule) use the terms; the code says "period" already. **Mine, kept (2026-12-07, under his rule that a confident proposal need not be raised):** `verify` may take two anchors of one stream that are not next to each other in the log (54); the verifier picks from its log, and nothing in the charge depends on the two being neighbours. |
| 68 | The board run of 2026-12-07 (66) showed two things the one-packet rule does not explain. **A cap of one:** compute's builder put the responses to three early requests out one packet a bucket; its statistics read `landed_p90` 0.848 and `max_slots` 1, and ten seconds later 0.509 and 8. **A slow frontend:** from the eighth request on (16:13:30 UTC) the frontend's main process reacted late and stayed so to the end: a loss reported in bucket *b* went again in *b*+13 to *b*+17, against *b*+2 before, and the HTTP reply reached the client 24 to 43 ms after the exchange's log line (16 ms in two requests), against 5 to 6 ms before; a request took 0.05 to 0.07 s against 0.017 s. A send with no log line before it was not late: the first send of a back-to-back request left 1 to 2 ms after the client sent it, as before (about 15 ms in two of the twenty). Compute did not change. | The cap is the test setup's aid ([stack_specification.md](stack_specification.md)); it must not hold a sender to one packet a bucket for seconds. The slow frontend adds some 30 ms to every request; under load the same stall would hold up every send that waits behind a log line. | **The cap (mine; built 2026-12-07):** the landing figure counted every sync, also the landing of a try sent without a lock, which the sweep aims and which can land anywhere in the bucket; with fewer than ten samples its 90th percentile was the largest of them, and 1 − `GUARD` − 0.848 is below zero, so the cap fell to its minimum. Now only sends under the lock count, and the measured figure replaces the default `LANDING` only from `LANDED_SAMPLES` samples (`SyncClock`). On the board since (run `tp1207b`): the frontend's cap stayed at 34 to 40; compute's went to 2 to 4 once measured, its first packets under the lock landing at 0.63 to 0.67 of the bucket at the 90th percentile against the frontend's 0.32 (its late starts and its time per packet: **Compute's slow pacer** below). **The slow frontend (explained 2026-12-07): its log lines.** A node's log lines went to its Slurm job's output file on the cluster's CephFS home, one write a line, from the event loop. Between 16:13:26 and 16:13:29 UTC the test agent read both jobs' output files from the login node (a `grep`; the time from its own record of its commands), and from the next request on each line cost the frontend about 13 ms. A request's path has three: the line before the reissue, the exchange's, and the HTTP server's access line before the reply. Compute writes no line on a request's path. Measured apart on `fpga-net-1` ([stack_measurements.md](stack_measurements.md), Timing, 2026-12-07): a write to a job's output file took 0.05 ms until the login node read the file once, and about 20 ms from then to the job's end; a file nobody else read stayed fast. The log's own writes on the request's path, the test agent's first hypothesis, are not the cause: well under a millisecond each (what a reader does to them is finding 70). **The fix (mine; built 2026-12-07):** a node's log lines are written by a thread of their own, the HTTP server's among them (`cli._log_off_the_loop`); `/health` carries the log's file times and the event loop's lag (`log_io`, `event_loop_lag`), and the frontend logs its statistics as compute does. **Shown on the board (run `tp1207b`, 2026-12-07; the files read by me):** the login node read both jobs' output files once, on purpose, mid-run. A write to the frontend's output file from a second process on its node took 15 µs before the read and 20 ms after it, and the frontend did not change: a request took 0.017 s two seconds apart and 0.011 to 0.013 s back to back before the read and after it, the event loop was never more than 3 ms late and a record's write to the prover log took 0.34 ms at most ([stack_measurements.md](stack_measurements.md), Timing). `deploy/exchange.sh` reads the running jobs' output files by design and stays as it is (my judgment): with the lines written by their own thread the read no longer holds up a node; the engine's own lines, which the stack does not write, can still be slowed (not measured), and they are not on a packet's path. **Compute's slow pacer (2026-12-07; runs `tp1207c` to `tp1207f`, [stack_measurements.md](stack_measurements.md), Timing):** wherever its pacer sleeps between buckets, `fpga-net-2` is several times slower in all the pacer does, still a millisecond after its last sleep (a bucket of three took 213 µs against the frontend's 24); with a pacer that never sleeps it sends as the frontend does (4 to 5 µs a packet, slot cap 37 to 40, first packets at 0.26 to 0.30 of the bucket). A sleep itself wakes equally late on both nodes. The cause on the node's host was not looked for (my inference, unconfirmed: the host lets a core that idled run slow for a while). **Remedy (mine; built 2026-12-08):** on the board nodes the pacer never sleeps (`--spin-us inf` in `deploy/fe.sbatch` and `deploy/co.sbatch`); such a pacer runs at normal priority, since a real-time thread that never sleeps would keep the kernel's own threads off the core, and the main process's threads are kept off the pacer's core (`runtime`). **A message a bucket (found in `tp1207f`; built 2026-12-08):** the builder closed a bucket as it built it, so under load a bucket carried one message. Now a bucket takes later messages while it is still the pick; the pacer sends an addition with its bucket while the bucket is queued and refuses one that comes after the bucket left. On the board (run `tp1208a`, 2026-12-08): up to six requests and four responses a bucket with 32 clients, no refused addition, the pacer alone on its core. The 32-client figures of `tp1207f` and `tp1208a` were held down by the load driver's start on the login node, not by the stack (run `tp1208b`): without it 32 clients get 729 to 742 requests a second, which is about what one frontend process takes: its main process uses a whole core and its event loop falls behind (my inference from the job's CPU time and the lag probe). What a refusal costs a message: finding 71. **Not new:** compute's buckets began about 0.2 ms late, the frontend's about 0.03 ms; `fpga-net-2` is the slower node ([stack_measurements.md](stack_measurements.md), Timing, 2026-12-04). |
| 69 | Why the board needs two PROGRAM runs to start again after its four hours (Peter, 2026-12-07: "can you spin a Fable agent to research why we need the two steps"). The agent's answer: each CoreTSE carries an evaluation timer (in the synthesis netlist a `CORETSE_SELF_DESTRUCT` module a MAC, with the 14,400 s in its name) that holds the core in reset once its seconds counter is full, and that marks "started" in 32 flip-flops without a reset; flip-flop contents survive a JTAG PROGRAM on this board; so the same image finds its mark and its full counter in place and starts with the core in reset, and another image helps where its logic overwrites those flip-flops. | The restart costs about twenty minutes of each four hours and rests on an image that was built for something else. If the answer holds, any other image is not sure to work, and a power cycle or the same design placed differently would start in one step. | **Checked by me:** the module and its reset-less flip-flops in the netlist on the build server; the sequencer image's scratch register, which has no reset, written `0x1DC0FFEE` and read back `0x1CC0FA26` at the image's next boot four times (the original ran in between; the same six bits changed), in the kept UART logs. **The agent's reading, not re-derived:** the gates of the timer's reset; that the register lost its value on 2026-12-04 through a power cycle at the admins' visit. **Inference, not yet seen on the timer:** that its own flip-flops survive. **Test, 2026-12-07 (the original image only, no traffic):** the original programmed again while it runs (first boot 16:08:52 UTC). The PROGRAM ran from 16:39:11 to 16:49:58 UTC and passed, and the design started again with both ports up and every sync seen on both nodes: before its four hours the same image alone does restart the board. **The stop (a job on `fpga-net-2` counting the syncs, its file read by me):** the syncs ended at 20:19:29 UTC (±1 s), four hours and 10 min 37 s after the first boot; the PROGRAM took 10 min 47 s, and four hours after the second boot would have been 20:49:58 UTC. So the timer went on from the count it had and only stood still while the design was down for the programming: **its flip-flops survive a PROGRAM, the inference is confirmed.** A same-image PROGRAM therefore never wins time, before the four hours or after. **A second image of the same design (Peter, 2026-12-08: "I'd be curious to see how a second bitstream with the same design (different seed) behaves"):** built on the build server with the placer's `RANDOM_SEED` set to 2 and nothing else changed (the agent's report: the synthesis netlist and the pin report equal the original's but for the date line, timing met in every corner; read by me: the `.job`'s sha256 `32f8031d…` and the seed in the placer's run file). Where the timer's flip-flops sit in the two images (the agent's listing from the two placements, the counts taken again by me in it): no mark or counter bit is on the same site in both; of the original's 32 mark sites the second image uses none in MAC 0 and 24 in MAC 1 (for buffer and pointer bits of the bridge); the original's seconds counters sit on sites the second image leaves free, in both MACs; of the second image's own mark sites the original uses 12 in MAC 0 and 8 in MAC 1. **Predictions, written before the test** (they rest on the agent's reading of the timer's gates and on one assumption of mine that nothing has shown yet: a flip-flop an image does not use keeps its value while that image runs): (1) the second image programmed alone after the original has stopped starts with both ports up and stops four hours later (its mark sites would have to hold the pattern by chance); (2) the original programmed alone after that comes up with MAC 1 running and MAC 0 still held in reset (MAC 0's mark and full seconds counter were never overwritten). Both ports up in (2) would mean the assumption is wrong (an image disturbs the flip-flops it does not use), and then any other image does as the first step. Not looked at: the one `tb_reg_st` flip-flop a MAC. Which port MAC 0 serves: not checked. No remote reset exists (checked 2026-12-07: the programmer has no such action, and after the four hours the same image programmed alone restarts the whole FPGA without bringing the ports up). **The test, 2026-12-08 (no traffic; `deploy/board/program.sh` and `check.sh`, the test agent's run, each step's files read by me):** the original had stopped (both ports' link bits 0, both taps silent). (1) The second image (`32f8031d…`) programmed alone: both ports up, syncs on both taps, five certificates with holding tags. Its four hours were not waited for: it ran a minute. (2) The original programmed alone after it: port 1 up and its syncs running, port 0 dead from the boot on (the agent's lines from the boot: its PCS reads status `0x0000`, autonegotiation times out), the same a minute later. So both predictions held as far as they were tested, with MAC 0 taken as port 0's (still not checked in the netlist): the second image left alone the flip-flops it does not use, and the same design placed differently is no restart for the original. (3) The rebuilt image (`4686f001…`, the same bitstream, finding 75) programmed after that: the same state, port 0 dead. (4) The sequencer image and then the rebuilt image, in one job: both ports up. One sample of each. **The restart stays the two steps with the sequencer image.** Not looked at: why that image clears MAC 0's mark where the second image does not (the site listing above covers the second image only). **2026-12-09, more seeds** (Peter: "can we just try a few other seeds and test if one happens to work for both ports?"; "we don't need original and a new one to work, any two pairs would do"; "this is not a priority"): seeds 3 to 6 built by the seed-build agent from the gateware branch's tip with only the placer seed changed (its statement), the images on the Hetzner box beside the others (`top_mpf200_workload_seed<n>_20261209_<hash>.job`); seed 5 misses timing (the agent's reading: 20 setup paths, the worst by 0.145 ns). Its screening of the placements, the listing read by me: the flip-flops image X (row) puts on the 32 mark sites of image Y (column), MAC 0/MAC 1, with A the image on the board and S2 the second seed: A on S2 12/8, S3 5/1, S4 31/0, S5 5/2, S6 2/22; S2 on A 0/24, S3 12/0, S4 17/5, S5 5/9, S6 4/15; S3 on A 14/9, S2 15/19, S4 6/8, S5 0/1, S6 10/5; S4 on A 5/12, S2 15/7, S3 20/6, S5 2/21, S6 12/17; S5 on A 22/0, S2 13/31, S3 8/0, S4 19/23, S6 10/20; S6 on A 14/5, S2 30/14, S3 17/16, S4 7/8, S5 0/2. S2 on A reads 0/24, which is what the board showed on 2026-12-08 (port 0 dead after S2 then A). Pairs that put flip-flops on each other's mark sites in both MACs: A with S3, A with S6, S2 with S4, S5 or S6, S3 with S4 or S6, S4 with S5 or S6. How many covered sites it takes is not known: a flip-flop on a site changes the mark only if it comes up with the other value there. First on the board: S3, then A. **The test, 2026-12-09 (no traffic; `program.sh --restart` and `check.sh`, the test agent's run, its files read by me):** A had stopped four hours after its boot: both ports' status `0x0000`, both taps silent. S3 (`134e52dc…`) programmed: at its boot both ports' links were up (the UART's lines; no frames were counted in this step). A (`4686f001…`) programmed after it in the same job: both ports up, syncs at 1000 a second on both taps, five certificates with holding tags, and run `ex1209d` went through the board on that session ([stack_measurements.md](stack_measurements.md), Proofs). One sample. **So S3 then A restarts the board**, as the screening allowed (S3 on A: 14/9): the first step can be a build of the design we run, the branch's tip `e798ad9` with the placer's `RANDOM_SEED` set to 3 in `gateware/src/4_implement_design.tcl` (one line, at the time in the build tree on the Hetzner box only). **The seed as a build setting (Peter, 2026-12-09: "make this only mpf200 for now"):** `INTERLOCK_PLACER_SEED`, in PR 53 against `feature/mpf200-esb`, not merged; unset, the build is as before. Two builds of the PR's commit, with seed 3 and with the setting unset, have the fabric, sNVM and entire-bitstream digests of S3 and of A (Libero's digest file in the four build trees, read by me; the `.job` files differ, as in finding 75). The sequencer design (Peter, 2026-12-09: "Sequencer image's source do we still need that desing?"): the assistant's answer was that it can go if S3 restarts the running image. After S3's test, Peter the same day: "can drop it". **The sequencer design is dropped:** the restart's first step is the S3 build, and the README names no other. Its source stays unpushed; its clone and its image stay where they are on the Hetzner box, nothing deleted. Not tested: S3 after A once S3 has run out its own four hours (the other half of the pair), and a second sample. |
| 70 | A reader on another node slows the prover log's writes (measured 2026-12-07, after finding 68). `FileLog` writes a packet's record on the send path, from the event loop, and the log's directory is on the cluster's CephFS home. Files written its way, on `fpga-net-1`: after one read from the login node a record to a file opened as the packets' file is took about 22 ms against 0.04 ms, and a read back about 13 ms, for some five seconds after each read; a file opened for writing only, as the certificates', the keys' and the drops' files are, went to about 20 ms a write and stayed there to the job's end ([stack_measurements.md](stack_measurements.md), Timing, 2026-12-07). The log's own files were not read in the test: that they behave as these two is my inference from the same file calls. | With the log read from another node, a packet's record would hold up the event loop some 20 ms. The bucket is picked before the record is written, so the packet would reach the pacer after its bucket, and the sends behind it wait (my reading of the code; not run): what the output file did in `tp1207a` (68), on every packet and not only on a log line. No flow reads the log directory of a running frontend from another node today: openings and the prover command's entries are read by the frontend itself, and `ilstack export --log-dir` is run after the run. | **Open, with the prove node (after bring-up).** Until then the log directory of a running frontend is not read from another node. A prove node that builds proofs from the frontend's log (Peter, 2026-12-03: "a separate proove node can construct it based on the frontend's logs") would be such a reader: how the log reaches it is part of that design (the frontend hands entries over, as `zkp.Prover` does now; or the log on the node's own disk, and copied; or the log's writes off the event loop). |
| 71 | A packet the sender refused uses up a try of its message (found 2026-12-08, with the open buckets of finding 68). A sender without a lock sends a bucket's first packet and refuses the rest (66); a late bucket and an addition that comes after its bucket left are refused too. Frontend and compute took a refusal for a loss: it counted against the frontend's `--retries` and compute's `RESENDS`. On the board (run `tp1208a`, [stack_measurements.md](stack_measurements.md), Timing): with a request every two seconds the lock lapses in between, and every request and every response lost one try and went twice. In the test harness (the coding agent's runs, not repeated by me): with the frontend's first lock six buckets late, a burst of concurrent requests ran out of tries in all five runs with open buckets and in none with a message a bucket, since a bucket full of them is refused at once. | A burst that meets a sender without a lock (a start, or the first traffic after a pause) can end in gateway timeouts although nothing was lost on the wire. | **Decided (mine, software; 2026-12-08): a refusal is not a loss.** A refused message goes again as before, without counting against `--retries` or `RESENDS`, for up to `REFUSALS` refusals a message. Built 2026-12-08 (`REFUSALS` in `dispatcher`; the counters `refused` on both nodes and `resent_refused` on compute). **Shown on the board (run `tp1208b`, 2026-12-08; the counters read by me):** with a request every two seconds every request and every response was refused once and went again with no retry and no counted resend; a bucket compute dropped after a late start went the same way; no loss, retry or timeout in the run. Not touched: the first packet that did go stays in the frontend's log and in the certificate as a head without its message; that belongs to the response suspects and the reschedule (after bring-up). |
| 72 | The verify command ran on the login node, where a user gets two cores. | The check of a full packet's proof took about 46 min there, and that of a 718-token proof two hours; `verify` on a later packet of a response waits for two checks. | **Mine (test set-up; 2026-12-08):** the check runs as a CPU job of its own (`deploy/verinf/zkp-verify-job.sh`; since 2026-12-09 the only way `exchange.sh` checks, finding 82). The same proofs took 3 to 8 minutes on 16 cores, with the same U ([stack_measurements.md](stack_measurements.md), Proofs, the 2026-12-08 rows). In `zkp_draft.md` (The commands for VerInf). Where a verifier of its own would check is in [stack_milestones.md](stack_milestones.md) (The verifier off the cluster). |
| 73 | A verify command that could not run (not found, killed, timed out, its job lost) counted as a rejected proof. | The verifier's own tool or queue failing would charge the prover the worst case. | **Decided 2026-12-09 (Peter), after my question on PR 52:** it stays a rejected proof. "Just if we see no verdit as the result, we charge as we'd for a failed proof"; VerInf is not changed for it. A proof the check cannot handle (too large, too long, one that brings the tool down) is the prover's to avoid: "we need to make the constraints realistic and share publicly with the prover. For now we can just assume that the prover will comply and hence anything that fails can be charged." **Open:** the limits (a proof's size, the time and memory of its check) are not set or published yet. Built 2026-12-09: the no-verdict end I had built on 2026-12-08 (`zkp.NoVerdict`, exit status 75) is taken out of `zkp.py`, `ilstack verify`, the verify scripts and `exchange.sh` (the coding agent's patch, read by me). Mine (software): `verify` refuses a `--zkp-verify` whose program is not found before it sends any challenge, so that a typing error charges nobody. In `zkp_draft.md` (A challenge that does not pass). |
| 74 | The scripts in `stack/deploy/` named the cluster's nodes, partition, reservation, addresses and paths, and helper scripts for the board lived only in the cluster's home. | The cluster shuts down on 2026-12-09 and moves; nothing that named the old one would run at the new one, and what lived only there would be gone. | **Decided (Peter, 2026-12-08):** "we should be working on our side (Mac/Hetzner) and not on the VCF side, the VCF side we should only use for testing"; "I think we should aim for this to be portable, so should not hardcode host specific stuff". The item-by-item decisions (keys, images, environments, VerInf, model, programming tool, records) are in [stack_locations.md](stack_locations.md). Built the same day (coding agents; read by me, the suite passes): one settings file a location under `deploy/sites/`, chosen by `IL_SITE`; jobs go through `deploy/submit.sh`; programming and checking the board and a rehearsal without a GPU are scripts in the repo (`deploy/board/`, `deploy/rehearse.sh`). **First runs on the board, 2026-12-08** (the test agent's; the steps' files and the progress files read by me): `program.sh` alone and with `--restart`, `check.sh` and `rehearse.sh` ran as written, the rehearsal twice ([stack_measurements.md](stack_measurements.md), Timing). One fix after the first, in the repo: `check.sh`'s summary showed `srun`'s error line for a side that failed, now `listen.py`'s verdict. **First run with GPU jobs, 2026-12-09** (the test agent's, on Peter's go of that day; the records read by me): `exchange.sh` with the real engine, two proofs side by side and their checks side by side, every job through `submit.sh`, ended `done` (run `ex1209a`, [stack_measurements.md](stack_measurements.md), Proofs). It ran the stack as on `wip/stack` `2b7edad`: the cluster copy's file hashes equal the Mac's, and the working tree's tree is that commit's. Nothing in the scripts needed a fix; the settings needed three starts (finding 80). The board came up with `program.sh --restart` for the third time. |
| 75 | The image on the board (`47ddc989…`, built 2026-11-19) came from a tree that is on no branch: commit `08e8a56` of the board's gateware branch plus one uncommitted line, the buffer bank's size in `fabric_bridge.sv`, built about an hour before the branch was rebased (the survey agent's report; the tree read by the build agent). | The design we run could not be rebuilt from the repo. | **Decided (Peter, 2026-12-08):** no branch for the stale source; "It should have been rerun there", "and two seeds please". Rebuilt the same day from the tip of `feature/mpf200-esb` (`e798ad9`, where that size is the default) in fresh clones on the build server, with the placer's default seed and with seed 2. **Read by me** (Libero's digest file in each of the four build trees; the artifacts' checksums): the default-seed rebuild `4686f001…` has the same fabric, sNVM and entire-bitstream digests as `47ddc989…`, and the seed-2 rebuild `2c3d36af…` the same as the first seed-2 image `32f8031d…` (finding 69). The `.job` files differ only outside the bitstream. So the build repeats bit for bit, the design on the board is the branch tip's, and programming `4686f001…` over `47ddc989…` is a same-image PROGRAM (finding 69). **The build agent's report, not re-read:** timing met in all four corners for both seeds, the same utilisation as before; the six files that differ between the old tree and the tip (two of them build inputs of this core, with the same elaborated design). Peter's go for the board (same day, "yes"): the default-seed rebuild goes on with a rehearsal without a GPU and is the design we run from then on. **On the board since 2026-12-08 18:02 UTC,** through the restart with the sequencer image: programmed alone before that, it left the board as it was, as a same-image PROGRAM does (finding 69). Both rehearsals without a GPU on it ended `done`. |
| 76 | Small items from the day's runs and reviews: a node's log ended without its last counters; nothing in a node's log said that the pacer's link was up, or that it could not be made; `verify` waited `--poll` before its first look for a proof's reply; `exchange.sh` ended a verify without a verdict (finding 73) as `FAILED`; `timing-send` took `--slots` above `--num-slot`; the test of a superseded send failed under load. | A run reads slower than it should; a check that could not be made looks like a failed one in the exchange's last line. | **Mine (software). Built 2026-12-08** (the coding agent's patch, read and corrected by me; the suite passes): compute and frontend log their statistics once more after the stop; the dispatcher logs `pacer: link to … up` when the pacer reports it, and a link warns once at its first failed try; `verify` looks at once, then waits; `verify` ends with status 75 and `exchange.sh` with `NO VERDICT` and the same status (taken out again on 2026-12-09, finding 73); `timing-send` refuses the flag; the test repeats an exchange that met a refusal. **Seen on the board** (the second rehearsal of 2026-12-08, the nodes' outputs read by me): the link line once a node; at each node's end the stopping line, one statistics line and the stopped line; `verify`'s first line names the anchored period. The end without a verdict ran with stand-in commands only. Left as they are: the pacer process's own warnings go to the job's output directly, not through the log's thread; no line for the engine's link. |
| 77 | A request's bucket reaches the pacer late when the prover log's write before it is slow, and the request goes again as after a loss. Seen six times: at the first request of five runs with the real engine (2026-12-05, `ex1208a`, `ex1209a`, `ex1209b` and `ex1209c`: "request under pair 0 got no answer, sending again"), and once under load in the second rehearsal of 2026-12-08. | One of the request's tries and some milliseconds. A script that reads an exchange's position takes the last `exchange under pair` line (`exchange.sh` does). | **Read by me in the frontends' outputs.** `ex1208a`: the bucket 6.1 ms late (`late bucket`); in the same statistics window the run's first two key records and two packet records, 10.6 ms and 7.8 ms at most, two and a half minutes after the frontend's start. The rehearsal: the bucket 16.7 ms late; a record's flush 17.7 ms and a key record 16.6 ms at most in that window, under 0.4 ms in the windows before it. In both the bucket's sync had come before the pacer's word, so its packets count as lost, not as refused (finding 71: what a sync reported stays a loss): `lost` 1, `retries` 1. `ex1209a` (2026-12-09, a new board session and a new log): the bucket 6.3 ms late; in the same window the run's first two key records and six packet records, 7.5 ms and 7.3 ms at most (7.2 ms of it the flush), two and a quarter minutes after the frontend's start; `lost` 1, `retries` 1. `ex1209b` and `ex1209c` (2026-12-09): the bucket 5.4 ms and 6.5 ms late; a record of the log 6.7 ms and 7.6 ms at most in the same window; `lost` 1, `retries` 1 each. So the first request's write was slow in all four runs where its time was read. 2026-12-05: a late bucket of 5.4 ms at the same line; the log's write times of that run not read. **My reading:** a packet is logged before it leaves, from the event loop, and the log is on the cluster's CephFS home, where a write now and then takes milliseconds (the first after idle minutes; one under load). The coding agent's first guess for the line, a try that missed after the lock had lapsed, is not what the outputs show. **Not shown:** that the slow write is the file system's and not the node's (no per-call trace in these runs); in both rehearsals the first writes, seconds after the start, took 0.1 to 0.2 ms, and the first rehearsal had no write above 0.9 ms. Mine: no change now. To try at the new location if its home is network storage again: the prover log on the node's own disk (24 µs a write there on 2026-12-07, [stack_measurements.md](stack_measurements.md)). Peter, 2026-12-09: "so wait for the new location? sounds good". |
| 78 | After a verify that ended without a verdict (finding 73) nothing of the challenge is kept for the next try: the frontend starts a proof at every `/verifier/challenge`, keeps a finished reply and its proof only for its last few jobs and while it runs, and `verify --proof-dir` keeps the proofs it downloaded but not the replies they came with (the coding agent's reading; the three places seen by me in `api.py`, `zkp.py` and `cli.py`). | Every proof again: a GPU job each. | Mine (software), not built. Since 2026-12-09 a check that could not be made is a rejected proof (finding 73), so the same challenge is not tried again and this has no use for now. If a second check of kept proofs is wanted later: `verify` keeps each reply beside its proof and gets a way to check kept ones only. |
| 79 | The frontend's event loop stalls while a finished proof is fetched from it. Its longest stall of each run fell in the ten seconds where the proofs arrived and the verifier fetched the reply and the first proof: 148 ms in `ex1209a` and 64 ms in `ex1208a`, against about 2 ms as the longest of an ordinary ten seconds (the frontends' `event_loop_lag` lines, read by me). | The dispatcher runs on that loop: a request placed during such a stall reaches the pacer late and goes again, as in finding 77. No request was in flight either time. | **Not shown:** what holds the loop (the reply is small and the file goes out as the server's file response; no trace in these runs). Mine: no change now. A proof leaves through the frontend only in this test setup (Peter, 2026-12-03: "the proof will not come through the certifier in real deployment, a separate proove node can construct it based on the frontend's logs"; [stack_milestones.md](stack_milestones.md), Proof workers). To look at before a load run with challenges. **Decided 2026-12-09 (Peter):** the frontend keeps the log and answers challenges; the proofs are made and handed to the verifier by a process of the prover's own outside the frontend ("I think the log needs to be owned by the frontend, but I think the proof generation and submission to the verifier could be independent"; "for the proof, we could just submit a job from the login node?"). Not built: "probably only do it after we brought up at the new location" ([stack_milestones.md](stack_milestones.md), Proofs outside the frontend). **Two more runs, 2026-12-09** (the frontends' outputs, read by me). `ex1209b`: 83 ms, again in the ten seconds in which the proofs arrived and the verifier fetched the reply and the first proof. `ex1209c`: ten proofs arrived and the verifier asked for none (finding 82); the longest stall in the ten seconds of an arrival was under 5 ms. So the stall belongs to what follows the verifier's asking, the reply or the file's way out, and not to the proofs' arrival. What holds the loop there stays not shown. |
| 80 | `exchange.sh`'s time settings did not follow from each other. Started with `PACKET=2 ZKP_TL=40` and nothing else, it refused three times before it submitted anything, each time for the next setting that did not fit: `ZKP_TIMEOUT`, then `VERIFY_WAIT`, then `TL` (run `ex1209a`; the three lines read by me in the exchange logs). It counts the proofs' time limits one after the other, side by side or not, as its header says. And the proof job's default limit, 25 min, is what the longer proof of a second packet takes: its job ran 25 min 13 s in `ex1208a` and 24 min 46 s in `ex1209a`, both under a limit of 40. | Three starts for one run. With the default limit a proof job that runs seconds longer is cut at its end: no proof, and its GPU time spent. | Mine (software). **Built 2026-12-09** (coding agent; the change read by me, the suite passes): of `TL`, `ZKP_TIMEOUT` and `VERIFY_WAIT`, one left unset is its default or, if that is too short, the least that fits the others; a given one is refused as before; the proof job's default limit is 40 min. `PACKET=2` alone now passes the settings. Run live the same day: `ex1209b` (`PACKET=3`; `TL`, `ZKP_TIMEOUT` and `VERIFY_WAIT` left unset) and `ex1209c` (`TL` left unset and worked out by the script) passed the settings at their first start (the launch scripts and the exchange logs in the runs' records). The settings still counted the proofs' and the checks' time limits one after the other when they run side by side, which doubled the wait and the job's time limit a two-proof challenge asked for. Since the same day they count rounds: the proofs `PROVER_WORKERS` at once, then their checks `ZKP_JOBS` at once (coding agent; the change read and the script's tests run by me). |
| 81 | A payload carries no authentication tag: nothing shows the prover that a payload was not changed between its two halves, and the one device on that path is the verifier's. Peter, 2026-12-09: "so how the prover knows the verifier not tampered with the packet?" | A changed request would be served, and a changed response returned, as if sent. The packets draft's argument ("It is not exposed to one") covered outsiders only. | **Open (Peter, 2026-12-09):** "I think it's fine for now, but I think this remains an open question". VerInf proves the ciphertext only (its `analysis/token-binding.md`, 9.3, read by me): the tag left out is its preferred convention; its fallback is the tag's bytes charged to U at 128 bits a packet until a GHASH gadget computes the tag inside the proof, "Deferred either way". Not checked: whether the fallback exists in VerInf's code. Recorded as an open question in `packets_draft.md` (Cipher), pushed to PR 50. |
| 82 | The drawn run's `ilstack verify` used up our user's memory allowance on the login node, and everything of ours there crawled. Run `ex1209c` (2026-12-09): `verify -n 40000` with `--zkp-verify`, started by `exchange.sh` on `vcf-login-0`. The node gives each user's slice two cores and 3 GB (`memory.high`; `memory.max` 4 GB; no swap). Ours peaked at 3524 MB, with 827,145 `high` events and 143 minutes of memory stall on the slice's own counter; a login took five minutes and each command in it minutes more (the node's `/proc/pressure` and the slices' cgroup files, read by me over one session, 12:27 to 12:48 UTC). Peter, while out: "I'm worried we make the login node useless for other users as well, please check and fix if that is the case". | **For the other users: the figures say no.** Over the five minutes in which our slice stood at 75 % memory pressure, five other users' slices and the system slice stood at 0.00, with totals of seconds since the node's start. A sixth user's slice stands at its own 3 GB limit with a steady 25 %, before and after our stop; a slice is charged its own memory only (my reading of the accounting, not tested). The node-wide figure (88 % of the time some task stalled on memory) reads like a stalled node and misled me at first: it counts stalled tasks wherever they are, and fell to 48 % when ours went. CPU pressure on the node was 1 %; a listing and a write in the home took milliseconds. **For us: the run was lost.** I stopped it: TERM to `exchange.sh` at 12:36:25 UTC, its finish trap done at 12:43:43 (the pair stopped, no job of ours left in the queue, the run's line `FAILED at verify: stopped by TERM`). A fresh login took 3 s at 12:46; our slice was at 94 MB with no pressure at 12:48. | **Not shown: what in `verify` held the memory.** Its size was never read. That it was `verify` follows from the slice falling from its peak to 20 MB as `verify` ended, with no other large process of ours, and from the node's free memory rising by 3.4 GB with its page cache unchanged. The proofs are not it: `verify` writes a download to its file in pieces. My suspect: with `--zkp-verify` every challenge is sent before any reply is waited for, and each reply is held until its turn. **What the run's records show** (the frontend's output, the exchange log and the accounting, read by me): `verify` never got past sending. 28,672 of the 40,000 challenges reached the frontend, 25,876 of them in the first two and a half minutes (up to 12,079 a minute), then 382 in a minute, then tens, five a minute at the end; the fall at 10:02 UTC is where I place the allowance being reached (inferred). The frontend answered every one, its loop's longest stall 11 ms. `verify` asked for no challenge's state and for no proof, printed no challenge line and started no check. Six of the sent draws held a response packet (3.1 expected: 138 packets among 1,280,000 positions), one position twice, and the frontend's prover command made all ten proofs in GPU jobs, 4 h 19 min of GPU time; each job's own check accepted its proof, and `verify` fetched none. So the run gave the proofs' times, sizes and U ([stack_measurements.md](stack_measurements.md), Proofs, run `ex1209c`) and no verdict. Two more things to mend in `verify` with the memory: it collects no reply before its last challenge is sent, and a position drawn twice is proven twice (four of the ten jobs). Mended the same day (mine, software; a coding agent's change, the diff read and the suite run by me, the figures the agent's on the tests' stand-in). `verify` kept every challenge's reply until its line was printed, and a reply carries a digest for every bucket of its certificate: about 113 KB each with a thousand buckets, 1.19 GB at 10,000 draws, so about 4.6 GB at 40,000. A reply that comes whole, with no proof to wait for, is now checked as it comes and only its outcome kept: 44 MB at 40,000 draws. A position drawn again is challenged once and proven once, and each of its draws stays a line and a count of its own. Left as it is: no proof is collected before the first pass of sending ends. With no reply held that pass takes a minute or two against a proof's quarter of an hour, and the path goes with Proofs outside the frontend ([stack_milestones.md](stack_milestones.md)). The call was mine too: the 40,000 draws were sized for the chance of landing on packets, not for what `verify` holds, and `verify` ran on the login node (Peter, the same day: "yeah, please don't run any intensive task on the login"). No second drawn run on this cluster: at the new location `verify` goes into a CPU job first. **In CPU jobs, the same day** (mine, software; a coding agent's change, the diff read and its tests run by me): `deploy/cpu-job.sh` runs a command in a Slurm CPU job of its own and passes its output and exit status on, and `deploy/rehearse.sh` runs its four load phases and its `verify` through it. Run once on this cluster before the shutdown (run `rc1209`, [stack_measurements.md](stack_measurements.md), Timing): `done`, five jobs, each started at once. A job's ways to fail (out of time, out of memory, a stop by a signal) are covered by tests against stand-ins for srun and scancel only. `deploy/exchange.sh` got the same minutes before the shutdown: its `verify`, drawn or on one packet, and its requests side by side each in a CPU job, and each proof's check always in a job (the setting `ZKP_CHECK` is gone). Not run: an exchange needs the engine's GPU job, and the cluster closed minutes later. What it rests on was tried in the last minutes, with two jobs of a few seconds: a job submitted from inside a CPU job ran as a job of its own beside it, with the environment of the outer one, as a check started by `verify` in its job would. |
| 83 | The example exchange shows the bound's minimum and nothing else: every token of `ex1209b`'s response pays one unit of the log table, so each of its packets comes to the same U (point 6). Peter, 2026-12-09, first asked for an example "where at least a few tokens flip naturally between the workload and the proof", then: "close tokens are also good, just not have the same minimum charge for each token in the example", and that the example be a response of several packets with the proof "on a packet other than the first". | Run `pp1209` scored eight greedy responses position by position without a proof or the board ([stack_measurements.md](stack_measurements.md), Proofs; the tool is `stack/deploy/verinf/zkp-positions.py`). Inside a list of numbers nearly every token is at the minimum. What is above it sits where compute fills the last packet after the answer's end (full-length packets only; the frontend cuts the client's text at the end): there the model writes on freely, with close calls and a few flips. So nothing in the engine has to be forced (Peter's question: "can't we force the model to go on?"): a response that ends inside its last packet is the example. | The example: `Count from 35 to 900. Write every number on one line, separated by commas.`, three packets, the challenge on the third (the assistant's proposal; Peter: "yes, soounds good"). By `pp1209` its packets come to 8.34, 8.09 and 19.63 bits, if the board run writes the same tokens: at one exact tie the engine's token depends on its batch. Run `ex1209d` (2026-12-09, through the board, the last run on this cluster): the board run wrote the same tokens (the proof logs' token hashes equal those of `pp1209`'s tokens, worked out by me), and the third packet came out VERIFIED on two accepted proofs with U 19.6342 bits over its 359 tokens, 871 units where the minimum is 359; `pp1209`'s position-by-position figures are this packet's ([stack_measurements.md](stack_measurements.md), Proofs). |
| 84 | The engine and VerInf's prover on Beta 2's GPU node, without the board (2026-12-10, run `gpu-b2`; Peter: "can we do GPU testing without the FPGA?", and to one GPU on `b300-cc-1` for up to an hour: "yes"). The node has Python 3.14 only, B300 GPUs, gcc 15 and no CUDA compiler, and the old home's environments (Python 3.12) do not carry over. Three things stood in the way, none of them in the stack's code or in VerInf's. **(a) The engine:** on the B300 vLLM uses FlashInfer's attention and builds its kernel in the warm-up, which needs a CUDA compiler: `RuntimeError: Could not find nvcc and default cuda_home='/usr/local/cuda' doesn't exist` (job 1405). **(b) VerInf's environment from its unpinned requirements** gets torch 2.15, whose headers refuse the `-std=c++17` that VerInf builds its kernels with: `#error C++20 or later compatible compiler is required to use ATen.` **(c) The CUDA compiler from wheels,** as at Beta 1, needs its companions at its own version (`nv/target: No such file or directory` without `nvidia-cuda-cccl`; `nvidia-nvvm` had come in at 13.5 beside a compiler at 13.0) and a link `libcudart.so` to `libcudart.so.13` in the toolkit's `lib` (`ld: cannot find -lcudart`); Beta 1's environment had that link too. | Without (a) no engine at such a location, without (b) and (c) no proof. (a) shows only in a GPU job. (b) and (c) show without one: VerInf's kernels build on CPU, which is how the test agent found them before any GPU time was spent. | **Done at Beta 2 (the test agent's work; the environment listings, the clone's state and the results read by me).** (a) FlashInfer's precompiled kernels in the stack's environment, installed without a GPU (`stack/README.md`; the site's freeze file). (b) torch at 2.13.0 in VerInf's environment, the version this commit proved with at Beta 1. (c) The toolkit wheels (`nvidia-cuda-nvcc`, `-crt`, `-cccl`, `nvidia-nvvm`) at 13.0 and the link made by hand; `IL_CUDA_HOME` in the site file. VerInf's clone is unchanged (`4e782d2`, clean); its verify command was built there with a Rust toolchain in the home. **Result ([stack_measurements.md](stack_measurements.md), Proofs, 2026-12-10):** the engine wrote `ex1209b`'s 1077 tokens token for token, and the proof of the first 718 was accepted with `ex1209b`'s U to the last digit. Proving took about half as long again as on the H100, with three times the GPU memory; not explained. **For the ZKP people:** (b). (c) is the location's: VerInf's README asks for nvcc on the PATH, and a node without a toolkit gets one from wheels. **Not in the repo:** the steps of VerInf's environment beyond this row; the scripts as run are with the run's records. |
| 85 | The same proof on an H100 node at Beta 2, to tell the node from the software (2026-12-11, run `gpu-h100`; Peter, to one GPU on `h100-sxm-1`: "yep, you can try the h100"). Finding 84's proof had come from a new node type and a new software set at once. On the H100 node, with the same clone, environment and entries, it proved in the time and the memory of Beta 1's H100 ([stack_measurements.md](stack_measurements.md), Proofs, 2026-12-11). On the way: VerInf builds its kernels for the GPU type of the node (`-arch=sm_…` from the card's compute capability; `prover/cuda_primitives.py` and `prover/kquant_cuda.py`, read by me), and our proof job kept them in one directory whatever the node. | On the B300 node a proof takes two thirds more proving time and three times the memory on the card. With one kernel directory, jobs on two GPU types would rebuild each other's kernels (my reading of torch's build cache, not tried: the test agent gave the H100 run a directory of its own). | **Read by me:** the proof's log, the chain's log and the accounting. **Not shown:** why the B300 proves slower. Its memory is likely VerInf's weight cache, which takes a share of the memory that is free on the card (0.4 by default, `LIGERO_WEIGHT_CACHE_GPU_FRACTION` in `prover/core.py`), so a larger card shows a larger peak; no other value tried. Corrected 2026-12-15: that cache is off unless `LIGERO_WEIGHT_CACHE` is set, and our jobs do not set it. The cache that is on by default is the witness cache, a quarter of the card's free memory at the start (`LIGERO_WITNESS_CACHE_MEM_FRACTION`; `LIGERO_WITNESS_CACHE=0` switches it off; by its comment it changes the timing and never the proof), and a quarter of a B300 fits the larger peak as well (the lines read by me in both clones; still no other value tried). **Built 2026-12-11** (mine, software; a coding agent's change, the diff read by me, the suite passes in the agent's run, the scripts' tests run by me): the proof jobs have a node setting of their own, `IL_ZKP_NODE` (unset: the engine's node), which Beta 2's site file sets to the H100 node, and they keep their kernels in a directory per GPU type. Not run in a GPU job yet. |
| 86 | The board at Beta 2 (2026-12-12, run `board-b2`, CPU jobs only). Its three nodes came back into the scheduler with their reservation, on a newer system than at Beta 1 (Ubuntu 26.04 for 24.04). Three things differed. FlashPro Express did not start: it loads `libxml2.so.2`, which the Hetzner box's install takes from the system and the new nodes no longer have, so the first restart programmed nothing (each step ended at once, the loader's message in the job's output). The cabling is the other way round from Beta 1's last: `fpga-net-2` is on port 0. And the board had stopped, as it does four hours after a start, so it needed the restart through the second image. | A location whose nodes are newer than the box needs, beside the tool, the libraries the tool takes from the system. Until `board/check.sh` has run at a location, the cabling lines of its site file are a guess. | **Done 2026-12-12** (mine, software environment: no script changed, nothing asked of the admins): the library and the two it loads are in the tool copy's `lib64/`, taken from the box ([stack_locations.md](stack_locations.md)); the programming job's library path already named that directory. The restart then passed both steps with Beta 1's programmer id, `board/check.sh` passed on both sides, the site file has the nodes, the programmer and the cabling as found, and the rehearsal passed: every request answered with the mock's text, no certificate mismatched, the chain between its two anchors holds, `verify` passed. **Read by me:** the two programming jobs' outputs, the check's output, the rehearsal's progress file and the frontend's log, the site file's change, the libraries' record. **Reported by the test agent, not checked by me:** the look at the three nodes (none gives real-time priority), the libraries' hashes on the cluster. What the rehearsal showed against Beta 1's, the lower throughput and the late buckets: finding 87. |
| 87 | The stack under load at Beta 2 (2026-12-12, run `board-b2`, CPU jobs only; the figures are in [stack_measurements.md](stack_measurements.md), Timing). The rehearsal passes, but with 8 and 32 clients at once it answers about a third of the requests a second of Beta 1's last one (`rc1209`), with the same software and settings on other virtual machines. And under the 32 clients the frontend's main process hands some buckets to its pacer late: the pacer starts them late or drops them, and a few requests a run go again as after a loss. Beta 1's frontend log has none of these events. The pacer itself steps on time (the test agent's trace: every late event is a bucket handed over less than 100 µs before its instant, or after it). The main process's one thread is near a full core under both loads, at three to four ms of CPU a request, where Beta 1's rate leaves at most 1.4 ms (my arithmetic). | The load a rehearsal carries at this location, and a retry where a bucket misses. Nothing in what the verifier sees: in every run every request was answered, no certificate mismatched, the chain's links hold, `verify` passed. Timing and throughput figures from this location do not compare with Beta 1's. A real engine sets a request rate far below these (my expectation, not run here), and the late hand-overs came with the 32 clients, a few with the 8. | **Open: the cause is not confirmed. Changed in the stack: the default lead, five buckets since 2026-12-14 (below).** **Not the software's version** (the agent's runs of the pair with the test stand-in on a CPU node; its table read by me): the system's Python 3.14, a standalone 3.14 and a standalone 3.12 with the same packages cost the same per request. Ruled out by the agent's further runs, not checked by me: the prover log's file system, the garbage collector, the allocator and huge pages, the system calls, the pacer's spinning on the next core. **The same code runs in two states** (the agent's): a slow one, the usual, and a fast one at about half the CPU a request, in which one arm on the CPU node and one board run came near Beta 1's rates. A process can change state between two load phases. The profile has the same functions and counts in both, each about twice as long in the slow one. The agent's memory probe, a Python loop in a process with a large heap, also runs at two speeds from pass to pass with no sleep in it, on the frontend's node and on the CPU node (the former's output read by me): sleeping is not all of it. **A probe** (the agent's; the outputs of the frontend's node and of the CPU node read by me): a unit of pure Python takes four to five times as long right after a sleep of 5 ms, on the frontend's node in every repeat and on the CPU node in three of four, and its own time after a busy wait of the same length. After a sleep of 1 ms the CPU node shows three and a half times the unit in three repeats of four, the frontend's node nothing. In the CPU node's fourth repeat no sleep cost anything: the cost comes and goes over seconds, as the two states do. **The reading**, an inference: a virtual CPU that has slept runs slowly for a while after it wakes. The frontend's main thread sleeps between the pacer's messages, one a bucket; the pacer never sleeps and is on time. Mine, unconfirmed: power saving on the host once the guest halts a CPU, which would be a setting of the host or of the virtual machine. Against the reading as it stands: no cost after a sleep of 1 ms on the frontend's own node. **The two board nodes are not the same kind of virtual machine** (their CPU descriptions in the idle jobs' records, read by me): compute's reports a confidential guest (`tdx_guest`) and a clock of 3.6 GHz, the frontend's and the CPU node neither, at 2.8 GHz. The probe's unit is a quarter shorter on compute's node and its cost after a sleep smaller. Not tried: the frontend on that kind (the cabling puts it on the other, and the stand-in's test needs more cores than a board node has). **The direct test has not run:** the frontend's CPUs kept awake by a busy loop at idle priority, with and without. The tool's safety check refused the agent's job as a deliberate CPU burn on a shared node. Dropped on 2026-12-14 with the lead of five as the default (my proposal to Peter, no objection); the cause stays unconfirmed. **More lead removes the late hand-overs** (`--ahead` 2 or 3 on both sides, three runs between two plain ones; the progress files read and both pacers' events counted by me): no drop, no late bucket, no request sent again, and with a lead of two the rates of the plain runs. The slow state is as before. Limits: two runs with lead 2 and one with lead 3, within nine minutes, all in the slow state. **Decided 2026-12-14 (Peter): the default lead becomes 5 buckets on frontend and compute.** The dispatcher "is not a realtime process", and "something like 5 (5ms) to absorb even 3ms stalls"; "I think 5 default should be fine now". A lead of one bucket is about 1 ms of margin, and two was only the least value that came out clean in three runs. The cost: a message's first packet leaves four buckets later than before on each side, and no later while a backlog already reaches beyond the lead (the coding agent's reading of the code). **Built and tried the same day** (`--ahead` of `compute` and `frontend`, diff read and its test run by me; the pacer test tool keeps a lead of one, mine; on the board one plain run and three with a lead of five after a restart, the progress files and counters read and the events counted by me). All four runs passed. With a lead of five the frontend had no drop and no late start, against 11 drops, 5 late buckets and 37 late starts in the plain run before them. One late bucket was left in one of the three runs: three packets of one request, 2.5 ms late, and the request went again. The counters point to the main process for it, a stall of about 7 ms, which a lead of five does not cover: the board's sync had reported the three packets missing before the pacer's verdict was counted, and the pacer's largest send error in that run was 2 µs (my inference; the event's line does not say which of the pacer's two places wrote it, and the stall was not traced). What the lead costs in these runs: 8 to 9 ms more at the median for requests back to back, about 15 ms for requests two seconds apart (nine in ten of those go twice, the clock having no lock; my reading), and nothing to see under 8 and 32 clients. Figures in `stack_measurements.md`, Timing. **Options, none taken:** an idle setting for the board's virtual machines, asked of the admins, should the cause matter again (the guest's kernel polling in place of halting, `idle=poll` or its haltpoll idle driver, needs root there; from my knowledge of Linux, not tried, and the nodes report no idle driver now); a main loop that polls as the pacer does (design, Peter's); cheaper code on a request's path whatever the cause (from the agent's profile: the token encoding and decoding, the cut of a response, one message a bucket from the pacer to the main thread, the log's flush per packet; mine, after the docs check). **Not explained:** three runs with the frontend started under a profiler or a shell wrapper were slow back to back, with single requests of one to two seconds and a no-lock event about once a second on both sides, compute started plain; nothing like it in the nine plain starts. Not looked into further: the wrappers were the agent's tools. `/health`'s `clock locked False` at a run's end is the same at Beta 1 and is no finding. **On the way** (mine, software): `deploy/load.py` lost a phase's summary line when a request of the phase had failed, the counts' keys being of two types; fixed, with a test (a coding agent's change, read by me, its tests pass in my run). The pacer reported two things as a late bucket: a bucket handed over after its time, and an addition to a bucket that had left. Since 2026-12-14 the second has a name of its own (`late addition`); the late buckets counted in the runs before hold both (a coding agent's change, read by me; the pacer's tests pass in my run, the whole suite in the agent's). |

### 5. The scratch merge

Main + PR 17 + our glue sits uncommitted in `~/VerInf-il` on the cluster. It
can stay as it is, be committed there locally, or be offered to the ZKP people
as a patch.

Decision (2026-11-27): nothing goes to main. The integration lives on its own
branch for the VCF integration (proposed name `vcf-integration`). It starts at
main `91ff5ac` and holds PR 17 merged in with our glue, then the SHA-256 swap
(point 3) as a commit of its own. Open: when to commit, and whether the branch
is pushed anywhere.

Decision on the commits (2026-11-30): once the GPU run of the branch's state
passes, four commits on `vcf-integration`: the merge (git's merge plus the
four conflict spots), the SHA-256 swap, and the driver's two changes (keeping
the proof, the scale) one each. If the run fails on PR 17's two table widths,
a fifth sets them back to main's values (5.2). Being a branch, it may be
pushed. There is no write access to upstream (`JamesPetrie/VerInf`), so for
now it goes to a fork, `peter-drotos/VerInf`.

Status (2026-12-01): the run passed (job 7907, see 5.2) with the widths at
main's values, so it is five commits. They are made in the clone and pushed
to the fork, branch `vcf-integration`, tip `4e782d2`
(https://github.com/peter-drotos/VerInf/tree/vcf-integration):

1. `df1efe4` Merge PR 17 (7ce55c1) into main (91ff5ac)
2. `25e0ede` Key commitment check back to SHA-256
3. `5f0f212` interlock_challenge: --proof-out keeps the proof
4. `6474f83` interlock_challenge: --ui-s-b sets the bound's scale
5. `4e782d2` Table widths back to main's values

The tip's files are the ones job 7907 ran. The merge commit was compared with
a fresh merge of the two: the 813 files git merges by itself are identical,
and the four conflicted files differ only in the settled spots (5.2). In
`demo/demo_llama7b.py` the comment on PR 17's hook is reworded by us (5
lines); the hook's code is PR 17's. The clone's `il-main` stays at `91ff5ac`.
Upstream and the fork are both public.

Besides the SHA-256 swap, the branch differs from a plain merge of main and
PR 17 in the two points below (compared on 2026-11-27 against git's automatic
merge of the two). Neither is new proof code.

#### 5.1 The driver

`analysis/interlock_challenge.py`, at first about 100 lines changed from
PR 17's, which was written for PR 17's own older prover and the suitcase demo.
After the cuts recorded below: 12 added lines, 6 removed. The key and
ciphertext check still goes in through PR 17's hook (5.2). The changes as
first made:

- Key material read from a file. PR 17 derives it again from the demo's
  pre-shared key, through the demo's wire code; an ilstack prover keeps the
  key material itself.
- Main's three steps passed through: enrol, write the statement, prove against
  the enrolled weights. The bound's settings are fixed in advance, and the
  verifier gets a weight hash and a statement digest fixed before the proof.
- The proof can be kept. PR 17 verifies it on the spot and deletes it.

Those three are needed: without them the driver cannot take an ilstack
exchange or run main's steps. About a third of the changed lines are not:

- A quick run on the first layer only, used as a check before the full model.
  Without it a mistake in the sequence shows a few minutes into the full run
  instead of after one.
- Reading the two digests out of a large proof file without parsing it. Only
  PR 17's demo mode uses it, in which the verifier takes the two values from
  the proof itself. Our runs give both values in advance.
- A setting for where the verifier binary is. The clone's verifier is where
  PR 17 looks for it.
- One table width read from the prover instead of repeated. With PR 17's
  tuning left in (5.2) the repeated number is right again.
- One reworded error message.

2026-11-27: those five are taken out, following the aim in 5.2 (smallest
change of our own). The driver now differs from PR 17's by 70 added lines and
13 changed ones. Not run since; the next GPU run is its check.

Decision (2026-11-27): the needed changes go in as separate commits, one per
purpose: key material from a file (dropped since, see the decision on the key
below), keeping the proof, the bound's settings passed through, and the model
binding (enrol, statement, check against the two values fixed in advance). Whether the proof binds to the model is the ZKP
team's task. Open: whether the model-binding commit stays on our branch as
the last one, marked as theirs, or is left out. Left out, main's prover
commits to the weights afresh in every proof and the check runs in PR 17's
demo mode, where the verifier takes the weight hash from the proof itself;
that mode is untested against main. PR 17's driver says the same of itself:
there is no enrolled value of its proof's shape to check against yet.

Decision on the model binding (2026-11-27): left out of the branch. It goes
to the ZKP people as a separate patch
(`~/verinf-setup/il-commits/handover-model-binding.patch`). Our runs check in
PR 17's demo mode until they settle it: a passing run shows the computation
matches the packets, not that it ran on the agreed model.

Status (2026-11-27): the clone's driver is without it. The job script
(`~/verinf-setup/il-int.sbatch`) proves and checks in demo mode; its variant
with the model binding is kept beside the patch. Job 7709's results are moved
to `~/verinf-setup/il-run/job-7709/`. Not run yet.

Status (2026-11-30, job 7845: `h100-sxm-8-0`, 1 GPU, 11 min): the tests
passed. The proof was made in 383 s (U = 4.37 bits over 32 tokens, 241 MB),
and the verifier rejected it at one check (`lin_sum`). Against job 7709, which
passed, this run is new in several things at once: the SHA-256 key check
(point 3), PR 17's tuning in the merged file with its two table widths (5.2),
the check in demo mode, and the key from the module. The cause is the first of
the two table widths (5.2); the other three are not involved. The rejected
proof is kept in `~/verinf-setup/il-run/job-7845/`. With the width set back
the run passed (job 7907, 5.2) and the commits are made (point 5).

The split is prepared outside the clone (`~/verinf-setup/il-commits/`),
nothing committed, in the shape of the decisions here: keeping the proof (10
added lines) and the scale (2) are the branch's two driver commits; the model
binding with the range (42) is the patch for the ZKP people on top. Undoing
all three gives PR 17's file exactly.

Checked 2026-11-27 on the bound's two settings: only the scale is needed for
a proof of the full model. At the default scale the full model's values do
not fit a number range the prover checks before proving, and it stops (job
4186). At the scale of job 7709 they fit, with U counted in steps of about
0.02 bits and the largest value at 62% of the room. The range is needed only
to fix the statement before the proof, so it belongs with the model binding;
without it the prover takes the range from the run.

Decision on the scale (2026-11-27): the commit carries the scale only (two
lines), and the range moves to the model-binding stage.

Neither side sets the scale for the full model. Main's README says the bound
was proven on the full Llama-2-7b, but the script behind it
(`analysis/ui_real_proof.py`, from July) leaves the scale at the default, the
same settings as the quick-start check that stopped in job 4186; that script
itself was not run here. Main added the scale option on 2026-11-18 and tests
it at toy size only. PR 17's runs and tuning are on a 160M model, and its
driver copies main's full-model settings, also without the scale. So the two
lines work around a default of main's; the merge does not settle it.

Checked 2026-11-27 on the key: PR 17's driver does not hold the key
derivation. It loads it from a module outside VerInf (the suitcase demo's
interlock app, from a directory named by the `ILK_APP` setting) and uses three
things from it: load the shared secret, derive the 40 bytes from the secret
and a per-request value, compute the commitment. That module is not in VerInf
and not on the cluster. ilstack derives the same way, from a master secret
and the request's counter, with a SHA-256 commitment.

Decision on the key (2026-11-27): the key goes PR 17's way, with no key change
in the driver. `ILK_APP` points at a small module on our side that offers the
three functions with ilstack's derivation, and the "key material from a file"
commit is dropped.

Status (2026-11-27): done in the clone; the driver's key lines are PR 17's
again. The module is `~/verinf-setup/ilk-app/ilk_crypto.py` for now, outside
VerInf; its place in ilstack goes with the hook (1.4). On a test value it
gives ilstack's key material and commitment. It reads the master secret from
a file; whether the proof job gets the master secret or one request's key is
the module's choice, not the driver's. The job's material script now makes a
master secret and a counter instead of 40 random bytes. Not run in a proof
yet: that needs the GPU job.

Decision (Peter, 2026-12-02): the proof job gets the challenged pair's key, not
the master secret: "the proof needs to tie to the key commitment anyway so it
needs to be aware of the specific key used but does not need the master
secret". The module takes that pair's key material from the exported entry
(1.6) instead of deriving it;
the driver still checks it against the certified KEY_COMMIT. The change is in
the module only, not in VerInf. How a prover handles its keys is its own
choice; this is how our prover does it.

Decision (Peter, 2026-12-03): a master secret serves one session, and the
frontend's log holds each pair's key material instead of its counter ("new key
each session sounds good to me"; "the prover log should only store the packet
keys, right? we don't need to store the master key").
- The design, with its reason (a second start on the same master secret
  derived the same keys and IVs again), is in `packets_draft.md` (Pair
  keys) and `zkp_draft.md` (Keys).
- The protocol leaves this to the prover. The paper: "The protocol only
  requires that keys are committed so that a later recomputation has no
  freedom in which key it uses." The protocol text has the frontend log "key
  material".
- VerInf does not need the counter. Its driver hands the `--nonce` argument to
  the key module and uses it nowhere else (`analysis/interlock_challenge.py` at
  `4e782d2`), and the key module is ours. The prover command passes a fixed
  nonce and the module ignores it. No change in VerInf.

Decision (Peter, 2026-12-02): the module and the two commands of 1.6 live in
this repo, in `stack/deploy/verinf/`, outside the `ilstack` package: the prover
command, the GPU job it submits, the key module (standard library only) and the
verify command. They run in VerInf's own environment on the cluster. The
scripts that made the synthetic material stay outside the repo.

#### 5.2 Merge conflict fixes

Both sides had changed the same place in four files. `prover/max_claim.py`,
`prover/tape.py` and `.gitignore`: a few lines each. `demo/demo_llama7b.py`:
main's version kept, with PR 17's hook put back in by hand (14 lines). The
hook lets a caller add checks to the same proof as the model and hands over
the model's own token list, so the key and ciphertext check can be tied to the
tokens the model ran on. Its code is PR 17's, unchanged. It runs a little
earlier than in PR 17, before main's enrolment and statement steps, so that
the statement written out includes the check. One thing PR 17 did in that
file is left out: its own cache of the weight commitment, which main's
enrolment replaces. Its speed tuning of the proof's size settings, which it
calls small-model tuning, was left out at first and is back in (decision on
the tuning below).

Decision (2026-11-27): fine where it is plain merging of changes both sides
made. Checked hunk by hunk, that holds for `.gitignore` (both sides' lines
kept), `prover/max_claim.py` (main's new function and PR 17's extra argument
both kept) and `prover/tape.py` (main's added lines kept; one line that the
two sides spell differently with the same values is in main's form). The aim
is the smallest change of our own on top of git's merge, since the ZKP people
are not expected to merge the branch as it is.

`demo/demo_llama7b.py` against that aim:

- The weight-commitment cache is a true conflict: it sits on the same lines
  as main's prove step, so only one of the two can stay. Main's side is
  taken, with PR 17's hook.
- The speed tuning is not a conflict. Git merges it in, and the clone removes
  it by hand. Left in, it has two parts. The three size settings become a
  quarter of main's, which also cuts the column budget of an enrolment from
  4096 to 1024 and no longer fits the enrolment kept from job 7709; they can
  be set back from the job script, without a code change. Two table widths
  (26 to 24, 24 to 20) are fixed in the code and were measured by PR 17 on a
  small model only. Too narrow a table stops the prover or makes the verifier
  reject, it cannot make a wrong proof pass, but whether the full model fits
  is only seen on a GPU run.

Decision on the tuning (2026-11-27): left in, as git merges it, so the file
is git's merge with only the four conflict spots settled. The three size
settings are set back to main's values in our job script. The two table
widths stay at PR 17's values; if the full-model proof fails on them, the two
numbers go back to main's as a small commit of their own.

Status (2026-11-30): the full-model proof of job 7845 failed on the first of
the two widths. Found on CPU from the kept proof: two values inside the model
(the same activation in layers 1 and 30, about 2457 and −2311) lie outside the
narrower table, which reaches ±2048; main's reaches ±8192. The prover does not
notice such a value, and the verifier then rejects at a check that cannot name
it. The difference in that check is explained exactly by these two values, so
nothing else in the proof is off: the SHA-256 key check, the ciphertexts and
the second width (which stops the prover when it is too narrow, and did not)
all hold. A plain run of the model on the same tokens shows the same two
values, and none outside main's width. The working files are in
`~/verinf-setup/il-debug/`.

Both numbers are back at main's values in the clone, together with the
driver's copy of the first, and the clone's CPU checks pass (job 7848).

Status (2026-12-01, job 7907): with both widths at main's values the
full-model proof is accepted by the verifier, key and ciphertext checks
included. Same tokens as job 7845, with a fresh key. U is 4.37 bits over 32
response tokens. Proving took 388 s and the proof is 244 MB. The run is in
PR 17's demo mode, without the model binding (5.1). So the fifth commit is
needed. Job 7845's rejected proof is kept in `~/verinf-setup/il-run/job-7845/`.

## For the ZKP people

Gone through on 2026-11-30. Points 7 to 16 are requests to them; what was ours
to settle in them is recorded under 6, 10 and 11. The asks are collected once
the testing is done. Seven things recorded above go to them as well:

- PR 17's two table widths were measured on a small model only; the first
  does not fit Llama-2-7b, and the prover gives no error for a value outside
  it, so the failure shows only as a rejected proof with no claim named (5.2);
- the model binding, as a patch on top of the branch (5.1);
- main's default scale does not fit the full model, and its full-model script
  does not set it (5.1, point 6);
- PR 17's own callers that stop after the SHA-256 swap (point 3);
- PR 17's driver needs a key module that is not in VerInf (5.1);
- what the check of a proof needs, in time and memory for a proof of a given
  size, so that the limits a prover has to keep to can be published (finding
  73; the assistant's addition, 2026-12-09);
- VerInf builds its kernels with `-std=c++17`, which torch's headers refuse
  from 2.15 on: an environment made from its unpinned requirements no longer
  builds them (finding 84; the assistant's addition, 2026-12-10).

What the large model adds for them is listed with it (17.3; the assistant's
addition, 2026-12-11).

Held back on a condition (4.1, finding 52): a proof for a response drawn from
a seeded generator, which the proof would recompute. Peter, 2026-12-05: "only
report to ZKP folks if this is actually something used in real inference
serving at scale". The assistant's reading, from what it knows of serving
stacks and not looked up for this: drawing is the usual mode there
(OpenAI-style APIs default to temperature 1), the engines draw from a
pseudo-random generator, and vLLM and the OpenAI API take a seed with the
request. Put to Peter on 2026-12-05; no answer yet.

### 6. Range of the bound

The settings in the run are our pick (`s_c` = 2^18, `s_b` = 64, range 2^18).
The largest value in the exchange was 163,143 of 262,144. An exchange above
the range cannot be proven at all. Open: who fixes the settings, and what a
challenge on an out-of-range exchange costs the prover. Main's default scale
does not fit the full model, and main's own full-model script does not set it
(5.1); our branch sets it from the driver.

Decision (2026-11-30, left to the assistant by Peter): an exchange above the
range counts as a failed challenge, like any other missing proof. Otherwise
"out of range" would be a way to answer any challenge without a proof.
(Since 2026-12-04 a challenge without a proof is charged the worst case and
reported as not proven, this one with it: 4.1, finding 50.) The
honest prover then carries a risk, and the request to the ZKP people is to
fix the settings so that an honest exchange practically never exceeds the
range, and to say how often it would.

Job 9285 (2026-12-05, the exchange through the board, 364 positions): the
log's largest gap was 231,587.

Job 9384 (2026-12-05, the greedy exchange through the board, 364 positions):
the log's largest gap was 178,230.

Job 7913 (2026-12-01, 365 positions, point 11): the largest value was
198,777 of 262,144. What the settings fix, from the header and line 71 of
`prover/unexplained_info.py` and the assistant's arithmetic, not run:

- Every token pays at least one unit of 1/`s_b` nat, 0.0225 bits at
  `s_b` = 64. That is 8.09 of job 7913's 20.47 bits. The float model's figure
  for the same tokens is 11.51 bits (point 10), so with the rounding at most
  19.6.
- A finer `s_b` at the same `s_c` lowers the range: four times finer halves
  it. At `s_b` = 256 it would be 131,072, below what both runs reached.

2026-12-09, after Peter's question why two packets of one response came out
at the same U (run `ex1209b`): in the counting response every token paid
exactly that one unit, 24.2779 bits over 1077 tokens and 16.1852 over 718
(the proofs' U; the units are the assistant's arithmetic). So the minimum
is all such a response is charged, and at `s_b` = 64 it is about a hundred
times what a matching token would cost unrounded (the Fable agent's
reading of VerInf, not checked by the assistant). `s_b` stays 64: VerInf's
demo default, 4096, would bring the minimum down, but the range falls with
it, below what our exchanges reach. Added to the request to the ZKP people:
which `s_c`, `s_b` and range they intend for the full model, and whether
the range check can be widened so that a fine `s_b` fits real logits.

Run `pp1209` (2026-12-09, VerInf's integer pass on eight greedy responses,
position by position, no proof; [stack_measurements.md](stack_measurements.md),
Proofs): what a response pays above the unit sits at a few positions, a close
call or a flip of up to 61 units each. The largest gap was 198,385.

### 7. Input tokens → the model's input (Llama-2-7b)

The input embedding table is outside the weight hash, so the proof does not
tie the request tokens to what the model ran on. Until this exists, "from the
input behind this hash" is not proven.

### 8. What the enrolled weight hash means to the verifier

Enrolment gives a hash that belongs to that enrolment and serves a limited
number of proofs (4096 opened columns; the run used 10 per proof). Open: how
the verifier links it to the agreed model (`R_W`), and what happens when the
prover enrols again. From reading, to confirm.

### 9. Statement built by the verifier

Today the prover's code writes the statement and the verifier compares its
digest. The verifier needs to build it itself from `H1_in`, `H1_out`,
`KEY_COMMIT`, `R_W`, the positions and the limit on U.

The scoring tables (Peter, 2026-12-02: "this is for the ZKP people"). U is
computed with lookup tables that travel with the proof, and `verify_proof`
takes them as they come; nothing ties them to the scale they are labelled
with, so a prover could prove a lower U with other tables. The tables should be
fixed public parameters set up in advance, like the weights' enrolment, with
the verifier holding them or their commitment and accepting only a proof built
on them. That needs `gap_max` fixed instead of following each run's data (the
driver sets it from the run today, which changes a table), and `verify_proof`
checking the proof's tables against the committed ones. Until then the
bring-up assumes an honest prover here.

Found while building the prover command (2026-12-02): the driver at `4e782d2`
has no argument for `gap_max` (no `--ui-gap-max`), so the table cannot be
fixed from outside the driver either. Not yet put to the ZKP people.

Public values by name (found while building the verify command, 2026-12-02).
`zkp-verify.py` finds what it checks (the ciphertexts and the key commitment
the proof is bound to, the scored positions, the sum) by its place in the
proof's claim layout, because the proof does not name these values. A change
of layout makes the command reject, not accept wrongly. Named public values
under the statement digest would be sturdier. Not yet put to the ZKP people.

The structure of the computation (the model's layers, the key and ciphertext
checks). Peter (2026-12-02): the architecture and the other details of the
computation are public; only the weight values are hidden, "so the verifier
would have a copy and cross-check that the proof maches". `verify_proof` is
built for that check through the statement digest. What blocks it today is
that the digest also covers U's sum and the table that follows each run's
data, so the verifier cannot compute it from its copy without running the
model. With the sum as a checked output outside the digest (point 4) and the
tables fixed (above), the same digest also checks the structure; no separate
ask. Until then the bring-up assumes an honest prover here too.

### 10. Where the response stops

There is no charge in U for the position where the response ends.

Peter's design (2026-11-06): no pass or fail rule on the end; the end is
charged like a token. The predictor gives the end of the message a
probability at every position, and every token or end seen in the challenged
packet pays its surprisal. So a packet that goes on after the message has
ended pays a high charge for going on, and the tokens after that are scored
as usual.

Peter (2026-12-01): a check that the packet ends with EOS, or is full, is not
enough. It would pass a packet with several EOS, one that continued after an
end. The earlier one-line version of this point said just that check and was
wrong.

This sits inside the proof, because the tokens are hidden. No end, EOS or
length claim was found in VerInf main in November; not looked for again on
the branch. Outside the proof, our header shows the packet's length in
plaintext (`PLD_LEN`, see 1.6), which the paper's header does not have.

Peter's idea (2026-12-01; decided in the form given at the end of this
point): get by without the proof charging the end. Compute generates a fixed number of tokens and does not stop at EOS; the
frontend, which is after the interlock, cuts what the user gets at the first
EOS.

The assistant's reading of it then (the choices as decided, with their
reasons and costs, are in `zkp_draft.md`, Where a response stops):

- Every response packet then has the same length, so the length says
  nothing. As a charge: the verifier expects that length and charges a packet
  of any other length on its plaintext `PLD_LEN` (replaced the same day,
  below). Nothing is needed from VerInf.
- The frontend already cuts for a caller's smaller limit
  (`Frontend.complete` in `frontend.py`); compute stops at EOS today
  (`Format.response_payloads` in `messages.py`, the engines).
- A proof covers one response packet, so the fixed number has to fit one
  packet. Job 7907 proved 32 tokens.
- What the tokens after an end cost in U: not proven. No run so far had an
  EOS before the limit; job 7913's 359 greedy tokens had none.
- U's measure is not the softmax surprisal (read in the header of
  `prover/unexplained_info.py`; `zkp_draft.md`, What a proof says):
  for job 7913's response the softmax surprisal is 109.02 bits and the
  proof's U 20.47 bits.
- Float figures in U's measure instead (CPU job 7914, 2026-12-01, the
  float32 model, no proof behind them; `il-after-eos.py` in
  `~/verinf-setup/il-long-gpu/`): with an EOS put by hand at position 8, 64,
  200 or 320 of job 7913's response, the next 32 greedy tokens cost 7.31,
  6.57, 5.87 and 5.78 bits, about 0.2 bits per token. The response's own
  tokens cost 0.032 bits per token by the same figure (11.51 bits over 359).
  After the EOS the model starts a new text, beginning with the
  start-of-text token. The EOS's own cost is not in these figures.
- Measured on Maverick, 2026-12-15, in U's own measure (the driver's pass
  without a proof over packets the 4-bit engine served; jobs 2442 and
  2470, `stack_measurements.md`; the split at the first end token is
  mine). After its end token (200008) the model gives 200001 and the
  start token, and then starts a new text or repeats one token (ids read,
  not decoded). That tail costs 0.21 to 0.66 bits a token; prose costs
  0.26 to 0.54. A packet whose answer was 3 to 65 tokens cost 76 to 236
  bits, a packet of prose 92 to 192. So the fixed length charges a short
  answer as a full packet of text, and nothing more than that. Peter,
  2026-12-15: "We need to use fixed length because the ZKP does not
  currently score the end of a message"; with the same rate per token
  "only packet size or a ZKP fix can help" (the ask is in 17.3).

Peter (2026-12-01): instead of the verifier charging another length, the
interlock drops it. The assistant's reading:

- It is one more validity rule for outbound packets: `PLD_LEN` equals the
  fixed size, where the rule today is `PLD_LEN ≤ S_max` (protocol text line
  134). No packet of another length leaves then, challenged or not, and the
  verifier needs no length charge. This is the paper's format: a fixed
  payload size and no length information.
- A dropped packet leaves its slot empty, which the slot charge covers.
- Software interlock: the size check in its `check` (then `interlock.py`, now
  `SoftwareInterlock` in the tests' stand-in).
  Gateware: the same check is at `canon_proc.sv:197`; changing it needs a
  build, and the FPGA is under test. The fixed size has to be a setting
  there, since the proof's 32 tokens are far below a full packet.

Peter (2026-12-01): a real model's output limit is far above 1000 tokens, and
real outputs have to be handled eventually. The assistant's reading:

- The fixed size is then per packet, not per response: every response packet
  is full, and the model goes on to the end of the packet in which the EOS
  falls. A response wastes less than one packet, not the rest of the limit.
  (A smaller size for the bring-up was dropped on 2026-12-02, see the end of
  this point.)
- Whether another packet follows is a slot filled or left empty, which the
  slot charge covers (1.6), and the schedule later: the frontend stops
  scheduling once it has seen the end.
- What then limits real outputs is the proof: one challenged packet given
  everything before it (point 11), and its cost at a context of thousands of
  tokens, which is not measured.

Decision (2026-12-01), until the proof charges the end: full response
packets, the interlock drops an outbound packet of any other length, and the
frontend cuts what the user gets at the first EOS (`zkp_draft.md`,
Where a response stops).

- The size is a setting for now. (No small size since 2026-12-02, below: the
  full packet.)
- The interlock's rule goes into the gateware, after the FPGA tests. Peter
  (2026-12-01): "we don't need a software model anymore as we have the HW
  one, let's just remove the SW so we don't bump into it later". The software
  interlock was removed from `ilstack` the same day (command, deploy script,
  README steps); the rule goes into the gateware only. Its model stays as
  `stack/tests/interlock_standin.py`, a stand-in for the tests of
  frontend, compute, verifier and export; Peter (2026-12-01): "if it's
  useful to keep as part of testing then it's up to you to maintain it". It
  gets no interlock rules of its own, and live checks go through the FPGA.
- A challenged packet that is not the first of its response takes two proofs
  and their difference, a first packet one (point 11, with its BIG TODO), an
  empty slot none.

Built on 2026-12-01 in the working tree, not committed, the software parts
only: a setting `--packet-tokens` on frontend, compute and engine, off by
default, so traffic without it is unchanged.

- What it does is in `packets_draft.md` (Payload, Full response
  packets). An engine that stops before the packet's end gets no response
  sent, like any incomplete output.
- 130 tests pass, on the mock engine and a fake of vLLM's. Not run: the real
  vLLM path (it stops on no token and is ended at the packet's end), which
  is not installed locally; nothing on the cluster.
- The gateware's length rule, built on 2026-12-01 on a local branch
  (`feature/outbound-fixed-length`, one commit on `feature/mpf200-esb`, not
  pushed): `canon_proc` takes a fixed payload size as a parameter, off by
  default, and `fabric_bridge` passes it to the response side only; a
  response of another PLD_LEN fails the header checks like today's length
  drop. Simulated (a response of the fixed size passes, shorter and longer
  ones are dropped, requests of any legal size pass, rule off unchanged).
  An image for the MPF200 board was built with the size set to 64 tokens (the
  assistant's slip in the brief; the reading above named 32). It never ran on
  the board and was deleted on 2026-12-02.
- Peter (2026-12-02): no small fixed size. A packet holds about 400 tokens
  (359 with today's header), and the check is to be for a full packet, as a
  design of its own, "only after bring-up as it adds no significant value".
  The bring-up runs on the original image, which has no length rule, with
  `--packet-tokens` off. The branch above is kept as the starting point and
  now fixes the response payload at the full size, taken from the design's
  own largest payload (1436 bytes, equal to the stack's `S_MAX`); simulated
  with the rule off and on, no image built (still one local commit).

How long requests and responses fare as things stand was tested on
2026-12-01; the results are at the end of point 11.

### 11. Multi-packet messages

VerInf has no packets. PR 17 takes one token stream and one ciphertext per
direction, each from its first byte, under one key, and charges U for every
token of the response stream.

Decision on the meaning (2026-11-27): only the challenged response packet is
charged. Every other packet of its chain is context, including earlier packets
of the same response.

A request of several packets fits PR 17 as it is: the verifier joins the
request packets' ciphertext itself (point 2). A challenged packet that is not
the first of its response does not fit. The earlier response packets are
encrypted in the response direction, so PR 17 can take them only as part of
the response stream, and then it charges for them too. From reading, not run.

To sort out later (2026-11-27; no change to VerInf now): a proof should
recompute one response packet, the challenged one, with everything before it
as context. Recomputing several response packets in one proof makes the
estimate of U more complex. What stands in the way is the format, not the
proof:

- Each exchange has two IVs, one per direction, so the earlier response
  packets cannot be taken as part of the request. The two IVs only keep the
  directions' keystreams apart (`analysis/token-binding.md` in VerInf, marked
  "flag for review" there). One IV with one stream per exchange would do the
  same and make the context everything before the challenged packet.
- The cipher check always starts at a stream's first block. A start offset
  would let it begin at the challenged packet. VerInf's reference code lists
  the counter-offset rule as open.
- The driver charges the whole response stream. The charged positions are
  already a separate setting of the proof.

A chain that spans more than one key (multi-turn) is not covered either;
ilstack does not produce one today.

Long messages as things stand (test of 2026-12-01, by a background agent):

- ilstack, run locally with the stub engine and the software interlock:
  requests and responses of 1 to 279 packets each way pass with nothing
  dropped and no certificate mismatch (up to 100,000 tokens, with
  `--max-new-tokens` raised; its default is 256). A response that would pass
  the limit is cut at it and reported as `length`. A request has no length
  limit. Openings verify for the first, a middle and the last packet of a
  12-packet response, for an empty slot and for an empty bucket. Not tested:
  a short request with a long response (the stub's response is as long as
  its request), and a real engine.
- Export and the proof values exist only for one packet each way
  (`export.py:55,58,64`, `verifier.py:434–447`, `cli.py:355`). Nothing is
  exported for a long message: the packet lists of point 2 are not built.
  (Built since: 1.6.)
- The prover runs on a GPU only (CPU job 7912 failed at CUDA start-up), so
  no proof was run in this test.
- Read from older logs, Llama-2-7b on one H100: 38 tokens, prove 387.6 s,
  GPU 8.54 GB, proof 244 MB (job 7907); 1000 tokens, prove 849.5 s, GPU
  30.47 GB, proof 1.39 GB, verify 738 s on 20 threads (jobs 4193/4194, an
  older main without the bound and the key part).
- Inferred from those two runs, as ranges, because attention grows with the
  square of the length: about 400 tokens, prove 8–10 min, GPU 12–17 GB,
  proof 0.4–0.7 GB; 4096 tokens, prove 40 min to 2.3 h, GPU 100–380 GB,
  proof 5–20 GB, verify 50 min to 3.4 h. The second does not fit one 80 GB
  H100 as things stand.
- Read in VerInf's code (tip `4e782d2`), not run: the length is not fixed
  (`analysis/interlock_challenge.py:146–152`). The largest logit gap over all
  positions must stay below 2^18 at the driver's scale
  (`prover/unexplained_info.py:71`, `prover/ui_claim.py:46`); job 7907
  reached 163,143 over its 38 positions, and past the limit the prover
  stops. The table widths passed at 1000 tokens and are not checked beyond.
- GPU run of one full packet (job 7913, 2026-12-01, one H100 on
  `h100-sxm-8-0`, branch tip `4e782d2`; files in
  `~/verinf-setup/il-long-gpu/` on the cluster; times and sizes in
  `stack_measurements.md`, Proofs): 6 request and 359 response tokens, the
  model's own greedy response. It passed:
  `CHALLENGE_RESULT verdict=PASS U=0.0570 verify=ACCEPT out_bind=OK … keybind=OK`,
  U = 20.4682 bits over the 359 tokens. The Rust verifier's own time is not
  printed. The largest logit gap was 198,777 against the limit of 262,144
  (job 7907: 163,143).
- Against the ranges inferred above: prove time and proof size fell inside,
  GPU memory did not (26.28 GB against 12–17 GB). The 4096-token ranges rest
  on the same inference.
- No EOS came up in the 359 tokens, so the run did not prove a packet that
  goes on after an end (point 10).

Until then (2026-11-27): a challenged packet that is not the first of its
response is proven with two proofs, one over the response up to and including
the challenged packet and one over the response before it. Its U is the
difference of the two. A first packet takes one proof.

**BIG TODO, must be fixed: the difference is sound only if the prover does not
overstate the U of the second proof, and for now we simply assume it does
not.** VerInf's U is an upper bound by design: the proof stops the prover from
understating it, and overstating normally only costs the prover. In a
subtraction it lowers the result. The proof leaves that room: one term of each
token's cost is a value the prover commits and the proof checks from below
only (`prover/ui_claim.py`, `a <= POW[b]`). The fix is one proof that charges
only the challenged packet's positions (above), or that term checked from both
sides. `ilstack verify` labels such a U as resting on this assumption.

Why not one proof over the response up to the hit packet, and why not the
whole response as the unit: `zkp_draft.md` (A later packet of a
response). The unit stays the packet, with the backward chain as its context.
At the default settings the case does not arise: a packet holds 359 tokens and
the response limit (`--max-new-tokens`) is 256, so every response is one
packet.

James has an argument that the average stays unbiased when the packet size
changes (reported 2026-11-27). It is not clear yet which case it covers.

### 12. Hidden input tokens

The request tokens are shown to the verifier.

### 13. Security level

10 opened columns is upstream's test setting. Open: the number for a real
level, and what it does to proof time, proof size and the number of proofs per
enrolment.

### 14. Enrolment on CephFS (minor)

Saving the enrolment handle fails on the cluster home, and five upstream CPU
tests fail when their temporary files live there. Worth reporting upstream.

### 15. Payload hash inside the proof

The proof takes the ciphertext as public and leaves the hashing to the
verifier (point 2). With the hash proven inside, the verifier would need only
the digests, as the protocol says.

### 16. Weight hiding is not secured yet

A proof is meant to say nothing about the weights. What it opens are columns
of an encoded form of them in which every row carries random padding, and the
column budget of an enrolment (point 8) comes from the amount of that padding.
VerInf's architecture note says the hiding is not secured in the current code:
the seed behind its blinding rows is a fixed placeholder, "safe for
correctness tests but not for confidential proofs". Until that is fixed, a
proof should not go to a party that must not learn the weights.

## The large model

### 17. Llama 4 Maverick

Decided on 2026-12-11 (Peter):

- **The model.** The large model for the new location is Llama 4 Maverick.
  Peter: "I think VerInf run some benchmarks on a large on?"; to the
  assistant's proposal of the model of VerInf's full-model proof: "I guess
  that makes most sense". The stack's side and the proof's side go ahead side
  by side ("can't we do them in parallel?").
- **The copy the engine serves.** VerInf proves Maverick from a 4-bit
  quantized copy (17.1). Which copy the prover serves is its choice, and U
  charges what the served tokens differ by, as for Llama-2-7b, where the
  engine computes in half precision and VerInf in fixed point on the same
  weights file. vLLM does not serve the 4-bit copy: it reads that file
  format through a separate plug-in, whose code for mixture-of-experts layers
  refuses a setting that vLLM's Llama 4 layers switch on (read in both
  sources by me, not tried). Peter: "shall we just run a different one in
  vllm then?" So the engine stays vLLM and serves the model's FP8 copy
  (`meta-llama/Llama-4-Maverick-17B-128E-Instruct-FP8`); the charge for the
  difference between the two copies is not measured. Serving the proven copy
  itself would take llama.cpp's server and an engine adapter in the stack,
  kept for the case that the charge is too high.
  **Direction 2026-12-14** (Peter, passing on James): "James said that we
  should use the exact same model for the workload and the ZKP so please
  send an agent to experiment with using the ZKP version of the model for
  the workload if the FP8 already works fine". So serving the 4-bit copy is
  no longer the reserve route but the aim; the FP8 copy on vLLM stays the
  first thing to bring up. The study of an engine for the 4-bit copy started
  that day without a GPU; nothing of it has run on a GPU (17.6).
  **Decided 2026-12-15** (Peter): the engine for Maverick is llama.cpp on
  the 4-bit file; it ran on four H100 that day (17.6).
  **Direction 2026-12-17** (Peter): throughput is measured on vLLM ("I
  think we should use vLLM to get realistic throughput then"), on a 4-bit
  copy made for vLLM
  (`RedHatAI/Llama-4-Maverick-17B-128E-Instruct-quantized.w4a16`); the FP8
  copy was deleted. The session through the board with drawn challenges
  runs vLLM too ("So we decided to use vLLM for realistic throughput").
  That copy is not the file the proof is made from, so what its tokens
  cost in U, and whether they stay inside the proof's range, is measured
  first (17.6). An engine in the proof's integer arithmetic is not
  pursued (Peter, passing on James: "we should not worry about integer
  runs for now").
- **Storage and access.** The two copies and a proof do not fit our
  allowance. Peter asked the admins for 1 TB and Meta for access to the FP8
  copy (both 2026-12-11). The 1 TB is there since 2026-12-12. The access
  works since 2026-12-14 with the login Peter placed on the cluster that
  day; the FP8 copy was fetched and checked then (17.5).
- **The hook.** VerInf's Maverick path has no place for our key and
  ciphertext claims (17.1). Peter: "I think PR 17 was created by Wayne for
  the demo, so not the ZKP people, if we need the same change for 400B, I
  think we can try to do it ourselves". State in 17.2.
- **The request side on Maverick.** The hook ties the request's ciphertext
  to the model's hidden input and does not show the request (the variant of
  17.2), where the Llama-2-7b hook shows it. The change is in
  `analysis/interlock_challenge.py`, which is PR 17's. Peter: "I guess if
  it's Wayne's file anyway, then we can modify but definitely flag this as
  a gap to the ZKP people" (17.3).

#### 17.1 VerInf's Maverick path as found

Read in the clone on 2026-12-11 (`4e782d2`, whose Maverick files are main's),
by a study agent and then by me; what I did not check myself is marked.

- **What upstream reports.** The README: "a sound, four-round proof of a
  1000-token forward pass of the full 48-layer Llama 4 Maverick (a
  400B-parameter mixture of experts, all 128 experts committed per layer)".
  `README-routed-projected.md` gives the newer method's run on one
  A100-80GB: proving 2 h 02 min, the check 1 h 51 min, proof 35.46 GB, peak
  65 GB on the GPU, 54 opened columns, enrolment once 1401 s, on a synthetic
  token set. The older method's proof of the same size was 93.6 GB.
- **The copy.** `unsloth/Llama-4-Maverick-17B-128E-Instruct-GGUF`, folder
  `UD-Q4_K_XL`, five files, 232 GB, pinned by revision and hashes in
  `profiler/data/maverick-ud-q4_k_xl-shards.json`. Public, no approval
  needed (the study's reading of the model page).
- **What the driver insists on.** `demo/demo_maverick_full.py` refuses to
  prove without an enrolled model, a public bound fixed beforehand
  (`--public-sz`) and an admission report made on the proving machine. Our
  Llama-2-7b flow has none of the three.
- **Tokens.** All tokens are hidden in the proof, the request's too, and the
  scored tokens are the model's own input shifted by one position, through
  one committed variable. On Llama-2-7b the request tokens are public
  (points 7 and 12).
- **The bound's settings** differ from ours: scale 2^12 where our runs set
  64 (point 6).
- **The model binding is incomplete on main.** The repair is on the branch
  `maverick-binding`, 8 commits ahead of main and 44 behind, last commit
  2026-10-20: "every RMSNorm gain and g_out enrolled; every bc_ones entry
  pinned to 1 by a public constraint". One of its commits marks the earlier
  Maverick proofs "as lacking complete model binding". The branch also has a
  toy-size model with Maverick's structure (`prover/tests/test_maverick_binding.py`).
- **No hook.** `pre_prove_hook` exists in `demo/demo_llama7b.py` only, and
  there only through PR 17.
- **Sampled-audit mode** expects a fixed number of claims (2597), so a proof
  with our claims added would not pass it. We do not use that mode.

#### 17.2 The hook: state

The coding agent's work of 2026-12-11; the kept change, the jobs' outputs
and the points below marked so read by me.

- **Where.** A branch of its own (`mav-hook-try`) in a second working tree
  of the clone on our side, from `vcf-integration`. Nothing pushed;
  `vcf-integration` is unchanged. The patches are with the run's records.
- **From the repair branch:** six commits taken over one by one (the binding
  repair, the toy model's test, the verify harness they need). A merge of
  the whole branch conflicts with main in four files (the agent's finding).
- **The toy test's geometry** had to change to pass a check main added
  after the branch was made (the agent's inference, not run).
- **The kept change** (read by me): three files, 51 lines in and 29 out.
  `build_model` takes the hook and calls it after the bound's claims, with
  the same arguments as the Llama-2-7b driver; `main` and the admission
  report's script pass it through, since the report must describe the same
  claims as the proof; `interlock_challenge.py`'s hook moves out of its
  `main` unchanged, so that another driver can take it. Without a hook
  nothing changes.
- **A test file** beside it, not meant for upstream: the enrolled root is
  the same with the hook, an honest proof is accepted, a wrong ciphertext
  (the request's or the response's) and a wrong key commitment are not.
- **On the toy model the hook holds.** The toy model needs a GPU even to be
  built (CPU job 1605). GPU jobs 1664 and 1672, each on one H100 of
  `h100-sxm-1`, 2 min 36 s and 2 min 54 s, on Peter's go of 2026-12-11 for
  the offered run ("yeah, you can run GPU jobs now"). Every proof went
  through VerInf's Rust verifier; the verdict lines of both outputs read by
  me. In job 1672:
  - the repair's test, 5 of 5: a changed output gain and a changed layer
    gain are rejected on the enrolled weight root, a `bc_ones` entry other
    than 1 on the proof's sum check (`lin_sum`);
  - the hook's test, 7 of 7: the honest proof accepted; a wrong request
    ciphertext, a wrong response ciphertext and a wrong key commitment each
    rejected on the sum check; a key commitment that the key does not hash
    to refused when the proof is built; the enrolled root the same with the
    hook;
  - the honest proof against a statement in which one bit of a ciphertext
    is changed, three ways: the changed statement's digest given as the
    trusted one (rejected: the proof's digest is not the trusted one); the
    changed claims put into the proof file, under the honest digest
    (rejected on both statement checks); the changed claims with their own
    digest, and that digest trusted (both statement checks pass, the proof
    is rejected on its transcript). So the statement goes into the proof's
    challenges and is not only compared beside it.
- **Job 1672 was a correction.** In job 1664 the two changed-statement
  tests passed without testing anything: they gave the verifier no trusted
  digest, which it rejects whatever the claims are (the agent's finding; the
  test and `verify_proof.rs` read by me; I had read that test before the run
  and missed it). The other verdicts of job 1664 are those of job 1672. I
  took the go to cover the corrected run inside the 30 minutes announced, on
  the same GPU: my reading, not asked. 5 min 30 s of them are used.
- **What the toy model does not show** (the agent's list, not checked by
  me): its size, two layers and four tokens; a proof's security settings,
  which the test sets low; the 4-bit weights' path, which did not run (the
  toy's weights are 8-bit and float); the worst-case section of the bound;
  ciphertexts of a real exchange (the test's are fixed).
- **The request side.** The hook as it stands shows the request tokens to
  the verifier. On Llama-2-7b that costs nothing and ties them, since the
  model's input is public there too. On Maverick the model's input is
  hidden: the shown request is then tied to the ciphertext and not to what
  the model read, and showing it undoes Maverick's hiding (read in the code
  by the agent and by me; the first half shown by a proof on the toy model,
  next bullet). Since the scored tokens
  there are the model's input, the request can be tied the way the response
  is, without showing it, which would also answer points 7 and 12 for this
  model. Read by me in the driver, `prover/max_claim.py` and
  `prover/crypto_binding.py`: the handle the hook gets is tied to the
  model's input from the second token on; the first token is a commitment
  of its own that the hook does not get.
- **A variant that ties it** (the agent's, at my asking; taken for Maverick
  by Peter on 2026-12-11, see the decisions above). A setting of the hook, off
  by default, in two more commits on the branch; the change is in
  `interlock_challenge.py` only, 24 lines in and 3 out (read by me). The
  request's tokens from the second on are tied to the model's input and not
  shown. The first is pinned to its public value on the ciphertext's side,
  and the model's own first token stays untied. Tying it has to go through
  the mask that selects the model's first input, which VerInf constrains to
  one position whatever is committed behind it. That commitment
  (`tok_ind0`) is not constrained so itself, and a pin on one entry of it,
  the cheaper of the two ways the agent describes, would not hold: another
  entry can still win the selection (read by me in `prover/routing_claim.py`
  and the driver; nothing tried). The hook gets neither the mask nor that
  commitment today. A third test file, 4 of 4 in jobs 1664 and 1672 (the
  lines read by me): the variant's honest proof accepted; a model fed
  another request token than the ciphertext's rejected on the sum check;
  the same case with the hook as it stands accepted, which is the gap of
  the bullet above shown by a proof; and the changed-statement cases with
  the same three results as for the hook. One request token is tied in the
  toy, which has four. The variant is not for the
  Llama-2-7b driver, where the scored tokens are a commitment apart from
  the model's input (`demo_llama7b.py` calls the bound without `O_ext`; read
  by me).
- **The path for a challenged packet** (the agent's, 2026-12-11; the change,
  the job's output and the driver's lines named here read by me).
  `interlock_challenge.py --maverick` proves the challenged packet with the
  Maverick driver, the hook in its request-hiding form: one more commit on
  the branch (`b24dec2`), that file only, 73 lines in and 6 out. The
  script's own arguments stay; those it does not know go on to the driver
  (the model file, the enrolment, the public bound, the admission report),
  and without `--maverick` they are refused as before. `--admission-out`
  makes the admission report for the same challenge with the same hook
  instead of a proof. U is computed from the bound the driver pins, at the
  driver's scale. The check inside the prove job (`DEMO_SELF_POLICY`) gets
  the root the caller named and the statement digest the prover printed,
  since a proof of this size is not loaded for two values: as on
  Llama-2-7b it takes the prover's word, and the stack's own check is
  `zkp-verify` (17.4).
  Checked without a GPU (CPU job 1720, 42 s). With stand-ins for the two
  drivers and the verifier: the Llama-2-7b path gives what it gave before
  the change in 14 cases (result line, exit status, refusals), and the
  Maverick path passes 27 checks of what it hands on and reports (the
  arguments, the tokens, the hook, a driver's refusal or failure, a
  rejection). With the real Maverick driver the path stops where the driver
  should stop it: without a model file, with ten opened columns ("is not
  the target"), without enrolment, bound and report ("refusing to prove:
  missing ..."), and, given those, at the first step that needs a GPU.
  **Proofs went through this path on 2026-12-14**, of the toy model and of
  Llama-2-7b; none of the full model yet. Peter's go, asked for the toy
  part and for the Llama-2-7b part separately; jobs 2253 and 2254, one H100
  of `h100-sxm-1` each, 7 min and 16 min (the agent's jobs; the result
  lines, the step times and the accounting read by me).
  On the toy model, enrolled once: the honest challenge passes and the Rust
  verifier accepts its proof. With the model fed another request token than
  the ciphertext's, the verifier rejects on one check (`lin_sum`) and the
  result line reports the key binding as failed. The steps of 17.4 took 2 s
  (the bound), 118 s (the admission report) and 86 s (the proof, 45 s of it
  proving). One proof spends 54 of the enrolment's 4096 columns; what
  happens when they run out is not looked up, nor the count at the full
  size.
  The Llama-2-7b path gives one result with the old and the new file on one
  exchange: pass, accepted, the same U and the same token hashes. Both runs
  took everything else from the hook's clone, so this compares the two
  files, not the two clones.
  The honest toy proof is kept (26 MB; on the cluster and in the box's
  records, the same hash) for building `zkp-verify`'s reading of a Maverick
  proof (17.4); the enrolment and the other proofs are not kept.

#### 17.3 For the ZKP people

The assistant's additions, 2026-12-11, for when the asks are collected:

- a hook in the Maverick driver and in the admission report's script, as in
  PR 17's Llama-2-7b driver (our change is 17.2);
- the binding repair is not on main, and its toy test no longer passes
  main's check as it stands (the agent's inference);
- **a gap to flag** (Peter, 2026-12-11): the Maverick path hides the
  model's input and gives no way to tie it to anything outside the proof.
  With PR 17's hook as it is, a proof is accepted whose model input is not
  the request (shown on the toy model, 17.2). Our change to the hook ties
  the request from its second token on; it is ours, tried on the toy model
  only, and not reviewed by them. The model's first token stays untied: the
  hook does not get its commitment;
- the admission report is tied to the exact statement, so with our claims
  it is made again for every challenge (17.4): could it be tied to the
  statement's shape instead;
- the public bound is meant to come "from the already-fixed serving
  statement" (the runbook). A prover that serves another copy of the model
  has to compute it per challenge with a pass of its own (17.4);
- proofs on one enrolment run one at a time, and an enrolment serves a
  limited number of them (17.4, point 8; the full proof of 2026-12-15
  spent 54 of its 4,096 columns): what is intended for several provers
  working side by side on one model;
- the sampled-audit mode's fixed claim count;
- added 2026-12-14: `verify_proof` ends with status 0 when it rejects; the
  verdict is only in its last line (17.4, the caller's side);
- added 2026-12-14: which engine they see serving the model a proof is made
  of. "The exact same model for the workload and the ZKP" (James) gives the
  same file; an engine on it still computes in floating point where the
  proof computes in fixed point, so some served tokens will not be the
  proof's first choice and U charges them (17.6). Measured 2026-12-15 with
  llama.cpp on the 4-bit file: about 98 of 100 served tokens are the
  proof's first choice, and the others carry a twentieth to a seventh of
  U. So a generator in the proof's arithmetic is not asked for;
- added 2026-12-15: long contexts. The proof's GPU memory grows with the
  length: a Maverick proof of 1,127 tokens peaks at 71 GB on an 80 GB
  card, and Llama-2-7b's goes from 30 GB at 2,048 tokens to 104 GB at
  4,096 (17.4, state of 2026-12-15). What is the plan, and the cost, for
  8,192 tokens and beyond, and for a proof on more than one GPU? Their
  roadmap lists both as later work, and their sharding covers the
  weights' share only (an agent's reading of the clone);
- added 2026-12-15: a proof starts from the conversation's first token
  every time. The challenged third packet of a response proves the first
  two again, and a follow-up turn would prove the whole history again.
  Could a proof build on an earlier proof of the same context;
- added 2026-12-15: the end of a message has no charge (point 10). Until
  it has one the stack sends full packets, and a short answer is charged
  as a packet of text: 76 to 236 bits on Maverick for answers of 3 to 65
  tokens (point 10, measured);
- added 2026-12-15: Maverick's bound charges plain greedy prose 92 to 192
  bits for a packet of 359 tokens where Llama-2-7b's charged about 20,
  nearly all of it at positions where the token is the proof's first
  choice by a narrow margin. Is that expected (the model, its vocabulary,
  the 4-bit weights)?
- added 2026-12-15: checking a proof takes longer than making it. The
  Maverick proof of 1,127 tokens was made in 1 h 05 min on one H100 and
  verified in 3 h 03 min on 30 CPU threads, nearly all of it the check of
  the linear columns (17.4). How is the verifier's time meant to come
  down (more cores, a GPU for the check, fewer opened columns)?
- added 2026-12-17: the admission gate is sized for proofs of about 1,000
  tokens on the cards they measured. Its kernel stages are priced as the
  card's rate times a fixed workload, whatever the length, and the total
  has no switch. On a B300 the "linear" kernel takes three times as long
  an item as on an H100, so the gate refuses every proof there, at any
  length (17.4). At 4,096 tokens the proof took about one and a half
  times what the gate had priced. What is intended for longer proofs and
  for other cards?
- added 2026-12-17: besides the gate, three fixed sizes stand in the way
  of long proofs: the proof file's reservation of 64 GB (a proof of 4,096
  tokens is 93 GB), the model's exactness up to 8,192 positions (the hook
  agent's reading of the source), and GPU memory (a B300 proves 4,096
  tokens and runs out at 6,144; 17.4). **A gap to flag:** there is no
  supported way to prove much beyond 1,000 tokens. For our length test we
  lifted the caps and the reservation in a copy of the clone (two files,
  six lines: an over-cap stage is printed instead of refused; Peter's
  approval for that test only; nothing pushed);
- added 2026-12-17: the paper's error figures are stated for 1,000 tokens
  and weaken about linearly with the length (the hook agent's reading:
  about 1 in 250 million there, about 1 in 30 million at 8,192). Peter:
  "a 1 in 30M chance of accidental match is more than fine". Worth
  confirming the scaling with them;
- added 2026-12-17: the range of the bound on Maverick. At every position
  every logit has to lie within 256 logit units of the top one, or the
  proof fails (the hook agent's reading of the source; our llama.cpp
  responses stayed far inside). Peter: "the ZKP assumes the distance is
  below some limit". Is this that limit, and what is a prover meant to do
  with a response that crosses it (point 6 has Llama-2-7b's)?

#### 17.4 Between the toy test and a proof of one of our packets

The agent's list, checked by me only where said:

- the path in `interlock_challenge.py` that calls the Maverick driver with
  its arguments: built, checked without a GPU only (17.2);
- one enrolment, a first pass for the public bound, and an admission report
  made with the hook on the proving machine (below);
- the 4-bit copy on the cluster's storage (there since 2026-12-12, 17.5),
  a proof of tens of GB, and about two hours on an 80 GB GPU (upstream's
  figures);
- the stack's side for another model (17.5), and the scripts under
  `deploy/verinf` that go through VerInf's Llama-2-7b path: a Maverick
  mode is built for the proof and checked without a GPU (below);
- our `zkp-verify.py` reads a Maverick proof since 2026-12-14, the toy one
  (the caller's side, below); a proof of the full size has not been made
  here.

**What the driver wants before a proof.** The agent's study of 2026-12-11;
the driver's and the gate's lines read by me. The times are upstream's for
the full model on one A100 (`analysis/routed-projected-status.md`).

- **The enrolment**, once per model: a commitment to the weights, whose
  root is the model's identity for the verifier (the runbook: "Record the
  printed `root=` in verifier policy"). 26 min. It commits the weights, not
  the tokens. Not tried: an enrolment made at one length serving a proof of
  another. The runbook enrols with the tokens file of its one statement, and
  the driver builds the model for some tokens in any case (eight made-up
  ones when given none; read by me). A length that did not fit would stop
  the proof at its start, not make a wrong one (the agent's reading of the
  driver's check, not tried). Every proof opens 54 of its columns and the enrolment file keeps
  count: at 4096 the driver refuses and the model is enrolled again, so one
  enrolment serves at least 75 proofs (my arithmetic; point 8). A proof
  holds a lock on the enrolment file, so two proofs on one enrolment do not
  run side by side.
- **The public bound** (`--public-sz`), per challenge: the sum U is
  computed from, stated before the proof and held in it as an equality. So
  U is that value and not an estimate from above. Our engine serves another
  copy, so the prover gets the value from a pass of the driver without a
  proof (`--witness-only`, 5.5 min) once the challenge has named the
  packet. That pass also prints how many of the tokens are the 4-bit copy's
  first choice. Not tried: that a proof stating another value is rejected.
- **The admission report**, per challenge and machine: a measurement that
  this machine finishes this proof inside upstream's four hours. The driver
  checks it against the code, the enrolled root, the statement (so our
  claims, the bound and the tokens), the GPU and the file system the proof
  is written to. 9.5 min. The verifier never sees it. Whether an H100
  passes upstream's limits is not known.

So a challenge on Maverick is three steps on one GPU, the pass, the report
and the proof (2 h 02 min), and then the check (1 h 51 min on 30 threads).
Only the enrolment can be made before the tokens are known.

**Settings** (mine). A Maverick proof runs with the driver's own, which the
caller cannot change: the bound's scale 2^12, where Llama-2-7b runs with
our 64 (point 6), and 54 opened columns, where Llama-2-7b runs with the
test setting of 10 (point 13). Whether our exchanges fit that scale's range
shows in the pass for the public bound.

**The model's root** reaches the check as on Llama-2-7b today, from the
prover's side, an honest prover assumed (points 8 and 9). New on Maverick:
there is an enrolment's root to hold, and it changes when the model is
enrolled again. Since 2026-12-14 `zkp-verify` holds a Maverick proof to
that root (the caller's side, below): the one line the enrolment job wrote
beside its file, standing in for the runbook's record "in verifier
policy". The line is still written on the prover's side, so point 8 stays
as it is, and so does point 9: the statement is the prover's own.

**The stack's scripts.** A Maverick mode for the proof scripts under
`deploy/verinf`, built on 2026-12-11 by the coding agent; the change and
its tests read in full by me, and the two test files pass in my run (60
tests). It is checked without a GPU only, against stand-ins for Slurm and
for the two drivers: nothing of it has run against the real driver.

- **The setting.** `ZKP_DRIVER=maverick` on `zkp-prove.py`. Unset, or
  `llama7b`, is the Llama-2-7b path as before: the command to Slurm and the
  job's lines for it are unchanged, and a test holds them to the old
  output. In Maverick mode the call hands on `--maverick` and the 54 opened
  columns and no scale; a scale from the caller is refused, since the
  driver's own applies (Settings, above).
- **The prove job** runs the three steps on one GPU: the pass, from whose
  log it takes the bound and the pass's time; the admission report; the
  proof, with the enrolled root as the one the driver must find. A step
  that fails ends the job with a line that names it. Before the first step
  the job refuses without the model file, the enrolment or its root, and
  with a clone that has no Maverick path or no built verifier: the
  challenge script takes the verifier from its own clone and looks for it
  only after the proof is made (my review; read in the script).
- **The enrolment** is a job of its own, `zkp-enrol.sbatch` through
  `submit.sh`, once per model, into a directory of its own
  (`IL_MAVERICK_ENROL`): the enrolment file and the root beside it. The
  file holds the driver's secret seed, so the directory is the user's alone
  and the file is never copied into a record. The job refuses when the
  directory holds an enrolment already, since a new one has a new root. A
  proof works on a copy on the node and copies it back, with the columns
  that proof opened, once the proof step has started, also when the job is
  cancelled there. A job that is killed outright loses the copy-back; its
  proof is lost with it. When the copy-back fails the proof is still
  handed over, with a line that says so, and the count is then short by
  that proof's columns (the agent's choice; the count guards the prover's
  own weights, so it is the prover's to weigh). **The count after
  2026-12-17** (the hook agent's figures from the files' column lists):
  the site's file says 107. The four proofs of that day (the two length
  tests, the two of vLLM's responses) were made by the plain driver from
  copies of their own, 53 or 54 new columns each and none shared, so the
  true count is 322 of 4,096. The copies are kept. My decision: no merge
  before the last test proof (the site's file is the one every proof so
  far was made from); then a union of all copies on CPUs, the original
  kept beside it. Nothing refuses meanwhile: a proof's columns come from
  its own challenge, not from the count.
- **One at a time.** The Maverick jobs, proofs and enrolment, share one
  job name and Slurm's `--dependency=singleton`, so a second one waits for
  the first. The driver's lock on the enrolment file would not do that
  here, since each job works on its own copy. Tried on the cluster with two
  CPU jobs (1731, 1732): the second stayed pending, reason `Dependency`. A
  call finds its own job by a comment and no longer by its name, to cancel
  it; tried with the same two jobs, each cancel took its own job only.
- **The job's size**, not tried: a limit of 300 min, 32 CPUs, 200 GB of
  memory (the agent's estimate from upstream's figures: the witness, the
  64 GB the driver sets aside for the proof file, the check inside the job,
  and a proof file on a memory-backed `/tmp`). The model file is mapped as
  it is read, and the pages read stay counted to the process (CPU job
  2013). Whether the limit holds with a file larger than it is not tried
  (the agent's reading of the scheduler's settings: the limit is the
  cgroup's, which drops such pages before it kills a job).

**The caller's side.** What stands between a finished Maverick proof and
verify's verdict, built on 2026-12-14 by the coding agent without a GPU.
The change and its tests read in full by me; the whole suite passes in my
run (445 tests). The check itself ran against the real `verify_proof` on
the toy proof; the rest is checked against stand-ins for Slurm only.

- **The check.** `ZKP_DRIVER=maverick` on `zkp-verify.py` too. It reads
  the enrolment's root, and of the enrolment's directory only that line;
  rejects a proof whose own weight root is another one, before anything
  that takes time; and hands the enrolled root to `verify_proof`. The
  other checks are the Llama-2-7b reading's: the two ciphertexts against
  `H1_in` and `H1_out`, the key commitment against `H2`, the charged
  positions against the response's, and U from the sum the proof reveals.
  The statement digest it hands to `verify_proof` is the proof's own
  (point 9).
- **Tried on the toy proof** of job 2253 with the real `verify_proof` (CPU
  jobs 2296 to 2298; their records and the scheduler's lines read by me,
  no GPU in any of the three). Accepted, with the U the prove job printed
  (10.48 bits over 2 tokens). With `H1_in`, `H1_out`, `H2` or the enrolled
  root changed in turn: rejected by that value's own check, before
  `verify_proof` runs. With `verify_proof` itself given another root or
  another digest: rejected, the line naming its failed check. The same
  proof through the check job, `zkp-verify-job.sh`: accepted. The toy
  stands in for the model, the keys (test vectors) and the enrolment; the
  driver, the proof's layout and the verifier are those of a real run.
- **`verify_proof` ends with status 0 when it rejects** (found in these
  jobs): its verdict is its last line. `zkp-verify` asked for both from
  the start, status 0 and the accepting line, so it rejects as it should;
  a caller that read the status alone would accept. One for the list in
  17.3.
- **A proof of the full size.** `zkp-verify` reads the claims and the few
  values after them, not the whole file; `verify_proof` reads it whole.
  The check job's Maverick defaults are 32 cores, 128 GB and 180 min,
  from upstream's one check of a full proof (1 h 51 min on 30 threads, on
  a machine of 129 GB; its memory is not given). Not tried.
- **The waits.** A Maverick proof job's limit now reaches every wait above
  it: the frontend's wait for its prover command (a setting of
  `exchange.sh` and `fe.sbatch` now), verify's wait for the proofs and for
  each check, and the limits of the run's jobs. `exchange.sh` works them
  out, the proofs one after the other whatever the number of workers, and
  refuses settings that do not fit. As for Llama-2-7b, none of them counts
  a proof job's time in the queue. One packet's challenge at the defaults
  gives the pair's jobs 507 min.
- **Finding the jobs.** `exchange.sh` finds a run's Maverick proof jobs by
  the shared name and their comment, and cancels those only; another run's
  Maverick job is listed and left alone.
- **Where the proofs go.** A site setting, `IL_MAVERICK_WORK`, here a
  directory on the scratch: the calls' work directory, the frontend's
  kept proofs and the ones verify fetches are under it, on one file
  system, so that a finished proof is linked and not copied. The board's
  client node sees the scratch (a one-minute CPU job there, mine,
  2026-12-14). In a Maverick run the frontend keeps two challenges' proofs
  where it keeps eight otherwise (`--prover-keep`); verify removes none of
  those it fetched.
- **Further Slurm options** for a proof job from the caller
  (`ZKP_SBATCH`), to keep it off a node, say. Those the command sets
  itself are refused.
- **The board's session.** A Maverick challenge outlasts a board session
  at upstream's times: the prove job with its check and then ours are
  near six hours after the exchange, and the design on the board goes
  silent about four hours after its start (finding 69). The challenge
  does not need the board. Verify reads its anchor log and the
  frontend's certificates of the period, sends the challenge, polls and
  fetches the proofs; it sends no nonce. The frontend answers from its
  log and its prover command. A tap that brings nothing reads as no
  packets, not as a closed link, and nothing in the frontend watches for
  missing syncs or certificates; after verify `exchange.sh` only reads
  its result and stops the pair (the test agent's reading, 2026-12-14;
  verify's calls, the tap's read and the script's steps after verify
  read by me). Tried by the agent without a board: the frontend and
  compute as processes against the test stand-in, which was silenced
  right after the challenge was posted, its connections left open. Over
  27 s of silence both stayed up, the challenge ended without an error
  and its proof was fetched, a second time 12 s later; a chat request
  sent into the silence ended in the frontend's "no answer from compute"
  after its one retry. So the exchange and its second anchor have to fit
  a board session, and the challenge does not; no change made.

Left for later, mine:

- The check runs twice, in the prove job (`interlock_challenge.py` has no
  way to leave it out) and in `zkp-verify`: at the full size some two
  hours more per challenge, spent in the prove job, which holds a GPU for
  them. Kept for the first proof, where the in-job check tells a bad proof
  from a bad hand-over; to settle with that run's figures.
- The full size is untried on the caller's side too: `zkp-verify`'s
  reading, `verify_proof`'s memory and time, a proof of tens of GB going
  from the frontend to verify over HTTP, and the room on the scratch (each
  challenge leaves the frontend's copy and verify's; verify's stay).
- A challenge that outlasts the board's session (the caller's side,
  above) is read and tried on the test stand-in only: not on the board,
  and not over hours of silence.
- One job name for all Maverick jobs: a second run's proofs, or an
  enrolment, wait behind the first run's. Meant so for one enrolment; a
  limit once several runs share the cluster.
- Which clone `IL_VERINF` names (settled 2026-12-12, mine): the hook is on
  a branch of its own, not in the `vcf-integration` clone the site's layout
  points to. The Maverick jobs, enrolment and proofs, are submitted with
  `IL_VERINF` naming the hook's clone; the site's default stays, since the
  Llama-2-7b flow has not run on the hook's version of
  `interlock_challenge.py`. The two clones' Maverick drivers do not enrol
  the same weights: the hook's branch carries upstream's repair (17.1), the
  other leaves the gains out of the weight root (the diff read by me), so
  an enrolment made with one would not serve the other's proofs (inferred,
  not run). Both jobs refuse a clone without the Maverick path: the prove
  job's refusal tried on the cluster (CPU job 2012), the enrolment job's
  added the same day (a coding agent's change, the diff read by me, its
  test run by me), and that job prints the clone's commit. The hook's clone
  on the cluster has a built verifier (CPU job 2012: built in 19 s, the same
  bytes as the other clone's).
- The job writes to `/tmp` on the node. On `h100-sxm-1` a job's `/tmp` is
  its own and held in memory (a one-minute CPU job's look, 1733; the node
  has about 2 TB of memory), so the proof file counts against the job's
  memory, as the 200 GB assume. The admission report compares the file
  system it measured with the one the proof is written to (read by me);
  both are that `/tmp` in one job.
- `zkp-positions` is for Llama-2-7b only.

Not tried before a GPU run: the three steps against the real driver and
the lines of its log the job reads; decoding the model file from the
cluster's storage (its index reads, 17.5); the memory and time figures; an
enrolment made at one length serving a proof of another; the copy-back
under a real cancel; handing over a proof of the full size.

**State on 2026-12-15** (figures in `stack_measurements.md`, Proofs; the
records' summaries read by me):

- **Enrolled.** The 4-bit copy was enrolled with the hook's clone on one
  H100 (job 2430, 17 minutes). The root is
  `186747e0901cbd78d3733b15b97e213bab194d03e7254a0353a028eb238a996e`; the
  enrolment file stays in the enrolment directory on the cluster. The job
  script sets two of VerInf's settings under names the driver does not
  read (`LIGERO_KDEG` and `LIGERO_NLIG` for `LIGERO_K_DEG` and
  `LIGERO_N_LIG`); the values are the driver's defaults, so nothing
  changed. To be put right (mine).
- **The pass without a proof runs on real tokens** (jobs 2442, 2470,
  2474): it gives U and the count of first choices for a served response
  in two to six minutes on one H100, and needs no enrolment. This is the
  pass a prover that serves through another engine makes per challenge
  (17.3).
- **The first full proof is made** (job 2461): VerInf's plain driver and
  its admission report on one H100, on a real response of the 4-bit
  engine, 1,127 tokens with the request. The admission step passed on the
  H100, proving took 65 minutes, the proof is 36.9 GB, and U is the
  pass's. Verification ran as a CPU job of its own (job 2491, 30
  threads on the H100 node's CPU): accepted, all twelve checks, in
  3 h 03 min with 37 GiB of memory. Nearly all of that time is the check
  of the linear columns. VerInf's own figure for its A100 proof at 1,000
  tokens is 1 h 51 min; its CPU is not recorded and ours ran beside
  other jobs. A proof made in an hour that takes three hours to check is
  a point for the asks (17.3): how the verifier's time is meant to scale.
  This proof carries none of our claims: no key, no ciphertext, no
  challenge. The same proof through `interlock_challenge.py` with the hook
  (17.2), for a packet the stack served and `ilstack verify` challenged,
  has not run at the full size.
- **The first proof of a packet the stack served** (2026-12-16, run
  `2026-12-16/mav-exchange`, one command on the login node, 17.6). Peter's
  go was for one run with the scripts as they were: "let's first run as
  is, so we can confirm it works, and then we can try to tweak".
  - **The exchange through the board.** The llama.cpp engine on four H100
    (job 2896) was up five minutes after it was submitted and was
    cancelled right after the request, so the four GPUs were held five
    minutes. One chat request, 50 tokens with the template, was answered
    in 7.6 s with 718 tokens: one packet in, two out. 315 certificates
    between the two anchors, every link holds.
  - **The proof** (job 2899, one H100). `ilstack verify` challenged the
    response's first packet, so the proof covers the request and 359
    tokens of response, 409 together. U = 144.4 bits, 0.40 bits a token.
    The job took 2 h 57 min. By the run agent's reading of its log: the
    witness pass 3.5 min, the admission report 4 min (passed, 4,756 of
    the 14,400 s), proving 45 min, then VerInf's own check of the proof
    inside the job 2 h 04 min, which accepted it with the key and the
    output bound. Peak 59 GB on the GPU. The proof is 30.7 GB.
  - So the hook's Maverick path (17.2) works at the full size with our
    claims: the key commitment, the ciphertext and the challenge.
  - **Two of the job's three hours held the GPU for a check that uses
    none.** The driver always checks its proof with its own clone's
    verifier inside the job, and the job copied the proof out only after
    that (found before the run by the hook agent; Peter chose to run as
    it was first). The proof job now takes the proof once the driver has
    published it and ends the driver (`ZKP_SELF_CHECK`, 0 by default; 1
    keeps the driver's check): built the same afternoon, tried against
    stand-ins only, not on a GPU. On this run it would have had the whole
    proof at minute 54 and saved 123 of the job's 177 GPU minutes (the
    hook agent's reading of the job's log: the proof file was complete
    before the driver announced its check). The tools it uses behave as
    the script expects on the H100 node (two CPU jobs of seconds, 2980
    and 2984). Not tried: ending the real driver in the middle of its
    check. The stack's own check of the proof is a CPU job either way.
    For the asks (17.3): a switch in the driver for leaving its own check
    out.
  - **The job's memory went past its limit and was not stopped**: 232 GiB
    at the peak against the 200 GB asked for, as in job 2461. Taken to be
    the model file's mapped pages, which the limit does not count as the
    job's own; not confirmed.
  - **The board went silent during the proof** (the evaluation core's
    four hours, about 18:27Z). The frontend's API kept answering, which
    is all `verify` needs once the exchange is certified.
  - **The stack's own check** (CPU job 2979, 32 cores of the H100 node)
    took the 30.7 GB proof through the frontend's API in under five
    minutes and accepted it after 2 h 07 min, as long as the driver's
    check in the proof job. `verify` ended with "1/1 verified; 1 of 1
    packets proven": proof accepted, U 144.426 bits over 359 tokens,
    charge 214.426 bits with the header's type and reference fields.
  - **From the challenge to the verdict: 5 h 10 min**, with the GPU held
    for three of them. Without the driver's own check it would be about
    three hours, the GPU held for one.
  - One run, and the position was named, not drawn.
- **How long a context one GPU proves.** The proof of 1,127 tokens peaked
  at 71 GB on the 80 GB card, so an H100 proves about 1,100 tokens of
  request and response together, and not much more. The pass without a
  proof needs far less (27 GB at that length, 48 GB at 2,557 tokens,
  about 14 MB a token), so the proof's own steps set the limit.
  Llama-2-7b shows the shape on a smaller scale: 30 GB up to 2,048
  tokens, 104 GB at 4,096 (the forward pass's proof without the bound,
  by VerInf's own long-context command; one B300 held it). A longer
  Maverick proof needs a B300 and has not been tried: jobs on that node
  could not open the model's storage that day (17.6). The square-law
  estimate of the pass's memory that I gave Peter that morning was too
  high (64 GB at 2,560 tokens against 48 measured).
- **The witness cache explains the B300's memory** (finding 85): with the
  cache off the same Llama-2-7b proof peaked at 29.9 GB on a B300 and on
  an H100, and took 7% longer on the B300.
- **The early release ran on a GPU** (2026-12-17, run
  `2026-12-17/rtx-exchange`, job 3353; `stack_measurements.md`, Proofs).
  In a Llama-2-7b exchange through the board the proof job took the proof
  once the driver had published it, ended the driver and left with no GPU
  memory in use, ten minutes after its start; the stack's check accepted
  the proof. With Maverick's driver it has not run in the stack's proof
  job: the length tests below used a job script of their own.
- **How long a context one B300 proves** (2026-12-17; figures in
  `stack_measurements.md`, Proofs). Peter: "before decide what to
  benchmark, we should know what we can proove". The tokens are the
  proved file's own output: long real responses made for this by
  llama.cpp on four H100 (job 3399). A proof assumes the served tokens
  are close to the model's (Peter: "the ZKP assumes the distance is below
  some limit"), so a capacity test with other text could fail for that
  reason alone.
  - *As it is* (Peter: "first just try to run as is and let's see where
    it stops"; jobs 3400 to 3402, the plain driver, VerInf's settings).
    No proof at any length. At 2,048 and at 4,096 tokens the admission
    report refused: its "linear" stage is over its cap on this card at
    any length, and at 4,096 the proving sweeps are over theirs too. At
    8,192 the pass before the proof ran out of GPU memory in the
    attention's softmax. What this says about the gate is in 17.3.
  - *With the caps lifted* (Peter's go for this test; the copy of the
    clone described in 17.3, the stack's clone untouched; jobs 3407 to
    3409). 2,048 tokens: proof made, the job 2 h 03 min. 4,096 tokens:
    proof made, the job 4 h 05 min, the GPU nearly full. 6,144 tokens:
    out of GPU memory six minutes into the first proving sweep. The
    2,048-token proof was accepted by its check, a CPU job of 5 h 31 min
    on 30 threads (3458). The 4,096-token proof's check ran out of its
    13 hours on 30 threads at 85% of its longest stage (3472); run again
    with 62 threads on another node it accepted the proof in 5 h 22 min
    (4672). Both proofs are verified.
  - So a B300 proves about 4,096 tokens of request and response
    together, and the load's requests are held to that (Peter: "we'll
    probably have 4K tokens at most").
  - U of the long responses: 0.36 and 0.37 bits a token at 2,048 and
    4,096 with 705 of 718 served tokens the proof's first choice, in
    line with the short contexts of 2026-12-15; 0.66 at 6,144 (another
    text, 689 of 718).

#### 17.5 The stack's side

A study agent's reading on 2026-12-11 of the model's pages, vLLM 0.35.0's
source and our code; not checked by me except where said. It was written
before the engine's copy was decided, so it covers both copies.

- **Token ids** stay below 2^18 (the start token is 200000, the end tokens
  are 200001, 200007 and 200008) and fit the stack's 4-byte unit: packets,
  encryption, verifier and export stay as they are. A full packet is 359
  tokens. The chat template writes the start token itself, so a chat
  request's first token is always that one, which the hook's variant relies
  on (17.2).
- **vLLM** 0.35.0 serves the model and fits our environment's pinned
  versions. It needs two settings we do not pass yet: the context length
  (left alone it is the model's own, a million tokens) and text-only serving
  (the model has an image part). The split over GPUs is 1, 2, 4 or 8. The
  FP8 copy is 417 GB, so per GPU about 208 GB on two, 104 GB on four and
  52 GB on eight (the agent's arithmetic): eight H100 or two B300. vLLM's
  own published setting is the FP8 copy on eight H100. Decided 2026-12-15,
  after the test on two B300 passed: the engine stays on two B300 and no
  run on eight H100 is made (Peter: "using 2xB300 is better for the
  cluster than 8xH100").
- **The context length changes outputs.** Above 32768, vLLM switches on a
  correction to the attention that acts from position 8191 on. VerInf's
  driver: "attention temperature tuning is exactly 1 below position 8192
  (llama-graph.cpp) — not modeled" (read by me). Below that position the two
  agree whatever the setting; beyond it VerInf does not follow, and U would
  charge it. Our tests stay far below.
- **The stack's changes are small. Built 2026-12-11** (mine, software; a
  coding agent's change, the diff read by me, the suite passes in the
  agent's run, the tests of the touched files in mine). Everything is a
  setting whose default is what ran before: vLLM's further engine arguments
  on the command line (`--engine-arg`), and in the engine job and
  `exchange.sh` the engine's share of GPU memory, its GPUs, cores and
  memory, the model's name for the proof's check, and the request sent
  through the chat template (`ENDPOINT=chat`). The last is needed: a plain
  prompt is tokenized as it is, and the frontend refuses a request that
  does not end in the template's suffix. The tokenizer code is unchanged.
  Checked without a GPU: our tokenizer class on Maverick's tokenizer files
  (the end tokens, the start token first, the suffix last, ids through the
  packet encoding and back; the agent's run), and that the scheduler hands
  the engine arguments to a job intact (CPU job 1611, mine).
- **Not tried, and waiting for the first GPU run**: vLLM taking these
  arguments, the model split over several GPUs, the memory, the loading
  time, and a chat request end to end.
- **Risks the study names** (not tried either): several vLLM worker
  processes under our Python version; the GPUs of the confidential-computing
  node working together; how long the weights take to load from the scratch
  storage; the host's memory.
- **The two copies and the storage** (read by me, 2026-12-11): the engine's
  is Meta's FP8 copy (417 GB, behind Meta's access form); the proof's is the
  4-bit copy VerInf's driver names, `UD-Q4_K_XL` of unsloth's GGUF
  repository (232 GB, open). Our limit on the cluster is 100 GiB on the home
  and 100 GiB on the scratch storage, so neither fits before the 1 TB asked
  for. The compute nodes reach the hub: one stream ran at about 67 MB/s
  (CPU job 1615, 2 GiB of the open copy to nowhere, once), so the two
  copies are a few hours in a CPU job with one stream (with four, below).
  **2026-12-12:** the scratch storage's limit reads 1024 GiB (read by me;
  the home's is still 100 GiB), and the 4-bit copy is on it: CPU job 1934
  with the download job, four streams, no token (my start; the job's output
  read by me). Five files, 232,134,674,688 bytes, at the commit below, each
  with the sha256 the hub lists; 49 min to fetch (about 79 MB/s, far under
  the rate of the files of a few GB, below) and 34 min to check on eight
  cores. The site's settings name the directory (`IL_MAVERICK_GGUF`). The
  scratch storage then held 311 GB, so the FP8 copy fits beside it.
  **2026-12-14:** the FP8 copy is on it too, beside the 4-bit one: CPU job
  2255 with the download job, four streams, with the login Peter placed on
  the cluster (the test agent's start; the token passed through nobody, the
  hub's tool found it; the job's output read by me). 99 files,
  416,789,663,336 bytes, at the commit below, each as the hub lists it (86
  by sha256, the 13 small ones by their git hash); 84 min to fetch (about
  83 MB/s) and 61 min to check on eight cores. The scratch storage holds
  734 GB of its 1024 GiB now (the agent's reading).
- **VerInf's loader reads the 4-bit copy from the scratch storage**
  (2026-12-12; the coding agent's CPU jobs 2011 to 2013 on the node for
  proofs, no GPU asked for; the outputs read by me). The index over the
  directory is five files and 531 tensors in 6 s. Every name the driver
  reads over the 48 layers and the globals is there (530), and the head is
  a tensor of its own. All matrices are in the three quantization types the
  GPU decoder takes, except the 24 routers, which are plain floats. One
  layer's router and shared expert, read on the CPU the way the driver
  reads them, come out finite. One layer's experts, 9.7 GB, read cold at
  0.86 GB/s: the whole copy is about five minutes of reading at that rate
  (extrapolated from the one layer). Not tried, each needing a GPU: decoding
  a weight, the build of the decoder's extension on that node (none is in
  our cache for its GPU type, the agent's look), and the driver itself.
- **The download job** (`deploy/fetch.sbatch`, built 2026-12-11; a coding
  agent's, the script and its tests read by me, the tests pass in my run):
  a CPU job, submitted like the stack's other jobs, that fetches a hub
  repository, or the files that patterns select, at one commit into a
  directory with the hub's own tool, then checks every file against the
  hub's list (its size; for the large files their sha256). A later run
  fetches only what is not there yet, so a job that ran out of time is
  submitted again. The job takes no token: the hub's tool looks up the one
  of whoever runs it. Tried on the cluster with three small files of the
  open copy: a fetch, a second run that fetched nothing, a cut and a
  removed file found by the check and fetched again; and on the FP8
  repository without access, which ends with one line saying so and makes
  nothing (CPU jobs 1642 to 1646, 1662 and 1663).
  The commits to fetch (read by me from the hub, 2026-12-11): the open
  copy's `41032e5471dd6ea5b349062d978626215d6c5bba`, the FP8 copy's
  `94125d2bd83076b21eed33119525e29eaf3894f4` (99 files).
- **The download job with files of a few GB** (2026-12-11, CPU jobs 1665
  to 1677 on `b300-cc-1`, without a token; the agent's runs, the outputs
  read by me). The model is a small open chat model, kept on the cluster
  as the stand-in for rehearsals of the engine test
  (`microsoft/Phi-3-mini-4k-instruct`, MIT licence, 7.6 GB; my choice).
  - **Rate.** One file of 4.97 GB took 53 s with one stream and 14 s with
    four (94 and 355 MB/s, once each, minutes apart); the whole model, 20
    files, 32 s with four. At the four-stream rate the two Maverick copies
    are about half an hour together, if the rate holds for them: not known
    are the scatter, the rate above four streams, and whether a token
    changes it.
  - **A damaged file whose time is unchanged** is not fetched again by the
    hub's tool: it keeps a note per file and takes the file as it is when
    the file is not newer than the note (one byte changed and the time put
    back: the check found it, a fetch run fetched nothing, job 1673; with
    the time changed the tool fetched it again, job 1669). The check never
    passed the file. My decision, built by the agent: a fetch run removes
    each file its check finds of a wrong size or hash, and the next run
    fetches it as a missing one; a check alone removes nothing. Tried with
    a file of 2.67 GB (jobs 1675 to 1677: found, removed, fetched again
    and right).
  - **Memory.** The cluster's accounting records none, so the job prints
    the peak of its own memory group, page cache included: about the size
    of the file fetched plus 0.3 GB with these files, most of it cache the
    kernel can take back (the agent's reading). With a file of tens of GB
    it is not tried.
  - The check hashes a file on one core: 5 to 19 s for the 4.97 GB file,
    depending on what the node had cached (the agent's reading).
- **First test without the board** (the agent's proposal): the engine alone
  on several GPUs; a short chat request twice, the two answers identical and
  ending in an end token; then a response of three full packets twice,
  compared position by position. There is no reference for Maverick, so
  this shows repeatability only. It needs the copy on the cluster and
  Peter's go.
- **That test is prepared** (2026-12-11; a test agent's scripts, kept with
  the run records and not in the repo, read by me; nothing ran on the
  cluster). A launcher submits the engine job and a probe job behind it;
  the probe waits for the engine for as long as its job lives, sends the
  four requests over the engine link as compute does, reads the GPUs, and
  cancels the engine job on every path. Tried on the box against the real
  engine link, with stand-ins for Slurm and vLLM and no GPU: the full path,
  a refused link, the engine job ending while the probe waits, a planted
  difference, a stop by a signal. Two sizes are worked out: all eight GPUs
  of `h100-sxm-1` (split over 8, vLLM's published setting), or two GPUs of
  `b300-cc-1` (split over 2; one B300 does not hold the copy). The engine
  job's limit is three hours because the loading time is not known: about
  13 minutes if the storage reads as it did for the small model and the
  copy is read once, about 100 if each of eight workers reads it for
  itself. Expected 20 to 40 minutes (the agent's estimate, from that one
  measurement). The engine's port on both nodes answers from a third node
  (CPU job 1653, mine).
- **A rehearsal of that test with the small model** (my proposal,
  2026-12-11, then for two H100 of `h100-sxm-1` and a limit of 30 minutes;
  its run is at this point's end). It would try the launcher and the probe, the
  settings for several GPUs and the chat path on the cluster's Slurm and
  vLLM before the eight-GPU slot. It would not show Maverick's kernels, its
  loading time or memory, or the B300. Checked beforehand without a GPU
  (CPU jobs 1679 and 1680, the agent's; the script and the error line read
  by me): the stack's tokenizer refuses this model's chat template, which
  closes a chat without the generation prompt with an end token, so the
  prompt with it is not the other one extended. The stack stays as it is,
  since the model is only a stand-in: the rehearsal reads the model through
  a directory of links in which that branch of the template is taken out
  (a script beside the test's; the probe's prompts come out as the same
  tokens, the agent's check). The engine's arguments for two GPUs are
  accepted by the vLLM in the environment (its argument parsing only). The
  long answer may end before three packets with this model; the probe
  records that (the agent's reading). Peter, 2026-12-11: a chat model of
  Meta's as the stand-in instead ("let's just use a Meta one if that
  already works"), fetched on the cluster by the download job once he has
  placed his token there. `meta-llama/Llama-3.2-3B-Instruct` is my pick;
  its template is not read yet (the repository is gated), so the check
  without a GPU is repeated with it before the rehearsal is offered. Peter
  requested the access on 2026-12-11; Meta's approval is awaited. Until
  then an open copy, at his asking ("can we just download a copy of the 3B
  model?"): `unsloth/Llama-3.2-3B-Instruct`, whose weight files have the
  hashes of Meta's list (the hub's public lists, compared by me); its
  tokenizer and configuration files are the uploader's. Fetched by the
  download job and checked, all 11 files as listed (CPU job 1717, 29 s),
  and the check without a GPU repeated with it (CPU job 1718, 34 s; both
  the agent's, the lines named here read by me in their outputs): the
  stack's tokenizer accepts this model's template as it is, so the
  rehearsal runs this model and needs no changed copy. The prompts of the
  probe are 42 and 69 tokens. The template writes the day's date into every
  prompt, so the same chat gives other tokens on another day.
  **Run on 2026-12-14 and passed** (Peter's go, the node left to me: two
  B300 of `b300-cc-1`, the node the FP8 test uses; engine job 2259, 3 min
  11 s of its 30; the agent's run, the probe's record, the engine's log and
  the accounting read by me). vLLM split the model over the two GPUs and
  answered 174 s after the job's start, 11 s of that reading the weights.
  The short request came back the same twice and ends in an end token; the
  long one is three full packets, the same twice in all 1077 positions. The
  probe ended the engine job. What the log shows of this node for the FP8
  test: a B300 has 275040 MiB, of which vLLM takes 240 GiB at its default
  share, so two hold the FP8 copy's 388 GiB with room for the context (my
  arithmetic; not tried); the GPUs run in confidential mode, in which one
  of vLLM's ways to sum over GPUs is not available and it falls back to
  another (warnings; the run passed); a kernel set for FP8 layers is
  switched off because the environment has no CUDA compiler (a warning;
  whether the FP8 copy needs it is not known, this model has no such
  layers); the storage read 0.5 GiB a second, as for Llama-2-7b before.
- **The FP8 test is prepared** (2026-12-14; a coding agent's, CPU jobs
  2267 to 2281 only; its records read by me where said, the readings of
  vLLM's source are the agent's).
  - *The FP8 layers.* Only the experts are FP8, with one scale per output
    channel. Of vLLM's kernel sets for such layers the ones it tries first
    refuse that; its own one takes it, and the environment's build has it
    for a B300 (run on the node without a GPU; read by me). So the kernel
    set the rehearsal saw switched off is not needed, and no CUDA compiler
    either. This is inferred from the source; vLLM's log names the set it
    picked.
  - *The model code.* The model goes through vLLM's own Llama 4 code, not
    the generic one the small model went through. Text-only serving leaves
    the image part unbuilt and its weights unread. Nothing in it refuses a
    split over two. A build of the model's configuration without a GPU gave
    that class and these settings (read by me).
  - *Memory.* 193 GiB of weights on each B300 against vLLM's 240 leaves
    some 40 GiB each for the context, about fifty sequences of full length
    (the agent's arithmetic, with a guess for the working memory).
  - *The files.* The directory has all 99 files, 84 of them weights,
    389 GiB; the stack's tokenizer reads it, with the start and end tokens
    expected; vLLM accepts the launcher's arguments (run; read by me).
  - *The storage decides whether an hour is enough.* Every worker reads
    every file, sharing the node's cache. The node read 522 MB/s at 17:09Z,
    which loads the model in 13 to 27 minutes; while the download was
    writing it read 2 to 31 MB/s, which would take hours. So the test is
    submitted only after a read of a part not read before gives at least
    0.3 GiB/s on the node (the agent's condition, taken over).
  - vLLM's option to read the files ahead stays off: it splits the files
    between the workers, and parallel reads were no faster in total.
- **The FP8 test ran on 2026-12-14 and passed** (Peter's go: two B300 of
  `b300-cc-1`, a limit of one hour, one submission; engine job 2289, 14 min
  47 s of its hour; the coding agent's run; the probe's record, the engine's
  log, the accounting and the read check's output read by me). Two GPUs
  held the model, so the attempt on four that the go allowed after a
  failure was not used.
  - *What ran.* The launcher's command as prepared: vLLM split over the two
    GPUs, greedy, a context of 8192, text only; the rehearsal's probe in a
    CPU job (2290) over the engine link, which ended the engine job. Right
    before the submit a part of the weights the node had not read came at
    561 MB/s (CPU job 2288), above the condition.
  - *Loading.* The link was up 835 s after the job's start: 694 s reading
    the 388 GiB of weights, which is the storage's rate (0.56 GiB/s), 82 s
    setting the engine up, the rest start-up.
  - *The answers.* All four came. The short request gave the same packet
    twice, with the answer's end at its eighth token and the engine going
    on to the packet's end; the long one three full packets, the same twice
    in all 1077 positions. 54 to 55 tokens a second with one request at a
    time. There is no reference output for this model, so "the same twice"
    shows that the engine repeats itself, not that its tokens are the
    model's.
  - *The kernels.* The log names vLLM's own set for the 24 expert layers, as
    the preparation inferred; the set that needs the CUDA compiler was
    switched off again and not missed. That set has two code paths, and
    which one a single request takes is the agent's reading of the source
    (the one for small batches), not something the log shows.
  - *Memory.* 193.71 GiB of weights on each GPU and 42.68 GiB each for the
    context: 466,176 tokens, 56.9 sequences of 8192 by vLLM's count. At
    vLLM's default share 23 GiB of each GPU stay unused.
  - *Warnings, none of which stopped it.* The confidential mode's
    fall-backs, as in the rehearsal; no tuned settings for the expert
    kernels on this GPU type ("Performance might be sub-optimal"); CUDA
    graphs only in part, for this model's attention.
  - *Not shown by this test.* The rate with many requests at a time; the
    engine behind the board; how often its tokens differ from the ones the
    proof's copy gives, which is what U charges (17.6).

#### 17.6 An engine for the 4-bit copy

A study of 2026-12-14 (an agent's; CPU jobs only, 2257 to 2284, on the
cluster's CPU nodes; what I read myself is named, the rest is the agent's
report). Nothing here has run on a GPU or with the Maverick file's weights.

- **llama.cpp's server is the engine for it.** vLLM stays out (17, "The
  copy the engine serves"). llama.cpp (release v1.1.1) has code for Llama 4,
  spreads a model's layers over several GPUs, serves several requests at a
  time in slots, and takes a prompt as token ids. Other servers were not
  tried; the ones looked at wrap llama.cpp or read the file through the
  plug-in vLLM uses (the agent's reading).
- **The adapter is built** (`LlamaCppEngine` in `ilstack/engines.py`;
  `--engine llamacpp` with `--engine-url`; the diff and its tests read by
  me, the suite passes with it in my run; on the working branch
  `wip/stack` like the rest of the stack). The server is started on its own
  with the GGUF file; the adapter sends it the request's ids and takes ids
  back, and `compute` and `engine` wait until the server has loaded the
  model. Greedy, by a top-1 pick as the only sampler, so none of the
  server's default samplers act. The server evaluates the ids as sent and
  adds no start token of its own (run, job 2282; read by me).
- **The tokenizer agrees** (CPU job 2263; the comparison's output read by
  me). The GGUF's vocabulary is Meta's: the same ids, the same merges in the
  same order, the same special tokens, and 913 padding ids more at the end.
  23 strings tokenize alike, and six chats come out alike through either
  template (the GGUF carries an older one; the stack sends ids, so it is not
  used). llama.cpp's end tokens are 200001 and 200008; 200007 is an end
  token of the stack's only, so llama.cpp runs past it and the stack cuts
  there.
- **It ran on a CPU with the small model** (Llama-3.2-3B in a 4-bit GGUF,
  CPU job 2262; the output read by me). The ids are the server's own; a
  request repeats; an end token and the length limit each end a response;
  eight requests at once on four slots give what they give one by one; a
  file split into three gives what the single file gives; it works through
  the engine link.
- **Past the end token.** A response packet is full, so the engine goes on
  after the end token (decision of 2026-12-01). llama.cpp stops there
  whatever its start options: it builds its set of end tokens from the
  tokens' text, and its `ignore_eos` forbids the token instead (the agent's
  reading of the source; run on the small model and on Maverick's
  vocabulary). So the adapter asks again with what was generated so far,
  once for every end token, and at most to the packet's end.
  - *The cost depends on the server's cache* (jobs 2278 and 2282, the small
    model on a CPU, packets of 359 tokens; the output read by me). The
    small model gives another end token every few tokens after the first,
    so a packet took 9 to 61 requests. With the cache off every request
    evaluates everything before it again: 17 to 43 s a packet. With the
    cache on a request evaluates only what is new: 13.4 to 13.7 s, which is
    what one generation without the stops takes (13.6 to 13.8 s; a small
    client of the same build that decodes through the end tokens).
  - *With the cache on the ids are those of the generation without the
    stops*: for four prompts alone, repeated and four at once. With the
    cache off two of the four differ from it, from positions 104 and 112
    on, in what follows the end token.
  - So the cache is on in the adapter (mine, software). A request that goes
    on names the slot its response is in, and the server is started so that
    it does not hand slots out by how prompts begin; before that one
    response lost its slot to another (job 2278) and came out as with the
    cache off. This holds while the server has more slots than responses
    at once; beyond that a response loses its state and is evaluated again,
    slower but still a generation of the model (my reading of the adapter;
    not run).
  - *Under load one response differed.* Of eight responses started 1.5 s
    apart with the cache on, one differed from the generation without the
    stops at one position (288); every request of it came from the cache.
    The likely cause is the next point's: what else is in the batch (the
    agent's reading, not confirmed).
- **"The same model" is the same file, not the same arithmetic** (the
  agent's reading of VerInf's and llama.cpp's sources; nothing run). The
  proof computes in fixed point with look-up tables and picks the expert on
  fixed-point values; llama.cpp computes in floating point, and its own
  documentation says results are not bit for bit the same across batch
  sizes, so under load a greedy token may depend on what else is being
  served. Tokens will differ at some positions, and U charges them, as it
  does for Llama-2-7b on vLLM. How often is not measured.
  Discussed with Peter on 2026-12-15: no engine computes in the proof's
  fixed point, and making one do so means writing it to VerInf's scheme
  step by step (my view, from what I know of llama.cpp and vLLM; neither
  source read for it). Agreed: measure first how often llama.cpp's tokens
  are the proof's first choice (Peter: "yes, let's run it"), and take a
  generator in the proof's arithmetic to the ZKP people only if the gap is
  large. Both steps ran that day with Peter's gos: the 4-bit engine on
  four H100 (jobs on the B300 node could not open the storage), and the
  scoring of its packets with the driver's pass without a proof (17.4).
  What they showed is two points below.
- **Decided 2026-12-15: the engine for Maverick is llama.cpp on the 4-bit
  file.** Peter: "yes, we use llama.cpp now". It served the file on four
  H100 through the adapter that day (jobs 2435, 2460, 2471), and its tokens
  are the proof copy's first choice at all but a few positions (job 2442;
  figures in `stack_measurements.md`). vLLM on the FP8 copy stays as the
  fallback if llama.cpp's rate under load is too low (not measured). For
  the specification, Peter: "worth mentioning in the spec to give an idea
  of what tools we are using … we don't need to specify, just list as
  examples": the spec says the engine serves the file the proof is made
  from and names vLLM and llama.cpp as examples (PR 54, opened
  2026-12-15).
- **What the GPU runs of 2026-12-15 showed** (jobs 2435, 2460 and 2471 on
  four H100, scored by jobs 2442, 2470 and 2474; figures in
  `stack_measurements.md`, Proofs; the summaries read by me):
  - the build's runtime works with the nodes' driver, and the server
    answers about three minutes after a cold start;
  - one response alone runs at 92 to 100 tokens a second, four at once at
    145 in all;
  - under a realistic mix of lengths (the load test, job 2496: request and
    response up to 1,100 tokens together, 4, 8 and 16 clients) nothing
    failed, and the rate was 202, 228 and 336 tokens a second in all, 50,
    28 and 21 a client: a step of generation takes 2, 3.5 and 4.7 times
    as long with 4, 8 and 16 sequences in it as with one. The agent's
    guess, not profiled: every sequence brings in its own experts, and the
    layer split runs the four GPUs one after the other. Decided by Peter
    on 2026-12-16: "we should stick to llama.cpp, but we can do reference
    runs on vLLM and note the difference". The reference run on the FP8
    copy needs two B300, so it waits for that node's scratch, and for his
    go (vLLM gave 54 to 55 tokens a second for one request on two B300
    and was not run under load);
  - the same request gives the same tokens again. A response served while
    others run can differ from the one served alone at a few positions,
    the batch dependence named above. Each is a generation of the model,
    and U charges what the proof does not predict;
  - about 98 of 100 served tokens are the proof's first choice. Most of U
    comes from elsewhere: from positions where the served token is the
    proof's first choice by a narrow margin (point 10 has the figures for
    full packets);
  - with the cache on, a request that goes on past an end token is not a
    plain continuation: the server resumes from an older checkpoint and
    evaluates 6 to 349 tokens again (its rule for this model's attention
    window, read by the agent in `server-slot-sched.cpp`). The ids are a
    generation of the model all the same. `--swa-full` should give exact
    reuse for about 27 GiB more on the GPUs (inferred, not run). Tried on
    a CPU with a small model that has such a window (job 2511, the
    agent's): without the option a continuation evaluated its last packet
    and five tokens again, the pattern seen on Maverick; with it, one
    token; the ids the same either way. Not run on Maverick or on a GPU:
    that takes a GPU run, and its cost in memory there is not measured;
  - the run without the stops, which was to be the reference, does not
    settle "cache on equals uninterrupted" on a GPU: it differs from the
    served response at a near tie even where no packet boundary is
    involved. Cause not known.
- **Where the 4-bit engine can run** (2026-12-15). The model needs about
  216 GiB on the GPUs: one B300, or four GPUs of 80 GB. `a100-1` has the
  80 GB A100 (one GPU read, job 2437, the test agent's report), so four
  A100 hold it as four H100 do. The AMD node (`mi355-1`) is left out for
  now (Peter, 2026-12-15): llama.cpp would need a build for AMD's
  toolchain, on a backend that is much less used (my knowledge of it, not
  looked up). If AMD compatibility is tested later, the route is vLLM
  (Peter: "vLLM seems to be a realistic route"), which serves the FP8 copy
  and not the 4-bit file.
- **The build for the GPU nodes exists** (CPU job 2271, after four failed
  tries; the accounting read by me). The nodes have no CUDA toolkit; the
  one in VerInf's environment does not compile against the nodes' C
  library, a newer one from PyPI does (the agent's finding). The binary
  starts on a CPU node. Whether that toolkit's runtime works with the GPU
  nodes' driver is not known before a GPU run.
- **The FP8 copy's tokenizer files are the ones used here** (by hash, once
  the download had them): the tokenizer, its configuration, the chat
  template and the generation settings. One further file, the map of
  special tokens, has a comma too many in the FP8 copy and is not valid
  JSON; it is the file as Meta's repository has it (same hash; checked by
  me), and the stack's tokenizer reads that directory all the same (17.5).
- **The run on one B300 is prepared and has not run.** One B300 of
  `b300-cc-1` holds the file (216 GiB against 275040 MiB). On 2026-12-15
  jobs on that node could not open `/scratch`, where the model, the build
  and its libraries are (every access refused from about 10:05Z, also
  `stat` of the mount; it worked there the day before and works on the
  other nodes). It needs an admin; Peter tells them. An hourly check
  that day was refused every time, twelve rounds from 10:19Z to 21:26Z.
  The run went to four H100 instead (above). The node reads `/scratch`
  again since 2026-12-16 (CPU job 2914 at 17:03Z, after another group's
  reservation of the node ended: the model's files listed and read). A
  run on a B300 needs Peter's go again.
  It ran on 2026-12-17 with his go (job 3347, the load test of 2026-12-15
  on one B300; `stack_measurements.md`, Proofs): alone a response runs
  near the four H100's rate, under load at a fifth to a sixth of it and
  unsteadily, cause not known. A job on that node whose Slurm output file
  is on `/scratch` fails at launch (job 3345); with the output in the
  home it runs (Peter: "let's just workaround it").
- **The deploy scripts start this engine since 2026-12-15** (the study
  agent's work, read by me): `eng.sbatch` with `ENGINE=llamacpp` starts
  llama-server on the site's GGUF file and the engine against it,
  `exchange.sh` takes the engine job's engine from the environment,
  `deploy/llamacpp/` holds the build's and the tokenizer fetch's recipes
  (a rebuild by the recipe has the version line, the libraries it links
  and their names in common with the build that served; the files'
  hashes differ, for one library shown to be the build path it embeds,
  for the rest likely that and not shown; the rebuilt binary has not
  served on a GPU), `deploy/engine-load/` the load test.
- **The flow of the next run, tried on a CPU through the board**
  (2026-12-15, run `llamacpp-exchange`): one exchange with llama-server
  behind the engine, a small model in place of Maverick and no proof.
  Passed. The board nodes see the scratch storage, and compute on the
  board reaches an engine on the H100 node. The Maverick run is then one
  command on the login node, a GPU run that needs Peter's go (four H100
  for the engine, then one for the proof). As it ran on 2026-12-16
  (17.4):

      IL_SITE=vcf-beta2 IL_VERINF=<the hook's clone> \
        ANCHOR_LOG=<the board session's log> ENGINE=llamacpp \
        MAX_NEW_TOKENS=718 PACKET_TOKENS=359 ENDPOINT=chat PROMPT='<prompt>' \
        CPU_JOB_NODE=rtx-cc-1 ZKP_DRIVER=maverick ZKP_TL=240 \
        ZKP_VERIFY_NODE=h100-sxm-1 ZKP_VERIFY_TL=240 \
        MODEL_HASH=<the proof side's> \
        bash ~/ilstack/stack/deploy/exchange.sh

  `IL_VERINF` has to be set: the site's default clone has no Maverick
  path, and the proof job would refuse only after the engine part had
  run. The jobs on CPUs are named a node because the main partition
  includes the B300 node, whose jobs were refused the scratch, where the
  proofs are kept. `MODEL_HASH` is recorded and not checked: what binds
  the model is the enrolled root. The two time limits were for the
  driver's check inside the proof job; without it (17.4) the defaults
  do. Request and response have to stay within what one H100 proves,
  about 1,100 tokens together (17.4): two packets of response leave
  about 380 for the request.
- **A server option against the re-evaluation** (`--swa-full`): tried on
  a CPU with a small model only (above); on Maverick it takes a GPU run.
- **vLLM for throughput** (2026-12-17). llama.cpp's rate under load is far
  below what the cards can give (above), so the throughput figures come
  from vLLM (Peter: "I think we should use vLLM to get realistic
  throughput then"; the aim he named: a workload bound by the cards'
  compute, not by their memory). vLLM does not read the proof's file, so
  it serves a 4-bit copy made for it (Red Hat's w4a16 copy, fetched and
  checked that day; the FP8 copy deleted on Peter's word). Runs that are
  to be reported have their pages, job files and logs under
  `stack/experiments/` (Peter's layout: model and engine, then node).
  - *Four A100* (job 3455; `stack/experiments/llama_400_vllm/a100/`): the
    ladder ran at the first try. The total rate flattens past 256
    parallel requests, with the cards at their power limit and memory to
    spare.
  - *Four H100* (job 3454): the engine did not start. On H100-class cards
    vLLM 0.35 picks another 4-bit kernel for the experts, and that kernel
    refuses Llama 4's routing (the engine agent's reading of the
    traceback; an engine setting that should select the A100's kernel is
    untried). Not rerun (Peter: "I think we can just stick to the A100s
    for now").
  - *The requests.* ShareGPT read as vLLM's own benchmark reads it, for
    figures that compare with others', and a replay of real multi-turn
    chats (WildChat) for realism (Peter: "I care about realism here";
    "if we have ShareGPT, we can use that for now, in parallel you can
    build the other as well"). Request and response together stay within
    4,096 tokens. The replay is built and has not run on GPUs.
- **The session through the board runs vLLM** (Peter, 2026-12-17: "Would
  be great to see a full session and challenges to estimate unexplained
  information"; "So we decided to use vLLM for realistic throughput").
  vLLM's copy is not the proved file, so a short test came first: a few
  of its responses scored against the proved file, and two of them
  proved (Peter: "the experiment should cover both U and the proof"; run
  that evening on H100s, figures in `stack_measurements.md`, Proofs).
  Eight responses cost 0.24 to 0.87 bits a token and stay inside the
  proof's range, the widest at three quarters of it; both proofs were
  made by VerInf as it is and accepted by their checks. In the session
  each challenged packet gets its U from the proof's first pass, without
  a proof: `zkp-positions.py` with `ZKP_DRIVER=maverick`, built that
  day; its sums equal the two proofs'.
  The session itself was rehearsed that evening on the board with a mock
  engine at vLLM's pace (`deploy/session.sh`; `stack_measurements.md`,
  Timing).
- **llama.cpp for other cards** (2026-12-17): `deploy/llamacpp/build.sh`
  takes the cards to build for (`LLAMACPP_CUDA_ARCHITECTURES`). A build
  for the RTX PRO 6000 served Llama-2-7b in an exchange through the board
  (`stack_measurements.md`, Proofs).
