from __future__ import annotations

from fastapi.responses import JSONResponse

from services.payments_api.services.idempotency import ApiResult


def respond(result: ApiResult) -> JSONResponse:
    headers = {"Idempotent-Replayed": "true"} if result.replayed else {}
    return JSONResponse(result.body, status_code=result.status_code, headers=headers)
