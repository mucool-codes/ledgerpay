"""Load shedding: a full server answers "too busy" at the door.

Without this, every request gets a little of the work done, waits for a database connection, gives
up and starts again. The more clients there are, the less is finished. With a limit on how many
requests run at once, those that are let in finish, and the others are told when to come back.
"""

from __future__ import annotations

import time

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from libs.common.ids import new_ulid
from libs.common.telemetry.metrics import observe_request
from services.payments_api.errors import error_body

ALWAYS_LET_IN = {"/healthz", "/readyz", "/metrics"}  # a busy server is not a dead one
RETRY_AFTER_SECONDS = "2"


class AdmissionMiddleware:
    def __init__(self, app: ASGIApp, limit: int) -> None:
        self._app = app
        self._limit = limit
        self._running = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in ALWAYS_LET_IN:
            await self._app(scope, receive, send)
            return
        if self._running >= self._limit:
            began = time.perf_counter()
            rid = "req_" + new_ulid()
            body = error_body("api_error", "service_busy", "Too busy. Retry shortly.", rid)
            headers = {"X-Request-Id": rid, "Retry-After": RETRY_AFTER_SECONDS}
            await JSONResponse(body, 503, headers)(scope, receive, send)
            observe_request(scope["method"], "(turned away)", 503, time.perf_counter() - began)
            return
        self._running += 1
        try:
            await self._app(scope, receive, send)
        finally:
            self._running -= 1
