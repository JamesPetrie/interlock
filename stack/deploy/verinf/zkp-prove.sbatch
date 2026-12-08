#!/bin/bash
# One proof of one exported entry with VerInf's challenge driver, on one H100.
# Submitted by zkp-prove.py only, which sets ZKP_DIR (the call's directory:
# entry.json and driver.args, NUL-separated) and ILK_APP (the directory of
# ilk_crypto.py). The proof is written on node-local disk and copied to
# $ZKP_DIR/proof.json when the driver accepts it. The setup is il-int.sbatch's.
# The time limit below is zkp-prove.py's default; it passes ZKP_TL with --time.
#SBATCH -w h100-sxm-8-0
#SBATCH --gpus=1
#SBATCH -c 16
#SBATCH --mem=96G
#SBATCH --time=25
set -eo pipefail
: "${ZKP_DIR:?}" "${ILK_APP:?}"
export ILK_ENTRY=$ZKP_DIR/entry.json
LOCAL=$(mktemp -d /tmp/zkp-prove.XXXXXX)
trap 'exit 143' TERM
trap 'rm -f "$ILK_ENTRY"; rm -rf "$LOCAL"' EXIT

unset PYTHONPATH                          # the frontend's (deploy/dirs.sh), which this job inherits
. ~/VerInf/venv/bin/activate
export CUDA_HOME=$VIRTUAL_ENV/lib/python3.12/site-packages/nvidia/cu13
export PATH=$CUDA_HOME/bin:$HOME/.cargo/bin:$PATH
export TORCH_EXTENSIONS_DIR=$HOME/.cache/torch_extensions_il
export HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1
SRC=$HOME/VerInf-il
export LIGERO_VERIFY_PROOF=$SRC/verifier/target/release/verify_proof
export VERINF_MODEL=$HOME/models/Llama-2-7b-hf
export LIGERO_ELL=8192 LIGERO_KDEG=16384 LIGERO_NLIG=65536
export DEMO_SELF_POLICY=1

mapfile -d '' ARGS < "$ZKP_DIR/driver.args"
cd "$SRC/prover"
/usr/bin/time -f "WALL %e s, max RSS %M KB" python ../analysis/interlock_challenge.py "${ARGS[@]}" --proof-out "$LOCAL/proof.json"
cp "$LOCAL/proof.json" "$ZKP_DIR/proof.json.part"
mv "$ZKP_DIR/proof.json.part" "$ZKP_DIR/proof.json"
