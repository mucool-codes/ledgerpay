"""Sending to the checked address: real sockets and real TLS on localhost, stubbed DNS check."""

from __future__ import annotations

import asyncio
import contextlib
import ssl
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from libs.common.ids import new_id
from libs.common.netguard import UnsafeWebhookUrl
from libs.events.schemas import EventEnvelope
from services.webhook_dispatcher.deliver import Attempt, Deliverer
from services.webhook_dispatcher.runner import run_until_stopped
from services.webhook_dispatcher.safe_http import UrlCheck, post_to_checked_address
from tests.integration.events_support import payment_payload


def approve(*addresses: str) -> UrlCheck:
    async def check(url: str) -> list[str]:
        return list(addresses)

    return check


@contextlib.asynccontextmanager
async def server(
    reply: bytes = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n",
    tls: ssl.SSLContext | None = None,
    delay: float = 0,
) -> AsyncIterator[tuple[int, list[bytes]]]:
    """A one-reply HTTP server on 127.0.0.1. Yields its port and the raw request heads."""
    heads: list[bytes] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        with contextlib.suppress(asyncio.IncompleteReadError, ConnectionError):
            heads.append(await reader.readuntil(b"\r\n\r\n"))
            await asyncio.sleep(delay)
            writer.write(reply)
            await writer.drain()
        writer.close()

    srv = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=tls)
    try:
        yield srv.sockets[0].getsockname()[1], heads
    finally:
        srv.close()


def tls_pair(tmp_path: Path, name: str) -> tuple[ssl.SSLContext, ssl.SSLContext]:
    """(server context, client context that trusts it) for a self-signed cert valid for name."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    pem = tmp_path / "server.pem"
    pem.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + cert.public_bytes(serialization.Encoding.PEM)
    )
    srv = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv.load_cert_chain(pem)
    client = ssl.create_default_context(
        cadata=cert.public_bytes(serialization.Encoding.PEM).decode()
    )
    return srv, client


async def _post(http: httpx.AsyncClient, check: UrlCheck, url: str) -> httpx.Response:
    return await post_to_checked_address(http, check, url, content=b"{}", headers={}, timeout=2)


async def test_connects_to_the_checked_ip_but_keeps_the_hostname() -> None:
    # merchant.test does not resolve, so success proves no second DNS lookup happens.
    async with server() as (port, heads), httpx.AsyncClient(trust_env=False) as http:
        r = await _post(http, approve("127.0.0.1"), f"http://merchant.test:{port}/hook?a=1")
    assert r.status_code == 200
    head = heads[0].decode().lower()
    assert head.startswith("post /hook?a=1 ")
    assert f"host: merchant.test:{port}\r\n" in head
    assert "connection: close\r\n" in head


async def test_tls_certificate_is_checked_against_the_hostname(tmp_path: Path) -> None:
    srv, client = tls_pair(tmp_path, "merchant.test")
    async with (
        server(tls=srv) as (port, _),
        httpx.AsyncClient(verify=client, trust_env=False) as http,
    ):
        ok = await _post(http, approve("127.0.0.1"), f"https://merchant.test:{port}/hook")
        assert ok.status_code == 200
        with pytest.raises(httpx.ConnectError, match="(?i)certificate"):
            await _post(http, approve("127.0.0.1"), f"https://other.test:{port}/hook")


async def test_tries_the_next_approved_address_when_one_refuses() -> None:
    async with server() as (port, _), httpx.AsyncClient(trust_env=False) as http:
        # nothing listens on 127.0.0.2 at this port
        r = await _post(http, approve("127.0.0.2", "127.0.0.1"), f"http://merchant.test:{port}/")
    assert r.status_code == 200


async def test_redirects_are_not_followed_even_if_the_client_would() -> None:
    reply = b"HTTP/1.1 302 Found\r\nLocation: http://169.254.169.254/\r\nContent-Length: 0\r\n\r\n"
    async with (
        server(reply) as (port, heads),
        httpx.AsyncClient(trust_env=False, follow_redirects=True) as http,
    ):
        r = await _post(http, approve("127.0.0.1"), f"http://merchant.test:{port}/")
    assert r.status_code == 302 and len(heads) == 1


# ---------------------------------------------------------------- the attempt as a whole


async def _attempt(url: str, check: UrlCheck | None = None, timeout: float = 2) -> Attempt:  # noqa: ASYNC109
    pid, mid = new_id("payment"), new_id("merchant")
    event = EventEnvelope.model_validate(
        {
            "event_id": new_id("event"),
            "event_type": "payment.captured",
            "occurred_at": "2026-12-25T04:00:00Z",
            "data": payment_payload(pid, mid, "captured"),
        }
    )
    async with httpx.AsyncClient(trust_env=False) as http:
        kw = {} if check is None else {"check_url": check}
        d = Deliverer(None, http, None, "unused", timeout=timeout, **kw)  # type: ignore[arg-type]
        return await d._post(url, "whsec_x", event, 1)


async def test_default_check_blocks_a_live_local_server() -> None:
    """No check passed in: the safe default must be the real one."""
    async with server() as (port, heads):
        result = await _attempt(f"http://127.0.0.1:{port}/hook")
    assert not result.succeeded and result.response_code is None
    assert heads == []


@pytest.mark.parametrize("url", ["http://" + "a" * 70 + ".com/", "http://a..b/", "http://[bad/"])
async def test_malformed_urls_are_failed_attempts_not_crashes(url: str) -> None:
    assert not (await _attempt(url)).succeeded


async def test_unsafe_url_error_is_a_failed_attempt() -> None:
    async def refuse(url: str) -> list[str]:
        raise UnsafeWebhookUrl("no")

    assert (await _attempt("http://merchant.test/", refuse)).response_code is None


async def test_timeout_covers_the_whole_attempt_including_dns() -> None:
    async def slow_dns(url: str) -> list[str]:
        await asyncio.sleep(30)
        return ["127.0.0.1"]

    result = await asyncio.wait_for(_attempt("http://merchant.test/", slow_dns, 0.1), 5)
    assert not result.succeeded


# ---------------------------------------------------------------- process supervision


async def test_a_dead_consumer_stops_the_process_instead_of_hanging() -> None:
    stop = asyncio.Event()

    async def dies() -> None:
        raise RuntimeError("database went away")

    async def healthy() -> None:
        await stop.wait()

    tasks = [asyncio.create_task(dies()), asyncio.create_task(healthy())]
    with pytest.raises(RuntimeError, match="database went away"):
        await asyncio.wait_for(run_until_stopped(tasks, stop), 5)
    assert all(t.done() for t in tasks)


async def test_a_normal_stop_is_clean() -> None:
    stop = asyncio.Event()

    async def healthy() -> None:
        await stop.wait()

    tasks = [asyncio.create_task(healthy())]
    asyncio.get_running_loop().call_later(0.05, stop.set)
    await asyncio.wait_for(run_until_stopped(tasks, stop), 5)
