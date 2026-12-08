#!/bin/bash
# Starts the pair at the board, from the login node. First it checks that $IL_KEYS holds the keys the jobs read
# besides the master key (api.key for the frontend; engine.key too for compute with ENGINE=remote), which the
# one-time `ilstack keygen` writes. Then it writes a new master key (keygen --new-master), submits compute on
# the board's server side and the frontend on its client side (the nodes from tap.sh), keeps the job ids in
# $IL_RUN/pair.jobs for stop.sh and waits for the frontend's /health. Should either job leave the queue during
# the wait, it prints the last lines of that job's output, ends the other job and exits 1; with no /health
# after WAIT seconds both jobs stay queued. Refuses while a job is on the board's programmer node, or while
# the pair is queued already.
# The jobs take this environment (fe.sbatch and co.sbatch say what they read). TL sets both jobs' time limit
# (sbatch -t), WAIT the seconds to wait for /health.
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/dirs.sh" || exit 1
. "$IL_STACK/deploy/tap.sh"
NEED=(api.key)
if [ "${ENGINE:-mock}" = remote ]; then NEED+=(engine.key); fi
for k in "${NEED[@]}"; do
  if [ ! -f "$IL_KEYS/$k" ]; then
    echo "start.sh: $IL_KEYS/$k is missing; write the keys once with: ilstack keygen $IL_KEYS" >&2; exit 1
  fi
done
if squeue -h -w fpga-prog | grep -q .; then
  echo "start.sh: a job is on fpga-prog, the board's programmer; not starting" >&2; squeue -w fpga-prog >&2; exit 1
fi
if squeue -h -u "$USER" -n ilstack-fe,ilstack-co | grep -q .; then
  echo "start.sh: the pair is queued already (stop.sh ends it)" >&2; squeue -u "$USER" -n ilstack-fe,ilstack-co >&2; exit 1
fi
mkdir -p "$IL_RUN" "$IL_KEYS"
OUT=$(cd "$IL_RUN" && ilstack keygen --new-master "$IL_KEYS") || { echo "start.sh: keygen failed" >&2; exit 1; }
printf '%s\n' "$OUT" | grep -v ' exists, keeping it$'
SB=(sbatch --parsable --export=ALL)
if [ -n "${TL:-}" ]; then SB+=(-t "$TL"); fi
CO=$("${SB[@]}" -w "$TAP_SERVER_NODE" -o "$IL_RUN/co-%j.out" "$IL_STACK/deploy/co.sbatch") || exit 1
FE=$("${SB[@]}" -w "$TAP_CLIENT_NODE" -o "$IL_RUN/fe-%j.out" "$IL_STACK/deploy/fe.sbatch") || { scancel "${CO%%;*}"; exit 1; }
CO=${CO%%;*}; FE=${FE%%;*}
echo "$FE $CO" > "$IL_RUN/pair.jobs"
URL="http://$TAP_CLIENT_NODE:8000/health"
echo "frontend job $FE on $TAP_CLIENT_NODE, compute job $CO on $TAP_SERVER_NODE; waiting for $URL"
UP= GONE=
for ((i = 0; i < ${WAIT:-120}; i += 2)); do
  if H=$(curl -sf -m 2 "$URL"); then
    UP=1
    echo "frontend up after ~$i s; clock: $(printf '%s' "$H" | python -c 'import json, sys; print(json.load(sys.stdin).get("clock"))')"
    break
  fi
  if Q=$(squeue -h -j "$FE,$CO" -t PD,CF,R,S -o %i); then      # those of the two still waiting or running
    for j in "$FE" "$CO"; do
      if ! grep -qx "$j" <<< "$Q"; then GONE=$j; break; fi
    done
    if [ -n "$GONE" ]; then break; fi
  fi
  sleep 2
done
if [ -n "$GONE" ]; then
  if [ "$GONE" = "$FE" ]; then NAME=frontend OTHER=$CO JOBOUT="$IL_RUN/fe-$FE.out"
  else NAME=compute OTHER=$FE JOBOUT="$IL_RUN/co-$CO.out"; fi
  echo "start.sh: the $NAME job $GONE ended after ~$i s; the last lines of $JOBOUT:" >&2
  if [ -f "$JOBOUT" ]; then tail -n 20 "$JOBOUT" >&2; else echo "start.sh: $JOBOUT is not there" >&2; fi
  echo "start.sh: ending the other job, $OTHER" >&2
  scancel "$OTHER"; exit 1
fi
squeue -j "$FE,$CO" -o "%.10i %.12j %.8T %.10M %R"
if [ -z "$UP" ]; then
  echo "start.sh: no /health after ${WAIT:-120} s; the jobs stay queued (stop.sh ends them)" >&2; exit 1
fi
