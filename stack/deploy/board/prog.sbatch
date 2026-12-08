#!/bin/bash
# Programs the board on its programmer node (the site's IL_PROGRAMMER_NODE); program.sh submits it there, through
# submit.sh. One PROGRAM is a run of FlashPro Express (IL_FPE, site.sh) through the site's programmer
# (IL_PROGRAMMER_ID) on the device of its chain (IL_CHAIN_DEVICE). PROG_IMAGE is the image (a .job file). With
# PROG_OTHER, a restart: step 1 programs PROG_OTHER, step 2 PROG_IMAGE whatever step 1 did, and step 3 PROG_IMAGE once
# more when step 2 did not pass. (The design's evaluation MAC core stops some hours after an image starts; programming
# the same image again does not start it anew, programming another one in between does.)
# A PROGRAM's verdict is its programmer's log's: PASSED when it says "Executing action PROGRAM PASSED" and nowhere
# FAILED, FAILED when it says FAILED, else no verdict. The programmer exits 0 after a failed PROGRAM too.
# The board's UART (IL_UART) is read all the while, each line with its UTC time. After each step it is read
# UART_AFTER seconds more (default 30), for the new image's first lines.
# Prints per step: the image and the start of its sha256, the programmer's lines on the chain and the action, its exit
# status (124: out of PROG_TIMEOUT seconds, default 1500) and the verdict, then the UART's lines of the step: how many,
# those that are no poll line (the [boot] lines among them) and the last poll line (the ports' link state). The last
# line is "result: PASSED ..." or "result: FAILED ...", for PROG_IMAGE's last PROGRAM, and so is the exit status.
# Keeps each step's programmer log as $IL_RUN/prog-<job id>-<step>.log and the UART's lines as
# $IL_RUN/prog-<job id>.uart. Refuses, programming nothing, when an image or a setting is missing.
#SBATCH --job-name=ilstack-prog
#SBATCH -c 4
#SBATCH --time=01:30:00
if [ "${IL_SUBMITTED:-}" != prog.sbatch ]; then
  echo "prog.sbatch: submit it with deploy/board/program.sh, which goes through deploy/submit.sh (the site's node)" >&2
  exit 1
fi
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/site.sh" || exit 1
PROG_TIMEOUT="${PROG_TIMEOUT:-1500}" UART_AFTER="${UART_AFTER:-30}"
FPE="$IL_FPE/bin64/FPExpress_bin"
why=
if [ "$(hostname -s)" != "${IL_PROGRAMMER_NODE:-}" ]; then
  why="$(hostname -s) is not the programmer node (IL_PROGRAMMER_NODE)"
elif [ -z "${IL_PROGRAMMER_ID:-}" ] || [ -z "${IL_CHAIN_DEVICE:-}" ] || [ -z "${IL_UART:-}" ]; then
  why="IL_PROGRAMMER_ID, IL_CHAIN_DEVICE and IL_UART are the site file's; one is missing"
elif [ ! -x "$FPE" ]; then why="$FPE is not there (IL_FPE, site.sh)"
elif [ ! -r "${PROG_IMAGE:-}" ]; then why="PROG_IMAGE (${PROG_IMAGE:-not set}) is not a readable file"
elif [ -n "${PROG_OTHER:-}" ] && [ ! -r "$PROG_OTHER" ]; then why="PROG_OTHER ($PROG_OTHER) is not a readable file"
fi
if [ -n "$why" ]; then echo "prog.sbatch: $why; nothing programmed" >&2; exit 1; fi

WORK=$(mktemp -d "${TMPDIR:-/tmp}/ilstack-prog.XXXXXX") || exit 1
UART="$WORK/uart" UPID=
mkdir -m 700 "$WORK/xdg"
export ACTEL_SW_DIR="$IL_FPE" LD_LIBRARY_PATH="$IL_FPE/lib64:$IL_FPE/lib:$IL_FPE/libfp" QT_QPA_PLATFORM=offscreen
export XDG_RUNTIME_DIR="$WORK/xdg"
finish() {
  if [ -n "$UPID" ]; then kill "$UPID" 2>/dev/null; wait "$UPID" 2>/dev/null; fi
  tr -c '[:print:]\n' '.' < "$UART" > "$IL_RUN/prog-$SLURM_JOB_ID.uart" 2>/dev/null
  rm -rf "$WORK"
}
trap finish EXIT
trap 'exit 143' TERM

verdict() {
  if grep -aq 'Executing action PROGRAM PASSED' "$1" 2>/dev/null && ! grep -aq FAILED "$1"; then echo PASSED
  elif grep -aq FAILED "$1" 2>/dev/null; then echo FAILED
  else echo "no verdict"; fi
}
program() {                     # program STEP IMAGE: one PROGRAM; VERDICT is its log's
  local k=$1 image=$2 d="$WORK/$1" from rc
  mkdir -p "$d/proj"
  echo "step $k: PROGRAM $image (sha256 $(sha256sum < "$image" | cut -c1-16)) at $(date -u +%FT%TZ)"
  cat > "$d/run.tcl" <<EOF
create_job_project -job_project_location {$d/proj} -job_file {$image}
refresh_prg_list
scan_chain_prg -name {$IL_PROGRAMMER_ID}
set_programming_action -name {$IL_CHAIN_DEVICE} -action {PROGRAM}
run_selected_actions
close_project
EOF
  from=$(wc -l < "$UART")
  timeout "$PROG_TIMEOUT" "$FPE" "SCRIPT:$d/run.tcl" "LOGFILE:$d/run.log" CONSOLE_MODE:brief 2>&1 < /dev/null \
    | grep -avE 'qt\.qpa|FP6 programmers' | grep -aE 'Chain|Executing action|PASSED|FAILED|rror|Finished|failed' \
    | cut -c1-200
  rc=${PIPESTATUS[0]}
  cp "$d/run.log" "$IL_RUN/prog-$SLURM_JOB_ID-$k.log" 2>/dev/null
  VERDICT=$(verdict "$d/run.log")
  echo "step $k: programmer exit $rc$([ "$rc" != 124 ] || echo ", out of time"), verdict $VERDICT at $(date -u +%FT%TZ)"
  sleep "$UART_AFTER"
  tail -n +$((from + 1)) "$UART" | tr -c '[:print:]\n' '.' > "$d/uart"
  echo "step $k: UART: $(wc -l < "$d/uart") lines, $(grep -c '\[boot\]' "$d/uart") [boot] lines"
  grep -v 'poll t=' "$d/uart" | cut -c1-200 | head -n 30
  echo "step $k: UART's last poll line: $(grep 'poll t=' "$d/uart" | tail -n 1 | cut -c1-200)"
}

echo "job $SLURM_JOB_ID on $(hostname -s); programmer $IL_PROGRAMMER_ID, device $IL_CHAIN_DEVICE, UART $IL_UART"
: > "$UART"
if stty -F "$IL_UART" 115200 raw -echo; then
  ( while IFS= read -r line; do printf '%s %s\n' "$(date -u +%T)" "${line%$'\r'}"; done < "$IL_UART" >> "$UART" ) &
  UPID=$!
else
  echo "the UART $IL_UART cannot be set up: programming without its lines"
fi

if [ -n "${PROG_OTHER:-}" ]; then
  program 1 "$PROG_OTHER"
  program 2 "$PROG_IMAGE"
  if [ "$VERDICT" != PASSED ]; then program 3 "$PROG_IMAGE"; LAST=3; else LAST=2; fi
else
  program 1 "$PROG_IMAGE"; LAST=1
fi
if [ "$VERDICT" = PASSED ]; then
  echo "result: PASSED, $PROG_IMAGE programmed (step $LAST)"
else
  echo "result: FAILED, $PROG_IMAGE not programmed (step $LAST: $VERDICT)"; exit 1
fi
