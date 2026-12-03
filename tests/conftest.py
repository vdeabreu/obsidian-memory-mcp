from __future__ import annotations

import socket
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import uvicorn

from obsidian_memory_mcp import auth
from obsidian_memory_mcp.auth import hash_password
from obsidian_memory_mcp.config import Settings
from obsidian_memory_mcp.server import build_app
from obsidian_memory_mcp.vault import Vault

TOKEN = "t" * 48
PASSWORD = "correct horse battery staple"
PASSWORD_HASH = hash_password(PASSWORD, n=2**10)  # cheap parameters for tests


@pytest.fixture
def vault_dir(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / "Projects").mkdir(parents=True)
    (root / "Private").mkdir()
    (root / ".obsidian").mkdir()
    (root / "Projects" / "Projet Pégase.md").write_text(
        "---\ntags: [web]\n---\n# Projet Pégase\n\nHébergé sur le serveur nas.\n", encoding="utf-8")
    (root / "Private" / "Diary.md").write_text("Secret diary about nas.\n", encoding="utf-8")
    (root / ".obsidian" / "app.md").write_text("config nas\n", encoding="utf-8")
    (root / "Inbox.md").write_text("Idées en vrac.\n", encoding="utf-8")
    return root


@pytest.fixture
def settings(vault_dir: Path, tmp_path: Path) -> Settings:
    return Settings(vault=vault_dir.resolve(), memory_dir="Claude", exclude=("Private/*",),
                    public_url="http://localhost", token=TOKEN, password_hash=PASSWORD_HASH,
                    state_dir=tmp_path / "state", max_read_chars=500)


@pytest.fixture
def vault(settings: Settings) -> Vault:
    v = Vault(settings)
    v.ensure_memory_folder()
    return v


@pytest.fixture(autouse=True)
def no_login_delay(monkeypatch):
    monkeypatch.setattr(auth, "WRONG_PASSWORD_DELAY", 0)


@contextmanager
def run_server(settings: Settings, vault: Vault, **overrides):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    # The issuer must match the address the test client uses.
    settings = Settings(**{**settings.__dict__, "public_url": f"http://127.0.0.1:{port}", **overrides})
    # Like production: uvicorn trusts X-Forwarded-For from 127.0.0.1 (the reverse proxy).
    server = uvicorn.Server(uvicorn.Config(build_app(settings, vault), host="127.0.0.1", port=port,
                                           log_level="warning", proxy_headers=True,
                                           forwarded_allow_ips="127.0.0.1"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


@pytest.fixture
def live_server(settings: Settings, vault: Vault):
    with run_server(settings, vault) as url:
        yield url
