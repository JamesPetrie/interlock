import os
import stat

import pytest

from ilstack import packet as P
from ilstack.crypto import PairKeys
from ilstack.log import FileLog, LogError, MemoryLog, RingLog

KC = bytes(range(32))
PAIRS = PairKeys(bytes(32))


def packets():
    r0 = P.Traffic(P.Id(P.INBOUND, 5, 2), P.Id(P.INBOUND, 5, 2), KC, b"abcd")
    r1 = P.Traffic(P.Id(P.INBOUND, 5, 0), P.Id(P.INBOUND, 5, 0), KC, b"")          # arrives out of slot order
    s0 = P.Traffic(P.Id(P.OUTBOUND, 6, 0), r0.id, payload=bytes(1436))
    return r0, r1, s0


def check(log):
    r0, r1, s0 = packets()
    assert log.get(r0.id) == r0.pack() and log.get(s0.id) == s0.pack()
    assert log.get(P.Id(P.INBOUND, 5, 1)) is None
    assert log.bucket(P.INBOUND, 5) == [r1.pack(), r0.pack()]                    # slot order
    assert log.bucket(P.OUTBOUND, 6) == [s0.pack()] and log.bucket(P.OUTBOUND, 5) == []
    assert [c.bkt_start for c in log.certificates] == [0, 10]
    for c in (7, 8):                                                             # the key material, by KEY_COMMIT
        assert log.key_material(PAIRS.pair(c).commit) == PAIRS.pair(c).key
    assert log.key_material(KC) is None and log.key_material(PAIRS.pair(0).commit) is None


def fill(log):
    r0, r1, s0 = packets()
    for pkt in (r0, r1, s0):
        assert log.record(pkt.pack()) == pkt.id
    for start in (0, 10):
        log.certificate(P.Certificate(6, 0, start, 10, bytes(16), bytes(32), bytes(32), bytes(32)))
    log.key(PAIRS.pair(7))
    log.key(PAIRS.pair(8))


def test_memory_log():
    log = MemoryLog()
    fill(log)
    check(log)
    with pytest.raises(ValueError):
        log.record(P.Sync(P.INBOUND, 1).pack())
    log.remove(P.Id(P.INBOUND, 5, 0))
    assert log.bucket(P.INBOUND, 5) == [packets()[0].pack()] and log.get(P.Id(P.INBOUND, 5, 0)) is None


def test_file_log_survives_reopen(tmp_path):
    log = FileLog(str(tmp_path))
    fill(log)
    check(log)
    assert len(log) == 3
    log.close()
    again = FileLog(str(tmp_path))
    check(again)
    again.record(P.Traffic(P.Id(P.INBOUND, 7, 0), P.Id(P.INBOUND, 7, 0), KC, b"more").pack())
    assert len(again) == 4 and again.bucket(P.INBOUND, 7)[0].endswith(b"more")
    again.remove(P.Id(P.INBOUND, 5, 2))
    again.remove(P.Id(P.INBOUND, 5, 2))                                          # twice is fine
    assert len(again) == 3 and [len(r) for r in again.bucket(P.INBOUND, 5)] == [64]
    again.close()
    third = FileLog(str(tmp_path))                                               # the removal survives a reopen
    assert len(third) == 3 and third.get(P.Id(P.INBOUND, 5, 2)) is None and len(third.bucket(P.INBOUND, 5)) == 1
    third.close()


def test_file_log_times_its_file_operations_in_windows_a_reset_ends(tmp_path):
    """Each append and each read counts once in its operation's figures,
    `record` in its parts too; a read-out leaves the window as it is, one
    with `reset` starts the next, and the `all_*` figures go on."""
    assert MemoryLog().stats() == {}
    log = FileLog(str(tmp_path))
    r0, r1, s0 = packets()
    fill(log)                                                                    # 3 packets, 2 certificates, 2 keys
    log.get(r0.id)
    log.get(P.Id(P.INBOUND, 5, 1))                                               # not in the log: nothing read
    log.remove(r1.id)
    log.remove(r1.id)                                                            # already gone: nothing written
    st = log.stats()
    assert {k: v["n"] for k, v in st.items()} == {"record": 3, "record_seek": 3, "record_write": 3, "record_flush": 3,
                                                  "key": 2, "certificate": 2, "remove": 1, "get": 1}
    for v in st.values():
        assert set(v) == {"n", "total_us", "max_us", "all_n", "all_total_us", "all_max_us"}
        assert v["all_n"] == v["n"] and 0 <= v["max_us"] <= v["total_us"] == v["all_total_us"] and v["all_max_us"] == v["max_us"]
    parts = sum(st[k]["total_us"] for k in ("record_seek", "record_write", "record_flush"))
    assert st["record"]["total_us"] + 2 >= parts                                 # the whole call covers its parts (each rounded)
    assert log.stats() == st                                                     # read, not reset: the same window
    assert log.stats(reset=True) == st                                           # read, and the next window starts
    log.get(s0.id)
    again = log.stats()
    assert again["get"]["n"] == 1 and again["get"]["all_n"] == 2
    assert again["record"] == {"n": 0, "total_us": 0, "max_us": 0, "all_n": 3,
                               "all_total_us": st["record"]["total_us"], "all_max_us": st["record"]["max_us"]}
    log.close()


def test_keys_bin_holds_the_key_material_for_its_owner_only(tmp_path):
    old = os.umask(0)
    try:
        log = FileLog(str(tmp_path))
    finally:
        os.umask(old)
    path = tmp_path / "keys.bin"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    pair = PAIRS.pair(3)
    log.key(pair)
    log.close()
    assert path.read_bytes() == pair.commit + pair.key                           # KEY_COMMIT, then the 40 bytes: 72 a record
    path.chmod(0o644)                                                            # an existing file is made private again
    again = FileLog(str(tmp_path))
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and again.key_material(pair.commit) == pair.key
    again.close()


@pytest.mark.parametrize("records", [2, 9])                                     # 9 old records are 360 bytes, 5 records of 72
def test_a_keys_bin_of_another_format_is_refused(tmp_path, records):
    old = b"".join(PAIRS.pair(c).commit + c.to_bytes(8, "big") for c in range(records))   # KEY_COMMIT and counter, 40 bytes
    (tmp_path / "keys.bin").write_bytes(old)
    with pytest.raises(LogError, match="keys.bin: not opened: its records are not KEY_COMMIT and key material"):
        FileLog(str(tmp_path))
    assert (tmp_path / "keys.bin").read_bytes() == old                           # and left as it was


def test_a_keys_bin_of_one_record_of_another_format_opens_without_keys(tmp_path, caplog):
    """40 bytes are a record cut short, as far as the size says."""
    (tmp_path / "keys.bin").write_bytes(PAIRS.pair(0).commit + bytes(8))
    log = FileLog(str(tmp_path))
    assert log.key_material(PAIRS.pair(0).commit) is None and (tmp_path / "keys.bin").read_bytes() == b""
    assert "the last 40 bytes, a record cut short, are ignored" in caplog.text
    log.close()


def test_a_damaged_keys_bin_is_refused(tmp_path):
    log = FileLog(str(tmp_path))
    log.key(PAIRS.pair(1))
    log.key(PAIRS.pair(2))
    log.close()
    path = tmp_path / "keys.bin"
    good = path.read_bytes()
    for at in (5, 40, 100, 143):                                                 # a KEY_COMMIT or key material changed
        bad = good[:at] + bytes([good[at] ^ 1]) + good[at + 1:]
        for tail in (b"", b"\0" * 30):                                           # with a record cut short after it, too
            path.write_bytes(bad + tail)
            with pytest.raises(LogError, match="keys.bin: not opened"):
                FileLog(str(tmp_path))
            assert path.read_bytes() == bad + tail                               # and left as it was


@pytest.mark.parametrize("cut", [1, 30, 71])
def test_a_record_cut_short_is_ignored_and_the_next_follows_the_last_whole_one(tmp_path, caplog, cut):
    log = FileLog(str(tmp_path))
    log.key(PAIRS.pair(1))
    log.key(PAIRS.pair(2))
    log.close()
    path = tmp_path / "keys.bin"
    three = PAIRS.pair(3)
    with open(path, "ab") as f:                                                  # a stop in the middle of an append
        f.write((three.commit + three.key)[:cut])
    again = FileLog(str(tmp_path))
    assert f"{path}: the last {cut} bytes, a record cut short, are ignored and cut off" in caplog.text
    assert [again.key_material(PAIRS.pair(c).commit) for c in (1, 2, 3)] == [PAIRS.pair(1).key, PAIRS.pair(2).key, None]
    assert path.stat().st_size == 2 * 72
    again.key(PAIRS.pair(4))                                                     # the next record follows the whole ones
    again.close()
    caplog.clear()
    third = FileLog(str(tmp_path))
    assert path.stat().st_size == 3 * 72 and "cut short" not in caplog.text
    for c in (1, 2, 4):
        assert third.key_material(PAIRS.pair(c).commit) == PAIRS.pair(c).key
    assert third.key_material(three.commit) is None
    third.close()


def _cut_short(tmp_path, name, cut):
    """A stop in the middle of an append: `cut` bytes of a record at the end."""
    with open(tmp_path / name, "ab") as f:
        f.write(cut)
    return tmp_path / name


@pytest.mark.parametrize("cut", [3, 20])                                         # in the length field, past it
def test_a_packet_cut_short_is_ignored_and_the_next_follows_the_last_whole_one(tmp_path, caplog, cut):
    r0, r1, s0 = packets()
    log = FileLog(str(tmp_path))
    log.record(r0.pack())
    log.record(s0.pack())
    log.close()
    path = _cut_short(tmp_path, "packets.bin", r1.pack()[:cut])
    again = FileLog(str(tmp_path))
    assert f"{path}: the last {cut} bytes, a record cut short, are ignored and cut off" in caplog.text
    assert again.get(r0.id) == r0.pack() and again.get(s0.id) == s0.pack() and again.get(r1.id) is None
    again.record(r1.pack())
    again.close()
    caplog.clear()
    third = FileLog(str(tmp_path))
    assert "cut short" not in caplog.text
    assert [third.get(p.id) for p in (r0, r1, s0)] == [r0.pack(), r1.pack(), s0.pack()]
    third.close()


def test_a_dropped_id_cut_short_is_ignored_and_the_next_follows_the_last_whole_one(tmp_path, caplog):
    r0, r1, s0 = packets()
    log = FileLog(str(tmp_path))
    for p in (r0, r1, s0):
        log.record(p.pack())
    log.remove(r0.id)
    log.close()
    path = _cut_short(tmp_path, "dropped.bin", r1.id.pack().to_bytes(8, "big")[:5])
    again = FileLog(str(tmp_path))
    assert f"{path}: the last 5 bytes, a record cut short, are ignored and cut off" in caplog.text
    assert [again.get(p.id) for p in (r0, r1, s0)] == [None, r1.pack(), s0.pack()]
    again.remove(r1.id)
    again.close()
    caplog.clear()
    third = FileLog(str(tmp_path))
    assert "cut short" not in caplog.text
    assert [third.get(p.id) for p in (r0, r1, s0)] == [None, None, s0.pack()]
    third.close()


def test_a_certificate_cut_short_is_ignored_and_the_next_follows_the_last_whole_one(tmp_path, caplog):
    def cert(start):
        return P.Certificate(6, 0, start, 10, bytes(16), bytes(32), bytes(32), bytes(32))
    log = FileLog(str(tmp_path))
    log.certificate(cert(0))
    log.certificate(cert(10))
    log.close()
    path = _cut_short(tmp_path, "certificates.bin", cert(20).pack()[:100])
    again = FileLog(str(tmp_path))
    assert f"{path}: the last 100 bytes, a record cut short, are ignored and cut off" in caplog.text
    assert again.certificates == [cert(0), cert(10)]
    again.certificate(cert(30))
    again.close()
    caplog.clear()
    third = FileLog(str(tmp_path))
    assert "cut short" not in caplog.text
    assert third.certificates == [cert(0), cert(10), cert(30)]
    third.close()


def test_a_repeated_id_replaces_the_earlier_record(tmp_path):
    for log in (MemoryLog(), FileLog(str(tmp_path))):
        a = P.Traffic(P.Id(P.INBOUND, 3, 0), P.Id(P.INBOUND, 3, 0), KC, b"old!")
        b = P.Traffic(P.Id(P.INBOUND, 3, 0), P.Id(P.INBOUND, 3, 0), KC, b"new!")
        log.record(a.pack())
        log.record(b.pack())
        assert log.bucket(P.INBOUND, 3) == [b.pack()]
        log.remove(b.id)
        assert log.bucket(P.INBOUND, 3) == [] and log.get(b.id) is None
        log.close()


def test_ring_log_keeps_the_last_buckets():
    log = RingLog(keep=10)
    for b in range(25):
        pkt = P.Traffic(P.Id(P.INBOUND, b, 0), P.Id(P.INBOUND, b, 0), KC, b"abcd")
        assert log.record(pkt.pack(), pkt.id) == pkt.id
    assert log.get(P.Id(P.INBOUND, 24, 0)) is not None and log.get(P.Id(P.INBOUND, 14, 0)) is not None
    assert log.get(P.Id(P.INBOUND, 13, 0)) is None and log.evicted == 14
    other = P.Traffic(P.Id(P.OUTBOUND, 1, 0), P.Id(P.INBOUND, 0, 0), payload=b"abcd")
    log.record(other.pack())                                                      # a parse, when no id is given
    assert log.bucket(P.OUTBOUND, 1) == [other.pack()]
