"""Webhook signatures: ``Ledgerpay-Signature: t=<unix_ts>,v1=<hex HMAC-SHA256>``.

The signed string is ``"<t>.<raw body>"``. The timestamp is inside the signature, so a
captured request cannot be replayed later with a fresh timestamp.
"""

from __future__ import annotations

import hashlib
import hmac

SIGNATURE_HEADER = "Ledgerpay-Signature"
REPLAY_WINDOW_SECONDS = 300


def sign(secret: str, body: bytes, timestamp: int) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return f"t={timestamp},v1={mac.hexdigest()}"


def verify(
    secret: str, body: bytes, header: str, now: int, tolerance: int = REPLAY_WINDOW_SECONDS
) -> bool:
    """Receiver side, shown in the README and used by tests. Constant-time compare, and
    reject timestamps outside the replay window."""
    try:
        parts = dict(p.split("=", 1) for p in header.split(","))
        timestamp = int(parts["t"])
        given = parts["v1"]
    except (ValueError, KeyError):
        return False
    if abs(now - timestamp) > tolerance:
        return False
    expected = sign(secret, body, timestamp).split("v1=", 1)[1]
    return hmac.compare_digest(expected, given)
