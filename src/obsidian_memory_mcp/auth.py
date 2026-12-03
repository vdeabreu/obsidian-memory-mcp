"""Authentication: a static bearer token, and a small single-user OAuth server.

- Static token (OBSIDIAN_MEMORY_TOKEN): for Claude Code and scripts, sent as
  "Authorization: Bearer <token>".
- OAuth (enabled by OBSIDIAN_MEMORY_PASSWORD_HASH): for claude.ai, Claude Desktop and the
  mobile apps. The client registers itself (dynamic client registration), the user's browser
  opens /login, the owner types the password, and the client gets short-lived access tokens
  plus rotating refresh tokens.

Hardening:
- only hashes of tokens are stored (in STATE_DIR/oauth.json), so a copy of that file does not
  grant access, and the password itself is only known as a scrypt hash;
- only the redirect URIs in ALLOWED_REDIRECTS can be registered: claude.ai's and claude.com's
  exact callbacks, and http://localhost / http://127.0.0.1 on any port (Claude Code; a code sent
  there only reaches the machine of whoever typed the password);
- at most MAX_CLIENTS registered clients (the oldest idle ones are evicted) and MAX_PENDING
  login requests waiting for the password;
- the password page shows which client asks and where the code will go, warns against links
  sent by someone else, and cannot be framed;
- a global lockout after MAX_FAILURES wrong passwords, plus a delay after each wrong one. It is
  a single-user server, so locking everyone out is acceptable: tokens already issued keep
  working, only new logins wait.

Known limit: someone who adds *your* server URL as a connector in *their own* claude.ai account
gets a genuine claude.ai authorization link. If you open it and type your password, their account
gets access. Only type the password right after clicking "Connect" yourself.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import asyncio
import html
import json
import logging
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from .config import Settings

log = logging.getLogger("obsidian_memory_mcp.auth")

SCOPE = "memory"
ACCESS_TTL = 3600
REFRESH_TTL = 30 * 24 * 3600
CODE_TTL = 300
LOGIN_TTL = 600
MAX_FAILURES = 5          # wrong passwords allowed...
FAILURE_WINDOW = 900      # ...within this many seconds, then login is locked for the same duration
WRONG_PASSWORD_DELAY = 2  # seconds
MIN_PASSWORD_LENGTH = 20
MAX_CLIENTS = 20
MAX_PENDING = 50

# The login page needs no script and no external resource, and must not be framed.
SECURITY_HEADERS = {
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


# ---- password hashing (scrypt, standard library only) ------------------------

def hash_password(password: str, *, n: int = 2**15, r: int = 8, p: int = 1) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=128 * 1024 * 1024, dklen=32)
    b64 = lambda b: base64.urlsafe_b64encode(b).decode().rstrip("=")  # noqa: E731
    return f"scrypt${n}${r}${p}${b64(salt)}${b64(digest)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        _, n, r, p, salt, digest = encoded.split("$")
        unb64 = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))  # noqa: E731
        computed = hashlib.scrypt(password.encode(), salt=unb64(salt), n=int(n), r=int(r), p=int(p),
                                  maxmem=128 * 1024 * 1024, dklen=32)
        return hmac.compare_digest(computed, unb64(digest))
    except (ValueError, TypeError):
        return False


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def redirect_allowed(uri: str, allowed: tuple[str, ...]) -> bool:
    """A redirect URI must equal an allowed entry exactly. An entry that is just http://localhost
    or http://127.0.0.1 (no port, no path) accepts that host on any port and path, because native
    clients such as Claude Code pick a free port."""
    parsed = urlparse(uri)
    for entry in allowed:
        pre = urlparse(entry)
        if pre.scheme == "http" and pre.hostname in {"localhost", "127.0.0.1"} and not pre.port \
                and pre.path in {"", "/"}:
            if parsed.scheme == "http" and parsed.hostname == pre.hostname and not parsed.username:
                return True
        elif uri == entry:
            return True
    return False


class _Store:
    """OAuth state persisted as JSON (mode 0600) in the state directory."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.Lock()
        self.data: dict[str, dict[str, Any]] = {"clients": {}, "access": {}, "refresh": {}}
        if path.is_file():
            try:
                loaded = json.loads(path.read_text(encoding="utf-8"))
                for key in self.data:
                    self.data[key] = loaded.get(key, {})
            except (OSError, ValueError) as exc:
                log.warning("Ignoring unreadable OAuth state %s: %s", path, exc)

    def save(self) -> None:
        now = time.time()
        for kind in ("access", "refresh"):
            self.data[kind] = {k: v for k, v in self.data[kind].items()
                               if not v.get("expires_at") or v["expires_at"] > now}
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = self.path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)


class OwnerOAuthProvider:
    """OAuth authorization server for one owner, plus the static token, for MCPServer."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.store = _Store(settings.state_dir / "oauth.json")
        self.pending: dict[str, dict[str, Any]] = {}  # login request id -> client + params
        self.codes: dict[str, AuthorizationCode] = {}
        self.failures: list[float] = []

    # ---- static token ----------------------------------------------------

    def _static(self, token: str) -> AccessToken | None:
        if self.settings.token and hmac.compare_digest(token.encode(), self.settings.token.encode()):
            return AccessToken(token=token, client_id="static-token", scopes=[SCOPE], subject="owner")
        return None

    # ---- clients -----------------------------------------------------------

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        raw = self.store.data["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if not self.settings.oauth_enabled:
            raise RegistrationError("invalid_client_metadata", "OAuth login is disabled on this server.")
        uris = [str(u) for u in client_info.redirect_uris or []]
        refused = [u for u in uris if not redirect_allowed(u, self.settings.allowed_redirects)]
        if not uris or refused:
            log.warning("Refused client registration, redirect_uris=%s", uris)
            raise RegistrationError("invalid_redirect_uri", "redirect_uri not allowed by this server")
        with self.store.lock:
            self._make_room_for_client()
            self.store.data["clients"][client_info.client_id] = client_info.model_dump(mode="json",
                                                                                        exclude_none=True)
            self.store.save()
        log.info("Registered OAuth client %s (%s)", client_info.client_id, client_info.client_name or "unnamed")

    def _make_room_for_client(self) -> None:
        """Keep at most MAX_CLIENTS clients: evict the oldest ones that hold no live token."""
        clients = self.store.data["clients"]
        if len(clients) < MAX_CLIENTS:
            return
        now = time.time()
        in_use = {v["client_id"] for kind in ("access", "refresh") for v in self.store.data[kind].values()
                  if v["expires_at"] > now}
        idle = sorted((c for c in clients if c not in in_use),
                      key=lambda c: clients[c].get("client_id_issued_at") or 0)
        for client_id in idle[:len(clients) - MAX_CLIENTS + 1]:
            del clients[client_id]
        if len(clients) >= MAX_CLIENTS:
            raise RegistrationError("invalid_client_metadata", "Too many active clients: revoke one first.")

    # ---- authorization ---------------------------------------------------

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if not self.settings.oauth_enabled:
            raise AuthorizeError("access_denied", "OAuth login is disabled on this server.")
        if not redirect_allowed(str(params.redirect_uri), self.settings.allowed_redirects):
            raise AuthorizeError("invalid_request", "Redirect URI not allowed by this server.")
        now = time.time()
        self.pending = {k: v for k, v in self.pending.items() if v["expires_at"] > now}
        while len(self.pending) >= MAX_PENDING:
            self.pending.pop(next(iter(self.pending)))  # drop the oldest
        request_id = secrets.token_urlsafe(32)
        self.pending[request_id] = {"client": client, "params": params, "expires_at": now + LOGIN_TTL}
        return f"{self.settings.public_url}/login?request={request_id}"

    def _locked_out(self) -> bool:
        now = time.time()
        self.failures = [t for t in self.failures if t > now - FAILURE_WINDOW]
        return len(self.failures) >= MAX_FAILURES

    async def login_page(self, request: Request) -> Response:
        request_id = request.query_params.get("request") or ""
        if request.method == "POST":
            form = await request.form()
            request_id = str(form.get("request") or "")
        pending = self.pending.get(request_id)
        if not pending or pending["expires_at"] < time.time():
            return _page("Link expired", "<p>This sign-in link has expired. Start the connection again from "
                                         "Claude.</p>", status=400)
        client: OAuthClientInformationFull = pending["client"]
        params: AuthorizationParams = pending["params"]
        error = ""
        status = 200
        if request.method == "POST":
            client_ip = request.client.host if request.client else "?"  # resolved by uvicorn from the proxy
            if form.get("action") == "deny":
                del self.pending[request_id]
                return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), error="access_denied",
                                                               state=params.state), status_code=302)
            if self._locked_out():
                log.warning("Login locked, attempt from %s", client_ip)
                error, status = "Too many failed attempts. Try again in 15 minutes.", 429
            elif verify_password(str(form.get("password") or ""), self.settings.password_hash):
                self.failures.clear()
                del self.pending[request_id]
                code = secrets.token_urlsafe(32)
                self.codes[code] = AuthorizationCode(
                    code=code, scopes=params.scopes or [SCOPE], expires_at=time.time() + CODE_TTL,
                    client_id=client.client_id, code_challenge=params.code_challenge,
                    redirect_uri=params.redirect_uri,
                    redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                    resource=params.resource, subject="owner",
                )
                log.info("Login ok from %s, approved OAuth client %s (%s)", client_ip, client.client_id,
                         client.client_name or "unnamed")
                response = RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code,
                                                                   state=params.state), status_code=302)
                response.headers.update({"Referrer-Policy": "no-referrer", "Cache-Control": "no-store"})
                return response
            else:
                self.failures.append(time.time())
                log.warning("Wrong password from %s (%d/%d)", client_ip, len(self.failures), MAX_FAILURES)
                await asyncio.sleep(WRONG_PASSWORD_DELAY)
                error, status = "Wrong password.", 401
        name = html.escape(client.client_name or "An application")
        target = html.escape(urlparse(str(params.redirect_uri)).netloc)
        body = f"""
<p><strong>{name}</strong> wants to read and write the memory notes in your Obsidian vault.</p>
<p class="muted">After approval you will be sent back to <code>{target}</code>.</p>
<p class="warn">Only continue if you just clicked <em>Connect</em> yourself. If someone sent you this
link, close this page.</p>
{f'<p class="error">{html.escape(error)}</p>' if error else ''}
<form method="post" action="/login">
  <input type="hidden" name="request" value="{html.escape(request_id)}">
  <label>Password <input type="password" name="password" autocomplete="current-password" autofocus></label>
  <div class="row">
    <button type="submit" name="action" value="allow">Allow</button>
    <button type="submit" name="action" value="deny" class="secondary" formnovalidate>Deny</button>
  </div>
</form>"""
        return _page("Connect to your memory", body, status=status,
                     form_targets=_origins(self.settings.allowed_redirects))

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        code = self.codes.get(authorization_code)
        if not code or code.client_id != client.client_id or code.expires_at < time.time():
            return None
        return code

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code) -> OAuthToken:
        if self.codes.pop(authorization_code.code, None) is None:
            raise TokenError("invalid_grant", "Authorization code already used.")
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    def _issue(self, client_id: str, scopes: list[str], resource: str | None) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(40), secrets.token_urlsafe(40)
        now = int(time.time())
        with self.store.lock:
            self.store.data["access"][_h(access)] = {"client_id": client_id, "scopes": scopes, "resource": resource,
                                                     "expires_at": now + ACCESS_TTL, "refresh": _h(refresh)}
            self.store.data["refresh"][_h(refresh)] = {"client_id": client_id, "scopes": scopes,
                                                       "resource": resource, "expires_at": now + REFRESH_TTL}
            self.store.save()
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL, scope=" ".join(scopes), refresh_token=refresh)

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        raw = self.store.data["refresh"].get(_h(refresh_token))
        if not raw or raw["client_id"] != client.client_id or raw["expires_at"] < time.time():
            return None
        return RefreshToken(token=refresh_token, client_id=raw["client_id"], scopes=raw["scopes"],
                            expires_at=raw["expires_at"], resource=raw.get("resource"), subject="owner")

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token, scopes: list[str]):
        if scopes and not set(scopes) <= set(refresh_token.scopes):
            raise TokenError("invalid_scope", "Requested scopes exceed the original grant.")
        with self.store.lock:
            if self.store.data["refresh"].pop(_h(refresh_token.token), None) is None:
                raise TokenError("invalid_grant", "Refresh token already used or revoked.")
            self._drop_access_for(_h(refresh_token.token))
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    def _drop_access_for(self, refresh_hash: str) -> None:
        access = self.store.data["access"]
        for key in [k for k, v in access.items() if v.get("refresh") == refresh_hash]:
            del access[key]

    async def load_access_token(self, token: str) -> AccessToken | None:
        static = self._static(token)
        if static:
            return static
        raw = self.store.data["access"].get(_h(token))
        if not raw or raw["expires_at"] < time.time():
            return None
        return AccessToken(token=token, client_id=raw["client_id"], scopes=raw["scopes"],
                           expires_at=raw["expires_at"], resource=raw.get("resource"), subject="owner")

    async def revoke_token(self, token) -> None:
        with self.store.lock:
            h = _h(token.token)
            if h in self.store.data["refresh"]:
                del self.store.data["refresh"][h]
                self._drop_access_for(h)
            elif h in self.store.data["access"]:
                refresh = self.store.data["access"].pop(h).get("refresh")
                if refresh:
                    self.store.data["refresh"].pop(refresh, None)
                    self._drop_access_for(refresh)
            self.store.save()

    async def exchange_identity_assertion(self, client, params) -> OAuthToken:
        raise TokenError("unsupported_grant_type", "Not supported.")


class StaticTokenVerifier:
    """Token verifier used when OAuth is disabled: only the static token is accepted."""

    def __init__(self, token: str) -> None:
        self.token = token

    async def verify_token(self, token: str) -> AccessToken | None:
        if self.token and hmac.compare_digest(token.encode(), self.token.encode()):
            return AccessToken(token=token, client_id="static-token", scopes=[SCOPE], subject="owner")
        return None


def _page(title: str, body: str, status: int = 200, form_targets: list[str] | None = None) -> HTMLResponse:
    page = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
  body {{ font-family: system-ui, sans-serif; background: #f5f4f0; color: #222; margin: 0; padding: 2rem 1rem; }}
  main {{ max-width: 26rem; margin: 0 auto; background: #fff; border-radius: 12px; padding: 1.5rem 1.75rem;
          box-shadow: 0 1px 3px rgba(0,0,0,.08); }}
  h1 {{ font-size: 1.25rem; margin-top: 0; }}
  label {{ display: block; margin: 1rem 0; font-weight: 600; }}
  input[type=password] {{ display: block; width: 100%; box-sizing: border-box; margin-top: .4rem; padding: .6rem;
          font-size: 1rem; border: 1px solid #ccc; border-radius: 8px; }}
  .row {{ display: flex; gap: .75rem; }}
  button {{ flex: 1; padding: .65rem; font-size: 1rem; border: 0; border-radius: 8px; background: #5a3fc0;
           color: #fff; cursor: pointer; }}
  button.secondary {{ background: #e6e3dc; color: #222; }}
  .muted {{ color: #666; font-size: .9rem; }} .error {{ color: #b00020; font-weight: 600; }}
  .warn {{ font-size: .9rem; padding: .6rem .8rem; border-radius: 8px; background: #fff4d6; color: #5c4400; }}
  @media (prefers-color-scheme: dark) {{
    body {{ background: #1c1c1e; color: #eee; }} main {{ background: #2a2a2d; }}
    input[type=password] {{ background: #1c1c1e; color: #eee; border-color: #444; }}
    button.secondary {{ background: #3a3a3d; color: #eee; }} .muted {{ color: #aaa; }}
    .warn {{ background: #3a3020; color: #f3dca0; }}
  }}
</style></head>
<body><main><h1>{html.escape(title)}</h1>{body}</main></body></html>"""
    headers = {**SECURITY_HEADERS,
               "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; "
                                          "form-action 'self' " + " ".join(form_targets or [])
                                          + "; frame-ancestors 'none'"}
    return HTMLResponse(page, status_code=status, headers=headers)


def _origins(allowed: tuple[str, ...]) -> list[str]:
    """CSP form-action sources for the redirect after /login: the browser follows a redirect
    to the client (claude.ai, localhost) and form-action applies to that redirect too."""
    out = []
    for prefix in allowed:
        parsed = urlparse(prefix)
        if parsed.scheme == "http" and parsed.hostname in {"localhost", "127.0.0.1"} and not parsed.port:
            out.append(f"http://{parsed.hostname}:*")
        elif parsed.netloc:
            out.append(f"{parsed.scheme}://{parsed.netloc}")
    return out
