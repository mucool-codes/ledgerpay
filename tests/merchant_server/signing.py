"""Verify (and, for tests, create) the ``Ledgerpay-Signature`` header.

Header format: ``t=<unix seconds>,v1=<hex HMAC-SHA256 of "<t>.<raw body>" with the secret>``.

This is deliberately a separate implementation from the webhook dispatcher's signer. If both
sides shared one function, a mistake in it would cancel out and the tests would still pass.
"""

from __future__ import annotations

import hashlib
import hmac
import time

TOLERANCE_SECONDS = 300  # reject replays older than 5 minutes


class SignatureError(Exception):
    """The header is missing, malformed, wrong, or too old."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def sign(secret: str, body: bytes, timestamp: int | None = None) -> str:
    t = int(time.time()) if timestamp is None else timestamp
    mac = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def verify(
    secret: str,
    body: bytes,
    header: str | None,
    now: float | None = None,
    tolerance: int = TOLERANCE_SECONDS,
) -> int:
    """Return the signed timestamp, or raise ``SignatureError`` with a short code."""
    if not header:
        raise SignatureError("missing_signature")
    parts: dict[str, list[str]] = {}
    for item in header.split(","):
        key, sep, value = item.strip().partition("=")
        if not sep:
            raise SignatureError("malformed_signature")
        parts.setdefault(key, []).append(value)
    try:
        t = int(parts["t"][0])
        candidates = parts["v1"]
    except (KeyError, ValueError, IndexError):
        raise SignatureError("malformed_signature") from None
    expected = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected, c) for c in candidates):
        raise SignatureError("bad_signature")
    current = time.time() if now is None else now
    if abs(current - t) > tolerance:
        raise SignatureError("timestamp_too_old")
    return t
