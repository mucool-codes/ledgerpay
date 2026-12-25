"""Merchants for a load test of the deployed system. Runs inside the payments-api container:

    docker compose ... exec -T payments-api python -m scripts.load_merchants create 2
    docker compose ... exec -T payments-api python -m scripts.load_merchants revoke mer_x/key_y ...

The admin key therefore never leaves the server. ``create`` prints one JSON list with an API key for
each new merchant: test keys, used for a few minutes over plain HTTP, then revoked. The caller
(``load/live.py``) reads them through AWS Systems Manager and must not log them.
"""

from __future__ import annotations

import json
import os
import sys

from scripts.smoke_payment import call


def create(count: int, admin_key: str) -> int:
    made = []
    for _ in range(count):
        status, merchant = call("POST", "/v1/merchants", admin_key, {"name": "Load test"})
        if status != 201:
            print(f"create merchant: {status}", file=sys.stderr)
            return 1
        status, key = call("POST", f"/v1/merchants/{merchant['id']}/api_keys", admin_key, {})
        if status != 201:
            print(f"issue API key: {status}", file=sys.stderr)
            return 1
        made.append({"id": merchant["id"], "key": key["key"], "key_id": key["id"]})
    print(json.dumps(made))
    return 0


def revoke(pairs: list[str], admin_key: str) -> int:
    failed = 0
    for pair in pairs:
        merchant, key = pair.split("/")
        status, _ = call("POST", f"/v1/merchants/{merchant}/api_keys/{key}/revoke", admin_key)
        print(f"revoke {key}: {status}")
        failed += status != 200
    return 1 if failed else 0


if __name__ == "__main__":
    admin = os.environ["LEDGERPAY_ADMIN_API_KEY"]
    if sys.argv[1] == "create":
        sys.exit(create(int(sys.argv[2]), admin))
    sys.exit(revoke(sys.argv[2:], admin))
