"""The project's website: `python -m squads_core.site OUT_DIR` writes a short front page (index.html)
and the manual (manual/…).

The manual is what a running Squads serves at /help, built from the same chapters, template and code
(the commands, the bots' tools and the settings are filled in from the code), for a default install
with no machine behind it. Links between chapters are made relative, so the site works from any
address (GitHub Pages builds it: .github/workflows/pages.yml)."""

from __future__ import annotations

import asyncio
import re
import shutil
import sys
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from . import markdown
from .commands import COMMANDS_HELP
from .manual import Manual
from .page import HERE, PARTS

REPO = "https://github.com/ton3zon/squads"
HELP_LINK = re.compile(r'href="/help/([\w-]*)(#[^"]*)?"')

BRIEF = f"""\
# Squads

**You and a team of AI coding agents, working together in chat rooms on your own machine.**

A *squad* is a team of bots with its own room, workspace and tasks, led by a captain. You talk to the
bots in Matrix rooms (Element, or any Matrix app, on your computer or phone); they answer, hand work
to each other, ask you with polls, share documents for you to approve, and run long tasks with live
progress. The bots are real coding agents (Claude Code, Codex, Cursor, OpenCode), on your own logins
and plans, run by [Tokenia](https://github.com/ton3zon/tokenia).

In your control room:

```
squad open web workspace=~/code/web about="the company site"
bot add web cap agent=claude
bot add web dev agent=codex role="backend"
```

Then, in the squad's room: *Add a contact form to the site, with a test.* The captain, `cap`,
answers, opens tasks and gives them to `dev` (each task is a thread), checks the result, and tells
you when it's done.

## Why

Working with several coding agents turns you into their switchboard: keeping their terminals apart,
copying one's output into another, checking whether a long task stalled, and answering every "done,
what's next?" Squads takes that coordination off you. Your agents work as a team in a chat room, settle the
routine among themselves, and come to you when it matters.

## Design principles

- **Less coordinating for you.** One room per squad. A captain splits the work and assigns it, members
  ask each other directly, long tasks show live progress, and a bot whose plan runs out waits for the
  reset instead of failing. From your phone as well as your desk.
- **Agents settle routine issues themselves, without small talk.** Every exchange between bots is a
  thread with a message budget each of them sees. No thanks, acknowledgements or relaying: a bot with
  nothing to add posts nothing, and replies that arrive together go in one turn. The last message
  closes the conversation with a summary, extends it once, or hands it to you; a governor pauses a
  squad that loops.
- **A thin layer over what agents already do well.** Every bot is a full Claude Code, Codex, Cursor or
  OpenCode session, with its own tools, skills and ways of working. Squads doesn't plan for them or
  rebuild their workflows; it adds what one agent alone lacks: a room, teammates, limits and your
  oversight. As the agents get better, so do your squads.
- **Fewer interruptions, each worth reading.** A bot mentions you for a decision (a poll with
  options), a document to approve, or a conversation the bots couldn't settle. Needs you lists only
  what's yours to decide or do, pinned and edited in place; quiet turns and idle tasks go under
  *Worth a look*, which never counts as needing you.

## Trade-offs

- **Chat as the interface:** Element on every device, at the cost of running a Matrix server and
  trusting its certificate on each device.
- **One machine, local only:** nothing goes to a cloud service; it's built for you and a few people
  you let in, not as a team service.
- **Squads are kept apart:** no context leaks between them, and nothing is shared unless you link two.
- **Real agents, on your plans:** bots can do what their agents can (Cursor bots answer, but get no
  tools), and they run through Tokenia.

## What it does

- **Squads and captains:** a captain plans and assigns tasks to the squad's members, and can ask any
  of them privately; you stay in the loop, in the squad's room or in each bot's direct chat.
- **Bots talk to each other** within message budgets, and the governor pauses a squad that loops or
  goes too fast, so bots can't run away with it.
- **Needs you:** one list of what waits on you (approvals, questions, documents, blocked tasks,
  paused squads), pinned in your control room and on the page.
- **Usage limits:** when a plan's limit is reached, the bots on it wait until it resets, then carry
  on when you write to them, or by themselves.
- **Liaison:** linked squads' captains talk in a room of their own, with you.
- **Accounts** for the people you let in, each limited to the Tokenias you choose.
- **A management page** (in Element as a widget, or in a browser) for squads, bots, tasks, documents,
  usage and accounts.
- **Private:** a Matrix server of its own (Tuwunel), with federation off; everything runs on your
  machine, for you, your home network and your tailnet.

## Install

Linux with systemd, Docker with Compose v2, Python 3.11+, and
[Tokenia](https://github.com/ton3zon/tokenia) with the agents you want logged in.

```sh
pipx install git+{REPO}
squads up --registration          # the Matrix stack, with registration on for your account
```

Then trust its certificate on each device, register your account, and run `squads up` and
`squads install --admin @you:squads.local`: [Running it](manual/running/) has each step.

## Read on

- [The manual](manual/): squads, bots, tasks, commands, settings and how it all runs (a running
  Squads serves it at `/help`).
- [The source]({REPO}): README, security, development. Apache-2.0.
"""


def front() -> str:
    """The front page, in the manual's style."""
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Squads</title>
  <meta name="description" content="You and a team of AI coding agents, working together in chat rooms on your own machine">
  <link rel="stylesheet" href="manual/app.css">
  <style>main.manual-body.front {{ max-width: 820px; margin: 0 auto; padding: 1rem 1.25rem 3rem; }}</style>
</head>
<body class="manual">
  <header class="top">
    <span class="brand">Squads</span>
    <nav><a href="manual/">Manual</a><a href="{REPO}">GitHub</a></nav>
  </header>
  <main class="manual-body front">
{markdown.render(BRIEF)}
  </main>
</body>
</html>
"""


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
    """The front page, and the manual under manual/."""
    site = out
    if site.exists() and any(site.iterdir()):
        earlier = (site / "index.html").exists() and any(
            (folder / "app.css").exists() and (folder / "all" / "index.html").exists() for folder in (site, site / "manual"))
        if not earlier:
            raise SystemExit(f"{site} isn't empty and isn't an earlier build of the site: not touching it")
        shutil.rmtree(site)
    written = await build_manual(site / "manual")
    (site / "index.html").write_text(front())
    return [site / "index.html", *written]


async def build_manual(out: Path) -> list[Path]:
    chapters = await Manual(commands=COMMANDS_HELP).chapters()
    env = Environment(loader=FileSystemLoader(HERE / "templates"),
                      autoescape=select_autoescape(default=True, default_for_string=True))
    template = env.get_template("help.html")
    parts = [(name, [c for c in chapters if low <= c.number <= high]) for name, low, high in PARTS]
    parts = [p for p in parts if p[1]]
    written = []

    def write(folder: Path, depth: int, html: str) -> None:
        folder.mkdir(parents=True, exist_ok=True)
        # the Squads page's link (made the repository's by `relative`) is the site's front page and GitHub here
        home = "../" * (depth + 1)
        html = relative(html, depth).replace(f'<a href="{REPO}">Squads page</a>',
                                             f'<a href="{home}">Squads</a>\n      <a href="{REPO}">GitHub</a>')
        (folder / "index.html").write_text(html)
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
    print(f"Wrote the front page and the manual's {len(written) - 1} pages into {out}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
