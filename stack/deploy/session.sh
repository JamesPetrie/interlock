#!/bin/bash
# A loaded session through the board, unattended, from the login node: the engine (vLLM on the GPU node, or the
# mock engine in a CPU job for a rehearsal) remote from the pair at the board, chat sessions replayed from a request
# list as load, anchors around the loaded period, challenges drawn at random over it without proofs, and the entries
# of the challenged response packets for the U-only job (verinf/zkp-positions.py), with a format check of them.
# One board session: restart the board first (board/program.sh --restart, then board/check.sh) and give this run
# that session's new anchor log.
# Steps, in order (the load phases, verify, the export and the check each in a CPU job of its own, cpu-job.sh; the
# others where this runs):
#   1. the keys: api.key and engine.key when missing (kept when there), the image's MAC key ($IL_KEYS/mac.key,
#      ilstack keygen --mac-key; another key there ends the run)
#   2. the engine: eng.sbatch on ENG_NODE (submit.sh), listening at ENG_NODE:ENGINE_PORT; up once that port takes a
#      connection from here (the engine listens once its model is loaded): never its output
#   3. the pair: start.sh, ENGINE=remote, compute and the frontend with MODEL's tokenizer files, the request timeouts
#      raised for a loaded engine (FE_TIMEOUT, ENGINE_TIMEOUT)
#   4. the first anchor, before any request: a stream's first anchor fails its start check when a certificate before
#      it holds traffic; 5. warm-up: load.py sessions, WARM_SESSIONS sessions at once for WARM_SECONDS, from the
#      list's start; 6. the second anchor; 7. the load: SESSIONS sessions at once for LOAD_SECONDS, from where the
#      warm-up stopped, /health read every HEALTH_EVERY seconds meanwhile; 8. the third anchor: the loaded period lies
#      between the second and the third; then the engine is cancelled
#   9. verify: VERIFY_N positions drawn at random over that period (the anchor log's last two anchors), opened (no
#      proof); its output in $STEM.verify.txt
#   10. the pair stopped (stop.sh), then 11. export-challenged.py: the entries of every challenged response packet
#      from the stopped frontend's log, in $STEM.entries/ (entries.txt lists them); 12. the format check:
#      zkp-positions.py --dry-run with ZKP_DRIVER=maverick on those entries, its inputs in $STEM.ucheck/ (nothing
#      submitted). EXPORT=0 leaves the pair running after verify (for a proof through its frontend) and skips 10-12.
# It detaches itself (setsid, no terminal) and prints where it writes:
#   $IL_RUN/session-<UTC time>.progress   one line per milestone: settings, jobs, engine up, each phase's and anchor's
#                                          line, /health's counters, verify's verdict and its count of opened
#                                          packets, the export's and the check's lines; the last says done, or what
#                                          failed ($IL_RUN/session.progress points to the newest)
#   $IL_RUN/session-<UTC time>.log        each step's output
#   $IL_RUN/session-<UTC time>.jsonl      one JSON line per request (the load's jobs write it: not read while
#                                          they run)
#   $IL_RUN/session-<UTC time>.health.jsonl   /health's readings
# It follows the jobs through the queue, /health and the engine's port only, never through a job's output or the
# frontend's log while the frontend runs. Every way out, TERM, INT and HUP included (kill the pid the first progress
# line names, on the host it names), ends the step running, cancels the engine and stops the pair (EXPORT=0: on a
# failure only).
# Settings (environment), besides those start.sh and the job scripts read (IL_*, tap.sh); times are whole seconds:
#   ANCHOR_LOG      required: the anchor log of this board session; named board-<YYYYMMDDTHHMM>Z.jsonl after the
#                   image's PASS time, the run refuses to start when its load would end past BOARD_MINUTES (default
#                   230) after that time (the image stops about 4 h after programming)
#   LIST            required: the chat replay (gen_wildchat.py's list: token ids, on the cluster only); --set chat
#   MODEL           required: ENGINE=vllm the model's directory; ENGINE=mock the tokenizer files the mock answers in.
#                   Compute's MODEL and the frontend's TOKENIZER either way; MODEL_NAME (default its last part)
#   ENGINE          vllm (default) or mock (the mock engine with --mock-tokenizer MODEL and --mock-delay MOCK_DELAY,
#                   default 20: seconds a packet, about vLLM's pace at 256 requests at once; MOCK_SPREAD=1 adds
#                   --mock-spread: answers of one, two and three packets, about 65/28/7 in a hundred)
#   ENG_NODE        the engine's node (default the site's IL_GPU_NODE); ENGINE_PORT (default 8100): it listens at
#                   ENG_NODE:ENGINE_PORT, compute's ENGINE_AT (the site's is not used)
#   TP, GPU_MEM, ENGINE_ARGS   eng.sbatch's (defaults 4, vllm: vLLM's own share, and "max_model_len=8192
#                   language_model_only=true max_num_seqs=512 max_num_batched_tokens=8192"); vllm only
#   ENG_GPUS, ENG_CORES, ENG_MEM   the engine job's (defaults vllm: TP, 32, 512G; mock: 0, 4, 8G)
#   ENG_WAIT        seconds from the engine's submission to its port open (default vllm 900, mock 300)
#   MAX_NEW_TOKENS, PACKET_TOKENS, TOTAL_TOKENS   the deployment's response limit and packet (default 1077 and 359);
#                   a turn whose request with MAX_NEW_TOKENS passes TOTAL_TOKENS (default 4096) ends its session
#   FE_TIMEOUT, ENGINE_TIMEOUT   the frontend's --timeout and compute's --engine-timeout (default 600 and 600)
#   REQ_TIMEOUT     seconds a request may take at the client (default 900)
#   WARM_SESSIONS, WARM_SECONDS, SESSIONS, LOAD_SECONDS   the phases (default 16, 300, 256, 7200)
#   PASSES          load.py's --passes (default 1: the load ends when the list is used up, and says so)
#   HEALTH_EVERY    seconds between /health readings during the load (default 300)
#   LOAD_CORES, LOAD_MEM   the load's jobs (default 4 and 8G)
#   VERIFY_N        positions drawn (default 250000); VERIFY_WAIT, seconds verify may take (default 3600);
#                   VERIFY_CORES, VERIFY_MEM (default 2 and 8G)
#   EXPORT          1 (default) or 0, as above; UCHECK 1 (default) or 0: the format check
#   ANCHOR_WAIT, WAIT   seconds an anchor may take (default 120), start.sh's wait for /health (default 180)
#   CPU_JOB_PARTITION, CPU_JOB_NODE   cpu-job.sh's, for the CPU jobs (default the site's IL_CPU_PARTITION, any node)
# The pair's and the engine's time limits are worked out from these.
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
SELF="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/$(basename "${BASH_SOURCE[0]}")"

# --- the start: detach, and say where the progress goes --------------------------------------------------------
if [ -z "${SESSION_STEM:-}" ]; then
  for v in ANCHOR_LOG LIST MODEL; do
    if [ -z "${!v:-}" ]; then echo "session.sh: set $v (see the header)" >&2; exit 1; fi
  done
  . "$IL_STACK/deploy/dirs.sh" || exit 1
  command -v setsid > /dev/null || { echo "session.sh: setsid is missing" >&2; exit 1; }
  mkdir -p "$IL_RUN" || exit 1
  STEM="$IL_RUN/session-$(date -u +%Y%m%dT%H%M%SZ)"
  if [ -e "$STEM.progress" ]; then echo "session.sh: $STEM.progress exists already" >&2; exit 1; fi
  : > "$STEM.progress" || exit 1
  ln -sfn "${STEM##*/}.progress" "$IL_RUN/session.progress"
  SESSION_STEM="$STEM" setsid bash "$SELF" > "$STEM.log" 2>&1 < /dev/null &
  sleep 3
  echo "session.sh: progress in $STEM.progress ($IL_RUN/session.progress), the rest in $STEM.log"
  cat "$STEM.progress"
  exit 0
fi

# --- the run, detached -------------------------------------------------------------------------------------------
STEM="$SESSION_STEM"; unset SESSION_STEM
export USER="${USER:-$(id -un)}"
PROG="$STEM.progress" LOG="$STEM.log" JSONL="$STEM.jsonl" HJSONL="$STEM.health.jsonl"
set -m                          # each step in a process group of its own, so that ending it ends all of it
STEP=settings RESULT= CUR= TICK=: MARK=0 STATUS= PAIR= FE= CO= ENG= NEXT=0 HNEXT=0 HN=0 BAD=() STOPPED=

note() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >> "$PROG"; }          # a progress line
say() { printf '%s session.sh: %s\n' "$(date -u +%FT%TZ)" "$*"; }           # a log line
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
  local t=$1 what=$2; shift 2   # (its command line is not logged here: the key's holds the key)
  step "$t" "$@"
  [ "$STATUS" != 124 ] || fail "$what did not end in $t s"
  LAST=$(step_last)
  [ "$STATUS" = 0 ] || fail "$what exit $STATUS: $LAST"
}
judged() {                      # judged SECONDS GREP CMD...: a step whose failure is noted and judged at the end; its
  local t=$1 pat=$2 line; shift 2           # line: the first matching GREP, else its last
  say "${*}"
  step "$t" "$@"
  [ "$STATUS" != 124 ] || fail "out of time ($t s)"
  line=$(step_grep "$pat" | cut -c1-1500); LAST=${line:-$(step_last)}
  [ "$STATUS" = 0 ] || LAST="$LAST (exit $STATUS)"
  note "$STEP: $LAST"
  [ "$STATUS" = 0 ] || BAD+=("$STEP: $LAST")
}

inq() {                         # inq ID STATES FORMAT: the job's squeue line while in one of STATES, else nothing
  local q
  if q=$(squeue -h -j "$1" -t "$2" -o "$3" 2>&1); then printf '%s' "$q"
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
watch_jobs() {                  # every 10 s: the pair, and the engine while it is wanted, still in the queue
  [ "$SECONDS" -ge "$NEXT" ] || return 0
  NEXT=$((SECONDS + 10))
  if gone "$FE"; then fail "the frontend's job $FE left the queue"; fi
  if gone "$CO"; then fail "compute's job $CO left the queue"; fi
  if [ -n "$ENG" ] && gone "$ENG"; then fail "the engine's job $ENG left the queue"; fi
}
# The frontend's memory, read inside its job (an overlapping step on its node): each process of the frontend (VmRSS
# and VmHWM, kB), the job's cgroup (memory.current, .peak, .max: bytes; page cache included) and the node's memory.
# "ilstack[ ]frontend" so that the step's own command line does not match.
FE_MEM='for p in $(pgrep -u "$(id -u)" -f "ilstack[ ]frontend"); do printf "pid %s rss_kb %s hwm_kb %s; " "$p" \
  "$(awk "/^VmRSS/{print \$2}" /proc/$p/status)" "$(awk "/^VmHWM/{print \$2}" /proc/$p/status)"; done
c=$(sed -n "s/^0:://p" /proc/self/cgroup); j=/sys/fs/cgroup${c%%/step_*}
printf "job cgroup current %s peak %s max %s; node MemTotal_kb %s MemAvailable_kb %s\n" "$(cat $j/memory.current 2>/dev/null)" \
  "$(cat $j/memory.peak 2>/dev/null)" "$(cat $j/memory.max 2>/dev/null)" "$(awk "/^MemTotal/{print \$2}" /proc/meminfo)" \
  "$(awk "/^MemAvailable/{print \$2}" /proc/meminfo)"'
health() {                      # health LABEL: /health's counters, a progress line, the frontend's memory on it
  local h m
  h=$(timeout 30 python "$IL_STACK/deploy/load.py" --timeout 20 --out "$HJSONL" health "$1" 2>&1 >/dev/null | tail -n 1)
  [ -z "$FE" ] || m=$(timeout 30 srun --jobid="$FE" --overlap -N 1 -n 1 bash -c "$FE_MEM" 2>&1 < /dev/null | tail -n 1)
  note "${h:-health $1: no line}${FE:+; frontend memory: ${m:-no reading}}"
}
watch_load() {                  # during the load: the jobs, and /health every HEALTH_EVERY s
  watch_jobs
  [ "$SECONDS" -ge "$HNEXT" ] || return 0
  HNEXT=$((SECONDS + HEALTH_EVERY)); HN=$((HN + 1))
  health "load-$HN"
}
cancel_engine() {
  [ -n "$ENG" ] || return 0
  scancel "$ENG"; note "engine: job $ENG cancelled (scancel exit $?)"; ENG=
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
    return 1
  fi
  note "pair stopped: $what"
  STOPPED=1
}
finish() {                      # every way out
  local rc=$?
  trap '' TERM INT HUP
  [ -n "$RESULT" ] || RESULT="FAILED at $STEP: exit status $rc"
  say "ending: $RESULT"
  if [ -n "$CUR" ]; then stop_step; fi
  cancel_engine
  if [ "$STEP" = "pair start" ]; then watch_pair; fi       # the ids, should start.sh have printed them just now
  if [ -n "$PAIR" ] && [ -z "$STOPPED" ] && { [ "$EXPORT" != 0 ] || [ "$rc" != 0 ]; }; then stop_pair; fi
  note "$RESULT"
}
trap 'RESULT="FAILED at $STEP: stopped by TERM"; exit 143' TERM
trap 'RESULT="FAILED at $STEP: stopped by INT"; exit 130' INT
trap 'RESULT="FAILED at $STEP: stopped by HUP"; exit 129' HUP
trap finish EXIT
note "start: session.sh pid $$ on $(hostname -s) (kill $$ there ends the run); anchor log $ANCHOR_LOG; log $LOG"

# --- settings ------------------------------------------------------------------------------------------------------
. "$IL_STACK/deploy/dirs.sh" || fail "dirs.sh"
. "$IL_STACK/deploy/tap.sh"
case "$ANCHOR_LOG" in /*) ;; *) ANCHOR_LOG="$PWD/$ANCHOR_LOG" ;; esac
[ -d "$(dirname "$ANCHOR_LOG")" ] || fail "ANCHOR_LOG=$ANCHOR_LOG: its directory is not there"
[ -r "$LIST" ] || fail "LIST=$LIST: not readable here"
ENG_ENGINE="${ENGINE:-vllm}"
case "$ENG_ENGINE" in
  vllm) TP="${TP:-4}" GPU_MEM="${GPU_MEM:-vllm}"
        ENGINE_ARGS="${ENGINE_ARGS-max_model_len=8192 language_model_only=true max_num_seqs=512 max_num_batched_tokens=8192}"
        ENG_GPUS="${ENG_GPUS:-$TP}" ENG_CORES="${ENG_CORES:-32}" ENG_MEM="${ENG_MEM:-512G}" ENG_WAIT="${ENG_WAIT:-900}"
        ENG_EXTRA= ;;
  mock) MOCK_DELAY="${MOCK_DELAY:-20}" TP=1 GPU_MEM=vllm ENGINE_ARGS=
        ENG_GPUS="${ENG_GPUS:-0}" ENG_CORES="${ENG_CORES:-4}" ENG_MEM="${ENG_MEM:-8G}" ENG_WAIT="${ENG_WAIT:-300}"
        ENG_EXTRA="--mock-tokenizer $MODEL --mock-delay $MOCK_DELAY$([ "${MOCK_SPREAD:-0}" = 1 ] && echo " --mock-spread")" ;;
  *) fail "ENGINE=$ENG_ENGINE: vllm, or mock for a rehearsal, please" ;;
esac
ENG_NODE="${ENG_NODE:-${IL_GPU_NODE:-}}"
[ -n "$ENG_NODE" ] || fail "no ENG_NODE and no IL_GPU_NODE (the site's): the engine's node"
ENGINE_PORT="${ENGINE_PORT:-8100}"
export ENGINE_AT="$ENG_NODE:$ENGINE_PORT"
MAX_NEW_TOKENS="${MAX_NEW_TOKENS:-1077}" PACKET_TOKENS="${PACKET_TOKENS:-359}" TOTAL_TOKENS="${TOTAL_TOKENS:-4096}"
FE_TIMEOUT="${FE_TIMEOUT:-600}" ENGINE_TIMEOUT="${ENGINE_TIMEOUT:-600}" REQ_TIMEOUT="${REQ_TIMEOUT:-900}"
WARM_SESSIONS="${WARM_SESSIONS:-16}" WARM_SECONDS="${WARM_SECONDS:-300}" SESSIONS="${SESSIONS:-256}"
LOAD_SECONDS="${LOAD_SECONDS:-7200}" PASSES="${PASSES:-1}" HEALTH_EVERY="${HEALTH_EVERY:-300}"
LOAD_CORES="${LOAD_CORES:-4}" LOAD_MEM="${LOAD_MEM:-8G}"
VERIFY_N="${VERIFY_N:-250000}" VERIFY_WAIT="${VERIFY_WAIT:-3600}" VERIFY_CORES="${VERIFY_CORES:-2}"
VERIFY_MEM="${VERIFY_MEM:-8G}" EXPORT="${EXPORT:-1}" UCHECK="${UCHECK:-1}"
ANCHOR_WAIT="${ANCHOR_WAIT:-120}" WAIT="${WAIT:-180}" BOARD_MINUTES="${BOARD_MINUTES:-230}"
for v in ENG_CORES ENG_WAIT ENGINE_PORT MAX_NEW_TOKENS PACKET_TOKENS TOTAL_TOKENS FE_TIMEOUT ENGINE_TIMEOUT \
         REQ_TIMEOUT WARM_SESSIONS WARM_SECONDS SESSIONS LOAD_SECONDS PASSES HEALTH_EVERY LOAD_CORES VERIFY_N \
         VERIFY_WAIT VERIFY_CORES ANCHOR_WAIT WAIT BOARD_MINUTES; do
  case "${!v}" in ''|*[!0-9]*|0*) fail "$v=${!v}: a whole number above zero, please" ;; esac
done
case "$ENG_GPUS" in 0) ;; ''|*[!0-9]*|0*) fail "ENG_GPUS=$ENG_GPUS: a whole number, please" ;; esac
for v in EXPORT UCHECK; do case "${!v}" in 0|1) ;; *) fail "$v=${!v}: 1 or 0, please" ;; esac; done
for v in LOAD_MEM VERIFY_MEM ENG_MEM; do
  case "${!v%[KMGT]}" in ''|*[!0-9]*|0*) fail "$v=${!v}: as srun's --mem, please (e.g. 4096 or 4G)" ;; esac
done
[ $((MAX_NEW_TOKENS % PACKET_TOKENS)) = 0 ] || fail "MAX_NEW_TOKENS $MAX_NEW_TOKENS: a whole number of packets of $PACKET_TOKENS"
LOADED=$((ENG_WAIT + WAIT + 3 * ANCHOR_WAIT + WARM_SECONDS + LOAD_SECONDS + 2 * REQ_TIMEOUT + 300))  # to the 3rd anchor
TL=$(((LOADED + VERIFY_WAIT + 900) / 60))           # the pair: to verify's end and the stop, with room
ENG_TL=$(((LOADED + 600) / 60))
MARGIN=
PASSED=$(basename "$ANCHOR_LOG" | sed -n 's/^board-\([0-9]\{8\}\)T\([0-9]\{2\}\)\([0-9]\{2\}\)Z\.jsonl$/\1 \2:\3/p')
if [ -n "$PASSED" ]; then       # the image's PASS time: the load must end inside the board's lifetime
  PASSED=$(date -u -d "$PASSED" +%s) || fail "ANCHOR_LOG=$ANCHOR_LOG: no time in its name"
  MARGIN=$(((PASSED + BOARD_MINUTES * 60 - $(date +%s) - LOADED) / 60))
  [ "$MARGIN" -ge 0 ] || fail "the third anchor would come $((-MARGIN)) min past the board's $BOARD_MINUTES min" \
    "after its PASS time (from the anchor log's name); a shorter LOAD_SECONDS, or a restart"
fi
unset EXTRA                     # the engine's flags go to its job alone
export ENGINE=remote MODEL TOKENIZER="$MODEL" MODEL_NAME="${MODEL_NAME:-$(basename "$MODEL")}" TL WAIT
export MAX_NEW_TOKENS PACKET_TOKENS
export FE_EXTRA="${FE_EXTRA:+$FE_EXTRA }--timeout $FE_TIMEOUT" CO_EXTRA="${CO_EXTRA:+$CO_EXTRA }--engine-timeout $ENGINE_TIMEOUT"
export VLLM_LOG_STATS_INTERVAL="${VLLM_LOG_STATS_INTERVAL:-5}" HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
COMMON=(--frontend "http://$TAP_CLIENT_NODE:8000" --keys "$IL_KEYS" --anchor-log "$ANCHOR_LOG" --bucket-ms "$BUCKET_MS"
        --bkt-num "$BKT_NUM" --num-slot "$NUM_SLOT" --device "$DEVICE")
ANCHOR=(env PYTHONUNBUFFERED=1 ilstack anchor "${COMMON[@]}" --link-mbps 1000)
SESS=(--set chat --response-tokens "$MAX_NEW_TOKENS" --total-tokens "$TOTAL_TOKENS" --packet-tokens "$PACKET_TOKENS"
      --passes "$PASSES" --report 60)
LOAD=(env PYTHONUNBUFFERED=1 python "$IL_STACK/deploy/load.py" --keys "$IL_KEYS" --timeout "$REQ_TIMEOUT" --out "$JSONL")
cpu_job() {                     # cpu_job NAME CORES MEM SECONDS CMD...: CMD in a CPU job of its own
  local name=$1 cores=$2 mem=$3 t=$4; shift 4
  env CPU_JOB_NAME="session-$name" CPU_JOB_CORES="$cores" CPU_JOB_MEM="$mem" CPU_JOB_TL=$(((t + 59) / 60)) \
    bash "$IL_STACK/deploy/cpu-job.sh" "$@"
}
note "settings: ENGINE $ENG_ENGINE on $ENG_NODE at $ENGINE_AT (${ENG_GPUS} GPUs, $ENG_CORES cores, $ENG_MEM," \
     "$ENG_TL min), MODEL $MODEL$([ "$ENG_ENGINE" = vllm ] && echo ", TP $TP, GPU_MEM $GPU_MEM, ENGINE_ARGS $ENGINE_ARGS" \
     || echo ", mock delay $MOCK_DELAY s a packet$([ "${MOCK_SPREAD:-0}" = 1 ] && echo ", answers of 1-3 packets")"); MAX_NEW_TOKENS $MAX_NEW_TOKENS, PACKET_TOKENS $PACKET_TOKENS," \
     "TOTAL_TOKENS $TOTAL_TOKENS; frontend --timeout $FE_TIMEOUT, compute --engine-timeout $ENGINE_TIMEOUT," \
     "REQ_TIMEOUT $REQ_TIMEOUT; warm-up $WARM_SESSIONS x $WARM_SECONDS s, load $SESSIONS x $LOAD_SECONDS s," \
     "passes $PASSES; VERIFY_N $VERIFY_N (wait $VERIFY_WAIT s); EXPORT $EXPORT, UCHECK $UCHECK; pair TL $TL min;" \
     "list $LIST$([ -n "$MARGIN" ] && echo "; $MARGIN min to spare before the board's $BOARD_MINUTES min")"

# --- 1. the key, 2. the engine, 3. the pair ------------------------------------------------------------------------
STEP=keys                       # engine.key before the engine's job reads it (start.sh keeps them, and the master)
mkdir -p "$IL_KEYS" || fail "no key directory $IL_KEYS"
say "ilstack keygen --only api.key --only engine.key $IL_KEYS"
run 60 keygen ilstack keygen --only api.key --only engine.key "$IL_KEYS"
note "keys: $LAST"
STEP="mac key"
say "ilstack keygen --mac-key \$MAC_KEY $IL_KEYS"
run 60 keygen ilstack keygen --mac-key "$MAC_KEY" "$IL_KEYS"
note "mac key: $LAST"

STEP="engine submission"
if Q=$(squeue -h -u "$USER" -n ilstack-eng -o %i) && [ -n "$Q" ]; then
  fail "an engine job of yours is queued already ($(echo $Q)); compute would reach that one"
fi
ENG_SB=(--parsable -t "$ENG_TL" --gpus="$ENG_GPUS" -c "$ENG_CORES" --mem="$ENG_MEM"
        --export="ALL,ENGINE=$ENG_ENGINE,MODEL=$MODEL,TP=$TP,GPU_MEM=$GPU_MEM,ENGINE_ARGS=$ENGINE_ARGS,EXTRA=$ENG_EXTRA")
say "submit.sh eng.sbatch ${ENG_SB[*]} (node $ENG_NODE)"
ENG=$(IL_GPU_NODE="$ENG_NODE" "$IL_STACK/deploy/submit.sh" eng.sbatch "${ENG_SB[@]}"); RC=$?
ENG=${ENG%%;*}
case "$ENG" in ''|*[!0-9]*) Q=$ENG; ENG=; fail "submit.sh exit status $RC, no job id: $Q" ;; esac
[ "$RC" = 0 ] || fail "submit.sh exit status $RC (job $ENG)"
note "engine: job $ENG submitted ($ENG_ENGINE), output $IL_RUN/eng-$ENG.out (not read while it runs)"
STEP="engine up"
T0=$SECONDS END=$((SECONDS + ENG_WAIT)) NEXT=0
until timeout 5 bash -c ": > /dev/tcp/${ENGINE_AT%:*}/${ENGINE_AT##*:}" 2>/dev/null; do
  [ "$SECONDS" -lt "$END" ] || fail "the engine's port $ENGINE_AT not open after $ENG_WAIT s; the job:" \
    "$(squeue -h -j "$ENG" -o "%T %R" 2>/dev/null)"
  if [ "$SECONDS" -ge "$NEXT" ]; then
    NEXT=$((SECONDS + 10))
    if gone "$ENG"; then fail "the engine's job $ENG left the queue"; fi
  fi
  sleep 5
done
note "engine up: port $ENGINE_AT open after $((SECONDS - T0)) s from the submission"

STEP="pair start"
TICK=watch_pair
say "start.sh (ENGINE=remote at $ENGINE_AT, MODEL $MODEL)"
run $((2 * WAIT + 120)) start.sh bash "$IL_STACK/deploy/start.sh"
watch_pair
[ -n "$FE" ] && [ -n "$CO" ] || fail "no job ids in start.sh's output"
note "pair up: $(step_grep '^frontend up after')"
TICK=watch_jobs
health start

# --- 4. first anchor, 5. warm-up, 6. second anchor, 7. load, 8. third anchor ---------------------------------------
STEP="first anchor"             # the stream's start: no request before it
say "${ANCHOR[*]}"
run "$ANCHOR_WAIT" anchor "${ANCHOR[@]}"
note "first anchor: $LAST"

STEP=warm-up
judged $((WARM_SECONDS + REQ_TIMEOUT + 300)) '^phase warm: ' \
  cpu_job load "$LOAD_CORES" "$LOAD_MEM" $((WARM_SECONDS + REQ_TIMEOUT + 300)) \
  "${LOAD[@]}" sessions warm "$WARM_SESSIONS" "$WARM_SECONDS" "$LIST" "${SESS[@]}"
START=$(step_grep '^phase warm: ' | sed -n 's/.*; list next --start \([0-9]*\) .*/\1/p')
[ -n "$START" ] || fail "no 'next --start' in the warm-up's line (the list used up?)"
health after-warm-up

STEP="second anchor"            # the loaded period's start
say "${ANCHOR[*]}"
run "$ANCHOR_WAIT" anchor "${ANCHOR[@]}"
note "second anchor: $LAST"

STEP=load
TICK=watch_load HNEXT=$((SECONDS + HEALTH_EVERY))
judged $((LOAD_SECONDS + REQ_TIMEOUT + 300)) '^phase load: ' \
  cpu_job load "$LOAD_CORES" "$LOAD_MEM" $((LOAD_SECONDS + REQ_TIMEOUT + 300)) \
  "${LOAD[@]}" sessions load "$SESSIONS" "$LOAD_SECONDS" "$LIST" --start "$START" "${SESS[@]}"
TICK=watch_jobs

STEP="third anchor"             # the loaded period's end
say "${ANCHOR[*]}"
run "$ANCHOR_WAIT" anchor "${ANCHOR[@]}"
note "third anchor: $LAST"
health after-load
cancel_engine                   # its part is done: the period is anchored

# --- 9. verify -----------------------------------------------------------------------------------------------------
STEP=verify
T0=$SECONDS
judged "$VERIFY_WAIT" '^verify: ' cpu_job verify "$VERIFY_CORES" "$VERIFY_MEM" "$VERIFY_WAIT" bash -c \
  'ilstack verify "${@:2}" > "$1"; s=$?; tail -n 1 "$1" | sed "s/^/verify: /"; exit $s' _ "$STEM.verify.txt" \
  "${COMMON[@]}" -n "$VERIFY_N"
note "verify: $(grep -a -m1 '^range: ' "$STEM.verify.txt" 2>/dev/null); $(grep -ac ': packet .* -> ' "$STEM.verify.txt" \
  2>/dev/null) challenges opened a packet; $((SECONDS - T0)) s with the queue"
health after-verify

# --- 10. stop, 11. export, 12. format check -------------------------------------------------------------------------
if [ "$EXPORT" = 1 ]; then
  STEP="pair stop"
  stop_pair || fail "the pair did not leave the queue: no export from a log that may still be written"
  TICK=:                        # the pair is gone, as it should be
  STEP=export
  judged 1800 '^export-challenged: ' cpu_job export 2 16G 1800 \
    python "$IL_STACK/deploy/export-challenged.py" "$STEM.verify.txt" "$IL_RUN/prover-log-$FE" "$STEM.entries"
  if [ "$UCHECK" = 1 ] && [ -s "$STEM.entries/entries.txt" ]; then
    STEP="format check"
    mapfile -t ENTRIES < "$STEM.entries/entries.txt"
    judged 900 '^submit: \|^zkp-positions' cpu_job ucheck 2 4G 900 env ZKP_DRIVER=maverick \
      python "$IL_STACK/deploy/verinf/zkp-positions.py" --dry-run "$STEM.ucheck" "${ENTRIES[@]}"
  fi
fi

STEP=end
if [ "${#BAD[@]}" -gt 0 ]; then
  RESULT="FAILED: $(printf '%s; ' "${BAD[@]}")"; RESULT=${RESULT%; }
  exit 1
fi
RESULT="done$([ "$EXPORT" = 1 ] && echo ": entries in $STEM.entries" || echo ": the pair left running (EXPORT=0)")"
