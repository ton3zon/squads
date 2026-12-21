"""Writing where bots can write, without following their links.

A squad's files folder is in every bot's scope, and on a Tokenia that runs as another Linux user the
folders above it are shared too. A bot there can put a link where Squads expects a file or a folder,
so that Squads, writing as its own user, writes somewhere else (`~/.bashrc`, Squads' config). So
whatever Squads writes in such a place goes down from a folder only Squads' user controls, opening
each folder on the way without following a link, and creates its file under a fresh name before
moving it into place: a link at any step is refused, never followed.
"""

from __future__ import annotations

import contextlib
import os
import secrets
import shutil
import stat
import sys
from pathlib import Path

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# A file is opened without waiting: a bot may have put a FIFO where a file was, which would block.
FILE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class TooBig(OSError):
    """A file over the size asked for."""


def checked_name(name: str) -> str:
    if name in ("", ".", "..") or "/" in name:
        raise OSError(f"not a file or folder name: {name!r}")
    return name


def regular(fd: int, name: str) -> os.stat_result:
    """The open file's details, if it's a regular file (not a FIFO, a device or a folder)."""
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"{name} isn't a regular file")
    return info


def split(path: Path, top: Path) -> tuple[Path, list[str]]:
    """`path` as a folder only Squads' user controls and the names below it: `top` resolved (its own
    links are the admin's, from the config) and the rest of `path` under it. Not under `top`: its parent,
    resolved, and its name."""
    path = path.expanduser()
    top = top.expanduser()
    try:
        return top.resolve(), list(path.relative_to(top).parts)
    except ValueError:
        return path.parent.resolve(), [path.name]


@contextlib.contextmanager
def folder(top: Path, names: list[str], mode: int = 0o700, open_up: bool = False,
           sticky: int = 0):
    """The folder `top/names…` as an open descriptor, each folder made if need be (with `mode`) and
    opened without following a link. `open_up`: the last folder, if Squads' user owns it and its group
    lacks `mode`'s rights, gets them (one made under a narrower umask, or before). `sticky`: how many
    of the first folders get those rights and the sticky bit, so another user who may write there
    can't rename or remove what isn't theirs."""
    top.mkdir(mode=0o700, parents=True, exist_ok=True)  # Squads' own place (from the config): made as usual
    fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for i, name in enumerate(names):
            checked_name(name)
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, mode, dir_fd=fd)
            inner = os.open(name, DIR_FLAGS, dir_fd=fd)  # a link here: ELOOP, never followed
            os.close(fd)
            fd = inner
            last = i == len(names) - 1
            if not (i < sticky or (open_up and last)):
                continue
            wanted = mode | (0o1000 if i < sticky else 0)
            info = os.fstat(fd)
            if info.st_uid == os.getuid() and info.st_mode & wanted != wanted:
                with contextlib.suppress(OSError):
                    os.fchmod(fd, (info.st_mode & 0o7777) | wanted)
        yield fd
    finally:
        os.close(fd)


def write(top: Path, names: list[str], data: str | bytes, mode: int = 0o600, dir_mode: int = 0o700,
          sticky: int = 0) -> None:
    """Write the file `top/names…` (the last name is the file's): under a fresh name first, then moved
    into place, so a link already there is replaced, not written through."""
    *dirs, name = names
    payload = data.encode() if isinstance(data, str) else data
    with folder(top, dirs, dir_mode, sticky=sticky) as fd:
        temp = f".{name}.{secrets.token_hex(6)}"
        out = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=fd)
        try:
            with os.fdopen(out, "wb") as f:
                f.write(payload)
                os.fchmod(f.fileno(), mode)  # whatever the umask
            os.replace(temp, name, src_dir_fd=fd, dst_dir_fd=fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp, dir_fd=fd)
            raise


@contextlib.contextmanager
def existing(top: Path, names: list[str]):
    """The folder `top/names…` as an open descriptor, if it's there: opened without following a link,
    and made nowhere."""
    fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for name in names:
            inner = os.open(checked_name(name), DIR_FLAGS, dir_fd=fd)  # a link here: ELOOP
            os.close(fd)
            fd = inner
        yield fd
    finally:
        os.close(fd)


def _within(f, limit: int | None, name: str) -> bytes:
    """All of an open file, or TooBig if it's over `limit` (it may have grown since it was looked at)."""
    data = f.read() if limit is None else f.read(limit + 1)
    if limit is not None and len(data) > limit:
        raise TooBig(f"{name} is over {limit} bytes")
    return data


class NotTheirs(PermissionError):
    """A file owned by someone other than the user it's read for."""


def _owned(info: os.stat_result, owner: int | None, name: str) -> os.stat_result:
    if owner is not None and info.st_uid != owner:
        raise NotTheirs(f"{name} isn't that user's own file")
    return info


def read(top: Path, names: list[str], limit: int | None = None, owner: int | None = None) -> bytes:
    """The regular file `top/names…`, read without following a link on the way or at the end. Over
    `limit` bytes: TooBig. With `owner`, only a file that Linux user owns (else NotTheirs)."""
    *dirs, name = names
    with existing(top, dirs) as fd:
        handle = os.open(checked_name(name), os.O_RDONLY | FILE_FLAGS, dir_fd=fd)
    with os.fdopen(handle, "rb") as f:
        size = _owned(regular(f.fileno(), name), owner, name).st_size
        if limit is not None and size > limit:
            raise TooBig(f"{name} is {size} bytes")
        return _within(f, limit, name)


def read_path(path: Path, limit: int | None = None, owner: int | None = None) -> bytes:
    """A regular file Squads may read wherever it is (links followed): never a FIFO or a device. With
    `owner`, only a file that Linux user owns (else NotTheirs)."""
    handle = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(handle, "rb") as f:
        size = _owned(regular(f.fileno(), path.name), owner, path.name).st_size
        if limit is not None and size > limit:
            raise TooBig(f"{path.name} is {size} bytes")
        return _within(f, limit, path.name)


def touch(top: Path, names: list[str], mode: int = 0o600, dir_mode: int = 0o700) -> None:
    """Make the file `top/names…` if it isn't there, without following a link (and refuse anything but
    a regular file there)."""
    *dirs, name = names
    with folder(top, dirs, dir_mode) as fd:
        handle = os.open(checked_name(name), os.O_WRONLY | os.O_CREAT | FILE_FLAGS, mode, dir_fd=fd)
        try:
            regular(handle, name)
        finally:
            os.close(handle)


def create(top: Path, names: list[str], data: bytes, mode: int = 0o600) -> None:
    """A new file `top/names…` (the folders must be there): never over another file, never through a
    link. FileExistsError if the name is taken."""
    *dirs, name = names
    with existing(top, dirs) as fd:
        out = os.open(checked_name(name), os.O_WRONLY | os.O_CREAT | os.O_EXCL | FILE_FLAGS, mode, dir_fd=fd)
    with os.fdopen(out, "wb") as f:
        f.write(data)
        os.fchmod(f.fileno(), mode)


def remove_file(top: Path, names: list[str]) -> bool:
    """Delete the file `top/names…`, reaching its folder without following a link (a link there is
    deleted itself, never what it points to). False if it isn't there."""
    *dirs, name = names
    try:
        with existing(top, dirs) as fd:
            os.unlink(checked_name(name), dir_fd=fd)
    except FileNotFoundError:
        return False
    return True


def remove_tree(top: Path, names: list[str]) -> list[str]:
    """Delete the folder `top/names…` and all in it, reaching it without following a link (shutil's
    own walk below it doesn't follow links either). Returns what couldn't be deleted; nothing to do
    if it isn't there."""
    *dirs, name = names
    failed: list[str] = []

    def note(_function, path, _error):
        failed.append(str(path))
    errors = {"onexc": note} if sys.version_info >= (3, 12) else {"onerror": note}
    try:
        with existing(top, dirs) as fd:
            os.lstat(checked_name(name), dir_fd=fd)  # not there: nothing to do
            shutil.rmtree(name, dir_fd=fd, **errors)
    except FileNotFoundError:
        return []
    return failed
