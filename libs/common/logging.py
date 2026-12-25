"""Structured JSON logging with secret redaction.

Every line carries whatever is bound with ``bind_context`` (request_id, merchant_id,
payment_id, trace_id). Values under secret-looking keys are replaced before output, so a
careless ``log.info(..., api_key=key)`` cannot leak.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import MutableMapping
from typing import Any

import structlog
from opentelemetry import trace

REDACTED = "[REDACTED]"
_SECRET_FRAGMENTS = (
    "secret",
    "password",
    "api_key",
    "apikey",
    "authorization",
    "token",
    "key_hash",
)
# Safe keys that merely contain a secret-looking fragment.
_ALLOWED = {"key_prefix", "idempotency_key"}


def _is_secret_key(key: str) -> bool:
    k = key.lower()
    return k not in _ALLOWED and any(f in k for f in _SECRET_FRAGMENTS)


def _redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: (REDACTED if isinstance(k, str) and _is_secret_key(k) else _redact(v))
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [_redact(v) for v in value]
    return value


def redact_secrets(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    return _redact(dict(event_dict))  # type: ignore[no-any-return]


def add_trace_id(
    _logger: Any, _method: str, event_dict: MutableMapping[str, Any]
) -> MutableMapping[str, Any]:
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        event_dict.setdefault("trace_id", trace.format_trace_id(ctx.trace_id))
    return event_dict


def configure_logging(service: str, level: str = "INFO") -> None:
    logging.basicConfig(stream=sys.stdout, format="%(message)s", level=level.upper(), force=True)
    # httpx logs every request at INFO with its full URL. A merchant may put a token in its
    # webhook URL, so that line must not appear.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            add_trace_id,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            redact_secrets,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level.upper())),
        cache_logger_on_first_use=False,
    )
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(service=service)


def bind_context(**kwargs: Any) -> None:
    structlog.contextvars.bind_contextvars(**kwargs)


def get_logger(name: str | None = None) -> Any:
    return structlog.get_logger(name)
