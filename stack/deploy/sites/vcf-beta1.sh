# The VCF beta1 cluster. NAME=value lines, read by deploy/site.sh (IL_SITE=vcf-beta1); a variable set in the
# environment wins over its line here.

# The interlock board's nodes: their partition and reservation, and the board's programmer node, where no job of
# the stack runs (submit.sh excludes it) and while any job is there start.sh does not start.
IL_BOARD_PARTITION=fpga
IL_BOARD_RESERVATION=fpga
IL_PROGRAMMER_NODE=fpga-prog

# The board's programming (board/prog.sbatch, on the programmer node): the programmer's id, the board's device in
# its chain, and the board's UART, the firmware's lines.
IL_PROGRAMMER_ID=E200C3W93I
IL_CHAIN_DEVICE=MPF200T
IL_UART=/dev/ttyUSB0

# The board's cabling (tap.sh): the node whose tap reaches the board's port 0 (the client side: the frontend, the
# timing sender), the node whose tap reaches port 1 (the server side: compute), and the tap device on both.
TAP_CLIENT_NODE=fpga-net-1
TAP_SERVER_NODE=fpga-net-2
TAP_DEV=fpga0

# The GPU node and its partition: the engine (eng.sbatch), the proof jobs (verinf/zkp-prove.sbatch) and the timing
# stub (timing-stub.sbatch).
IL_GPU_PARTITION=main
IL_GPU_NODE=h100-sxm-8-0

# The proof jobs' CUDA toolkit (verinf/zkp-prove.sbatch: CUDA_HOME; empty: none set): the VerInf virtualenv's.
IL_CUDA_HOME=$HOME/VerInf/venv/lib/python3.12/site-packages/nvidia/cu13

# The partition of the CPU jobs (empty: Slurm's default): cpu-job.sh's, rehearse.sh's load phases and verify, and
# verinf/zkp-verify-job.sh's, the checks of a proof.
IL_CPU_PARTITION=main

# Where compute reaches the engine: the GPU node's address on the cluster network, and the engine's port; the
# engine listens there (eng.sbatch).
ENGINE_AT=10.20.10.27:8100

# The command that gives a job real-time priority, run first by the jobs on a pinned core (compute, the frontend,
# the timing sender and stub); empty: none at this location. Here the admins' helper, which lets the job use
# real-time priority up to 50.
IL_RTPRIO="sudo -n rtprio-grant"
