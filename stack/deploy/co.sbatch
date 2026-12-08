#!/bin/bash
# Compute, on the node at the board's server side (tap.sh); start.sh submits it there with the frontend. CPU only.
# ENGINE=mock (default), or remote: the engine of eng.sbatch at ENGINE_AT (default h100-sxm-8-0's address on
# the cluster network), with MODEL the engine's model (MODEL=mock for its mock engine); compute refuses an
# engine of another format. The key directory's engine.key must be the engine's. Sampling is set where the
# engine runs (eng.sbatch).
# MAX_NEW_TOKENS and PACKET_TOKENS must match the frontend's and the engine's. The board's settings are tap.sh's.
# EXTRA holds further flags and comes last, so it overrides. The pacer process takes a core of its own.
# The time limit stays well inside the board's lifetime: its evaluation IP stops about 4 h after the board
# starts (is programmed), whenever the job starts.
#SBATCH --job-name=ilstack-co
#SBATCH --reservation=fpga
#SBATCH -p fpga
#SBATCH --exclude=fpga-prog
#SBATCH -c 3
#SBATCH --mem=4G
#SBATCH --time=02:00:00
#SBATCH -o /clusterhome/%u/ilstack/run/co-%j.out
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/dirs.sh" || exit 1
. "$IL_STACK/deploy/tap.sh"
if [ "$TAP_SIDE" != server ]; then
  echo "co.sbatch: $(hostname -s) is not at the board's server side ($TAP_SERVER_NODE, tap.sh)" >&2; exit 1
fi
case "${ENGINE:-mock}" in
  mock)   ENGINE_FLAGS=(--engine mock) ;;
  remote) ENGINE_FLAGS=(--engine remote --engine-at "${ENGINE_AT:-10.20.10.27:8100}"
                        --model "${MODEL:?co.sbatch: ENGINE=remote needs MODEL, the model of the engine (mock for its mock engine)}") ;;
  *)      echo "co.sbatch: ENGINE=$ENGINE: this node has no GPU; mock, or remote with eng.sbatch" >&2; exit 1 ;;
esac
cd "$IL_RUN" || exit 1
sudo -n rtprio-grant >/dev/null || echo "rtprio-grant failed: running without real-time priority" >&2   # the admins' helper: lets this job use real-time priority up to 50
# on these VMs a pacer that sleeps sends late and slowly: it polls all the time and keeps one of the job's cores busy
exec ilstack compute --keys "$IL_KEYS" --interlock "$TAP" $IL_BOARD --release process --core auto \
  "${ENGINE_FLAGS[@]}" --max-new-tokens "${MAX_NEW_TOKENS:-256}" --packet-tokens "${PACKET_TOKENS:-0}" --spin-us inf ${EXTRA:-}
