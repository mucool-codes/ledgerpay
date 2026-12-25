"""Drive the local Compose stack from a test or load script.

Shared by ``load/run.py`` and ``tests/chaos``. It only uses what a person could: the public HTTP
API, ``docker compose`` and read-only SQL through ``psql`` in the Postgres container.
"""

from __future__ import annotations

import json
import os
import platform
import re
import subprocess
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "docs" / "results"
COMPOSE = ["docker", "compose", "--env-file", ".env", "-f", "infra/docker-compose.yml"]
API = "http://localhost:8000"
BANK = "http://localhost:8090"
RECEIVER = "http://localhost:8091"  # the test merchant's webhook server
ADMIN_KEY = "dev-admin-key-change-me"  # the public development value from the Compose file
SEED_MERCHANT = "mer_SEED0000000000000000000001"
PROJECT_NETWORK = "ledgerpay_default"
ONE_SHOT = {"migrate", "seed", "kafka-topics"}


# ------------------------------------------------------------------ docker
def compose(*args: str, check: bool = True) -> str:
    done = subprocess.run([*COMPOSE, *args], cwd=ROOT, capture_output=True, text=True)
    if check and done.returncode != 0:
        raise RuntimeError(f"docker compose {' '.join(args)} failed:\n{done.stderr[-2000:]}")
    return done.stdout


def _env_file() -> None:
    if not (ROOT / ".env").exists():
        subprocess.run(["python3", "scripts/gen_env.py"], cwd=ROOT, check=True)


def up(env: dict[str, str] | None = None) -> None:
    """Start every service and wait until each is healthy. ``STACK_BUILD=0`` reuses images."""
    _env_file()
    build = "--no-build" if os.environ.get("STACK_BUILD") == "0" else "--build"
    done = subprocess.run(
        [*COMPOSE, *_overlay(), "up", "-d", build, "--wait", "--wait-timeout", "240"],
        cwd=ROOT,
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
    )
    if done.returncode != 0:
        raise RuntimeError(f"the stack did not start:\n{done.stderr[-3000:]}")


def _overlay() -> list[str]:
    extra = os.environ.get("STACK_OVERLAY")
    return ["-f", extra] if extra else []


def fresh() -> None:
    """An empty database, empty Kafka and a bank with no memory. Deletes LOCAL Compose data."""
    _env_file()
    compose("down", "-v", "--remove-orphans")
    up()


def kill(service: str) -> None:
    """SIGKILL: no shutdown code runs, exactly like a crash or an out-of-memory kill."""
    compose("kill", "-s", "KILL", service)


def start(service: str) -> None:
    compose("start", service)


def sql(query: str) -> list[list[str]]:
    out = compose(
        "exec", "-T", "postgres", "psql", "-U", "ledgerpay", "-d", "ledgerpay",
        "-v", "ON_ERROR_STOP=1", "-tA", "-F", "\t", "-c", query,
    )  # fmt: skip
    return [line.split("\t") for line in out.splitlines() if line]


def count(query: str) -> int:
    return int(sql(query)[0][0])


# ------------------------------------------------------------------ merchants
def create_merchants(n: int, api: str = API, admin_key: str = ADMIN_KEY) -> list[dict[str, str]]:
    """New merchants through the admin API, each with one API key. Many merchants let a load
    test go past the per-key rate limit without switching the limiter off."""
    out = []
    with httpx.Client(base_url=api, timeout=30) as http:
        for _ in range(n):
            made = _admin(http, admin_key, "/v1/merchants", {"name": "Load test"})
            key = _admin(http, admin_key, f"/v1/merchants/{made['id']}/api_keys", {})
            out.append({"id": made["id"], "key": key["key"], "key_id": key["id"]})
    return out


def _admin(http: httpx.Client, admin_key: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
    r = http.post(
        path,
        json=body,
        headers={"Authorization": f"Bearer {admin_key}", "Idempotency-Key": f"load-{uuid.uuid4()}"},
    )
    r.raise_for_status()
    return dict(r.json())


def send_webhooks_to_test_merchant(merchants: list[dict[str, str]]) -> None:
    """Point merchants at the local test receiver, sharing the seeded merchant's secret (the
    receiver knows one secret). Test set-up only, done before any traffic."""
    ids = ",".join(f"'{m['id']}'" for m in merchants)
    sql(
        "UPDATE payments.merchants m SET webhook_url = s.webhook_url,"
        " webhook_secret_encrypted = s.webhook_secret_encrypted"
        f" FROM payments.merchants s WHERE s.id = '{SEED_MERCHANT}' AND m.id IN ({ids})"
    )


# ------------------------------------------------------------------ waiting
def wait_until(what: str, done: Callable[[], bool], timeout: float, every: float = 1.0) -> float:
    began = time.monotonic()
    while not done():
        if time.monotonic() - began > timeout:
            raise TimeoutError(f"gave up after {timeout:.0f}s waiting for: {what}")
        time.sleep(every)
    return time.monotonic() - began


BACKLOG_SQL = """
SELECT (SELECT count(*) FROM payments.outbox WHERE published_at IS NULL),
       (SELECT count(*) FROM payments.acquirer_reports
         WHERE delivered_at IS NULL AND rejected_at IS NULL),
       (SELECT count(*) FROM payments.payments WHERE status = 'created'),
       (SELECT count(*) FROM payments.outbox o
          JOIN payments.merchants m ON m.id = o.payload->>'merchant_id'
         WHERE m.webhook_url IS NOT NULL AND NOT EXISTS (
               SELECT 1 FROM webhooks.webhook_deliveries d
                WHERE d.event_id = o.id AND d.status = 'succeeded'))
"""


def backlog() -> dict[str, int]:
    row = sql(BACKLOG_SQL)[0]
    names = ("unpublished_events", "open_bank_reports", "undecided_payments", "undelivered_events")
    return dict(zip(names, map(int, row), strict=True))


def wait_drained(timeout: float = 300) -> float:
    """Until every event is delivered and the bank has heard everything. Returns seconds."""
    try:
        return wait_until("the backlog to empty", lambda: not any(backlog().values()), timeout)
    except TimeoutError as exc:
        raise TimeoutError(f"{exc}; still waiting: {backlog()}") from None


# ------------------------------------------------------------------ verdicts
def reconcile() -> dict[str, Any]:
    """Run the real reconciler. Its exit code and full report are kept, whatever they say."""
    done = subprocess.run(
        [*COMPOSE, "run", "--rm", "--no-deps", "-T", "reconciler",
         "python", "-m", "services.reconciler", "run", "--grace-seconds", "0"],
        cwd=ROOT, capture_output=True, text=True,
    )  # fmt: skip
    if done.returncode not in (0, 1):
        raise RuntimeError(f"the reconciler could not run:\n{done.stderr[-2000:]}")
    return {"exit_code": done.returncode, "report": json.loads(done.stdout)}


def bank_calls() -> list[dict[str, str]]:
    """Every authorization the mock bank was asked for, once per request id it first saw."""
    return list(httpx.get(f"{BANK}/admin/calls", timeout=60).json())


def receiver_summary() -> dict[str, Any]:
    return dict(httpx.get(f"{RECEIVER}/control/summary", timeout=30).json())


# ------------------------------------------------------------------ provenance
def machine() -> dict[str, Any]:
    cpu = platform.processor()
    info = Path("/proc/cpuinfo")
    if info.exists() and (m := re.search(r"model name\s*:\s*(.+)", info.read_text())):
        cpu = m.group(1)
    mem = Path("/proc/meminfo")
    kib = int(re.findall(r"MemTotal:\s*(\d+)", mem.read_text())[0]) if mem.exists() else 0
    return {
        "where": os.environ.get("LOAD_MACHINE", "one machine, all services and k6 on it"),
        "cpu": cpu,
        "cpus": os.cpu_count(),
        "memory_gib": round(kib / 1024 / 1024, 1),
    }


def provenance(script: str) -> dict[str, Any]:
    def git(*a: str) -> str:
        return subprocess.run(["git", *a], cwd=ROOT, capture_output=True, text=True).stdout.strip()

    return {
        "script": script,
        "date_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "commit": git("rev-parse", "HEAD"),
        "uncommitted_changes": bool(git("status", "--porcelain", "--", ":!docs/results")),
        "machine": machine(),
    }


def api_settings() -> dict[str, str]:
    """The settings that change what a load result means, read from the running container."""
    container = compose("ps", "-q", "payments-api").strip()
    doc = json.loads(
        subprocess.run(
            ["docker", "inspect", container], capture_output=True, text=True, check=True
        ).stdout
    )[0]["Config"]
    keep = ("LEDGERPAY_TRACE_", "LEDGERPAY_LOG_", "LEDGERPAY_DB_", "LEDGERPAY_RATE_", "WEB_")
    env = dict(e.split("=", 1) for e in doc["Env"])
    out = {k: v for k, v in sorted(env.items()) if k.startswith(keep)}
    out.setdefault("LEDGERPAY_TRACE_EXPORT", "none (default)")
    out.setdefault("LEDGERPAY_TRACE_SAMPLE_RATIO", "1.0 (default)")
    out["command"] = " ".join(doc["Cmd"])
    return out


def save(name: str, doc: dict[str, Any]) -> Path:
    RESULTS.mkdir(parents=True, exist_ok=True)
    path = RESULTS / f"{name}.json"
    path.write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8")
    print(f"saved {path.relative_to(ROOT)}")
    return path


def _cpu_ticks() -> tuple[int, int]:
    """(busy, total) ticks for the whole machine since boot, from the kernel."""
    fields = [int(x) for x in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:9]]
    return sum(fields) - fields[3] - fields[4], sum(fields)  # idle and iowait are not busy


def _cpu_seconds() -> dict[str, float]:
    """CPU seconds each Ledgerpay container has used since it started, from the Docker API."""
    socket = httpx.HTTPTransport(uds="/var/run/docker.sock")
    out = {}
    with httpx.Client(transport=socket, base_url="http://docker", timeout=30) as docker:
        for c in docker.get("/containers/json").json():
            name = c["Names"][0].lstrip("/")
            if name.startswith("ledgerpay-"):
                stats = docker.get(
                    f"/containers/{c['Id']}/stats", params={"stream": "false", "one-shot": "true"}
                ).json()
                used = stats["cpu_stats"]["cpu_usage"]["total_usage"] / 1e9
                out[re.sub(r"^ledgerpay-(prodcheck-)?|-1$", "", name)] = used
    return out


class CpuMeter:
    """CPU time used while the ``with`` block runs, read from the kernel's own counters at the
    start and the end, so measuring costs nothing in between."""

    def __enter__(self) -> CpuMeter:
        self._began = time.monotonic()
        self._ticks, self._used = _cpu_ticks(), _cpu_seconds()
        return self

    def __exit__(self, *_: object) -> None:
        self.wall_seconds = time.monotonic() - self._began
        ticks, used = _cpu_ticks(), _cpu_seconds()
        busy, total = ticks[0] - self._ticks[0], ticks[1] - self._ticks[1]
        self.machine_busy_percent = round(100 * busy / max(total, 1), 1)
        self.cpu_seconds = {n: used[n] - self._used.get(n, 0.0) for n in used}

    def cores(self) -> dict[str, float]:
        """Average cores in use per container; 1.0 is one full core. Idle ones are left out."""
        used = {n: round(s / self.wall_seconds, 2) for n, s in sorted(self.cpu_seconds.items())}
        return {n: c for n, c in used.items() if c >= 0.01}
