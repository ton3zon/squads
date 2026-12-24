# Squads

A **squad** is a team of bots with its own room, workspace, tasks and limits. Every squad belongs to
one account, and only that account sees and runs it. Squad names are unique across all accounts.

## Opening one

```
squad open <name> [workspace=…] [about="…"] [tokenia=…]
```

- **name:** letters, digits and `-`, up to 32 characters, starting with a letter or digit. It's shown as you write it (`WebApp`) and works in any case (`webapp`, `WEBAPP`): two squads can't differ only in case. It names the room and the space in Element; their addresses use the lowercase form (`#webapp-squad`). `squad set <name> name=WEBAPP` (or Settings on the page) changes only how it's written. Not taken: names ending in `-squad` or starting with
  `squads-control` (room addresses Squads uses), and the words `captain`, `confirm` and `keep`.
- **workspace:** the folder the bots work in, a full path on this machine (or `~/…`). Without one,
  Squads makes a folder for the squad. A bot can have a workspace of its own instead.
- **about:** one line on what the squad is for. Every bot sees it.
- **tokenia:** which Tokenia its bots run on, when Squads has more than one ([Tokenia](/help/tokenia)).
  Without it, the primary one. If that Tokenia has a root folder, the squad's files and default
  workspace are under it. Folders you give may be elsewhere if that Tokenia can reach them (a bot taken
  over from its own folder, say); Squads notes the ones outside the root.

Squads creates a Matrix space with the squad's room in it and invites you. If Squads joins rooms for
you (`join_for`, see [Running](/help/running)), you're already in them: no invite to accept. Only
Squads adds rooms to the space, so Element doesn't offer to.

## Its room

- **The main room** is for you and for starting things. A message that names no bot goes to the
  captain.
- **Threads:** each task has one, and when bots ask each other something the exchange moves into a
  thread on that message, so the main room stays readable.
- **The task board** is a message pinned at the top, kept up to date by Squads.
- **Commands work here too**, with `!` in front and without the squad's name: `!bot list`,
  `!squad pause`, `!usage`, `!context`. See [Commands](/help/commands).

## Settings

```
squad set <name> [about=…] [workspace=…] [chain=50] [turns_per_hour=60] [on_limit=wait|continue] [direct_chats=on|off] [tokenia=…]
```

| Setting | What it does |
|---|---|
| `about` | One line on what the squad is for |
| `workspace` | Where its bots work (a bot's own workspace overrides it) |
| `chain` | How many bot-to-bot messages may pass in a row with no sign of you (50 by default). Past it, the next ones wait until you're back, and [Needs you](/help/needs-you) says so. `0` = no limit |
| `turns_per_hour` | Bot turns per hour. Over it, the squad pauses. `0` = no limit |
| `on_limit` | When a Claude or Codex plan's usage limit resets: `wait` (the default) means bots that were cut off wait for you; `continue` means they carry on by themselves |
| `tokenia` | Which Tokenia its bots run on, of those your account may use. It changes only while the squad has no bots, since their conversations live in a Tokenia |
| `direct_chats` | `on` (the default): once the squad has 2 or more bots, each bot gets a direct chat with you ([Talking to bots](/help/talking)). `off`: no new ones; open chats stay |

The same settings are on the squad's page under **Settings**. See [Usage and limits](/help/limits).

## Pausing and resuming

```
squad pause <name>
squad resume <name>
```

A paused squad starts no turns, and its running turns are stopped. The bots keep their conversations
and the room stays open, but messages sent meanwhile aren't saved up for later. Wakes due during the
pause go off once when it resumes. `!squad resume` works in a paused squad's room. A squad paused for
`turns_per_hour` starts counting afresh when you resume it, so it doesn't pause again at its next turn.

Squads pauses a squad itself when the governor steps in (too many turns in an hour, or bots repeating
themselves); you resume it the same way.

## Deleting

Deleting is on the Squads page only (a squad's page → **Delete this squad**): you type the squad's
name to confirm. It:
- ends the bots' sessions and erases their conversations in Tokenia (unless you tick **Keep its bots'
  conversations**: then each is kept in Tokenia as `kept-<bot>@<squad>-<time>`);
- removes the bots, tasks and turns, Squads' copies of its documents, the squad's files folder, and
  its workspace if Squads made it (a workspace you gave it is left as it is);
- deletes the messages of its room, its space and its bots' direct chats at once; the rooms and their
  files leave the server with the next clean-up (see [Old messages](#old-messages)).

Element then lists the room and space as ones you were removed from, until you pick **Forget**. A
new squad can take the same name.

## Old messages

A long-running squad's room grows. **Delete old messages** on the squad's page keeps the latest N
messages (50 by default) with their threads, the task board, and the threads of open tasks and of
conversations between bots still open or waiting for you, and deletes the rest, files included. Each
of the squad's bots' direct chats with you keeps its own latest N the same way.

Deleted messages' text is gone at once. The empty rooms and the files leave the server's storage
with the next server clean-up, which needs the admin's password: it runs with the admin's next change
on the Accounts tab, or from its **Clean up the server** button.

**Which files go:** the ones you, the squad's bots or Squads uploaded. Matrix keeps a file once and
lets messages point to it, so a message that only points to someone else's file (forwarded from
another room, say) leaves that file where it is, and so does a file still shown in another room
Squads has (another of your squads, a liaison room). Squads asks the server who uploaded each file;
if it can't tell yet, it keeps the file and asks again at the next clean-up.

## Files you send

Files and images sent in a squad room are kept in a folder of the squad's on this machine,
`<files_dir>/<squad>/` (`files_dir` in the config; by default `~/.local/share/squads/files`), private
to you (shared with that Tokenia's Linux user, for a squad on a Tokenia with a root). Every bot of the
squad can read them. The `.squads-files` file in it marks the folder as Squads' own: only a folder
with that mark is deleted with its squad.

- **A file sent alone** goes with your next message in the same room or thread (within 30 minutes).
- **A file with a caption** goes at once, to whoever the caption addresses.
- The bot gets a line like `[file: report.pdf, 2 MB, at /home/…/report.pdf]` and opens it with its
  own tools. Files over 50 MB aren't passed on.
- **Sent one by mistake?** Delete its message in Element (**Remove**). Squads deletes its copy from the
  squad's files folder, and the file leaves the server with the next server clean-up (see
  [Old messages](#old-messages)). If no bot has had it yet, it goes to nobody, and a bot reading the
  room later sees neither the deleted message nor Squads' note about it. A bot that has
  had it can't unread it, but it's told at its next turn that you deleted it, to leave it out of its
  work.
- **A file sent alone that waits more than 30 minutes** goes to nobody: Squads deletes its copy
  when you next write there (its message stays in the room).

Bots send files back with their `post_file` tool: images show in the chat, Markdown files as shared
documents, other files as downloads, up to 50 MB. A file comes from the bot's workspace, its extra
folders or the squad's files folder. For another account's squad on a Tokenia that runs as another
Linux user, only that user's own files and the squad's files folder (Squads reads as your user, so it
won't read for a bot what the bot couldn't).
