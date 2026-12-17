"""deploy/submit.sh: the site's options (deploy/site.sh, IL_SITE) reach sbatch ahead of the caller's; without a
site nothing is submitted; a job file run without submit.sh stops before anything else. deploy/cpu-job.sh: a command
in a CPU job of its own, against stand-ins for srun and scancel. deploy/fetch.sbatch: a repository of the Hugging Face
hub fetched with hf download and checked against the hub's list, against stand-ins for hf and the hub.
deploy/verinf/zkp-prove.py and its job with ZKP_DRIVER (Llama-2-7b as before, or Llama 4 Maverick), and
zkp-enrol.sbatch, against stand-ins for sbatch, squeue, scancel and VerInf's two drivers. eng.sbatch with each engine,
llama.cpp's llama-server started and stopped by deploy/llama-server.sh, and the engine's load test (deploy/engine-load:
books.sh, requests.py, engine-load.sbatch with drive.py, check-served.py and table.py), against stand-ins for
llama-server, the stack's command, squeue and curl. llamacpp/build.sh (its pins and steps, in a job or through
cpu-job.sh) against stand-ins for the tools it calls, and llamacpp/tokenizer.sh's fetch.sbatch submission.
fe.sbatch's keep-awake loop (IL_KEEP_AWAKE, the site's default) against a stand-in frontend, and start.sh passing the
setting to the frontend's job, against stand-ins for Slurm, curl and the stack's command."""
import fcntl
import hashlib
import itertools
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import textwrap
import time
import types

import pytest

DEPLOY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy")
JOBS = ("co.sbatch", "fe.sbatch", "eng.sbatch", "timing-send.sbatch", "timing-stub.sbatch", "verinf/zkp-prove.sbatch",
        "verinf/zkp-enrol.sbatch", "fetch.sbatch", "engine-load/engine-load.sbatch")
SBATCH = """\
    import json, os, sys
    # a stand-in for sbatch: what it was given, and some of the environment the job would take
    print(json.dumps({"argv": sys.argv[1:], "env": {k: os.environ.get(k) for k in
                      ("IL_SUBMITTED", "IL_STACK", "TAP_DEV", "IL_RTPRIO", "IL_KEYS")}}))
    """
SITE = """\
    # a site for the test
    IL_BOARD_PARTITION=board-part
    IL_BOARD_RESERVATION=board-res
    IL_PROGRAMMER_NODE=prog-0

    TAP_CLIENT_NODE=net-client
    TAP_SERVER_NODE=net-server
    TAP_DEV=tap0
    IL_GPU_PARTITION=gpu-part
    IL_GPU_NODE=gpu-0
    IL_CPU_PARTITION=cpu-part
      IL_RTPRIO="rt --grant"    # indented, a comment after it
    """


def test_submit_puts_the_site_options_first(tmp_path):
    bin_, run = tmp_path / "bin", tmp_path / "run"
    bin_.mkdir()
    (bin_ / "sbatch").write_text(f"#!{sys.executable}\n" + textwrap.dedent(SBATCH))
    (bin_ / "sbatch").chmod(0o755)
    (tmp_path / "site.sh").write_text(textwrap.dedent(SITE))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IL_", "TAP_", "ENGINE_"))}
    env.update(PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}", IL_SITE=str(tmp_path / "site.sh"), IL_RUN=str(run),
               IL_KEYS=str(tmp_path / "keys"))

    def submit(*args, cwd=None, **extra):
        return subprocess.run([os.path.join(DEPLOY, "submit.sh"), *args], env=dict(env, **extra), cwd=cwd,
                              capture_output=True, text=True, timeout=30)

    def given(*args, **extra):
        done = submit(*args, **extra)
        assert done.returncode == 0, done.stderr
        return json.loads(done.stdout)

    # the board's jobs: its partition and reservation, never the programmer, each on its side's node
    board = ["--partition=board-part", "--reservation=board-res", "--exclude=prog-0"]
    for job, node, out in (("co.sbatch", "net-server", "co"), ("fe.sbatch", "net-client", "fe"),
                           ("timing-send.sbatch", "net-client", "tsend")):
        assert given(job, "--parsable", "-t", "5") == {
            "argv": board + [f"--nodelist={node}", f"--output={run}/{out}-%j.out", "--parsable", "-t", "5",
                             os.path.join(DEPLOY, job)],
            "env": {"IL_SUBMITTED": job, "IL_STACK": os.path.dirname(DEPLOY), "TAP_DEV": "tap0",
                    "IL_RTPRIO": "rt --grant", "IL_KEYS": str(tmp_path / "keys")}}
    assert run.is_dir()
    # the GPU's; the caller's options come after the site's (sbatch takes the last)
    assert given("eng.sbatch", "-w", "gpu-1")["argv"] == [
        "--partition=gpu-part", "--nodelist=gpu-0", f"--output={run}/eng-%j.out", "-w", "gpu-1",
        os.path.join(DEPLOY, "eng.sbatch")]
    # a relative path: from the caller's directory, else from deploy/, so that verinf/zkp-prove.sbatch goes from anywhere
    gpu, job = ["--partition=gpu-part", "--nodelist=gpu-0"], os.path.join("verinf", "zkp-prove.sbatch")
    assert given(job, cwd=tmp_path) == {"argv": gpu + [os.path.join(DEPLOY, job)], "env": dict(
        given("eng.sbatch")["env"], IL_SUBMITTED="zkp-prove.sbatch")}
    assert given(job, cwd=DEPLOY)["argv"] == gpu + [job]
    (tmp_path / "verinf").mkdir()
    (tmp_path / "verinf" / "zkp-prove.sbatch").write_text("")
    assert given(job, cwd=tmp_path)["argv"] == gpu + [job]                      # the caller's directory first
    done = submit(os.path.join("verinf", "none.sbatch"), cwd=tmp_path)
    assert (done.returncode, done.stdout, done.stderr) == (
        1, "", f"submit.sh: {os.path.join(DEPLOY, 'verinf', 'none.sbatch')} is not there\n")
    # a setting in the environment wins over the site file's line, an empty one too, and an empty one adds nothing
    assert given("timing-stub.sbatch", IL_GPU_NODE="gpu-2", IL_GPU_PARTITION="")["argv"] == [
        "--nodelist=gpu-2", f"--output={run}/tstub-%j.out", os.path.join(DEPLOY, "timing-stub.sbatch")]
    # the proof jobs on IL_ZKP_NODE: unset, IL_GPU_NODE's; empty, any node; the engine stays on IL_GPU_NODE
    for name in ("zkp-prove.sbatch", "zkp-positions.sbatch"):
        zkp = os.path.join(DEPLOY, "verinf", name)
        for extra, node in (({}, ["--nodelist=gpu-0"]), ({"IL_ZKP_NODE": "gpu-3"}, ["--nodelist=gpu-3"]),
                            ({"IL_ZKP_NODE": ""}, [])):
            assert given(zkp, **extra)["argv"] == ["--partition=gpu-part"] + node + [zkp]
    enrol = os.path.join(DEPLOY, "verinf", "zkp-enrol.sbatch")                  # by hand: its output file in $IL_RUN
    for extra, node in (({}, ["--nodelist=gpu-0"]), ({"IL_ZKP_NODE": "gpu-3"}, ["--nodelist=gpu-3"])):
        assert given(enrol, **extra)["argv"] == (["--partition=gpu-part"] + node +
                                                 [f"--output={run}/zkp-enrol-%j.out", enrol])
    assert given("eng.sbatch", IL_ZKP_NODE="gpu-3")["argv"][:2] == ["--partition=gpu-part", "--nodelist=gpu-0"]
    # the engine's load test: the GPU node, as the engine
    load = os.path.join(DEPLOY, "engine-load", "engine-load.sbatch")
    assert given(os.path.join("engine-load", "engine-load.sbatch"), "--gpus=4", cwd=tmp_path)["argv"] == [
        "--partition=gpu-part", "--nodelist=gpu-0", f"--output={run}/engine-load-%j.out", "--gpus=4", load]
    # the CPU job: the site's CPU partition, no reservation, no node, its output file; an empty partition adds nothing
    fetch = os.path.join(DEPLOY, "fetch.sbatch")
    assert given("fetch.sbatch", "-c", "2", "--mem=2G") == {
        "argv": ["--partition=cpu-part", f"--output={run}/fetch-%j.out", "-c", "2", "--mem=2G", fetch],
        "env": dict(given("eng.sbatch")["env"], IL_SUBMITTED="fetch.sbatch")}
    assert given("fetch.sbatch", IL_CPU_PARTITION="")["argv"] == [f"--output={run}/fetch-%j.out", fetch]
    # no site, a site that is not there, a file that is no job of the stack's: nothing submitted, one line why
    sites = sorted(f[:-3] for f in os.listdir(os.path.join(DEPLOY, "sites")) if f.endswith(".sh"))
    for extra, why in (({"IL_SITE": ""}, "site.sh: IL_SITE is not set; "),
                       ({"IL_SITE": "elsewhere"}, "site.sh: IL_SITE=elsewhere names no site file; ")):
        done = submit("co.sbatch", **extra)
        assert (done.returncode, done.stdout) == (1, "") and done.stderr.startswith(why)
        assert done.stderr.count("\n") == 1 and f"({' '.join(sites)})" in done.stderr
    done = submit("tunnel.sh")
    assert (done.returncode, done.stdout) == (1, "") and "tunnel.sh is not one of the stack's job files" in done.stderr
    # a site file line that is no NAME=value
    (tmp_path / "site.sh").write_text("A=1\nnot a setting\n")
    done = submit("co.sbatch")
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr == f"site.sh: {tmp_path / 'site.sh'}:2 is not a NAME=value line\n"


def test_a_relative_site_file_is_exported_as_an_absolute_path(tmp_path):
    """A job starts in another directory than the command that submitted it and reads the site file again."""
    (tmp_path / "sites").mkdir()
    (tmp_path / "sites" / "here.sh").write_text("TAP_DEV=tap0\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IL_", "TAP_"))}
    again = 'cd / && . "$1" && echo "$IL_SITE $TAP_DEV"'
    done = subprocess.run(["bash", "-c", f'. "$1" && echo "$IL_SITE" && {again}', "sh", os.path.join(DEPLOY, "site.sh")],
                          env=dict(env, IL_SITE="sites/here.sh"), cwd=tmp_path, capture_output=True, text=True, timeout=30)
    site = os.path.join(os.path.realpath(tmp_path), "sites", "here.sh")
    assert (done.returncode, done.stderr) == (0, "")
    assert [os.path.realpath(line.split()[0]) for line in done.stdout.splitlines()] == [site, site]
    assert done.stdout.splitlines()[1].endswith(" tap0")


def test_a_job_file_without_submit_sh_stops_at_once(tmp_path):
    """A plain `sbatch <job file>`, or a job's IL_SUBMITTED that names another file, runs nothing."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("IL_")}
    for job in JOBS:
        name = os.path.basename(job)
        for submitted in ("", "fe.sbatch" if name != "fe.sbatch" else "co.sbatch"):
            done = subprocess.run(["bash", os.path.join(DEPLOY, job)], env=dict(env, IL_SUBMITTED=submitted),
                                  cwd=tmp_path, capture_output=True, text=True, timeout=30)
            assert (done.returncode, done.stdout) == (1, "")
            assert done.stderr.startswith(name + ": ") and "deploy/submit.sh" in done.stderr
            assert done.stderr.count("\n") == 1
    assert os.listdir(tmp_path) == []


# --- cpu-job.sh ----------------------------------------------------------------------------------------------------

CPU_SRUN = """\
    import json, os, signal, subprocess, sys, time
    # a stand-in for srun: its options up to the command, then the command run here as the job, in a process group
    # that scancel ends (as Slurm ends a job's processes); FAKE_SRUN says how the job ends otherwise: no-job (no
    # allocation), oom (Slurm reports out of memory after the command ended), time:<s> (cancelled at its time limit)
    args, opts = sys.argv[1:], {}
    while args and args[0].startswith("-"):
        k, _, v = args.pop(0).partition("=")
        opts[k] = v
    jobs, how = os.environ["FAKE_JOBS"], os.environ.get("FAKE_SRUN", "")
    with open(os.path.join(jobs, "srun.jsonl"), "a") as f:
        f.write(json.dumps({"opts": opts, "cmd": args,
                            "slurm": sorted(k for k in os.environ if k.startswith("SLURM_"))}) + "\\n")
    if how == "no-job":
        print("srun: error: Unable to allocate resources: Invalid partition name specified", file=sys.stderr)
        sys.exit(1)
    child = subprocess.Popen(args, cwd=opts["--chdir"], start_new_session=True)
    with open(os.path.join(jobs, opts["--job-name"]), "w") as f:
        f.write(str(child.pid))
    stopped = []
    def stop(signum, _frame):           # as srun: the signal on to the job, then the end with it, waited for below (a
        stopped.append(signum)          # wait in here can run inside that wait, which holds the lock it would take)
        try:
            os.killpg(child.pid, signal.SIGTERM)
        except OSError:                 # the job has ended already
            pass
    signal.signal(signal.SIGTERM, stop)
    if how.startswith("time:"):
        try:
            rc = child.wait(float(how[5:]))
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGTERM)
            child.wait()
            print("slurmstepd: error: *** STEP 7.0 ON node-1 CANCELLED AT 2026-12-09T10:00:00 DUE TO TIME LIMIT ***",
                  file=sys.stderr)
            print("srun: error: node-1: task 0: Terminated", file=sys.stderr)
            sys.exit(1)
    rc = child.wait()
    if stopped:
        sys.exit(128 + stopped[0])
    if how == "oom":
        print("slurmstepd: error: Detected 1 oom_kill event in StepId=7.0. Some of the step tasks have been OOM "
              "Killed.", file=sys.stderr)
        print("srun: error: node-1: task 0: Out Of Memory", file=sys.stderr)
        sys.exit(1)
    if rc:
        print("srun: error: node-1: task 0: %s" % ("Exited with exit code %d" % rc if rc > 0 else "Terminated"),
              file=sys.stderr)
    sys.exit(rc if rc > 0 else 1 if rc else 0)
    """
CPU_SCANCEL = """\
    import os, signal, sys
    jobs = os.environ["FAKE_JOBS"]
    with open(os.path.join(jobs, "scancel.log"), "a") as f:
        f.write(" ".join(sys.argv[1:]) + "\\n")
    for a in sys.argv[1:]:
        if a.startswith("--name="):
            try:
                os.killpg(int(open(os.path.join(jobs, a[7:])).read()), signal.SIGTERM)
            except (OSError, ValueError):
                pass
    """
CPU_CMD = """\
    import os, sys, time
    # the command in the job: each argument a step; out:/err: a line, part: stderr without a newline, sleep:,
    # exit:, where: its directory, its environment's FOO and its standard input
    for a in sys.argv[1:]:
        what, _, v = a.partition(":")
        if what == "out":
            print(v, flush=True)
        elif what == "err":
            print(v, file=sys.stderr, flush=True)
        elif what == "part":
            sys.stderr.write(v)
            sys.stderr.flush()
        elif what == "sleep":
            time.sleep(float(v))
        elif what == "exit":
            sys.exit(int(v))
        elif what == "where":
            print(os.getcwd(), os.environ.get("FOO"), repr(sys.stdin.read()), flush=True)
    """


@pytest.fixture
def cpu_job(tmp_path):
    """cpu-job.sh with stand-ins for srun and scancel, a site with a CPU partition, a working directory; run(*cmd,
    **env) runs it on the stand-in command, popen(...) starts it."""
    app, bin_, jobs, work, tmp = (tmp_path / d for d in ("app", "bin", "jobs", "work", "tmp"))
    for d in (app, bin_, jobs, work, tmp):
        d.mkdir()
    for where, body in ((bin_ / "srun", CPU_SRUN), (bin_ / "scancel", CPU_SCANCEL), (app / "cmd.py", CPU_CMD)):
        where.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        where.chmod(0o755)
    (tmp_path / "site.sh").write_text("# a site for the test\nIL_CPU_PARTITION=cpu-part\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SLURM_", "CPU_JOB_", "IL_", "FAKE_"))}
    env.update(FAKE_JOBS=str(jobs), TMPDIR=str(tmp), PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}",
               IL_SITE=str(tmp_path / "site.sh"))
    wrapper = [os.path.join(DEPLOY, "cpu-job.sh")]

    def run(*cmd, **extra):
        return subprocess.run(wrapper + [str(app / "cmd.py"), *cmd], env=dict(env, **extra), cwd=work,
                              capture_output=True, text=True, timeout=30)

    def popen(*cmd, **extra):
        return subprocess.Popen(wrapper + [str(app / "cmd.py"), *cmd], env=dict(env, **extra), cwd=work,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def sruns():
        try:
            return [json.loads(line) for line in (jobs / "srun.jsonl").read_text().splitlines()]
        except FileNotFoundError:
            return []
    return types.SimpleNamespace(run=run, popen=popen, sruns=sruns, jobs=jobs, work=work, tmp=tmp, env=env,
                                 wrapper=wrapper)


def soon(cond, wait=10):
    end = time.monotonic() + wait
    while not cond():
        assert time.monotonic() < end
        time.sleep(0.05)


def gone(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    return False


def test_cpu_job_passes_the_command_through(cpu_job):
    """The command in a job of its own (inside an allocation too), in the caller's directory with the caller's
    environment and no standard input; its output, its standard error to the last byte and its status are the
    caller's; the defaults and the site's partition."""
    done = cpu_job.run("out:hello", "err:warn", "where", "part:tail", "exit:3", FOO="bar", SLURM_JOB_ID="7",
                       SLURM_NTASKS="4", SLURM_CONF="/c")
    assert (done.returncode, done.stdout, done.stderr) == (3, f"hello\n{cpu_job.work} bar ''\n", "warn\ntail")
    srun = cpu_job.sruns()[-1]
    opts = srun["opts"]
    assert opts == {"--quiet": "", "--job-name": opts["--job-name"], "--nodes": "1", "--ntasks": "1",
                    "--cpus-per-task": "2", "--mem": "4G", "--time": "15", "--chdir": str(cpu_job.work),
                    "--partition": "cpu-part"}
    assert opts["--job-name"].startswith("cpu-job-") and srun["slurm"] == ["SLURM_CONF"]
    for status in ("0", "1", "125"):            # a 125 of the command's own: without a line of cpu-job's
        done = cpu_job.run("err:its own", f"exit:{status}")
        assert (done.returncode, done.stdout, done.stderr) == (int(status), "", "its own\n")
    # the settings; outside an allocation the SLURM_* variables stay
    done = cpu_job.run("out:x", CPU_JOB_CORES="8", CPU_JOB_MEM="8192", CPU_JOB_TL="30", CPU_JOB_PARTITION="",
                       CPU_JOB_NODE="cpu-7", CPU_JOB_NAME="load", SLURM_ACCOUNT="a")
    assert (done.returncode, done.stdout, done.stderr) == (0, "x\n", "")
    srun = cpu_job.sruns()[-1]
    opts = srun["opts"]
    assert (opts["--cpus-per-task"], opts["--mem"], opts["--time"], opts["--nodelist"]) == ("8", "8192", "30", "cpu-7")
    assert "--partition" not in opts and srun["slurm"] == ["SLURM_ACCOUNT"] and opts["--job-name"].startswith("load-")
    assert os.listdir(cpu_job.tmp) == []


def test_cpu_job_passes_the_output_on_as_it_comes(cpu_job):
    p = cpu_job.popen("out:first", "err:early", "sleep:3", "out:last")
    t0 = time.monotonic()
    assert p.stdout.readline() == "first\n" and p.stderr.readline() == "early\n"
    assert time.monotonic() - t0 < 2.5 and p.poll() is None
    out, err = p.communicate(timeout=10)
    assert (p.returncode, out, err) == (0, "last\n", "")


def test_cpu_job_tells_the_jobs_failure_apart(cpu_job):
    """A command that did not run to its end: 125, srun's lines, and one last line that says why, Slurm's line on
    the job in it (a *** line first)."""
    name = lambda done: re.search(r"job (cpu-job-[0-9]+) ", done.stderr.splitlines()[-1]).group(1)
    done = cpu_job.run("out:x", FAKE_SRUN="no-job")
    assert (done.returncode, done.stdout) == (125, "")
    assert done.stderr == ("srun: error: Unable to allocate resources: Invalid partition name specified\n"
                           f"cpu-job: job {name(done)} ended before its command did (srun exit status 1): "
                           "srun: error: Unable to allocate resources: Invalid partition name specified\n")
    done = cpu_job.run("out:x", "err:y", "sleep:30", FAKE_SRUN="time:1")
    assert (done.returncode, done.stdout) == (125, "x\n")
    assert done.stderr.splitlines()[:3] == [
        "y", "slurmstepd: error: *** STEP 7.0 ON node-1 CANCELLED AT 2026-12-09T10:00:00 DUE TO TIME LIMIT ***",
        "srun: error: node-1: task 0: Terminated"]
    assert done.stderr.splitlines()[3:] == [
        f"cpu-job: job {name(done)} ended before its command did (srun exit status 1): slurmstepd: error: *** STEP "
        "7.0 ON node-1 CANCELLED AT 2026-12-09T10:00:00 DUE TO TIME LIMIT ***"]
    done = cpu_job.run("out:x", "exit:0", FAKE_SRUN="oom")
    assert (done.returncode, done.stdout) == (125, "x\n")
    assert done.stderr.splitlines()[-1] == (f"cpu-job: job {name(done)} failed after its command ended with status 0 "
                                            "(srun exit status 1): srun: error: node-1: task 0: Out Of Memory")
    # the command not there: the shell's 127 in the job, as the command's
    done = subprocess.run(cpu_job.wrapper + ["no-such-command"], env=cpu_job.env, cwd=cpu_job.work,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 127 and "no-such-command" in done.stderr and "cpu-job: " not in done.stderr
    assert os.listdir(cpu_job.tmp) == []


def test_cpu_job_checks_its_settings(cpu_job):
    """No job, 125 and one line, for a wrong setting, no command or no site (the line lists the sites)."""
    sites = sorted(f[:-3] for f in os.listdir(os.path.join(DEPLOY, "sites")) if f.endswith(".sh"))
    for extra, why in (({"CPU_JOB_CORES": "0"}, "cpu-job: CPU_JOB_CORES=0 is not a whole number above zero"),
                       ({"CPU_JOB_TL": "1.5"}, "cpu-job: CPU_JOB_TL=1.5 is not a whole number above zero"),
                       ({"CPU_JOB_TL": ""}, None), ({"CPU_JOB_MEM": "0"}, "cpu-job: CPU_JOB_MEM=0 is not "),
                       ({"CPU_JOB_MEM": "4.5G"}, "cpu-job: CPU_JOB_MEM=4.5G is not "),
                       ({"CPU_JOB_MEM": "G"}, "cpu-job: CPU_JOB_MEM=G is not "),
                       ({"IL_SITE": ""}, "cpu-job: site.sh: IL_SITE is not set; "),
                       ({"IL_SITE": "elsewhere"}, "cpu-job: site.sh: IL_SITE=elsewhere names no site file; ")):
        done = cpu_job.run("out:x", **extra)
        if why is None:                         # empty: the default
            assert done.returncode == 0 and cpu_job.sruns()[-1]["opts"]["--time"] == "15"
            continue
        assert (done.returncode, done.stdout) == (125, "") and done.stderr.startswith(why), extra
        assert done.stderr.count("\n") == 1 and ("IL_SITE" not in extra or f"({' '.join(sites)})" in done.stderr)
    done = subprocess.run(cpu_job.wrapper, env=cpu_job.env, capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout) == (125, "")
    assert done.stderr == "cpu-job: no command (usage: cpu-job.sh <command> [args...])\n"
    assert len(cpu_job.sruns()) == 1


def test_cpu_job_cancels_the_job_when_stopped(cpu_job):
    """TERM, INT and HUP cancel the job and end with 125 and a line that says so; KILL leaves it to the watchdog,
    and srun's last lines still pass."""
    import signal
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        p = cpu_job.popen("err:started", "sleep:30")
        name = f"cpu-job-{p.pid}"
        soon(lambda: (cpu_job.jobs / name).exists() and (cpu_job.jobs / name).read_text())
        job = int((cpu_job.jobs / name).read_text())
        assert p.stderr.readline() == "started\n"
        p.send_signal(sig)
        out, err = p.communicate(timeout=15)
        assert (p.returncode, out) == (125, "")
        assert err.splitlines()[-1] == f"cpu-job: stopped by {sig.name[3:]}, job {name} cancelled"
        assert f"--name={name}" in (cpu_job.jobs / "scancel.log").read_text().splitlines()
        soon(lambda: gone(job))
        soon(lambda: os.listdir(cpu_job.tmp) == [])
    p = cpu_job.popen("sleep:30")
    name = f"cpu-job-{p.pid}"
    soon(lambda: (cpu_job.jobs / name).exists() and (cpu_job.jobs / name).read_text())
    job = int((cpu_job.jobs / name).read_text())
    p.kill()
    p.wait(5)
    soon(lambda: f"--name={name}" in (cpu_job.jobs / "scancel.log").read_text().splitlines())
    soon(lambda: gone(job))
    soon(lambda: os.listdir(cpu_job.tmp) == [])
    out, err = p.communicate(timeout=10)        # the reader left behind ends after $TMP is gone: srun's lines, no error
    assert (out, err) == ("", "srun: error: node-1: task 0: Terminated\n")


# --- fetch.sbatch --------------------------------------------------------------------------------------------------
FETCH_REPO, FETCH_REV = "an-owner/a.model", "0123456789abcdef0123456789abcdef01234567"
FETCH_TOKEN = "hf_fetchTestMarker0123456789"         # a token's place in the environment: never in the output
FETCH_HF = """\
    import json, os, sys, time
    # a stand-in for the virtualenv's hf: what it was given and some of its environment into hf.jsonl; hf's own
    # directory and the files of FAKE_FILES (path: text) in --local-dir, its path on stdout; then FAKE_HF_SLEEP
    # seconds and the status FAKE_HF_STATUS
    env = {k: os.environ.get(k) for k in ("HF_HOME", "HF_HUB_CACHE", "HF_XET_CACHE", "HF_XET_CHUNK_CACHE_SIZE_BYTES",
                                         "HF_XET_FIXED_DOWNLOAD_CONCURRENCY", "HF_HUB_DISABLE_TELEMETRY", "NO_COLOR")}
    env["token there"] = "HF_TOKEN" in os.environ
    with open(os.path.join(os.environ["FAKE_OUT"], "hf.jsonl"), "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "env": env}) + "\\n")
    top = sys.argv[sys.argv.index("--local-dir") + 1]
    os.makedirs(os.path.join(top, ".cache", "huggingface", "download"), exist_ok=True)
    for path, text in json.loads(os.environ.get("FAKE_FILES", "{}")).items():
        os.makedirs(os.path.dirname(os.path.join(top, path)), exist_ok=True)
        with open(os.path.join(top, path), "w") as f:
            f.write(text)
    print(top, flush=True)
    time.sleep(float(os.environ.get("FAKE_HF_SLEEP", "0")))
    sys.exit(int(os.environ.get("FAKE_HF_STATUS", "0")))
    """
FETCH_HUB = """\
    # sitecustomize.py of the virtualenv's python, a stand-in for the hub: its list of a repository's files at a
    # commit from FAKE_TREE (the hub's entries), its answer on a file from FAKE_HEAD (null: the file is there); either
    # {"status": ..., "code": X-Error-Code} for a refusal, as the hub gives it, or {"error": text} for no answer; what
    # was asked into hub.jsonl
    import json, os
    import httpx2
    import huggingface_hub
    from huggingface_hub.hf_api import RepoFile, RepoFolder
    from huggingface_hub.utils import hf_raise_for_status

    def answer(what, where, **asked):
        with open(os.path.join(os.environ["FAKE_OUT"], "hub.jsonl"), "a") as f:
            f.write(json.dumps(dict(asked, what=what)) + "\\n")
        given = json.loads(os.environ.get("FAKE_" + what.upper()) or "null")
        if isinstance(given, dict) and "error" in given:
            raise ConnectionError(given["error"])
        if isinstance(given, dict):
            hf_raise_for_status(httpx2.Response(given["status"], request=httpx2.Request("GET", where),
                                                headers={"X-Error-Code": given["code"]} if given.get("code") else {}))
        return given

    def list_repo_tree(self, repo_id, path_in_repo=None, *, recursive=False, revision=None, token=None, **_):
        tree = answer("tree", f"https://huggingface.co/api/models/{repo_id}/tree/{revision}", repo=repo_id,
                      revision=revision, recursive=recursive, token=token or self.token)
        return iter([RepoFile(**e) if e["type"] == "file" else RepoFolder(**e) for e in tree])

    def get_hf_file_metadata(url, token=None, **_):
        answer("head", url, url=url, token=token)

    huggingface_hub.HfApi.list_repo_tree = list_repo_tree
    huggingface_hub.get_hf_file_metadata = get_hf_file_metadata

    if os.environ.get("FAKE_CGROUP"):       # a stand-in for the kernel's cgroup files: those under FAKE_CGROUP
        import builtins
        kernel_open = builtins.open

        def cgroup_open(file, *args, **kwargs):
            if isinstance(file, str) and (file == "/proc/self/cgroup" or file.startswith("/sys/fs/cgroup/")):
                file = os.environ["FAKE_CGROUP"] + file
            return kernel_open(file, *args, **kwargs)
        builtins.open = cgroup_open
    """
# a repository: its files, and how the hub keeps each (git; LFS, with a sha256, in Xet; Xet without an LFS sha256)
FETCH_FILES = {"README.md": "# a model\n", "config.json": '{"layers": 2}\n', "sub/w-1.gguf": "weights one\n",
               "sub/w-2.gguf": "weights two, longer\n", "sub/x.bin": "xet only\n"}
FETCH_STORE = {"sub/w-1.gguf": "lfs", "sub/w-2.gguf": "lfs", "sub/x.bin": "xet"}


def hub_entry(path, text):
    data = text.encode()
    entry = {"type": "file", "path": path, "size": len(data),
             "oid": hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()}
    if FETCH_STORE.get(path) == "lfs":
        entry.update(oid="f" * 40, xetHash="a" * 64,
                     lfs={"oid": hashlib.sha256(data).hexdigest(), "size": len(data), "pointerSize": 134})
    elif FETCH_STORE.get(path) == "xet":
        entry.update(oid="f" * 40, xetHash="b" * 64)
    return entry


FETCH_TREE = json.dumps([{"type": "directory", "path": "sub", "oid": "d" * 40}] +
                        [hub_entry(p, t) for p, t in FETCH_FILES.items()])


@pytest.fixture
def fetch(tmp_path):
    """fetch.sbatch as the job submit.sh submits, with stand-ins for the virtualenv's hf and the hub (the virtualenv's
    python is this one), a home, a site, the hub's list of FETCH_FILES, and HF_TOKEN set; job(**env) runs it,
    popen(**env) starts it (an env value None: unset); each run checks that the token is not in its output. hub(),
    hf(): what they were asked."""
    venv, site_dir, out, home, tmp, work = (tmp_path / d for d in ("env", "site", "out", "home", "tmp", "work"))
    for d in (venv / "bin", site_dir, out, home, tmp, work):
        d.mkdir(parents=True)
    for where, body in ((venv / "bin" / "hf", f"#!{sys.executable}\n" + textwrap.dedent(FETCH_HF)),
                        (venv / "bin" / "python",
                         f"#!/bin/sh\nPYTHONPATH='{site_dir}' exec '{sys.executable}' \"$@\"\n")):
        where.write_text(body)
        where.chmod(0o755)
    (site_dir / "sitecustomize.py").write_text(textwrap.dedent(FETCH_HUB))
    (tmp_path / "site.sh").write_text("# a site for the test\nIL_CPU_PARTITION=cpu-part\n")
    (work / "x.json").write_text("{}\n")            # a file a pattern would match, were it globbed here
    dest = tmp_path / "models" / "a-model"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("SLURM_", "IL_", "FETCH_", "FAKE_", "HF_", "HUGGING", "PYTHON", "OMP_"))}
    env.update(HOME=str(home), TMPDIR=str(tmp), IL_SITE=str(tmp_path / "site.sh"), IL_ENV=str(venv),
               IL_RUN=str(tmp_path / "run"), FAKE_OUT=str(out), FAKE_TREE=FETCH_TREE, HF_TOKEN=FETCH_TOKEN,
               FETCH_REPO=FETCH_REPO, FETCH_REVISION=FETCH_REV, FETCH_DIR=str(dest),
               SLURM_JOB_ID="7", IL_SUBMITTED="fetch.sbatch", IL_STACK=os.path.dirname(DEPLOY))
    script = os.path.join(DEPLOY, "fetch.sbatch")

    def env_of(extra):
        return {k: v for k, v in {**env, **extra}.items() if v is not None}

    def quiet(done):
        assert FETCH_TOKEN not in done.stdout + done.stderr
        return done

    def job(**extra):
        return quiet(subprocess.run([script], env=env_of(extra), cwd=work, capture_output=True, text=True, timeout=60))

    def popen(**extra):
        return subprocess.Popen([script], env=env_of(extra), cwd=work, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True, start_new_session=True)

    def asked(name):
        try:
            return [json.loads(line) for line in (out / f"{name}.jsonl").read_text().splitlines()]
        except FileNotFoundError:
            return []
    return types.SimpleNamespace(job=job, popen=popen, hub=lambda: asked("hub"),
                                 hf=lambda: asked("hf"), dest=dest, home=home, tmp=tmp, run=tmp_path / "run")


def fetch_lines(done):
    """The output's lines, its times as 0 s."""
    return [re.sub(r"(done|checked) in \d+ s", r"\1 in 0 s", line) for line in done.stdout.splitlines()]


def test_fetch_refuses_wrong_settings(fetch):
    """A setting missing or malformed: one line, nothing fetched (nothing checked, for a check alone); nothing asked
    of the hub, no FETCH_DIR made. A token is no setting."""
    for wrong, why in (
            (dict(FETCH_REPO=None), "FETCH_REPO is not set: the repository, owner/name"),
            (dict(FETCH_REPO="a-model"), "FETCH_REPO=a-model is not owner/name"),
            (dict(FETCH_REPO="an-owner/../x"), "FETCH_REPO=an-owner/../x is not owner/name"),
            (dict(FETCH_REPO="a/b/c"), "FETCH_REPO=a/b/c is not owner/name"),
            (dict(FETCH_REVISION=None), "FETCH_REVISION is not set: the commit, its 40 hex digits"),
            (dict(FETCH_REVISION="main"), "FETCH_REVISION=main is not a commit's 40 hex digits"),
            (dict(FETCH_REVISION=FETCH_REV[:12]), f"FETCH_REVISION={FETCH_REV[:12]} is not a commit's 40 hex digits"),
            (dict(FETCH_REVISION=FETCH_REV.upper()),
             f"FETCH_REVISION={FETCH_REV.upper()} is not a commit's 40 hex digits"),
            (dict(FETCH_DIR=None), "FETCH_DIR is not set: the directory the files go into"),
            (dict(FETCH_DIR=""), "FETCH_DIR is not set: the directory the files go into"),
            (dict(FETCH_DIR="models/m"), "FETCH_DIR=models/m is not an absolute path"),
            (dict(FETCH_STREAMS="0"), "FETCH_STREAMS=0 is not a whole number above zero"),
            (dict(FETCH_STREAMS="2x"), "FETCH_STREAMS=2x is not a whole number above zero"),
            (dict(FETCH_CHECK_ONLY="yes"), "FETCH_CHECK_ONLY=yes is neither 0 nor 1"),
            (dict(FETCH_CHECK_ONLY="1"), f"FETCH_DIR={fetch.dest} is not there to check"),
            (dict(FETCH_TOKEN=FETCH_TOKEN), "FETCH_TOKEN is not a setting of fetch.sbatch (FETCH_REPO, FETCH_REVISION,"
                                            " FETCH_DIR, FETCH_INCLUDE, FETCH_STREAMS, FETCH_CHECK_ONLY)")):
        nothing = "nothing checked" if wrong.get("FETCH_CHECK_ONLY") == "1" else "nothing fetched"
        done = fetch.job(**wrong)
        assert (done.returncode, done.stdout, done.stderr) == (1, "", f"fetch.sbatch: {why}; {nothing}\n")
    assert (fetch.hub(), fetch.hf(), fetch.dest.exists(), fetch.run.exists()) == ([], [], False, False)


def test_fetch_fetches_with_hf_then_checks(fetch):
    """The hub's list at the commit, those of its files the patterns select (never globbed here), the hub asked for
    one of them; hf download at that commit with the patterns into FETCH_DIR, one file at a time in FETCH_STREAMS
    streams, its caches in FETCH_DIR/.cache, the token left to hf's own lookup; then each file checked: its sha256,
    its git blob sha1, or its size where the hub gives neither. Nothing left in $TMPDIR, nothing written in the home."""
    picked = {p: t for p, t in FETCH_FILES.items() if p != "README.md"}
    size = sum(len(t) for t in picked.values())
    done = fetch.job(FETCH_INCLUDE="*.json sub/", FETCH_STREAMS="2", FAKE_FILES=json.dumps(FETCH_FILES))
    assert (done.returncode, done.stderr) == (0, "")
    cores, cache = len(os.sched_getaffinity(0)), fetch.dest / ".cache"
    lines = fetch_lines(done)
    assert lines[3].startswith(f"fetch.sbatch: hf download done in 0 s; in {cache}: huggingface/ ")
    assert lines[:3] + lines[4:] == [
        f"fetch.sbatch: {FETCH_REPO} at {FETCH_REV}, files *.json sub/, in {fetch.dest}: fetched (streams: 2), then"
        f" checked (cores: {cores})",
        f"fetch.sbatch: the hub lists 4 files, {size} bytes",
        str(fetch.dest),
        "ok       config.json: 14 bytes, git blob sha1 as listed",
        "ok       sub/w-1.gguf: 12 bytes, sha256 as listed",
        "ok       sub/w-2.gguf: 20 bytes, sha256 as listed",
        "ok       sub/x.bin: 9 bytes as listed (the hub lists no sha256)",
        f"fetch.sbatch: 4 files, {size} bytes, revision {FETCH_REV}, checked in 0 s: OK"]
    assert fetch.hub() == [
        {"what": "tree", "repo": FETCH_REPO, "revision": FETCH_REV, "recursive": True, "token": None},
        {"what": "head", "url": f"https://huggingface.co/{FETCH_REPO}/resolve/{FETCH_REV}/config.json", "token": None}]
    assert fetch.hf() == [{"argv": ["download", FETCH_REPO, "--revision", FETCH_REV, "--include", "*.json", "--include",
                                    "sub/", "--local-dir", str(fetch.dest), "--max-workers", "1"],
                           "env": {"HF_HOME": None, "HF_HUB_CACHE": f"{cache}/hub", "HF_XET_CACHE": f"{cache}/xet",
                                   "HF_XET_CHUNK_CACHE_SIZE_BYTES": "0", "HF_XET_FIXED_DOWNLOAD_CONCURRENCY": "2",
                                   "HF_HUB_DISABLE_TELEMETRY": "1", "NO_COLOR": "1", "token there": True}}]
    assert (os.listdir(fetch.tmp), os.listdir(fetch.home)) == ([], [])
    # the whole repository (FETCH_INCLUDE empty), in the default number of streams
    done = fetch.job(FETCH_INCLUDE="", FAKE_FILES=json.dumps(FETCH_FILES))
    assert (done.returncode, done.stderr) == (0, "")
    lines = fetch_lines(done)
    assert lines[0] == (f"fetch.sbatch: {FETCH_REPO} at {FETCH_REV} in {fetch.dest}: fetched (streams: 4), then"
                        f" checked (cores: {cores})")
    assert lines[4] == "ok       README.md: 10 bytes, git blob sha1 as listed" and lines[-1].endswith(": OK")
    hf = fetch.hf()[-1]
    assert hf["argv"] == ["download", FETCH_REPO, "--revision", FETCH_REV, "--local-dir", str(fetch.dest),
                          "--max-workers", "1"]
    assert hf["env"]["HF_XET_FIXED_DOWNLOAD_CONCURRENCY"] == "4"


def test_fetch_check_finds_wrong_and_missing_files(fetch):
    """The check alone: no hf, no access needed (the hub refuses the files); a size, a sha256 or a git blob sha1
    other than listed is wrong, a file not there missing; a line each, the count on the last line, status 1. The same
    after a fetch that left a wrong file, which the job removes."""
    for path, text in FETCH_FILES.items():
        (fetch.dest / path).parent.mkdir(parents=True, exist_ok=True)
        (fetch.dest / path).write_text(text)
    (fetch.dest / "README.md").write_text("# A model\n")            # the same size
    (fetch.dest / "sub" / "w-1.gguf").write_text("weights\n")
    (fetch.dest / "sub" / "w-2.gguf").write_text("weights two, LONGER\n")
    (fetch.dest / "sub" / "x.bin").unlink()
    done = fetch.job(FETCH_CHECK_ONLY="1", FAKE_HEAD=json.dumps({"status": 401, "code": "GatedRepo"}))
    size, cores = sum(len(t) for t in FETCH_FILES.values()), len(os.sched_getaffinity(0))
    listed = {e["path"]: e for e in json.loads(FETCH_TREE)}
    sha1 = hashlib.sha1(b"blob 10\0# A model\n").hexdigest()
    sha256 = hashlib.sha256(b"weights two, LONGER\n").hexdigest()
    assert (done.returncode, done.stderr) == (1, "")
    assert fetch_lines(done) == [
        f"fetch.sbatch: {FETCH_REPO} at {FETCH_REV} in {fetch.dest}: the check only (cores: {cores})",
        f"fetch.sbatch: the hub lists 5 files, {size} bytes",
        f"WRONG    README.md: git blob sha1 {sha1}, the hub lists {listed['README.md']['oid']}",
        "ok       config.json: 14 bytes, git blob sha1 as listed",
        "WRONG    sub/w-1.gguf: 8 bytes, the hub lists 12",
        f"WRONG    sub/w-2.gguf: sha256 {sha256}, the hub lists {listed['sub/w-2.gguf']['lfs']['oid']}",
        "MISSING  sub/x.bin",
        f"fetch.sbatch: 5 files, {size} bytes, revision {FETCH_REV}, checked in 0 s: 3 wrong, 1 missing"]
    assert ([a["what"] for a in fetch.hub()], fetch.hf()) == (["tree"], [])
    # a fetch that leaves a wrong file
    done = fetch.job(FAKE_FILES=json.dumps(dict(FETCH_FILES, **{"sub/w-1.gguf": "w\n"})))
    assert (done.returncode, done.stderr) == (1, "")
    assert fetch_lines(done)[-4:] == [
        "WRONG    sub/w-1.gguf: 2 bytes, the hub lists 12, removed",
        "ok       sub/w-2.gguf: 20 bytes, sha256 as listed",
        "ok       sub/x.bin: 9 bytes as listed (the hub lists no sha256)",
        f"fetch.sbatch: 5 files, {size} bytes, revision {FETCH_REV}, checked in 0 s: 1 wrong (removed); submit the job"
        " again to fetch it again"]
    assert not (fetch.dest / "sub" / "w-1.gguf").exists()


def test_fetch_removes_a_wrong_file_the_next_fetch_fetches_it(fetch):
    """A check alone removes nothing. A fetch removes each file of its selection that the check finds of a wrong size
    or hash, says so on its line and on the last line, status 1; files not selected, not listed or not readable stay.
    The next fetch fetches the file again."""
    for path, text in FETCH_FILES.items():
        (fetch.dest / path).parent.mkdir(parents=True, exist_ok=True)
        (fetch.dest / path).write_text(text)
    (fetch.dest / "README.md").write_text("# A model\n")                   # wrong, and not in the fetch's selection
    (fetch.dest / "sub" / "w-2.gguf").write_text("weights two, LONGER\n")   # wrong, the same size
    (fetch.dest / "sub" / "notes.txt").write_text("not listed\n")
    sha256 = hashlib.sha256(b"weights two, LONGER\n").hexdigest()
    listed =hub_entry("sub/w-2.gguf", FETCH_FILES["sub/w-2.gguf"])["lfs"]["oid"]
    wrong = f"WRONG    sub/w-2.gguf: sha256 {sha256}, the hub lists {listed}"
    done = fetch.job(FETCH_CHECK_ONLY="1")
    assert (done.returncode, done.stderr) == (1, "")
    assert fetch_lines(done)[-3:] == [wrong, "ok       sub/x.bin: 9 bytes as listed (the hub lists no sha256)",
                                      f"fetch.sbatch: 5 files, {sum(len(t) for t in FETCH_FILES.values())} bytes,"
                                      f" revision {FETCH_REV}, checked in 0 s: 2 wrong"]
    assert ((fetch.dest / "README.md").read_text(), (fetch.dest / "sub" / "w-2.gguf").read_text()) == (
        "# A model\n", "weights two, LONGER\n")
    # a fetch of sub/ that leaves w-2.gguf as it is (hf skips it); x.bin a directory: not readable, not removed
    (fetch.dest / "sub" / "x.bin").unlink()
    (fetch.dest / "sub" / "x.bin").mkdir()
    size = sum(len(t) for p, t in FETCH_FILES.items() if p.startswith("sub/"))
    done = fetch.job(FETCH_INCLUDE="sub/", FAKE_FILES="{}")
    assert (done.returncode, done.stderr) == (1, "")
    assert fetch_lines(done)[-4:] == [
        "ok       sub/w-1.gguf: 12 bytes, sha256 as listed",
        wrong + ", removed",
        "WRONG    sub/x.bin: not readable (Is a directory)",
        f"fetch.sbatch: 3 files, {size} bytes, revision {FETCH_REV}, checked in 0 s: 2 wrong (1 of them removed);"
        " submit the job again to fetch it again"]
    assert sorted(os.listdir(fetch.dest / "sub")) == ["notes.txt", "w-1.gguf", "x.bin"]
    assert (fetch.dest / "README.md").read_text() == "# A model\n"
    # the next fetch fetches it (x.bin set right by hand)
    (fetch.dest / "sub" / "x.bin").rmdir()
    done = fetch.job(FETCH_INCLUDE="sub/", FAKE_FILES=json.dumps({p: FETCH_FILES[p] for p in ("sub/w-2.gguf",
                                                                                               "sub/x.bin")}))
    assert (done.returncode, done.stderr) == (0, "")
    assert fetch_lines(done)[-3:] == [
        "ok       sub/w-2.gguf: 20 bytes, sha256 as listed",
        "ok       sub/x.bin: 9 bytes as listed (the hub lists no sha256)",
        f"fetch.sbatch: 3 files, {size} bytes, revision {FETCH_REV}, checked in 0 s: OK"]


def test_fetch_stays_inside_fetch_dir(fetch, tmp_path):
    """A path in the hub's list that is not inside FETCH_DIR stops the job before anything is fetched or checked, with
    one line; a wrong file that a link to a directory leads out of FETCH_DIR is not removed."""
    fetch.dest.mkdir(parents=True)
    for path in ("../outside.txt", "/etc/outside.txt", "sub/../../outside.txt", "./config.json", "sub//w-3.gguf"):
        tree = json.dumps(json.loads(FETCH_TREE) + [hub_entry(path, "out\n")])
        for check_only, nothing in (("0", "nothing fetched"), ("1", "nothing checked")):
            done = fetch.job(FAKE_TREE=tree, FETCH_CHECK_ONLY=check_only, FAKE_FILES=json.dumps(FETCH_FILES))
            assert (done.returncode, done.stderr) == (
                1, f"fetch.sbatch: the hub lists a file at {path!r}, not a path inside FETCH_DIR; {nothing}\n")
    assert ({a["what"] for a in fetch.hub()}, fetch.hf(), os.listdir(fetch.dest)) == ({"tree"}, [], [])
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "w-1.gguf").write_text("weights\n")
    (fetch.dest / "sub").symlink_to(outside)
    done = fetch.job(FETCH_INCLUDE="sub/w-1.gguf", FAKE_FILES="{}")
    assert (done.returncode, done.stderr) == (1, "")
    assert fetch_lines(done)[-2:] == [
        "WRONG    sub/w-1.gguf: 8 bytes, the hub lists 12; not removed: a link leads its directory out of FETCH_DIR",
        f"fetch.sbatch: 1 file, 12 bytes, revision {FETCH_REV}, checked in 0 s: 1 wrong"]
    assert (outside / "w-1.gguf").read_text() == "weights\n"


def test_fetch_prints_its_peak_memory(fetch, tmp_path):
    """The line before the last: the memory.peak of the job's cgroup (cgroup v2), page cache included; after the
    check, after hf download failing, on TERM. Where the kernel has none for the job: no line, no error."""
    kernel = tmp_path / "kernel"
    job = kernel / "sys/fs/cgroup/system.slice/slurmstepd.scope/job_7"
    (job / "step_batch/user/task_0").mkdir(parents=True)
    (job / "memory.peak").write_text("3435973836\n")
    (job / "step_batch/user/task_0/memory.peak").write_text("1048576\n")
    (kernel / "proc/self").mkdir(parents=True)
    (kernel / "proc/self/cgroup").write_text("0::/system.slice/slurmstepd.scope/job_7/step_batch/user/task_0\n")
    line = ("fetch.sbatch: the job's peak memory 3.2 GiB (3435973836 bytes, memory.peak of its cgroup: page cache"
            " included)")
    files = json.dumps(FETCH_FILES)
    for check_only in ("0", "1"):
        done = fetch.job(FAKE_CGROUP=str(kernel), FAKE_FILES=files, FETCH_CHECK_ONLY=check_only)
        assert (done.returncode, done.stderr) == (0, "")
        assert fetch_lines(done)[-2] == line and fetch_lines(done)[-1].endswith(": OK")
    done = fetch.job(FAKE_CGROUP=str(kernel), FAKE_HF_STATUS="2")
    assert (done.returncode, done.stdout.splitlines()[-1], done.stderr.count("\n")) == (1, line, 1)
    p = fetch.popen(FAKE_CGROUP=str(kernel), FAKE_HF_SLEEP="30")
    soon(lambda: len(fetch.hf()) == 3, wait=30)
    os.killpg(p.pid, signal.SIGTERM)
    out, err = p.communicate(timeout=20)
    assert (p.returncode, out.splitlines()[-1], err.splitlines()[-1]) == (
        143, line, "fetch.sbatch: stopped by TERM (the time limit, or scancel); submitted again, it goes on")
    # no memory.peak, or a cgroup of another job: no line
    for gone in (dict(SLURM_JOB_ID="8"), dict(SLURM_JOB_ID=None), {}):
        if not gone:
            (job / "memory.peak").unlink()
        done = fetch.job(FAKE_CGROUP=str(kernel), FAKE_FILES=files, **gone)
        assert (done.returncode, done.stderr) == (0, "")
        assert "peak memory" not in done.stdout and fetch_lines(done)[-1].endswith(": OK")


def test_fetch_refuses_when_the_hub_refuses(fetch):
    """The hub refusing the list or the file it is asked for (a gated repository lists its files to all), a wrong
    name or commit, no answer, no file the patterns select: the last line says which, status 1; hf not run, nothing
    made in FETCH_DIR."""
    gated = f"the hub refused {FETCH_REPO} (HTTP %d, a gated repository): access or token missing"
    for tree, head, why in (
            (None, {"status": 401, "code": "GatedRepo"}, gated % 401),
            (None, {"status": 403, "code": "GatedRepo"}, gated % 403),
            (None, {"status": 403}, f"the hub refused {FETCH_REPO} (HTTP 403): access or token missing"),
            ({"status": 401}, None,
             f"the hub shows no repository {FETCH_REPO} (HTTP 401): a wrong name, or access or token missing"),
            ({"status": 404, "code": "RepoNotFound"}, None,
             f"the hub shows no repository {FETCH_REPO} (HTTP 404): a wrong name, or access or token missing"),
            ({"status": 404, "code": "RevisionNotFound"}, None, f"{FETCH_REPO} has no revision {FETCH_REV} (HTTP 404)"),
            ({"status": 500}, None, f"the hub did not answer on {FETCH_REPO} (HTTP 500)"),
            ({"error": "no route to the hub\nsecond line"}, None,
             f"no answer from the hub on {FETCH_REPO}: ConnectionError: no route to the hub")):
        done = fetch.job(FAKE_TREE=json.dumps(tree) if tree else FETCH_TREE, FAKE_HEAD=json.dumps(head))
        assert (done.returncode, done.stderr) == (1, f"fetch.sbatch: {why}; nothing fetched\n")
        assert done.stdout.count("\n") == 1
    done = fetch.job(FETCH_INCLUDE="*.safetensors sub/*.bin.*")
    assert (done.returncode, done.stderr) == (
        1, f"fetch.sbatch: no file of {FETCH_REPO} at {FETCH_REV} matches FETCH_INCLUDE=*.safetensors sub/*.bin.*;"
           " nothing fetched\n")
    assert (fetch.hf(), fetch.dest.exists()) == ([], False)


def test_fetch_goes_on_after_an_earlier_run(fetch):
    """What hf download left of files it did not finish is removed first, its own metadata stays; hf download failing:
    its status on the last line, status 1, no check."""
    download = fetch.dest / ".cache" / "huggingface" / "download"
    (download / "sub").mkdir(parents=True)
    (download / "sub" / "w-1.gguf.0a1b2c3d.incomplete").write_text("weig")
    (download / "config.json.metadata").write_text("meta\n")
    done = fetch.job(FAKE_FILES=json.dumps(FETCH_FILES))
    assert (done.returncode, done.stderr) == (0, "")
    assert fetch_lines(done)[2] == (f"fetch.sbatch: removed what an earlier run left of files it did not finish in"
                                    f" {download} (1)")
    assert (sorted(os.listdir(download)), os.listdir(download / "sub")) == (["config.json.metadata", "sub"], [])
    done = fetch.job(FAKE_FILES="{}", FAKE_HF_STATUS="2")
    assert (done.returncode, done.stderr) == (1, "fetch.sbatch: hf download ended with status 2 (its lines above);"
                                                 " submitted again, the job goes on: the files it finished stay\n")
    assert fetch_lines(done)[-1] == str(fetch.dest)


def test_fetch_one_job_per_directory(fetch):
    (fetch.dest / ".cache").mkdir(parents=True)
    with open(fetch.dest / ".cache" / "fetch.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        done = fetch.job()
    assert (done.returncode, done.stderr) == (1, f"fetch.sbatch: another job holds {fetch.dest}/.cache/fetch.lock: one"
                                                 " job per FETCH_DIR at a time; nothing fetched\n")
    assert fetch.hf() == []
    done = fetch.job(FAKE_FILES=json.dumps(FETCH_FILES))
    assert (done.returncode, done.stderr) == (0, "")


def test_fetch_stopped_by_term(fetch):
    """TERM (the time limit, scancel) to the job's processes: its line last, status 143, nothing left in $TMPDIR."""
    p = fetch.popen(FAKE_HF_SLEEP="30")
    soon(lambda: fetch.hf() != [], wait=30)
    os.killpg(p.pid, signal.SIGTERM)
    out, err = p.communicate(timeout=10)
    assert FETCH_TOKEN not in out + err
    assert (p.returncode, err.splitlines()[-1]) == (
        143, "fetch.sbatch: stopped by TERM (the time limit, or scancel); submitted again, it goes on")
    assert os.listdir(fetch.tmp) == []


# --- verinf/zkp-prove.py, zkp-prove.sbatch, zkp-enrol.sbatch: the model, ZKP_DRIVER -------------------------------

VERINF = os.path.join(DEPLOY, "verinf")
ZKP_KM, ZKP_CT_IN, ZKP_CT_OUT = bytes(range(40)), bytes(range(100, 112)), bytes(range(200, 208))
ZKP_ENTRY = {"key_material": ZKP_KM.hex(), "H2": hashlib.sha256(ZKP_KM).hexdigest(), "tokens_in": [1, 2, 3],
             "tokens_out": [4, 5], "ct_in": ZKP_CT_IN.hex(), "ct_out": ZKP_CT_OUT.hex(),
             "H1_in": hashlib.sha256(ZKP_CT_IN).hexdigest(), "H1_out": hashlib.sha256(ZKP_CT_OUT).hexdigest()}
ZKP_TAIL = ["--nonce", "0" * 16, "--key-commit", ZKP_ENTRY["H2"], "--ct-in", ZKP_CT_IN.hex(), "--ct-out",
            ZKP_CT_OUT.hex()]
ZKP_7B_ARGS = ["--request", "1,2,3", "--response", "4,5", "--t-queries", "10", "--ui-s-b", "64"] + ZKP_TAIL
ZKP_MAV_ARGS = ["--request", "1,2,3", "--response", "4,5", "--t-queries", "54"] + ZKP_TAIL + ["--maverick"]
ZKP_SBATCH = """\
    import json, os, sys, time
    # a stand-in for `sbatch --wait`: what it was given, a job id, then a proof; with ZKP_TEST_HOLD it holds until
    # scancel's stand-in has run
    rec = os.environ["ZKP_TEST_REC"]
    export = dict(kv.split("=", 1) for kv in next(a for a in sys.argv if a.startswith("--export=ALL,"))[13:].split(","))
    with open(os.path.join(export["ZKP_DIR"], "driver.args"), "rb") as f:
        args = [a.decode() for a in f.read().split(b"\\0")[:-1]]
    with open(os.path.join(rec, "sbatch.json"), "w") as f:
        json.dump({"argv": sys.argv[1:], "export": export, "args": args}, f)
    print(4242, flush=True)
    if os.environ.get("ZKP_TEST_HOLD"):
        for _ in range(300):
            if os.path.exists(os.path.join(rec, "scancel.log")):
                break
            time.sleep(0.1)
        sys.exit(1)
    with open(os.path.join(export["ZKP_DIR"], "proof.json"), "w") as f:
        f.write("a proof")
    """
ZKP_SQUEUE = """\
    import json, os, sys
    # a stand-in for squeue: the call's job (4242) among others in the queue, some with like comments
    rec = os.environ["ZKP_TEST_REC"]
    with open(os.path.join(rec, "squeue.json"), "w") as f:
        json.dump(sys.argv[1:], f)
    argv = json.load(open(os.path.join(rec, "sbatch.json")))["argv"]
    mine = next(a for a in argv if a.startswith("--comment="))[10:]
    print(f"4240 zkp-aaaaaaaa\\n4241 (null)\\n4242 {mine}\\n4243 {mine}x\\n4244 x{mine}\\n4245 a {mine}")
    """
ZKP_SCANCEL = """\
    import os, sys
    with open(os.path.join(os.environ["ZKP_TEST_REC"], "scancel.log"), "a") as f:
        f.write(" ".join(sys.argv[1:]) + "\\n")
    """


@pytest.fixture
def zkp(tmp_path):
    """zkp-prove.py against stand-ins for sbatch, squeue and scancel, through deploy/submit.sh and a test site."""
    bin_, rec, work = tmp_path / "bin", tmp_path / "rec", tmp_path / "work"
    bin_.mkdir()
    rec.mkdir()
    for name, body in (("sbatch", ZKP_SBATCH), ("squeue", ZKP_SQUEUE), ("scancel", ZKP_SCANCEL)):
        (bin_ / name).write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        (bin_ / name).chmod(0o755)
    (tmp_path / "site.sh").write_text(textwrap.dedent(SITE))
    (tmp_path / "entry.json").write_text(json.dumps(ZKP_ENTRY))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IL_", "TAP_", "ZKP_"))}
    env.update(PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}", IL_SITE=str(tmp_path / "site.sh"),
               IL_RUN=str(tmp_path / "run"), ZKP_WORK=str(work), ZKP_TEST_REC=str(rec))
    cmd = [sys.executable, os.path.join(VERINF, "zkp-prove.py")]

    def run(*args, **extra):                    # a setting given as None: not in the environment
        return subprocess.run(cmd + list(args), env={k: v for k, v in dict(env, **extra).items() if v is not None},
                              cwd=tmp_path, capture_output=True, text=True, timeout=60)

    def start(*args, **extra):
        return subprocess.Popen(cmd + list(args), env=dict(env, **extra), cwd=tmp_path, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)

    def sbatch():
        given = json.loads((rec / "sbatch.json").read_text())
        (rec / "sbatch.json").unlink()
        return given

    return types.SimpleNamespace(tmp=tmp_path, rec=rec, work=work, run=run, start=start, sbatch=sbatch,
                                 entry=str(tmp_path / "entry.json"), proof=str(tmp_path / "proof.json"))


def zkp_dry(zkp, **extra):
    """--dry-run's output, the call's directory name as zkp-NAME; nothing submitted, nothing left."""
    done = zkp.run("--dry-run", zkp.entry, zkp.proof, **extra)
    assert (done.returncode, done.stderr) == (0, "")
    name = re.search(r"/(zkp-\w{8})/entry\.json", done.stdout).group(1)
    assert os.listdir(zkp.work) == ["logs"] and os.listdir(zkp.rec) == []
    return done.stdout.replace(name, "zkp-NAME")


def test_zkp_prove_llama7b_mode_is_as_before(zkp):
    """ZKP_DRIVER unset, empty or llama7b: the driver arguments and the submit command of before (the dry run's output
    of the file before the mode, byte for byte), and sbatch given those; ZKP_CPUS and ZKP_MEM add their options only
    when set."""
    work, gpu = str(zkp.work), ["--partition=gpu-part", "--nodelist=gpu-0"]
    before = (f"driver (in the job, from the VerInf clone's prover/, ILK_ENTRY={work}/zkp-NAME/entry.json):\n"
              f"  python ../analysis/interlock_challenge.py {' '.join(ZKP_7B_ARGS)} --proof-out <node-local>/proof.json\n"
              f"submit: {DEPLOY}/submit.sh {VERINF}/zkp-prove.sbatch --wait --parsable --job-name=zkp-NAME "
              f"--output={work}/logs/zkp-NAME.out --time=40 --export=ALL,ZKP_DIR={work}/zkp-NAME,ILK_APP={VERINF}\n")
    for extra in ({}, {"ZKP_DRIVER": ""}, {"ZKP_DRIVER": "llama7b"}):
        assert zkp_dry(zkp, **extra) == before
        done = zkp.run(zkp.entry, zkp.proof, **extra)
        assert done.returncode == 0, done.stderr
        given = zkp.sbatch()
        name = given["export"]["ZKP_DIR"].rsplit("/", 1)[1]
        assert given["argv"] == gpu + ["--wait", "--parsable", f"--job-name={name}", f"--output={work}/logs/{name}.out",
                                       "--time=40", f"--export=ALL,ZKP_DIR={work}/{name},ILK_APP={VERINF}",
                                       os.path.join(VERINF, "zkp-prove.sbatch")]
        assert given["args"] == ZKP_7B_ARGS
        assert done.stderr == f"zkp-prove: job 4242 ({name}, with the packet), log {work}/logs/{name}.out\n"
        assert open(zkp.proof).read() == "a proof"
        os.unlink(zkp.proof)
    zkp.run(zkp.entry, zkp.proof, ZKP_CPUS="8", ZKP_MEM="64G")
    assert zkp.sbatch()["argv"][6:9] == ["--time=40", "--cpus-per-task=8", "--mem=64G"]


def test_zkp_prove_maverick_mode(zkp):
    """ZKP_DRIVER=maverick: the entry's arguments with --maverick and 54 opened columns, no bound scale; the job one
    of the Maverick jobs (one name, --dependency=singleton), its comment the call's directory, upstream's cores and
    memory, 100 min (300 with ZKP_SELF_CHECK=1, the driver's own check in the job), ZKP_DRIVER passed on; the settings
    override the defaults."""
    work, gpu = str(zkp.work), ["--partition=gpu-part", "--nodelist=gpu-0"]
    a, g, wc = " ".join(ZKP_MAV_ARGS), " --from-gguf $IL_MAVERICK_GGUF", " --weight-commitment <node-local>/maverick.wcommit"
    assert zkp_dry(zkp, ZKP_DRIVER="maverick") == (
        f"driver (in the job, from the VerInf clone's prover/, ILK_ENTRY={work}/zkp-NAME/entry.json):\n"
        f"  1. python ../demo/demo_maverick_full.py{g} --tokens <node-local>/tokens.json --witness-only\n"
        f"  2. python ../analysis/interlock_challenge.py {a} --admission-out <node-local>/admission.json{g}{wc}"
        f" --public-sz <1.'s Sz> --egress-dir <node-local> --cold-sweep-s <1.'s witness pass>\n"
        f"  3. python ../analysis/interlock_challenge.py {a}{g}{wc} --expected-weight-root <$IL_MAVERICK_ENROL/root>"
        f" --public-sz <1.'s Sz> --admission-report <node-local>/admission.json --proof-out <node-local>/proof.json\n"
        f"submit: {DEPLOY}/submit.sh {VERINF}/zkp-prove.sbatch --wait --parsable --job-name=ilstack-zkp-maverick"
        f" --dependency=singleton --comment=zkp-NAME --output={work}/logs/zkp-NAME.out --time=100 --cpus-per-task=32"
        f" --mem=200G --export=ALL,ZKP_DIR={work}/zkp-NAME,ILK_APP={VERINF},ZKP_DRIVER=maverick\n")
    done = zkp.run(zkp.entry, zkp.proof, ZKP_DRIVER="maverick")
    assert done.returncode == 0, done.stderr
    given = zkp.sbatch()
    name = given["export"]["ZKP_DIR"].rsplit("/", 1)[1]
    assert given["argv"] == gpu + [
        "--wait", "--parsable", "--job-name=ilstack-zkp-maverick", "--dependency=singleton", f"--comment={name}",
        f"--output={work}/logs/{name}.out", "--time=100", "--cpus-per-task=32", "--mem=200G",
        f"--export=ALL,ZKP_DIR={work}/{name},ILK_APP={VERINF},ZKP_DRIVER=maverick",
        os.path.join(VERINF, "zkp-prove.sbatch")]
    assert given["args"] == ZKP_MAV_ARGS
    assert done.stderr == f"zkp-prove: job 4242 ({name}, with the packet), log {work}/logs/{name}.out\n"
    assert open(zkp.proof).read() == "a proof"
    os.unlink(zkp.proof)
    for self_check, limit in (("0", "100"), ("", "100"), ("1", "300")):
        zkp.run(zkp.entry, zkp.proof, ZKP_DRIVER="maverick", ZKP_SELF_CHECK=self_check)
        assert zkp.sbatch()["argv"][8] == "--time=" + limit
        os.unlink(zkp.proof)
    zkp.run(zkp.entry, zkp.proof, ZKP_DRIVER="maverick", ZKP_SELF_CHECK="1", ZKP_T_QUERIES="80", ZKP_TL="500",
            ZKP_CPUS="8", ZKP_MEM="1T")
    given = zkp.sbatch()
    assert given["argv"][8:11] == ["--time=500", "--cpus-per-task=8", "--mem=1T"]
    assert given["argv"][11].endswith(",ZKP_DRIVER=maverick")
    assert given["args"][4:6] == ["--t-queries", "80"] and "--ui-s-b" not in given["args"]


def test_zkp_prove_refuses_before_submitting(zkp):
    """Another driver, a bound scale with the Maverick driver, a ZKP_SELF_CHECK neither 0 nor 1, or a time, core count
    or memory sbatch would read otherwise: one line, nothing submitted, no directory made; --dry-run alike."""
    mav = {"ZKP_DRIVER": "maverick"}
    mem = "is not a size for sbatch --mem (a whole number above zero, then K, M, G or T)"
    for extra, why in (({"ZKP_DRIVER": "llama2"}, "ZKP_DRIVER=llama2 is neither llama7b nor maverick"),
                       ({"ZKP_DRIVER": "Maverick"}, "ZKP_DRIVER=Maverick is neither llama7b nor maverick"),
                       (dict(mav, ZKP_S_B="64"), "ZKP_S_B is set; the Maverick driver's bound scale is its own"),
                       (dict(mav, ZKP_S_B=""), "ZKP_S_B is set; the Maverick driver's bound scale is its own"),
                       (dict(mav, ZKP_TL="0"), "ZKP_TL=0 is not a whole number of minutes above zero"),
                       (dict(mav, ZKP_SELF_CHECK="yes"), "ZKP_SELF_CHECK=yes is neither 0 (default) nor 1"),
                       ({"ZKP_SELF_CHECK": "2"}, "ZKP_SELF_CHECK=2 is neither 0 (default) nor 1"),
                       (dict(mav, ZKP_CPUS="0"), "ZKP_CPUS=0 is not a whole number of cores above zero"),
                       ({"ZKP_CPUS": "4x"}, "ZKP_CPUS=4x is not a whole number of cores above zero"),
                       (dict(mav, ZKP_MEM="200GB"), f"ZKP_MEM=200GB {mem}"),
                       (dict(mav, ZKP_MEM="0"), f"ZKP_MEM=0 {mem}"),
                       ({"ZKP_MEM": "2.5G"}, f"ZKP_MEM=2.5G {mem}")):
        for dry in ([], ["--dry-run"]):
            done = zkp.run(*dry, zkp.entry, zkp.proof, **extra)
            assert (done.returncode, done.stdout, done.stderr) == (1, "", f"zkp-prove: no proof: {why}\n"), extra
    assert not zkp.work.exists() and os.listdir(zkp.rec) == []


def test_zkp_prove_puts_maverick_proofs_in_the_sites_place(zkp):
    """ZKP_WORK unset: Maverick's calls work under the site's IL_MAVERICK_WORK (zkp-work there), Llama-2-7b's in
    ~/zkp-work whatever IL_MAVERICK_WORK says; ZKP_WORK set: there for both."""
    big, home = zkp.tmp / "big", zkp.tmp / "home"
    for driver, extra, where in (("maverick", {"IL_MAVERICK_WORK": str(big)}, big / "zkp-work"),
                                 ("maverick", {}, home / "zkp-work"),
                                 ("llama7b", {"IL_MAVERICK_WORK": str(big)}, home / "zkp-work"),
                                 ("maverick", {"IL_MAVERICK_WORK": str(big), "ZKP_WORK": str(zkp.work)}, zkp.work)):
        done = zkp.run(zkp.entry, zkp.proof, **dict({"ZKP_DRIVER": driver, "ZKP_WORK": None, "HOME": str(home)},
                                                    **extra))
        assert done.returncode == 0, done.stderr
        given = zkp.sbatch()
        name = given["export"]["ZKP_DIR"].rsplit("/", 1)[1]
        assert given["export"]["ZKP_DIR"] == f"{where}/{name}"
        assert f"--output={where}/logs/{name}.out" in given["argv"]
        assert done.stderr == f"zkp-prove: job 4242 ({name}, with the packet), log {where}/logs/{name}.out\n"
        os.unlink(zkp.proof)


def test_zkp_prove_puts_the_job_log_in_zkp_logs(zkp):
    """ZKP_LOGS set: the job's output file there (made if missing), the call's directory still in the site's place;
    empty: as unset."""
    big, home, logs = zkp.tmp / "big", zkp.tmp / "home", zkp.tmp / "home" / "zkp-logs"
    for given_logs, where in ((str(logs), logs), ("", big / "zkp-work" / "logs")):
        done = zkp.run(zkp.entry, zkp.proof, ZKP_DRIVER="maverick", ZKP_WORK=None, HOME=str(home),
                       IL_MAVERICK_WORK=str(big), ZKP_LOGS=given_logs)
        assert done.returncode == 0, done.stderr
        given = zkp.sbatch()
        name = given["export"]["ZKP_DIR"].rsplit("/", 1)[1]
        assert given["export"]["ZKP_DIR"] == f"{big}/zkp-work/{name}"
        assert f"--output={where}/{name}.out" in given["argv"]
        assert done.stderr == f"zkp-prove: job 4242 ({name}, with the packet), log {where}/{name}.out\n"
        os.unlink(zkp.proof)


def test_zkp_prove_passes_further_sbatch_options(zkp):
    """ZKP_SBATCH: its words, split as a shell would, after the command's own options and before --export, for both
    drivers; one of the command's own options (long, with or without its value, or short), words that do not
    start with an option, or a quote not closed: one line, nothing submitted, no directory made."""
    work = str(zkp.work)
    extra = "--constraint='h100 sxm' --qos=long -x gpu-9"
    done = zkp.run(zkp.entry, zkp.proof, ZKP_DRIVER="maverick", ZKP_SBATCH=extra)
    assert done.returncode == 0, done.stderr
    given = zkp.sbatch()
    name = given["export"]["ZKP_DIR"].rsplit("/", 1)[1]
    assert given["argv"][8:] == ["--time=100", "--cpus-per-task=32", "--mem=200G", "--constraint=h100 sxm",
                                 "--qos=long", "-x", "gpu-9",
                                 f"--export=ALL,ZKP_DIR={work}/{name},ILK_APP={VERINF},ZKP_DRIVER=maverick",
                                 os.path.join(VERINF, "zkp-prove.sbatch")]
    os.unlink(zkp.proof)
    assert zkp_dry(zkp, ZKP_SBATCH="--qos=long").endswith(
        f" --time=40 --qos=long --export=ALL,ZKP_DIR={work}/zkp-NAME,ILK_APP={VERINF}\n")
    assert zkp_dry(zkp, ZKP_SBATCH="") == zkp_dry(zkp)
    shutil.rmtree(zkp.work)
    own = "is zkp-prove.py's own (see its settings)"
    for value, why in (("--time=5", f"ZKP_SBATCH: --time=5 {own}"),
                       ("--qos=long --mem 10G", f"ZKP_SBATCH: --mem {own}"),
                       ("-t5", f"ZKP_SBATCH: -t5 {own}"),
                       ("-c 4", f"ZKP_SBATCH: -c {own}"),
                       ("--export=NONE", f"ZKP_SBATCH: --export=NONE {own}"),
                       ("--job-name=x", f"ZKP_SBATCH: --job-name=x {own}"),
                       ("--mem-per-cpu=4G", f"ZKP_SBATCH: --mem-per-cpu=4G {own}"),
                       ("--error=x.err", f"ZKP_SBATCH: --error=x.err {own}"),
                       ("long --qos", "ZKP_SBATCH=long --qos does not start with an option"),
                       ("--constraint='h100", "ZKP_SBATCH does not split (No closing quotation)")):
        for drv in ("llama7b", "maverick"):
            done = zkp.run(zkp.entry, zkp.proof, ZKP_DRIVER=drv, ZKP_SBATCH=value)
            assert (done.returncode, done.stdout, done.stderr) == (1, "", f"zkp-prove: no proof: {why}\n"), value
    assert not zkp.work.exists() and os.listdir(zkp.rec) == []


def test_zkp_prove_maverick_cancels_its_own_job_only(zkp):
    """Stopped (the stack's timeout), a call cancels the queued or running job whose comment is its directory's name,
    not the others under the shared name; killed, its watchdog does the same and removes the directory."""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        p = zkp.start(zkp.entry, zkp.proof, ZKP_DRIVER="maverick", ZKP_TEST_HOLD="1")
        soon(lambda: (zkp.rec / "sbatch.json").exists())
        work = json.loads((zkp.rec / "sbatch.json").read_text())["export"]["ZKP_DIR"]
        time.sleep(0.5)                                     # past the job id's line
        p.send_signal(sig)
        p.communicate(timeout=30)
        assert p.returncode == (143 if sig == signal.SIGTERM else -9)
        soon(lambda: not os.path.exists(work), wait=15)
        # the watchdog's cancel after the call's end (a second one after the stop's)
        lines = 2 if sig == signal.SIGTERM else 1
        soon(lambda: len((zkp.rec / "scancel.log").read_text().splitlines()) >= lines, wait=15)
        time.sleep(0.5)
        assert (zkp.rec / "scancel.log").read_text().splitlines() == ["4242"] * lines
        assert json.loads((zkp.rec / "squeue.json").read_text()) == ["--me", "-h", "-t", "PD,CF,R,S", "-o", "%i %k"]
        assert not os.path.exists(zkp.proof)
        for f in os.listdir(zkp.rec):
            os.unlink(zkp.rec / f)


ZKP_ROOT = "ab" * 32
ZKP_SEED = "SEED-0f1e2d3c4b5a69788796a5b4c3d2e1f0"      # the seed's place in the enrolment file: never in the output
ZKP_RECORD = """\
    import json, os, sys, time
    ENV = ("LIGERO_T_QUERIES", "LIGERO_ELL", "LIGERO_KDEG", "LIGERO_NLIG", "LIGERO_K_DEG", "LIGERO_N_LIG", "TMPDIR",
           "DEMO_SELF_POLICY", "VERINF_MODEL", "ILK_ENTRY", "LIGERO_VERIFY_PROOF", "HF_HUB_OFFLINE", "PYTHONPATH")
    a, fail = sys.argv[1:], os.environ.get("ZKP_TEST_FAIL", "")
    val = lambda o: a[a.index(o) + 1]
    rec = {"prog": os.path.basename(sys.argv[0]), "argv": a, "cwd": os.getcwd(),
           "env": {k: os.environ.get(k) for k in ENV}}
    if "--tokens" in a:
        rec["tokens"] = open(val("--tokens")).read()
    if "--weight-commitment" in a:
        st = os.stat(val("--weight-commitment"))
        rec["wc"] = {"nlink": st.st_nlink, "mode": st.st_mode & 0o777, "text": open(val("--weight-commitment")).read()}
    with open(os.environ["ZKP_TEST_RUNS"], "a") as f:
        f.write(json.dumps(rec) + "\\n")
    """
ZKP_DEMO = """\
    # a stand-in for demo/demo_maverick_full.py: the witness pass's lines the job reads; an enrolment and its root
    if "--witness-only" in a:
        if fail == "1":
            sys.exit("CUDA out of memory")
        print("[maverick-full +1.0s] witness pass 12.5s peakGPU=23.98GB", file=sys.stderr)
        if fail != "1-nosz":
            print("[maverick-full +2.0s] UI: Sz=123456  ->  10.0 bits total", file=sys.stderr)
        sys.exit(0)
    if "--enroll-weights" in a:
        if fail == "enrol":
            sys.exit("CUDA out of memory")
        with open(val("--enroll-weights"), "w") as f:
            f.write(SEED + " ledger:")
        print("[maverick-full +9.0s] enrolled 7 weight rows in 1.0s", file=sys.stderr)
        if fail != "enrol-noroot":
            print("root=" + ROOT)
        sys.exit(0)
    sys.exit(9)
    """
ZKP_CHALLENGE = """\
    # a stand-in for analysis/interlock_challenge.py: the admission report, or a proof; with the Maverick driver the
    # proof books its opened columns in the enrolment first, as the driver's ledger save does (a new file renamed in);
    # publish*: the proof as VerInf's dump_proof publishes it (a .part linked into place), the U line, then the
    # driver's own check (a child process, as verify_proof) of ZKP_TEST_CHECK_S seconds after its line, and its verdict
    if "--admission-out" in a:
        if fail == "2":
            sys.exit("NOT ADMISSIBLE")
        if fail != "2-noreport":
            with open(val("--admission-out"), "w") as f:
                f.write('{"report": 1}')
        sys.exit(0)
    if "--maverick" in a:
        wc = val("--weight-commitment")
        text = open(wc).read()
        with open(wc + ".tmp", "w") as f:
            f.write(text + "[opened]")
        os.replace(wc + ".tmp", wc)
        if fail == "3":
            sys.exit("CHALLENGE_RESULT verdict=FAIL")
        if fail == "3-hold":
            open(os.environ["ZKP_TEST_RUNS"] + ".held", "w").close()
            time.sleep(30)
            sys.exit(1)
    if fail == "early":
        sys.exit("[challenge] prover error: RuntimeError: CUDA out of memory")
    out = val("--proof-out")
    if fail.startswith("publish"):
        import subprocess
        with open(out + ".part", "w") as f:
            f.write("a proof")
        os.link(out + ".part", out)
        os.unlink(out + ".part")
        print("[challenge] U = 10.0000 bits over 2 tokens = 5.0000 bits/token", flush=True)
        check = subprocess.Popen(["sleep", os.environ.get("ZKP_TEST_CHECK_S", "60")])
        with open(os.environ["ZKP_TEST_RUNS"] + ".pids", "w") as f:
            f.write("%d %d" % (os.getpid(), check.pid))
        print("[challenge] verifying with the independent Rust verifier ...", flush=True)
        check.wait()
        verdict = "REJECT" if fail == "publish-reject" else "ACCEPT"
        print("[challenge] rust verifier: " + verdict, flush=True)
        sys.exit(1 if verdict == "REJECT" else 0)
    with open(out, "w") as f:
        f.write("a proof")
    print("CHALLENGE_RESULT verdict=PASS")
    """


@pytest.fixture
def zkp_job(tmp_path):
    """zkp-prove.sbatch and zkp-enrol.sbatch run here with bash, against a VerInf clone of stand-ins and a virtualenv
    whose python is this one; runs() gives the stand-ins' records (argv, directory, environment, the tokens file,
    the enrolment's link count, mode and content as they saw it); built() puts the clone's built verifier (a stand-in
    never run) in place."""
    clone, venv, enrol, gguf = tmp_path / "VerInf", tmp_path / "venv", tmp_path / "enrol", tmp_path / "m-Q4.gguf"
    verifier = clone / "verifier" / "target" / "release" / "verify_proof"
    for d in (clone / "prover", clone / "demo", clone / "analysis", verifier.parent, venv / "bin"):
        d.mkdir(parents=True)
    (venv / "bin" / "python").symlink_to(sys.executable)
    (venv / "bin" / "activate").write_text(f'PATH="{venv / "bin"}:$PATH"\n')
    head = f"SEED, ROOT = {ZKP_SEED!r}, {ZKP_ROOT!r}\n" + textwrap.dedent(ZKP_RECORD)
    (clone / "demo" / "demo_maverick_full.py").write_text(head + textwrap.dedent(ZKP_DEMO))
    (clone / "analysis" / "interlock_challenge.py").write_text(head + textwrap.dedent(ZKP_CHALLENGE))
    gguf.write_text("weights")

    def built():
        verifier.write_text("#!/bin/sh\nexit 9\n")
        verifier.chmod(0o755)

    built()
    zdir = tmp_path / "work" / "zkp-testtest"
    zdir.mkdir(parents=True, mode=0o700)
    runs_file = tmp_path / "runs.jsonl"
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("IL_", "TAP_", "ZKP_", "LIGERO_", "VERINF_", "DEMO_", "TORCH_", "CUDA_"))}
    env.update(HOME=str(tmp_path), ZKP_DIR=str(zdir), ILK_APP=VERINF, IL_VERINF=str(clone), IL_VERINF_ENV=str(venv),
               IL_MODEL=str(tmp_path / "Llama-2-7b-hf"), IL_MAVERICK_GGUF=str(gguf), IL_MAVERICK_ENROL=str(enrol),
               TORCH_EXTENSIONS_DIR=str(tmp_path / "ext"), ZKP_TEST_RUNS=str(runs_file))

    def enrolled():
        enrol.mkdir(mode=0o700)
        (enrol / "maverick.wcommit").write_text(ZKP_SEED + " ledger:")
        (enrol / "maverick.wcommit").chmod(0o600)
        (enrol / "root").write_text(ZKP_ROOT + "\n")

    def job(name, args=(), hold=False, **extra):
        (zdir / "driver.args").write_bytes(b"".join(x.encode() + b"\0" for x in args))
        (zdir / "entry.json").write_text(json.dumps(ZKP_ENTRY))
        cmd, e = ["bash", os.path.join(VERINF, name)], dict(env, IL_SUBMITTED=name, **extra)
        if hold:
            return subprocess.Popen(cmd, env=e, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, start_new_session=True)
        return subprocess.run(cmd, env=e, cwd=tmp_path, capture_output=True, text=True, timeout=60)

    def runs():
        if not runs_file.exists():
            return []
        got = [json.loads(line) for line in runs_file.read_text().splitlines()]
        runs_file.unlink()
        return got

    return types.SimpleNamespace(tmp=tmp_path, clone=clone, enrol=enrol, gguf=str(gguf), zdir=zdir, env=env,
                                 verifier=verifier, built=built, enrolled=enrolled, job=job, runs=runs,
                                 held=str(runs_file) + ".held")


def zkp_local(run):
    """The job's node-local directory, from a stand-in's record."""
    a = run["argv"]
    for o in ("--tokens", "--weight-commitment", "--proof-out", "--enroll-weights"):
        if o in a:
            local = os.path.dirname(a[a.index(o) + 1])
            assert local.startswith("/tmp/zkp-")
            return local
    raise AssertionError(a)


def test_zkp_job_llama7b_branch_as_before(zkp_job):
    """ZKP_DRIVER unset or llama7b: the driver once, with the arguments and --proof-out, in the environment of before;
    the Maverick settings and the clone's built verifier play no part."""
    for verifier, extra in itertools.product(
            (True, False), ({}, {"ZKP_DRIVER": "llama7b"}, {"IL_MAVERICK_GGUF": "", "IL_MAVERICK_ENROL": "/nonexistent"})):
        if not verifier and zkp_job.verifier.exists():
            zkp_job.verifier.unlink()
        done = zkp_job.job("zkp-prove.sbatch", ZKP_7B_ARGS, **extra)
        assert done.returncode == 0, done.stdout + done.stderr
        [run] = zkp_job.runs()
        local = zkp_local(run)
        assert run["prog"] == "interlock_challenge.py" and run["cwd"] == str(zkp_job.clone / "prover")
        assert run["argv"] == ZKP_7B_ARGS + ["--proof-out", f"{local}/proof.json"]
        assert run["env"] == {
            "LIGERO_T_QUERIES": None, "LIGERO_ELL": "8192", "LIGERO_KDEG": "16384", "LIGERO_NLIG": "65536",
            "LIGERO_K_DEG": "16384", "LIGERO_N_LIG": "65536", "TMPDIR": os.environ.get("TMPDIR"), "DEMO_SELF_POLICY": "1", "VERINF_MODEL": zkp_job.env["IL_MODEL"],
            "ILK_ENTRY": str(zkp_job.zdir / "entry.json"), "HF_HUB_OFFLINE": "1", "PYTHONPATH": None,
            "LIGERO_VERIFY_PROOF": str(zkp_job.clone / "verifier" / "target" / "release" / "verify_proof")}
        assert (zkp_job.zdir / "proof.json").read_text() == "a proof"
        assert not os.path.exists(local) and sorted(os.listdir(zkp_job.zdir)) == ["driver.args", "proof.json"]
        assert "step 1" not in done.stdout + done.stderr and not zkp_job.enrol.exists()
        (zkp_job.zdir / "proof.json").unlink()


def test_zkp_job_maverick_three_steps(zkp_job):
    """The witness pass on the entry's tokens, the admission report with its Sz and cold sweep time, the proof against
    the enrolment's root, all on a node-local copy of the enrolment (one link, mode 0600), 54 opened columns in the
    environment; the copy with the proof's opened columns goes back, the proof to the call's directory, nothing stays
    on the node, the seed is never in the output."""
    zkp_job.enrolled()
    done = zkp_job.job("zkp-prove.sbatch", ZKP_MAV_ARGS, ZKP_DRIVER="maverick")
    assert done.returncode == 0, done.stdout + done.stderr
    demo, adm, prove = zkp_job.runs()
    local, g = zkp_local(demo), zkp_job.gguf
    wc = f"{local}/maverick.wcommit"
    assert demo["prog"] == "demo_maverick_full.py"
    assert demo["argv"] == ["--from-gguf", g, "--tokens", f"{local}/tokens.json", "--witness-only"]
    assert json.loads(demo["tokens"]) == {"prompt": [1, 2, 3], "continuation": [4, 5]}
    assert adm["argv"] == ZKP_MAV_ARGS + ["--admission-out", f"{local}/admission.json", "--from-gguf", g,
                                          "--weight-commitment", wc, "--public-sz", "123456", "--egress-dir", local,
                                          "--cold-sweep-s", "12.5"]
    assert prove["argv"] == ZKP_MAV_ARGS + ["--from-gguf", g, "--weight-commitment", wc, "--expected-weight-root",
                                            ZKP_ROOT, "--public-sz", "123456", "--admission-report",
                                            f"{local}/admission.json", "--proof-out", f"{local}/proof.json"]
    for run in (demo, adm, prove):
        assert run["cwd"] == str(zkp_job.clone / "prover")
        assert {k: run["env"][k] for k in ("LIGERO_T_QUERIES", "LIGERO_ELL", "LIGERO_K_DEG", "LIGERO_N_LIG", "TMPDIR",
                                           "DEMO_SELF_POLICY")} == {
            "LIGERO_T_QUERIES": "54", "LIGERO_ELL": "8192", "LIGERO_K_DEG": "16384", "LIGERO_N_LIG": "65536",
            "TMPDIR": local, "DEMO_SELF_POLICY": "1"}
    assert adm["wc"] == prove["wc"] == {"nlink": 1, "mode": 0o600, "text": ZKP_SEED + " ledger:"}
    shared = zkp_job.enrol / "maverick.wcommit"
    assert shared.read_text() == ZKP_SEED + " ledger:[opened]" and shared.stat().st_mode & 0o777 == 0o600
    assert sorted(os.listdir(zkp_job.enrol)) == ["maverick.wcommit", "root"]
    assert (zkp_job.zdir / "proof.json").read_text() == "a proof"
    assert not os.path.exists(local) and sorted(os.listdir(zkp_job.zdir)) == ["driver.args", "proof.json"]
    out = done.stdout + done.stderr
    assert ZKP_SEED not in out
    for line in ("zkp-prove.sbatch: step 1 (witness pass)", "zkp-prove.sbatch: step 2 (admission report), Sz=123456, "
                 "cold sweep 12.5 s", "zkp-prove.sbatch: step 3 (proof)", "zkp-prove.sbatch: the enrolment, with this "
                 f"proof's opened columns, copied back to {zkp_job.enrol}"):
        assert line in out.splitlines()
    assert re.search(r"^step 1: WALL [0-9.]+ s", out, re.M) and re.search(r"^step 2: WALL [0-9.]+ s", out, re.M)


@pytest.mark.parametrize("fail, why, ran", [
    ("1", "step 1 (witness pass) failed", 1),
    ("1-nosz", "step 1 (witness pass) failed: its output gives no Sz or no witness pass time", 1),
    ("2", "step 2 (admission report) failed (a report the gate would refuse ends the job too)", 2),
    ("2-noreport", "step 2 (admission report) failed: no report", 2),
    ("3", "step 3 (proof) failed: no proof", 3)])
def test_zkp_job_maverick_a_failing_step(zkp_job, fail, why, ran):
    """A failing step ends the job with a line naming it, no later step runs, no proof; the enrolment comes back only
    once the proof has started, and then also when it failed."""
    zkp_job.enrolled()
    done = zkp_job.job("zkp-prove.sbatch", ZKP_MAV_ARGS, ZKP_DRIVER="maverick", ZKP_TEST_FAIL=fail)
    assert done.returncode == 1
    assert done.stderr.splitlines()[-1] == "zkp-prove.sbatch: " + why
    runs = zkp_job.runs()
    assert len(runs) == ran
    back = "zkp-prove.sbatch: the enrolment, with this proof's opened columns, copied back to " + str(zkp_job.enrol)
    assert (back in done.stdout.splitlines()) == (ran == 3)
    assert (zkp_job.enrol / "maverick.wcommit").read_text() == ZKP_SEED + " ledger:" + ("[opened]" if ran == 3 else "")
    assert sorted(os.listdir(zkp_job.enrol)) == ["maverick.wcommit", "root"]
    assert not os.path.exists(zkp_local(runs[0])) and sorted(os.listdir(zkp_job.zdir)) == ["driver.args"]
    assert ZKP_SEED not in done.stdout + done.stderr


def test_zkp_job_maverick_cancelled_in_the_proof(zkp_job):
    """TERM to the job's processes (scancel, the time limit) during the proof: the enrolment still comes back."""
    zkp_job.enrolled()
    p = zkp_job.job("zkp-prove.sbatch", ZKP_MAV_ARGS, hold=True, ZKP_DRIVER="maverick", ZKP_TEST_FAIL="3-hold")
    try:
        soon(lambda: os.path.exists(zkp_job.held), wait=30)
        os.killpg(p.pid, signal.SIGTERM)
        out, _ = p.communicate(timeout=30)
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
    assert p.returncode == 143
    assert (zkp_job.enrol / "maverick.wcommit").read_text() == ZKP_SEED + " ledger:[opened]"
    assert ("zkp-prove.sbatch: the enrolment, with this proof's opened columns, copied back to " + str(zkp_job.enrol)
            in out.splitlines())
    runs = zkp_job.runs()
    assert len(runs) == 3 and not os.path.exists(zkp_local(runs[0]))
    assert sorted(os.listdir(zkp_job.zdir)) == ["driver.args"] and sorted(os.listdir(zkp_job.enrol)) == [
        "maverick.wcommit", "root"]


def ended(pid):
    """The process is gone, or a zombie (ended, not reaped yet)."""
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] == "Z"
    except FileNotFoundError:
        return True


ZKP_TAKEN = re.compile(r"^zkp-prove\.sbatch: proof taken once the driver had published it; the driver's own check of "
                       r"it left out \(ZKP_SELF_CHECK=0\), its processes ended \(status \d+\)", re.M)
ZKP_BY_ITSELF = "zkp-prove.sbatch: the driver ended by itself with the proof, its own check of it included " \
                "(ZKP_SELF_CHECK={})"


def zkp_pids(zkp_job):
    """The publishing stand-in's pid and its check's."""
    return tuple(map(int, open(zkp_job.held[:-len(".held")] + ".pids").read().split()))


@pytest.mark.parametrize("driver", ["maverick", "llama7b"])
def test_zkp_job_takes_the_proof_once_published(zkp_job, driver):
    """The driver publishes the proof (a .part linked into place), prints its U line and the line before its own
    check, then checks for a minute: the job takes the proof at that line, ends the driver and its check (their
    process group), says so and exits 0 long before the check would have ended; the U line is in the output, the
    check's verdict is not; no process of the driver is left; Maverick's enrolment comes back with the proof's opened
    columns."""
    mav = driver == "maverick"
    if mav:
        zkp_job.enrolled()
    t0 = time.monotonic()
    done = zkp_job.job("zkp-prove.sbatch", ZKP_MAV_ARGS if mav else ZKP_7B_ARGS, ZKP_DRIVER=driver,
                       ZKP_TEST_FAIL="publish", ZKP_TEST_CHECK_S="60")
    assert done.returncode == 0, done.stdout + done.stderr
    assert time.monotonic() - t0 < 30
    out = done.stdout + done.stderr
    assert ZKP_TAKEN.search(done.stdout), out
    assert "[challenge] U = 10.0000 bits over 2 tokens = 5.0000 bits/token" in out.splitlines()
    assert "[challenge] rust verifier:" not in out
    py, check = zkp_pids(zkp_job)
    soon(lambda: ended(py) and ended(check), wait=10)
    assert (zkp_job.zdir / "proof.json").read_text() == "a proof"
    runs = zkp_job.runs()
    assert not os.path.exists(zkp_local(runs[-1]))
    assert sorted(os.listdir(zkp_job.zdir)) == ["driver.args", "proof.json"]
    if mav:
        assert len(runs) == 3 and (zkp_job.enrol / "maverick.wcommit").read_text() == ZKP_SEED + " ledger:[opened]"
        assert ("zkp-prove.sbatch: the enrolment, with this proof's opened columns, copied back to " + str(zkp_job.enrol)
                in done.stdout.splitlines())
    assert ZKP_SEED not in out


@pytest.mark.parametrize("driver", ["maverick", "llama7b"])
def test_zkp_job_keeps_the_drivers_own_check_on_request(zkp_job, driver):
    """ZKP_SELF_CHECK=1: the driver's own check runs to its end, as before the setting: its ACCEPT, the proof and a
    line that says the driver ended by itself; its REJECT, no proof."""
    mav = driver == "maverick"
    if mav:
        zkp_job.enrolled()
    args, last = (ZKP_MAV_ARGS, "step 3 (proof) failed: no proof") if mav else (ZKP_7B_ARGS, "the proof failed: no proof")
    t0 = time.monotonic()
    done = zkp_job.job("zkp-prove.sbatch", args, ZKP_DRIVER=driver, ZKP_SELF_CHECK="1", ZKP_TEST_FAIL="publish",
                       ZKP_TEST_CHECK_S="3")
    assert done.returncode == 0, done.stdout + done.stderr
    assert time.monotonic() - t0 >= 3
    out = done.stdout + done.stderr
    assert ZKP_BY_ITSELF.format(1) in done.stdout.splitlines() and not ZKP_TAKEN.search(out)
    assert "[challenge] rust verifier: ACCEPT" in out.splitlines()
    assert (zkp_job.zdir / "proof.json").read_text() == "a proof"
    (zkp_job.zdir / "proof.json").unlink()
    zkp_job.runs()
    done = zkp_job.job("zkp-prove.sbatch", args, ZKP_DRIVER=driver, ZKP_SELF_CHECK="1", ZKP_TEST_FAIL="publish-reject",
                       ZKP_TEST_CHECK_S="1")
    assert done.returncode == 1
    assert done.stderr.splitlines()[-1] == "zkp-prove.sbatch: " + last
    assert "zkp-prove.sbatch: the driver ended with status 1, no proof" in done.stderr.splitlines()
    assert "[challenge] rust verifier: REJECT" in done.stdout.splitlines()
    assert sorted(os.listdir(zkp_job.zdir)) == ["driver.args"]
    assert not os.path.exists(zkp_local(zkp_job.runs()[-1]))


@pytest.mark.parametrize("driver", ["maverick", "llama7b"])
def test_zkp_job_driver_ending_before_it_publishes(zkp_job, driver):
    """A driver that fails before it has published a proof: no proof, exit status 1, a line with the driver's status
    and the job's own last line; a driver that ends by itself with its proof and no line before a check (the
    stand-in's plain run): the proof, and a line that says it ended by itself."""
    mav = driver == "maverick"
    if mav:
        zkp_job.enrolled()
    args, last = (ZKP_MAV_ARGS, "step 3 (proof) failed: no proof") if mav else (ZKP_7B_ARGS, "the proof failed: no proof")
    done = zkp_job.job("zkp-prove.sbatch", args, ZKP_DRIVER=driver, ZKP_TEST_FAIL="early")
    assert done.returncode == 1
    assert done.stderr.splitlines()[-1] == "zkp-prove.sbatch: " + last
    assert "zkp-prove.sbatch: the driver ended with status 1, no proof" in done.stderr.splitlines()
    assert "[challenge] prover error: RuntimeError: CUDA out of memory" in done.stdout.splitlines()
    assert sorted(os.listdir(zkp_job.zdir)) == ["driver.args"]
    assert not os.path.exists(zkp_local(zkp_job.runs()[-1]))
    done = zkp_job.job("zkp-prove.sbatch", args, ZKP_DRIVER=driver)
    assert done.returncode == 0, done.stdout + done.stderr
    assert ZKP_BY_ITSELF.format(0) in done.stdout.splitlines()
    assert (zkp_job.zdir / "proof.json").read_text() == "a proof"


def test_zkp_job_cancelled_in_the_drivers_own_check(zkp_job):
    """TERM to the job's processes (scancel, the time limit) while the driver checks its proof (ZKP_SELF_CHECK=1): the
    driver and its check end too, though in a process group of their own; the enrolment comes back; no proof."""
    zkp_job.enrolled()
    p = zkp_job.job("zkp-prove.sbatch", ZKP_MAV_ARGS, hold=True, ZKP_DRIVER="maverick", ZKP_SELF_CHECK="1",
                    ZKP_TEST_FAIL="publish", ZKP_TEST_CHECK_S="60")
    pids = zkp_job.held[:-len(".held")] + ".pids"
    try:
        soon(lambda: os.path.exists(pids) and len(open(pids).read().split()) == 2, wait=30)
        py, check = zkp_pids(zkp_job)
        assert not ended(py) and not ended(check)
        os.killpg(p.pid, signal.SIGTERM)
        out, _ = p.communicate(timeout=30)
    finally:
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
    assert p.returncode == 143
    soon(lambda: ended(py) and ended(check), wait=10)
    assert (zkp_job.enrol / "maverick.wcommit").read_text() == ZKP_SEED + " ledger:[opened]"
    assert ("zkp-prove.sbatch: the enrolment, with this proof's opened columns, copied back to " + str(zkp_job.enrol)
            in out.splitlines())
    assert sorted(os.listdir(zkp_job.zdir)) == ["driver.args"]
    assert not os.path.exists(zkp_local(zkp_job.runs()[-1]))


def test_zkp_job_refuses_a_self_check_setting_neither_0_nor_1(zkp_job):
    """ZKP_SELF_CHECK neither unset, empty, 0 nor 1: one line, nothing run, for both drivers."""
    zkp_job.enrolled()
    for driver, args in (("maverick", ZKP_MAV_ARGS), ("llama7b", ZKP_7B_ARGS)):
        for value in ("yes", "2", "00"):
            done = zkp_job.job("zkp-prove.sbatch", args, ZKP_DRIVER=driver, ZKP_SELF_CHECK=value)
            assert (done.returncode, done.stdout, done.stderr) == (
                1, "", f"zkp-prove.sbatch: no proof: ZKP_SELF_CHECK={value} is neither 0 (default) nor 1\n")
            assert zkp_job.runs() == [] and os.listdir(zkp_job.zdir) == ["driver.args"]


def test_zkp_job_maverick_refuses_without_its_settings(zkp_job):
    """A clone without a built verifier or without the Maverick path, no GGUF, no enrolment, or a root file that is
    no root: one line, nothing run."""
    hook = zkp_job.clone / "analysis" / "interlock_challenge.py"
    with_hook = hook.read_text()
    no_verifier = f"the clone IL_VERINF={zkp_job.clone} has no built verifier (verifier/target/release/verify_proof)"
    for extra, setup, why in (
            ({}, "noverifier", no_verifier),
            ({}, "verifier644", no_verifier),
            ({}, "nohook", f"the clone IL_VERINF={zkp_job.clone} has no Maverick path (the hook's branch)"),
            ({"IL_MAVERICK_GGUF": ""}, True, "the layout's IL_MAVERICK_GGUF (the 4-bit GGUF) is unset"),
            ({"IL_MAVERICK_GGUF": "/nonexistent.gguf"}, False,
             "the layout's IL_MAVERICK_GGUF (the 4-bit GGUF) is not at /nonexistent.gguf"),
            ({}, False, f"no weight enrolment in {zkp_job.enrol}; verinf/zkp-enrol.sbatch makes it, once"),
            ({"IL_MAVERICK_ENROL": ""}, False,
             "no weight enrolment in IL_MAVERICK_ENROL (unset); verinf/zkp-enrol.sbatch makes it, once"),
            ({}, "badroot", f"{zkp_job.enrol}/root is not one line of 64 hex digits")):
        if setup and not zkp_job.enrol.exists():
            zkp_job.enrolled()
        if setup == "badroot":
            (zkp_job.enrol / "root").write_text(ZKP_ROOT.upper() + "\n")
        if setup == "noverifier":
            zkp_job.verifier.unlink()
        if setup == "verifier644":
            zkp_job.verifier.chmod(0o644)
        if setup == "nohook":    # a clone before the hook; the option only in a comment does not count
            hook.write_text(with_hook.replace('"--maverick"', '"--other"') + "# a --maverick to come\n")
        done = zkp_job.job("zkp-prove.sbatch", ZKP_MAV_ARGS, ZKP_DRIVER="maverick", **extra)
        assert (done.returncode, done.stdout, done.stderr) == (1, "", f"zkp-prove.sbatch: no proof: {why}\n"), (setup, extra)
        assert zkp_job.runs() == [] and os.listdir(zkp_job.zdir) == ["driver.args"]
        zkp_job.built()
        hook.write_text(with_hook)
        if zkp_job.enrol.exists() and setup != "badroot":
            for f in os.listdir(zkp_job.enrol):
                os.unlink(zkp_job.enrol / f)
            zkp_job.enrol.rmdir()


def test_zkp_enrol(zkp_job):
    """The driver enrols on node-local disk in the target configuration; the file (0600) and its root go to the
    enrolment directory (0700), the root is printed, the seed is not; a second enrolment is refused; a failing driver
    leaves nothing."""
    done = zkp_job.job("zkp-enrol.sbatch")
    assert done.returncode == 0, done.stdout + done.stderr
    [run] = zkp_job.runs()
    local = zkp_local(run)
    assert run["argv"] == ["--from-gguf", zkp_job.gguf, "--enroll-weights", f"{local}/maverick.wcommit"]
    assert run["cwd"] == str(zkp_job.clone / "prover")
    assert {k: run["env"][k] for k in ("LIGERO_T_QUERIES", "LIGERO_ELL", "LIGERO_K_DEG", "LIGERO_N_LIG", "LIGERO_KDEG",
                                       "LIGERO_NLIG", "TMPDIR")} == {     # the Maverick driver's names, not Llama-2-7b's
        "LIGERO_T_QUERIES": "54", "LIGERO_ELL": "8192", "LIGERO_K_DEG": "16384", "LIGERO_N_LIG": "65536",
        "LIGERO_KDEG": None, "LIGERO_NLIG": None, "TMPDIR": local}
    e = zkp_job.enrol
    assert e.stat().st_mode & 0o777 == 0o700 and sorted(os.listdir(e)) == ["maverick.wcommit", "root"]
    assert (e / "maverick.wcommit").stat().st_mode & 0o777 == 0o600
    assert (e / "maverick.wcommit").read_text() == ZKP_SEED + " ledger:" and (e / "root").read_text() == ZKP_ROOT + "\n"
    assert done.stdout.splitlines()[-1] == f"zkp-enrol.sbatch: the enrolment is in {e}, weight root {ZKP_ROOT}"
    assert ZKP_SEED not in done.stdout + done.stderr and not os.path.exists(local)
    # there is one: refused, the driver not run; a root alone counts
    for keep in (("maverick.wcommit", "root"), ("root",)):
        for f in set(os.listdir(e)) - set(keep):
            os.unlink(e / f)
        done = zkp_job.job("zkp-enrol.sbatch")
        assert (done.returncode, done.stdout, done.stderr) == (1, "", (
            f"zkp-enrol.sbatch: no enrolment: {e} holds one already; a new one has a new root (move the old one away "
            "first)\n"))
        assert zkp_job.runs() == [] and sorted(os.listdir(e)) == sorted(keep)
    os.unlink(e / "root")
    # the driver fails, or gives no root: nothing in the directory
    for fail, why in (("enrol", "the driver failed"), ("enrol-noroot", "the driver gave no root or no enrolment file")):
        done = zkp_job.job("zkp-enrol.sbatch", ZKP_TEST_FAIL=fail)
        assert (done.returncode, done.stderr.splitlines()[-1]) == (1, f"zkp-enrol.sbatch: no enrolment: {why}")
        [run] = zkp_job.runs()
        assert os.listdir(e) == [] and not os.path.exists(zkp_local(run)) and ZKP_SEED not in done.stdout + done.stderr
    # no GGUF: refused before anything
    e.rmdir()
    done = zkp_job.job("zkp-enrol.sbatch", IL_MAVERICK_GGUF="")
    assert (done.returncode, done.stdout, done.stderr) == (
        1, "", "zkp-enrol.sbatch: no enrolment: the layout's IL_MAVERICK_GGUF (the 4-bit GGUF) is unset\n")
    assert zkp_job.runs() == [] and not e.exists()


def test_zkp_enrol_refuses_a_clone_without_the_maverick_path(zkp_job):
    """A clone before the hook (the option only in a comment, or no interlock_challenge.py): one line, nothing run, no
    enrolment directory, also before the GGUF's refusal; a clone with the path enrols, and the job names the clone's
    commit (unknown outside git)."""
    hook, e, clone = zkp_job.clone / "analysis" / "interlock_challenge.py", zkp_job.enrol, zkp_job.clone
    with_hook = hook.read_text()
    nohook = f"zkp-enrol.sbatch: no enrolment: the clone IL_VERINF={clone} has no Maverick path (the hook's branch)\n"
    no_git = {"GIT_CEILING_DIRECTORIES": str(zkp_job.tmp)}    # the stand-in clone is no repository, nor in one
    for setup, extra in (("comment", {}), ("nofile", {}), ("comment", {"IL_MAVERICK_GGUF": ""})):
        if setup == "comment":
            hook.write_text(with_hook.replace('"--maverick"', '"--other"') + "# a --maverick to come\n")
        else:
            hook.unlink()
        done = zkp_job.job("zkp-enrol.sbatch", **no_git, **extra)
        assert (done.returncode, done.stdout, done.stderr) == (1, "", nohook), (setup, extra)
        assert zkp_job.runs() == [] and not e.exists()
        hook.write_text(with_hook)
    # with the path: past the refusal, through the driver, to the enrolment; the commit line before the driver runs
    done = zkp_job.job("zkp-enrol.sbatch", **no_git)
    assert done.returncode == 0, done.stdout + done.stderr
    [run] = zkp_job.runs()
    assert run["prog"] == "demo_maverick_full.py" and "--enroll-weights" in run["argv"]
    assert sorted(os.listdir(e)) == ["maverick.wcommit", "root"]
    out = done.stdout.splitlines()
    assert out[0] == f"zkp-enrol.sbatch: the driver from the clone IL_VERINF={clone}, commit unknown"
    assert out[-1] == f"zkp-enrol.sbatch: the enrolment is in {e}, weight root {ZKP_ROOT}"
    # a clone in git: its short commit
    for f in os.listdir(e):
        os.unlink(e / f)
    genv = {k: v for k, v in zkp_job.env.items() if not k.startswith("GIT_")}
    git = lambda *a: subprocess.run(["git", "-C", str(clone), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                                    env=genv, check=True, capture_output=True, text=True).stdout.strip()
    git("init", "-q")
    git("add", "-A")
    git("commit", "-q", "--no-gpg-sign", "-m", "a stand-in clone")
    head = git("rev-parse", "--short", "HEAD")
    done = zkp_job.job("zkp-enrol.sbatch")
    assert done.returncode == 0, done.stdout + done.stderr
    assert done.stdout.splitlines()[0] == f"zkp-enrol.sbatch: the driver from the clone IL_VERINF={clone}, commit {head}"
    assert len(zkp_job.runs()) == 1 and ZKP_SEED not in done.stdout + done.stderr


# --- eng.sbatch, llama-server.sh, engine-load/ --------------------------------------------------------------------

LLAMA_SERVER = """\
    import json, os, signal, sys, threading, time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    # a stand-in for llama-server: its options, library path and pid on record; /health is 503 while it loads
    # (FAKE_LLAMA_LOAD seconds), then 200; /props, /metrics and /completion as the adapter and the load driver use
    # them, the ids greedy (a function of the context); TERM is recorded. FAKE_LLAMA: fail (ends while loading),
    # die:<s> (ends s seconds after its start)
    a, rec = sys.argv[1:], os.environ["FAKE_LLAMA_REC"]
    opt = lambda o: a[a.index(o) + 1]
    def note(**kv):
        with open(rec, "a") as f:
            f.write(json.dumps(kv) + "\\n")
    note(argv=a, ld=os.environ.get("LD_LIBRARY_PATH"), pid=os.getpid())
    how = os.environ.get("FAKE_LLAMA", "")
    if how == "fail":
        time.sleep(0.3)
        print("error loading model", file=sys.stderr)
        sys.exit(3)
    if how.startswith("die:"):
        threading.Timer(float(how[4:]), lambda: os._exit(5)).start()
    def term(*_):
        note(term=os.getpid())
        os._exit(0)
    signal.signal(signal.SIGTERM, term)
    n, ctx, t0 = int(opt("-np")), int(opt("-c")), time.monotonic()
    load, turn, state = float(os.environ.get("FAKE_LLAMA_LOAD", "0.3")), [0], {}
    class H(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass
        def reply(self, code, obj=None, text=None):
            body = text.encode() if text is not None else json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            if time.monotonic() - t0 < load:
                return self.reply(503, {"error": {"message": "Loading model"}})
            if self.path == "/health":
                return self.reply(200, {"status": "ok"})
            if self.path == "/props":
                return self.reply(200, {"total_slots": n, "build_info": "stand-in", "model_path": opt("-m"),
                                        "default_generation_settings": {"n_ctx": ctx // n}})
            if self.path == "/metrics":
                return self.reply(200, text="llamacpp:requests_processing 1\\nllamacpp:requests_deferred 0\\n"
                                            "llamacpp:n_decode_total 10\\nllamacpp:n_busy_slots_per_decode 1\\n"
                                            "llamacpp:tokens_predicted_total 5\\n")
            self.reply(404, {})
        def do_POST(self):
            b = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            ids, out = list(b["prompt"]), []
            for _ in range(b["n_predict"]):
                ctx_ids = ids + out
                out.append((len(ctx_ids) * 7 + ctx_ids[-1]) % 200 + 1)
            pinned = isinstance(b.get("id_slot"), int) and b["id_slot"] >= 0
            slot = b["id_slot"] if pinned else turn[0] % n
            turn[0] += not pinned
            print(f"selected slot by {'id' if pinned else 'LRU'}", file=sys.stderr, flush=True)
            cached = len(state.get(slot, [])) if b.get("cache_prompt") else 0
            state[slot] = ids + out
            self.reply(200, {"tokens": out, "stop_type": "limit", "truncated": False, "id_slot": slot,
                             "timings": {"prompt_n": len(ids) - cached, "cache_n": cached, "prompt_ms": 1.0,
                                         "predicted_n": len(out), "predicted_ms": 2.0}})
    ThreadingHTTPServer(("127.0.0.1", int(opt("--port"))), H).serve_forever(poll_interval=0.05)
    """
ILSTACK = """\
    import json, os, signal, sys, time, urllib.request
    # a stand-in for the stack's command: its arguments, and the answer of --engine-url's /health when it started;
    # FAKE_ILSTACK=exit:<n> ends at once, else it runs until TERM, which is recorded; slow:<s> ends s seconds after
    # it, ignore does not end on it
    a, rec = sys.argv[1:], os.environ["FAKE_ILSTACK_REC"]
    def note(**kv):
        with open(rec, "a") as f:
            f.write(json.dumps(kv) + "\\n")
    r = {"argv": a, "pid": os.getpid()}
    if "--engine-url" in a:
        try:
            r["health"] = urllib.request.urlopen(a[a.index("--engine-url") + 1] + "/health", timeout=5).status
        except Exception as e:
            r["health"] = repr(e)
    how = os.environ.get("FAKE_ILSTACK", "")
    if how.startswith("exit:"):
        note(**r)
        sys.exit(int(how[5:]))
    def term(*_):
        note(term=os.getpid())
        if how == "ignore":
            return
        if how.startswith("slow:"):
            time.sleep(float(how[5:]))
        os._exit(0)
    signal.signal(signal.SIGTERM, term)
    note(**r)
    time.sleep(60)
    """


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def llama(tmp_path):
    """eng.sbatch and engine-load.sbatch run here with bash, against stand-ins for llama-server and the stack's command
    (in a virtualenv of its own whose python is this one) and an squeue that answers nothing; a test site, a GGUF
    directory of one set of two shards, a tokenizer directory. job(name, hold, **env) runs a job file (hold: started,
    in a session of its own), recs(which) gives the stand-ins' records (llama, ilstack)."""
    bin_, venv, run, keys, gguf, tok, rec = (tmp_path / d for d in ("bin", "venv", "run", "keys", "gguf", "tok", "rec"))
    for d in (bin_, venv / "bin", run, keys, gguf, tok, rec):
        d.mkdir(parents=True)
    for where, body in ((bin_ / "llama-server", LLAMA_SERVER), (venv / "bin" / "ilstack", ILSTACK),
                        (bin_ / "squeue", "import sys\nsys.exit(1)\n")):
        where.write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        where.chmod(0o755)
    (venv / "bin" / "python").symlink_to(sys.executable)
    (venv / "bin" / "activate").write_text(f'PATH="{venv / "bin"}:$PATH"\n')
    for i in (1, 2):
        (gguf / f"m-Q4-0000{i}-of-00002.gguf").write_text("weights")
    (tmp_path / "site.sh").write_text(textwrap.dedent(SITE))
    drop = {"ENGINE", "MODEL", "TP", "GPU_MEM", "ENGINE_ARGS", "EXTRA", "MAX_NEW_TOKENS", "PACKET_TOKENS", "LD_LIBRARY_PATH"}
    env = {k: v for k, v in os.environ.items()
           if k not in drop and not k.startswith(("IL_", "TAP_", "ENGINE_", "LLAMACPP_", "LOAD_", "FAKE_", "SLURM_"))}
    env.update(PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}", IL_SITE=str(tmp_path / "site.sh"),
               IL_STACK=os.path.dirname(DEPLOY), IL_ENV=str(venv), IL_RUN=str(run), IL_KEYS=str(keys),
               IL_LLAMACPP_SERVER=str(bin_ / "llama-server"), IL_LLAMACPP_GGUF=str(gguf), IL_LLAMACPP_TOKENIZER=str(tok),
               SLURM_JOB_ID="4321", LLAMACPP_PORT=str(free_port()), ENGINE_LISTEN="127.0.0.1:9999",
               FAKE_LLAMA_REC=str(rec / "llama.jsonl"), FAKE_ILSTACK_REC=str(rec / "ilstack.jsonl"))

    def job(name, hold=False, **extra):
        e = {k: v for k, v in dict(env, IL_SUBMITTED=os.path.basename(name), **extra).items() if v is not None}
        cmd = ["bash", os.path.join(DEPLOY, name)]
        if hold:
            return subprocess.Popen(cmd, env=e, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    start_new_session=True)
        return subprocess.run(cmd, env=e, cwd=tmp_path, capture_output=True, text=True, timeout=120)

    def recs(which):
        f = rec / f"{which}.jsonl"
        return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []

    return types.SimpleNamespace(tmp=tmp_path, run=run, keys=keys, gguf=gguf, tok=tok, env=env, job=job, recs=recs,
                                 port=env["LLAMACPP_PORT"], shard=str(gguf / "m-Q4-00001-of-00002.gguf"))


def llama_line(llama, slots="24", tokens=2048, extra=()):
    return ["-m", llama.shard, "--host", "127.0.0.1", "--port", llama.port, "-np", slots, "-c", str(int(slots) * tokens),
            "--no-context-shift", "-sps", "0", "-cram", "0", "-ngl", "all", "-fit", "off", "-sm", "layer", "-lm", "none",
            "--metrics", "-t", "8", *extra]


def test_eng_sbatch_llamacpp_starts_the_server_then_the_engine_and_stops_the_server(llama):
    """ENGINE=llamacpp: llama-server on the site's GGUF (the first shard of the directory's set) with the slots, their
    context and the options the adapter needs, the site's further options last and its libraries first on the
    library path; the engine only once /health answers, against it, with the site's tokenizer files as its model;
    when the engine ends, the server is stopped by its pid and the job ends with the engine's status."""
    done = llama.job("eng.sbatch", ENGINE="llamacpp", FAKE_ILSTACK="exit:0", MAX_NEW_TOKENS="718", PACKET_TOKENS="359",
                     IL_LLAMACPP_SLOTS="5", IL_LLAMACPP_SLOT_TOKENS="1000", IL_LLAMACPP_ARGS="--swa-full  -t 4",
                     IL_LLAMACPP_LIBS="/opt/cuda/lib:/opt/x", LD_LIBRARY_PATH="/usr/local/lib")
    assert done.returncode == 0, done.stdout + done.stderr
    start, stop = llama.recs("llama")
    assert start["argv"] == llama_line(llama, "5", 1000, ["--swa-full", "-t", "4"])
    assert start["ld"] == "/opt/cuda/lib:/opt/x:/usr/local/lib" and stop == {"term": start["pid"]} and gone(start["pid"])
    [eng] = llama.recs("ilstack")
    assert eng["argv"] == ["engine", "--keys", str(llama.keys), "--listen", "127.0.0.1:9999", "--engine", "llamacpp",
                           "--engine-url", f"http://127.0.0.1:{llama.port}", "--model", str(llama.tok),
                           "--max-new-tokens", "718", "--packet-tokens", "359"]
    assert eng["health"] == 200
    out = done.stdout.splitlines()
    assert out[0] == f"engine on {os.uname().nodename.split('.')[0]} at 127.0.0.1:9999"
    assert out[1].startswith(f"llama-server: {llama.env['IL_LLAMACPP_SERVER']} -m {llama.shard} ")
    assert out[1].endswith(f"(output in {llama.run}/llama-server-4321.log)")
    assert re.fullmatch(rf"llama-server ready after \d+ s: pid {start['pid']} at http://127.0.0.1:{llama.port}", out[2])
    assert out[-2:] == ["eng.sbatch: the engine ended, status 0", f"llama-server (pid {start['pid']}) stopped"]
    assert (llama.run / "llama-server-4321.log").exists()
    # no libraries: the library path as it was; a file as the GGUF; MODEL over the site's tokenizer; the defaults
    (llama.tmp / "rec" / "llama.jsonl").unlink()
    (llama.tmp / "rec" / "ilstack.jsonl").unlink()
    one = llama.tmp / "one.gguf"
    one.write_text("weights")
    done = llama.job("eng.sbatch", ENGINE="llamacpp", FAKE_ILSTACK="exit:3", IL_LLAMACPP_GGUF=str(one), MODEL="/m/tok")
    assert done.returncode == 3, done.stdout + done.stderr
    start, _ = llama.recs("llama")
    assert start["argv"][:2] == ["-m", str(one)] and start["argv"][6:10] == ["-np", "24", "-c", str(24 * 2048)]
    assert start["ld"] is None and start["argv"][-1] == "8"
    [eng] = llama.recs("ilstack")
    assert eng["argv"][eng["argv"].index("--model") + 1] == "/m/tok"
    assert eng["argv"][-4:] == ["--max-new-tokens", "256", "--packet-tokens", "0"]
    assert "eng.sbatch: the engine ended, status 3" in done.stdout


def test_eng_sbatch_llamacpp_stopped_or_failing(llama):
    """The job stopped (TERM) while the engine runs: the engine and the server stopped, status 143. The server ends
    while the engine runs: the engine is stopped, one line, status 1. The server ends while loading, or is not ready
    in time (then it is stopped): one line, no engine."""
    p = llama.job("eng.sbatch", hold=True, ENGINE="llamacpp")
    soon(lambda: llama.recs("ilstack"))
    os.kill(p.pid, signal.SIGTERM)
    assert p.wait(30) == 143
    start, stop = llama.recs("llama")
    eng, eterm = llama.recs("ilstack")
    assert stop == {"term": start["pid"]} and eterm == {"term": eng["pid"]} and gone(start["pid"]) and gone(eng["pid"])
    for f in ("llama", "ilstack"):
        (llama.tmp / "rec" / f"{f}.jsonl").unlink()
    done = llama.job("eng.sbatch", ENGINE="llamacpp", FAKE_LLAMA="die:4")
    assert done.returncode == 1 and done.stderr == "eng.sbatch: llama-server ended (status 5): the engine ends with it\n"
    eng, eterm = llama.recs("ilstack")
    assert eterm == {"term": eng["pid"]} and gone(eng["pid"])
    assert done.stdout.splitlines()[-1].endswith(") had ended")
    (llama.tmp / "rec" / "ilstack.jsonl").unlink()
    done = llama.job("eng.sbatch", ENGINE="llamacpp", FAKE_LLAMA="fail")
    assert (done.returncode, done.stderr) == (1, "llama-server.sh: llama-server ended while loading, status 3 (its output: "
                                                 f"{llama.run}/llama-server-4321.log)\n")
    assert llama.recs("ilstack") == [] and "error loading model" in (llama.run / "llama-server-4321.log").read_text()
    (llama.tmp / "rec" / "llama.jsonl").unlink()
    done = llama.job("eng.sbatch", ENGINE="llamacpp", FAKE_LLAMA_LOAD="30", LLAMACPP_WAIT="1")
    assert (done.returncode, done.stderr) == (1, "llama-server.sh: llama-server not ready after 1 s (LLAMACPP_WAIT; its "
                                                 f"output: {llama.run}/llama-server-4321.log)\n")
    start, stop = llama.recs("llama")
    assert stop == {"term": start["pid"]} and gone(start["pid"]) and llama.recs("ilstack") == []


def test_eng_sbatch_llamacpp_waits_for_the_engine_it_stops(llama):
    """An engine slow to end on TERM: the job ends only after it, with its status as before (143 stopped, 1 when the
    server ended), and the server is stopped. An engine that ignores TERM: killed ENGINE_STOP_WAIT seconds after it,
    one line."""
    def clear():
        for f in ("llama", "ilstack"):
            (llama.tmp / "rec" / f"{f}.jsonl").unlink(missing_ok=True)

    for extra, status in (({}, 143), ({"FAKE_LLAMA": "die:4"}, 1), ({"FAKE_ILSTACK": "ignore", "ENGINE_STOP_WAIT": "1"},
                                                                      143)):
        p = llama.job("eng.sbatch", hold=True, ENGINE="llamacpp", **dict({"FAKE_ILSTACK": "slow:1.5"}, **extra))
        soon(lambda: llama.recs("ilstack"))
        if status == 143:
            os.kill(p.pid, signal.SIGTERM)
        assert p.wait(30) == status, extra
        _, err = p.communicate()
        start, *stop = llama.recs("llama")
        eng, eterm = llama.recs("ilstack")
        assert eterm == {"term": eng["pid"]} and gone(eng["pid"]) and gone(start["pid"]), extra
        assert stop == ([] if "FAKE_LLAMA" in extra else [{"term": start["pid"]}]), extra
        if "ENGINE_STOP_WAIT" in extra:
            assert err == f"eng.sbatch: the engine (pid {eng['pid']}) had not ended 1 s after TERM: killed\n"
        else:
            assert "killed" not in err, extra
        clear()


def test_eng_sbatch_llamacpp_refuses_wrong_settings(llama):
    """A wrong setting: one line, nothing started."""
    two = llama.tmp / "two"
    two.mkdir()
    (two / "a.gguf").write_text("")
    (two / "b.gguf").write_text("")
    for extra, why in (
            ({"IL_LLAMACPP_TOKENIZER": ""}, "eng.sbatch: ENGINE=llamacpp: neither MODEL nor the site's "
                                            "IL_LLAMACPP_TOKENIZER names the tokenizer files"),
            ({"IL_LLAMACPP_SERVER": ""}, "llama-server.sh: the site's IL_LLAMACPP_SERVER (llama-server) is unset"),
            ({"IL_LLAMACPP_SERVER": str(llama.tmp / "none")},
             f"llama-server.sh: the site's IL_LLAMACPP_SERVER (llama-server) is not an executable file: {llama.tmp}/none"),
            ({"IL_LLAMACPP_GGUF": str(two)}, "llama-server.sh: IL_LLAMACPP_GGUF is not a GGUF file, nor a directory of "
                                             f"one set of shards: {two}"),
            ({"IL_LLAMACPP_GGUF": "", "IL_MAVERICK_GGUF": ""}, "llama-server.sh: IL_LLAMACPP_GGUF is unset"),
            ({"IL_LLAMACPP_SLOTS": "0"}, "llama-server.sh: IL_LLAMACPP_SLOTS=0 is not a whole number above 0"),
            ({"ENGINE_STOP_WAIT": "0"}, "eng.sbatch: ENGINE_STOP_WAIT=0 is not a whole number above 0"),
            ({"IL_LLAMACPP_SLOT_TOKENS": "2k"}, "llama-server.sh: IL_LLAMACPP_SLOT_TOKENS=2k is not a whole number above 0")):
        done = llama.job("eng.sbatch", ENGINE="llamacpp", **extra)
        assert (done.returncode, done.stderr) == (1, why + "\n"), extra
        assert llama.recs("llama") == [] and llama.recs("ilstack") == []
    # the site's GGUF defaults to the Maverick proofs' copy
    done = llama.job("eng.sbatch", ENGINE="llamacpp", FAKE_ILSTACK="exit:0", IL_LLAMACPP_GGUF=None,
                     IL_MAVERICK_GGUF=str(llama.gguf))
    assert done.returncode == 0, done.stderr
    assert llama.recs("llama")[0]["argv"][:2] == ["-m", llama.shard]


def test_eng_sbatch_mock_and_vllm_as_before(llama):
    """ENGINE=mock (the default) and vllm: the engine command of before, no llama-server."""
    done = llama.job("eng.sbatch", FAKE_ILSTACK="exit:0")
    assert done.returncode == 0, done.stderr
    done = llama.job("eng.sbatch", FAKE_ILSTACK="exit:0", ENGINE="vllm", MODEL="org/m", TP="2", GPU_MEM="0.5",
                     ENGINE_ARGS="max_model_len=8192 language_model_only=true", EXTRA="--seed 1", MAX_NEW_TOKENS="64",
                     PACKET_TOKENS="32")
    assert done.returncode == 0, done.stderr
    mock, vllm = llama.recs("ilstack")
    head = ["engine", "--keys", str(llama.keys), "--listen", "127.0.0.1:9999"]
    assert mock["argv"] == head + ["--engine", "mock", "--model", "Qwen/Qwen2.5-0.5B-Instruct", "--tensor-parallel", "1",
                                   "--gpu-mem", "0.3", "--max-new-tokens", "256", "--packet-tokens", "0"]
    assert vllm["argv"] == head + ["--engine", "vllm", "--model", "org/m", "--tensor-parallel", "2", "--gpu-mem", "0.5",
                                   "--engine-arg=max_model_len=8192", "--engine-arg=language_model_only=true",
                                   "--max-new-tokens", "64", "--packet-tokens", "32", "--seed", "1"]
    assert "health" not in mock and llama.recs("llama") == [] and not os.listdir(llama.run)


BOOK = "Title\n\n*** START OF THE PROJECT GUTENBERG EBOOK {n} ***\n\nCHAPTER I\n\n{body}\n\n*** END OF THE PROJECT " \
       "GUTENBERG EBOOK {n} ***\n\nlicence text\n"


def books(where, n=2, paras=20):
    where.mkdir()
    for b in range(n):
        body = "\n\n".join(" ".join(f"book{b} paragraph{i} word{w}" for w in range(12)) for i in range(paras))
        (where / f"pg{b + 1}.txt").write_text(BOOK.format(n=b, body=body))


def requests_py(tmp_path, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("IL_")}
    env["PYTHONPATH"] = os.path.dirname(DEPLOY)
    return subprocess.run([sys.executable, os.path.join(DEPLOY, "engine-load", "requests.py"), *args], env=env,
                          capture_output=True, text=True, timeout=60)


def test_requests_py_cuts_distinct_requests_of_the_shapes(tmp_path):
    """Each request: a book's next unused paragraphs in turn (no paragraph twice, no two books joined), cut to the
    wanted length, an instruction last, as one user message in the chat format; the same shapes at every level."""
    from ilstack.tokenizers import MockTokenizer
    books(tmp_path / "books")
    out = tmp_path / "r.jsonl"
    done = requests_py(tmp_path, "--tokenizer", "mock", "--packet", "8", "--tmin", "200", "--tmax", "400", "--lmin",
                       "160", "--levels", "2", "--per-level", "6", "--high", "300", str(tmp_path / "books"), str(out))
    assert done.returncode == 0, done.stderr
    rows = [json.loads(line) for line in out.read_text().splitlines()]
    assert [(r["set"], r["j"]) for r in rows] == [("baseline", 0), ("baseline", 1)] + [
        (f"level{lv}", j) for lv in range(2) for j in range(6)]
    assert len({tuple(r["ids"]) for r in rows}) == len(rows)
    mock = MockTokenizer()
    seen = {}
    for r in rows:
        assert r["ids"] == mock.chat([{"role": "user", "content": r["content"]}]) and r["request_len"] == len(r["ids"])
        assert abs(r["request_len"] - (r["total"] - r["response"])) <= 3 and r["response"] in (8, 16)
        assert r["content"].endswith("Write plain prose paragraphs only: no title, headings, lists or bullet points.") \
            or r["content"].endswith("no title or headings.")
        text = r["content"].split("\n\n")[0]
        assert text.startswith(f"book{int(r['book'][2:]) - 1} paragraph{r['para']} ")
        assert r["para"] >= seen.get(r["book"], -1) + 1
        seen[r["book"]] = r["para"]
    assert [r["book"] for r in rows[:4]] == ["pg1", "pg2", "pg1", "pg2"]
    assert [(r["total"], r["response"]) for r in rows[2:8]] == [(r["total"], r["response"]) for r in rows[8:14]]
    assert done.stdout.startswith("14 requests (2 levels x 6 + 2 baseline), all distinct: True; ")
    # the books run out; no books; no tokenizer
    done = requests_py(tmp_path, "--tokenizer", "mock", "--per-level", "40", str(tmp_path / "books"), str(out))
    assert (done.returncode, done.stderr.strip()) == (1, "requests.py: the books are used up")
    done = requests_py(tmp_path, "--tokenizer", "mock", str(tmp_path), str(out))
    assert (done.returncode, done.stderr) == (1, f"requests.py: no books in {tmp_path} (books.sh fetches them)\n")
    done = requests_py(tmp_path, str(tmp_path / "books"), str(out))
    assert (done.returncode, done.stderr) == (1, "requests.py: no --tokenizer and no IL_LLAMACPP_TOKENIZER (the site's)\n")


def test_engine_load_runs_the_levels_checks_and_stops_the_server(llama):
    """engine-load.sbatch: the server started as for the engine, the baseline and the levels through the adapter, the
    server stopped, every response's ids checked, the tables; a served.txt changed afterwards fails the check."""
    books(llama.tmp / "books")
    req = llama.tmp / "r.jsonl"
    done = requests_py(llama.tmp, "--tokenizer", "mock", "--packet", "8", "--tmin", "200", "--tmax", "400", "--lmin",
                       "160", "--levels", "2", "--per-level", "6", str(llama.tmp / "books"), str(req))
    assert done.returncode == 0, done.stderr
    out = llama.tmp / "load"
    done = llama.job(os.path.join("engine-load", "engine-load.sbatch"), LOAD_REQUESTS=str(req), LOAD_OUT=str(out),
                     IL_LLAMACPP_TOKENIZER="mock", LOAD_LEVELS="1,2", LOAD_SECONDS="1", LOAD_DRAIN="10",
                     PACKET_TOKENS="8", IL_LLAMACPP_SLOTS="4")
    assert done.returncode == 0, done.stdout + done.stderr
    start, stop = llama.recs("llama")
    assert start["argv"][6:10] == ["-np", "4", "-c", str(4 * 2048)] and stop == {"term": start["pid"]}
    lines = done.stdout.splitlines()
    assert "served.txt: 14 responses {'baseline:c1': 2, 'level0:c1': 6, 'level1:c2': 6}; all consistent" in lines
    assert [x.split(":")[0] for x in lines if x.startswith("LEVEL level")] == ["LEVEL level0 c=1", "LEVEL level1 c=2"]
    assert f"llama-server (pid {start['pid']}) stopped" in lines
    slots = next(x for x in lines if x.startswith("the server's slot choices: "))
    assert "selected slot by LRU" in slots and "selected slot by id" in slots
    assert lines[-1].startswith("engine-load end ") and lines[-1].endswith(", status 0")
    assert sorted(os.listdir(out)) == ["load.json", "samples.jsonl", "served.txt", "server.log", "table.txt"]
    load = json.loads((out / "load.json").read_text())
    assert {k: (v["responses"], v["failures"]) for k, v in load["levels"].items()} == {"c1": (6, {}), "c2": (6, {})}
    assert load["props"] == {"total_slots": 4, "build_info": "stand-in", "n_ctx_slot": 2048}
    table = (out / "table.txt").read_text()
    assert "| clients | responses |" in table and table.startswith("BASELINE (one request alone)")
    served = (out / "served.txt").read_text()
    got = re.search(r"^REPLY 1 .* GOT (\d+)", served, re.M)
    (out / "served.txt").write_text(served[:got.start(1)] + str(int(got.group(1)) % 200 + 1) + served[got.end(1):])
    check = subprocess.run([sys.executable, os.path.join(DEPLOY, "engine-load", "check-served.py"),
                            str(out / "served.txt"), "8"], capture_output=True, text=True, timeout=30)
    assert check.returncode == 1 and "1 problems" in check.stdout and "SERVED is not what the replies gave" in check.stdout
    # no list: one line, nothing started
    done = llama.job(os.path.join("engine-load", "engine-load.sbatch"), LOAD_REQUESTS=str(llama.tmp / "none"))
    assert (done.returncode, done.stderr) == (
        1, f"engine-load.sbatch: LOAD_REQUESTS (requests.py's list) is not a file: {llama.tmp}/none\n")
    assert len(llama.recs("llama")) == 2


def test_engine_load_leaves_a_response_with_no_measurable_time_out_of_the_rates(tmp_path, capsys):
    """drive.py: a response whose time is zero (the stand-in can answer within the clock's resolution) has no
    tokens a second; a level's medians leave it out and its line says how many; table.py: a baseline response with
    no generation time reported gets no rate either."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("engine_load_drive", os.path.join(DEPLOY, "engine-load", "drive.py"))
    drive = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(drive)
    assert (drive.rate(8, 0.5), drive.rate(8, 0.0)) == (16.0, None)

    def rec(s, size=8):
        return dict(response=size, tokens=size, s=s, requests=1, first_end=None, first_packet_s=s, prompt_ms=1.0,
                    predicted_ms=2.0, wait_s=0.0)
    me = types.SimpleNamespace(a=types.SimpleNamespace(packet=8))
    d = drive.Driver.summary(me, "level0", 1, [rec(0.0), rec(0.5), rec(0.25), rec(0.0, 16)], 0.0, 1.0)
    assert d["s_8"] == dict(median=0.25, p95=0.5, tok_per_s_median=16.0, untimed=1)
    assert d["s_16"] == dict(median=0.0, p95=0.0, tok_per_s_median=None, untimed=1)
    assert capsys.readouterr().out.startswith(
        "LEVEL level0 c=1: 4 responses (2 with no measurable time, left out of the tok/s medians), no failures, 1 s, ")
    d = drive.Driver.summary(me, "level1", 1, [rec(0.5)], 0.0, 1.0)
    assert d["s_8"]["untimed"] == 0 and capsys.readouterr().out.startswith("LEVEL level1 c=1: 1 responses, no failures")

    base = dict(rec(0.0), request_len=200, prompt_n=200, predicted_ms=0.0)
    (tmp_path / "load.json").write_text(json.dumps(dict(args=dict(packet=8), baseline=[base], levels={}, responses=[])))
    (tmp_path / "samples.jsonl").write_text("")
    done = subprocess.run([sys.executable, os.path.join(DEPLOY, "engine-load", "table.py"), str(tmp_path)],
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    assert "generation 0 ms (no generation time reported, no tok/s)" in done.stdout


def test_books_sh_keeps_no_book_of_another_text(tmp_path):
    """A book whose text is not that of 2026-12-15: one line, the file not kept, the books after it not fetched."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "curl").write_text("#!/bin/sh\nwhile [ $# -gt 1 ]; do [ \"$1\" = -o ] && out=$2; shift; done\n"
                               "echo \"$1\" >> \"$(dirname \"$out\")/asked\"; echo 'another text' > \"$out\"\n")
    (bin_ / "curl").chmod(0o755)
    done = subprocess.run([os.path.join(DEPLOY, "engine-load", "books.sh"), str(tmp_path / "books")],
                          env=dict(os.environ, PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}"), capture_output=True,
                          text=True, timeout=30)
    assert done.returncode == 1 and done.stdout == ""
    assert done.stderr == ("books.sh: pg1342.txt (Pride and Prejudice) is not the text of 2026-12-15: sha256 "
                           f"{hashlib.sha256(b'another text' + chr(10).encode()).hexdigest()}\n")
    assert sorted(os.listdir(tmp_path / "books")) == ["asked"]
    assert (tmp_path / "books" / "asked").read_text() == "https://www.gutenberg.org/cache/epub/1342/pg1342.txt\n"


# --- llamacpp/build.sh, llamacpp/tokenizer.sh ---------------------------------------------------------------------

BUILD_TOOL = """\
    import json, os, shutil, sys
    # a stand-in for each tool llamacpp/build.sh calls (python3, pip, nvcc, git, cmake, ldd, llama-server), by the name
    # it is called by; each call on record with its library path and CUDA_VISIBLE_DEVICES. It makes what the real
    # one would (the virtualenv's pip, cmake, the toolkit, the clone, the build) as copies of itself. FAKE_BUILD names
    # a tool that fails (pip-cuda, nvcc, cmake-build) or ldd-missing (a library not found); FAKE_HEAD the clone's commit
    name, a = os.path.basename(sys.argv[0]), sys.argv[1:]
    how = os.environ.get("FAKE_BUILD", "")
    with open(os.environ["FAKE_BUILD_REC"], "a") as f:
        f.write(json.dumps({"tool": name, "argv": a, "ld": os.environ.get("LD_LIBRARY_PATH"),
                            "cvd": os.environ.get("CUDA_VISIBLE_DEVICES")}) + "\\n")
    def tool(where):
        os.makedirs(os.path.dirname(where), exist_ok=True)
        shutil.copy(sys.argv[0], where)
    def fail(why):
        print(why, file=sys.stderr)
        sys.exit(1)
    if name == "python3":
        tool(os.path.join(a[2], "bin", "pip"))
    elif name == "pip" and "--target" in a:
        if how == "pip-cuda":
            fail("ERROR: No matching distribution found")
        c = os.path.join(a[a.index("--target") + 1], "nvidia", "cu13")
        tool(os.path.join(c, "bin", "nvcc"))
        os.makedirs(os.path.join(c, "include"))
        os.makedirs(os.path.join(c, "lib"))
        for f in ("include/nvml.h", "lib/libcudart.so.13", "lib/libcublas.so.13", "lib/libcublasLt.so.13"):
            open(os.path.join(c, f), "w").close()
    elif name == "pip":
        for t in ("cmake", "ninja"):
            if not os.path.exists(os.path.join(os.path.dirname(sys.argv[0]), t)):
                tool(os.path.join(os.path.dirname(sys.argv[0]), t))
    elif name == "nvcc" and a == ["--version"]:
        print("Cuda compilation tools, release 13.2, V13.2.86")
    elif name == "nvcc":
        if how == "nvcc":
            fail("math_functions.h(553): error: exception specification is incompatible")
        open(a[a.index("-o") + 1], "w").close()
    elif name == "git" and a[0] == "clone":
        os.makedirs(os.path.join(a[-1], ".git"))
        with open(os.path.join(a[-1], ".git", "head"), "w") as f:
            f.write(os.environ.get("FAKE_HEAD", "1579b02545274244eb159d204218d8dfab37baf0"))
    elif name == "git" and "rev-parse" in a:
        print(open(os.path.join(a[1], ".git", "head")).read())
    elif name == "git" and "status" in a:
        if os.path.exists(os.path.join(a[1], ".git", "dirty")):
            print(" M CMakeLists.txt")
    elif name == "cmake" and a[0] == "--build":
        if how == "cmake-build":
            fail("FAILED: ggml/src/ggml-cuda/ggml-cuda.cu.o")
        tool(os.path.join(a[1], "bin", "llama-server"))
        open(os.path.join(a[1], "bin", "libggml-cuda.so"), "w").close()
    elif name == "cmake":
        os.makedirs(a[a.index("-B") + 1], exist_ok=True)
    elif name == "ldd":
        for f in a:
            print(f"{f}:\\n\\tlibcudart.so.13 => " + ("not found" if how == "ldd-missing" else
                                                       f"{os.environ['LD_LIBRARY_PATH']}/libcudart.so.13"))
    elif name == "llama-server":
        print("0.00.022.780 E ggml_cuda_init: failed to initialize CUDA: no CUDA-capable device is detected\\n"
              "version: 1.1.1-dev (build 1, commit 1579b02)\\nbuilt with GNU 15.2.0 for Linux x86_64", file=sys.stderr)
    """
BUILD_SRUN = """\
    import json, os, sys
    # a stand-in for srun: its options on record, then the command run here as a job's (SLURM_JOB_ID set)
    args, opts = sys.argv[1:], {}
    while args and args[0].startswith("-"):
        k, _, v = args.pop(0).partition("=")
        opts[k] = v
    with open(os.environ["FAKE_BUILD_REC"], "a") as f:
        f.write(json.dumps({"tool": "srun", "opts": opts}) + "\\n")
    os.chdir(opts["--chdir"])
    os.execvpe(args[0], args, dict(os.environ, SLURM_JOB_ID="99"))
    """


@pytest.fixture
def build(tmp_path):
    """llamacpp/build.sh against BUILD_TOOL (python3, git, ldd on the path; the rest it makes) and BUILD_SRUN, a site
    with a CPU partition; run(dir, **env) runs it in a job (SLURM_JOB_ID), calls() gives the calls since the last."""
    bin_, rec = tmp_path / "bin", tmp_path / "build.jsonl"
    bin_.mkdir()
    for name, body in (("python3", BUILD_TOOL), ("git", BUILD_TOOL), ("ldd", BUILD_TOOL), ("srun", BUILD_SRUN),
                       ("scancel", "import sys\n")):
        (bin_ / name).write_text(f"#!{sys.executable}\n" + textwrap.dedent(body))
        (bin_ / name).chmod(0o755)
    (tmp_path / "site.sh").write_text("# a site for the test\nIL_CPU_PARTITION=cpu-part\n")
    env = {k: v for k, v in os.environ.items()
           if k != "LD_LIBRARY_PATH" and not k.startswith(("SLURM_", "CPU_JOB_", "IL_", "FAKE_", "CUDA_", "LLAMACPP_"))}
    env.update(PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}", FAKE_BUILD_REC=str(rec), IL_SITE=str(tmp_path / "site.sh"),
               TMPDIR=str(tmp_path))
    seen = [0]

    def run(where, job="99", **extra):
        e = {k: v for k, v in dict(env, SLURM_JOB_ID=job, **extra).items() if v is not None}
        return subprocess.run([os.path.join(DEPLOY, "llamacpp", "build.sh"), str(where)], env=e, cwd=tmp_path,
                              capture_output=True, text=True, timeout=60)

    def calls():
        lines = rec.read_text().splitlines() if rec.exists() else []
        new, seen[0] = lines[seen[0]:], len(lines)
        return [json.loads(line) for line in new]
    return types.SimpleNamespace(run=run, calls=calls, tmp=tmp_path)


def test_llamacpp_build_pins_and_order(build):
    """In a job: cmake and ninja into a virtualenv, the toolkit's parts at their versions, a small .cu file for both
    GPUs, the clone of the tag checked at its commit and unchanged, cmake with the versioned libraries, the SASS
    targets and -rpath-link, llama-server alone built; its libraries checked and its version printed with the
    toolkit's library path and no GPU for CUDA; the site's two settings last."""
    d = build.tmp / "w"
    done = build.run(d)
    assert done.returncode == 0, done.stdout + done.stderr
    venv, t = d / "tools" / "venv", d / "tools" / "cuda-13.2.2"
    c, s = t / "nvidia" / "cu13", d / "src" / "llama.cpp"
    b = s / "build-cuda"
    calls = build.calls()
    assert [(x["tool"], x["argv"][0]) for x in calls] == [
        ("python3", "-m"), ("pip", "install"), ("pip", "install"), ("nvcc", "-gencode"), ("nvcc", "--version"),
        ("git", "clone"), ("git", "-C"), ("git", "-C"), ("cmake", "-S"), ("cmake", "--build"), ("ldd", str(b / "bin" /
        "llama-server")), ("llama-server", "--version")]
    assert calls[0]["argv"] == ["-m", "venv", str(venv)]
    assert calls[1]["argv"] == ["install", "-q", "--disable-pip-version-check", "cmake==4.5.1", "ninja==1.13.2"]
    assert calls[2]["argv"] == [
        "install", "-q", "--disable-pip-version-check", "--target", str(t), "cuda-toolkit[nvcc,cudart,cublas,cccl,crt,"
        "nvml]==13.2.2", "nvidia-cuda-nvcc==13.2.86", "nvidia-cuda-runtime==13.2.86", "nvidia-cublas==13.4.1.3",
        "nvidia-cuda-cccl==13.2.86", "nvidia-cuda-crt==13.2.86", "nvidia-nvml-dev==13.2.86", "nvidia-nvvm==13.2.86",
        "nvidia-cuda-nvrtc==13.2.86"]
    assert calls[3]["argv"][:4] == ["-gencode", "arch=compute_90,code=sm_90", "-gencode", "arch=compute_103,code=sm_103"]
    assert calls[5]["argv"] == ["clone", "-q", "--depth", "1", "--branch", "v1.1.1", "https://github.com/ggml-org/llama.cpp",
                                str(s)]
    assert calls[6]["argv"] == ["-C", str(s), "rev-parse", "HEAD"]
    configure = calls[8]["argv"]
    for opt in ("-G", "Ninja", "-DCMAKE_BUILD_TYPE=Release", "-DGGML_CUDA=ON", "-DCMAKE_CUDA_ARCHITECTURES=90-real;103-real",
                "-DGGML_CUDA_NO_VMM=ON", f"-DCMAKE_CUDA_COMPILER={c}/bin/nvcc", f"-DCUDAToolkit_ROOT={c}",
                f"-DCUDA_cudart_LIBRARY={c}/lib/libcudart.so.13", f"-DCUDA_cublas_LIBRARY={c}/lib/libcublas.so.13",
                f"-DCMAKE_EXE_LINKER_FLAGS=-Wl,-rpath-link,{c}/lib", f"-DCMAKE_SHARED_LINKER_FLAGS=-Wl,-rpath-link,{c}/lib",
                "-DGGML_NATIVE=OFF"):
        assert opt in configure
    assert configure[:4] == ["-S", str(s), "-B", str(b)]
    assert calls[9]["argv"][:2] == ["--build", str(b)] and calls[9]["argv"][-2:] == ["--target", "llama-server"]
    assert calls[10]["argv"] == [str(b / "bin" / "llama-server"), str(b / "bin" / "libggml-cuda.so")]
    assert (calls[10]["ld"], calls[11]["ld"], calls[11]["cvd"]) == (f"{c}/lib", f"{c}/lib", "")
    out = done.stdout.splitlines()
    assert "version: 1.1.1-dev (build 1, commit 1579b02)" in out and "built with GNU 15.2.0 for Linux x86_64" in out
    assert "build.sh: CUDA: Cuda compilation tools, release 13.2, V13.2.86" in out
    assert out[-2:] == [f"IL_LLAMACPP_SERVER={b}/bin/llama-server", f"IL_LLAMACPP_LIBS={c}/lib"]
    assert sorted(os.listdir(d / "log")) == ["build.log", "cmake.log", "git.log", "nvcc-test.log", "pip-cmake.log",
                                             "pip-cuda.log", "venv.log"]
    # again: what is there stays, the build is cmake's again
    done = build.run(d)
    assert done.returncode == 0, done.stdout + done.stderr
    assert [x["tool"] for x in build.calls()] == ["pip", "nvcc", "nvcc", "git", "git", "cmake", "cmake", "ldd",
                                                  "llama-server"]


def test_llamacpp_build_architectures_setting(build):
    """LLAMACPP_CUDA_ARCHITECTURES replaces the tested build's SASS targets, in the test compile (SASS for a -real one,
    PTX for a -virtual one) and in cmake's list, and is said in the first line; a value that is no CMake list of
    architectures stops it before any tool."""
    d = build.tmp / "w"
    done = build.run(d, LLAMACPP_CUDA_ARCHITECTURES="120a-real")
    assert done.returncode == 0, done.stdout + done.stderr
    calls = build.calls()
    nvcc = [x["argv"] for x in calls if x["tool"] == "nvcc" and x["argv"][0] == "-gencode"]
    assert nvcc == [["-gencode", "arch=compute_120a,code=sm_120a", "-o", str(d / "tools" / "cutest" / "t"),
                     str(d / "tools" / "cutest" / "t.cu")]]
    configure = [x["argv"] for x in calls if x["tool"] == "cmake" and x["argv"][0] == "-S"][0]
    assert "-DCMAKE_CUDA_ARCHITECTURES=120a-real" in configure
    assert "-DCMAKE_CUDA_ARCHITECTURES=90-real;103-real" not in configure
    assert " for 120a-real into " in done.stdout.splitlines()[0]
    done = build.run(build.tmp / "v", LLAMACPP_CUDA_ARCHITECTURES="90-real;120-virtual")
    assert done.returncode == 0, done.stdout + done.stderr
    nvcc = [x["argv"] for x in build.calls() if x["tool"] == "nvcc" and x["argv"][0] == "-gencode"]
    assert nvcc[0][:4] == ["-gencode", "arch=compute_90,code=sm_90", "-gencode", "arch=compute_120,code=compute_120"]
    for bad in ("sm_120", "120a-real;", "90-real 103-real", "native"):
        done = build.run(build.tmp / "x", LLAMACPP_CUDA_ARCHITECTURES=bad)
        assert (done.returncode, done.stderr) == (1, f"build.sh: LLAMACPP_CUDA_ARCHITECTURES={bad} is no list of CUDA "
                                                     "architectures (e.g. 90-real;103-real)\n")
        assert build.calls() == [] and not (build.tmp / "x").exists()


def test_llamacpp_build_stops_at_a_wrong_clone_or_a_failing_step(build):
    """A clone at another commit or with changed files, a failing step (the end of its log, then one line), a library
    not found: status 1, nothing built after it."""
    d = build.tmp / "w"
    s = d / "src" / "llama.cpp"
    done = build.run(d, FAKE_HEAD="f" * 40)
    assert (done.returncode, done.stderr) == (1, f"build.sh: {s} is at {'f' * 40}, not 1579b02545274244eb159d204218d8dfab37baf0"
                                                 " (v1.1.1): remove it, or give another directory\n")
    assert "cmake" not in [x["tool"] for x in build.calls()]
    shutil.rmtree(s)
    assert build.run(d).returncode == 0
    build.calls()
    (s / ".git" / "dirty").write_text("")
    done = build.run(d)
    assert (done.returncode, done.stderr) == (1, f"build.sh: {s} has changed files (git status): remove it, or give "
                                                 "another directory\n")
    (s / ".git" / "dirty").unlink()
    for how, why, log in (
            ("cmake-build", "the build of llama-server failed", "build.log"),
            ("ldd-missing", None, None)):
        done = build.run(d, FAKE_BUILD=how)
        assert done.returncode == 1
        if log:
            assert done.stderr == f"FAILED: ggml/src/ggml-cuda/ggml-cuda.cu.o\nbuild.sh: {why} (its output: {d}/log/{log})\n"
        else:
            assert done.stderr.endswith(f"build.sh: llama-server lacks libraries with {d}/tools/cuda-13.2.2/nvidia/cu13/lib"
                                        " on the library path\n") and "libcudart.so.13 => not found" in done.stderr
        assert "llama-server" not in [x["tool"] for x in build.calls()]
    e = build.tmp / "e"
    done = build.run(e, FAKE_BUILD="nvcc")
    assert done.returncode == 1 and done.stderr.endswith(
        f"error: exception specification is incompatible\nbuild.sh: CUDA 13.2.2 does not compile a small .cu file on "
        f"this node (its output: {e}/log/nvcc-test.log)\n")
    assert [x["tool"] for x in build.calls()][-1] == "nvcc" and not (e / "src" / "llama.cpp").exists()
    done = build.run(build.tmp / "f", FAKE_BUILD="pip-cuda")
    assert done.returncode == 1 and done.stderr.endswith(f"build.sh: pip could not install CUDA 13.2.2 (its output: "
                                                         f"{build.tmp}/f/log/pip-cuda.log)\n")
    done = subprocess.run([os.path.join(DEPLOY, "llamacpp", "build.sh")], capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stderr) == (1, "build.sh: usage: build.sh <dir>\n")


def test_llamacpp_build_outside_a_job_runs_in_a_cpu_job(build):
    """Outside a job it runs itself in a CPU job (cpu-job.sh): 10 cores, 32G, 90 minutes, unless the caller says
    otherwise; a relative directory as an absolute one."""
    done = build.run("rel", job=None)
    assert done.returncode == 0, done.stdout + done.stderr
    calls = build.calls()
    srun = calls[0]
    assert srun["tool"] == "srun" and [x["tool"] for x in calls[1:3]] == ["python3", "pip"]
    assert {k: srun["opts"][k] for k in ("--cpus-per-task", "--mem", "--time", "--partition", "--chdir")} == {
        "--cpus-per-task": "10", "--mem": "32G", "--time": "90", "--partition": "cpu-part", "--chdir": str(build.tmp)}
    assert re.fullmatch(r"llamacpp-build-\d+", srun["opts"]["--job-name"])
    assert done.stdout.splitlines()[-1] == f"IL_LLAMACPP_LIBS={build.tmp}/rel/tools/cuda-13.2.2/nvidia/cu13/lib"
    done = build.run("rel", job=None, CPU_JOB_CORES="4", CPU_JOB_TL="20")
    assert done.returncode == 0, done.stdout + done.stderr
    srun = build.calls()[0]
    assert (srun["opts"]["--cpus-per-task"], srun["opts"]["--time"], srun["opts"]["--mem"]) == ("4", "20", "32G")


def test_llamacpp_tokenizer_submits_fetch_with_the_pinned_files(tmp_path):
    """tokenizer.sh: fetch.sbatch through submit.sh with the repository, commit and five files, the directory as an
    absolute path, its small job ahead of the caller's options; FETCH_CHECK_ONLY passes, other FETCH_* do not."""
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "sbatch").write_text(f"#!{sys.executable}\nimport json, os, sys\nprint(json.dumps({{'argv': sys.argv[1:], "
                                 "'env': {k: v for k, v in os.environ.items() if k.startswith('FETCH_')}}))\n")
    (bin_ / "sbatch").chmod(0o755)
    (tmp_path / "site.sh").write_text("# a site for the test\nIL_CPU_PARTITION=cpu-part\n")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IL_", "FETCH_"))}
    env.update(PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}", IL_SITE=str(tmp_path / "site.sh"),
               IL_RUN=str(tmp_path / "run"), FETCH_STREAMS="9")

    def tok(*args, **extra):
        return subprocess.run([os.path.join(DEPLOY, "llamacpp", "tokenizer.sh"), *args], env=dict(env, **extra),
                              cwd=tmp_path, capture_output=True, text=True, timeout=30)
    done = tok("meta-tok", "-w", "n1")
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {
        "argv": ["--partition=cpu-part", f"--output={tmp_path}/run/fetch-%j.out", "-c", "2", "--mem=4G",
                 "--time=00:15:00", "-w", "n1", os.path.join(DEPLOY, "fetch.sbatch")],
        "env": {"FETCH_REPO": "RedHatAI/Llama-4-Maverick-17B-128E-Instruct-FP8",
                "FETCH_REVISION": "2d711ab90b3c085135df9c666bd72d3731d1eb89", "FETCH_DIR": f"{tmp_path}/meta-tok",
                "FETCH_INCLUDE": "tokenizer.json tokenizer_config.json chat_template.jinja special_tokens_map.json "
                                 "generation_config.json", "FETCH_CHECK_ONLY": "0"}}
    assert json.loads(tok("/t", FETCH_CHECK_ONLY="1").stdout)["env"]["FETCH_CHECK_ONLY"] == "1"
    done = tok()
    assert (done.returncode, done.stdout, done.stderr) == (1, "", "tokenizer.sh: usage: tokenizer.sh <dir> [sbatch options]\n")


# --- fe.sbatch: the keep-awake loop (IL_KEEP_AWAKE) ----------------------------------------------------------------

FE_ILSTACK = """\
    import json, os, signal, sys, time
    # a stand-in for the stack's command as the frontend: its arguments and pid; FAKE_FE=exit:<n>:<s> ends with n
    # after s seconds, else it runs until TERM (status 0)
    with open(os.environ["FAKE_FE_REC"], "a") as f:
        f.write(json.dumps({"argv": sys.argv[1:], "pid": os.getpid()}) + "\\n")
    how = os.environ.get("FAKE_FE", "")
    if how.startswith("exit:"):
        _, n, s = how.split(":")
        time.sleep(float(s))
        sys.exit(int(n))
    signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
    time.sleep(60)
    """


@pytest.fixture
def fe(tmp_path):
    """fe.sbatch run here with bash on this host as the board's client side, against a stand-in frontend (the stack's
    command in a virtualenv of its own) and a test site (IL_SITE overrides). job(hold, **env) runs it (hold: started
    in a session of its own, as Slurm starts a job), recs() the frontend's records, loops(pid) the keep-awake loops of
    the frontend with that pid: (pid, nice, cores) each."""
    venv, run, keys = (tmp_path / d for d in ("venv", "run", "keys"))
    for d in (venv / "bin", run, keys):
        d.mkdir(parents=True)
    (venv / "bin" / "ilstack").write_text(f"#!{sys.executable}\n" + textwrap.dedent(FE_ILSTACK))
    (venv / "bin" / "ilstack").chmod(0o755)
    (venv / "bin" / "activate").write_text(f'PATH="{venv / "bin"}:$PATH"\n')
    (tmp_path / "site.sh").write_text(textwrap.dedent(SITE))
    host = subprocess.run(["hostname", "-s"], capture_output=True, text=True, check=True).stdout.strip()
    drop = {"EXTRA", "FE_EXTRA", "INGRESS", "LOG_ID", "TOKENIZER", "MODEL_NAME", "MAX_NEW_TOKENS", "PACKET_TOKENS",
            "PROVER_CMD", "PROOF_DIR", "PROVER_WORKERS", "PROVER_TIMEOUT", "PROVER_KEEP"}
    env = {k: v for k, v in os.environ.items()
           if k not in drop and not k.startswith(("IL_", "TAP_", "FAKE_", "SLURM_"))}
    env.update(IL_SITE=str(tmp_path / "site.sh"), IL_STACK=os.path.dirname(DEPLOY), IL_ENV=str(venv), IL_RUN=str(run),
               IL_KEYS=str(keys), IL_RTPRIO="", TAP_CLIENT_NODE=host, SLURM_JOB_ID="4321", IL_SUBMITTED="fe.sbatch",
               FAKE_FE_REC=str(tmp_path / "fe.jsonl"))

    def job(hold=False, **extra):
        e = {k: v for k, v in dict(env, **extra).items() if v is not None}
        cmd = ["bash", os.path.join(DEPLOY, "fe.sbatch")]
        if hold:
            return subprocess.Popen(cmd, env=e, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    start_new_session=True)
        return subprocess.run(cmd, env=e, cwd=tmp_path, capture_output=True, text=True, timeout=60)

    def recs():
        f = tmp_path / "fe.jsonl"
        return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []

    def loops(frontend):
        out = []
        for d in os.listdir("/proc"):
            if not d.isdigit():
                continue
            try:
                argv = open(f"/proc/{d}/cmdline", "rb").read().split(b"\0")[:-1]
                if b"fe-keep-awake" in argv and argv[-1] == str(frontend).encode():
                    out.append((int(d), os.getpriority(os.PRIO_PROCESS, int(d)), os.sched_getaffinity(int(d))))
            except OSError:                 # ended meanwhile
                pass
        return out

    return types.SimpleNamespace(tmp=tmp_path, env=env, job=job, recs=recs, loops=loops)


def test_fe_sbatch_keep_awake_one_loop_at_nice_19_beside_the_frontend(fe):
    """IL_KEEP_AWAKE=1: one busy loop at nice 19 on any of the job's cores (those of the frontend), started without
    holding the frontend up, which keeps the job's pid (the exec); one line in the job's output names both pids; the
    loop ends when the frontend does."""
    p = fe.job(hold=True, IL_KEEP_AWAKE="1")
    soon(lambda: fe.recs() and fe.loops(p.pid))
    [rec] = fe.recs()
    assert rec["pid"] == p.pid and rec["argv"][0] == "frontend"
    [(loop, nice, cores)] = fe.loops(p.pid)
    assert nice == 19 and cores == os.sched_getaffinity(p.pid)
    time.sleep(0.5)
    assert [x[0] for x in fe.loops(p.pid)] == [loop]                            # one loop, and only one, all along
    os.kill(p.pid, signal.SIGTERM)
    out, err = p.communicate(timeout=30)
    assert p.returncode == 0, err
    assert out.splitlines() == [
        f"fe.sbatch: keep-awake loop on: one busy loop at nice 19 (pid {loop}) until the frontend (pid {p.pid}) ends"]
    soon(lambda: gone(loop))


def test_fe_sbatch_keep_awake_off(fe):
    """IL_KEEP_AWAKE=0, or not set at all: no loop, one line that says so; any other value: the job ends at once with
    one line, the frontend not started."""
    for extra in ({"IL_KEEP_AWAKE": "0"}, {}):
        p = fe.job(hold=True, **extra)
        soon(lambda: len(fe.recs()) == 1)
        time.sleep(0.3)
        assert fe.loops(p.pid) == []
        os.kill(p.pid, signal.SIGTERM)
        out, err = p.communicate(timeout=30)
        assert (p.returncode, out) == (0, "fe.sbatch: keep-awake loop off\n"), err
        (fe.tmp / "fe.jsonl").unlink()
    for bad in ("yes", "2", " 1"):
        done = fe.job(IL_KEEP_AWAKE=bad)
        assert (done.returncode, done.stdout) == (1, "")
        assert done.stderr == f"fe.sbatch: IL_KEEP_AWAKE={bad}: 1 (one busy loop beside the frontend) or 0, please\n"
        assert fe.recs() == []


@pytest.mark.parametrize("how", ["exits", "term", "kill", "cancelled"])
def test_fe_sbatch_keep_awake_loop_ends_with_the_job(fe, how):
    """The loop ends on every way the job's frontend ends: on its own, with an error status; stopped by TERM; killed;
    the job cancelled (Slurm signals every process of the job: here the job's process group)."""
    p = fe.job(hold=True, IL_KEEP_AWAKE="1", FAKE_FE="exit:3:1.5" if how == "exits" else None)
    soon(lambda: fe.loops(p.pid))
    [(loop, _, _)] = fe.loops(p.pid)
    if how == "term":
        os.kill(p.pid, signal.SIGTERM)
    elif how == "kill":
        os.kill(p.pid, signal.SIGKILL)
    elif how == "cancelled":
        os.killpg(p.pid, signal.SIGTERM)
    p.communicate(timeout=30)
    assert p.returncode == {"exits": 3, "term": 0, "kill": -9, "cancelled": 0}[how]
    soon(lambda: gone(loop))


def test_keep_awake_default_per_site(fe):
    """The site's default: on at Beta 2 (its site file's line), off at every other site (no line); the caller's
    setting wins over the site file's, as every site setting does."""
    sites = os.path.join(DEPLOY, "sites")
    lines = {f[:-3]: [line.strip() for line in open(os.path.join(sites, f)) if line.lstrip().startswith("IL_KEEP_AWAKE=")]
             for f in os.listdir(sites) if f.endswith(".sh")}
    assert lines.pop("vcf-beta2") == ["IL_KEEP_AWAKE=1"] and lines and all(v == [] for v in lines.values())
    for site, extra, on in (("vcf-beta2", {}, True), ("vcf-beta2", {"IL_KEEP_AWAKE": "0"}, False),
                            ("vcf-beta1", {}, False), ("vcf-beta1", {"IL_KEEP_AWAKE": "1"}, True)):
        p = fe.job(hold=True, IL_SITE=site, **extra)
        soon(lambda: len(fe.recs()) == 1)
        time.sleep(0.3)
        loops = [x[0] for x in fe.loops(p.pid)]
        assert len(loops) == on
        os.kill(p.pid, signal.SIGTERM)
        out, _ = p.communicate(timeout=30)
        assert out.startswith(f"fe.sbatch: keep-awake loop {'on' if on else 'off'}"), (site, extra, out)
        soon(lambda: all(gone(x) for x in loops))
        (fe.tmp / "fe.jsonl").unlink()


def test_start_sh_passes_the_keep_awake_setting_to_the_frontends_job(tmp_path):
    """start.sh (which rehearse.sh and exchange.sh run with their environment) submits the frontend's job with its
    whole environment: the site's IL_KEEP_AWAKE, or the caller's over it, reaches the job; a site without it, none."""
    bin_, venv = tmp_path / "bin", tmp_path / "venv"
    for d in (bin_, venv / "bin"):
        d.mkdir(parents=True)
    standins = {
        bin_ / "sbatch": "import json, os, sys\nwith open(os.environ['FAKE_REC'], 'a') as f:\n"
                         "    f.write(json.dumps({'job': os.path.basename(sys.argv[-1]), 'argv': sys.argv[1:-1],\n"
                         "                        'keep_awake': os.environ.get('IL_KEEP_AWAKE')}) + '\\n')\n"
                         "print(11 if sys.argv[-1].endswith('co.sbatch') else 12)\n",
        bin_ / "squeue": "",
        bin_ / "curl": "print('{\"clock\": {}}')\n",
        venv / "bin" / "ilstack": ""}
    for where, body in standins.items():
        where.write_text(f"#!{sys.executable}\n" + body)
        where.chmod(0o755)
    (venv / "bin" / "python").symlink_to(sys.executable)
    (venv / "bin" / "activate").write_text(f'PATH="{venv / "bin"}:$PATH"\n')
    (tmp_path / "site.sh").write_text(textwrap.dedent(SITE))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IL_", "TAP_", "FAKE_", "SLURM_"))}
    env.update(PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}", IL_STACK=os.path.dirname(DEPLOY), IL_ENV=str(venv),
               IL_RUN=str(tmp_path / "run"), IL_KEYS=str(tmp_path / "keys"), FAKE_REC=str(tmp_path / "sbatch.jsonl"),
               WAIT="4", USER=env.get("USER", "someone"))
    for site, extra, want in (("vcf-beta2", {}, "1"), ("vcf-beta2", {"IL_KEEP_AWAKE": "0"}, "0"),
                              (str(tmp_path / "site.sh"), {}, None)):
        done = subprocess.run(["bash", os.path.join(DEPLOY, "start.sh")], env=dict(env, IL_SITE=site, **extra),
                              cwd=tmp_path, capture_output=True, text=True, timeout=60)
        assert done.returncode == 0, done.stdout + done.stderr
        subs = [json.loads(line) for line in (tmp_path / "sbatch.jsonl").read_text().splitlines()]
        fe_sub = [s for s in subs if s["job"] == "fe.sbatch"]
        assert len(fe_sub) == 1 and "--export=ALL" in fe_sub[0]["argv"] and fe_sub[0]["keep_awake"] == want
        (tmp_path / "sbatch.jsonl").unlink()
