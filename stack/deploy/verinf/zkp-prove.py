#!/usr/bin/env python3
"""ilstack's prover command for VerInf, on the cluster (ilstack/zkp.py, `Prover`):

    zkp-prove.py [--dry-run] <entry.json> <proof-out>

Turns one exported entry (ilstack/export.py) into the arguments of VerInf's
challenge driver (analysis/interlock_challenge.py), submits one GPU job
(zkp-prove.sbatch, next to this file) with `sbatch --wait` through
deploy/submit.sh (the site's GPU partition, its node for proofs), and moves the proof
it leaves to <proof-out>. Exit status 0 only with the proof there.
Standard library only.

Each call works in a private directory of its own under $ZKP_WORK (default
~/zkp-work, on the shared home so that the job sees it; in maverick mode
$IL_MAVERICK_WORK/zkp-work when the site sets IL_MAVERICK_WORK): a copy of the entry
for the key module (ilk_crypto.py, through ILK_ENTRY) and the driver's
arguments. The job removes the entry copy when the driver is done and this
command removes the directory on its way out. If this command is killed (the
stack kills it on its timeout), a watchdog cancels the job and removes the
directory. Several calls may run at once, one job each. Job logs:
$ZKP_LOGS (default $ZKP_WORK/logs).

The model, ZKP_DRIVER:
  llama7b (also unset or empty)  Llama-2-7b (the layout's IL_MODEL) with PR 17's
      driver, as job 7907.
  maverick  Llama 4 Maverick from its 4-bit GGUF (IL_MAVERICK_GGUF) with
      interlock_challenge.py --maverick, on the weight enrolment in
      IL_MAVERICK_ENROL (made once with verinf/zkp-enrol.sbatch); the job's
      three runs: zkp-prove.sbatch. The driver books each proof's opened
      columns in the enrolment, so the proofs on it run one at a time: these
      jobs carry one name, ilstack-zkp-maverick (zkp-enrol.sbatch's too), with
      --dependency=singleton, and a call's time in the queue counts in the
      stack's timeout. A call cancels its own job only, by its comment (the
      call's directory name): a cancel by the shared name would take the
      others' too.
  Any other value is refused before anything is submitted.

Settings (maverick's default after the slash):
  ZKP_T_QUERIES  opened columns (default 10, as job 7907; the 7B driver's own
                 is 80 / 54, the one value the Maverick driver makes an
                 admission report and a proof with)
  ZKP_S_B        the bound's scale (default 64, as job 7907 / refused when set:
                 the Maverick driver's scale is its own)
  ZKP_TL         the job's time limit in minutes (default 40 / 100, 300
                 with ZKP_SELF_CHECK=1; sbatch --time, which overrides the
                 job script's own line)
  ZKP_SELF_CHECK 1: the driver's own check of the proof (its clone's
                 verify_proof, in the job, with the GPU held) runs to its end;
                 0 (default): the job takes the proof as soon as the driver
                 has published it and ends the driver (zkp-prove.sbatch); any
                 other value is refused before anything is submitted
  ZKP_CPUS       the job's cores (default 16, the job file's line / 32; when
                 set, sbatch --cpus-per-task)
  ZKP_MEM        the job's memory (default 96G, the job file's line / 200G;
                 when set, sbatch --mem)
  ZKP_LOGS       the directory of the job logs (Slurm's output files;
                 default $ZKP_WORK/logs, where exchange.sh reads them): for a
                 node that cannot open an output file on IL_MAVERICK_WORK's
                 storage at the job's start, a directory on the home
  ZKP_SBATCH     further sbatch options, split as a shell would (no
                 expansion), put before --export (default none; e.g.
                 --exclude=gpu-3 --qos=long); one that this command sets
                 itself (--job-name, --time, --mem, ...) is refused
The maverick defaults are upstream's figures for the full model (2026-08-06,
one A100 80 GB, analysis/routed-projected-status.md): the witness pass,
admission report, proof and the check in the job about 4 h 10 min. Here
(2026-12-15, one H100, 1,127 tokens, the plain driver) the witness pass,
admission report and proof took 75 min, the same check (a CPU job of its
own, 30 threads) 3 h 10 min, hence 100 min without it and 300 with it; the
prover's 70 GB of host memory and 65 GB on the GPU (no setting: the
site's node for proofs must have that much), and the 64 GB the driver reserves
for the proof file on the node's /tmp, which counts as job memory where /tmp
is memory (the in-job check's own memory at that size is not among the
figures, hence 200G); the check's 30 threads. A full-size proof is about 35
GB: ZKP_WORK and <proof-out> then belong on storage that holds a few, the
site's IL_MAVERICK_WORK (on the same file system, the proof is linked to
<proof-out>, not copied). The 7B driver takes no gap_max, so the
table follows each run's data.

--dry-run prints the driver's arguments and the submit.sh command and
submits nothing.
"""
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
JOB = os.path.join(HERE, "zkp-prove.sbatch")
SUBMIT = os.path.join(os.path.dirname(HERE), "submit.sh")
DRIVER = "../analysis/interlock_challenge.py"       # run from the VerInf clone's prover/ directory
NONCE = bytes(8).hex()          # the driver requires one and hands it to ilk_crypto.derive only, which does not use it
MAVERICK_JOB = "ilstack-zkp-maverick"       # the name every Maverick job carries (zkp-enrol.sbatch's too): one at a time
MAVERICK = {"ZKP_T_QUERIES": "54", "ZKP_TL": "100", "ZKP_CPUS": "32", "ZKP_MEM": "200G"}   # see the settings above
MAVERICK_SELF_TL = "300"                    # Maverick's ZKP_TL default with ZKP_SELF_CHECK=1 (the driver's check in the job)
# A call's own Maverick job, found by its comment (the call's directory name, "$1") and cancelled
CANCEL_OWN = ('for id in $(squeue --me -h -t PD,CF,R,S -o "%i %k" 2>/dev/null | '
              'awk -v c="$1" \'{ i = $1; sub(/^[^ ]* /, "") } $0 == c { print i }\'); do scancel "$id" 2>/dev/null; done')
# sbatch options this command sets itself (or that would split the job's log), not taken from ZKP_SBATCH
OWN_OPTIONS = ("--wait", "--parsable", "--job-name", "--dependency", "--comment", "--output", "--error", "--time",
               "--cpus-per-task", "--mem", "--mem-per-cpu", "--mem-per-gpu", "--export")
OWN_SHORT = ("-W", "-J", "-d", "-o", "-e", "-t", "-c")


def extra_options(text):
    """ZKP_SBATCH's words; Refused for one this command sets itself."""
    try:
        words = shlex.split(text)
    except ValueError as e:
        raise Refused("ZKP_SBATCH does not split (%s)" % e)
    if words and not words[0].startswith("-"):
        raise Refused("ZKP_SBATCH=%s does not start with an option" % text)
    for w in words:
        if any(w == o or w.startswith(o + "=") for o in OWN_OPTIONS) or any(w.startswith(o) for o in OWN_SHORT):
            raise Refused("ZKP_SBATCH: %s is zkp-prove.py's own (see its settings)" % w)
    return words


class Refused(Exception):
    pass


def _hex(entry, name, size=None):
    try:
        raw = bytes.fromhex(entry[name])
    except (KeyError, TypeError, ValueError):
        raise Refused("the entry has no hex %s" % name)
    if size is not None and len(raw) != size:
        raise Refused("the entry's %s is not %d bytes" % (name, size))
    return raw


def _tokens(entry, name):
    toks = entry.get(name)
    if not isinstance(toks, list) or not toks or not all(isinstance(t, int) and 0 <= t < 1 << 32 for t in toks):
        raise Refused("the entry's %s are not a list of token ids" % name)
    return toks


def driver_args(entry, driver="llama7b"):
    """The driver's arguments for an entry, after checking that its parts
    agree; --proof-out is the job's to add, and with the Maverick driver the
    model's and the enrolment's too (paths on the cluster)."""
    km, h2 = _hex(entry, "key_material", 40), _hex(entry, "H2", 32)
    if hashlib.sha256(km).digest() != h2:
        raise Refused("the entry's key material does not give its H2")
    tin, tout = _tokens(entry, "tokens_in"), _tokens(entry, "tokens_out")
    ct_in, ct_out = _hex(entry, "ct_in"), _hex(entry, "ct_out")
    for name, toks, ct in (("in", tin, ct_in), ("out", tout, ct_out)):
        if len(ct) != 4 * len(toks):
            raise Refused("ct_%s is %d bytes for %d tokens" % (name, len(ct), len(toks)))
        h1 = entry.get("H1_" + name)
        if h1 is not None and hashlib.sha256(ct).hexdigest() != h1:
            raise Refused("ct_%s does not hash to the entry's H1_%s" % (name, name))
    if driver == "maverick":
        return ["--request", ",".join(map(str, tin)), "--response", ",".join(map(str, tout)),
                "--t-queries", str(int(os.environ.get("ZKP_T_QUERIES", MAVERICK["ZKP_T_QUERIES"]))),
                "--nonce", NONCE, "--key-commit", h2.hex(),
                "--ct-in", ct_in.hex(), "--ct-out", ct_out.hex(), "--maverick"]
    return ["--request", ",".join(map(str, tin)), "--response", ",".join(map(str, tout)),
            "--t-queries", str(int(os.environ.get("ZKP_T_QUERIES", "10"))),
            "--ui-s-b", str(int(os.environ.get("ZKP_S_B", "64"))),
            "--nonce", NONCE, "--key-commit", h2.hex(),
            "--ct-in", ct_in.hex(), "--ct-out", ct_out.hex()]


def _private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _deliver(src, dest):
    """The proof to `dest`, which must not exist; it appears whole or not at all."""
    try:
        os.link(src, dest)
        return
    except OSError:
        if os.path.lexists(dest):
            raise
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(dest) or ".", prefix=".proof-")
    try:
        with os.fdopen(fd, "wb") as out, open(src, "rb") as f:
            shutil.copyfileobj(f, out, 1 << 22)
            out.flush()
            os.fsync(out.fileno())
        os.link(tmp, dest)
    finally:
        os.unlink(tmp)


def _tail(log, n=20):
    try:
        with open(log, errors="replace") as f:
            return "".join(f.readlines()[-n:])
    except OSError:
        return "(no job log)\n"


def main(argv):
    dry = "--dry-run" in argv
    args = [a for a in argv if a != "--dry-run"]
    if len(args) != 2:
        print("usage: zkp-prove.py [--dry-run] <entry.json> <proof-out>", file=sys.stderr)
        return 2
    entry_path, proof_out = args
    proof_out = os.path.abspath(proof_out)
    driver = os.environ.get("ZKP_DRIVER") or "llama7b"
    if driver not in ("llama7b", "maverick"):
        print("zkp-prove: no proof: ZKP_DRIVER=%s is neither llama7b nor maverick" % driver, file=sys.stderr)
        return 1
    mav = driver == "maverick"
    if mav and "ZKP_S_B" in os.environ:
        print("zkp-prove: no proof: ZKP_S_B is set; the Maverick driver's bound scale is its own", file=sys.stderr)
        return 1
    try:
        with open(entry_path) as f:
            entry = json.load(f)
        drv = driver_args(entry, driver)
    except (OSError, ValueError, Refused) as e:
        print("zkp-prove: no proof: %s" % e, file=sys.stderr)
        return 1
    if os.path.lexists(proof_out):
        print("zkp-prove: no proof: %s exists already" % proof_out, file=sys.stderr)
        return 1
    self_check = os.environ.get("ZKP_SELF_CHECK") or "0"
    if self_check not in ("0", "1"):
        print("zkp-prove: no proof: ZKP_SELF_CHECK=%s is neither 0 (default) nor 1" % self_check, file=sys.stderr)
        return 1
    limit = os.environ.get("ZKP_TL", (MAVERICK_SELF_TL if self_check == "1" else MAVERICK["ZKP_TL"]) if mav else "40")
    if not (limit.isascii() and limit.isdigit() and int(limit) > 0):    # Slurm takes 0 for no limit at all
        print("zkp-prove: no proof: ZKP_TL=%s is not a whole number of minutes above zero" % limit, file=sys.stderr)
        return 1
    cpus = os.environ.get("ZKP_CPUS", MAVERICK["ZKP_CPUS"] if mav else None)      # None: the job file's
    if cpus is not None and not (cpus.isascii() and cpus.isdigit() and int(cpus) > 0):
        print("zkp-prove: no proof: ZKP_CPUS=%s is not a whole number of cores above zero" % cpus, file=sys.stderr)
        return 1
    mem = os.environ.get("ZKP_MEM", MAVERICK["ZKP_MEM"] if mav else None)
    if mem is not None and not re.fullmatch(r"[1-9][0-9]*[KMGT]?", mem):          # Slurm takes 0 for all of a node's
        print("zkp-prove: no proof: ZKP_MEM=%s is not a size for sbatch --mem (a whole number above zero, then K, M, "
              "G or T)" % mem, file=sys.stderr)
        return 1
    try:
        extra = extra_options(os.environ.get("ZKP_SBATCH", ""))
    except Refused as e:
        print("zkp-prove: no proof: %s" % e, file=sys.stderr)
        return 1

    big = os.environ.get("IL_MAVERICK_WORK") if mav else None          # the site's place for large proofs
    root = os.path.abspath(os.path.expanduser(os.environ.get(
        "ZKP_WORK", os.path.join(big, "zkp-work") if big else "~/zkp-work")))
    logs = os.path.abspath(os.path.expanduser(os.environ.get("ZKP_LOGS") or os.path.join(root, "logs")))
    os.makedirs(root, mode=0o700, exist_ok=True)
    os.makedirs(logs, mode=0o700, exist_ok=True)
    work = tempfile.mkdtemp(prefix="zkp-", dir=root)            # mode 0700
    name = os.path.basename(work)
    log = os.path.join(logs, name + ".out")
    submit = [SUBMIT, JOB, "--wait", "--parsable", "--job-name=" + (MAVERICK_JOB if mav else name)]
    if mav:
        submit += ["--dependency=singleton", "--comment=" + name]
    submit += ["--output=" + log, "--time=" + limit]
    submit += ["--cpus-per-task=" + cpus] if cpus is not None else []
    submit += ["--mem=" + mem] if mem is not None else []
    submit += extra
    submit += ["--export=ALL,ZKP_DIR=%s,ILK_APP=%s" % (work, HERE) + (",ZKP_DRIVER=maverick" if mav else "")]
    cancel = CANCEL_OWN if mav else 'scancel --name="$1" 2>/dev/null'
    job = None

    def stop(signum, _frame):
        if job is not None and job.poll() is None:
            if mav:
                subprocess.run(["sh", "-c", cancel, "sh", name], stdin=subprocess.DEVNULL)
            else:
                subprocess.run(["scancel", "--name=" + name], stdin=subprocess.DEVNULL)
        raise SystemExit(128 + signum)

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, stop)
    try:
        _private(os.path.join(work, "entry.json"), json.dumps(entry).encode())
        _private(os.path.join(work, "driver.args"), b"".join(a.encode() + b"\0" for a in drv))
        if dry:
            print("driver (in the job, from the VerInf clone's prover/, ILK_ENTRY=%s):" % os.path.join(work, "entry.json"))
            a = " ".join(map(shlex.quote, drv))
            if mav:
                gguf, wc = " --from-gguf $IL_MAVERICK_GGUF", " --weight-commitment <node-local>/maverick.wcommit"
                print("  1. python ../demo/demo_maverick_full.py" + gguf + " --tokens <node-local>/tokens.json"
                      " --witness-only")
                print("  2. python " + DRIVER + " " + a + " --admission-out <node-local>/admission.json" + gguf + wc +
                      " --public-sz <1.'s Sz> --egress-dir <node-local> --cold-sweep-s <1.'s witness pass>")
                print("  3. python " + DRIVER + " " + a + gguf + wc + " --expected-weight-root"
                      " <$IL_MAVERICK_ENROL/root> --public-sz <1.'s Sz> --admission-report <node-local>/admission.json"
                      " --proof-out <node-local>/proof.json")
            else:
                print("  python " + DRIVER + " " + a + " --proof-out <node-local>/proof.json")
            print("submit: " + " ".join(map(shlex.quote, submit)))
            return 0
        subprocess.Popen(["sh", "-c", 'while kill -0 "$0" 2>/dev/null; do sleep 5; done; '
                          + cancel + '; rm -rf -- "$2"', str(os.getpid()), name, work],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
        job = subprocess.Popen(submit, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        which = "before the packet" if entry.get("proof") == "before" else "with the packet"     # of a later packet's two
        print("zkp-prove: job %s (%s, %s), log %s" % (job.stdout.readline().strip() or "?", name, which, log),
              file=sys.stderr)
        job.stdout.read()
        status = job.wait()
        proof = os.path.join(work, "proof.json")
        if status != 0 or not os.path.isfile(proof):
            why = "the job failed (submit.sh exit status %d)" % status if status else "the job left no proof"
            print("zkp-prove: no proof: %s; log %s:\n%s" % (why, log, _tail(log)), file=sys.stderr, end="")
            return 1
        _deliver(proof, proof_out)
        return 0
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
