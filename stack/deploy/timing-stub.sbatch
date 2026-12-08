#!/bin/bash
# The timing stub: the receiving side of a timing test over TCP, on one pinned core, where the interlock's port
# would be: it listens on PORT (default 17001) for timing-send.sbatch with STUB=<this node>:PORT. `deploy/submit.sh
# timing-stub.sbatch` submits it to the site's GPU node; -w <node> after it chooses another node. BUCKET_MS, EXTRA
# (further flags). CPU only.
#SBATCH --job-name=ilstack-tstub
#SBATCH --gpus=0
#SBATCH -c 2
#SBATCH --hint=nomultithread
#SBATCH --mem=2G
#SBATCH --time=00:10:00
if [ "${IL_SUBMITTED:-}" != timing-stub.sbatch ]; then
  echo "timing-stub.sbatch: submit it with deploy/submit.sh, which adds the site's partition, node and output file" >&2
  exit 1
fi
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/dirs.sh" || exit 1
cd "$IL_RUN" || exit 1
if [ -n "${IL_RTPRIO:-}" ]; then        # the site's command for real-time priority
  $IL_RTPRIO >/dev/null || echo "$IL_RTPRIO failed: running without real-time priority" >&2
fi
export ILSTACK_LOWJITTER=${ILSTACK_LOWJITTER:-1}
# through cat: a write to the shared home (CephFS) can stall for 10-60 ms, which would show up as the stub's lateness
ilstack timing-stub --listen "0.0.0.0:${PORT:-17001}" --bucket-ms "${BUCKET_MS:-1}" --core auto ${EXTRA:-} 2>&1 | cat
