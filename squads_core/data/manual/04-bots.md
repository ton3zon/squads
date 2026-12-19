# Bots

A bot belongs to one squad and goes away with it. Each is a coding agent on this machine, run through
Tokenia, with **one long-lived conversation** (its session): it remembers earlier work across tasks,
and its agent compacts the conversation as it grows.

## Adding one

```
bot add <squad> <name> agent=<claude|codex|cursor|opencode> [model=…] [access=none|ro|yolo]
        [role="…"] [about="…"] [prompt="…"] [workspace=…] [scope=a,b] [tools=…] [captain]
```

or **Add a bot** on the squad's page, which offers the agents and models Tokenia has. Names are
letters, digits and `-` (no `_`), and two squads can each have a `dev`. Not taken: `squads`, your
user name and the admin's (`@name` already means them), and the words `captain`, `confirm` and `keep`. A name is shown as you write
it (`Dev`) and works in any case: `@Dev`, `@dev` and `@DEV` all ask the same bot, and `bot stop web DEV`
finds it. In Matrix the bot is `@sq_<squad>_<name>` in lowercase, shown as `Dev`. Only the case can
change later: `bot set <squad> <name> name=DEV`, or the name field on its page.

## Settings

Only `agent` must be given. The others are optional or have a default (said below), and you can
change any of them later, except the agent.

| Setting | Notes |
|---|---|
| `agent` | `claude`, `codex`, `cursor` or `opencode`. **Fixed for the bot's life**: its conversation lives in that agent and no other can take it over. For another agent, add another bot |
| `model` | Any model of that agent (the page lists them). Without one, its plain model (`claude`, not `claude-max` or `claude-flash`), which the page also starts on. Changes apply from the next turn, and the bot keeps its conversation. Thinking effort comes with the model: a different effort is a different model name |
| `access` | What the bot may do beyond editing files: see below |
| `role` | Its job in the squad ("backend", "tests"). Shown to every bot, so the captain knows whom to give what |
| `about` | What it's good at ("Good at" on the page). Also shown to every bot |
| `prompt` | Standing instructions, added after what Squads tells every bot. Typed inline, or `prompt=@file` (the admin only) |
| `workspace` | A folder of its own instead of the squad's |
| `scope` | Extra folders it may use, comma-separated |
| `tools` | Which of Tokenia's tool servers it gets: see "Tools" below. `default` (the start): its model's defaults |
| `captain` | Makes it the squad's captain (one per squad) |

Change any of them with `bot set <squad> <name> <setting>=<value> …` (an empty value clears one), or
on the bot's form on the page. `bot show <squad> <name>` shows them all.

## Tools

Besides Squads' own tools, a bot can use tool servers from Tokenia: its own groups (`search` for
the web, `image`, `audio`, `vision`, …) and servers of your own set up in Tokenia (a mailbox, a
Telegram bot). Each model has defaults: with `tools=default` (the start) the bot gets those, as Tokenia
decides. To choose, tick them on the bot's form (ticking one picks "Just these"), or:

```
bot set web dev tools=search,image     # exactly these
bot set web reviewer tools=none        # none
bot set web dev tools=default          # its model's defaults again
```

- **Applied** at the bot's next turn. The squad list each bot sees says what tools every member has,
  so work goes to the one that has the tool.
- **Custom servers** (the ones in Tokenia's `mcp.toml`) are offered to every account's bots: an
  account allowed a Tokenia is trusted with it (see [Accounts](/help/accounts)).
- **One bot at a time:** a server marked `exclusive` in Tokenia is one identity, such as a Telegram
  account or a mailbox. Only one bot on that Tokenia can have it. Others see it on the form, greyed
  out, with who has it, and `bot set … tools=` says the same; it's free once that bot no longer has
  it (its tools changed, or the bot removed). A copy of the bot (`bot copy`) leaves it with the
  original.
- **Channels:** a Telegram or email channel bound to a bot's session in Tokenia (by a channels tool)
  adds its server to that session. Squads keeps it whatever you choose here; the form shows it as
  "bound to it outside Squads". Unbind it where it was bound.
- **New servers:** Squads asks Tokenia for its list every minute ([`toolbox_fresh`](/help/settings)), so a
  server Tokenia adds shows up on its own. Tokenia itself must have loaded it: a server added to its
  `mcp.toml` while it runs may need Tokenia to reload.
- **Cursor** takes no tool servers.

## Access

| `access` | What the bot can do |
|---|---|
| `none` | Edits files in its workspace. **Claude** asks you (an approval poll in the room) before running a command or anything else; **Codex, Cursor and OpenCode** run commands in a sandbox that refuses what it doesn't allow |
| `ro` | As `none`, and reads the web |
| `yolo` (default) | Runs any command, with no sandbox and no questions: what most bots need to build, test and run things |

A job meant to outlive a turn (a long build, a server) needs `yolo`: in a sandbox nothing the bot
starts survives its turn. See [Questions and approvals](/help/polls) for Claude's approval polls.

## The captain

Each squad has one captain: the bot you talk to by default, which delegates to the others. **The
squad's first bot that can lead becomes captain** (Cursor bots can't). Change it with
`bot set <squad> <name> captain` or the page's **Make captain**. Captains get extra tools (`ask`,
`assign`, `cancel`, `request_member`, and `squads`, `liaise`, `request_liaison` for
[liaison](/help/liaison)) and the crew skill, which tells them how to lead. See
[Tasks and the captain](/help/tasks).

## What each agent can do here

| | Claude | Codex | OpenCode | Cursor |
|---|---|---|---|---|
| Squads' tools (`post`, `task`, `choose`, `wake`, …) | ✓ | ✓ | ✓ | — |
| Can be captain | ✓ | ✓ | ✓ | — |
| Asks before running commands (without `yolo`) | ✓ polls | sandbox | sandbox | sandbox |
| Takes your message mid-turn (📨) | ✓ | ✓ | ✓ | — |
| `!compact` on request | ✓ with `keep="…"` | ✓ | ✓ | compacts by itself |
| Reports how full its context is | ✓ | ✓ | ✓ | — |

## Stop, reset, remove, copy

| Command | What it does |
|---|---|
| `bot stop <squad> <name>` | Cancels what it's doing and the messages waiting for it. It keeps its conversation |
| `bot reset <squad> <name>` | Starts it over: a new conversation, nothing remembered. Its wakes stay |
| `bot remove <squad> <name> [keep]` | Takes it out of the squad; its unfinished tasks open again for the captain. Its conversation is erased, unless `keep`: then it stays in Tokenia as `kept-<bot>@<squad>-<time>` |
| `bot copy <squad> <name> <to-squad> [new-name]` | A new bot in another squad with the same settings, except its own workspace and being captain, and a fresh conversation. Into a squad on another Tokenia, only if that Tokenia has its agent, model and tool servers |

## Bringing in a conversation from a CLI

The admin can turn a conversation they had in an agent's own CLI into a bot:

```
bot add <squad> <name> session=<agent>:<id> [workspace=…] […]
```

Quit the CLI first: it's a hand-over. Squads has Tokenia take the conversation over if it hasn't yet;
the bot works in the folder the conversation ran in unless you give a workspace. OpenCode doesn't
record that folder, so an OpenCode conversation needs one: the bot's `workspace`, or the squad's. Squads posts a line
in the squad room saying the bot joined, with where the conversation left off in a thread under it.
Removing the bot leaves the conversation in the CLI. The page's **Add a bot** form has the same field.

## Its conversation and context

The bot's conversation fills its model's context window over time. `!context` shows how full each
bot is, and `!compact <name>` summarizes the conversation now so it has room again. See
[Long tasks](/help/long-tasks#context-and-compacting).
