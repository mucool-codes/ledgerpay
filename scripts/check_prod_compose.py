"""Fail if the production Compose config would switch a local-only safety exception on.

Compose merges ``environment`` maps across files, so a "local only" value in a base file is
still live in production unless the production overlay overrides it. This renders the config
the server would really run and checks the result, not the source files.

    python scripts/check_prod_compose.py      # needs the docker compose CLI, not the daemon
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from typing import Any

FILES = ["infra/docker-compose.yml", "infra/docker-compose.prod.yml"]
SETTING = "LEDGERPAY_ALLOW_PRIVATE_WEBHOOK_URLS"
# Placeholders: the overlay refuses to render without these, and their values do not matter.
PLACEHOLDERS = {
    "LEDGERPAY_IMAGE": "placeholder:latest",
    "AWS_REGION": "placeholder",
    "LEDGERPAY_DATABASE_URL": "placeholder",
    "LEDGERPAY_ADMIN_API_KEY": "placeholder",
    "LEDGERPAY_SECRETS_KEY": "placeholder",
}


def unsafe_services(config: dict[str, Any]) -> list[str]:
    """Services where the setting is present and anything other than the literal ``false``."""
    bad = []
    for name, service in config["services"].items():
        value = (service.get("environment") or {}).get(SETTING, "false")
        if str(value).lower() != "false":
            bad.append(name)
    return sorted(bad)


def render() -> dict[str, Any]:
    args = ["docker", "compose", "--env-file", os.devnull]
    for f in FILES:
        args += ["-f", f]
    # --profile '*' includes services that are normally off.
    args += ["--profile", "*", "config", "--format", "json"]
    out = subprocess.run(  # noqa: S603 - fixed arguments
        args, env={**os.environ, **PLACEHOLDERS}, check=True, stdout=subprocess.PIPE
    )
    config: dict[str, Any] = json.loads(out.stdout)
    return config


def main() -> int:
    config = render()
    bad = unsafe_services(config)
    if bad:
        print(f"::error::{SETTING} is on in the production config for: {', '.join(bad)}")
        return 1
    print(f"ok: {SETTING} is off in all {len(config['services'])} production services")
    return 0


if __name__ == "__main__":
    sys.exit(main())
