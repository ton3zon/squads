"""The manual as a static website: `python -m squads_core.site OUT_DIR`.

It's what a running Squads serves at /help, built from the same chapters, template and code (the
commands, the bots' tools and the settings are filled in from the code), for a default install with
no machine behind it. Links between chapters are made relative, so the site works from any address
(GitHub Pages builds it: .github/workflows/pages.yml)."""

from __future__ import annotations

import asyncio
import re
import shutil
import sys
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .commands import COMMANDS_HELP
from .manual import Manual
from .page import HERE, PARTS

REPO = "https://github.com/ton3zon/squads"
HELP_LINK = re.compile(r'href="/help/([\w-]*)(#[^"]*)?"')


def relative(html: str, depth: int) -> str:
    """/help/<slug>#x → ../<slug>/#x from a page `depth` folders below the site's top."""
    up = "../" * depth

    def link(m: re.Match) -> str:
        slug, anchor = m[1], m[2] or ""
        return f'href="{(up + (slug + "/" if slug else "")) or "./"}{anchor}"'
    html = HELP_LINK.sub(link, html)
    html = html.replace('href="/squads/static/app.css"', f'href="{up}app.css"')
    return html.replace('href="/squads/"', f'href="{REPO}"')


async def build(out: Path) -> list[Path]:
    chapters = await Manual(commands=COMMANDS_HELP).chapters()
    env = Environment(loader=FileSystemLoader(HERE / "templates"),
                      autoescape=select_autoescape(default=True, default_for_string=True))
    template = env.get_template("help.html")
    parts = [(name, [c for c in chapters if low <= c.number <= high]) for name, low, high in PARTS]
    parts = [p for p in parts if p[1]]
    if out.exists() and any(out.iterdir()):
        if not (out / "app.css").exists() or not (out / "all" / "index.html").exists():
            raise SystemExit(f"{out} isn't empty and isn't an earlier build of the manual: not touching it")
        shutil.rmtree(out)
    written = []

    def write(folder: Path, depth: int, html: str) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "index.html").write_text(relative(html, depth).replace(">Squads page</a>", ">Source code</a>"))
        written.append(folder / "index.html")

    for i, chapter in enumerate(chapters):
        pager = (chapters[i - 1] if i else None, chapters[i + 1] if i + 1 < len(chapters) else None)
        html = template.render(title=chapter.title, parts=parts, current=chapter, shown=[chapter], pager=pager)
        write(out / chapter.slug, 1, html)
        if i == 0:
            write(out, 0, html)
    write(out / "all", 1, template.render(title="Everything", parts=parts, current=None, shown=chapters, pager=None))
    shutil.copy(HERE / "app.css", out / "app.css")
    return written


def main() -> int:
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "site")
    written = asyncio.run(build(out))
    print(f"Wrote the manual's {len(written)} pages into {out}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
