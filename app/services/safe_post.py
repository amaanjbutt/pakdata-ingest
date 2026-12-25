"""POST to an address a customer gave us, without letting it reach our own machines (webhooks).

The name is looked up here, and every address it stands for must be a public one: not this server, its
containers, a private network or a cloud's metadata service. The connection then goes to the address that was
checked, so a name that answers differently the second time gets nowhere. Redirects are not followed, and the
answer's body is never read.
"""
from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

import httpx

# IPv6 ranges that carry an IPv4 address inside, which could be a private one
_CARRIERS = [ipaddress.ip_network(n) for n in ("64:ff9b::/96", "64:ff9b:1::/48", "2002::/16", "2001::/32")]


class NotAllowed(ValueError):
    """This address can't be posted to; the text says why, in words for the customer."""


def _public(ip: str) -> bool:
    a = ipaddress.ip_address(ip.split("%")[0])
    a = getattr(a, "ipv4_mapped", None) or a
    return a.is_global and not a.is_multicast and not any(a in n for n in _CARRIERS if n.version == a.version)


def check(url: str) -> tuple[str, str]:
    """(host, the public address to connect to); raises NotAllowed."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        raise NotAllowed("url is not a web address") from None
    if parts.scheme not in ("http", "https") or not host:
        raise NotAllowed("url must be http(s)")
    if parts.username or parts.password:
        raise NotAllowed("url must not carry a user name or password")
    try:
        found = [i[4][0] for i in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    except (OSError, UnicodeError):
        raise NotAllowed(f"url: no such host, {host}") from None
    if not found or not all(_public(ip) for ip in found):
        raise NotAllowed("url must be on the public internet")
    return host, next((ip for ip in found if ":" not in ip), found[0])


def post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> int:
    """Returns the status code; raises NotAllowed or httpx's own errors."""
    host, ip = check(url)
    target = httpx.URL(url)
    # sni_hostname: the certificate must still be the name's, not the address's
    with httpx.Client(timeout=timeout, follow_redirects=False) as client, client.stream(
        "POST", target.copy_with(host=ip), content=body, extensions={"sni_hostname": host},
        headers={**headers, "Host": target.netloc.decode()},
    ) as r:
        return r.status_code
