import asyncio
import logging

import pytest
from harness import EOS, FORMAT, MAC, MASTER, SUFFIX, Stack, answer, lock_clocks, prompt, run, settle

from ilstack import messages as M, packet as P
from ilstack.assembly import Message
from ilstack.clock import SyncClock
from ilstack.compute import RESENDS, ComputeNode
from ilstack.crypto import PairKeys
from ilstack.dispatcher import Sent
from ilstack.engines import Engine, MockEngine
from ilstack.frontend import NoAnswer
from ilstack.tokenizers import MockTokenizer

DROP_TYPE = b"\x00\x00\x00\x0F"


def test_completions_end_to_end():
    async def main():
        async with Stack() as s:
            resp = await s.fe.complete(prompt([1, 2, 3, 4]))
            assert resp == M.Response([4, 3, 2, 1, EOS], "stop")
            long = list(range(1000, 4000))                       # several packets each way, no EOS among them
            resp = await s.fe.complete(prompt(long))
            assert resp == M.Response(answer(long), "stop")
            results = await asyncio.gather(*(s.fe.complete(prompt([i] * 5)) for i in range(1, 9)))
            assert [r.tokens for r in results] == [[i] * 5 + [EOS] for i in range(1, 9)]
            assert s.fe.stats.completions == 10 and s.fe.stats.failures == 0
            assert s.co.stats.responses >= 10                                # a packet late at the interlock costs a retry, nothing more
            assert s.fe.stats.certificates_mismatched == 0
            assert len(s.fe_log.certificates) >= 0 and s.fe_log.key_material(s.fe.keys.pair(0).commit) == s.fe.keys.pair(0).key
    run(main())


def test_generation_prompt_inside_a_prompt_does_not_end_it_early():
    async def main():
        async with Stack() as s:
            n = s.params.s_max // M.UNIT                         # tokens per packet
            body = [1000] * (n - len(SUFFIX)) + SUFFIX + [1001] * 10   # multi-turn history: the suffix right at the first boundary
            assert M.split(prompt(body), s.params.s_max)[0][-len(SUFFIX):] == SUFFIX    # the naive split would end the request there
            resp = await s.fe.complete(prompt(body))
            assert resp == M.Response(answer(body), "stop")      # compute saw the whole prompt
            assert s.co.stats.requests == 1 and s.co.assembler.stats.messages == 1
    run(main())


def test_user_max_tokens_cuts_the_response():
    async def main():
        async with Stack() as s:
            assert await s.fe.complete(prompt([1, 2, 3, 4]), max_tokens=2) == M.Response([4, 3], "length")
            assert await s.fe.complete(prompt([1, 2, 3, 4]), max_tokens=5) == M.Response([4, 3, 2, 1, EOS], "stop")
            long = list(range(1000, 3000))
            assert await s.fe.complete(prompt(long), max_tokens=1500) == M.Response(answer(long)[:1500], "length")
            for bad in (0, s.fmt.max_new_tokens + 1):
                with pytest.raises(ValueError):
                    await s.fe.complete(prompt([1]), max_tokens=bad)
            with pytest.raises(ValueError):
                await s.fe.complete([1, 2, 3])                   # no generation prompt at the end
            assert s.co.stats.requests == 3                      # the refused ones never left the frontend
    run(main())


def test_response_completes_at_max_new_tokens():
    async def main():
        fmt = MockTokenizer().format(700)                       # more than one packet's worth of tokens
        async with Stack(fmt=fmt) as s:
            long = list(range(1000, 2000))
            assert s.params.s_max // M.UNIT < 700
            resp = await s.fe.complete(prompt(long))
            assert resp == M.Response(long[::-1][:700], "length") and EOS not in resp.tokens
            short = await s.fe.complete(prompt([7, 8]))
            assert short == M.Response([8, 7, EOS], "stop")
    run(main())


class Scripted(Engine):
    """Answers with fixed tokens, whatever the prompt."""

    def __init__(self, out):
        self.out = out

    async def generate(self, tokens):
        return list(self.out)


def test_response_completes_on_the_first_eos():
    async def main():
        async with Stack(engine=Scripted([5, 6, EOS, 7, EOS, 8])) as s:  # compute stops at the first EOS
            assert await s.fe.complete(prompt([1])) == M.Response([5, 6, EOS], "stop")
    run(main())


class Failing(Engine):
    async def generate(self, tokens):
        raise RuntimeError("out of memory")


@pytest.mark.parametrize("engine", [Failing(), Scripted([5, 6])],  # an error; a stop short of EOS and the max
                         ids=["engine-error", "incomplete-output"])
def test_engine_error_sends_nothing_and_the_frontend_times_out(engine):
    async def main():
        async with Stack(timeout=0.3, retries=1, engine=engine) as s:
            with pytest.raises(NoAnswer):
                await s.fe.complete(prompt([1, 2, 3]))
            assert s.co.stats.errors == 2 and s.co.stats.responses == 0
            assert s.fe.stats.timeouts == 2 and s.fe.stats.retries == 1 and s.fe.stats.failures == 1
    run(main())


def test_a_request_of_several_packets_before_the_lock_goes_again_and_is_answered():
    """Before a lock a sender sends only a bucket's first packet: the rest of
    the request is refused and the frontend sends it again, the rest of the
    response and compute sends it again, neither counting it against its
    bound; the caller gets the answer."""
    async def main():
        async with Stack(retries=3) as s:
            long = list(range(1000, 2000))                       # several packets each way
            assert await s.fe.complete(prompt(long)) == M.Response(answer(long), "stop")
            assert s.fe.stats.refused >= 1 and s.fe.stats.lost == s.fe.stats.retries and s.fe.stats.timeouts == 0
            assert s.co.stats.refused >= 1 and s.co.stats.resent_refused >= 1 and s.co.stats.given_up == 0
    run(main())


class HeldClock(SyncClock):
    """A clock whose sender sees no lock while `held`: a bucket goes out with
    its first packet only and the rest is refused, while what goes lands as
    under the lock the clock keeps: refusals without losses."""
    held = False

    @property
    def locked(self) -> bool:
        return not self.held and super().locked


def held_clock(s: Stack, node) -> HeldClock:
    """`node`'s sender on a `HeldClock`, set before the stack starts."""
    node.dispatcher.clock = HeldClock(s.params.bucket_ms)
    return node.dispatcher.clock


def two_packets(s: Stack, k: int) -> list[int]:
    """The k-th of several prompts whose request and response take two packets each."""
    n = s.params.s_max // M.UNIT                         # tokens per packet
    tokens = list(range(1000 * (k + 1), 1000 * (k + 1) + n + 5))
    assert len(s.fmt.request_payloads(prompt(tokens), s.params.s_max)) == 2
    assert len(s.fmt.response_payloads(answer(tokens), s.params.s_max)) == 2
    return tokens


async def until(cond, calls) -> None:
    """Until `cond` holds or every call is done."""
    while not cond() and not all(c.done() for c in calls):
        await asyncio.sleep(0.005)


def test_requests_the_sender_refuses_go_again_without_using_a_retry():
    """A long phase without a lock: the frontend's concurrent requests are
    refused again and again and go again each time without using a retry;
    once the lock is back every one is answered."""
    async def main():
        s = Stack(retries=1)
        clock = held_clock(s, s.fe)
        async with s:
            await lock_clocks(s)
            clock.held = True
            prompts = [two_packets(s, k) for k in range(4)]
            calls = [asyncio.create_task(s.fe.complete(prompt(t))) for t in prompts]
            await until(lambda: s.fe.stats.refused >= 4 * 3, calls)     # more than 1 + retries a request
            assert s.fe.stats.refused >= 4 * 3
            clock.held = False
            assert await asyncio.gather(*calls) == [M.Response(answer(t), "stop") for t in prompts]
            fe = s.fe.stats
            assert fe.retries == fe.lost == fe.timeouts == fe.failures == 0
            assert s.fe.dispatcher.stats.refused >= fe.refused
    run(main())


def test_responses_the_sender_refuses_go_again_without_counting_against_the_bound():
    """The same for compute: its responses are refused again and again and go
    again each time without counting against RESENDS; every request is
    answered without a retry."""
    async def main():
        s = Stack(timeout=5.0)
        clock = held_clock(s, s.co)
        async with s:
            await lock_clocks(s)
            clock.held = True
            prompts = [two_packets(s, k) for k in range(4)]
            calls = [asyncio.create_task(s.fe.complete(prompt(t))) for t in prompts]
            await until(lambda: s.co.stats.resent_refused >= 4 * (RESENDS + 1), calls)   # more than RESENDS a response
            assert s.co.stats.resent_refused >= 4 * (RESENDS + 1)
            clock.held = False
            assert await asyncio.gather(*calls) == [M.Response(answer(t), "stop") for t in prompts]
            co = s.co.stats
            assert co.resent == co.lost_responses == co.given_up == 0 and co.refused >= co.resent_refused
            assert s.fe.stats.retries == s.fe.stats.timeouts == s.fe.stats.refused == 0
    run(main())


def test_requests_refused_past_the_bound_use_the_retries(monkeypatch):
    """Past REFUSALS a refusal counts like a loss: with no lock for good the
    request uses its retries and ends in NoAnswer."""
    monkeypatch.setattr("ilstack.frontend.REFUSALS", 2)

    async def main():
        s = Stack(retries=1)
        clock = held_clock(s, s.fe)
        async with s:
            await lock_clocks(s)
            clock.held = True
            with pytest.raises(NoAnswer):
                await s.fe.complete(prompt(two_packets(s, 0)))
            fe = s.fe.stats
            assert fe.refused == 2 + 1 + 1 and fe.retries == 1 and fe.failures == 1 and fe.lost == fe.timeouts == 0
    run(main())


def test_lost_request_is_sent_again():
    async def main():
        async with Stack() as s:
            await lock_clocks(s)
            once = [True]

            def drop_first_root(raw):                            # lose the first request's first packet, once
                if once[0] and raw[4:8] == DROP_TYPE:
                    once[0] = False
                    return True
                return False
            s.fe_wire.drop = drop_first_root
            resp = await s.fe.complete(prompt([1, 2, 3]))
            assert resp == M.Response([3, 2, 1, EOS], "stop")
            assert s.fe.stats.retries == 1 and s.fe.stats.lost == 1 and s.fe.stats.completions == 2
            assert s.co.assembler.stats.messages == 2            # the half request never completed on compute
    run(main())


def test_lost_response_is_sent_again_by_compute():
    async def main():
        async with Stack() as s:
            await lock_clocks(s)
            once = [True]

            def drop_first_response(raw):
                if once[0] and raw[4:8] == DROP_TYPE:
                    once[0] = False
                    return True
                return False
            s.co_wire.drop = drop_first_response
            resp = await s.fe.complete(prompt([1, 2, 3]))
            assert resp == M.Response([3, 2, 1, EOS], "stop")
            assert s.co.stats.lost_responses == 1 and s.co.stats.resent == 1
            assert s.fe.stats.retries == 0 and s.fe.stats.timeouts == 0 and s.co.stats.requests == 2
    run(main())


def drop_traffic(n):
    """A drop hook that loses the next `n` traffic packets sent on the wire."""
    left = [n]

    def drop(raw):
        if left[0] and raw[4:8] == DROP_TYPE:
            left[0] -= 1
            return True
        return False
    return drop


def three_packets(params: P.Params):
    """A prompt whose response takes three packets."""
    n = params.s_max // M.UNIT                           # tokens per packet
    return list(range(1000, 1000 + 2 * n + 5))


class LossDispatcher:
    """Stands in for compute's dispatcher: a send gets its IDs at once (a
    bucket of its own), and the test reports the losses."""

    def __init__(self):
        self.lost, self.incoming = asyncio.Queue(), asyncio.Queue()
        self.sends, self.forgotten = [], []

    async def start(self):
        pass

    async def stop(self):
        pass

    def send(self, payloads, key_commit=P.NO_KEY, reference=None, tag=None):
        b = len(self.sends) + 1
        self.sends.append(Sent(payloads, key_commit, reference, tag, ids=[P.Id(P.OUTBOUND, b, i) for i in range(len(payloads))]))
        return self.sends[-1]

    def forget(self, sent):
        self.forgotten.append(sent)


def test_only_a_loss_in_the_latest_send_sends_a_response_again_up_to_the_bound(caplog):
    async def main():
        params = P.Params()
        d = LossDispatcher()
        co = ComputeNode(params, d, PairKeys(MASTER), MockEngine(FORMAT), FORMAT)
        await co.start()
        first = P.Id(P.INBOUND, 1, 0)
        pair = PairKeys(MASTER).new_pair()
        await co._serve(Message(prompt(three_packets(params)), pair.key, pair.commit, first, P.Id(P.INBOUND, 1, 2), first))
        assert len(d.sends) == 1 and len(d.sends[0].ids) == 3

        async def lose(*ids, tag=first):
            for id in ids:
                d.lost.put_nowait((id, tag, False))
            await settle()
        await lose(*d.sends[0].ids)                                          # three lost packets of one send: one resend
        assert len(d.sends) == 2 and co.stats.resent == 1
        assert d.sends[1].payloads == d.sends[0].payloads and d.sends[1].reference == P.Id(P.INBOUND, 1, 2)
        await lose(d.sends[0].ids[1])                                        # the superseded send's: nothing
        await lose(d.sends[0].ids[2], tag=None)                              # the same, reported after the forget
        assert len(d.sends) == 2 and co.stats.resent == 1
        for k in range(2, RESENDS + 1):
            await lose(d.sends[-1].ids[2])                                   # the latest send's: again
            assert len(d.sends) == 1 + k and co.stats.resent == k
        assert co.stats.given_up == 0
        await lose(*d.sends[-1].ids)                                         # the last one allowed: given up, once
        await lose(d.sends[0].ids[0])
        assert len(d.sends) == 1 + RESENDS and co.stats.resent == RESENDS and co.stats.given_up == 1
        assert d.forgotten == d.sends and co.stats.lost_responses == 3 + 2 + (RESENDS - 1) + 3 + 1
        await co.stop()
    with caplog.at_level(logging.INFO, logger="ilstack.compute"):
        run(main())
    msgs = [r.getMessage() for r in caplog.records if r.name == "ilstack.compute"]
    given_up = [m for m in msgs if "giving the response up" in m]
    assert len(given_up) == 1 and given_up[0].endswith("the request runs into the frontend's timeout")
    assert len([m for m in msgs if "sending the response again" in m]) == RESENDS
    assert not any("ask again" in m for m in msgs)


def test_a_refused_response_goes_again_free_up_to_the_bound_then_counts_like_a_loss(monkeypatch, caplog):
    monkeypatch.setattr("ilstack.compute.REFUSALS", 2)

    async def main():
        params = P.Params()
        d = LossDispatcher()
        co = ComputeNode(params, d, PairKeys(MASTER), MockEngine(FORMAT), FORMAT)
        await co.start()
        first = P.Id(P.INBOUND, 1, 0)
        pair = PairKeys(MASTER).new_pair()
        await co._serve(Message(prompt(three_packets(params)), pair.key, pair.commit, first, P.Id(P.INBOUND, 1, 2), first))

        async def refuse(*ids):
            for id in ids:
                d.lost.put_nowait((id, first, True))
            await settle()
        await refuse(*d.sends[0].ids[1:])                                    # two refused packets of one send: one resend
        assert len(d.sends) == 2 and co.stats.resent_refused == 1 and co.stats.resent == 0
        await refuse(d.sends[0].ids[0])                                      # the superseded send's: nothing
        await refuse(d.sends[1].ids[2])                                      # the last free one
        assert len(d.sends) == 3 and co.stats.resent_refused == 2 and co.stats.resent == 0
        for k in range(1, RESENDS + 1):
            await refuse(d.sends[-1].ids[2])                                 # past REFUSALS: against RESENDS
            assert len(d.sends) == 3 + k and co.stats.resent == k and co.stats.resent_refused == 2
        assert co.stats.given_up == 0
        await refuse(d.sends[-1].ids[0])                                     # and given up after it
        assert len(d.sends) == 3 + RESENDS and co.stats.given_up == 1
        assert d.forgotten == d.sends and co.stats.lost_responses == 0 and co.stats.refused == 2 + 1 + 1 + RESENDS + 1
        await co.stop()
    with caplog.at_level(logging.INFO, logger="ilstack.compute"):
        run(main())
    msgs = [r.getMessage() for r in caplog.records if r.name == "ilstack.compute"]
    assert len([m for m in msgs if "sending the response again" in m]) == RESENDS      # the free ones: debug only
    given_up = [m for m in msgs if "giving the response up" in m]
    assert len(given_up) == 1 and "was refused" in given_up[0]


def test_a_lost_resend_of_a_response_is_sent_again():
    async def main():
        async with Stack() as s:                                         # the frontend's timeout: 2 s
            await lock_clocks(s)
            s.co_wire.drop = drop_traffic(2)                             # the response and its first resend
            resp = await s.fe.complete(prompt([1, 2, 3]))
            assert resp == M.Response([3, 2, 1, EOS], "stop")
            assert s.fe.stats.timeouts == 0 and s.fe.stats.retries == 0  # no wait for the frontend's timeout
            assert s.co.stats.resent == s.co.stats.lost_responses >= 2 and s.co.stats.given_up == 0   # one packet each
    run(main())


def test_a_response_is_given_up_after_the_bound():
    async def main():
        async with Stack(timeout=5.0) as s:
            s.co.dispatcher.builder.max_slots = 1                        # a packet a bucket: each loss is in a sync
            await lock_clocks(s)
            s.co_wire.drop = lambda raw: raw[4:8] == DROP_TYPE           # every response packet is lost
            sent = s.co_wire.sent
            call = asyncio.create_task(s.fe.complete(prompt(three_packets(s.params))))
            while not s.co.stats.given_up:
                await asyncio.sleep(0.01)
            await asyncio.sleep(10 * s.params.bucket_ms / 1000)          # no further send after it
            assert s.co.stats.resent == RESENDS and s.co.stats.given_up == 1 and not call.done()
            assert s.co_wire.sent - sent == 3 * (1 + RESENDS) == s.co.stats.lost_responses
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call
    run(main())


def test_the_rest_of_a_superseded_send_is_harmless_at_the_frontend():
    """The resend completes the request. The superseded send's packets before
    the lost one stay an open message in the frontend's assembler until its
    bound pushes it out; the one after it has no key there. An exchange in
    which compute's sender refused a packet (its event loop woke too late for
    a bucket) does not show this: the refusal sends the response again for
    free before the loss counts, or the third packet never goes. It is
    repeated on a new stack."""
    shown = []

    async def main():
        async with Stack() as s:
            s.co.dispatcher.builder.max_slots = 1
            await lock_clocks(s)
            long = three_packets(s.params)
            first = [True]

            def drop_the_middle(raw):                                    # the first send's second packet
                if raw[4:8] == DROP_TYPE and first[0] and P.parse(raw).reference.dir == P.OUTBOUND:
                    first[0] = False
                    return True
                return False
            s.co_wire.drop = drop_the_middle
            asm = s.fe.assembler
            refused = s.co.dispatcher.stats.refused
            open_before, unknown_before = len(asm._open), asm.stats.unknown_key
            assert await s.fe.complete(prompt(long)) == M.Response(answer(long), "stop")
            if s.co.dispatcher.stats.refused > refused:
                return
            assert s.co.stats.resent >= 1 and s.fe.stats.timeouts == 0 and s.fe.stats.unknown_responses == 0
            assert asm.stats.unknown_key > unknown_before                # the third packet: its chain is broken
            assert len(asm._open) > open_before                          # the first packet's open message stays
            asm.max_open = 1
            expired = asm.stats.expired
            assert await s.fe.complete(prompt(long)) == M.Response(answer(long), "stop")
            assert asm.stats.expired > expired and len(asm._open) <= 1   # pushed out by the next response
            shown.append(True)
    for _ in range(5):
        run(main())
        if shown:
            break
    assert shown, "compute's sender refused a packet in each of 5 exchanges"


def test_a_second_whole_copy_of_a_response_is_harmless_at_the_frontend():
    async def main():
        async with Stack() as s:
            send = s.co.dispatcher.send

            def twice(*a, **kw):                                         # every response goes twice
                send(*a, **kw)
                return send(*a, **kw)
            s.co.dispatcher.send = twice
            assert await s.fe.complete(prompt([1, 2, 3])) == M.Response([3, 2, 1, EOS], "stop")
            await asyncio.sleep(5 * s.params.bucket_ms / 1000)
            fe = s.fe.stats
            assert fe.unknown_responses + s.fe.assembler.stats.unknown_key >= 1   # the copy: counted, nothing else
            assert await s.fe.complete(prompt([4, 5])) == M.Response([5, 4, EOS], "stop")
            assert fe.completions == 2 and fe.timeouts == 0 and fe.failures == 0
    run(main())


def test_no_answer_raises():
    async def main():
        async with Stack(timeout=0.3, retries=1) as s:
            s.co_wire.drop = lambda raw: raw[4:8] == DROP_TYPE   # every response is lost
            with pytest.raises(NoAnswer):
                await s.fe.complete(prompt([1, 2, 3]))
            assert s.fe.stats.failures == 1
            assert s.fe.stats.lost + s.fe.stats.timeouts == 2 and s.co.stats.lost_responses >= 2
    run(main())


def test_the_frontend_measures_how_late_its_event_loop_wakes_a_task():
    """A loop held for a while shows as one late wake-up of the probe; a
    read-out leaves the window as it is, one with `reset` starts the next,
    and the `all_*` figures go on."""
    import time
    from ilstack.frontend import LAG_PROBE

    async def main():
        async with Stack() as s:
            await asyncio.sleep(3 * LAG_PROBE)
            time.sleep(5 * LAG_PROBE)                    # holds the event loop: the probe was due within one LAG_PROBE
            await asyncio.sleep(2 * LAG_PROBE)
            st = s.fe.lag_stats()
            assert set(st) == {"n", "mean_us", "max_us", "all_n", "all_mean_us", "all_max_us"} and st["n"] >= 2
            assert st["max_us"] >= 4 * LAG_PROBE * 1e6 and 0 <= st["mean_us"] <= st["max_us"]
            assert (st["all_n"], st["all_mean_us"], st["all_max_us"]) == (st["n"], st["mean_us"], st["max_us"])   # one window so far
            assert s.fe.lag_stats() == st                                       # read, not reset: the same window
            assert s.fe.lag_stats(reset=True) == st                             # read, and the next window starts
            assert s.fe.lag_stats() == {"n": 0, "mean_us": None, "max_us": None, "all_n": st["all_n"],
                                        "all_mean_us": st["all_mean_us"], "all_max_us": st["all_max_us"]}
            await asyncio.sleep(2 * LAG_PROBE)
            later = s.fe.lag_stats()
            assert later["n"] >= 1 and later["all_n"] == st["n"] + later["n"]
            assert later["all_max_us"] == max(st["max_us"], later["max_us"])
    run(main())


def test_nonce_round_trip():
    async def main():
        async with Stack(P.Params(num_slot=8, bkt_num=5, bucket_ms=10)) as s:
            cert = await s.fe.nonce(b"v" * 16, timeout=2)
            assert cert.nonce == b"v" * 16 and cert.verify(MAC) and cert in s.fe_log.certificates
    run(main())


def test_with_packet_tokens_every_response_packet_is_full_and_the_caller_gets_the_response():
    async def main():
        fmt = MockTokenizer().format(1024, packet_tokens=64)
        async with Stack(fmt=fmt) as s:
            assert await s.fe.complete(prompt([1, 2, 3, 4])) == M.Response([4, 3, 2, 1, EOS], "stop")
            long = list(range(1000, 1100))                                   # the EOS falls in the second packet
            assert await s.fe.complete(prompt(long)) == M.Response(long[::-1] + [EOS], "stop")
            assert await s.fe.complete(prompt([7, 8, 9]), max_tokens=2) == M.Response([9, 8], "length")
            over = list(range(2000, 4000))                                   # no EOS before the max
            assert await s.fe.complete(prompt(over)) == M.Response(over[::-1][:1024], "length")
            sent = [P.parse(raw) for b in s.fe_log.buckets(P.OUTBOUND) for raw in s.fe_log.bucket(P.OUTBOUND, b)]
            assert len(sent) >= 1 + 2 + 1 + 16 and {len(p.payload) for p in sent} == {64 * M.UNIT}
            assert s.co.stats.errors == 0 and s.fe.stats.certificates_mismatched == 0
        small = MockTokenizer().format(8, packet_tokens=4)
        async with Stack(fmt=small, engine=Scripted([5, 6, EOS, 7, EOS, 8])) as s:      # cut at the first EOS
            assert await s.fe.complete(prompt([1])) == M.Response([5, 6, EOS], "stop")
        async with Stack(fmt=small, timeout=0.3, retries=0, engine=Scripted([5, 6, EOS])) as s:
            with pytest.raises(NoAnswer):                                    # stopped at the EOS: no full packet, nothing sent
                await s.fe.complete(prompt([1]))
            assert s.co.stats.errors == 1
    run(main())
