"""Test merchant: receives Ledgerpay webhooks, verifies them, and can be told to fail.

Receiving side (what a real merchant would run):

* ``POST /webhook``  checks the signature and the 5-minute replay window, then applies the
  event once per ``event_id``. A repeat of an event id is acknowledged (2xx) but not applied
  again: that is "exactly once in effect" on top of at-least-once delivery.

Control side (what the tests use), under ``/control``:

* ``PUT /control/behavior``  ``{mode, status_code, delay_s, fail_next}``: how to answer.
* ``GET /control/deliveries``  every request received, valid or not, in arrival order.
* ``GET /control/effects``  the events applied, in application order, one per event id.
* ``GET /control/summary``  counts, plus any per-payment ordering violations.
* ``POST /control/reset``  forget everything and restore default behavior.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from typing import Any, Literal

from fastapi import FastAPI, Request, Response
from pydantic import BaseModel, ConfigDict, Field

from .signing import SignatureError, verify

Mode = Literal["ok", "error", "reject_all"]


class Behavior(BaseModel):
    """How the merchant answers a correctly signed webhook.

    ``ok`` answers 200. ``error`` answers ``status_code`` (default 500). ``fail_next`` makes
    only the next N requests fail, then returns to ``ok``. ``delay_s`` sleeps before answering,
    so a delay longer than the sender's timeout looks like a hung merchant.
    """

    model_config = ConfigDict(extra="forbid")

    mode: Mode = "ok"
    status_code: int = Field(default=500, ge=400, le=599)
    delay_s: float = Field(default=0.0, ge=0)
    fail_next: int = Field(default=0, ge=0)


def create_app(secret: str | None = None, tolerance: int = 300) -> FastAPI:
    app = FastAPI(title="Ledgerpay test merchant")
    state: dict[str, Any] = {
        "secret": secret or os.environ.get("MERCHANT_WEBHOOK_SECRET", "whsec_dev_a"),
        "behavior": Behavior(),
        "deliveries": [],
        "effects": [],
        "seen": set(),
        "last_seen_at": {},  # payment_id -> occurred_at of the last applied event
        "order_violations": [],
    }

    def reset() -> None:
        state["behavior"] = Behavior()
        state["deliveries"].clear()
        state["effects"].clear()
        state["seen"].clear()
        state["last_seen_at"].clear()
        state["order_violations"].clear()

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhook")
    async def webhook(request: Request) -> Response:
        body = await request.body()  # the raw bytes: the signature covers them exactly
        header = request.headers.get("ledgerpay-signature")
        behavior: Behavior = state["behavior"]
        record: dict[str, Any] = {
            "received_at": time.time(),
            "event_id": None,
            "event_type": None,
            "valid": False,
            "error": None,
            "answered": None,
            "duplicate": False,
        }
        state["deliveries"].append(record)
        try:
            verify(state["secret"], body, header, tolerance=tolerance)
        except SignatureError as exc:
            record["error"] = exc.code
            record["answered"] = 400
            return _json({"error": exc.code}, 400)
        record["valid"] = True
        try:
            event = json.loads(body)
            record["event_id"] = event["event_id"]
            record["event_type"] = event["event_type"]
        except (ValueError, KeyError, TypeError):
            record["error"] = "malformed_event"
            record["answered"] = 400
            return _json({"error": "malformed_event"}, 400)

        if behavior.delay_s:
            await asyncio.sleep(behavior.delay_s)
        status = 200
        if behavior.fail_next > 0:
            behavior.fail_next -= 1
            status = behavior.status_code
        elif behavior.mode == "error":
            status = behavior.status_code
        elif behavior.mode == "reject_all":
            status = 410
        record["answered"] = status
        if status >= 300:
            return _json({"error": "told_to_fail"}, status)

        # Only a successful (2xx) answer counts as received: the sender will not retry it.
        if event["event_id"] in state["seen"]:
            record["duplicate"] = True
        else:
            state["seen"].add(event["event_id"])
            _apply(state, event)
        return _json({"received": True}, 200)

    @app.put("/control/behavior")
    async def set_behavior(new: Behavior) -> Behavior:
        state["behavior"] = new
        return new

    @app.get("/control/behavior")
    async def get_behavior() -> Behavior:
        b: Behavior = state["behavior"]
        return b

    @app.put("/control/secret")
    async def set_secret(payload: dict[str, str]) -> dict[str, str]:
        state["secret"] = payload["secret"]
        return {"status": "ok"}

    @app.get("/control/deliveries")
    async def deliveries() -> list[dict[str, Any]]:
        return list(state["deliveries"])

    @app.get("/control/effects")
    async def effects() -> list[dict[str, Any]]:
        return list(state["effects"])

    @app.get("/control/summary")
    async def summary() -> dict[str, Any]:
        d = state["deliveries"]
        return {
            "requests": len(d),
            "rejected_bad_signature": sum(1 for r in d if not r["valid"]),
            "answered_failure": sum(1 for r in d if r["valid"] and (r["answered"] or 0) >= 300),
            "duplicates_acknowledged": sum(1 for r in d if r["duplicate"]),
            "effects": len(state["effects"]),
            "order_violations": list(state["order_violations"]),
        }

    @app.post("/control/reset")
    async def do_reset() -> dict[str, str]:
        reset()
        return {"status": "reset"}

    return app


def _apply(state: dict[str, Any], event: dict[str, Any]) -> None:
    """Apply one event: remember it, and check that one payment's events arrive in order."""
    data = event.get("data") or {}
    payment_id = data.get("payment_id")
    occurred_at = event.get("occurred_at")
    if payment_id and occurred_at:
        previous = state["last_seen_at"].get(payment_id)
        if previous and occurred_at < previous:  # ISO-8601 UTC strings sort in time order
            state["order_violations"].append(
                {"payment_id": payment_id, "event_id": event["event_id"], "after": previous}
            )
        state["last_seen_at"][payment_id] = occurred_at
    state["effects"].append(
        {
            "event_id": event["event_id"],
            "event_type": event["event_type"],
            "payment_id": payment_id,
            "occurred_at": occurred_at,
        }
    )


def _json(content: dict[str, Any], status: int) -> Response:
    return Response(json.dumps(content), status_code=status, media_type="application/json")


app = create_app()
