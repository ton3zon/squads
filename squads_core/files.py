"""Files the user sends in a squad's rooms: what they're called, and keeping them in the squad's files
folder, where every bot can read them."""

from __future__ import annotations

import re
import time
from pathlib import Path

from mautrix.types import MessageEvent, MessageType

from . import safefs
from .tuning import T

FILE_TYPES = (MessageType.IMAGE, MessageType.FILE, MessageType.VIDEO, MessageType.AUDIO)


def file_caption(evt: MessageEvent) -> str | None:
    """The text sent with a file, if any: Matrix puts it in `body` when `filename` holds the name."""
    content = evt.content
    if content.filename and content.body and content.body.strip() != content.filename:
        return content.body.strip()
    return None


def safe_filename(name: str) -> str:
    """A file's name as sent, made safe to keep: no folders, no odd characters, not too long."""
    name = re.sub(r"[^\w.\-]+", "_", Path(name).name).strip("._") or "file"
    stem, dot, ext = name.rpartition(".")
    return (stem[:T.max_file_name - 10] + dot + ext[:10]) if dot and stem else name[:T.max_file_name]


def size_text(n: int) -> str:
    if n < 1024:
        return f"{n} bytes"
    size, unit = (n / 1024, "KB") if n < 1024 * 1024 else (n / 1024 / 1024, "MB")
    return f"{size:.1f} {unit}".replace(".0 ", " ")


def keep_file(top: Path, names: list[str], name: str, data: bytes, mode: int = 0o600) -> Path:
    """Write a file the user sent into the squad's files folder (`top/names…`, as safefs reaches it):
    a new file, never over another one, and never through a link a bot may have left there or on the
    way (the folder is in every bot's scope, and on a Tokenia with a root so are the ones above it)."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for n in range(1, 100):
        file = f"{stamp}-{name}" if n == 1 else f"{stamp}-{n}-{name}"
        try:
            safefs.create(top, [*names, file], data, mode)
        except FileExistsError:
            continue
        return top.joinpath(*names, file)
    raise FileExistsError(f"no free name for {name}")
