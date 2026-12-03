from __future__ import annotations

from pathlib import Path

import pytest

from obsidian_memory_mcp.config import Settings
from obsidian_memory_mcp.vault import Vault, VaultError, split_frontmatter


def test_search_ignores_accents_and_case(vault: Vault):
    hits = vault.search("PEGASE heberge")
    assert hits[0]["path"] == "Projects/Projet Pégase.md"
    assert hits[0]["matched_terms"] == ["pegase", "heberge"]


def test_hidden_excluded_and_outside_paths_are_refused(vault: Vault):
    for path in (".obsidian/app.md", "Private/Diary.md", "../../etc/passwd", "Projects/../.obsidian/app"):
        with pytest.raises(VaultError):
            vault.read(path)
    assert all(not h["path"].startswith(("Private", ".obsidian")) for h in vault.search("nas"))


def test_bare_name_lookup_like_a_wikilink(vault: Vault):
    assert vault.read("Projet Pégase").path == "Projects/Projet Pégase.md"
    assert vault.read("[[Projet Pégase]]").path == "Projects/Projet Pégase.md"


def test_memory_read_scope(settings: Settings):
    v = Vault(Settings(**{**settings.__dict__, "read_scope": "memory"}))
    v.ensure_memory_folder()
    with pytest.raises(VaultError):
        v.read("Inbox.md")
    v.save("Corps.", "Résumé.", "création", title="Note A")
    assert [h["path"] for h in v.search("corps")] == ["Claude/Note A.md"]


def test_create_update_history_index_log(vault: Vault, vault_dir: Path):
    created = vault.save("Premier jet.", "Mon serveur.", "création", title="Home server", folder="Servers",
                         tags=["infra"])
    assert created == {"path": "Claude/Servers/Home server.md", "mode": "create", "sha256": created["sha256"]}
    meta, body = split_frontmatter((vault_dir / created["path"]).read_text(encoding="utf-8"))
    assert meta["summary"] == "Mon serveur." and meta["tags"] == ["infra"] and meta["source"] == "claude"
    assert body.strip() == "Premier jet."

    index = (vault_dir / "Claude/_Index.md").read_text(encoding="utf-8")
    assert "- [[Claude/Servers/Home server|Home server]] — Mon serveur." in index
    log = (vault_dir / "Claude/_Log.md").read_text(encoding="utf-8")
    assert "created [[Claude/Servers/Home server|Home server]]: création" in log

    with pytest.raises(VaultError, match="already exists"):
        vault.save("x", "y", "z", title="home server")  # same name, other folder, other case
    with pytest.raises(VaultError, match="changed since"):
        vault.save("x", "y", "z", path=created["path"], expected_sha256="0" * 64)
    with pytest.raises(VaultError, match="expected_sha256"):
        vault.save("x", "y", "z", path=created["path"])

    note = vault.read_for_model(created["path"])
    assert note["writable"] is True
    updated = vault.save("Deuxième jet.", "Mon serveur, v2.", "v2", path=created["path"],
                         expected_sha256=note["sha256"])
    meta, body = split_frontmatter((vault_dir / created["path"]).read_text(encoding="utf-8"))
    assert updated["mode"] == "update" and body.strip() == "Deuxième jet." and meta["tags"] == ["infra"]
    history = list((vault_dir / "Claude/.history/Servers/Home server").glob("*.md"))
    assert len(history) == 1 and "Premier jet." in history[0].read_text(encoding="utf-8")
    assert vault.overview()["recent_changes"][0].endswith("updated [[Claude/Servers/Home server|Home server]]: v2")


def test_user_frontmatter_is_kept(vault: Vault, vault_dir: Path):
    path = vault_dir / "Claude/Hand written.md"
    path.write_text("---\naliases: [HW]\ncssclass: wide\n---\nBody.\n", encoding="utf-8")
    note = vault.read_for_model("Claude/Hand written.md")
    vault.save("New body.", "Résumé.", "maj", path=note["path"], expected_sha256=note["sha256"])
    meta, _ = split_frontmatter(path.read_text(encoding="utf-8"))
    assert meta["aliases"] == ["HW"] and meta["cssclass"] == "wide" and meta["source"] == "claude"


def test_writes_outside_memory_are_refused(vault: Vault):
    note = vault.read_for_model("Inbox.md")
    assert note["writable"] is False
    with pytest.raises(VaultError, match="read-only"):
        vault.save("x", "y", "z", path="Inbox.md", expected_sha256=note["sha256"])
    with pytest.raises(VaultError, match="read-only"):
        vault.append("Inbox.md", "x", "y")
    for bad in ("../Inbox", ".hidden", "a/b", "_Index"):
        with pytest.raises(VaultError):
            vault.save("x", "y", "z", title=bad)
    for folder in ("../..", "_Archive", ".history"):
        with pytest.raises(VaultError):
            vault.save("x", "y", "z", title="T", folder=folder)
    with pytest.raises(VaultError):
        vault.save("x", "y", "z", path="Claude/_Index.md", expected_sha256="0" * 64)


def test_append_and_archive(vault: Vault, vault_dir: Path):
    vault.save("Début.", "Journal.", "création", title="Journal")
    vault.append("Claude/Journal.md", "## 2026-12-03\n\nAjout.", "entrée du jour")
    assert (vault_dir / "Claude/Journal.md").read_text(encoding="utf-8").rstrip().endswith("Ajout.")

    archived = vault.archive("Journal", "obsolète")
    assert archived["path"] == "Claude/_Archive/Journal.md"
    assert not (vault_dir / "Claude/Journal.md").exists()
    assert "Journal" not in (vault_dir / "Claude/_Index.md").read_text(encoding="utf-8")
    assert vault.overview()["memory_notes_total"] == 0
    vault.save("Nouveau.", "Journal.", "création", title="Journal")  # the name is free again


@pytest.mark.parametrize("secret", [
    "token: ghp_" + "a" * 36,
    "clé sk-ant-api03-" + "b" * 30,
    "-----BEGIN OPENSSH PRIVATE KEY-----",
    "mot de passe : hunter2hunter2",
    "AKIA" + "A" * 16,
])
def test_secrets_are_refused(vault: Vault, secret: str):
    with pytest.raises(VaultError, match="secret"):
        vault.save("Note: " + secret, "x", "y", title="Clés")


def test_long_notes_are_paged(vault: Vault):
    vault.save("x" * 1200, "Long.", "création", title="Long")
    first = vault.read_for_model("Claude/Long.md")
    assert first["truncated"] and first["next_offset"] == 500
    rest = vault.read_for_model("Claude/Long.md", offset=1000)
    assert "truncated" not in rest
