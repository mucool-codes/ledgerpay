from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query
from fastapi.responses import JSONResponse

from services.payments_api.deps import Cont, IdemKey, Merchant
from services.payments_api.routes.common import respond
from services.payments_api.services.idempotency import request_hash

router = APIRouter(prefix="/v1", tags=["webhooks"])


@router.get("/webhook_deliveries")
async def list_deliveries(
    c: Cont,
    merchant: Merchant,
    event_id: str | None = None,
    status: str | None = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, Any]:
    return await c.webhooks.list_deliveries(
        merchant, event_id=event_id, status=status, cursor=cursor, limit=limit
    )


@router.post("/webhook_deliveries/{delivery_id}/retry", status_code=202)
async def retry_delivery(
    delivery_id: str, c: Cont, merchant: Merchant, key: IdemKey
) -> JSONResponse:
    h = request_hash("POST", f"/v1/webhook_deliveries/{delivery_id}/retry", {})
    return respond(await c.webhooks.retry(merchant, key, h, delivery_id))
