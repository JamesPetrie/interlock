#!/bin/bash
# CPU job after a vLLM ladder job ($1 = its job id): check_served.py on its served.txt (packets of 359), then served.txt
# compressed (gzip -9 -n, the original removed) and the sizes listed.
#SBATCH -J post-ladder
#SBATCH -p main
#SBATCH -w rtx-cc-4
#SBATCH -c 2
#SBATCH --mem=8G
#SBATCH --time=00:30:00
#SBATCH -o %x-%j.out
set -uo pipefail
O=$(ls -d /scratch/$USER/mav-eng/load/out/vllm-ladder-*-"$1")
echo "run $(basename "$O")"
~/ilstack/env/bin/python -I ~/mav-eng/load/check_served.py "$O/served.txt" 359
gzip -9 -n "$O/served.txt" && ls -l "$O" | awk '{print $5, $9}'
sha256sum "$O/served.txt.gz" | sed "s|$O/||"
