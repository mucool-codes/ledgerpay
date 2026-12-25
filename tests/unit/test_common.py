import json

import pytest

from libs.common.config import Settings
from libs.common.crypto import decrypt_secret, encrypt_secret
from libs.common.logging import REDACTED, bind_context, configure_logging, get_logger


def test_logs_are_json_with_context_and_redact_secrets(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("test-service")
    bind_context(request_id="req_1", merchant_id="mer_1")
    get_logger().info(
        "hello",
        api_key="lp_live_supersecret",
        webhook_secret="whsec_x",
        nested={"Authorization": "Bearer abc", "ok": 1},
        key_prefix="lp_live_ab",
    )
    line = capsys.readouterr().out.strip().splitlines()[-1]
    data = json.loads(line)
    assert data["service"] == "test-service"
    assert data["request_id"] == "req_1"
    assert data["api_key"] == REDACTED
    assert data["webhook_secret"] == REDACTED
    assert data["nested"] == {"Authorization": REDACTED, "ok": 1}
    assert data["key_prefix"] == "lp_live_ab"
    assert "supersecret" not in line and "Bearer abc" not in line


def test_encrypt_roundtrip() -> None:
    from cryptography.fernet import Fernet

    key = Fernet.generate_key().decode()
    token = encrypt_secret("whsec_123", key)
    assert token != "whsec_123"
    assert decrypt_secret(token, key) == "whsec_123"


def test_settings_read_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEDGERPAY_MAX_PAYMENT_PAISE", "123")
    assert Settings().max_payment_paise == 123
