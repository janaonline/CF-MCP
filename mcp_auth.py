"""Access guard for the MCP server's streamable-http transport.

Wraps the MCP ASGI app with two optional checks, applied to every HTTP request:

  MCP_ALLOWED_IPS         comma-separated IPs or CIDR ranges allowed to connect,
                          e.g. "10.0.0.0/8,203.0.113.7". Others get 403.
  MCP_AUTH_TOKENS         comma-separated bearer tokens. A request must send
                          "Authorization: Bearer <token>" with one of them, else 401.
                          Several tokens allow one per client and rotation.
  MCP_TRUSTED_PROXY_HOPS  number of reverse proxies in front of the server (default 0).
                          With 0 the client IP is the TCP peer; with N it is the Nth
                          entry from the right of X-Forwarded-For. Set it only when a
                          proxy you control always sets that header, or clients could
                          fake their IP.

The stdio transport is not affected: it is only reachable by the local process
that launched it.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import secrets
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Iterable, Optional

log = logging.getLogger("cityfinance-mcp.auth")

Scope = dict[str, Any]
Receive = Callable[[], Awaitable[dict[str, Any]]]
Send = Callable[[dict[str, Any]], Awaitable[None]]
ASGIApp = Callable[[Scope, Receive, Send], Awaitable[None]]

Network = ipaddress.IPv4Network | ipaddress.IPv6Network


def _split(value: str) -> list[str]:
    return [p.strip() for p in value.split(",") if p.strip()]


def parse_networks(value: str) -> list[Network]:
    """Parse "10.0.0.0/8, 1.2.3.4" into networks. Raises ValueError on a bad entry."""
    return [ipaddress.ip_network(p, strict=False) for p in _split(value)]


@dataclass(frozen=True)
class GuardSettings:
    tokens: tuple[str, ...] = ()
    networks: tuple[Network, ...] = ()
    trusted_proxy_hops: int = 0

    @property
    def enabled(self) -> bool:
        return bool(self.tokens or self.networks)

    @classmethod
    def from_env(cls, env: Optional[dict[str, str]] = None) -> "GuardSettings":
        env = dict(os.environ) if env is None else env
        tokens = tuple(_split(env.get("MCP_AUTH_TOKENS", "")))
        short = [t for t in tokens if len(t) < 32]
        if short:
            raise ValueError("Each MCP_AUTH_TOKENS entry must be at least 32 characters.")
        networks = tuple(parse_networks(env.get("MCP_ALLOWED_IPS", "")))
        hops = int(env.get("MCP_TRUSTED_PROXY_HOPS", "0") or 0)
        if hops < 0:
            raise ValueError("MCP_TRUSTED_PROXY_HOPS must be 0 or more.")
        return cls(tokens=tokens, networks=networks, trusted_proxy_hops=hops)


def _header(scope: Scope, name: bytes) -> Optional[str]:
    for key, value in scope.get("headers") or ():
        if key.lower() == name:
            return value.decode("latin-1")
    return None


def client_ip(scope: Scope, trusted_proxy_hops: int) -> Optional[str]:
    """The caller's IP: the TCP peer, or the Nth-from-right X-Forwarded-For entry."""
    if trusted_proxy_hops > 0:
        forwarded = _header(scope, b"x-forwarded-for")
        if not forwarded:
            return None
        hops = [h.strip() for h in forwarded.split(",") if h.strip()]
        if len(hops) < trusted_proxy_hops:
            return None
        return hops[-trusted_proxy_hops]
    client = scope.get("client")
    return client[0] if client else None


def ip_allowed(ip: Optional[str], networks: Iterable[Network]) -> bool:
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return any(addr in net for net in networks)


def token_valid(header: Optional[str], tokens: Iterable[str]) -> bool:
    if not header:
        return False
    scheme, _, presented = header.partition(" ")
    if scheme.lower() != "bearer" or not presented.strip():
        return False
    presented_b = presented.strip().encode()
    # Compare against every token so timing does not reveal which one matched.
    ok = False
    for t in tokens:
        ok |= secrets.compare_digest(presented_b, t.encode())
    return ok


async def _reject(send: Send, status: int, message: str, extra_headers: list[tuple[bytes, bytes]]) -> None:
    body = json.dumps({"error": message}).encode()
    headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    await send({"type": "http.response.start", "status": status, "headers": headers + extra_headers})
    await send({"type": "http.response.body", "body": body})


class AccessGuard:
    """ASGI middleware: IP allowlist, then bearer token. Lifespan passes through."""

    def __init__(self, app: ASGIApp, settings: GuardSettings) -> None:
        self.app = app
        self.settings = settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        s = self.settings
        if s.networks:
            ip = client_ip(scope, s.trusted_proxy_hops)
            if not ip_allowed(ip, s.networks):
                log.warning("Rejected request from %s: not in MCP_ALLOWED_IPS", ip)
                await _reject(send, 403, "Forbidden.", [])
                return
        if s.tokens and not token_valid(_header(scope, b"authorization"), s.tokens):
            log.warning("Rejected request from %s: missing or wrong bearer token", client_ip(scope, s.trusted_proxy_hops))
            await _reject(send, 401, "Missing or wrong bearer token.", [(b"www-authenticate", b'Bearer realm="cityfinance-mcp"')])
            return
        await self.app(scope, receive, send)


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False
