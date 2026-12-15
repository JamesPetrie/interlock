# Sourced by eng.sbatch (ENGINE=llamacpp) and engine-load/engine-load.sbatch, after dirs.sh: llama.cpp's llama-server
# in the job, on loopback, serving a GGUF file to the stack's LlamaCppEngine. From the site's settings (site.sh):
# IL_LLAMACPP_SERVER the binary, IL_LLAMACPP_LIBS the libraries put first on its library path, IL_LLAMACPP_GGUF the
# file (a file, the first shard of a set, or a directory of one set's shards), IL_LLAMACPP_SLOTS and
# IL_LLAMACPP_SLOT_TOKENS its slots and the tokens of context of each, IL_LLAMACPP_ARGS further options. Settings of a
# run (environment): LLAMACPP_PORT (default 20000 + the job id's last four digits: a node others use too),
# LLAMACPP_WAIT (the seconds the model may take to load, default 900).
#   llama_server_start LOG   checks the settings, starts the server with its output in LOG, prints its command line,
#                            waits until /health answers 200 and prints the time it took and, where nvidia-smi is,
#                            the memory in use on each GPU; sets LLAMACPP_PID and LLAMACPP_URL. Returns 1 with one
#                            line on standard error when a setting is wrong, the server ends while loading, or it is
#                            not ready in time (then it is stopped).
#   llama_server_stop        stops it by its pid (TERM, then KILL after 30 s) and says so; nothing once it is stopped.
# The options besides the slots: --no-context-shift, so that a response that outgrows its slot fails instead of
# losing its beginning; -sps 0, so that a new response takes an empty or the least recently used slot, never one by a
# shared prompt beginning: with more slots than responses at once it never takes the slot of a response between its
# packets (the adapter's later requests of a response name its slot); -cram 0, no copies of slots' states in host
# memory; -ngl all -fit off -sm layer, every layer on the GPUs, split by layers over all of the job's, the settings as
# given and not fitted to the memory (a CPU build reads them and runs on the CPU); -lm none, the file read without
# a memory map; --metrics, the /metrics the load tool samples; -t 8 threads.
llama_server_start() {
  local log=$1 gguf= n=${IL_LLAMACPP_SLOTS:-} per=${IL_LLAMACPP_SLOT_TOKENS:-} wait=${LLAMACPP_WAIT:-900} t0 s
  local -a shards extra
  local port=${LLAMACPP_PORT:-$((20000 + ${SLURM_JOB_ID:-$$} % 10000))}
  if [ -z "${IL_LLAMACPP_SERVER:-}" ] || [ ! -x "$IL_LLAMACPP_SERVER" ]; then
    echo "llama-server.sh: the site's IL_LLAMACPP_SERVER (llama-server) is ${IL_LLAMACPP_SERVER:+not an executable file: }${IL_LLAMACPP_SERVER:-unset}" >&2
    return 1
  fi
  if [ -d "${IL_LLAMACPP_GGUF:-}" ]; then
    shards=("$IL_LLAMACPP_GGUF"/*-00001-of-*.gguf)
    [ -f "${shards[0]}" ] || shards=("$IL_LLAMACPP_GGUF"/*.gguf)
    if [ "${#shards[@]}" -eq 1 ] && [ -f "${shards[0]}" ]; then gguf=${shards[0]}; fi
  elif [ -f "${IL_LLAMACPP_GGUF:-}" ]; then
    gguf=$IL_LLAMACPP_GGUF
  fi
  if [ -z "$gguf" ]; then
    echo "llama-server.sh: IL_LLAMACPP_GGUF is ${IL_LLAMACPP_GGUF:+not a GGUF file, nor a directory of one set of shards: }${IL_LLAMACPP_GGUF:-unset}" >&2
    return 1
  fi
  for s in "IL_LLAMACPP_SLOTS=$n" "IL_LLAMACPP_SLOT_TOKENS=$per" "LLAMACPP_WAIT=$wait" "LLAMACPP_PORT=$port"; do
    case "${s#*=}" in
      ''|*[!0-9]*|0*) echo "llama-server.sh: $s is not a whole number above 0" >&2; return 1 ;;
    esac
  done
  read -ra extra <<< "${IL_LLAMACPP_ARGS:-}"      # split at blanks, not globbed
  LLAMACPP_URL=http://127.0.0.1:$port
  local -a line=(-m "$gguf" --host 127.0.0.1 --port "$port" -np "$n" -c $((n * per)) --no-context-shift -sps 0
                 -cram 0 -ngl all -fit off -sm layer -lm none --metrics -t 8 "${extra[@]}")
  echo "llama-server: $IL_LLAMACPP_SERVER ${line[*]} (output in $log)"
  t0=$(date +%s)
  if [ -n "${IL_LLAMACPP_LIBS:-}" ]; then
    LD_LIBRARY_PATH="$IL_LLAMACPP_LIBS${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" "$IL_LLAMACPP_SERVER" "${line[@]}" > "$log" 2>&1 &
  else
    "$IL_LLAMACPP_SERVER" "${line[@]}" > "$log" 2>&1 &
  fi
  LLAMACPP_PID=$!
  until curl -sf --max-time 5 -o /dev/null "$LLAMACPP_URL/health"; do
    if ! kill -0 "$LLAMACPP_PID" 2>/dev/null; then
      wait "$LLAMACPP_PID"
      echo "llama-server.sh: llama-server ended while loading, status $? (its output: $log)" >&2
      LLAMACPP_PID=
      return 1
    fi
    if [ $(($(date +%s) - t0)) -ge "$wait" ]; then
      echo "llama-server.sh: llama-server not ready after $wait s (LLAMACPP_WAIT; its output: $log)" >&2
      llama_server_stop > /dev/null
      return 1
    fi
    sleep 2
  done
  echo "llama-server ready after $(($(date +%s) - t0)) s: pid $LLAMACPP_PID at $LLAMACPP_URL"
  if command -v nvidia-smi > /dev/null && s=$(nvidia-smi --query-gpu=index,memory.used,memory.total \
                                                 --format=csv,noheader 2>/dev/null); then
    printf '%s\n' "$s" | sed 's/^/  GPU /'
  fi
  return 0
}

llama_server_stop() {
  local p=${LLAMACPP_PID:-} i
  if [ -z "$p" ]; then return 0; fi
  LLAMACPP_PID=
  if kill -0 "$p" 2>/dev/null; then
    kill -TERM "$p" 2>/dev/null
    for ((i = 0; i < 300; i++)); do
      kill -0 "$p" 2>/dev/null || break
      sleep 0.1
    done
    if kill -0 "$p" 2>/dev/null; then kill -KILL "$p" 2>/dev/null; fi
    echo "llama-server (pid $p) stopped"
  else
    echo "llama-server (pid $p) had ended"
  fi
  wait "$p" 2>/dev/null
  return 0
}
