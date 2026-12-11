# VerInf status against the interlock challenge

Status: generated

What a VerInf proof can say about a challenged response packet, link by
link: from the hashes the verifier holds to the model hash and the bound U.
The symbols are those of `docs/verification-protocol.md` (§ "Recomputation
certificate"); how the stack uses a proof is in
[zkp_draft.md](zkp_draft.md#what-a-proof-says).

Every branch and pull request of the upstream repository and of Wayne's fork
was read on 2026-11-19. On 2026-11-24 main was read again at `91ff5ac` (PR 37
and PR 36 were merged on 2026-11-20) and the heads were listed again: no pull
request after 37, PR 17 unchanged. The last column of the table was run by us
on the cluster; the "On main" column is from reading, apart from its
"Tokens + weights → predictions" row. Our `~/VerInf` checkout is still on
`7947bb9`.

| Step | On main | With PR 17 merged in (our run) |
|---|---|---|
| Input hash → input tokens | No. The pieces exist as small separate proofs, not connected to the model proof. | The request ciphertext is tied to the request tokens, which the verifier sees. On Llama-2-7b those tokens are still not tied to the model's input (point 7, below); PR 17 closes that only for models with tied embeddings. |
| Model hash → weights used | A fixed hash for the layers and the output head of Llama-2-7b: the prover commits to them once and every later proof is checked against that. The input embedding table is not under it. | Accepted against a hash fixed before the proof existed. |
| Tokens + weights → predictions | Yes. Proven and verified on the cluster. | Yes. |
| Predictions → U for the output tokens | The settings are flags fixed in advance. The defaults are still the ones that failed on real Llama-2-7b (job 4186); upstream tests the flags at toy size only. | Passes on the full model with settings we picked. |
| Output tokens → output hash | No. | The response tokens are tied to the response ciphertext, which is public; the verifier hashes it itself. |

A proof run on main says "a model whose layers and output head are behind this
hash computed these predictions from some input". With PR 17 it also says
"and the tokens behind this response ciphertext cost at most U under them".
It does not say "from the input behind this hash".

## Main and PR 17

- **Main** holds what was PR 37 (`llama-demo-fixed-bound`). The prover commits
  to the weights once (enrolment) and every later proof is checked against
  that commitment; one commitment serves a limited number of proofs. It can
  also write out the statement before proving. PR 36 (stricter checks in the
  Rust verifier) is merged too.
- **PR 17** (`v2-demo`, Wayne, last commit 2026-08-25, still open). The
  suitcase demo's prover. Its format differs from ours: the key commitment is
  a Poseidon hash, not SHA-256, and it handles one message per direction from
  its first byte. It also holds a fix for the key-hash proof, which on main
  fails once hiding is switched on.

Upstream has not combined the two. We merged PR 17 into main in a clone on
the cluster (`~/VerInf-il`; the branch `vcf-integration` on our fork), with
no new proof code: a
hook that puts PR 17's key and ciphertext claims into the model's proof, and a
driver that runs main's three steps (enrol, write the statement, prove).

## The run

2026-11-24, job 7709, one H100. Full Llama-2-7b, 6 request tokens and 32
response tokens (the model's own greedy continuation), with a made-up key and
ciphertexts in PR 17's format.

- The Rust verifier accepted the proof, with the weight hash and the statement
  digest both fixed before the proof existed. It rejected the same proof under
  another weight hash, under another statement digest, and with neither given
  (job 7710, CPU only).
- The proof's figures (time, memory, size, U) are in
  [stack_measurements.md](stack_measurements.md#proofs), with those of the later runs.
  Besides them: enrolment 88 s, statement 59 s and 45 MB.

Limits of this run:

- The bound's settings (`s_c` = 2^18, `s_b` = 64, range 2^18) are our pick,
  not confirmed by the ZKP people. The largest value in this exchange was
  163,143 against the range of 262,144; an exchange above the range cannot be
  proven at all.
- The key commitment is PR 17's Poseidon hash, not ilstack's SHA-256 (the
  later runs have the SHA-256 one), and the material is synthetic, not an
  ilstack exchange.
- 10 opened columns, upstream's test setting, not a security level.
- The statement was written by the prover's code (point 9, below).
- Enrolment has to write its handle on a node's local disk: the cluster home
  (CephFS) rejects the rename it uses.

## Missing on every branch

Each is worked out in [verinf_open_points.md](verinf_open_points.md) (For
the ZKP people), under the point number given here.

- Point 7: input tokens → the model's input, for Llama-2-7b. Its first
  layer's input is either unconstrained or a per-run set of embedding rows
  outside the model hash.
- Point 15: the payload hash inside the proof. PR 17's way around it (public
  ciphertext) fits us if the prover hands over the challenged packets'
  ciphertext.
- Point 12: hidden input tokens.
- Point 11: packets after the first of a multi-packet message.
- Point 9: a way for the verifier to build or read the statement itself
  (which hashes, which positions, what U). Today it can only compare against
  a statement the prover wrote.
- Point 10: a charge in U for where the response stops.

## Llama 4 Maverick

The large model of the new location (2026-12-11). Upstream proves it with a
driver of its own, on main; PR 17 does not reach that driver, so the key and
ciphertext claims come from a hook we added on a branch of our own. Read and
tried on 2026-12-11, the hook on a toy-size model only; no packet of ours
has been proven on this path. By the table's steps:

- Input hash → input tokens: the request's ciphertext is tied to the model's
  input inside the proof, from the second token on, and the tokens are not
  shown. The first token is not tied.
- Model hash → weights used: by enrolment, as on main. The binding is
  complete only with upstream's branch `maverick-binding`, which is not
  merged; our branch carries its commits.
- Tokens + weights → predictions: upstream reports a proof of the full
  model. Not run by us.
- Predictions → U: the settings are the driver's own, and the bound is a
  public value fixed before proving, which the prover gets from a pass of
  its own.
- Output tokens → output hash: as with PR 17 on Llama-2-7b.

All of it is worked out in [verinf_open_points.md](verinf_open_points.md),
point 17.
