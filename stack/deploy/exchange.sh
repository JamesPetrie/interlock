#!/bin/bash
# One exchange with its proof, unattended, from the login node: writes the image's MAC key (tap.sh's MAC_KEY) to
# $IL_KEYS/mac.key when missing (ilstack keygen --mac-key; another key there ends the run), starts the pair with
# the engine on the GPU node (start.sh, ENGINE=remote), makes an anchor (ilstack anchor), waits for compute's start
# line, submits the engine (eng.sbatch) with a short time limit of its own, sends one request, cancels the engine as
# soon as the answer is back, makes a second anchor, challenges a packet of the response (PACKET) in the period
# between the two anchors (verify --position, with the proof: the frontend's prover command submits the proof job; a
# later packet than the first has two, with the packet and before it, one after the other or side by side
# (PROVER_WORKERS), and so are their checks (ZKP_JOBS), each in a CPU job of its own) and stops the pair (stop.sh).
# With VERIFY_N, an anchor comes before the request(s) and one right after them, then the engine is cancelled and
# /health read, and verify challenges VERIFY_N positions drawn at random between those two anchors (verify -n), each
# packet among them with its proofs; the progress file has a line for each challenge that is not an empty slot
# verified. The frontend's log is then not read at all (a read from this node slows each later write of the
# frontend's, and verify may send it thousands of challenges): zkp-prove.py names each proof job after its work
# directory (a Maverick job: all carry the name ilstack-zkp-maverick, the work directory is the job's comment), and
# these go to $ZKP_WORK/exchange-<UTC time>, a directory of the run's own (ZKP_WORK default ~/zkp-work; for Maverick
# proofs the site's $IL_MAVERICK_WORK/zkp-work if it has one), so that a job of the user's whose name (Maverick:
# comment) is there is one of the run's proof jobs.
# Where each part runs: keygen, start.sh, the anchors, the one request (curl) and the /health reading where this
# runs; verify, and the requests with REQUESTS above 1 (load.py once), each in a CPU job of its own (cpu-job.sh); the
# pair, the engine and the proof jobs in jobs of theirs (start.sh, eng.sbatch, the frontend's prover command). verify
# checks each proof with zkp-verify-job.sh, which it starts inside its own job and which submits the check from there
# as a CPU job of its own (it unsets the SLURM_* variables of verify's job first): a job beside verify's, not a step
# of it, so that verify's job holds verify alone.
# It detaches itself from the session that starts it (setsid, no terminal) and prints where it writes:
#   $IL_RUN/exchange-<UTC time>.progress   one line per milestone with the UTC time it was seen; the last line
#                                           says done, or which step failed and why ($IL_RUN/exchange.progress
#                                           points to the newest)
#   $IL_RUN/exchange-<UTC time>.log        everything else: each step's output
# verify says nothing between its challenge ("positions:") and its verdict; what it waits for meanwhile is read
# from outside, for each proof: its job's line in the frontend's log (which names the proof's entry; with VERIFY_N
# the job found by name in the queue instead, every 10 s), the job's state in the queue, the U line of its log and
# the proof file appearing in verify's proof directory; and the check jobs, found by name in the queue every 10 s
# (zkp-check-<UTC time>-<pid of its zkp-verify-job.sh>) and numbered in the order found.
# No step is tried twice: one that fails or runs out of time ends the run. Every way out, TERM, INT and HUP
# included (kill the pid the first progress line names, on the host it names), cancels the engine job, each proof
# job (their ids from the frontend's log; with VERIFY_N by name, Maverick's by comment) and each check job (by name)
# and stops the pair; a
# step still running is ended with its process group, and its CPU job with it. It cancels no other job: jobs of
# yours still queued at the end are listed in the progress file.
# Settings (environment), besides those start.sh and the job scripts read (IL_*, tap.sh, MAX_NEW_TOKENS,
# PACKET_TOKENS, ZKP_WORK, ...); times are whole numbers:
#   ANCHOR_LOG    required: the anchor log of this board session (one per session, a new one only right after the
#                 board is restarted); never chosen here
#   PROMPT        the request's prompt, a literal \n is a newline (default Hi\nAnswer:); {i}: the request's number
#   ENGINE        the engine job's engine (eng.sbatch's): vllm (default) or llamacpp, llama.cpp's llama-server on the
#                 site's GGUF (IL_LLAMACPP_*, site.sh); with llamacpp MODEL defaults to the site's
#                 IL_LLAMACPP_TOKENIZER, ENG_NODE, ENG_GPUS, ENG_CORES and ENG_MEM to its IL_LLAMACPP_NODE, _GPUS,
#                 _CORES and _MEM, and ENG_WAIT to 600 (the server loads the model before the engine starts: 200 s
#                 from a cold page cache on four H100, 2026-12-15)
#   MODEL         the engine's model (default IL_MODEL, site.sh's); TOKENIZER and MODEL_NAME default to it
#   MODEL_HASH    verify's --model-hash, handed to each proof's check (default llama-2-7b-hf)
#   ENDPOINT      the API the request goes to: completions (default; the prompt is tokenized as it is, so it must
#                 end with the model's generation prompt) or chat (the prompt is one user message in the model's chat
#                 template)
#   TP, GPU_MEM, ENGINE_ARGS    eng.sbatch's: the engine's tensor-parallel size (default 1), the share of each GPU's
#                 memory vLLM may take (0.3) and vLLM's further engine arguments (none; no comma: sbatch's --export)
#   ENG_GPUS, ENG_CORES, ENG_MEM    the engine job's GPUs (default TP; 0: none, an engine on the CPU, llamacpp
#                 only), cores and memory as sbatch's --mem (default eng.sbatch's own)
#   ENG_NODE      the engine job's node (default submit.sh's: the site's IL_GPU_NODE); compute then reaches the
#                 engine at that node, at ENGINE_AT's port (the site's, default 8100)
#   TL, WAIT      start.sh's: the pair's time limit in minutes (default 120, or more as below), seconds to wait for
#                 /health (300)
#   ANCHOR_WAIT   seconds each anchor may take (default 300)
#   COMPUTE_WAIT  seconds after the first anchor for compute's start line, if not there yet (default 120)
#   ENG_TL        the engine job's time limit in minutes (default 10, or more as below); eng.sbatch's own never
#                 applies
#   ENG_WAIT      seconds from the engine's submission to its line with the sampling settings (default 360;
#                 llamacpp 600)
#   REQ_TIMEOUT   seconds the request may take (default 200); its step may take 10 s more, with REQUESTS above 1
#                 load.py's job's time in the queue included, and that job's time limit is those in minutes, rounded up
#   REQUESTS      requests sent at the same moment (default 1; more: load.py once in a CPU job, its records in
#                 $IL_RUN/exchange-<UTC time>.jsonl); only with VERIFY_N
#   LOAD_CORES, LOAD_MEM    load.py's job: cores, memory as srun's --mem (default 8 and 4G, as rehearse.sh's; its
#                 REQUESTS processes mostly wait for their answers)
#   PACKET        the packet of the response challenged, counted from one (default 1); taken from the frontend's
#                 exchange line, and the run fails if the response has fewer; not with VERIFY_N
#   VERIFY_N      positions drawn at random for verify to challenge, in place of PACKET (default: not set)
#   ZKP_DRIVER    zkp-prove.py's and zkp-verify.py's model: llama7b (default) or maverick (Llama 4 Maverick: the proof
#                 jobs one at a time, whatever PROVER_WORKERS, the defaults marked Maverick below, and with the site's
#                 IL_MAVERICK_WORK the proofs made, kept and fetched there); passed on
#   ZKP_TL        each proof job's time limit in minutes (default 40; Maverick 100, 300 with ZKP_SELF_CHECK=1),
#                 passed on to zkp-prove.py
#   ZKP_SELF_CHECK  zkp-prove.sbatch's: 1, the driver's own check of each proof runs in the proof job to its end; 0
#                 (default), the job takes the proof once the driver has published it; passed on
#   ZKP_TIMEOUT   verify's --zkp-timeout: seconds to wait for the proofs, and for each check (default 3600, or more
#                 as below)
#   VERIFY_WAIT   seconds the verify with the proof may take, its job's time in the queue, proof jobs and checks
#                 included (default 5400, or more as below); its job's time limit is that in minutes, rounded up; with
#                 VERIFY_N it has to cover every drawn packet's proofs and checks: give it for as many packets as you
#                 allow
#   VERIFY_CORES, VERIFY_MEM    verify's job: cores, memory as srun's --mem (default 2 and 8G; 2 cores: verify
#                 mostly waits, its proofs are made and checked in jobs of their own; many positions drawn take memory)
#   PROVER_CMD, PROOF_DIR   fe.sbatch's (default deploy/verinf/zkp-prove.py and $IL_RUN/proofs; Maverick with the
#                 site's IL_MAVERICK_WORK, $IL_MAVERICK_WORK/proofs); verify keeps the proofs it fetches in
#                 $IL_RUN/vproofs (Maverick with IL_MAVERICK_WORK, $IL_MAVERICK_WORK/vproofs), and removes none
#   PROVER_WORKERS  fe.sbatch's: how many proof jobs the frontend has at once (default 1; 2: both proofs at once;
#                 Maverick's jobs wait for each other in the queue)
#   PROVER_TIMEOUT  fe.sbatch's: seconds the frontend waits for one run of its prover command, from its start (default
#                 3600, or more as below)
#   PROVER_KEEP   fe.sbatch's: how many challenges' finished proofs the frontend keeps (default the frontend's 8;
#                 Maverick 2)
#   EXTRA, CO_EXTRA, FE_EXTRA   the jobs' further flags (default none): EXTRA all three's (the engine's too, so only a
#                 flag that all take), CO_EXTRA co.sbatch's (compute only, e.g. --engine-timeout), FE_EXTRA
#                 fe.sbatch's (the frontend only, e.g. --timeout, --retries)
#   ZKP_VERIFY_TL each check job's time limit in minutes (default 15; Maverick 180); the check jobs' other settings,
#                 ZKP_VERIFY_*, are zkp-verify-job.sh's
#   ZKP_JOBS      verify's --zkp-jobs: how many checks run at once (default 1; 2: both proofs checked at once)
#   CPU_JOB_PARTITION, CPU_JOB_NODE   cpu-job.sh's, for verify's and load.py's jobs (default the site's
#                 IL_CPU_PARTITION, any node)
# The engine's wait and the request must fit in ENG_TL (with VERIFY_N also two anchors), the waits after the pair's
# start in TL (with VERIFY_N one anchor more), and the proof jobs' time limits in ZKP_TIMEOUT and VERIFY_WAIT, in
# rounds of PROVER_WORKERS one after the other (Maverick: one after the other), each round at its full limit (two
# proofs with VERIFY_N); a proof job's time limit in PROVER_TIMEOUT (Maverick: those of PROVER_WORKERS jobs); also a
# check job's time limit in ZKP_TIMEOUT, and after the proofs those of their checks, in rounds of ZKP_JOBS, in
# VERIFY_WAIT; it refuses otherwise. These count no job's time in the queue: that of verify's job and of load.py's
# counts against its step's wait (VERIFY_WAIT, REQ_TIMEOUT + 10 s), that of a proof job nowhere, that of a check job
# against ZKP_TIMEOUT (verify's wait for that check) but nowhere here.
# Of TL, ENG_TL, PROVER_TIMEOUT, ZKP_TIMEOUT and VERIFY_WAIT, one not set is its default or, if that is too short,
# the least that
# fits (TL and ENG_TL in whole minutes). It also refuses while an engine job of yours is queued (compute would reach
# that one).
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"

# --- the start: detach, and say where the progress goes --------------------------------------------------------
if [ -z "${EXCHANGE_STEM:-}" ]; then
  if [ -z "${ANCHOR_LOG:-}" ]; then
    echo "exchange.sh: set ANCHOR_LOG to the anchor log of this board session (one per session; a new one only" \
         "right after the board is restarted)" >&2
    exit 1
  fi
  . "$IL_STACK/deploy/dirs.sh" || exit 1
  command -v setsid > /dev/null || { echo "exchange.sh: setsid is missing" >&2; exit 1; }
  mkdir -p "$IL_RUN" || exit 1
  STEM="$IL_RUN/exchange-$(date -u +%Y%m%dT%H%M%SZ)"
  if [ -e "$STEM.progress" ]; then echo "exchange.sh: $STEM.progress exists already" >&2; exit 1; fi
  : > "$STEM.progress" || exit 1
  ln -sfn "${STEM##*/}.progress" "$IL_RUN/exchange.progress"
  EXCHANGE_STEM="$STEM" setsid bash "$SELF" > "$STEM.log" 2>&1 < /dev/null &
  sleep 3
  echo "exchange.sh: progress in $STEM.progress ($IL_RUN/exchange.progress), the rest in $STEM.log"
  cat "$STEM.progress"
  exit 0
fi

# --- the run, detached -------------------------------------------------------------------------------------------
STEM="$EXCHANGE_STEM"; unset EXCHANGE_STEM
export USER="${USER:-$(id -un)}"
PROG="$STEM.progress" LOG="$STEM.log"
set -m                          # each step in a process group of its own, so that ending it ends all of it
STEP=settings RESULT= CUR= TICK=: MARK=0 STATUS= TMPD=
PAIR= FE= CO= FOUT= COUT= CO_UP= ENG= ENG_OFF= RUN_WORK=      # RUN_WORK: the run's own ZKP_WORK, once set (VERIFY_N)
PROOFS=2 PROOF_NEXT=0 SENT=     # PROOFS: how many proofs the challenge takes (set with PACKET)
MAV= BIG= MAV_JOB=ilstack-zkp-maverick ULINE='unexplained-information bound'   # MAV: Maverick proofs (ZKP_DRIVER)
PJOB=() PLOG=() POFF=() PRAN=() PEND=() PU=() PFILE=() PGOT=()           # by proof, from 0: job id, log, ...
CPREFIX= CJOB=() CNAME=() CRAN=() CEND=()       # the check jobs, from 0 in the order found: job id, name, ...
JPREFIX=                        # the name of verify's and load.py's CPU jobs ahead of their pids

note() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >> "$PROG"; }          # a progress line
say() { printf '%s exchange.sh: %s\n' "$(date -u +%FT%TZ)" "$*"; }           # a log line
fail() { RESULT="FAILED at $STEP: $*"; exit 1; }

# step SECONDS CMD...: CMD in the background, its output into the log from byte MARK on; $TICK every second
# meanwhile. STATUS: CMD's exit status, 124 when it ran out of time (it is then ended).
step() {
  local end=$((SECONDS + $1)); shift
  MARK=$(wc -c < "$LOG")
  "$@" < /dev/null &
  CUR=$!
  while kill -0 "$CUR" 2>/dev/null; do
    if [ "$SECONDS" -ge "$end" ]; then say "out of time: $*"; stop_step; STATUS=124; return; fi
    $TICK
    sleep 1
  done
  wait "$CUR"; STATUS=$?; CUR=
}
stop_step() {                   # TERM to the running step's process group, KILL to what is left after a while
  local i
  kill -TERM -- "-$CUR" 2>/dev/null
  for i in 1 2 3 4 5 6 7 8 9 10; do kill -0 "$CUR" 2>/dev/null || break; sleep 1; done
  kill -KILL -- "-$CUR" 2>/dev/null
  wait "$CUR" 2>/dev/null; CUR=
}
step_out() { tail -c +$((MARK + 1)) "$LOG" | tr -d '\r'; }
step_last() { step_out | grep -av '^[[:space:]]*$' | tail -n 1 | cut -c1-500; }
step_grep() { step_out | grep -a -m1 "$1"; }

inq() {                         # inq ID STATES FORMAT: the job's squeue line while in one of STATES, else nothing
  local q                       # (also once Slurm forgot it: squeue -j with one id then fails, "Invalid job id");
  if q=$(squeue -h -j "$1" -t "$2" -o "$3" 2>&1); then printf '%s' "$q"            # status 1: squeue gave no answer
  else case "$q" in *"Invalid job id"*) return 0 ;; *) return 1 ;; esac; fi
}
gone() { local q; q=$(inq "$1" PD,CF,R,S %i) && [ -z "$q" ]; }        # squeue answers: job $1 neither waits nor runs
cancel() {                      # cancel ID WHAT: scancel, up to a minute for the job to leave the queue, a progress line
  local t=$SECONDS s rc
  say "scancel $1"
  scancel "$1"; rc=$?
  while s=$(inq "$1" PD,CF,R,S,CG %T) && [ -n "$s" ] && [ $((SECONDS - t)) -lt 60 ]; do sleep 1; done
  if [ "$rc" -ne 0 ]; then note "$2: scancel exit $rc"
  elif [ -n "$s" ]; then note "$2 cancelled, still in the queue after a minute ($s)"
  else note "$2 cancelled"; fi
}
cancel_engine() {
  [ -n "$ENG" ] && [ -z "$ENG_OFF" ] || return 0
  if gone "$ENG"; then note "engine: job $ENG had ended already"; else cancel "$ENG" "engine: job $ENG"; fi
  ENG_OFF=1                     # only now: a signal meanwhile leaves it to finish to cancel again
}
ours() {                        # ours NAME: with VERIFY_N, a proof job's work directory of the run's
  [ -n "$RUN_WORK" ] || return 1                                  # none before the run's own ZKP_WORK is set
  case "$1" in zkp-*) [ -e "$RUN_WORK/$1" ] || [ -e "$RUN_WORK/logs/$1.out" ] ;; *) return 1 ;; esac
}
queued_proofs() {               # queued_proofs [all]: with VERIFY_N, the run's proof jobs that wait or run (all: in any
  local id name comment s=(-t PD,CF,R,S)     # state squeue lists), "<id> <work directory>" each, in the queue's order;
  [ "${1:-}" != all ] || s=()   # a job is named after its work directory, a Maverick job ($MAV_JOB, one name for all)
  squeue -h -u "$USER" "${s[@]}" -o "%i %j %k" 2>/dev/null | while read -r id name comment; do    # has it as its
    if [ -n "$MAV" ]; then [ "$name" = "$MAV_JOB" ] || continue; name=$comment; fi                # comment
    if ours "$name"; then echo "$id $name"; fi
  done
}
job_named() {                   # job_named DIR: how the progress lines name the proof job of work directory DIR
  if [ -n "$MAV" ]; then echo "$MAV_JOB, comment $1"; else echo "$1"; fi
}
find_proofs() {                 # with VERIFY_N: the run's proof jobs in the queue not seen yet, in the queue's order
  local id name i
  while read -r id name; do
    case " ${PJOB[*]} " in *" $id "*) continue ;; esac
    i=${#PJOB[@]}
    PJOB[i]=$id PLOG[i]="$ZKP_WORK/logs/$name.out"
    note "$(proof_name "$i") job: $id ($(job_named "$name")), log ${PLOG[i]}"
  done < <(queued_proofs)
}
cancel_proof() {                # each proof job only while it waits or runs: one that ended needs nothing
  local i id name n
  if [ -n "${VERIFY_N:-}" ]; then              # every one of the run's in the queue, seen before or not (by name)
    queued_proofs | while read -r id name; do
      n="a proof job not seen before ($(job_named "$name"))"
      for i in "${!PJOB[@]}"; do [ "${PJOB[i]}" != "$id" ] || n=$(proof_name "$i"); done
      cancel "$id" "$n: job $id"
    done
    return 0
  fi
  for i in "${!PJOB[@]}"; do
    if [ -n "${PJOB[i]}" ] && [ -z "${POFF[i]}" ] && ! gone "${PJOB[i]}"; then
      POFF[i]=1; cancel "${PJOB[i]}" "$(proof_name "$i"): job ${PJOB[i]}"
    fi
  done
}
cancel_checks() {               # each check job of this run's while it waits or runs (found by name)
  local id name
  [ -n "$CPREFIX" ] || return 0
  squeue -h -u "$USER" -t PD,CF,R,S -o "%i %j" 2>/dev/null | while read -r id name; do
    case "$name" in "$CPREFIX-"*) cancel "$id" "check: job $id ($name)" ;; esac
  done
}
proof_name() {                  # proof_name I: how the progress lines name proof I (from 0)
  if [ -n "${VERIFY_N:-}" ]; then echo "proof $(($1 + 1))"                  # in the order its job was found
  elif [ "$PROOFS" = 1 ]; then echo proof; elif [ "$1" = 0 ]; then echo "proof 1 (with the packet)"
  else echo "proof $(($1 + 1)) (before the packet)"; fi
}

watch_pair() {                  # start.sh's line with the job ids, once
  local line
  [ -z "$PAIR" ] || return 0
  line=$(step_grep '^frontend job [0-9]* on ') || return 0
  FE=$(sed -n 's/^frontend job \([0-9]*\) on .*/\1/p' <<< "$line")
  CO=$(sed -n 's/.*, compute job \([0-9]*\) on .*/\1/p' <<< "$line")
  PAIR=1 FOUT="$IL_RUN/fe-$FE.out" COUT="$IL_RUN/co-$CO.out"
  note "pair: $line"
}
watch_compute() {               # compute's start line (its node runs, the engine was tried), once
  local line
  [ -z "$CO_UP" ] && [ -n "$COUT" ] || return 0
  line=$(grep -a -m1 'compute: remote engine at ' "$COUT" 2>/dev/null) || return 0
  CO_UP=1
  note "compute up: $line"
}
watch_proof() {                 # what verify waits for, each phase of each proof once
  local line s i k n=0 look=
  [ -n "$FOUT" ] || return 0
  if [ -z "${VERIFY_N:-}" ] && [ "${#PJOB[@]}" -lt "$PROOFS" ]; then   # the proof jobs' lines in the frontend's log,
                                                                        # by the entry each names (VERIFY_N: by name)
    while IFS= read -r line; do
      case "$line" in *", before the packet), log "*) i=1 ;; *) i=0 ;; esac
      [ "$i" -lt "$PROOFS" ] && [ -z "${PJOB[i]+set}" ] || continue
      PJOB[i]=$(sed -n 's/.*zkp-prove: job \([0-9][0-9]*\).*/\1/p' <<< "$line")
      PLOG[i]=$(sed -n 's/.*zkp-prove: job .*, log \(.*\)$/\1/p' <<< "$line")
      note "$(proof_name "$i") job: $line"
    done < <(grep -a 'zkp-prove: job ' "$FOUT" 2>/dev/null | tr -d '\r')
  fi
  if [ "$SECONDS" -ge "$PROOF_NEXT" ]; then
    PROOF_NEXT=$((SECONDS + 10)) look=1
    [ -z "${VERIFY_N:-}" ] || find_proofs
    for i in "${!PJOB[@]}"; do
      [ -n "${PJOB[i]}" ] && [ -z "${PEND[i]}" ] || continue
      s=$(inq "${PJOB[i]}" PD,CF,R,S "%T %N") || continue
      if [ -z "$s" ]; then
        PEND[i]=1
        s=$(sacct -X -n -j "${PJOB[i]}" -o State,Elapsed 2>/dev/null | head -n 1 | tr -s ' ' | sed 's/^ //; s/ $//')
        note "$(proof_name "$i"): job ${PJOB[i]} ended${s:+: $s}"
      elif [ -z "${PRAN[i]}" ] && [ "${s%% *}" = RUNNING ]; then
        PRAN[i]=1
        note "$(proof_name "$i"): job ${PJOB[i]} running on ${s#* }"
      fi
    done
  fi
  for i in "${!PLOG[@]}"; do
    if [ -n "${PLOG[i]}" ] && [ -z "${PU[i]}" ] \
       && line=$(grep -a -m1 -F "$ULINE" "${PLOG[i]}" 2>/dev/null); then
      PU[i]=1 PROOF_NEXT=0      # the job's end, at the next look
      note "$(proof_name "$i") U: $line"
    fi
  done
  if [ "$STEP" = verify ] && [ -n "$CUR" ]; then
    if [ -z "$SENT" ] && line=$(step_grep '^positions: '); then
      SENT=1
      note "verify: challenge sent, waiting for the proof ($(cut -c1-200 <<< "$line"))"
    fi
    for i in "${!PFILE[@]}"; do
      if [ -z "${PGOT[i]}" ] && [ -e "${PFILE[i]}" ]; then
        PGOT[i]=1; note "verify: fetching $(proof_name "$i") into ${PFILE[i]}"
      fi
    done
  fi
  [ -z "$look" ] || watch_checks
}
watch_checks() {                # each check job's phases once (found by name in the queue, numbered in the order found)
  local q i id name state node s
  [ -n "$CPREFIX" ] || return 0
  q=$(squeue -h -u "$USER" -t PD,CF,R,S -o "%i %j %T %N" 2>/dev/null) || return 0          # no answer: the next look
  while read -r id name state node; do
    case "$name" in "$CPREFIX-"*) ;; *) continue ;; esac
    case " ${CJOB[*]} " in
      *" $id "*) ;;
      *) i=${#CJOB[@]} CJOB[i]=$id CNAME[i]=$name
         [ "$state" = RUNNING ] || note "verify: check $((i + 1)): job $id ($name) in the queue, $state" ;;
    esac
    for i in "${!CJOB[@]}"; do
      if [ "${CJOB[i]}" = "$id" ] && [ -z "${CRAN[i]}" ] && [ "$state" = RUNNING ]; then
        CRAN[i]=1; note "verify: check $((i + 1)): job $id ($name) running on $node"
      fi
    done
  done <<< "$q"
  for i in "${!CJOB[@]}"; do
    [ -z "${CEND[i]}" ] || continue
    case $'\n'"$q" in *$'\n'"${CJOB[i]} "*) continue ;; esac                                  # still in the queue
    CEND[i]=1
    s=$(sacct -X -n -j "${CJOB[i]}" -o State,Elapsed 2>/dev/null | head -n 1 | tr -s ' ' | sed 's/^ //; s/ $//')
    note "verify: check $((i + 1)): job ${CJOB[i]} (${CNAME[i]}) ended${s:+: $s}"
  done
}

stop_pair() {                   # stop.sh, when pair.jobs still holds this run's pair
  local held what left
  held=$(cat "$IL_RUN/pair.jobs" 2>/dev/null)
  if [ "$held" = "$FE $CO" ]; then
    say "stop.sh"
    bash "$IL_STACK/deploy/stop.sh" < /dev/null
    what="stop.sh exit $?"
  else
    say "pair.jobs holds '$held', not this run's '$FE $CO': cancelling this run's directly"
    scancel "$FE" "$CO"
    what="scancel $FE $CO exit $? (pair.jobs holds other ids)"
  fi
  left=$(squeue -h -j "$FE,$CO" -t PD,CF,R,S,CG -o "%i %j %T" 2>/dev/null | tr '\n' ' ')
  if [ -n "$left" ]; then
    note "pair: $what; still in the queue: $left"
    RESULT="$RESULT; the pair is still in the queue"
  else
    note "pair stopped: $what"
  fi
}
others() {                      # jobs of the user's still queued that are not this run's: listed, left alone
  local mine=" $FE $CO $ENG ${PJOB[*]} " line id name
  if [ -n "${VERIFY_N:-}" ]; then                                                             # the proof jobs
    while read -r id name; do mine+="$id "; done < <(queued_proofs all)
  fi
  squeue -h -u "$USER" -o "%i %j %T %M %N" 2>/dev/null | while IFS= read -r line; do
    case "$mine" in *" ${line%% *} "*) continue ;; esac
    if [ -n "$CPREFIX" ]; then case "$line" in *" $CPREFIX-"*) continue ;; esac; fi           # a check job
    if [ -n "$JPREFIX" ]; then case "$line" in *" $JPREFIX-"*) continue ;; esac; fi           # verify's, load.py's
    note "queued, not this run's, left alone: $line"
  done
}

finish() {                      # every way out
  local rc=$?
  trap '' TERM INT HUP
  [ -n "$RESULT" ] || RESULT="FAILED at $STEP: exit status $rc"
  say "ending: $RESULT"
  if [ -n "$CUR" ]; then stop_step; fi
  if [ "$STEP" = "pair start" ]; then watch_pair; fi       # the ids, should start.sh have printed them just now
  cancel_engine
  watch_proof
  cancel_proof
  cancel_checks
  if [ -n "$PAIR" ]; then
    stop_pair
    watch_proof                 # a proof job submitted while the pair stopped
    cancel_proof
  fi
  [ -z "$TMPD" ] || rm -rf "$TMPD"
  others
  note "$RESULT"
}
trap 'RESULT="FAILED at $STEP: stopped by TERM"; exit 143' TERM
trap 'RESULT="FAILED at $STEP: stopped by INT"; exit 130' INT
trap 'RESULT="FAILED at $STEP: stopped by HUP"; exit 129' HUP
trap finish EXIT
note "start: exchange.sh pid $$ on $(hostname -s) (kill $$ there ends the run); anchor log $ANCHOR_LOG; log $LOG"

# --- settings ------------------------------------------------------------------------------------------------------
. "$IL_STACK/deploy/dirs.sh" || fail "dirs.sh"
. "$IL_STACK/deploy/tap.sh"
case "$ANCHOR_LOG" in /*) ;; *) ANCHOR_LOG="$PWD/$ANCHOR_LOG" ;; esac
[ -d "$(dirname "$ANCHOR_LOG")" ] || fail "ANCHOR_LOG=$ANCHOR_LOG: its directory is not there"
DEFAULT_PROMPT='Hi\nAnswer:'
PROMPT="${PROMPT:-$DEFAULT_PROMPT}"
ENG_ENGINE="${ENGINE:-vllm}"    # the engine job's; ENGINE below is compute's (start.sh's): remote
case "$ENG_ENGINE" in
  vllm) DEF_MODEL=$IL_MODEL DEF_ENG_WAIT=360 ;;
  llamacpp)
    DEF_MODEL=${IL_LLAMACPP_TOKENIZER:-} DEF_ENG_WAIT=600
    ENG_NODE="${ENG_NODE:-${IL_LLAMACPP_NODE:-}}" ENG_GPUS="${ENG_GPUS:-${IL_LLAMACPP_GPUS:-}}"
    ENG_CORES="${ENG_CORES:-${IL_LLAMACPP_CORES:-}}" ENG_MEM="${ENG_MEM:-${IL_LLAMACPP_MEM:-}}"
    [ -n "${MODEL:-$DEF_MODEL}" ] ||
      fail "ENGINE=llamacpp: neither MODEL nor the site's IL_LLAMACPP_TOKENIZER names the tokenizer files" ;;
  *) fail "ENGINE=$ENG_ENGINE: the engine job's engine, vllm or llamacpp, please" ;;
esac
MODEL="${MODEL:-$DEF_MODEL}"
case "$MODEL" in *,*) fail "MODEL=$MODEL: a comma would split sbatch's --export" ;; esac
if [ -n "${ENG_NODE:-}" ]; then                 # compute reaches the engine there, at ENGINE_AT's port
  [[ $ENG_NODE =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]] || fail "ENG_NODE=$ENG_NODE: a node's name, please"
  PORT=${ENGINE_AT##*:}
  [ -n "${ENGINE_AT:-}" ] && [ "$PORT" != "$ENGINE_AT" ] || PORT=8100
  export ENGINE_AT="$ENG_NODE:$PORT"
fi
export ENGINE=remote MODEL TOKENIZER="${TOKENIZER:-$MODEL}" MODEL_NAME="${MODEL_NAME:-$MODEL}"
MODEL_HASH="${MODEL_HASH:-llama-2-7b-hf}" ENDPOINT="${ENDPOINT:-completions}"
case "$ENDPOINT" in
  completions) API=/v1/completions ;; chat) API=/v1/chat/completions ;;
  *) fail "ENDPOINT=$ENDPOINT: completions or chat, please" ;;
esac
TP="${TP:-1}" GPU_MEM="${GPU_MEM:-0.3}" ENGINE_ARGS="${ENGINE_ARGS:-}"
ENG_GPUS="${ENG_GPUS:-$TP}"
[[ "$GPU_MEM" =~ ^(0\.[0-9]*[1-9][0-9]*|1|1\.0*)$ ]] || fail "GPU_MEM=$GPU_MEM: a share above 0, at most 1, please (e.g. 0.9)"
case "$ENGINE_ARGS" in *,*) fail "ENGINE_ARGS=$ENGINE_ARGS: a comma would split sbatch's --export" ;; esac
read -ra ENGINE_ARG <<< "$ENGINE_ARGS"
for w in "${ENGINE_ARG[@]}"; do
  case "$w" in [A-Za-z_]*=*) ;; *) fail "ENGINE_ARGS: $w is not KEY=VALUE" ;; esac
done
export ZKP_DRIVER="${ZKP_DRIVER:-llama7b}"
case "${ZKP_SELF_CHECK:-0}" in 0|1) ;; *) fail "ZKP_SELF_CHECK=$ZKP_SELF_CHECK: 0 or 1, please" ;; esac
# The defaults of ZKP_TL and ZKP_VERIFY_TL are zkp-prove.py's and zkp-verify-job.sh's; BIG: the site's place for
# large proofs, if it has one (Maverick's only); ULINE: how a proof log's U line starts (the driver's).
case "$ZKP_DRIVER" in
  llama7b) DEF_ZKP_TL=40 DEF_CHECK_TL=15 ;;
  maverick) MAV=1 BIG="${IL_MAVERICK_WORK:-}" DEF_ZKP_TL=100 DEF_CHECK_TL=180 ULINE='[challenge] U = '
            [ "${ZKP_SELF_CHECK:-0}" = 0 ] || DEF_ZKP_TL=300 ;;
  *) fail "ZKP_DRIVER=$ZKP_DRIVER: llama7b or maverick, please" ;;
esac
export WAIT="${WAIT:-300}" ZKP_TL="${ZKP_TL:-$DEF_ZKP_TL}"
export PROVER_CMD="${PROVER_CMD:-$IL_STACK/deploy/verinf/zkp-prove.py}" PROOF_DIR="${PROOF_DIR:-${BIG:-$IL_RUN}/proofs}"
export PROVER_WORKERS="${PROVER_WORKERS:-1}"
if [ -n "$MAV" ]; then export PROVER_KEEP="${PROVER_KEEP:-2}"; fi          # the frontend's own: 8
ZKP_JOBS="${ZKP_JOBS:-1}"
ANCHOR_WAIT="${ANCHOR_WAIT:-300}" COMPUTE_WAIT="${COMPUTE_WAIT:-120}"
ENG_WAIT="${ENG_WAIT:-$DEF_ENG_WAIT}" REQ_TIMEOUT="${REQ_TIMEOUT:-200}" REQUESTS="${REQUESTS:-1}"
if [ -z "${VERIFY_N:-}" ]; then PACKET="${PACKET:-1}"
elif [ -n "${PACKET:-}" ]; then fail "PACKET and VERIFY_N together: verify challenges the one or the other"; fi
CHECK_CMD="$IL_STACK/deploy/verinf/zkp-verify-job.sh"        # each check in a CPU job of its own, beside verify's
export ZKP_VERIFY_TL="${ZKP_VERIFY_TL:-$DEF_CHECK_TL}" ZKP_VERIFY_NAME="zkp-check-${STEM##*exchange-}"
CPREFIX=$ZKP_VERIFY_NAME CHECK_TL=$ZKP_VERIFY_TL JPREFIX="exchange-${STEM##*exchange-}"
VERIFY_CORES="${VERIFY_CORES:-2}" VERIFY_MEM="${VERIFY_MEM:-8G}"
LOAD_CORES="${LOAD_CORES:-8}" LOAD_MEM="${LOAD_MEM:-4G}"
for v in ${TL:+TL} WAIT ANCHOR_WAIT COMPUTE_WAIT ${ENG_TL:+ENG_TL} ENG_WAIT REQ_TIMEOUT REQUESTS ZKP_TL \
         ${VERIFY_WAIT:+VERIFY_WAIT} ${PACKET:+PACKET} ${VERIFY_N:+VERIFY_N} ${ZKP_TIMEOUT:+ZKP_TIMEOUT} \
         PROVER_WORKERS ${PROVER_TIMEOUT:+PROVER_TIMEOUT} ${PROVER_KEEP:+PROVER_KEEP} \
         ZKP_JOBS ZKP_VERIFY_TL VERIFY_CORES LOAD_CORES \
         TP ${ENG_CORES:+ENG_CORES}; do                                                       # those not set: below
  case "${!v}" in ''|*[!0-9]*|0*) fail "$v=${!v}: a whole number above zero, please" ;; esac    # Slurm: 0 is no limit
done
for v in VERIFY_MEM LOAD_MEM ${ENG_MEM:+ENG_MEM}; do
  case "${!v%[KMGT]}" in ''|*[!0-9]*|0*) fail "$v=${!v}: as srun's --mem, please (e.g. 8192 or 8G)" ;; esac
done
case "$ENG_GPUS" in ''|*[!0-9]*|0?*) fail "ENG_GPUS=$ENG_GPUS: a whole number, please (0: no GPU)" ;; esac
if [ "$ENG_ENGINE" = vllm ]; then           # llama.cpp splits the model over the GPUs it has, none: the CPU
  [ "$ENG_GPUS" -ge "$TP" ] || fail "ENG_GPUS=$ENG_GPUS: fewer GPUs than the engine's tensor-parallel size TP ($TP)"
fi
if [ "$REQUESTS" -gt 1 ] && [ -z "${VERIFY_N:-}" ]; then
  fail "REQUESTS=$REQUESTS without VERIFY_N: PACKET is a packet of one response"
fi
if [ "${PACKET:-}" = 1 ]; then PROOFS=1; else PROOFS=2; fi              # a later packet: with it, and before it
EW=$((ENG_WAIT + REQ_TIMEOUT)) ANCHORS=2                                  # what fits in ENG_TL; the anchors in TL
if [ -n "${VERIFY_N:-}" ]; then                                         # VERIFY_N: one before the requests, and the
  EW=$((EW + 2 * ANCHOR_WAIT)) ANCHORS=3                                  # one after them, with the engine still up
  export ZKP_WORK="${ZKP_WORK:-${BIG:-$HOME}/zkp-work}/${STEM##*/}"       # the proof jobs found by name: see above
  RUN_WORK=$ZKP_WORK
fi
max() { local m=$1 v; for v; do [ "$v" -le "$m" ] || m=$v; done; echo "$m"; }
# The proof jobs run PROVER_WORKERS of them at once, Maverick's one at a time (one job name, singleton). CMDMIN: what
# the frontend's wait for one run of its prover command (from the run's start) has to hold, one proof job, or with
# Maverick's the PROVER_WORKERS ones whose runs start together, the last waiting for the others.
PROUNDS=$(((PROOFS + PROVER_WORKERS - 1) / PROVER_WORKERS)) CMDMIN=$ZKP_TL                  # ROUNDS, ROUNDS2: how the
ROUNDS="in rounds of PROVER_WORKERS ($PROVER_WORKERS) one after the other"                   # refusals below say it
ROUNDS2="in rounds of PROVER_WORKERS ($PROVER_WORKERS) and of ZKP_JOBS ($ZKP_JOBS) one after the other"
if [ -n "$MAV" ]; then
  PROUNDS=$PROOFS CMDMIN=$((PROVER_WORKERS * ZKP_TL)) ROUNDS="one after the other (Maverick's, whatever PROVER_WORKERS)"
  ROUNDS2="the proofs one after the other (Maverick's, whatever PROVER_WORKERS), the checks in rounds of ZKP_JOBS"
  ROUNDS2="$ROUNDS2 ($ZKP_JOBS) one after the other"
fi
CROUNDS=$(((PROOFS + ZKP_JOBS - 1) / ZKP_JOBS))                 # their checks after them, ZKP_JOBS of them at once
PMIN=$((PROUNDS * ZKP_TL)) VMIN=$((PROUNDS * ZKP_TL + CROUNDS * CHECK_TL))     # minutes: the proofs; and their checks
# not set: the default or, if that is too short, the least that fits the checks below (TL in whole minutes)
export PROVER_TIMEOUT="${PROVER_TIMEOUT:-$(max 3600 $((CMDMIN * 60)))}"      # the frontend's own default: 3600
ZKP_TIMEOUT="${ZKP_TIMEOUT:-$(max 3600 $((PMIN * 60)) $((CHECK_TL * 60)))}"
VERIFY_WAIT="${VERIFY_WAIT:-$(max 5400 $((VMIN * 60)))}"
ENG_TL="${ENG_TL:-$(max 10 $(((EW + 59) / 60)))}"
W=$((WAIT + ANCHORS * ANCHOR_WAIT + COMPUTE_WAIT + ENG_WAIT + REQ_TIMEOUT + VERIFY_WAIT))
export TL="${TL:-$(max 120 $(((W + 59) / 60)))}"
for v in ZKP_TIMEOUT VERIFY_WAIT; do
  if [ "${!v}" -lt $((PMIN * 60)) ]; then
    fail "$v (${!v} s) is shorter than the time limits of the $PROOFS proof job(s), $ROUNDS ($PROUNDS x ZKP_TL," \
         "$PMIN min)"
  fi
done
if [ "$PROVER_TIMEOUT" -lt $((CMDMIN * 60)) ]; then                   # the frontend's wait for one prover command
  if [ -n "$MAV" ]; then
    fail "PROVER_TIMEOUT ($PROVER_TIMEOUT s) is shorter than the time limits of the proof jobs whose commands start" \
         "together, Maverick's one after the other ($PROVER_WORKERS x ZKP_TL, $CMDMIN min)"
  fi
  fail "PROVER_TIMEOUT ($PROVER_TIMEOUT s) is shorter than a proof job's time limit (ZKP_TL, $ZKP_TL min)"
fi
if [ "$ZKP_TIMEOUT" -lt $((CHECK_TL * 60)) ]; then                    # it bounds each zkp-verify-job.sh too
  fail "ZKP_TIMEOUT ($ZKP_TIMEOUT s) is shorter than a check job's time limit (ZKP_VERIFY_TL, $CHECK_TL min)"
fi
if [ "$VERIFY_WAIT" -lt $((VMIN * 60)) ]; then
  fail "VERIFY_WAIT ($VERIFY_WAIT s) is shorter than the time limits of the $PROOFS proof job(s) and then of their" \
       "check jobs, $ROUNDS2 ($PROUNDS x ZKP_TL + $CROUNDS x ZKP_VERIFY_TL, $VMIN min)"
fi
if [ "$EW" -gt $((ENG_TL * 60)) ]; then
  fail "ENG_WAIT + ${VERIFY_N:+2 * ANCHOR_WAIT + }REQ_TIMEOUT ($EW s) do not fit in the engine's time limit" \
       "ENG_TL ($ENG_TL min)"
fi
if [ "$W" -gt $((TL * 60)) ]; then
  fail "WAIT + $ANCHORS * ANCHOR_WAIT + COMPUTE_WAIT + ENG_WAIT + REQ_TIMEOUT + VERIFY_WAIT do not fit in the pair's" \
       "time limit TL ($TL min)"
fi
if Q=$(squeue -h -u "$USER" -n ilstack-eng -o "%i %T %M %N" 2>/dev/null) && [ -n "$Q" ]; then
  fail "an engine job of yours is queued already ($(echo $Q)); compute would reach that one"
fi
TMPD=$(mktemp -d "${TMPDIR:-/tmp}/exchange.XXXXXX") || fail "no temporary directory"
COMMON=(--frontend "http://$TAP_CLIENT_NODE:8000" --keys "$IL_KEYS" --anchor-log "$ANCHOR_LOG" --bucket-ms "$BUCKET_MS"
        --bkt-num "$BKT_NUM" --num-slot "$NUM_SLOT" --device "$DEVICE")
ANCHOR=(ilstack anchor "${COMMON[@]}" --link-mbps 1000)
VERIFY=(ilstack verify "${COMMON[@]}")
VERIFY_JOB=(env CPU_JOB_NAME="$JPREFIX-verify" CPU_JOB_CORES="$VERIFY_CORES" CPU_JOB_MEM="$VERIFY_MEM"   # a CPU job
            CPU_JOB_TL=$(((VERIFY_WAIT + 59) / 60)) bash "$IL_STACK/deploy/cpu-job.sh")
LOAD_JOB=(env CPU_JOB_NAME="$JPREFIX-requests" CPU_JOB_CORES="$LOAD_CORES" CPU_JOB_MEM="$LOAD_MEM"
          CPU_JOB_TL=$(((REQ_TIMEOUT + 10 + 59) / 60)) bash "$IL_STACK/deploy/cpu-job.sh")
VPROOFS="${BIG:-$IL_RUN}/vproofs"
ZKP=(--zkp-verify "$CHECK_CMD" --model-hash "$MODEL_HASH" --proof-dir "$VPROOFS"
     --zkp-timeout "$ZKP_TIMEOUT" --zkp-jobs "$ZKP_JOBS")
if [ -n "${VERIFY_N:-}" ]; then CHALLENGE="VERIFY_N $VERIFY_N (the times for $PROOFS proofs)"
else CHALLENGE="PACKET $PACKET ($PROOFS proof(s))"; fi
say "settings: MODEL $MODEL, MODEL_HASH $MODEL_HASH, ENDPOINT $ENDPOINT, PROMPT $PROMPT, TL $TL min, WAIT $WAIT s," \
    "ANCHOR_WAIT $ANCHOR_WAIT s," \
    "COMPUTE_WAIT $COMPUTE_WAIT s, ENG_TL $ENG_TL min, ENG_WAIT $ENG_WAIT s, REQ_TIMEOUT $REQ_TIMEOUT s," \
    "REQUESTS $REQUESTS, $CHALLENGE, ZKP_TL $ZKP_TL min, ZKP_TIMEOUT $ZKP_TIMEOUT s, VERIFY_WAIT $VERIFY_WAIT s," \
    "PROVER_WORKERS $PROVER_WORKERS, ZKP_JOBS $ZKP_JOBS, ZKP_VERIFY_TL $CHECK_TL min, ZKP_DRIVER $ZKP_DRIVER," \
    "PROVER_TIMEOUT $PROVER_TIMEOUT s, PROVER_KEEP ${PROVER_KEEP:-8 (the frontend default)};" \
    "engine job: ENGINE $ENG_ENGINE, ENG_NODE ${ENG_NODE:-site.sh IL_GPU_NODE} (ENGINE_AT ${ENGINE_AT:-}), TP $TP," \
    "GPU_MEM $GPU_MEM, ENG_GPUS $ENG_GPUS, ENG_CORES ${ENG_CORES:-eng.sbatch default}," \
    "ENG_MEM ${ENG_MEM:-eng.sbatch default}, ENGINE_ARGS $ENGINE_ARGS;" \
    "MAX_NEW_TOKENS ${MAX_NEW_TOKENS:-} PACKET_TOKENS ${PACKET_TOKENS:-}; ZKP_WORK ${ZKP_WORK:-}," \
    "PROOF_DIR $PROOF_DIR, VPROOFS $VPROOFS;" \
    "CPU jobs $JPREFIX-*: verify's $VERIFY_CORES cores $VERIFY_MEM, load.py's $LOAD_CORES cores $LOAD_MEM"
say "flags: EXTRA ${EXTRA:-}; CO_EXTRA ${CO_EXTRA:-}; FE_EXTRA ${FE_EXTRA:-}"
say "your jobs now:"; squeue -u "$USER" -o "%i %j %T %M %N"

# --- 1. verify's MAC key, the pair, the first anchor, compute's start line -----------------------------------------
STEP="mac key"                  # before any job: the anchors and verify read it
say "ilstack keygen --mac-key \$MAC_KEY $IL_KEYS"
step 60 ilstack keygen --mac-key "$MAC_KEY" "$IL_KEYS"
[ "$STATUS" != 124 ] || fail "keygen did not end in 60 s"
LAST=$(step_last)
[ "$STATUS" = 0 ] || fail "keygen exit $STATUS: $LAST"
note "mac key: $LAST"

STEP="pair start"
say "start.sh"
TICK=watch_pair
step $((2 * WAIT + 120)) bash "$IL_STACK/deploy/start.sh"
TICK=:
watch_pair
case "$STATUS" in
  0) note "pair up: $(step_grep '^frontend up after')" ;;
  124) fail "start.sh did not end in $((2 * WAIT + 120)) s" ;;
  *) fail "start.sh exit $STATUS: $(step_last)" ;;
esac
[ -n "$FE" ] && [ -n "$CO" ] || fail "no job ids in start.sh's output"

STEP="first anchor"             # start.sh waits for the frontend only; compute's line is watched meanwhile
say "${ANCHOR[*]}"
TICK=watch_compute
step "$ANCHOR_WAIT" env PYTHONUNBUFFERED=1 "${ANCHOR[@]}"
TICK=:
[ "$STATUS" != 124 ] || fail "anchor did not end in $ANCHOR_WAIT s"
LAST=$(step_last)
note "first anchor (exit $STATUS): $LAST"
[ "$STATUS" = 0 ] || fail "anchor exit $STATUS: $LAST"

STEP="compute start"
END=$((SECONDS + COMPUTE_WAIT)) NEXT=0
until watch_compute; [ -n "$CO_UP" ]; do
  [ "$SECONDS" -lt "$END" ] || fail "no 'compute: remote engine at' line in $COUT after $COMPUTE_WAIT s more"
  if [ "$SECONDS" -ge "$NEXT" ]; then
    NEXT=$((SECONDS + 10))
    if gone "$CO"; then fail "the compute job ended; its last line: $(tail -n 1 "$COUT" 2>/dev/null | cut -c1-300)"; fi
  fi
  sleep 1
done

# --- 2. the engine -------------------------------------------------------------------------------------------------
STEP="engine submission"
ENG_SB=(--parsable -t "$ENG_TL" --gpus="$ENG_GPUS" ${ENG_CORES:+-c "$ENG_CORES"} ${ENG_MEM:+--mem="$ENG_MEM"}
        ${ENG_NODE:+-w "$ENG_NODE"}
        --export="ALL,ENGINE=$ENG_ENGINE,MODEL=$MODEL,TP=$TP,GPU_MEM=$GPU_MEM,ENGINE_ARGS=$ENGINE_ARGS")
say "submit.sh eng.sbatch ${ENG_SB[*]}"
ENG=$("$IL_STACK/deploy/submit.sh" eng.sbatch "${ENG_SB[@]}"); RC=$?
ENG=${ENG%%;*}
case "$ENG" in ''|*[!0-9]*) Q=$ENG; ENG=; fail "submit.sh exit status $RC, no job id: $Q" ;; esac
[ "$RC" = 0 ] || fail "submit.sh exit status $RC (job $ENG)"
EOUT="$IL_RUN/eng-$ENG.out"
note "engine: job $ENG submitted, time limit $ENG_TL min, output $EOUT"
STEP="engine up"
END=$((SECONDS + ENG_WAIT)) NEXT=0
until LINE=$(grep -a -m1 'engine: .*temperature .* top_p .* seed' "$EOUT" 2>/dev/null); do
  if [ "$SECONDS" -ge "$END" ]; then
    Q=$(squeue -h -j "$ENG" -o "%T %R" 2>/dev/null)
    fail "no engine line in $EOUT after $ENG_WAIT s; the job: ${Q:-not in the queue}"
  fi
  if [ "$SECONDS" -ge "$NEXT" ]; then
    NEXT=$((SECONDS + 10))
    if gone "$ENG"; then fail "the engine job ended; its last line: $(tail -n 1 "$EOUT" 2>/dev/null | cut -c1-300)"; fi
  fi
  sleep 1
done
note "engine up: $LINE"

anchor() {                      # anchor NAME: an anchor, its last line noted
  say "${ANCHOR[*]}"
  step "$ANCHOR_WAIT" env PYTHONUNBUFFERED=1 "${ANCHOR[@]}"
  [ "$STATUS" != 124 ] || fail "anchor did not end in $ANCHOR_WAIT s"
  LAST=$(step_last)
  note "$1 (exit $STATUS): $LAST"
  [ "$STATUS" = 0 ] || fail "anchor exit $STATUS: $LAST"
}
if [ -n "${VERIFY_N:-}" ]; then STEP="anchor before the requests"; anchor "$STEP"; fi   # the drawn period's start

# --- 3. the request; 4. the engine cancelled as soon as the answer is back (VERIFY_N: after the next anchor) -------
# (a run that fails here cancels the engine first thing on its way out, finish)
STEP=request
URL="http://$TAP_CLIENT_NODE:8000$API"
if [ "$REQUESTS" -gt 1 ]; then  # VERIFY_N only
  STEP=requests
  say "requests: $REQUESTS at once, POST $URL, prompt $PROMPT (load.py once, in a CPU job)"
  step $((REQ_TIMEOUT + 10)) "${LOAD_JOB[@]}" python "$IL_STACK/deploy/load.py" --url "$URL" --keys "$IL_KEYS" \
    --timeout "$REQ_TIMEOUT" --out "$STEM.jsonl" once requests "$REQUESTS" "$PROMPT"      # in a CPU job
  LAST=$(step_last)
  [ "$STATUS" != 124 ] || fail "load.py did not end in $((REQ_TIMEOUT + 10)) s"
  L=$(step_grep '^phase requests: ' | cut -c1-500)
  note "requests: ${L:-$LAST}"
  [ "$STATUS" = 0 ] || fail "load.py exit $STATUS: ${L:-$LAST}"
else
  KEY=$(tr -d '[:space:]' < "$IL_KEYS/api.key" | tr 'A-F' 'a-f')
  [ -n "$KEY" ] || fail "$IL_KEYS/api.key is empty or unreadable"
  (umask 077; printf 'header = "Authorization: Bearer %s"\n' "$KEY" > "$TMPD/curl.cfg")    # off the command line
  KEY=
  python -c 'import json, sys; p = sys.argv[1].replace("\\n", "\n"); sys.stdout.write(json.dumps(
    {"messages": [{"role": "user", "content": p}]} if sys.argv[2] == "chat" else {"prompt": p}))' \
    "$PROMPT" "$ENDPOINT" > "$TMPD/body.json" || fail "the request's body"
  if [ -z "${VERIFY_N:-}" ]; then                # VERIFY_N: the frontend's log is not read while the pair works
    FMARK=$(wc -c < "$FOUT" 2>/dev/null); FMARK=${FMARK:-0}      # the frontend's log from here on is this request's
  fi
  say "request: POST $URL, prompt $PROMPT"
  step $((REQ_TIMEOUT + 10)) curl -sS -m "$REQ_TIMEOUT" -K "$TMPD/curl.cfg" -H "Content-Type: application/json" \
    --data-binary "@$TMPD/body.json" -o "$TMPD/answer.json" -w 'HTTP %{http_code} after %{time_total} s\n' "$URL"
  HTTP=$(step_grep '^HTTP ') LAST=$(step_last)
  [ -n "${VERIFY_N:-}" ] || cancel_engine
  if [ -f "$TMPD/answer.json" ]; then cat "$TMPD/answer.json"; echo; fi
  [ "$STATUS" != 124 ] || fail "no answer in $REQ_TIMEOUT s"
  [ "$STATUS" = 0 ] || { E=$(step_grep '^curl: '); fail "curl exit $STATUS: ${E:-$LAST}"; }
  case "$HTTP" in
    "HTTP 200 "*) ;; *) fail "${HTTP:-no HTTP status}: $(head -c 300 "$TMPD/answer.json" 2>/dev/null)" ;;
  esac
  SUM=$(python - "$TMPD/answer.json" <<'EOF'
import json, sys
body = json.load(open(sys.argv[1]))
c = body["choices"][0]
print("finish_reason %s, usage %s" % (c.get("finish_reason"), json.dumps(body.get("usage"))))
EOF
  ) || fail "$HTTP, but the answer is no completion"
  note "answer: $HTTP; $SUM"
fi

# --- with VERIFY_N: the anchor after the requests, the engine cancelled, /health, verify of positions drawn between
# the last two anchors (the engine's cancel waits for its job to leave the queue: not inside the drawn period) ---
if [ -n "${VERIFY_N:-}" ]; then
  STEP="anchor after the requests"; anchor "$STEP"
  cancel_engine
  STEP=health
  say "load.py health after the requests"
  step $((REQ_TIMEOUT + 10)) python "$IL_STACK/deploy/load.py" --url "$URL" --timeout "$REQ_TIMEOUT" \
    --out "$STEM.jsonl" health "after the requests"
  LAST=$(step_last)
  [ "$STATUS" = 0 ] || LAST="$LAST (exit $STATUS)"
  note "$LAST"                  # noted, not judged: the run is for verify
  STEP=verify
  say "in a CPU job: ${VERIFY[*]} -n $VERIFY_N ${ZKP[*]}"
  note "verify: challenging $VERIFY_N positions drawn between the last two anchors, the packets with their proofs"
  TICK=watch_proof
  step "$VERIFY_WAIT" "${VERIFY_JOB[@]}" env PYTHONUNBUFFERED=1 "${VERIFY[@]}" -n "$VERIFY_N" "${ZKP[@]}"
  TICK=:
  PROOF_NEXT=0; watch_proof     # a look at the queue now, not 10 s on (the check jobs' ends too)
  [ "$STATUS" != 124 ] || fail "verify did not end in $VERIFY_WAIT s"
  LAST=$(step_last)
  step_out | grep -a '^challenge [0-9]*: ' | grep -av ': empty: VERIFIED' | head -n 40 | cut -c1-500 \
    | while IFS= read -r L; do note "verify: $L"; done
  note "verify (exit $STATUS): $LAST"
  [ "$STATUS" = 0 ] || fail "verify exit $STATUS: $LAST"
  STEP="pair stop"              # finish, as on every way out
  RESULT="done: $LAST"
  exit 0
fi

# --- 5. the response's position from the frontend's log, a second anchor, and verify with the proof ----------------
# The frontend sends a request again by itself when its copy gets no answer ("... got no answer, sending again"),
# under a new pair: the answered copy is the last exchange line after the request.
STEP=exchange
END=$((SECONDS + 30))
until LINE=$(tail -c +$((FMARK + 1)) "$FOUT" 2>/dev/null | grep -a 'exchange under pair' | tail -n 1 | tr -d '\r') \
      && [ -n "$LINE" ]; do
  [ "$SECONDS" -lt "$END" ] || fail "no exchange line in $FOUT after the request, in 30 s"
  sleep 1
done
tail -c +$((FMARK + 1)) "$FOUT" | grep -a 'got no answer, sending again' | tr -d '\r' | while IFS= read -r L; do
  note "frontend: $L"
done
note "exchange: $LINE"
read -ra POSITIONS <<< "$(sed -n 's/.*response at \([0-9:][0-9: ]*\) (outbound).*/\1/p' <<< "$LINE")"   # first to last
[ "${#POSITIONS[@]}" -gt 0 ] || fail "no response position in the exchange line"
[ "${#POSITIONS[@]}" -ge "$PACKET" ] || fail "PACKET=$PACKET, but the response has ${#POSITIONS[@]} packet(s):" \
                                              "${POSITIONS[*]}"
POS=${POSITIONS[PACKET - 1]}
[[ "$POS" =~ ^[0-9]+:[0-9]+$ ]] || fail "packet $PACKET's position in the exchange line is no bucket:slot ($POS)"

STEP="second anchor"            # after the answer: the period from the first anchor to this one holds the response
anchor "$STEP"

STEP=verify
PFILE=("$VPROOFS/challenge-1-bucket-${POS%%:*}-slot-${POS#*:}.proof")    # where verify fetches the proofs to
[ "$PROOFS" = 1 ] || PFILE+=("${PFILE[0]%.proof}.before.proof")
for i in "${!PFILE[@]}"; do
  if [ -e "${PFILE[i]}" ]; then PGOT[i]=1; say "${PFILE[i]} is there already: its download is not watched"; fi
done
say "in a CPU job: ${VERIFY[*]} --position $POS ${ZKP[*]}"
note "verify: challenging $POS, packet $PACKET of ${#POSITIONS[@]}, with $PROOFS proof(s)"
TICK=watch_proof
step "$VERIFY_WAIT" "${VERIFY_JOB[@]}" env PYTHONUNBUFFERED=1 "${VERIFY[@]}" --position "$POS" "${ZKP[@]}"
TICK=:
watch_proof
watch_checks                    # the check jobs' ends, without waiting for the next look
[ "$STATUS" != 124 ] || fail "verify did not end in $VERIFY_WAIT s"
CH=$(step_grep '^challenge 1: ' | cut -c1-500) LAST=$(step_last)
[ -z "$CH" ] || note "verify: $CH"
note "verify (exit $STATUS): $LAST"
[ "$STATUS" = 0 ] || fail "verify exit $STATUS: $LAST"
for ((i = 0; i < PROOFS; i++)); do
  [ -n "${PU[i]}" ] || note "$(proof_name "$i") U: no '$ULINE' line in" \
                            "${PLOG[i]:-a proof log (no line of its job in $FOUT)}"
done

# --- 6. the pair stopped (finish, as on every way out) ---------------------------------------------------------------
STEP="pair stop"
RESULT="done: $LAST"
exit 0
