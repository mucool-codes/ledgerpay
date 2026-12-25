"""The live measurement runs once, in a window that costs money, so its steps are rehearsed here
with a pretend AWS."""

from __future__ import annotations

import json
import subprocess
import time
from typing import Any

import httpx
import pytest

from load import live, run, stack

MADE = [{"id": "mer_1", "key": "lp_test_x", "key_id": "key_1"}]
CLEAN = {"payments_checked": 5, "mismatch_count": 0}


class PretendAws:
    commands: list[str] = []
    report: dict[str, int] = CLEAN

    def __init__(self, profile: str | None, region: str) -> None:
        assert (profile, region) == ("ledgerpay", "ap-south-1")

    def __call__(self, *args: str) -> Any:
        if args[1] == "describe-instances":
            return {"Reservations": [{"Instances": [{"InstanceType": "c7i-flex.large"}]}]}
        if args[1] == "describe-db-instances":
            return {
                "DBInstances": [
                    {"DBInstanceIdentifier": "ledgerpay-db", "DBInstanceClass": "db.t4g.micro"}
                ]
            }
        if args[1] == "send-command":
            command = json.loads(args[args.index("--parameters") + 1])["commands"][0]
            self.commands.append(command)
            return {"Command": {"CommandId": "c1"}}
        if args[1] == "get-command-invocation":
            last = self.commands[-1]
            out = "ok"
            if "load_merchants create" in last:
                out = json.dumps(MADE)
            elif "services.reconciler" in last:
                out = json.dumps(self.report)
            return {"Status": "Success", "StandardOutputContent": out, "StandardErrorContent": ""}
        assert args[1] == "get-metric-statistics"
        return {"Datapoints": [{"Timestamp": "2", "Average": 3}, {"Timestamp": "1", "Average": 2}]}


@pytest.fixture
def saved(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    files: dict[str, Any] = {}
    PretendAws.commands = []
    PretendAws.report = CLEAN
    monkeypatch.setattr(live, "Aws", PretendAws)
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: None)
    monkeypatch.setattr(
        httpx, "get", lambda url, **k: httpx.Response(200, request=httpx.Request("GET", url))
    )
    monkeypatch.setattr(stack, "provenance", lambda script: {"script": script})
    monkeypatch.setattr(stack, "save", lambda name, doc: files.update({name: doc}))
    return files


ARGS = ["--profile", "ledgerpay", "--region", "ap-south-1", "--instance-id", "i-1",
        "--api-url", "http://192.0.2.1"]  # fmt: skip


def test_all_three_results_are_saved_and_the_keys_are_revoked(
    saved: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    used: list[run.Live] = []
    monkeypatch.setattr(run, "main", lambda argv, live: used.append(live))
    assert live.main(ARGS) == 0
    assert used[0].merchants == MADE and "c7i-flex.large" in used[0].machine
    assert [p["Timestamp"] for p in saved["live-cpu"]["database"]] == ["1", "2"]
    assert saved["live-reconciliation"]["reconciler"]["report"] == CLEAN
    assert any("revoke mer_1/key_1" in c for c in PretendAws.commands)
    assert "lp_test_x" not in json.dumps([saved, PretendAws.commands])  # no key is stored


def test_the_keys_are_revoked_even_if_the_load_test_fails(
    saved: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def fails(argv: list[str], live: run.Live) -> int:
        raise RuntimeError("k6 failed")

    monkeypatch.setattr(run, "main", fails)
    with pytest.raises(RuntimeError):
        live.main(ARGS)
    assert "revoke mer_1/key_1" in PretendAws.commands[-1]


def test_check_sends_no_traffic_and_makes_no_merchants(saved: dict[str, Any]) -> None:
    assert live.main([*ARGS, "--check"]) == 0
    assert not saved and not any("load_merchants" in c for c in PretendAws.commands)


def test_mismatches_on_the_server_make_it_fail(
    saved: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    PretendAws.report = {"payments_checked": 5, "mismatch_count": 1}
    monkeypatch.setattr(run, "main", lambda argv, live: 0)
    assert live.main(ARGS) == 1
