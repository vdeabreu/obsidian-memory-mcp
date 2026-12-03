from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from urllib.parse import parse_qs, urlparse

import anyio
import httpx2 as httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from .conftest import PASSWORD, TOKEN

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}
REDIRECT = "https://claude.ai/api/mcp/auth_callback"


def test_health_is_public(live_server):
    assert httpx.get(f"{live_server}/healthz").json()["status"] == "ok"


def test_requests_without_valid_token_are_rejected(live_server):
    for headers in ({}, {"authorization": "Bearer wrong"}, {"authorization": f"Basic {TOKEN}"}):
        response = httpx.post(f"{live_server}/mcp", json=INIT, headers={**MCP_HEADERS, **headers})
        assert response.status_code == 401
        assert "resource_metadata" in response.headers.get("www-authenticate", "")


def test_unknown_host_header_is_rejected(live_server):
    headers = {**MCP_HEADERS, "authorization": f"Bearer {TOKEN}", "host": "attacker.example"}
    assert httpx.post(f"{live_server}/mcp", json=INIT, headers=headers).status_code in (400, 403, 421)


async def _session(url: str, token: str):
    client = create_mcp_http_client(headers={"Authorization": f"Bearer {token}"})
    async with client, streamable_http_client(f"{url}/mcp", http_client=client) as streams:
        async with ClientSession(streams[0], streams[1]) as session:
            init = await session.initialize()
            assert "long-term memory" in (init.instructions or "")
            tools = {t.name for t in (await session.list_tools()).tools}
            assert tools == {"memory_overview", "search_notes", "read_note", "list_notes", "save_note",
                             "append_to_note", "archive_note"}
            saved = await session.call_tool("save_note", {"title": "Essai HTTP", "content": "Corps.",
                                                          "summary": "Essai.", "change": "création"})
            assert not saved.is_error, saved.content[0].text
            note = json.loads((await session.call_tool("read_note", {"path": "Essai HTTP"})).content[0].text)
            assert note["path"] == "Claude/Essai HTTP.md" and "Corps." in note["content"]
            overview = json.loads((await session.call_tool("memory_overview", {})).content[0].text)
            assert overview["memory_notes"][0]["title"] == "Essai HTTP"
            error = await session.call_tool("read_note", {"path": "nope.md"})
            assert error.is_error and "No such note" in error.content[0].text


def test_full_mcp_session_with_static_token(live_server):
    anyio.run(_session, live_server, TOKEN)


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    return verifier, challenge


def test_oauth_registration_refuses_foreign_redirects(live_server):
    r = httpx.post(f"{live_server}/register", json={"redirect_uris": ["https://evil.example/cb"],
                                                    "client_name": "evil"})
    assert r.status_code == 400 and r.json()["error"] == "invalid_redirect_uri"


def test_oauth_login_flow_and_refresh(live_server):
    meta = httpx.get(f"{live_server}/.well-known/oauth-protected-resource/mcp").json()
    assert meta["resource"] == f"{live_server}/mcp"
    as_meta = httpx.get(f"{live_server}/.well-known/oauth-authorization-server").json()
    assert as_meta["registration_endpoint"] == f"{live_server}/register"

    client = httpx.post(f"{live_server}/register", json={
        "redirect_uris": [REDIRECT], "client_name": "Claude", "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"]}).json()
    verifier, challenge = _pkce()
    r = httpx.get(f"{live_server}/authorize", params={
        "response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT, "state": "st4te",
        "code_challenge": challenge, "code_challenge_method": "S256", "resource": f"{live_server}/mcp"})
    assert r.status_code == 302
    login_url = r.headers["location"]
    assert login_url.startswith(f"{live_server}/login?request=")

    page = httpx.get(login_url)
    assert page.status_code == 200 and "Claude" in page.text and "claude.ai" in page.text
    request_id = re.search(r'name="request" value="([^"]+)"', page.text).group(1)

    wrong = httpx.post(f"{live_server}/login", data={"request": request_id, "password": "nope", "action": "allow"})
    assert wrong.status_code == 401 and "Wrong password" in wrong.text

    ok = httpx.post(f"{live_server}/login", data={"request": request_id, "password": PASSWORD, "action": "allow"})
    assert ok.status_code == 302
    redirect = urlparse(ok.headers["location"])
    params = parse_qs(redirect.query)
    assert redirect.netloc == "claude.ai" and params["state"] == ["st4te"]

    token = httpx.post(f"{live_server}/token", data={
        "grant_type": "authorization_code", "code": params["code"][0], "redirect_uri": REDIRECT,
        "client_id": client["client_id"], "code_verifier": verifier, "resource": f"{live_server}/mcp"}).json()
    assert token["token_type"] == "Bearer" and token["refresh_token"]

    anyio.run(_session, live_server, token["access_token"])

    # The code works only once.
    again = httpx.post(f"{live_server}/token", data={
        "grant_type": "authorization_code", "code": params["code"][0], "redirect_uri": REDIRECT,
        "client_id": client["client_id"], "code_verifier": verifier})
    assert again.status_code == 400

    # Refresh rotates both tokens; the old ones stop working.
    refreshed = httpx.post(f"{live_server}/token", data={
        "grant_type": "refresh_token", "refresh_token": token["refresh_token"],
        "client_id": client["client_id"]}).json()
    assert refreshed["access_token"] != token["access_token"]
    old = httpx.post(f"{live_server}/mcp", json=INIT,
                     headers={**MCP_HEADERS, "authorization": f"Bearer {token['access_token']}"})
    assert old.status_code == 401
    reuse = httpx.post(f"{live_server}/token", data={
        "grant_type": "refresh_token", "refresh_token": token["refresh_token"], "client_id": client["client_id"]})
    assert reuse.status_code == 400
    new = httpx.post(f"{live_server}/mcp", json=INIT,
                     headers={**MCP_HEADERS, "authorization": f"Bearer {refreshed['access_token']}"})
    assert new.status_code == 200


def test_login_lockout_after_failures(live_server):
    client = httpx.post(f"{live_server}/register", json={"redirect_uris": [REDIRECT],
                                                         "token_endpoint_auth_method": "none"}).json()
    _, challenge = _pkce()
    login_url = httpx.get(f"{live_server}/authorize", params={
        "response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256"}).headers["location"]
    request_id = parse_qs(urlparse(login_url).query)["request"][0]
    for _ in range(5):
        httpx.post(f"{live_server}/login", data={"request": request_id, "password": "bad", "action": "allow"})
    locked = httpx.post(f"{live_server}/login", data={"request": request_id, "password": PASSWORD,
                                                      "action": "allow"})
    assert locked.status_code == 429 and "Too many" in locked.text
