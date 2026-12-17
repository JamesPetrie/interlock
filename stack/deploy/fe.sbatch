#!/bin/bash
# The frontend, on the node at the board's client side (tap.sh); start.sh submits it there with compute, through
# submit.sh.
# TOKENIZER=mock or a HuggingFace name; MODEL_NAME is what /v1/models reports. MAX_NEW_TOKENS is the
# deployment-wide response limit (the API's max_tokens may only lower it) and PACKET_TOKENS the tokens of every
# response packet (0: none); both must match compute's and the engine's. The board's settings are tap.sh's.
# PROVER_CMD, PROOF_DIR, PROVER_WORKERS, PROVER_TIMEOUT and PROVER_KEEP, when set, become --prover-cmd,
# --proof-dir, --prover-workers, --prover-timeout and --prover-keep (the ZK prover, as one argument each).
# EXTRA holds further flags and comes last, so it overrides; FE_EXTRA, flags for the frontend only (start.sh's
# environment reaches both jobs), comes after it. The prover log is fresh per job (LOG_ID overrides).
# INGRESS=user@host opens the reverse tunnel that puts the HTTP port on the ingress box; without it the API is
# at http://<this node>:8000 on the cluster network (from the login node).
# The pacer process takes a core of its own.
# IL_KEEP_AWAKE=1 (the site's setting) runs one busy loop at the lowest priority beside the frontend for the life of
# the job, so that the node's cores do not go idle: an idle core of these VMs wakes slowly and the frontend answers
# late. Test setup only; 0 or unset, none. The job's output says which.
# The time limit stays well inside the board's lifetime: its evaluation IP stops about 4 h after the board
# starts (is programmed), whenever the job starts.
#SBATCH --job-name=ilstack-fe
#SBATCH -c 3
#SBATCH --mem=4G
#SBATCH --time=02:00:00
if [ "${IL_SUBMITTED:-}" != fe.sbatch ]; then
  echo "fe.sbatch: submit it with deploy/submit.sh, which adds the site's partition, node and output file" >&2; exit 1
fi
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/dirs.sh" || exit 1
. "$IL_STACK/deploy/tap.sh"
if [ "$TAP_SIDE" != client ]; then
  echo "fe.sbatch: $(hostname -s) is not at the board's client side ($TAP_CLIENT_NODE, tap.sh)" >&2; exit 1
fi
cd "$IL_RUN" || exit 1
# the keep-awake loop, before the real-time grant so that it never inherits one; unpinned (any of the job's cores); it
# ends once the frontend's process (this pid: the exec below keeps it) is gone, and with the job's processes when the
# job is cancelled
case "${IL_KEEP_AWAKE:-0}" in
  0) echo "fe.sbatch: keep-awake loop off" ;;
  1) nice -n 19 bash -c 'while kill -0 "$1" 2>/dev/null; do for ((i = 0; i < 100000; i++)); do :; done; done' \
       fe-keep-awake "$$" < /dev/null > /dev/null 2>&1 &
     echo "fe.sbatch: keep-awake loop on: one busy loop at nice 19 (pid $!) until the frontend (pid $$) ends" ;;
  *) echo "fe.sbatch: IL_KEEP_AWAKE=$IL_KEEP_AWAKE: 1 (one busy loop beside the frontend) or 0, please" >&2; exit 1 ;;
esac
if [ -n "${IL_RTPRIO:-}" ]; then        # the site's command for real-time priority
  $IL_RTPRIO >/dev/null || echo "$IL_RTPRIO failed: running without real-time priority" >&2
fi
if [ -n "${INGRESS:-}" ]; then
  "$IL_STACK/deploy/tunnel.sh" "$INGRESS" 8000 127.0.0.1:8000 > "$IL_RUN/fe-tunnel-$SLURM_JOB_ID.log" 2>&1 &
fi
PROVER=()
if [ -n "${PROVER_CMD:-}" ]; then PROVER+=(--prover-cmd "$PROVER_CMD"); fi
if [ -n "${PROOF_DIR:-}" ]; then PROVER+=(--proof-dir "$PROOF_DIR"); fi
if [ -n "${PROVER_WORKERS:-}" ]; then PROVER+=(--prover-workers "$PROVER_WORKERS"); fi
if [ -n "${PROVER_TIMEOUT:-}" ]; then PROVER+=(--prover-timeout "$PROVER_TIMEOUT"); fi
if [ -n "${PROVER_KEEP:-}" ]; then PROVER+=(--prover-keep "$PROVER_KEEP"); fi
# on these VMs a pacer that sleeps sends late and slowly: it polls all the time and keeps one of the job's cores busy
exec ilstack frontend --keys "$IL_KEYS" --interlock "$TAP" $IL_BOARD --release process --core auto \
  --tokenizer "${TOKENIZER:-mock}" --model-name "${MODEL_NAME:-mock}" --http 0.0.0.0:8000 \
  --log-dir "$IL_RUN/prover-log-${LOG_ID:-$SLURM_JOB_ID}" \
  --max-new-tokens "${MAX_NEW_TOKENS:-256}" --packet-tokens "${PACKET_TOKENS:-0}" "${PROVER[@]}" --spin-us inf ${EXTRA:-} \
  ${FE_EXTRA:-}
