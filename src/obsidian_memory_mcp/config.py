"""Configuration, read from environment variables (and an optional .env file).

Every secret accepts either NAME or NAME_FILE (a path to a file holding the value),
so it can come from systemd credentials or Docker secrets instead of the environment.
"""

from __future__ import annotations

import ipaddress
import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

PREFIX = "OBSIDIAN_MEMORY_"
MIN_TOKEN_LENGTH = 32
DEFAULT_REDIRECTS = (
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
    "http://localhost",
    "http://127.0.0.1",
)
# Anthropic's outbound IP ranges: claude.ai, the desktop and mobile apps reach MCP servers from
# there. Keep in sync with "Outbound IP addresses" on
# https://platform.claude.com/docs/en/api/ip-addresses (checked 2026-11).
ANTHROPIC_RANGES = ("160.79.104.0/21", "153.61.208.0/20")


class ConfigError(RuntimeError):
    """Missing or invalid configuration."""


def load_env_file(path: str | os.PathLike[str]) -> None:
    """Load KEY=VALUE lines into os.environ, without overriding variables already set."""
    for raw in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip().removeprefix("export ").strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def _get(name: str, default: str = "") -> str:
    return os.environ.get(PREFIX + name, default).strip()


def _secret(name: str) -> str:
    direct = os.environ.get(PREFIX + name)
    file_path = os.environ.get(PREFIX + name + "_FILE")
    if direct and file_path:
        raise ConfigError(f"Set {PREFIX}{name} or {PREFIX}{name}_FILE, not both.")
    if file_path:
        try:
            return Path(file_path).expanduser().read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise ConfigError(f"Cannot read {PREFIX}{name}_FILE ({file_path}): {exc}") from exc
    return (direct or "").strip()


def _list(name: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
    raw = os.environ.get(PREFIX + name)
    if raw is None:
        return default
    return tuple(item.strip() for item in raw.split(",") if item.strip())


def _bool(name: str) -> bool:
    return _get(name).lower() in {"1", "true", "yes", "on"}


def _networks(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    """Comma-separated IPs or CIDR ranges; "*" means any address."""
    items = _list(name, default)
    if items == ("*",):
        return items
    for item in items:
        try:
            ipaddress.ip_network(item, strict=False)
        except ValueError as exc:
            raise ConfigError(f"{PREFIX}{name}: '{item}' is not an IP address or a CIDR range.") from exc
    return items


def _is_loopback(host: str) -> bool:
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _int(name: str, default: int) -> int:
    raw = _get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{PREFIX}{name} must be an integer.") from exc


def _default_state_dir() -> Path:
    base = os.environ.get("STATE_DIRECTORY") or os.environ.get("XDG_STATE_HOME") or "~/.local/state"
    base_path = Path(base).expanduser()
    # systemd's StateDirectory= is already specific to the service.
    return base_path if os.environ.get("STATE_DIRECTORY") else base_path / "obsidian-memory-mcp"


@dataclass(frozen=True)
class Settings:
    vault: Path
    memory_dir: str = "Claude"
    read_scope: str = "vault"  # "vault": Claude reads the whole vault; "memory": only memory_dir
    exclude: tuple[str, ...] = ()
    public_url: str = ""
    host: str = "127.0.0.1"
    port: int = 8765
    token: str = ""
    password_hash: str = ""
    state_dir: Path = field(default_factory=_default_state_dir)
    allowed_redirects: tuple[str, ...] = DEFAULT_REDIRECTS
    mcp_allowed_ips: tuple[str, ...] = ("*",)
    trusted_proxies: str = "127.0.0.1"
    log_level: str = "INFO"
    max_read_chars: int = 60_000
    max_note_chars: int = 200_000

    @property
    def oauth_enabled(self) -> bool:
        return bool(self.password_hash)

    @property
    def public_host(self) -> str:
        return urlparse(self.public_url).netloc if self.public_url else ""

    @property
    def memory_root(self) -> Path:
        return self.vault / self.memory_dir


def load_settings(*, http: bool = True) -> Settings:
    """Read and check the configuration. With http=False (stdio), auth settings are optional."""
    vault_raw = _get("VAULT")
    if not vault_raw:
        raise ConfigError(f"{PREFIX}VAULT is required: the path of the Obsidian vault.")
    vault = Path(vault_raw).expanduser().resolve()
    if not vault.is_dir():
        raise ConfigError(f"{PREFIX}VAULT={vault} is not a directory.")

    memory_dir = _get("DIR", "Claude").strip("/\\")
    if not memory_dir or memory_dir.startswith(".") or ".." in Path(memory_dir).parts:
        raise ConfigError(f"{PREFIX}DIR must be a plain folder name inside the vault, such as 'Claude'.")

    read_scope = _get("READ_SCOPE", "vault").lower()
    if read_scope not in {"vault", "memory"}:
        raise ConfigError(f"{PREFIX}READ_SCOPE must be 'vault' or 'memory'.")

    public_url = _get("PUBLIC_URL").rstrip("/")
    token = _secret("TOKEN")
    password_hash = _secret("PASSWORD_HASH")

    if http:
        if not public_url:
            raise ConfigError(f"{PREFIX}PUBLIC_URL is required in HTTP mode, e.g. https://memory.example.com")
        parsed = urlparse(public_url)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc or parsed.path not in {"", "/"}:
            raise ConfigError(f"{PREFIX}PUBLIC_URL must be a bare origin such as https://memory.example.com")
        if parsed.scheme == "http" and parsed.hostname not in {"localhost", "127.0.0.1"}:
            raise ConfigError(f"{PREFIX}PUBLIC_URL must use https (http is only allowed for localhost).")
        if not token and not password_hash:
            raise ConfigError(f"Set {PREFIX}TOKEN and/or {PREFIX}PASSWORD_HASH: the server never runs without auth.")
        if token and len(token) < MIN_TOKEN_LENGTH:
            raise ConfigError(f"{PREFIX}TOKEN must be at least {MIN_TOKEN_LENGTH} characters "
                              "(generate one with: obsidian-memory-mcp gen-token).")
        if password_hash and not password_hash.startswith("scrypt$"):
            raise ConfigError(f"{PREFIX}PASSWORD_HASH must come from: obsidian-memory-mcp hash-password")

    host = _get("HOST", "127.0.0.1")
    if http and not _is_loopback(host) and not _bool("ALLOW_NON_LOOPBACK_LISTEN"):
        raise ConfigError(f"{PREFIX}HOST={host} is not a loopback address. The server speaks plain HTTP: keep it on "
                          f"127.0.0.1 behind an HTTPS reverse proxy, or set {PREFIX}ALLOW_NON_LOOPBACK_LISTEN=true "
                          "if a private network (such as a Docker network) isolates it.")

    state_raw = _get("STATE_DIR")
    state_dir = Path(state_raw).expanduser().resolve() if state_raw else _default_state_dir()
    if state_dir == vault or state_dir.is_relative_to(vault):
        raise ConfigError(f"{PREFIX}STATE_DIR must be outside the vault: it holds login tokens.")

    return Settings(
        vault=vault,
        memory_dir=memory_dir,
        read_scope=read_scope,
        exclude=_list("EXCLUDE"),
        public_url=public_url,
        host=host,
        port=_int("PORT", 8765),
        token=token,
        password_hash=password_hash,
        state_dir=state_dir,
        allowed_redirects=_list("ALLOWED_REDIRECTS", DEFAULT_REDIRECTS),
        mcp_allowed_ips=_networks("MCP_ALLOWED_IPS", ANTHROPIC_RANGES),
        trusted_proxies=_get("TRUSTED_PROXIES", "127.0.0.1"),
        log_level=_get("LOG_LEVEL", "INFO").upper(),
        max_read_chars=_int("MAX_READ_CHARS", 60_000),
        max_note_chars=_int("MAX_NOTE_CHARS", 200_000),
    )
