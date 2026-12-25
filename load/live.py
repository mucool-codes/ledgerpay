"""The live measurements, in one go, from any computer (Windows too: no shell script involved).

    python -m load.live --profile ledgerpay --region ap-south-1 \\
        --instance-id i-... --api-url http://<public ip>

Run it once after a deploy, commit the three result files, then ``make destroy``. About 8 minutes.

Needs on this computer: Python 3.12 with this project installed (``pip install -e ".[dev]"``),
Docker running (k6 runs in a container), git, and AWS CLI version 2 signed in to the profile.
``--check`` tests all of that and stops before sending any traffic.

It creates no AWS resources. On the server it runs two small commands through Systems Manager: one
makes the test merchants, so the admin key never leaves the server, and one runs the reconciler. The
test merchants' API keys do travel over plain HTTP, because the live URL has no TLS. They belong to
empty test merchants and are revoked at the end.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from load import run, stack

COMPOSE = (
    "cd /opt/ledgerpay && docker compose --env-file .env"
    " -f infra/docker-compose.yml -f infra/docker-compose.prod.yml"
)
MERCHANTS = f"{COMPOSE} exec -T payments-api python -m scripts.load_merchants"
RECONCILE = (
    f"{COMPOSE} run --rm --no-deps -T reconciler"
    " python -m services.reconciler run --grace-seconds 0 2>/dev/null"
)


class Aws:
    def __init__(self, profile: str | None, region: str) -> None:
        self._program = shutil.which("aws")
        self._options = ["--region", region, "--output", "json"]
        if profile:
            self._options += ["--profile", profile]

    def __call__(self, *args: str) -> Any:
        if self._program is None:
            raise SystemExit("the AWS CLI is not installed, or not on the PATH")
        done = subprocess.run(
            [self._program, *args, *self._options], capture_output=True, text=True, check=False
        )
        if done.returncode != 0:
            raise SystemExit(f"aws {args[0]} {args[1]} failed: {done.stderr.strip()[-500:]}")
        return json.loads(done.stdout) if done.stdout.strip() else None


def on_server(aws: Aws, instance: str, command: str, timeout: float = 180) -> str:
    """Run one command on the server and return what it printed."""
    sent = aws(
        "ssm", "send-command", "--instance-ids", instance,
        "--document-name", "AWS-RunShellScript",
        "--parameters", json.dumps({"commands": [command]}),
    )  # fmt: skip
    began = time.monotonic()
    while time.monotonic() - began < timeout:
        time.sleep(3)  # also gives a new command time to be known on every side
        got = aws(
            "ssm", "get-command-invocation",
            "--command-id", sent["Command"]["CommandId"], "--instance-id", instance,
        )  # fmt: skip
        if got["Status"] not in ("Pending", "InProgress", "Delayed"):
            break
    else:
        raise SystemExit("the server did not finish the command in time")
    # The reconciler exits with 1 when it finds mismatches. That is a result, so return it.
    if got["Status"] != "Success" and not got["StandardOutputContent"].strip():
        raise SystemExit(f"the command failed on the server: {got['StandardErrorContent'][-500:]}")
    return str(got["StandardOutputContent"])


def cpu(aws: Aws, namespace: str, name: str, value: str, period: int, since: datetime) -> Any:
    found = aws(
        "cloudwatch", "get-metric-statistics", "--namespace", namespace,
        "--metric-name", "CPUUtilization", "--dimensions", f"Name={name},Value={value}",
        "--period", str(period), "--statistics", "Average", "Maximum",
        "--start-time", (since - timedelta(minutes=5)).isoformat(),
        "--end-time", datetime.now(UTC).isoformat(),
    )  # fmt: skip
    return sorted(found["Datapoints"], key=lambda p: p["Timestamp"])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m load.live")
    p.add_argument("--profile", help="AWS CLI profile")
    p.add_argument("--region", required=True)
    p.add_argument("--instance-id", required=True)
    p.add_argument("--api-url", required=True)
    p.add_argument("--rates", default="5,10,20")
    p.add_argument("--seconds", type=int, default=60)
    p.add_argument(
        "--settle", type=int, default=180, help="wait for CloudWatch and re-sent reports"
    )
    p.add_argument("--from", dest="client", default="a laptop", help="where k6 runs")
    p.add_argument("--check", action="store_true", help="test the set-up and stop")
    a = p.parse_args(argv)
    aws = Aws(a.profile, a.region)

    subprocess.run(["docker", "pull", "-q", run.K6_IMAGE], check=True, capture_output=True)
    httpx.get(f"{a.api_url}/readyz", timeout=10).raise_for_status()
    server = aws("ec2", "describe-instances", "--instance-ids", a.instance_id)
    server_type = server["Reservations"][0]["Instances"][0]["InstanceType"]
    database = next(
        d for d in aws("rds", "describe-db-instances")["DBInstances"]
        if d["DBInstanceIdentifier"].startswith("ledgerpay")
    )  # fmt: skip
    on_server(aws, a.instance_id, "true && echo ok")
    print(
        f"ready: {server_type}, {database['DBInstanceClass']}, Docker, AWS and the API all answer"
    )
    if a.check:
        return 0

    began = datetime.now(UTC)
    count = run.merchants_needed(a.rates)
    merchants = json.loads(on_server(aws, a.instance_id, f"{MERCHANTS} create {count}"))
    try:
        run.main(
            ["rates", "--rates", a.rates, "--seconds", str(a.seconds), "--name", "live-load"],
            live=run.Live(
                api=a.api_url,
                merchants=merchants,
                machine=f"EC2 {server_type} with RDS {database['DBInstanceClass']} in {a.region}; "
                f"k6 on {a.client}, so times include the network",
            ),
        )
    finally:
        keys = " ".join(f"{m['id']}/{m['key_id']}" for m in merchants)
        print(on_server(aws, a.instance_id, f"{MERCHANTS} revoke {keys}").strip())

    print(f"waiting {a.settle}s for background work and CloudWatch")
    time.sleep(a.settle)
    doc = stack.provenance("load/live.py")
    doc["note"] = "CPUUtilization in percent, from CloudWatch, during live-load"
    doc["machine"] = {"where": f"EC2 {server_type}, RDS {database['DBInstanceClass']}"}
    doc["server"] = cpu(aws, "AWS/EC2", "InstanceId", a.instance_id, 300, began)
    name = database["DBInstanceIdentifier"]
    doc["database"] = cpu(aws, "AWS/RDS", "DBInstanceIdentifier", name, 60, began)
    stack.save("live-cpu", doc)

    report = json.loads(on_server(aws, a.instance_id, RECONCILE))
    doc = stack.provenance("load/live.py")
    doc["machine"] = {"where": f"EC2 {server_type}, RDS {database['DBInstanceClass']}"}
    doc["reconciler"] = {"report": report}
    stack.save("live-reconciliation", doc)
    wrong = report["mismatch_count"]
    print(f"reconciler: {report['payments_checked']} payments, {wrong} mismatches")
    return 1 if wrong else 0


if __name__ == "__main__":
    sys.exit(main())
