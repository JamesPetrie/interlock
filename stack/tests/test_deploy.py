"""deploy/submit.sh: the site's options (deploy/site.sh, IL_SITE) reach sbatch ahead of the caller's; without a
site nothing is submitted; a job file run without submit.sh stops before anything else."""
import json
import os
import subprocess
import sys
import textwrap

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
