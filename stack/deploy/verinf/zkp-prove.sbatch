#!/bin/bash
# One proof of one exported entry with VerInf's challenge driver, on one GPU.
# Submitted by zkp-prove.py only, through deploy/submit.sh (the site's node
# for proofs), which sets ZKP_DIR (the call's directory: entry.json and
# driver.args, NUL-separated) and ILK_APP (the directory of ilk_crypto.py).
# The VerInf clone, its virtualenv and the model are the layout's
# (deploy/site.sh: IL_VERINF, IL_VERINF_ENV, IL_MODEL), from the submitting
# environment. The CUDA toolkit torch builds the driver's CUDA extensions with
# is the site's IL_CUDA_HOME when set (exported as CUDA_HOME, its bin first on
# PATH); unset or empty, the job sets none. The proof is written on node-local
# disk and copied to $ZKP_DIR/proof.json when the driver accepts it.
# torch builds the driver's CUDA extensions for the job's GPU, into
# TORCH_EXTENSIONS_DIR when the environment sets it, else into a directory per
# GPU type, so that jobs on different types do not rebuild each other's:
# ~/.cache/torch_extensions_il_sm<the compute capability nvidia-smi gives,
# less its dot>, or ~/.cache/torch_extensions_il when it gives none.
# The time limit below is zkp-prove.py's default; it passes ZKP_TL with --time.
#SBATCH --gpus=1
#SBATCH -c 16
#SBATCH --mem=96G
#SBATCH --time=40
if [ "${IL_SUBMITTED:-}" != zkp-prove.sbatch ]; then
  echo "zkp-prove.sbatch: submitted by zkp-prove.py only, through deploy/submit.sh (the site's node for proofs)" >&2; exit 1
fi
set -eo pipefail
: "${ZKP_DIR:?}" "${ILK_APP:?}" "${IL_VERINF:?}" "${IL_VERINF_ENV:?}" "${IL_MODEL:?}"
export ILK_ENTRY=$ZKP_DIR/entry.json
LOCAL=$(mktemp -d /tmp/zkp-prove.XXXXXX)
trap 'exit 143' TERM
trap 'rm -f "$ILK_ENTRY"; rm -rf "$LOCAL"' EXIT

unset PYTHONPATH                          # the frontend's (deploy/dirs.sh), which this job inherits
. "$IL_VERINF_ENV/bin/activate"
if [ -n "${IL_CUDA_HOME:-}" ]; then
  export CUDA_HOME=$IL_CUDA_HOME PATH=$IL_CUDA_HOME/bin:$PATH
fi
if [ -z "${TORCH_EXTENSIONS_DIR:-}" ]; then
  SM=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null) || SM=
  SM=${SM%%$'\n'*}; SM=${SM//./}                          # the first GPU's, 9.0 -> 90
  case "$SM" in *[!0-9]*) SM= ;; esac
  export TORCH_EXTENSIONS_DIR=$HOME/.cache/torch_extensions_il${SM:+_sm$SM}
fi
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
SRC=$IL_VERINF
export LIGERO_VERIFY_PROOF=$SRC/verifier/target/release/verify_proof
export VERINF_MODEL=$IL_MODEL
export LIGERO_ELL=8192 LIGERO_KDEG=16384 LIGERO_NLIG=65536
export DEMO_SELF_POLICY=1

mapfile -d '' ARGS < "$ZKP_DIR/driver.args"
cd "$SRC/prover"
/usr/bin/time -f "WALL %e s, max RSS %M KB" python ../analysis/interlock_challenge.py "${ARGS[@]}" --proof-out "$LOCAL/proof.json"
cp "$LOCAL/proof.json" "$ZKP_DIR/proof.json.part"
mv "$ZKP_DIR/proof.json.part" "$ZKP_DIR/proof.json"
