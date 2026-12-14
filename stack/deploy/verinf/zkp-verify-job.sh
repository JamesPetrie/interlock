#!/bin/bash
# ilstack's verify command for VerInf proofs, in a Slurm CPU job (ilstack/zkp.py, `check_proof`):
#
#     zkp-verify-job.sh <proof> <values.json>
#
# Runs zkp-verify.py (next to this file) on the two files in a job of its own with srun, and waits for it: the
# U=<bits> tokens=<n> line on standard output, the one line why on standard error, and the exit status are
# zkp-verify.py's (0 accepts, 1 rejects). Exit status 1 is also this command's own reject, with a last line on
# standard error that says why: a job that ends without zkp-verify.py's line (not started, cancelled, out of time,
# out of memory), a stop by a signal, a wrong setting or command line, no site. The two files must be where the
# job's node sees them (the shared home, or the site's IL_MAVERICK_WORK for Maverick proofs); the job starts in the
# proof's directory, with this command's environment
# (inside an allocation less its SLURM_* variables, SLURM_CONF aside).
# TERM, INT and HUP cancel the job; any other end of this command (KILL included) does too, within seconds,
# through a watchdog. The job is named $ZKP_VERIFY_NAME-<this command's pid> (default zkp-check-<pid>).
# Settings (environment); the defaults are what one check of a proof of a few hundred response tokens needed,
# with room; with ZKP_DRIVER=maverick (zkp-verify.py's: a proof of Llama 4 Maverick, tens of GB, which verify_proof
# reads whole) the second figures, untried: upstream's one check of such a proof (1000 tokens, 35.5 GB) took 1 h
# 51 min on 30 threads of a machine of 129 GB (analysis/routed-projected-status.md), its memory not given:
#   ZKP_VERIFY_CORES      cores (default 16; Maverick 32)
#   ZKP_VERIFY_MEM        memory, as srun's --mem (default 16G; Maverick 128G)
#   ZKP_VERIFY_TL         time limit in minutes (default 15; Maverick 180)
#   ZKP_VERIFY_PARTITION  partition (default the site's IL_CPU_PARTITION; empty: Slurm's default)
#   ZKP_VERIFY_NODE       node (default: any node of the partition)
#   LIGERO_VERIFY_PROOF   zkp-verify.py's: verify_proof, as the job's node sees it (default from the site's layout)
#   ZKP_DRIVER            zkp-verify.py's: llama7b (default) or maverick; any other value, no job and a reject
# The site is IL_SITE's (deploy/site.sh); without one, no job and a reject.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REJECT=1                        # zkp-verify.py's exit status for a reject
say() { echo "zkp-verify-job: $*" >&2; }
if [ $# -ne 2 ]; then
  say "REJECT: the command line is not two files (usage: zkp-verify-job.sh <proof> <values.json>)"; exit $REJECT
fi
. "$HERE/../site.sh" || exit $REJECT
case "$1" in /*) PROOF=$1 ;; *) PROOF=$PWD/$1 ;; esac
case "$2" in /*) VALUES=$2 ;; *) VALUES=$PWD/$2 ;; esac
DIR=${PROOF%/*}
case "${ZKP_DRIVER:-llama7b}" in
  llama7b)  CORES="${ZKP_VERIFY_CORES:-16}" MEM="${ZKP_VERIFY_MEM:-16G}" TL="${ZKP_VERIFY_TL:-15}" ;;
  maverick) CORES="${ZKP_VERIFY_CORES:-32}" MEM="${ZKP_VERIFY_MEM:-128G}" TL="${ZKP_VERIFY_TL:-180}" ;;
  *) say "REJECT: ZKP_DRIVER=$ZKP_DRIVER is neither llama7b nor maverick"; exit $REJECT ;;
esac
PARTITION="${ZKP_VERIFY_PARTITION-${IL_CPU_PARTITION:-}}" NODE="${ZKP_VERIFY_NODE:-}"
for v in CORES TL; do
  case "${!v}" in
    ''|*[!0-9]*|0*) say "REJECT: ZKP_VERIFY_$v=${!v} is not a whole number above zero"; exit $REJECT ;;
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
ERR=$(mktemp "${TMPDIR:-/tmp}/zkp-verify-job.XXXXXX") || { say "REJECT: no temporary file"; exit $REJECT; }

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
  say "REJECT: stopped by $1, job $NAME cancelled"
  rm -f -- "$ERR"
  exit $REJECT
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
  say "REJECT: job $NAME ended without zkp-verify.py's line (srun exit status $STATUS)"
  STATUS=$REJECT
fi
rm -f -- "$ERR"
exit "$STATUS"
