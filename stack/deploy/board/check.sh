#!/bin/bash
# Checks the board from the login node, read-only, on its three nodes at once (one small srun on each): on each tap
# node it listens on the tap for CHECK_SECONDS (listen.py: the syncs per direction, the certificates' tags and links),
# and on the programmer node it reads the board's UART for UART_SECONDS (the firmware's poll lines, with the link state
# of the board's two ports). Prints each node's output, then a summary line per node. Exit status 1 when a tap side
# failed (listen.py's verdict: silent, the other side's syncs, a tag, DEVICE or link that does not hold, no certificate
# on the client side) or its srun did; the UART's lines are reported, not judged.
# Refuses while the pair is queued (its jobs hold the taps, and a tap takes one process per node; stop.sh ends it) or
# while a job is on the programmer node (a PROGRAM reads the UART).
# Settings: CHECK_SECONDS (default 5), UART_SECONDS (default 8), whole seconds; the site's and tap.sh's.
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/dirs.sh" || exit 1
. "$IL_STACK/deploy/tap.sh"
export TAP_DEV TAP_MAC_CLIENT TAP_MAC_SERVER MAC_KEY DEVICE          # listen.py's, on the tap nodes
CHECK_SECONDS="${CHECK_SECONDS:-5}" UART_SECONDS="${UART_SECONDS:-8}"
for v in CHECK_SECONDS UART_SECONDS; do
  case "${!v}" in ''|*[!0-9]*|0*) echo "check.sh: $v=${!v}: a whole number above zero, please" >&2; exit 1 ;; esac
done
if ! Q=$(squeue -h -u "$USER" -n ilstack-fe,ilstack-co -o "%i %j %T %N"); then
  echo "check.sh: squeue gave no answer; try again" >&2; exit 1
fi
if [ -n "$Q" ]; then
  echo "check.sh: the pair is queued, and its jobs hold the taps (a tap takes one process per node); stop.sh ends it" >&2
  printf '%s\n' "$Q" >&2; exit 1
fi
if [ -n "${IL_PROGRAMMER_NODE:-}" ] && Q=$(squeue -h -w "$IL_PROGRAMMER_NODE" -o "%i %u %j %T") && [ -n "$Q" ]; then
  echo "check.sh: a job is on the programmer node $IL_PROGRAMMER_NODE (a PROGRAM reads the UART); try once it has ended" >&2
  printf '%s\n' "$Q" >&2; exit 1
fi

LONGEST=$((CHECK_SECONDS > UART_SECONDS ? CHECK_SECONDS : UART_SECONDS))
SR=(--immediate=120 -c 1 --mem=1G -t $((LONGEST / 60 + 2)) -J ilstack-check)   # waits up to 2 min for a node
if [ -n "${IL_BOARD_PARTITION:-}" ]; then SR+=(--partition="$IL_BOARD_PARTITION"); fi
if [ -n "${IL_BOARD_RESERVATION:-}" ]; then SR+=(--reservation="$IL_BOARD_RESERVATION"); fi
LIMIT=$((120 + LONGEST + 60))
D=$(mktemp -d "${TMPDIR:-/tmp}/check.XXXXXX") || exit 1
trap 'rm -rf "$D"' EXIT
declare -A NODE=([client]=$TAP_CLIENT_NODE [server]=$TAP_SERVER_NODE) PID=()
for side in client server; do
  timeout "$LIMIT" srun "${SR[@]}" -w "${NODE[$side]}" "$IL_ENV/bin/python" "$IL_STACK/deploy/board/listen.py" \
    "$side" "$CHECK_SECONDS" > "$D/$side" 2>&1 < /dev/null &
  PID[$side]=$!
done
if [ -n "${IL_PROGRAMMER_NODE:-}" ] && [ -n "${IL_UART:-}" ]; then
  timeout "$LIMIT" srun "${SR[@]}" -w "$IL_PROGRAMMER_NODE" bash -c 'stty -F "$1" 115200 raw -echo &&
    timeout "$2" cat "$1" | tr -d "\r" | tr -c "[:print:]\n" "." | grep -av "^\.*$" | tail -n 5' \
    _ "$IL_UART" "$UART_SECONDS" > "$D/uart" 2>&1 < /dev/null &
  PID[uart]=$!
fi
RC=0 SUMMARY=()
for side in client server; do
  wait "${PID[$side]}"; rc=$?
  node=${NODE[$side]}
  echo "== $side side, $node (exit $rc)"
  cat "$D/$side"
  last=$(grep -aE "^$side side (OK|FAILED)" "$D/$side" | tail -n 1)   # listen.py's verdict; srun's own line follows a failed one
  [ -n "$last" ] || last=$(grep -av '^[[:space:]]*$' "$D/$side" | tail -n 1)
  SUMMARY+=("$side side ($node): ${last:-no output} $([ "$rc" = 0 ] || echo "(exit $rc)")")
  [ "$rc" = 0 ] || RC=1
done
if [ -n "${PID[uart]:-}" ]; then
  wait "${PID[uart]}"; rc=$?
  echo "== UART, $IL_PROGRAMMER_NODE $IL_UART: the last lines of $UART_SECONDS s (exit $rc)"
  cat "$D/uart"
  last=$(grep -a 'poll t=' "$D/uart" | tail -n 1)
  SUMMARY+=("UART ($IL_PROGRAMMER_NODE): ${last:-no poll line in $UART_SECONDS s} $([ "$rc" = 0 ] || echo "(exit $rc)")")
else
  SUMMARY+=("UART: not read (no IL_PROGRAMMER_NODE or IL_UART in the site file)")
fi
echo "summary:"
printf '  %s\n' "${SUMMARY[@]% }"
exit "$RC"
