#!/bin/bash
# The Maverick weight enrolment, once, for the Maverick proofs (zkp-prove.py with ZKP_DRIVER=maverick), on one GPU:
#
#     deploy/submit.sh verinf/zkp-enrol.sbatch           (output: $IL_RUN/zkp-enrol-<job id>.out)
#
# The driver (demo/demo_maverick_full.py --enroll-weights, from the layout's VerInf clone IL_VERINF, in its virtualenv
# IL_VERINF_ENV) commits the weights of the layout's IL_MAVERICK_GGUF into an enrolment file on node-local disk and
# prints their root. The job copies the file to $IL_MAVERICK_ENROL/maverick.wcommit and the root to
# $IL_MAVERICK_ENROL/root (one line of hex) with cp and mv: VerInf's own save renames exclusively and syncs the
# directory, which fails on the cluster's CephFS home, so it never writes the shared copy. The file holds the prover's
# seed: the directory is made 0700, the file 0600, and the job prints the root only. Refuses when the directory holds
# an enrolment already: a new one has a new root, which the verifier's policy must follow; move the old one away
# first. The driver enrols on its own short prompt (no --tokens): the weight rows it commits are the whole model's.
# The clone must have the Maverick path (the hook's branch; Maverick jobs are submitted with IL_VERINF naming the
# hook's clone): the job refuses at once without it, and prints the clone's commit, the driver the enrolment comes from.
# CUDA toolkit and torch extensions as in zkp-prove.sbatch. The job carries the Maverick proof jobs' name with
# --dependency=singleton, so it never runs beside one of them.
# Resources: upstream's figures for the full model (2026-08-06, one A100 80 GB): the enrolment 26 min, the prover's
# 70 GB of host memory and 65 GB on the GPU (the site's node for proofs must have that much); untried here. The time
# limit adds the reads of the GGUF from network storage (upstream's was on local disk).
#SBATCH --gpus=1
#SBATCH -c 32
#SBATCH --mem=200G
#SBATCH --time=120
#SBATCH --job-name=ilstack-zkp-maverick
#SBATCH --dependency=singleton
if [ "${IL_SUBMITTED:-}" != zkp-enrol.sbatch ]; then
  echo "zkp-enrol.sbatch: submitted through deploy/submit.sh only (the site's node for proofs)" >&2; exit 1
fi
set -eo pipefail
: "${IL_VERINF:?}" "${IL_VERINF_ENV:?}" "${IL_MAVERICK_ENROL:?}"
G=${IL_MAVERICK_GGUF:-} E=$IL_MAVERICK_ENROL
if ! grep -qF -- '"--maverick"' "$IL_VERINF/analysis/interlock_challenge.py" 2>/dev/null; then
  echo "zkp-enrol.sbatch: no enrolment: the clone IL_VERINF=$IL_VERINF has no Maverick path (the hook's branch)" >&2; exit 1
fi
if [ -z "$G" ] || [ ! -e "$G" ]; then
  echo "zkp-enrol.sbatch: no enrolment: the layout's IL_MAVERICK_GGUF (the 4-bit GGUF) is ${G:+not at }${G:-unset}" >&2; exit 1
fi
if [ -e "$E/maverick.wcommit" ] || [ -e "$E/root" ]; then
  echo "zkp-enrol.sbatch: no enrolment: $E holds one already; a new one has a new root (move the old one away first)" >&2
  exit 1
fi
umask 077
mkdir -p "$E"
chmod 700 "$E"
LOCAL=$(mktemp -d /tmp/zkp-enrol.XXXXXX)
trap 'exit 143' TERM
trap 'rm -rf "$LOCAL"; rm -f "$E/maverick.wcommit.part" "$E/root.part"' EXIT

unset PYTHONPATH
. "$IL_VERINF_ENV/bin/activate"
if [ -n "${IL_CUDA_HOME:-}" ]; then
  export CUDA_HOME=$IL_CUDA_HOME PATH=$IL_CUDA_HOME/bin:$PATH
fi
if [ -z "${TORCH_EXTENSIONS_DIR:-}" ]; then
  SM=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null) || SM=
  SM=${SM%%$'\n'*}; SM=${SM//./}
  case "$SM" in *[!0-9]*) SM= ;; esac
  export TORCH_EXTENSIONS_DIR=$HOME/.cache/torch_extensions_il${SM:+_sm$SM}
fi
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
export LIGERO_ELL=8192 LIGERO_K_DEG=16384 LIGERO_N_LIG=65536 LIGERO_T_QUERIES=54   # the driver's target configuration
                                                    # (its names, demo/demo_maverick_moe.py's: K_DEG and N_LIG)
export TMPDIR=$LOCAL

C=$(git -C "$IL_VERINF" rev-parse --short HEAD 2>/dev/null) || C=unknown
echo "zkp-enrol.sbatch: the driver from the clone IL_VERINF=$IL_VERINF, commit ${C:-unknown}"
cd "$IL_VERINF/prover"
if ! /usr/bin/time -f "WALL %e s, max RSS %M KB" python ../demo/demo_maverick_full.py --from-gguf "$G" \
    --enroll-weights "$LOCAL/maverick.wcommit" 2>&1 | tee "$LOCAL/enrol.log"; then
  echo "zkp-enrol.sbatch: no enrolment: the driver failed" >&2; exit 1
fi
ROOT=$(grep -E '^root=[0-9a-f]{64}$' "$LOCAL/enrol.log" | tail -1) || ROOT=
ROOT=${ROOT#root=}
if [ -z "$ROOT" ] || [ ! -s "$LOCAL/maverick.wcommit" ]; then
  echo "zkp-enrol.sbatch: no enrolment: the driver gave no root or no enrolment file" >&2; exit 1
fi
cp "$LOCAL/maverick.wcommit" "$E/maverick.wcommit.part"
chmod 600 "$E/maverick.wcommit.part"
mv "$E/maverick.wcommit.part" "$E/maverick.wcommit"
printf '%s\n' "$ROOT" > "$E/root.part"
mv "$E/root.part" "$E/root"
echo "zkp-enrol.sbatch: the enrolment is in $E, weight root $ROOT"
