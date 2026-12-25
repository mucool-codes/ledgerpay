"""FastAPI dependencies: the container, the authenticated merchant, the idempotency key."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Header, Request

from services.payments_api import auth
from services.payments_api.container import Container
from services.payments_api.errors import ApiError


def get_container(request: Request) -> Container:
    c: Container = request.app.state.container
    return c


Cont = Annotated[Container, Depends(get_container)]


async def current_merchant(
    c: Cont, authorization: Annotated[str | None, Header()] = None
) -> auth.MerchantContext:
    return await auth.authenticate_merchant(c.factory, authorization)


async def admin(c: Cont, authorization: Annotated[str | None, Header()] = None) -> None:
    auth.require_admin(authorization, c.settings.admin_api_key)


def idempotency_key(
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> str:
    if not idempotency_key:
        raise ApiError(
            400,
            "invalid_request_error",
            "idempotency_key_required",
            "Send an Idempotency-Key header.",
        )
    if len(idempotency_key) > 255:
        raise ApiError(
            400,
            "invalid_request_error",
            "idempotency_key_too_long",
            "Idempotency-Key is at most 255 characters.",
        )
    return idempotency_key


Merchant = Annotated[auth.MerchantContext, Depends(current_merchant)]
IdemKey = Annotated[str, Depends(idempotency_key)]
Admin = Annotated[None, Depends(admin)]
