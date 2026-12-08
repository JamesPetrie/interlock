#!/bin/bash
# Programs the board from the login node and waits for it: submits prog.sbatch to the board's programmer node
# (through submit.sh; the site's IL_PROGRAMMER_NODE), waits for the job to leave the queue, then prints how it ended
# and its output: the steps with their verdicts, the UART's lines, the result.
#
#     program.sh IMAGE                  one PROGRAM of IMAGE (a .job file)
#     program.sh --restart OTHER IMAGE  the restart: OTHER, then IMAGE (once more when that did not pass), one job
#
# Refuses, submitting nothing, while any job is on the board's nodes (the programmer node and the two tap nodes,
# TAP_CLIENT_NODE and TAP_SERVER_NODE) or when an image is not a readable file. A PROGRAM takes about 10 minutes.
# Ending this command ends the wait only: the job goes on, and $IL_RUN/prog-<job id>.out says how it ended. To run it
# unattended: setsid nohup program.sh ... > <file> 2>&1 &. Exit status 0 when IMAGE's last PROGRAM passed.
# Settings: prog.sbatch's (PROG_TIMEOUT, UART_AFTER) and the site's.
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
USAGE="usage: program.sh IMAGE | program.sh --restart OTHER IMAGE"
PROG_OTHER=
if [ "${1:-}" = --restart ]; then
  [ $# -eq 3 ] || { echo "$USAGE" >&2; exit 1; }
  PROG_OTHER=$2; shift 2
fi
[ $# -eq 1 ] && [ "${1#-}" = "$1" ] || { echo "$USAGE" >&2; exit 1; }
PROG_IMAGE=$1
. "$IL_STACK/deploy/site.sh" || exit 1
export IL_STACK
for v in PROG_OTHER PROG_IMAGE; do
  [ -n "${!v}" ] || continue
  if [ ! -f "${!v}" ] || [ ! -r "${!v}" ]; then
    echo "program.sh: ${!v} is not a readable file; nothing submitted" >&2; exit 1
  fi
  case "${!v}" in /*) ;; *) printf -v "$v" '%s' "$PWD/${!v}" ;; esac
done
if [ -z "${IL_PROGRAMMER_NODE:-}" ]; then echo "program.sh: no IL_PROGRAMMER_NODE in the site file" >&2; exit 1; fi
NODES=$IL_PROGRAMMER_NODE${TAP_CLIENT_NODE:+,$TAP_CLIENT_NODE}${TAP_SERVER_NODE:+,$TAP_SERVER_NODE}
if ! Q=$(squeue -h -w "$NODES" -o "%i %u %j %T %N"); then
  echo "program.sh: squeue gave no answer; nothing submitted, try again" >&2; exit 1
fi
if [ -n "$Q" ]; then
  echo "program.sh: jobs are on the board's nodes ($NODES); nothing submitted, try once they have ended:" >&2
  printf '%s\n' "$Q" >&2; exit 1
fi
export PROG_IMAGE PROG_OTHER
JOB=$("$IL_STACK/deploy/submit.sh" "$IL_STACK/deploy/board/prog.sbatch" --parsable) || exit 1
JOB=${JOB%%;*}
OUT="$IL_RUN/prog-$JOB.out"
echo "program.sh: job $JOB on $IL_PROGRAMMER_NODE${PROG_OTHER:+, restart through $PROG_OTHER}, image $PROG_IMAGE;" \
     "waiting for it to end ($OUT)"
SEEN=
while :; do
  if S=$(squeue -h -j "$JOB" -t PD,CF,R,S,CG -o "%T %N" 2>&1); then        # while it waits, runs or ends
    [ -n "$S" ] || break
    if [ "${S%% *}" != "$SEEN" ]; then SEEN=${S%% *}; echo "$(date -u +%FT%TZ) job $JOB: $S"; fi
  else
    case "$S" in *"Invalid job id"*) break ;; esac              # Slurm has forgotten it; else no answer, ask again
  fi
  sleep 15
done
echo "$(date -u +%FT%TZ) job $JOB ended: $(sacct -X -n -j "$JOB" -o State,Elapsed 2>/dev/null | awk 'NR == 1 {print $1, $2}')"
if [ ! -f "$OUT" ]; then echo "program.sh: $OUT is not there" >&2; exit 1; fi
cat "$OUT"
grep -aq '^result: PASSED' "$OUT" || { echo "program.sh: no 'result: PASSED' line in $OUT" >&2; exit 1; }
