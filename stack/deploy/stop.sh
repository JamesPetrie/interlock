#!/bin/bash
# Stops the pair start.sh started (the job ids in $IL_RUN/pair.jobs), from the login node: cancels both jobs,
# waits up to a minute for them to leave the queue and prints how they ended.
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/dirs.sh" || exit 1
read -r FE CO < "$IL_RUN/pair.jobs" || { echo "stop.sh: no job ids in $IL_RUN/pair.jobs" >&2; exit 1; }
scancel "$FE" "$CO"
for _ in $(seq 60); do
  squeue -h -j "$FE,$CO" 2>/dev/null | grep -q . || break
  sleep 1
done
sacct -X -j "$FE,$CO" -o JobID,JobName,NodeList,State,Elapsed
