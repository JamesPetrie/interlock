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
# disk and copied to $ZKP_DIR/proof.json when the driver has made it.
# The driver (analysis/interlock_challenge.py, either model) publishes the
# proof (VerInf's dump_proof: written to proof.json.part, fsynced, linked to
# proof.json, the .part unlinked), returns, prints its U line and then the line
# "[challenge] verifying with the independent Rust verifier", and then checks
# the proof with its own clone's verify_proof, in this job: for Maverick hours
# of CPU work with the GPU held. By default (ZKP_SELF_CHECK=0) the job takes
# the proof at that line, once proof.json is there and its .part gone: it ends
# the driver's process group (its own session: TERM, KILL after 15 s), waits
# until no process of it is left (the GPU's memory is freed with them) and
# exits 0; the stack's own check of the proof (zkp-verify.py) is its check.
# ZKP_SELF_CHECK=1: the driver's check runs to its end, as before. Either way
# a line says how the driver ended; exit status 0 with a proof, 1 without.
# torch builds the driver's CUDA extensions for the job's GPU, into
# TORCH_EXTENSIONS_DIR when the environment sets it, else into a directory per
# GPU type, so that jobs on different types do not rebuild each other's:
# ~/.cache/torch_extensions_il_sm<the compute capability nvidia-smi gives,
# less its dot>, or ~/.cache/torch_extensions_il when it gives none.
# With ZKP_DRIVER=maverick (zkp-prove.py's), the model is Llama 4 Maverick:
# the layout's IL_MAVERICK_GGUF, on the weight enrolment in IL_MAVERICK_ENROL
# (verinf/zkp-enrol.sbatch), which the job copies to node-local disk. Three
# runs, each ending the job with a line naming it when it fails: 1. the
# driver's witness pass on the entry's tokens, for Sz and the cold sweep time;
# 2. the admission report (interlock_challenge.py --admission-out), its egress
# bench on node-local disk; 3. the proof. Once step 3 has started, the job's
# copy of the enrolment, where the driver books the columns a proof opens, is
# copied back (also when the proof fails or the job is cancelled; not after
# a SIGKILL). The clone must have the Maverick path (the hook's branch) and a
# built verifier (the driver checks with its own clone's, after the proof):
# the job refuses at once without either.
# The time limit below is zkp-prove.py's default; it passes ZKP_TL with --time.
# Cores and memory below are the 7B defaults; zkp-prove.py passes ZKP_CPUS and
# ZKP_MEM when set, and the Maverick defaults always.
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
P3=                                                   # the driver's run that makes the proof: its process group
alive() {                                             # a process of that group is left (a zombie is not)
  [ -n "$P3" ] && ps -e -o pgid=,stat= 2>/dev/null | awk -v g="$P3" '$1 == g && $2 !~ /^Z/ { f = 1 } END { exit !f }'
}
stop_driver() {                                       # ends that group: TERM, KILL after 15 s, then waits it out
  local i
  [ -n "$P3" ] || return 0
  kill -TERM -- "-$P3" 2>/dev/null || :
  for ((i = 0; i < 15; i++)); do alive || break; sleep 1; done
  if alive; then kill -KILL -- "-$P3" 2>/dev/null || :; fi
  for ((i = 0; i < 30; i++)); do alive || break; sleep 1; done
}
SIGN='^\[challenge\] verifying with the independent Rust verifier'   # the driver's line after it published the proof
prove() {                       # prove ARGS: the driver with ARGS (its --proof-out is $LOCAL/proof.json); 0: a proof
  local log=$LOCAL/driver.log s=0 taken= follow
  : > "$log"
  setsid /usr/bin/time -f "WALL %e s, max RSS %M KB" python ../analysis/interlock_challenge.py "$@" \
    > "$log" 2>&1 < /dev/null &
  P3=$!                         # setsid execs in place (a background job of this shell leads no group): its pid
  tail -n +1 -f --pid="$P3" "$log" &                  # the driver's output into the job's, as it comes
  follow=$!
  if [ "$SELF" = 0 ]; then
    while alive; do
      if grep -q "$SIGN" "$log" && [ -f "$LOCAL/proof.json" ] && [ ! -e "$LOCAL/proof.json.part" ]; then
        taken=1; break
      fi
      sleep 2
    done
  fi
  [ -z "$taken" ] || stop_driver
  wait "$P3" || s=$?
  wait "$follow" || :
  P3=
  if [ -n "$taken" ]; then
    echo "zkp-prove.sbatch: proof taken once the driver had published it; the driver's own check of it left out" \
      "(ZKP_SELF_CHECK=0), its processes ended (status $s)$(command -v nvidia-smi > /dev/null &&
      echo "; GPU memory used now: $(nvidia-smi --query-gpu=memory.used --format=csv,noheader \
        ${CUDA_VISIBLE_DEVICES:+-i "${CUDA_VISIBLE_DEVICES%%,*}"} 2>&1 | head -1)")"
    return 0
  fi
  if [ "$s" = 0 ] && [ -f "$LOCAL/proof.json" ]; then
    echo "zkp-prove.sbatch: the driver ended by itself with the proof, its own check of it included" \
      "(ZKP_SELF_CHECK=$SELF)"
    return 0
  fi
  echo "zkp-prove.sbatch: the driver ended with status $s, no proof" >&2
  return 1
}
trap 'exit 143' TERM
trap 'stop_driver; rm -f "$ILK_ENTRY"; rm -rf "$LOCAL"' EXIT
SELF=${ZKP_SELF_CHECK:-0}
if [ "$SELF" != 0 ] && [ "$SELF" != 1 ]; then
  echo "zkp-prove.sbatch: no proof: ZKP_SELF_CHECK=$SELF is neither 0 (default) nor 1" >&2; exit 1
fi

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
export LIGERO_ELL=8192 LIGERO_KDEG=16384 LIGERO_NLIG=65536       # Llama-2-7b's driver's names (demo/demo_llama7b.py)
export LIGERO_K_DEG=16384 LIGERO_N_LIG=65536                     # the Maverick driver's (demo/demo_maverick_moe.py)
export DEMO_SELF_POLICY=1

mapfile -d '' ARGS < "$ZKP_DIR/driver.args"
cd "$SRC/prover"
if [ "${ZKP_DRIVER:-llama7b}" = maverick ]; then
  if [ ! -f "$SRC/verifier/target/release/verify_proof" ] || [ ! -x "$SRC/verifier/target/release/verify_proof" ]; then
    echo "zkp-prove.sbatch: no proof: the clone IL_VERINF=$SRC has no built verifier (verifier/target/release/verify_proof)" >&2; exit 1
  fi
  if ! grep -qF -- '"--maverick"' "$SRC/analysis/interlock_challenge.py" 2>/dev/null; then
    echo "zkp-prove.sbatch: no proof: the clone IL_VERINF=$SRC has no Maverick path (the hook's branch)" >&2; exit 1
  fi
  G=${IL_MAVERICK_GGUF:-} E=${IL_MAVERICK_ENROL:-}
  if [ -z "$G" ] || [ ! -e "$G" ]; then
    echo "zkp-prove.sbatch: no proof: the layout's IL_MAVERICK_GGUF (the 4-bit GGUF) is ${G:+not at }${G:-unset}" >&2; exit 1
  fi
  if [ -z "$E" ] || [ ! -f "$E/maverick.wcommit" ] || [ ! -f "$E/root" ]; then
    echo "zkp-prove.sbatch: no proof: no weight enrolment in ${E:-IL_MAVERICK_ENROL (unset)}; verinf/zkp-enrol.sbatch makes it, once" >&2; exit 1
  fi
  read -r ROOT < "$E/root" || :
  if ! [[ ${ROOT:-} =~ ^[0-9a-f]{64}$ ]]; then
    echo "zkp-prove.sbatch: no proof: $E/root is not one line of 64 hex digits" >&2; exit 1
  fi
  REQ= RSP= TQ=
  for ((i = 0; i + 1 < ${#ARGS[@]}; i++)); do
    case "${ARGS[i]}" in
      --request) REQ=${ARGS[i+1]} ;; --response) RSP=${ARGS[i+1]} ;; --t-queries) TQ=${ARGS[i+1]} ;;
    esac
  done
  export TMPDIR=$LOCAL LIGERO_T_QUERIES=$TQ           # the driver's temporary files go with $LOCAL
  umask 077
  WC=$LOCAL/maverick.wcommit                          # the job's copy: the driver books the opened columns in it
  if ! cp "$E/maverick.wcommit" "$WC"; then
    echo "zkp-prove.sbatch: no proof: the enrolment could not be copied to the node" >&2; exit 1
  fi
  STEP3=
  copy_back() {                                       # once, whenever step 3 was started
    [ -n "$STEP3" ] || return 0
    STEP3=
    if rm -f "$E/maverick.wcommit.part" && cp "$WC" "$E/maverick.wcommit.part" &&
        mv "$E/maverick.wcommit.part" "$E/maverick.wcommit"; then
      echo "zkp-prove.sbatch: the enrolment, with this proof's opened columns, copied back to $E"
    else
      echo "zkp-prove.sbatch: the enrolment was NOT copied back: $E/maverick.wcommit lacks this proof's opened columns" >&2
    fi
  }
  trap 'stop_driver; copy_back; rm -f "$ILK_ENTRY"; rm -rf "$LOCAL"' EXIT

  echo "zkp-prove.sbatch: step 1 (witness pass)"
  if ! [[ $REQ =~ ^[0-9]+(,[0-9]+)*$ && $RSP =~ ^[0-9]+(,[0-9]+)*$ ]]; then
    echo "zkp-prove.sbatch: step 1 (witness pass) failed: the driver arguments carry no token lists" >&2; exit 1
  fi
  printf '{"prompt": [%s], "continuation": [%s]}\n' "$REQ" "$RSP" > "$LOCAL/tokens.json"
  if ! /usr/bin/time -f "step 1: WALL %e s, max RSS %M KB" python ../demo/demo_maverick_full.py --from-gguf "$G" \
      --tokens "$LOCAL/tokens.json" --witness-only 2>&1 | tee "$LOCAL/step1.log"; then
    echo "zkp-prove.sbatch: step 1 (witness pass) failed" >&2; exit 1
  fi
  rm -f "$LOCAL/tokens.json"
  field() { grep -oE "$2" "$1" | tail -1 | grep -oE '[0-9.]+$'; }
  SZ=$(field "$LOCAL/step1.log" 'UI: Sz=[0-9]+') || SZ=
  CS=$(field "$LOCAL/step1.log" 'witness pass [0-9.]+') || CS=
  if [ -z "$SZ" ] || [ -z "$CS" ]; then
    echo "zkp-prove.sbatch: step 1 (witness pass) failed: its output gives no Sz or no witness pass time" >&2; exit 1
  fi

  echo "zkp-prove.sbatch: step 2 (admission report), Sz=$SZ, cold sweep ${CS} s"
  if ! /usr/bin/time -f "step 2: WALL %e s, max RSS %M KB" python ../analysis/interlock_challenge.py "${ARGS[@]}" \
      --admission-out "$LOCAL/admission.json" --from-gguf "$G" --weight-commitment "$WC" \
      --public-sz "$SZ" --egress-dir "$LOCAL" --cold-sweep-s "$CS"; then
    echo "zkp-prove.sbatch: step 2 (admission report) failed (a report the gate would refuse ends the job too)" >&2; exit 1
  fi
  if [ ! -s "$LOCAL/admission.json" ]; then
    echo "zkp-prove.sbatch: step 2 (admission report) failed: no report" >&2; exit 1
  fi

  echo "zkp-prove.sbatch: step 3 (proof)"
  STEP3=1
  if ! prove "${ARGS[@]}" --from-gguf "$G" --weight-commitment "$WC" --expected-weight-root "$ROOT" \
      --public-sz "$SZ" --admission-report "$LOCAL/admission.json" --proof-out "$LOCAL/proof.json"; then
    copy_back
    echo "zkp-prove.sbatch: step 3 (proof) failed: no proof" >&2; exit 1
  fi
  copy_back
  cp "$LOCAL/proof.json" "$ZKP_DIR/proof.json.part"
  mv "$ZKP_DIR/proof.json.part" "$ZKP_DIR/proof.json"
  exit 0
fi
if ! prove "${ARGS[@]}" --proof-out "$LOCAL/proof.json"; then
  echo "zkp-prove.sbatch: the proof failed: no proof" >&2; exit 1
fi
cp "$LOCAL/proof.json" "$ZKP_DIR/proof.json.part"
mv "$ZKP_DIR/proof.json.part" "$ZKP_DIR/proof.json"
