"""Tests for the streamable-http access guard (mcp_auth.py)."""

from __future__ import annotations

import anyio
import pytest

from mcp_auth import AccessGuard, GuardSettings, client_ip, ip_allowed, is_loopback, parse_networks, token_valid

TOKEN = "t" * 40
OTHER = "o" * 40


async def _inner(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"ok"})


def call(settings: GuardSettings, *, ip="203.0.113.5", headers=None, scope_type="http"):
    """Run one request through the guard; return (status, headers dict)."""
    scope = {
        "type": scope_type,
        "client": (ip, 5555) if ip else None,
        "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()],
        "path": "/mcp",
        "method": "POST",
    }
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        sent.append(msg)

    anyio.run(AccessGuard(_inner, settings), scope, receive, send)
    start = sent[0]
    return start["status"], {k.decode(): v.decode() for k, v in start["headers"]}


def test_disabled_guard_passes_everything():
    assert call(GuardSettings())[0] == 200


def test_token_required():
    s = GuardSettings(tokens=(TOKEN,))
    assert call(s)[0] == 401
    assert call(s, headers={"Authorization": "Bearer wrong"})[0] == 401
    assert call(s, headers={"Authorization": f"Basic {TOKEN}"})[0] == 401
    status, headers = call(s, headers={"Authorization": "Bearer "})
    assert status == 401 and headers["www-authenticate"].startswith("Bearer")
    assert call(s, headers={"Authorization": f"Bearer {TOKEN}"})[0] == 200
    assert call(s, headers={"Authorization": f"bearer {TOKEN}"})[0] == 200


def test_any_of_several_tokens():
    s = GuardSettings(tokens=(TOKEN, OTHER))
    assert call(s, headers={"Authorization": f"Bearer {OTHER}"})[0] == 200


def test_ip_allowlist():
    s = GuardSettings(networks=tuple(parse_networks("10.0.0.0/8, 203.0.113.5")))
    assert call(s, ip="203.0.113.5")[0] == 200
    assert call(s, ip="10.20.30.40")[0] == 200
    assert call(s, ip="198.51.100.1")[0] == 403
    assert call(s, ip=None)[0] == 403
    assert call(s, ip="testclient")[0] == 403


def test_ip_checked_before_token():
    s = GuardSettings(tokens=(TOKEN,), networks=tuple(parse_networks("10.0.0.0/8")))
    assert call(s, ip="198.51.100.1", headers={"Authorization": f"Bearer {TOKEN}"})[0] == 403
    assert call(s, ip="10.0.0.1")[0] == 401
    assert call(s, ip="10.0.0.1", headers={"Authorization": f"Bearer {TOKEN}"})[0] == 200


def test_forwarded_for_ignored_without_trusted_proxy():
    s = GuardSettings(networks=tuple(parse_networks("10.0.0.0/8")))
    assert call(s, ip="198.51.100.1", headers={"X-Forwarded-For": "10.0.0.1"})[0] == 403


def test_forwarded_for_with_one_trusted_proxy():
    s = GuardSettings(networks=tuple(parse_networks("10.0.0.0/8")), trusted_proxy_hops=1)
    # A client-supplied spoofed entry on the left is ignored; the proxy appends the real IP.
    assert call(s, ip="127.0.0.1", headers={"X-Forwarded-For": "10.0.0.1, 198.51.100.1"})[0] == 403
    assert call(s, ip="127.0.0.1", headers={"X-Forwarded-For": "198.51.100.1, 10.0.0.9"})[0] == 200
    assert call(s, ip="127.0.0.1")[0] == 403


def test_lifespan_passes_through():
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])

    anyio.run(AccessGuard(app, GuardSettings(tokens=(TOKEN,))), {"type": "lifespan"}, None, None)
    assert seen == ["lifespan"]


def test_from_env():
    s = GuardSettings.from_env({"MCP_AUTH_TOKENS": f"{TOKEN}, {OTHER}", "MCP_ALLOWED_IPS": "10.0.0.0/8", "MCP_TRUSTED_PROXY_HOPS": "1"})
    assert s.tokens == (TOKEN, OTHER) and len(s.networks) == 1 and s.trusted_proxy_hops == 1 and s.enabled
    assert not GuardSettings.from_env({}).enabled
    with pytest.raises(ValueError):
        GuardSettings.from_env({"MCP_AUTH_TOKENS": "short"})
    with pytest.raises(ValueError):
        GuardSettings.from_env({"MCP_ALLOWED_IPS": "not-an-ip"})


def test_helpers():
    assert ip_allowed("::ffff:10.0.0.1", parse_networks("10.0.0.0/8"))
    assert not token_valid(None, (TOKEN,))
    assert client_ip({"client": ("1.2.3.4", 1), "headers": []}, 0) == "1.2.3.4"
    assert is_loopback("127.0.0.1") and is_loopback("localhost") and is_loopback("::1")
    assert not is_loopback("0.0.0.0")
