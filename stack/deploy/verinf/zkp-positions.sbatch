#!/bin/bash
# The per-position terms of the bound (zkp-positions.py) on one GPU, no proof: for each <name>.tokens.json in
# ZKP_DIR, one process of zkp-positions.py --in-job, which leaves <name>.positions.txt next to it. Submitted by
# zkp-positions.py only, through deploy/submit.sh (the site's node for proofs), which sets ZKP_DIR (the call's
# directory) and ZKP_APP (the directory of zkp-positions.py). The environment is zkp-prove.sbatch's: the layout's
# VerInf clone, virtualenv and model (IL_VERINF, IL_VERINF_ENV, IL_MODEL), the site's IL_CUDA_HOME, the kernel
# directory per GPU type (TORCH_EXTENSIONS_DIR), the same Ligero settings. Exit status 0 only when every entry's
# checks hold.
# The time limit below is zkp-positions.py's default; it passes ZKP_TL with --time.
#SBATCH --gpus=1
#SBATCH -c 16
#SBATCH --mem=96G
#SBATCH --time=20
if [ "${IL_SUBMITTED:-}" != zkp-positions.sbatch ]; then
  echo "zkp-positions.sbatch: submitted by zkp-positions.py only, through deploy/submit.sh (the site's node for proofs)" >&2
  exit 1
fi
set -o pipefail
: "${ZKP_DIR:?}" "${ZKP_APP:?}" "${IL_VERINF:?}" "${IL_VERINF_ENV:?}" "${IL_MODEL:?}"
trap 'exit 143' TERM

unset PYTHONPATH LIGERO_DUMP_PROOF        # the caller's (deploy/dirs.sh); forward-only takes no proof file
. "$IL_VERINF_ENV/bin/activate" || exit 1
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
export VERINF_MODEL=$IL_MODEL
export LIGERO_ELL=8192 LIGERO_KDEG=16384 LIGERO_NLIG=65536

cd "$IL_VERINF/prover" || exit 1
status=0
for f in "$ZKP_DIR"/*.tokens.json; do
  echo "== ${f##*/} $(date -u +%H:%M:%S)"
  /usr/bin/time -f "WALL %e s, max RSS %M KB" python "$ZKP_APP/zkp-positions.py" --in-job "$f" \
    "${f%.tokens.json}.positions.txt" || status=1
done
exit $status
