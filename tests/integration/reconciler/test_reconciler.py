"""The reconciler against a real database, the real payments API and the real mock bank.

First the good case (real activity, zero mismatches), then every kind of damage is injected
on purpose and must be reported with the payment id.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from libs.common.db import make_session_factory
from libs.ledger.posting import capture_legs
from libs.ledger.store import post_transaction
from services.payments_api.acquirer import AcquirerUnavailable
from services.reconciler.__main__ import main
from services.reconciler.job import run_reconciliation
from services.reconciler.models import Report
from tests.integration.reconciler.conftest import World

pytestmark = pytest.mark.integration


async def reconcile(w: World, *, settlement: bool = True, csv: str | None = None) -> Report:
    async def loader() -> str:
        return csv if csv is not None else await w.settlement_csv()

    return await run_reconciliation(w.engine, loader if settlement else None, grace_seconds=0)


def kinds(report: Report, payment_id: str | None = None) -> set[str]:
    return {m.kind for m in report.mismatches if payment_id in (None, m.payment_id)}


async def busy_world(w: World) -> dict[str, str]:
    """A little of everything: authorized, captured, partly and fully refunded, voided."""
    m = w.merchant
    ids = {
        "authorized": await m.authorized_payment(10_000),
        "captured": await m.captured_payment(50_000),
    }
    ids["partial"] = await m.captured_payment(12_345)
    assert (await m.refund(ids["partial"], 5_000)).status_code == 201
    ids["refunded"] = await m.captured_payment(30_000)
    assert (await m.refund(ids["refunded"])).status_code == 201
    ids["voided"] = await m.authorized_payment(7_000)
    assert (await m.void(ids["voided"])).status_code == 200
    ids["part_captured"] = await m.authorized_payment(20_000)
    assert (await m.capture(ids["part_captured"], 15_000)).status_code == 200
    return ids


async def test_real_activity_has_zero_mismatches(world: World) -> None:
    await busy_world(world)
    report = await reconcile(world)
    assert report.mismatches == []
    assert report.passed
    assert report.payments_checked == 6
    assert report.settlement_checked and report.settlement_rows == 6


async def test_a_declined_payment_has_no_settlement_row_and_that_is_fine(world: World) -> None:
    await world.bank_client.put("/admin/config", json={"p_decline": 1.0})
    r = await world.merchant.create_payment(9_000)
    assert r.json()["status"] == "failed"
    report = await reconcile(world)
    assert report.passed and report.settlement_rows == 0


async def test_random_operations_then_zero_mismatches(world: World) -> None:
    rng = random.Random(7)  # noqa: S311 - reproducible test data
    m = world.merchant
    payments: list[str] = []
    for _ in range(300):
        op = rng.choice(["create", "create", "capture", "capture", "void", "refund", "refund"])
        if op == "create" or not payments:
            payments.append((await m.create_payment(rng.randint(1, 2_000_000))).json()["id"])
            continue
        pid = rng.choice(payments)
        if op == "capture":
            await m.capture(pid, rng.choice([None, rng.randint(1, 2_000_000)]))
        elif op == "void":
            await m.void(pid)
        else:
            await m.refund(pid, rng.choice([None, rng.randint(1, 500_000)]))
    report = await reconcile(world)
    assert report.mismatches == []
    assert report.payments_checked == len(payments)
    assert report.ledger_transactions_checked > 0


# ---------------------------------------------------------------- ledger damage


async def test_unbalanced_transaction_is_reported(world: World) -> None:
    pid = (await busy_world(world))["captured"]
    await world.sql(
        "INSERT INTO payments.ledger_entries (id, transaction_id, account_id, direction, amount)"
        " SELECT 'led_EXTRA00000000000000000001', t.id, e.account_id, 'debit', 1"
        " FROM payments.ledger_transactions t JOIN payments.ledger_entries e"
        " ON e.transaction_id = t.id WHERE t.payment_id = :p LIMIT 1",
        p=pid,
    )
    report = await reconcile(world)
    assert "unbalanced_transaction" in kinds(report, pid)
    assert "ledger_out_of_balance" in kinds(report)


async def test_missing_capture_in_the_ledger_is_reported(world: World) -> None:
    pid = (await busy_world(world))["captured"]
    await world.sql(
        "DELETE FROM payments.ledger_entries WHERE transaction_id IN"
        " (SELECT id FROM payments.ledger_transactions WHERE payment_id = :p)",
        p=pid,
    )
    await world.sql("DELETE FROM payments.ledger_transactions WHERE payment_id = :p", p=pid)
    report = await reconcile(world)
    assert {"capture_ledger_mismatch", "merchant_balance_mismatch", "fee_mismatch"} <= kinds(
        report, pid
    )
    assert kinds(report) == kinds(report, pid)  # and nothing else is blamed


async def test_second_capture_is_reported_as_duplicate(world: World) -> None:
    pid = (await busy_world(world))["captured"]
    factory = make_session_factory(world.engine)
    async with factory() as s, s.begin():
        await post_transaction(
            s, payment_id=pid, merchant_id=world.merchant.id, kind="capture",
            legs=capture_legs(50_000),
        )  # fmt: skip
    report = await reconcile(world)
    assert {"duplicate_capture", "capture_ledger_mismatch"} <= kinds(report, pid)


async def test_refund_column_changed_without_the_ledger(world: World) -> None:
    pid = (await busy_world(world))["captured"]
    await world.sql("UPDATE payments.payments SET refunded_amount = 100 WHERE id = :p", p=pid)
    report = await reconcile(world)
    got = kinds(report, pid)
    assert {"refund_ledger_mismatch", "refund_table_mismatch", "state_inconsistent"} <= got


async def test_status_changed_without_history(world: World) -> None:
    pid = (await busy_world(world))["authorized"]
    await world.sql("UPDATE payments.payments SET status = 'failed' WHERE id = :p", p=pid)
    report = await reconcile(world)
    assert "status_history_mismatch" in kinds(report, pid)


async def test_entry_on_another_merchants_account(world: World) -> None:
    pid = (await busy_world(world))["captured"]
    other = await world.client.post(
        "/v1/merchants",
        json={"name": "Other"},
        headers={"Authorization": "Bearer test-admin-key", "Idempotency-Key": "other-m"},
    )
    other_id = other.json()["id"]
    await world.sql(
        "UPDATE payments.ledger_entries SET account_id = (SELECT id FROM payments.ledger_accounts"
        " WHERE owner_id = :o AND type = 'merchant_payable') WHERE account_id ="
        " (SELECT id FROM payments.ledger_accounts WHERE owner_id = :m AND type = 'merchant_payable')"
        " AND transaction_id IN (SELECT id FROM payments.ledger_transactions WHERE payment_id = :p)",
        o=other_id,
        m=world.merchant.id,
        p=pid,
    )
    report = await reconcile(world)
    assert "wrong_merchant_account" in kinds(report, pid)


# ---------------------------------------------------------------- settlement damage


@pytest.mark.parametrize("kind", ["missing", "wrong_amount", "duplicate"])
async def test_injected_settlement_mismatch_names_the_payment(world: World, kind: str) -> None:
    ids = await busy_world(world)
    victim = ids["captured"]
    await world.inject(kind, victim, delta=250)
    report = await reconcile(world)
    expected = {
        "missing": "settlement_missing",
        "wrong_amount": "settlement_wrong_amount",
        "duplicate": "settlement_duplicate",
    }[kind]
    assert kinds(report, victim) == {expected}
    assert kinds(report) == {expected}  # nobody else is blamed
    assert not report.passed


async def test_settlement_row_for_a_payment_we_never_made(world: World) -> None:
    await busy_world(world)
    csv = await world.settlement_csv()
    header = csv.splitlines()[0]
    cols = header.split(",")
    row = dict.fromkeys(cols, "")
    row.update(acquirer_ref="acq_X", request_id="pay_GHOST", amount="100", currency="INR")
    csv += ",".join(row[c] for c in cols) + "\n"
    report = await reconcile(world, csv=csv)
    assert kinds(report) == {"settlement_unknown_payment"}
    assert report.mismatches[0].payment_id == "pay_GHOST"


async def test_payments_touched_inside_the_grace_window_are_skipped_and_counted(
    world: World,
) -> None:
    ids = await busy_world(world)
    await world.inject("missing", ids["captured"])
    report = await run_reconciliation(world.engine, world.settlement_csv, grace_seconds=3600)
    assert report.passed
    assert report.payments_skipped_recent == 6


async def test_ledger_only_run_says_the_file_was_skipped(world: World) -> None:
    await busy_world(world)
    report = await reconcile(world, settlement=False)
    assert report.passed and not report.settlement_checked
    assert report.to_dict()["settlement_format"] == "none"


# ---------------------------------------------------------------- command line


async def test_cli_exit_codes_and_report_file(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ids = await busy_world(world)
    good = tmp_path / "settlement.csv"
    good.write_text(await world.settlement_csv())
    url = world.engine.url.render_as_string(hide_password=False)
    base = ["run", "--database-url", url, "--grace-seconds", "0", "--settlement-file"]
    report_path = tmp_path / "out" / "report.json"

    import asyncio

    loop = asyncio.get_running_loop()
    code = await loop.run_in_executor(None, main, [*base, str(good), "--report", str(report_path)])
    assert code == 0
    assert json.loads(report_path.read_text())["result"] == "pass"

    await world.inject("missing", ids["captured"])
    bad = tmp_path / "bad.csv"
    bad.write_text(await world.settlement_csv())
    code = await loop.run_in_executor(None, main, [*base, str(bad), "--report", str(report_path)])
    assert code == 1
    saved = json.loads(report_path.read_text())
    assert saved["result"] == "fail"
    assert saved["mismatches"][0]["payment_id"] == ids["captured"]

    code = await loop.run_in_executor(None, main, [*base, str(tmp_path / "nope.csv")])
    assert code == 2  # could not read the file: never a quiet pass


async def test_cli_stdout_is_only_the_json_report(
    world: World, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import asyncio

    await busy_world(world)
    csv_file = tmp_path / "s.csv"
    csv_file.write_text(await world.settlement_csv())
    url = world.engine.url.render_as_string(hide_password=False)
    args = [
        "run",
        "--database-url",
        url,
        "--grace-seconds",
        "0",
        "--settlement-file",
        str(csv_file),
    ]
    capsys.readouterr()  # drop what setup (migrations, HTTP logs) printed
    code = await asyncio.get_running_loop().run_in_executor(None, main, args)
    assert code == 0
    assert json.loads(capsys.readouterr().out)["result"] == "pass"


async def test_a_lost_report_to_the_bank_is_reported(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Payments core tells the bank after its own commit, best effort. If that call is lost,
    money moved here but not there, and only the reconciler can notice."""

    async def lost(*_: object) -> None:
        raise AcquirerUnavailable("connection reset")

    healthy = await world.merchant.captured_payment(20_000)
    monkeypatch.setattr(world.acquirer, "report", lost)
    pid = await world.merchant.captured_payment(50_000)  # still succeeds for the merchant
    report = await reconcile(world)
    assert kinds(report, pid) == {"settlement_wrong_amount", "settlement_state_mismatch"}
    assert kinds(report, healthy) == set()
