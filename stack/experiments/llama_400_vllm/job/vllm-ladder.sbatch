#!/bin/bash
# GPU job (the user's go of 2026-12-17: one job on four H100 of h100-sxm-1 and one on four A100 of a100-1, about 60 min
# each, no retry): vLLM with Maverick's 4-bit copy made for vLLM (RedHatAI/Llama-4-Maverick-17B-128E-Instruct-
# quantized.w4a16 at 68499af, compressed-tensors W4A16, group 128), the engine alone, tensor parallel 4, through the
# stack's VllmEngine (the mirror ~/ilstack/stack, as it is), driven by load_vllm_ladder.py from the shared ShareGPT
# request list read as vLLM 0.35 reads it (REQS, gen_sharegpt.py, T_MAX 4096): two lone baseline requests, then closed-loop stages of 4, 16, 64, 256 and 512
# parallel requests, 360 s each with a drain of at most 120 s, shortened equally if the load leaves too little time
# (the tool ends 150 s before the limit).
# vLLM settings changed from its defaults (engine built in-process, AsyncLLMEngine): tensor_parallel_size 4,
# max_model_len 8192 (the model's own is far longer), language_model_only (no vision tower), max_num_seqs 512 (default
# here 128), max_num_batched_tokens 8192 (default here 2048; vllm serve's default on these cards); the samplers:
# VLLM_LOG_STATS_INTERVAL 5 (default 10); sampling: greedy, ignore_eos (the stack's, for packets), output_kind DELTA
# (the tool's). Not set: gpu_memory_utilization (vLLM 0.35's default: the extensible KV cache, sized after warmup).
# Submit: sbatch -J mge-vllm-h100 -w h100-sxm-1 vllm-ladder.sbatch   |   sbatch -J mge-vllm-a100 -w a100-1 vllm-ladder.sbatch
#SBATCH -p main
#SBATCH --gpus=4
#SBATCH -c 32
#SBATCH --mem=512G
#SBATCH --time=01:00:00
#SBATCH -o %x-%j.out
set -uo pipefail
L=/scratch/$USER/mav-eng/load
M=/scratch/$USER/models/Llama-4-Maverick-17B-128E-Instruct-quantized.w4a16
REQS=$L/requests-sharegpt-vllm-t4096.jsonl
O=$L/out/vllm-ladder-$(hostname -s)-$SLURM_JOB_ID
mkdir -p "$O"
export VLLM_USE_FLASHINFER_SAMPLER=0 HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 VLLM_LOG_STATS_INTERVAL=5
T0=$(date +%s)
END=$(( T0 + 3600 - 150 ))
GPUS=$(nvidia-smi -L | wc -l)
echo "node $(hostname -s) start $(date -u +%FT%TZ) gpus ${CUDA_VISIBLE_DEVICES:-?} ($GPUS); out $O"
[ "$GPUS" = 4 ] || { echo "$GPUS GPUs in the job, 4 wanted; nothing started"; exit 1; }
nvidia-smi --query-gpu=index,name,memory.used,memory.total,driver_version,compute_cap,power.limit,clocks.max.sm,clocks.max.mem --format=csv,noheader
echo "== nvidia-smi topo -m"; nvidia-smi topo -m
echo "== nvidia-smi nvlink -s"; nvidia-smi nvlink -s
~/ilstack/env/bin/python -c "import vllm, torch; print('vllm', vllm.__version__, 'torch', torch.__version__)"
sha256sum "$REQS" ~/mav-eng/load/load_vllm_ladder.py | sed "s|/.*/||"
timeout $(( END - $(date +%s) )) ~/ilstack/env/bin/python ~/mav-eng/load/load_vllm_ladder.py ~/ilstack/stack "$M" \
  /scratch/$USER/mav-eng/gguf-engine/meta-tok "$REQS" "$O" --tp 4 --live 460 \
  --engine-arg max_model_len=8192 --engine-arg language_model_only=true --engine-arg max_num_seqs=512 \
  --engine-arg max_num_batched_tokens=8192 --levels 4,16,64,256,512 --seconds 360 --drain 120 --packet 359 \
  --fit-until "$END" > "$O/engine.log" 2>&1
echo "load_vllm_ladder exit $? at $(date -u +%T)"
grep -E "^(engine up|KV cache|GUARD|stages|BASELINE|STAGE|RESULT|less than|the request list)" "$O/engine.log"
grep -E "WNA16|[Mm]arlin|MoE.*(backend|kernel|method)|[Uu]sing .*(backend|[Kk]ernel)|Loading weights took|Model loading took|Available KV cache|GPU KV cache size|Maximum concurrency|Graph capturing|Free memory on device|Extended KV cache|init engine" "$O/engine.log" | cut -c1-400 | sort -u | head -40
nvidia-smi --query-gpu=index,memory.used,memory.total --format=csv,noheader
# check_served.py and the compression of served.txt (hundreds of MB) run afterwards in a CPU job
echo "end $(date -u +%FT%TZ)"
