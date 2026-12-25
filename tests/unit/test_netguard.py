"""SSRF guard: every kind of internal address is refused; public ones pass."""

from __future__ import annotations

import pytest

from libs.common.netguard import UnsafeWebhookUrl, check_webhook_url


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/hook",
        "http://localhost:8000/hook",
        "http://10.0.0.5/hook",
        "http://172.16.3.4/hook",
        "http://192.168.1.1/hook",
        "http://169.254.169.254/latest/meta-data/",  # cloud metadata service
        "http://100.64.0.1/hook",  # carrier-grade NAT
        "http://0.0.0.0/hook",
        "http://[::1]/hook",
        "http://[fe80::1]/hook",
        "http://[fc00::1]/hook",
        "http://[::ffff:10.0.0.1]/hook",  # private IPv4 inside an IPv6 address
        "http://[::ffff:127.0.0.1]/hook",
        "http://[64:ff9b::a00:1]/hook",  # NAT64 of 10.0.0.1
        "http://2130706433/hook",  # 127.0.0.1 written as one integer
        "http://0x7f.1/hook",  # hex form
        "http://224.0.0.1/hook",  # multicast
    ],
)
async def test_internal_addresses_are_refused(url: str) -> None:
    with pytest.raises(UnsafeWebhookUrl):
        await check_webhook_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "ftp://example.com/x",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://user:pass@93.184.216.34/hook",
        "http:///nohost",
        "http://93.184.216.34:99999/hook",
        "",
    ],
)
async def test_malformed_or_unsafe_shapes_are_refused(url: str) -> None:
    with pytest.raises(UnsafeWebhookUrl):
        await check_webhook_url(url, allow_private=True)


async def test_public_addresses_pass_and_are_returned() -> None:
    assert await check_webhook_url("https://93.184.216.34/hook") == ["93.184.216.34"]
    assert await check_webhook_url("http://[2606:2800:220:1::1]:8443/hook")


async def test_allow_private_is_the_explicit_local_exception() -> None:
    assert await check_webhook_url("http://127.0.0.1:9001/hook", allow_private=True)
    with pytest.raises(UnsafeWebhookUrl):
        await check_webhook_url("http://127.0.0.1:9001/hook")  # off by default


async def test_unresolvable_host_fails_at_send_time_but_may_register() -> None:
    url = "http://does-not-exist.invalid/hook"
    with pytest.raises(UnsafeWebhookUrl):
        await check_webhook_url(url)
    assert await check_webhook_url(url, must_resolve=False) == []
