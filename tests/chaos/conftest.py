"""Chaos tests need the whole Compose stack and break it on purpose, so they only run when asked:
``make chaos`` sets CHAOS=1. A plain ``pytest`` skips them."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from load import stack


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    if os.environ.get("CHAOS") != "1":
        skip = pytest.mark.skip(reason="chaos tests run with `make chaos` (CHAOS=1)")
        here = Path(__file__).parent
        for item in items:
            if here in item.path.parents:
                item.add_marker(skip)


@pytest.fixture(scope="session")
def running_stack() -> None:
    """Empty, not just running: the bank keeps its records in memory, so a rebuilt bank next to an
    old database would look like thousands of missing settlements to the reconciler."""
    stack.fresh()


@pytest.fixture
def merchants(running_stack: None) -> list[dict[str, str]]:
    made = stack.create_merchants(3)
    stack.send_webhooks_to_test_merchant(made)
    return made
