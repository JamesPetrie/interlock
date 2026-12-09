#!/bin/bash
# One exchange with its proof, unattended, from the login node: writes the image's MAC key (tap.sh's MAC_KEY) to
# $IL_KEYS/mac.key when missing (ilstack keygen --mac-key; another key there ends the run), starts the pair with
# the engine on the GPU node (start.sh, ENGINE=remote), makes an anchor (ilstack anchor), waits for compute's start
# line, submits the engine (eng.sbatch) with a short time limit of its own, sends one request, cancels the engine as
# soon as the answer is back, makes a second anchor, challenges a packet of the response (PACKET) in the period
# between the two anchors (verify --position, with the proof: the frontend's prover command submits the proof job; a
# later packet than the first has two, with the packet and before it, one after the other or side by side
# (PROVER_WORKERS), and so are their checks (ZKP_JOBS), in CPU jobs or on the login node (ZKP_CHECK)) and stops the
# pair (stop.sh).
# It detaches itself from the session that starts it (setsid, no terminal) and prints where it writes:
#   $IL_RUN/exchange-<UTC time>.progress   one line per milestone with the UTC time it was seen; the last line
#                                           says done, NO VERDICT when verify's check of the proof gave none
#                                           (nothing charged; the run's exit status is then 75, verify's), or
#                                           which step failed and why ($IL_RUN/exchange.progress points to the
#                                           newest)
#   $IL_RUN/exchange-<UTC time>.log        everything else: each step's output
# verify says nothing between its challenge ("positions:") and its verdict; what it waits for meanwhile is read
# from outside, for each proof: its job's line in the frontend's log (which names the proof's entry), the job's
# state in the queue, the U line of its log, the proof file appearing in verify's proof directory, verify's
# zkp-verify process (whose command line names the proof file), and with ZKP_CHECK=job the state of the check's job
# (named zkp-check-<UTC time>-<pid of its zkp-verify-job.sh>).
# No step is tried twice: one that fails or runs out of time ends the run. Every way out, TERM, INT and HUP
# included (kill the pid the first progress line names, on the host it names), cancels the engine job, each proof
# job (their ids from the frontend's log) and each check job (by name) and stops the pair; a step still running is
# ended with its process group. It cancels no other job: jobs of yours still queued at the end are listed in the
# progress file.
# Settings (environment), besides those start.sh and the job scripts read (IL_*, tap.sh, MAX_NEW_TOKENS,
# PACKET_TOKENS, ZKP_WORK, ...); times are whole numbers:
#   ANCHOR_LOG    required: the anchor log of this board session (one per session, a new one only right after the
#                 board is restarted); never chosen here
#   PROMPT        the request's prompt, a literal \n is a newline (default Hi\nAnswer:)
#   MODEL         the engine's model (default IL_MODEL, site.sh's); TOKENIZER and MODEL_NAME default to it
#   TL, WAIT      start.sh's: the pair's time limit in minutes (default 120, or more as below), seconds to wait for
#                 /health (300)
#   ANCHOR_WAIT   seconds each of the two anchors may take (default 300)
#   COMPUTE_WAIT  seconds after the first anchor for compute's start line, if not there yet (default 120)
#   ENG_TL        the engine job's time limit in minutes (default 10); eng.sbatch's own never applies
#   ENG_WAIT      seconds from the engine's submission to its line with the sampling settings (default 360)
#   REQ_TIMEOUT   seconds the request may take (default 200)
#   PACKET        the packet of the response challenged, counted from one (default 1); taken from the frontend's
#                 exchange line, and the run fails if the response has fewer
#   ZKP_TL        each proof job's time limit in minutes (default 40), passed on to zkp-prove.py
#   ZKP_TIMEOUT   verify's --zkp-timeout: seconds to wait for the proofs, and for each check (default 3600; with
#                 ZKP_CHECK=login 10800; or more as below)
#   VERIFY_WAIT   seconds the verify with the proof may take, proof jobs and checks included (default 5400, or more
#                 as below)
#   PROVER_CMD, PROOF_DIR   fe.sbatch's (default deploy/verinf/zkp-prove.py and $IL_RUN/proofs)
#   PROVER_WORKERS  fe.sbatch's: how many proof jobs the frontend has at once (default 1; 2: both proofs at once)
#   ZKP_CHECK     where a proof is checked: job (default), zkp-verify-job.sh, a CPU job per check (its other
#                 settings, ZKP_VERIFY_*, are its own); login, zkp-verify.py on this node, where the login node's CPU
#                 quota makes a check slow
#   ZKP_VERIFY_TL with ZKP_CHECK=job, each check job's time limit in minutes (default 15)
#   ZKP_JOBS      verify's --zkp-jobs: how many checks run at once (default 1; 2: both proofs checked at once)
# The engine's wait and the request must fit in ENG_TL, the waits after the pair's start in TL, and the proof jobs'
# time limits one after the other in ZKP_TIMEOUT and VERIFY_WAIT, side by side or not; with ZKP_CHECK=job also a
# check job's time limit in ZKP_TIMEOUT and those of all checks after the proofs in VERIFY_WAIT (a job's time in
# the queue is counted nowhere, nor a check on the login node); it refuses otherwise. Of TL, ZKP_TIMEOUT and
# VERIFY_WAIT, one not set is its default or, if that is too short, the least that fits (TL in whole minutes). It
# also refuses while an engine job of yours is queued (compute would reach that one).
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
NO_VERDICT=75                   # ilstack/zkp.py's NO_VERDICT: verify's exit status when a check gave no verdict
STEP=settings RESULT= CUR= TICK=: MARK=0 STATUS= TMPD=
PAIR= FE= CO= FOUT= COUT= CO_UP= ENG= ENG_OFF=
PROOFS=2 PROOF_NEXT=0 SENT= CHECKED=" "    # PROOFS: how many proofs the challenge takes (set with PACKET)
PJOB=() PLOG=() POFF=() PRAN=() PEND=() PU=() PFILE=() PGOT=()           # by proof, from 0: job id, log, ...
CPREFIX= CHECK_PAT=zkp-verify CNAME=() CPID=() CJOB=() CRAN=() CEND=()    # ZKP_CHECK=job: the check jobs, by proof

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
  ENG_OFF=1
  if gone "$ENG"; then note "engine: job $ENG had ended already"; else cancel "$ENG" "engine: job $ENG"; fi
}
cancel_proof() {                # each proof job only while it waits or runs: one that ended needs nothing
  local i
  for i in "${!PJOB[@]}"; do
    if [ -n "${PJOB[i]}" ] && [ -z "${POFF[i]}" ] && ! gone "${PJOB[i]}"; then
      POFF[i]=1; cancel "${PJOB[i]}" "$(proof_name "$i"): job ${PJOB[i]}"
    fi
  done
}
cancel_checks() {               # ZKP_CHECK=job: each check job of this run's while it waits or runs (found by name)
  local id name
  [ -n "$CPREFIX" ] || return 0
  squeue -h -u "$USER" -t PD,CF,R,S -o "%i %j" 2>/dev/null | while read -r id name; do
    case "$name" in "$CPREFIX-"*) cancel "$id" "check: job $id ($name)" ;; esac
  done
}
proof_name() {                  # proof_name I: how the progress lines name proof I (from 0)
  if [ "$PROOFS" = 1 ]; then echo proof; elif [ "$1" = 0 ]; then echo "proof 1 (with the packet)"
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
  if [ "${#PJOB[@]}" -lt "$PROOFS" ]; then     # the proof jobs' lines in the frontend's log, by the entry each names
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
       && line=$(grep -a -m1 'unexplained-information bound' "${PLOG[i]}" 2>/dev/null); then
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
    for s in $(pgrep -g "$CUR" -f "$CHECK_PAT" 2>/dev/null | grep -vx "$CUR"); do # its own command line names
      case "$CHECKED" in *" $s "*) continue ;; esac                                # --zkp-verify too
      line=$(ps -ww -o args= -p "$s" 2>/dev/null) || continue                     # <the command> <proof> <values>
      CHECKED="$CHECKED$s "
      n= k=
      for i in "${!PFILE[@]}"; do
        case "$line" in *" ${PFILE[i]} "*) n=$(proof_name "$i") k=$i ;; esac
      done
      if [ -z "$CPREFIX" ]; then
        note "verify: checking ${n:-a proof not named here} (zkp-verify, pid $s)"
      else
        note "verify: checking ${n:-a proof not named here} (zkp-verify-job.sh, pid $s, job name $CPREFIX-$s)"
        [ -z "$k" ] || CNAME[k]="$CPREFIX-$s" CPID[k]=$s
      fi
    done
  fi
  [ -z "$look" ] || watch_checks
}
watch_checks() {                # ZKP_CHECK=job: each check job's phases once (found by name)
  local i s n
  for i in "${!CNAME[@]}"; do
    [ -z "${CEND[i]}" ] || continue
    n="check of $(proof_name "$i")"
    s=$(squeue -h -u "$USER" -n "${CNAME[i]}" -t PD,CF,R,S -o "%i %T %N" 2>/dev/null) || continue   # no answer
    s=$(head -n 1 <<< "$s")
    if [ -n "$s" ]; then
      if [ -z "${CJOB[i]}" ]; then
        CJOB[i]=${s%% *} s=${s#* }
        [ "${s%% *}" = RUNNING ] || note "verify: $n: job ${CJOB[i]} (${CNAME[i]}) in the queue, ${s%% *}"
      else
        s=${s#* }
      fi
      if [ -z "${CRAN[i]}" ] && [ "${s%% *}" = RUNNING ]; then
        CRAN[i]=1; note "verify: $n: job ${CJOB[i]} (${CNAME[i]}) running on ${s#* }"
      fi
    elif [ -n "${CJOB[i]}" ]; then
      CEND[i]=1
      s=$(sacct -X -n -j "${CJOB[i]}" -o State,Elapsed 2>/dev/null | head -n 1 | tr -s ' ' | sed 's/^ //; s/ $//')
      note "verify: $n: job ${CJOB[i]} ended${s:+: $s}"
    elif ! kill -0 "${CPID[i]}" 2>/dev/null; then
      CEND[i]=1; note "verify: $n: its zkp-verify-job.sh ended, no job of its seen in the queue"
    fi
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
  local mine=" $FE $CO $ENG ${PJOB[*]} " line
  squeue -h -u "$USER" -o "%i %j %T %M %N" 2>/dev/null | while IFS= read -r line; do
    case "$mine" in *" ${line%% *} "*) continue ;; esac
    if [ -n "$CPREFIX" ]; then case "$line" in *" $CPREFIX-"*) continue ;; esac; fi           # a check job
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
MODEL="${MODEL:-$IL_MODEL}"
case "$MODEL" in *,*) fail "MODEL=$MODEL: a comma would split sbatch's --export" ;; esac
export ENGINE=remote MODEL TOKENIZER="${TOKENIZER:-$MODEL}" MODEL_NAME="${MODEL_NAME:-$MODEL}"
export WAIT="${WAIT:-300}" ZKP_TL="${ZKP_TL:-40}"
export PROVER_CMD="${PROVER_CMD:-$IL_STACK/deploy/verinf/zkp-prove.py}" PROOF_DIR="${PROOF_DIR:-$IL_RUN/proofs}"
export PROVER_WORKERS="${PROVER_WORKERS:-1}"
ZKP_JOBS="${ZKP_JOBS:-1}"
ANCHOR_WAIT="${ANCHOR_WAIT:-300}" COMPUTE_WAIT="${COMPUTE_WAIT:-120}"
ENG_TL="${ENG_TL:-10}" ENG_WAIT="${ENG_WAIT:-360}" REQ_TIMEOUT="${REQ_TIMEOUT:-200}"
PACKET="${PACKET:-1}" ZKP_CHECK="${ZKP_CHECK:-job}" CHECK_TL=0
case "$ZKP_CHECK" in
  login) CHECK_CMD="$IL_STACK/deploy/verinf/zkp-verify.py" ZKP_TIMEOUT_LEAST=10800 ;;
  job) CHECK_CMD="$IL_STACK/deploy/verinf/zkp-verify-job.sh" CHECK_PAT='zkp-verify-job\.sh'
       export ZKP_VERIFY_TL="${ZKP_VERIFY_TL:-15}" ZKP_VERIFY_NAME="zkp-check-${STEM##*exchange-}"
       CPREFIX=$ZKP_VERIFY_NAME CHECK_TL=$ZKP_VERIFY_TL ZKP_TIMEOUT_LEAST=3600 ;;
  *) fail "ZKP_CHECK=$ZKP_CHECK: login or job, please" ;;
esac
for v in ${TL:+TL} WAIT ANCHOR_WAIT COMPUTE_WAIT ENG_TL ENG_WAIT REQ_TIMEOUT ZKP_TL ${VERIFY_WAIT:+VERIFY_WAIT} PACKET \
         ${ZKP_TIMEOUT:+ZKP_TIMEOUT} PROVER_WORKERS ZKP_JOBS ${CPREFIX:+ZKP_VERIFY_TL}; do   # those not set: below
  case "${!v}" in ''|*[!0-9]*|0*) fail "$v=${!v}: a whole number above zero, please" ;; esac    # Slurm: 0 is no limit
done
if [ "$PACKET" = 1 ]; then PROOFS=1; else PROOFS=2; fi                  # a later packet: with it, and before it
max() { local m=$1 v; for v; do [ "$v" -le "$m" ] || m=$v; done; echo "$m"; }
# not set: the default or, if that is too short, the least that fits the checks below (TL in whole minutes)
ZKP_TIMEOUT="${ZKP_TIMEOUT:-$(max "$ZKP_TIMEOUT_LEAST" $((PROOFS * ZKP_TL * 60)) $((CHECK_TL * 60)))}"
VERIFY_WAIT="${VERIFY_WAIT:-$(max 5400 $((PROOFS * (ZKP_TL + CHECK_TL) * 60)))}"
W=$((WAIT + 2 * ANCHOR_WAIT + COMPUTE_WAIT + ENG_WAIT + REQ_TIMEOUT + VERIFY_WAIT))
export TL="${TL:-$(max 120 $(((W + 59) / 60)))}"
for v in ZKP_TIMEOUT VERIFY_WAIT; do
  if [ "${!v}" -lt $((PROOFS * ZKP_TL * 60)) ]; then
    fail "$v (${!v} s) is shorter than the time limits of the $PROOFS proof job(s) one after the other ($PROOFS x" \
         "ZKP_TL, $((PROOFS * ZKP_TL)) min)"
  fi
done
if [ "$ZKP_TIMEOUT" -lt $((CHECK_TL * 60)) ]; then           # ZKP_CHECK=job: it bounds each zkp-verify-job.sh too
  fail "ZKP_TIMEOUT ($ZKP_TIMEOUT s) is shorter than a check job's time limit (ZKP_VERIFY_TL, $CHECK_TL min)"
fi
if [ "$VERIFY_WAIT" -lt $((PROOFS * (ZKP_TL + CHECK_TL) * 60)) ]; then
  fail "VERIFY_WAIT ($VERIFY_WAIT s) is shorter than the time limits of the $PROOFS proof job(s) and then of their" \
       "check jobs, one after the other ($PROOFS x (ZKP_TL + ZKP_VERIFY_TL), $((PROOFS * (ZKP_TL + CHECK_TL))) min)"
fi
if [ $((ENG_WAIT + REQ_TIMEOUT)) -gt $((ENG_TL * 60)) ]; then
  fail "ENG_WAIT + REQ_TIMEOUT ($((ENG_WAIT + REQ_TIMEOUT)) s) do not fit in the engine's time limit ENG_TL ($ENG_TL min)"
fi
if [ $((WAIT + 2 * ANCHOR_WAIT + COMPUTE_WAIT + ENG_WAIT + REQ_TIMEOUT + VERIFY_WAIT)) -gt $((TL * 60)) ]; then
  fail "WAIT + 2 * ANCHOR_WAIT + COMPUTE_WAIT + ENG_WAIT + REQ_TIMEOUT + VERIFY_WAIT do not fit in the pair's time limit" \
       "TL ($TL min)"
fi
if Q=$(squeue -h -u "$USER" -n ilstack-eng -o "%i %T %M %N" 2>/dev/null) && [ -n "$Q" ]; then
  fail "an engine job of yours is queued already ($(echo $Q)); compute would reach that one"
fi
TMPD=$(mktemp -d "${TMPDIR:-/tmp}/exchange.XXXXXX") || fail "no temporary directory"
COMMON=(--frontend "http://$TAP_CLIENT_NODE:8000" --keys "$IL_KEYS" --anchor-log "$ANCHOR_LOG" --bucket-ms "$BUCKET_MS"
        --bkt-num "$BKT_NUM" --num-slot "$NUM_SLOT" --device "$DEVICE")
ANCHOR=(ilstack anchor "${COMMON[@]}" --link-mbps 1000)
VERIFY=(ilstack verify "${COMMON[@]}")
VPROOFS="$IL_RUN/vproofs"
ZKP=(--zkp-verify "$CHECK_CMD" --model-hash llama-2-7b-hf --proof-dir "$VPROOFS"
     --zkp-timeout "$ZKP_TIMEOUT" --zkp-jobs "$ZKP_JOBS")
say "settings: MODEL $MODEL, PROMPT $PROMPT, TL $TL min, WAIT $WAIT s, ANCHOR_WAIT $ANCHOR_WAIT s," \
    "COMPUTE_WAIT $COMPUTE_WAIT s, ENG_TL $ENG_TL min, ENG_WAIT $ENG_WAIT s, REQ_TIMEOUT $REQ_TIMEOUT s," \
    "PACKET $PACKET ($PROOFS proof(s)), ZKP_TL $ZKP_TL min, ZKP_TIMEOUT $ZKP_TIMEOUT s, VERIFY_WAIT $VERIFY_WAIT s," \
    "PROVER_WORKERS $PROVER_WORKERS, ZKP_JOBS $ZKP_JOBS, ZKP_CHECK $ZKP_CHECK${CPREFIX:+ (ZKP_VERIFY_TL $CHECK_TL min)};" \
    "MAX_NEW_TOKENS ${MAX_NEW_TOKENS:-} PACKET_TOKENS ${PACKET_TOKENS:-}; ZKP_WORK ${ZKP_WORK:-}"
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
say "submit.sh eng.sbatch"
ENG=$("$IL_STACK/deploy/submit.sh" eng.sbatch --parsable -t "$ENG_TL" --export="ALL,ENGINE=vllm,MODEL=$MODEL"); RC=$?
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

# --- 3. the request; 4. the engine cancelled as soon as the answer is back ------------------------------------------
STEP=request
KEY=$(tr -d '[:space:]' < "$IL_KEYS/api.key" | tr 'A-F' 'a-f')
[ -n "$KEY" ] || fail "$IL_KEYS/api.key is empty or unreadable"
(umask 077; printf 'header = "Authorization: Bearer %s"\n' "$KEY" > "$TMPD/curl.cfg")      # off the command line
KEY=
python -c 'import json, sys; sys.stdout.write(json.dumps({"prompt": sys.argv[1].replace("\\n", "\n")}))' \
  "$PROMPT" > "$TMPD/body.json" || fail "the request's body"
URL="http://$TAP_CLIENT_NODE:8000/v1/completions"
FMARK=$(wc -c < "$FOUT" 2>/dev/null); FMARK=${FMARK:-0}          # the frontend's log from here on is this request's
say "request: POST $URL, prompt $PROMPT"
step $((REQ_TIMEOUT + 10)) curl -sS -m "$REQ_TIMEOUT" -K "$TMPD/curl.cfg" -H "Content-Type: application/json" \
  --data-binary "@$TMPD/body.json" -o "$TMPD/answer.json" -w 'HTTP %{http_code} after %{time_total} s\n' "$URL"
HTTP=$(step_grep '^HTTP ') LAST=$(step_last)
cancel_engine
if [ -f "$TMPD/answer.json" ]; then cat "$TMPD/answer.json"; echo; fi
[ "$STATUS" != 124 ] || fail "no answer in $REQ_TIMEOUT s"
[ "$STATUS" = 0 ] || { E=$(step_grep '^curl: '); fail "curl exit $STATUS: ${E:-$LAST}"; }
case "$HTTP" in "HTTP 200 "*) ;; *) fail "${HTTP:-no HTTP status}: $(head -c 300 "$TMPD/answer.json" 2>/dev/null)" ;; esac
SUM=$(python - "$TMPD/answer.json" <<'EOF'
import json, sys
body = json.load(open(sys.argv[1]))
c = body["choices"][0]
print("finish_reason %s, usage %s" % (c.get("finish_reason"), json.dumps(body.get("usage"))))
EOF
) || fail "$HTTP, but the answer is no completion"
note "answer: $HTTP; $SUM"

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
say "${ANCHOR[*]}"
step "$ANCHOR_WAIT" env PYTHONUNBUFFERED=1 "${ANCHOR[@]}"
[ "$STATUS" != 124 ] || fail "anchor did not end in $ANCHOR_WAIT s"
LAST=$(step_last)
note "second anchor (exit $STATUS): $LAST"
[ "$STATUS" = 0 ] || fail "anchor exit $STATUS: $LAST"

STEP=verify
PFILE=("$VPROOFS/challenge-1-bucket-${POS%%:*}-slot-${POS#*:}.proof")    # where verify fetches the proofs to
[ "$PROOFS" = 1 ] || PFILE+=("${PFILE[0]%.proof}.before.proof")
for i in "${!PFILE[@]}"; do
  if [ -e "${PFILE[i]}" ]; then PGOT[i]=1; say "${PFILE[i]} is there already: its download is not watched"; fi
done
say "${VERIFY[*]} --position $POS ${ZKP[*]}"
note "verify: challenging $POS, packet $PACKET of ${#POSITIONS[@]}, with $PROOFS proof(s)"
TICK=watch_proof
step "$VERIFY_WAIT" env PYTHONUNBUFFERED=1 "${VERIFY[@]}" --position "$POS" "${ZKP[@]}"   # its lines as they come
TICK=:
watch_proof
[ -z "$CPREFIX" ] || watch_checks                    # the check jobs' ends, without waiting for the next look
[ "$STATUS" != 124 ] || fail "verify did not end in $VERIFY_WAIT s"
CH=$(step_grep '^challenge 1: ' | cut -c1-500) LAST=$(step_last)
[ -z "$CH" ] || note "verify: $CH"
note "verify (exit $STATUS): $LAST"
if [ "$STATUS" = "$NO_VERDICT" ]; then RESULT="NO VERDICT at $STEP: verify exit $STATUS: $LAST"; exit "$NO_VERDICT"; fi
[ "$STATUS" = 0 ] || fail "verify exit $STATUS: $LAST"
for ((i = 0; i < PROOFS; i++)); do
  [ -n "${PU[i]}" ] || note "$(proof_name "$i") U: no 'unexplained-information bound' line in" \
                            "${PLOG[i]:-a proof log (no line of its job in $FOUT)}"
done

# --- 6. the pair stopped (finish, as on every way out) ---------------------------------------------------------------
STEP="pair stop"
RESULT="done: $LAST"
exit 0
