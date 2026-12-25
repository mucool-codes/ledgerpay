"""Prove a fresh deployment can take a payment. Runs inside the payments-api container:

    docker compose ... exec -T payments-api python -m scripts.smoke_payment

It creates its merchant through the admin API and gives it a key that exists only in this
process and is revoked at the end, so there is nothing to store. Deploy output ends up in the
public GitHub Actions log, so this prints step names and status codes, never response bodies.
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request
import uuid
from typing import Any

from scripts.seed import MERCHANTS

API = "http://localhost:8000"
AMOUNT = 100  # paise


class SmokeFailure(Exception):
    """The message is safe to print."""


def call(method: str, path: str, token: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Idempotency-Key": f"smoke-{uuid.uuid4()}",
    }
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(API + path, data=data, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - fixed localhost URL
            return resp.status, json.load(resp)
    except urllib.error.HTTPError as exc:
        return exc.code, None


def expect(step: str, got: object, want: object) -> None:
    if got != want:
        raise SmokeFailure(f"{step}: expected {want}, got {got}")
    print(f"ok   {step}")


def check_published_keys_rejected() -> None:
    """The keys in scripts/seed.py are public, so a live system must not accept them."""
    for merchant in MERCHANTS:
        status, _ = call("GET", "/v1/balance", merchant[2])
        expect(f"published development key for {merchant[1]} is rejected", status, 401)


def check_payment(admin_key: str) -> None:
    status, merchant = call("POST", "/v1/merchants", admin_key, {"name": "Deploy smoke test"})
    expect("create merchant", status, 201)
    keys = f"/v1/merchants/{merchant['id']}/api_keys"
    status, key = call("POST", keys, admin_key, {})
    expect("issue API key", status, 201)
    try:
        status, payment = call("POST", "/v1/payments", key["key"], {"amount": AMOUNT})
        expect("create payment", status, 201)
        expect("payment is authorized", payment["status"], "authorized")
        status, payment = call("POST", f"/v1/payments/{payment['id']}/capture", key["key"], {})
        expect("capture payment", status, 200)
        expect("payment is captured", payment["status"], "captured")
    finally:
        status, _ = call("POST", f"{keys}/{key['id']}/revoke", admin_key)
        print(f"revoke smoke key: {status}")
    expect("smoke key was revoked", status, 200)


def main() -> int:
    try:
        check_published_keys_rejected()
        check_payment(os.environ["LEDGERPAY_ADMIN_API_KEY"])
    except SmokeFailure as exc:
        print(f"FAIL {exc}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
