"""One error shape everywhere: {"error": {"type", "code", "message", "request_id"}}."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as PoolTimeout
from starlette.exceptions import HTTPException as StarletteHTTPException

from libs.common.logging import get_logger

log = get_logger("payments_api.errors")


class ApiError(Exception):
    def __init__(
        self,
        status_code: int,
        error_type: str,
        code: str,
        message: str,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type
        self.code = code
        self.message = message
        self.headers = headers or {}


def invalid_request(code: str, message: str, status: int = 422) -> ApiError:
    return ApiError(status, "invalid_request_error", code, message)


def not_found(what: str) -> ApiError:
    return ApiError(404, "invalid_request_error", f"{what}_not_found", f"No such {what}.")


def conflict(code: str, message: str) -> ApiError:
    return ApiError(409, "conflict_error", code, message)


def request_id_of(request: Request) -> str:
    return str(getattr(request.state, "request_id", ""))


def error_body(error_type: str, code: str, message: str, request_id: str) -> dict[str, Any]:
    return {
        "error": {"type": error_type, "code": code, "message": message, "request_id": request_id}
    }


def _response(
    request: Request, status: int, error_type: str, code: str, message: str, headers: dict[str, str]
) -> JSONResponse:
    rid = request_id_of(request)
    return JSONResponse(
        error_body(error_type, code, message, rid),
        status_code=status,
        headers={"X-Request-Id": rid, **headers},
    )


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        return _response(
            request, exc.status_code, exc.error_type, exc.code, exc.message, exc.headers
        )

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
        message = f"{where}: {first.get('msg', 'invalid request')}" if where else "invalid request"
        return _response(request, 422, "invalid_request_error", "validation_error", message, {})

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "route_not_found", 405: "method_not_allowed"}.get(
            exc.status_code, "http_error"
        )
        return _response(
            request, exc.status_code, "invalid_request_error", code, str(exc.detail), {}
        )

    @app.exception_handler(PoolTimeout)
    async def _busy(request: Request, exc: PoolTimeout) -> JSONResponse:
        """Every database connection stayed in use. A retry with the same key is safe."""
        log.warning("no_free_database_connection", request_id=request_id_of(request))
        return _response(
            request, 503, "api_error", "service_busy", "Too busy. Retry shortly.",
            {"Retry-After": "1"},
        )  # fmt: skip

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception) -> JSONResponse:
        log.error("unhandled_error", error=type(exc).__name__, request_id=request_id_of(request))
        return _response(request, 500, "api_error", "internal_error", "Something went wrong.", {})
