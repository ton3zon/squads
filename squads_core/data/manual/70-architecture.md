# How it fits together

```
 Element (web, desktop, phone) ── or any Matrix app
        │ HTTPS :65000
 Caddy ─┬─ /            Element Web          (container, 127.0.0.1:8009)
        ├─ /_matrix/*   Tuwunel homeserver   (container, 127.0.0.1:8008, server name squads.local)
        ├─ /squads/*    the Squads page   ┐
        └─ /help/*      this manual       ┘  Squads core, 127.0.0.1:8092
                                │
 Tuwunel ── appservice API ──► Squads core (one Python service, a user systemd unit)
                                 ├─ registry   SQLite: squads, bots, tasks, turns, wakes, polls, …
                                 ├─ router     messages → turns on the right bot's session
                                 ├─ conversations  bots' exchanges: budgets, closing
                                 ├─ governor   chains, repeats, pace; plan alerts
                                 ├─ limits     plans' usage limits: holds and resets
                                 ├─ MCP        /mcp (squads), /crew, /gate on 127.0.0.1:8091
                                 ├─ commands   control rooms and `!` in squad rooms
                                 └─ page       /squads/ and /help/
                                      │ HTTP, 127.0.0.1:65535
                                 Tokenia ── Claude Code, Codex, Cursor, OpenCode sessions
```

## Why it's built this way

Squads is for one person working with several coding agents at once. Four principles shape it.

**Less coordinating for you.** Without Squads, you're the switchboard: you keep each agent's terminal
apart, carry one's output to another, and check on each. In a squad, the agents share a room, a
captain splits the work into tasks and gives them out ([Tasks](/help/tasks)), and members ask each
other directly. Long turns show live progress ([Long tasks](/help/long-tasks)). A bot whose plan runs
out waits for the reset instead of failing ([Usage limits](/help/limits)). Everything is a Matrix
room, so it works the same from a phone.

**Agents settle routine issues themselves, without small talk.** Bots talk to each other freely, but
every turn costs your plan, so their talk is kept short:
- Each exchange between bots is a conversation in a thread, with a message budget. Every bot is told
  at each message how much is left ([Conversations](/help/talking)).
- The bots' skill tells them not to thank, acknowledge or relay. A bot with nothing to add answers
  `NO_REPLY`, which posts nothing and counts nothing.
- Replies that arrive close together go to a bot in one turn.
- The last message must close the conversation with a summary, extend it once, or hand it to you.
- The governor pauses a squad whose bots loop or go too fast.

The budgets and the governor are enforced; the manners are asked of the agents, which mostly keep to
them.

**A thin layer over what agents already do well.** Claude Code, Codex, Cursor and OpenCode plan, edit,
run tests and use tools well, and they get better every few weeks. So each bot is a full session of
its agent, run by Tokenia, with its own tools and skills. Squads doesn't plan inside a turn, split
prompts or rebuild those workflows. It adds what one agent alone lacks:
- a way to reach the agent (rooms, threads, direct chats);
- teammates, and tools to ask them, give them tasks and share documents with them;
- limits (budgets, the governor, usage limits);
- your view and control (Needs you, the page, approvals).

When the agents improve, squads improve with them, with no change to Squads. The cost: a bot can only
do what its agent can.

**Fewer interruptions, each worth reading.** A bot mentions you only when it needs you: a decision (a
poll with options), a document to approve, or a conversation the bots couldn't settle.
[Needs you](/help/needs-you) lists only what's yours to decide or do. What's merely worth knowing (a
quiet turn, a task nothing moves, a bot open in your terminal) goes under *Worth a look*, which is
never counted. Only a turn still quiet after an hour earns a mention.

And the trade-offs taken for them:
- **Chat as the interface:** Element on every device, at the cost of running a Matrix server and
  trusting its certificate.
- **One machine, local only:** nothing goes to a cloud service. Accounts are kept apart by Linux
  users, and it's built for you and a few people you let in.
- **Squads are kept apart:** each bot belongs to one squad, with one session. Nothing crosses between
  squads unless you link two ([Liaison](/help/liaison)).

## The parts

| Part | What it is |
|---|---|
| **Tuwunel** | The Matrix homeserver (`squads.local`). Federation is off and encryption is disallowed: it's a private server. Accounts, rooms and messages live here |
| **Element Web** | The chat app, served by Caddy. Patched so a password is enough to sign in. Any other Matrix app works too |
| **Caddy** | One HTTPS port (65000 by default), on this machine, its home-network address and its tailnet address if Tailscale runs, with its own certificate authority. Refuses other networks |
| **Squads core** | Registered with Tuwunel as an **appservice**: it owns the `@sq_*` accounts (the bots) and `@squads` (itself), acts as them without passwords, and receives every event in their rooms. With `join_for`, it may also act as those accounts, only to join the rooms it makes for them |
| **Tokenia** | The agent gateway on this machine: runs each bot's session in its CLI (Claude Code, Codex, Cursor, OpenCode), with the plans' credentials. Squads never sees provider keys |

## A message, end to end

1. You write `@dev add a test` in squad `web`'s room. Tuwunel pushes the event to Squads core.
2. The **router** decides it's for `dev` (it starts with `@dev`), checks the governor, and, if `dev`
   is busy, queues it; messages for the same thread go together in one turn. (A turn that would answer
   only other bots waits a moment for more of theirs; between bots, each message also counts against
   its conversation's budget.)
3. When `dev` is free, the router starts a **turn** on its Tokenia session: a header (squad, room or
   thread, task) and the messages as `name: text`, with priority high because you're waiting.
4. Tokenia runs Codex in `dev`'s workspace. Mid-turn, Codex may call Squads' MCP tools (`post`,
   `task_update`, …) with `dev`'s token. After 30 s (`progress_after`), Squads follows the turn's live stream for the
   progress message.
5. The turn ends. Squads posts the final answer as `@sq_web_dev`, in the same room or thread, records
   the turn (status, tokens, context fill), and checks the plans.

## One bot, one session

Each bot has exactly one Tokenia session (`sq-<bot>@<squad>`) and belongs to one squad. Its context
never mixes with another squad's. A turn runs at a time per bot; Tokenia's run slots limit how many
run at once across all bots, and the user's turns go first.

## Where things are kept

| What | Where |
|---|---|
| Squads core's registry | `~/.local/share/squads/registry.sqlite` |
| This machine's settings | `~/.config/squads/env` (port, Tailscale, where the config and backups are) |
| The Matrix stack's secrets, registration and rendered configs | `~/.local/share/squads/matrix/` |
| Squads core's config | `~/.config/squads/core.toml` unless `SQUADS_CONFIG` says otherwise (holds the appservice tokens) |
| Files sent in squad rooms | `<files_dir>/<squad>/` (default `~/.local/share/squads/files/<squad>/`) |
| Squads made without a workspace | `~/.local/share/squads/workspaces/<squad>/` |
| Messages, accounts, rooms | Tuwunel's database (Docker volume `squads_tuwunel-db`) |
| The certificate authority | Caddy's data (Docker volume `squads_caddy-data`) |
| Bots' conversations | Tokenia's sessions |
| Backups | `$SQUADS_BACKUPS/<date-time>/` (default `~/.local/share/squads-backups/`) |

## The code

| Path | What |
|---|---|
| `squads_core/router/` | The router: who gets a message and each bot's turns (`core.py`), the pieces its parts share (`state.py`), and its parts, one module each: `sessions`, `posting`, `progress`, `talks` (conversations between bots), `asks`, `liaison`, `terminals`, `limits`, `context`, `waking`, `erasing` |
| `squads_core/` | The service: `registry.py`, `governor.py`, `limits.py`, `tools.py` (MCP), `polls.py`, `wakes.py`, `progress.py`, `messages.py` (what bots read), `files.py`, `keys.py` (the registry's key names), `errors.py`, `commands.py`, `service.py`, `page.py`, `manual.py`, `matrix.py`, `accounts.py` (Tuwunel's account commands) |
| `squads_core/documents.py` | Shared documents: versions, cards, comments and approvals |
| `squads_core/attention.py` | Needs you: what waits on each account and what's worth a look, its pinned message, the quiet-turn watchdog |
| `squads_core/agents.py`, `backend.py`, `tokenia.py` | What each agent can do; what Squads needs from the agent gateway; Tokenia's client |
| `squads_core/conversations.py` | Conversations between bots: budgets, closing, extending, asking the user |
| `squads_core/liaison.py`, `gateways.py` | Liaison rooms between linked squads; the Tokenias and who may use which |
| `squads_core/safefs.py`, `mxids.py` | Writing files without following a bot's links; Matrix IDs |
| `squads_core/cleanup.py` | Deleting for good in Tuwunel: a deleted squad's rooms and files, a room's old messages |
| `squads_core/toolbox.py` | The gateway's tool servers, for each bot's `tools` |
| `squads_core/config.py`, `tuning.py` | The config (`core.toml`), and Squads' numbers with their defaults ([Settings](/help/settings)) |
| `squads_core/cli.py`, `app.py`, `paths.py` | The `squads` command; Squads core starting up; where its files are |
| `squads_core/site.py` | The project's website: a front page and this manual (`python -m squads_core.site <folder>`; GitHub Pages builds it) |
| `squads_core/markdown.py` | Markdown to the HTML of a Matrix message |
| `squads_core/data/skills/` | What every bot is told (`squads/SKILL.md`) and what captains are told (`crew/SKILL.md`) |
| `squads_core/data/manual/` | This manual |
| `squads_core/data/matrix/` | The Matrix stack: Docker Compose for Tuwunel, Element and Caddy, their config templates, Element's patch, the start and backup scripts |
| `tests/` | The test suite (`.venv/bin/python -m pytest`) |
