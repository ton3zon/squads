"""Markdown to the HTML of a Matrix message.

CommonMark (as Element's own composer does), plus tables and ~~strikethrough~~: agents often answer
with tables, and without this they arrive as raw `| a | b |` lines. Raw HTML in the text is escaped,
never passed on.
"""
from __future__ import annotations

from markdown_it import MarkdownIt

_md = MarkdownIt("commonmark", {"html": False}).enable(["table", "strikethrough"])


def render(text: str) -> str:
    # <del> is the strikethrough tag Matrix lists; text's own "<s>" is escaped, so only ours match.
    return _md.render(text).rstrip("\n").replace("<s>", "<del>").replace("</s>", "</del>")
