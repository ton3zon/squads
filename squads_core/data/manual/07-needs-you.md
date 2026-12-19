# Needs you

Everything waiting on you, across all your squads, in one list. It's in two places:

- **Pinned in your control room** (📌 Needs you). Squads keeps it up to date by editing it, so it never
  notifies you by itself. Each line has an **open** link to the message it's about.
- **The Squads page, under Needs you,** with a count on the tab and buttons for what can be done there.

An item leaves the list by itself once it's dealt with, wherever you dealt with it.

## What's on it

| Item | When | On the page |
|---|---|---|
| ⏰ **A quiet turn** | A bot's turn has shown no activity (no text, no step begun or finished) for 15 minutes. The line says what it's doing, such as a command that may never end (`npm run dev`) | **Stop** |
| 🔐 **An approval** | A bot waits for you to allow something ([Questions and approvals](/help/polls)) | |
| ❓ **A question** | A bot asked with a poll and nobody answered it yet. A question stays open after the bot moves on: a late answer still reaches it | **Dismiss** closes it without an answer |
| 🙋 **A conversation that asks you** | Bots in a conversation couldn't conclude and asked you ([Conversations](/help/talking)). It waits until you answer in its thread or act here | **Reset** (a fresh 3 messages), **Give 3 more**, **Close** |
| 📄 **A document** | A bot shared it for you to read ([Documents](/help/documents)) | **Dismiss** if you've read it and have nothing to say |
| ⛔ **A blocked task** | A task is stuck, whoever opened it: the line says who's blocked and why, since what it needs may be yours to give | |
| 🙋 **A request for a bot** | A captain asked for a new member. It goes once a bot joins that squad | **Dismiss** |
| ⏸️ **A paused squad** | Its limits paused it, or you did | **Resume** |
| 💤 **An idle task** | A task has waited 2 hours on a bot with nothing running, queued or due for it: assigned or working, on its owner; in review, on the bot that gave it out. Squads first reminds that bot once by itself ("⏰ Squads reminded …" in the task's thread); it's listed here only if that didn't move it | **Ask how it's going** sends that bot a message in the task's thread |
| 🖥 **A bot in your terminal** | You opened its conversation with `tokenia open`; its messages wait until you close it | |

A task in review waits on the bot that gave it out (only bots open tasks): if it sits there, it shows up as
an idle task.

## The quiet-turn alert

The first time a turn goes quiet, Squads also tells you in your control room, with a mention, once
per turn. It doesn't stop anything itself: a long build or a big download is quiet too. If the bot is
stuck, stop it from the page or with `bot stop <squad> <bot>`.

Turns that are waiting for your answer to a poll aren't called quiet: the question is on the list.
