"""The processes: `ilstack compute | frontend | engine | anchor | verify | export | keygen`.

Keys live in a directory: `master.key` (shared by frontend and compute),
`mac.key` (interlock and verifier: the key of the interlock's image, which
`keygen --mac-key` writes; bare `keygen` writes a random one, for a local
stand-in of the interlock), `api.key` (clients and the verifier),
`engine.key` (compute and an engine on another machine).
A `master.key` serves one session: the frontend claims it at start
(`claim_master`, the mark `master.used`), and `keygen --new-master` writes
the next one.
The protocol parameters are flags with the same defaults everywhere and
must agree between the processes and the interlock.
"""
from __future__ import annotations

import argparse
import asyncio
import atexit
import concurrent.futures
import contextlib
import functools
import http.client
import json
import logging
import logging.handlers
import os
import queue
import secrets
import select
import shlex
import shutil
import signal
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Callable

from . import packet as P
from .clock import GUARD
from .crypto import PairKeys, fingerprint
from .dispatcher import ProcessDispatcher
from .log import FileLog, LogError, MemoryLog
from .runtime import pacer_core

USED = "master.used"            # in the keys directory: the fingerprint of the master.key that has served a session
STATS_PERIOD = 10.0             # s: how often compute and the frontend log their statistics line

log = logging.getLogger("ilstack")


def _log_off_the_loop(stream=None) -> Callable[[], None]:
    """Log lines at INFO and up, to stderr (or `stream`), go through a queue
    that a thread of their own writes out: a node's output is a file on a
    network filesystem, where a write can stall, and the event loop, which
    builds each bucket shortly before it leaves, must not wait for one. A
    line keeps the time it was logged at, and its traceback. The call
    returned, made at exit too, writes out what is queued and has later
    lines written directly; a hard kill loses what is still queued. As with
    `logging.basicConfig`, nothing is set up when the root logger has
    handlers already."""
    root = logging.getLogger()
    if root.handlers:
        return lambda: None
    out = logging.StreamHandler(stream)
    out.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    lines = queue.SimpleQueue()
    queued = logging.handlers.QueueHandler(lines)                  # formats the message and the traceback as logged
    writer = logging.handlers.QueueListener(lines, out)
    root.setLevel(logging.INFO)
    root.addHandler(queued)
    writer.start()

    def done() -> None:
        if queued in root.handlers:                                # once: the writer cannot be stopped twice
            root.removeHandler(queued)
            writer.stop()
            root.addHandler(out)
    atexit.register(done)
    return done


def _params(a) -> P.Params:
    return P.Params(num_slot=a.num_slot, bkt_num=a.bkt_num, bucket_ms=a.bucket_ms, device=a.device)


def _add_format(p: argparse.ArgumentParser) -> None:
    p.add_argument("--max-new-tokens", type=int, default=256,
                   help="deployment-wide response limit: a response is complete on EOS or at this many tokens; "
                        "frontend and compute must agree")
    p.add_argument("--packet-tokens", type=int, default=0,
                   help="every response packet carries this many tokens: the generation goes on past EOS to the "
                        "end of its packet and the frontend cuts at the EOS. 0: a response stops at its EOS. "
                        "--max-new-tokens must be a multiple; frontend, compute and engine must agree")


def _add_interlock(p: argparse.ArgumentParser) -> None:
    """The interlock's settings (`P.Params`): the nodes' and the verifier's."""
    p.add_argument("--bucket-ms", type=float, default=1.0)
    p.add_argument("--bkt-num", type=int, default=1000)
    p.add_argument("--num-slot", type=int, default=64)
    p.add_argument("--device", type=int, default=0)


def _add_verifier(p: argparse.ArgumentParser, anchor_log: str) -> None:
    """What `anchor` and `verify` share: the frontend, the keys, the interlock's settings, the anchor log."""
    p.add_argument("--frontend", default="http://127.0.0.1:8000")
    p.add_argument("--api-key", default=None, help="default: api.key from --keys")
    p.add_argument("--keys", default="keys", help="directory with mac.key")
    _add_interlock(p)
    p.add_argument("--anchor-log", required=True, help=anchor_log)
    p.add_argument("--http-timeout", type=float, default=60.0)


def _add_params(p: argparse.ArgumentParser) -> None:
    _add_interlock(p)
    p.add_argument("--keys", default="keys", help="directory with master.key, api.key, engine.key")


def _gpu_mem(s: str) -> float | None:
    """--gpu-mem: a share, or vllm (None: vLLM's own)."""
    return None if s == "vllm" else float(s)


def _add_engine(p: argparse.ArgumentParser, engines: list[str]) -> None:
    p.add_argument("--engine", choices=engines, default="mock")
    p.add_argument("--model", default="Qwen/Qwen2.5-0.5B-Instruct", help="a HuggingFace name" + (
        "; with --engine remote the model the engine there serves (mock for its mock engine)" if "remote" in engines else ""))
    if "llamacpp" in engines:
        p.add_argument("--engine-url", default="http://127.0.0.1:8080", help="--engine llamacpp: where llama-server "
                       "serves the GGUF file; --model then names the tokenizer files the format comes from")
    if "mock" in engines:
        p.add_argument("--mock-tokenizer", default="mock", help="--engine mock, a test aid: the tokenizer files (a "
                       "HuggingFace name) whose completion markers the mock answers in, so that the pair can carry a "
                       "real model's token ids; mock (the default): the mock tokenizer's. The frontend's --tokenizer, "
                       "and compute's --model when this engine is remote, name the same files")
        p.add_argument("--mock-delay", type=float, default=0.0, help="--engine mock, a test aid: seconds the mock "
                       "takes for each packet of its answer (for each answer when responses are not in packets), "
                       "as an engine under load would; default 0")
        p.add_argument("--mock-spread", action="store_true", help="--engine mock with packets, a test aid: answers "
                       "whose EOS comes in their first, second or third packet, about 65, 28 and 7 in a hundred, by a "
                       "hash of the prompt (the same prompt, the same answer); without it the answer is the prompt "
                       "reversed, one token under a chat format whose prompt ends with an end-of-turn")
    p.add_argument("--tensor-parallel", type=int, default=1)
    p.add_argument("--gpu-mem", type=_gpu_mem, default=0.5, help="--engine vllm: the share of each GPU's memory vLLM "
                   "may take (default 0.5); vllm: none given, vLLM's own setting")
    p.add_argument("--engine-arg", type=_engine_arg, action="append", default=[], metavar="KEY=VALUE",
                   help="--engine vllm: one of vLLM's engine arguments (AsyncEngineArgs), the value read as JSON "
                   "and otherwise taken as a string (max_model_len=8192, language_model_only=true); repeatable. "
                   "The model, --tensor-parallel and --gpu-mem have flags of their own")
    _add_format(p)
    p.add_argument("--temperature", type=float, default=0.0, help="deployment-wide sampling, set where the engine runs; "
                   "the API's sampling fields are ignored. 0 is greedy, the setting a proof explains; a sampled "
                   "response is charged by how far its tokens are from the model's top token")
    p.add_argument("--top-p", type=float, default=1.0)
    p.add_argument("--seed", type=int, default=None)


def _key(directory: str, name: str) -> bytes:
    """A key file of the keys directory; a missing one stops the command with
    a line that names it."""
    path = os.path.join(directory, name)
    try:
        with open(path) as f:
            return bytes.fromhex(f.read().strip())
    except FileNotFoundError:
        if name == "mac.key":
            raise SystemExit(f"{path} is missing: the MAC key of the interlock's image (device configuration), which "
                             f"`ilstack keygen --mac-key <the image's key> {directory}` writes; at the board the image's "
                             f"key is deploy/tap.sh's MAC_KEY") from None
        raise SystemExit(f"{path} is missing: write the keys once with `ilstack keygen {directory}`") from None


def _file_log(directory: str) -> FileLog:
    try:
        return FileLog(directory)
    except LogError as e:
        raise SystemExit(str(e))


async def _dispatcher(a, params, store, direction):
    """The dispatcher with its pacer process, which releases each bucket at
    its instant from a core of its own."""
    host, port = _hostport(a.interlock)
    core = pacer_core(a.core)
    log.info("pacer process for the %s direction, core %s", "inbound" if direction == P.INBOUND else "outbound", core)
    return ProcessDispatcher(params, (host, port), store, direction, core=core,
                             spin=a.spin_us / 1e6, max_slots=a.slots, ahead=a.ahead, link_mbps=a.link_mbps,
                             target=a.target, pace=a.rate_limit, delta_unit=a.delta_unit,
                             max_delay=a.max_delay_ms / 1000)


def _tunnel_gap(a, params: P.Params, frontend: bool) -> float:
    """--tunnel-gap-ms in seconds, or its default: how long the other
    side's own repair of a lost tunnel packet can take, with a margin. A
    repair from the sync: the bucket's end and the sync's trip, the lead
    (--ahead), the wait for a bucket's first slot and the resend's own
    bucket. Compute repairs from the sync alone (100 ms margin); the
    frontend also from the certificate audit, one interval after the
    packet's bucket at most (half an interval more as margin)."""
    if a.tunnel_gap_ms is not None:
        return a.tunnel_gap_ms / 1000
    bucket = params.bucket_ms / 1000
    sync = (a.ahead + 3) * bucket
    return sync + 0.1 if frontend else sync + 1.5 * params.bkt_num * bucket


def _tunnel_trip(a, params: P.Params) -> float:
    """The frontend tunnel's `trip`, the least time between two of its
    re-send requests: a packet's way to compute and what it causes back,
    each way the lead (--ahead) and up to three buckets more, with a 100 ms
    margin (113 ms at the defaults). Free packets: it only spares traffic."""
    return (2 * a.ahead + 3) * params.bucket_ms / 1000 + 0.1


def _tunnel_address(s: str) -> str | tuple[str, int]:
    """--tunnel-listen and tunnel-connect's address: HOST:PORT (TCP, the
    host given), or else the path of a Unix socket."""
    if "/" not in s and ":" in s:
        host, _, port = s.rpartition(":")
        if not host or not port.isdigit():
            raise SystemExit(f"{s}: HOST:PORT with the host given for TCP, or a path for a Unix socket")
        return host, int(port)
    if s.isdigit():
        raise SystemExit(f"{s}: HOST:PORT for TCP, or a path for a Unix socket")
    return s


def _add_tunnel(p: argparse.ArgumentParser) -> None:
    p.add_argument("--tunnel-gap-ms", type=float, default=None, help="the tunnel: how long a gap in what comes in waits "
                   "for the other side's own repair before a re-send request goes (default: the time that repair can "
                   "take, from the sync and on the frontend's side the certificate audit, with a margin; at the "
                   "defaults 108 ms at the frontend, 1508 ms at compute)")
    p.add_argument("--tunnel-rate", type=float, default=None, help="the tunnel: at most this many of its packets a "
                   "second from this node (default: no limit but one a bucket, in its first slot)")


def _check_target(target: float) -> None:
    """A packet is due `target` into its bucket and the pacer sends it only
    while it would land before the guard, at 1 - GUARD of the bucket; the
    pacer starts a bucket at its due time or later, so at a target at or
    past that line nothing would ever leave."""
    line = 1 - GUARD
    if not target < line:
        raise SystemExit(f"--target must be below {line:g}: the pacer cuts a bucket at {line:g} of it (the last {GUARD:g} "
                         f"is the guard), so a packet due at or past that never leaves")


def _hostport(s: str) -> tuple[str, int]:
    if s.startswith(("raw:", "tap:")):            # a raw-frame link: the interface or tap spec, no port
        return s, 0
    host, _, port = s.rpartition(":")
    return host or "0.0.0.0", int(port)


def _add_tap(p: argparse.ArgumentParser) -> None:
    p.add_argument("--nic", default=None, help="a tap link's source MAC: this node's NIC whose address every frame "
                   "carries (read from sysfs), e.g. eno3")
    p.add_argument("--peer-mac", default=None, help="a tap link's destination MAC: the peer node's NIC")


def _complete_taps(a, *fields: str) -> None:
    """`tap:<tap>` specs filled in with the fixed (dst, src) pair from
    --peer-mac and --nic; at most one tap per process, as one per node."""
    taps = [f for f in fields if getattr(a, f, "").startswith("tap:")]
    if len(taps) > 1:
        raise SystemExit(f"only one tap link per node (a tap takes one attacher): {', '.join(taps)}")
    from .links import tap_spec
    for f in taps:
        setattr(a, f, tap_spec(getattr(a, f), a.nic, a.peer_mac))


# --- keygen ------------------------------------------------------------------

KEY_FILES = (("master.key", 32), ("mac.key", 32), ("api.key", 16), ("engine.key", 32))     # name, bytes


def _mac_hex(s: str) -> bytes:
    """--mac-key: 64 hex digits, the 32 bytes most significant first."""
    if len(s) != 64 or any(c not in "0123456789abcdefABCDEF" for c in s):
        raise argparse.ArgumentTypeError("64 hex digits, please (32 bytes, the most significant first)")
    return bytes.fromhex(s)


def keygen(a) -> None:
    """The four keys, or those --only names: the missing ones or (--force)
    all of them; with --new-master a new master.key alone, and the used mark
    cleared; with --mac-key, mac.key alone holding that key (`_mac_key`)."""
    os.makedirs(a.keys, exist_ok=True)
    if a.mac_key is not None:
        _mac_key(a.keys, a.mac_key, a.force)
        return
    for name, n in KEY_FILES:
        path = os.path.join(a.keys, name)
        renew = a.force or (a.new_master and name == "master.key")
        if a.new_master and not renew:
            continue                                # --new-master: the other keys as they are
        if a.only and name not in a.only:
            continue
        if os.path.exists(path) and not renew:
            print(f"{path} exists, keeping it")
            continue
        with open(path, "w") as f:
            f.write(secrets.token_bytes(n).hex() + "\n")
        os.chmod(path, 0o600)
        print(f"wrote {path}")
    if a.new_master:
        for name in sorted(os.listdir(a.keys)):     # the mark, and a gate a claim left behind
            if name == USED or name.startswith(USED + "."):
                os.unlink(os.path.join(a.keys, name))
                print(f"removed {os.path.join(a.keys, name)}")


def _mac_key(directory: str, key: bytes, force: bool) -> None:
    """`directory`/mac.key holding `key`, the interlock image's MAC key:
    written when missing (or with `force`), kept when it holds that key; a
    file with another key stops the command and is left as it is."""
    path = os.path.join(directory, "mac.key")
    if os.path.exists(path) and not force:
        try:
            with open(path) as f:
                held = bytes.fromhex(f.read().strip())
        except ValueError:
            held = None
        if held != key:
            raise SystemExit(f"keygen: {path} is not the key given with --mac-key; left as it is (--force writes the "
                             f"given one)")
        print(f"{path} exists, keeping it")
        return
    with open(path, "w") as f:
        f.write(key.hex() + "\n")
    os.chmod(path, 0o600)
    print(f"wrote {path}")


def claim_master(directory: str, master: bytes) -> None:
    """Claim the master secret of `directory`/master.key for this
    frontend's session, before anything is sent: a master secret serves one
    session, since the pair keys count from 0 on every start. The mark
    `master.used` in `directory` holds the fingerprint of the master secret
    that has served a session (`crypto.fingerprint`). A mark with this
    one's fingerprint refuses the start (SystemExit); a mark for another
    master secret is replaced.

    Two frontends that start at once on the same master secret: the check
    and the new mark are made under a gate, `master.used.<fingerprint>`,
    created exclusively (O_EXCL), written, synced and then renamed over
    `master.used` (a plain rename, which replaces). Only one of them
    creates the gate; the other finds it there, or once it is renamed
    finds the mark, and is refused. A gate left by a start that died
    within the claim refuses this master secret until `keygen --new-master`
    clears it."""
    fp = fingerprint(master)
    key, mark = os.path.join(directory, "master.key"), os.path.join(directory, USED)
    gate = f"{mark}.{fp}"
    renew = f"Write a new one with `ilstack keygen --new-master {directory}` and start compute on the new key too"
    try:
        fd = os.open(gate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise SystemExit(f"frontend: another frontend is claiming {key} ({gate} exists; if none is starting, "
                         f"one stopped while claiming it). {renew}") from None
    try:
        with os.fdopen(fd, "w") as f:
            try:
                with open(mark, errors="replace") as m:
                    used = m.read().strip() == fp
            except FileNotFoundError:
                used = False
            if used:
                raise SystemExit(f"frontend: {key} has served a session already ({mark} holds its fingerprint), "
                                 f"and its pair keys would repeat. {renew}")
            f.write(fp + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(gate, mark)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(gate)
        raise


# --- compute, engine ---------------------------------------------------------

def _format(tokenizer, a):
    """The tokenizer's completion markers with the format flags."""
    if a.packet_tokens < 0 or (a.packet_tokens and a.max_new_tokens % a.packet_tokens):
        raise SystemExit("--max-new-tokens must be a multiple of --packet-tokens")
    if a.packet_tokens > P.S_MAX // P.TOKEN_UNIT:
        raise SystemExit(f"--packet-tokens: a packet carries at most {P.S_MAX // P.TOKEN_UNIT} tokens")
    return tokenizer.format(a.max_new_tokens, a.packet_tokens)


def _engine_format(a):
    """The completion markers, from the model's tokenizer as on the
    frontend; the mock engine's are the mock tokenizer's, here or behind a
    remote engine (--model mock), unless --mock-tokenizer names other
    tokenizer files (then --model names those behind a remote engine)."""
    from .tokenizers import HfTokenizer, MockTokenizer
    if a.engine == "mock" and a.mock_tokenizer != "mock":
        return _format(HfTokenizer(a.mock_tokenizer), a)
    mock = a.engine == "mock" or (a.engine == "remote" and a.model == "mock")
    return _format(MockTokenizer() if mock else HfTokenizer(a.model), a)


def _engine(a, fmt):
    from .engines import LlamaCppEngine, MockEngine, RemoteEngine, VllmEngine
    if a.engine == "mock":
        return MockEngine(fmt, a.mock_delay, a.mock_spread)
    if a.engine == "llamacpp":
        return LlamaCppEngine(a.engine_url, fmt, temperature=a.temperature, top_p=a.top_p, seed=a.seed)
    if a.engine == "remote":
        return RemoteEngine(_hostport(a.engine_at), fmt, _key(a.keys, "engine.key"), timeout=a.engine_timeout)
    mem = {} if a.gpu_mem is None else {"gpu_memory_utilization": a.gpu_mem}     # none: vLLM's own
    return VllmEngine(a.model, fmt, tensor_parallel_size=a.tensor_parallel, temperature=a.temperature,
                      top_p=a.top_p, seed=a.seed, **mem, **_engine_args(a.engine_arg))


async def _loaded_engine(a, fmt):
    """The engine, once its model is loaded: vLLM's loads in `_engine`,
    llama-server's on its own, and that one is waited for."""
    eng = _engine(a, fmt)
    if a.engine == "llamacpp":
        await eng.ready()
    return eng


# keys --engine-arg does not take: vLLM's engine arguments that have flags of their own, and VllmEngine's own
# keywords (the format and the sampling, which never reach AsyncEngineArgs)
_ENGINE_ARG_FLAGS = {"model": "set by --model", "tensor_parallel_size": "set by --tensor-parallel",
                     "gpu_memory_utilization": "set by --gpu-mem", "fmt": "the engine's own",
                     "temperature": "the sampling's, set by --temperature", "top_p": "the sampling's, set by --top-p",
                     "seed": "the sampling's, set by --seed"}


def _engine_arg(s: str) -> tuple[str, object]:
    """--engine-arg: KEY=VALUE, KEY a Python name, VALUE as JSON reads it
    (numbers, true/false, null, lists, objects) and otherwise the string."""
    key, eq, value = s.partition("=")
    if not eq or not key.isidentifier():
        raise argparse.ArgumentTypeError(f"not KEY=VALUE with KEY a name such as max_model_len: {s!r}")
    try:
        return key, json.loads(value)
    except ValueError:
        return key, value


def _engine_args(pairs: list[tuple[str, object]]) -> dict:
    """The --engine-arg pairs as keywords; a key given twice, or one with a
    flag of its own, stops the command."""
    args = {}
    for key, value in pairs:
        if key in _ENGINE_ARG_FLAGS:
            raise SystemExit(f"--engine-arg {key}: {_ENGINE_ARG_FLAGS[key]}")
        if key in args:
            raise SystemExit(f"--engine-arg {key}: given twice")
        args[key] = value
    return args


class _Stop:
    """Why a node stops, whichever comes first: TERM (a plain kill, or
    Slurm's scancel, which signals the batch step's first process: the node,
    as the job scripts start it with exec) or INT (Ctrl+C), or its pacer
    process gone. `asked` is set by either. The signals are taken through the event loop, so that the node's
    own shutdown (dispatcher and pacer, log, trace) runs to the end: uvicorn
    puts back the handlers it found when it finishes and raises the signal
    again, and that lands here too instead of in the default action, which
    would end the process before the shutdown."""

    def __init__(self, node: str, gone: asyncio.Event):
        self.node, self.gone = node, gone
        self.signal: str | None = None                             # the signal that asked for the stop
        self.asked = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, self._on_signal, sig)
        self._watch = asyncio.create_task(self._pacer_gone())

    def _on_signal(self, sig: signal.Signals) -> None:
        if self.asked.is_set():                                    # stopping already: a second signal changes nothing
            return
        log.info("%s: %s, stopping", self.node, sig.name)
        self.signal = sig.name
        self.asked.set()

    async def _pacer_gone(self) -> None:
        await self.gone.wait()
        self.asked.set()

    def done(self) -> None:
        """After the node's shutdown: a stop a signal asked for ends with
        exit status 0, one for the pacer gone with an error (status 1)."""
        self._watch.cancel()
        if self.signal is None and self.gone.is_set():
            raise SystemExit(f"{self.node}: the pacer process exited, stopping")
        log.info("%s: stopped", self.node)


async def compute(a) -> None:
    from .compute import ComputeNode
    from .engines import LinkRefused
    fmt = _engine_format(a)
    engine = await _loaded_engine(a, fmt)          # before the node starts: no request meets a server still loading
    pair = PairKeys(_key(a.keys, "master.key"))
    params = _params(a)
    dispatcher = await _dispatcher(a, params, MemoryLog(), P.OUTBOUND)
    tunnel = None
    if a.tunnel:
        from .messages import UNIT
        from .tunnel import ComputeTunnel
        tunnel = ComputeTunnel(dispatcher, params, _hostport(a.tunnel_target), fmt.packet_tokens * UNIT or params.s_max,
                               _tunnel_gap(a, params, frontend=False), rate=a.tunnel_rate,
                               max_delay=a.max_delay_ms / 1000, gather=a.tunnel_gather_ms / 1000)
    node = ComputeNode(params, dispatcher, pair, engine, fmt, tunnel=tunnel)
    stop = _Stop("compute", node.dispatcher.pacer_gone)

    def statistics() -> None:
        """The statistics line: each `STATS_PERIOD`, and once more after the stop."""
        log.info("compute %s dispatcher %s clock %s builder %s%s", vars(node.stats), vars(node.dispatcher.stats),
                 node.dispatcher.clock_stats(), node.dispatcher.builder_stats(),
                 "" if tunnel is None else f" tunnel {tunnel.statistics()}")
    await node.start()
    try:
        from .runtime import gc_watch
        gc_watch()
        if a.engine == "remote":
            try:                                    # now, so that a wrong key or format stops the start
                await engine.connect()
            except LinkRefused as e:
                raise SystemExit(f"compute: {e}")
            except (OSError, asyncio.TimeoutError) as e:
                log.warning("compute: no engine at %s yet (%s); the first request tries again", a.engine_at,
                            e or type(e).__name__)
            log.info("compute: remote engine at %s (sampling is set there), interlock at %s, %s", a.engine_at,
                     a.interlock, fmt)
        else:
            log.info("compute: %s engine, interlock at %s, %s, temperature %s top_p %s seed %s", a.engine, a.interlock,
                     fmt, a.temperature, a.top_p, a.seed)
        if tunnel is not None:
            log.info("compute: tunnel to %s, re-send requests after a gap of %g ms, bytes gathered for up to %g ms",
                     a.tunnel_target, tunnel.endpoint.settings.gap_wait * 1000, tunnel.endpoint.settings.gather * 1000)
        while not stop.asked.is_set():
            try:
                await asyncio.wait_for(stop.asked.wait(), STATS_PERIOD)
            except asyncio.TimeoutError:
                statistics()
    finally:
        await node.stop()
        statistics()                                # the last window, up to the stop
    stop.done()


async def engine(a) -> None:
    """The engine alone, for a compute node on another machine (`compute --engine remote`)."""
    from .engines import serve
    fmt = _engine_format(a)
    eng = await _loaded_engine(a, fmt)              # listen once the model is loaded
    server = await serve(eng, fmt, _key(a.keys, "engine.key"), *_hostport(a.listen))
    log.info("engine: %s%s on %s, %s, temperature %s top_p %s seed %s", a.engine,
             f" (tokenizer {a.mock_tokenizer}, {a.mock_delay:g} s a packet{', answers of 1-3 packets' if a.mock_spread else ''})"
             if a.engine == "mock" else " " + a.model,
             a.listen, fmt, a.temperature, a.top_p, a.seed)
    async with server:
        await server.serve_forever()


# --- frontend ----------------------------------------------------------------

async def frontend(a) -> None:
    import uvicorn
    from .api import create_app
    from .frontend import Frontend
    from .tokenizers import HfTokenizer, MockTokenizer
    params = _params(a)
    tokenizer = MockTokenizer() if a.tokenizer == "mock" else HfTokenizer(a.tokenizer)
    fmt = _format(tokenizer, a)
    store = _file_log(a.log_dir) if a.log_dir else MemoryLog()
    master = _key(a.keys, "master.key")
    keys = {_key(a.keys, "api.key").hex()} if a.api_keys == "keys" else set(filter(None, a.api_keys.split(",")))
    claim_master(a.keys, master)                    # before anything is sent
    dispatcher = await _dispatcher(a, params, store, P.INBOUND)
    tunnel = None
    if a.tunnel_listen:
        from .tunnel import FrontendTunnel
        where = _tunnel_address(a.tunnel_listen)            # before anything starts: a bad address stops the start
        tunnel = FrontendTunnel(dispatcher, params, _tunnel_gap(a, params, frontend=True), rate=a.tunnel_rate,
                                trip=_tunnel_trip(a, params), max_delay=a.max_delay_ms / 1000)
    fe = Frontend(params, dispatcher, PairKeys(master), store, fmt, timeout=a.timeout, retries=a.retries, tunnel=tunnel)
    stop = _Stop("frontend", fe.dispatcher.pacer_gone)

    def statistics() -> None:
        """What `/health` shows, each `STATS_PERIOD` and once more after the
        stop; each line starts the next window of the measures."""
        log.info("%s", " ".join(f"{k} {v}" for k, v in fe.statistics(reset=True).items()))
    await fe.start()
    prover = watch = report = None
    try:
        from .runtime import gc_watch
        gc_watch()
        if a.prover_cmd:
            from .zkp import Prover
            prover = Prover(params, store, shlex.split(a.prover_cmd),
                            a.proof_dir or tempfile.mkdtemp(prefix="ilstack-proofs-"), timeout=a.prover_timeout,
                            keep=a.prover_keep, workers=a.prover_workers)
            log.info("frontend: proofs by `%s`, kept in %s", a.prover_cmd, prover.directory)
        if tunnel is not None:
            if isinstance(where, tuple):
                where = f"{where[0]}:{await tunnel.listen(*where)}"
            else:
                where = await tunnel.listen_unix(os.path.abspath(where))
            log.info("frontend: tunnel on %s (`ilstack tunnel-connect %s` as an ssh ProxyCommand), re-send "
                     "requests after a gap of %g ms", where, where, tunnel.endpoint.settings.gap_wait * 1000)
        app = create_app(fe, tokenizer, a.model_name, keys, prover=prover)
        host, port = _hostport(a.http)
        log.info("frontend: interlock at %s, API on %s:%d, %s", a.interlock, host, port, fmt)
        server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="info",
                                               log_config=None))   # its lines go to the root logger, as ours do

        async def stop_serving() -> None:
            await stop.asked.wait()
            server.should_exit = True

        async def periodic_statistics() -> None:
            while True:
                await asyncio.sleep(STATS_PERIOD)
                statistics()
        watch = asyncio.create_task(stop_serving())
        report = asyncio.create_task(periodic_statistics())
        await server.serve()
    finally:
        for task in (watch, report):
            if task is not None:
                task.cancel()
        if prover is not None:
            prover.close()
        await fe.stop()
        statistics()                                # the last window, up to the stop
    stop.done()


# --- export ------------------------------------------------------------------

def export(a) -> int:
    """Exit status 0: the entry is written, or the two entries of a later
    packet of a response (`--out`, and the same name with `.before` ahead
    of its extension). 3: no packet at the position, nothing written. An
    exchange that is not exported ends with the reason. The key material
    is the log's: no key file is read."""
    from .export import ExportError, export_entries, write_entry
    if not os.path.isfile(os.path.join(a.log_dir, "packets.bin")):
        raise SystemExit(f"{a.log_dir}: not a frontend log directory (no packets.bin)")
    store = _file_log(a.log_dir)
    try:
        made = export_entries(store, a.bucket, a.slot)
    except ExportError as e:
        raise SystemExit(f"bucket {a.bucket} slot {a.slot}: not exported: {e}")
    finally:
        store.close()
    if made is None:
        print(f"bucket {a.bucket} slot {a.slot}: no packet at this position, nothing to export")
        return 3
    root, ext = os.path.splitext(a.out)
    paths = [a.out, root + ".before" + ext][:len(made)]
    for path, entry in zip(paths, made):
        write_entry(path, entry)
    entry = made[0]
    said = (f"bucket {a.bucket} slot {a.slot}: packet {len(entry['ids_out'])} of its response, "
            f"request of {len(entry['ids_in'])} packets ({len(entry['tokens_in'])} tokens): ")
    if len(made) == 1:
        print(said + f"one proof, over {len(entry['tokens_out'])} response tokens: {a.out}")
    else:
        print(said + f"two proofs, over {len(entry['tokens_out'])} response tokens with the packet: {paths[0]}, "
              f"and over {len(made[1]['tokens_out'])} before it: {paths[1]}")
    return 0


# --- verify ------------------------------------------------------------------

PAGE = 1000                     # certificates asked for per request


class AnchorLog:
    """The verifier's anchors from run to run: a file of JSON lines that
    `anchor` appends to (and syncs) and `verify` reads, never rewritten. Two
    kinds of line:

    {"kind": "nonce", "nonce": <hex>, "t": <s>}
        a nonce, written before it is sent, so that a certificate echoing it
        is known for the verifier's even when its run failed;
    {"kind": "anchor", "nonce": <hex>, "certificate": <hex>, "t_sent": <s>,
     "t_received": <s>, "stream": <n>}
        an anchor: the certificate that echoed the nonce, the verifier's
        clock (Unix time) when the nonce was sent and when the certificate
        came back, and the stream it is in, counted from 1.

    Other keys in a line, such as "charged", are ignored. A last line cut
    short (a run killed while writing it) is left out, and cut off the file
    at the next write."""

    def __init__(self, path: str):
        from .verifier import Anchor
        self.path = path
        self.anchors: list = []
        self.nonces: list[bytes] = []
        self._cut: int | None = None            # where a last line cut short begins
        try:
            with open(path, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            return
        lines = data.split(b"\n")
        for i, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                d = json.loads(line)
                if d["kind"] == "nonce":
                    self.nonces.append(bytes.fromhex(d["nonce"]))
                elif d["kind"] == "anchor":
                    self.anchors.append(Anchor(bytes.fromhex(d["nonce"]), P.Certificate.unpack(bytes.fromhex(d["certificate"])),
                                               float(d["t_sent"]), float(d["t_received"]), int(d["stream"])))
                else:
                    raise ValueError(f"kind {d['kind']!r}")
            except (KeyError, TypeError, ValueError) as e:
                if i == len(lines) - 1:                         # no newline after it: cut short
                    self._cut = len(data) - len(line)
                    break
                raise SystemExit(f"{path}, line {i + 1}: not a line of an anchor log ({e})")

    def nonce(self, nonce: bytes) -> None:
        self._append({"kind": "nonce", "nonce": nonce.hex(), "t": time.time()})

    def anchor(self, x) -> None:
        self._append({"kind": "anchor", "nonce": x.nonce.hex(), "certificate": x.certificate.pack().hex(),
                      "t_sent": x.t_sent, "t_received": x.t_received, "stream": x.stream})

    def _append(self, d: dict) -> None:
        if self._cut is not None:
            os.truncate(self.path, self._cut)
            self._cut = None
        with open(self.path, "a") as f:
            f.write(json.dumps(d) + "\n")
            f.flush()
            os.fsync(f.fileno())


def _buckets(cert: P.Certificate) -> str:
    return f"{cert.bkt_start}..{cert.bkt_start + cert.bkt_num - 1}"


def _position(s: str) -> tuple[int, int]:
    """BUCKET:SLOT, as `verify --position` takes it."""
    bucket, colon, slot = s.partition(":")
    try:
        if colon and int(bucket) >= 0 and int(slot) >= 0:
            return int(bucket), int(slot)
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"not BUCKET:SLOT, two whole numbers from 0 on: {s!r}")


def _whole(s: str) -> int:
    """A whole number from 1 on, as --prover-workers, --prover-keep and --zkp-jobs take it."""
    try:
        if int(s) >= 1:
            return int(s)
    except ValueError:
        pass
    raise argparse.ArgumentTypeError(f"not a whole number from 1 on: {s!r}")


def _in_thread(fn: Callable, *args) -> concurrent.futures.Future:
    """`fn(*args)` run in a daemon thread of its own, which an exit does not
    wait for: what it returns or raises, in the future."""
    future = concurrent.futures.Future()

    def run():
        try:
            future.set_result(fn(*args))
        except BaseException as e:
            future.set_exception(e)
    threading.Thread(target=run, daemon=True).start()
    return future


def _failure(e: Exception) -> str:
    """What went wrong with a request to the frontend, or with its reply."""
    if isinstance(e, urllib.error.HTTPError):
        try:
            detail = json.loads(e.read()).get("detail")
        except Exception:
            detail = None
        return f"HTTP {e.code}" + (f": {detail}" if detail else "")
    return f"{type(e).__name__}: {e}"


def _rate(certifier: float, low: float, high: float) -> str:
    """How far the bucket counter's time over the anchoring interval, from
    the last anchor to the new one, lies outside what the verifier's clock
    allows (`Verifier.elapsed`)."""
    from .verifier import DRIFT, NONCE_LAG
    off = f"{low - certifier:.6f} s behind" if certifier < low else f"{certifier - high:.6f} s ahead"
    return (f"{certifier:.6f} s by the buckets from the last anchor's interval to this one's, {low:.6f} to {high:.6f} s "
            f"by the verifier's clock (the anchors' times, a nonce lag of {NONCE_LAG:g} buckets and "
            f"{DRIFT * 1e6:g} ppm drift allowed): {off}")


class _Refused(SystemExit):
    """A refusal on the frontend's side (other interlock settings, no
    certificates): it ends a run, its message the last words; in a standing
    `anchor` it ends only its round, whose output it is."""


class _Frontend:
    """The frontend's verifier API as `anchor` and `verify` reach it
    (--frontend, --api-key or api.key from --keys, --http-timeout)."""

    def __init__(self, a):
        self.cmd, self.url, self.timeout = a.cmd, a.frontend.rstrip("/"), a.http_timeout
        self.key = a.api_key or _key(a.keys, "api.key").hex()

    def __call__(self, path: str, body=None):
        """The JSON reply to a GET, or to a POST of `body`."""
        req = urllib.request.Request(self.url + path, method="POST" if body is not None else "GET",
                                     headers={"Authorization": f"Bearer {self.key}", "Content-Type": "application/json"},
                                     data=None if body is None else json.dumps(body).encode())
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.load(r)

    def settings(self, params: P.Params, nothing: str) -> None:
        """The interlock's settings are the verifier's own (--num-slot,
        --bkt-num, --bucket-ms, --device); the frontend's report of them is
        compared with them and used for nothing else. Where they differ, the
        run ends (`_Refused`), saying `nothing` was done."""
        reported = self("/verifier/params")
        reported = reported if isinstance(reported, dict) else {}
        differ = [f"{name}: this verifier's {getattr(params, name)} (--{name.replace('_', '-')}), the frontend's "
                  f"{reported.get(name)}"
                  for name in ("num_slot", "bkt_num", "bucket_ms", "device") if reported.get(name) != getattr(params, name)]
        if differ:
            raise _Refused(f"{self.cmd}: the frontend reports other interlock settings than this verifier's; nothing "
                           f"{nothing}:\n  " + "\n  ".join(differ))

    def certificates(self, lo: int, hi: int) -> list[P.Certificate]:
        """The certificates the prover holds with BKT_START in lo..hi, every
        page of them. An HTTP error or a reply without a page raises."""
        out, after = [], lo - 1
        while True:
            page = self(f"/verifier/certificates?after={after}&limit={PAGE}")["certificates"]
            certs = []
            for h in page:
                with contextlib.suppress(TypeError, ValueError):         # not a certificate: as if not held
                    certs.append(P.Certificate.unpack(bytes.fromhex(h)))
            out += [c for c in certs if lo <= c.bkt_start <= hi]
            last = max((c.bkt_start for c in certs), default=after)
            if len(page) < PAGE or last >= hi or last <= after:
                return out
            after = last


def anchor(a) -> int:
    """One anchor, written to the anchor log; nothing is challenged. With
    --anchoring-interval, a standing run: one at once and then one each
    anchoring interval until stopped (`_standing`), each made as a run makes
    its one (`_anchor_round`). A fresh nonce, written to the log before it
    is sent, and the certificate that echoes it, checked (`Verifier.anchor`).
    Against the log's last anchor it is in the same stream when the bucket
    counter moved forward, at the bucket rate by the verifier's clock, and
    every CHAIN link between the two that the prover holds both ends of
    holds (`Verifier.counter`, `Verifier.links`). Else it is the first
    anchor of a new stream, and every certificate from bucket zero up to and
    including its own has to be empty (`Verifier.start`). The anchor is
    numbered by its place in the log, counted from 1, as `verify --between`
    names it. Time outside an anchored stream is charged at the link's full
    rate: from the last anchor to now when no anchor is made, from a
    stream's last anchor to the next stream's first when a stream ended, and
    up to a stream's first anchor when that fails the start check. Exit
    status 1 when no anchor is made or the start check fails, in any round
    of a standing run, else 0."""
    if not a.link_mbps > 0:
        raise SystemExit("--link-mbps must be above 0")
    if a.anchoring_interval is not None and not a.anchoring_interval > 0:
        raise SystemExit("--anchoring-interval must be above 0")
    call, mac = _Frontend(a), _key(a.keys, "mac.key")
    if a.anchoring_interval is None:
        return _anchor_round(a, call, mac)
    return _standing(a.anchoring_interval, lambda: _anchor_round(a, call, mac))


def _anchor_round(a, call: _Frontend, mac: bytes) -> int:
    """One anchor (`anchor`), against the anchor log as it stands: the log
    is all a round hands on, to the next round or the next run. A frontend
    that does not answer makes no anchor, its time charged as such."""
    from .verifier import Verifier, bits
    params = _params(a)
    book = AnchorLog(a.anchor_log)
    v = Verifier(mac, params, list(book.anchors), list(book.nonces))
    n, seconds = params.bkt_num, params.bucket_ms / 1000.0
    prev = v.anchors[-1] if v.anchors else None
    failed = (OSError, KeyError, TypeError, ValueError, http.client.HTTPException)    # a request, or its reply

    def held(lo, hi) -> list[P.Certificate]:
        """`_Frontend.certificates`, before the anchor is logged: without them, nothing is."""
        try:
            return call.certificates(lo, hi)
        except failed as e:
            raise _Refused(f"anchor: no certificates from the frontend ({_failure(e)}); the anchor is not logged")

    def full_rate(s: float) -> str:
        return f"{s:.3f} s charged at the link's full rate, {bits(s * a.link_mbps * 1e6)}"

    def unanchored(said: str) -> int:
        """No anchor: the time since the last one is not covered."""
        print(said)
        print("no earlier anchor to count the time from" if prev is None else
              f"stream {prev.stream}, from its last anchor to now: {full_rate(time.time() - prev.t_sent)}")
        return 1

    try:
        call.settings(params, "anchored")
    except failed as e:
        return unanchored(f"anchor: no settings from the frontend ({_failure(e)})")

    # 1. one anchor: the nonce logged before it is sent
    nonce = v.new_nonce()
    book.nonce(nonce)
    v.nonces.append(nonce)
    t0 = time.time()
    try:
        cert = P.Certificate.unpack(bytes.fromhex(call("/verifier/nonce", {"nonce": nonce.hex()})["certificate"]))
        res = v.anchor(nonce, cert, t0, time.time())
        new = res["anchor"]
        said = (f"anchor {len(v.anchors) + 1}: certificate for buckets {_buckets(cert)}" if new is not None else
                f"anchor: certificate for buckets {_buckets(cert)}: FAILED "
                f"{({k: x for k, x in res['checks'].items() if not x})}")
    except failed as e:
        new, said = None, f"anchor: no certificate echoed the nonce ({_failure(e)})"
    if new is None:
        return unanchored(said)

    # 2. the same stream as the last anchor, or a new one
    links = None
    if prev is not None:
        counter = v.counter(new)
        if all(counter.values()):
            links = v.links(new, held(prev.certificate.bkt_start, new.certificate.bkt_start))
    same = links is not None and not links["broken"]
    new.stream = prev.stream if same else prev.stream + 1 if prev is not None else 1
    if prev is None:
        print(f"{said}: stream {new.stream}, the first anchor")
    elif same:
        print(f"{said}: stream {new.stream}, the bucket counter moved forward at the bucket rate")
        missing = links["missing"]
        print(f"chain: {links['between']} certificates between the anchors, every link holds" if not missing else
              f"chain: {len(missing)} of the {links['between']} certificates between the anchors not held, the first "
              f"of them for buckets {missing[0]}..{missing[0] + n - 1}; links checked where both ends are held, the "
              f"rest rests on the bucket counter")
        v.anchors.append(new)
        book.anchor(new)
        return 0
    else:
        why = ("the bucket counter went back" if not counter["monotonic"] else
               "the bucket counter moved at another rate than the verifier's clock: " + _rate(*v.elapsed(new))
               if not counter["rate"] else
               f"the certificate for buckets {links['broken'][0]}.. is not linked to the one before")
        print(f"{said}: a new stream, stream {new.stream} ({why})")
        print(f"stream {prev.stream} ended: from its last anchor to this one, {full_rate(new.t_received - prev.t_sent)}")

    # 3. a stream's first anchor: everything up to it empty
    start = v.start(new, held(0, new.certificate.bkt_start))
    v.anchors.append(new)
    book.anchor(new)
    if start["ok"]:                                             # held ones are checked empty, the rest computed so
        before, linked, off = start["before"], start["linked"], start["held"] - start["linked"]
        print(f"start check: {before} certificate{'' if before == 1 else 's'} from bucket zero to the anchor's: "
              f"{linked} held and linked in, each checked to be empty, the other {before - linked} computed as empty"
              + (f" ({off} intervals with a held certificate off that chain)" if off else "")
              + "; the chain arrives at the anchor's CHAIN and the anchor's certificate is empty: OK")
        return 0
    c = start["checks"]
    why = ("the anchor's certificate is not on the stream's grid" if not c["aligned"] else
           "the anchor's certificate is not empty" if not c["empty"] else
           "the anchor's CHAIN is not that of an empty stream from bucket zero")
    if start["traffic"] is not None:
        why += f"; a certificate with packets held for buckets {start['traffic']}.."
    if start["foreign"] is not None:
        why += f"; one with a nonce the verifier did not send for buckets {start['foreign']}.."
    print(f"start check FAILED: {why}")
    print(f"stream {new.stream} before the anchor: {full_rate((new.end + 1) * seconds)}")
    return 1


class _Waits:
    """The waits of a standing `anchor` between its rounds, cut short by
    TERM (a plain kill, Slurm's scancel) or INT (Ctrl+C): `signal` is the
    one that came. A round in flight runs to its end and the run stops
    after it. The handler wakes the wait through a pipe, as a wait goes on
    after a handler that returns."""

    def __init__(self):
        self.signal: str | None = None
        self._r, self._w = os.pipe()
        os.set_blocking(self._w, False)
        self._before = {sig: signal.signal(sig, self._on_signal) for sig in (signal.SIGTERM, signal.SIGINT)}

    def _on_signal(self, sig: int, frame) -> None:
        if self.signal is None:
            self.signal = signal.Signals(sig).name
            os.write(self._w, b"\0")

    def __call__(self, seconds: float) -> bool:
        """Waits `seconds`, or less when a signal comes: whether one came."""
        if self.signal is None:
            select.select([self._r], [], [], max(seconds, 0.0))
        return self.signal is not None

    def close(self) -> None:
        for sig, handler in self._before.items():
            signal.signal(sig, handler)
        os.close(self._r)
        os.close(self._w)


def _standing(interval: float, one) -> int:
    """`one` (a round: its exit status) at once and then every `interval`
    seconds, on a fixed grid from the first round's start, until TERM or
    INT (`_Waits`). A round that runs past grid points is followed at the
    next one still ahead, with no rounds to catch up. Each round's output
    starts with the UTC time it started and is flushed at its end; a
    refusal (`_Refused`) is its output, and the run goes on. Exit status 1
    when a round's was, else 0."""
    status, start, k = 0, time.monotonic(), 0
    waits = _Waits()
    try:
        while True:
            now = time.time()
            print(f"round at {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(now))}.{int(now % 1 * 1000):03d} UTC")
            try:
                status |= one()
            except _Refused as e:
                print(e.code)
                status = 1
            sys.stdout.flush()
            k = max(k + 1, int((time.monotonic() - start) // interval) + 1)        # the next grid point still ahead
            if waits(start + k * interval - time.monotonic()):
                log.info("anchor: %s, stopped", waits.signal)
                return status
    finally:
        waits.close()


def verify(a) -> int:
    """Challenges over an anchored period, between two anchors of one
    stream from the anchor log (`ilstack anchor` makes them): by default the
    log's last two, or the two --between names; the buckets after the first
    one's interval up to the end of the second one's. It sends no nonce and
    writes nothing, so an anchored period can be challenged by any number of
    runs. Each finding a line. Every packet opened (the challenged one, the
    one it references, those of a proof's lists) counts only under the
    stream's own certificate
    for its bucket, found by CHAIN from the stream's anchors, outside the
    period too, back to the stream's first anchor; a packet opened in a
    bucket without one fails the challenge. The draw covers every bucket of
    the period, with or without a certificate of the stream: a challenge in
    a bucket without one is NO CERTIFICATE, nothing is asked of the frontend
    for it, and it pays the most its slot can carry. A challenge passes when
    its opening verifies and, with --zkp-verify, a filled slot's proof is
    accepted. In the output direction every challenge's line ends with a
    charge. A passed one's is its own. One that did not pass pays, part by
    part, what its opening showed as shown and what it did not show at its
    most: without an opening that verifies, the most its slot can carry
    (`Verifier.worst_case`); after one, a filled slot's type and REFERENCE
    as opened and the most its payload can carry (`Verifier.worst_payload`).
    A tunnel packet (one that references nothing) is charged that way too,
    and passes when its opening verifies: no proof covers it, and none is
    counted or checked, with --zkp-verify or without; its line says so.
    (With --zkp-verify its challenge goes to the frontend as any other, the
    slot's content being known only from the opening; the frontend refuses
    to export the packet, runs no prover for it, and that refusal is not
    looked at.)
    Of those challenges, one in a bucket without a certificate of the
    stream is NO CERTIFICATE, one the frontend answers without an opening
    (`NotOpened`) is NOT OPENED, and a filled slot whose opening verified
    and whose reply holds no proof is NOT PROVEN: neither verified nor
    failed, and the run goes on. What the prover gave and does not check is
    FAILED. Exit status 0 when every check passed; the charges leave it
    alone. A position drawn more than once is challenged once, and each of
    its draws is a line and a count of its own with that challenge's
    outcome. With --zkp-verify, every challenge is sent before any reply is
    waited for; a reply that comes whole (no proof to wait for) is checked
    as it comes, and only its outcome kept; the others are collected in
    order and their proofs checked by up to --zkp-jobs runs of the verify
    command at once, and the lines come in the challenges' order. Any end
    of a check but an accept rejects
    the proof (`zkp.check_proof`), a verify command that cannot be started,
    is ended by a signal or runs out of time included, and the line says
    why. A verify command whose program is not found is refused before any
    challenge is sent.

    A test aid: with --position the challenges are the positions named, in
    the order given, in place of drawn ones. Each must be one a draw could
    give, a bucket of the period; the first that is not is refused, with the
    period's buckets, before any challenge is sent."""
    from .verifier import Chain, Charge, NotOpened, Opening, StreamCertificates, Verifier
    zkp = shlex.split(a.zkp_verify) if a.zkp_verify else None
    if zkp is not None and not a.model_hash:
        raise SystemExit("--zkp-verify needs --model-hash")
    if zkp is not None and a.direction != "outbound":
        raise SystemExit("--zkp-verify challenges the output direction")
    if zkp is not None and (not zkp or shutil.which(zkp[0]) is None):     # the operator's own command line
        raise SystemExit(f"--zkp-verify {a.zkp_verify!r}: {(zkp or [''])[0]!r} is not found or not executable; "
                         f"nothing challenged")
    if not 0 < a.fill_chance < 1:
        raise SystemExit("--fill-chance must be between 0 and 1")
    for bucket, slot in a.position or ():
        if slot >= a.num_slot:
            raise SystemExit(f"--position {bucket}:{slot}: a bucket has slots 0..{a.num_slot - 1} (--num-slot)")
    challenges = len(a.position) if a.position else 8 if a.n is None else a.n
    call, params = _Frontend(a), _params(a)
    call.settings(params, "challenged")
    book = AnchorLog(a.anchor_log)
    v = Verifier(_key(a.keys, "mac.key"), params, list(book.anchors), list(book.nonces), fill_chance=a.fill_chance)
    n = params.bkt_num

    # 1. the anchored period: two anchors of one stream, the first before the second
    count = len(v.anchors)
    if count < 2:
        raise SystemExit(f"verify: the anchor log holds {count} anchor{'' if count == 1 else 's'}; an anchored "
                         f"period lies between two anchors of one stream (ilstack anchor makes them); nothing "
                         f"challenged")
    first, second = a.between or (count - 1, count)
    if not (1 <= first <= count and 1 <= second <= count):
        raise SystemExit(f"verify: --between {first} {second}: the anchor log holds anchors 1..{count}; nothing "
                         f"challenged")
    if first >= second:
        raise SystemExit(f"verify: --between {first} {second}: the first anchor has to come before the second; "
                         f"nothing challenged")
    before, after = v.anchors[first - 1], v.anchors[second - 1]
    if before.stream != after.stream:
        named = (f"--between {first} {second}: anchors {first} and {second}" if a.between else
                 f"the anchor log's last two anchors, {first} and {second},")
        raise SystemExit(f"verify: {named} are of streams {before.stream} and {after.stream}; an anchored period "
                         f"lies within one stream" + ("" if a.between else ", --between names one")
                         + "; nothing challenged")

    # 2. the range: every bucket of the period, with the stream's certificates for it, by CHAIN between the two
    try:
        held = call.certificates(before.certificate.bkt_start, after.certificate.bkt_start)
    except (OSError, KeyError, TypeError, ValueError) as e:
        raise SystemExit(f"verify: no certificates from the frontend ({_failure(e)}); nothing challenged")
    cov = v.coverage(before, after, held)
    print(f"anchored period: anchors {first} and {second} of the anchor log, stream {after.stream}")
    print(f"range: buckets {cov.low}..{cov.top}, {cov.covered} of them with a certificate of the stream")
    for lo, hi in cov.missing:
        print(f"no certificate for buckets {lo}..{hi}: in the draw, a challenge there is charged the most its slot "
              f"can carry")
    for bucket, slot in a.position or ():
        if not cov.low <= bucket <= cov.top:
            raise SystemExit(f"--position {bucket}:{slot}: not a position a draw could give, whose bucket lies in "
                             f"the range; the range: buckets {cov.low}..{cov.top}; nothing challenged")

    proofs = (("", "proof_bytes"), ("-before", "proof_before_bytes"))   # with the packet, then before it
    unsent: list[int] = []                                      # with --zkp-verify: challenges not sent yet, in order
    pending: dict[int, object] = {}                             # a challenge sent -> its reply, pending, or what sending
                                                                # raised; None: settled as it was sent
    collected: dict[int, object] = {}                           # -> (its reply or None, its proofs), or what collecting raised
    todo: queue.Queue[int | None] = queue.Queue()               # challenges collected, in order, for the checks
    jobs = threading.BoundedSemaphore(a.zkp_jobs)               # a run of the verify command holds one
    outcomes: dict[int, object] = {}                            # a challenge settled -> its outcome or what it raised,
                                                                # until said
    said = threading.Condition()

    def send(i, busy_ok=True) -> bool:
        """Challenge i sent to the frontend, its pending reply or what sending
        raised kept. A reply whole as it comes, with no proof to download
        (an empty slot, a packet that does not open), is not kept: the
        challenge is settled at once. False, with nothing kept, when the
        frontend refuses it as busy (as many proofs waiting as it takes) and
        `busy_ok`."""
        try:
            got = call("/verifier/challenge", {"bucket": positions[i][1], "slot": positions[i][2]})
        except urllib.error.HTTPError as e:
            if e.code == 501:
                raise SystemExit("the frontend runs no prover command (ilstack frontend --prover-cmd)")
            if e.code == 503 and busy_ok:
                return False
            got = e
        except Exception as e:                                  # the challenge's outcome, reported in its turn
            got = e
        if isinstance(got, dict) and got.get("status") == "done" and got.get("proof_bytes") is None:
            pending[i], collected[i] = None, (got, {})
            settle(i)
        else:
            pending[i] = got
        return True

    def send_more() -> None:
        """The challenges not sent yet, in order, while the frontend takes them."""
        while unsent and send(unsent[0]):
            del unsent[0]

    def wait(reply, since):
        """A challenge's reply (opening, and proof or error): the one sent
        back when it is whole, else polled for at once and then every --poll
        seconds, up to --zkp-timeout from `since`. None: no reply in time."""
        deadline = since + a.zkp_timeout
        while reply["status"] != "done":
            reply = call(f"/verifier/challenge/{reply['id']}")
            if reply["status"] != "done":
                if time.monotonic() >= deadline:
                    return None
                time.sleep(a.poll)
        return reply

    def fetch(i, reply) -> dict[str, object]:
        """The proofs a reply holds, downloaded: for each ("" with the
        packet, "-before" before it) the file, or what downloading it raised,
        which is raised where the proof is checked."""
        got: dict[str, object] = {}
        if reply is None or reply.get("error") or reply.get("proof_bytes") is None:
            return got
        directory = kept or os.path.join(scratch, str(i + 1))
        os.makedirs(directory, exist_ok=True)
        _, bucket, slot = positions[i]
        for which, size in proofs:
            if reply.get(size) is None:
                continue
            path = os.path.join(directory, f"challenge-{i + 1}-bucket-{bucket}-slot-{slot}{which.replace('-', '.')}.proof")
            req = urllib.request.Request(f"{call.url}/verifier/challenge/{reply['id']}/proof{which}",
                                         headers={"Authorization": f"Bearer {call.key}"})
            try:
                with urllib.request.urlopen(req, timeout=a.http_timeout) as r, open(path, "wb") as f:
                    shutil.copyfileobj(r, f, 1 << 20)
                got[which] = path
            except Exception as e:
                got[which] = e
        return got

    def collect() -> None:
        """The replies in the challenges' order, each one's proofs
        downloaded as it comes in (the frontend keeps only its newest
        replies), each challenge then handed to the checks; one settled as it
        was sent is passed over. The challenges
        not sent yet go as the frontend takes them; one it still refuses when
        its reply is next is sent once more, and a refusal then fails it. The
        first reply is waited for from the sending, each later one from the
        reply before it."""
        since = time.monotonic()
        for i, (_, bucket, _) in enumerate(positions):
            if i in share:                                      # a position drawn before: challenged with that draw
                continue
            if cov.certificate(bucket) is not None:
                try:
                    send_more()
                    if unsent and unsent[0] == i:
                        send(i, busy_ok=False)
                        del unsent[0]
                    got = pending.pop(i)
                    if got is None:
                        since = time.monotonic()
                        continue
                    if not isinstance(got, BaseException):
                        reply = wait(got, since)
                        got = reply, fetch(i, reply)
                except BaseException as e:
                    got = e
                collected[i] = got
                since = time.monotonic()
            todo.put(i)
        for _ in range(a.zkp_jobs):
            todo.put(None)

    def check() -> None:
        """Challenges as they are collected, each to its end (`settle`); its
        downloaded proofs go then, unless kept."""
        while (i := todo.get()) is not None:
            try:
                settle(i)
            finally:
                if scratch is not None:
                    shutil.rmtree(os.path.join(scratch, str(i + 1)), ignore_errors=True)

    def settle(i) -> None:
        """Challenge i to its end, its outcome kept until every draw of its
        position has said it; what else ended it is raised there."""
        try:
            got = challenged(i, *positions[i])
        except (OSError, KeyError, TypeError, ValueError) as e:    # OSError: HTTP errors, a frontend gone, timeouts
            cause = _failure(e)                                 # once: it reads an HTTP error's body
            got = f"FAILED ({cause})", "failed", 0, cause, None
        except BaseException as e:
            got = e
        with said:
            outcomes[i] = got
            said.notify_all()

    def outcome(i):
        """Challenge i's outcome once it is settled; kept while a later draw
        of its position is still to say it."""
        with said:
            said.wait_for(lambda: i in outcomes)
            if later.get(i):
                later[i] -= 1
                got = outcomes[i]
            else:
                got = outcomes.pop(i)
        if isinstance(got, BaseException):
            raise got
        return got

    def proof(reply, op, fetched) -> tuple[bool | None, str, float | None]:
        """The proof, or the two proofs, of a packet whose opening verified:
        (accepted, what to report, U in bits if the proofs gave one);
        accepted is None when the reply holds no proof, with the reason. The
        packet lists of the reply are checked first; they say how many
        proofs there have to be and what each is checked against. With
        --zkp-jobs above one, two proofs are checked side by side, and what
        is reported is what checking them one after the other would give."""
        from .zkp import Verdict, check_proof, difference
        if reply.get("error") or reply.get("proof_bytes") is None:
            return None, reply.get("error") or "no proof in the reply", None
        try:
            chain = Chain.from_json(reply["chain"])
        except (KeyError, TypeError, ValueError):
            return False, "no packet lists with the proof", None
        lists = v.check_chain(op, chain, stream)
        if not lists["verified"]:
            return False, "packet lists FAILED " + str({k: ok for k, ok in lists["checks"].items() if not ok}), None

        def one(values, which, size):
            if reply.get(size) is None:
                return None, "no proof of the response before the packet in the reply", None
            path = fetched[which]
            if isinstance(path, BaseException):
                raise path
            if os.path.getsize(path) != reply[size]:
                return False, f"proof download cut short ({os.path.getsize(path)} of {reply[size]} bytes)", None
            with jobs:
                return check_proof(zkp, path, dict(values, model_hash=a.model_hash), a.zkp_timeout)
        steps = [functools.partial(one, values, which, size) for values, (which, size) in zip(lists["values"], proofs)]
        if a.zkp_jobs > 1 and len(steps) > 1:                   # side by side, both to their end before either counts
            running = [_in_thread(step) for step in steps]
            concurrent.futures.wait(running)
            steps = [r.result for r in running]
        verdicts = []
        for step in steps:                                      # in order: a proof not accepted ends it
            verdict = step()
            if not isinstance(verdict, Verdict):
                return verdict
            verdicts.append(verdict)
            if not verdict.accepted:
                break
        # a first packet: its one proof. A later packet: two proofs and their difference, with what that assumes.
        verdict = verdicts[0] if len(verdicts) == 1 else difference(*verdicts)
        return verdict.accepted, str(verdict), verdict.u_bits

    kept = a.proof_dir if zkp is not None else None             # proofs are large: kept only where asked
    if kept:
        os.makedirs(kept, exist_ok=True)
    scratch = tempfile.mkdtemp(prefix="ilstack-proof-") if zkp is not None and not kept else None
    if scratch is not None:
        atexit.register(shutil.rmtree, scratch, True)
    stream = StreamCertificates(v, cov, call.certificates, after.stream)   # what fetching raises fails the challenge
    grid = after.certificate.bkt_start

    def challenged(i, d, bucket, slot) -> tuple[str, str, int, str | None, Charge | None]:
        """One position: (what to say of it, how it ended: "verified",
        "failed", "no certificate", "not opened" or "not proven", 1 if a
        proof was asked for, what failed if it failed, the charge from what
        its opening showed). The charge is None without an opening that
        verifies, and in the input direction; a filled slot without an
        accepted proof pays the most its payload can carry. So does a tunnel
        packet in the output direction, which no proof covers: none is
        counted for it, and its reply is not looked at past the opening (with
        --zkp-verify, the frontend's refusal to export it). A bucket without
        a certificate of the stream is not sent to the frontend. With
        --zkp-verify, the reply is the one collected."""
        if cov.certificate(bucket) is None:
            k = bucket - (bucket - grid) % n
            return f"NO CERTIFICATE (none of the stream for buckets {k}..{k + n - 1})", "no certificate", 0, None, None
        if zkp is None:
            reply = call("/verifier/open", {"dir": d, "bucket": bucket, "slot": slot})
        else:
            got = collected.pop(i)
            if isinstance(got, BaseException):
                raise got
            reply, fetched = got
            if reply is None:
                return f"FAILED no reply in {a.zkp_timeout:g} s", "failed", 0, f"no reply in {a.zkp_timeout:g} s", None
        unopened = NotOpened.given(reply)
        if unopened is not None:                                # no proof is asked for
            return f"NOT OPENED ({unopened.reason})", "not opened", 0, None, None
        op = Opening.from_json(reply if zkp is None else reply["opening"])
        res = v.check(op, stream)
        checks = dict(res["checks"], position=(op.dir, op.bucket, op.slot) == (d, bucket, slot))   # an answer to this challenge
        verified = all(checks.values())
        failed = [k for k, x in checks.items() if not x]
        what = "empty" if op.hit.index is None else f"packet {res['id']} -> {res['reference']}"
        line = f"{what}: {'VERIFIED' if verified else 'FAILED ' + str({k: False for k in failed})}"
        if not verified:
            return line, "failed", 0, ("check " if len(failed) == 1 else "checks ") + ", ".join(failed), None
        charge = res["charge"]                                  # the slot's charge; the payload's part comes with the proof
        if op.dir == P.OUTBOUND and res["reference"] == P.NO_REFERENCE:     # a tunnel packet: charged whole already
            return f"{line}; a tunnel packet, which no proof covers", "verified", 0, None, charge    # (`Verifier.charge`)
        if zkp is None or op.hit.index is None:
            return line, "verified", 0, None, charge
        accepted, report, u_bits = proof(reply, op, fetched)
        charge.payload = u_bits if accepted else v.worst_payload()
        if accepted is None:
            return f"{line}; NOT PROVEN ({report})", "not proven", 1, None, charge
        return f"{line}; {report}", "verified" if accepted else "failed", 1, None if accepted else report, charge

    # 3. the challenges
    if a.direction != "outbound":                               # `Verifier.charge`: egress slots are what is charged
        print("slot charges: none, an inbound slot carries none (only slots in the output direction do)")
    ended = dict.fromkeys(("verified", "failed", "no certificate", "not opened", "not proven"), 0)
    packets = accepted = 0
    causes: dict[tuple[int, str], int] = {}                     # (the interval's BKT_START, what failed) -> challenges
    direction = P.OUTBOUND if a.direction == "outbound" else P.INBOUND
    if a.position:
        print(f"positions: the {challenges} named with --position, not drawn: a test aid, no sample of the stream")
    positions = [(direction, *p) for p in a.position] if a.position else [v.select(cov, direction) for _ in range(challenges)]
    first: dict[tuple[int, int, int], int] = {}
    for i, p in enumerate(positions):
        first.setdefault(p, i)
    share = {i: first[p] for i, p in enumerate(positions) if first[p] != i}    # a draw of a position drawn before -> that draw
    later: dict[int, int] = {}                                  # a draw whose challenge later draws share -> how many
    for k in share.values():
        later[k] = later.get(k, 0) + 1
    del first
    if zkp is not None:                                         # every challenge sent before any reply is waited for
        unsent += [i for i, (_, bucket, _) in enumerate(positions) if cov.certificate(bucket) is not None and i not in share]
        send_more()
        threading.Thread(target=collect, name="collect", daemon=True).start()
        for _ in range(a.zkp_jobs):
            threading.Thread(target=check, name="check", daemon=True).start()
    for i in range(challenges):
        d, bucket, slot = positions[i]
        if zkp is None and i not in share:
            settle(i)
        line, how, asked, cause, charge = outcome(share.get(i, i))      # a position drawn before: that challenge's
        if charge is None and how != "verified":                # no opening that verifies: the most the slot can carry
            charge = v.worst_case(d, bucket, slot)
        if charge is not None:                                  # None: the input direction
            line += "; " + str(charge)
        ended[how] += 1
        packets += asked
        accepted += how == "verified" and asked
        if cause is not None:
            k = bucket - (bucket - grid) % n
            causes[k, cause] = causes.get((k, cause), 0) + 1
        print(f"challenge {i + 1}: bucket {bucket} slot {slot}: {line}")
    for (k, cause), count in sorted(causes.items()):
        print(f"failed under the certificate for buckets {k}..{k + n - 1}: {count} "
              f"challenge{'s' if count != 1 else ''}, {cause}")
    print(f"{ended['verified']}/{challenges} verified"
          + "".join(f", {ended[how]} {how}" for how in ("no certificate", "not opened", "not proven") if ended[how])
          + (f"; {accepted} of {packets} packets proven" if zkp is not None else ""))
    return 0 if ended["failed"] == 0 else 1


# --- timing tools --------------------------------------------------------------

def timing_stub(a) -> None:
    from .timing import run_stub
    host, port = _hostport(a.listen)
    core = None
    if a.core == "auto" and hasattr(os, "sched_getaffinity"):
        core = max(os.sched_getaffinity(0))
    elif a.core not in ("auto", "none"):
        core = int(a.core)
    run_stub(host, port, P.INBOUND if a.direction == "inbound" else P.OUTBOUND, a.bucket_ms, core, a.trace,
             expect=a.expect, block=a.block)


async def timing_send(a) -> None:
    from .timing import run_send
    if a.slots > a.num_slot:
        raise SystemExit(f"--slots must be at most --num-slot ({a.num_slot}): a bucket has no more slots")
    host, port = _hostport(a.stub)
    core = pacer_core(a.core)
    params = P.Params(num_slot=a.num_slot, bkt_num=a.bkt_num, bucket_ms=a.bucket_ms)
    result = await run_send(host, port, params, a.slots, a.buckets, a.target, core=core, spin=a.spin_us / 1e6, ahead=a.ahead,
                            link_mbps=a.link_mbps, delta_unit=a.delta_unit, ahead_msgs=a.in_flight,
                            rate_limit=a.rate_limit, max_delay=a.max_delay_ms / 1000)
    print(json.dumps(result, indent=1))


def timing_recv(a) -> None:
    from .timing import run_recv
    core = None
    if a.core == "auto" and hasattr(os, "sched_getaffinity"):
        core = max(os.sched_getaffinity(0))
    elif a.core not in ("auto", "none"):
        core = int(a.core)
    print(json.dumps(run_recv(a.iface, a.bucket_ms, a.seconds, core), indent=1))


# --- main --------------------------------------------------------------------

def tunnel_connect(a) -> int:
    """stdin to the connection, the connection to stdout, until the
    connection ends; the end of stdin half-closes it. Over the frontend's
    Unix socket what comes is framed (`tunnel.LOCAL_FRAME`): the bytes, the
    far end's end of sending (stdout closes), and how the stream ended; over
    TCP the bytes, and a reset for an end that is not clean. Exit status 1,
    with a line on stderr that says what happened, when no connection could
    be made or it did not end cleanly (refused, or the stream ended in RST)."""
    import socket

    from .tunnel import LOCAL_DATA, LOCAL_END, LOCAL_EOF, LOCAL_FRAME
    where = _tunnel_address(a.address)
    try:
        if isinstance(where, tuple):
            sock = socket.create_connection(where)
        else:
            sock = socket.socket(socket.AF_UNIX)
            sock.connect(where)
    except OSError as e:
        raise SystemExit(f"tunnel-connect: no connection to {a.address}: {e}")

    def up() -> None:
        try:
            while data := os.read(sys.stdin.fileno(), 1 << 16):
                sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
    threading.Thread(target=up, name="stdin", daemon=True).start()
    out = sys.stdout.buffer
    why = None
    try:
        if sock.family != socket.AF_UNIX:
            try:
                while data := sock.recv(1 << 16):
                    out.write(data)
                    out.flush()
            except ConnectionResetError:
                why = ("the tunnel reset the connection (refused, or its stream ended in RST: the frontend's log "
                       "says why)")
        else:
            why = "the frontend closed the connection without saying how the stream ended (did it stop?)"
            f = sock.makefile("rb")
            while len(head := f.read(LOCAL_FRAME.size)) == LOCAL_FRAME.size:
                kind, n = LOCAL_FRAME.unpack(head)
                body = f.read(n)
                if len(body) < n:
                    break
                if kind == LOCAL_DATA:
                    out.write(body)
                    out.flush()
                elif kind == LOCAL_EOF:                     # nothing more comes: stdout ends here
                    out.flush()
                    os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
                elif kind == LOCAL_END:
                    why = body.decode(errors="replace") or None
                    break
    except OSError as e:
        why = f"the connection failed: {e}"
    finally:
        sock.close()
    if why is not None:
        print(f"tunnel-connect: {why}", file=sys.stderr)
    return 1 if why is not None else 0


def main(argv=None) -> None:
    logged = _log_off_the_loop()
    p = argparse.ArgumentParser(prog="ilstack")
    sub = p.add_subparsers(dest="cmd", required=True)

    k = sub.add_parser("keygen", help="write master.key, mac.key, api.key and engine.key; random keys, mac.key the "
                       "interlock image's with --mac-key")
    k.add_argument("keys", nargs="?", default="keys")
    k.add_argument("--force", action="store_true", help="rewrite the keys that are there")
    which = k.add_mutually_exclusive_group()
    which.add_argument("--mac-key", type=_mac_hex, metavar="HEX", help="mac.key alone, holding this key: the interlock "
                       "image's MAC key, 64 hex digits, the most significant first (at the board deploy/tap.sh's "
                       "MAC_KEY). Written when missing, kept when it holds this key; one with another key stops the "
                       "command, left as it is (--force rewrites it). Without it mac.key is random, a key for a local "
                       "stand-in of the interlock")
    which.add_argument("--new-master", action="store_true", help="a new master.key for a new session, and the mark of "
                       "the one that has served a session (master.used) cleared; mac.key, api.key and engine.key are "
                       "left as they are. Compute takes the new key too")
    which.add_argument("--only", action="append", choices=[name for name, _ in KEY_FILES], metavar="NAME",
                       help="this key alone, written when missing (renewed with --force); repeatable. The others "
                       "are left as they are")

    c = sub.add_parser("compute", help="the compute node")
    _add_params(c)
    c.add_argument("--interlock", required=True, help="the link to the interlock: tap:<tap> with --nic and --peer-mac, "
                   "raw:<iface>, or host:port (TCP)")
    _add_tap(c)
    c.add_argument("--release", choices=["process"], default="process",
                   help="who releases a bucket at its instant: the pacer process, the only release")
    c.add_argument("--rate-limit", action="store_true", help="a link faster than the device behind it: the pacer sends frame by frame at the wire "
                   "time (default: a bucket's packets in one burst)")
    c.add_argument("--core", default="auto", help="core to pin the pacer to: a number, auto, or none")
    c.add_argument("--spin-us", type=float, default=50, help="the pacer busy-waits this long before each transmit instant; "
                   "inf: it never sleeps and keeps its core busy")
    c.add_argument("--slots", type=int, default=None, help="packets per bucket, at most --num-slot (default: what fits the "
                   "bucket's send window); fewer is an aid for the test setup, whose sender cannot fill the device's slots, "
                   "while in deployment --num-slot is chosen so that a full bucket fits the send window")
    c.add_argument("--ahead", type=int, default=5, help="the least lead, in buckets, from picking a bucket to its transmit instant: the margin for the build, the log and the hand-over")
    c.add_argument("--link-mbps", type=float, default=1000, help="the wire's rate: bounds the packets per bucket")
    c.add_argument("--target", type=float, default=0.25, help="where in the bucket the first packet should land (fraction)")
    c.add_argument("--max-delay-ms", type=float, default=10, help="the longest round trip the clock tries until a packet "
                   "lands: half a bucket more a miss, up to this, then from zero again (ms)")
    c.add_argument("--delta-unit", type=float, default=1e-6, help="the interlock's timer unit in seconds, the unit of a sync's DELTA: a property of the image on the board")
    _add_engine(c, ["mock", "vllm", "llamacpp", "remote"])
    c.add_argument("--engine-at", default="127.0.0.1:8100", help="--engine remote: where `ilstack engine` listens (through a tunnel)")
    c.add_argument("--engine-timeout", type=float, default=60.0, help="--engine remote: a request without an answer for this long has failed")
    c.add_argument("--tunnel", action="store_true", help="carry the frontend's tunnel (frontend --tunnel-listen): each "
                   "connection through it is one to --tunnel-target (default: no tunnel)")
    c.add_argument("--tunnel-target", default="127.0.0.1:22", help="with --tunnel: where its connections go, host:port "
                   "(default the node's sshd)")
    c.add_argument("--tunnel-gather-ms", type=float, default=1000.0, help="with --tunnel: how long the target's bytes "
                   "wait for more before they go in a packet that is not full (a full one goes at once, and so does "
                   "the stream's end): each packet is charged, and the wait is the cost, on every reply (default 1000)")
    _add_tunnel(c)

    e = sub.add_parser("engine", help="the engine alone, for a compute node on another machine (compute --engine remote)")
    e.add_argument("--listen", default="127.0.0.1:8100", help="host:port; the link is not encrypted, so loopback and a tunnel")
    e.add_argument("--keys", default="keys", help="directory with engine.key")
    _add_engine(e, ["mock", "vllm", "llamacpp"])

    f = sub.add_parser("frontend", help="the frontend node with its HTTP API")
    _add_params(f)
    f.add_argument("--interlock", required=True, help="the link to the interlock: tap:<tap> with --nic and --peer-mac, "
                   "raw:<iface>, or host:port (TCP)")
    _add_tap(f)
    f.add_argument("--release", choices=["process"], default="process",
                   help="who releases a bucket at its instant: the pacer process, the only release")
    f.add_argument("--rate-limit", action="store_true", help="a link faster than the device behind it: the pacer sends frame by frame at the wire "
                   "time (default: a bucket's packets in one burst)")
    f.add_argument("--core", default="auto", help="core to pin the pacer to: a number, auto, or none")
    f.add_argument("--spin-us", type=float, default=50, help="the pacer busy-waits this long before each transmit instant; "
                   "inf: it never sleeps and keeps its core busy")
    f.add_argument("--slots", type=int, default=None, help="packets per bucket, at most --num-slot (default: what fits the "
                   "bucket's send window); fewer is an aid for the test setup, whose sender cannot fill the device's slots, "
                   "while in deployment --num-slot is chosen so that a full bucket fits the send window")
    f.add_argument("--ahead", type=int, default=5, help="the least lead, in buckets, from picking a bucket to its transmit instant: the margin for the build, the log and the hand-over")
    f.add_argument("--link-mbps", type=float, default=1000, help="the wire's rate: bounds the packets per bucket")
    f.add_argument("--target", type=float, default=0.25, help="where in the bucket the first packet should land (fraction)")
    f.add_argument("--max-delay-ms", type=float, default=10, help="the longest round trip the clock tries until a packet "
                   "lands: half a bucket more a miss, up to this, then from zero again (ms)")
    f.add_argument("--delta-unit", type=float, default=1e-6, help="the interlock's timer unit in seconds, the unit of a sync's DELTA: a property of the image on the board")
    f.add_argument("--tokenizer", default="mock", help="mock or a HuggingFace model name")
    f.add_argument("--model-name", default="mock")
    f.add_argument("--api-keys", default="keys", help="'keys' for api.key, or a comma-separated list")
    f.add_argument("--http", default="0.0.0.0:8000")
    f.add_argument("--log-dir", default=None, help="prover log directory (default: in memory)")
    f.add_argument("--timeout", type=float, default=60.0)
    f.add_argument("--retries", type=int, default=3, help="how many times a request that got no answer is sent again; "
                   "one the sender refused (never sent whole) goes again without using one, a bounded number of times")
    f.add_argument("--prover-cmd", default=None, help="the ZK prover: a challenged exchange is exported and proven by "
                   "`<cmd> <entry.json> <proof-out>`, run twice for a later packet of a response (zkp.py); "
                   "without it /verifier/challenge answers 501")
    f.add_argument("--proof-dir", default=None, help="where the entries and proofs are written (default: a temporary directory)")
    f.add_argument("--prover-timeout", type=float, default=3600.0, help="seconds one run of the prover command may take")
    f.add_argument("--prover-workers", type=_whole, default=1, help="how many runs of the prover command go at once: "
                   "with more than one, a later packet's two entries run side by side, and so do the entries of the "
                   "challenges after it; with one (the default), one after the other")
    f.add_argument("--prover-keep", type=_whole, default=8, help="how many finished proofs stay in --proof-dir; "
                   "older ones are removed (default 8)")
    f.add_argument("--tunnel-listen", nargs="?", const="tunnel.sock", default=None, metavar="PATH|HOST:PORT",
                   help="the tunnel for the node's other traffic: a local connection here, one at a time, is carried "
                   "through the interlock to compute's --tunnel-target (compute --tunnel); `ilstack tunnel-connect "
                   "PATH|HOST:PORT` is an ssh ProxyCommand to it. A Unix socket, for this user only (mode 0600; "
                   "given alone: tunnel.sock in the working directory), or TCP on the host given, which should be "
                   "a loopback address, as the connection is not authenticated (default: no tunnel)")
    _add_tunnel(f)
    _add_format(f)

    an = sub.add_parser("anchor", help="anchors against a frontend, written to the anchor log: one a run, or one each "
                        "anchoring interval until stopped (--anchoring-interval)")
    _add_verifier(an, "the verifier's anchors: a file each run, or each round of a standing one, appends its nonce "
                  "and its anchor to, created on the first")
    an.add_argument("--link-mbps", type=float, required=True, help="the link's full rate in Mbit/s: time outside an "
                    "anchored stream (no anchor made, a stream that ended, a stream whose first anchor fails the start "
                    "check) is charged at it")
    an.add_argument("--anchoring-interval", type=float, default=None, metavar="SECONDS",
                    help="a standing run: an anchor at once, then one each anchoring interval on a fixed grid from the "
                    "first one's start (a round that runs past grid points waits for the next one ahead), until TERM or "
                    "INT; a round without an anchor says why and the run goes on, to end with exit status 1 "
                    "(default: one anchor a run)")

    v = sub.add_parser("verify", help="challenge and verify an anchored period, between two anchors, against a "
                       "frontend")
    _add_verifier(v, "the anchors `ilstack anchor` wrote; read, never written")
    v.add_argument("--between", type=int, nargs=2, default=None, metavar=("A", "B"), help="the anchored period "
                   "challenged: the buckets after anchor A's interval up to the end of anchor B's, two anchors of one "
                   "stream numbered as `ilstack anchor` prints them, A before B (default: the anchor log's last two)")
    named = v.add_mutually_exclusive_group()
    named.add_argument("-n", type=int, default=None, help="challenges, at positions drawn at random (default 8)")
    named.add_argument("--position", type=_position, action="append", default=None, metavar="BUCKET:SLOT",
                       help="a test aid: challenge this position, in --direction, in place of drawn ones; repeatable, "
                       "challenged in the order given, and not with -n. A named position is no sample of the stream. "
                       "It must be one a draw could give: a bucket of the period, with or without a certificate of "
                       "the stream, and a slot below --num-slot; any other is refused before a challenge is sent")
    v.add_argument("--direction", choices=["outbound", "inbound"], default="outbound")
    v.add_argument("--fill-chance", type=float, default=1 / 64, help="q, the chance that a slot is filled, which a slot's type is "
                   "charged against: log2 1/q bits for a filled slot, log2 1/(1-q) for an empty one, the larger of the two "
                   "for a challenge that does not pass (default 1/64)")
    v.add_argument("--zkp-verify", default=None, help="the ZK verifier: each challenge is submitted for a proof, checked by "
                   "`<cmd> <proof> <values.json>`; exit status 0 with a U=<bits> line in its output accepts, any other "
                   "end rejects (a command that cannot be started, is ended by a signal or runs past --zkp-timeout too). "
                   "Its program must be found when verify starts. A later packet of a response has two proofs and U is "
                   "their difference (zkp.py)")
    v.add_argument("--model-hash", default=None, help="with --zkp-verify: the model hash handed to the verify command")
    v.add_argument("--proof-dir", default=None, help="with --zkp-verify: keep the downloaded proofs here (default: deleted once checked)")
    v.add_argument("--zkp-timeout", type=float, default=3600.0, help="with --zkp-verify: seconds to wait for each reply, "
                   "the first challenge's from the sending of them all, each later one's from the reply before it; and "
                   "seconds one run of the verify command may take")
    v.add_argument("--poll", type=float, default=5.0, help="with --zkp-verify: seconds between polls for a reply")
    v.add_argument("--zkp-jobs", type=_whole, default=1, help="with --zkp-verify: how many runs of the verify command go "
                   "at once: with more than one, a later packet's two proofs are checked side by side, and so are the "
                   "proofs of the challenges after it; with one (the default), one after the other")

    x = sub.add_parser("export", help="the prover's side: a challenged exchange from the frontend's log, as an entry for the ZK prover")
    x.add_argument("--log-dir", required=True, help="the frontend's log directory, with each pair's key material")
    x.add_argument("--bucket", type=int, required=True, help="the challenged position: a bucket ...")
    x.add_argument("--slot", type=int, required=True, help="... and a slot of its output")
    x.add_argument("--out", required=True, help="the entry: a JSON file for its owner only, as it holds key material. A later packet "
                   "of a response has a second entry, written to the same name with .before ahead of its extension")

    ts = sub.add_parser("timing-stub", help="receive and time one sender's buckets, send syncs; nothing else")
    ts.add_argument("--listen", default="0.0.0.0:17001", help="host:port, or tap:<tap> with --nic and --peer-mac")
    _add_tap(ts)
    ts.add_argument("--direction", choices=["inbound", "outbound"], default="inbound")
    ts.add_argument("--bucket-ms", type=float, default=1.0)
    ts.add_argument("--core", default="auto")
    ts.add_argument("--trace", default=None, help="per-packet trace file (local disk)")
    ts.add_argument("--expect", type=int, default=0, help="packets the sender puts in each bucket; fewer is logged")
    ts.add_argument("--block", action="store_true",
                    help="tap only: sleep until a frame or the bucket's end, at real-time priority, instead of busy-polling")

    tx = sub.add_parser("timing-send", help="send buckets of dummy packets to a timing stub through the pacer")
    tx.add_argument("--stub", default="127.0.0.1:17001", help="host:port, raw:<iface>, or tap:<tap> with --nic and --peer-mac")
    _add_tap(tx)
    tx.add_argument("--bucket-ms", type=float, default=1.0)
    tx.add_argument("--bkt-num", type=int, default=1000)
    tx.add_argument("--num-slot", type=int, default=64)
    tx.add_argument("--slots", type=int, default=32, help="packets per bucket, at most --num-slot")
    tx.add_argument("--buckets", type=int, default=1000, help="how many buckets to send")
    tx.add_argument("--target", type=float, default=0.1)
    tx.add_argument("--release", choices=["process"], default="process",
                   help="who releases a bucket at its instant: the pacer process, the only release")
    tx.add_argument("--rate-limit", action="store_true", help="a link faster than the device behind it: the pacer sends frame by frame at the wire "
                   "time (default: a bucket's packets in one burst)")
    tx.add_argument("--core", default="auto")
    tx.add_argument("--spin-us", type=float, default=50, help="the pacer busy-waits this long before each transmit "
                    "instant; inf: it never sleeps and keeps its core busy")
    tx.add_argument("--ahead", type=int, default=1)
    tx.add_argument("--link-mbps", type=float, default=1000, help="the receiver's rate: packets are spaced at its wire time")
    tx.add_argument("--delta-unit", type=float, default=1e-6, help="the interlock's timer unit in seconds, the unit of a sync's DELTA: a property of the image on the board")
    tx.add_argument("--max-delay-ms", type=float, default=10, help="the longest round trip the clock tries until a packet "
                    "lands: half a bucket more a miss, up to this, then from zero again (ms)")
    tx.add_argument("--in-flight", type=int, default=1, help="queued at the sender ahead of the bucket being sent: "
                    "buckets built, and messages not built whole")

    tc = sub.add_parser("tunnel-connect", help="stdin and stdout to a connection: an ssh ProxyCommand to the "
                        "frontend's tunnel (frontend --tunnel-listen); exit status 1, and a line on stderr, when it "
                        "could not connect, the tunnel refused the connection, or its stream ended in RST")
    tc.add_argument("address", metavar="PATH|HOST:PORT", help="the frontend's Unix socket, or its TCP address")

    tr = sub.add_parser("timing-recv", help="count the frames the interlock forwards onto an interface, per bucket")
    tr.add_argument("--iface", required=True, help="an interface (raw frames), or tap:<tap> with --nic and --peer-mac")
    _add_tap(tr)
    tr.add_argument("--bucket-ms", type=float, default=1.0)
    tr.add_argument("--seconds", type=float, default=30)
    tr.add_argument("--core", default="auto")

    a = p.parse_args(argv)
    try:
        _complete_taps(a, "interlock", "listen", "stub", "iface")
        if getattr(a, "target", None) is not None:
            _check_target(a.target)
        if not getattr(a, "tunnel_gather_ms", 0) >= 0:
            raise SystemExit(f"--tunnel-gather-ms {a.tunnel_gather_ms:g}: a wait, 0 or more")
        if a.cmd == "keygen":
            keygen(a)
        elif a.cmd == "anchor":
            sys.exit(anchor(a))
        elif a.cmd == "verify":
            sys.exit(verify(a))
        elif a.cmd == "export":
            sys.exit(export(a))
        elif a.cmd == "timing-stub":
            try:
                timing_stub(a)
            except KeyboardInterrupt:
                pass
        elif a.cmd == "timing-recv":
            timing_recv(a)
        elif a.cmd == "tunnel-connect":
            sys.exit(tunnel_connect(a))
        else:
            try:
                asyncio.run({"compute": compute, "frontend": frontend, "engine": engine, "timing-send": timing_send}[a.cmd](a))
            except KeyboardInterrupt:
                pass
    finally:
        logged()                        # the queued lines out ahead of what the exit prints: a message, a traceback


if __name__ == "__main__":
    main()
