from __future__ import annotations

import logging
import time

import anyio
import httpx2 as httpx
import pytest
from mcp.server.auth.provider import AuthorizationParams, RegistrationError
from mcp.shared.auth import OAuthClientInformationFull

from obsidian_memory_mcp import auth
from obsidian_memory_mcp.auth import OwnerOAuthProvider, redirect_allowed
from obsidian_memory_mcp.config import ANTHROPIC_RANGES, DEFAULT_REDIRECTS, ConfigError, load_settings

from .conftest import TOKEN, run_server
from .test_http import INIT, MCP_HEADERS, REDIRECT, _session

AUTH = {**MCP_HEADERS, "authorization": f"Bearer {TOKEN}"}


# ---- /mcp limited to Anthropic's ranges ---------------------------------------

def test_mcp_only_from_allowed_ips(settings, vault):
    with run_server(settings, vault, mcp_allowed_ips=ANTHROPIC_RANGES + ("192.0.2.7",)) as url:
        def post(ip=None):
            headers = {**AUTH, **({"x-forwarded-for": ip} if ip else {})}
            return httpx.post(f"{url}/mcp", json=INIT, headers=headers).status_code

        assert post("160.79.104.10") == 200       # Anthropic
        assert post("153.61.223.254") == 200      # Anthropic, end of the /20
        assert post("192.0.2.7") == 200           # the owner's own address
        assert post("8.8.8.8") == 403             # anyone else, even with the token
        assert post() == 403                      # proxy sent no X-Forwarded-For: fail closed
        # Health and OAuth endpoints stay reachable (the owner's browser uses them).
        assert httpx.get(f"{url}/healthz", headers={"x-forwarded-for": "8.8.8.8"}).status_code == 200
        meta = httpx.get(f"{url}/.well-known/oauth-authorization-server", headers={"x-forwarded-for": "8.8.8.8"})
        assert meta.status_code == 200


def test_full_session_through_the_filter(settings, vault):
    with run_server(settings, vault, mcp_allowed_ips=("127.0.0.1",)) as url:
        anyio.run(_session, url, TOKEN)


# ---- OAuth hardening ------------------------------------------------------------

@pytest.mark.parametrize("uri,ok", [
    ("https://claude.ai/api/mcp/auth_callback", True),
    ("https://claude.com/api/mcp/auth_callback", True),
    ("http://localhost:33418/callback", True),
    ("http://127.0.0.1:5000/cb", True),
    ("https://claude.ai/api/mcp/auth_callback/../evil", False),
    ("https://claude.ai/other", False),
    ("https://claude.ai.evil.example/api/mcp/auth_callback", False),
    ("https://localhost/callback", False),
    ("http://user@localhost:80/", False),
    ("https://evil.example/api/mcp/auth_callback", False),
])
def test_redirect_allow_list(uri, ok):
    assert redirect_allowed(uri, DEFAULT_REDIRECTS) is ok


def _client(n: int, issued: int = 0) -> OAuthClientInformationFull:
    return OAuthClientInformationFull(client_id=f"c{n}", redirect_uris=[REDIRECT], client_id_issued_at=issued or n)


def test_registered_clients_are_capped_and_active_ones_kept(settings):
    provider = OwnerOAuthProvider(settings)

    async def scenario():
        for n in range(auth.MAX_CLIENTS):
            await provider.register_client(_client(n))
        # c0 holds a live token: it must survive the eviction.
        provider._issue("c0", ["memory"], None)
        await provider.register_client(_client(100))
        clients = provider.store.data["clients"]
        assert len(clients) == auth.MAX_CLIENTS and "c0" in clients and "c1" not in clients and "c100" in clients

        for client_id in list(clients):
            provider._issue(client_id, ["memory"], None)
        with pytest.raises(RegistrationError):
            await provider.register_client(_client(200))

    anyio.run(scenario)


def test_registration_without_redirect_uri_is_refused(settings):
    provider = OwnerOAuthProvider(settings)
    with pytest.raises(RegistrationError):
        anyio.run(provider.register_client, OAuthClientInformationFull(client_id="x", redirect_uris=[]))


def test_pending_logins_are_capped(settings):
    provider = OwnerOAuthProvider(settings)
    params = AuthorizationParams(state=None, scopes=None, code_challenge="x" * 43, redirect_uri=REDIRECT,
                                 redirect_uri_provided_explicitly=True)

    async def scenario():
        for _ in range(auth.MAX_PENDING + 25):
            await provider.authorize(_client(1), params)

    anyio.run(scenario)
    assert len(provider.pending) == auth.MAX_PENDING


def test_refresh_cannot_widen_scopes(settings):
    provider = OwnerOAuthProvider(settings)

    async def scenario():
        await provider.register_client(_client(1))
        token = provider._issue("c1", ["memory"], None)
        refresh = await provider.load_refresh_token(_client(1), token.refresh_token)
        with pytest.raises(auth.TokenError):
            await provider.exchange_refresh_token(_client(1), refresh, ["memory", "admin"])

    anyio.run(scenario)


def test_tokens_are_stored_as_hashes(settings):
    provider = OwnerOAuthProvider(settings)
    token = provider._issue("c1", ["memory"], None)
    stored = (settings.state_dir / "oauth.json").read_text()
    assert token.access_token not in stored and token.refresh_token not in stored


def test_login_page_headers_and_warning(live_server):
    client = httpx.post(f"{live_server}/register", json={"redirect_uris": [REDIRECT],
                                                         "token_endpoint_auth_method": "none"}).json()
    r = httpx.get(f"{live_server}/authorize", params={
        "response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT,
        "code_challenge": "x" * 43, "code_challenge_method": "S256"})
    page = httpx.get(r.headers["location"])
    assert "If someone sent you this" in page.text
    assert page.headers["x-frame-options"] == "DENY" and page.headers["x-content-type-options"] == "nosniff"
    csp = page.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "base-uri 'none'" in csp and "script-src" not in csp


def test_wrong_password_is_delayed(live_server, monkeypatch):
    monkeypatch.setattr(auth, "WRONG_PASSWORD_DELAY", 0.5)
    client = httpx.post(f"{live_server}/register", json={"redirect_uris": [REDIRECT],
                                                         "token_endpoint_auth_method": "none"}).json()
    location = httpx.get(f"{live_server}/authorize", params={
        "response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT,
        "code_challenge": "x" * 43, "code_challenge_method": "S256"}).headers["location"]
    request_id = location.split("request=")[1]
    start = time.monotonic()
    httpx.post(f"{live_server}/login", data={"request": request_id, "password": "bad", "action": "allow"})
    assert time.monotonic() - start >= 0.5


# ---- listening address, audit log -------------------------------------------

@pytest.fixture
def env(monkeypatch, vault_dir, tmp_path):
    import os
    for name in [n for n in os.environ if n.startswith("OBSIDIAN_MEMORY_")]:  # e.g. set by the Docker image
        monkeypatch.delenv(name)
    monkeypatch.setenv("OBSIDIAN_MEMORY_VAULT", str(vault_dir))
    monkeypatch.setenv("OBSIDIAN_MEMORY_PUBLIC_URL", "https://memory.example.com")
    monkeypatch.setenv("OBSIDIAN_MEMORY_TOKEN", TOKEN)
    monkeypatch.setenv("OBSIDIAN_MEMORY_STATE_DIR", str(tmp_path / "state"))
    return monkeypatch


def test_defaults_are_safe(env):
    settings = load_settings()
    assert settings.host == "127.0.0.1" and settings.mcp_allowed_ips == ANTHROPIC_RANGES


def test_non_loopback_listen_needs_opt_in(env):
    env.setenv("OBSIDIAN_MEMORY_HOST", "0.0.0.0")
    with pytest.raises(ConfigError, match="loopback"):
        load_settings()
    env.setenv("OBSIDIAN_MEMORY_ALLOW_NON_LOOPBACK_LISTEN", "true")
    assert load_settings().host == "0.0.0.0"


def test_allowed_ips_are_validated(env):
    env.setenv("OBSIDIAN_MEMORY_MCP_ALLOWED_IPS", "160.79.104.0/21,not-an-ip")
    with pytest.raises(ConfigError, match="not-an-ip"):
        load_settings()
    env.setenv("OBSIDIAN_MEMORY_MCP_ALLOWED_IPS", "*")
    assert load_settings().mcp_allowed_ips == ("*",)


def test_audit_log_never_contains_note_text(live_server, caplog):
    caplog.set_level(logging.INFO, logger="obsidian_memory_mcp.audit")
    anyio.run(_session, live_server, TOKEN)
    lines = [r.getMessage() for r in caplog.records if r.name == "obsidian_memory_mcp.audit"]
    assert any("tool=save_note" in line and '"content": "<6 chars>"' in line for line in lines)
    assert any("tool=read_note" in line and "error" in line for line in lines)  # the failed read
    assert all("Corps." not in line for line in lines)
