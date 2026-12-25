"""Admin routes. Routes only parse and validate; rules live in services."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from services.payments_api.deps import Admin, Cont, IdemKey
from services.payments_api.routes.common import respond
from services.payments_api.schemas import CreateApiKeyIn, CreateMerchantIn
from services.payments_api.services.idempotency import request_hash

router = APIRouter(prefix="/v1", tags=["admin"])


@router.post("/merchants", status_code=201)
async def create_merchant(body: CreateMerchantIn, c: Cont, _: Admin, key: IdemKey) -> JSONResponse:
    h = request_hash("POST", "/v1/merchants", body.model_dump())
    return respond(await c.merchants.create_merchant(key, h, body.name, body.webhook_url))


@router.post("/merchants/{merchant_id}/api_keys", status_code=201)
async def create_api_key(
    merchant_id: str, body: CreateApiKeyIn, c: Cont, _: Admin, key: IdemKey
) -> JSONResponse:
    h = request_hash("POST", f"/v1/merchants/{merchant_id}/api_keys", body.model_dump())
    return respond(await c.merchants.create_api_key(key, h, merchant_id, body.mode))


@router.post("/merchants/{merchant_id}/api_keys/{key_id}/revoke")
async def revoke_api_key(merchant_id: str, key_id: str, c: Cont, _: Admin) -> dict[str, Any]:
    return await c.merchants.revoke_api_key(merchant_id, key_id)
