#!/bin/bash
# The per-position terms of the bound (zkp-positions.py) on one GPU, no proof: for each <name>.tokens.json in
# ZKP_DIR, one process of zkp-positions.py --in-job, which leaves <name>.positions.txt next to it. Submitted by
# zkp-positions.py only, through deploy/submit.sh (the site's node for proofs), which sets ZKP_DIR (the call's
# directory) and ZKP_APP (the directory of zkp-positions.py). The environment is zkp-prove.sbatch's: the layout's
# VerInf clone, virtualenv and model (IL_VERINF, IL_VERINF_ENV, IL_MODEL), the site's IL_CUDA_HOME, the kernel
# directory per GPU type (TORCH_EXTENSIONS_DIR), the same Ligero settings. Exit status 0 only when every entry's
# checks hold.
# ZKP_DRIVER=maverick (zkp-positions.py's): zkp-positions.py --in-job-maverick, the Maverick driver's model and
# witness pass on the layout's IL_MAVERICK_GGUF (zkp-prove.sbatch's first step), with its Ligero settings; its
# temporary files on node-local disk.
# The time limit below is zkp-positions.py's default; it passes ZKP_TL with --time (and Maverick's cores and memory).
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
MODE=--in-job
if [ "${ZKP_DRIVER:-llama7b}" = maverick ]; then
  if [ -z "${IL_MAVERICK_GGUF:-}" ] || [ ! -e "$IL_MAVERICK_GGUF" ]; then
    echo "zkp-positions.sbatch: the layout's IL_MAVERICK_GGUF (the 4-bit GGUF) is ${IL_MAVERICK_GGUF:+not at }${IL_MAVERICK_GGUF:-unset}" >&2
    exit 1
  fi
  export LIGERO_K_DEG=16384 LIGERO_N_LIG=65536 LIGERO_T_QUERIES=54   # the Maverick driver's (zkp-prove.sbatch's)
  LOCAL=$(mktemp -d /tmp/zkp-positions.XXXXXX) || exit 1
  trap 'rm -rf "$LOCAL"' EXIT
  export TMPDIR=$LOCAL
  MODE=--in-job-maverick
fi

cd "$IL_VERINF/prover" || exit 1
status=0
for f in "$ZKP_DIR"/*.tokens.json; do
  echo "== ${f##*/} $(date -u +%H:%M:%S)"
  /usr/bin/time -f "WALL %e s, max RSS %M KB" python "$ZKP_APP/zkp-positions.py" "$MODE" "$f" \
    "${f%.tokens.json}.positions.txt" || status=1
done
exit $status
