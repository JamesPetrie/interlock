"""The key module VerInf's challenge driver imports (analysis/interlock_challenge.py:
`ILK_APP` names the directory, the driver puts it first on sys.path and runs
`import ilk_crypto as ic`), for an ilstack prover. Standard library only.

It holds no master secret and derives nothing. The key material is the
challenged pair's, read from the exported entry (ilstack/export.py) at the
path in `ILK_ENTRY`. The driver calls

    km, key, iv_in, iv_out = ic.derive(ic.load_psk(), bytes.fromhex(nonce))

and then checks ic.key_commit(km) against the certified KEY_COMMIT. The
driver requires a nonce and hands it to this module only; the proof does not
see it. Here it selects nothing: `derive` answers the entry's key material
whatever the nonce (zkp-prove.py passes 8 zero bytes). key_commit is SHA-256
over the 40 bytes, as in ilstack/crypto.py.

Nothing else in this directory may be importable under a module name: the
driver's sys.path starts here, so the other files carry hyphens.
"""
import hashlib
import json
import os

KEY_MATERIAL_SIZE = 40          # key (16) || iv_in (12) || iv_out (12)


def load_psk():
    """The entry's key material. No master secret: one pair's key."""
    path = os.environ.get("ILK_ENTRY")
    if not path:
        raise RuntimeError("ILK_ENTRY names no exported entry")
    with open(path) as f:
        entry = json.load(f)
    km = bytes.fromhex(entry["key_material"])
    if len(km) != KEY_MATERIAL_SIZE:
        raise ValueError("the entry's key material is not %d bytes" % KEY_MATERIAL_SIZE)
    if km[16:28] == km[28:40]:
        raise ValueError("the entry's iv_in and iv_out are equal")
    if "H2" in entry and key_commit(km) != bytes.fromhex(entry["H2"]):
        raise ValueError("the entry's key material does not give its H2")
    return km


def derive(psk, nonce):
    """(key material, key, iv_in, iv_out) of the entry's pair; the nonce
    is not used."""
    km = psk
    return km, km[:16], km[16:28], km[28:40]


def key_commit(km):
    """KEY_COMMIT (H2): SHA-256 of the 40 bytes."""
    return hashlib.sha256(km).digest()
