"""The manual at /help: chapters written in Markdown, in squads_core/data/manual/, shown as pages.

Each chapter is a file `NN-<slug>.md`: NN (two digits) orders them, the slug is its address (`/help/<slug>`), and its
first `# ` line is its title. Parts that must match the code are filled in from it, so they can't go
out of date (each marker on a line of its own):
- `<!-- commands -->`: the command list, as `help` gives it in the chat;
- `<!-- tools:squads -->`, `<!-- tools:crew -->`, `<!-- tools:gate -->`: the bots' MCP tools, from
  their definitions (descriptions and parameters);
- `<!-- settings -->`: Squads' numbers (tuning.py), with their defaults and the values in use.
The chapters are read again when they change on disk, so editing one needs no restart.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from markdown_it import MarkdownIt

from . import tuning
from .paths import MANUAL

MANUAL_DIR = MANUAL
FILE_RE = re.compile(r"^(\d+)-([a-z0-9-]+)\.md$")
# A marker counts only on a line of its own (so the manual can show one in `code`).
TOOLS_RE = re.compile(r"^[ \t]*<!--\s*tools:(squads|crew|gate)\s*-->[ \t]*$", re.M)
COMMANDS_RE = re.compile(r"^[ \t]*<!--\s*commands\s*-->[ \t]*$", re.M)
SETTINGS_RE = re.compile(r"^[ \t]*<!--\s*settings\s*-->[ \t]*$", re.M)

# Trusted text (ours), but no raw HTML all the same: the placeholders are the only markup we add.
_md = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


@dataclass
class Chapter:
    number: int  # NN: its place, and its part of the manual
    slug: str
    title: str
    html: str
    sections: list[tuple[str, str]] = field(default_factory=list)  # (anchor, title) of its ## headings
    text: str = ""  # its Markdown, filled in


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-") or "section"


def render(text: str) -> tuple[str, list[tuple[str, str]]]:
    """Markdown → HTML, every heading with an id (#anchor), and the ## headings for a contents list."""
    tokens = _md.parse(text)
    used: dict[str, int] = {}
    sections = []
    for i, token in enumerate(tokens):
        if token.type != "heading_open":
            continue
        title = tokens[i + 1].content
        anchor = slugify(re.sub(r"[`*]", "", title))
        used[anchor] = used.get(anchor, 0) + 1
        if used[anchor] > 1:
            anchor = f"{anchor}-{used[anchor]}"
        token.attrSet("id", anchor)
        if token.tag == "h2":
            sections.append((anchor, re.sub(r"[`*]", "", title)))
    return _md.renderer.render(tokens, _md.options, {}), sections


def schema_type(prop: dict) -> str:
    options = prop.get("anyOf") or [prop]
    names = []
    for option in options:
        kind = option.get("type")
        if kind == "null":
            continue
        if kind == "array":
            kind = f"list of {(option.get('items') or {}).get('type', 'values')}"
        elif kind == "object":
            kind = "object"
        names.append(kind or "value")
    return " or ".join(names) or "value"


def tools_markdown(tools: list) -> str:
    """The tools of one MCP server, as Markdown: what each does and what it takes."""
    out = []
    for tool in tools:
        out.append(f"### `{tool.name}`\n")
        description = " ".join((tool.description or "").split())
        if description:
            out.append(description + "\n")
        schema = tool.input_schema or {}
        props = {k: v for k, v in (schema.get("properties") or {}).items() if k != "ctx"}
        required = set(schema.get("required") or [])
        if props:
            out.append("| Parameter | Type | What |\n|---|---|---|")
            for name, prop in props.items():
                what = " ".join(str(prop.get("description") or "").split()).replace("|", "\\|")
                if name not in required:
                    default = prop.get("default")
                    what += (" " if what else "") + ("(optional)" if default in (None, "", [])
                                                     else f"(optional, default `{default}`)")
                out.append(f"| `{name}` | {schema_type(prop)} | {what} |")
            out.append("")
        else:
            out.append("_No parameters._\n")
    return "\n".join(out)


async def tool_lists() -> dict[str, str]:
    """Each MCP server's tools as Markdown. The servers are built only to read their definitions."""
    from .tools import build_crew_server, build_gate_server, build_server

    lists = {}
    for name, build in (("squads", build_server), ("crew", build_crew_server), ("gate", build_gate_server)):
        lists[name] = tools_markdown(await build(None).list_tools())
    return lists


class Manual:
    def __init__(self, folder: Path = MANUAL_DIR, commands: str = ""):
        self.folder = folder
        self.commands = commands  # the `help` text (Markdown)
        self._tools: dict[str, str] | None = None
        self._cache: tuple[tuple, list[Chapter]] | None = None

    def _stamp(self) -> tuple:
        """The chapter files with their times, in order (by name, so by NN)."""
        try:
            return tuple(sorted((p.name, p.stat().st_mtime_ns) for p in self.folder.glob("*.md")))
        except OSError:
            return ()

    async def chapters(self) -> list[Chapter]:
        if self._tools is None:
            self._tools = await tool_lists()
        stamp = self._stamp()
        if self._cache and self._cache[0] == stamp:
            return self._cache[1]
        chapters = []
        for name, _ in stamp:
            m = FILE_RE.match(name)
            if not m:
                continue
            text = (self.folder / name).read_text(encoding="utf-8")
            text = COMMANDS_RE.sub(lambda _: self.commands, text)
            text = TOOLS_RE.sub(lambda t: self._tools.get(t[1], ""), text)
            text = SETTINGS_RE.sub(lambda _: tuning.table(), text)
            title = next((line[2:].strip() for line in text.splitlines() if line.startswith("# ")), m[2])
            body, sections = render(text)
            chapters.append(Chapter(int(m[1]), m[2], title, body, sections, text))
        self._cache = (stamp, chapters)
        return chapters
