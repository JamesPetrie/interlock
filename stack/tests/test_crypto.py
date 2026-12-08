import hashlib
import hmac
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from ilstack import crypto as C
from ilstack import messages as M
from ilstack import packet as P

MASTER = bytes(range(32))
# copied verbatim from VerInf (github.com/JamesPetrie/VerInf, commit 7947bb9), see vectors/README
VERINF = json.loads((Path(__file__).parent / "vectors" / "token_binding_v0.json").read_text())


def test_derive_and_commit_by_hand():
    m0 = C.derive_key(MASTER, 0)
    info = b"interlock pair key v2" + bytes(8)
    t1 = hmac.new(MASTER, info + b"\x01", hashlib.sha256).digest()             # HKDF-Expand, RFC 5869
    t2 = hmac.new(MASTER, t1 + info + b"\x02", hashlib.sha256).digest()
    assert m0 == (t1 + t2)[:40] and len(m0) == C.KEY_MATERIAL_SIZE == 40
    assert C.derive_key(MASTER, 1) != m0
    assert C.commit(m0) == hashlib.sha256(m0).digest()                         # H2 covers key and both IVs
    key, iv_in, iv_out = C.split(m0)
    assert (key, iv_in, iv_out) == (m0[:16], m0[16:28], m0[28:])
    with pytest.raises(ValueError):
        C.derive_key(b"short", 0)
    with pytest.raises(ValueError):
        C.commit(key)                                                          # the bare AES key is not committable


def test_equal_ivs_are_refused(monkeypatch):
    same = bytes(16) + b"i" * 12 + b"i" * 12
    with pytest.raises(ValueError):
        C.crypt(same, P.INBOUND, 0, b"x")
    monkeypatch.setattr(C, "_expand", lambda master, info: same)
    with pytest.raises(ValueError):
        C.derive_key(MASTER, 0)


def test_aes128_known_answer():
    # FIPS-197 Appendix C.1 (AES-128) through the primitive crypt() uses; pins the key size
    key = bytes.fromhex("000102030405060708090a0b0c0d0e0f")
    assert len(key) == C.AES_KEY_SIZE
    enc = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    ct = enc.update(bytes.fromhex("00112233445566778899aabbccddeeff")) + enc.finalize()
    assert ct == bytes.fromhex("69c4e0d86a7b0430d8cdb78070b4c55a")
    with pytest.raises(ValueError):
        C.crypt(bytes(32), P.INBOUND, 0, b"x")                                 # anything but 40 bytes of material is refused
    with pytest.raises(ValueError):
        C.crypt(C.derive_key(MASTER, 0), 1, 0, b"x")                           # and so is an unknown direction


@pytest.mark.parametrize("v", VERINF["vectors"], ids=lambda v: v["name"])
def test_verinf_token_binding_vectors(v):
    assert (VERINF["token_bytes"], VERINF["ctr_start"]) == (M.UNIT, C.CTR_START)
    material = bytes.fromhex(v["key"] + v["iv_in"] + v["iv_out"])
    assert material.hex() == v["key_material"]
    for direction, side in ((P.INBOUND, "in"), (P.OUTBOUND, "out")):
        pt = M.encode(v["tokens_" + side])                                # our encoder, VerInf's bytes
        ct = C.crypt(material, direction, 0, pt)
        assert ct.hex() == v["ct_" + side]
        assert hashlib.sha256(ct).hexdigest() == v["H1_" + side]
    assert C.commit(material).hex() == v["H2"]


def test_crypt_is_aes_gcm_without_the_tag():
    material = C.derive_key(MASTER, 5)
    key, iv_in, iv_out = C.split(material)
    msg = bytes(i % 253 for i in range(3000))
    for direction, iv in ((P.INBOUND, iv_in), (P.OUTBOUND, iv_out)):
        for n in (0, 1, 4, 15, 16, 17, 100, 1436, 3000):
            assert C.crypt(material, direction, 0, msg[:n]) == AESGCM(key).encrypt(iv, msg[:n], None)[:-16]
        whole = AESGCM(key).encrypt(iv, msg, None)[:-16]
        for off, n in ((4, 4), (16, 16), (17, 40), (1436, 1436), (2999, 1)):
            assert C.crypt(material, direction, off, msg[off:off + n]) == whole[off:off + n]


def test_counter_stops_short_of_wrapping():
    material = C.derive_key(MASTER, 6)
    key, iv_in, _ = C.split(material)
    last = 2**32 - 3                                                           # counter 2 + last = 0xFFFFFFFF
    ks = Cipher(algorithms.AES(key), modes.ECB()).encryptor().update(iv_in + b"\xff" * 4)
    assert C.crypt(material, P.INBOUND, last * 16, bytes(16)) == ks
    assert C.crypt(material, P.INBOUND, last * 16 + 15, bytes(1)) == ks[15:]
    with pytest.raises(ValueError):
        C.crypt(material, P.INBOUND, last * 16 + 1, bytes(16))                 # its last byte would reach block 2^32 - 2
    with pytest.raises(ValueError):
        C.crypt(material, P.INBOUND, (last + 1) * 16, b"x")


def test_crypt_roundtrip_and_direction_separation():
    key = C.derive_key(MASTER, 3)
    data = bytes(range(100))
    ct = C.crypt(key, P.INBOUND, 0, data)
    assert ct != data and C.crypt(key, P.INBOUND, 0, ct) == data
    assert C.crypt(key, P.OUTBOUND, 0, data) != ct
    assert C.crypt(key, P.OUTBOUND, 0, C.crypt(key, P.OUTBOUND, 0, data)) == data
    assert C.crypt(C.derive_key(MASTER, 4), P.INBOUND, 0, data) != ct


def test_crypt_is_position_addressable():
    key = C.derive_key(MASTER, 7)
    msg = bytes(i % 251 for i in range(3000))
    for direction in P.DIRECTIONS:
        whole = C.crypt(key, direction, 0, msg)
        # packets continue the keystream where the previous one stopped
        assert C.crypt(key, direction, 0, msg[:1436]) + C.crypt(key, direction, 1436, msg[1436:]) == whole
        # one token's ciphertext depends only on its own position
        for i in (0, 1, 359, 749):
            assert C.crypt(key, direction, 4 * i, msg[4 * i:4 * i + 4]) == whole[4 * i:4 * i + 4]
        assert C.crypt(key, direction, 17, msg[17:40]) == whole[17:40]      # unaligned offsets too


def test_pair_keys_table():
    fe, co = C.PairKeys(MASTER), C.PairKeys(MASTER, lookahead=8)
    pairs = [fe.new_pair() for _ in range(5)]
    assert [p.counter for p in pairs] == [0, 1, 2, 3, 4]
    assert co.lookup(pairs[2].commit) == pairs[2]                            # out of order is fine
    assert co.lookup(pairs[0].commit) == pairs[0]                            # older than the newest match, still in view
    assert co.lookup(pairs[4].commit) == pairs[4]
    assert co.lookup(hashlib.sha256(b"nope").digest()) is None
    far = fe.pair(4 + 8 + 1)                                                 # beyond the lookahead from the newest match
    assert co.lookup(far.commit) is None
    near = fe.pair(4 + 8)
    assert co.lookup(near.commit) == near                                    # the window moves with each match
    assert co.lookup(far.commit) == far


def test_pair_keys_forgets_old_counters():
    co = C.PairKeys(MASTER, lookahead=4)

    def c(n):
        return C.commit(C.derive_key(MASTER, n))

    assert co.lookup(c(3)) is not None                                       # in the first window, 0..3
    assert co.lookup(c(20)) is None                                          # beyond it
    assert co.lookup(c(7)) is not None                                       # the window moved to 4..7
    assert co.lookup(c(4)) is not None                                       # within lookahead behind the newest match
    assert co.lookup(c(0)) is None                                           # older than that: forgotten
