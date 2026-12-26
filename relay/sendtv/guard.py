"""Safety guard: the relay must never fetch from home or private addresses.

Two layers:
- check_url() rejects bad schemes and literal IP hosts in a blocked range.
- GuardResolver filters every DNS answer, so a public name that resolves to a
  private address (DNS rebinding) also fails. It runs for each redirect too.
"""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

from aiohttp.abc import AbstractResolver
from aiohttp.resolver import ThreadedResolver


class BlockedAddress(OSError):
    """The URL points to an address that the relay must not contact."""


_EXTRA_V4 = [
    ipaddress.ip_network(n)
    for n in ("100.64.0.0/10", "192.0.0.0/24", "198.18.0.0/15", "0.0.0.0/8")
]
_EXTRA_V6 = [ipaddress.ip_network(n) for n in ("fc00::/7", "fe80::/10", "64:ff9b::/96")]


def is_blocked_ip(value: str) -> bool:
    ip = ipaddress.ip_address(value.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        embedded = ip.ipv4_mapped or ip.sixtofour or (ip.teredo[1] if ip.teredo else None)
        if embedded is not None and is_blocked_ip(str(embedded)):
            return True
        extra = _EXTRA_V6
    else:
        extra = _EXTRA_V4
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    ):
        return True
    return any(ip in net for net in extra)


def check_url(url: str, allow_private: bool = False) -> None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https"):
        raise BlockedAddress(f"scheme not allowed: {parts.scheme!r}")
    host = parts.hostname
    if not host:
        raise BlockedAddress("URL has no host")
    if allow_private:
        return
    if host.lower() in ("localhost",) or host.lower().endswith((".localhost", ".local", ".internal", ".ts.net")):
        raise BlockedAddress(f"host not allowed: {host}")
    try:
        ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return  # a name; GuardResolver checks its addresses
    if is_blocked_ip(host):
        raise BlockedAddress(f"address not allowed: {host}")


class GuardResolver(AbstractResolver):
    def __init__(self, allow_private: bool = False) -> None:
        self._inner = ThreadedResolver()
        self._allow_private = allow_private

    async def resolve(self, host: str, port: int = 0, family: socket.AddressFamily = socket.AF_INET):
        results = await self._inner.resolve(host, port, family)
        if self._allow_private:
            return results
        if not results or any(is_blocked_ip(r["host"]) for r in results):
            raise BlockedAddress(f"{host} resolves to a blocked address")
        return results

    async def close(self) -> None:
        await self._inner.close()
