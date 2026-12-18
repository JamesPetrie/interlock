# VCF Software Stack Milestones

Status: generated

Milestones of the stack specified in `stack_specification.md`: first over an
ordinary TCP tunnel, then over raw ethernet, and finally through the FPGA
once it is installed in the facility.

## Phases

| Phase | Deliverable | Wire | Estimate | Status |
|---|---|---|---|---|
| 0 | environment on the shared home, vLLM with a small model on the compute node, outbound internet confirmed, Hetzner proxy + reverse tunnel | — | ½ day | done 2026-10-27 |
| 1 | packet format and key handling with byte-exact tests against `docs/verification-protocol.md` | — | 1 day | done 2026-10-28 |
| 2 | dispatcher and log; frontend and compute; chat end to end through the OpenAI API, then a large model | tcp | 2–3 days | done on the cluster 2026-10-29, with vLLM on one GPU (a large model is a parameter) |
| 2b | context reuse: context index on the frontend, context store on compute, suffix-only turns | tcp | 1–2 days | — |
| 3 | software interlock on the link and the verifier on Hetzner; certificate audit and challenges; bucket sync against the software interlock's feedback | tcp | 1–2 days | done on the cluster 2026-10-29 (the verifier CLI runs from the login node or anywhere with `mac.key`; not installed on Hetzner) |
| 3b | the sender at 1 ms buckets: the pacer process, then the kernel release | raw | 2 days | done on as10 2026-10-30: the pacer process and the kernel release at the FPGA's rate; the losses, and the fixes they took, are in `stack_measurements.md` (Holding 1e-8 at 1 ms buckets). The stack's release faults in its memory before the first bucket like the measured one, but its log grows for the whole run (not run for an hour) |
| 4 | tap device once the admins deliver; raw-frame ping, then the full stack | tap | 1 day | 2026-11-05: the tap works (100 Mbit/s policer, accepted: 1 ms buckets of at most 4 full packets, ~48 Mbit/s; one attacher per node); the full stack with the mock engine and real-time priority (`stack_measurements.md`, Real-time priority on the cluster) answered all 11,288 requests of a load run with every certificate matching, after the interlock's log moved off its loop (a write to the shared home stalled it for a bucket); the hour-long loss split by cause is next |
| 5 | FPGA in the path: bucket sync against the device, pacing to the measured capacity, hash diff FPGA vs software interlock | tap + FPGA | when installed | done on as10 2026-10-29 with the full stack (certificates recompute from the log, tags verify under the FPGA's key); on the cluster's board from 2026-12-02 (`stack_measurements.md`; Status 2026-12-05, below) |

Each phase runs as a long-lived Slurm batch job per node, resubmitted when
the time limit hits, with the processes talking over the cluster network.
The code lives in `stack/` (see its README), the batch scripts in
`stack/deploy/`.

## Status

Status 2026-10-29: `stack/` (package `ilstack`, 61 tests) runs the whole
path three ways. Through the FPGA on as10 (frontend on the client port,
compute on the server port, kernel release, raw frames): 300 sequential
40 KB requests and 32 concurrent ones answered with zero retries, losses or
timeouts, 26 certificates valid under the FPGA's key and matching the log,
the verifier's anchor and 400 of 400 openings verified (5 inside packets).
On the cluster with the software interlock as the stand-in and the pacer
process (10 ms buckets): the same flow through the public ingress, and with
vLLM serving Qwen2.5-0.5B-Instruct on one H100, real answers in 400-700 ms
end to end from a terminal (`stack/deploy/chat.sh`). The scripts for all of
it are in `stack/deploy/`.

Status 2026-12-05: on the cluster the stack runs through the FPGA board,
with the frontend and compute on the board's two nodes and the engine on the
GPU node. One exchange served by Llama-2-7b went through: `ilstack verify`
challenged its response packet, the frontend's prover command made the proof
in a GPU job, and the verify command accepted it (`stack_measurements.md`,
Proofs). The software interlock is gone; the tests run against a stand-in.

Status 2026-12-08: a response of three packets went through the board, and
`ilstack verify` challenged its second packet: two proofs, both accepted,
and the packet charged the difference of their U (`stack_measurements.md`,
Proofs). `verify` also drew its own challenges over an anchored period, in
both directions (Timing, run `vf1208a`). A proof is checked in a CPU job of
its own, in minutes; on the login node the check took hours. The scripts in
`stack/deploy/` name no host: a location's settings are one file under
`deploy/sites/`, and programming the board, checking it and a rehearsal
without a GPU are scripts in the repo (`stack_locations.md`). The board
runs the image rebuilt from the gateware branch's tip, the same bitstream
bit for bit, and the rehearsal ran on it (Timing, run `rb1208`). The
cluster shuts down on 2026-12-09 and moves. The first step at the new
location is the set-up from the repo in an empty directory, then that
rehearsal.

Status 2026-12-09: the same exchange ran once more before the shutdown,
this time with its GPU jobs through the scripts that name no host, the two
proofs side by side and their checks side by side: `done` in 39 minutes
where the run of the day before took 3 h 45 min, with the same text and the
same U (`stack_measurements.md`, Proofs, run `ex1209a`). A challenge on the
response's third packet went the same way (run `ex1209b`). The example of
the proofs went through the board last: a response whose answer ends inside
its third packet, that packet proven at more than twice the bound's minimum,
with the tokens and the U that a pass without the board had given beforehand
(runs `ex1209d` and `pp1209`). The board was restarted for it through a
second build of the running design in place of the sequencer image
(`verinf_open_points.md`, finding 69). A run whose
challenges `verify` drew itself was started and stopped without a verdict:
with its 40,000 draws `verify` reached our user's memory allowance on the
login node (`verinf_open_points.md`, finding 82). The rehearsal then ran
with its load and its `verify` in CPU jobs (Timing, run `rc1209`), and
`exchange.sh` runs its `verify` the same way since, not yet tried. Still not
run to its end:
a drawn challenge that ends in a proof. It comes at the new location, with
`verify` in a CPU job. Also for the new location (Peter, 2026-12-09): a
large model through the board, first one response of several packets, then
requests side by side as in run `ex1209c`. A model that needs several GPUs
needs the engine job's `TP` setting, which has never been run.

Status 2026-12-10: the cluster is back at its new location, as Beta 2, with
an empty home and the old home's files kept as a copy. The stack is set up
there from the repo, with the location's settings in
`deploy/sites/vcf-beta2.sh`: its tests pass in a CPU job, `cpu-job.sh`'s
failure paths ran against the real scheduler, and the model, the two board
images and the programming tool are in place, the model and the tool taken
from the kept copy after a check against their recorded hashes. Without the
board, the engine and VerInf ran on the new GPU node: the engine wrote the
tokens of run `ex1209b`, and a proof of that response's first two packets
was accepted with that run's U (`stack_measurements.md`, Proofs; what the
new GPU and its software took is in `verinf_open_points.md`, finding 84).
The board's nodes are not in the scheduler yet, so the board's lines in the
settings file are empty or carried over, and nothing ran through the board.
Next, once the board's nodes are back: the board's settings, a restart of
the board and the rehearsal.

Status 2026-12-11: the board's nodes are still not in the scheduler. The
board's programmer is visible on one of the GPU nodes, where our user has no
access to it; at Beta 1 the board's three nodes were virtual machines, and
the admins are asked when these return with their reservation. Meanwhile the
proof of 2026-12-10 ran once more, on an H100 node with the same clone and
environment: it proves there as it did at Beta 1, so the B300's longer
proving belongs to that node (`stack_measurements.md`, Proofs;
`verinf_open_points.md`, finding 85).

The large model is Llama 4 Maverick (Peter, 2026-12-11), the one VerInf's
README reports a proof of the full model for. VerInf proves it from a 4-bit
quantized copy (`UD-Q4_K_XL`), which vLLM does not serve (its GGUF plug-in
refuses this model's expert layers). The first engine brought up is vLLM
serving the model's FP8 copy on several GPUs; U then also charges the
difference between the two copies, not measured yet (Peter's proposal,
2026-12-11). The aim since 2026-12-14 is that the workload serves the very
copy the proof is made from (James, through Peter: "we should use the exact
same model for the workload and the ZKP"), to be tried once the FP8 copy
works. The candidate for that is llama.cpp's server with a small engine
adapter in the stack. The adapter is written and serves a small model
from a 4-bit file on a CPU; it has not run on a GPU or on the model, and
its GPU run waits for Peter's go (`verinf_open_points.md`, 17.6). The file
is the same then, the arithmetic is not: the proof computes in fixed point
and the engine in floating point, so U still charges positions where they
differ (not measured). `stack_specification.md` names vLLM as the
engine; its change is proposed after the exploration (Peter, 2026-12-14),
which I take to include the adapter's GPU run. Storage for the two copies is there, and so is access to the
FP8 copy (both asked for by Peter, 2026-12-11). Our integration uses
VerInf's Llama-2-7b path, where PR 17 (Wayne's demo branch) has a hook for
our key and ciphertext claims.
The Maverick driver has no such hook; we add it ourselves on our VerInf
branch (Peter, 2026-12-11), first on a toy-size model. On the toy model the
hook holds: a proof with it is accepted, and one with a wrong ciphertext or
key commitment is not. Maverick's proof hides the model's input, so there
the hook ties the request to it without showing it, from the second token
on (Peter, 2026-12-11; that upstream has no such tie goes to the ZKP people
as a gap). The driver's path for a challenged packet is written. It has
proven a toy-size model, and Llama-2-7b as before the change, and nothing
of the full model yet (`verinf_open_points.md`, 17). The stack's side of
such a challenge is written too: the proof job's three steps, the waits
above it, where proofs of that size go, and the check, which reads the toy
model's proof and holds it to the enrolment (17.4). Until a Maverick proof
of one of our packets is accepted, a challenge on a Maverick response ends
at the opening. The engine test was rehearsed with a small Llama chat model
on two B300 of the node the FP8 test uses, and passed (2026-12-14). The
test with the FP8 copy passed on the same two GPUs that day
(`verinf_open_points.md`, 17.5).

Status 2026-12-12: the board's three nodes are back in the scheduler with
their reservation, and the board runs at Beta 2. The nodes' system is newer
than the Hetzner box's, so the programming tool's copy needed three
libraries added, and the cabling is the other way round from Beta 1's last
(`stack_locations.md`; `verinf_open_points.md`, finding 86). The restart
through the second image passed, and the rehearsal passed each time it ran
in the board session: every request answered, no certificate mismatched,
`verify` passed. Under load the stack is slower here than at Beta 1, and
the frontend hands some buckets to its pacer late, so that a few requests
go again. The pacer itself sends on time. Where the frontend's time goes is
not settled (finding 87; `stack_measurements.md`, Timing). With a lead of
two buckets in place of one the late hand-overs were gone in the runs
tried; the default lead was unchanged that day (five buckets since
2026-12-14, Peter). The storage asked
for is there, and Maverick's 4-bit copy is on it, checked against the hub's
hashes (`verinf_open_points.md`, 17.5); the FP8 copy waits for Meta's
access. No GPU job ran on this day.

Status 2026-12-14: the board was restarted through the second image again
and the rehearsal passed in the new board session. The default lead is five
buckets now (Peter: the main process is no real-time one, and a lead of one
bucket cannot ride out a stall of a few milliseconds). In three runs with it
the frontend's late hand-overs were gone but for one bucket, whose request
went again; requests back to back take about four buckets longer on each
side (finding 87; `stack_measurements.md`, Timing). The first GPU jobs at
Beta 2 ran, each with Peter's go: the Maverick path's proofs of the toy
model and of Llama-2-7b on one H100, and the engine test's rehearsal on two
B300 (`verinf_open_points.md`, 17.2 and 17.5; `stack_measurements.md`,
Proofs). The FP8 copy is on the cluster, fetched with the login Peter placed
there and checked against the hub's hashes, and its engine test passed on
two B300 with Peter's go: vLLM loads the model and answers a request the
same way twice. The engine stays on two B300; no run on eight H100 is made
(Peter, 2026-12-15). Its rate with many requests at a time is not measured, and
nothing of Maverick has gone through the board yet. Without a GPU, the
check of a Maverick proof was built and tried on the toy model's proof,
and the scripts of a run were taught a Maverick challenge's length. At
upstream's times such a challenge takes longer than a board session lasts.
It needs the board only up to its second anchor: read in the code, and
tried on the test stand-in, not on the board (`verinf_open_points.md`,
17.4).

Status 2026-12-15: the engine for Maverick is llama.cpp on the proof's own
4-bit file (Peter's decision; it served the file on four H100 and its
tokens are the proof copy's first choice at nearly every position), the
model is enrolled, and the first full proof is made and verified: a real
response of 1,127 tokens with its request, on one H100, by VerInf's plain
driver without our claims (`verinf_open_points.md`, 17.4 and 17.6). Next on the
stack's side is a load test under realistic load. Peter, 2026-12-15: a mix
of context lengths, weighted towards the long ones, and no longer than
what we can prove. A proof covers the request and the response up to the
challenged packet, so that limit is on the two together, and a request has
to leave room for its response. The day's length tests put the limit at
about 1,100 tokens on an H100 (17.4); longer proofs need a B300 and are
untried. The first load test ran that day with Peter's go: the engine
alone on four H100, request and response capped at 1,100 tokens together,
no failure at 4, 8 and 16 clients (`stack_measurements.md`, Proofs). Still
ahead: the same load through the board, and a proof with our claims for a
packet the stack served.

Status 2026-12-16: `ilstack verify` ended in an accepted zero-knowledge
proof for a challenged packet of Maverick served through the board. One
chat request, the llama.cpp engine on four H100, the challenge on the
response's first packet, the proof with our claims by the hook's driver on
one H100, and the stack's own check on CPUs (`verinf_open_points.md`,
17.4; `stack_measurements.md`, Proofs). One run with Peter's go, the
position named. From the challenge to the verdict it took five hours. For
two of the proof job's three the GPU was held by a check of the driver's
own that uses none; the job now leaves that check out, which is not yet
tried on a GPU. Still ahead: a drawn challenge, the load through the
board, and a reference run on vLLM to note the difference (Peter,
2026-12-16).

Status 2026-12-17: the proof job's early GPU release works on a GPU (a
Llama-2-7b exchange through the board with llama.cpp on an RTX card,
`1/1 verified; 1 of 1 packets proven`). On proof length (Peter: "before
decide what to benchmark, we should know what we can proove"): VerInf as
it is refuses every Maverick proof on a B300; with its caps lifted for
the test a B300 made proofs of 2,048 and 4,096 tokens of request and
response together (the first accepted by its check, the second's check
not finished: it needs about 15 hours) and ran out of memory at 6,144, so the load stays within 4,096 (`verinf_open_points.md`, 17.4 and
17.3). On throughput: llama.cpp on one B300 is far slower under load
than on four H100, and the throughput figures now come from vLLM on a
4-bit copy made for it (Peter); its first ladder ran on four A100
(`stack/experiments/llama_400_vllm/`). Still ahead, in Peter's order of
that evening: a short test of what vLLM's tokens cost against the proved
file (run that night: U for eight responses, all inside the proof's
range, and two proofs made and accepted by their checks), then the realistic
chat load up to 4,096 tokens, and a full session through the board with
vLLM and drawn challenges, each challenged packet scored for its
unexplained information without a proof (rehearsed that night on the
board with a mock engine, `deploy/session.sh`). Prepared for 2026-12-18
as one command each, dry-run on CPUs, none started without a go: the
session with vLLM on four A100 (`deploy/session.sh`), the engine-alone
chat replay on four A100 (run record `2026-12-17/mav-vllm-w4a16-shared`),
U for every challenged packet on B300s, and a proof with our claims of
one short challenged packet and of the longest, both on a B300 with the
caps lifted, since the H100 nodes are reserved by others that day (run
record `2026-12-17/mav-claims-prep`).

## Not built yet

### Timing

- **The log's index out of the collector's reach.** Python's collector
  walks the log's index whole at each full pass, so the main process pauses
  for longer the more buckets the log holds (`stack_measurements.md`). Kept
  as bytes for each direction, the index is not walked. Software only.
- **The audit without a hold.** The audit of a certificate works out the
  digests of all the interval's buckets in one go when the certificate
  arrives, and the main process builds nothing meanwhile. Digests kept as
  the buckets close would remove the hold. Software only.
- **An accepted-slot map in the sync.** A sync could name every accepted
  slot (one bit per slot in its unused REFERENCE field). Every loss would
  then be one the sync reports, and suspects and the audit's search would
  go. Needs a gateware change.
- **Keeping the frontend's node awake.** On the board's VMs the frontend
  runs the same load about three times as fast when one core of its node
  is kept busy by a loop at the lowest priority (`stack_measurements.md`,
  Timing, 2026-12-16): the cores go idle between bursts and wake slowly,
  as far as the runs show. A loop on every core is worse, since it makes
  the pacer late. Decided (Peter, 2026-12-17): for our testing the
  frontend's job starts one such loop beside the frontend; the stack
  itself does not. The lasting fix is the admins keeping those VMs' cores
  awake (`isolation_asks_draft.md`).
- **A probe to keep the lock.** After an idle gap a sender has no landed
  packet to lock to. Either side could keep the lock with a header-only
  frame whose PLD_LEN declares a payload it does not carry. The interlock
  reports its arrival in that bucket's sync, then drops it for the length
  mismatch, so it reaches neither the other side nor the certificate. It
  would go only into a bucket with nothing else to send and stay out of the
  log. Works with the current gateware. Until then a sender without a
  lock sends one packet a bucket (`packet_scheduling.md`, The start-up
  sweep), so a multi-packet message after an idle gap is sent twice.
  Seen with the tunnel on 2026-12-15 (the tests' stand-in; the coding
  agent's repro, the clock's code read by me): when the first packet after
  an idle gap is lost, and not late, the sender still takes it for a
  wrong delay and sweeps the whole range, about twenty tries before one
  lands. A lone packet after a pause, such as a keystroke through the
  tunnel, then takes about a quarter of a second (0.27 s on the stand-in).
  Trying the same delay once more before raising it would save that; not
  changed.

### Challenges and proofs

- **A drawn response.** The proof explains only the model's top token, so a
  response drawn at random is charged for the draw and the engine decodes
  greedily ([What a proof says](zkp_draft.md#what-a-proof-says)). A
  proof that recomputes a draw from a seeded generator would let a workload
  sample.
- **A schedule.** Schedule packets in a reserved slot of each input bucket
  would tell the verifier ahead of time which output slots will be filled
  and what they reference. `Verifier.predict` is where it plugs in: a
  predicted slot then pays little for being filled and nothing for its
  reference, and an unpredicted one pays the full price. An ordinary inbound
  packet with a reference to itself passes every interlock rule, so it needs
  no new packet type and no gateware change. On the sending side, placement
  lives only in the dispatcher, which today puts a packet in the next bucket
  it can reach; a schedule would go there. A schedule also tells compute of
  a lost response packet: the frontend asks for the same reference's
  response again. Today compute gets no certificates, and a loss it does not
  see ends in the frontend's timeout and a new request. The schedule also
  gives the slot and reference of a response packet the interlock took and
  the frontend never got, which is what recovering it needs
  ([How a loss is noticed and reissued](packet_scheduling.md#how-a-loss-is-noticed-and-reissued)).
- **The length rule on the board**, and `--packet-tokens` on with it.
- **What closes the assumptions**
  ([What is assumed of the prover today](zkp_draft.md#what-is-assumed-of-the-prover-today)):
  one proof for a later packet, model binding with fixed scoring tables,
  hidden request tokens.
- **Proof workers.** A pool that keeps the model loaded and picks up proof
  requests, in place of a job per proof.
- **Proofs outside the frontend.** Today the frontend starts the prover
  command for each challenge and the verifier fetches the proof from the
  frontend, whose event loop stalls meanwhile (`verinf_open_points.md`,
  finding 79). The frontend keeps the log and answers challenges with the
  opening and the packet lists. A process of the prover's own, which needs
  no board and can run where jobs are submitted from, takes the frontend's
  export, submits the proof jobs and hands the proofs to the verifier.
  After the bring-up at the new location.
- **The verifier off the cluster.** `ilstack anchor` runs on the cluster's
  login node, `ilstack verify` and a proof's check in CPU jobs of the
  cluster.
  On a machine of the verifier's own they need the frontend's API in reach
  and the verify command built there; a proof of several hundred megabytes
  then comes through the ingress. Not tried.
- **A request that continues an earlier exchange.** The export refuses it,
  and a proof takes one key.

### The verifier and the log

- **Lost certificates computed from the log.** A certificate the prover
  lost stays missing, and a challenge drawn in its interval is charged the
  most its slot can carry
  ([Anchors: where a stream starts and ends](verifier_draft.md#anchors-where-a-stream-starts-and-ends)).
- **Streams in the prover's log.** The log does not tell streams apart, and
  the frontend opens a bucket under the first certificate it holds for it.
  After a restart of the device the frontend has to start again on an empty
  log directory, or challenges into the new stream fail.
- **An anchor at the prover's request.** The charge for uncovered time
  assumes that the prover can ask for an anchor, after a restart for
  example. Today `ilstack anchor` runs when the verifier starts it and the
  prover has no way to ask. Left out of the demo.
- **The verifier's schedule.** `ilstack anchor` anchors at a set anchoring
  interval and `ilstack verify` challenges the anchored period it is given.
  Choosing which periods to challenge and how often is left to whoever runs
  `verify`
  ([The verifier](verifier_draft.md#the-verifier)).
- **Log retention.** The log keeps everything; nothing ages out with the
  challenge window.

### The node's other traffic

For the real experiment all traffic of the node that runs the model goes
through the interlock (Peter, 2026-12-15). The design is in the
specification since 2026-12-16 (PR 55). A prototype of the tunnel is in the working tree
(`ilstack/tunnel.py`, off unless asked for; its use is in the stack's
README). It has run against the tests' stand-in for the interlock with a
real ssh and sshd on one machine, and on the board with a byte server in
place of ssh: the image on the board passes the tunnel's packets both
ways, and on 2026-12-16 with real ssh from the frontend's node to the
compute node's own sshd through the board (Peter's sessions)
(`stack_measurements.md`, The node's other traffic).

- **An SSH connection through the interlock** carries everything that is
  not inference. Its bytes ride in our packets; the interlock does not
  look at payloads, so no gateware change is needed (the study's reading
  of the RTL in this tree).
- **Its slots are scheduled and rare:** for example one outbound slot a
  second, announced with a fill probability (Peter's example: P = 0.5,
  one bit a second). The slot's content is charged apart from that: no
  proof covers it, so a filled slot costs the largest payload. The
  channel is then nearly free to have and dear to use, and it stays
  silent during the measured part of a run.
- **Response slots are offered with a fixed probability** while a request
  is outstanding (Peter, 2026-12-15), as the first form of the response
  scheduling under Challenges and proofs.
- **First carrier: a byte pipe on the stack's own messages** (Peter,
  2026-12-15: "the byte pipe option with no admin involvement sounds good
  for experimenting"; "can't we just use the existing stack?"). The
  tunnel's bytes travel as messages on the stack's own send path. Until
  scheduling exists compute sends a tunnel packet whenever it has bytes
  (Peter: "the compute side can just send ssh packets at any time now";
  "the 1/s constraint is only needed when scheduling is in place"); in
  the final form the frontend asks for the node's next packet through the
  schedule packet. A tunnel packet takes the slot that is least likely to
  be lost (Peter), which by the pacer's design is the first of a bucket
  (loss by slot not looked up). Bytes into the node are not confirmed:
  the frontend sees from the sync, and for a whole interval from its
  certificate, that the interlock did not take something of its own and
  repeats; compute speaks only when it sees a gap in the numbering
  (Peter, who expects loss between the interlock and compute to be
  rare). It first gives the frontend time to notice the loss and repeat
  by itself, and asks for a re-send only after a timeout (Peter). The
  same holds out of the node (Peter: "why not just use the same mechanism
  on the other direction?"): compute repeats by itself only what the sync
  shows as lost, and the frontend asks for a re-send when it sees a gap
  or a certificate whose outbound digest its log does not reproduce,
  which also catches a lost last packet. The reference field marks what
  belongs to the stream: a tunnel packet's reference is all zeros
  (Peter: "it should reference all 0s, I want to keep the self-reference
  for inference requests"). The interlock's rule on references passes
  that value in both directions as it is (the RTL in this tree, read by
  me; the image on the board, by the run of 2026-12-15); the verifier
  takes it as no reference, so a challenged tunnel packet opens with
  nothing referenced, no proof is asked for it, and it is charged the
  most a payload can carry. The position in the stream is
  a counter in the payload, since a repeated packet gets a new ID.
- **Compute batches the connection's bytes** (Peter, 2026-12-16, review of
  PR 55: "wait for 1 second at least for more data (unless the packet is
  full) before sending it. With the schedule, it'll only forward one packet
  every second"). A packet takes the bytes that are waiting; a full one
  leaves at once. Built as a setting of compute, a second by default, and
  kept at that after Peter's own sessions through the board ("it is
  usable"; `stack_measurements.md`, The node's other traffic). The wait is
  paid on every reply: it saves packets where the node writes at its own
  pace, as in a typed session, and none in an exchange of single replies
  such as the login.
- **The prototype, where it goes beyond what is decided above** (my
  choices and the coding agent's, 2026-12-15; Peter's to overrule):
  - Compute repeats its re-send request when nothing comes: a few times
    at growing waits, then it closes the stream with a reset. Each of
    these is a charged packet. Peter decided the first request after a
    timeout; the repeats are mine.
  - How long compute waits before that first request is a setting. Its
    default is one and a half certificate intervals, so that the
    frontend's slowest own repair (from a certificate, when the sync
    that would have shown the loss was lost too) comes first and saves
    the charged request. The price, measured with real ssh under loss:
    every packet lost between the interlock and compute stalls the
    stream for 1.5 s. The frontend cannot see such a loss at all, so the
    wait only helps in the rare double loss on its own leg. For Peter:
    a default near the sync's repair time (about 0.1 s) would trade that
    stall for one charged request in the rare case.
  - Every packet of the frontend tells compute up to which outbound
    bucket everything the interlock passed has arrived (it knows from
    the packets' order and from the certificates). When the frontend's
    counter shows a chunk missing that compute sent in a bucket up to
    there, compute sends it again without a request. This repairs a
    chunk lost on compute's leg whose sync was lost too, and it is the
    one case in which compute repeats without a loss report or a
    request. It needs a packet from the frontend: a lost last chunk of
    the node waits for the frontend's next byte.
  - What the other side asks for again is bounded per chunk on compute,
    where each send is charged; past the bound the stream closes.
  - What a sender sees lost on its own leg goes again at once for as
    many tries as a search of its clock can take, then at growing waits,
    and past a bound the stream closes: a stream outlives an outage of
    that leg of a second or two and ends when the leg stays dead. These
    repeats are not charged, the interlock not having taken the packets.
  - While a sender's clock has no lock it sends only a bucket's first
    packet; a tunnel packet then waits for requests and responses.
  - One connection at a time (ssh's own multiplexing puts several
    sessions on it). The frontend's end is a Unix socket for its own
    user; TCP only when asked for.
  - The payload's form (a header ahead of the bytes: flags, the stream,
    the counters) is described in the module's header. It goes into the
    packets doc, and the charge of a challenged tunnel packet into the
    verifier doc, once those drafts are reviewed (PRs 50 and 51) and the
    design is settled (PR 55).
  - `verify` charges a challenged tunnel packet whole by itself, with or
    without the ZKP hook, and counts it as passed when its opening
    verifies; no proof is counted or checked for it.
  - An independent agent reviewed it three times; what it found is
    fixed, and the stack's tests pass with the tunnel in (my run).
- **Every other path of the node is closed by the cluster's admins**
  (Peter: "we'll get the admins set that up"): the engine has to run on
  the node behind the interlock, and what the node reads from shared
  storage today has to be on its own disk. What to ask them for is
  listed in [isolation_asks_draft.md](isolation_asks_draft.md).
- **Open:** whether the carrier for the real experiment stays the byte
  pipe or becomes a network device made by the admins, with the kernel's
  TCP on it; how to reach the node when the board or compute is down,
  since such a path bypasses the interlock and is charged while it is
  connected.
- **From the prototype's review, no action** (Peter, 2026-12-16: "the
  sync packet is for timing feedback not for loss detection, if losses are
  a problem we need a proper solution, so no action for now"). The first
  slot is also the safest slot for a response. A response packet behind an
  accepted tunnel packet in the same bucket loses the sync's view of its
  own loss, and is then repaired only by the frontend's timeout (the
  coding agent's test against the stand-in: the whole request timeout,
  where the same loss in the first slot was repaired in 0.03 s). A tunnel
  packet in a bucket of its own would leave the responses as they are, at
  the price of one bucket's wait; without a limit on the tunnel's rate it
  would also need a rule that keeps a transfer from taking every bucket.
  As built, the tunnel packet shares its bucket.
