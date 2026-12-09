#!/bin/bash
# The rehearsal on CPU only, unattended, from the login node: the first run at a new location and after a new image.
# The load phases and verify run in CPU jobs of their own (cpu-job.sh), the other steps where this runs.
# Writes the image's MAC key (tap.sh's MAC_KEY) to $IL_KEYS/mac.key when missing (ilstack keygen --mac-key; another
# key there ends the run), starts the pair with the mock engine (start.sh, ENGINE=mock), makes an anchor (ilstack
# anchor), reads the frontend's /health, puts the load phases on the pair (load.py), makes a second anchor, reads
# /health again, challenges VERIFY_N positions drawn at random between the two anchors (ilstack verify, no proof: the
# frontend's openings against the board's certificates) and stops the pair (stop.sh).
# The load phases: A, SEQ_N requests one after the other with SEQ_PAUSE seconds after each answer; B, BURST_N
# requests back to back; C, CONC_LOW clients at once for CONC_SECONDS; IDLE seconds without load; D, CONC_HIGH
# clients at once for CONC_SECONDS; IDLE seconds without load.
# It detaches itself from the session that starts it (setsid, no terminal) and prints where it writes:
#   $IL_RUN/rehearse-<UTC time>.progress   one line per milestone with the UTC time it was seen: the pair's jobs,
#                                           each anchor's last line, /health's counters (load.py health), each
#                                           phase's line (load.py: requests, ok, statuses, text mismatches, ok/s,
#                                           latency quantiles; with clients at once their CPU time against the wall
#                                           time), verify's verdict; the last line says done, or what failed
#                                           ($IL_RUN/rehearse.progress points to the newest)
#   $IL_RUN/rehearse-<UTC time>.log        each step's output
#   $IL_RUN/rehearse-<UTC time>.jsonl      one JSON line per request and per /health reading
# It follows the pair through the queue and /health only, never through a job's output or the frontend's log.
# It fails when keygen, start.sh or an anchor fails, a step runs out of time or a job of the pair leaves the queue
# (each ends the run at once), and, after the run's last step, when a request was not answered with 200 and the
# mock's text, a certificate mismatched (/health's certificates_mismatched) or verify did not exit 0. The counters
# of loss and retries are reported, not judged. Every way out, TERM, INT and HUP included (kill the pid the first
# progress line names, on the host it names), stops the pair; a step still running is ended with its process group,
# and its job with it.
# Settings (environment), besides those start.sh and the job scripts read (IL_*, tap.sh); times are whole numbers:
#   ANCHOR_LOG      required: the anchor log of this board session (exchange.sh's: one per session)
#   TL, WAIT        start.sh's: the pair's time limit in minutes (default 40), seconds to wait for /health (180)
#   MAX_NEW_TOKENS, PACKET_TOKENS   the pair's (default 1077 and 359): the mock's answer to load.py's prompt is
#                   1007 tokens, and a smaller MAX_NEW_TOKENS cuts it, a mismatch
#   ANCHOR_WAIT     seconds each anchor may take (default 120)
#   LOAD_WAIT       seconds each load phase may take, its time in the queue included (default 300); its job's time
#                   limit is that in minutes, rounded up
#   LOAD_CORES, LOAD_MEM    each load phase's job: cores, memory as srun's --mem (default 8 and 4G; phase D's
#                   CONC_HIGH clients are processes that mostly wait for their answers)
#   REQ_TIMEOUT     seconds a request may take (default 60)
#   SEQ_N, SEQ_PAUSE, BURST_N, CONC_LOW, CONC_HIGH, CONC_SECONDS, IDLE   the phases' (default 10, 2, 300, 8, 32, 5, 12)
#   VERIFY_N        the positions verify challenges (default 8; 0: no verify)
#   VERIFY_WAIT     seconds verify may take, its time in the queue included (default 300); its job's time limit is
#                   that in minutes, rounded up
#   VERIFY_CORES, VERIFY_MEM    verify's job: cores, memory (default 2 and 4G)
#   CPU_JOB_PARTITION, CPU_JOB_NODE   cpu-job.sh's, for these jobs (default the site's IL_CPU_PARTITION, any node)
# The waits must fit in TL; it refuses otherwise.
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"

# --- the start: detach, and say where the progress goes --------------------------------------------------------
if [ -z "${REHEARSE_STEM:-}" ]; then
  if [ -z "${ANCHOR_LOG:-}" ]; then
    echo "rehearse.sh: set ANCHOR_LOG to the anchor log of this board session (one per session; a new one only" \
         "right after the board is restarted)" >&2
    exit 1
  fi
  . "$IL_STACK/deploy/dirs.sh" || exit 1
  command -v setsid > /dev/null || { echo "rehearse.sh: setsid is missing" >&2; exit 1; }
  mkdir -p "$IL_RUN" || exit 1
  STEM="$IL_RUN/rehearse-$(date -u +%Y%m%dT%H%M%SZ)"
  if [ -e "$STEM.progress" ]; then echo "rehearse.sh: $STEM.progress exists already" >&2; exit 1; fi
  : > "$STEM.progress" || exit 1
  ln -sfn "${STEM##*/}.progress" "$IL_RUN/rehearse.progress"
  REHEARSE_STEM="$STEM" setsid bash "$SELF" > "$STEM.log" 2>&1 < /dev/null &
  sleep 3
  echo "rehearse.sh: progress in $STEM.progress ($IL_RUN/rehearse.progress), the rest in $STEM.log"
  cat "$STEM.progress"
  exit 0
fi

# --- the run, detached -------------------------------------------------------------------------------------------
STEM="$REHEARSE_STEM"; unset REHEARSE_STEM
export USER="${USER:-$(id -un)}"
PROG="$STEM.progress" LOG="$STEM.log" JSONL="$STEM.jsonl"
set -m                          # each step in a process group of its own, so that ending it ends all of it
STEP=settings RESULT= CUR= TICK=: MARK=0 STATUS= PAIR= FE= CO= NEXT=0 BAD=()

note() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >> "$PROG"; }          # a progress line
say() { printf '%s rehearse.sh: %s\n' "$(date -u +%FT%TZ)" "$*"; }           # a log line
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
run() {                         # run SECONDS WHAT CMD...: a step that ends the run when it fails; LAST its last line
  local t=$1 what=$2; shift 2
  step "$t" "$@"
  [ "$STATUS" != 124 ] || fail "$what did not end in $t s"
  LAST=$(step_last)
  [ "$STATUS" = 0 ] || fail "$what exit $STATUS: $LAST"
}
judged() {                      # judged SECONDS CMD...: a step whose failure is noted and judged at the end
  say "${*:2}"
  step "$@"
  [ "$STATUS" != 124 ] || fail "out of time ($1 s)"
  LAST=$(step_last)
  case "$LAST" in "$STEP"*) ;; *) LAST="$STEP: $LAST" ;; esac
  [ "$STATUS" = 0 ] || LAST="$LAST (exit $STATUS)"
  note "$LAST"
  [ "$STATUS" = 0 ] || BAD+=("$LAST")
}

inq() {                         # inq ID STATES FORMAT: the job's squeue line while in one of STATES, else nothing
  local q                       # (also once Slurm forgot it: squeue -j with one id then fails, "Invalid job id");
  if q=$(squeue -h -j "$1" -t "$2" -o "$3" 2>&1); then printf '%s' "$q"            # status 1: squeue gave no answer
  else case "$q" in *"Invalid job id"*) return 0 ;; *) return 1 ;; esac; fi
}
gone() { local q; q=$(inq "$1" PD,CF,R,S %i) && [ -z "$q" ]; }        # squeue answers: job $1 neither waits nor runs
watch_pair() {                  # start.sh's line with the job ids, once
  local line
  [ -z "$PAIR" ] || return 0
  line=$(step_grep '^frontend job [0-9]* on ') || return 0
  FE=$(sed -n 's/^frontend job \([0-9]*\) on .*/\1/p' <<< "$line")
  CO=$(sed -n 's/.*, compute job \([0-9]*\) on .*/\1/p' <<< "$line")
  PAIR=1
  note "pair: $line"
}
watch_jobs() {                  # every 10 s: both jobs of the pair still in the queue
  [ "$SECONDS" -ge "$NEXT" ] || return 0
  NEXT=$((SECONDS + 10))
  if gone "$FE"; then fail "the frontend's job $FE left the queue"; fi
  if gone "$CO"; then fail "compute's job $CO left the queue"; fi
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
finish() {                      # every way out
  local rc=$?
  trap '' TERM INT HUP
  [ -n "$RESULT" ] || RESULT="FAILED at $STEP: exit status $rc"
  say "ending: $RESULT"
  if [ -n "$CUR" ]; then stop_step; fi
  if [ "$STEP" = "pair start" ]; then watch_pair; fi       # the ids, should start.sh have printed them just now
  if [ -n "$PAIR" ]; then stop_pair; fi
  note "$RESULT"
}
trap 'RESULT="FAILED at $STEP: stopped by TERM"; exit 143' TERM
trap 'RESULT="FAILED at $STEP: stopped by INT"; exit 130' INT
trap 'RESULT="FAILED at $STEP: stopped by HUP"; exit 129' HUP
trap finish EXIT
note "start: rehearse.sh pid $$ on $(hostname -s) (kill $$ there ends the run); anchor log $ANCHOR_LOG; log $LOG"

# --- settings ------------------------------------------------------------------------------------------------------
. "$IL_STACK/deploy/dirs.sh" || fail "dirs.sh"
. "$IL_STACK/deploy/tap.sh"
case "$ANCHOR_LOG" in /*) ;; *) ANCHOR_LOG="$PWD/$ANCHOR_LOG" ;; esac
[ -d "$(dirname "$ANCHOR_LOG")" ] || fail "ANCHOR_LOG=$ANCHOR_LOG: its directory is not there"
export ENGINE=mock TOKENIZER=mock MODEL_NAME=mock
export TL="${TL:-40}" WAIT="${WAIT:-180}" MAX_NEW_TOKENS="${MAX_NEW_TOKENS:-1077}" PACKET_TOKENS="${PACKET_TOKENS:-359}"
ANCHOR_WAIT="${ANCHOR_WAIT:-120}" LOAD_WAIT="${LOAD_WAIT:-300}" REQ_TIMEOUT="${REQ_TIMEOUT:-60}"
SEQ_N="${SEQ_N:-10}" SEQ_PAUSE="${SEQ_PAUSE:-2}" BURST_N="${BURST_N:-300}" CONC_LOW="${CONC_LOW:-8}"
CONC_HIGH="${CONC_HIGH:-32}" CONC_SECONDS="${CONC_SECONDS:-5}" IDLE="${IDLE:-12}"
VERIFY_N="${VERIFY_N:-8}" VERIFY_WAIT="${VERIFY_WAIT:-300}"
LOAD_CORES="${LOAD_CORES:-8}" LOAD_MEM="${LOAD_MEM:-4G}"
VERIFY_CORES="${VERIFY_CORES:-2}" VERIFY_MEM="${VERIFY_MEM:-4G}"
for v in TL WAIT ANCHOR_WAIT LOAD_WAIT REQ_TIMEOUT SEQ_N BURST_N CONC_LOW CONC_HIGH CONC_SECONDS VERIFY_WAIT \
         LOAD_CORES VERIFY_CORES; do
  case "${!v}" in ''|*[!0-9]*|0*) fail "$v=${!v}: a whole number above zero, please" ;; esac    # Slurm: 0 is no limit
done
for v in SEQ_PAUSE IDLE VERIFY_N; do
  case "${!v}" in 0) ;; ''|*[!0-9]*|0*) fail "$v=${!v}: a whole number, please" ;; esac
done
for v in LOAD_MEM VERIFY_MEM; do
  case "${!v%[KMGT]}" in ''|*[!0-9]*|0*) fail "$v=${!v}: as srun's --mem, please (e.g. 4096 or 4G)" ;; esac
done
if [ $((WAIT + 2 * ANCHOR_WAIT + 4 * LOAD_WAIT + 2 * IDLE + VERIFY_WAIT + 120)) -gt $((TL * 60)) ]; then
  fail "WAIT + 2 * ANCHOR_WAIT + 4 * LOAD_WAIT + 2 * IDLE + VERIFY_WAIT and two minutes for the rest do not fit in" \
       "the pair's time limit TL ($TL min)"
fi
COMMON=(--frontend "http://$TAP_CLIENT_NODE:8000" --keys "$IL_KEYS" --anchor-log "$ANCHOR_LOG" --bucket-ms "$BUCKET_MS"
        --bkt-num "$BKT_NUM" --num-slot "$NUM_SLOT" --device "$DEVICE")
ANCHOR=(env PYTHONUNBUFFERED=1 ilstack anchor "${COMMON[@]}" --link-mbps 1000)
LOAD=(python "$IL_STACK/deploy/load.py" --keys "$IL_KEYS" --timeout "$REQ_TIMEOUT" --out "$JSONL")
LOAD_JOB=(env CPU_JOB_NAME=rehearse-load CPU_JOB_CORES="$LOAD_CORES" CPU_JOB_MEM="$LOAD_MEM"         # in a CPU job
          CPU_JOB_TL=$(((LOAD_WAIT + 59) / 60)) bash "$IL_STACK/deploy/cpu-job.sh" "${LOAD[@]}")
VERIFY_JOB=(env CPU_JOB_NAME=rehearse-verify CPU_JOB_CORES="$VERIFY_CORES" CPU_JOB_MEM="$VERIFY_MEM"
            CPU_JOB_TL=$(((VERIFY_WAIT + 59) / 60)) bash "$IL_STACK/deploy/cpu-job.sh")
say "settings: TL $TL min, WAIT $WAIT s, MAX_NEW_TOKENS $MAX_NEW_TOKENS, PACKET_TOKENS $PACKET_TOKENS," \
    "ANCHOR_WAIT $ANCHOR_WAIT s, LOAD_WAIT $LOAD_WAIT s, REQ_TIMEOUT $REQ_TIMEOUT s; phases A $SEQ_N x $SEQ_PAUSE s," \
    "B $BURST_N, C $CONC_LOW x $CONC_SECONDS s, D $CONC_HIGH x $CONC_SECONDS s, IDLE $IDLE s; VERIFY_N $VERIFY_N;" \
    "the load's jobs $LOAD_CORES cores $LOAD_MEM, verify's $VERIFY_CORES cores $VERIFY_MEM"

# --- the key, the pair, the first anchor ---------------------------------------------------------------------------
STEP="mac key"                  # before any job: the anchors and verify read it
say "ilstack keygen --mac-key \$MAC_KEY $IL_KEYS"
run 60 keygen ilstack keygen --mac-key "$MAC_KEY" "$IL_KEYS"
note "mac key: $LAST"

STEP="pair start"
say "start.sh (ENGINE=mock)"
TICK=watch_pair
run $((2 * WAIT + 120)) start.sh bash "$IL_STACK/deploy/start.sh"
watch_pair
[ -n "$FE" ] && [ -n "$CO" ] || fail "no job ids in start.sh's output"
note "pair up: $(step_grep '^frontend up after')"
TICK=watch_jobs

STEP="first anchor"
say "${ANCHOR[*]}"
run "$ANCHOR_WAIT" anchor "${ANCHOR[@]}"
note "first anchor: $LAST"

# --- the load ------------------------------------------------------------------------------------------------------
STEP="health before"; judged $((REQ_TIMEOUT + 10)) "${LOAD[@]}" health before
STEP="phase A"; judged "$LOAD_WAIT" "${LOAD_JOB[@]}" seq A "$SEQ_N" "$SEQ_PAUSE"
STEP="phase B"; judged "$LOAD_WAIT" "${LOAD_JOB[@]}" seq B "$BURST_N" 0
STEP="phase C"; judged "$LOAD_WAIT" "${LOAD_JOB[@]}" conc C "$CONC_LOW" "$CONC_SECONDS"
STEP="idle after C"; step $((IDLE + 10)) sleep "$IDLE"
STEP="phase D"; judged "$LOAD_WAIT" "${LOAD_JOB[@]}" conc D "$CONC_HIGH" "$CONC_SECONDS"
STEP="idle after D"; step $((IDLE + 10)) sleep "$IDLE"

# --- the second anchor, /health, verify ----------------------------------------------------------------------------
STEP="second anchor"
say "${ANCHOR[*]}"
run "$ANCHOR_WAIT" anchor "${ANCHOR[@]}"
note "second anchor: $LAST"
STEP="health after"; judged $((REQ_TIMEOUT + 10)) "${LOAD[@]}" health after
if [ "$VERIFY_N" != 0 ]; then            # positions at random: nearly all empty slots, a few of them filled
  STEP=verify
  judged "$VERIFY_WAIT" "${VERIFY_JOB[@]}" env PYTHONUNBUFFERED=1 ilstack verify "${COMMON[@]}" -n "$VERIFY_N"
  R=$(step_grep '^range: ') && note "verify: $R"
fi

STEP=end
if [ "${#BAD[@]}" -gt 0 ]; then
  RESULT="FAILED: $(printf '%s; ' "${BAD[@]}")"; RESULT=${RESULT%; }
  exit 1
fi
RESULT="done: every request answered with the mock's text, no certificate mismatched$([ "$VERIFY_N" = 0 ] \
  || echo ", verify exit 0")"
