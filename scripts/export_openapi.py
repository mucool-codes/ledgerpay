"""Write docs/openapi.json from the FastAPI app. CI fails if the committed file is stale."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from services.payments_api.main import openapi_schema

PATH = Path("docs/openapi.json")


def render() -> str:
    return json.dumps(openapi_schema(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    PATH.write_text(render())
    sys.stdout.write(f"wrote {PATH}\n")
