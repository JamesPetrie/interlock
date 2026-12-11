#!/bin/bash
# Fetches a repository of the Hugging Face hub, or the files of it that patterns select, at one commit into a
# directory, then checks every one of those files against the hub's list of them at that commit: its size, and its
# sha256 (a file in LFS: the large ones) or its git blob sha1 (the others). A CPU job; deploy/submit.sh submits it to
# the site's CPU partition:
#
#     IL_SITE=<site> FETCH_REPO=<owner/name> FETCH_REVISION=<commit> FETCH_DIR=<dir> \
#         deploy/submit.sh fetch.sbatch [sbatch options]
#
# A wrong setting stops the job with one line before the hub is asked.
# Settings (environment):
#   FETCH_REPO        the repository: owner/name, a model's
#   FETCH_REVISION    the commit: its 40 hex digits, no branch or tag, so that every run fetches and checks the same
#   FETCH_DIR         the directory the files go into, an absolute path; made when not there
#   FETCH_INCLUDE     the files to fetch: glob patterns separated by blanks, each as hf download's --include takes it
#                     (a * matches across /, a pattern ending in / takes a folder); unset or empty: the whole repository
#   FETCH_STREAMS     the downloads at a time (default 4): one file at a time, in that many streams
#   FETCH_CHECK_ONLY  1: no fetching, only the check of what is in FETCH_DIR (default 0)
# The transfer is hf download's, from the virtualenv (IL_ENV); the token is hf's own lookup (HF_TOKEN, else the file
# `hf auth login` writes), none is taken here. When the hub refuses the repository or its files (HTTP 401 or 403, a
# gated one without access) the last line says so and nothing is fetched; the check alone needs no access.
# A second run fetches only what is not there yet: hf download skips a file it fetched at this commit and that has
# not been changed since; a file removed or changed is fetched again, and a file that was being fetched when a run
# ended starts over (what such files left behind is removed at the start). A file the check after a fetch finds of a
# wrong size or hash is removed (a file of the hub's list, inside FETCH_DIR; a path in the list that is not inside it
# stops the job before anything is fetched or checked), and the last line says to submit the job again, which fetches
# it; a check alone removes nothing. One job per FETCH_DIR at a time: once the hub has answered, the job holds a lock
# in FETCH_DIR/.cache until it ends. The line before the last gives the job's peak memory, page cache included: the
# memory.peak of its cgroup (cgroup v2), where the kernel has it.
# hf's data stays in FETCH_DIR/.cache, never in the home: hf download's own (.cache/huggingface: the file list, a
# metadata file per file fetched, the files being fetched), Xet's (.cache/xet, HF_XET_CACHE: its shard cache, at most
# 16 GB, and logs; its chunk cache is off) and the hub cache's (.cache/hub, HF_HUB_CACHE).
# The cores, memory and time limit below are the job's defaults; whoever submits it gives others on sbatch's command
# line (-c, --mem, -t there win over these). The check hashes on all the job's cores; Xet's download buffers are
# capped at 4 GB. The time limit is sized for a few hundred GB fetched in one stream, then their check; a job that
# runs out of time is submitted again and goes on.
#SBATCH --job-name=ilstack-fetch
#SBATCH -c 8
#SBATCH --mem=16G
#SBATCH --time=04:00:00

say() { echo "fetch.sbatch: $*"; }
settings() {                    # prints what is wrong with the settings and returns 1, else nothing
  local v
  for v in ${!FETCH_@}; do
    case "$v" in
      FETCH_REPO|FETCH_REVISION|FETCH_DIR|FETCH_INCLUDE|FETCH_STREAMS|FETCH_CHECK_ONLY) ;;
      *) echo "$v is not a setting of fetch.sbatch (FETCH_REPO, FETCH_REVISION, FETCH_DIR, FETCH_INCLUDE," \
              "FETCH_STREAMS, FETCH_CHECK_ONLY)"; return 1 ;;
    esac
  done
  if [ -z "${FETCH_REPO:-}" ]; then echo "FETCH_REPO is not set: the repository, owner/name"; return 1; fi
  if ! [[ $FETCH_REPO =~ ^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$ ]]; then
    echo "FETCH_REPO=$FETCH_REPO is not owner/name"; return 1
  fi
  if [ -z "${FETCH_REVISION:-}" ]; then echo "FETCH_REVISION is not set: the commit, its 40 hex digits"; return 1; fi
  if ! [[ $FETCH_REVISION =~ ^[0-9a-f]{40}$ ]]; then
    echo "FETCH_REVISION=$FETCH_REVISION is not a commit's 40 hex digits"; return 1
  fi
  if [ -z "${FETCH_DIR:-}" ]; then echo "FETCH_DIR is not set: the directory the files go into"; return 1; fi
  case "$FETCH_DIR" in /*) ;; *) echo "FETCH_DIR=$FETCH_DIR is not an absolute path"; return 1 ;; esac
  case "${FETCH_STREAMS:-4}" in
    ''|*[!0-9]*|0*) echo "FETCH_STREAMS=$FETCH_STREAMS is not a whole number above zero"; return 1 ;;
  esac
  case "${FETCH_CHECK_ONLY:-0}" in
    0) ;;
    1) if [ ! -d "$FETCH_DIR" ]; then echo "FETCH_DIR=$FETCH_DIR is not there to check"; return 1; fi ;;
    *) echo "FETCH_CHECK_ONLY=$FETCH_CHECK_ONLY is neither 0 nor 1"; return 1 ;;
  esac
}

if [ "${IL_SUBMITTED:-}" != fetch.sbatch ]; then
  echo "fetch.sbatch: submit it with deploy/submit.sh, which adds the site's partition and output file" >&2; exit 1
fi
IL_STACK="${IL_STACK:-$HOME/ilstack/stack}"
. "$IL_STACK/deploy/site.sh" || exit 1
if [ "${FETCH_CHECK_ONLY:-0}" = 1 ]; then NOTHING="nothing checked"; else NOTHING="nothing fetched"; fi
refuse() { echo "fetch.sbatch: $*; $NOTHING" >&2; exit 1; }
if ! why=$(settings); then refuse "$why"; fi
peak() { [ -z "${PROGRAM:-}" ] || "$PY" -P -c "$PROGRAM" memory 2>/dev/null; }   # the memory line, if any
trap 'peak; echo "fetch.sbatch: stopped by TERM (the time limit, or scancel); submitted again, it goes on" >&2
      exit 143' TERM

STREAMS=${FETCH_STREAMS:-4} PY=$IL_ENV/bin/python HF=$IL_ENV/bin/hf CACHE=$FETCH_DIR/.cache
if [ ! -x "$PY" ] || [ ! -x "$HF" ]; then refuse "no python or no hf in IL_ENV=$IL_ENV"; fi
read -r -a PATTERNS <<< "${FETCH_INCLUDE:-}"   # words, never globbed here
export HF_HUB_CACHE="$CACHE/hub" HF_XET_CACHE="$CACHE/xet" HF_XET_CHUNK_CACHE_SIZE_BYTES=0
export HF_XET_FIXED_DOWNLOAD_CONCURRENCY="$STREAMS" HF_XET_DISABLE_MEMORY_DERIVED_DOWNLOAD_BUFFERS=1
export HF_XET_RECONSTRUCTION_DOWNLOAD_BUFFER_LIMIT=4GB
export HF_HUB_DISABLE_TELEMETRY=1 HF_HUB_DISABLE_UPDATE_CHECK=1 HF_HUB_DISABLE_PROGRESS_BARS=1 NO_COLOR=1
LIST=$(mktemp "${TMPDIR:-/tmp}/fetch-list.XXXXXX") || refuse "no temporary file"
trap 'rm -f "$LIST"' EXIT
CORES=$(env -u OMP_NUM_THREADS -u OMP_THREAD_LIMIT nproc)    # the job's cores, as the check's Python sees them
if [ "${FETCH_CHECK_ONLY:-0}" = 1 ]; then WHAT="the check only (cores: $CORES)"
else WHAT="fetched (streams: $STREAMS), then checked (cores: $CORES)"; fi
say "$FETCH_REPO at $FETCH_REVISION${PATTERNS[*]:+, files ${PATTERNS[*]},} in $FETCH_DIR: $WHAT"

# The hub's list of the files at the commit, those the patterns select (as hf download selects them), into $LIST;
# to fetch, also the hub's answer on one of them (the list of a gated repository is open to all); then (check) each
# of them in the directory against the list, after a fetch removing those of a wrong size or hash; or (memory) the
# job's memory line. Python's own lines: "fetch.sbatch: ..." when the hub refuses, nothing matches or a path is not
# inside FETCH_DIR (exit 1), and the check's line per file, the memory line and its last line.
PROGRAM=$(cat <<'PY'
import concurrent.futures, hashlib, json, os, sys, time

def files_(n):
    return f"{n} file" if n == 1 else f"{n} files"

def refuse(why):
    print(f"fetch.sbatch: {why}; {sys.argv[5]}", file=sys.stderr, flush=True)
    sys.exit(1)

def listing(fetching, repo, rev, out, patterns):
    from huggingface_hub import HfApi, get_hf_file_metadata, hf_hub_url
    from huggingface_hub.hf_api import RepoFile
    from huggingface_hub.utils import filter_repo_objects
    tree = asked(repo, rev, lambda: list(HfApi().list_repo_tree(repo, revision=rev, recursive=True)))
    files = list(filter_repo_objects([f for f in tree if isinstance(f, RepoFile)], allow_patterns=patterns or None,
                                     key=lambda f: f.path))
    if not files:
        refuse(f"no file of {repo} at {rev} matches FETCH_INCLUDE={' '.join(patterns)}" if patterns else
               f"the hub lists no file of {repo} at {rev}")
    files.sort(key=lambda f: f.path)
    for f in files:     # each path stays inside FETCH_DIR: relative, no .. (nor . or an empty part)
        if any(part in ("", ".", "..") for part in f.path.split("/")):
            refuse(f"the hub lists a file at {f.path!r}, not a path inside FETCH_DIR")
    if fetching:        # a gated repository's list is open to all, its files are not: ask for one of them
        asked(repo, rev, lambda: get_hf_file_metadata(hf_hub_url(repo, files[0].path, revision=rev)))
    with open(out, "w") as f:
        json.dump([{"path": f.path, "size": f.size, "blob": f.blob_id, "sha256": f.lfs.sha256 if f.lfs else None,
                    "xet": bool(f.xet_hash)} for f in files], f)
    print(f"fetch.sbatch: the hub lists {files_(len(files))}, {sum(f.size for f in files)} bytes", flush=True)

def asked(repo, rev, ask):      # the hub's answer, or the job's last line when it refuses
    from huggingface_hub.errors import GatedRepoError, HfHubHTTPError, RepositoryNotFoundError, RevisionNotFoundError
    try:
        return ask()
    except GatedRepoError as e:
        refuse(f"the hub refused {repo} (HTTP {e.response.status_code}, a gated repository): access or token missing")
    except RepositoryNotFoundError as e:
        refuse(f"the hub shows no repository {repo} (HTTP {e.response.status_code}): a wrong name, or access or token"
               " missing")
    except RevisionNotFoundError as e:
        refuse(f"{repo} has no revision {rev} (HTTP {e.response.status_code})")
    except HfHubHTTPError as e:
        code = e.response.status_code
        refuse(f"the hub refused {repo} (HTTP {code}): access or token missing" if code in (401, 403) else
               f"the hub did not answer on {repo} (HTTP {code})")
    except Exception as e:
        refuse(f"no answer from the hub on {repo}: {type(e).__name__}: {str(e).splitlines()[0][:200]}"
               if str(e) else f"no answer from the hub on {repo}: {type(e).__name__}")

def check_one(top, entry, remove):     # (state, detail, removed); a fetch removes a file of a wrong size or hash
    path = os.path.join(top, entry["path"])
    state, detail = examine(path, entry)
    if state == "unreadable":
        return "WRONG", f"not readable ({detail})", False
    if state != "WRONG" or not remove:
        return state, detail, False
    real = os.path.realpath(top)
    if not (os.path.realpath(os.path.dirname(path)) + os.sep).startswith(real + os.sep):
        return state, f"{detail}; not removed: a link leads its directory out of FETCH_DIR", False
    try:
        os.remove(path)
    except OSError as e:
        return state, f"{detail}; not removed ({e.strerror})", False
    return state, f"{detail}, removed", True

def examine(path, entry):
    try:
        with open(path, "rb") as f:
            size = os.fstat(f.fileno()).st_size
            if size != entry["size"]:
                return "WRONG", f"{size} bytes, the hub lists {entry['size']}"
            if entry["sha256"]:
                h, want, kind = hashlib.sha256(), entry["sha256"], "sha256"
            elif entry["xet"]:              # in Xet without an LFS sha256: the size is all the hub gives
                return "ok", f"{size} bytes as listed (the hub lists no sha256)"
            else:
                h, want, kind = hashlib.sha1(b"blob %d\0" % size), entry["blob"], "git blob sha1"
            buf = bytearray(8 << 20)
            view = memoryview(buf)
            while n := f.readinto(buf):
                h.update(view[:n])
    except FileNotFoundError:
        return "MISSING", ""
    except OSError as e:
        return "unreadable", e.strerror
    if h.hexdigest() != want:
        return "WRONG", f"{kind} {h.hexdigest()}, the hub lists {want}"
    return "ok", f"{size} bytes, {kind} as listed"

def check(rev, listed, top, remove):
    with open(listed) as f:
        entries = json.load(f)
    start, bad, removed = time.monotonic(), {"WRONG": 0, "MISSING": 0}, 0
    workers = max(1, min(len(os.sched_getaffinity(0)), len(entries)))
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        for entry, (state, detail, gone) in zip(entries, pool.map(lambda e: check_one(top, e, remove), entries)):
            print(f"{state:8} {entry['path']}" + (f": {detail}" if detail else ""), flush=True)
            if state in bad:
                bad[state] += 1
            removed += gone
    verdict = [f"{n} {s.lower()}" for s, n in bad.items() if n]
    if removed:
        verdict[0] += " (removed)" if removed == bad["WRONG"] else f" ({removed} of them removed)"
        verdict[-1] += f"; submit the job again to fetch {'it' if removed == 1 else 'them'} again"
    memory()
    print(f"fetch.sbatch: {files_(len(entries))}, {sum(e['size'] for e in entries)} bytes, revision {rev}, checked in"
          f" {time.monotonic() - start:.0f} s: {', '.join(verdict) or 'OK'}", flush=True)
    sys.exit(1 if verdict else 0)

def memory():   # the job's peak memory: memory.peak of its cgroup (v2: /job_<id> in the path), else no line
    try:
        job = f"/job_{os.environ['SLURM_JOB_ID']}/"
        with open("/proc/self/cgroup") as f:
            path = next(line[3:].rstrip("\n") for line in f if line.startswith("0::")) + "/"
        with open(f"/sys/fs/cgroup{path[:path.index(job) + len(job)]}memory.peak") as f:
            peak = int(f.read())
    except (KeyError, OSError, StopIteration, ValueError):
        return
    print(f"fetch.sbatch: the job's peak memory {peak / 2**30:.1f} GiB ({peak} bytes, memory.peak of its cgroup: page"
          f" cache included)", flush=True)

if sys.argv[1] in ("list", "list-to-fetch"):
    listing(sys.argv[1] == "list-to-fetch", sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[6:])
elif sys.argv[1] == "memory":
    memory()
else:
    check(sys.argv[3], sys.argv[4], sys.argv[6], sys.argv[1] == "check-and-remove")
PY
)
if [ "${FETCH_CHECK_ONLY:-0}" = 1 ]; then STEP=list CHECK=check; else STEP=list-to-fetch CHECK=check-and-remove; fi
"$PY" -P -u -c "$PROGRAM" "$STEP" "$FETCH_REPO" "$FETCH_REVISION" "$LIST" "$NOTHING" "${PATTERNS[@]}" || exit 1
mkdir -p "$CACHE" || refuse "no directory $CACHE"
exec 9>> "$CACHE/fetch.lock" || refuse "no lock file $CACHE/fetch.lock"
flock -n 9 || refuse "another job holds $CACHE/fetch.lock: one job per FETCH_DIR at a time"

if [ "${FETCH_CHECK_ONLY:-0}" != 1 ]; then
  STALE=$(find "$CACHE/huggingface/download" -type f -name '*.incomplete' 2>/dev/null | wc -l)
  if [ "$STALE" -gt 0 ]; then
    find "$CACHE/huggingface/download" -type f -name '*.incomplete' -delete
    say "removed what an earlier run left of files it did not finish in $CACHE/huggingface/download ($STALE)"
  fi
  INCLUDE=()
  for p in "${PATTERNS[@]}"; do INCLUDE+=(--include "$p"); done
  START=$SECONDS
  "$HF" download "$FETCH_REPO" --revision "$FETCH_REVISION" "${INCLUDE[@]}" --local-dir "$FETCH_DIR" --max-workers 1
  STATUS=$?
  if [ "$STATUS" -ne 0 ]; then
    peak
    say "hf download ended with status $STATUS (its lines above); submitted again, the job goes on: the files" \
        "it finished stay" >&2
    exit 1
  fi
  say "hf download done in $((SECONDS - START)) s; in $CACHE: $(cd "$CACHE" && du -sh -- */ 2>/dev/null |
      awk '{ printf "%s%s %s", (NR > 1 ? ", " : ""), $2, $1 }')"
fi
"$PY" -P -u -c "$PROGRAM" "$CHECK" "$FETCH_REPO" "$FETCH_REVISION" "$LIST" "$NOTHING" "$FETCH_DIR"
