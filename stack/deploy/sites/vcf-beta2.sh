# The Verifiable Studio Beta 2 cluster. NAME=value lines, read by deploy/site.sh (IL_SITE=vcf-beta2); a variable set
# in the environment wins over its line here.

# The interlock board's nodes: their partition and reservation, and the board's programmer node, where no job of
# the stack runs (submit.sh excludes it) and while any job is there start.sh does not start. Empty: not known here
# yet (the board's nodes are not in Slurm yet); the board's jobs then go to the default partition, with no
# reservation and no node excluded, and program.sh refuses to run.
IL_BOARD_PARTITION=
IL_BOARD_RESERVATION=
IL_PROGRAMMER_NODE=

# The board's programming (board/prog.sbatch, on the programmer node): the programmer's id, the board's device in
# its chain, and the board's UART, the firmware's lines. The device is the board's own; the programmer and the UART
# are not known here yet (empty: prog.sbatch refuses to run).
IL_PROGRAMMER_ID=
IL_CHAIN_DEVICE=MPF200T
IL_UART=

# The board's cabling (tap.sh): the node whose tap reaches the board's port 0 (the client side: the frontend, the
# timing sender), the node whose tap reaches port 1 (the server side: compute), and the tap device on both. The
# board comes back between the same two nodes as at Beta 1; these are Beta 1's values, not seen here yet
# (board/check.sh tells which node gets which side).
TAP_CLIENT_NODE=fpga-net-1
TAP_SERVER_NODE=fpga-net-2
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

# The partition of the CPU jobs (empty: Slurm's default): cpu-job.sh's, rehearse.sh's load phases and verify, and
# verinf/zkp-verify-job.sh's, the checks of a proof.
IL_CPU_PARTITION=main

# Where compute reaches the engine: the GPU node's host name on the cluster network, and the engine's port; the
# engine listens there (eng.sbatch).
ENGINE_AT=b300-cc-1:8100

# The command that gives a job real-time priority, run first by the jobs on a pinned core (compute, the frontend,
# the timing sender and stub); empty: none at this location (the GPU node has no rtprio-grant and its jobs get no
# real-time priority).
IL_RTPRIO=
