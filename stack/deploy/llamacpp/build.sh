#!/bin/bash
# Builds llama.cpp's llama-server with CUDA, for the engine with --engine llamacpp (the site's IL_LLAMACPP_SERVER and
# IL_LLAMACPP_LIBS), into a directory:
#
#     IL_SITE=<site> deploy/llamacpp/build.sh <dir>
#
# Started outside a Slurm job (on the login node), it runs itself in a CPU job of its own (deploy/cpu-job.sh, which
# has the settings; here 10 cores, 32G and 90 minutes unless CPU_JOB_CORES, CPU_JOB_MEM and CPU_JOB_TL say otherwise)
# and waits for it; inside a job (SLURM_JOB_ID) it builds there. No GPU is asked for or used: nvcc compiles for the
# GPUs below without one. The node needs git, gcc and g++, python3 with venv, and the web (GitHub, PyPI).
# What it pins (the build of 2026-12-14 that the engine served Llama 4 Maverick's 4-bit GGUF with on H100s):
#   llama.cpp   tag v1.1.1 of github.com/ggml-org/llama.cpp, which has to be commit LLAMACPP_COMMIT below
#   cmake       cmake and ninja from PyPI, in a virtualenv of their own (<dir>/tools/venv); the nodes have no cmake
#   CUDA        PyPI's cuda-toolkit with nvcc, cudart, cublas, cccl, crt and nvml, each part at its version below
#               (<dir>/tools/cuda-<version>); the nodes have no CUDA toolkit, and 13.0 and 13.1 do not compile against
#               Ubuntu 26.04's glibc headers (rsqrtf). A small .cu file is compiled first, so that such a clash shows
#               in seconds. CMake is given the versioned libraries (the PyPI layout has no unversioned libcudart.so)
#               and the linker the toolkit's library directory (-rpath-link): llama-server's last link needs it
#   GPUs        SASS for sm_90 (H100) and sm_103 (B300), no PTX, unless LLAMACPP_CUDA_ARCHITECTURES says otherwise
#               (CMake's list, e.g. 120a-real for an RTX PRO 6000; llama.cpp makes 12X into 12Xa itself); the CPU code
#               for any x86-64 (GGML_NATIVE off)
# Under <dir>: src/llama.cpp (the clone; its build in build-cuda, bin/ there: llama-server and its libraries), tools/,
# and log/ with the output of pip, nvcc, cmake and ninja. At run time llama-server needs the toolkit's lib directory on
# its library path. The last two lines are the site's settings for this build. Any failure: exit status 1 and a last
# line `build.sh: ...` (with the end of the step's log before it).
# Run again on the same directory it goes on from what is there: the virtualenv and the toolkit stay when complete
# (pip installs what is missing), the clone stays when at the commit and unchanged (another commit, or changed files,
# stop it), the build is ninja's incremental one with the same configuration.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LLAMACPP_TAG=v1.1.1
LLAMACPP_COMMIT=1579b02545274244eb159d204218d8dfab37baf0
LLAMACPP_URL=https://github.com/ggml-org/llama.cpp
CMAKE_VERSION=4.5.1
NINJA_VERSION=1.13.2
CUDA_VERSION=13.2.2
CUDA_PARTS=(nvidia-cuda-nvcc==13.2.86 nvidia-cuda-runtime==13.2.86 nvidia-cublas==13.4.1.3
            nvidia-cuda-cccl==13.2.86 nvidia-cuda-crt==13.2.86 nvidia-nvml-dev==13.2.86 nvidia-nvvm==13.2.86
            nvidia-cuda-nvrtc==13.2.86)
CUDA_ARCHITECTURES="${LLAMACPP_CUDA_ARCHITECTURES:-90-real;103-real}"     # the tested build's without the setting

say() { echo "build.sh: $*"; }
fail() { echo "build.sh: $*" >&2; exit 1; }
if [ $# -ne 1 ] || [ -z "$1" ]; then fail "usage: build.sh <dir>"; fi
DIR=$(realpath -m -- "$1")
if ! [[ "$CUDA_ARCHITECTURES" =~ ^[0-9]+[af]?(-real|-virtual)?(\;[0-9]+[af]?(-real|-virtual)?)*$ ]]; then
  fail "LLAMACPP_CUDA_ARCHITECTURES=$CUDA_ARCHITECTURES is no list of CUDA architectures (e.g. 90-real;103-real)"
fi
if [ -z "${SLURM_JOB_ID:-}" ]; then
  export CPU_JOB_CORES="${CPU_JOB_CORES:-10}" CPU_JOB_MEM="${CPU_JOB_MEM:-32G}" CPU_JOB_TL="${CPU_JOB_TL:-90}"
  export CPU_JOB_NAME="${CPU_JOB_NAME:-llamacpp-build}"
  exec "$HERE/../cpu-job.sh" "$HERE/build.sh" "$DIR"
fi
set -uo pipefail
step() {                        # step <log> <what failed> <command...>: the command's output into log/<log>
  local log=$DIR/log/$1 what=$2
  shift 2
  if ! "$@" > "$log" 2>&1; then
    tail -n 20 "$log" >&2
    fail "$what (its output: $log)"
  fi
}
mkdir -p "$DIR/src" "$DIR/tools" "$DIR/log" || fail "no directory $DIR"
START=$SECONDS
say "llama.cpp $LLAMACPP_TAG ($LLAMACPP_COMMIT) with CUDA $CUDA_VERSION for $CUDA_ARCHITECTURES into $DIR;" \
    "node $(hostname), $(nproc) cores"

# cmake and ninja
V=$DIR/tools/venv
if [ ! -x "$V/bin/pip" ]; then step venv.log "no virtualenv for cmake" python3 -m venv "$V"; fi
step pip-cmake.log "pip could not install cmake and ninja" \
  "$V/bin/pip" install -q --disable-pip-version-check "cmake==$CMAKE_VERSION" "ninja==$NINJA_VERSION"

# the CUDA toolkit; pip --target skips what is there, so an incomplete one is installed again from scratch
T=$DIR/tools/cuda-$CUDA_VERSION
C=$T/nvidia/cu13
if [ ! -x "$C/bin/nvcc" ] || [ ! -f "$C/include/nvml.h" ] || [ ! -f "$C/lib/libcublas.so.13" ]; then
  rm -rf -- "$T"
  step pip-cuda.log "pip could not install CUDA $CUDA_VERSION" "$V/bin/pip" install -q --disable-pip-version-check \
    --target "$T" "cuda-toolkit[nvcc,cudart,cublas,cccl,crt,nvml]==$CUDA_VERSION" "${CUDA_PARTS[@]}"
fi
mkdir -p "$DIR/tools/cutest" || fail "no directory $DIR/tools/cutest"
cat > "$DIR/tools/cutest/t.cu" <<'CU'
#include <cmath>
#include <cuda_fp16.h>
__global__ void k(float *x) { x[threadIdx.x] = rsqrtf(x[threadIdx.x]) + __half2float(__float2half(1.0f)); }
int main() { return 0; }
CU
GENCODE=()                      # the test's code for each architecture: SASS, or PTX for a -virtual one
for A in ${CUDA_ARCHITECTURES//;/ }; do
  N=${A%%-*}
  if [[ "$A" == *-virtual ]]; then GENCODE+=(-gencode "arch=compute_$N,code=compute_$N")
  else GENCODE+=(-gencode "arch=compute_$N,code=sm_$N"); fi
done
step nvcc-test.log "CUDA $CUDA_VERSION does not compile a small .cu file on this node" \
  "$C/bin/nvcc" "${GENCODE[@]}" -o "$DIR/tools/cutest/t" "$DIR/tools/cutest/t.cu"
say "CUDA: $("$C/bin/nvcc" --version | tail -n 1)"

# the source, at the commit and as it was cloned
S=$DIR/src/llama.cpp
if [ ! -d "$S/.git" ]; then
  rm -rf -- "$S"
  step git.log "could not clone $LLAMACPP_URL at $LLAMACPP_TAG" \
    git clone -q --depth 1 --branch "$LLAMACPP_TAG" "$LLAMACPP_URL" "$S"
fi
HEAD=$(git -C "$S" rev-parse HEAD 2>/dev/null)
if [ "$HEAD" != "$LLAMACPP_COMMIT" ]; then
  fail "$S is at ${HEAD:-no commit}, not $LLAMACPP_COMMIT ($LLAMACPP_TAG): remove it, or give another directory"
fi
if [ -n "$(git -C "$S" status --porcelain --untracked-files=no)" ]; then
  fail "$S has changed files (git status): remove it, or give another directory"
fi

# configure and build llama-server
B=$S/build-cuda
export PATH="$V/bin:$C/bin:$PATH"
step cmake.log "cmake could not configure the build" \
  cmake -S "$S" -B "$B" -G Ninja -DCMAKE_BUILD_TYPE=Release \
  -DGGML_CUDA=ON -DCMAKE_CUDA_ARCHITECTURES="$CUDA_ARCHITECTURES" -DGGML_CUDA_NO_VMM=ON \
  -DCMAKE_CUDA_COMPILER="$C/bin/nvcc" -DCUDAToolkit_ROOT="$C" \
  -DCUDA_CUDART="$C/lib/libcudart.so.13" -DCUDA_cudart_LIBRARY="$C/lib/libcudart.so.13" \
  -DCUDA_cublas_LIBRARY="$C/lib/libcublas.so.13" -DCUDA_cublasLt_LIBRARY="$C/lib/libcublasLt.so.13" \
  -DCMAKE_EXE_LINKER_FLAGS="-Wl,-rpath-link,$C/lib" -DCMAKE_SHARED_LINKER_FLAGS="-Wl,-rpath-link,$C/lib" \
  -DGGML_NATIVE=OFF -DLLAMA_OPENSSL=OFF -DLLAMA_USE_PREBUILT_UI=OFF -DLLAMA_BUILD_TESTS=OFF
BUILT=$SECONDS
step build.log "the build of llama-server failed" cmake --build "$B" -j "$(nproc)" --target llama-server
say "llama-server built in $((SECONDS - BUILT)) s"

# the result, without a GPU: its libraries all found with the toolkit's, its version
MISSING=$(LD_LIBRARY_PATH="$C/lib" ldd "$B/bin/llama-server" "$B/bin/libggml-cuda.so" 2>&1 | grep "not found")
if [ -n "$MISSING" ]; then echo "$MISSING" >&2; fail "llama-server lacks libraries with $C/lib on the library path"; fi
VERSION=$(CUDA_VISIBLE_DEVICES= LD_LIBRARY_PATH="$C/lib" "$B/bin/llama-server" --version 2>&1 |
          grep -E "^(version|built with)")
if [ -z "$VERSION" ]; then fail "$B/bin/llama-server --version printed no version"; fi
echo "$VERSION"
say "done in $((SECONDS - START)) s; the site's settings for this build:"
echo "IL_LLAMACPP_SERVER=$B/bin/llama-server"
echo "IL_LLAMACPP_LIBS=$C/lib"
