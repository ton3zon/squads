"""Writing and reading where bots can write: a link is never followed, and nothing but a regular file
is read or touched, so a FIFO can't hang Squads."""

import os

import pytest

from squads_core import safefs


@pytest.fixture
def place(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "f.txt").write_text("hi")
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "secret").write_text("s")
    os.symlink(tmp_path / "outside", tmp_path / "a" / "link")
    os.symlink(tmp_path / "outside" / "secret", tmp_path / "a" / "file-link")
    os.mkfifo(tmp_path / "a" / "pipe")
    return tmp_path


def test_reading_follows_no_link_and_reads_only_regular_files(place):
    assert safefs.read(place, ["a", "f.txt"]) == b"hi"
    for names in (["a", "link", "secret"], ["a", "file-link"], ["a", "pipe"], ["a", "..", "outside", "secret"]):
        with pytest.raises(OSError):
            safefs.read(place, names)
    with pytest.raises(safefs.TooBig):
        safefs.read(place, ["a", "f.txt"], limit=1)
    with pytest.raises(OSError):
        safefs.read_path(place / "a" / "pipe")
    assert safefs.read_path(place / "a" / "file-link") == b"s"  # where links are fine: still a regular file


def test_touch_and_create_refuse_fifos_and_links(place):
    with pytest.raises(OSError):
        safefs.touch(place, ["a", "pipe"])
    safefs.create(place, ["a", "new"], b"x")
    with pytest.raises(FileExistsError):
        safefs.create(place, ["a", "new"], b"y")
    with pytest.raises(OSError):
        safefs.create(place, ["a", "link", "new"], b"x")
    assert (place / "a" / "new").read_bytes() == b"x" and not (place / "outside" / "new").exists()


def test_removing_a_folder_never_goes_through_a_link(place):
    assert safefs.remove_tree(place, ["a", "link"])  # the link itself: refused, reported
    with pytest.raises(OSError):
        safefs.remove_tree(place, ["a", "link", "x"])
    assert (place / "outside" / "secret").exists()
    assert safefs.remove_tree(place, ["nothing", "here"]) == []
    (place / "gone" / "deep").mkdir(parents=True)
    (place / "gone" / "deep" / "f").write_text("1")
    assert safefs.remove_tree(place, ["gone"]) == [] and not (place / "gone").exists()


def test_a_fifo_where_the_files_mark_goes_leaves_the_folder_unmarked(tmp_path):
    """A squad's files folder still works (uploads, posts, sessions): it just won't be deleted."""
    from squads_core.config import FILES_MARK, Config
    from squads_core.service import marked
    config = Config.new("@maya:squads.local", data_dir=str(tmp_path / "data"))
    folder = config.files_root_for(None) / "web"
    folder.mkdir(parents=True)
    os.mkfifo(folder / FILES_MARK)
    assert config.squad_files("web") == folder
    top, names = config.safe_place(folder, None)
    assert not marked(top, names)


def test_a_path_reaches_the_root_however_its_spelled(tmp_path):
    from squads_core.tools import under_root
    root = tmp_path / "shared"
    (root / "a").mkdir(parents=True)
    (tmp_path / "alias").symlink_to(root)
    (tmp_path / "elsewhere").mkdir()
    assert under_root(root / "a" / "f", root) == ["a", "f"]
    assert under_root(tmp_path / "alias" / "a" / "f", root) == ["a", "f"]  # read below the root, no link followed
    assert under_root(tmp_path / "elsewhere" / "f", root) is None
