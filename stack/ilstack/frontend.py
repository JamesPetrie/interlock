"""The frontend node's core: token ids in, token ids out, everything between
done by the stages below.

A completion takes a fresh pair key, splits the prompt's tokens into
payloads (never ending a packet but the last right after the generation
prompt, see `messages.Format`), encrypts them, and hands them to the
dispatcher with the pair as their tag. The response is complete on EOS or at
the deployment's max_new_tokens; a caller's smaller limit is applied here,
by cutting. With the format's `packet_tokens` the response's packets go on
past its end, and what follows the first ending token is cut here as well,
before the caller's limit. The
response's packets reference the request's last packet, so the assembler
finds the pair, and so the key, through the dispatcher's tags. A request the
interlock dropped (the sync says so) or that gets no answer in time is sent
again under a new pair, a bounded number of times; what the frontend learns
either way it counts. One the sender refused (a packet never sent: no lock,
or too late) goes again the same way without using one of those times, up
to `REFUSALS` refusals; past that a refusal counts like a loss. Compute
sends no error responses, so an engine
failure shows up here as a timeout and, after the retries, `NoAnswer`. Once
the pacer process has exited, every request, waiting or new, fails at once
with `PacerGone`, a `NoAnswer`. Each answered exchange is logged with its
request's and its response's packet positions, as BUCKET:SLOT, the form
`ilstack verify --position` takes.

Every certificate that arrives is audited against the log: if the log does
not reproduce it, the interlock dropped something the sync did not reveal,
and a challenge into that interval would fail. When the sender left
suspects in that interval (packets whose send returned after their bucket
closed), the audit tries the certificate without them, a few tries at a
time between the event loop's
other work (`verifier.Search`), one certificate after the other; the ones it
was missing are lost after all and their requests go again at once (a
workaround for VM host stalls, see `Dispatcher`). What no suspect explains
is counted. An opening waits until the certificates that have arrived are
settled (`settled`).

The verifier's nonce goes out at once as a nonce packet, in no bucket; the
certificate that echoes it comes back through the dispatcher.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass

from . import messages as M, packet as P
from .assembly import Assembler, encrypt
from .crypto import Pair, PairKeys
from .dispatcher import REFUSALS, Dispatcher, NonceSent
from .log import Log
from .messages import Format
from .verifier import Search, TooManySuspects, audit

log = logging.getLogger(__name__)

PACER_GONE = "the pacer process is gone: nothing can be sent"
LAG_PROBE = 0.010              # s: the sleep of the task that measures how late the event loop wakes it (`lag_stats`)


class Lost(Exception):
    """The interlock dropped a packet of the request."""


class Refused(Exception):
    """The sender did not send a packet of the request (no lock, or too late)."""


class NoAnswer(Exception):
    """No response came back, retries included."""


class PacerGone(NoAnswer):
    """The pacer process has exited: nothing can be sent, a retry included."""


class NoEcho(TimeoutError):
    """No certificate echoed the nonce in time; the message says whether the
    nonce left at all."""


def _lag(n: int, total: float, worst: float, prefix: str = "") -> dict:
    """`Frontend.lag_stats`' figures for wake-ups that came `total` s late in all, `worst` s at most."""
    return {prefix + "n": n, prefix + "mean_us": round(total / n * 1e6) if n else None,
            prefix + "max_us": round(worst * 1e6) if n else None}


def _no_echo(sent: NonceSent) -> str:
    if sent.left is not None:
        return f"no certificate echoed the nonce in time (it left in bucket {sent.left})"
    return "the nonce never left the sender: none reported sent"


@dataclass(eq=False)
class _Pending:
    pair: Pair
    future: asyncio.Future


@dataclass
class FrontendStats:
    completions: int = 0
    retries: int = 0                   # sends again that used one of `retries`: after a loss, a timeout, or a refusal
                                       # past REFUSALS
    lost: int = 0                      # sends of a request the interlock dropped a packet of (the sync or the audit)
    refused: int = 0                   # sends of a request the sender did not send whole; the first REFUSALS of a
                                       # request go again without using a retry
    timeouts: int = 0
    failures: int = 0
    unknown_responses: int = 0
    certificates_ok: int = 0
    certificates_mismatched: int = 0   # not matched: what no suspect explains, and the unsettled ones
    certificates_unsettled: int = 0    # of those, too many suspects to try
    certificates_resolved: int = 0     # matched once suspects the interlock did not take were dropped
    not_opened: int = 0                # challenges answered without an opening (`verifier.NotOpened`), proofs' too


class Frontend:
    def __init__(self, params: P.Params, dispatcher: Dispatcher, keys: PairKeys, log_: Log,
                 fmt: Format, timeout: float = 60.0, retries: int = 3, tunnel=None):
        self.params, self.dispatcher, self.keys, self.log, self.fmt = params, dispatcher, keys, log_, fmt
        self.timeout, self.retries = timeout, retries
        self.tunnel = tunnel                                        # `tunnel.FrontendTunnel`, or None: no tunnel
        self.stats = FrontendStats()
        self.assembler = Assembler(P.OUTBOUND, self._key_for, fmt.response_complete)
        self.dispatcher.certificate_listeners.append(self._audit)
        self._gone: asyncio.Event | None = getattr(dispatcher, "pacer_gone", None)   # only a pacer process has one
        self._waiting: set[_Pending] = set()
        self._tasks: list[asyncio.Task] = []
        self._settles: list[asyncio.Task] = []                     # certificates being settled, in arrival order (`_audit`)
        self._counting = threading.Lock()
        self._lag_n, self._lag_total, self._lag_max = 0, 0.0, 0.0   # the probe's wake-ups in the current window
        self._lag_before = (0, 0.0, 0.0)                            # and in the windows before it (`lag_stats`)

    def count_not_opened(self) -> None:
        """One more challenge answered without an opening; from any thread."""
        with self._counting:
            self.stats.not_opened += 1

    async def start(self) -> None:
        await self.dispatcher.start()
        self._tasks = [asyncio.create_task(self._responses()), asyncio.create_task(self._losses()),
                       asyncio.create_task(self._lag_probe())]
        if self._gone is not None:
            self._tasks.append(asyncio.create_task(self._pacer_gone()))
        if self.tunnel is not None:
            await self.tunnel.start()

    async def stop(self) -> None:
        if self.tunnel is not None:
            await self.tunnel.stop()
        tasks = self._tasks + self._settles
        for t in tasks:
            t.cancel()
        for t in tasks:
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        await self.dispatcher.stop()

    # --- requests ----------------------------------------------------------

    async def complete(self, tokens: list[int], max_tokens: int | None = None) -> M.Response:
        """The prompt's tokens, ending with the generation prompt, to the
        generated tokens. `max_tokens` (at most the deployment's
        max_new_tokens) cuts the response, finish_reason "length" if it
        did. Raises ValueError for a bad prompt or limit, NoAnswer when
        nothing came back, and PacerGone at once, without a retry, once the
        pacer process has exited."""
        limit = self.fmt.max_new_tokens if max_tokens is None else max_tokens
        if not 1 <= limit <= self.fmt.max_new_tokens:
            raise ValueError(f"max_tokens must be 1..{self.fmt.max_new_tokens}")
        payloads = self.fmt.request_payloads(tokens, self.params.s_max)
        tries = refusals = 0
        while True:
            if self._gone is not None and self._gone.is_set():
                self.stats.failures += 1
                raise PacerGone(PACER_GONE)
            pair = self.keys.new_pair()
            self.log.key(pair)
            pending = _Pending(pair, asyncio.get_running_loop().create_future())
            sent = self.dispatcher.send(encrypt(pair.key, P.INBOUND, payloads), pair.commit, tag=pending)
            self._waiting.add(pending)
            free = False
            try:
                msg = await asyncio.wait_for(pending.future, self.timeout)
                self.stats.completions += 1
                log.info("exchange under pair %d: request at %s (inbound), response at %s (outbound)", pair.counter,
                         " ".join(f"{i.bucket}:{i.slot}" for i in sent.ids), " ".join(f"{i.bucket}:{i.slot}" for i in msg.ids))
                out = msg.tokens
                if self.fmt.packet_tokens:              # the packet went on past the response's end
                    out = self.fmt.cut(out)
                if len(out) > limit:
                    return M.Response(out[:limit], "length")
                return M.Response(out, self.fmt.finish_reason(out))
            except Refused:
                self.stats.refused += 1
                refusals += 1
                free = refusals <= REFUSALS
            except Lost:
                self.stats.lost += 1
            except asyncio.TimeoutError:
                self.stats.timeouts += 1
            except PacerGone:
                self.stats.failures += 1
                raise
            finally:
                self._waiting.discard(pending)
                self.dispatcher.forget(sent)
            if free:
                log.debug("request under pair %d was refused by the sender, sending again (refusal %d, %d free)",
                          pair.counter, refusals, REFUSALS)
                continue
            tries += 1
            if tries > self.retries:
                break
            self.stats.retries += 1
            log.info("request under pair %d got no answer, sending again", pair.counter)
        self.stats.failures += 1
        raise NoAnswer("no answer from compute")

    def _key_for(self, pkt: P.Traffic) -> bytes | None:
        pending = self.dispatcher.tags.get(pkt.reference)
        return pending.pair.key if isinstance(pending, _Pending) else None

    async def _responses(self) -> None:
        while True:
            pkt = await self.dispatcher.incoming.get()
            if self.tunnel is not None and self.tunnel.owns_packet(pkt):
                self.tunnel.receive(pkt)
                continue
            msg = self.assembler.feed(pkt)
            if msg is None:
                continue
            pending = self.dispatcher.tags.get(msg.reference)
            if not isinstance(pending, _Pending) or pending.future.done():
                self.stats.unknown_responses += 1
                continue
            pending.future.set_result(msg)

    async def _losses(self) -> None:
        while True:
            id, tag, refused = await self.dispatcher.lost.get()
            if self.tunnel is not None and self.tunnel.owns_tag(tag):
                self.tunnel.lost(id, tag, refused)
            elif isinstance(tag, _Pending) and not tag.future.done():
                tag.future.set_exception(Refused(id) if refused else Lost(id))

    async def _pacer_gone(self) -> None:
        """Every request still waiting fails now: nothing can be sent any more."""
        await self._gone.wait()
        for pending in self._waiting:
            if not pending.future.done():
                pending.future.set_exception(PacerGone(PACER_GONE))

    async def _lag_probe(self) -> None:
        """Sleeps `LAG_PROBE` over and over and keeps how late each wake-up
        came: the time other work held the event loop."""
        loop = asyncio.get_running_loop()
        while True:
            due = loop.time() + LAG_PROBE
            await asyncio.sleep(LAG_PROBE)
            late = max(0.0, loop.time() - due)                     # the loop may wake a timer a clock tick early
            self._lag_n += 1
            self._lag_total += late
            self._lag_max = max(self._lag_max, late)

    def lag_stats(self, reset: bool = False) -> dict:
        """How late the event loop woke the probe: wake-ups, mean and
        longest in us (None without a wake-up), in the current window and,
        `all_*`, since the start. A read-out with `reset` starts the next
        window."""
        window = self._lag_n, self._lag_total, self._lag_max
        n, total, worst = self._lag_before
        every = n + window[0], total + window[1], max(worst, window[2])
        if reset:
            self._lag_before = every
            self._lag_n, self._lag_total, self._lag_max = 0, 0.0, 0.0
        return {**_lag(*window), **_lag(*every, prefix="all_")}

    def statistics(self, reset: bool = False) -> dict:
        """The node's counters and measures, as `/health` shows them and the
        periodic statistics line logs them. `log_io` (`Log.stats`) and
        `event_loop_lag` (`lag_stats`) are in windows: `reset` starts the
        next one, which the statistics line does and `/health` does not."""
        d = self.dispatcher
        out = {"frontend": vars(self.stats), "dispatcher": vars(d.stats), "clock": d.clock_stats(),
               "builder": d.builder_stats(), "assembler": vars(self.assembler.stats),
               "certificates": len(self.log.certificates), "log_io": self.log.stats(reset),
               "event_loop_lag": self.lag_stats(reset)}
        if self.tunnel is not None:
            out["tunnel"] = self.tunnel.statistics()
        return out

    def _audit(self, cert: P.Certificate) -> None:
        """A certificate as it arrives: audited at once. One the log does not
        reproduce is settled by `_settle`, after the ones before it, its
        suspects searched a piece at a time (`Search`, which reads the log
        now)."""
        if self.tunnel is not None:
            self.tunnel.covered(cert)                              # what of its buckets has come: the tunnel's BOUND
        digests: dict[int, list[bytes]] = {}
        res = audit(self.params, self.log, cert, digests=digests)
        if all(res.values()):
            self.stats.certificates_ok += 1
            return
        suspects = self.dispatcher.suspects_in(cert)
        search = Search(self.params, self.log, cert, suspects, digests=digests) if suspects else None
        before = self._settles[-1] if self._settles else None
        task = asyncio.create_task(self._settle(cert, res, suspects, search, before))
        self._settles.append(task)
        task.add_done_callback(self._settles.remove)

    async def settled(self) -> None:
        """Until every certificate that has arrived is settled: the log is
        then what it would be had the searches taken no time."""
        if self._settles:
            await asyncio.wait([self._settles[-1]])

    async def _settle(self, cert: P.Certificate, res: dict, suspects: list[P.Id], search: Search | None,
                      before: asyncio.Task | None) -> None:
        if before is not None:
            await asyncio.wait([before])                           # in arrival order, as the requests go again
        gone = unsettled = None
        try:
            gone = await search.result() if search is not None else None
        except TooManySuspects as e:
            unsettled = e
        if gone is not None:
            self.stats.certificates_ok += 1
            self.stats.certificates_resolved += 1
            log.info("certificate for buckets %d..%d matches without %d of %d suspects", cert.bkt_start,
                     cert.bkt_start + cert.bkt_num - 1, len(gone), len(suspects))
            self.dispatcher.not_accepted(gone)                     # lost after all: their requests go again now
        elif unsettled is not None:
            self.stats.certificates_mismatched += 1
            self.stats.certificates_unsettled += 1
            log.warning("certificate for buckets %d..%d not settled: %s", cert.bkt_start,
                        cert.bkt_start + cert.bkt_num - 1, unsettled)
        else:
            self.stats.certificates_mismatched += 1
            log.warning("certificate for buckets %d..%d does not match the log: %s", cert.bkt_start,
                        cert.bkt_start + cert.bkt_num - 1, [k for k, ok in res.items() if not ok])
        if gone is None and self.tunnel is not None:               # what no suspect explains: the tunnel repairs its part
            self.tunnel.certificate(cert, res)

    # --- the verifier's nonce ----------------------------------------------

    async def nonce(self, nonce: bytes, timeout: float | None = None) -> P.Certificate:
        """Send the nonce; return the next certificate that echoes it.
        `NoEcho` when none came in time."""
        waiter = asyncio.create_task(self.dispatcher.next_certificate(lambda c: c.nonce == nonce))
        sent = self.dispatcher.nonce(nonce)
        try:
            return await asyncio.wait_for(waiter, timeout)
        except asyncio.TimeoutError:
            raise NoEcho(_no_echo(sent)) from None
