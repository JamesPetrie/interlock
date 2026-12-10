#!/bin/bash
# A command in a Slurm CPU job of its own, so that it does not load the node it is started from (the login node):
#
#     cpu-job.sh <command> [args...]
#
# Runs the command with srun in a job of its own and waits for it. The job starts in this command's directory (one
# the job's node sees: the shared home), with this command's environment (inside an allocation less its SLURM_*
# variables, SLURM_CONF aside) and no standard input. The command's standard output and standard error pass through
# as they come, and its exit status is this command's.
# When the command does not run to its end (a wrong setting or command line, no site, srun failing, the job cancelled,
# out of time or out of memory, a stop by a signal), the exit status is 125 and the last line on standard error says
# why: `cpu-job: ...`, after srun's own lines. The two are told apart in the job: the command runs under a shell
# that, once the command has ended, writes the command's status on standard error behind a mark drawn at random for
# this run, and exits 0; this command takes that line out of the stream. No such line, or srun failing although it
# came (Slurm reporting the job out of memory), is the job's failure. A command that exits 125 itself passes that on
# with a last line of its own: 125 is this command's only with a last line `cpu-job: ...`.
# TERM, INT and HUP cancel the job; any other end of this command (KILL included) does too, within seconds,
# through a watchdog. The job is named $CPU_JOB_NAME-<this command's pid> (default cpu-job-<pid>).
# Settings (environment):
#   CPU_JOB_CORES      cores (default 2)
#   CPU_JOB_MEM        memory, as srun's --mem: megabytes, or a whole number with K, M, G or T (default 4G)
#   CPU_JOB_TL         time limit in minutes (default 15)
#   CPU_JOB_PARTITION  partition (default the site's IL_CPU_PARTITION; empty: Slurm's default)
#   CPU_JOB_NODE       node (default: any node of the partition)
#   CPU_JOB_NAME       the job's name ahead of the pid (default cpu-job)
# The site is IL_SITE's (deploy/site.sh); without one, no job.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
FAIL=125                        # this command's own failure: the command did not run to its end
say() { echo "cpu-job: $*" >&2; }
if [ $# -eq 0 ]; then say "no command (usage: cpu-job.sh <command> [args...])"; exit $FAIL; fi
if ! . "$HERE/site.sh" 2>/dev/null; then say "$(. "$HERE/site.sh" 2>&1 > /dev/null)"; exit $FAIL; fi
CORES="${CPU_JOB_CORES:-2}" MEM="${CPU_JOB_MEM:-4G}" TL="${CPU_JOB_TL:-15}"
PARTITION="${CPU_JOB_PARTITION-${IL_CPU_PARTITION:-}}" NODE="${CPU_JOB_NODE:-}"
for v in CORES TL; do
  case "${!v}" in
    ''|*[!0-9]*|0*) say "CPU_JOB_$v=${!v} is not a whole number above zero"; exit $FAIL ;;
  esac
done
case "${MEM%[KMGT]}" in
  ''|*[!0-9]*|0*) say "CPU_JOB_MEM=$MEM is not a whole number above zero, alone or with K, M, G or T"; exit $FAIL ;;
esac
NAME="${CPU_JOB_NAME:-cpu-job}-$$"
if [ -n "${SLURM_JOB_ID:-}" ]; then           # a job of its own, never a step of the allocation this runs in
  for v in ${!SLURM_@}; do [ "$v" = SLURM_CONF ] || unset "$v"; done
fi
SRUN=(srun --quiet --job-name="$NAME" --nodes=1 --ntasks=1 --cpus-per-task="$CORES" --mem="$MEM" --time="$TL"
      --chdir="$PWD")
[ -z "$PARTITION" ] || SRUN+=(--partition="$PARTITION")
[ -z "$NODE" ] || SRUN+=(--nodelist="$NODE")
MARK="cpu-job-end-$(od -An -N8 -tx1 /dev/urandom | tr -d ' \n')"
TMP=$(mktemp -d "${TMPDIR:-/tmp}/cpu-job.XXXXXX") && mkfifo "$TMP/err" || { say "no temporary directory"; exit $FAIL; }

set -m                          # the watchdog in a process group of its own, out of reach of what ends this one's
sh -c 'while kill -0 "$0" 2>/dev/null; do sleep 5; done; scancel --name="$1" 2>/dev/null; rm -rf -- "$2"' \
  "$$" "$NAME" "$TMP" < /dev/null > /dev/null 2>&1 &
set +m

errors() {                      # the job's standard error, as it comes, less the mark's line: the command's status
  local line why= cut=          # into $TMP/status (3); Slurm's last line on the job (a *** line first) into $TMP/why (4)
  while IFS= read -r line || [ -n "$line" ]; do
    case "$line" in
      *"$MARK "*)
        case "${line##*"$MARK "}" in
          ''|*[!0-9]*) ;;
          *) printf '%s' "${line%"$MARK "*}" >&2                    # a last line of the command's without its newline
             echo "${line##*"$MARK "}" >&3
             continue ;;
        esac ;;
    esac
    case "$line" in
      'srun: '*'***'*|'slurmstepd: '*'***'*) why=$line cut=1 ;;
      'srun: '*|'slurmstepd: '*) [ -n "$cut" ] || why=$line ;;
    esac
    printf '%s\n' "$line" >&2
  done
  [ -z "$why" ] || printf '%s\n' "$why" >&4
}
RUN= ERRORS=
stop() {                        # stop SIGNAL
  local i
  trap '' TERM INT HUP
  scancel --name="$NAME" 2>/dev/null
  [ -z "$RUN" ] || kill -TERM "$RUN" 2>/dev/null
  for i in 1 2 3 4 5; do kill -0 "$ERRORS" 2>/dev/null || break; sleep 1; done    # srun's last lines first
  kill -TERM "$ERRORS" 2>/dev/null
  say "stopped by $1, job $NAME cancelled"
  rm -rf -- "$TMP"
  exit $FAIL
}
trap 'stop TERM' TERM
trap 'stop INT' INT
trap 'stop HUP' HUP
errors < "$TMP/err" 3> "$TMP/status" 4> "$TMP/why" &     # both open from the start: a reader left behind by a KILL that
ERRORS=$!                                                  # ends after the watchdog removed $TMP writes into nothing
"${SRUN[@]}" /bin/sh -c '"$@"; s=$?; printf "%s %s\n" "$0" "$s" >&2; exit 0' "$MARK" "$@" < /dev/null 2> "$TMP/err" &
RUN=$!
wait "$RUN"; RAN=$?
wait "$ERRORS"
trap '' TERM INT HUP
STATUS=$(cat "$TMP/status" 2>/dev/null) WHY=$(cat "$TMP/why" 2>/dev/null)
rm -rf -- "$TMP"
if [ -n "$STATUS" ] && [ "$RAN" = 0 ]; then exit "$STATUS"; fi
if [ -n "$STATUS" ]; then
  say "job $NAME failed after its command ended with status $STATUS (srun exit status $RAN)${WHY:+: $WHY}"
else
  say "job $NAME ended before its command did (srun exit status $RAN)${WHY:+: $WHY}"
fi
exit $FAIL
