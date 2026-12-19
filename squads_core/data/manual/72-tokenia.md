# What Squads uses of Tokenia

Tokenia (`http://127.0.0.1:65535`) runs the bots' agents. Squads talks to it over its HTTP API
(OpenAI Responses-style, with Tokenia's own session endpoints); all of it is in
`squads_core/tokenia.py`. Tokenia's own manual is the reference for each endpoint; this is what Squads
relies on.

## Several Tokenias

Squads can use more than one Tokenia on this machine, say one running as another Linux user for work
whose files must stay apart. Each squad's bots run on one. Name them in Squads core's config:

```toml
[tokenias.main]
url = "http://127.0.0.1:65535"
primary = true                     # squads use it unless they name another

[tokenias.work]
url = "http://127.0.0.1:65530"
root = "/home/shared/work"         # the folders it can reach
key = "..."                        # needed when it runs as another Linux user (see below)
```

- **No `[tokenias]` at all** is one Tokenia, `main`, at `tokenia_url`.
- **A root** is the folder Squads and that Tokenia share. Squads keeps a squad's files, its default
  workspace and the skill files in `<root>/squads/` (unless their usual place is already under the root). Letting both Linux users read and write there (a
  shared group, or ACLs) is up to the machine.
- **Folders elsewhere** are fine if that Tokenia's own user can reach them, such as a bot taken over
  from a conversation in that user's home folder. Squads notes each folder you give outside the root:
  it doesn't read there, and doesn't say whether it's there. A bot can't post a file from there directly: it copies the file into the
  squad's files folder first, and Squads' error says so.
- **On a Tokenia with a root,** Squads keeps the squad's files and documents readable and writable by
  their group and by whoever the root's permissions let in, rather than private to Squads' user, so
  that Tokenia's bots can use them.
- **A key:** Tokenia lets in without a key only callers running as its own Linux user. A Tokenia
  run by another user needs one from Squads: that user runs `tokenia keys add squads` (it prints the
  key) and restarts Tokenia; put the key in that Tokenia's `key`, then restart Squads core. Without
  it, the bots' turns there fail with "an API key is required".
- **Squads' tools** (`127.0.0.1:8091`) are reached by every Tokenia here, each bot with its own key.
- **Usage limits** are per Tokenia: a plan that runs out on `work` doesn't hold `main`'s squads, and
  `usage` names where each plan is ("Claude on work").
- **The same plans on two Tokenias:** if `work` is signed in to the same Claude and Codex accounts as
  `main`, add `plans = "main"` to `[tokenias.work]`. Their limits are then one: a limit met on
  either holds the bots on both, `usage` lists the plans once ("claude on main and work"), and each
  alert comes once. `plans` names a Tokenia whose plans are its own.
- **The mark:** a squad on a Tokenia other than the primary carries 🔶 and that Tokenia's name: on
  the Squads page wherever its name appears (orange, [The Squads page](/help/page)), and in Element
  at the end of its space's and room's names, its bots' direct chats and its bots' names
  ("researcher 🔶lab"). Squads sets them when the squad opens or changes Tokenia, and at each start.
- **A squad's Tokenia** is chosen when it opens (`tokenia=`, or the primary) and can change only
  while it has no bots: their conversations live in that Tokenia.
- **Copying a bot** (`bot copy`) into a squad on another Tokenia checks its agent, model and tool
  servers there, as `bot add` would: a copy that Tokenia can't run is refused.
- **Making another Tokenia primary** leaves the squads that never named one where they are: on the
  Tokenia that was primary before, with their conversations. A squad opened afterwards without
  `tokenia=` goes to the new primary.
- **Removing a Tokenia** from the list pauses its squads at their next message ("its Tokenia isn't in
  Squads' config any more"). Put it back and restart Squads core: they go on by themselves.
- **Restart Squads core** after changing the list.

## Sessions: one per bot

| Call | When |
|---|---|
| `POST /v1/sessions` `{vendor, name, workspace, scope, instructions, mcp_servers, permission_tool, …}` | A bot's first turn: its session, named `sq-<bot>@<squad>` |
| `POST /v1/sessions` `{id: "<agent>:<id>", name, workspace?}` | Bringing in a CLI conversation (`bot add … session=`) |
| `PATCH /v1/sessions/{id}` | Settings changed (workspace, scope, instructions, MCP servers), or renaming a kept session. Scope folders Squads didn't add (a channel's) are kept |
| `GET /v1/sessions/{id}` | Whether it's open in a terminal; its context (`used_tokens`, `window`, `model`) for `!context` |
| `GET /v1/sessions/{id}/history?limit=1` | The last exchange of a conversation brought in |
| `POST /v1/sessions/{id}/compact` `{instructions?, background, priority, origin}` | `!compact` (instructions: Claude only). `origin` as for turns |
| `DELETE /v1/sessions/{id}` | `bot remove`, `bot reset`, deleting a squad (unless kept) |
| `GET /v1/sessions/events` (server-sent events) | `session.opened` / `session.released`: a bot opened in a terminal, and closed again. `session.turn.started` / `.ended` with `origin`: a turn Squads didn't start (a channel's) gets a 📨 note and makes the bot busy |

Each session gets Squads' MCP servers with the bot's token (`squads`, `crew` for captains, `gate` for
Claude, each with a call timeout) and, for Claude, `permission_tool: {server: "gate", tool:
"approve"}`. The instructions are Squads' skill files plus the bot's role and prompt.

## Turns

| Call | When |
|---|---|
| `POST /v1/responses` `{model, conversation, input, background: true, extra_access, priority, origin}` | Every turn. `priority` is `high` when the user is waiting. `origin` is `squads:<id of this start>`. `409 session_busy` is retried as long as it takes; dropped connections and 5xx for up to 30 min (a lost try that did start is found by its origin) |
| `GET /v1/responses/{id}` | Waiting for the end (every 2 s): `status`, `output_text`, `usage` (`total_tokens`, `context_tokens`, `context_window`), `error.code`, `still_running`, `undelivered_input` |
| `GET /v1/responses/{id}?stream=true[&starting_after=N]` | The live stream for the progress message: text deltas and `agent_activity` items. Read from just before the message is posted; it replays from the start |
| `POST /v1/responses/{id}/input` `{input}` | A user's message into a running turn (📨). `404`, `409`, `501`, `502` mean "queue it instead" |
| `POST /v1/responses/{id}/cancel` | `bot stop`, a paused squad, a captain's `cancel` |

**How a failed turn is read** (`error.code`):

| Code | Squads does |
|---|---|
| `usage_limited` (`vendor`, `window`, `resets_at`) | The plan's hold: every bot on it waits until the reset; the turn goes again after |
| `interrupted` | Tokenia restarted: the work carries on in a new turn, once in a row |
| an error saying the session is "open in a terminal" | The turn waits until the terminal is closed, then goes again |
| anything else (`agent_error`, …) | "⚠️ My turn failed: …" in the room |

## Plans and models

| Call | When |
|---|---|
| `GET /v1/quota` | `usage`, the Status page, and the low-quota alerts (Claude and Codex windows); and when a turn meets a usage limit, whether the window used up is only its model's (`week_fable`) |
| `GET /v1/models` | The agents and models offered on the bot form, and what each agent can do: compact on request, take messages mid-turn (read at start and whenever the models are listed) |
| `GET /v1/tools` | Its tool servers and each agent's default set: the bot form's tool list, which servers are exclusive, and checking a bot's `tools` |

What Squads knows about each agent is in one table, `squads_core/agents.py`: whether it takes Squads'
tools (and so can be captain), whether its permission prompts come to Squads as polls, how to resume
its conversation in a terminal. What `/v1/models` reports wins over the table, and an agent the table
doesn't know gets the defaults (tools, compact, input), so a new Tokenia adapter needs no Squads change.
Everything Squads calls on Tokenia is listed in `squads_core/backend.py`: another gateway that offered
the same calls could take Tokenia's place.

## Connections

Calls share one connection pool with a 60-second limit; the long-lived streams (a turn's events, the
session events) use their own connections, so however many turns run, calls never queue behind them.
Squads restarts are safe while turns run: running turns are picked up again from the registry.
