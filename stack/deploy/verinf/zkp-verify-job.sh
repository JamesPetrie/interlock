#!/bin/bash
# ilstack's verify command for VerInf proofs, in a Slurm CPU job (ilstack/zkp.py, `check_proof`):
#
#     zkp-verify-job.sh <proof> <values.json>
#
# Runs zkp-verify.py (next to this file) on the two files in a job of its own with srun, and waits for it: the
# U=<bits> tokens=<n> line on standard output, the one line why on standard error on a reject, and the exit status
# are zkp-verify.py's. A job that ends without a verdict (not started, cancelled, out of time) gives srun's exit
# status, never 0, and a last line on standard error that says so. The two files must be where the job's node sees
# them (the shared home); the job starts in the proof's directory, with this command's environment (inside an
# allocation less its SLURM_* variables, SLURM_CONF aside).
# TERM, INT and HUP cancel the job; any other end of this command (KILL included) does too, within seconds,
# through a watchdog. The job is named $ZKP_VERIFY_NAME-<this command's pid> (default zkp-check-<pid>).
# Settings (environment); the defaults are what one check of a proof of a few hundred response tokens needed,
# with room:
#   ZKP_VERIFY_CORES      cores (default 16)
#   ZKP_VERIFY_MEM        memory, as srun's --mem (default 16G)
#   ZKP_VERIFY_TL         time limit in minutes (default 15)
#   ZKP_VERIFY_PARTITION  partition (default main; empty: Slurm's default)
#   ZKP_VERIFY_NODE       node (default: any node of the partition)
#   LIGERO_VERIFY_PROOF   zkp-verify.py's: verify_proof, as the job's node sees it
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
say() { echo "zkp-verify-job: $*" >&2; }
if [ $# -ne 2 ]; then echo "usage: zkp-verify-job.sh <proof> <values.json>" >&2; exit 2; fi
case "$1" in /*) PROOF=$1 ;; *) PROOF=$PWD/$1 ;; esac
case "$2" in /*) VALUES=$2 ;; *) VALUES=$PWD/$2 ;; esac
DIR=${PROOF%/*}
CORES="${ZKP_VERIFY_CORES:-16}" MEM="${ZKP_VERIFY_MEM:-16G}" TL="${ZKP_VERIFY_TL:-15}"
PARTITION="${ZKP_VERIFY_PARTITION-main}" NODE="${ZKP_VERIFY_NODE:-}"
for v in CORES TL; do
  case "${!v}" in ''|*[!0-9]*|0*) say "no verdict: ZKP_VERIFY_$v=${!v} is not a whole number above zero"; exit 2 ;; esac
done
NAME="${ZKP_VERIFY_NAME:-zkp-check}-$$"
if [ -n "${SLURM_JOB_ID:-}" ]; then           # a job of its own, never a step of the allocation this runs in
  for v in ${!SLURM_@}; do [ "$v" = SLURM_CONF ] || unset "$v"; done
fi
SRUN=(srun --quiet --job-name="$NAME" --nodes=1 --ntasks=1 --cpus-per-task="$CORES" --mem="$MEM" --time="$TL"
      --chdir="${DIR:-/}")
[ -z "$PARTITION" ] || SRUN+=(--partition="$PARTITION")
[ -z "$NODE" ] || SRUN+=(--nodelist="$NODE")
ERR=$(mktemp "${TMPDIR:-/tmp}/zkp-verify-job.XXXXXX") || { say "no verdict: no temporary file"; exit 2; }

set -m                          # the watchdog in a process group of its own, out of reach of what ends this one's
sh -c 'while kill -0 "$0" 2>/dev/null; do sleep 5; done; scancel --name="$1" 2>/dev/null; rm -f -- "$2"' \
  "$$" "$NAME" "$ERR" < /dev/null > /dev/null 2>&1 &
set +m

errors() {                      # the job's standard error, less srun's line on a task's non-zero exit
  grep -v '^srun: error: .*: task [0-9]*: Exited with exit code ' "$ERR" >&2
}
RUN=
stop() {                        # stop SIGNAL NUMBER
  trap '' TERM INT HUP
  scancel --name="$NAME" 2>/dev/null
  [ -z "$RUN" ] || kill -TERM "$RUN" 2>/dev/null
  errors
  say "no verdict: stopped by $1, job $NAME cancelled"
  rm -f -- "$ERR"
  exit $((128 + $2))
}
trap 'stop TERM 15' TERM
trap 'stop INT 2' INT
trap 'stop HUP 1' HUP
"${SRUN[@]}" "$HERE/zkp-verify.py" "$PROOF" "$VALUES" < /dev/null 2> "$ERR" &
RUN=$!
wait "$RUN"; STATUS=$?
trap '' TERM INT HUP
errors
if [ "$STATUS" -ne 0 ] && ! grep -q '^zkp-verify: ' "$ERR"; then
  say "no verdict: job $NAME ended without one (srun exit status $STATUS)"
fi
rm -f -- "$ERR"
exit "$STATUS"
