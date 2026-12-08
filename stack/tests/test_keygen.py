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
    (keys / "master.key").unlink()
    assert ilstack("compute", "--keys", str(keys), "--interlock", "127.0.0.1:9") == missing("master.key")
    # as a process: that line alone on stderr, status 1, no traceback
    run = subprocess.run([sys.executable, "-m", "ilstack.cli", "engine", "--keys", str(keys), "--listen", "127.0.0.1:0"],
                         capture_output=True, text=True, timeout=60,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(cli.__file__))))
    assert run.returncode == 1 and run.stderr == missing("engine.key") + "\n" and run.stdout == ""
