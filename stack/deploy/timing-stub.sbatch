#!/bin/bash
# The timing stub: the receiving side of a timing test over TCP, on one pinned core, where the interlock's port
# would be: it listens on PORT (default 17001) for timing-send.sbatch with STUB=<this node>:PORT. Submit with
# -w <node> to choose the node. BUCKET_MS, EXTRA (further flags). CPU only.
#SBATCH --job-name=ilstack-tstub
#SBATCH -p main
#SBATCH -w h100-sxm-8-0
#SBATCH --gpus=0
#SBATCH -c 2
#SBATCH --hint=nomultithread
#SBATCH --mem=2G
#SBATCH --time=00:10:00
#SBATCH -o /clusterhome/%u/ilstack/run/tstub-%j.out
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/dirs.sh" || exit 1
cd "$IL_RUN" || exit 1
sudo -n rtprio-grant >/dev/null || echo "rtprio-grant failed: running without real-time priority" >&2   # the admins' helper: lets this job use real-time priority up to 50
export ILSTACK_LOWJITTER=${ILSTACK_LOWJITTER:-1}
# through cat: a write to the shared home (CephFS) can stall for 10-60 ms, which would show up as the stub's lateness
ilstack timing-stub --listen "0.0.0.0:${PORT:-17001}" --bucket-ms "${BUCKET_MS:-1}" --core auto ${EXTRA:-} 2>&1 | cat
