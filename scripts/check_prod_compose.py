"""Fail if the production Compose config would carry something meant for local use only:
the private-webhook exception, or the development seed, whose API keys are public.

Compose merges ``environment`` maps across files, so a "local only" value in a base file is
still live in production unless the production overlay overrides it. This renders the config
the server would really run and checks the result, not the source files.

    python scripts/check_prod_compose.py      # needs the docker compose CLI, not the daemon
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

FILES = ["infra/docker-compose.yml", "infra/docker-compose.prod.yml"]
SETTING = "LEDGERPAY_ALLOW_PRIVATE_WEBHOOK_URLS"
# The seed and the services that share its published secrets. All must be off in production.
LOCAL_ONLY = {"seed", "test-merchant", "test-merchant-b"}
SEED_MODULE = re.compile(r"scripts[./]seed\b")
SEED_IN_SHELL = re.compile(r"\bseed\b")
DEPLOY_SCRIPTS = Path("infra/scripts")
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


def seed_problems(active: dict[str, Any], everything: dict[str, Any]) -> list[str]:
    """Ways the seed could run: ``active`` is what starts by default, ``everything`` also has
    the services that are normally off, because `docker compose run` can still start those."""
    problems = [f"{n} is enabled" for n in sorted(LOCAL_ONLY & set(active["services"]))]
    for name, service in sorted(everything["services"].items()):
        started = [*(service.get("entrypoint") or []), *(service.get("command") or [])]
        if SEED_MODULE.search(" ".join(started)):
            problems.append(f"{name} runs scripts.seed")
        if name in active["services"] and "seed" in (service.get("depends_on") or {}):
            problems.append(f"{name} depends on seed")
    return problems


def seed_lines(script: str) -> list[str]:
    """Lines of a deploy script, comments aside, that mention the seed."""
    lines = [line.strip() for line in script.splitlines()]
    return [x for x in lines if not x.startswith("#") and SEED_IN_SHELL.search(x)]


def render(*, all_profiles: bool = True) -> dict[str, Any]:
    args = ["docker", "compose", "--env-file", os.devnull]
    for f in FILES:
        args += ["-f", f]
    if all_profiles:  # includes services that are normally off
        args += ["--profile", "*"]
    args += ["config", "--format", "json"]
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
    problems = seed_problems(render(all_profiles=False), config)
    for path in sorted(DEPLOY_SCRIPTS.glob("*.sh")):
        problems += [f"{path}: {line}" for line in seed_lines(path.read_text())]
    if problems:
        print(f"::error::the development seed could run in production: {'; '.join(problems)}")
        return 1
    print("ok: nothing in the production config or deploy scripts runs the development seed")
    print(f"ok: {SETTING} is off in all {len(config['services'])} production services")
    return 0


if __name__ == "__main__":
    sys.exit(main())
