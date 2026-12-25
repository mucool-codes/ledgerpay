from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from services.payments_api.deps import AcquirerUp, Cont, IdemKey, Merchant
from services.payments_api.routes.common import respond
from services.payments_api.schemas import CaptureIn, CreatePaymentIn, RefundIn
from services.payments_api.services.idempotency import request_hash

router = APIRouter(prefix="/v1", tags=["payments"])


@router.post("/payments", status_code=201)
async def create_payment(
    body: CreatePaymentIn, c: Cont, merchant: Merchant, key: IdemKey, _: AcquirerUp
) -> JSONResponse:
    h = request_hash("POST", "/v1/payments", body.model_dump())
    return respond(await c.payments.create(merchant, key, h, body.amount))


@router.get("/payments/{payment_id}")
async def get_payment(payment_id: str, c: Cont, merchant: Merchant) -> dict[str, Any]:
    return await c.payments.get(merchant, payment_id)


@router.get("/payments")
async def list_payments(
    c: Cont,
    merchant: Merchant,
    status: str | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    return await c.payments.list(
        merchant,
        status=status,
        created_after=created_after,
        created_before=created_before,
        cursor=cursor,
        limit=limit,
    )


@router.post("/payments/{payment_id}/capture")
async def capture(
    payment_id: str, body: CaptureIn, c: Cont, merchant: Merchant, key: IdemKey
) -> JSONResponse:
    h = request_hash("POST", f"/v1/payments/{payment_id}/capture", body.model_dump())
    return respond(await c.payments.capture(merchant, key, h, payment_id, body.amount))


@router.post("/payments/{payment_id}/void")
async def void(payment_id: str, c: Cont, merchant: Merchant, key: IdemKey) -> JSONResponse:
    h = request_hash("POST", f"/v1/payments/{payment_id}/void", {})
    return respond(await c.payments.void(merchant, key, h, payment_id))


@router.post("/payments/{payment_id}/refunds", status_code=201)
async def refund(
    payment_id: str, body: RefundIn, c: Cont, merchant: Merchant, key: IdemKey
) -> JSONResponse:
    h = request_hash("POST", f"/v1/payments/{payment_id}/refunds", body.model_dump())
    return respond(await c.payments.refund(merchant, key, h, payment_id, body.amount))


@router.get("/balance")
async def balance(c: Cont, merchant: Merchant) -> dict[str, Any]:
    return await c.payments.balance(merchant)
