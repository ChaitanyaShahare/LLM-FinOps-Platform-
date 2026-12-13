"""Outbound URL checks for addresses that tenants supply (identity provider issuers and
key sets), so a tenant administrator cannot make the platform call its own network
(server-side request forgery)."""

from __future__ import annotations

import ipaddress
import socket
from collections.abc import Callable, Iterable
from urllib.parse import urlsplit

Resolver = Callable[[str], Iterable[str]]


def _resolve(host: str) -> list[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)]


class UrlPolicy:
    """Accepts only https URLs whose host resolves to public addresses. Hosts named in
    ``private_hosts`` (for example an on-premises identity provider) are exempt."""

    def __init__(self, private_hosts: Iterable[str] = (), resolver: Resolver = _resolve) -> None:
        self.private_hosts = {h.strip().lower() for h in private_hosts if h.strip()}
        self.resolver = resolver

    def check(self, url: str) -> None:
        """Raise ValueError unless ``url`` is safe to fetch."""
        parts = urlsplit(url)
        if parts.scheme != "https":
            raise ValueError("Only https URLs are allowed")
        host = (parts.hostname or "").lower()
        if not host:
            raise ValueError("The URL has no host")
        if parts.username or parts.password:
            raise ValueError("Credentials in URLs are not allowed")
        if host in self.private_hosts:
            return
        try:
            addresses = [host] if _is_ip(host) else list(self.resolver(host))
        except OSError as exc:
            raise ValueError(f"Cannot resolve {host}") from exc
        if not addresses:
            raise ValueError(f"Cannot resolve {host}")
        for address in addresses:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
            if not ip.is_global or ip.is_multicast:
                raise ValueError(
                    f"{host} resolves to a non-public address; an operator can allow it with OIDC_PRIVATE_HOSTS"
                )


def _is_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True
