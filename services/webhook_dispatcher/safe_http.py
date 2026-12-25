"""POST to a merchant-supplied URL without letting it reach our own network (SSRF).

Checking a hostname and then handing the same hostname to an HTTP client means two DNS
lookups, and a hostile DNS server can answer differently the second time ("DNS rebinding").
So the check returns the addresses it approved and we connect to one of *those*, while still
presenting the original hostname in the ``Host`` header and in TLS (SNI and certificate check).
"""

from __future__ import annotations

import ipaddress
from collections.abc import Awaitable, Callable

import httpx

# Takes a URL, returns the approved IP addresses, raises ValueError if it must not be called.
UrlCheck = Callable[[str], Awaitable[list[str]]]

MAX_ADDRESSES = 3  # a host may publish several addresses; do not spend the attempt on all


def _ipv4_first(addresses: list[str]) -> list[str]:
    # Many hosts (ours included) have no IPv6 route, so an IPv6-first order could fail for nothing.
    return sorted(addresses, key=lambda a: ipaddress.ip_address(a.split("%")[0]).version)


async def post_to_checked_address(
    http: httpx.AsyncClient,
    check_url: UrlCheck,
    url: str,
    *,
    content: bytes,
    headers: dict[str, str],
    timeout: float,  # noqa: ASYNC109 - per-phase limit for httpx; the caller bounds the total
) -> httpx.Response:
    addresses = _ipv4_first(await check_url(url))[:MAX_ADDRESSES]
    if not addresses:
        raise ValueError("the URL check approved no address")
    target = httpx.URL(url)
    headers = {
        **headers,
        "Host": target.netloc.decode("ascii"),
        # Pooled connections are keyed by IP here. Two merchants behind one CDN address must not
        # share a TLS connection whose certificate was checked for only one of them.
        "Connection": "close",
    }
    connect = timeout / len(addresses)
    for i, address in enumerate(addresses):
        try:
            return await http.post(
                target.copy_with(host=address),
                content=content,
                headers=headers,
                timeout=httpx.Timeout(timeout, connect=connect),
                follow_redirects=False,  # a redirect target would not have been checked
                extensions={"sni_hostname": target.raw_host.decode("ascii")},
            )
        except (httpx.ConnectError, httpx.ConnectTimeout):
            # Nothing was sent yet, so trying the next approved address cannot duplicate.
            if i == len(addresses) - 1:
                raise
    raise AssertionError("unreachable")
