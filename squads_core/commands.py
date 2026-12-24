"""The user's commands, in the control room or (with `!`) in a squad's room: text in, Markdown reply
out. The list is in the manual (data/manual/50-commands.md), filled in from COMMANDS_HELP."""

from __future__ import annotations

import shlex
from contextvars import ContextVar
from datetime import timedelta
from urllib.parse import urlsplit

from .agents import agent
from .errors import UserError
from .governor import Governor, quota_lines, since, tokens
from .limits import continues
from .registry import Bot
from .service import Squads, tokenia_name
from .tuning import T

COMMANDS_HELP = """\
**Squads commands** (in the control room, bare or with `!`; values with spaces go in quotes)
Names (letters, digits, `-`) are shown as you write them and work in any case: `WebApp` and `webapp` are one squad.

**Squads**: a squad is a team of bots with its own room, workspace and tasks
- `squad open <name> [workspace=…] [about="…"] [tokenia=…]` (`tokenia`: which Tokenia its bots run on, when Squads has several)
- `squad list` · `squad show <name>`
- `squad set <name> [about=…] [workspace=…] [chain=50] [turns_per_hour=60]` (0 = no limit) `[on_limit=wait|continue]`
  (`on_limit`: once a Claude or Codex plan's usage limit resets, the bots wait for you, or carry on by themselves)
  `[direct_chats=on|off]` (a direct chat with each bot once the squad has 2 or more; on by default)
  `[name=WebApp]` (how its name is written: only the case can change) `[tokenia=…]` (only while it has no bots)
- `squad pause <name>` · `squad resume <name>`
- `squad delete <name>`: on the Squads page only, where you confirm it by typing the squad's name
- `usage [squad]` (or `cost`): what's left of the Claude and Codex plans, and the bots' turns and tokens lately (the last 24 hours, unless `usage_hours` says otherwise); with a squad (or `!usage` in its room), its bots only

**Bots**: each belongs to one squad. The squad's first bot that can lead (not Cursor) becomes its captain
- `bot add <squad> <name> agent=<claude|codex|cursor|opencode> [model=…] [access=none|ro|yolo] [role="…"] [about="…"] [prompt="…" or prompt=@file (admin)] [workspace=…] [scope=a,b] [tools=default|none|a,b] [captain]`
- `tools=`: which of Tokenia's tool servers it gets (search, image, …; `default`: its model's defaults). Your own servers, in Tokenia's `mcp.toml` (a mailbox, a Telegram bot), are offered to every account's bots on that Tokenia
- `bot add <squad> <name> session=<agent>:<id> […]`: a bot that carries on a conversation you had in that agent's CLI (quit the CLI first). Its agent is the conversation's
- `bot set <squad> <name> <setting>=<value> … [captain]` (same settings except the agent, which a bot keeps; an empty value clears one; `name=Dev` changes only how its name is written)
- `bot list [squad]` · `bot show <squad> <name>`
- `bot stop <squad> <name>`: stop what it's doing · `bot reset <squad> <name>`: it starts over, without its context
- `context <squad> [name]`: how full the bots' contexts are · `compact <squad> <name> [keep="…"]`: summarize its
  conversation now, as `/compact` does (`keep`: what the summary must keep; Claude only)
- `bot remove <squad> <name> [keep]` (`keep`: its conversation stays in Tokenia; an imported one always does) · `bot copy <squad> <name> <to-squad> [new-name]`

**Liaison**: two squads' captains talk in a room of their own, with you (only you link squads)
- `liaison open <squad> <squad>` · `liaison close <squad> <squad>` (the room stays, read-only) · `liaison list`

**In a squad's room:** the same commands work with `!` in front and without the squad's name,
e.g. `!bot add dev agent=codex`, `!squad pause`, `!usage`, `!context`, `!compact dev`, `!liaison open api`.
Other messages go to the bots they mention (`@name`), otherwise to the captain. If a message
starts with @names, only those bots are asked; later @names just refer to someone. In a thread,
it goes to the bots already in that thread.
"""

# Commands that name a squad first; in a squad's room, the squad is filled in.
BOT_VERBS = ("add", "set", "remove", "show", "stop", "reset", "copy")
SQUAD_VERBS = ("show", "set", "pause", "resume", "delete")


def parse(text: str) -> tuple[list[str], dict[str, str], set[str]]:
    """Split a command into words, `key=value` options and the bare flags `captain` and `confirm`."""
    try:
        tokens = shlex.split(text)
    except ValueError as e:
        raise UserError(f"Could not read that command: {e}.") from None
    words, opts, flags = [], {}, set()
    for token in tokens:
        if "=" in token and not token.startswith("="):
            key, value = token.split("=", 1)
            opts[key.lower()] = value
        elif token.lower() in ("captain", "confirm", "keep") and len(words) >= 2:
            flags.add(token.lower())
        else:
            words.append(token)
    return words, opts, flags


_ACCOUNT: ContextVar[str] = ContextVar("squads_account")  # whose command runs, per task


class Commands:
    def __init__(self, squads: Squads, quota=None):
        self.squads = squads
        self.registry = squads.registry
        self.quota = quota  # Tokenia.quota, for `usage`

    async def handle(self, text: str, squad: str | None = None, account: str | None = None) -> str:
        """Run a command for `account` (the admin if not given), which sees and changes only its own
        squads. `squad`: typed in that squad's room, so commands needn't name it."""
        token = _ACCOUNT.set(account or self.squads.config.admin)
        try:
            return await self._handle(text.strip().lstrip("!/").strip(), squad)
        except UserError as e:
            return f"⚠️ {e}"
        finally:
            _ACCOUNT.reset(token)

    @property
    def account(self) -> str:
        return _ACCOUNT.get()

    def _admin_only(self, opts: dict[str, str]) -> None:
        """`prompt=@file` reads a file on this machine as Squads: the admin's, not another account's to read."""
        if opts.get("prompt", "").startswith("@") and self.account != self.squads.config.admin:
            raise UserError("Only the admin can read a prompt from a file (`prompt=@…`): type it, or use the page.")

    def _mine(self, name: str) -> str:
        """A squad of the account's own; any other is as good as missing."""
        squad = self.registry.squad(name)
        if not squad or self.squads.config.owner_of(squad) != self.account:
            raise UserError(f"No squad called `{name}`. `squad list` shows yours.")
        return squad.name  # lowercase, however it was typed

    async def _handle(self, text: str, here: str | None) -> str:
        words, opts, flags = parse(text)
        if not words or words[0].lower() in ("help", "?"):
            return COMMANDS_HELP + "\n" + manual_line(self.squads.config.page_address)
        cmd = [w.lower() for w in words[:2]]
        args = words[2:]
        if cmd[0] == "cost":  # the CLI's /cost; the same as usage here
            cmd[0] = words[0] = "usage"
        if here:  # in a squad's room
            if cmd[0] in ("compact", "context"):
                words = [words[0], here, *words[1:]]
            if cmd[0] == "bot" and len(cmd) > 1 and (cmd[1] in BOT_VERBS or (cmd[1] == "list" and not args)) or cmd[0] == "squad" and len(cmd) > 1 and cmd[1] in SQUAD_VERBS and \
                    [a.lower() for a in args[:1]] != [here.lower()]:
                args = [here, *args]
            elif cmd == ["usage"]:
                words = ["usage", here]
            elif cmd[0] == "liaison" and len(cmd) > 1 and cmd[1] in ("open", "close") and len(args) == 1:
                args = [here, *args]
        match cmd:
            case ["squad", "open"]:
                name = self._args(args, 1, "squad open <name>")[0]
                _, warnings = await self.squads.open_squad(name, opts, self.account)
                return ok(f"Squad **{name}** opened. You're invited to its room. "
                          f"Next: `bot add {name} <name> agent=…` (the first bot that can lead becomes its captain).", warnings)
            case ["squad", "list"]:
                return self._squad_list()
            case ["squad", "show"]:
                name = self._mine(self._args(args, 1, "squad show <name>")[0])
                return await self._squad_card(name)
            case ["squad", "set"]:
                name = self._mine(self._args(args, 1, "squad set <name> <setting>=<value>")[0])
                squad, warnings = await self.squads.set_squad(name, opts)
                return ok(f"Squad **{name}** updated.", warnings) + "\n\n" + self._limits(squad)
            case ["squad", "pause"]:
                name = self._mine(self._args(args, 1, "squad pause <name>")[0])
                await self.squads.pause_squad(name)
                return ok(f"Squad **{name}** paused: its bots stopped and won't be asked until "
                          f"`squad resume {name}`.")
            case ["squad", "resume"]:
                name = self._mine(self._args(args, 1, "squad resume <name>")[0])
                await self.squads.resume_squad(name)
                return ok(f"Squad **{name}** resumed.")
            case ["squad", "delete"]:  # on the page, confirmed by typing the name
                name = self._mine(self._args(args, 1, "squad delete <name>")[0])
                self.squads._squad(name)
                page = self.squads.config.page_address
                where = f" ({page.rstrip('/')}/#/squad/{name})" if page else ""
                return (f"Deleting **{name}** is on the Squads page{where}: open the squad, then **Delete this "
                        "squad**. It removes everything, its messages and files included, so you confirm it there "
                        "by typing the squad's name.")
            case ["liaison", "open"]:
                a, b = self._args(args, 2, "liaison open <squad> <squad>")
                link, already = await self._liaison().open(a, b, self.account)
                if already:
                    return f"🔗 **{a}** and **{b}** are linked already."
                return ok(f"Linked **{a}** and **{b}**: their captains talk in the room “{link_name(self.registry, link)}”, "
                          "with you. You're in it already, or invited (it's in both squads' spaces).")
            case ["liaison", "close"]:
                a, b = self._args(args, 2, "liaison close <squad> <squad>")
                await self._liaison().close(a, b, self.account)
                return ok(f"Closed the link between **{a}** and **{b}**: its room is read-only, its history kept.")
            case ["liaison", "list"] | ["liaison"]:
                return self._liaison().listing(self.account)
            case ["usage", _] | ["usage"]:
                return await self._usage(words[1] if len(words) > 1 else None)
            case ["compact", *_]:
                if len(words) != 3:
                    raise UserError("Usage: `compact <squad> <name> [keep=\"…\"]` (in a squad's room: `!compact <name>`)")
                squad, name = self._mine(words[1]), words[2].lstrip("@")
                waits = self.squads.compact_bot(squad, name, opts.get("keep") or None)
                return (f"🗜️ **{name}** compacts its conversation once what it's doing now is done."
                        if waits else f"🗜️ Compacting **{name}**'s conversation…")
            case ["context", *_]:
                if len(words) not in (2, 3):
                    raise UserError("Usage: `context <squad> [name]` (in a squad's room: `!context [name]`)")
                squad = self._mine(words[1])
                return context_lines(await self.squads.bots_context(squad, words[2].lstrip("@") if len(words) > 2 else None))
            case ["bot", "add"]:
                squad, name = self._args(args, 2, "bot add <squad> <name> agent=…")
                self._admin_only(opts)
                if "session" in opts and self.account != self.squads.config.admin:
                    raise UserError("Only the admin can import a conversation: they're in the admin's own "
                                    "agent folders on this machine.")
                self._mine(squad)
                bot, warnings = await self.squads.add_bot(squad, name, opts, "captain" in flags)
                lead = " It's the squad's captain." if bot.captain else ""
                return ok(f"**{name}** joined **{squad}**.{lead}", warnings) + "\n\n" + bot_card(bot)
            case ["bot", "set"]:
                squad, name = self._args(args, 2, "bot set <squad> <name> <setting>=<value>")
                self._mine(squad)
                self._admin_only(opts)
                bot, warnings = await self.squads.set_bot(squad, name, opts, "captain" in flags)
                return ok(f"**{name}** updated.", warnings) + "\n\n" + bot_card(bot)
            case ["bot", "remove"]:
                squad, name = self._args(args, 2, "bot remove <squad> <name> [keep]")
                self._mine(squad)
                warnings = await self.squads.remove_bot(squad, name, keep="keep" in flags)
                return ok(f"**{name}** removed from **{squad}**. Its open tasks are open again.", warnings)
            case ["bot", "list"]:
                return self._bot_list(args[0] if args else None)
            case ["bot", "show"]:
                squad, name = self._args(args, 2, "bot show <squad> <name>")
                self._mine(squad)
                return bot_card(self.squads._bot(squad, name))
            case ["bot", "stop"]:
                squad, name = self._args(args, 2, "bot stop <squad> <name>")
                self._mine(squad)
                stopped = await self.squads.stop_bot(squad, name)
                return ok(f"Stopped **{name}**." if stopped else f"**{name}** had nothing running.")
            case ["bot", "reset"]:
                squad, name = self._args(args, 2, "bot reset <squad> <name>")
                self._mine(squad)
                warnings = await self.squads.reset_bot(squad, name)
                return ok(f"**{name}** starts over: its next turn begins a new session.", warnings)
            case ["bot", "copy"]:
                if len(args) not in (3, 4):
                    raise UserError("Usage: `bot copy <squad> <name> <to-squad> [new-name]`")
                self._mine(args[0]), self._mine(args[2])
                bot, warnings = await self.squads.copy_bot(*args)
                return ok(f"Copied **{args[1]}** to **{bot.squad}** as **{bot.shown}**, starting fresh.",
                          warnings) + "\n\n" + bot_card(bot)
        return f"⚠️ Unknown command `{' '.join(words[:2])}`. Type `help` for the list."

    def _liaison(self):
        if not self.squads.liaison:
            raise UserError("Liaison isn't running here.")
        return self.squads.liaison

    def _squad_list(self) -> str:
        squads = self.registry.squads(self.account)
        if not squads:
            return "No squads yet. Open one: `squad open <name>`."
        lines = []
        for p in squads:
            captain = self.registry.captain(p.name)
            lines.append(f"- **{p.shown}**" + (f" · paused ({p.paused})" if p.paused else "")
                         + f" · {len(self.registry.bots(p.name))} bots"
                         + (f" · on {tokenia_name(self.squads.config, p)}" if self.squads.several else "")
                         + (f" · captain {captain.name}" if captain else "")
                         + (f" · {p.about}" if p.about else ""))
        return "**Squads**\n\n" + "\n".join(lines)

    async def _squad_card(self, name: str) -> str:
        squad = self.squads._squad(name)
        lines = [f"**{squad.shown}**"]
        if squad.paused:
            lines.append(f"- ⏸️ paused: {squad.paused}")
        if squad.about:
            lines.append(f"- about: {squad.about}")
        lines.append(f"- workspace: {squad.workspace or '(a folder Squads makes for it)'}")
        if self.squads.several:
            lines.append(f"- tokenia: {tokenia_name(self.squads.config, squad)}")
        out = "\n".join(lines) + "\n" + self._limits(squad)
        out += "\n\n**Bots**\n\n" + self.squads.roster(name)
        return out + "\n\n" + await self._usage(name)

    def _bot_list(self, squad: str | None) -> str:
        if squad:
            squad = self._mine(squad)
        mine = {p.name for p in self.registry.squads(self.account)}
        bots = [b for b in self.registry.bots(squad) if b.squad in mine]
        if not bots:
            return "No bots yet. Add one: `bot add <squad> <name> agent=claude`."
        lines, current = [], None
        for b in bots:
            if b.squad != current:
                current = b.squad
                lines += ["", f"**{current}**"]
            lines.append(f"- **{b.shown}**" + (" · captain" if b.captain else "") + (f" · {b.role}" if b.role else "")
                         + f" · {b.agent}/{b.model} · access {b.access}" + (f" · {b.about}" if b.about else ""))
        return "**Bots**\n" + "\n".join(lines)

    @staticmethod
    def _limits(squad) -> str:
        limits = Governor.limits(squad)
        return "- limits: " + " · ".join(
            f"{k}={v:,}" if v else f"{k}=none" for k, v in limits.items()) \
            + f" · on_limit={'continue' if continues(squad) else 'wait'}"

    async def _usage(self, squad: str | None) -> str:
        if squad:
            squad = self._mine(squad)
        lines = []
        gateways = self.squads.gateways
        several = gateways is not None and len(gateways) > 1
        if not squad and (self.quota or several):
            try:  # each Tokenia's plans, of those the account may use
                entries = await (gateways.quota(self.squads.allowed_tokenias(self.account)) if several
                                 else self.quota())
                lines = ["**Plans** (from Tokenia)", *quota_lines(entries), ""]
            except Exception as e:
                lines = [f"**Plans:** Tokenia didn't answer ({e}).", ""]
        mine = {p.name for p in self.registry.squads(self.account)}
        rows = [r for r in self.registry.usage(since(timedelta(hours=T.usage_hours)), squad) if r.squad in mine]
        if not rows:
            return "\n".join(lines + [f"**Turns, last {T.usage_hours:g} h:** none."])
        totals: dict[str, list] = {}
        for r in rows:
            t = totals.setdefault(r.squad, [0, 0, []])
            t[0] += r.turns
            t[1] += r.tokens or 0
            t[2].append(f"{r.bot} {r.turns}" + (f" · {tokens(r.tokens)}" if r.tokens else ""))
        lines.append(f"**Turns and tokens, last {T.usage_hours:g} h**")
        for name, (turns, used, bots) in totals.items():
            lines.append(f"- **{name}**: {turns} turns" + (f", {tokens(used)} tokens" if used else "")
                         + f" ({', '.join(bots)})")
        return "\n".join(lines)

    @staticmethod
    def _args(args: list[str], count: int, usage: str) -> list[str]:
        if len(args) != count:
            raise UserError(f"Usage: `{usage}`")
        return args


def context_lines(rows: list) -> str:
    """`context`: each bot's context, as full as its last turn left it."""
    if not rows:
        return "No bots Squads runs here."
    lines = ["**Context** (as each bot's last turn left it)"]
    for bot, ctx in rows:
        if not ctx:
            lines.append(f"- **{bot.shown}** · {bot.agent}: not known yet" + (
                " (after its next turn)" if agent(bot.agent).context else f" ({agent(bot.agent).label} doesn't say)"))
            continue
        share = ctx["used"] / ctx["window"]
        bar = "▓" * round(share * 10) + "░" * (10 - round(share * 10))
        lines.append(f"- **{bot.shown}** · {ctx.get('model') or bot.model or bot.agent}: {bar} {share:.0%} "
                     f"({tokens(ctx['used'])} of {tokens(ctx['window'])} tokens)"
                     + (" · `!compact` frees room" if share >= 0.85 else ""))
    return "\n".join(lines)


def link_name(registry, link) -> str:
    a, b = registry.squad(link.a), registry.squad(link.b)
    return f"{a.shown} ↔ {b.shown}" if a and b else f"{link.a} ↔ {link.b}"


def ok(text: str, warnings: list[str] | None = None) -> str:
    return "✅ " + text + "".join(f"\n\n⚠️ {w}" for w in warnings or [])


def bot_card(bot: Bot) -> str:
    lines = [f"**{bot.shown}** in **{bot.squad}**" + (" · captain" if bot.captain else ""),
             f"- agent: {bot.agent or '—'} · model: {bot.model or '—'} · access: {bot.access}"]
    if bot.role:
        lines.append(f"- role: {bot.role}")
    if bot.workspace:
        lines.append(f"- workspace: {bot.workspace} (instead of the squad's)")
    if bot.scope:
        lines.append(f"- scope: {', '.join(bot.scope)}")
    if bot.tools is not None:
        lines.append(f"- tools: {', '.join(bot.tools) or 'none'} (instead of its model's defaults)")
    if bot.prompt:
        lines.append(f"- prompt: {len(bot.prompt):,} characters")
    if bot.imported:
        lines.append(f"- imported from `{bot.imported}` (its conversation stays in {bot.agent} when the bot goes)")
    if bot.about:
        lines.append(f"- about: {bot.about}")
    return "\n".join(lines)


def manual_line(page_url: str) -> str:
    """Where the full manual is: /help, beside the page (on whichever address Element was opened at)."""
    url = urlsplit(page_url)
    where = f"{url.scheme}://{url.netloc}/help" if url.scheme and url.netloc else "`https://<address>:65000/help`"
    return (f"**The full manual:** {where} (any address you open Element at works, e.g. "
            "`https://localhost:65000/help` on this machine).")
