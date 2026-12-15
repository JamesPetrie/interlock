#!/bin/bash
# The engine's load test, the engine alone: llama-server on the site's GGUF file (llama-server.sh, the site's
# IL_LLAMACPP_* settings), and in the same job drive.py, the stack's LlamaCppEngine under closed-loop clients at several
# levels over requests.py's list; then check-served.py on every response's ids and table.py's tables. No board, no
# frontend, no compute. deploy/submit.sh submits it to the site's GPU node:
#
#     LOAD_REQUESTS=<list> deploy/submit.sh engine-load/engine-load.sbatch [sbatch options]
#
# (output: $IL_RUN/engine-load-<job id>.out; the 4-bit Maverick takes four H100: the defaults below). Settings
# (environment):
#   LOAD_REQUESTS   requests.py's list (made with the tokenizer files the site's IL_LLAMACPP_TOKENIZER names)
#   LOAD_OUT        the directory of the run's records (default $IL_RUN/engine-load-<job id>): served.txt, load.json,
#                   samples.jsonl, server.log (llama-server's output), table.txt
#   LOAD_LEVELS     the levels' clients (default 4,8,16), LOAD_SECONDS each level's time (default 360), LOAD_DRAIN
#                   the most time the requests in flight get after it (default 180)
#   PACKET_TOKENS   the packet (default 359)
#   LOAD_DEADLINE   epoch seconds by which the driver ends (default 120 s before the job's end, from squeue): a level
#                   that could not end by then is not started, and the driver is stopped then
# The server's slots must outnumber the largest level's clients, and its tokens per slot hold the list's longest
# request with its response. Exit status 0 when every level ran without a failure and every response checks.
#SBATCH --job-name=ilstack-engine-load
#SBATCH --gpus=4
#SBATCH -c 16
#SBATCH --mem=96G
#SBATCH --time=00:40:00
if [ "${IL_SUBMITTED:-}" != engine-load.sbatch ]; then
  echo "engine-load.sbatch: submit it with deploy/submit.sh, which adds the site's partition, node and output file" >&2
  exit 1
fi
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/dirs.sh" || exit 1
H=$IL_STACK/deploy/engine-load
if [ -z "${LOAD_REQUESTS:-}" ] || [ ! -f "$LOAD_REQUESTS" ]; then
  echo "engine-load.sbatch: LOAD_REQUESTS (requests.py's list) is ${LOAD_REQUESTS:+not a file: }${LOAD_REQUESTS:-unset}" >&2
  exit 1
fi
if [ -z "${IL_LLAMACPP_TOKENIZER:-}" ]; then
  echo "engine-load.sbatch: the site's IL_LLAMACPP_TOKENIZER (the tokenizer files) is unset" >&2; exit 1
fi
OUT=${LOAD_OUT:-$IL_RUN/engine-load-${SLURM_JOB_ID:-$$}}
PACKET=${PACKET_TOKENS:-359}
mkdir -p "$OUT" || exit 1
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
. "$IL_STACK/deploy/llama-server.sh" || exit 1
trap llama_server_stop EXIT
trap 'exit 143' TERM
echo "engine-load on $(hostname -s), job ${SLURM_JOB_ID:-none}, start $(date -u +%FT%TZ), GPUs ${CUDA_VISIBLE_DEVICES:-none};" \
     "list $LOAD_REQUESTS, records in $OUT"
llama_server_start "$OUT/server.log" || exit 1
DL=${LOAD_DEADLINE:-}
if [ -z "$DL" ] && [ -n "${SLURM_JOB_ID:-}" ]; then
  END=$(squeue -h -j "$SLURM_JOB_ID" -o %e 2>/dev/null) && END=$(date -d "$END" +%s 2>/dev/null) && DL=$((END - 120))
fi
STATUS=0
if [ -n "$DL" ] && [ "$DL" -le "$(date +%s)" ]; then
  echo "engine-load.sbatch: no time left for the driver (its deadline $(date -u -d "@$DL" +%FT%TZ))"; STATUS=1
elif [ -n "$DL" ]; then
  echo "the driver ends by $(date -u -d "@$DL" +%FT%TZ)"
  timeout $((DL - $(date +%s))) python "$H/drive.py" "$LLAMACPP_URL" "$IL_LLAMACPP_TOKENIZER" "$LOAD_REQUESTS" "$OUT" \
    --levels "${LOAD_LEVELS:-4,8,16}" --seconds "${LOAD_SECONDS:-360}" --drain "${LOAD_DRAIN:-180}" \
    --packet "$PACKET" --deadline "$DL" || STATUS=$?
else
  python "$H/drive.py" "$LLAMACPP_URL" "$IL_LLAMACPP_TOKENIZER" "$LOAD_REQUESTS" "$OUT" \
    --levels "${LOAD_LEVELS:-4,8,16}" --seconds "${LOAD_SECONDS:-360}" --drain "${LOAD_DRAIN:-180}" \
    --packet "$PACKET" || STATUS=$?
fi
if [ "$STATUS" != 0 ]; then echo "engine-load.sbatch: drive.py ended with status $STATUS"; fi
llama_server_stop
if [ -f "$OUT/served.txt" ]; then
  python "$H/check-served.py" "$OUT/served.txt" "$PACKET" || STATUS=1
else
  echo "engine-load.sbatch: no response served"; STATUS=1
fi
echo "the server's slot choices: $(grep -oE 'selected slot by [A-Za-z]+' "$OUT/server.log" | sort | uniq -c | xargs)"
if [ -f "$OUT/load.json" ]; then
  python "$H/table.py" "$OUT" > "$OUT/table.txt" && cat "$OUT/table.txt"
fi
echo "engine-load end $(date -u +%FT%TZ), status $STATUS"
exit "$STATUS"
