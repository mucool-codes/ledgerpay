"""Prefixed, sortable IDs (``pay_...``, ``mer_...``) built on ULIDs.

A ULID is 48 bits of millisecond timestamp followed by 80 random bits, written as
26 Crockford base32 characters. Sorting the strings sorts by creation time.
"""

from __future__ import annotations

import os
import threading
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_lock = threading.Lock()
_last_ms = 0
_last_rand = 0

PREFIXES = {
    "merchant": "mer",
    "api_key": "key",
    "payment": "pay",
    "payment_event": "pev",
    "refund": "ref",
    "idempotency": "idk",
    "ledger_account": "acc",
    "ledger_transaction": "ltx",
    "ledger_entry": "led",
    "event": "evt",
    "webhook_delivery": "whd",
}


def _encode(value: int, length: int) -> str:
    chars = []
    for _ in range(length):
        chars.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(chars))


def new_ulid(now_ms: int | None = None) -> str:
    """Return a 26 character ULID. Monotonic inside one process within one millisecond."""
    global _last_ms, _last_rand
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    with _lock:
        if ms <= _last_ms:
            ms = _last_ms
            _last_rand += 1
            if _last_rand >= 1 << 80:  # pragma: no cover - 2**80 ids in one millisecond
                raise OverflowError("ULID random part exhausted")
        else:
            _last_rand = int.from_bytes(os.urandom(10), "big")
        _last_ms = ms
        rand = _last_rand
    return _encode(ms, 10) + _encode(rand, 16)


def new_id(kind: str) -> str:
    """Return a prefixed ID such as ``pay_01J...`` for a kind in ``PREFIXES``."""
    return f"{PREFIXES[kind]}_{new_ulid()}"
