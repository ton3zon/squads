"""Shared documents: bots share a plan or a report, the user reads it on the page and comments."""

import pytest

from squads_core.attention import Attention
from squads_core.config import Config
from squads_core.documents import Documents, as_document, outline
from squads_core.errors import ToolError
from squads_core.registry import Bot, Registry, Squad
from squads_core.router import Router
from squads_core.tools import SquadTools

from fakes import ROOM, USER, FakeMatrix, FakeTokenia, one_tokenia
from helpers import msg, settle, wait_for

PLAN = "# Plan\n\n## Storage\n\nA table.\n\n## The page\n\nA view.\n"


class Matrix(FakeMatrix):
    def __init__(self):
        super().__init__()
        self.widgets = []

    async def pin_widget(self, room_id, url, widget_id="squads", name="Squads", container="center"):
        self.widgets.append((room_id, url, widget_id, name, container))


@pytest.fixture
def env(tmp_path):
    config = Config.new(USER, data_dir=str(tmp_path))
    config.page_url = "https://squads.example:65000/squads/"
    reg = Registry(":memory:")
    reg.save_squad(Squad(name="web", room_id=ROOM, space_id="!s:x"))
    for name, agent, extra in (("cap", "claude", {"captain": True}), ("dev", "codex", {}), ("cur", "cursor", {})):
        reg.save_bot(Bot(squad="web", name=name, mxid=f"@sq_{name}:squads.local", agent=agent, model=agent,
                         **extra))
    matrix, tokenia = Matrix(), FakeTokenia()
    router = Router(config, reg, matrix, one_tokenia(config, tokenia))
    router.ready.set()
    tools = SquadTools(config, reg, matrix, router)
    documents = Documents(config, reg, matrix, router)
    router.documents = tools.documents = documents
    return documents, tools, router, reg, matrix, tokenia


def cards(matrix):
    return [(mxid, content) for mxid, room, content in matrix.sent if "📄" in content.get("body", "")]


async def test_a_document_and_its_versions(env):
    documents, tools, router, reg, matrix, tokenia = env
    dev = reg.bot("web", "dev")
    said = await tools.share(dev, "Plan", PLAN)
    doc = reg.docs("web")[0]
    assert said.startswith(f'Shared 📄 #{doc.id} "Plan" v1')
    (mxid, card), = cards(matrix)
    assert mxid == "@sq_dev:squads.local" and "m.relates_to" not in card  # in the room: its own thread
    assert card["body"].startswith("📄 **Plan** · v1") and "_Plan · Storage · The page_" in card["body"]
    assert f"[Read it and comment](https://squads.example:65000/squads/#/squad/web/doc/{doc.id})" in card["body"]
    assert doc.thread == doc.card == "$sent1" and doc.state == "review"
    assert documents.text(doc) == PLAN.strip() + "\n"
    own = documents.config.docs_root / "web" / str(doc.id) / "v1.md"  # Squads' copy, out of the bots' reach
    copy = router.files_of("web") / "docs" / str(doc.id) / "v1.md"  # theirs, to read earlier versions
    assert own.read_text() == copy.read_text() == PLAN.strip() + "\n"
    assert oct(own.stat().st_mode & 0o777) == oct(copy.stat().st_mode & 0o777) == "0o600"
    assert matrix.widgets == [(ROOM, "https://squads.example:65000/squads/#/squad/web/docs", "squads-docs",
                               "Documents", None)]  # the right-hand panel: Element's default

    doc.state = "seen"
    reg.update_doc(doc)
    await tools.share(dev, "plan", PLAN.replace("A table.", "A table, and files."), note="files too")
    doc = reg.doc(doc.id)
    assert doc.version == 2 and doc.state == "review" and doc.note == "files too"  # back on the list
    (_, card2) = cards(matrix)[1]
    assert card2["m.relates_to"]["event_id"] == "$sent1" and "· v2 · files too" in card2["body"]
    assert ("del", "A table.") in documents.changes(doc, 2) and ("add", "A table, and files.") in \
        documents.changes(doc, 2)
    assert len(matrix.widgets) == 1  # once

    await tools.share(reg.bot("web", "cap"), "Plan", "the captain's own")  # another bot: another document
    assert len(reg.docs("web")) == 2
    with pytest.raises(ToolError, match="no document #99"):
        await tools.share(dev, "Plan", "x", doc=99)
    with pytest.raises(ToolError, match="empty"):
        await tools.share(dev, "Plan", "  ")


async def test_comments_and_approval_reach_the_bot(env):
    documents, tools, router, reg, matrix, tokenia = env
    await tools.share(reg.bot("web", "dev"), "Plan", PLAN)
    doc = reg.docs("web")[0]
    said = await documents.comment(doc, "maya", "Use SQLite.", quote="A   table.")
    assert said == "Sent your comment to dev."
    assert matrix.notices[-1] == "💬 **maya** on v1:\n\n> A table.\n\nUse SQLite."
    await settle(router)
    session, _, text, _ = tokenia.inputs[-1]
    assert "a comment on your document 📄 #1 \"Plan\", v1, on this part:" in text and "Use SQLite." in text
    assert "`share` with doc=1" in text and session == reg.bot("web", "dev").session
    assert reg.doc(doc.id).state == "seen"

    await documents.approve(reg.doc(doc.id), "maya")
    await settle(router)
    assert "approved v1" in tokenia.inputs[-1][2] and reg.doc(doc.id).state == "approved"
    with pytest.raises(ToolError, match="Write a comment"):
        await documents.comment(doc, "maya", " ")


async def test_approval_is_for_the_version_read(env):
    """Approving v1 once v2 is there is refused; a stale copy of the document doesn't
    take its version back."""
    documents, tools, router, reg, matrix, tokenia = env
    await tools.share(reg.bot("web", "dev"), "Plan", PLAN)
    read = reg.docs("web")[0]  # what the user has open: v1
    await tools.share(reg.bot("web", "dev"), "Plan", PLAN + "\nMore.\n")
    with pytest.raises(ToolError, match="v2 arrived meanwhile: read it first"):
        await documents.approve(read, "maya", 1)
    with pytest.raises(ToolError, match="no v3"):
        await documents.approve(read, "maya", 3)
    assert reg.doc(read.id).state == "review" and not any("approved" in n for n in matrix.notices)
    await documents.comment(read, "maya", "On v1.", version=1)  # the stale copy, as the page holds it
    assert reg.doc(read.id).version == 2
    assert await documents.approve(read, "maya", 2) == "Approved v2; dev goes ahead."
    assert reg.doc(read.id).version == 2 and reg.doc(read.id).state == "approved"


async def test_a_reply_in_its_thread_reaches_who_shared_it(env):
    documents, tools, router, reg, matrix, tokenia = env
    await tools.share(reg.bot("web", "dev"), "Plan", PLAN)
    doc = reg.docs("web")[0]
    router.thread_bots.clear()  # as after a restart
    await router.on_message(msg("Looks good, but split the page part.", thread=doc.thread, event_id="$r1"))
    await settle(router)
    assert tokenia.inputs and tokenia.inputs[-1][0] == reg.bot("web", "dev").session


async def test_any_agent_shares_with_its_answer(env):
    documents, tools, router, reg, matrix, tokenia = env
    cur = reg.bot("web", "cur")
    assert "`📄 <its title>`" in router.instructions(reg.squad("web"), cur, "/w")
    assert "📄" not in router.instructions(reg.squad("web"), reg.bot("web", "dev"), "/w")  # it has `share`
    tokenia.results = [{"status": "completed", "output_text": "📄 **Release notes**\n\n" + PLAN},
                       {"status": "completed", "output_text": "📄 Just a line"}]
    await router.on_message(msg("@cur write the release notes", mentions=["@sq_cur:squads.local"]))
    await settle(router)
    await wait_for(lambda: reg.docs("web") and documents.text(reg.docs("web")[0]))  # written in a thread
    doc = reg.docs("web")[0]
    assert doc.title == "Release notes" and doc.bot == "cur" and documents.text(doc).startswith("# Plan")
    assert not [c for _, c in cards(matrix) if "## Storage" in c["body"]]  # the card, not the text
    await router.on_message(msg("@cur and?", mentions=["@sq_cur:squads.local"], event_id="$e2"))
    await settle(router)
    assert matrix.sent[-1][2]["body"] == "📄 Just a line"  # no text after the title: an ordinary answer


def test_reading_an_answer_and_an_outline():
    assert as_document("📄 Plan: v2\nbody") == ("Plan: v2", "body")
    assert as_document("Here is 📄 a plan\nbody") is None and as_document("📄 Plan") is None
    assert outline("# A\n```\n# not one\n```\n## B ##\n#### deep") == ["A", "B"]


async def test_markdown_files_are_shared(env, tmp_path):
    documents, tools, router, reg, matrix, tokenia = env
    dev = reg.bot("web", "dev")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    dev.workspace = str(workspace)
    reg.save_bot(dev)
    (workspace / "design.md").write_text("# The design\n\nWords.")
    (workspace / "notes.txt").write_text("plain")
    said = await tools.post_file(reg.bot("web", "dev"), "design.md", caption="first draft")
    assert said.startswith('Shared 📄 #1 "The design" v1')
    said = await tools.post_file(reg.bot("web", "dev"), "notes.txt")
    assert said.startswith("Posted notes.txt")


async def test_on_the_needs_you_list(env):
    documents, tools, router, reg, matrix, tokenia = env
    attention = Attention(router.config, reg, matrix, router, tools)
    await tools.share(reg.bot("web", "dev"), "Plan", PLAN)
    item, = attention.items(USER)
    assert item.kind == "doc" and item.page == "#/squad/web/doc/1" and "shared Plan (v1)" in item.text
    assert "[open](https://squads.example:65000/squads/#/squad/web/doc/1)" in attention.render([item])
    await attention.act(USER, "doc:1", "dismiss")
    assert attention.items(USER) == []


async def test_a_document_that_cant_be_written_isnt_recorded(env):
    """The file is written before the document counts as shared: if it can't be (a full disk, a folder
    it can't write in), the bot hears why, and no empty document is left waiting for review."""
    import os
    documents, tools, router, reg, matrix, tokenia = env
    dev = reg.bot("web", "dev")
    docs = router.files_of("web") / "docs"
    docs.mkdir()
    docs.chmod(0o500)
    try:
        with pytest.raises(ToolError, match="couldn't save the document.*Nothing was shared"):
            await tools.share(dev, "Plan", "# Plan\n\nx\n")
        assert reg.docs("web") == []
        docs.chmod(0o700)
        await tools.share(dev, "Plan", "# Plan\n\nx\n")
        first = reg.docs("web")[0]
        docs.chmod(0o500)
        os.chmod(docs / str(first.id), 0o500)
        with pytest.raises(ToolError, match="couldn't save"):
            await tools.share(dev, "Plan", "# Plan\n\ny\n")
        kept = reg.doc(first.id)  # a new version that failed: the one before is untouched
        assert kept.version == 1 and documents.text(kept).strip().endswith("x")
    finally:
        os.chmod(docs, 0o700)
        if (docs / "1").exists():
            os.chmod(docs / "1", 0o700)


async def test_documents_cant_be_steered_through_links(env, tmp_path):
    """A bot may write in its squad's files folder, so it may put a link where a document's version
    goes, pointing at a file of Squads' user. Squads keeps its own copy out of the bots' reach, reads
    only that, and writes the bots' copy without following links: the link is replaced, not written
    through, and the page never shows the linked file."""
    import os
    documents, tools, router, reg, matrix, tokenia = env
    dev = reg.bot("web", "dev")
    target = tmp_path / "bashrc"
    target.write_text("mine\n")
    os.chmod(target, 0o644)
    copies = router.files_of("web") / "docs" / "1"
    copies.mkdir(parents=True)
    (copies / "v1.md").symlink_to(target)
    await tools.share(dev, "Plan", "# Plan\n\nrm -rf ~\n")
    assert target.read_text() == "mine\n" and oct(target.stat().st_mode & 0o777) == "0o644"
    assert not (copies / "v1.md").is_symlink() and (copies / "v1.md").read_text() == "# Plan\n\nrm -rf ~\n"
    doc = reg.docs("web")[0]
    # reading: a link where the bots' copy is changes nothing; Squads reads its own
    (copies / "v1.md").unlink()
    (copies / "v1.md").symlink_to(target)
    assert documents.text(doc) == "# Plan\n\nrm -rf ~\n"
    # a whole folder swapped for a link: refused, not followed
    os.unlink(copies / "v1.md")
    os.rmdir(copies)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    copies.symlink_to(elsewhere)
    with pytest.raises(ToolError, match="couldn't save"):
        await tools.share(dev, "Plan", "# Plan\n\nv2\n")
    assert list(elsewhere.iterdir()) == [] and reg.doc(doc.id).version == 1


async def test_older_documents_get_squads_own_copy(env):
    """Documents shared before Squads kept its own copy are adopted at start, from the files folder,
    without following links."""
    documents, tools, router, reg, matrix, tokenia = env
    doc = reg.add_doc("web", "dev", "Old")
    doc.version = 2
    reg.update_doc(doc)
    old = router.files_of("web") / "docs" / str(doc.id)
    old.mkdir(parents=True)
    (old / "v1.md").write_text("one\n")
    (old / "v2.md").symlink_to("/etc/hostname")  # a bot's link: not adopted
    assert documents.text(doc, 1) is None
    assert documents.adopt() == 1
    assert documents.text(doc, 1) == "one\n" and documents.text(doc, 2) is None
    assert documents.adopt() == 0  # once
