"""Squads' numbers: every wait, limit and default that shapes how it behaves, in one place.

Each can be changed in the config's `[tuning]` table (core.toml), by its name here; anything not set
keeps its default. Squads core reads them at start, so a change needs a restart. The manual's Settings
chapter lists them all, with their defaults and the values in use (`<!-- settings -->`).

The code reads them as `T.<name>` (T is TUNING, one shared object), at the moment it needs them.
What stays in the code is what isn't a choice: the version of the MCP setup sessions get (bumped with
the code), Matrix's standard power levels (100 admin, 50 moderator), names' grammar (32 characters,
as Matrix IDs) and unit conversions.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields

SECTIONS = {
    "conversations": "Conversations between bots",
    "squads": "Squads' default limits (each squad can set its own: `squad set`)",
    "turns": "Turns",
    "progress": "Progress of a long turn",
    "tokenia": "Tokenia",
    "tools": "The bots' tools",
    "polls": "Questions and approvals",
    "wakes": "Wakes",
    "needs": "Needs you, and the plans' windows",
    "documents": "Documents",
    "page": "The page, accounts and clean-up",
    "matrix": "Matrix and the services",
    "text": "Lengths of text shown",
}


def knob(default, section: str, about: str, unit: str = "", zero_ok: bool = False):
    return field(default=default, metadata={"section": section, "about": about, "unit": unit, "zero_ok": zero_ok})


@dataclass
class Tuning:
    # conversations between bots
    talk_default: int = knob(3, "conversations", "messages a conversation may take after its opening, when the opener sets none")
    talk_extend: int = knob(3, "conversations", "messages one extension adds (each bot may extend a conversation once)")
    talk_cap: int = knob(6, "conversations", "the most a member may set")
    talk_captain_cap: int = knob(10, "conversations", "the most the captain may set")
    bot_settle: float = knob(20.0, "conversations", "how long a turn that answers only other bots waits for more of their messages", "s", True)

    # squads' default limits
    chain: int = knob(50, "squads", "bot-to-bot messages in a row in a room with no sign of the user; the next ones wait for them, on Needs you (0: no limit)", "", True)
    turns_per_hour: int = knob(60, "squads", "bot turns per hour in a squad; over it, the squad pauses (0: no limit)", "", True)
    repeats_to_pause: int = knob(2, "squads", "repeated messages in one chain that pause the squad")
    repeat_memory: int = knob(12, "squads", "a room's latest bot messages compared to spot a repeat")

    # turns
    max_message: int = knob(30000, "turns", "characters per message Squads posts; longer answers are cut", "chars")
    context_warn: float = knob(0.85, "turns", "how full a bot's context is when the room hears about it (0.85 = 85%)")
    thread_lookback: int = knob(100, "turns", "messages read to tell which bots are in a thread, after a restart")
    file_wait: float = knob(1800, "turns", "how long a file the user sent waits to go with their next message", "s")
    file_save_wait: float = knob(300, "turns", "how long that message waits for the file to finish downloading", "s")
    max_file: int = knob(50 * 1024 * 1024, "turns", "the largest file passed to the bots, or posted by one", "bytes")
    back_check: float = knob(30.0, "turns", "between looks whether a bot open in a terminal is closed yet", "s")
    held_check: float = knob(60.0, "turns", "between looks while a bot waits for the user after a usage limit", "s")
    unknown_reset: float = knob(1800, "turns", "the wait after a usage limit when nobody says when it resets", "s")
    min_hold: float = knob(60, "turns", "the shortest wait after a usage limit", "s")
    left_off_chars: int = knob(1500, "turns", "characters of each side of the last exchange shown when a CLI conversation is imported", "chars")
    max_prompt: int = knob(100_000, "turns", "characters of a bot's prompt", "chars")
    start_cancel_wait: float = knob(15.0, "turns", "how long a turn stopped while starting waits for Tokenia to start it, so it can be stopped there", "s", True)
    max_file_name: int = knob(90, "turns", "characters of a file's name as kept (the last 10 for its extension)", "chars")

    # progress
    progress_after: float = knob(30.0, "progress", "how long a turn runs before it gets a progress message", "s", True)
    progress_read_first: float = knob(5.0, "progress", "how long before that its stream starts being read", "s", True)
    progress_min_every: float = knob(8.0, "progress", "between edits of the progress message at the start", "s")
    progress_max_every: float = knob(60.0, "progress", "between edits at most, later on", "s")
    progress_shown: int = knob(3, "progress", "steps running at once shown")
    progress_line: int = knob(160, "progress", "characters of a summary or of the latest text shown", "chars")

    # Tokenia
    watch_retry: float = knob(5.0, "tokenia", "before reconnecting to Tokenia's session events", "s")
    tokenia_timeout: float = knob(60.0, "tokenia", "how long one request to Tokenia may take", "s")
    progress_retry: float = knob(10.0, "tokenia", "before following a turn's live events again after they broke off", "s")
    hold_poll: float = knob(10.0, "tokenia", "between looks at a session someone has open in a terminal", "s")
    wait_give_up: float = knob(1800, "tokenia", "of Tokenia not answering before a running turn counts as failed", "s")
    start_retry: float = knob(5.0, "tokenia", "between tries to start a turn while Tokenia can't be reached", "s")
    busy_poll: float = knob(5.0, "tokenia", "between tries while another turn holds the session", "s")
    busy_note: float = knob(60.0, "tokenia", "of that before the user is told their message waits", "s", True)
    erase_wait: float = knob(2.0, "tokenia", "between quick retries of one session delete", "s", True)
    erase_every: float = knob(300.0, "tokenia", "between retries of the session deletes left", "s")
    toolbox_fresh: float = knob(60.0, "tokenia", "how often Squads asks Tokenia for its list of tool servers", "s")
    tokenia_connect: float = knob(10.0, "tokenia", "how long connecting to Tokenia's live events may take", "s")
    events_read_timeout: float = knob(60.0, "tokenia", "silence on Tokenia's session events before reconnecting (it sends a keep-alive every 15 s)", "s")
    turn_poll: float = knob(2.0, "tokenia", "between looks whether a turn has ended", "s")
    turn_poll_max: float = knob(30.0, "tokenia", "between looks at most, while Tokenia doesn't answer", "s")
    erase_tries: int = knob(3, "tokenia", "quick tries to delete a session before it's left for later")

    # tools
    ask_timeout: float = knob(600, "tools", "how long a captain's `ask` waits before the answer goes to the room instead", "s")
    max_read: int = knob(50, "tools", "messages `read` returns at most")
    thread_check: int = knob(100, "tools", "messages of a thread looked at to tell whether a bot is part of it")
    disconnect_check: float = knob(2.0, "tools", "between checks that a tool call's client is still there", "s")
    max_doc: int = knob(256 * 1024, "tools", "bytes of Markdown in one version of a shared document", "bytes")
    read_default: int = knob(20, "tools", "messages `read` returns when the bot doesn't say")

    # polls
    choose_wait: float = knob(600.0, "polls", "how long a question waits in the turn", "s")
    approve_wait: float = knob(1800.0, "polls", "how long an approval waits; then it's a no", "s")
    max_options: int = knob(10, "polls", "options in one question")
    max_question: int = knob(1000, "polls", "characters of a question shown", "chars")
    multi_settle: float = knob(15.0, "polls", "how long a question with several answers waits after a vote for the next", "s", True)
    max_numbers: int = knob(100, "polls", "characters: a longer reply is words, not option numbers", "chars")

    # wakes
    wake_min_every: float = knob(300, "wakes", "the shortest interval of a recurring wake", "s")
    wake_max_ahead: float = knob(30 * 86400, "wakes", "how far ahead a wake may be set", "s")
    wakes_per_bot: int = knob(20, "wakes", "wakes one bot may have")
    wake_max_note: int = knob(500, "wakes", "characters of a wake's note", "chars")
    wake_check: float = knob(30.0, "wakes", "between looks for due wakes, at most", "s")

    # Needs you, and the plans' windows
    stall: float = knob(900, "needs", "without activity before a running turn is called quiet (listed under Worth a look)", "s")
    stall_tell: float = knob(3600, "needs", "without activity before the user is told about a quiet turn, once, with a mention", "s")
    idle_task: float = knob(7200, "needs", "a task may sit assigned or working with nothing moving it", "s")
    needs_patrol: float = knob(60.0, "needs", "between looks at what needs the user", "s")
    needs_settle: float = knob(2.0, "needs", "a look waits after a change, so a burst of changes makes one edit", "s", True)
    quota_low: float = knob(20, "needs", "% of a plan's window left below which (and behind its pace) the user hears about it", "%")
    quota_every: float = knob(300, "needs", "between checks of a plan's windows", "s")

    # documents
    doc_max_title: int = knob(120, "documents", "characters of a document's title", "chars")
    doc_max_quote: int = knob(600, "documents", "characters of a quoted passage in a comment", "chars")
    doc_outline: int = knob(6, "documents", "headings shown on a document's card")
    doc_diff_context: int = knob(2, "documents", "unchanged lines shown around each change between versions", "", True)

    # the page, accounts and clean-up
    session_days: float = knob(7, "page", "how long a sign-in on the page lasts", "days")
    keep_messages: int = knob(50, "page", '"Delete old messages" keeps this many of the latest, by default', "", True)
    fail_delay: float = knob(1.0, "page", "the wait after a refused sign-in", "s", True)
    admin_fail_delay: float = knob(1.0, "page", "the wait after each wrong admin password", "s", True)
    admin_fails: int = knob(5, "page", "wrong admin passwords within the window, after which none are tried until it passes")
    admin_fail_window: float = knob(600.0, "page", "that window", "s")
    sign_in_fails: int = knob(5, "page", "wrong passwords for one account at the page's sign-in within the window, after which none are tried until it passes")
    sign_in_window: float = knob(600.0, "page", "that window", "s")
    reply_wait: float = knob(20.0, "page", "how long Tuwunel's admin room has to answer a command", "s")
    late_reply: float = knob(5.0, "page", "how long to look once more for an answer that came after that", "s", True)
    redact_at_once: int = knob(8, "page", "message deletes in flight at a time")
    media_batch: int = knob(300, "page", "files per delete command to Tuwunel (a command must fit in one event: at most 900)")
    cleanup_depth: int = knob(20, "page", "replies followed back to their thread when deleting old messages")
    min_password: int = knob(8, "page", "characters of a new account's password, at least", "chars")
    usage_hours: float = knob(24, "page", "the window of turns and tokens shown by `usage` and on the page", "h")
    page_docs: int = knob(5, "page", "documents shown on a squad's page")
    page_turns: int = knob(8, "page", "latest turns shown on a squad's page")
    page_talks: int = knob(20, "page", "conversations between bots shown on a squad's page")
    page_talk_history: int = knob(200, "page", "conversations counted for each bot's habits on a squad's page")
    page_timeout: float = knob(15.0, "page", "how long the page's own requests (to Tokenia, Tuwunel) may take", "s")

    # Matrix and the services
    homeserver_check: float = knob(2.0, "matrix", "between looks for the homeserver at start", "s")
    homeserver_timeout: float = knob(5.0, "matrix", "how long one look for the homeserver may take", "s")
    space_child_level: int = knob(150, "matrix", "the power level to add a room to a squad's space; above the user's 100, so only Squads adds them")
    typing_refresh: float = knob(20.0, "matrix", "between renewals of a bot's \"typing…\" while it works", "s")
    typing_timeout: float = knob(30.0, "matrix", "how long one \"typing…\" lasts unless renewed (more than the refresh)", "s")
    admin_timeout: float = knob(30.0, "matrix", "how long one request to Tuwunel for account changes may take", "s")
    admin_lookback: int = knob(30, "matrix", "messages of Tuwunel's admin room read for its answer")
    admin_poll: float = knob(0.5, "matrix", "between looks at the admin room for that answer", "s")
    shutdown_grace: float = knob(10.0, "matrix", "how long Squads core waits for its MCP server and page to stop", "s")
    server_grace: float = knob(5.0, "matrix", "how long those give open requests to finish when they stop", "s", True)

    # lengths of text shown
    talk_summary: int = knob(300, "text", "a conversation's summary", "chars")
    talk_topic: int = knob(80, "text", "a conversation's topic", "chars")
    talk_why: int = knob(200, "text", "the reason given for an extension", "chars")
    needs_question: int = knob(140, "text", "a question in Needs you", "chars")
    needs_title: int = knob(100, "text", "a task's or document's title in Needs you", "chars")
    needs_summary: int = knob(120, "text", "a conversation's summary in Needs you", "chars")
    needs_short: int = knob(60, "text", "a conversation's topic or a new bot's role in Needs you", "chars")
    progress_step: int = knob(80, "text", "a step in a progress message", "chars")
    progress_parent: int = knob(40, "text", "the sub-agent a step belongs to", "chars")
    doc_heading: int = knob(60, "text", "a heading on a document's card", "chars")
    doc_note: int = knob(200, "text", "the note with a document's new version", "chars")
    option_chars: int = knob(200, "text", "an option of a question", "chars")
    max_role: int = knob(60, "text", "a role asked for a new bot", "chars")
    request_why: int = knob(500, "text", "why a new bot is asked for", "chars")
    approval_detail: int = knob(600, "text", "what an approval shows of the tool call", "chars")
    toolbox_line: int = knob(140, "text", "a tool server's line in the list", "chars")

    # derived: what Tokenia's tool calls may take, from the waits above
    @property
    def tool_wait(self) -> float:
        """A Squads tool call (`choose`, `ask`) may take its own wait, and some more."""
        return max(self.choose_wait, self.ask_timeout) + 300

    @property
    def gate_wait(self) -> float:
        """An approval may take its wait, and some more."""
        return self.approve_wait + 100


TUNING = Tuning()
T = TUNING
DEFAULTS = Tuning()


def apply(values: dict | None) -> list[str]:
    """Set the numbers the config gives (`[tuning]`), checked; returns warnings for what was left out.
    Anything not given, or not valid, keeps its default."""
    warnings = []
    for f in fields(Tuning):
        setattr(TUNING, f.name, getattr(DEFAULTS, f.name))
    kinds = {f.name: f for f in fields(Tuning)}
    for name, value in (values or {}).items():
        f = kinds.get(name)
        if not f:
            warnings.append(f"[tuning] {name}: no such setting (the manual's Settings chapter lists them)")
            continue
        number = isinstance(value, (int, float)) and not isinstance(value, bool)
        if not number or (f.type == "int" and not isinstance(value, int)):
            warnings.append(f"[tuning] {name}: must be a {'whole ' if f.type == 'int' else ''}number; "
                            f"keeping {getattr(DEFAULTS, name)}")
            continue
        if value < 0 or (value == 0 and not f.metadata["zero_ok"]):
            warnings.append(f"[tuning] {name}: must be {'0 or more' if f.metadata['zero_ok'] else 'more than 0'}; "
                            f"keeping {getattr(DEFAULTS, name)}")
            continue
        setattr(TUNING, name, float(value) if f.type == "float" else value)
    if not TUNING.talk_default <= TUNING.talk_cap <= TUNING.talk_captain_cap:
        warnings.append("[tuning] talk_default ≤ talk_cap ≤ talk_captain_cap doesn't hold; keeping the defaults of all three")
        for name in ("talk_default", "talk_cap", "talk_captain_cap"):
            setattr(TUNING, name, getattr(DEFAULTS, name))
    if TUNING.events_read_timeout <= 15:
        warnings.append(f"[tuning] events_read_timeout must be more than Tokenia's 15 s keep-alive; keeping {DEFAULTS.events_read_timeout:g}")
        TUNING.events_read_timeout = DEFAULTS.events_read_timeout
    if TUNING.typing_refresh >= TUNING.typing_timeout:
        warnings.append("[tuning] typing_refresh must be less than typing_timeout; keeping the defaults of both")
        TUNING.typing_refresh, TUNING.typing_timeout = DEFAULTS.typing_refresh, DEFAULTS.typing_timeout
    if TUNING.space_child_level <= 100:
        warnings.append(f"[tuning] space_child_level must be above the user's 100; keeping {DEFAULTS.space_child_level}")
        TUNING.space_child_level = DEFAULTS.space_child_level
    if TUNING.media_batch > 900:
        warnings.append(f"[tuning] media_batch: at most 900 (a command must fit in one event); keeping {DEFAULTS.media_batch}")
        TUNING.media_batch = DEFAULTS.media_batch
    if TUNING.max_file_name <= 10:
        warnings.append(f"[tuning] max_file_name must be more than 10; keeping {DEFAULTS.max_file_name}")
        TUNING.max_file_name = DEFAULTS.max_file_name
    if TUNING.context_warn > 1:
        warnings.append(f"[tuning] context_warn is a share (0.85 = 85%); keeping {DEFAULTS.context_warn}")
        TUNING.context_warn = DEFAULTS.context_warn
    return warnings


def shown(value, unit: str) -> str:
    """A value with its unit, and a friendlier form for long times and big sizes."""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    number = f"{value:,}" if isinstance(value, int) else str(value)
    if unit == "bytes":
        return number + (f" ({value / 1024 / 1024:g} MB)" if value >= 1024 * 1024 else
                         f" ({value / 1024:g} KB)" if value >= 1024 else "")
    if unit == "s" and value >= 120:
        span = (f"{value / 86400:g} days" if value >= 86400 else f"{value / 3600:g} h" if value >= 3600
                else f"{value / 60:g} min")
        return f"{number} s ({span})"
    return f"{number} {unit}".strip() if unit in ("s", "%", "chars", "days", "h") else number


def table() -> str:
    """The manual's list: each setting by section, with its default, and the value in use where it differs."""
    lines = []
    for section, title in SECTIONS.items():
        lines += [f"### {title}", "", "| Setting | Default | What it is |", "|---|---|---|"]
        for f in fields(Tuning):
            if f.metadata["section"] != section:
                continue
            unit = f.metadata["unit"]
            default = shown(getattr(DEFAULTS, f.name), unit)
            now = getattr(TUNING, f.name)
            if now != getattr(DEFAULTS, f.name):
                default += f" · **here: {shown(now, unit)}**"
            lines.append(f"| `{f.name}` | {default} | {f.metadata['about']} |")
        lines.append("")
    return "\n".join(lines)
