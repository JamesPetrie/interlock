#!/bin/bash
# Fetches Llama 4 Maverick's tokenizer files, the directory the engine's --model names with --engine llamacpp (the
# site's IL_LLAMACPP_TOKENIZER), into a directory, in a CPU job: deploy/fetch.sbatch, submitted with deploy/submit.sh,
# which checks each file against the hub's list at the commit:
#
#     IL_SITE=<site> deploy/llamacpp/tokenizer.sh <dir> [sbatch options]
#
# The files come from RedHatAI's open FP8 copy of the model at one commit: Meta's own repositories are gated, and these
# five files there are the same git blobs as Meta's (the hub's tree API, checked 2026-12-14). The job's defaults here
# are 2 cores, 4G and 15 minutes; the caller's sbatch options come after them, so they win. FETCH_CHECK_ONLY=1 only
# checks what is in <dir> (fetch.sbatch's header); the other FETCH_* settings are this script's.
# The token is hf's own lookup, as with fetch.sbatch; the repository is open and needs none.
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO=RedHatAI/Llama-4-Maverick-17B-128E-Instruct-FP8
REVISION=2d711ab90b3c085135df9c666bd72d3731d1eb89
FILES="tokenizer.json tokenizer_config.json chat_template.jinja special_tokens_map.json generation_config.json"
if [ $# -lt 1 ] || [ -z "$1" ]; then echo "tokenizer.sh: usage: tokenizer.sh <dir> [sbatch options]" >&2; exit 1; fi
DIR=$(realpath -m -- "$1")
shift
CHECK_ONLY=${FETCH_CHECK_ONLY:-0}
for v in ${!FETCH_@}; do unset "$v"; done
export FETCH_REPO=$REPO FETCH_REVISION=$REVISION FETCH_DIR=$DIR FETCH_INCLUDE=$FILES FETCH_CHECK_ONLY=$CHECK_ONLY
exec "$HERE/../submit.sh" fetch.sbatch -c 2 --mem=4G --time=00:15:00 "$@"
