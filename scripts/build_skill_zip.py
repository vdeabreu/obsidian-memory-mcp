"""Build dist/obsidian-memory-skill.zip, the skill as claude.ai's skill upload expects it.

The archive is reproducible (sorted entries, fixed timestamps and permissions, forward slashes), so the
committed copy can be checked against the skill folder:

    python scripts/build_skill_zip.py          # rebuild the zip
    python scripts/build_skill_zip.py --check  # fail if the committed zip is out of date (CI)
"""

from __future__ import annotations

import io
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "plugin" / "obsidian-memory" / "skills" / "obsidian-memory"
OUTPUT = ROOT / "dist" / "obsidian-memory-skill.zip"
EPOCH = (1980, 1, 1, 0, 0, 0)


def build() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as archive:
        for path in sorted(p for p in SKILL.rglob("*") if p.is_file()):
            info = zipfile.ZipInfo(f"{SKILL.name}/{path.relative_to(SKILL).as_posix()}", EPOCH)
            info.compress_type = zipfile.ZIP_STORED  # deflate output varies with the zlib version
            info.create_system = 3  # Unix; Python records the building OS otherwise (0 on Windows)
            info.external_attr = 0o100644 << 16
            # Normalise line endings so a Windows checkout builds the same bytes.
            archive.writestr(info, path.read_bytes().replace(b"\r\n", b"\n"))
    return buffer.getvalue()


def main() -> int:
    data = build()
    if "--check" in sys.argv[1:]:
        if not OUTPUT.exists() or OUTPUT.read_bytes() != data:
            print(f"{OUTPUT.relative_to(ROOT)} is out of date: run python scripts/build_skill_zip.py", file=sys.stderr)
            return 1
        print(f"{OUTPUT.relative_to(ROOT)} is up to date")
        return 0
    OUTPUT.parent.mkdir(exist_ok=True)
    OUTPUT.write_bytes(data)
    print(f"wrote {OUTPUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
