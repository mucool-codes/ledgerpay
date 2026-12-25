"""SSRF guard for merchant-supplied URLs.

A merchant gives us a webhook URL and we make an HTTP request to it from inside our network.
Without a check, a merchant could point it at ``http://169.254.169.254/`` (cloud metadata),
``http://localhost:5432`` or any private address and use us to reach things they cannot.

``check_webhook_url`` resolves the host and refuses the URL if *any* address it resolves to is
not a public internet address. It is used twice: when a merchant is created (fast feedback) and
again by the webhook dispatcher right before each send (DNS can change between the two).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class UnsafeWebhookUrl(ValueError):
    """The URL is malformed or points somewhere a webhook must not go."""


def _is_public(ip: IPAddress) -> bool:
    if isinstance(ip, ipaddress.IPv6Address):
        # ::ffff:10.0.0.1 is a private IPv4 address wearing an IPv6 costume.
        if ip.ipv4_mapped is not None:
            return _is_public(ip.ipv4_mapped)
        # NAT64 (64:ff9b::/96) embeds an IPv4 address in the last 32 bits.
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            return _is_public(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    # is_global is False for private, loopback, link-local, CGNAT (100.64/10), reserved, ...
    return ip.is_global and not ip.is_multicast


def _parse(url: str) -> tuple[str, int]:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeWebhookUrl("the URL is not valid") from exc
    if parts.scheme not in ("http", "https"):
        raise UnsafeWebhookUrl("the URL must start with http:// or https://")
    if parts.username is not None or parts.password is not None:
        raise UnsafeWebhookUrl("the URL must not contain a username or password")
    if not parts.hostname:
        raise UnsafeWebhookUrl("the URL has no host")
    return parts.hostname, port or (443 if parts.scheme == "https" else 80)


async def check_webhook_url(
    url: str, *, allow_private: bool = False, must_resolve: bool = True
) -> list[str]:
    """Return the IP addresses the host resolves to, or raise ``UnsafeWebhookUrl``.

    ``allow_private=True`` skips the address check (still validates the URL shape). It exists
    only so the Compose test merchant, which lives on a private address, can receive webhooks
    in local runs. It is off by default and never set in the deployed environment.

    ``must_resolve=False`` lets a host that does not resolve *yet* pass (returns ``[]``): a
    merchant may register a URL before its DNS exists. A host that resolves is always checked.
    The send-time call keeps the default, so an unresolvable host is a failed delivery.
    """
    host, port = _parse(url)
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP
        )
    except OSError as exc:
        if not must_resolve:
            return []
        raise UnsafeWebhookUrl(f"the host {host!r} does not resolve") from exc
    addresses = sorted({str(info[4][0]) for info in infos})
    if not addresses:
        if not must_resolve:
            return []
        raise UnsafeWebhookUrl(f"the host {host!r} does not resolve")
    if not allow_private:
        for text_ip in addresses:
            ip = ipaddress.ip_address(text_ip.split("%")[0])  # drop any IPv6 zone id
            if not _is_public(ip):
                raise UnsafeWebhookUrl(
                    f"the host {host!r} resolves to a non-public address ({text_ip})"
                )
    return addresses
