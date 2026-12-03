"""Reading the vault, and writing Claude's memory notes inside it.

Claude may read the whole vault (or only the memory folder, see READ_SCOPE), but it
only ever writes inside the memory folder. Nothing is deleted: an overwritten note is
first copied to <memory>/.history/, and archive_note moves a note to <memory>/_Archive/.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import hashlib
import os
import re
import shutil
import tempfile
import threading
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from .config import Settings

INDEX_NAME = "_Index.md"
LOG_NAME = "_Log.md"
ARCHIVE_DIR = "_Archive"
HISTORY_DIR = ".history"
ALWAYS_EXCLUDED = (".obsidian/*", ".trash/*", "*/.history/*")
MAX_LOG_ENTRIES = 1000
MAX_INDEX_ENTRIES = 300
MANAGED_KEYS = ("summary", "tags", "created", "updated", "source")

SECRET_PATTERNS = [
    ("private key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("API key", re.compile(r"\bsk-(?:ant-|proj-)?[A-Za-z0-9_-]{20,}")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{20,})")),
    ("Slack token", re.compile(r"\bxox[abprs]-[\w-]{10,}")),
    ("AWS key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("Google API key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b")),
    ("Stripe key", re.compile(r"\b[rs]k_live_[0-9A-Za-z]{20,}")),
    ("JWT", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}")),
    ("password", re.compile(r"(?i)\b(?:password|passwd|pwd|mot de passe|mdp)\s*[:=]\s*[\"']?[^\s\"'`]{6,}")),
]
BAD_NAME = re.compile(r"[\\/:*?\"<>|\[\]#^]")


class VaultError(RuntimeError):
    """An error whose message is meant for the model (it says what to do next)."""


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fold(text: str) -> str:
    """Lowercase and strip accents, for search."""
    return "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))


def split_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    """(frontmatter, body). Invalid YAML is treated as no frontmatter, never as an error."""
    if not text.startswith("---"):
        return {}, text
    match = re.match(r"^---[ \t]*\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", text, re.S)
    if not match:
        return {}, text
    try:
        meta = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError:
        return {}, text
    if not isinstance(meta, dict):
        return {}, text
    return meta, text[match.end():]


def render_frontmatter(meta: dict[str, Any]) -> str:
    if not meta:
        return ""
    dumped = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False, default_flow_style=False, width=1000)
    return f"---\n{dumped}---\n"


def check_name(name: str, what: str = "Title") -> str:
    name = " ".join(name.split())
    if not name or len(name) > 120:
        raise VaultError(f"{what} must be 1 to 120 characters.")
    if name.startswith(".") or BAD_NAME.search(name):
        raise VaultError(f'{what} cannot start with "." or contain any of \\ / : * ? " < > | [ ] # ^')
    return name


def check_no_secrets(*texts: str) -> None:
    for text in texts:
        for label, pattern in SECRET_PATTERNS:
            if pattern.search(text):
                raise VaultError(f"The note seems to contain a secret ({label}). Secrets never go in the vault: "
                                 "write where the secret is stored instead (a file path, a password manager entry), "
                                 "then save again.")


def _now() -> dt.datetime:
    return dt.datetime.now().astimezone()


@dataclass
class Note:
    path: str  # vault-relative, posix
    text: str

    @property
    def sha256(self) -> str:
        return sha256(self.text)


class Vault:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.root = settings.vault
        self.memory_rel = settings.memory_dir.replace("\\", "/")
        self.memory_root = (self.root / self.memory_rel).resolve()
        self._lock = threading.RLock()

    # ---- paths -------------------------------------------------------------

    def rel(self, path: Path) -> str:
        return path.resolve().relative_to(self.root).as_posix()

    def _excluded(self, rel: str) -> bool:
        patterns = ALWAYS_EXCLUDED + self.settings.exclude
        return any(fnmatch.fnmatch(rel, p) or fnmatch.fnmatch(rel, p.rstrip("/") + "/*") for p in patterns)

    def is_memory(self, path: Path) -> bool:
        return path.resolve().is_relative_to(self.memory_root)

    def _readable(self, path: Path) -> bool:
        resolved = path.resolve()
        if not resolved.is_relative_to(self.root):
            return False
        rel = resolved.relative_to(self.root)
        if any(part.startswith(".") for part in rel.parts):
            return False
        if self._excluded(rel.as_posix()):
            return False
        if self.settings.read_scope == "memory" and not resolved.is_relative_to(self.memory_root):
            return False
        return True

    @staticmethod
    def clean(rel: str) -> str:
        """Normalise a path given by the model: slashes, and [[Wikilink|alias]] syntax."""
        rel = rel.strip().replace("\\", "/").lstrip("/")
        if rel.startswith("[[") and rel.endswith("]]"):
            rel = rel[2:-2].split("|")[0].split("#")[0].strip()
        return rel

    def resolve(self, rel: str) -> Path:
        """Resolve a vault-relative note path that Claude is allowed to read."""
        rel = self.clean(rel)
        if not rel:
            raise VaultError("Empty path.")
        if not rel.endswith(".md"):
            rel += ".md"
        path = (self.root / rel).resolve()
        if not path.is_relative_to(self.root):
            raise VaultError("Path is outside the vault.")
        if not self._readable(path):
            raise VaultError(f"{rel} is not accessible (hidden, excluded, or outside the readable scope).")
        return path

    def _find_by_name(self, name: str) -> Path | None:
        """Obsidian-style lookup of a bare note name, like a [[wikilink]]."""
        stem = Path(name.replace("\\", "/")).name.removesuffix(".md")
        matches = [p for p in self.iter_notes() if p.stem.lower() == stem.lower()]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            listed = ", ".join(self.rel(p) for p in matches[:10])
            raise VaultError(f"Several notes are named '{stem}': {listed}. Pass the full path.")
        return None

    def iter_notes(self, folder: str = "") -> list[Path]:
        base = (self.root / folder.strip("/")).resolve() if folder.strip("/") else self.root
        if not base.is_relative_to(self.root) or not base.is_dir():
            raise VaultError(f"No such folder: {folder or '/'}")
        if self.settings.read_scope == "memory" and not (
            base.is_relative_to(self.memory_root) or self.memory_root.is_relative_to(base)
        ):
            raise VaultError(f"Only the memory folder '{self.memory_rel}' is readable.")
        notes = []
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
            for name in sorted(filenames):
                if name.endswith(".md"):
                    path = Path(dirpath) / name
                    if self._readable(path):
                        notes.append(path)
        return notes

    # ---- reads -------------------------------------------------------------

    def read(self, rel: str) -> Note:
        rel = self.clean(rel)
        try:
            path = self.resolve(rel)
        except VaultError:
            path = None
        if path is None or not path.is_file():
            found = self._find_by_name(rel) if "/" not in rel.strip("/") else None
            if found is None:
                raise VaultError(f"No such note: {rel}. Use search_notes or list_notes to find it.")
            path = found
        return Note(self.rel(path), path.read_text(encoding="utf-8"))

    def read_for_model(self, rel: str, offset: int = 0) -> dict[str, Any]:
        note = self.read(rel)
        limit = self.settings.max_read_chars
        result: dict[str, Any] = {
            "path": note.path,
            "sha256": note.sha256,
            "writable": self.is_memory(self.root / note.path),
            "content": note.text[offset:offset + limit],
        }
        if offset + limit < len(note.text):
            result["truncated"] = True
            result["next_offset"] = offset + limit
        return result

    def _note_info(self, path: Path) -> dict[str, Any]:
        meta, _ = split_frontmatter(path.read_text(encoding="utf-8"))
        updated = meta.get("updated") or dt.datetime.fromtimestamp(path.stat().st_mtime).date().isoformat()
        info: dict[str, Any] = {"path": self.rel(path), "title": path.stem, "updated": str(updated)}
        if meta.get("summary"):
            info["summary"] = str(meta["summary"])
        if meta.get("tags"):
            info["tags"] = meta["tags"]
        return info

    def list_notes(self, folder: str = "", limit: int = 500) -> dict[str, Any]:
        notes = self.iter_notes(folder)
        return {"notes": [self._note_info(p) for p in notes[:limit]], "total": len(notes),
                "truncated": len(notes) > limit}

    def search(self, query: str, limit: int = 10, memory_only: bool = False) -> list[dict[str, Any]]:
        terms = [t for t in fold(query).split() if len(t) > 1]
        if not terms:
            raise VaultError("Empty query: give one or more words.")
        hits = []
        notes = self.memory_notes() if memory_only else self.iter_notes()
        for path in notes:
            text = path.read_text(encoding="utf-8", errors="replace")
            rel = self.rel(path)
            haystack, fname = fold(text), fold(rel)
            found = [t for t in terms if t in haystack or t in fname]
            if not found:
                continue
            score = len(found) * 100 + sum(20 for t in found if t in fname) + sum(min(haystack.count(t), 20)
                                                                               for t in found)
            if self.is_memory(path):
                score += 5
            _, body = split_frontmatter(text)
            snippets = [line.strip()[:300] for line in body.splitlines()
                        if line.strip() and any(t in fold(line) for t in terms)][:4]
            hits.append({"path": rel, "title": path.stem, "score": score, "matched_terms": found,
                         "memory": self.is_memory(path), "snippets": snippets})
        hits.sort(key=lambda h: -h["score"])
        return hits[:limit]

    def memory_notes(self) -> list[Path]:
        if not self.memory_root.is_dir():
            return []
        out = []
        for path in self.iter_notes(self.memory_rel):
            rel = path.relative_to(self.memory_root)
            if rel.parts[0] == ARCHIVE_DIR or rel.as_posix() in {INDEX_NAME, LOG_NAME}:
                continue
            out.append(path)
        return out

    def overview(self) -> dict[str, Any]:
        notes = sorted((self._note_info(p) for p in self.memory_notes()), key=lambda n: n["updated"], reverse=True)
        result: dict[str, Any] = {
            "memory_folder": self.memory_rel,
            "read_scope": self.settings.read_scope,
            "memory_notes": notes[:MAX_INDEX_ENTRIES],
            "memory_notes_total": len(notes),
            "recent_changes": self._recent_log(20),
        }
        if self.settings.read_scope == "vault":
            result["vault_folders"] = sorted(
                p.name for p in self.root.iterdir()
                if p.is_dir() and not p.name.startswith(".") and self._readable(p / "x.md")
            )
        return result

    def _recent_log(self, n: int) -> list[str]:
        log = self.memory_root / LOG_NAME
        if not log.is_file():
            return []
        return [line[2:] for line in log.read_text(encoding="utf-8").splitlines() if line.startswith("- ")][:n]

    # ---- writes ------------------------------------------------------------

    def _memory_target(self, rel: str) -> Path:
        """An existing memory note Claude may change."""
        note = self.read(rel)
        path = (self.root / note.path).resolve()
        if not self.is_memory(path):
            raise VaultError(f"{note.path} is outside the memory folder '{self.memory_rel}/': it is read-only. "
                             "Save what you learned in a memory note instead.")
        inner = path.relative_to(self.memory_root)
        if inner.parts[0] == ARCHIVE_DIR or inner.as_posix() in {INDEX_NAME, LOG_NAME}:
            raise VaultError(f"{note.path} is maintained by the server or archived; it cannot be changed.")
        return path

    def _check_folder(self, folder: str | None) -> Path:
        base = self.memory_root
        if not folder or not folder.strip("/ "):
            return base
        for part in folder.replace("\\", "/").strip("/").split("/"):
            check_name(part, "Folder name")
            if part in {ARCHIVE_DIR, HISTORY_DIR}:
                raise VaultError(f"'{part}' is reserved.")
            base = base / part
        return base

    def _atomic_write(self, path: Path, text: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".omm-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
                f.write(text)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def _snapshot(self, path: Path) -> None:
        """Keep the current version of a note before it is overwritten or moved."""
        stamp = _now().strftime("%Y%m%d-%H%M%S-%f")
        dest = self.memory_root / HISTORY_DIR / path.relative_to(self.memory_root).with_suffix("") / f"{stamp}.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)

    def _check_content(self, *texts: str) -> None:
        check_no_secrets(*texts)
        if sum(len(t) for t in texts) > self.settings.max_note_chars:
            raise VaultError(f"The note is too long (limit {self.settings.max_note_chars} characters): split it.")

    def save(
        self,
        content: str,
        summary: str,
        change: str,
        title: str | None = None,
        folder: str | None = None,
        tags: list[str] | None = None,
        path: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        summary, change = " ".join(summary.split()), " ".join(change.split())
        if not summary or not change:
            raise VaultError("summary and change must not be empty.")
        content = content.strip()
        if content.startswith("---"):
            raise VaultError("Give the body only, without frontmatter: the server writes it.")
        tags = [re.sub(r"\s+", "-", t.strip().lstrip("#")) for t in (tags or []) if t.strip()] if tags is not None \
            else None
        self._check_content(title or "", content, summary, change, " ".join(tags or []))
        now = _now()

        with self._lock:
            if path:
                target = self._memory_target(path)
                existing = target.read_text(encoding="utf-8")
                if not expected_sha256:
                    raise VaultError("Updating needs expected_sha256: read the note with read_note, merge your "
                                     "changes into its content, then save with path and expected_sha256.")
                if expected_sha256 != sha256(existing):
                    raise VaultError(f"{self.rel(target)} changed since you read it. Read it again and merge.")
                if title and check_name(title) != target.stem:
                    raise VaultError("Renaming is not supported: omit title when updating, or create a new note "
                                     "and archive the old one.")
            else:
                if not title:
                    raise VaultError("title is required to create a note (omit it only when updating with path).")
                title = check_name(title)
                if title.lower() in {INDEX_NAME[:-3].lower(), LOG_NAME[:-3].lower()}:
                    raise VaultError(f"'{title}' is reserved.")
                target = (self._check_folder(folder) / f"{title}.md").resolve()
                if not self.is_memory(target):
                    raise VaultError("Path is outside the memory folder.")
                clash = self._find_any(target.stem)
                if target.exists() or clash is not None:
                    where = self.rel(target) if target.exists() else self.rel(clash)  # type: ignore[arg-type]
                    raise VaultError(f"A memory note named '{target.stem}' already exists at {where}. "
                                     "Read it and update it instead of creating a duplicate.")
                existing = None

            old_meta, _ = split_frontmatter(existing) if existing is not None else ({}, "")
            meta = {k: v for k, v in old_meta.items() if k not in MANAGED_KEYS}
            meta["summary"] = summary
            meta["tags"] = tags if tags is not None else (old_meta.get("tags") or [])
            meta["created"] = str(old_meta.get("created") or now.date().isoformat())
            meta["updated"] = now.date().isoformat()
            meta["source"] = old_meta.get("source") or "claude"
            if not meta["tags"]:
                del meta["tags"]
            text = render_frontmatter(meta) + "\n" + content + "\n"

            if existing is not None:
                self._snapshot(target)
            self._atomic_write(target, text)
            mode = "update" if existing is not None else "create"
            self._after_write(f"{'updated' if existing is not None else 'created'} {self._link(target)}: {change}")
            return {"path": self.rel(target), "mode": mode, "sha256": sha256(text)}

    def _find_any(self, stem: str) -> Path | None:
        for p in self.memory_notes():
            if p.stem.lower() == stem.lower():
                return p
        return None

    def append(self, path: str, text: str, change: str) -> dict[str, Any]:
        text, change = text.strip(), " ".join(change.split())
        if not text or not change:
            raise VaultError("text and change must not be empty.")
        self._check_content(text, change)
        with self._lock:
            target = self._memory_target(path)
            existing = target.read_text(encoding="utf-8")
            self._check_content(existing, text)
            meta, body = split_frontmatter(existing)
            if meta:
                meta["updated"] = _now().date().isoformat()
                new = render_frontmatter(meta) + body.rstrip("\n") + "\n\n" + text + "\n"
            else:
                new = existing.rstrip("\n") + "\n\n" + text + "\n"
            self._atomic_write(target, new)
            self._after_write(f"appended to {self._link(target)}: {change}")
            return {"path": self.rel(target), "mode": "append", "sha256": sha256(new)}

    def archive(self, path: str, reason: str) -> dict[str, Any]:
        reason = " ".join(reason.split())
        if not reason:
            raise VaultError("reason must not be empty.")
        with self._lock:
            target = self._memory_target(path)
            dest = self.memory_root / ARCHIVE_DIR / target.relative_to(self.memory_root)
            if dest.exists():
                dest = dest.with_name(f"{dest.stem} ({_now().strftime('%Y-%m-%d %H%M%S')}).md")
            self._snapshot(target)
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(target, dest)
            self._after_write(f"archived {self._link(dest)}: {reason}")
            return {"path": self.rel(dest), "mode": "archive"}

    def _link(self, path: Path) -> str:
        return f"[[{self.rel(path).removesuffix('.md')}|{path.stem}]]"

    def _after_write(self, log_line: str) -> None:
        self._write_log(log_line)
        self._write_index()

    def _write_log(self, line: str) -> None:
        log = self.memory_root / LOG_NAME
        header = "# Memory log\n\nChanges Claude made to its memory, newest first.\n"
        entries = []
        if log.is_file():
            entries = [ln for ln in log.read_text(encoding="utf-8").splitlines() if ln.startswith("- ")]
        entries.insert(0, f"- {_now().strftime('%Y-%m-%d %H:%M')} · {line}")
        self._atomic_write(log, header + "\n" + "\n".join(entries[:MAX_LOG_ENTRIES]) + "\n")

    def _write_index(self) -> None:
        groups: dict[str, list[dict[str, Any]]] = {}
        for path in self.memory_notes():
            inner = path.relative_to(self.memory_root)
            group = inner.parts[0] if len(inner.parts) > 1 else ""
            groups.setdefault(group, []).append(self._note_info(path))
        lines = ["# Memory index", "", "Maintained by obsidian-memory-mcp: every memory note, by folder.", ""]
        for group in sorted(groups, key=lambda g: (g != "", g.lower())):
            lines += [f"## {group or 'General'}", ""]
            for info in sorted(groups[group], key=lambda i: i["title"].lower()):
                summary = f" — {info['summary']}" if info.get("summary") else ""
                lines.append(f"- [[{info['path'].removesuffix('.md')}|{info['title']}]]{summary} ({info['updated']})")
            lines.append("")
        self._atomic_write(self.memory_root / INDEX_NAME, "\n".join(lines))

    def ensure_memory_folder(self) -> None:
        with self._lock:
            self.memory_root.mkdir(parents=True, exist_ok=True)
            if not (self.memory_root / INDEX_NAME).exists():
                self._write_index()
