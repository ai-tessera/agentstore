"""Documentation link/mirror gate for the bilingual docs tree."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DOCS = ROOT / "docs"
LINK_RE = re.compile(r"\[[^\]]*\]\(([^)]+)\)")
SKIP_PREFIXES = ("http://", "https://", "mailto:", "#")


def _markdown_files() -> list[Path]:
    files = [ROOT / "README.md", ROOT / "README_zh.md", DOCS / "README.md"]
    files.extend(sorted((DOCS / "en").rglob("*.md")))
    files.extend(sorted((DOCS / "zh").rglob("*.md")))
    return files


def test_relative_links_resolve():
    broken: list[str] = []
    for path in _markdown_files():
        for raw in LINK_RE.findall(path.read_text(encoding="utf-8")):
            target = raw.strip().split()[0]
            if target.startswith(SKIP_PREFIXES):
                continue
            target = target.split("#", 1)[0].split("?", 1)[0]
            if not target:
                continue
            resolved = (path.parent / target).resolve()
            if not resolved.exists():
                broken.append(f"{path.relative_to(ROOT)} -> {raw}")
    assert not broken, "broken documentation links:\n" + "\n".join(broken)


def test_en_zh_docs_mirror():
    en = {p.relative_to(DOCS / "en") for p in (DOCS / "en").rglob("*.md")}
    zh = {p.relative_to(DOCS / "zh") for p in (DOCS / "zh").rglob("*.md")}
    assert en == zh, f"docs/en and docs/zh differ: en-only={en - zh}, zh-only={zh - en}"
