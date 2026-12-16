# ilstack

The inference-serving stack that speaks the interlock verification protocol
of `../docs/verification-protocol.md` (v6). What runs where, and why, is in
`docs/stack_specification.md`; what crosses the interlock, the keys and the prover
log, in `docs/packets_draft.md`; how a packet is timed into its bucket, in
`docs/packet_scheduling.md`; what the verifier checks, in
`docs/verifier_draft.md`; how a challenged slot is charged and its payload
proven, in `docs/zkp_draft.md`.

## Layout

```
ilstack/packet.py      the wire format: header, IDs, control packets, certificate, digests
ilstack/crypto.py      pair keys, KEY_COMMIT, the payload cipher
ilstack/messages.py    what payloads carry: token ids only; the completion rules
ilstack/wire.py        memory, TCP and tap wires for the event loop
ilstack/clock.py       the bucket clock a sender stamps from, driven by the sync packets
ilstack/log.py         the prover log, in memory or on disk
ilstack/dispatcher.py  IDs, buckets, the hand-over to the pacer, loss from the syncs
ilstack/pacer.py       the pacer process, which releases each bucket at its instant, and its framing
ilstack/links.py       the TCP, raw and tap links outside the event loop; a bucket in one call
ilstack/runtime.py     a process with a deadline: pinning, real-time priority, low jitter
ilstack/assembly.py    reassembling and decrypting messages
ilstack/frontend.py    the frontend core; api.py its HTTP face; tokenizers.py
ilstack/compute.py     the compute core; engines.py (mock, vLLM, llama.cpp's server, and one on another machine: `ilstack engine`)
ilstack/verifier.py    openings, the verifier's checks, the prover's certificate audit
ilstack/export.py      a challenged exchange as an entry for the ZK prover
ilstack/zkp.py         the ZKP hook: the prover command behind the frontend, the verify command at the verifier
ilstack/timing.py      the timing tools: stub receiver, sender, raw-frame counter
ilstack/tunnel.py      the tunnel for the node's other traffic: an SSH connection carried in the stack's packets
ilstack/cli.py         ilstack keygen | compute | engine | frontend | anchor | verify | export | tunnel-connect | timing-*
deploy/                the cluster scripts: the pair's jobs and their start, the rehearsal, one exchange with
                       its proof, a command in a CPU job of its own (`cpu-job.sh`), a model's download
                       (`fetch.sbatch`), the ingress tunnel, chat.sh
deploy/sites/          one settings file per location
deploy/board/          programming and checking the board
deploy/verinf/         the prover and verify commands for VerInf (`zkp-prove.py`, `zkp-verify.py`;
                       `zkp-verify-job.sh` is the verify command in a CPU job of its own;
                       `zkp-positions.py` prints what the bound charges at each position, without a proof)
tests/                 `python -m pytest`; `interlock_standin.py` is the tests' stand-in for the FPGA interlock
```

## Run locally

```
pip install -e '.[frontend,dev]'
ilstack keygen keys
python -m pytest
```

Frontend and compute run on the two sides of the interlock, the FPGA; the
tests run them through a stand-in for it (`tests/interlock_standin.py`, not
a deployable part).

A `master.key` serves one session: the frontend marks it as used when it
starts and refuses to start on it again. Before each start of frontend and
compute, write a new one (the other keys stay):

```
ilstack keygen --new-master keys
```

Against a running frontend:

```
V="--frontend http://127.0.0.1:8000 --keys keys --anchor-log anchors.jsonl"
ilstack anchor $V --link-mbps 1000     # the first anchor, before the first request
curl localhost:8000/v1/chat/completions -H "Authorization: Bearer $(cat keys/api.key)" \
  -H 'Content-Type: application/json' -d '{"messages":[{"role":"user","content":"hi"}],"max_tokens":8}'
ilstack anchor $V --link-mbps 1000     # a second anchor, after the answer
ilstack verify $V -n 8                 # challenges in the anchored period between the two
```

`anchor` makes one anchor a run and writes it to the file named by
`--anchor-log`, which it creates; with `--anchoring-interval SECONDS` it
stays up and makes one each anchoring interval until it is stopped. It prints the anchor's number, and the
charge for time outside an anchored stream, at the link's full rate
(`--link-mbps`). Its exit status is 1 when it makes no anchor or a new
stream fails its start check, in any round of a standing run. `verify` challenges `-n` random positions in
an anchored period, the one between two anchors of that file, the last two unless
`--between` names two by their numbers, and prints each slot's charge in
bits (response slots only: `--direction inbound` checks request slots,
which carry no charge). Its exit status is 0 when every check passed: only
`FAILED` counts against it, charges do not. Both need `mac.key`, which only
the interlock and the verifier hold. What each does step by step is in
`docs/verifier_draft.md` (The verifier); the opening, the charges and
what `NO CERTIFICATE`, `NOT OPENED`, `NOT PROVEN` and `FAILED` stand for, in
`docs/zkp_draft.md` (A challenge that does not pass).

For a test, `verify --position BUCKET:SLOT` (repeatable, in place of `-n`)
challenges the positions named instead of drawing any; a run with named
positions is no sample of the stream and says so. The frontend's log names
where each answered exchange's packets crossed (`exchange under pair ...`),
which is where a test takes a response's position from.

## Parameters

`--bucket-ms`, `--bkt-num`, `--num-slot` and `--device` must agree between
frontend and compute and match the interlock's; `anchor` and `verify` take
the same four as the verifier's own knowledge of the device. A pacer process sends
each bucket at its instant, on a core of its own (`--core`); `--rate-limit`
makes it send frame by frame at the link's wire time (`--link-mbps`) instead
of one burst. `--spin-us` is how long it busy-waits before each instant,
`--ahead` the least lead, in buckets, from picking a bucket to its instant.
With `ILSTACK_LOWJITTER=1` in the environment the pacer removes its own
pauses: no garbage collection, memory locked and touched ahead. What the
pacer needs from the machine, and why, is in `docs/packet_scheduling.md`.

The link a sender or a timing tool uses (`--interlock`, `--stub`, `--listen`,
`--iface`):

- `host:port`: TCP, for the timing tools.
- `raw:<iface>`: the FPGA's 802.3 LENGTH frames on an interface (root), with
  two fixed MACs.
- `tap:<tap>` with `--nic <iface> --peer-mac <MAC>`: the same frames through
  a tap device, with dst = the peer node's NIC
  and src = this node's NIC (read from sysfs).
  `tap:<tap>,dst=<MAC>,src=<MAC>` gives the pair directly; at the board it
  is the board's own pair (`deploy/tap.sh`). A tap takes one process per
  node (a second gets `EBUSY`), and the link skips and counts frames with
  any other address pair.

`--target` is where in the bucket the first packet lands, `--max-delay-ms`
the longest round trip the clock tries at start-up, `--delta-unit` the interlock's
DELTA unit, which is the board's (1e-8 on the VPK180, 1.25e-8 on the
MPF200T). `/health` reports where packets sent under the lock land in their
bucket (`landed_*`, as a fraction), the lock's spread, and the start-up
sweep: the round trip it is trying (`assumed_delay_ms`), the one it found
(`found_delay_ms`) and how often it has started over (`sweep_passes`). It
also reports how long the log's file operations took (`log_io`) and how late
the event loop woke a task (`event_loop_lag`): in the window since the
frontend's last statistics line and, as `all_*`, since the start. The
frontend logs what `/health` shows every `STATS_PERIOD` and once more when
it stops, as compute logs its own statistics.

A node's log lines are written by a thread of their own, the HTTP server's
among them: the output is a file on a network filesystem, where a write can
stall, and the event loop does not wait for it.

The tokenizer, `--max-new-tokens` and `--packet-tokens` must agree between
frontend, compute and an engine on another machine as well: they fix where
a message ends (`docs/packets_draft.md`, Payload). With `--packet-tokens`,
`--max-new-tokens` has to be a multiple of it. Sampling is deployment-wide,
set where the engine runs: `--temperature`, `--top-p`, `--seed`. It is
greedy by default (`--temperature 0`), the setting a proof explains
(`docs/zkp_draft.md`, What a proof says).

What a caller of the API gets:

- `temperature`, `top_p`, `seed` and `stop` are accepted and ignored.
- `max_tokens` defaults to `--max-new-tokens` and may not exceed it (400
  otherwise). The frontend applies it by cutting the response, with
  finish_reason `length` when it cut.
- A `/v1/completions` prompt has to end with the chat template's generation
  prompt (400 otherwise); chat completions add it.
- 504 when no response came within `--timeout` on every try (`--retries`),
  an engine failure included: compute sends no error responses.

## ZKP compatibility

Payloads follow the token-binding circuit of VerInf's ZK prover
(github.com/JamesPetrie/VerInf), so that a proof can bind the tokens it ran
to the ciphertext the interlock certified. The design, its reasons and what
a proof does not establish yet are in `docs/zkp_draft.md`.

The bytes both sides have to produce are laid out where the code makes
them:

- the cipher, a pair's key material and KEY_COMMIT: `ilstack/crypto.py`;
- the payload and where a message ends: `ilstack/messages.py`, with the end
  markers taken from the model's tokenizer (`ilstack/tokenizers.py`).

`tests/test_crypto.py::test_verinf_token_binding_vectors` checks them
against VerInf's `token_binding_v0` vectors (`tests/vectors/`, VerInf commit
7947bb9): ciphertext, H1 per direction and H2 (= KEY_COMMIT).

Proofs go through two commands that ilstack runs and does not look into:

```
ilstack export   --log-dir log --bucket B --slot S --out entry.json
ilstack frontend ... --prover-cmd 'CMD' [--proof-dir DIR] [--prover-workers N]
ilstack verify   ... --zkp-verify 'CMD' --model-hash HASH [--proof-dir DIR] [--zkp-jobs N]
```

- `export` runs on the prover's side only. It writes the exchange at a
  challenged output position as one JSON entry per proof, readable by its
  owner only; the fields are in `ilstack/export.py`. The first packet of a
  response takes one entry. A later packet takes a second one, written next
  to the first as `entry.before.json`. Exit status 3: no packet at the
  position, nothing written. A chain that cannot be exported is refused
  with the reason.
- With `--prover-cmd` the frontend takes a position at
  `POST /verifier/challenge`, exports it and runs `CMD <entry.json>
  <proof-out>` once per entry, one run at a time unless
  `--prover-workers` allows more. The reply is polled for at
  `/verifier/challenge/<id>`; the proofs are binary downloads at
  `/verifier/challenge/<id>/proof` and, for a later packet's second entry,
  `/verifier/challenge/<id>/proof-before`. What the reply holds in each
  case (the proofs, an error, an empty slot, `not_opened`) is in
  `docs/zkp_draft.md` (A challenge with a proof).
- With `--zkp-verify` the verifier sends each challenge that way and runs
  `CMD <proof> <values.json>` once per proof, one run at a time unless
  `--zkp-jobs` allows more; `values.json` holds `H1_in`,
  `H1_out`, `H2` and `model_hash`. A proof is accepted only when the command
  exits with status 0 and prints U: the last output line of the form
  `U=<bits> tokens=<n>`, where `tokens=<n>` may be left out. Any other exit
  status is a rejection, and so is status 0 without that line. Of two proofs
  both have to be accepted. Verdict and U are printed per challenge.
  A command that cannot be started, is ended by a signal or runs out of
  time (`--zkp-timeout`) rejects the proof as well. A command whose program
  is not found is refused when `verify` starts, before any challenge.

A later packet's U is the difference of its two proofs' U and rests on an
assumption about the prover. **TODO, must be fixed** (`docs/zkp_draft.md`,
A later packet of a response).

The commands for VerInf are in `deploy/verinf/` (`docs/zkp_draft.md`, The
commands for VerInf).

## Timing tools

Three commands measure one direction of the link with nothing else in the
path, the way the device will see it:

```
ilstack timing-stub --listen 0.0.0.0:17001 --bucket-ms 1 --core auto      # receiver: timestamp, judge, sync per bucket
ilstack timing-send --stub HOST:17001 --bucket-ms 1 --slots 32 --buckets 5000 --core auto
ilstack timing-recv --iface <iface> --seconds 30                           # counts what the device forwards (root)
```

The sender is the real dispatcher fed with full-size dummy buckets; it
reports where the first slot of each bucket landed (from the syncs' DELTA),
every late start, stall and drop with its cause, and whether each
certificate the interlock issued recomputes from its log, which is the one
loss measure that needs no receiver. Count frames with the NICs' PHY
counters (`ethtool -S`, `tx_packets_phy` / `rx_packets_phy`); a Python
receiver does not keep up with a full link.

What the runs gave is in `docs/stack_measurements.md`; what the pacer needs
from the machine to hold a bucket, in `docs/packet_scheduling.md` (The
dispatcher and the pacer process).

## Run on a cluster

Which machine has which role is in `docs/stack_specification.md`
(Summary); where each part a run needs has its home, in
`docs/stack_locations.md`. The scripts in `deploy/` name no host. A
location's node names, partitions and reservation are in its settings file,
`deploy/sites/<site>.sh`, which `IL_SITE` picks. The settings of the image
on the board are in `deploy/tap.sh`. Every job goes through
`deploy/submit.sh`, which adds the site's options; a job file given to
`sbatch` directly refuses to run.

One-time, from the login node:

```
mkdir -p ~/ilstack && cd ~/ilstack
# copy this directory to ~/ilstack/stack, then:
python3 -m venv env && . env/bin/activate
pip install -e 'stack[frontend,compute,dev]'
export IL_SITE=<site>
```

The versions are not pinned: torch and vLLM have to match the location's
GPUs. `deploy/sites/<site>.freeze.txt` is the set a location was tested
with. Where vLLM uses FlashInfer's attention for the GPU and the node has
no CUDA compiler to build it with, the engine stops in its warm-up; the
precompiled kernels go into the environment once, without a GPU:
`FLASHINFER_DISABLE_VERSION_CHECK=1 python -m flashinfer download-kernels`.
Besides the stack, a run needs:

- for proofs, VerInf: a clone of the `vcf-integration` branch of our fork,
  set up as its README says (`IL_VERINF`, and `IL_VERINF_ENV` for its
  virtualenv);
- with a model, its weights (`IL_MODEL`): downloaded as VerInf's README
  says, or from the Hugging Face hub in a CPU job that fetches a repository
  at one commit and checks every file against the hub's list
  (`deploy/submit.sh fetch.sbatch`; the job file's header has the settings).
  A job that ran out of time, or whose check found a wrong file (it removes
  it), is submitted again and fetches what is not there. The job takes no
  token: for a gated repository, `hf auth login` once in the stack's
  environment;
- to program the board, the image and FlashPro Express on the programmer
  node (`IL_FPE`).

The scripts run from where they are. `deploy/site.sh` lists the layout they
expect and the variables that say where a part is when it is elsewhere
(`IL_STACK`, `IL_ENV`, `IL_RUN`, `IL_KEYS` and those above).

No key file is carried to a location. `start.sh` writes the keys that are
missing. `mac.key` holds the key of the image on the board, `MAC_KEY` in
`deploy/tap.sh`: `rehearse.sh` and `exchange.sh` write it as their first
step, and by hand it is `ilstack keygen --mac-key <key> <keys directory>`.
With another key `anchor` fails at the first anchor's tag.

The board is programmed and checked from the login node:

```
bash ~/ilstack/stack/deploy/board/program.sh <image.job>
bash ~/ilstack/stack/deploy/board/program.sh --restart <other.job> <image.job>
bash ~/ilstack/stack/deploy/board/check.sh
```

`program.sh` runs one programming job on the programmer node and prints its
verdict and the board's UART lines. The interlock's evaluation IP stops
about 4 h after the board is programmed. Programming the same image again
does not bring it back, so `--restart` programs another image first. Known
to work as that image: the same design built with placer seed 3. Not every
seed does: the build with seed 2 brings back one port only.
`check.sh` sends nothing: it listens on both nodes at the board and reads
the UART, and says for each side whether syncs and certificates arrive and
whether the certificates' tags hold under `MAC_KEY`.

The rehearsal is the first run at a new location and after a new image. It
needs no GPU: `deploy/rehearse.sh` starts the pair with the mock engine,
makes an anchor, puts load on the pair, makes a second anchor, challenges
random positions in the anchored period between the two and stops the pair.
The load and the challenges run in CPU jobs of their own
(`deploy/cpu-job.sh`), not on the login node. It
detaches from the session that starts it and writes one line per milestone
to a progress file; its header lists the settings. `ANCHOR_LOG` is the
anchor log of the board session: a new file only right after the board is
restarted.

```
ANCHOR_LOG=<file> bash ~/ilstack/stack/deploy/rehearse.sh
```

The pair at the board by hand, with the mock engine and tokenizer:

```
bash ~/ilstack/stack/deploy/start.sh
bash ~/ilstack/stack/deploy/stop.sh
```

`start.sh` writes the keys that are missing and a new `master.key` (Run
locally), submits `co.sbatch` to the node at the board's server side and
`fe.sbatch` to the one at its client side, waits for the frontend's
`/health` and prints the job IDs. It refuses to start while a job is on the
board's programmer node or while the pair is queued already. When a job of
the pair ends during the wait, it prints the end of that job's output and
ends the other one; without a `/health` in time both stay queued for
`stop.sh`. Both are CPU jobs. Each job checks that its node is on the right
side of the board and stops otherwise. `TL` sets the time limit of both
jobs; the header of each script lists what else it reads from the
environment.

With a model: the nodes at the board have no GPU, so in this test set-up the
engine runs in a job of its own on the GPU node, and compute uses it over
one TCP connection
([An engine on another machine](#an-engine-on-another-machine)). With the
model's name or directory as `M`:

```
ENGINE=vllm MODEL=$M bash ~/ilstack/stack/deploy/submit.sh eng.sbatch
ENGINE=remote MODEL=$M TOKENIZER=$M MODEL_NAME=$M bash ~/ilstack/stack/deploy/start.sh
```

With proofs ([ZKP compatibility](#zkp-compatibility)), add the prover
command and a directory for the proofs to the `start.sh` line:

```
PROVER_CMD=~/ilstack/stack/deploy/verinf/zkp-prove.py PROOF_DIR=<dir> bash ~/ilstack/stack/deploy/start.sh
```

Real-time priority: a Slurm job starts without the right to it. Where the
site file names a command that grants it (`IL_RTPRIO`), every job with a
pacer runs that first; the pacer then takes `SCHED_FIFO` by itself (its log
says so), so no `chrt` is needed. Without the grant the pacer runs at normal
priority, and the script notes a failed grant in the job's output. Why the
pacer needs it is in
`docs/packet_scheduling.md`; why a job starts without it, and what the
priority buys on each kind of node, in `docs/stack_measurements.md`
(Real-time priority on the cluster).

The API is at port 8000 of the frontend's node, on the cluster network. As
in [Run locally](#run-locally), the first anchor comes before the first
request, and both commands are given the interlock's settings the jobs run
with:

```
IL_STACK=~/ilstack/stack; . $IL_STACK/deploy/dirs.sh; . $IL_STACK/deploy/tap.sh
V="--frontend http://$TAP_CLIENT_NODE:8000 --keys $IL_KEYS --anchor-log anchors.jsonl \
  --bucket-ms $BUCKET_MS --bkt-num $BKT_NUM --num-slot $NUM_SLOT --device $DEVICE"
ilstack anchor $V --link-mbps 1000     # before the first request, and again after the traffic to challenge
ilstack verify $V -n 8
```

One exchange with its proof, unattended: `deploy/exchange.sh` starts the
pair and the engine, makes an anchor, sends one request, makes a second
anchor, challenges one packet of the response (`PACKET`, the first by
default) with its proof, or with its two proofs for a later packet, and
stops the pair. `verify` runs in a CPU job of its own (`deploy/cpu-job.sh`),
and so does the check of each proof (`deploy/verinf/zkp-verify-job.sh`). It detaches and reports like the
rehearsal; its header lists the settings.

```
ANCHOR_LOG=<file> bash ~/ilstack/stack/deploy/exchange.sh
```

With `INGRESS=user@host` on the `start.sh` line, the frontend job also opens
the reverse tunnel to the ingress box (`deploy/tunnel.sh`, reconnecting; its
key is `~/.ssh/iltunnel`, made with `ssh-keygen -t ed25519 -N '' -f
~/.ssh/iltunnel` and authorized on the box as described below). The API
is then public at the box's address,
and the challenge flow runs from anywhere that has `mac.key`. From a laptop,
`deploy/chat.sh` fetches the API key over ssh, prints the frontend's health,
and turns typed messages into requests through the ingress (`LOGIN` and
`URL` say where; `MODEL=$M` for a real model).

Job output and logs are in the run directory. Tell the cluster admins before
reserving the GPU nodes, and keep the time limits inside your working
window.

## An engine on another machine

A test set-up, for a compute node without a GPU: `ilstack engine` serves the
model alone, and `compute --engine remote` uses it over one TCP connection.
Each end proves that it holds `engine.key`, and compute refuses an engine
whose completion rules differ from its own. The token ids cross that link in
the clear.

On a cluster, `eng.sbatch` runs the engine on the site's GPU node. It
listens at `ENGINE_AT` (the site file's: that node's address on the cluster
network), and compute at the board connects to it directly
(`ENGINE=remote`):

```
ENGINE=vllm MODEL=$M bash ~/ilstack/stack/deploy/submit.sh eng.sbatch     # the mock engine: ENGINE=mock, --gpus=0 at the end
```

`MAX_NEW_TOKENS`, `PACKET_TOKENS` and `MODEL` of the engine job must match
compute's. Either side restarts alone: compute connects to the engine again
at the next request.

For a model on several GPUs, `TP` is vLLM's tensor-parallel size, and the
job's GPUs, cores and memory go at the end of the same line (`--gpus=<n> -c
<cores> --mem=<size>`; they win over the script's own). `GPU_MEM` is the
engine's share of each GPU's memory, and `ENGINE_ARGS` hands further
arguments to vLLM, blank-separated (`ENGINE_ARGS="max_model_len=8192
language_model_only=true"`; `ilstack engine --engine-arg` on the command
line). `exchange.sh` takes the same through its own settings (its header),
and with `ENDPOINT=chat` it sends the request through the model's chat
template.

Across networks the connection runs inside SSH tunnels that meet on the
ingress box. With `INGRESS=user@host` the engine job listens on loopback and
puts its port on the ingress box's loopback; the compute node brings it to
itself:

```
ENGINE=vllm MODEL=$M INGRESS=iltunnel@<ingress> bash ~/ilstack/stack/deploy/submit.sh eng.sbatch
# the compute node, with the same engine.key in its keys directory
stack/deploy/tunnel.sh iltunnel@<ingress> 8100 127.0.0.1:8100 -L &
ilstack compute --engine remote --engine-at 127.0.0.1:8100 --model $M --interlock ...   # --model mock: the mock engine
```

## A model from a GGUF file

`--engine llamacpp` (on `compute` and `engine`) uses llama.cpp's
`llama-server`, which is started on its own with the GGUF file and loads the
model itself; the stack waits for it at `--engine-url` and sends it token
ids. `--model` then names the directory with the model's tokenizer files,
which the completion rules come from. `deploy/eng.sbatch` starts it in the
engine's job (below); by hand:

```
llama-server -m <file>.gguf --host 127.0.0.1 --port 8080 -ngl all -np <slots> -c <slots x tokens> --no-context-shift -sps 0
ilstack engine --engine llamacpp --engine-url http://127.0.0.1:8080 --model <tokenizer directory> ...
```

llama.cpp ends a generation at an end token, so a response that goes on to
its packet's end takes further requests, which continue from the state the
server kept in the response's slot. For that the server needs more slots
(`-np`) than there are responses at a time, and `-sps 0`, which stops it
from handing a slot to another response whose prompt begins alike. `-c` is
the context of all slots together.

With `ENGINE=llamacpp`, `deploy/eng.sbatch` starts `llama-server` on the
site's GGUF file with those options (`deploy/llama-server.sh`, the site's
`IL_LLAMACPP_*` settings in `deploy/site.sh`), then the engine against it,
and stops the server when the job ends. `deploy/engine-load/` is the
engine's load test on its own, without the board (its files' headers have
the settings):

```
deploy/llamacpp/build.sh <dir>        # once: llama-server built with CUDA, in a CPU job; its last lines: the site's settings
deploy/llamacpp/tokenizer.sh <dir>    # once: the model's tokenizer files (fetch.sbatch), the site's IL_LLAMACPP_TOKENIZER
ENGINE=llamacpp MAX_NEW_TOKENS=718 PACKET_TOKENS=359 bash ~/ilstack/stack/deploy/submit.sh eng.sbatch --gpus=4 -c 16 --mem=96G
deploy/engine-load/books.sh <books>                     # once, where the web is reachable: the texts, not in the repository
deploy/cpu-job.sh ~/ilstack/env/bin/python deploy/engine-load/requests.py <books> <list>    # the request list
LOAD_REQUESTS=<list> deploy/submit.sh engine-load/engine-load.sbatch                         # four GPUs by default
```

## The node's other traffic

When the interlock is the compute node's only network path, one SSH
connection is carried through it in the stack's own packets, for everything
that is not inference (the design and its open points:
[docs/stack_milestones.md](docs/stack_milestones.md), The node's other
traffic). It is off unless asked for:

```
ilstack compute  ... --tunnel                     # its connections go to the node's sshd (--tunnel-target)
ilstack frontend ... --tunnel-listen              # a Unix socket, tunnel.sock in the working directory
ssh -o ProxyCommand='ilstack tunnel-connect <run directory>/tunnel.sock' <user>@compute
```

- Every packet the node sends through the tunnel is charged its whole
  payload when it is challenged; packets into the node are not charged.
  An idle connection sends nothing in either direction as long as ssh's
  keepalives stay off, as they are by default (`ServerAliveInterval`, the
  server's `ClientAliveInterval`).
- Compute holds what the node sends for up to a second for more before a
  packet that is not full goes (`--tunnel-gather-ms`, default 1000; a full
  packet and the connection's end go at once). A command line typed into a
  shell then costs about 4 charged packets instead of 14, but every reply
  comes up to a second later, and a login, nine replies in turn, takes
  about 8 s instead of 0.3 s.
- One connection at a time. ssh's own multiplexing (`ControlMaster`) puts
  several sessions on it.
- The socket is for the frontend's user only, and `tunnel-connect` is the
  program that speaks to it. `--tunnel-listen HOST:PORT` listens on TCP
  instead, for any client; that connection is not authenticated, so give it
  a loopback address.
- `tunnel-connect` ends with status 1 when it could not connect or the
  stream was reset, and says which.
- Tried against the tests' stand-in for the interlock with a real ssh and
  sshd on one machine, and on the board with a byte server in place of
  ssh (`docs/stack_measurements.md`).

## Ingress box

Set up once, as root. Caddy comes from its own apt repository
(`dl.cloudsmith.io/public/caddy/stable`) and obtains the Let's Encrypt
certificate for the box's public host name by itself; `/etc/caddy/Caddyfile`
is three lines:

```
<the box's host name> {
	reverse_proxy 127.0.0.1:8000
}
```

The tunnel logs in as `iltunnel` (`useradd -r -m -s /usr/sbin/nologin`), whose
`~/.ssh/authorized_keys` holds the frontend's key restricted to the one
forward:

```
restrict,port-forwarding,permitlisten="127.0.0.1:8000" ssh-ed25519 AAAA... iltunnel@frontend
```

For an engine on another machine (above), the cluster's key may also
listen on the engine's port, and the compute node's key may open it:

```
restrict,port-forwarding,permitlisten="127.0.0.1:8000",permitlisten="127.0.0.1:8100" ssh-ed25519 AAAA... iltunnel@frontend
restrict,port-forwarding,permitopen="127.0.0.1:8100" ssh-ed25519 AAAA... iltunnel@compute
```

`ufw allow 80/tcp` and `443/tcp` complete it. The frontend's HTTP port is then
reachable only through the proxy; nothing else on the box is exposed.
