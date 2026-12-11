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
~/zkp-work, on the shared home so that the job sees it): a copy of the entry
for the key module (ilk_crypto.py, through ILK_ENTRY) and the driver's
arguments. The job removes the entry copy when the driver is done and this
command removes the directory on its way out. If this command is killed (the
stack kills it on its timeout), a watchdog cancels the job and removes the
directory. Several calls may run at once, one job each. Job logs:
$ZKP_WORK/logs.

Settings: ZKP_T_QUERIES, opened columns (default 10, as job 7907; the driver's
own default is 80); ZKP_S_B, the bound's scale (default 64, as job 7907);
ZKP_TL, the job's time limit in minutes (default 40; sbatch --time, which
overrides the job script's own line). The driver takes no gap_max, so the
table follows each run's data.

--dry-run prints the driver's arguments and the submit.sh command and
submits nothing.
"""
import hashlib
import json
import os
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


def driver_args(entry):
    """The driver's arguments for an entry, after checking that its parts
    agree; --proof-out is the job's to add."""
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
    try:
        with open(entry_path) as f:
            entry = json.load(f)
        drv = driver_args(entry)
    except (OSError, ValueError, Refused) as e:
        print("zkp-prove: no proof: %s" % e, file=sys.stderr)
        return 1
    if os.path.lexists(proof_out):
        print("zkp-prove: no proof: %s exists already" % proof_out, file=sys.stderr)
        return 1
    limit = os.environ.get("ZKP_TL", "40")
    if not (limit.isascii() and limit.isdigit() and int(limit) > 0):    # Slurm takes 0 for no limit at all
        print("zkp-prove: no proof: ZKP_TL=%s is not a whole number of minutes above zero" % limit, file=sys.stderr)
        return 1

    root = os.path.abspath(os.path.expanduser(os.environ.get("ZKP_WORK", "~/zkp-work")))
    logs = os.path.join(root, "logs")
    os.makedirs(logs, mode=0o700, exist_ok=True)
    work = tempfile.mkdtemp(prefix="zkp-", dir=root)            # mode 0700
    name = os.path.basename(work)
    log = os.path.join(logs, name + ".out")
    submit = [SUBMIT, JOB, "--wait", "--parsable", "--job-name=" + name, "--output=" + log,
              "--time=" + limit,
              "--export=ALL,ZKP_DIR=%s,ILK_APP=%s" % (work, HERE)]
    job = None

    def stop(signum, _frame):
        if job is not None and job.poll() is None:
            subprocess.run(["scancel", "--name=" + name], stdin=subprocess.DEVNULL)
        raise SystemExit(128 + signum)

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, stop)
    try:
        _private(os.path.join(work, "entry.json"), json.dumps(entry).encode())
        _private(os.path.join(work, "driver.args"), b"".join(a.encode() + b"\0" for a in drv))
        if dry:
            print("driver (in the job, from the VerInf clone's prover/, ILK_ENTRY=%s):" % os.path.join(work, "entry.json"))
            print("  python " + DRIVER + " " + " ".join(map(shlex.quote, drv)) + " --proof-out <node-local>/proof.json")
            print("submit: " + " ".join(map(shlex.quote, submit)))
            return 0
        subprocess.Popen(["sh", "-c", 'while kill -0 "$0" 2>/dev/null; do sleep 5; done; '
                          'scancel --name="$1" 2>/dev/null; rm -rf -- "$2"', str(os.getpid()), name, work],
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
