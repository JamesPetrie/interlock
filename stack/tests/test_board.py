"""The board's scripts (deploy/board/: prog.sbatch, program.sh, check.sh, listen.py), the CPU-only rehearsal
(deploy/rehearse.sh, deploy/load.py) and the exchange with its proof (deploy/exchange.sh), each against stand-ins for
Slurm, FlashPro Express, the UART, the tap and the frontend."""
import errno
import hashlib
import http.server
import importlib.util
import json
import os
import re
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
import types

import pytest

from ilstack import packet as P

STACK = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEPLOY = os.path.join(STACK, "deploy")
BOARD = os.path.join(DEPLOY, "board")
SITE = """\
    # a site for the test
    IL_BOARD_PARTITION=board-part
    IL_BOARD_RESERVATION=board-res
    IL_PROGRAMMER_NODE=prog-0
    IL_PROGRAMMER_ID=PRG1
    IL_CHAIN_DEVICE=DEV1
    IL_UART=/dev/none
    TAP_CLIENT_NODE=net-client
    TAP_SERVER_NODE=net-server
    TAP_DEV=tap0
    """
KEY = bytes.fromhex("%064x" % 99)                           # tap.sh's MAC_KEY
CLIENT, SERVER = bytes.fromhex("020000000001"), bytes.fromhex("020000000002")

# Stand-ins, each a Python script that notes its call in $STANDIN_LOG.
NOTE = textwrap.dedent("""\
    import json, os, sys
    with open(os.environ["STANDIN_LOG"], "a") as f:
        f.write(json.dumps([os.path.basename(sys.argv[0]), *sys.argv[1:]]) + "\\n")
    """)
SQUEUE = NOTE + textwrap.dedent("""\
    a = sys.argv[1:]
    def opt(o):
        return a[a.index(o) + 1] if o in a else None
    if opt("-w") is not None:                       # the jobs on these nodes
        out = os.environ.get("STANDIN_ON_NODES", "")
    elif opt("-n") is not None:                     # the pair's jobs
        out = os.environ.get("STANDIN_PAIR", "")
    else:                                           # -j: these jobs while the pair runs
        out = "\\n".join(opt("-j").split(",")) if os.path.exists(os.environ.get("STANDIN_RUNNING", "/none")) else ""
    print(out) if out else None
    """)
SBATCH = NOTE + textwrap.dedent("""\
    with open(os.environ["STANDIN_LOG"], "a") as f:
        f.write(json.dumps({k: os.environ.get(k) for k in ("IL_SUBMITTED", "PROG_IMAGE", "PROG_OTHER")}) + "\\n")
    print("4242")
    """)
SACCT = NOTE + 'print("COMPLETED 00:21:03")\n'
HOSTNAME = 'import os\nprint(os.environ.get("STANDIN_HOST", "prog-0"))\n'
OK = NOTE                                                   # stty: nothing to set up
TIMEOUT = NOTE + 'os.execvp(sys.argv[2], sys.argv[2:])\n'   # no time limit
FPE = NOTE + textwrap.dedent("""\
    import re
    # FlashPro Express: the image's text says how its PROGRAM ends: pass, fail, fail-once (then pass), none (no verdict)
    args = dict(a.split(":", 1) for a in sys.argv[1:])
    tcl = open(args["SCRIPT"]).read()
    with open(os.environ["STANDIN_LOG"], "a") as f:
        f.write(json.dumps({"tcl": tcl}) + "\\n")
    image = re.search(r"-job_file [{](.*?)[}]", tcl).group(1)
    how = open(image).read().strip()
    if how == "fail-once":
        how = "pass" if os.path.exists(image + ".tried") else "fail"
        open(image + ".tried", "w").close()
    last = {"pass": "Executing action PROGRAM PASSED", "fail": "Executing action PROGRAM FAILED", "none": "Exiting"}[how]
    with open(args["LOGFILE"], "w") as f:
        f.write("Scan Chain...\\n" + last + "\\n")
    print("qt.qpa.xcb: could not connect to display")
    print("Scan Chain...")
    print(last)
    """)
SRUN = NOTE + textwrap.dedent("""\
    # srun: the tap nodes' listen.py answers are the test's; the programmer node's command runs here
    a, i, opts = sys.argv[1:], 0, {}
    while a[i].startswith("-"):
        if a[i].startswith("--"):
            i += 1
        else:
            opts[a[i]] = a[i + 1]
            i += 2
    node = opts["-w"]
    with open(os.environ["STANDIN_LOG"], "a") as f:
        f.write(json.dumps({"node": node, "env": {k: os.environ.get(k) for k in
                ("TAP_DEV", "TAP_MAC_CLIENT", "TAP_MAC_SERVER", "MAC_KEY", "DEVICE")}}) + "\\n")
    if node in ("net-client", "net-server"):
        print(os.environ["STANDIN_" + node.upper().replace("-", "_")])
        sys.exit(0 if " OK" in os.environ["STANDIN_" + node.upper().replace("-", "_")] else 1)
    os.execvp(a[i], a[i:])
    """)


def standins(tmp_path, **scripts):
    """A bin directory with the stand-ins named, ahead on PATH; the environment for the scripts under test."""
    bin_ = tmp_path / "bin"
    bin_.mkdir(exist_ok=True)
    for name, body in scripts.items():
        (bin_ / name).write_text(f"#!{sys.executable}\n" + body)
        (bin_ / name).chmod(0o755)
    (tmp_path / "site.sh").write_text(textwrap.dedent(SITE))
    (tmp_path / "run").mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("IL_", "TAP_", "ENGINE", "PROG_", "UART_", "CHECK_", "REHEARSE", "ANCHOR_", "STANDIN_"))
           and k not in ("MAC_KEY", "DEVICE", "TL", "WAIT", "TP", "GPU_MEM", "MODEL_HASH", "ENDPOINT", "ENG_GPUS",
                         "ENG_CORES", "ENG_MEM")}
    env.update(PATH=f"{bin_}{os.pathsep}{os.environ['PATH']}", IL_SITE=str(tmp_path / "site.sh"), IL_STACK=STACK,
               IL_RUN=str(tmp_path / "run"), IL_KEYS=str(tmp_path / "keys"), STANDIN_LOG=str(tmp_path / "calls"),
               TMPDIR=str(tmp_path))
    return env


def calls(tmp_path, name=None):
    """The stand-ins' calls: each a list [name, args...] or a dict of what one of them saw."""
    try:
        lines = [json.loads(line) for line in (tmp_path / "calls").read_text().splitlines()]
    except FileNotFoundError:
        return []
    return [c for c in lines if name is None or isinstance(c, list) and c[0] == name]


def bash(script, *args, env, cwd=None, timeout=60):
    return subprocess.run(["bash", script, *args], env=env, cwd=cwd, capture_output=True, text=True, timeout=timeout)


# --- prog.sbatch, program.sh -------------------------------------------------------------------------------------

def test_prog_sbatch_stops_without_submit_sh(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("IL_")}
    for submitted in ("", "co.sbatch"):
        done = subprocess.run(["bash", os.path.join(BOARD, "prog.sbatch")], env=dict(env, IL_SUBMITTED=submitted),
                              cwd=tmp_path, capture_output=True, text=True, timeout=30)
        assert (done.returncode, done.stdout) == (1, "")
        assert done.stderr.startswith("prog.sbatch: ") and "deploy/submit.sh" in done.stderr
        assert done.stderr.count("\n") == 1
    assert os.listdir(tmp_path) == []


def test_submit_sends_prog_to_the_programmer_node(tmp_path):
    env = standins(tmp_path, sbatch=NOTE)
    done = subprocess.run([os.path.join(DEPLOY, "submit.sh"), "board/prog.sbatch", "--parsable"], env=env,
                          capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    run = tmp_path / "run"
    assert calls(tmp_path, "sbatch") == [["sbatch", "--partition=board-part", "--reservation=board-res",
                                          "--nodelist=prog-0", f"--output={run}/prog-%j.out", "--parsable",
                                          os.path.join(BOARD, "prog.sbatch")]]


def prog_env(tmp_path):
    env = standins(tmp_path, hostname=HOSTNAME, stty=OK, timeout=TIMEOUT)
    fpe = tmp_path / "fpe" / "bin64"
    fpe.mkdir(parents=True)
    (fpe / "FPExpress_bin").write_text(f"#!{sys.executable}\n" + FPE)
    (fpe / "FPExpress_bin").chmod(0o755)
    (tmp_path / "uart").write_text("[boot] interlock image\r\nport 0 up\r\npoll t=5 p0=up p1=up\r\n")
    for name, how in (("pass", "pass"), ("fail", "fail"), ("once", "fail-once"), ("none", "none")):
        (tmp_path / f"{name}.job").write_text(how + "\n")
    env.update(IL_SUBMITTED="prog.sbatch", IL_FPE=str(tmp_path / "fpe"), IL_UART=str(tmp_path / "uart"),
               UART_AFTER="0", SLURM_JOB_ID="7")
    return env


def test_prog_sbatch_programs_once_and_keeps_the_log_and_the_uart(tmp_path):
    env = prog_env(tmp_path)
    done = bash(os.path.join(BOARD, "prog.sbatch"), env=dict(env, PROG_IMAGE=str(tmp_path / "pass.job")))
    assert done.returncode == 0, done.stdout + done.stderr
    out = done.stdout.splitlines()
    assert out[0] == "job 7 on prog-0; programmer PRG1, device DEV1, UART " + str(tmp_path / "uart")
    assert out[1].startswith(f"step 1: PROGRAM {tmp_path / 'pass.job'} (sha256 ")
    assert "qt.qpa" not in done.stdout and "Executing action PROGRAM PASSED" in out
    assert any(line.startswith("step 1: programmer exit 0, verdict PASSED at ") for line in out)
    assert out[-1] == f"result: PASSED, {tmp_path / 'pass.job'} programmed (step 1)"
    tcl = [c["tcl"] for c in calls(tmp_path) if isinstance(c, dict) and "tcl" in c]
    assert len(tcl) == 1 and "scan_chain_prg -name {PRG1}" in tcl[0]
    assert "set_programming_action -name {DEV1} -action {PROGRAM}" in tcl[0]
    run = tmp_path / "run"
    assert (run / "prog-7-1.log").read_text().endswith("Executing action PROGRAM PASSED\n")
    assert (run / "prog-7.uart").read_text().split("\n")[0].endswith(" [boot] interlock image")
    assert "poll t=5 p0=up p1=up" in (run / "prog-7.uart").read_text()
    assert [p.name for p in tmp_path.iterdir() if p.name.startswith("ilstack-prog.")] == []       # its work dir


@pytest.mark.parametrize("other, image, steps, result", [
    ("fail", "pass", ["FAILED", "PASSED"], "PASSED"),               # step 2 whatever step 1 did; no step 3
    ("pass", "once", ["PASSED", "FAILED", "PASSED"], "PASSED"),     # step 3 when step 2 did not pass
    ("pass", "fail", ["PASSED", "FAILED", "FAILED"], "FAILED"),
    ("pass", "none", ["PASSED", "no verdict", "no verdict"], "FAILED"),
])
def test_prog_sbatch_restarts_through_another_image(tmp_path, other, image, steps, result):
    env = prog_env(tmp_path)
    img = str(tmp_path / f"{image}.job")
    done = bash(os.path.join(BOARD, "prog.sbatch"),
                env=dict(env, PROG_IMAGE=img, PROG_OTHER=str(tmp_path / f"{other}.job")))
    out = done.stdout.splitlines()
    programmed = [line.split(" PROGRAM ")[1].split(" (")[0] for line in out if " PROGRAM /" in line]
    assert programmed == [str(tmp_path / f"{other}.job")] + [img] * (len(steps) - 1)
    verdicts = [line.split(", verdict ")[1].split(" at ")[0] for line in out if ", verdict " in line]
    assert verdicts == steps
    n = len(steps)
    if result == "PASSED":
        assert (done.returncode, out[-1]) == (0, f"result: PASSED, {img} programmed (step {n})")
    else:
        assert (done.returncode, out[-1]) == (1, f"result: FAILED, {img} not programmed (step {n}: {steps[-1]})")
    assert sorted(p.name for p in (tmp_path / "run").iterdir()) == [f"prog-7-{k}.log" for k in range(1, n + 1)] + [
        "prog-7.uart"]


def test_prog_sbatch_refuses_off_the_programmer_node_or_without_an_image(tmp_path):
    env = prog_env(tmp_path)
    for extra, why in (({"STANDIN_HOST": "net-client", "PROG_IMAGE": str(tmp_path / "pass.job")},
                        "net-client is not the programmer node (IL_PROGRAMMER_NODE)"),
                       ({}, "PROG_IMAGE (not set) is not a readable file"),
                       ({"PROG_IMAGE": str(tmp_path / "pass.job"), "PROG_OTHER": str(tmp_path / "x.job")},
                        f"PROG_OTHER ({tmp_path / 'x.job'}) is not a readable file"),
                       ({"PROG_IMAGE": str(tmp_path / "pass.job"), "IL_CHAIN_DEVICE": ""},
                        "IL_PROGRAMMER_ID, IL_CHAIN_DEVICE and IL_UART are the site file's; one is missing")):
        done = bash(os.path.join(BOARD, "prog.sbatch"), env=dict(env, **extra))
        assert (done.returncode, done.stdout, done.stderr) == (1, "", f"prog.sbatch: {why}; nothing programmed\n")
    assert [c for c in calls(tmp_path) if isinstance(c, dict)] == []                        # no PROGRAM


def program_env(tmp_path):
    env = standins(tmp_path, squeue=SQUEUE, sbatch=SBATCH, sacct=SACCT)
    for name in ("a.job", "b.job"):
        (tmp_path / name).write_text("image\n")
    return env


def test_program_sh_submits_and_waits_for_the_job(tmp_path):
    env = program_env(tmp_path)
    out = tmp_path / "run" / "prog-4242.out"
    out.write_text("step 1: ...\nresult: PASSED, b.job programmed (step 2)\n")
    done = bash(os.path.join(BOARD, "program.sh"), "--restart", "a.job", str(tmp_path / "b.job"), env=env,
                cwd=tmp_path)
    assert done.returncode == 0, done.stderr
    lines = done.stdout.splitlines()
    assert lines[0] == (f"program.sh: job 4242 on prog-0, restart through {tmp_path / 'a.job'}, image "
                        f"{tmp_path / 'b.job'}; waiting for it to end ({out})")
    assert lines[1].endswith(" job 4242 ended: COMPLETED 00:21:03")
    assert lines[2:] == ["step 1: ...", "result: PASSED, b.job programmed (step 2)"]
    assert calls(tmp_path, "squeue")[0] == ["squeue", "-h", "-w", "prog-0,net-client,net-server", "-o",
                                             "%i %u %j %T %N"]
    seen = [c for c in calls(tmp_path) if isinstance(c, dict)]
    assert seen == [{"IL_SUBMITTED": "prog.sbatch", "PROG_IMAGE": str(tmp_path / "b.job"),
                     "PROG_OTHER": str(tmp_path / "a.job")}]           # relative paths made absolute
    sbatch = calls(tmp_path, "sbatch")[0]
    assert sbatch[-2:] == ["--parsable", os.path.join(BOARD, "prog.sbatch")] and "--nodelist=prog-0" in sbatch
    # an output without the PASSED result
    out.write_text("result: FAILED, b.job not programmed (step 1: FAILED)\n")
    done = bash(os.path.join(BOARD, "program.sh"), "b.job", env=env, cwd=tmp_path)
    assert done.returncode == 1 and done.stderr == f"program.sh: no 'result: PASSED' line in {out}\n"


def test_program_sh_refuses(tmp_path):
    env = program_env(tmp_path)
    usage = "usage: program.sh IMAGE | program.sh --restart OTHER IMAGE\n"
    for args in ((), ("--restart", "a.job"), ("a.job", "b.job"), ("-x",)):
        done = bash(os.path.join(BOARD, "program.sh"), *args, env=env, cwd=tmp_path)
        assert (done.returncode, done.stdout, done.stderr) == (1, "", usage)
    done = bash(os.path.join(BOARD, "program.sh"), "--restart", "c.job", "a.job", env=env, cwd=tmp_path)
    assert (done.returncode, done.stderr) == (1, "program.sh: c.job is not a readable file; nothing submitted\n")
    done = bash(os.path.join(BOARD, "program.sh"), "a.job",
                env=dict(env, STANDIN_ON_NODES="99 someone il RUNNING net-client"), cwd=tmp_path)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr == ("program.sh: jobs are on the board's nodes (prog-0,net-client,net-server); nothing "
                           "submitted, try once they have ended:\n99 someone il RUNNING net-client\n")
    assert calls(tmp_path, "sbatch") == []


# --- check.sh, listen.py ---------------------------------------------------------------------------------------

def check_env(tmp_path):
    env = standins(tmp_path, squeue=SQUEUE, srun=SRUN, stty=OK, timeout=TIMEOUT)
    (tmp_path / "env" / "bin").mkdir(parents=True)
    (tmp_path / "env" / "bin" / "activate").write_text("")
    (tmp_path / "uart").write_text("".join(f"poll t={t} p0=up p1=up\r\n" for t in range(8)) + "\x00\x00\r\n")
    env.update(IL_ENV=str(tmp_path / "env"), IL_UART=str(tmp_path / "uart"),
               STANDIN_NET_CLIENT="host tap0, client side: 9 frames\nclient side OK: syncs dir=0x0000 at 1000/s",
               STANDIN_NET_SERVER="host tap0, server side: 9 frames\nserver side OK: syncs dir=0xffff at 1000/s")
    return env


def test_check_sh_listens_on_both_sides_and_reads_the_uart(tmp_path):
    env = check_env(tmp_path)
    done = bash(os.path.join(BOARD, "check.sh"), env=env)
    assert done.returncode == 0, done.stdout + done.stderr
    out = done.stdout.splitlines()
    assert out[:3] == ["== client side, net-client (exit 0)", "host tap0, client side: 9 frames",
                       "client side OK: syncs dir=0x0000 at 1000/s"]
    assert out[6] == f"== UART, prog-0 {tmp_path / 'uart'}: the last lines of 8 s (exit 0)"
    assert out[7:12] == [f"poll t={t} p0=up p1=up" for t in range(3, 8)]      # the last 5, no blank line
    assert out[12:] == ["summary:", "  client side (net-client): client side OK: syncs dir=0x0000 at 1000/s",
                        "  server side (net-server): server side OK: syncs dir=0xffff at 1000/s",
                        "  UART (prog-0): poll t=7 p0=up p1=up"]
    # listen.py's settings reach the tap nodes; each srun on its node, in the board's partition and reservation
    seen = {c["node"]: c["env"] for c in calls(tmp_path) if isinstance(c, dict)}
    assert seen["net-client"] == seen["net-server"] == {
        "TAP_DEV": "tap0", "TAP_MAC_CLIENT": "02:00:00:00:00:01", "TAP_MAC_SERVER": "02:00:00:00:00:02",
        "MAC_KEY": KEY.hex(), "DEVICE": "66"}
    srun = [c for c in calls(tmp_path, "srun") if "net-client" in c][0]
    assert srun[1:14] == ["--immediate=120", "-c", "1", "--mem=1G", "-t", "2", "-J", "ilstack-check",
                          "--partition=board-part", "--reservation=board-res", "-w", "net-client",
                          str(tmp_path / "env" / "bin" / "python")]
    assert srun[14:] == [os.path.join(BOARD, "listen.py"), "client", "5"]
    # a failed side fails the check; its summary line is listen.py's verdict, not srun's line after it
    env["STANDIN_NET_SERVER"] = ("host tap0, server side: 0 frames\nserver side FAILED: silent, no frame in 5 s\n"
                                 "srun: error: net-server: task 0: Exited with exit code 1")
    done = bash(os.path.join(BOARD, "check.sh"), env=env)
    assert done.returncode == 1
    assert "  server side (net-server): server side FAILED: silent, no frame in 5 s (exit 1)" in done.stdout
    # a side that ended without a verdict shows its last line
    env["STANDIN_NET_SERVER"] = "srun: error: Unable to allocate resources: Requested node configuration is not available"
    done = bash(os.path.join(BOARD, "check.sh"), env=env)
    assert done.returncode == 1
    assert ("  server side (net-server): srun: error: Unable to allocate resources: Requested node configuration "
            "is not available (exit 1)") in done.stdout


def test_check_sh_refuses_while_the_pair_or_a_programming_job_is_queued(tmp_path):
    env = check_env(tmp_path)
    done = bash(os.path.join(BOARD, "check.sh"), env=dict(env, STANDIN_PAIR="101 ilstack-fe RUNNING net-client"))
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr.startswith("check.sh: the pair is queued, and its jobs hold the taps")
    done = bash(os.path.join(BOARD, "check.sh"), env=dict(env, STANDIN_ON_NODES="102 someone ilstack-prog RUNNING"))
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr.startswith("check.sh: a job is on the programmer node prog-0 (a PROGRAM reads the UART)")
    done = bash(os.path.join(BOARD, "check.sh"), env=dict(env, CHECK_SECONDS="0"))
    assert (done.returncode, done.stderr) == (1, "check.sh: CHECK_SECONDS=0: a whole number above zero, please\n")
    assert calls(tmp_path, "srun") == []


def load_listen() -> types.ModuleType:
    """listen.py as a module (no bytecode left in deploy/)."""
    path = os.path.join(BOARD, "listen.py")
    mod = types.ModuleType("board_listen")
    with open(path) as f:
        exec(compile(f.read(), path, "exec"), mod.__dict__)
    return mod


def frame(dst: bytes, src: bytes, pkt: bytes) -> bytes:
    return dst + src + len(pkt).to_bytes(2, "big") + pkt


EMPTY = P.cert_digest([P.bkt_digest([])] * 1000)


def cert(start: int, chain: bytes, key: bytes = KEY, device: int = 66, outward: bytes = EMPTY) -> P.Certificate:
    return P.Certificate(P.VERSION, device, start, 1000, bytes(16), EMPTY, outward, chain).signed(key)


def listened(side: str, frames: list[bytes], seconds: float = 0.3) -> tuple[list[str], bool]:
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
    for s in (a, b):
        s.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 1 << 18)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 18)
    b.setblocking(False)
    try:
        for f in frames:
            a.send(f)
        return load_listen().listen(b.fileno(), seconds, side, KEY, 66, CLIENT, SERVER)
    finally:
        a.close()
        b.close()


def syncs(dst: bytes, src: bytes, direction: int, buckets, hit=()) -> list[bytes]:
    return [frame(dst, src, P.Sync(direction, b, 3 if b in hit else P.NO_SLOT).pack()) for b in buckets]


def test_listen_client_side_checks_syncs_tags_and_links():
    c1 = cert(1000, bytes(32))
    c2 = cert(2000, c1.auth_tag, outward=bytes(32))
    frames = (syncs(CLIENT, SERVER, P.INBOUND, range(10, 15), hit={12})
              + [frame(CLIENT, SERVER, c1.packet()), frame(CLIENT, SERVER, c2.packet())]
              + syncs(SERVER, CLIENT, P.OUTBOUND, [7])                         # another pair: counted only
              + [frame(CLIENT, SERVER, b"\x00" * 20)])                          # no packet
    lines, ok = listened("client", frames)
    assert ok, lines
    assert lines[0].endswith(", client side: 9 frames in 0.3 s")
    assert "        5  02:00:00:00:00:02>02:00:00:00:00:01  sync dir=0x0000" in lines
    assert "        1  02:00:00:00:00:01>02:00:00:00:00:02  sync dir=0xffff" in lines
    assert "        2  02:00:00:00:00:02>02:00:00:00:00:01  certificate" in lines
    assert "        1  02:00:00:00:00:02>02:00:00:00:00:01  no packet (LENGTH 0x0014, 34 bytes)" in lines
    assert "  syncs dir=0x0000: 17/s, buckets 10..14, 5 of 5 seen, 1 with a first slot" in lines
    assert lines[-3:] == [
        "  certificate for buckets 1000..1999: tag holds, device 0x42, the first seen, inward empty, outward empty",
        "  certificate for buckets 2000..2999: tag holds, device 0x42, linked to the one before, inward empty, "
        "outward with packets",
        "client side OK: syncs dir=0x0000 at 17/s, 2 certificates, every tag and link holds"]


def test_listen_fails_a_certificate_that_does_not_hold():
    c1 = cert(1000, bytes(32))
    c2 = cert(2000, bytes(32), key=bytes(32), device=67)
    c3 = cert(5000, b"x" * 32)                                  # not right after: its link not judged
    lines, ok = listened("client", syncs(CLIENT, SERVER, P.INBOUND, [1]) + [
        frame(CLIENT, SERVER, c.packet()) for c in (c1, c2, c3)])
    assert not ok
    assert lines[-3] == ("  certificate for buckets 2000..2999: tag DOES NOT HOLD, device 0x43 (NOT the image DEVICE), "
                         "NOT linked to the one before, inward empty, outward empty")
    assert lines[-2].endswith(", not right after the one before: link not checked, inward empty, outward empty")
    assert lines[-1] == "client side FAILED: certificate for buckets 2000..: tag, DEVICE, link does not hold"


def test_listen_names_swapped_cabling_silence_and_missing_certificates():
    # the board's port 1 behind the site's client node: compute's syncs, from the client MAC to the server MAC
    lines, ok = listened("client", syncs(SERVER, CLIENT, P.OUTBOUND, range(3)))
    assert not ok and lines[-1] == (
        "client side FAILED: the other side's syncs (dir=0xffff, 02:00:00:00:00:01>02:00:00:00:00:02) and not this "
        "side's: the cabling is the other way round from the site file's (TAP_CLIENT_NODE, TAP_SERVER_NODE); "
        "no certificate in 0.3 s")
    lines, ok = listened("server", [], seconds=0.2)
    assert not ok and lines == [lines[0], "server side FAILED: silent, no frame in 0.2 s"]
    lines, ok = listened("client", syncs(CLIENT, SERVER, P.INBOUND, range(3)))
    assert not ok and lines[-1] == "client side FAILED: no certificate in 0.3 s"
    lines, ok = listened("server", syncs(SERVER, CLIENT, P.OUTBOUND, range(3)))
    assert ok and lines[-1] == "server side OK: syncs dir=0xffff at 10/s"


def test_listen_main_says_what_is_missing(monkeypatch, capsys):
    mod = load_listen()
    for k in ("TAP_DEV", "MAC_KEY", "DEVICE", "TAP_MAC_CLIENT", "TAP_MAC_SERVER"):
        monkeypatch.delenv(k, raising=False)
    assert mod.main(["both", "5"]) == 1
    assert capsys.readouterr().err == "usage: listen.py client|server SECONDS\n"
    assert mod.main(["client", "5"]) == 1
    assert capsys.readouterr().err == "listen.py: TAP_DEV is not set; check.sh exports it from tap.sh\n"
    for k, v in (("TAP_DEV", "tap0"), ("MAC_KEY", "ab" * 16), ("DEVICE", "66"), ("TAP_MAC_CLIENT", "02:00:00:00:00:01"),
                 ("TAP_MAC_SERVER", "02:00:00:00:00:02")):
        monkeypatch.setenv(k, v)
    assert mod.main(["client", "5"]) == 1
    assert capsys.readouterr().err == "listen.py: MAC_KEY is not 64 hex digits (tap.sh)\n"
    monkeypatch.setenv("MAC_KEY", KEY.hex())

    def busy(name):
        raise OSError(errno.EBUSY, f"{name} is attached by another process (a tap takes one process per node)")
    monkeypatch.setattr(mod, "open_tap", busy)
    assert mod.main(["client", "5"]) == 1
    assert capsys.readouterr().err == (
        "listen.py: tap0 is attached by another process (a tap takes one process per node)\n")


# --- load.py, rehearse.sh ----------------------------------------------------------------------------------------

class Frontend(http.server.ThreadingHTTPServer):
    """A stand-in for the frontend's API with the mock engine: the mock's answer, /health's counters; a completion's
    prompt reversed (`prompts`: those it got; `chats`: the chat requests' bodies), a prompt of token ids as their
    numbers, reversed. `wrong`: a prompt prefix it answers with another text; `delay`: seconds before each chat answer
    and each answer to token ids; `miscount`: a token id that, first in a prompt, makes its prompt_tokens one short."""
    daemon_threads = True

    def __init__(self, port: int = 0, key: str = "apikey"):
        super().__init__(("127.0.0.1", port), FrontendHandler)
        self.key, self.wrong, self.requests, self.prompts, self.chats, self.delay = key, None, 0, [], [], 0.0
        self.miscount = None
        self.health = {"status": "ok", "frontend": {"completions": 3, "lost": 0, "certificates_mismatched": 0},
                       "clock": {"locked": True, "syncs": 1000}}
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/v1/chat/completions"

    def close(self) -> None:
        self.shutdown()
        self.server_close()


class FrontendHandler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.reply(200, self.server.health) if self.path == "/health" else self.reply(404, {})

    def do_POST(self):
        req = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers.get("Authorization") != f"Bearer {self.server.key}":
            return self.reply(401, {"error": "no key"})
        self.server.requests += 1
        if "prompt" in req:                                 # completions
            self.server.prompts.append(req["prompt"])
            if isinstance(req["prompt"], list):             # token ids
                time.sleep(self.server.delay)
                ids = req["prompt"]
                return self.reply(200, {"choices": [{"text": " ".join(map(str, ids[::-1])), "finish_reason": "stop"}],
                                        "usage": {"prompt_tokens": len(ids) - (ids[0] == self.server.miscount),
                                                  "completion_tokens": 400}})
            return self.reply(200, {"choices": [{"text": req["prompt"][::-1], "finish_reason": "length"}],
                                    "usage": {"completion_tokens": 400}})
        self.server.chats.append(req)
        time.sleep(self.server.delay)
        content = req["messages"][0]["content"]
        text = ("<user>" + content)[::-1]
        if self.server.wrong and content.startswith(self.server.wrong):
            text = text[1:]
        self.reply(200, {"choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": "stop"}],
                         "usage": {"completion_tokens": 1007}})


@pytest.fixture
def frontend():
    fe = Frontend()
    yield fe
    fe.close()


def load(tmp_path, *args, **extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IL_", "TAP_"))}
    env = {k: v for k, v in dict(env, **extra).items() if v is not None}
    return subprocess.run([sys.executable, os.path.join(DEPLOY, "load.py"), *args], env=env, capture_output=True,
                          text=True, timeout=60)


def test_load_py_once_sends_its_requests_at_once_unchecked(tmp_path, frontend):
    """once: one completions request per process, from the same moment, {i} its number and a literal \\n a newline;
    the text not checked, its sha256 recorded; a 200 is ok, anything else not."""
    (tmp_path / "api.key").write_text("apikey\n")
    out = tmp_path / "load.jsonl"
    common = ["--url", frontend.url.replace("/chat/", "/"), "--keys", str(tmp_path), "--out", str(out)]
    done = load(tmp_path, *common, "once", "R", "3", "Q{i}\\nA:")
    assert done.returncode == 0, done.stderr
    assert done.stderr.startswith("phase R: 3 requests, ok 3, status {\"200\": 3}, text mismatches 0, ")
    assert sorted(frontend.prompts) == ["Q1\nA:", "Q2\nA:", "Q3\nA:"]
    recs = [json.loads(line) for line in out.read_text().splitlines()]
    assert [r["i"] for r in recs] == [1, 2, 3] and max(r["t0"] for r in recs) - min(r["t0"] for r in recs) < 0.5
    for r in recs:
        assert "text_ok" not in r and "client" not in r
        assert (r["phase"], r["status"], r["finish_reason"], r["tokens"]) == ("R", 200, "length", 400)
        assert r["sha256"] == hashlib.sha256(f"Q{r['i']}\nA:"[::-1].encode()).hexdigest()
    frontend.key = "other"
    done = load(tmp_path, *common, "once", "S", "1", "x")
    assert done.returncode == 1 and done.stderr.startswith("phase S: 1 requests, ok 0, status {\"401\": 1}, ")


def test_load_py_once_to_the_chat_api_sends_the_prompt_as_a_user_message(tmp_path, frontend):
    """once with a --url ending in /chat/completions: each prompt one user message, the answer's message recorded
    (sha256)."""
    (tmp_path / "api.key").write_text("apikey\n")
    out = tmp_path / "load.jsonl"
    done = load(tmp_path, "--url", frontend.url, "--keys", str(tmp_path), "--out", str(out), "once", "C", "2", "Q{i}")
    assert done.returncode == 0, done.stderr
    recs = [json.loads(line) for line in out.read_text().splitlines()]
    assert sorted(r["i"] for r in recs) == [1, 2] and frontend.prompts == []       # no completions request
    for r in recs:
        assert (r["status"], r["finish_reason"], r["tokens"]) == (200, "stop", 1007)
        assert r["sha256"] == hashlib.sha256(f"<user>Q{r['i']}"[::-1].encode()).hexdigest()


def mix_list(path, lens=(100, 200, 300, 400, 500, 600, 700, 800), base=(150, 250)):
    """A list as requests.py writes it: baseline rows, then set level0, each with its own content."""
    rows = [("baseline", j, n) for j, n in enumerate(base)] + [("level0", j, n) for j, n in enumerate(lens)]
    with open(path, "w") as f:
        for k, (st, j, n) in enumerate(rows):
            f.write(json.dumps({"set": st, "j": j, "total": n + 359 * (1 + k % 2), "response": 359 * (1 + k % 2),
                                "request_len": n, "book": "pg1", "para": k, "ask": 0,
                                "content": f"text {st} {j}\n\nWrite on.", "ids": [1] * n}) + "\n")
    return [{"set": st, "j": j, "request_len": n, "content": f"text {st} {j}\n\nWrite on."} for st, j, n in rows]


def test_load_py_mix_sends_the_lists_requests_in_its_order(tmp_path, frontend):
    """mix: closed-loop clients take the list's requests in its order, shared, each its content as one user message
    (no max_tokens: the deployment's response length); a request whose tokens with that response do not fit the slot's
    is skipped and counted; the list's response field is not used; the text not checked, its sha256 recorded."""
    (tmp_path / "api.key").write_text("apikey\n")
    lst, out = tmp_path / "list.jsonl", tmp_path / "load.jsonl"
    rows = mix_list(lst)
    common = ["--url", frontend.url, "--keys", str(tmp_path), "--out", str(out)]
    done = load(tmp_path, *common, "mix", "M", "2", "5", str(lst), "--set", "level0", "--response-tokens", "359",
                "--slot-tokens", "1000")
    assert done.returncode == 0, done.stderr
    fits = [r for r in rows if r["set"] == "level0" and r["request_len"] <= 641]
    assert sorted(c["messages"][0]["content"] for c in frontend.chats) == sorted(r["content"] for r in fits)
    assert all(c == {"messages": [{"role": "user", "content": c["messages"][0]["content"]}]} for c in frontend.chats)
    recs = [json.loads(line) for line in out.read_text().splitlines()]
    assert sorted(r["j"] for r in recs) == [r["j"] for r in fits]
    for c in (0, 1):                                    # each client's requests later in the shared order
        js = [r["j"] for r in recs if r["client"] == c]
        assert js == sorted(js) and [r["i"] for r in recs if r["client"] == c] == list(range(len(js)))
    for r in recs:
        row = next(x for x in fits if x["j"] == r["j"])
        assert (r["phase"], r["set"], r["request_len"], r["status"], r["finish_reason"], r["tokens"]) == (
            "M", "level0", row["request_len"], 200, "stop", 1007)
        assert r["sha256"] == hashlib.sha256(("<user>" + row["content"])[::-1].encode()).hexdigest()
        assert "text_ok" not in r
    assert done.stderr.startswith('phase M: 6 requests, ok 6, status {"200": 6}, text mismatches 0, ')
    assert (f"; list {lst} set level0: 8 requests, 2 skipped (with 359 response tokens over the slot's 1000), used up; "
            "client CPU ") in done.stderr
    # all sets, the deployment's MAX_NEW_TOKENS and the site's slot tokens from the environment; out of time
    frontend.chats.clear()
    frontend.delay = 0.3
    done = load(tmp_path, *common, "mix", "T", "1", "0.5", str(lst), MAX_NEW_TOKENS="718", IL_LLAMACPP_SLOT_TOKENS="1000")
    assert done.returncode == 0, done.stderr
    sent = [c["messages"][0]["content"] for c in frontend.chats]
    fits = [r["content"] for r in rows if r["request_len"] <= 282]
    assert 1 <= len(sent) < len(fits) and sent == fits[:len(sent)]
    assert (f"; list {lst}: 10 requests, 6 skipped (with 718 response tokens over the slot's 1000), "
            f"{len(fits) - len(sent)} not sent; ") in done.stderr
    # a request not answered with 200: exit 1
    frontend.delay, frontend.key = 0.0, "other"
    done = load(tmp_path, *common, "mix", "K", "1", "5", str(lst), "--response-tokens", "1", "--slot-tokens", "1000")
    assert done.returncode == 1 and done.stderr.startswith('phase K: 10 requests, ok 0, status {"401": 10}, ')


def test_load_py_mix_refuses_before_sending(tmp_path, frontend):
    """mix: a URL of no chat API, no response length or slot tokens, a list that is not there or not requests.py's,
    none of its requests fitting: one line, nothing sent."""
    (tmp_path / "api.key").write_text("apikey\n")
    lst = tmp_path / "list.jsonl"
    mix_list(lst)
    bad = tmp_path / "bad.jsonl"
    bad.write_text(lst.read_text().splitlines()[0] + "\n" + json.dumps({"set": "x", "prompt": "p"}) + "\n")
    common = ["--url", frontend.url, "--keys", str(tmp_path)]
    fit = ["--response-tokens", "359", "--slot-tokens", "1000"]
    for args, extra, why in (
            (["--url", frontend.url.replace("/chat/", "/"), "mix", "A", "1", "1", str(lst), *fit], {},
             f"--url {frontend.url.replace('/chat/', '/')} is no chat API (.../chat/completions): the list's requests "
             "are chat messages"),
            (["mix", "A", "1", "1", str(lst), "--slot-tokens", "1000"], {"MAX_NEW_TOKENS": None},
             "no --response-tokens and no MAX_NEW_TOKENS: the deployment's response length"),
            (["mix", "A", "1", "1", str(lst), "--response-tokens", "359"], {},
             "no --slot-tokens and no IL_LLAMACPP_SLOT_TOKENS: the tokens a request with its response has"),
            (["mix", "A", "1", "1", str(lst), "--response-tokens", "1k", "--slot-tokens", "1000"], {},
             "--response-tokens 1k is not a whole number above zero"),
            (["mix", "A", "0", "1", str(lst), *fit], {}, "CLIENTS and SECONDS above zero, please"),
            (["mix", "A", "1", "1", str(tmp_path / "none"), *fit], {},
             f"the list: No such file or directory: {tmp_path / 'none'}"),
            (["mix", "A", "1", "1", str(bad), *fit], {}, f"{bad}:2 is no request of requests.py's list (content, "
                                                         "request_len)"),
            (["mix", "A", "1", "1", str(lst), "--set", "level0", "--response-tokens", "1000", "--slot-tokens", "1000"],
             {}, f"no request of {lst} set level0 fits: 8 with 1000 response tokens over the slot's 1000"),
            (["mix", "A", "1", "1", str(lst), "--set", "level9", *fit], {},
             f"no request of {lst} set level9 fits: 0 with 359 response tokens over the slot's 1000")):
        done = load(tmp_path, *common, *args, **extra)
        assert (done.returncode, done.stdout, done.stderr) == (1, "", f"load.py: mix: {why}\n"), args
    assert frontend.requests == 0


def session_list(path, sessions=((100, 200), (700, 100), (300, 650, 100), (50,)), base=((150,),)):
    """A list as gen_wildchat.py writes it: baseline sessions, then set chat, each turn's ids j * 100 + k, request_len
    of them."""
    rows = [("baseline", j, lens) for j, lens in enumerate(base)] + [("chat", j, lens) for j, lens in enumerate(sessions)]
    with open(path, "w") as f:
        for st, j, lens in rows:
            f.write(json.dumps({"set": st, "j": j, "sys_len": 3, "turns": [
                {"k": k, "request_len": n, "response": 359, "packets": 1, "ids": [j * 100 + k] * n}
                for k, n in enumerate(lens)]}) + "\n")


def test_load_py_sessions_sends_each_sessions_turns_in_order_as_token_ids(tmp_path, frontend):
    """sessions: each client takes the list's next session (in its order, shared) and sends its turns one after the
    other, each turn's ids as a completions prompt; a turn whose request with the response tokens passes the total
    ends its session unsent; the records name the session and turn, with the API's prompt_tokens and the packets."""
    (tmp_path / "api.key").write_text("apikey\n")
    lst, out = tmp_path / "list.jsonl", tmp_path / "load.jsonl"
    session_list(lst)
    common = ["--url", frontend.url.replace("/chat/", "/"), "--keys", str(tmp_path), "--out", str(out)]
    done = load(tmp_path, *common, "sessions", "S", "2", "5", str(lst), "--set", "chat", "--response-tokens", "359",
                "--total-tokens", "1000", "--packet-tokens", "359", "--report", "0.2")
    assert done.returncode == 0, done.stderr
    sent = [(0, 0, 100), (0, 1, 200), (2, 0, 300), (3, 0, 50)]          # j1's first turn and j2's second pass 641
    assert sorted(frontend.prompts) == sorted([j * 100 + k] * n for j, k, n in sent)
    recs = [json.loads(line) for line in out.read_text().splitlines()]
    assert sorted((r["j"], r["k"], r["request_len"]) for r in recs) == sent
    for c in (0, 1):                                    # a session's turns by one client, in order
        mine = [(r["j"], r["k"]) for r in recs if r["client"] == c]
        assert mine == sorted(mine)
    assert len({r["client"] for r in recs if r["j"] == 0}) == 1
    for r in recs:
        assert (r["phase"], r["set"], r["pass"], r["status"], r["finish_reason"], r["tokens"], r["packets"],
                r["prompt_tokens"]) == ("S", "chat", 1, 200, "stop", 400, 2, r["request_len"])
        assert r["sha256"] == hashlib.sha256(" ".join([str(r["j"] * 100 + r["k"])] * r["request_len"]).encode()).hexdigest()
    last = done.stderr.splitlines()[-1]
    assert last.startswith('phase S: 4 requests, ok 4, status {"200": 4}, text mismatches 0, ')
    assert (f"; sessions of {lst} set chat from --start 0: 4 taken, 2 with every turn answered, 2 ended at a turn over "
            "1000 tokens with 359 response tokens (4 turns not sent), 0 at a turn not answered with 200, 0 left at the "
            "end of the time; response packets 8 (mean 2.00); prompt length mismatches 0; list used up (pass 1 of 1); "
            "client CPU ") in last
    # from the second session, twice through the list (both sets: the baseline first), one client: the order
    out.unlink()
    done = load(tmp_path, *common, "sessions", "P", "1", "5", str(lst), "--start", "2", "--passes", "2",
                "--response-tokens", "359", "--total-tokens", "1000", MAX_NEW_TOKENS="1", PACKET_TOKENS=None)
    assert done.returncode == 0, done.stderr
    recs = [json.loads(line) for line in out.read_text().splitlines()]
    assert [(r["set"], r["j"], r["k"], r["pass"]) for r in recs] == [
        ("chat", 2, 0, 1), ("chat", 3, 0, 1), ("baseline", 0, 0, 2), ("chat", 0, 0, 2), ("chat", 0, 1, 2),
        ("chat", 2, 0, 2), ("chat", 3, 0, 2)]
    assert all("packets" not in r for r in recs)
    assert "; sessions of " + str(lst) + " from --start 2: 8 taken, 4 with every turn answered, 4 ended " in done.stderr
    assert "list used up (pass 2 of 2)" in done.stderr
    # out of time: no turn started after it, the session's next turn left; the next phase's --start
    frontend.delay = 0.6
    done = load(tmp_path, *common, "sessions", "T", "1", "0.9", str(lst), "--set", "chat", "--start", "2",
                "--response-tokens", "359")
    assert done.returncode == 0, done.stderr
    assert [p[0] for p in frontend.prompts[-2:]] == [200, 201]
    assert "2 requests, ok 2" in done.stderr and "0 with every turn answered" in done.stderr
    assert "1 left at the end of the time; prompt length mismatches 0; list next --start 3 (pass 1 of 1)" in done.stderr
    # a turn not answered with 200 ends its session; a prompt length the API counts otherwise: exit 1
    frontend.delay, frontend.key = 0.0, "other"
    done = load(tmp_path, *common, "sessions", "K", "1", "5", str(lst), "--response-tokens", "1")
    assert done.returncode == 1 and done.stderr.splitlines()[-1].startswith('phase K: 5 requests, ok 0, status {"401": 5}')
    assert "0 with every turn answered" in done.stderr and "5 at a turn not answered with 200" in done.stderr
    frontend.key, frontend.miscount = "apikey", 300
    done = load(tmp_path, *common, "sessions", "M", "1", "5", str(lst), "--set", "chat", "--response-tokens", "1")
    assert done.returncode == 1 and "phase M: 8 requests, ok 8, " in done.stderr
    assert "prompt length mismatches 1;" in done.stderr


def test_load_py_sessions_refuses_before_sending(tmp_path, frontend):
    """sessions: a chat URL, no sessions or time, a start or passes out of range, no response length, a list that is
    not there or not gen_wildchat.py's, no session from the start: one line, nothing sent."""
    (tmp_path / "api.key").write_text("apikey\n")
    lst, bad, short = tmp_path / "list.jsonl", tmp_path / "bad.jsonl", tmp_path / "short.jsonl"
    session_list(lst)
    bad.write_text(lst.read_text().splitlines()[0] + "\n" + json.dumps({"set": "chat", "turns": [{"k": 0}]}) + "\n")
    session_list(short, sessions=((3,),))
    short.write_text(short.read_text().replace('"request_len": 3', '"request_len": 4'))
    url = frontend.url.replace("/chat/", "/")
    fit = ["--response-tokens", "359"]
    for args, extra, why in (
            (["--url", frontend.url, "sessions", "A", "1", "1", str(lst), *fit], {},
             f"--url {frontend.url} is a chat API: the list's requests are token ids, for .../v1/completions"),
            (["sessions", "A", "0", "1", str(lst), *fit], {}, "SESSIONS and SECONDS above zero, please"),
            (["sessions", "A", "1", "0", str(lst), *fit], {}, "SESSIONS and SECONDS above zero, please"),
            (["sessions", "A", "1", "1", str(lst), "--start", "-1", *fit], {},
             "--start from 0 and --passes from 1, please"),
            (["sessions", "A", "1", "1", str(lst), "--passes", "0", *fit], {},
             "--start from 0 and --passes from 1, please"),
            (["sessions", "A", "1", "1", str(lst)], {"MAX_NEW_TOKENS": None},
             "no --response-tokens and no MAX_NEW_TOKENS: the deployment's response length"),
            (["sessions", "A", "1", "1", str(lst), "--response-tokens", "1k"], {},
             "--response-tokens 1k is not a whole number above zero"),
            (["sessions", "A", "1", "1", str(lst), *fit, "--packet-tokens", "x"], {},
             "--packet-tokens x is not a whole number"),
            (["sessions", "A", "1", "1", str(tmp_path / "none"), *fit], {},
             f"the list: No such file or directory: {tmp_path / 'none'}"),
            (["sessions", "A", "1", "1", str(bad), "--set", "chat", *fit], {},
             f"{bad}:2 is no session of gen_wildchat.py's list (turns, each with request_len and as many ids)"),
            (["sessions", "A", "1", "1", str(short), "--set", "chat", *fit], {},
             f"{short}:2 is no session of gen_wildchat.py's list (turns, each with request_len and as many ids)"),
            (["sessions", "A", "1", "1", str(lst), "--set", "chat", "--start", "4", *fit], {},
             f"no session of {lst} set chat from --start 4: 4 in all"),
            (["sessions", "A", "1", "1", str(lst), "--set", "other", *fit], {},
             f"no session of {lst} set other from --start 0: 0 in all")):
        done = load(tmp_path, "--url", url, "--keys", str(tmp_path), *args, **extra)
        assert (done.returncode, done.stdout, done.stderr) == (1, "", f"load.py: sessions: {why}\n"), args
    assert frontend.requests == 0


def test_load_py_sends_checks_and_summarises(tmp_path, frontend):
    (tmp_path / "api.key").write_text("apikey\n")
    out = tmp_path / "load.jsonl"
    common = ["--url", frontend.url, "--keys", str(tmp_path), "--out", str(out)]
    done = load(tmp_path, *common, "seq", "A", "3", "0")
    assert done.returncode == 0, done.stderr
    recs = [json.loads(line) for line in out.read_text().splitlines()]
    assert [(r["phase"], r["client"], r["i"], r["status"], r["text_ok"], r["finish_reason"], r["tokens"])
            for r in recs] == [("A", 0, i, 200, True, "stop", 1007) for i in range(3)]
    assert done.stderr.startswith('phase A: 3 requests, ok 3, status {"200": 3}, text mismatches 0, ')
    done = load(tmp_path, *common, "conc", "C", "3", "0.5")
    assert done.returncode == 0, done.stderr
    recs = [json.loads(line) for line in out.read_text().splitlines()][3:]
    assert {r["client"] for r in recs} == {0, 1, 2} and all(r["text_ok"] for r in recs)
    assert f"phase C: {len(recs)} requests, ok {len(recs)}," in done.stderr and "; client CPU " in done.stderr
    # a text the mock does not give, a request without the key: exit 1
    frontend.wrong = "request B-0-1 "
    done = load(tmp_path, *common, "seq", "B", "3", "0")
    assert done.returncode == 1 and "ok 2, status {\"200\": 3}, text mismatches 1," in done.stderr
    frontend.key = "other"
    done = load(tmp_path, *common, "seq", "E", "1", "0")
    assert done.returncode == 1 and 'ok 0, status {"401": 1}, text mismatches 0,' in done.stderr
    # a missing key file, no URL
    done = load(tmp_path, "--url", frontend.url, "--keys", str(tmp_path / "none"), "seq", "A", "1", "0")
    assert (done.returncode, done.stderr) == (
        1, f"load.py: the API key: No such file or directory: {tmp_path / 'none' / 'api.key'}\n")
    done = load(tmp_path, "--keys", str(tmp_path), "seq", "A", "1", "0")
    assert done.returncode == 1 and done.stderr.startswith("load.py: no --url and no TAP_CLIENT_NODE")


def test_load_py_summary_counts_failed_requests_by_their_error():
    """A phase where a request got no answer: its error's name counted beside the HTTP status, in the same line."""
    spec = importlib.util.spec_from_file_location("load_py", os.path.join(DEPLOY, "load.py"))
    load_py = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(load_py)
    recs = [{"phase": "T", "client": 0, "i": i, "t0": t0, "status": st, "text_ok": st == 200, "seconds": s}
            for i, (t0, st, s) in enumerate(((100.0, 200, 1.0), (100.5, "TimeoutError", 2.5), (101.0, 200, 1.0)))]
    assert load_py.summary("T", recs) == (
        'phase T: 3 requests, ok 2, status {"200": 2, "TimeoutError": 1}, text mismatches 0, 0.7 ok/s over 3.00 s; '
        "seconds p10 1.000 median 1.000 p90 2.500 max 2.500")


def test_load_py_health(tmp_path, frontend):
    out = tmp_path / "load.jsonl"
    done = load(tmp_path, "--url", frontend.url, "--out", str(out), "health", "before")
    assert done.returncode == 0, done.stderr
    assert json.loads(out.read_text())["health"] == "before"
    assert done.stderr.startswith("health before: completions 3, retries None, lost 0, ")
    assert "certificates_mismatched 0, " in done.stderr and "; clock locked True, syncs 1000, " in done.stderr
    frontend.health["frontend"]["certificates_mismatched"] = 1
    done = load(tmp_path, "--url", frontend.url, "--out", str(out), "health", "after")
    assert done.returncode == 1 and "certificates_mismatched 1, " in done.stderr
    frontend.close()
    done = load(tmp_path, "--url", frontend.url, "--timeout", "5", "health", "gone")
    assert done.returncode == 1 and done.stderr.startswith(
        f"health gone: no answer from 127.0.0.1:{frontend.server_address[1]}/health (")
    frontend.close = lambda: None


def test_rehearse_sh_wants_an_anchor_log(tmp_path):
    env = standins(tmp_path)
    done = bash(os.path.join(DEPLOY, "rehearse.sh"), env=env)
    assert (done.returncode, done.stdout) == (1, "")
    assert done.stderr.startswith("rehearse.sh: set ANCHOR_LOG to the anchor log of this board session")
    assert os.listdir(tmp_path / "run") == []


ILSTACK = NOTE + textwrap.dedent("""\
    # ilstack: keygen, anchor and verify answer as the test says
    cmd = sys.argv[1]
    if cmd == "anchor":
        print("anchor: bucket 5000 at ...")
        sys.exit(int(os.environ.get("STANDIN_ANCHOR_EXIT", "0")))
    if cmd == "verify":
        print("anchored period: ...")
        print("range: buckets 5000..9000, 4 of them with a certificate of the stream")
        print("2/2 verified")
    if cmd == "keygen":
        print("mac.key written")
    """)
START = """\
# start.sh: the pair's jobs, in the queue until stop.sh
printf '%s\\n' "start.sh ENGINE=$ENGINE MAX_NEW_TOKENS=$MAX_NEW_TOKENS PACKET_TOKENS=$PACKET_TOKENS" >> "$STANDIN_LOG.sh"
echo "101 102" > "$IL_RUN/pair.jobs"
: > "$STANDIN_RUNNING"
echo "frontend job 101 on $TAP_CLIENT_NODE, compute job 102 on $TAP_SERVER_NODE; waiting for http://..."
echo "frontend up after ~1 s; clock: {}"
"""
STOP = """\
echo "stop.sh" >> "$STANDIN_LOG.sh"
rm -f "$STANDIN_RUNNING" "$IL_RUN/pair.jobs"
"""
CPU_SRUN = NOTE + textwrap.dedent("""\
    import time
    # srun for cpu-job.sh: the command run here as the job, after STANDIN_QUEUE seconds in the queue; a job named
    # STANDIN_NO_JOB-<pid> gets no allocation
    a, opts = sys.argv[1:], {}
    while a[0].startswith("-"):
        k, _, v = a.pop(0).partition("=")
        opts[k] = v
    if opts["--job-name"].startswith(os.environ.get("STANDIN_NO_JOB", "none") + "-"):
        print("srun: error: Unable to allocate resources: Requested node configuration is not available",
              file=sys.stderr)
        sys.exit(1)
    time.sleep(float(os.environ.get("STANDIN_QUEUE", "0")))
    os.chdir(opts["--chdir"])
    os.execvp(a[0], a)
    """)


def rehearse(tmp_path, wrong=None, **extra):
    """rehearse.sh's run part (as its detached half: REHEARSE_STEM set, the output into its log), with stand-ins for
    start.sh, stop.sh, Slurm and ilstack and a stand-in frontend at 127.0.0.1:8000; the progress lines."""
    try:
        fe = Frontend(8000)
    except OSError:
        pytest.skip("127.0.0.1:8000 is taken")
    fe.wrong = wrong
    try:
        env = standins(tmp_path, squeue=SQUEUE, ilstack=ILSTACK, srun=CPU_SRUN, scancel=NOTE,
                       python=f"import os, sys\nos.execv({sys.executable!r}, [{sys.executable!r}] + sys.argv[1:])\n")
        stack = tmp_path / "stack"
        (stack / "deploy").mkdir(parents=True)
        for name in ("dirs.sh", "site.sh", "tap.sh", "load.py", "cpu-job.sh"):
            (stack / "deploy" / name).symlink_to(os.path.join(DEPLOY, name))
        (stack / "deploy" / "start.sh").write_text(START)
        (stack / "deploy" / "stop.sh").write_text(STOP)
        (tmp_path / "env" / "bin").mkdir(parents=True)
        (tmp_path / "env" / "bin" / "activate").write_text("")
        (tmp_path / "keys").mkdir()
        (tmp_path / "keys" / "api.key").write_text("apikey\n")
        stem = tmp_path / "run" / "rehearse-test"
        env.update(IL_STACK=str(stack), IL_ENV=str(tmp_path / "env"), TAP_CLIENT_NODE="127.0.0.1",
                   IL_CPU_PARTITION="cpu", ANCHOR_LOG=str(tmp_path / "anchors.log"), REHEARSE_STEM=str(stem),
                   STANDIN_RUNNING=str(tmp_path / "running"), SEQ_N="2", SEQ_PAUSE="0", BURST_N="3", CONC_LOW="2",
                   CONC_HIGH="2", CONC_SECONDS="1", IDLE="0", VERIFY_N="2", **extra)
        with open(f"{stem}.log", "w") as log:
            done = subprocess.run(["bash", os.path.join(DEPLOY, "rehearse.sh")], env=env, stdout=log,
                                  stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=120)
        progress = [line.split(" ", 1)[1] for line in open(f"{stem}.progress").read().splitlines()]
        assert KEY.hex() not in open(f"{stem}.log").read() + "\n".join(progress)        # the MAC key: never said
        return done.returncode, progress, fe
    finally:
        fe.close()


def test_rehearse_sh_runs_the_steps_and_stops_the_pair(tmp_path):
    rc, progress, fe = rehearse(tmp_path, VERIFY_WAIT="61")
    assert rc == 0, progress
    assert progress[0].startswith("start: rehearse.sh pid ")
    assert progress[1:6] == ["mac key: mac.key written",
                             "pair: frontend job 101 on 127.0.0.1, compute job 102 on net-server; waiting for http://...",
                             "pair up: frontend up after ~1 s; clock: {}", "first anchor: anchor: bucket 5000 at ...",
                             progress[5]]
    assert progress[5].startswith("health before: completions 3, ")
    phases = [line for line in progress if line.startswith("phase ")]
    assert [p.split(":")[0] for p in phases] == ["phase A", "phase B", "phase C", "phase D"]
    assert phases[0].startswith("phase A: 2 requests, ok 2,") and phases[1].startswith("phase B: 3 requests, ok 3,")
    assert all("text mismatches 0" in p for p in phases) and "client CPU" in phases[3]
    assert progress[-6:] == ["second anchor: anchor: bucket 5000 at ...", progress[-5], "verify: 2/2 verified",
                             "verify: range: buckets 5000..9000, 4 of them with a certificate of the stream",
                             "pair stopped: stop.sh exit 0",
                             "done: every request answered with the mock's text, no certificate mismatched, "
                             "verify exit 0"]
    assert progress[-5].startswith("health after: ")
    assert (tmp_path / "calls.sh").read_text() == "start.sh ENGINE=mock MAX_NEW_TOKENS=1077 PACKET_TOKENS=359\nstop.sh\n"
    ilstack = [c[1] for c in calls(tmp_path, "ilstack")]
    assert ilstack == ["keygen", "anchor", "anchor", "verify"]
    verify = calls(tmp_path, "ilstack")[-1]
    assert verify[verify.index("--anchor-log") + 1] == str(tmp_path / "anchors.log") and verify[-2:] == ["-n", "2"]
    lines = [json.loads(line) for line in (tmp_path / "run" / "rehearse-test.jsonl").read_text().splitlines()]
    assert [r["health"] for r in lines if "health" in r] == ["before", "after"]
    assert sum(1 for r in lines if "phase" in r) == fe.requests
    # the load phases and verify in CPU jobs of their own (cpu-job.sh), their time limits the waits in whole
    # minutes; keygen, the anchors and the /health readings where rehearse.sh runs
    jobs = []
    for c in calls(tmp_path, "srun"):
        opts = dict(o.partition("=")[::2] for o in c[1:c.index("/bin/sh")])
        cmd = c[c.index("/bin/sh") + 4:]
        jobs.append((opts["--job-name"].rsplit("-", 1)[0], opts["--cpus-per-task"], opts["--mem"], opts["--time"],
                     opts["--partition"], cmd[0] if cmd[0] != "python" else cmd[cmd.index("--out") + 2]))
    assert jobs == [("rehearse-load", "8", "4G", "5", "cpu", step) for step in ("seq", "seq", "conc", "conc")] + [
        ("rehearse-verify", "2", "4G", "2", "cpu", "env")]
    verify = calls(tmp_path, "srun")[-1]
    assert verify[verify.index("/bin/sh") + 4:][:4] == ["env", "PYTHONUNBUFFERED=1", "ilstack", "verify"]


def test_rehearse_sh_judges_a_mismatch_at_the_end(tmp_path):
    rc, progress, fe = rehearse(tmp_path, wrong="request B-0-1 ")
    assert rc == 1
    assert [line.split(":")[0] for line in progress[-8:]] == [
        "phase C", "phase D", "second anchor", "health after", "verify", "verify", "pair stopped", "FAILED"]
    bad = [line for line in progress if line.startswith("phase B")][0]
    assert bad.startswith("phase B: 3 requests, ok 2, ") and bad.endswith(" (exit 1)")
    assert progress[-1] == f"FAILED: {bad}"


def test_rehearse_sh_stops_the_pair_when_a_step_fails(tmp_path):
    rc, progress, fe = rehearse(tmp_path, STANDIN_ANCHOR_EXIT="1")
    assert rc == 1
    assert progress[-2:] == ["pair stopped: stop.sh exit 0",
                             "FAILED at first anchor: anchor exit 1: anchor: bucket 5000 at ..."]
    assert fe.requests == 0 and (tmp_path / "calls.sh").read_text().endswith("stop.sh\n")


def test_rehearse_sh_shows_a_jobs_failure_in_its_steps_line(tmp_path):
    rc, progress, fe = rehearse(tmp_path, STANDIN_NO_JOB="rehearse-load")
    assert rc == 1
    phases = [line for line in progress if line.startswith("phase ")]
    assert len(phases) == 4
    for phase, line in zip("ABCD", phases):
        assert re.fullmatch(f"phase {phase}: cpu-job: job rehearse-load-[0-9]+ ended before its command did "
                            r"\(srun exit status 1\): srun: error: Unable to allocate resources: Requested node "
                            r"configuration is not available \(exit 125\)", line), line
    assert progress[-1] == "FAILED: " + "; ".join(phases) and fe.requests == 0


def test_rehearse_sh_cancels_the_job_of_a_step_out_of_time(tmp_path):
    rc, progress, fe = rehearse(tmp_path, STANDIN_QUEUE="30", LOAD_WAIT="2")
    assert rc == 1
    assert progress[-2:] == ["pair stopped: stop.sh exit 0", "FAILED at phase A: out of time (2 s)"]
    srun = calls(tmp_path, "srun")
    assert len(srun) == 1 and "--time=1" in srun[0]
    name = [o for o in srun[0] if o.startswith("--job-name=")][0][len("--job-name="):]
    assert ["scancel", f"--name={name}"] in calls(tmp_path, "scancel")
    assert fe.requests == 0


SESSION_START = START.replace('"start.sh ENGINE=$ENGINE MAX_NEW_TOKENS=$MAX_NEW_TOKENS PACKET_TOKENS=$PACKET_TOKENS"',
                              '"start.sh ENGINE=$ENGINE MODEL=$MODEL TOKENIZER=$TOKENIZER ENGINE_AT=$ENGINE_AT '
                              'MAX_NEW_TOKENS=$MAX_NEW_TOKENS PACKET_TOKENS=$PACKET_TOKENS TL=$TL FE_EXTRA=$FE_EXTRA '
                              'CO_EXTRA=$CO_EXTRA EXTRA=${EXTRA-unset}"')
SESSION_ILSTACK = NOTE + textwrap.dedent("""\
    # ilstack: keygen and anchor answer; verify opens one response packet and one empty slot
    cmd = sys.argv[1]
    if cmd == "keygen":
        print("mac.key written")
    if cmd == "anchor":
        print("anchor: bucket 5000 at ...")
    if cmd == "verify":
        print("anchored period: ...")
        print("range: buckets 5000..9000, 4 of them with a certificate of the stream")
        print("challenge 1: bucket 5000 slot 3: packet Id(dir=65535, bucket=5000, slot=3) -> Id(dir=0, bucket=4990, "
              "slot=1): VERIFIED; 6 bits")
        print("challenge 2: bucket 5001 slot 0: empty: VERIFIED; 0.02 bits")
        print("2/2 verified")
    """)
SESSION_SUBMIT = NOTE + textwrap.dedent("""\
    # submit.sh: the engine's job, its node from IL_GPU_NODE
    with open(os.environ["STANDIN_LOG"], "a") as f:
        f.write(json.dumps({"submit.sh": os.environ.get("IL_GPU_NODE")}) + "\\n")
    print("4343")
    """)
SESSION_EXPORT = NOTE + textwrap.dedent("""\
    # export-challenged.py: one entry, listed
    os.makedirs(sys.argv[3], exist_ok=True)
    with open(os.path.join(sys.argv[3], "entries.txt"), "w") as f:
        f.write(os.path.join(sys.argv[3], "c1-b5000-s3.json") + "\\n")
    print("export-challenged: 1 of 1 challenged response packets exported, 1 entries, in 0.1 s")
    """)
SESSION_UCHECK = NOTE + textwrap.dedent("""\
    # zkp-positions.py: the dry run's submit line, and the driver it was given
    print("submit: submit.sh zkp-positions.sbatch ZKP_DRIVER=" + os.environ.get("ZKP_DRIVER", "none"))
    """)


def session(tmp_path, anchor_log="anchors.log", **extra):
    """session.sh's run part (SESSION_STEM set), with stand-ins for submit.sh, start.sh, stop.sh, Slurm, ilstack,
    export-challenged.py and zkp-positions.py, a stand-in frontend at 127.0.0.1:8000 and a port taking connections
    for the engine's; the progress lines, the stand-ins' calls and the stand-in frontend."""
    try:
        fe = Frontend(8000)
    except OSError:
        pytest.skip("127.0.0.1:8000 is taken")
    fe.delay = 0.3
    port = socket.socket()
    port.bind(("127.0.0.1", 0))
    port.listen(8)
    try:
        env = standins(tmp_path, squeue=SQUEUE, ilstack=SESSION_ILSTACK, srun=CPU_SRUN, scancel=NOTE,
                       python=f"import os, sys\nos.execv({sys.executable!r}, [{sys.executable!r}] + sys.argv[1:])\n")
        stack = tmp_path / "stack"
        (stack / "deploy" / "verinf").mkdir(parents=True)
        for name in ("dirs.sh", "site.sh", "tap.sh", "load.py", "cpu-job.sh"):
            (stack / "deploy" / name).symlink_to(os.path.join(DEPLOY, name))
        (stack / "deploy" / "start.sh").write_text(SESSION_START)
        (stack / "deploy" / "stop.sh").write_text(STOP)
        for path, body in (("submit.sh", SESSION_SUBMIT), ("export-challenged.py", SESSION_EXPORT),
                           ("verinf/zkp-positions.py", SESSION_UCHECK)):
            (stack / "deploy" / path).write_text(f"#!{sys.executable}\n" + body)
            (stack / "deploy" / path).chmod(0o755)
        (tmp_path / "env" / "bin").mkdir(parents=True)
        (tmp_path / "env" / "bin" / "activate").write_text("")
        (tmp_path / "keys").mkdir()
        (tmp_path / "keys" / "api.key").write_text("apikey\n")
        session_list(tmp_path / "list.jsonl")
        stem = tmp_path / "run" / "session-test"
        env.update(IL_STACK=str(stack), IL_ENV=str(tmp_path / "env"), TAP_CLIENT_NODE="127.0.0.1",
                   IL_CPU_PARTITION="cpu", ANCHOR_LOG=str(tmp_path / anchor_log), SESSION_STEM=str(stem),
                   STANDIN_RUNNING=str(tmp_path / "running"), LIST=str(tmp_path / "list.jsonl"), MODEL="/m/model",
                   ENG_NODE="127.0.0.1", ENGINE_PORT=str(port.getsockname()[1]), WARM_SESSIONS="1", WARM_SECONDS="1",
                   SESSIONS="2", LOAD_SECONDS="1", VERIFY_N="2", EXTRA="--for-all", **extra)
        if (stack / "deploy" / "submit.sh").exists():
            env["PATH"] = f"{stack / 'deploy'}{os.pathsep}{env['PATH']}"
        with open(f"{stem}.log", "w") as log:
            done = subprocess.run(["bash", os.path.join(DEPLOY, "session.sh")], env=env, stdout=log,
                                  stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=120)
        progress = [line.split(" ", 1)[1] for line in open(f"{stem}.progress").read().splitlines()]
        assert KEY.hex() not in open(f"{stem}.log").read() + "\n".join(progress)        # the MAC key: never said
        return done.returncode, progress, fe
    finally:
        fe.close()
        port.close()


def test_session_sh_runs_the_steps_in_order(tmp_path):
    """session.sh: the key, the engine (vllm's settings by default) up once its port takes a connection, the pair
    with the engine remote and the timeouts raised, the first anchor before any request, the warm-up, the second
    anchor, the load from where the warm-up stopped, the third anchor, the engine cancelled, verify into its file, the pair stopped, then the export from
    the stopped frontend's log and the format check, each in a CPU job of its own."""
    rc, progress, fe = session(tmp_path)
    assert rc == 0, progress
    port = [line for line in progress if line.startswith("engine up: ")][0].split()[3]
    assert progress[1].startswith(f"settings: ENGINE vllm on 127.0.0.1 at 127.0.0.1:{port.split(':')[1]} (4 GPUs, "
                                  "32 cores, 512G, ") and ", GPU_MEM vllm, ENGINE_ARGS max_model_len=8192 " in progress[1]
    heads = [line.split(":")[0] for line in progress[2:]]
    assert heads == ["keys", "mac key", "engine", "engine up", "pair", "pair up", "health start", "first anchor",
                     "warm-up", "health after-warm-up", "second anchor", "load", "third anchor", "health after-load", "engine",
                     "verify", "verify", "health after-verify", "pair stopped", "export", "format check", "done"]
    by = dict(zip(heads, progress[2:]))
    assert progress[4] == f"engine: job 4343 submitted (vllm), output {tmp_path}/run/eng-4343.out (not read while it runs)"
    assert by["warm-up"].startswith("warm-up: phase warm: ") and by["load"].startswith("load: phase load: ")
    start = re.search(r"; list next --start (\d+) ", by["warm-up"]).group(1)
    assert f"from --start {start}: " in by["load"]
    assert progress[-7:-5] == ["verify: verify: 2/2 verified", "verify: range: buckets 5000..9000, 4 of them with a "
                               "certificate of the stream; 1 challenges opened a packet; " + progress[-6].split("; ")[-1]]
    assert progress[-3:] == ["export: export-challenged: 1 of 1 challenged response packets exported, 1 entries, in 0.1 s",
                             "format check: submit: submit.sh zkp-positions.sbatch ZKP_DRIVER=maverick",
                             f"done: entries in {tmp_path}/run/session-test.entries"]
    tl = re.search(r"pair TL (\d+) min", progress[1]).group(1)
    assert (tmp_path / "calls.sh").read_text() == (
        f"start.sh ENGINE=remote MODEL=/m/model TOKENIZER=/m/model ENGINE_AT=127.0.0.1:{port.split(':')[1]} "
        f"MAX_NEW_TOKENS=1077 PACKET_TOKENS=359 TL={tl} "
        "FE_EXTRA=--timeout 600 CO_EXTRA=--engine-timeout 600 EXTRA=unset\nstop.sh\n")
    seen = calls(tmp_path)
    sub = next(c for c in seen if isinstance(c, list) and c[0] == "submit.sh")
    assert sub[1:3] == ["eng.sbatch", "--parsable"] and sub[5:] == [
        "--gpus=4", "-c", "32", "--mem=512G", "--export=ALL,ENGINE=vllm,MODEL=/m/model,TP=4,GPU_MEM=vllm,ENGINE_ARGS="
        "max_model_len=8192 language_model_only=true max_num_seqs=512 max_num_batched_tokens=8192,EXTRA="]
    assert {"submit.sh": "127.0.0.1"} in seen
    assert [c[1:4] for c in calls(tmp_path, "ilstack")] == [
        ["keygen", "--only", "api.key"], ["keygen", "--mac-key", KEY.hex()]] + [
        ["anchor", "--frontend", "http://127.0.0.1:8000"]] * 3 + [["verify", "--frontend", "http://127.0.0.1:8000"]]
    mem = [c for c in calls(tmp_path, "srun") if "--overlap" in c]       # the frontend's memory, inside its job
    assert len(mem) == len([p for p in progress if p.startswith("health ")]) and all(
        c[1].startswith("--jobid=") and c[2:7] == ["--overlap", "-N", "1", "-n", "1"] for c in mem)
    assert all("; frontend memory: " in p for p in progress if p.startswith("health "))
    jobs = [[o for o in c if o.startswith("--job-name=")][0].split("=")[1].rsplit("-", 1)[0]
            for c in calls(tmp_path, "srun") if "--overlap" not in c]
    assert jobs == ["session-load", "session-load", "session-verify", "session-export", "session-ucheck"]
    order = [c[0] if c[0] != "srun" else c[0] + " " + jobs.pop(0) for c in seen if isinstance(c, list)
             and (c[0] in ("srun", "export-challenged.py") or c == ["scancel", "4343"]) and "--overlap" not in c]
    assert order == ["srun session-load", "srun session-load", "scancel", "srun session-verify", "srun session-export",
                     "export-challenged.py", "srun session-ucheck"]                  # the engine's job: after the load
    assert (tmp_path / "calls.sh").read_text().endswith("stop.sh\n")
    export = calls(tmp_path, "export-challenged.py")[0]
    assert export[1:] == [f"{tmp_path}/run/session-test.verify.txt", f"{tmp_path}/run/prover-log-101",
                          f"{tmp_path}/run/session-test.entries"]
    assert calls(tmp_path, "zkp-positions.py")[0][1:] == ["--dry-run", f"{tmp_path}/run/session-test.ucheck",
                                                          f"{tmp_path}/run/session-test.entries/c1-b5000-s3.json"]
    assert "challenge 1: bucket 5000 slot 3: packet " in (tmp_path / "run" / "session-test.verify.txt").read_text()
    recs = [json.loads(line) for line in (tmp_path / "run" / "session-test.jsonl").read_text().splitlines()]
    assert {r["phase"] for r in recs} == {"warm", "load"} and len(recs) == fe.requests
    assert all(isinstance(p, list) for p in fe.prompts)                    # token ids, to /v1/completions
    health = [json.loads(line)["health"] for line in (tmp_path / "run" / "session-test.health.jsonl").read_text().splitlines()]
    assert health == ["start", "after-warm-up", "after-load", "after-verify"]


def test_session_sh_with_the_mock_engine_and_without_the_export(tmp_path):
    """ENGINE=mock: the engine's job on CPU, with the mock's tokenizer and pace (and MOCK_SPREAD's answers of one to
    three packets); EXPORT=0 leaves the pair running after verify, with no export and no check."""
    rc, progress, fe = session(tmp_path, ENGINE="mock", MOCK_DELAY="7", MOCK_SPREAD="1", EXPORT="0")
    assert rc == 0, progress
    sub = next(c for c in calls(tmp_path) if isinstance(c, list) and c[0] == "submit.sh")
    assert sub[5:] == ["--gpus=0", "-c", "4", "--mem=8G", "--export=ALL,ENGINE=mock,MODEL=/m/model,TP=1,GPU_MEM=vllm,"
                       "ENGINE_ARGS=,EXTRA=--mock-tokenizer /m/model --mock-delay 7 --mock-spread"]
    assert ", mock delay 7 s a packet, answers of 1-3 packets; " in progress[1]
    assert progress[-1] == "done: the pair left running (EXPORT=0)"
    assert (tmp_path / "calls.sh").read_text().count("stop.sh") == 0 and not calls(tmp_path, "export-challenged.py")


def test_session_sh_refuses_a_load_past_the_boards_lifetime(tmp_path):
    """An anchor log named after the image's PASS time: a load that would end past BOARD_MINUTES after it is
    refused before anything is submitted."""
    rc, progress, fe = session(tmp_path, anchor_log="board-20000101T0000Z.jsonl")
    assert rc == 1
    assert progress[-1].startswith("FAILED at settings: the third anchor would come ")
    assert "min past the board's 230 min after its PASS time" in progress[-1]
    assert not [c for c in calls(tmp_path) if isinstance(c, list) and c[0] in ("submit.sh", "ilstack")]
    assert fe.requests == 0


def test_rehearse_sh_refuses_settings_that_do_not_fit(tmp_path):
    env = standins(tmp_path)
    (tmp_path / "env" / "bin").mkdir(parents=True)
    (tmp_path / "env" / "bin" / "activate").write_text("")
    stem = tmp_path / "run" / "rehearse-test"
    env.update(IL_ENV=str(tmp_path / "env"), ANCHOR_LOG=str(tmp_path / "anchors.log"), REHEARSE_STEM=str(stem), TL="5")
    with open(f"{stem}.log", "w") as log:
        done = subprocess.run(["bash", os.path.join(DEPLOY, "rehearse.sh")], env=env, stdout=log,
                              stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=60)
    assert done.returncode == 1
    last = (tmp_path / "run" / "rehearse-test.progress").read_text().splitlines()[-1].split(" ", 1)[1]
    assert last.startswith("FAILED at settings: WAIT + 2 * ANCHOR_WAIT") and last.endswith("(5 min)")
    assert calls(tmp_path) == []


# --- exchange.sh -------------------------------------------------------------------------------------------------

EXCHANGE_ILSTACK = NOTE + textwrap.dedent("""\
    # ilstack: keygen and anchor answer; verify ends as STANDIN_VERIFY says: pass or fail, or waits for a minute
    import time
    cmd = sys.argv[1]
    if cmd == "keygen":
        print("mac.key written")
    if cmd == "anchor":
        print("anchor: bucket 5000 at ...")
    if cmd == "verify":
        how = os.environ["STANDIN_VERIFY"]
        print("positions: the 1 named with --position, not drawn", flush=True)
        if how == "wait":
            time.sleep(60)
        print("challenge 1: bucket 5000 slot 3: packet ...: VERIFIED; proof " + ("ACCEPTED" if how == "pass" else "REJECTED"))
        print("1/1 verified; 1 of 1 packets proven" if how == "pass" else "0/1 verified; 0 of 1 packets proven")
        sys.exit(0 if how == "pass" else 1)
    """)
EXCHANGE_CURL = NOTE + textwrap.dedent("""\
    # curl: the frontend's answer, and its exchange line in the frontend's log; the request's body kept in curl.body
    a = sys.argv[1:]
    with open(a[a.index("--data-binary") + 1][1:]) as f, open(os.path.join(os.environ["IL_RUN"], "curl.body"), "w") as g:
        g.write(f.read())
    with open(a[a.index("-o") + 1], "w") as f:
        json.dump({"choices": [{"text": " Hello", "finish_reason": "stop"}], "usage": {"completion_tokens": 2}}, f)
    with open(os.path.join(os.environ["IL_RUN"], "fe-101.out"), "a") as f:
        f.write("frontend: exchange under pair 0: request at 4990:1 (inbound), response at 5000:3 5001:0 (outbound)\\n")
    print("HTTP 200 after 0.5 s")
    """)
EXCHANGE_SUBMIT = NOTE + textwrap.dedent("""\
    # submit.sh eng.sbatch: the engine's job, its line with the sampling settings in its output at once
    with open(os.path.join(os.environ["IL_RUN"], "eng-4243.out"), "w") as f:
        f.write("engine: model m, temperature 0.0 top_p 1.0 seed 0\\n")
    print("4243")
    """)
EXCHANGE_START = """\
# start.sh: the pair's jobs; compute's start line in its output at once
echo "101 102" > "$IL_RUN/pair.jobs"
: > "$IL_RUN/fe-101.out"
echo "compute: remote engine at gpu-0:8100 (sampling is set there), interlock at ..." > "$IL_RUN/co-102.out"
echo "frontend job 101 on $TAP_CLIENT_NODE, compute job 102 on $TAP_SERVER_NODE; waiting for http://..."
echo "frontend up after ~1 s; clock: {}"
"""


def exchange(tmp_path, stop_in_verify=False, standin=(), start=EXCHANGE_START, **extra):
    """exchange.sh's run part (as its detached half: EXCHANGE_STEM set, the output into its log), with stand-ins for
    start.sh, stop.sh, submit.sh, Slurm, curl and ilstack: its exit status and its progress lines. stop_in_verify:
    a TERM to it once verify runs; standin: stand-ins in place of these (name: body); start: start.sh's."""
    env = standins(tmp_path, **{**dict(squeue=NOTE, sacct=SACCT, scancel=OK, srun=CPU_SRUN, ilstack=EXCHANGE_ILSTACK,
                                       curl=EXCHANGE_CURL, python=f"import os, sys\nos.execv({sys.executable!r}, "
                                                                  f"[{sys.executable!r}] + sys.argv[1:])\n"),
                                **dict(standin)})
    stack = tmp_path / "stack"
    (stack / "deploy").mkdir(parents=True)
    for name in ("dirs.sh", "site.sh", "tap.sh", "cpu-job.sh"):
        (stack / "deploy" / name).symlink_to(os.path.join(DEPLOY, name))
    (stack / "deploy" / "start.sh").write_text(start)
    (stack / "deploy" / "stop.sh").write_text(STOP)
    (stack / "deploy" / "submit.sh").write_text(f"#!{sys.executable}\n" + EXCHANGE_SUBMIT)
    (stack / "deploy" / "submit.sh").chmod(0o755)
    (tmp_path / "env" / "bin").mkdir(parents=True)
    (tmp_path / "env" / "bin" / "activate").write_text("")
    (tmp_path / "keys").mkdir()
    (tmp_path / "keys" / "api.key").write_text("apikey\n")
    stem = tmp_path / "run" / "exchange-test"
    env.update(IL_STACK=str(stack), IL_ENV=str(tmp_path / "env"), ANCHOR_LOG=str(tmp_path / "anchors.log"),
               EXCHANGE_STEM=str(stem), IL_CPU_PARTITION="cpu", **extra)
    with open(f"{stem}.log", "w") as log:
        run = subprocess.Popen(["bash", os.path.join(DEPLOY, "exchange.sh")], env=env, stdout=log,
                               stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        try:
            if stop_in_verify:
                end = time.monotonic() + 60
                while ["verify"] != [c[1] for c in calls(tmp_path, "ilstack")][3:] and time.monotonic() < end:
                    time.sleep(0.2)
                run.send_signal(signal.SIGTERM)
            rc = run.wait(timeout=120)
        finally:
            run.kill()
    progress = [line.split(" ", 1)[1] for line in open(f"{stem}.progress").read().splitlines()]
    said = open(f"{stem}.log").read() + "\n".join(progress)
    assert KEY.hex() not in said and "apikey" not in said                              # the keys: never said
    return rc, progress


def cpu_jobs(tmp_path):
    """The CPU jobs cpu-job.sh asked srun for: (name less its pid, cores, memory, time limit, partition, command)."""
    jobs = []
    for c in calls(tmp_path, "srun"):
        opts = dict(o.partition("=")[::2] for o in c[1:c.index("/bin/sh")])
        jobs.append((opts["--job-name"].rsplit("-", 1)[0], opts["--cpus-per-task"], opts["--mem"], opts["--time"],
                     opts["--partition"], c[c.index("/bin/sh") + 4:]))
    return jobs


@pytest.mark.parametrize("how, status, last", [
    ("pass", 0, "done: 1/1 verified; 1 of 1 packets proven"),
    ("fail", 1, "FAILED at verify: verify exit 1: 0/1 verified; 0 of 1 packets proven"),
])
def test_exchange_sh_ends_as_verify_ends(tmp_path, how, status, last):
    """verify's end is the run's last progress line, and its exit status that of the run; verify runs in a CPU job
    of its own (cpu-job.sh), its time limit VERIFY_WAIT in whole minutes; keygen, the anchors and the request where
    exchange.sh runs."""
    rc, progress = exchange(tmp_path, STANDIN_VERIFY=how)
    assert rc == status, progress
    assert [line for line in progress[:-2] if line.startswith(f"verify (exit {status}): ")]
    assert progress[-2:] == ["pair stopped: stop.sh exit 0", last]
    assert [c[1] for c in calls(tmp_path, "ilstack")] == ["keygen", "anchor", "anchor", "verify"]
    assert (tmp_path / "calls.sh").read_text() == "stop.sh\n"
    (job,) = cpu_jobs(tmp_path)
    assert job[:5] == ("exchange-test-verify", "2", "8G", "90", "cpu")              # VERIFY_WAIT 5400 s
    assert job[5][:4] == ["env", "PYTHONUNBUFFERED=1", "ilstack", "verify"] and "--position" in job[5]
    zkp = job[5][job[5].index("--zkp-verify") + 1]
    assert zkp == str(tmp_path / "stack" / "deploy" / "verinf" / "zkp-verify-job.sh")    # each check a job of its own


@pytest.mark.parametrize("given, sbatch, export, model_hash, api, body", [
    ({}, ["--gpus=1"], "TP=1,GPU_MEM=0.3,ENGINE_ARGS=", "llama-2-7b-hf", "/v1/completions", {"prompt": "Hi\nAnswer:"}),
    ({"TP": "8", "ENG_CORES": "32", "ENG_MEM": "512G", "GPU_MEM": "0.9", "MODEL_HASH": "other",
      "ENGINE_ARGS": "max_model_len=8192 language_model_only=true", "ENDPOINT": "chat", "PROMPT": "Hi"},
     ["--gpus=8", "-c", "32", "--mem=512G"], "TP=8,GPU_MEM=0.9,ENGINE_ARGS=max_model_len=8192 language_model_only=true",
     "other", "/v1/chat/completions", {"messages": [{"role": "user", "content": "Hi"}]}),
])
def test_exchange_sh_passes_the_engine_jobs_and_the_requests_settings(tmp_path, given, sbatch, export, model_hash,
                                                                      api, body):
    """The engine job's GPUs (TP's by default), cores and memory go to sbatch (not given: eng.sbatch's own), TP,
    GPU_MEM and ENGINE_ARGS into its environment; MODEL_HASH to verify; ENDPOINT chat sends the prompt as one user
    message to the chat API."""
    rc, progress = exchange(tmp_path, STANDIN_VERIFY="pass", **given)
    assert rc == 0, progress
    model = os.path.join(os.environ["HOME"], "models", "Llama-2-7b-hf")                # site.sh's IL_MODEL
    assert calls(tmp_path, "submit.sh") == [["submit.sh", "eng.sbatch", "--parsable", "-t", "10", *sbatch,
                                             f"--export=ALL,ENGINE=vllm,MODEL={model},{export}"]]
    (job,) = cpu_jobs(tmp_path)
    assert job[5][job[5].index("--model-hash") + 1] == model_hash
    (curl,) = calls(tmp_path, "curl")
    assert curl[-1] == "http://net-client:8000" + api
    assert json.loads((tmp_path / "run" / "curl.body").read_text()) == body


@pytest.mark.parametrize("given, said", [
    ({}, "; engine job: ENGINE vllm, ENG_NODE site.sh IL_GPU_NODE (ENGINE_AT ), TP 1, GPU_MEM 0.3, ENG_GPUS 1, "
         "ENG_CORES eng.sbatch default, ENG_MEM eng.sbatch default, ENGINE_ARGS ;"),
    ({"TP": "4", "ENG_GPUS": "8", "GPU_MEM": "1", "ENGINE_ARGS": "a=1 b=x"},
     "; engine job: ENGINE vllm, ENG_NODE site.sh IL_GPU_NODE (ENGINE_AT ), TP 4, GPU_MEM 1, ENG_GPUS 8, "
     "ENG_CORES eng.sbatch default, ENG_MEM eng.sbatch default, ENGINE_ARGS a=1 b=x;"),
    ({"ENGINE": "llamacpp", "IL_LLAMACPP_TOKENIZER": "/tok", "IL_LLAMACPP_NODE": "gpu-7", "IL_LLAMACPP_GPUS": "4",
      "IL_LLAMACPP_CORES": "16", "IL_LLAMACPP_MEM": "96G", "ENGINE_AT": "gpu-0:8100"},
     "; engine job: ENGINE llamacpp, ENG_NODE gpu-7 (ENGINE_AT gpu-7:8100), TP 1, GPU_MEM 0.3, ENG_GPUS 4, "
     "ENG_CORES 16, ENG_MEM 96G, ENGINE_ARGS ;"),
    ({"ENGINE": "llamacpp", "IL_LLAMACPP_TOKENIZER": "/tok", "IL_LLAMACPP_NODE": "gpu-7", "IL_LLAMACPP_GPUS": "4",
      "ENG_NODE": "gpu-8", "ENG_GPUS": "2", "ENG_CORES": "12", "ENGINE_AT": "gpu-0"},
     "; engine job: ENGINE llamacpp, ENG_NODE gpu-8 (ENGINE_AT gpu-8:8100), TP 1, GPU_MEM 0.3, ENG_GPUS 2, "
     "ENG_CORES 12, ENG_MEM eng.sbatch default, ENGINE_ARGS ;"),
    ({"ENG_NODE": "gpu-9", "ENGINE_AT": "gpu-0:8200"}, "; engine job: ENGINE vllm, ENG_NODE gpu-9 (ENGINE_AT gpu-9:8200), "
                                                       "TP 1,"),
    ({"ENGINE": "mock"}, "FAILED at settings: ENGINE=mock: the engine job's engine, vllm or llamacpp, please"),
    ({"ENGINE": "llamacpp"}, "FAILED at settings: ENGINE=llamacpp: neither MODEL nor the site's IL_LLAMACPP_TOKENIZER "
                             "names the tokenizer files"),
    ({"ENG_NODE": "gpu-1,gpu-2"}, "FAILED at settings: ENG_NODE=gpu-1,gpu-2: a node's name, please"),
    ({"ENGINE": "llamacpp", "IL_LLAMACPP_TOKENIZER": "/tok", "IL_LLAMACPP_GPUS": "4", "ENG_GPUS": "0", "TP": "2"},
     "; engine job: ENGINE llamacpp, ENG_NODE site.sh IL_GPU_NODE (ENGINE_AT ), TP 2, GPU_MEM 0.3, ENG_GPUS 0, "
     "ENG_CORES eng.sbatch default, ENG_MEM eng.sbatch default, ENGINE_ARGS ;"),
    ({"ENG_GPUS": "0"}, "FAILED at settings: ENG_GPUS=0: fewer GPUs than the engine's tensor-parallel size TP (1)"),
    ({"ENG_GPUS": "01"}, "FAILED at settings: ENG_GPUS=01: a whole number, please (0: no GPU)"),
    ({"ENG_GPUS": "x"}, "FAILED at settings: ENG_GPUS=x: a whole number, please (0: no GPU)"),
    ({"TP": "8", "ENG_GPUS": "4"}, "FAILED at settings: ENG_GPUS=4: fewer GPUs than the engine's tensor-parallel size "
                                   "TP (8)"),
    ({"GPU_MEM": "30"}, "FAILED at settings: GPU_MEM=30: a share above 0, at most 1, please (e.g. 0.9)"),
    ({"GPU_MEM": "0.0"}, "FAILED at settings: GPU_MEM=0.0: a share above 0, at most 1, please (e.g. 0.9)"),
    ({"ENG_CORES": "0"}, "FAILED at settings: ENG_CORES=0: a whole number above zero, please"),
    ({"ENG_MEM": "64GB"}, "FAILED at settings: ENG_MEM=64GB: as srun's --mem, please (e.g. 8192 or 8G)"),
    ({"ENGINE_ARGS": "a=[1,2]"}, "FAILED at settings: ENGINE_ARGS=a=[1,2]: a comma would split sbatch's --export"),
    ({"ENGINE_ARGS": "a=1 max_model_len"}, "FAILED at settings: ENGINE_ARGS: max_model_len is not KEY=VALUE"),
    ({"ENDPOINT": "responses"}, "FAILED at settings: ENDPOINT=responses: completions or chat, please"),
])
def test_exchange_sh_takes_its_engine_jobs_settings(tmp_path, given, said):
    """The engine job's settings in the settings line, or a refusal; with ENGINE=llamacpp the site's IL_LLAMACPP_*
    for the job, those given over them, and ENG_WAIT 600 s; ENG_NODE moves ENGINE_AT's host there, its port kept."""
    last, settings = exchange_settings(tmp_path, **given)
    if said.startswith("FAILED"):
        assert (last, settings) == (said, [])
    else:
        assert last == "FAILED at mac key: keygen exit 1: " and len(settings) == 1, (last, settings)
        assert said in settings[0] and ", MODEL_HASH llama-2-7b-hf, ENDPOINT completions, PROMPT " in settings[0]
        llamacpp = given.get("ENGINE") == "llamacpp"
        assert settings[0].count(f"ENG_TL {14 if llamacpp else 10} min, ENG_WAIT {600 if llamacpp else 360} s,") == 1
        assert ("settings: MODEL /tok," if llamacpp else "settings: MODEL " + os.path.join(
            os.environ["HOME"], "models", "Llama-2-7b-hf") + ",") in settings[0]


def test_exchange_sh_with_the_llamacpp_engine(tmp_path):
    """ENGINE=llamacpp: the engine job submitted with ENGINE=llamacpp and the tokenizer files as MODEL, the site's
    GPUs, cores, memory and node; compute (start.sh: ENGINE=remote) with the same MODEL, reaching the engine at that
    node; ENG_TL from ENG_WAIT's 600 s."""
    start = EXCHANGE_START + 'echo "$ENGINE $ENGINE_AT $MODEL $TOKENIZER" > "$IL_RUN/start.env"\n'
    rc, progress = exchange(tmp_path, start=start, STANDIN_VERIFY="pass", ENGINE="llamacpp", IL_LLAMACPP_TOKENIZER="/tok",
                            IL_LLAMACPP_NODE="gpu-7", IL_LLAMACPP_GPUS="4", IL_LLAMACPP_CORES="16", IL_LLAMACPP_MEM="96G",
                            ENGINE_AT="gpu-0:8100")
    assert rc == 0, progress
    assert calls(tmp_path, "submit.sh") == [["submit.sh", "eng.sbatch", "--parsable", "-t", "14", "--gpus=4", "-c", "16",
                                             "--mem=96G", "-w", "gpu-7",
                                             "--export=ALL,ENGINE=llamacpp,MODEL=/tok,TP=1,GPU_MEM=0.3,ENGINE_ARGS="]]
    assert (tmp_path / "run" / "start.env").read_text() == "remote gpu-7:8100 /tok /tok\n"


def test_exchange_sh_says_why_verify_did_not_run(tmp_path):
    """verify's job not given (srun failing): the run fails at verify with cpu-job.sh's last line."""
    rc, progress = exchange(tmp_path, STANDIN_VERIFY="pass", STANDIN_NO_JOB="exchange-test-verify")
    assert rc == 1
    assert re.fullmatch(r"FAILED at verify: verify exit 125: cpu-job: job exchange-test-verify-[0-9]+ ended before its "
                        r"command did \(srun exit status 1\): srun: error: Unable to allocate resources: Requested "
                        r"node configuration is not available", progress[-1]), progress
    assert [c[1] for c in calls(tmp_path, "ilstack")] == ["keygen", "anchor", "anchor"]


def test_exchange_sh_stopped_during_verify_cancels_its_job(tmp_path):
    """A TERM to the run while verify runs: its step's process group ends, cpu-job.sh with it, which cancels
    verify's job; the pair is stopped."""
    rc, progress = exchange(tmp_path, stop_in_verify=True, STANDIN_VERIFY="wait")
    assert rc == 143
    assert progress[-2:] == ["pair stopped: stop.sh exit 0", "FAILED at verify: stopped by TERM"]
    (job,) = cpu_jobs(tmp_path)
    name = [o for o in calls(tmp_path, "srun")[0] if o.startswith("--job-name=")][0][len("--job-name="):]
    assert job[0] == "exchange-test-verify" and ["scancel", f"--name={name}"] in calls(tmp_path, "scancel")
    assert f"cpu-job: stopped by TERM, job {name} cancelled" in (tmp_path / "run" / "exchange-test.log").read_text()


def exchange_settings(tmp_path, **given):
    """exchange.sh's run part with the settings given and none else of its own, up to its first step (keygen, which
    fails at once here): its last progress line and its settings line in the log, if it got that far."""
    env = standins(tmp_path, squeue=NOTE, ilstack=NOTE + "sys.exit(1)\n")
    env = {k: v for k, v in env.items() if not k.startswith("ZKP_")
           and k not in ("PACKET", "VERIFY_WAIT", "COMPUTE_WAIT", "ENG_WAIT", "REQ_TIMEOUT", "ENG_TL", "ANCHOR_WAIT",
                         "REQUESTS", "VERIFY_N", "VERIFY_CORES", "VERIFY_MEM", "LOAD_CORES", "LOAD_MEM")}
    (tmp_path / "env" / "bin").mkdir(parents=True)
    (tmp_path / "env" / "bin" / "activate").write_text("")
    stem = tmp_path / "run" / "exchange-test"
    env.update(IL_ENV=str(tmp_path / "env"), ANCHOR_LOG=str(tmp_path / "anchors.log"), EXCHANGE_STEM=str(stem), **given)
    with open(f"{stem}.log", "w") as log:
        subprocess.run(["bash", os.path.join(DEPLOY, "exchange.sh")], env=env, stdout=log, stderr=subprocess.STDOUT,
                       stdin=subprocess.DEVNULL, timeout=60)
    last = open(f"{stem}.progress").read().splitlines()[-1].split(" ", 1)[1]
    settings = [line for line in open(f"{stem}.log").read().splitlines() if " exchange.sh: settings: " in line]
    return last, settings


@pytest.mark.parametrize("given, tl, zkp_tl, zkp_timeout, verify_wait", [
    ({"PACKET": "2"}, 137, 40, 4800, 6600),
    ({"PACKET": "1"}, 120, 40, 3600, 5400),
    ({"PACKET": "2", "ZKP_TL": "60"}, 177, 60, 7200, 9000),
    # side by side: the proofs in rounds of PROVER_WORKERS, their checks in rounds of ZKP_JOBS
    ({"PACKET": "2", "ZKP_TL": "90", "PROVER_WORKERS": "2", "ZKP_JOBS": "2"}, 132, 90, 5400, 6300),
    ({"PACKET": "2", "ZKP_TL": "90", "PROVER_WORKERS": "2"}, 147, 90, 5400, 7200),
    ({"PACKET": "2", "ZKP_TL": "45", "ZKP_VERIFY_TL": "20", "PROVER_WORKERS": "2", "ZKP_JOBS": "2"}, 120, 45, 3600, 5400),
    ({"PACKET": "2", "ZKP_TL": "45", "ZKP_VERIFY_TL": "20", "PROVER_WORKERS": "2", "ZKP_JOBS": "2", "VERIFY_WAIT": "3900"},
     120, 45, 3600, 3900),
])
def test_exchange_sh_sets_the_times_not_given_to_fit_the_others(tmp_path, given, tl, zkp_tl, zkp_timeout, verify_wait):
    last, settings = exchange_settings(tmp_path, **given)
    assert last == "FAILED at mac key: keygen exit 1: ", last                        # past the settings
    assert len(settings) == 1
    assert f", TL {tl} min, " in settings[0]
    assert f", ZKP_TL {zkp_tl} min, ZKP_TIMEOUT {zkp_timeout} s, VERIFY_WAIT {verify_wait} s, " in settings[0]


@pytest.mark.parametrize("given, refusal", [
    ({"PACKET": "2", "ZKP_TIMEOUT": "3600"}, "ZKP_TIMEOUT (3600 s) is shorter than the time limits of the 2 proof "
                                             "job(s), in rounds of PROVER_WORKERS (1) one after the other (2 x ZKP_TL, "
                                             "80 min)"),
    ({"PACKET": "2", "VERIFY_WAIT": "5400"}, "VERIFY_WAIT (5400 s) is shorter than the time limits of the 2 proof "
                                             "job(s) and then of their check jobs, in rounds of PROVER_WORKERS (1) and "
                                             "of ZKP_JOBS (1) one after the other (2 x ZKP_TL + 2 x ZKP_VERIFY_TL, 110 "
                                             "min)"),
    ({"PACKET": "2", "ZKP_TL": "90", "PROVER_WORKERS": "2", "ZKP_TIMEOUT": "5340"},
     "ZKP_TIMEOUT (5340 s) is shorter than the time limits of the 2 proof job(s), in rounds of PROVER_WORKERS (2) one "
     "after the other (1 x ZKP_TL, 90 min)"),
    ({"PACKET": "2", "ZKP_TL": "45", "ZKP_VERIFY_TL": "20", "PROVER_WORKERS": "2", "ZKP_JOBS": "2", "VERIFY_WAIT": "3840"},
     "VERIFY_WAIT (3840 s) is shorter than the time limits of the 2 proof job(s) and then of their check jobs, in rounds "
     "of PROVER_WORKERS (2) and of ZKP_JOBS (2) one after the other (1 x ZKP_TL + 1 x ZKP_VERIFY_TL, 65 min)"),
    ({"PACKET": "2", "TL": "120"}, "WAIT + 2 * ANCHOR_WAIT + COMPUTE_WAIT + ENG_WAIT + REQ_TIMEOUT + VERIFY_WAIT do "
                                   "not fit in the pair's time limit TL (120 min)"),
    ({"TL": "2h"}, "TL=2h: a whole number above zero, please"),
])
def test_exchange_sh_refuses_times_given_that_do_not_fit(tmp_path, given, refusal):
    last, settings = exchange_settings(tmp_path, **given)
    assert (last, settings) == (f"FAILED at settings: {refusal}", [])
    assert calls(tmp_path, "ilstack") == []


@pytest.mark.parametrize("given, part", [
    ({}, ", ENG_TL 10 min, "),
    ({"REQ_TIMEOUT": "400"}, ", ENG_TL 13 min, "),
    ({"VERIFY_N": "8", "REQUESTS": "4"}, ", TL 142 min, WAIT 300 s, ANCHOR_WAIT 300 s, COMPUTE_WAIT 120 s, ENG_TL 20 "
                                         "min, ENG_WAIT 360 s, REQ_TIMEOUT 200 s, REQUESTS 4, VERIFY_N 8 (the times "
                                         "for 2 proofs), ZKP_TL 40 min, ZKP_TIMEOUT 4800 s, VERIFY_WAIT 6600 s, "),
])
def test_exchange_sh_sets_eng_tl_and_the_drawn_challenges_times(tmp_path, given, part):
    """ENG_TL not set: the least that fits the engine's wait and the request (with VERIFY_N also two anchors); with
    VERIFY_N the times of two proofs and one anchor more in TL."""
    last, settings = exchange_settings(tmp_path, **given)
    assert last == "FAILED at mac key: keygen exit 1: ", last
    assert len(settings) == 1 and part in settings[0], settings


@pytest.mark.parametrize("given, refusal", [
    ({"REQUESTS": "4"}, "REQUESTS=4 without VERIFY_N: PACKET is a packet of one response"),
    ({"VERIFY_N": "8", "PACKET": "1"}, "PACKET and VERIFY_N together: verify challenges the one or the other"),
    ({"VERIFY_N": "8", "ENG_TL": "19"}, "ENG_WAIT + 2 * ANCHOR_WAIT + REQ_TIMEOUT (1160 s) do not fit in the engine's "
                                        "time limit ENG_TL (19 min)"),
    ({"ENG_TL": "9"}, "ENG_WAIT + REQ_TIMEOUT (560 s) do not fit in the engine's time limit ENG_TL (9 min)"),
    ({"VERIFY_N": "8x"}, "VERIFY_N=8x: a whole number above zero, please"),
])
def test_exchange_sh_refuses_requests_and_draws_that_do_not_go(tmp_path, given, refusal):
    last, settings = exchange_settings(tmp_path, **given)
    assert (last, settings) == (f"FAILED at settings: {refusal}", [])
    assert calls(tmp_path, "ilstack") == []


@pytest.mark.parametrize("given, said", [
    ({}, "; CPU jobs exchange-test-*: verify's 2 cores 8G, load.py's 8 cores 4G"),
    ({"VERIFY_CORES": "4", "VERIFY_MEM": "16384", "LOAD_MEM": "2G"},
     "; CPU jobs exchange-test-*: verify's 4 cores 16384, load.py's 8 cores 2G"),
    ({"VERIFY_MEM": "8GB"}, "FAILED at settings: VERIFY_MEM=8GB: as srun's --mem, please (e.g. 8192 or 8G)"),
    ({"LOAD_CORES": "0"}, "FAILED at settings: LOAD_CORES=0: a whole number above zero, please"),
])
def test_exchange_sh_takes_its_cpu_jobs_settings(tmp_path, given, said):
    """verify's and load.py's CPU jobs: their cores and memory in the settings line, or a refusal."""
    last, settings = exchange_settings(tmp_path, **given)
    if said.startswith("FAILED"):
        assert (last, settings) == (said, [])
    else:
        assert last == "FAILED at mac key: keygen exit 1: " and len(settings) == 1, (last, settings)
        assert settings[0].endswith(said), settings


@pytest.mark.parametrize("job, host, own", [("co.sbatch", "net-server", "CO_EXTRA"),
                                            ("fe.sbatch", "net-client", "FE_EXTRA")])
def test_each_node_job_takes_extra_and_then_flags_of_its_own(tmp_path, job, host, own):
    """co.sbatch and fe.sbatch take the same environment (start.sh's): EXTRA goes to both, CO_EXTRA to compute only
    and FE_EXTRA to the frontend only, after EXTRA; not set, they add nothing."""
    env = standins(tmp_path, hostname=HOSTNAME, ilstack=NOTE)
    (tmp_path / "env" / "bin").mkdir(parents=True)
    (tmp_path / "env" / "bin" / "activate").write_text("")
    env.update(IL_ENV=str(tmp_path / "env"), IL_SUBMITTED=job, STANDIN_HOST=host, SLURM_JOB_ID="9",
               EXTRA="--a 1", CO_EXTRA="--co 2", FE_EXTRA="--fe 3")
    runs = [subprocess.run(["bash", os.path.join(DEPLOY, job)], env=e, capture_output=True, text=True, timeout=30)
            for e in (env, {k: v for k, v in env.items() if k not in ("EXTRA", "CO_EXTRA", "FE_EXTRA")})]
    assert [r.returncode for r in runs] == [0, 0], [r.stderr for r in runs]
    given, plain = calls(tmp_path, "ilstack")
    assert given[1] == plain[1] == ("compute" if job == "co.sbatch" else "frontend")
    assert given == plain + ["--a", "1", {"CO_EXTRA": "--co", "FE_EXTRA": "--fe"}[own], env[own].split()[1]]
    assert plain[-2:] == ["--spin-us", "inf"]


def test_the_engine_job_takes_its_gpu_memory_share_and_engine_arguments(tmp_path):
    """eng.sbatch: GPU_MEM is --gpu-mem (default 0.3; vllm, vLLM's own share, passes through as such), each word of
    ENGINE_ARGS an --engine-arg, as given (no globbing); not set, no --engine-arg."""
    env = standins(tmp_path, ilstack=NOTE)
    (tmp_path / "env" / "bin").mkdir(parents=True)
    (tmp_path / "env" / "bin" / "activate").write_text("")
    (tmp_path / "run" / "a=1").write_text("")                                    # what a glob of a=* would find
    env.update(IL_ENV=str(tmp_path / "env"), IL_SUBMITTED="eng.sbatch", SLURM_JOB_ID="9",
               ENGINE_LISTEN="127.0.0.1:8100", ENGINE="vllm", MODEL="m")
    given = dict(env, TP="8", GPU_MEM="0.9", ENGINE_ARGS=" max_model_len=8192  language_model_only=true a=* ")
    own = dict(env, GPU_MEM="vllm")
    runs = [subprocess.run(["bash", os.path.join(DEPLOY, "eng.sbatch")], env=e, capture_output=True, text=True,
                           timeout=30) for e in (env, given, own)]
    assert [r.returncode for r in runs] == [0, 0, 0], [r.stderr for r in runs]
    plain, flags, vllm_own = calls(tmp_path, "ilstack")
    head = ["ilstack", "engine", "--keys", str(tmp_path / "keys"), "--listen", "127.0.0.1:8100", "--engine", "vllm",
            "--model", "m", "--tensor-parallel"]
    tail = ["--max-new-tokens", "256", "--packet-tokens", "0"]
    assert plain == head + ["1", "--gpu-mem", "0.3"] + tail
    assert flags == head + ["8", "--gpu-mem", "0.9", "--engine-arg=max_model_len=8192",
                            "--engine-arg=language_model_only=true", "--engine-arg=a=*"] + tail
    assert vllm_own == head + ["1", "--gpu-mem", "vllm"] + tail


EXCHANGE_DRAWN = NOTE + textwrap.dedent("""\
    # ilstack: keygen and anchor answer; verify -n draws four positions, two of them packets, with three proof jobs:
    # 7001 and 7002 with their work directories in ZKP_WORK, 7003 with its log there only; the frontend's log names
    # another job, 7008, which is not to be read; its check jobs are in the queue from its start (see squeue)
    cmd = sys.argv[1]
    if cmd == "keygen":
        print("mac.key written")
    if cmd == "anchor":
        print("anchor: bucket 5000 at ...")
    if cmd == "verify":
        open(os.path.join(os.environ["IL_RUN"], "verify-started"), "w").close()
        work = os.environ["ZKP_WORK"]
        os.makedirs(os.path.join(work, "logs"))
        for name in ("zkp-aaaa0001", "zkp-aaaa0002"):
            os.mkdir(os.path.join(work, name))
        with open(os.path.join(work, "logs", "zkp-aaaa0003.out"), "w") as f:
            f.write("U: unexplained-information bound 1.5 bits\\n")
        with open(os.path.join(os.environ["IL_RUN"], "fe-101.out"), "a") as f:
            f.write("frontend: zkp-prove: job 7008 (zkp-aaaa0008, with the packet), log /logs/zkp-aaaa0008.out\\n")
        print("challenge 1: bucket 5000 slot 0: empty: VERIFIED; 0.01 bits")
        print("challenge 2: bucket 5000 slot 3: packet 2 -> 1: VERIFIED; proof ACCEPTED")
        print("challenge 3: bucket 5001 slot 1: packet 3 -> 2: VERIFIED; proof ACCEPTED")
        print("challenge 4: bucket 5002 slot 0: empty: VERIFIED; 0.01 bits")
        print("4/4 verified; 2 of 2 packets proven")
    """)
EXCHANGE_SQUEUE = NOTE + textwrap.dedent("""\
    # squeue: the proof jobs 7001 to 7003 run until cancelled, and so does 7009, a job of the user's named as a proof
    # job but of no work directory of the run's; from verify's start, a check job of the run's (7101) runs until
    # cancelled, and verify's CPU job (7102) is in the queue; no other job is queued
    a = sys.argv[1:]
    o = a[a.index("-o") + 1]
    jobs = {"7001": "zkp-aaaa0001", "7002": "zkp-aaaa0002", "7003": "zkp-aaaa0003", "7009": "zkp-zzzz0009"}
    if os.path.exists(os.path.join(os.environ["IL_RUN"], "verify-started")):
        jobs.update({"7101": "zkp-check-test-4321", "7102": "exchange-test-verify-999"})
    cancelled = [c[1] for c in map(json.loads, open(os.environ["STANDIN_LOG"]))
                 if isinstance(c, list) and c[0] == "scancel"]
    for j, name in jobs.items():
        if j in cancelled or "-j" in a and a[a.index("-j") + 1] != j or "-n" in a and a[a.index("-n") + 1] != name:
            continue
        print({"%i": j, "%T": "RUNNING", "%T %N": "RUNNING cpu-1", "%i %j": f"{j} {name}",
               "%i %j %T %N": f"{j} {name} RUNNING cpu-3"}.get(o, f"{j} {name} RUNNING 1:00 cpu-2"))
    """)


def test_exchange_sh_challenges_positions_drawn_around_requests_at_once(tmp_path):
    """exchange.sh with VERIFY_N and REQUESTS, with stand-ins for start.sh, stop.sh, submit.sh, Slurm and ilstack and
    the requests through load.py to a stand-in frontend at 127.0.0.1:8000: an anchor before the requests and one right
    after them, then the engine cancelled and /health, verify -n challenging between the two anchors, a progress line
    for each packet challenged; the proof jobs found by name (their work directories or logs in the run's own ZKP_WORK),
    not from the frontend's log, and every one of them cancelled at the end, and only them; the requests (load.py
    once) and verify each in a CPU job of its own, the /health reading where exchange.sh runs; the check jobs found
    by name, and cancelled at the end; verify's job not listed as another's."""
    try:
        fe = Frontend(8000)
    except OSError:
        pytest.skip("127.0.0.1:8000 is taken")
    try:
        env = standins(tmp_path, squeue=EXCHANGE_SQUEUE, sacct=SACCT, scancel=OK, srun=CPU_SRUN, ilstack=EXCHANGE_DRAWN,
                       python=f"import os, sys\nos.execv({sys.executable!r}, [{sys.executable!r}] + sys.argv[1:])\n")
        stack = tmp_path / "stack"
        (stack / "deploy").mkdir(parents=True)
        for name in ("dirs.sh", "site.sh", "tap.sh", "load.py", "cpu-job.sh"):
            (stack / "deploy" / name).symlink_to(os.path.join(DEPLOY, name))
        (stack / "deploy" / "start.sh").write_text(EXCHANGE_START)
        (stack / "deploy" / "stop.sh").write_text(STOP)
        (stack / "deploy" / "submit.sh").write_text(f"#!{sys.executable}\n" + EXCHANGE_SUBMIT)
        (stack / "deploy" / "submit.sh").chmod(0o755)
        (tmp_path / "env" / "bin").mkdir(parents=True)
        (tmp_path / "env" / "bin" / "activate").write_text("")
        (tmp_path / "keys").mkdir()
        (tmp_path / "keys" / "api.key").write_text("apikey\n")
        stem = tmp_path / "run" / "exchange-test"
        env.update(IL_STACK=str(stack), IL_ENV=str(tmp_path / "env"), ANCHOR_LOG=str(tmp_path / "anchors.log"),
                   EXCHANGE_STEM=str(stem), TAP_CLIENT_NODE="127.0.0.1", VERIFY_N="4", REQUESTS="2",
                   PROMPT="Q{i}\\nA:", ZKP_WORK=str(tmp_path / "zkp-work"), IL_CPU_PARTITION="cpu")
        with open(f"{stem}.log", "w") as log:
            done = subprocess.run(["bash", os.path.join(DEPLOY, "exchange.sh")], env=env, stdout=log,
                                  stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=120)
    finally:
        fe.close()
    progress = [line.split(" ", 1)[1] for line in open(f"{stem}.progress").read().splitlines()]
    assert done.returncode == 0, progress
    assert progress[-1] == "done: 4/4 verified; 2 of 2 packets proven"
    work = tmp_path / "zkp-work" / "exchange-test"                       # the run's own: ZKP_WORK/<the run's stem>
    assert (work / "zkp-aaaa0001").is_dir()
    ilstack = calls(tmp_path, "ilstack")
    assert [c[1] for c in ilstack] == ["keygen", "anchor", "anchor", "anchor", "verify"]
    assert ilstack[-1][ilstack[-1].index("-n") + 1] == "4" and "--zkp-verify" in ilstack[-1]
    assert "--position" not in ilstack[-1]
    order = [next((i for i, line in enumerate(progress) if line.startswith(start)), None) for start in (
        "first anchor (exit 0): ", "engine up: ", "anchor before the requests (exit 0): ",
        "requests: phase requests: 2 requests, ok 2, ", "anchor after the requests (exit 0): ",
        "engine: job 4243 had ended already", "health after the requests: completions 3, ",
        f"proof 1 job: 7001 (zkp-aaaa0001), log {work}/logs/zkp-aaaa0001.out", "proof 2 job: 7002 (zkp-aaaa0002)",
        "proof 3 job: 7003 (zkp-aaaa0003)", "proof 3 U: U: unexplained-information bound 1.5 bits",
        "verify: challenge 2: bucket 5000 slot 3: packet", "verify: challenge 3: bucket 5001 slot 1: packet",
        "verify (exit 0): 4/4 verified", "proof 1: job 7001 cancelled", "proof 3: job 7003 cancelled",
        "pair stopped: ", "queued, not this run's, left alone: 7009 zkp-zzzz0009 RUNNING")]
    assert None not in order and order == sorted(order), progress
    assert not [line for line in progress if line.startswith(("verify: challenge 1:", "verify: challenge 4:",
                                                              "exchange: ")) or "7008" in line]
    assert sorted(fe.prompts) == ["Q1\nA:", "Q2\nA:"]
    assert sorted(c[1] for c in calls(tmp_path, "scancel") if not c[1].startswith("--name=")) == [
        "7001", "7002", "7003", "7101"]                                  # --name: cpu-job.sh's, for its own job
    checks = [next((i for i, line in enumerate(progress) if line == want), None) for want in (
        "verify: check 1: job 7101 (zkp-check-test-4321) running on cpu-3", "verify (exit 0): 4/4 verified; 2 of 2 "
        "packets proven", "check: job 7101 (zkp-check-test-4321) cancelled", "pair stopped: stop.sh exit 0")]
    assert None not in checks and checks == sorted(checks), progress
    assert not [line for line in progress if "7102" in line or line.startswith("queued") and "7101" in line]
    jobs = cpu_jobs(tmp_path)
    assert [j[:5] for j in jobs] == [("exchange-test-requests", "8", "4G", "4", "cpu"),           # REQ_TIMEOUT + 10 s
                                     ("exchange-test-verify", "2", "8G", "110", "cpu")]          # VERIFY_WAIT 6600 s
    assert jobs[0][5][0] == "python" and jobs[0][5][-4:] == ["once", "requests", "2", "Q{i}\\nA:"]
    assert jobs[1][5][:4] == ["env", "PYTHONUNBUFFERED=1", "ilstack", "verify"] and "-n" in jobs[1][5]
    recs = [json.loads(line) for line in open(f"{stem}.jsonl")]
    assert sorted(r["i"] for r in recs if "i" in r) == [1, 2] and [r["health"] for r in recs if "health" in r] \
        == ["after the requests"]


# --- exchange.sh with Maverick's proofs (ZKP_DRIVER maverick) ------------------------------------------------------

@pytest.mark.parametrize("given, tl, zkp_tl, zkp_timeout, verify_wait, check_tl, prover_timeout", [
    ({}, 307, 100, 10800, 16800, 180, 6000),                      # ZKP_TIMEOUT: a check job's time limit
    ({"ZKP_SELF_CHECK": "0"}, 307, 100, 10800, 16800, 180, 6000),
    ({"PACKET": "2"}, 587, 100, 12000, 33600, 180, 6000),
    ({"PACKET": "2", "PROVER_WORKERS": "2"}, 587, 100, 12000, 33600, 180, 12000),
    # ZKP_SELF_CHECK=1 (the driver's own check in the proof job): ZKP_TL 300 by default
    ({"ZKP_SELF_CHECK": "1"}, 507, 300, 18000, 28800, 180, 18000),
    ({"ZKP_SELF_CHECK": "1", "PACKET": "2"}, 987, 300, 36000, 57600, 180, 18000),
    # one at a time whatever PROVER_WORKERS: as many rounds as proofs; the frontend's wait holds the jobs whose
    # commands start together
    ({"ZKP_SELF_CHECK": "1", "PACKET": "2", "PROVER_WORKERS": "2"}, 987, 300, 36000, 57600, 180, 36000),
    ({"ZKP_SELF_CHECK": "1", "PACKET": "2", "ZKP_JOBS": "2"}, 807, 300, 36000, 46800, 180, 18000),
    ({"ZKP_TL": "240", "ZKP_VERIFY_TL": "120"}, 387, 240, 14400, 21600, 120, 14400),
    ({"ZKP_SELF_CHECK": "1", "VERIFY_N": "8"}, 992, 300, 36000, 57600, 180, 18000),
])
def test_exchange_sh_sets_maverick_times(tmp_path, given, tl, zkp_tl, zkp_timeout, verify_wait, check_tl,
                                         prover_timeout):
    """ZKP_DRIVER maverick: ZKP_TL 100 (300 with ZKP_SELF_CHECK=1) and ZKP_VERIFY_TL 180 by default (zkp-prove.py's
    and zkp-verify-job.sh's), the proof jobs one after the other, PROVER_TIMEOUT for the frontend's wait, the frontend
    keeping 2 proofs."""
    last, settings = exchange_settings(tmp_path, ZKP_DRIVER="maverick", **given)
    assert last == "FAILED at mac key: keygen exit 1: ", last
    assert len(settings) == 1
    assert f", TL {tl} min, " in settings[0]
    assert f", ZKP_TL {zkp_tl} min, ZKP_TIMEOUT {zkp_timeout} s, VERIFY_WAIT {verify_wait} s, " in settings[0]
    assert (f", ZKP_VERIFY_TL {check_tl} min, ZKP_DRIVER maverick, PROVER_TIMEOUT {prover_timeout} s, PROVER_KEEP 2;"
            in settings[0])


@pytest.mark.parametrize("given, refusal", [
    ({"ZKP_DRIVER": "gguf"}, "ZKP_DRIVER=gguf: llama7b or maverick, please"),
    ({"ZKP_DRIVER": "maverick", "PROVER_TIMEOUT": "5999"},
     "PROVER_TIMEOUT (5999 s) is shorter than the time limits of the proof jobs whose commands start together, "
     "Maverick's one after the other (1 x ZKP_TL, 100 min)"),
    ({"ZKP_DRIVER": "maverick", "ZKP_SELF_CHECK": "1", "PROVER_TIMEOUT": "17999"},
     "PROVER_TIMEOUT (17999 s) is shorter than the time limits of the proof jobs whose commands start together, "
     "Maverick's one after the other (1 x ZKP_TL, 300 min)"),
    ({"ZKP_DRIVER": "maverick", "ZKP_SELF_CHECK": "yes"}, "ZKP_SELF_CHECK=yes: 0 or 1, please"),
    ({"ZKP_SELF_CHECK": "2"}, "ZKP_SELF_CHECK=2: 0 or 1, please"),
    ({"ZKP_DRIVER": "maverick", "ZKP_SELF_CHECK": "1", "PACKET": "2", "PROVER_WORKERS": "2", "PROVER_TIMEOUT": "35999"},
     "PROVER_TIMEOUT (35999 s) is shorter than the time limits of the proof jobs whose commands start together, "
     "Maverick's one after the other (2 x ZKP_TL, 600 min)"),
    ({"ZKP_DRIVER": "maverick", "ZKP_SELF_CHECK": "1", "PACKET": "2", "PROVER_WORKERS": "2", "ZKP_TIMEOUT": "35999"},
     "ZKP_TIMEOUT (35999 s) is shorter than the time limits of the 2 proof job(s), one after the other (Maverick's, "
     "whatever PROVER_WORKERS) (2 x ZKP_TL, 600 min)"),
    ({"ZKP_DRIVER": "maverick", "ZKP_SELF_CHECK": "1", "PACKET": "2", "VERIFY_WAIT": "57599"},
     "VERIFY_WAIT (57599 s) is shorter than the time limits of the 2 proof job(s) and then of their check jobs, the "
     "proofs one after the other (Maverick's, whatever PROVER_WORKERS), the checks in rounds of ZKP_JOBS (1) one after "
     "the other (2 x ZKP_TL + 2 x ZKP_VERIFY_TL, 960 min)"),
    ({"ZKP_DRIVER": "maverick", "TL": "306"}, "WAIT + 2 * ANCHOR_WAIT + COMPUTE_WAIT + ENG_WAIT + REQ_TIMEOUT + "
                                              "VERIFY_WAIT do not fit in the pair's time limit TL (306 min)"),
    ({"PROVER_TIMEOUT": "2399", "PROVER_WORKERS": "2"},
     "PROVER_TIMEOUT (2399 s) is shorter than a proof job's time limit (ZKP_TL, 40 min)"),
    ({"PROVER_KEEP": "0"}, "PROVER_KEEP=0: a whole number above zero, please"),
])
def test_exchange_sh_refuses_proof_settings_that_do_not_fit(tmp_path, given, refusal):
    last, settings = exchange_settings(tmp_path, **given)
    assert (last, settings) == (f"FAILED at settings: {refusal}", [])
    assert calls(tmp_path, "ilstack") == []


@pytest.mark.parametrize("driver, big, verify_n", [
    ("maverick", True, False), ("maverick", True, True), ("maverick", False, True), ("llama7b", True, True),
    ("llama7b", False, False)])
def test_exchange_sh_puts_maverick_proofs_in_the_sites_place(tmp_path, driver, big, verify_n):
    """IL_MAVERICK_WORK (the site's) holds Maverick's proofs: the proof jobs' work (with VERIFY_N the run's own
    under zkp-work), the frontend's and verify's; not set, and for Llama-2-7b, the places are the home's and the
    run directory's, the frontend's wait and kept count its own (3600 s, 8)."""
    given = dict(ZKP_DRIVER=driver, **({"IL_MAVERICK_WORK": str(tmp_path / "big")} if big else {}),
                 **({"VERIFY_N": "8"} if verify_n else {}))
    last, settings = exchange_settings(tmp_path, **given)
    assert last == "FAILED at mac key: keygen exit 1: " and len(settings) == 1, (last, settings)
    place = str(tmp_path / "big") if big and driver == "maverick" else None
    work = f"{place or os.environ['HOME']}/zkp-work/exchange-test" if verify_n else ""
    run = str(tmp_path / "run")
    assert f"; ZKP_WORK {work}, PROOF_DIR {place or run}/proofs, VPROOFS {place or run}/vproofs;" in settings[0]
    if driver == "llama7b":
        assert ", ZKP_DRIVER llama7b, PROVER_TIMEOUT 3600 s, PROVER_KEEP 8 (the frontend default);" in settings[0]


def test_the_frontend_job_takes_the_provers_wait_and_kept_count(tmp_path):
    """fe.sbatch: PROVER_TIMEOUT and PROVER_KEEP become --prover-timeout and --prover-keep after the other prover
    flags; not set, neither flag (the frontend's own defaults)."""
    env = standins(tmp_path, hostname=HOSTNAME, ilstack=NOTE)
    (tmp_path / "env" / "bin").mkdir(parents=True)
    (tmp_path / "env" / "bin" / "activate").write_text("")
    env.update(IL_ENV=str(tmp_path / "env"), IL_SUBMITTED="fe.sbatch", STANDIN_HOST="net-client", SLURM_JOB_ID="9",
               PROVER_CMD="/p/zkp-prove.py", PROOF_DIR="/big/proofs", PROVER_WORKERS="1")
    env = {k: v for k, v in env.items() if k not in ("PROVER_TIMEOUT", "PROVER_KEEP", "EXTRA", "FE_EXTRA")}
    runs = [subprocess.run(["bash", os.path.join(DEPLOY, "fe.sbatch")], env=e, capture_output=True, text=True,
                           timeout=30) for e in (env, dict(env, PROVER_TIMEOUT="18000", PROVER_KEEP="2"))]
    assert [r.returncode for r in runs] == [0, 0], [r.stderr for r in runs]
    plain, given = calls(tmp_path, "ilstack")
    prover = ["--prover-cmd", "/p/zkp-prove.py", "--proof-dir", "/big/proofs", "--prover-workers", "1"]
    assert plain[-len(prover) - 2:] == prover + ["--spin-us", "inf"]
    assert given[-len(prover) - 6:] == prover + ["--prover-timeout", "18000", "--prover-keep", "2", "--spin-us", "inf"]


QUEUE = NOTE + textwrap.dedent("""\
    # squeue: the jobs of STANDIN_JOBS ({id: [name, comment]}), from verify's start also STANDIN_JOBS_LATER's, each
    # running until cancelled; -j and -n pick, -o the fields asked for
    a = sys.argv[1:]
    o = a[a.index("-o") + 1]
    jobs = json.loads(os.environ.get("STANDIN_JOBS", "{}"))
    if os.path.exists(os.path.join(os.environ["IL_RUN"], "verify-started")):
        jobs.update(json.loads(os.environ.get("STANDIN_JOBS_LATER", "{}")))
    cancelled = [c[1] for c in map(json.loads, open(os.environ["STANDIN_LOG"]))
                 if isinstance(c, list) and c[0] == "scancel"]
    fields = {"%i": "{j}", "%j": "{name}", "%k": "{comment}", "%T": "RUNNING", "%N": "cpu-1", "%M": "1:00"}
    for j, (name, comment) in jobs.items():
        if j in cancelled or "-j" in a and j not in a[a.index("-j") + 1].split(",") \\
                or "-n" in a and a[a.index("-n") + 1] != name:
            continue
        print(" ".join(fields[f].format(j=j, name=name, comment=comment) for f in o.split()))
    """)
PROOF_LOG = ("[challenge] U summed over 2 response positions\n"
             "  unexplained-information bound: U = 36.0674 bits over 1077 scored output token(s)\n"
             "[challenge] U = 10.4824 bits over 2 tokens = 5.2412 bits/token\n")
EXCHANGE_PROOF = NOTE + textwrap.dedent("""\
    # ilstack: keygen and anchor answer; verify: with --position, the frontend's line of the proof job 7005 in its log;
    # with -n, the work directories of the proof jobs 7001 and 7002 in ZKP_WORK; the proof log (7005's, or 7002's)
    # holds STANDIN_PROOF_LOG; the settings verify sees in verify.env
    cmd = sys.argv[1]
    run = os.environ["IL_RUN"]
    if cmd == "keygen":
        print("mac.key written")
    if cmd == "anchor":
        print("anchor: bucket 5000 at ...")
    if cmd == "verify":
        with open(os.path.join(run, "verify.env"), "w") as f:
            json.dump({k: os.environ.get(k) for k in ("ZKP_DRIVER", "ZKP_WORK", "ZKP_VERIFY_TL", "ZKP_VERIFY_NAME",
                                                      "IL_MAVERICK_WORK")}, f)
        if "-n" in sys.argv:
            work = os.environ["ZKP_WORK"]
            os.makedirs(os.path.join(work, "logs"))
            for name in ("zkp-aaaa0001", "zkp-aaaa0002"):
                os.mkdir(os.path.join(work, name))
            log = os.path.join(work, "logs", "zkp-aaaa0002.out")
        else:
            log = os.path.join(run, "zkp-bbbb0005.out")
            with open(os.path.join(run, "fe-101.out"), "a") as f:
                f.write("frontend: zkp-prove: job 7005 (zkp-bbbb0005, with the packet), log %s\\n" % log)
        with open(log, "w") as f:
            f.write(os.environ["STANDIN_PROOF_LOG"])
        open(os.path.join(run, "verify-started"), "w").close()
        print("challenge 1: bucket 5000 slot 3: packet 2 -> 1: VERIFIED; proof ACCEPTED")
        print("1/1 verified; 1 of 1 packets proven")
    """)


@pytest.mark.parametrize("driver, job, uline", [
    ("llama7b", ["zkp-bbbb0005", "(null)"],
     "  unexplained-information bound: U = 36.0674 bits over 1077 scored output token(s)"),
    ("maverick", ["ilstack-zkp-maverick", "zkp-bbbb0005"],
     "[challenge] U = 10.4824 bits over 2 tokens = 5.2412 bits/token"),
])
def test_exchange_sh_follows_a_packets_proof_job_of_either_driver(tmp_path, driver, job, uline):
    """PACKET: the proof job from the frontend's line in its log (the same for both drivers), its U line by the
    driver's start (a log here with both drivers' lines), the job cancelled at the end by its id."""
    rc, progress = exchange(tmp_path, standin={"squeue": QUEUE, "ilstack": EXCHANGE_PROOF}, ZKP_DRIVER=driver,
                            STANDIN_JOBS_LATER=json.dumps({"7005": job}), STANDIN_PROOF_LOG=PROOF_LOG)
    assert rc == 0, progress
    log = tmp_path / "run" / "zkp-bbbb0005.out"
    order = [next((i for i, line in enumerate(progress) if line == want), None) for want in (
        f"proof job: frontend: zkp-prove: job 7005 (zkp-bbbb0005, with the packet), log {log}", f"proof U: {uline}",
        "verify (exit 0): 1/1 verified; 1 of 1 packets proven", "proof: job 7005 cancelled",
        "pair stopped: stop.sh exit 0", "done: 1/1 verified; 1 of 1 packets proven")]
    assert None not in order and order == sorted(order), progress
    assert [c[1] for c in calls(tmp_path, "scancel")] == ["7005"]
    assert not [line for line in progress if line.startswith("queued")]


def test_exchange_sh_finds_and_cancels_this_runs_maverick_proof_jobs_only(tmp_path):
    """VERIFY_N with Maverick's proofs: the proof jobs found by their one name and their comment (a work directory
    of the run's own ZKP_WORK, on the site's IL_MAVERICK_WORK), each cancelled at the end; another run's Maverick
    job (its comment no work directory of this run's) and a job named after one of the run's work directories but
    no Maverick job are listed and left alone; the U line by Maverick's start; the frontend and verify get the
    driver, the places and the waits."""
    big = tmp_path / "big"
    mav = "ilstack-zkp-maverick"
    start = EXCHANGE_START + ('env | grep -E "^(PROVER_[A-Z]*|PROOF_DIR|ZKP_DRIVER|ZKP_WORK|IL_MAVERICK_WORK)=" '
                              '| sort > "$IL_RUN/start.env"\n')
    rc, progress = exchange(tmp_path, standin={"squeue": QUEUE, "ilstack": EXCHANGE_PROOF}, start=start,
                            ZKP_DRIVER="maverick", VERIFY_N="2", IL_MAVERICK_WORK=str(big), STANDIN_PROOF_LOG=PROOF_LOG,
                            STANDIN_JOBS=json.dumps({"7001": [mav, "zkp-aaaa0001"], "7002": [mav, "zkp-aaaa0002"],
                                                     "7009": [mav, "zkp-zzzz0009"],
                                                     "7010": ["zkp-aaaa0001", "(null)"]}),
                            STANDIN_JOBS_LATER=json.dumps({"7101": ["zkp-check-test-4321", "(null)"],
                                                           "7102": ["exchange-test-verify-999", "(null)"]}))
    assert rc == 0, progress
    work = big / "zkp-work" / "exchange-test"
    order = [next((i for i, line in enumerate(progress) if line == want), None) for want in (
        f"proof 1 job: 7001 ({mav}, comment zkp-aaaa0001), log {work}/logs/zkp-aaaa0001.out",
        f"proof 2 job: 7002 ({mav}, comment zkp-aaaa0002), log {work}/logs/zkp-aaaa0002.out",
        "proof 2 U: [challenge] U = 10.4824 bits over 2 tokens = 5.2412 bits/token",
        "verify (exit 0): 1/1 verified; 1 of 1 packets proven", "proof 1: job 7001 cancelled",
        "proof 2: job 7002 cancelled", "check: job 7101 (zkp-check-test-4321) cancelled",
        "pair stopped: stop.sh exit 0", f"queued, not this run's, left alone: 7009 {mav} RUNNING 1:00 cpu-1",
        "queued, not this run's, left alone: 7010 zkp-aaaa0001 RUNNING 1:00 cpu-1",
        "done: 1/1 verified; 1 of 1 packets proven")]
    assert None not in order and order == sorted(order), progress
    assert sorted(c[1] for c in calls(tmp_path, "scancel") if not c[1].startswith("--name=")) == [
        "7001", "7002", "7101"]
    assert not [line for line in progress if "7102" in line]
    (job,) = cpu_jobs(tmp_path)
    assert job[:5] == ("exchange-test-verify", "2", "8G", "560", "cpu")                  # VERIFY_WAIT 33600 s
    cmd = job[5]
    assert [cmd[cmd.index(o) + 1] for o in ("-n", "--proof-dir", "--zkp-timeout", "--zkp-jobs")] == [
        "2", f"{big}/vproofs", "12000", "1"]
    assert json.loads((tmp_path / "run" / "verify.env").read_text()) == {
        "ZKP_DRIVER": "maverick", "ZKP_WORK": str(work), "ZKP_VERIFY_TL": "180", "ZKP_VERIFY_NAME": "zkp-check-test",
        "IL_MAVERICK_WORK": str(big)}
    assert (tmp_path / "run" / "start.env").read_text().splitlines() == [
        f"IL_MAVERICK_WORK={big}", f"PROOF_DIR={big}/proofs", "PROVER_CMD=" + str(tmp_path / "stack" / "deploy" /
                                                                                   "verinf" / "zkp-prove.py"),
        "PROVER_KEEP=2", "PROVER_TIMEOUT=6000", "PROVER_WORKERS=1", "ZKP_DRIVER=maverick", f"ZKP_WORK={work}"]
