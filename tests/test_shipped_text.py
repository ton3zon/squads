"""What ships says what it means: no decision numbers, review items, milestones or Tokenia request
numbers, and no pointers to the private design docs or journal, in the code, the page, the skills, the
manual, the Matrix stack's files, the tests, CI or the top-level documents. Nor a real tailnet name."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REF = re.compile(r"\bD\d{1,3}\b|review 12-\d\d|\bM[0-6]\b|Tokenia's [RS]\d{1,2}\b|discussion-log|decisions\.md"
                 r"|docs/(design|journal)|\.tail[0-9a-f]{6}\.ts\.net")
TOP_FILES = ("README.md", "SECURITY.md", "CHANGELOG.md", "pyproject.toml")
SUFFIXES = {".py", ".js", ".css", ".html", ".md", ".sh", ".toml", ".yml", ".yaml", ".example"}


def shipped():
    for name in TOP_FILES:
        yield ROOT / name
    for top in ("squads_core", "tests", ".github"):
        for path in sorted((ROOT / top).rglob("*")):
            if path.is_file() and (path.suffix in SUFFIXES or path.name in ("Caddyfile",)) \
                    and not any(part.startswith(".") and part != ".github" or part == "__pycache__"
                                for part in path.relative_to(ROOT).parts):
                yield path


def test_no_internal_references_in_what_ships():
    found = []
    for path in shipped():
        if path == Path(__file__).resolve():
            continue
        for n, line in enumerate(path.read_text(errors="replace").splitlines(), 1):
            if REF.search(line):
                found.append(f"{path.relative_to(ROOT)}:{n}: {line.strip()[:100]}")
    assert not found, "internal references:\n" + "\n".join(found)
