"""The HTTP face of the frontend: an OpenAI-style API for clients and a
small verifier API for the challenge flow.

Standard parts: FastAPI routing, bearer-token API keys, tokenization off
the event loop. The verifier endpoints hand out what the
protocol says the prover supplies: its parameters, the certificates it
stored, the certificate echoing a nonce, and openings for challenges. With
a prover command (`zkp.Prover`) a challenge can also be submitted for a
proof: the reply, polled for, holds the opening, the two packet lists with
their ciphertext and the size of the proof or of the two proofs, and a
proof itself is a binary download. A position that does not open
(`verifier.NotOpened`) is answered, in both flows, with {"not_opened":
reason} in place of the opening, and counted in the frontend's
statistics.

Sampling is the deployment's (compute's `--temperature`, `--top-p`,
`--seed`), since a payload carries tokens only: the requests' `temperature`,
`top_p`, `seed` and `stop` are accepted and ignored. `max_tokens` is honoured
by cutting the response here; it may not exceed the deployment's
`--max-new-tokens` (400 otherwise), and finish_reason is "length" when it cut. A
prompt must end with the chat template's generation prompt, which
`/v1/chat/completions` adds and a `/v1/completions` prompt has to carry
(400 otherwise). A `/v1/completions` prompt is text, or token ids (OpenAI's
array of tokens), each below the tokenizer's vocabulary size (400
otherwise), which go to the engine as they are. No answer in time is a 504.
"""
from __future__ import annotations

import asyncio
import bisect
import time
import uuid

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, StrictInt

from . import packet as P
from .frontend import Frontend, NoAnswer
from .tokenizers import Tokenizer
from .verifier import NotOpened, build_opening
from .zkp import Busy, Prover


class ChatRequest(BaseModel):
    model: str | None = None
    messages: list[dict]
    max_tokens: int | None = None   # default and ceiling: the deployment's --max-new-tokens
    temperature: float = 1.0        # ignored: temperature, top_p, seed and stop are the deployment's
    top_p: float = 1.0
    seed: int | None = None
    stop: list[str] | str | None = None


class CompletionRequest(BaseModel):
    model: str | None = None
    prompt: str | list[StrictInt]   # text, or token ids
    max_tokens: int | None = None   # default and ceiling: the deployment's --max-new-tokens
    temperature: float = 1.0        # ignored: temperature, top_p, seed and stop are the deployment's
    top_p: float = 1.0
    seed: int | None = None
    stop: list[str] | str | None = None


class NonceRequest(BaseModel):
    nonce: str                      # 16 bytes, hex


class OpenRequest(BaseModel):
    dir: int
    bucket: int
    slot: int


class ChallengeRequest(BaseModel):
    bucket: int                     # a position in the output direction, and nothing else
    slot: int


def create_app(frontend: Frontend, tokenizer: Tokenizer, model_name: str,
               api_keys: set[str] | None = None, prover: Prover | None = None) -> FastAPI:
    app = FastAPI(title="interlock frontend")
    params = frontend.params
    if prover is not None:                                  # its replies that do not open count with ours
        prover.counted = frontend.count_not_opened

    async def auth(request: Request) -> None:
        if not api_keys:
            return
        token = request.headers.get("authorization", "")
        if not token.startswith("Bearer ") or token[7:] not in api_keys:
            raise HTTPException(401, "invalid API key")

    async def run(tokens: list[int], max_tokens: int | None):
        ceiling = frontend.fmt.max_new_tokens
        if max_tokens is not None and not 1 <= max_tokens <= ceiling:
            raise HTTPException(400, f"max_tokens must be 1..{ceiling}")
        try:
            resp = await frontend.complete(tokens, max_tokens)
        except ValueError as e:
            raise HTTPException(400, str(e))
        except NoAnswer as e:
            raise HTTPException(504, str(e))
        text = await asyncio.to_thread(tokenizer.decode, resp.tokens)
        return resp, text

    @app.get("/health")
    async def health():
        """The node's counters and measures (`Frontend.statistics`). `log_io`
        (the log's file operations) and `event_loop_lag` show the current
        window, read and not reset: the frontend's periodic statistics line
        starts each next one; and their `all_*` figures, since the start."""
        return {"status": "ok", **frontend.statistics()}

    @app.get("/v1/models", dependencies=[Depends(auth)])
    async def models():
        return {"object": "list", "data": [{"id": model_name, "object": "model", "owned_by": "interlock"}]}

    @app.post("/v1/chat/completions", dependencies=[Depends(auth)])
    async def chat(r: ChatRequest):
        prompt = await asyncio.to_thread(tokenizer.chat, r.messages)
        resp, text = await run(prompt, r.max_tokens)
        return {"id": f"chatcmpl-{uuid.uuid4().hex[:12]}", "object": "chat.completion", "created": int(time.time()),
                "model": model_name,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                             "finish_reason": resp.finish_reason}],
                "usage": _usage(prompt, resp.tokens)}

    @app.post("/v1/completions", dependencies=[Depends(auth)])
    async def completions(r: CompletionRequest):
        if isinstance(r.prompt, str):
            prompt = await asyncio.to_thread(tokenizer.encode, r.prompt)
        else:                                               # token ids, as given
            n = tokenizer.vocab_size()
            if not all(0 <= t < n for t in r.prompt):
                raise HTTPException(400, f"prompt token ids must be 0..{n - 1}")
            prompt = r.prompt
        resp, text = await run(prompt, r.max_tokens)
        return {"id": f"cmpl-{uuid.uuid4().hex[:12]}", "object": "text_completion", "created": int(time.time()),
                "model": model_name, "choices": [{"index": 0, "text": text, "finish_reason": resp.finish_reason}],
                "usage": _usage(prompt, resp.tokens)}

    # --- the verifier's side ------------------------------------------------

    @app.get("/verifier/params", dependencies=[Depends(auth)])
    async def verifier_params():
        return {"num_slot": params.num_slot, "bkt_num": params.bkt_num, "bucket_ms": params.bucket_ms,
                "device": params.device, "s_max": params.s_max, "token_unit": params.token_unit,
                "capacity": params.capacity, "version": P.VERSION}

    by_start: list[P.Certificate] = []      # the log's certificates by BKT_START, in arrival order within one

    @app.get("/verifier/certificates", dependencies=[Depends(auth)])
    async def certificates(after: int = -1, limit: int = 1000):
        """The certificates with BKT_START above `after`, by BKT_START: `limit`
        of them, and any more with the last one's BKT_START, so that a page
        never splits those. The next page: `after` the last one's BKT_START."""
        if limit < 1:
            raise HTTPException(400, "limit must be at least 1")
        held = frontend.log.certificates
        for c in held[len(by_start):]:                          # the log only grows
            bisect.insort_right(by_start, c, key=lambda c: c.bkt_start)
        i = bisect.bisect_right(by_start, after, key=lambda c: c.bkt_start)
        j = min(i + limit, len(by_start))
        while i < j < len(by_start) and by_start[j].bkt_start == by_start[j - 1].bkt_start:
            j += 1
        return {"certificates": [c.pack().hex() for c in by_start[i:j]]}

    @app.post("/verifier/nonce", dependencies=[Depends(auth)])
    async def nonce(r: NonceRequest):
        try:
            n = bytes.fromhex(r.nonce)
        except ValueError:
            n = b""
        if len(n) != 16:
            raise HTTPException(400, "nonce must be 16 bytes, hex")
        try:
            cert = await frontend.nonce(n, timeout=2 * params.bkt_num * params.bucket_ms / 1000.0 + 5)
        except asyncio.TimeoutError as e:                       # NoEcho: whether the nonce left, and what came of it
            raise HTTPException(504, str(e))
        return {"certificate": cert.pack().hex()}

    @app.post("/verifier/open", dependencies=[Depends(auth)])
    async def open_(r: OpenRequest):
        if r.dir not in P.DIRECTIONS:
            raise HTTPException(400, "dir must be 0x0000 or 0xFFFF")
        await frontend.settled()                                # the log as the certificates' audits leave it
        op = await asyncio.to_thread(build_opening, params, frontend.log, r.dir, r.bucket, r.slot)
        if isinstance(op, NotOpened):
            frontend.count_not_opened()
        return op.to_json()

    # A challenge with a proof (`zkp.Prover`): the position is sent once, the reply is polled for.

    @app.post("/verifier/challenge", dependencies=[Depends(auth)])
    async def challenge(r: ChallengeRequest):
        if prover is None:
            raise HTTPException(501, "this frontend has no prover command")
        if r.bucket < 0 or not 0 <= r.slot < params.num_slot:
            raise HTTPException(400, "no such position")
        await frontend.settled()                                # the log as the certificates' audits leave it
        try:
            reply = await asyncio.to_thread(prover.submit, r.bucket, r.slot)
        except Busy as e:
            raise HTTPException(503, str(e))
        return reply

    @app.get("/verifier/challenge/{id}", dependencies=[Depends(auth)])
    async def challenge_reply(id: str):
        reply = prover.reply(id) if prover is not None else None
        if reply is None:
            raise HTTPException(404, "no such challenge")
        return reply

    @app.get("/verifier/challenge/{id}/proof", dependencies=[Depends(auth)])
    async def challenge_proof(id: str):
        path = prover.proof(id) if prover is not None else None
        if path is None:
            raise HTTPException(404, "no proof for that challenge")
        return FileResponse(path, media_type="application/octet-stream")

    @app.get("/verifier/challenge/{id}/proof-before", dependencies=[Depends(auth)])
    async def challenge_proof_before(id: str):
        """The second proof of a later packet of a response: the response before that packet."""
        path = prover.proof(id, before=True) if prover is not None else None
        if path is None:
            raise HTTPException(404, "no second proof for that challenge")
        return FileResponse(path, media_type="application/octet-stream")

    return app


def _usage(prompt: list[int], out: list[int]) -> dict:
    return {"prompt_tokens": len(prompt), "completion_tokens": len(out), "total_tokens": len(prompt) + len(out)}
