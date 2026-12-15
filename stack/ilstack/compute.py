"""The compute node's core: requests out of the packets, responses back in.

Packets from the dispatcher go through the assembler, which finds each
request's key by its KEY_COMMIT; a request is complete when its tokens end
with the generation prompt (`messages.Format`). Its tokens go to the engine;
the generated tokens, ending on EOS or at max_new_tokens, are encrypted
under the same pair key in the outbound direction and sent referencing the
request's last packet. With the format's `packet_tokens` they go on past
the EOS, to the end of the packet it is in. Requests run concurrently,
without a cap. There are no error responses (a payload carries tokens only): when the engine fails, or
stops short of both completion rules or of that packet's end, compute logs
it and sends nothing,
and the frontend times out. A response whose latest send lost a packet (a
sync or the audit says the interlock did not take it) is sent again under
new IDs, up to `RESENDS` times, so that a lost response costs a few buckets
rather than the frontend's timeout; past that, and for a loss the dispatcher
does not report, the request runs into that timeout. One whose latest send
had a packet refused (the sender never sent it: no lock, or too late) goes
again the same way without counting against `RESENDS`, up to `REFUSALS`
refusals; past that a refusal counts like a loss.
"""
from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict
from dataclasses import dataclass

from . import packet as P
from .assembly import Assembler, Message, encrypt
from .crypto import PairKeys
from .dispatcher import REFUSALS, Dispatcher, Sent
from .engines import Engine
from .messages import Format

log = logging.getLogger(__name__)

RESENDS = 4             # sends of a response after the first, at most: a resend tends to land in the same overloaded
                        # stretch as the send it replaces (on the board a quarter of the resends lost a packet again),
                        # so one is not enough; where every send is lost, the bound keeps the extra load at RESENDS
                        # times the response's packets


@dataclass
class ComputeStats:
    requests: int = 0
    responses: int = 0
    errors: int = 0
    lost_responses: int = 0            # response packets the interlock did not take (a sync or the audit says so)
    refused: int = 0                   # response packets the sender did not send
    resent: int = 0                    # resends of responses that count against RESENDS: after a loss, or a refusal
                                       # past REFUSALS
    resent_refused: int = 0            # resends of responses after a refusal within REFUSALS: they count against nothing
    given_up: int = 0                  # responses whose last allowed send lost a packet too (or had one refused past
                                       # REFUSALS): the frontend times out


@dataclass(eq=False)
class _Response:
    """A response kept for resending: what to send, and its latest send."""
    payloads: list[bytes]
    reference: P.Id
    sent: Sent                         # a lost packet of an earlier send is passed over
    resends: int = 0
    refusals: int = 0
    given_up: bool = False


class ComputeNode:
    def __init__(self, params: P.Params, dispatcher: Dispatcher, keys: PairKeys, engine: Engine,
                 fmt: Format, tunnel=None):
        self.params, self.dispatcher, self.keys, self.engine, self.fmt = params, dispatcher, keys, engine, fmt
        self.tunnel = tunnel                                        # `tunnel.ComputeTunnel`, or None: no tunnel
        self.stats = ComputeStats()
        self.assembler = Assembler(P.INBOUND, self._key_for, fmt.request_complete)
        self._recent: OrderedDict[P.Id, _Response] = OrderedDict()   # request first ID (the sends' tag) -> response
        self._tasks: list[asyncio.Task] = []
        self._jobs: set[asyncio.Task] = set()

    async def start(self) -> None:
        await self.dispatcher.start()
        self._tasks = [asyncio.create_task(self._requests()), asyncio.create_task(self._losses())]
        if self.tunnel is not None:
            await self.tunnel.start()

    async def stop(self) -> None:
        if self.tunnel is not None:
            await self.tunnel.stop()
        for t in self._tasks + list(self._jobs):
            t.cancel()
        for t in self._tasks + list(self._jobs):
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        await self.dispatcher.stop()

    def _key_for(self, pkt: P.Traffic) -> bytes | None:
        pair = self.keys.lookup(pkt.key_commit)
        return pair.key if pair else None

    async def _requests(self) -> None:
        while True:
            pkt = await self.dispatcher.incoming.get()
            if self.tunnel is not None and self.tunnel.owns_packet(pkt):
                self.tunnel.receive(pkt)
                continue
            msg = self.assembler.feed(pkt)
            if msg is not None:
                job = asyncio.create_task(self._serve(msg))
                self._jobs.add(job)
                job.add_done_callback(self._jobs.discard)

    async def _serve(self, msg: Message) -> None:
        self.stats.requests += 1
        try:
            out = self.fmt.finish(await self.engine.generate(msg.tokens))
            payloads = encrypt(msg.key, P.OUTBOUND, self.fmt.response_payloads(out, self.params.s_max))
        except Exception as e:                      # e.g. the context ran out before EOS and max_new_tokens
            log.warning("request %s failed, no response sent: %s", msg.first, e)
            self.stats.errors += 1
            return
        sent = self.dispatcher.send(payloads, reference=msg.last, tag=msg.first)
        self._recent[msg.first] = _Response(payloads, msg.last, sent)
        while len(self._recent) > 1000:
            self._recent.popitem(last=False)
        self.stats.responses += 1

    async def _losses(self) -> None:
        """A lost or refused packet of a response's latest send: the
        response goes again; a refusal is free up to `REFUSALS`, then counts
        like a loss, and at `RESENDS` the response is given up. The send that
        lost it is forgotten (its chain is broken: what of it is not built yet
        never will be, and a loss of it reported from then on comes without a
        tag)."""
        while True:
            id, tag, refused = await self.dispatcher.lost.get()
            if self.tunnel is not None and self.tunnel.owns_tag(tag):
                self.tunnel.lost(id, tag, refused)
                continue
            if refused:
                self.stats.refused += 1
            else:
                self.stats.lost_responses += 1
            r = self._recent.get(tag)
            what = "refused" if refused else "dropped"
            if tag is None or (r is not None and (r.given_up or id not in r.sent.ids)):
                log.debug("response packet %s was %s; its send was resent or given up already", id, what)
            elif r is None:
                log.info("response packet %s for request %s was %s; the response is no longer kept, the request "
                         "runs into the frontend's timeout", id, tag, what)
            elif refused and r.refusals < REFUSALS:
                self.dispatcher.forget(r.sent)
                r.sent = self.dispatcher.send(r.payloads, reference=r.reference, tag=tag)
                r.refusals += 1
                self.stats.resent_refused += 1
                log.debug("response packet %s for request %s was refused by the sender; the response goes again "
                          "(refusal %d, %d free)", id, tag, r.refusals, REFUSALS)
            elif r.resends < RESENDS:
                self.dispatcher.forget(r.sent)
                r.sent = self.dispatcher.send(r.payloads, reference=r.reference, tag=tag)
                r.resends += 1
                self.stats.resent += 1
                log.info("response packet %s for request %s was %s; sending the response again (%d of %d)",
                         id, tag, what, r.resends, RESENDS)
            else:
                self.dispatcher.forget(r.sent)
                r.given_up = True
                self.stats.given_up += 1
                log.warning("response packet %s for request %s was %s; giving the response up after %d resends, "
                            "the request runs into the frontend's timeout", id, tag, what, RESENDS)
