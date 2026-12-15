#!/bin/bash
# Submits one of the stack's job files with the site's options (site.sh, IL_SITE): the partition, reservation and
# node of that job, and its output file in $IL_RUN. The caller's sbatch options come after the site's, so they win
# (a -w of the caller's picks another node):
#
#     submit.sh <job file> [sbatch options]
#
# The job file is a name in deploy/ or a path; a relative path not there from the caller's directory is taken from
# deploy/. The job files: co.sbatch, fe.sbatch (start.sh submits both), eng.sbatch
# (exchange.sh), engine-load/engine-load.sbatch (by hand), timing-send.sbatch, timing-stub.sbatch,
# verinf/zkp-prove.sbatch (zkp-prove.py),
# verinf/zkp-positions.sbatch (zkp-positions.py), verinf/zkp-enrol.sbatch (by hand, once), board/prog.sbatch
# (board/program.sh), fetch.sbatch. Each of them
# refuses to run unless submitted here (IL_SUBMITTED, the job file's name): a plain `sbatch <job file>` lacks the
# site's options. The job takes this command's environment: IL_STACK (default the tree this file is in), the site's
# settings and the layout; an --export of the caller's must keep ALL.
# The board's jobs (co, fe, timing-send) go to IL_BOARD_PARTITION and IL_BOARD_RESERVATION, never to
# IL_PROGRAMMER_NODE, compute on TAP_SERVER_NODE, the frontend and the timing sender on TAP_CLIENT_NODE; the GPU's
# (eng, engine-load, timing-stub, zkp-prove, zkp-positions, zkp-enrol) to IL_GPU_PARTITION, the engine, the engine's
# load test and the timing stub on IL_GPU_NODE, the proof jobs (zkp-prove, zkp-positions, zkp-enrol) on IL_ZKP_NODE
# (unset: IL_GPU_NODE); the board's programming job (prog)
# to the board's partition and reservation on IL_PROGRAMMER_NODE; the CPU job (fetch) to IL_CPU_PARTITION, on any of
# its nodes. An empty setting adds no option.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [ $# -lt 1 ]; then echo "usage: submit.sh <job file> [sbatch options]" >&2; exit 1; fi
JOB=$1; shift
case "$JOB" in
  /*) ;;
  */*) if [ ! -f "$JOB" ]; then JOB="$HERE/$JOB"; fi ;;
  *) JOB="$HERE/$JOB" ;;
esac
if [ ! -f "$JOB" ]; then echo "submit.sh: $JOB is not there" >&2; exit 1; fi
export IL_STACK="${IL_STACK:-${HERE%/deploy}}"
. "$HERE/site.sh" || exit 1
NAME=$(basename "$JOB")
NODE= OUT=
case "$NAME" in
  co.sbatch)          CLASS=board NODE=${TAP_SERVER_NODE:-} OUT=co ;;
  fe.sbatch)          CLASS=board NODE=${TAP_CLIENT_NODE:-} OUT=fe ;;
  timing-send.sbatch) CLASS=board NODE=${TAP_CLIENT_NODE:-} OUT=tsend ;;
  eng.sbatch)         CLASS=gpu NODE=${IL_GPU_NODE:-} OUT=eng ;;
  engine-load.sbatch) CLASS=gpu NODE=${IL_GPU_NODE:-} OUT=engine-load ;;
  timing-stub.sbatch) CLASS=gpu NODE=${IL_GPU_NODE:-} OUT=tstub ;;
  zkp-prove.sbatch)   CLASS=gpu NODE=${IL_ZKP_NODE-${IL_GPU_NODE:-}} ;;      # zkp-prove.py names its output
  zkp-positions.sbatch) CLASS=gpu NODE=${IL_ZKP_NODE-${IL_GPU_NODE:-}} ;;    # zkp-positions.py names its output
  zkp-enrol.sbatch)   CLASS=gpu NODE=${IL_ZKP_NODE-${IL_GPU_NODE:-}} OUT=zkp-enrol ;;
  prog.sbatch)        CLASS=prog NODE=${IL_PROGRAMMER_NODE:-} OUT=prog ;;
  fetch.sbatch)       CLASS=cpu OUT=fetch ;;
  *) echo "submit.sh: $NAME is not one of the stack's job files" >&2; exit 1 ;;
esac
if [ "$CLASS" = board ]; then
  PART=${IL_BOARD_PARTITION:-} RES=${IL_BOARD_RESERVATION:-} EXCL=${IL_PROGRAMMER_NODE:-}
elif [ "$CLASS" = prog ]; then
  PART=${IL_BOARD_PARTITION:-} RES=${IL_BOARD_RESERVATION:-} EXCL=
elif [ "$CLASS" = cpu ]; then
  PART=${IL_CPU_PARTITION:-} RES= EXCL=
else
  PART=${IL_GPU_PARTITION:-} RES= EXCL=
fi
OPTS=()
if [ -n "$PART" ]; then OPTS+=(--partition="$PART"); fi
if [ -n "$RES" ]; then OPTS+=(--reservation="$RES"); fi
if [ -n "$EXCL" ]; then OPTS+=(--exclude="$EXCL"); fi
if [ -n "$NODE" ]; then OPTS+=(--nodelist="$NODE"); fi
if [ -n "$OUT" ]; then
  mkdir -p "$IL_RUN" || exit 1
  OPTS+=(--output="$IL_RUN/$OUT-%j.out")
fi
export IL_SUBMITTED=$NAME
exec sbatch "${OPTS[@]}" "$@" "$JOB"
