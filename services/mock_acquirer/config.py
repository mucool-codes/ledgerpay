"""Failure-mode settings for the mock acquirer (the fake bank).

Probabilities are checked in this order for each new authorization: error, timeout_lost,
timeout_approved, slow, decline. They must add up to at most 1; the rest approve.
Everything can be changed at runtime through ``POST /admin/config`` so a test can set up
exactly the failure it wants, and a seed makes the dice reproducible.
"""

from __future__ import annotations

import os

from pydantic import BaseModel, ConfigDict, Field, model_validator

OUTCOMES = ("approve", "decline", "slow", "timeout_approved", "timeout_lost", "error")


class AcquirerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    p_error: float = Field(default=0.0, ge=0, le=1)
    p_timeout_lost: float = Field(default=0.0, ge=0, le=1)
    p_timeout_approved: float = Field(default=0.0, ge=0, le=1)
    p_slow: float = Field(default=0.0, ge=0, le=1)
    p_decline: float = Field(default=0.0, ge=0, le=1)
    # How long a "timeout" outcome hangs before the HTTP answer (a 504) is sent. Longer than
    # any client timeout, so the client gives up first.
    timeout_delay_s: float = Field(default=10.0, ge=0)
    # How long a "slow" outcome takes before answering normally.
    slow_delay_s: float = Field(default=1.5, ge=0)
    seed: int | None = None

    @model_validator(mode="after")
    def _probabilities_fit(self) -> AcquirerConfig:
        total = (
            self.p_error
            + self.p_timeout_lost
            + self.p_timeout_approved
            + self.p_slow
            + self.p_decline
        )
        if total > 1.0 + 1e-9:
            raise ValueError(f"probabilities add up to {total:.3f}, more than 1")
        return self


def config_from_env() -> AcquirerConfig:
    """Read ``MOCK_ACQUIRER_P_DECLINE=0.1`` style variables (all optional)."""
    values: dict[str, float | int] = {}
    for name, cast in [
        ("p_error", float),
        ("p_timeout_lost", float),
        ("p_timeout_approved", float),
        ("p_slow", float),
        ("p_decline", float),
        ("timeout_delay_s", float),
        ("slow_delay_s", float),
        ("seed", int),
    ]:
        raw = os.environ.get(f"MOCK_ACQUIRER_{name.upper()}")
        if raw:
            values[name] = cast(raw)
    return AcquirerConfig.model_validate(values)
