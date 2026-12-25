"""Mock acquirer: a fake bank with controllable failures.

Contract (agreed with the payments-core thread):

* ``POST /v1/authorize``  header ``X-Acquirer-Request-Id``, body ``{amount, currency}``
  (optional ``payment_id``, ``merchant_id`` for the settlement file, optional ``simulate``
  to force an outcome in tests). Idempotent on the request id.
  Answers 200 ``{request_id, status: approved|declined|pending, acquirer_ref, reason}``.
* ``GET /v1/authorizations/{request_id}``  same body for the current result; 404 if never seen.
* ``POST /v1/captures``, ``/v1/refunds``, ``/v1/voids``  money movements after authorization,
  each with its own ``X-Acquirer-Request-Id`` and idempotent on it.
* ``GET /v1/settlement``  the settlement CSV (capture and refund rows), with injected faults.
* ``/admin/*``  test controls: config, reset, settlement injection. No auth: internal only.
"""

from __future__ import annotations

import asyncio
import random
import time
from typing import Annotated, Any, Literal

from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from libs.common.logging import configure_logging, get_logger

from .config import OUTCOMES, AcquirerConfig, config_from_env
from .store import DECLINE_REASONS, Injection, OperationError, OpKind, Store, request_hash

log = get_logger("mock_acquirer")


class AuthorizeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: StrictInt = Field(gt=0)
    currency: Literal["INR"]
    payment_id: str | None = None
    merchant_id: str | None = None
    simulate: str | None = None  # test hook: force one of OUTCOMES for a new request id


class InjectRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["missing", "wrong_amount", "duplicate"]
    request_id: str
    delta: StrictInt = 0


class OperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authorization_request_id: str
    amount: StrictInt = Field(gt=0)
    payment_id: str | None = None
    merchant_id: str | None = None
    simulate: str | None = None  # only "error" is understood here


class VoidRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    authorization_request_id: str
    payment_id: str | None = None
    merchant_id: str | None = None
    simulate: str | None = None


def create_app(config: AcquirerConfig | None = None) -> FastAPI:
    configure_logging("mock-acquirer")
    app = FastAPI(title="Ledgerpay mock acquirer")
    state: dict[str, Any] = {"config": config or config_from_env()}
    state["rng"] = random.Random(state["config"].seed)  # noqa: S311 - not security related
    store = Store()
    create_lock = asyncio.Lock()
    app.state.store = store

    def pick_outcome(forced: str | None) -> str:
        cfg: AcquirerConfig = state["config"]
        if forced:
            if forced not in OUTCOMES:
                raise HTTPException(422, f"simulate must be one of {', '.join(OUTCOMES)}")
            return forced
        roll = state["rng"].random()
        edge = 0.0
        for name, p in [
            ("error", cfg.p_error),
            ("timeout_lost", cfg.p_timeout_lost),
            ("timeout_approved", cfg.p_timeout_approved),
            ("slow", cfg.p_slow),
            ("decline", cfg.p_decline),
        ]:
            edge += p
            if roll < edge:
                return name
        return "approve"

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/authorize")
    async def authorize(
        body: AuthorizeRequest,
        x_acquirer_request_id: Annotated[str | None, Header()] = None,
    ) -> dict[str, str | None]:
        rid = x_acquirer_request_id
        if not rid or len(rid) > 255:
            raise HTTPException(400, "X-Acquirer-Request-Id header is required (max 255 chars)")
        cfg: AcquirerConfig = state["config"]
        delay = 0.0
        async with create_lock:
            existing = store.records.get(rid)
            if existing:
                if existing.request_hash != request_hash(body.amount, body.currency):
                    raise HTTPException(422, "request id reused with a different request")
                log.info("authorize_replayed", request_id=rid)
                return existing.view()
            outcome = pick_outcome(body.simulate)
            store.calls.append((rid, outcome))
            if outcome == "error":
                raise HTTPException(503, "acquirer unavailable")
            if outcome == "timeout_lost":
                # The request "never reached the bank": nothing is stored, so a lookup says 404.
                pass
            else:
                if outcome == "timeout_approved":
                    delay = cfg.timeout_delay_s
                elif outcome == "slow":
                    delay = cfg.slow_delay_s
                declined = outcome == "decline"
                store.make_record(
                    rid,
                    body.amount,
                    body.currency,
                    approved=not declined,
                    reason=state["rng"].choice(DECLINE_REASONS) if declined else None,
                    ready_at=time.monotonic() + delay,
                    payment_id=body.payment_id,
                    merchant_id=body.merchant_id,
                )
        log.info("authorize", request_id=rid, outcome=outcome)
        if outcome == "timeout_lost":
            await asyncio.sleep(cfg.timeout_delay_s)
            raise HTTPException(504, "acquirer timed out")
        if outcome == "timeout_approved":
            # The bank DID approve, but the answer is stuck. Sleep, then give a 504 so a
            # client that waited this long still sees a timeout, not a surprise success.
            await asyncio.sleep(delay)
            raise HTTPException(504, "acquirer timed out")
        if outcome == "slow":
            await asyncio.sleep(delay)
        return store.records[rid].view()

    def run_operation(
        kind: OpKind,
        rid: str | None,
        authorization_request_id: str,
        amount: int,
        payment_id: str | None,
        merchant_id: str | None,
        simulate: str | None,
    ) -> dict[str, str | int]:
        if not rid or len(rid) > 255:
            raise HTTPException(400, "X-Acquirer-Request-Id header is required (max 255 chars)")
        if rid not in store.operations and (simulate == "error" or pick_outcome(None) == "error"):
            raise HTTPException(503, "acquirer unavailable")
        try:
            op = store.apply_operation(
                rid, kind, authorization_request_id, amount, payment_id, merchant_id
            )
        except OperationError as exc:
            raise HTTPException(exc.status, exc.message) from None
        log.info("operation", kind=kind, request_id=rid, authorization=authorization_request_id)
        return op.view()

    @app.post("/v1/captures")
    async def capture(
        body: OperationRequest,
        x_acquirer_request_id: Annotated[str | None, Header()] = None,
    ) -> dict[str, str | int]:
        return run_operation(
            "capture",
            x_acquirer_request_id,
            body.authorization_request_id,
            body.amount,
            body.payment_id,
            body.merchant_id,
            body.simulate,
        )

    @app.post("/v1/refunds")
    async def refund(
        body: OperationRequest,
        x_acquirer_request_id: Annotated[str | None, Header()] = None,
    ) -> dict[str, str | int]:
        return run_operation(
            "refund",
            x_acquirer_request_id,
            body.authorization_request_id,
            body.amount,
            body.payment_id,
            body.merchant_id,
            body.simulate,
        )

    @app.post("/v1/voids")
    async def void(
        body: VoidRequest,
        x_acquirer_request_id: Annotated[str | None, Header()] = None,
    ) -> dict[str, str | int]:
        return run_operation(
            "void",
            x_acquirer_request_id,
            body.authorization_request_id,
            0,
            body.payment_id,
            body.merchant_id,
            body.simulate,
        )

    @app.get("/v1/authorizations/{request_id}")
    async def lookup(request_id: str) -> dict[str, str | None]:
        rec = store.records.get(request_id)
        if rec is None:
            raise HTTPException(404, "unknown request id")
        return rec.view()

    @app.get("/v1/settlement")
    async def settlement() -> Response:
        return Response(store.settlement_csv(), media_type="text/csv")

    @app.get("/admin/config")
    async def get_config() -> AcquirerConfig:
        cfg: AcquirerConfig = state["config"]
        return cfg

    @app.put("/admin/config")
    async def set_config(new: AcquirerConfig) -> AcquirerConfig:
        state["config"] = new
        state["rng"] = random.Random(new.seed)  # noqa: S311
        return new

    @app.post("/admin/reset")
    async def reset() -> dict[str, str]:
        store.reset()
        state["config"] = AcquirerConfig()
        state["rng"] = random.Random(None)  # noqa: S311
        return {"status": "reset"}

    @app.post("/admin/settlement/inject")
    async def inject(req: InjectRequest) -> dict[str, int]:
        store.injections.append(Injection(req.kind, req.request_id, req.delta))
        return {"injections": len(store.injections)}

    @app.delete("/admin/settlement/inject")
    async def clear_injections() -> dict[str, int]:
        store.injections.clear()
        return {"injections": 0}

    @app.get("/admin/calls")
    async def calls() -> list[dict[str, str]]:
        return [{"request_id": r, "outcome": o} for r, o in store.calls]

    return app


app = create_app()
