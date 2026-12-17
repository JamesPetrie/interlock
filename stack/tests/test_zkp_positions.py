"""deploy/verinf/zkp-positions.py with ZKP_DRIVER=maverick (Llama 4 Maverick, no proof): the positions file built from
a witness pass's numbers (maverick_report), the command's job options and refusals (--dry-run), and the job file's
Maverick branch against stand-ins for the virtualenv and the command's job part. No GPU and no VerInf."""
import importlib.util
import json
import os
import shlex
import subprocess
import sys

VERINF = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy", "verinf")
UI = dict(s_c=1 << 28, s_y=1 << 28, s_b=1 << 12, gap_max=1 << 20)      # demo_maverick_full.py's


def module():
    spec = importlib.util.spec_from_file_location("zkp_positions", os.path.join(VERINF, "zkp-positions.py"))
    zp = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(zp)
    return zp


def report(**change):
    """A three-token response after a three-token request: rows 2..4 scored; at row 3 the served token (8) is not the
    top one (1), one logit below it; row 3 has the largest gap, the most the range takes."""
    pos = dict(req=[200000, 5, 6], rsp=[7, 8, 9], positions=[2, 3, 4], top=[5, 6, 7, 1, 9, 9],
               gap_served=[0, 0, 0, 4096, 0, 0], gap_o=[0, 0, 0, 4096, 0, 0], surp=[0, 0, 10, 500, 12, 0],
               b=[0, 0, 10, 100, 12, 0], rowgap=[100, 200, 300, (1 << 20) - 1, 50, 60], sz=522, given=None)
    before = change.pop("before", None)
    pos.update(change)
    return module().maverick_report(*pos.values(), ui=UI, scale=1 << 12, times=(6.4, 218.6, 226.0, 26.8e9),
                                    before=before)


def test_the_positions_file_of_a_maverick_witness_pass():
    lines, bad = report()
    assert bad == []
    assert lines[:3] == [
        "# zkp-positions (maverick): request 3 tokens, response 3, T 6; 3 scored positions (t 2..4)",
        "# bound: the Maverick driver's s_b 4096, s_c 2^28, s_y 2^28, gap_max 2^20; logits at scale 2^12",
        "# columns: i t served top flip gap_o z_o b units bits rowgap"]
    # a line per scored position: ids only, z_o = units - b, bits = units / (s_b ln 2)
    assert [ln.split("\t") for ln in lines[3:6]] == [
        ["0", "2", "7", "7", "no", "0", "0", "10", "10", "0.0035", "300"],
        ["1", "3", "8", "1", "yes", "4096", "400", "100", "500", "0.1761", "1048575"],
        ["2", "4", "9", "9", "no", "0", "0", "12", "12", "0.0042", "50"]]
    assert lines[6:] == [
        "# summary: 3 positions, 2 top-token matches (the driver's greedy agreement), 1 flips (0 ties); "
        "sum 522 units = 0.2 bits, 0.0613 bits a token",
        "# checks: circuit Sz 522: MATCH; given Sz none; gap_o: the pass's and the logits' the same at all 3",
        "# dearest positions: t=3 500 units (flip), t=4 12 units (top token), t=2 10 units (top token)",
        "# largest gap 1048575 at t=3 (scored) = 256.00 logits; the range takes gaps up to 1048575 = 256.00 logits: "
        "100.0% of it; next 300 at t=2 (scored), 200 at t=1 (not scored); largest served gap 4096 at t=3 (1.00 logits)",
        "# time: build 6 s, witness pass 219 s (peak GPU 26.8 GB), all 226 s"]


def test_the_checks_and_the_range_of_a_maverick_witness_pass():
    # the given Sz, held and not
    assert report(given=522)[1] == [] and "given Sz 522: MATCH" in report(given=522)[0][7]
    assert report(given=523)[1] == ["given Sz 523: MISMATCH"]
    # the circuit's Sz not the sum of its terms
    assert report(sz=521)[1] == ["circuit Sz 521: MISMATCH"]
    # the pass's gap_o not the logits'
    assert report(gap_served=[0, 0, 0, 4095, 0, 0])[1] == [
        "gap_o MISMATCH at 1 position(s), first t=3 (pass 4096, logits 4095)"]
    # a gap of an unscored row past the range: said, not a failed check (the proof would fail on it)
    lines, bad = report(rowgap=[1 << 20, 200, 300, 400, 50, 60])
    assert bad == [] and lines[9].startswith(
        "# largest gap 1048576 at t=0 (not scored) = 256.00 logits; the range takes gaps up to 1048575 = 256.00 "
        "logits: 100.0% of it, OUT OF RANGE; next 400 at t=3 (scored)")


def test_a_later_packets_u_split_from_its_entrys_pass():
    """With the response tokens before the challenged packet known (its .before entry's), the file splits the sum: the
    packet's rows (t 3..4 here) and the rows before it."""
    lines, bad = report(before=1)
    assert bad == [] and lines[10:] == [
        "# the challenged packet: response tokens 1..2 (2, t 3..4): 512 units = 0.2 bits, 0.0902 bits a token; "
        "the 1 before it (its .before entry's): 10 units = 0.0 bits, 0.0035 bits a token",
        "# time: build 6 s, witness pass 219 s (peak GPU 26.8 GB), all 226 s"]
    assert report()[0][10].startswith("# time:")                               # no split without it


def run(tmp_path, call, *entries, **env_change):
    """One dry call, its own work and output directories (call-work, call-out)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IL_", "ZKP_"))}
    env.update(ZKP_WORK=str(tmp_path / (call + "-work")), **env_change)
    return subprocess.run([sys.executable, os.path.join(VERINF, "zkp-positions.py"), "--dry-run",
                           str(tmp_path / (call + "-out")), *entries], env=env, capture_output=True, text=True)


def test_the_maverick_job_options_and_refusals(tmp_path):
    entries = []
    for i in range(2):
        p = tmp_path / ("r%d.json" % i)
        p.write_text(json.dumps({"tokens_in": [200000, 5 + i], "tokens_out": [7, 8]}))
        entries.append(str(p))
    done = run(tmp_path, "mav", *entries, ZKP_DRIVER="maverick")
    assert done.returncode == 0, done.stderr
    argv = shlex.split(done.stdout.split("submit: ", 1)[1])
    assert argv[:3] == [os.path.join(os.path.dirname(VERINF), "submit.sh"), os.path.join(VERINF, "zkp-positions.sbatch"),
                        "--wait"]
    # ten minutes and ten an entry, Maverick's cores and memory, the driver for the job
    assert "--time=30" in argv and "--cpus-per-task=32" in argv and "--mem=200G" in argv
    assert argv[-1].startswith("--export=ALL,ZKP_DIR=") and argv[-1].endswith(",ZKP_APP=%s,ZKP_DRIVER=maverick" % VERINF)
    # the job's input: the ids and the driver's own s_b
    got = json.loads((tmp_path / "mav-out" / "r1.tokens.json").read_text())
    assert got == {"tokens_in": [200000, 6], "tokens_out": [7, 8], "s_b": 4096, "sz": None}
    assert os.listdir(tmp_path / "mav-work") == ["logs"]
    # ZKP_TL wins; the 7B mode as before
    assert "--time=7" in shlex.split(run(tmp_path, "tl", entries[0] + "=5", ZKP_DRIVER="maverick",
                                         ZKP_TL="7").stdout.split("submit: ", 1)[1])
    seven = run(tmp_path, "7b", entries[0])
    argv7 = shlex.split(seven.stdout.split("submit: ", 1)[1])
    assert "--time=20" in argv7 and not any(a.startswith(("--cpus", "--mem")) for a in argv7)
    assert argv7[-1].endswith(",ZKP_APP=%s" % VERINF)
    # refused before anything is written: a scale for Maverick, an unknown driver
    for change, why in (({"ZKP_DRIVER": "maverick", "ZKP_S_B": "64"}, "ZKP_S_B is refused with ZKP_DRIVER=maverick"),
                        ({"ZKP_DRIVER": "other"}, "ZKP_DRIVER=other is neither llama7b nor maverick")):
        done = run(tmp_path, "no", entries[0], **change)
        assert done.returncode == 1 and why in done.stderr
        assert not (tmp_path / "no-work").exists() and not (tmp_path / "no-out").exists()


def test_a_later_packets_before_entry_takes_no_pass(tmp_path):
    """export-challenged.py's pair (c1-b2-s3.json with the packet, c1-b2-s3.before.json the response before it): one
    job input, the packet's, with the split; a .before entry that is not the start of its partner's response, or
    without its partner, is scored on its own."""
    def entry(name, tin, tout):
        p = tmp_path / name
        p.write_text(json.dumps({"tokens_in": tin, "tokens_out": tout, "ids_out": ["00" * 8] * 2}))
        return str(p)
    whole, before = entry("c1-b2-s3.json", [200000, 5], [7, 8, 9, 10]), entry("c1-b2-s3.before.json", [200000, 5], [7, 8])
    done = run(tmp_path, "pair", whole, before, ZKP_DRIVER="maverick")
    assert done.returncode == 0, done.stderr
    assert done.stderr.splitlines()[0] == ("zkp-positions: c1-b2-s3.before: no pass of its own: its positions are the "
                                           "first 2 of c1-b2-s3's, whose file gives the U before the packet")
    assert sorted(os.listdir(tmp_path / "pair-out")) == ["c1-b2-s3.tokens.json"]
    assert json.loads((tmp_path / "pair-out" / "c1-b2-s3.tokens.json").read_text()) == {
        "tokens_in": [200000, 5], "tokens_out": [7, 8, 9, 10], "s_b": 4096, "sz": None, "before": 2}
    assert "--time=20" in shlex.split(done.stdout.split("submit: ", 1)[1])          # one entry's time
    # not its partner's start (another response), or alone: scored as given
    other = entry("c4-b5-s6.before.json", [200000, 5], [7, 9])
    entry("c4-b5-s6.json", [200000, 5], [7, 8, 9])
    for call, args in (("other", [str(tmp_path / "c4-b5-s6.json"), other]), ("alone", [before])):
        done = run(tmp_path, call, *args, ZKP_DRIVER="maverick")
        assert done.returncode == 0 and "no pass of its own" not in done.stderr
        assert all("before" not in json.loads((tmp_path / (call + "-out") / f).read_text())
                   for f in os.listdir(tmp_path / (call + "-out")))
        assert len(os.listdir(tmp_path / (call + "-out"))) == len(args)
    # the 7B mode leaves the pair as it is
    assert len(os.listdir(tmp_path / "pair-out")) == 1 and run(tmp_path, "pair7", whole, before).returncode == 0
    assert len(os.listdir(tmp_path / "pair7-out")) == 2


def test_the_job_files_maverick_branch(tmp_path):
    """zkp-positions.sbatch with ZKP_DRIVER=maverick: the command's Maverick part per entry, the driver's Ligero
    settings, node-local temporary files removed after; without the GGUF nothing runs."""
    venv, verinf, app, zkp = (tmp_path / n for n in ("venv", "verinf", "app", "zkp"))
    for d in (venv / "bin", verinf / "prover", app, zkp):
        d.mkdir(parents=True)
    (venv / "bin" / "activate").write_text("")
    (zkp / "a.tokens.json").write_text("{}")
    (zkp / "b.tokens.json").write_text("{}")
    (app / "zkp-positions.py").write_text(
        "import json, os, sys\n"
        "with open(sys.argv[3], 'w') as f:\n"
        "    json.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'tmp': os.environ.get('TMPDIR'),\n"
        "               'tmp_there': os.path.isdir(os.environ.get('TMPDIR', '')),\n"
        "               'ligero': {k: v for k, v in os.environ.items() if k.startswith('LIGERO_')}}, f)\n")
    gguf = tmp_path / "model.gguf"
    gguf.write_text("")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("IL_", "ZKP_", "LIGERO_"))}
    env.update(IL_SUBMITTED="zkp-positions.sbatch", ZKP_DIR=str(zkp), ZKP_APP=str(app), IL_VERINF=str(verinf),
               IL_VERINF_ENV=str(venv), IL_MODEL=str(tmp_path), ZKP_DRIVER="maverick")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "python").symlink_to(sys.executable)
    env["PATH"] = "%s:/usr/bin:/bin" % (tmp_path / "bin")
    job = os.path.join(VERINF, "zkp-positions.sbatch")
    done = subprocess.run(["bash", job], env=env, capture_output=True, text=True)
    assert done.returncode == 1 and "IL_MAVERICK_GGUF (the 4-bit GGUF) is unset" in done.stderr
    assert not (zkp / "a.positions.txt").exists()
    done = subprocess.run(["bash", job], env=dict(env, IL_MAVERICK_GGUF=str(gguf)), capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    for name in ("a", "b"):
        got = json.loads((zkp / (name + ".positions.txt")).read_text())
        assert got["argv"] == ["--in-job-maverick", str(zkp / (name + ".tokens.json")), str(zkp / (name + ".positions.txt"))]
        assert got["cwd"] == str(verinf / "prover") and got["tmp_there"] and got["tmp"].startswith("/tmp/zkp-positions.")
        assert got["ligero"] == {"LIGERO_ELL": "8192", "LIGERO_KDEG": "16384", "LIGERO_NLIG": "65536",
                                 "LIGERO_K_DEG": "16384", "LIGERO_N_LIG": "65536", "LIGERO_T_QUERIES": "54"}
    assert not os.path.exists(got["tmp"])                       # node-local files gone with the job
