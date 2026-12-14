#!/usr/bin/env python3
"""ilstack's verify command for VerInf proofs, on the cluster (ilstack/zkp.py, `check_proof`):

    zkp-verify.py <proof> <values.json>

Exit status 0, with `U=<bits> tokens=<n>` as its only output, only when all hold:

- the ciphertexts the proof's claims pin hash (SHA-256) to the values' H1_in
  and H1_out, and the key commitment they pin is the values' H2;
- the positions U sums over are exactly the response's. Position t predicts
  token t+1, so with R request and N response tokens (the ciphertexts'
  lengths / 4) they are R-1 .. R+N-2, in a sequence of R+N;
- VerInf's verify_proof prints ACCEPT, with the policy taken from the proof
  itself (its weight root and statement digest, as the driver's
  DEMO_SELF_POLICY): an honest prover is assumed and the model is not bound.

ZKP_DRIVER says whose proof it is, as for zkp-prove.py: llama7b (the
default, as above) or maverick, a proof of Llama 4 Maverick's driver
(zkp-prove.py's Maverick mode). For a Maverick proof the weight root is the
enrolment's, the first line of $IL_MAVERICK_ENROL/root (64 hex digits, as
verinf/zkp-enrol.sbatch writes it and zkp-prove.sbatch reads it; nothing
else in that directory is read): the proof's own weight root must be that
one, and verify_proof gets the enrolled root, so the weights are bound. The
statement digest is still the proof's own (verify_proof recomputes it from
the claims and their block order): which claims are proven, the model's
structure among them, is the prover's. The other checks are the same.

Otherwise exit status 1 and one line on standard error saying why: a reject.
A proof that was not checked is rejected the same way, the line saying why:
verify_proof is not known, cannot be run or was ended by a signal (out of
memory, say), the files cannot be read, the command line is not two files,
ZKP_DRIVER is neither, the enrolled root cannot be read, or an error of
this command's own.

U and n come from the proof: n is the number of positions, U = Sz / (s_b ln 2),
with Sz the one value the proof reveals (the sum of the surprisals) and s_b
their scale, as VerInf's bound_bits. verify_proof hashes the exact claim bytes
read here, so on its ACCEPT these are the proven values. model_hash is not
checked: nothing in the proof corresponds to it.

LIGERO_VERIFY_PROOF names verify_proof (default
$IL_VERINF/verifier/target/release/verify_proof, IL_VERINF the VerInf
clone of deploy/site.sh; with neither set, a reject).
The proof file is not read whole: its claims (a small part of it, tens of
MB on the toy model) and the few values after them only; verify_proof reads
it all. Standard library only.
"""
import hashlib
import json
import math
import os
import re
import signal
import subprocess
import sys
from collections import defaultdict

P = (1 << 64) - (1 << 32) + 1                       # the proof's field
SHA256_H0 = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]
AES_RCON = [1, 2, 4, 8, 16, 32, 64, 128, 27, 54]
CTR_START = 2                                       # ilstack/crypto.py: a stream's first block counter
HEX32 = re.compile(r"[0-9a-f]{64}\Z")
DRIVERS = ("llama7b", "maverick")                   # zkp-prove.py's


class Reject(Exception):
    pass


# --- the proof file, as VerInf's proof_dump writes it -----------------------

_DEC = json.JSONDecoder()
_KEY = re.compile(r'\s*,\s*"(\w+)"\s*:\s*')


def read_proof(path):
    """(claims document, statement digest, weight root or None). Read as
    latin-1 so that string offsets are byte offsets."""
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        n = 64 << 20
        while True:
            f.seek(0)
            text = f.read(n).decode("latin-1")
            start = re.match(r'\s*\{\s*"claims"\s*:\s*', text)
            if not start:
                raise Reject("the proof file does not start with its claims")
            try:
                claims, end = _DEC.raw_decode(text, start.end())
                break
            except ValueError:
                if n >= size:
                    raise Reject("the proof's claims do not parse")
                n *= 2
        f.seek(end)
        rest = f.read(1 << 20).decode("latin-1")
    del text
    top, pos = {}, 0
    while True:                                     # the small top-level parts, up to the proof itself
        m = _KEY.match(rest, pos)
        if not m:
            raise Reject("the proof file's layout is not proof_dump's")
        key, pos = m.group(1), m.end()
        if key == "proof":
            break
        if key == "wc":
            raise Reject("the proof has a wc-bridge section, and there is no enrollment identity to check it against")
        if key in top or key not in ("seeds", "statement_digest"):
            raise Reject("the proof file has an unexpected part %r" % key)
        top[key], pos = _DEC.raw_decode(rest, pos)
    digest = top.get("statement_digest")
    if not isinstance(digest, str) or not HEX32.match(digest):
        raise Reject("the proof has no statement digest")
    m = re.compile(r'\{\s*"blocks"\s*:\s*').match(rest, pos)
    if not m:
        raise Reject("the proof does not list its blocks first")
    blocks, pos = _DEC.raw_decode(rest, m.end())
    roots = {}
    while True:
        m = re.compile(r'\s*,\s*"root_(\w+)"\s*:\s*').match(rest, pos)
        if not m:
            break
        roots[m.group(1)], pos = _DEC.raw_decode(rest, m.end())
    root_w = None
    if "w" in blocks:
        root_w = roots.get("w")
        if not isinstance(root_w, str) or not HEX32.match(root_w):
            raise Reject("the proof has a weight block but no weight root after its blocks")
    return claims, digest, root_w


# --- what the claims pin ----------------------------------------------------

def _var(v):
    return tuple(v["var"]) if isinstance(v, dict) and "var" in v else None


def _scalar(v):
    if not isinstance(v, dict) or type(v.get("scalar")) is not int:
        raise Reject("a claim field is not a scalar")
    return v["scalar"]


def _scalars(v):
    if not isinstance(v, dict) or not isinstance(v.get("list"), list):
        raise Reject("a claim field is not a list")
    return [_scalar(x) for x in v["list"]]


def _is_none(v):
    return isinstance(v, dict) and v.get("none") is True


def _pinned_bytes(claim):
    """The bytes a one-variable LinCombClaim pins its variable to."""
    f = claim["fields"]
    if claim["op"] != "LinCombClaim" or len(f["xs"]["list"]) != 1 or _scalars(f["coefs"]) != [1]:
        raise Reject("the AES gadget's pins are not where they belong")
    vals = _scalars(f["rhs"])
    if _scalar(f["length"]) != len(vals) or not all(0 <= b < 256 for b in vals):
        raise Reject("an AES gadget pin is not bytes")
    return bytes(vals)


def ciphertexts(claims):
    """(ct_in, ct_out): each stream's AES gadget pins its block counters, its
    round constants and its ciphertext, in that order; the request first."""
    at = [i for i, c in enumerate(claims) if c["op"] == "LinCombClaim" and _scalars(c["fields"]["rhs"]) == AES_RCON]
    if len(at) != 2:
        raise Reject("the proof has %d AES streams, not 2" % len(at))
    cts = []
    for i in at:
        counters, ct = _pinned_bytes(claims[i - 1]), _pinned_bytes(claims[i + 1])
        if not ct or len(ct) % 4:
            raise Reject("a pinned ciphertext is not whole 4-byte tokens")
        if counters != b"".join((CTR_START + j).to_bytes(4, "big") for j in range(-(-len(ct) // 16))):
            raise Reject("a stream's block counters are not ilstack's")
        cts.append(ct)
    return cts[0], cts[1]


def key_commit(claims):
    """H2: the SHA-256 gadget pins each output word w_i through
    2^32 carry - v_i = H0[i] - w_i."""
    at = [i for i, c in enumerate(claims)
          if c["op"] == "LinCombClaim" and _scalars(c["fields"]["coefs"]) == [1 << 32, P - 1]]
    if len(at) != 8 or at != list(range(at[0], at[0] + 8)):
        raise Reject("the proof does not pin one SHA-256 digest")
    words = []
    for h0, i in zip(SHA256_H0, at):
        f = claims[i]["fields"]
        rhs = _scalars(f["rhs"])
        if len(rhs) != 1 or len(f["xs"]["list"]) != 2:
            raise Reject("a SHA-256 output pin is not one word")
        w = (h0 - rhs[0]) % P
        if w >> 32:
            raise Reject("a SHA-256 output word is out of range")
        words.append(w)
    return b"".join(w.to_bytes(4, "big") for w in words)


def charged(claims):
    """(Sz, s_b, T, positions): the one revealed value, the sum of surprisals
    at `positions` (in the order summed) of the one InfoFinalizeClaim, whose
    sequence is T long."""
    fins = [c["fields"] for c in claims if c["op"] == "InfoFinalizeClaim"]
    if len(fins) != 1:
        raise Reject("the proof has %d surprisal claims, not 1" % len(fins))
    surprisal, s_b, seq = _var(fins[0]["surprisal"]), _scalar(fins[0]["s_b"]), _scalar(fins[0]["T"])
    if surprisal is None or s_b <= 0:
        raise Reject("the surprisal claim has no surprisal or scale")
    reveals = [c["fields"] for c in claims if c["op"] == "AddClaim" and not _is_none(c["fields"]["public_rhs"])]
    if len(reveals) != 1:
        raise Reject("the proof reveals %d values, not one sum" % len(reveals))
    r = reveals[0]
    if not (_is_none(r["b"]) and _is_none(r["c"])) or _scalar(r["length"]) != 1:
        raise Reject("the revealed value is not one variable")
    sz = _scalar(r["public_rhs"])
    if not 0 <= sz < P // 2:
        raise Reject("the revealed sum is negative")
    sums, terms = defaultdict(list), defaultdict(list)
    for c in claims:
        f = c["fields"]
        if c["op"] == "AddClaim" and _is_none(f["public_rhs"]):
            sums[_var(f["c"])].append(f)
        elif c["op"] == "EmbeddingLookupClaim":
            terms[_var(f["x"])].append(f)

    def position(v):
        t = terms.get(v, [])
        if len(t) != 1 or v in sums or _var(t[0]["E"]) != surprisal or _scalar(t[0]["d"]) != 1:
            raise Reject("a term of the revealed sum is not one surprisal")
        ids = _scalars(t[0]["token_ids"])
        if len(ids) != 1:
            raise Reject("a term of the revealed sum is not one position")
        return ids[0]

    positions, v, seen = [], _var(r["a"]), set()
    while v not in terms:                           # Sz = (...(s_p0 + s_p1) + ...) + s_pk, walked from the end
        s = sums.get(v, [])
        if len(s) != 1 or v in seen or _scalar(s[0]["length"]) != 1:
            raise Reject("the revealed value is not a chain of sums")
        seen.add(v)
        positions.append(position(_var(s[0]["b"])))
        v = _var(s[0]["a"])
    positions.append(position(v))
    positions.reverse()
    return sz, s_b, seq, positions


# --- verify_proof -------------------------------------------------------------

def _die_with_parent():
    try:                                            # Linux: verify_proof goes when this command is killed
        import ctypes
        ctypes.CDLL(None, use_errno=True).prctl(1, signal.SIGKILL)
    except (OSError, AttributeError):
        pass


def verify_proof(path, root_w, digest):
    exe = os.environ.get("LIGERO_VERIFY_PROOF")
    if not exe and os.environ.get("IL_VERINF"):
        exe = os.path.join(os.environ["IL_VERINF"], "verifier", "target", "release", "verify_proof")
    if not exe:
        raise Reject("verify_proof is not known: set LIGERO_VERIFY_PROOF, or IL_VERINF (deploy/site.sh)")
    try:
        done = subprocess.run([exe, path, root_w or "-", digest], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, text=True, errors="replace", preexec_fn=_die_with_parent)
    except OSError as e:
        raise Reject("verify_proof could not be run: %s" % e)
    if done.returncode == 0 and "rust_verify: ACCEPT" in done.stdout:   # the driver's rule
        return
    if done.returncode < 0:
        raise Reject("verify_proof was ended by signal %d" % -done.returncode)
    failed = [l.strip()[6:].strip() for l in done.stdout.splitlines() if l.strip().startswith("[XX ]")]
    raise Reject("verify_proof does not accept the proof (exit status %d%s)"
                 % (done.returncode, "; failed: " + failed[0] if failed else ""))


# --- the verdict --------------------------------------------------------------

def _value(values, name):
    v = values.get(name)
    if not isinstance(v, str) or not HEX32.match(v.lower()):
        raise Reject("the values have no %s" % name)
    return v.lower()


def driver():
    d = os.environ.get("ZKP_DRIVER") or "llama7b"
    if d not in DRIVERS:
        raise Reject("ZKP_DRIVER=%s is neither llama7b nor maverick" % d)
    return d


def enrolled_root():
    """The Maverick weight root of the enrolment: the first line of
    $IL_MAVERICK_ENROL/root. Only that file is read (the enrolment's other
    file holds the prover's seed)."""
    where = os.environ.get("IL_MAVERICK_ENROL")
    if not where:
        raise Reject("no enrolled weight root to hold the proof to: IL_MAVERICK_ENROL (deploy/site.sh) is not set")
    path = os.path.join(where, "root")
    try:
        with open(path) as f:
            line = f.readline().strip()
    except OSError as e:
        raise Reject("the enrolled weight root cannot be read (%s)" % e)
    if not HEX32.match(line):
        raise Reject("the enrolled weight root %s is not one line of 64 hex digits" % path)
    return line


def check(proof, values_path):
    """(U bits, tokens) of an accepted proof; Reject otherwise. The cheap
    checks first, verify_proof last."""
    trusted = enrolled_root() if driver() == "maverick" else None
    with open(values_path) as f:
        values = json.load(f)
    if not isinstance(values, dict):
        raise Reject("the values are not an object")
    h1_in, h1_out, h2 = _value(values, "H1_in"), _value(values, "H1_out"), _value(values, "H2")
    claims_doc, digest, root_w = read_proof(proof)
    if trusted is not None and root_w is None:
        raise Reject("the proof has no weight block, so no weight root to hold to the enrolled one")
    if trusted is not None and root_w != trusted:
        raise Reject("the proof's weight root is not the enrolled one")
    claims = claims_doc["claims"]
    ct_in, ct_out = ciphertexts(claims)
    if hashlib.sha256(ct_in).hexdigest() != h1_in:
        raise Reject("the proof's request ciphertext is not the one of H1_in")
    if hashlib.sha256(ct_out).hexdigest() != h1_out:
        raise Reject("the proof's response ciphertext is not the one of H1_out")
    if key_commit(claims).hex() != h2:
        raise Reject("the proof's key commitment is not H2")
    sz, s_b, seq, positions = charged(claims)
    r, n = len(ct_in) // 4, len(ct_out) // 4
    if seq != r + n or positions != list(range(r - 1, r + n - 1)):
        raise Reject("the proof charges positions %s of %d, not the response's %d..%d of %d"
                     % (_span(positions), seq, r - 1, r + n - 2, r + n))
    del claims, claims_doc
    verify_proof(proof, trusted or root_w, digest)
    return sz / (s_b * math.log(2.0)), len(positions)


def _span(positions):
    if positions == list(range(positions[0], positions[0] + len(positions))):
        return "%d..%d" % (positions[0], positions[-1])
    return "%d..%d (%d, not each once in a row)" % (min(positions), max(positions), len(positions))


def main(argv):
    if len(argv) != 2:
        print("zkp-verify: REJECT: the command line is not two files (usage: zkp-verify.py <proof> <values.json>)",
              file=sys.stderr)
        return 1
    try:
        u_bits, tokens = check(*argv)
    except Reject as e:
        print("zkp-verify: REJECT: %s" % e, file=sys.stderr)
        return 1
    except OSError as e:
        print("zkp-verify: REJECT: the files cannot be read (%s)" % e, file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, IndexError, AttributeError) as e:
        print("zkp-verify: REJECT: the proof or the values are not as expected (%s: %s)" % (type(e).__name__, e),
              file=sys.stderr)
        return 1
    except Exception as e:
        print("zkp-verify: REJECT: an error of zkp-verify.py's own (%s: %s)" % (type(e).__name__, e),
              file=sys.stderr)
        return 1
    print("U=%r tokens=%d" % (u_bits, tokens))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
