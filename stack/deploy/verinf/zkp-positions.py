#!/usr/bin/env python3
"""Where the unexplained information of a response comes from, position by
position: the terms of the bound VerInf's proof charges, without a proof.

    zkp-positions.py [--dry-run] <out-dir> <entry.json>[=<Sz>] ...

Each entry is one ilstack/export.py entry, as zkp-prove.py takes it (or any
JSON with its tokens_in and tokens_out). Only the token ids are used; ct_in
and ct_out (4 bytes a token) and H1_in and H1_out are checked when there.
No key material goes to the job. One GPU job (zkp-positions.sbatch, next to
this file, submitted with `sbatch --wait` through deploy/submit.sh: the
site's GPU partition, its node for proofs) runs, for each entry in a process of its own,
VerInf's forward pass over the request and response with the challenge
driver's settings (analysis/interlock_challenge.py: its UI_LM_SOUT, UI_LM_OW
and UI_S_C, its positions; s_b ZKP_S_B, default 64, as zkp-prove.py). That
is demo_llama7b.main with forward_only=True: the tape a proof is made of,
run by the engine, nothing proved. From the LM head's logits each scored
position's terms are computed with VerInf's own witness functions
(max_claim.max_compute, unexplained_info's tables, ui_claim.info_compute):
surprisal = z_o + b, in units of 1/s_b nat. Their sum is checked against
the Sz the forward pass itself computes for the proof's statement, the
per-position terms against the pass's own where it kept them, and the sum
against <Sz> when given.

For each entry, <out-dir>/<name>.positions.txt (name: the entry's file name
less .json): one line per scored position (i: the response token, t: the
position in the sequence, which predicts token t+1; the served token and the
proof model's top token, ids and texts; flip: yes when the served token's
gap to the top logit is above zero, tie when it is another token at the same
logit; gap_o, z_o, b, units and bits; rowgap, the largest gap of the row),
then a summary: positions, flips, positions above one unit, the sum, the
units above the minimum (one a position) split into flips and close calls,
and the largest gap against the range the proof takes (the prover's check
on gap_max, unexplained_info.prove_unexplained_info). Also there:
<name>.tokens.json, what the job got, and the job's log. A sum that differs
is a MISMATCH on stderr and in the file. Exit status 0 only when every
entry has its file and every check holds. Standard library only, but for
the job's part (--in-job, in VerInf's virtualenv).

Settings: ZKP_S_B (64); ZKP_TL, the job's time limit in minutes (default
20); ZKP_WORK, where the job's directory and logs/ go (default ~/zkp-work,
on the shared home). --dry-run writes the job's inputs to <out-dir> and
prints the submit.sh command; nothing is submitted.

ZKP_DRIVER=maverick (zkp-prove.py's; unset or llama7b: the above; any other
value is refused): Llama 4 Maverick from its 4-bit GGUF (IL_MAVERICK_GGUF),
with the driver of zkp-prove.sbatch's first step: demo/demo_maverick_full.py's
model (build_model, the tape a proof is made of) and its witness pass
(run_engine_pass, as --witness-only), nothing proved, no enrolment used. Each
entry in a process of its own: the pass streams the weights from the GGUF for
every entry (a pass takes one sequence), so the time per entry is about the
witness pass of a proof of that length. From the pass's logits and its own
terms (surprisal, gap_o and b of prove_unexplained_info, at the driver's s_b
4096, fixed: ZKP_S_B is refused) each scored position's line: the served and
the top token's ids (no texts), flip, gap_o, z_o, b, units, bits and rowgap;
then the summary: positions, the driver's greedy agreement (served token =
the top one), flips, the sum and U, the checks (the circuit's Sz against the
sum, the pass's gap_o against the logits', <Sz> when given), and the largest
gaps of any row, scored or not, against the range the proof takes (every gap
of every row in [0, gap_max), gap_max 2^20: 256 logits at the driver's scale
2^12). The job: 32 cores and 200G (zkp-prove.py's Maverick figures); ZKP_TL's
default 10 minutes and 10 an entry. A later packet's two entries
(export-challenged.py's c<I>-b<B>-s<S>.json and .before.json) given together
take one pass: a row's terms depend on the tokens up to it only, so the
.before entry's would be the first rows of the other's; it is left out of the
job (a line says so; it gets no file) and the packet's file splits the sum:
the challenged packet's U and the U before it.
"""
import hashlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
JOB = os.path.join(HERE, "zkp-positions.sbatch")
SUBMIT = os.path.join(os.path.dirname(HERE), "submit.sh")
MAVERICK_S_B = 1 << 12          # demo_maverick_full.py's UI s_b (its UI dict), fixed there


class Refused(Exception):
    pass


# --- the command (login node) -----------------------------------------------

def _tokens(entry, name):
    toks = entry.get(name)
    if not isinstance(toks, list) or not toks or not all(type(t) is int and 0 <= t < 1 << 32 for t in toks):
        raise Refused("its %s are not a list of token ids" % name)
    return toks


def job_input(entry, sz, s_b=None):
    """What the job gets for an entry: its token ids, s_b (ZKP_S_B's, default
    64, when not given) and the given Sz."""
    tin, tout = _tokens(entry, "tokens_in"), _tokens(entry, "tokens_out")
    for name, toks in (("in", tin), ("out", tout)):
        if "ct_" + name in entry:
            try:
                ct = bytes.fromhex(entry["ct_" + name])
            except (TypeError, ValueError):
                raise Refused("its ct_%s is not hex" % name)
            if len(ct) != 4 * len(toks):
                raise Refused("its ct_%s is %d bytes for %d tokens" % (name, len(ct), len(toks)))
            h1 = entry.get("H1_" + name)
            if h1 is not None and hashlib.sha256(ct).hexdigest() != h1:
                raise Refused("its ct_%s does not hash to its H1_%s" % (name, name))
    if s_b is None:
        s_b = int(os.environ.get("ZKP_S_B", "64"))
    return {"tokens_in": tin, "tokens_out": tout, "s_b": s_b, "sz": sz}


def _arg(a):
    path, sep, sz = a.rpartition("=")
    if sep and sz.isascii() and sz.isdigit() and path:
        return path, int(sz)
    return a, None


def _private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)


def main(argv):
    dry = "--dry-run" in argv
    args = [a for a in argv if a != "--dry-run"]
    if len(args) == 3 and args[0] == "--in-job":
        return in_job(args[1], args[2])
    if len(args) == 3 and args[0] == "--in-job-maverick":
        return in_job_maverick(args[1], args[2])
    if len(args) < 2:
        print("usage: zkp-positions.py [--dry-run] <out-dir> <entry.json>[=<Sz>] ...", file=sys.stderr)
        return 2
    driver = os.environ.get("ZKP_DRIVER") or "llama7b"
    if driver not in ("llama7b", "maverick"):
        print("zkp-positions: ZKP_DRIVER=%s is neither llama7b nor maverick" % driver, file=sys.stderr)
        return 1
    mav = driver == "maverick"
    if mav and os.environ.get("ZKP_S_B"):
        print("zkp-positions: ZKP_S_B is refused with ZKP_DRIVER=maverick: the Maverick driver's scale is its own (%d)"
              % MAVERICK_S_B, file=sys.stderr)
        return 1
    out_dir, inputs, names = os.path.abspath(args[0]), {}, set()
    for a in args[1:]:
        path, sz = _arg(a)
        name = base = os.path.basename(path)[:-5] if path.endswith(".json") else os.path.basename(path)
        n = 1
        while name in names:
            n += 1
            name = "%s-%d" % (base, n)
        names.add(name)
        try:
            with open(path) as f:
                inputs[name] = job_input(json.load(f), sz, MAVERICK_S_B if mav else None)
        except (OSError, ValueError, Refused) as e:
            print("zkp-positions: %s: refused: %s" % (path, e), file=sys.stderr)
            return 1
    if mav:
        for name in [n for n in inputs if n.endswith(".before")]:
            whole, before = inputs.get(name[:-len(".before")]), inputs[name]
            if (whole is not None and whole["tokens_in"] == before["tokens_in"]
                    and whole["tokens_out"][:len(before["tokens_out"])] == before["tokens_out"]
                    and len(whole["tokens_out"]) > len(before["tokens_out"])):
                whole["before"] = len(before["tokens_out"])
                del inputs[name]
                print("zkp-positions: %s: no pass of its own: its positions are the first %d of %s's, whose file "
                      "gives the U before the packet" % (name, whole["before"], name[:-len(".before")]),
                      file=sys.stderr)
    limit = os.environ.get("ZKP_TL", str(10 + 10 * len(inputs)) if mav else "20")
    if not (limit.isascii() and limit.isdigit() and int(limit) > 0):
        print("zkp-positions: ZKP_TL=%s is not a whole number of minutes above zero" % limit, file=sys.stderr)
        return 1
    os.makedirs(out_dir, exist_ok=True)
    for name in inputs:
        for suffix in (".positions.txt", ".tokens.json"):
            if os.path.lexists(os.path.join(out_dir, name + suffix)):
                print("zkp-positions: %s exists already" % os.path.join(out_dir, name + suffix), file=sys.stderr)
                return 1

    root = os.path.abspath(os.path.expanduser(os.environ.get("ZKP_WORK", "~/zkp-work")))
    logs = os.path.join(root, "logs")
    os.makedirs(logs, mode=0o700, exist_ok=True)
    work = tempfile.mkdtemp(prefix="positions-", dir=root)
    name_job = os.path.basename(work)
    log = os.path.join(logs, name_job + ".out")
    submit = [SUBMIT, JOB, "--wait", "--parsable", "--job-name=" + name_job, "--output=" + log, "--time=" + limit]
    if mav:
        submit += ["--cpus-per-task=32", "--mem=200G"]
    submit += ["--export=ALL,ZKP_DIR=%s,ZKP_APP=%s" % (work, HERE) + (",ZKP_DRIVER=maverick" if mav else "")]
    job = None

    def stop(signum, _frame):
        if job is not None and job.poll() is None:
            subprocess.run(["scancel", "--name=" + name_job], stdin=subprocess.DEVNULL)
        raise SystemExit(128 + signum)

    for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(s, stop)
    try:
        for name, inp in inputs.items():
            text = json.dumps(inp)
            _private(os.path.join(work, name + ".tokens.json"), text)
            _private(os.path.join(out_dir, name + ".tokens.json"), text)
        if dry:
            print("submit: " + " ".join(map(shlex.quote, submit)))
            return 0
        job = subprocess.Popen(submit, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        print("zkp-positions: job %s (%s), %d entr%s, log %s" % (job.stdout.readline().strip() or "?", name_job,
              len(inputs), "y" if len(inputs) == 1 else "ies", log), file=sys.stderr)
        job.stdout.read()
        status = job.wait()
        if os.path.isfile(log):
            shutil.copyfile(log, os.path.join(out_dir, name_job + ".log"))
        ok = status == 0
        if status:
            print("zkp-positions: the job failed (submit.sh exit status %d); log %s" % (status, log), file=sys.stderr)
        for name in inputs:
            res = os.path.join(work, name + ".positions.txt")
            if not os.path.isfile(res):
                print("zkp-positions: %s: no result" % name, file=sys.stderr)
                ok = False
                continue
            shutil.copyfile(res, os.path.join(out_dir, name + ".positions.txt"))
            with open(res) as f:
                lines = [ln for ln in f if ln.startswith("# ")]
            sys.stdout.write("".join("%s: %s" % (name, ln[2:]) for ln in lines if not ln.startswith("# columns")))
            for ln in lines:
                if "MISMATCH" in ln:
                    print("zkp-positions: %s: MISMATCH: %s" % (name, ln[2:].strip()), file=sys.stderr)
                    ok = False
        return 0 if ok else 1
    finally:
        shutil.rmtree(work, ignore_errors=True)


# --- the job's part (VerInf's virtualenv, from its prover/ directory) -------

def in_job(src, dest):
    """One entry's breakdown into `dest`; exit status 0 when every check
    holds, 3 when one does not (the file says which)."""
    import math
    import time
    from types import SimpleNamespace as NS

    t0 = time.time()
    with open(src) as f:
        inp = json.load(f)
    req, rsp, s_b, given = inp["tokens_in"], inp["tokens_out"], inp["s_b"], inp.get("sz")
    root = os.environ["IL_VERINF"]
    for sub in ("prover", "demo", "analysis"):         # the driver's order: demo ahead of prover
        sys.path.insert(0, os.path.join(root, sub))
    import numpy as np
    import torch
    import interlock_challenge as IC                  # module level: constants and helpers only
    import demo_llama7b as D
    import max_claim as MC
    import ui_claim as UC
    import unexplained_info as UI
    from tape import Tape

    # What the run's own circuit computes: the bound's settings (info), the
    # handles of its terms, and Sz as the forward pass leaves it.
    cap = {}
    run_ui, report_ui, prove_ui, run_pass = (D._run_unexplained_info, D._report_unexplained_info,
                                             UI.prove_unexplained_info, Tape.run_engine_pass)

    def run_ui_w(*a, **kw):
        Sz, info = run_ui(*a, **kw)
        cap["info"] = info
        return Sz, info

    def prove_ui_w(*a, **kw):
        Sz, h = prove_ui(*a, **kw)
        cap["h"], cap["Sz_var"] = h, Sz.var
        return Sz, h

    def run_pass_w(self, *a, **kw):
        keep, h = kw.get("keep"), cap.get("h")
        if h is not None and keep is not None and cap.get("Sz_var") in keep:      # the pass that computes Sz
            kw["keep"] = set(keep) | {h["surprisal"].var, h["gap_o"].var}
            cap["tape"] = self
        return run_pass(self, *a, **kw)

    def report_ui_w(tape, Sz, info, **kw):
        cap["Sz"] = int(tape.inputs[Sz.var].cpu().item())
        return report_ui(tape, Sz, info, **kw)

    D._run_unexplained_info, D._report_unexplained_info = run_ui_w, report_ui_w
    UI.prove_unexplained_info, Tape.run_engine_pass = prove_ui_w, run_pass_w

    # The driver's sequence, outputs and positions (interlock_challenge.py).
    full = req + rsp
    seq = len(full)
    out_tokens = full[1:] + [full[-1]]
    positions = list(range(len(req) - 1, seq - 1))
    model = os.environ["IL_MODEL"]
    logits = D.main(from_hf=model, num_layers=IC._n_layers(model), token_ids=full,
                    unexplained_info=True, ui_output_tokens=out_tokens, ui_positions=positions,
                    ui_lm_sout=IC.UI_LM_SOUT, ui_lm_ow=IC.UI_LM_OW, ui_s_c=IC.UI_S_C,
                    engine=True, lazy_weights=True, forward_only=True, ui_s_b=s_b)
    t_fwd = time.time() - t0
    info = cap.get("info")
    if info is None:
        raise SystemExit("zkp-positions: the forward pass made no bound (gap_max too large for the exp table)")

    # The terms, recomputed from the logits with VerInf's witness functions.
    T = seq
    l = logits.data.contiguous().view(-1)
    V = l.numel() // T
    ot = torch.tensor(out_tokens, dtype=torch.int64, device="cuda")
    Oi = torch.zeros(T, V, dtype=torch.int64, device="cuda")
    Oi[torch.arange(T, device="cuda"), ot] = 1
    mc = NS(l="l", O="O", A="A", Al="Al", vstar="vstar", gap="gap", neg_gap="neg_gap", Ogap="Ogap",
            gap_o="gap_o", T=T, V=V)
    mx = MC.max_compute(mc, {"l": l, "O": Oi.to(torch.uint64).reshape(-1)})
    del Oi
    gap = mx["gap"].view(torch.int64).view(T, V)
    gap_o = mx["gap_o"].view(torch.int64).clone()
    top = mx["A"].view(torch.int64).view(T, V).argmax(dim=1)
    del mx
    s_c, s_y, gap_max = info["s_c"], info["s_y"], info["gap_max"]
    k, K = UI.bound_scale_ratio(s_c, s_b), UI.pow_table_size(V, s_b)
    rowgap = gap.max(dim=1).values
    observed = int(rowgap.max())
    EXP = torch.from_numpy(UI.exp_table_values(gap_max, s_c, s_y).astype(np.int64)).cuda()
    e = EXP.index_select(0, gap.reshape(-1))
    del gap
    ic = NS(e="e", gap_o2="g2", b="b", pw="pw", a="a", d="d", dw=[], z_o="z_o", rem="rem", surprisal="s", zw=[],
            T=T, V=V, k=k, wb=12, s_y=s_y, s_b=s_b, K=K)
    r = UC.info_compute(ic, {"e": e.view(torch.uint64), "g2": (gap_o * gap_o).view(torch.uint64)})
    del e
    surp = r["s"].view(torch.int64).view(-1).cpu().tolist()
    z_o = r["z_o"].view(torch.int64).view(-1).cpu().tolist()
    b = r["b"].view(torch.int64).view(-1).cpu().tolist()
    gap_o, top, rowgap = gap_o.cpu().tolist(), top.cpu().tolist(), rowgap.cpu().tolist()

    # The pass's own terms, where it kept them.
    own = "not kept by the forward pass"
    tape, h = cap.get("tape"), cap.get("h")
    if tape is not None:
        cs, cg = tape.inputs.get(h["surprisal"].var), tape.inputs.get(h["gap_o"].var)
        if isinstance(cs, torch.Tensor) and isinstance(cg, torch.Tensor):
            cs = cs.contiguous().view(torch.int64).view(-1).cpu().tolist()
            cg = cg.contiguous().view(torch.int64).view(-1).cpu().tolist()
            bad = [t for t in positions if cs[t] != surp[t] or cg[t] != gap_o[t]]
            own = ("the same at all %d" % len(positions) if not bad else
                   "MISMATCH at %d position(s), first t=%d (pass: %d units, gap_o %d)"
                   % (len(bad), bad[0], cs[bad[0]], cg[bad[0]]))

    try:
        from transformers import AutoTokenizer
        tok = AutoTokenizer.from_pretrained(model, local_files_only=True)
        text = lambda i: json.dumps(tok.convert_ids_to_tokens(i), ensure_ascii=False)
    except Exception as ex:                     # texts are a convenience: the numbers stand without them
        print("zkp-positions: no token texts: %s" % ex, file=sys.stderr)
        text = lambda i: '"?"'

    ln2 = math.log(2.0)
    lines = ["# zkp-positions: request %d tokens, response %d, SEQ %d; %d scored positions (t %d..%d)"
             % (len(req), len(rsp), seq, len(positions), positions[0], positions[-1]),
             "# bound: s_b %d, s_c %d, s_y 2^%d, k %d, K %d, gap_max %d (largest gap %d), V %d, LM head s_out %d"
             % (s_b, s_c, s_y.bit_length() - 1, k, K, gap_max, info["observed_gap"], V, IC.UI_LM_SOUT),
             "# columns: i t served served_text top top_text flip gap_o z_o b units bits rowgap"]
    tot = flips = ties = above = ex_flip = ex_zo = ex_bflip = ex_close = n_close = 0
    for i, t in enumerate(positions):
        served, s = out_tokens[t], surp[t]
        flip = "yes" if gap_o[t] > 0 else ("tie" if served != top[t] else "no")
        lines.append("\t".join(map(str, (i, t, served, text(served), top[t], text(top[t]), flip, gap_o[t], z_o[t],
                                         b[t], s, "%.4f" % (s / (s_b * ln2)), rowgap[t]))))
        tot += s
        above += s > 1
        if flip == "yes":
            flips += 1
            ex_flip += s - 1
            ex_zo += z_o[t]
            ex_bflip += b[t] - 1
        else:
            ties += flip == "tie"
            ex_close += s - 1
            n_close += s > 1
    checks = []
    sz = cap.get("Sz")
    checks.append("circuit Sz %s: %s" % (sz, "MATCH" if sz == tot else "MISMATCH"))
    checks.append("given Sz %s" % ("%d: %s" % (given, "MATCH" if given == tot else "MISMATCH")
                                    if given is not None else "none"))
    checks.append("per position %s" % own)
    if observed != info["observed_gap"]:
        checks.append("largest gap MISMATCH: %d here, %d in the pass" % (observed, info["observed_gap"]))
    # The range the proof takes: prove_unexplained_info asserts
    # ((gap_max-1)^2 + k-1)//k < 2^Z_O_BITS; the exp table takes gap_max
    # of at most 26 bits (demo_llama7b._run_unexplained_info); gap_max is
    # the largest gap + 2 (from the run's data).
    gm_ok = min(math.isqrt(k * ((1 << UC.Z_O_BITS) - 1)) + 1, (1 << 26) - 1)
    lim = gm_ok - 2
    where = rowgap.index(observed)
    go_max = max(gap_o[t] for t in positions)
    lines += ["# summary: %d positions, %d flips (%d ties), %d above one unit; sum %d units = %.4f bits"
              % (len(positions), flips, ties, above, tot, UI.bound_bits(tot, s_b=s_b)),
              "# checks: " + "; ".join(checks),
              "# above the minimum (1 unit a position): %d units: flips %d (z_o %d, b above 1 %d), "
              "close calls %d at %d positions" % (tot - len(positions), ex_flip, ex_zo, ex_bflip, ex_close, n_close),
              "# largest gap %d at t=%d (%s), gap_max %d; the range takes gap_max up to %d (Z_O_BITS %d, k %d), "
              "a largest gap up to %d: %.1f%% of it; largest served gap %d (z_o %d, below 2^%d)"
              % (observed, where, "scored" if where in positions else "not scored", gap_max, gm_ok, UC.Z_O_BITS, k,
                 lim, 100.0 * observed / lim, go_max, -(-go_max * go_max // k), UC.Z_O_BITS),
              "# time: forward pass %.0f s, all %.0f s" % (t_fwd, time.time() - t0)]
    with open(dest + ".part", "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(dest + ".part", dest)
    print("\n".join(ln for ln in lines if ln.startswith("# ")), flush=True)
    bad = [c for c in checks if "MISMATCH" in c]
    for c in bad:
        print("zkp-positions: MISMATCH: " + c, file=sys.stderr)
    return 3 if bad else 0


# --- Maverick (ZKP_DRIVER=maverick): the job's part, one entry a process ----

def maverick_report(req, rsp, positions, top, gap_served, gap_o, surp, b, rowgap, sz, given, *, ui, scale, times,
                    before=None):
    """One entry's positions file (its lines) and the checks that failed, from
    the witness pass's numbers, all plain ints and lists indexed by the row t
    of the sequence (0..T-1): top, the row's top token (the driver's argmax);
    gap_served, the served token's gap to the top logit from the logits;
    gap_o, surp and b, the pass's own terms; rowgap, the row's largest gap.
    sz is the circuit's Sz, given the caller's or None; ui the driver's bound
    settings (s_c, s_y, s_b, gap_max), scale the logits' (2^12); times
    (build, pass, all) in seconds and the pass's peak GPU bytes. before: the
    response tokens ahead of the challenged packet (its .before entry's), when
    known: the packet's U and the U before it, split at that position (a row
    depends on the tokens up to it only, so the .before entry's own pass would
    give its rows' terms)."""
    import math
    ids = list(req) + list(rsp)
    T = len(ids)
    out_tokens = ids[1:] + [ids[-1]]
    s_b, gap_max = ui["s_b"], ui["gap_max"]
    per_bit = s_b * math.log(2.0)
    lg2 = lambda v: v.bit_length() - 1
    lines = ["# zkp-positions (maverick): request %d tokens, response %d, T %d; %d scored positions (t %d..%d)"
             % (len(req), len(rsp), T, len(positions), positions[0], positions[-1]),
             "# bound: the Maverick driver's s_b %d, s_c 2^%d, s_y 2^%d, gap_max 2^%d; logits at scale 2^%d"
             % (s_b, lg2(ui["s_c"]), lg2(ui["s_y"]), lg2(gap_max), lg2(scale)),
             "# columns: i t served top flip gap_o z_o b units bits rowgap"]
    tot = flips = ties = agree = 0
    for i, t in enumerate(positions):
        served, s = out_tokens[t], surp[t]
        flip = "yes" if gap_o[t] > 0 else ("tie" if served != top[t] else "no")
        lines.append("\t".join(map(str, (i, t, served, top[t], flip, gap_o[t], s - b[t], b[t], s,
                                         "%.4f" % (s / per_bit), rowgap[t]))))
        tot += s
        agree += served == top[t]
        flips += flip == "yes"
        ties += flip == "tie"
    checks = ["circuit Sz %d: %s" % (sz, "MATCH" if sz == tot else "MISMATCH"),
              "given Sz %s" % ("%d: %s" % (given, "MATCH" if given == tot else "MISMATCH")
                               if given is not None else "none")]
    off = [t for t in positions if gap_o[t] != gap_served[t]]
    checks.append("gap_o: the pass's and the logits' the same at all %d" % len(positions) if not off else
                  "gap_o MISMATCH at %d position(s), first t=%d (pass %d, logits %d)"
                  % (len(off), off[0], gap_o[off[0]], gap_served[off[0]]))
    dear = sorted(positions, key=lambda t: (-surp[t], t))[:5]
    wide = sorted(range(T), key=lambda t: (-rowgap[t], t))[:3]
    lim = gap_max - 1                     # every gap of every row in [0, gap_max): max_gap's range, the EXP table's
    where = lambda t: "scored" if positions[0] <= t <= positions[-1] else "not scored"
    g_o = max(positions, key=lambda t: (gap_served[t], -t))
    build, run, total, peak = times
    lines += ["# summary: %d positions, %d top-token matches (the driver's greedy agreement), %d flips (%d ties); "
              "sum %d units = %.1f bits, %.4f bits a token" % (len(positions), agree, flips, ties, tot, tot / per_bit,
                                                                tot / per_bit / len(positions)),
              "# checks: " + "; ".join(checks),
              "# dearest positions: " + ", ".join("t=%d %d units (%s)" % (t, surp[t], "flip" if gap_o[t] > 0 else
                                                                           "top token") for t in dear),
              "# largest gap %d at t=%d (%s) = %.2f logits; the range takes gaps up to %d = %.2f logits: %.1f%% of it%s;"
              " next %s; largest served gap %d at t=%d (%.2f logits)"
              % (rowgap[wide[0]], wide[0], where(wide[0]), rowgap[wide[0]] / scale, lim, lim / scale,
                 100.0 * rowgap[wide[0]] / lim, ", OUT OF RANGE" if rowgap[wide[0]] > lim else "",
                 ", ".join("%d at t=%d (%s)" % (rowgap[t], t, where(t)) for t in wide[1:]),
                 gap_served[g_o], g_o, gap_served[g_o] / scale)]
    if before:
        pk, ahead = positions[before:], sum(surp[t] for t in positions[:before])
        u = sum(surp[t] for t in pk)
        lines.append("# the challenged packet: response tokens %d..%d (%d, t %d..%d): %d units = %.1f bits, %.4f bits a "
                     "token; the %d before it (its .before entry's): %d units = %.1f bits, %.4f bits a token"
                     % (before, len(rsp) - 1, len(pk), pk[0], pk[-1], u, u / per_bit, u / per_bit / len(pk), before,
                        ahead, ahead / per_bit, ahead / per_bit / before))
    lines.append("# time: build %.0f s, witness pass %.0f s (peak GPU %.1f GB), all %.0f s"
                 % (build, run, peak / 1e9, total))
    return lines, [c for c in checks if "MISMATCH" in c]


def in_job_maverick(src, dest):
    """One entry's positions into `dest` with the Maverick driver's model and
    witness pass (zkp-prove.sbatch's step 1, keeping the terms it needs);
    exit status 0 when every check holds, 3 when one does not."""
    import time
    t0 = time.time()
    with open(src) as f:
        inp = json.load(f)
    req, rsp, given, before = inp["tokens_in"], inp["tokens_out"], inp.get("sz"), inp.get("before")
    sys.path.insert(0, os.path.join(os.environ["IL_VERINF"], "demo"))
    import torch
    import demo_maverick_full as M                       # first: it puts prover/ on the path
    import admission
    from max_claim import to_signed
    from tape import Tape

    admission.check_config(M.CFG, allow_dev=True)       # as the driver with --witness-only
    torch.manual_seed(7)                                 # the driver's
    T, V = len(req) + len(rsp), 202048                   # V and the shapes below: the driver's defaults
    tape = Tape(M.CFG, silu_config=M.SILU_CFG, lazy=True)
    logits, Sz, h, positions = M.build_model(tape, os.environ["IL_MAVERICK_GGUF"], req, rsp, V=V, d=5120,
                                             n_layers=48, E=128, d_ff=8192)
    t_build = time.time() - t0
    torch.cuda.reset_peak_memory_stats()
    t1 = time.time()
    terms = (h["surprisal"].var, h["gap_o"].var, h["b"].var)
    live = tape.run_engine_pass(free_intermediates=True, keep={logits.var, Sz.var, *terms})
    t_pass = time.time() - t1
    peak = torch.cuda.max_memory_allocated()
    lg = to_signed(live[logits.var].reshape(-1)).view(T, V)
    ids = req + rsp
    served = torch.tensor(ids[1:] + [ids[-1]], dtype=torch.int64, device=lg.device)
    vmax = lg.max(dim=1).values
    rows = torch.arange(T, device=lg.device)
    top = lg.argmax(dim=1).cpu().tolist()
    gap_served = (vmax - lg[rows, served]).cpu().tolist()
    rowgap = (vmax - lg.min(dim=1).values).cpu().tolist()
    del lg
    surp, gap_o, b = (live[v].contiguous().view(torch.int64).view(-1).cpu().tolist() for v in terms)
    sz = int(live[Sz.var].cpu()[0])
    lines, bad = maverick_report(req, rsp, positions, top, gap_served, gap_o, surp, b, rowgap, sz, given, ui=M.UI,
                                 scale=M.S, times=(t_build, t_pass, time.time() - t0, peak), before=before)
    with open(dest + ".part", "w") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(dest + ".part", dest)
    print("\n".join(ln for ln in lines if ln.startswith("# ")), flush=True)
    for c in bad:
        print("zkp-positions: MISMATCH: " + c, file=sys.stderr)
    return 3 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
