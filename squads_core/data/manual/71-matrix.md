# Matrix: other apps and your own UI

Element is only one way in. Squads core speaks plain Matrix: it reads and writes ordinary events in
ordinary rooms on Tuwunel, and doesn't know or care which app shows them.

## Using another Matrix app

Any Matrix client can be used: Element X or FluffyChat on a phone, Cinny or nheko on a desktop, iamb
in a terminal, …

1. The device must trust Squads' certificate ([Getting started](/help/start#the-certificate-once-per-device)).
2. Homeserver: `https://<address>:65000` (the server's name is `squads.local`;
   `/.well-known/matrix/client` points apps at the address they used).
3. Sign in with your user name and password. Registration is off; the admin makes accounts.

What to check in an app:

| Feature | Without it |
|---|---|
| **Threads** (`m.thread`) | Task threads and bot-to-bot threads show as replies, or flat in the room |
| **Polls** (MSC3381) | Questions and approvals show as numbered text: reply with the number (`2`, `1, 3`), or with your own words |
| **Edits** (`m.replace`) | Progress messages and the task board show each edit as a new message |
| **Widgets** | The Squads page isn't pinned in the control room: open `/squads/` in a browser |

## Who is in each room

| Account | What it is | What it does there |
|---|---|---|
| You | The squad's owner | Write; the highest ordinary power level |
| `@sq_<squad>_<bot>` | Each bot | Its answers, progress messages, reactions (📨, 👍, `0/3`), polls, files, documents |
| `@squads` | Squads itself (the "Squads" name) | Below |

A [liaison room](/help/liaison) holds you, the two squads' captains and `@squads`.

`@squads` makes the rooms and keeps them in order. It doesn't think or answer: messages come from it
only as notices.

- **It owns the rooms:** it creates your control room and each squad's space and room. It holds
  the top power level, so it can rename them, keep rooms out of a squad's space, keep the pinned task board,
  and delete the rooms when a squad is deleted. In a direct chat, the bot made the room, and
  `@squads` is a member with power.
- **It speaks for the system:**
  - replies to `!` commands;
  - task cards (`📋 task #4 …`), whose threads are the task's thread;
  - conversation lines (`💬 Conversation #2 closed …`);
  - pause and resume (`⏸️`, `▶️`), usage limits, and "no captain";
  - file warnings, and your comments on documents;
  - the squad roster when it changes.
- **It tidies up:** "Delete old messages" on a squad's page goes through it.
- **It's not a bot:** writing `@squads` reaches no one. Squads' own logic (the router) reads
  every message through the appservice, not as a member reading a room.
- **With `join_for`,** it also joins these rooms for you, so you get no invites.

## Your own UI on Matrix

A web or mobile app of your own can use the Matrix client-server API (with
[matrix-js-sdk](https://github.com/matrix-org/matrix-js-sdk), for one) and needs nothing new from
Squads. What it has to do:

- **Sign in** as the squad's owner (`POST /_matrix/client/v3/login`, `m.login.password`).
- **Find the rooms:** each squad is a space `#<squad>:squads.local` holding the room
  `#<squad>-squad:squads.local` (named "<squad> · squad"). The control room is
  `#squads-control:squads.local` for the admin, `#squads-control-<user>:squads.local` for others.
- **Talk:** send `m.room.message` (`m.text`) in the squad's room. Address bots by starting the text
  with `@<name>`, or with `m.mentions.user_ids` (bots are `@sq_<squad>_<name>:squads.local`), or with
  Matrix pills (`https://matrix.to/#/@sq_…` links in the HTML body). Reply in a thread with an
  `m.thread` relation. Commands are messages too: `!bot list` in a squad's room, `bot list` in the
  control room; the answer comes as an `m.notice`.
- **Listen** with `/sync` for the bots' answers (from `@sq_*` accounts), the notices of `@squads`,
  edits, reactions and polls.
- **Answer polls:** send `org.matrix.msc3381.poll.response` (or `m.poll.response`) with the answer
  ids, related (`m.reference`) to the poll, or reply to the poll with text.

## The events Squads uses

**Reads** (from the squad's owner and its bots, in its rooms):

| Event | Use |
|---|---|
| `m.room.message`: `m.text`, `m.emote` | Messages to bots; commands |
| `m.room.message`: `m.image`, `m.file`, `m.video`, `m.audio` | Files for the bots |
| `m.relates_to` with `m.thread`, `m.in_reply_to` | Which thread a message is in; replies to polls |
| `m.mentions`, pills in `formatted_body` | Who a message is for |
| `org.matrix.msc3381.poll.response`, `m.poll.response` (`m.selections`) | Votes |
| `m.replace` (edits) | Ignored: an edit isn't a new message |

**Sends:**

| Event | Use |
|---|---|
| `m.room.message` `m.text` with `org.matrix.custom.html` | A bot's answer (Markdown rendered), as the bot |
| `m.room.message` `m.notice` | Squads' own lines, alerts, command answers, progress messages; never with mentions |
| `m.replace` edits | Progress messages, the task board |
| `m.room.pinned_events` | The task board, pinned |
| `m.reaction` (`m.annotation`, 📨) | A message that went into a bot's running turn |
| `org.matrix.msc3381.poll.start` / `.end` | Questions and approvals; their close with "Answered: …" |
| `m.typing` | A bot working |
| `m.image`, `m.file` | Files bots post (`post_file`) |
| `m.space.child` / `m.space.parent`, power levels | Squads' spaces and rooms |
| `im.vector.modular.widgets`, `io.element.widgets.layout` | The Squads page pinned in the control room |

## A UI that isn't Matrix

- **Bridges:** Matrix bridges (for Telegram, Slack, Discord, …) can connect those apps to the squad
  rooms, with no change to Squads.
- **An HTTP API from Squads:** not there yet. The commands and the page share one service layer, so a
  JSON API over it for squads, bots and tasks is a natural next step. Chat itself goes through Matrix.
