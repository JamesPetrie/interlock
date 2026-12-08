"""The ZKP hook: a proof of a challenged exchange, made behind the frontend
and checked on the verifier's side. Both ends run a command; what a proof
is, ilstack does not know.

The prover's side (`Prover`). The verifier sends a position, a bucket and a
slot in the output direction, and nothing else. The frontend builds the
opening, exports the exchange at that position (`export`) and runs the
prover command on each entry:

    <prover command> <entry.json> <proof-out>

The command writes the proof to <proof-out>, a path that does not exist
yet, and exits 0. It runs once when the challenged packet is the first of
its response, and twice when it is a later one: on the entry with the
response up to and including that packet, then on the entry with the
response before it. The reply is ready when the last run has ended: the
opening with the two packet lists (`verifier.Chain`) and the proof or
proofs, or the opening with the error when a proof is missing. An empty
slot has nothing to prove, and its reply, the opening alone, is ready at
once. When the challenged packet, or a packet it refers to, does not open
under its certificate (`verifier.NotOpened`), the reply says so instead,
with the reason and nothing else: at once when the opening does not open,
in place of the proofs when a packet of the lists does not. Challenges are
taken in the order sent, each run of the command in a thread of its own,
`workers` runs at once: with one, the runs go one after the other and the
second of two is not made when the first made no proof; with more, the
entries of a challenge run side by side, and so do those of the challenges
after it, and when one of two makes no proof the other is stopped. An
entry holds key material, one pair's and never the master secret: it is
written for its owner only and removed when the command returns. A verifier
is told that the command failed, never what it printed.

The verifier's side (`check_proof`). The verify command gets a proof and
the values the verifier holds for it: the hashes of the request's and the
response's ciphertext and the KEY_COMMIT, all from the packet lists it has
checked and joined itself (`Verifier.check_chain`), and the model hash.

    <verify command> <proof> <values.json>      {"H1_in", "H1_out", "H2", "model_hash"}

A proof is its input commitments, U, and the check that it verifies on
them: the command accepts it with exit status 0 and U on its standard
output, the last line of the form

    U=<bits> tokens=<n>

with the bits summed over the n tokens charged; `tokens=` may be left out.
Exit status 0 without U is a rejection, like any other status but one:
NO_VERDICT says the command could not check the proof (a tool it needs is
missing, the job it runs the check in ended without one), and neither
accepts nor rejects. Nor does a command that cannot be started, ends by a
signal or runs out of time. `check_proof` raises `NoVerdict` then, and
`ilstack verify` ends with an error and charges nothing for that packet.
With two proofs the command runs on each, and the challenged packet's U is
the first proof's less the second's (`difference`, with what that assumes).
"""
from __future__ import annotations

import json
import logging
import math
import os
import queue
import re
import secrets
import subprocess
import threading
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field

from . import packet as P
from .export import ExportError, Unopenable, entries, find, write_entry
from .log import Log
from .verifier import NotOpened, bits, build_chain, build_opening

log = logging.getLogger(__name__)


# --- prover side -------------------------------------------------------------

class Busy(Exception):
    """Too many proofs waiting."""


@dataclass
class _Run:
    """One run of the prover command, on one entry of a challenge."""
    entry: dict
    before: bool                        # the entry of the response before the packet
    proof: str | None = None
    error: str | None = None            # what the verifier is told; None with a proof, or for a stopped run
    whole: bool = False                 # the error is said as it is, without naming the entry
    stopped: bool = False               # not run, or ended, because the other entry made no proof
    child: subprocess.Popen | None = None


@dataclass
class _Job:
    id: str
    bucket: int
    slot: int
    opening: dict
    done: bool = False
    chain: dict | None = None           # the two packet lists; there with the proofs
    proofs: list[str] = field(default_factory=list)     # the proof files: with the challenged packet, then before it
    sizes: list[int] = field(default_factory=list)
    error: str | None = None
    not_opened: NotOpened | None = None     # a packet of the lists does not open: the reply is that alone
    runs: list[_Run] = field(default_factory=list)      # while the proofs are being made
    left: int = 0                       # runs not ended yet
    failed: bool = False                # a run made no proof

    def reply(self) -> dict:
        if self.not_opened is not None:
            return {"id": self.id, "status": "done", **self.not_opened.to_json()}
        sizes = self.sizes + [None, None]
        return {"id": self.id, "status": "done", "opening": self.opening, "chain": self.chain,
                "proof_bytes": sizes[0], "proof_before_bytes": sizes[1], "error": self.error}


class Prover:
    def __init__(self, params: P.Params, log_: Log, command: list[str], directory: str,
                 timeout: float | None = 3600.0, keep: int = 8, backlog: int = 16, workers: int = 1):
        """`log_`: the frontend's log, with the pairs' key material the
        exports take. `command`: the prover command, as an argument list. `directory`:
        where entries and proofs are written. `timeout`: how long one run
        of the command may take. `keep`: how many finished replies stay
        available, with their proofs. `backlog`: how many proofs may wait.
        `workers`: how many runs of the command go at once."""
        if workers < 1:
            raise ValueError("a prover runs at least one command at a time")
        self.params, self.log, self.command, self.directory = params, log_, command, directory
        self.timeout, self.keep, self.backlog, self.workers = timeout, keep, backlog, workers
        os.makedirs(directory, mode=0o700, exist_ok=True)
        self._jobs: OrderedDict[str, _Job] = OrderedDict()
        self._lock = threading.Lock()
        self._queue: queue.Queue[_Job | None] = queue.Queue()
        self._turns = threading.BoundedSemaphore(workers)      # a run holds one from its start to its job's bookkeeping
        self._runs = threading.Lock()                           # starting, stopping and ending runs
        self._children: set[subprocess.Popen] = set()
        self._closed = False
        self.counted: Callable[[], None] | None = None     # called for each reply that does not open its position
        threading.Thread(target=self._work, name="prover", daemon=True).start()

    def submit(self, bucket: int, slot: int) -> dict:
        """A challenged position: the reply so far (see `reply`). `Busy`
        when too many proofs wait. Reads the log: call it off the event
        loop."""
        op = build_opening(self.params, self.log, P.OUTBOUND, bucket, slot)
        if isinstance(op, NotOpened):                               # the whole reply, nothing kept
            self._count()
            return _Job(secrets.token_hex(8), bucket, slot, {}, True, not_opened=op).reply()
        job = _Job(secrets.token_hex(8), bucket, slot, op.to_json())
        if op.hit.index is None:                                    # no packet: the whole reply, nothing kept
            return job.reply()
        with self._lock:
            if self._queue.qsize() >= self.backlog:
                raise Busy(f"{self.backlog} proofs are waiting already")
            self._jobs[job.id] = job
            self._queue.put(job)
        return {"id": job.id, "status": "pending"}

    def reply(self, id: str) -> dict | None:
        """{"id", "status": "pending"} while the proofs are being made, then
        {"id", "status": "done", "opening", "chain", "proof_bytes",
        "proof_before_bytes", "error"}: the two packet lists
        (`verifier.Chain`) or None, the size of the proof with the
        challenged packet or None, the size of the proof of the response
        before it (a later packet of a response) or None, and the error or
        None. When a packet does not open, {"id", "status": "done",
        "not_opened"} with the reason (`verifier.NotOpened`) instead. None
        for an unknown id."""
        with self._lock:
            job = self._jobs.get(id)
            if job is None:
                return None
            return job.reply() if job.done else {"id": id, "status": "pending"}

    def proof(self, id: str, before: bool = False) -> str | None:
        """A proof file of a finished reply, if it has that one: the proof
        with the challenged packet, or the one of the response before it."""
        with self._lock:
            job = self._jobs.get(id)
            if job is None or not job.done or len(job.proofs) <= before:
                return None
            return job.proofs[before]

    def close(self) -> None:
        with self._runs:
            self._closed = True
            for child in self._children:
                if child.poll() is None:
                    child.terminate()
        self._queue.put(None)

    def _work(self) -> None:
        """The challenges in the order sent: each one's export once a turn
        is free, then a run of the command per entry, each with a turn of
        its own."""
        while True:
            job = self._queue.get()
            if job is None or self._closed:
                return
            self._turns.acquire()
            if self._closed:
                self._turns.release()
                return
            try:
                chain, made, error = self._export(job)
            except Exception:
                log.exception("challenge %s: bucket %d slot %d", job.id, job.bucket, job.slot)
                chain, made, error = None, [], "the prover failed"
            if not made:
                self._finish(job, chain, [], error)
                self._turns.release()
                continue
            job.chain = chain
            job.runs = [_Run(entry, entry["proof"] == "before") for entry in made]   # with the packet, then before it
            job.left = len(job.runs)
            for k in range(len(job.runs)):
                if k:
                    self._turns.acquire()
                threading.Thread(target=self._entry, args=(job, job.runs[k]), name="prover", daemon=True).start()

    def _entry(self, job: _Job, run: _Run) -> None:
        """One entry's run, with its turn, which it gives back once the
        reply is finished when it is the last."""
        try:
            try:
                run.proof, run.error = self._run(job, run)
            except Exception:
                log.exception("challenge %s: bucket %d slot %d", job.id, job.bucket, job.slot)
                run.error, run.whole = "the prover failed", True
            with self._runs:
                if run.error is not None and not run.stopped:     # a proof of two is no proof without the other
                    job.failed = True
                    for other in job.runs:
                        if other is not run and other.child is not None and other.child.poll() is None:
                            other.stopped = True
                            other.child.terminate()
                job.left -= 1
                last = job.left == 0
            if last:
                self._finish(job, *self._outcome(job))
        finally:
            self._turns.release()

    @staticmethod
    def _outcome(job: _Job) -> tuple[dict | None, list[str], str | None]:
        """The runs' results as a reply: the proofs, or the error of the
        first entry that made none, with no proof left behind."""
        failed = [r for r in job.runs if r.error is not None and not r.stopped]
        if not failed:
            return job.chain, [r.proof for r in job.runs], None
        for r in job.runs:
            _remove(r.proof)
        first = failed[0]
        return None, [], first.error + (", for the response before the packet" if first.before and not first.whole else "")

    def _finish(self, job: _Job, chain: dict | NotOpened | None, proofs: list[str], error: str | None) -> None:
        unopened = chain if isinstance(chain, NotOpened) else None
        sizes = [os.path.getsize(p) for p in proofs]
        with self._lock:
            job.chain, job.proofs, job.sizes, job.error = None if unopened else chain, proofs, sizes, error
            job.not_opened, job.done, job.runs = unopened, True, []
            finished = [j for j in self._jobs.values() if j.done]
            for old in finished[:max(0, len(finished) - self.keep)]:       # proofs are large: the oldest go
                del self._jobs[old.id]
                for path in old.proofs:
                    _remove(path)
        if unopened:
            self._count()
        log.info("challenge %s: bucket %d slot %d: %s", job.id, job.bucket, job.slot,
                 f"not opened: {unopened.reason}" if unopened else
                 error or " and ".join(f"proof of {n} bytes" for n in sizes))

    def _count(self) -> None:
        if self.counted is not None:
            self.counted()

    def _export(self, job: _Job) -> tuple[dict | NotOpened | None, list[dict], str | None]:
        """(the packet lists, the entries to prove: with the challenged
        packet, then before it, None), (None, [], what the verifier is told)
        or, when a packet of the lists does not open, (`NotOpened`, [], None)."""
        try:
            exchange = find(self.log, job.bucket, job.slot)
        except Unopenable as e:
            return NotOpened(str(e)), [], None
        except ExportError as e:
            return None, [], f"no export: {e}"
        if exchange is None:
            return None, [], "no export: no packet at the position"
        chain = build_chain(self.params, self.log, [p.id for p in exchange.response], [p.id for p in exchange.request])
        if isinstance(chain, NotOpened):
            return chain, [], None
        try:
            made = entries(self.log, exchange)
        except ExportError as e:
            return None, [], f"no export: {e}"
        return chain.to_json(), made, None

    def _run(self, job: _Job, run: _Run) -> tuple[str | None, str | None]:
        """One run of the prover command: (the proof file, None) or (None,
        what the verifier is told); (None, None) when it is not made, as the
        other entry made no proof."""
        name = job.id + (".before" if run.before else "")
        entry_path = os.path.join(self.directory, name + ".entry.json")
        proof_path = os.path.join(self.directory, name + ".proof")
        write_entry(entry_path, run.entry)
        child = None
        try:
            with self._runs:                                    # not started once stopped or closed
                if job.failed:
                    run.stopped = True
                    return None, None
                if self._closed:
                    return None, "the prover is shutting down"
                child = run.child = subprocess.Popen(self.command + [entry_path, proof_path], stdin=subprocess.DEVNULL)
                self._children.add(child)
            try:
                status = child.wait(self.timeout)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
                status = None
        except OSError as e:
            log.error("prover command %s: %s", self.command, e)
            return None, "the prover command could not be run"
        finally:
            if child is not None:
                with self._runs:
                    self._children.discard(child)
            _remove(entry_path)
        if status == 0 and os.path.isfile(proof_path):
            return proof_path, None
        _remove(proof_path)
        if status is None:
            return None, f"the prover command did not end in {self.timeout:g} s"
        return None, f"the prover command failed (exit status {status})" if status else "the prover command wrote no proof"


def _remove(path: str | None) -> None:
    if path is not None:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


# --- verifier side -----------------------------------------------------------

_U = re.compile(r"U=(\S+)(?:\s+tokens=(\d+))?\s*")
NO_VERDICT = 75                         # the verify command's exit status for no verdict (sysexits' EX_TEMPFAIL)


class NoVerdict(Exception):
    """The verify command did not check the proof; the message says why."""


@dataclass
class Verdict:
    accepted: bool
    status: int | None = None           # the verify command's exit status
    u_bits: float | None = None         # U, summed over `tokens`; there whenever the proof is accepted
    tokens: int | None = None
    problem: str = ""                   # why it is rejected, when not by the exit status
    of_two: bool = False                # the verdict on two proofs, U their difference (`difference`)

    def __post_init__(self):
        if self.accepted and self.u_bits is None:
            raise ValueError("an accepted proof has a U")

    def __str__(self) -> str:
        if not self.accepted:
            return f"proof REJECTED ({self.problem or f'exit status {self.status}'})"
        said = "2 proofs ACCEPTED" if self.of_two else "proof ACCEPTED"
        said += f", U {bits(self.u_bits)}"
        if self.tokens:
            said += f" over {self.tokens} tokens ({self.u_bits / self.tokens:.4f} bits/token)"
        return said + (" as the difference of the two, ASSUMING the second proof's U is not overstated" if self.of_two else "")


def check_proof(command: list[str], proof: str, values: dict, timeout: float | None = None) -> Verdict:
    """Run the verify command on a proof file with the verifier's values,
    written next to the proof as <proof>.values.json. NoVerdict when the
    command gives none."""
    values_path = proof + ".values.json"
    with open(values_path, "w") as f:
        json.dump(values, f)
    try:
        done = subprocess.run(command + [proof, values_path], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              text=True, errors="replace", timeout=timeout)
    except OSError as e:
        raise NoVerdict(f"the verify command could not be run: {e}") from None
    except subprocess.TimeoutExpired:
        raise NoVerdict(f"the verify command did not end in {timeout:g} s") from None
    if done.returncode == NO_VERDICT:
        raise NoVerdict(f"the verify command gave no verdict (exit status {NO_VERDICT}; its standard error says why)")
    if done.returncode < 0:
        raise NoVerdict(f"the verify command was ended by signal {-done.returncode}")
    if done.returncode != 0:
        return Verdict(False, done.returncode)
    u_bits, tokens = _read_u(done.stdout)
    if u_bits is None:
        return Verdict(False, 0, problem="the verify command reported no U")
    return Verdict(True, 0, u_bits, tokens)


def difference(challenged: Verdict, before: Verdict) -> Verdict:
    """The verdict on a packet that is not the first of its response, from
    its two proofs: `challenged`, over the response up to and including the
    packet, and `before`, over the response before it. Both have to be
    accepted. The packet's U and token count are the first proof's less the
    second's."""
    if not challenged.accepted:
        return challenged
    if not before.accepted:
        return Verdict(False, before.status,
                       problem=f"the proof of the response before the packet: {before.problem or f'exit status {before.status}'}")
    # BIG TODO, MUST BE FIXED (stack/docs/verinf_open_points.md, point 11): this difference is sound only
    # if the prover does not overstate the U of the second proof (`before`), and for now we simply
    # ASSUME it does not. A proof's U is an upper bound: the proof stops the prover from understating
    # it, and overstating it normally only costs the prover. Here an overstated `before.u_bits`
    # LOWERS what the challenged packet is charged. The proof leaves that room (one term of each
    # token's cost is checked from below only). The fix is one proof that charges only the
    # challenged packet's positions, or that term checked from both sides.
    u_bits = max(0.0, challenged.u_bits - before.u_bits)
    tokens = None
    if challenged.tokens is not None and before.tokens is not None and challenged.tokens > before.tokens:
        tokens = challenged.tokens - before.tokens
    return Verdict(True, 0, u_bits, tokens, of_two=True)


def _read_u(output: str) -> tuple[float | None, int | None]:
    for line in reversed(output.splitlines()):
        m = _U.fullmatch(line.strip())
        if m:
            try:
                bits = float(m.group(1))
            except ValueError:
                return None, None
            if not math.isfinite(bits) or bits < 0:
                return None, None
            return bits, int(m.group(2)) if m.group(2) else None
    return None, None
