#!/bin/bash
# ilstack's verify command for VerInf proofs, in a Slurm CPU job (ilstack/zkp.py, `check_proof`):
#
#     zkp-verify-job.sh <proof> <values.json>
#
# Runs zkp-verify.py (next to this file) on the two files in a job of its own with srun, and waits for it: the
# U=<bits> tokens=<n> line on standard output, the one line why on standard error, and the exit status are
# zkp-verify.py's (0 accepts, 1 rejects, 75 is no verdict). Exit status 75 (ilstack/zkp.py's NO_VERDICT) is also
# this command's own no verdict, with a last line on standard error that says why: a job that ends without one
# (not started, cancelled, out of time, out of memory), a stop by a signal, a wrong setting or command line, no
# site. The two files must be where the job's node sees
# them (the shared home); the job starts in the proof's directory, with this command's environment (inside an
# allocation less its SLURM_* variables, SLURM_CONF aside).
# TERM, INT and HUP cancel the job; any other end of this command (KILL included) does too, within seconds,
# through a watchdog. The job is named $ZKP_VERIFY_NAME-<this command's pid> (default zkp-check-<pid>).
# Settings (environment); the defaults are what one check of a proof of a few hundred response tokens needed,
# with room:
#   ZKP_VERIFY_CORES      cores (default 16)
#   ZKP_VERIFY_MEM        memory, as srun's --mem (default 16G)
#   ZKP_VERIFY_TL         time limit in minutes (default 15)
#   ZKP_VERIFY_PARTITION  partition (default the site's IL_CPU_PARTITION; empty: Slurm's default)
#   ZKP_VERIFY_NODE       node (default: any node of the partition)
#   LIGERO_VERIFY_PROOF   zkp-verify.py's: verify_proof, as the job's node sees it (default from the site's layout)
# The site is IL_SITE's (deploy/site.sh); without one, no job and no verdict.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
NO_VERDICT=75                   # ilstack/zkp.py's NO_VERDICT
say() { echo "zkp-verify-job: $*" >&2; }
if [ $# -ne 2 ]; then say "no verdict: usage: zkp-verify-job.sh <proof> <values.json>"; exit $NO_VERDICT; fi
. "$HERE/../site.sh" || exit $NO_VERDICT
case "$1" in /*) PROOF=$1 ;; *) PROOF=$PWD/$1 ;; esac
case "$2" in /*) VALUES=$2 ;; *) VALUES=$PWD/$2 ;; esac
DIR=${PROOF%/*}
CORES="${ZKP_VERIFY_CORES:-16}" MEM="${ZKP_VERIFY_MEM:-16G}" TL="${ZKP_VERIFY_TL:-15}"
PARTITION="${ZKP_VERIFY_PARTITION-${IL_CPU_PARTITION:-}}" NODE="${ZKP_VERIFY_NODE:-}"
for v in CORES TL; do
  case "${!v}" in
    ''|*[!0-9]*|0*) say "no verdict: ZKP_VERIFY_$v=${!v} is not a whole number above zero"; exit $NO_VERDICT ;;
  esac
done
NAME="${ZKP_VERIFY_NAME:-zkp-check}-$$"
if [ -n "${SLURM_JOB_ID:-}" ]; then           # a job of its own, never a step of the allocation this runs in
  for v in ${!SLURM_@}; do [ "$v" = SLURM_CONF ] || unset "$v"; done
fi
SRUN=(srun --quiet --job-name="$NAME" --nodes=1 --ntasks=1 --cpus-per-task="$CORES" --mem="$MEM" --time="$TL"
      --chdir="${DIR:-/}")
[ -z "$PARTITION" ] || SRUN+=(--partition="$PARTITION")
[ -z "$NODE" ] || SRUN+=(--nodelist="$NODE")
ERR=$(mktemp "${TMPDIR:-/tmp}/zkp-verify-job.XXXXXX") || { say "no verdict: no temporary file"; exit $NO_VERDICT; }

set -m                          # the watchdog in a process group of its own, out of reach of what ends this one's
sh -c 'while kill -0 "$0" 2>/dev/null; do sleep 5; done; scancel --name="$1" 2>/dev/null; rm -f -- "$2"' \
  "$$" "$NAME" "$ERR" < /dev/null > /dev/null 2>&1 &
set +m

errors() {                      # the job's standard error, less srun's line on a task's non-zero exit
  grep -v '^srun: error: .*: task [0-9]*: Exited with exit code ' "$ERR" >&2
}
RUN=
stop() {                        # stop SIGNAL
  trap '' TERM INT HUP
  scancel --name="$NAME" 2>/dev/null
  [ -z "$RUN" ] || kill -TERM "$RUN" 2>/dev/null
  errors
  say "no verdict: stopped by $1, job $NAME cancelled"
  rm -f -- "$ERR"
  exit $NO_VERDICT
}
trap 'stop TERM' TERM
trap 'stop INT' INT
trap 'stop HUP' HUP
"${SRUN[@]}" "$HERE/zkp-verify.py" "$PROOF" "$VALUES" < /dev/null 2> "$ERR" &
RUN=$!
wait "$RUN"; STATUS=$?
trap '' TERM INT HUP
errors
if [ "$STATUS" -ne 0 ] && ! grep -q '^zkp-verify: ' "$ERR"; then
  say "no verdict: job $NAME ended without one (srun exit status $STATUS)"
  STATUS=$NO_VERDICT
fi
rm -f -- "$ERR"
exit "$STATUS"
