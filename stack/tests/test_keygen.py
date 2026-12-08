"""A master.key serves one session: `keygen --new-master` and the frontend's
claim of the key (`cli.claim_master`). Every test works in its own
temporary keys directory."""
import hashlib
import os
import stat
import subprocess
import sys
import threading

import pytest
from test_export import ilstack

from ilstack import cli
from ilstack.crypto import fingerprint

OTHERS = ("mac.key", "api.key", "engine.key")


def keys_dir(tmp_path):
    keys = tmp_path / "keys"
    assert ilstack("keygen", str(keys)) == 0
    return keys


def master(keys) -> bytes:
    return bytes.fromhex((keys / "master.key").read_text().strip())


def refused(keys) -> str:
    with pytest.raises(SystemExit) as e:
        cli.claim_master(str(keys), master(keys))
    return str(e.value.code)


def test_keygen_new_master_leaves_the_other_keys(tmp_path, capsys):
    keys = keys_dir(tmp_path)
    assert sorted(os.listdir(keys)) == sorted(("master.key",) + OTHERS)
    others = {name: (keys / name).read_bytes() for name in OTHERS}
    old = master(keys)
    cli.claim_master(str(keys), old)
    (keys / f"master.used.{'ab' * 32}").write_text("")                    # a gate a claim left behind
    capsys.readouterr()
    assert ilstack("keygen", "--new-master", str(keys)) == 0
    new = master(keys)
    assert len(new) == 32 and new != old and stat.S_IMODE((keys / "master.key").stat().st_mode) == 0o600
    assert {name: (keys / name).read_bytes() for name in OTHERS} == others   # byte for byte
    assert sorted(os.listdir(keys)) == sorted(("master.key",) + OTHERS)      # the mark and the gate are gone
    said = capsys.readouterr().out
    assert "master.used" in said and new.hex() not in said and old.hex() not in said
    # without the option nothing is rewritten; --force still rewrites all four
    assert ilstack("keygen", str(keys)) == 0 and master(keys) == new
    assert ilstack("keygen", "--force", str(keys)) == 0
    assert master(keys) != new and all((keys / name).read_bytes() != others[name] for name in OTHERS)


def test_keygen_new_master_writes_the_master_key_alone(tmp_path):
    keys = tmp_path / "keys"
    assert ilstack("keygen", "--new-master", str(keys)) == 0
    assert os.listdir(keys) == ["master.key"] and len(master(keys)) == 32


def test_keygen_only_writes_the_named_keys_that_are_missing(tmp_path, capsys):
    """What start.sh runs: the named keys when missing, an existing one kept, mac.key never."""
    keys = tmp_path / "keys"
    named = ("--only", "api.key", "--only", "engine.key")
    assert ilstack("keygen", *named, str(keys)) == 0
    assert sorted(os.listdir(keys)) == ["api.key", "engine.key"]
    before = {name: (keys / name).read_bytes() for name in ("api.key", "engine.key")}
    assert ilstack("keygen", *named, "--only", "master.key", str(keys)) == 0
    assert sorted(os.listdir(keys)) == ["api.key", "engine.key", "master.key"]
    assert {name: (keys / name).read_bytes() for name in before} == before                # byte for byte
    assert stat.S_IMODE((keys / "master.key").stat().st_mode) == 0o600
    assert ilstack("keygen", "--only", "api.key", "--force", str(keys)) == 0             # --force renews the named one
    assert (keys / "api.key").read_bytes() != before["api.key"]
    assert (keys / "engine.key").read_bytes() == before["engine.key"] and not (keys / "mac.key").exists()
    capsys.readouterr()
    assert ilstack("keygen", "--only", "api.key", "--new-master", str(keys)) == 2           # not together
    assert ilstack("keygen", "--only", "nothing.key", str(keys)) == 2
    assert "not allowed with argument" in capsys.readouterr().err


IMAGE_KEY = "%064x" % 99                    # the interlock image's MAC key (fabric_bridge.sv), as deploy/tap.sh gives it


def test_keygen_mac_key_writes_the_given_key_alone(tmp_path, capsys):
    """What exchange.sh runs before its first anchor: mac.key with the image's key, written once, then kept."""
    keys = tmp_path / "keys"
    mac = keys / "mac.key"
    assert ilstack("keygen", "--mac-key", IMAGE_KEY, str(keys)) == 0
    assert os.listdir(keys) == ["mac.key"] and mac.read_text() == "0" * 62 + "63\n"
    assert stat.S_IMODE(mac.stat().st_mode) == 0o600
    assert capsys.readouterr().out == f"wrote {mac}\n"
    # the same key again, in either case: kept, byte for byte
    for given in (IMAGE_KEY, IMAGE_KEY.upper()):
        mac.chmod(0o640)
        assert ilstack("keygen", "--mac-key", given, str(keys)) == 0
        assert mac.read_text() == IMAGE_KEY + "\n" and stat.S_IMODE(mac.stat().st_mode) == 0o640
        assert capsys.readouterr().out == f"{mac} exists, keeping it\n"
    # another key there, or no key at all: the command stops, the file left as it is; --force writes the given one
    for there in (os.urandom(32).hex() + "\n", "not a key\n"):
        mac.write_text(there)
        assert ilstack("keygen", "--mac-key", IMAGE_KEY, str(keys)) == (
            f"keygen: {mac} is not the key given with --mac-key; left as it is (--force writes the given one)")
        assert mac.read_text() == there
        assert ilstack("keygen", "--mac-key", IMAGE_KEY, "--force", str(keys)) == 0
        assert mac.read_text() == IMAGE_KEY + "\n" and os.listdir(keys) == ["mac.key"]
    assert IMAGE_KEY not in capsys.readouterr().out                         # a key is never printed


def test_keygen_mac_key_takes_64_hex_digits_and_no_other_option(tmp_path, capsys):
    keys = tmp_path / "keys"
    for bad in (IMAGE_KEY[1:], IMAGE_KEY + "0", "0x" + IMAGE_KEY[2:], IMAGE_KEY[:-1] + "g", "99", ""):
        assert ilstack("keygen", "--mac-key", bad, str(keys)) == 2
        assert "64 hex digits" in capsys.readouterr().err
    for other in (("--only", "api.key"), ("--new-master",)):
        assert ilstack("keygen", "--mac-key", IMAGE_KEY, *other, str(keys)) == 2
        assert "not allowed with argument" in capsys.readouterr().err
    assert not keys.exists()
    # bare keygen still writes a random mac.key, with the other three
    assert ilstack("keygen", str(keys)) == 0
    assert len(bytes.fromhex((keys / "mac.key").read_text())) == 32 and len(os.listdir(keys)) == 4


def test_the_image_key_is_the_designs(tmp_path):
    """deploy/tap.sh's MAC_KEY by default: the key fabric_bridge.sv gives the certificate builder."""
    stack = os.path.dirname(os.path.dirname(os.path.abspath(cli.__file__)))
    env = {k: v for k, v in os.environ.items() if k != "MAC_KEY"}
    env.update(TAP_CLIENT_NODE="c", TAP_SERVER_NODE="s", TAP_DEV="t")
    done = subprocess.run(["bash", "-c", '. "$0/deploy/tap.sh" && printf %s "$MAC_KEY"', stack], env=env,
                          capture_output=True, text=True, timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (0, IMAGE_KEY, "")
    rtl = os.path.join(os.path.dirname(stack), "gateware", "src", "src_hdl", "fabric_bridge.sv")
    if os.path.exists(rtl):                                                 # the stack's tree alone has no RTL
        with open(rtl) as f:
            assert "u_cert (\n    .clk (clk), .rst_n (rst_n), .key (99)," in f.read()


def test_the_frontend_claims_a_master_key_once(tmp_path):
    keys = keys_dir(tmp_path)
    mark = keys / "master.used"
    # the first start passes and marks the key with its fingerprint: not the key, nor its plain hash
    cli.claim_master(str(keys), master(keys))
    fp = fingerprint(master(keys))
    assert mark.read_text() == fp + "\n" and fp != hashlib.sha256(master(keys)).hexdigest()
    assert master(keys).hex() not in mark.read_text()
    assert sorted(os.listdir(keys)) == sorted(("master.key", "master.used") + OTHERS)
    # a second start on the same key is refused, and leaves the mark as it was
    said = refused(keys)
    assert said == (f"frontend: {keys}/master.key has served a session already ({keys}/master.used holds its "
                    f"fingerprint), and its pair keys would repeat. Write a new one with `ilstack keygen --new-master "
                    f"{keys}` and start compute on the new key too")
    assert mark.read_text() == fp + "\n" and "master.used" in os.listdir(keys) and len(os.listdir(keys)) == 5
    # after --new-master the new key is claimed
    assert ilstack("keygen", "--new-master", str(keys)) == 0
    cli.claim_master(str(keys), master(keys))
    assert mark.read_text() == fingerprint(master(keys)) + "\n"
    assert "has served a session already" in refused(keys)
    # a key replaced by hand: the mark is another key's, and is replaced
    (keys / "master.key").write_text(os.urandom(32).hex() + "\n")
    cli.claim_master(str(keys), master(keys))
    assert mark.read_text() == fingerprint(master(keys)) + "\n"
    assert "has served a session already" in refused(keys)
    # a gate left by a start that stopped while claiming refuses the key, until --new-master
    assert ilstack("keygen", "--new-master", str(keys)) == 0
    (keys / f"master.used.{fingerprint(master(keys))}").write_text("")
    assert "another frontend is claiming" in refused(keys) and "keygen --new-master" in refused(keys)
    assert ilstack("keygen", "--new-master", str(keys)) == 0
    cli.claim_master(str(keys), master(keys))


@pytest.mark.parametrize("mark", [None, "another key's"])
def test_of_frontends_started_at_once_one_claims_the_key(tmp_path, mark):
    keys = keys_dir(tmp_path)
    if mark is not None:
        (keys / "master.used").write_text(fingerprint(os.urandom(32)) + "\n")
    key, n = master(keys), 16
    start, passed, refusals = threading.Barrier(n), [], []

    def claim():
        start.wait()
        try:
            cli.claim_master(str(keys), key)
            passed.append(1)
        except SystemExit as e:
            refusals.append(str(e.code))
    threads = [threading.Thread(target=claim) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(passed) == 1 and len(refusals) == n - 1
    assert all("has served a session already" in r or "another frontend is claiming" in r for r in refusals)
    assert (keys / "master.used").read_text() == fingerprint(key) + "\n"
    assert sorted(os.listdir(keys)) == sorted(("master.key", "master.used") + OTHERS)


def test_the_frontend_command_stops_on_a_used_key_before_anything_else(tmp_path):
    keys = keys_dir(tmp_path)
    cli.claim_master(str(keys), master(keys))
    said = ilstack("frontend", "--keys", str(keys), "--interlock", "127.0.0.1:9", "--http", "127.0.0.1:0")
    assert "has served a session already" in said and "ilstack keygen --new-master" in said
    # a log the frontend refuses does not use up the key
    assert ilstack("keygen", "--new-master", str(keys)) == 0
    log_dir = tmp_path / "log"
    log_dir.mkdir()
    (log_dir / "keys.bin").write_bytes(bytes(80))                           # two records of an earlier format
    said = ilstack("frontend", "--keys", str(keys), "--interlock", "127.0.0.1:9", "--http", "127.0.0.1:0",
                   "--log-dir", str(log_dir))
    assert "keys.bin: not opened" in said and not (keys / "master.used").exists()


def test_a_missing_key_file_stops_a_command_with_a_line_that_names_it(tmp_path):
    keys = tmp_path / "keys"
    assert ilstack("keygen", "--new-master", str(keys)) == 0               # master.key alone

    def missing(name: str) -> str:
        return f"{keys}/{name} is missing: write the keys once with `ilstack keygen {keys}`"
    assert ilstack("frontend", "--keys", str(keys), "--interlock", "127.0.0.1:9",
                   "--http", "127.0.0.1:0") == missing("api.key")
    assert not (keys / "master.used").exists()                              # read before the claim: the key is unused
    assert ilstack("compute", "--keys", str(keys), "--interlock", "127.0.0.1:9", "--engine", "remote",
                   "--engine-at", "127.0.0.1:9", "--model", "mock") == missing("engine.key")
    assert ilstack("engine", "--keys", str(keys), "--listen", "127.0.0.1:0") == missing("engine.key")
    assert ilstack("anchor", "--keys", str(keys), "--anchor-log", str(tmp_path / "anchors"),
                   "--link-mbps", "1") == missing("api.key")
    assert ilstack("verify", "--keys", str(keys), "--anchor-log", str(tmp_path / "anchors")) == missing("api.key")
    # mac.key: the image's key, which bare keygen does not write (a random one would be wrong at the board)
    assert ilstack("keygen", "--only", "api.key", str(keys)) == 0
    assert ilstack("anchor", "--keys", str(keys), "--anchor-log", str(tmp_path / "anchors"), "--link-mbps", "1") == (
        f"{keys}/mac.key is missing: the MAC key of the interlock's image (device configuration), which `ilstack keygen "
        f"--mac-key <the image's key> {keys}` writes; at the board the image's key is deploy/tap.sh's MAC_KEY")
    (keys / "api.key").unlink()
    (keys / "master.key").unlink()
    assert ilstack("compute", "--keys", str(keys), "--interlock", "127.0.0.1:9") == missing("master.key")
    # as a process: that line alone on stderr, status 1, no traceback
    run = subprocess.run([sys.executable, "-m", "ilstack.cli", "engine", "--keys", str(keys), "--listen", "127.0.0.1:0"],
                         capture_output=True, text=True, timeout=60,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(cli.__file__))))
    assert run.returncode == 1 and run.stderr == missing("engine.key") + "\n" and run.stdout == ""
