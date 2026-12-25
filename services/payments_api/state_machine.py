"""The payment state machine. Pure: no database, no HTTP.

Any transition not listed is rejected (the route turns it into HTTP 409). The database has
the same list in a trigger as a last line of defence.
"""

from __future__ import annotations

from libs.common.logging import get_logger

log = get_logger("payments_api.state_machine")

TRANSITIONS: frozenset[tuple[str, str]] = frozenset(
    {
        ("created", "authorized"),
        ("created", "failed"),
        ("authorized", "captured"),
        ("authorized", "voided"),
        ("captured", "partially_refunded"),
        ("captured", "refunded"),
        ("partially_refunded", "refunded"),
    }
)

STATUSES = frozenset(s for pair in TRANSITIONS for s in pair)


class InvalidTransition(Exception):
    def __init__(self, from_status: str, to_status: str) -> None:
        super().__init__(f"cannot move a payment from {from_status} to {to_status}")
        self.from_status = from_status
        self.to_status = to_status


def can_transition(from_status: str, to_status: str) -> bool:
    return (from_status, to_status) in TRANSITIONS


def ensure_transition(from_status: str, to_status: str, payment_id: str | None = None) -> None:
    """Raise InvalidTransition (leaving only a log line) unless the move is allowed."""
    if not can_transition(from_status, to_status):
        log.warning(
            "invalid_transition_rejected",
            payment_id=payment_id,
            from_status=from_status,
            to_status=to_status,
        )
        raise InvalidTransition(from_status, to_status)


def refund_target(captured_amount: int, refunded_after: int) -> str:
    """Status after a refund brings the refunded total to ``refunded_after``."""
    return "refunded" if refunded_after == captured_amount else "partially_refunded"
