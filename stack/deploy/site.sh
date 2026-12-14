# Sourced by dirs.sh, submit.sh, cpu-job.sh, fetch.sbatch, verinf/zkp-verify-job.sh, board/program.sh and
# board/prog.sbatch: the settings of the location the stack runs at, then the stack's own layout. IL_SITE names the
# location: deploy/sites/<IL_SITE>.sh, or a site file elsewhere (a value with a /). There is no default. A site file
# holds NAME=value lines (comments and blank lines aside); a variable set before sourcing, empty or not, wins over its
# line, so that one run can override a node. The site file says what each of its names is for. Then the layout, each
# set before sourcing overrides:
#   IL_ENV         the stack's virtualenv (default ~/ilstack/env)
#   IL_RUN         the run directory: job output, logs (default ~/ilstack/run)
#   IL_KEYS        the key directory (default ~/ilstack/keys)
#   IL_MODEL       the model's directory: the engine's and the prover's (default ~/models/Llama-2-7b-hf)
#   IL_VERINF      the VerInf clone the proofs are made and checked with (default ~/VerInf-il)
#   IL_VERINF_ENV  the virtualenv the proof jobs run in (default ~/VerInf/venv)
#   IL_MAVERICK_GGUF   Llama 4 Maverick's 4-bit GGUF the Maverick proofs are made from: a file, one shard of a set, or
#                  a directory of shards (no default: the Maverick proof jobs refuse without it)
#   IL_MAVERICK_ENROL  the directory of the Maverick weight enrolment, made once by verinf/zkp-enrol.sbatch:
#                  maverick.wcommit (the prover's seed among it: mode 0600, never printed or copied into logs or
#                  records) and root (its weight root, one line of hex); the directory is 0700 (default
#                  ~/ilstack/maverick-enrolment)
#   IL_MAVERICK_WORK   where the Maverick proofs (tens of GB each) are made, kept and fetched: under it zkp-work
#                  (zkp-prove.py's ZKP_WORK), proofs (the frontend's) and vproofs (verify's), one file system, so
#                  that a proof is linked, not copied (default empty: the home's places, as for Llama-2-7b's)
#   IL_FPE         FlashPro Express, the board's programming tool, on the programmer node (default ~/fpe/Libero)
# Everything it sets is exported, IL_SITE too (a relative path as an absolute one), so that jobs submitted from here
# find the same. Returns 1 with one line on standard error when IL_SITE is unset or names no site file, or a line of
# the file is no NAME=value.
_site_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/sites"
case "${IL_SITE:-}" in
  /*)  _site_file=$IL_SITE ;;
  */*) _site_file=$IL_SITE
       if [ -f "$_site_file" ]; then                 # absolute from here on: a job reads it from another directory
         _site_file="$(cd "$(dirname "$_site_file")" && pwd)/$(basename "$_site_file")"
         IL_SITE=$_site_file
       fi ;;
  ?*)  _site_file="$_site_dir/$IL_SITE.sh" ;;
  *)   _site_file= ;;
esac
if [ -z "$_site_file" ] || [ ! -f "$_site_file" ]; then
  _site_names=$(cd "$_site_dir" 2>/dev/null && for f in *.sh; do if [ -f "$f" ]; then printf '%s ' "${f%.sh}"; fi; done)
  _site_names=${_site_names% }
  if [ -n "${IL_SITE:-}" ]; then _site_why="IL_SITE=$IL_SITE names no site file"; else _site_why="IL_SITE is not set"; fi
  echo "site.sh: $_site_why; set it to a site of deploy/sites (${_site_names:-none there}) or to a site file's path" >&2
  unset _site_dir _site_file _site_names _site_why
  return 1
fi
_site_n=0
while IFS= read -r _site_line || [ -n "$_site_line" ]; do
  _site_n=$((_site_n + 1))
  _site_line="${_site_line#"${_site_line%%[![:space:]]*}"}"         # less its leading blanks
  case "$_site_line" in ''|'#'*) continue ;; esac
  _site_name=${_site_line%%=*}
  case "$_site_name" in
    "$_site_line"|''|[0-9]*|*[!A-Za-z0-9_]*)
      echo "site.sh: $_site_file:$_site_n is not a NAME=value line" >&2
      unset _site_dir _site_file _site_n _site_line _site_name
      return 1 ;;
  esac
  if [ -z "${!_site_name+set}" ]; then
    eval "$_site_line"
  fi
  export "$_site_name"
done < "$_site_file"
export IL_SITE
unset _site_dir _site_file _site_n _site_line _site_name
export IL_ENV="${IL_ENV:-$HOME/ilstack/env}"
export IL_RUN="${IL_RUN:-$HOME/ilstack/run}"
export IL_KEYS="${IL_KEYS:-$HOME/ilstack/keys}"
export IL_MODEL="${IL_MODEL:-$HOME/models/Llama-2-7b-hf}"
export IL_VERINF="${IL_VERINF:-$HOME/VerInf-il}"
export IL_VERINF_ENV="${IL_VERINF_ENV:-$HOME/VerInf/venv}"
export IL_MAVERICK_GGUF="${IL_MAVERICK_GGUF:-}"
export IL_MAVERICK_ENROL="${IL_MAVERICK_ENROL:-$HOME/ilstack/maverick-enrolment}"
export IL_MAVERICK_WORK="${IL_MAVERICK_WORK:-}"
export IL_FPE="${IL_FPE:-$HOME/fpe/Libero}"
