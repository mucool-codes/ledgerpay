"""Running the API as several worker processes: shared metrics and the database's limits."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from libs.common.config import Settings

COUNT = """
import sys
from libs.common.telemetry import metrics as m
for _ in range(int(sys.argv[1])):
    m.observe_request("GET", "/v1/balance", 200, 0.02)
m.OUTBOX_LAG.set(float(sys.argv[2]))
"""
SHOW = (
    "import sys; from libs.common.telemetry import metrics as m;"
    " sys.stdout.write(m.render_metrics().decode())"
)


def _python(code: str, *args: str, metrics_dir: Path) -> str:
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(metrics_dir)}
    cmd = [sys.executable, "-c", code, *args]
    return subprocess.run(cmd, env=env, capture_output=True, text=True, check=True).stdout  # noqa: S603


def test_metrics_add_up_over_all_workers(tmp_path: Path) -> None:
    _python(COUNT, "3", "5", metrics_dir=tmp_path)
    _python(COUNT, "4", "7", metrics_dir=tmp_path)
    shown = _python(SHOW, metrics_dir=tmp_path)
    labels = '{method="GET",route="/v1/balance",status="200"}'
    assert f"ledgerpay_http_requests_total{labels} 7.0" in shown
    assert 'duration_seconds_count{method="GET",route="/v1/balance"} 7.0' in shown
    # Both workers measured the same backlog, so the newest reading is shown, not 5 + 7.
    assert "ledgerpay_outbox_lag_seconds 7.0" in shown


def test_all_connection_pools_together_fit_the_production_database() -> None:
    # RDS sets max_connections to memory / 9531392 bytes. A db.t4g.micro has 1 GiB, which gives
    # 112, less what AWS keeps for itself, so plan for 80 and leave some for people and jobs.
    rds = Path("infra/terraform/variables.tf").read_text()
    assert '"db.t4g.micro"' in rds, "the database changed size: redo this sum"
    api = Path("infra/compose/payments-api.yml").read_text()
    default = re.search(r"WEB_CONCURRENCY: \$\{WEB_CONCURRENCY:-(\d+)\}", api)
    assert default
    assert "WEB_CONCURRENCY" not in Path("infra/docker-compose.prod.yml").read_text()
    pool = Settings.model_fields["db_pool_size"].default
    other_services = 3  # relay, dispatcher, reconciler
    for workers in (int(default[1]), 2):  # 2 = one per processor of the production server
        assert (workers + other_services) * pool <= 80 - 20
