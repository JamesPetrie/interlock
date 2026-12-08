#!/bin/bash
# The timing sender: the pacer on a pinned core, fed with full buckets, the main process on another. CPU only.
# By default through the board from its client side, with the board's settings (tap.sh): `deploy/submit.sh
# timing-send.sbatch` submits it to the client-side node. It reports the certificates the board issues.
# STUB=host:port instead sends over TCP to timing-stub.sbatch. SLOTS, BUCKETS, TARGET, LINK_MBPS (the wire time
# packets are spaced at), EXTRA (further flags, last).
#SBATCH --job-name=ilstack-tsend
#SBATCH -c 3
#SBATCH --mem=4G
#SBATCH --time=00:10:00
if [ "${IL_SUBMITTED:-}" != timing-send.sbatch ]; then
  echo "timing-send.sbatch: submit it with deploy/submit.sh, which adds the site's partition, node and output file" >&2
  exit 1
fi
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/dirs.sh" || exit 1
. "$IL_STACK/deploy/tap.sh"
if [ -n "${STUB:-}" ]; then
  LINK=(--stub "$STUB" --bucket-ms "$BUCKET_MS")
elif [ "$TAP_SIDE" = client ]; then
  LINK=(--stub "$TAP" --bucket-ms "$BUCKET_MS" --bkt-num "$BKT_NUM" --num-slot "$NUM_SLOT" --delta-unit "$DELTA_UNIT")
else
  echo "timing-send.sbatch: $(hostname -s) is not at the board's client side ($TAP_CLIENT_NODE, tap.sh); STUB=host:port for a stub" >&2
  exit 1
fi
cd "$IL_RUN" || exit 1
if [ -n "${IL_RTPRIO:-}" ]; then        # the site's command for real-time priority
  $IL_RTPRIO >/dev/null || echo "$IL_RTPRIO failed: running without real-time priority" >&2
fi
export ILSTACK_LOWJITTER=${ILSTACK_LOWJITTER:-1}
# through cat: a write to the shared home (CephFS) can stall for 10-60 ms
ilstack timing-send "${LINK[@]}" --slots "${SLOTS:-64}" \
  --buckets "${BUCKETS:-300000}" --target "${TARGET:-0.05}" --link-mbps "${LINK_MBPS:-1000}" \
  --in-flight 200 --ahead 200 --release process --core auto ${EXTRA:-} 2>&1 | cat
