# Commands

Commands go in your **control room**, bare or with `!` (`squad list`, `!squad list`), or in a
**squad's room** with `!` in front and without the squad's name (`!bot list`, `!squad pause`).

## How they're read

- Words are separated by spaces; a value with spaces goes in quotes: `about="the company site"`.
- Settings are `key=value`. An empty value (`role=`, `chain=`) clears a setting, or puts a limit back
  to its default. A bot's `agent` and `access` can't be cleared, and `model=` keeps its model.
- `captain` and `keep` are flags: just the word.
- In a squad's room only commands starting with `!help`, `!bot`, `!squad`, `!usage`, `!cost`,
  `!context`, `!compact` or `!liaison` are taken as commands. Any other message is for the bots.
- `!help` (or `help`, or `?` in the control room) shows the list below, with a link to this manual.

## The list

This is the list `help` gives in the chat, filled in from Squads itself:

<!-- commands -->

## In a squad's room

| In the control room | In squad `web`'s room |
|---|---|
| `squad show web` | `!squad show` |
| `squad set web on_limit=continue` | `!squad set on_limit=continue` |
| `squad pause web` | `!squad pause` |
| `bot add web dev agent=codex` | `!bot add dev agent=codex` |
| `bot list web` | `!bot list` |
| `bot stop web dev` | `!bot stop dev` |
| `usage web` | `!usage` (or `!cost`) |
| `context web` | `!context` |
| `compact web dev keep="the API plan"` | `!compact dev keep="the API plan"` |
| `liaison open web api` | `!liaison open api` |

In a room, `!squad list` lists all your squads and `!bot list <squad>` another squad's bots. Commands work in a paused squad's
room, so `!squad resume` can lift a pause.

## What the page does instead

Deleting a squad and deleting old messages are on the [Squads page](/help/page) only, where you
confirm them; managing accounts is too, since it takes the admin password, which never goes through
the chat.
