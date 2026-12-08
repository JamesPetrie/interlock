#!/bin/bash
# The engine alone on the 8-GPU node, for compute at the board (co.sbatch ENGINE=remote): the model's requests
# and responses cross the interlock as packets next to compute, and their token ids travel between compute and
# this node over the engine link. The link proves that both ends hold engine.key (the same file in both key
# directories) but carries the token ids in the clear.
# By default the engine listens on this node's address on the cluster network (10.20.10.x), where compute on
# the board's server side reaches it directly; ENGINE_LISTEN=host:port overrides. INGRESS=user@host instead
# listens on loopback and opens a reverse tunnel that puts the port on the ingress box's loopback, for a compute
# node that brings it to itself with tunnel.sh -L (the box must allow ~/.ssh/iltunnel
# permitlisten="127.0.0.1:$ENGINE_PORT"). ENGINE_PORT default 8100.
# ENGINE=mock|vllm, MODEL, TP (pass --gpus=$TP to sbatch as well; --gpus=0 for the mock engine) and EXTRA
# (further flags, last, so it overrides; sampling is set here, deployment-wide, and is greedy by default, the
# setting a proof explains; EXTRA="--temperature 0.7 --top-p 0.9 --seed 1" would sample). MAX_NEW_TOKENS and
# PACKET_TOKENS must match compute's and the frontend's, and compute's MODEL this one's (mock for the mock engine);
# compute refuses an engine whose completion rules differ from its own.
# Nothing here has a deadline: no pacer.
#SBATCH --job-name=ilstack-eng
#SBATCH -p main
#SBATCH -w h100-sxm-8-0
#SBATCH --gpus=1
#SBATCH -c 8
#SBATCH --mem=64G
#SBATCH --time=04:00:00
#SBATCH -o /clusterhome/%u/ilstack/run/eng-%j.out
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/dirs.sh" || exit 1
cd "$IL_RUN" || exit 1
export VLLM_USE_FLASHINFER_SAMPLER=0      # the node has no nvcc for FlashInfer's JIT sampler
PORT="${ENGINE_PORT:-8100}"
if [ -n "${INGRESS:-}" ]; then
  LISTEN="127.0.0.1:$PORT"
  "$IL_STACK/deploy/tunnel.sh" "$INGRESS" "$PORT" "$LISTEN" > "$IL_RUN/eng-tunnel-$SLURM_JOB_ID.log" 2>&1 &
elif [ -n "${ENGINE_LISTEN:-}" ]; then
  LISTEN="$ENGINE_LISTEN"
else
  IP=$(hostname -I | tr ' ' '\n' | grep -m1 '^10\.20\.10\.')
  if [ -z "$IP" ]; then echo "eng.sbatch: no 10.20.10.x address on $(hostname -s); set ENGINE_LISTEN" >&2; exit 1; fi
  LISTEN="$IP:$PORT"
fi
echo "engine on $(hostname -s) at $LISTEN"
exec ilstack engine --keys "$IL_KEYS" --listen "$LISTEN" \
  --engine "${ENGINE:-mock}" --model "${MODEL:-Qwen/Qwen2.5-0.5B-Instruct}" --tensor-parallel "${TP:-1}" --gpu-mem 0.3 \
  --max-new-tokens "${MAX_NEW_TOKENS:-256}" --packet-tokens "${PACKET_TOKENS:-0}" ${EXTRA:-}
