# The Verifiable Studio Beta 2 cluster. NAME=value lines, read by deploy/site.sh (IL_SITE=vcf-beta2); a variable set
# in the environment wins over its line here.

# The interlock board's nodes: their partition and reservation, and the board's programmer node, where no job of
# the stack runs (submit.sh excludes it) and while any job is there start.sh does not start. Three VMs as at Beta 1
# (in Slurm since 2026-12-12): the two tap nodes with 4 CPUs each, the programmer node with 8.
IL_BOARD_PARTITION=fpga
IL_BOARD_RESERVATION=fpga
IL_PROGRAMMER_NODE=fpga-prog

# The board's programming (board/prog.sbatch, on the programmer node): the programmer's id, the board's device in
# its chain, and the board's UART, the firmware's lines. The programmer is Beta 1's Embedded FlashPro5 (USB serial
# 00C3W93I; the JTAG id in its chain 0x0F8121CF, the MPF200T), the UART its serial port.
IL_PROGRAMMER_ID=E200C3W93I
IL_CHAIN_DEVICE=MPF200T
IL_UART=/dev/ttyUSB0

# The board's cabling (tap.sh): the node whose tap reaches the board's port 0 (the client side: the frontend, the
# timing sender), the node whose tap reaches port 1 (the server side: compute), and the tap device on both. The
# board is between the same two nodes as at Beta 1, the other way round from Beta 1's last cabling (board/check.sh,
# 2026-12-12: fpga-net-2 gets the syncs with DIR 0x0000 and the certificates, fpga-net-1 those with DIR 0xffff).
TAP_CLIENT_NODE=fpga-net-2
TAP_SERVER_NODE=fpga-net-1
TAP_DEV=fpga0

# The GPU node and its partition: the engine (eng.sbatch) and the timing stub (timing-stub.sbatch); the partition
# is the proof jobs' too.
IL_GPU_PARTITION=main
IL_GPU_NODE=b300-cc-1

# The proof jobs' node (verinf/zkp-prove.sbatch, verinf/zkp-positions.sbatch; unset: IL_GPU_NODE, empty: any node of
# IL_GPU_PARTITION). Here an H100 node: proofs ran faster there than on the B300 node (2026-12-11).
IL_ZKP_NODE=h100-sxm-1

# The proof jobs' CUDA toolkit (verinf/zkp-prove.sbatch: CUDA_HOME; empty: none set): the VerInf virtualenv's (the
# nodes have no nvcc).
IL_CUDA_HOME=$HOME/VerInf/venv/lib/python3.14/site-packages/nvidia/cu13

# Llama 4 Maverick's 4-bit GGUF, which the Maverick proofs are made from (verinf/zkp-enrol.sbatch,
# verinf/zkp-prove.sbatch): the directory of its shards on the scratch, where fetch.sbatch put the folder UD-Q4_K_XL/
# of unsloth/Llama-4-Maverick-17B-128E-Instruct-GGUF at 41032e5471dd6ea5b349062d978626215d6c5bba (2026-12-12).
IL_MAVERICK_GGUF=/scratch/$USER/models/Llama-4-Maverick-17B-128E-Instruct-GGUF/UD-Q4_K_XL

# llama.cpp's llama-server for the engine on the 4-bit GGUF above (deploy/llama-server.sh): llama.cpp 1579b02 (v1.1.1)
# built for CUDA (SASS for sm_90 and sm_103) against the CUDA 13.2.2 toolkit from PyPI, whose libraries the nodes lack
# (2026-12-14); the tokenizer files: Meta's, from RedHatAI/Llama-4-Maverick-17B-128E-Instruct-FP8 at
# 2d711ab90b3c085135df9c666bd72d3731d1eb89 (tokenizer.json, tokenizer_config.json, chat_template.jinja,
# special_tokens_map.json, generation_config.json: the same blobs as meta-llama's). 24 slots of 2048 tokens, as in the
# load test on four H100 (2026-12-15): more slots than its 16 clients, room for its longest request with its response
# (1,100 tokens). deploy/llamacpp/build.sh is that build's recipe, deploy/llamacpp/tokenizer.sh that fetch.
IL_LLAMACPP_SERVER=/scratch/$USER/mav-eng/gguf-engine/src/llama.cpp/build-cuda/bin/llama-server
IL_LLAMACPP_LIBS=/scratch/$USER/mav-eng/gguf-engine/tools/cuda-13.2.2/nvidia/cu13/lib
IL_LLAMACPP_TOKENIZER=/scratch/$USER/mav-eng/gguf-engine/meta-tok
IL_LLAMACPP_SLOTS=24
IL_LLAMACPP_SLOT_TOKENS=2048
# exchange.sh's engine job with ENGINE=llamacpp: as the load test's, four H100 on the H100 node (16 cores, 96G);
# not the B300 node, whose jobs were refused the scratch (the GGUF, the build) on 2026-12-15.
IL_LLAMACPP_NODE=h100-sxm-1
IL_LLAMACPP_GPUS=4
IL_LLAMACPP_CORES=16
IL_LLAMACPP_MEM=96G

# Where the Maverick proofs are made, kept and fetched (tens of GB each; the home holds 100 GiB): on the scratch
# (1024 GiB), which the proof job's node and the CPU jobs' see; the board's client node has to see it too (the
# frontend keeps the proofs there).
IL_MAVERICK_WORK=/scratch/$USER/ilstack-maverick

# The partition of the CPU jobs (empty: Slurm's default): cpu-job.sh's, rehearse.sh's load phases and verify, and
# verinf/zkp-verify-job.sh's, the checks of a proof.
IL_CPU_PARTITION=main

# Where compute reaches the engine: the GPU node's host name on the cluster network, and the engine's port; the
# engine listens there (eng.sbatch).
ENGINE_AT=b300-cc-1:8100

# The command that gives a job real-time priority, run first by the jobs on a pinned core (compute, the frontend,
# the timing sender and stub); empty: none at this location (neither the GPU node nor the board's nodes have
# rtprio-grant, and their jobs get no real-time priority: ulimit -r 0, chrt refused, no sudo).
IL_RTPRIO=

# The frontend's job keeps the board's client node awake (fe.sbatch): 1, one busy loop at the lowest priority beside
# the frontend for the life of the job; 0, none (a site without the line: none). Test setup only: an idle core of
# these VMs wakes slowly (stack_measurements.md).
IL_KEEP_AWAKE=1
