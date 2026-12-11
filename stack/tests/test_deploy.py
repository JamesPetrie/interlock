"""deploy/submit.sh: the site's options (deploy/site.sh, IL_SITE) reach sbatch ahead of the caller's; without a
site nothing is submitted; a job file run without submit.sh stops before anything else. deploy/cpu-job.sh: a command
in a CPU job of its own, against stand-ins for srun and scancel."""
import json
import os
import re
import subprocess
import sys
import textwrap
import time
import types

import pytest

DEPLOY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy")
JOBS = ("co.sbatch", "fe.sbatch", "eng.sbatch", "timing-send.sbatch", "timing-stub.sbatch", "verinf/zkp-prove.sbatch")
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
    assert given("eng.sbatch", IL_ZKP_NODE="gpu-3")["argv"][:2] == ["--partition=gpu-part", "--nodelist=gpu-0"]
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
