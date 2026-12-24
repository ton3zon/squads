# Talking to bots

## Who gets your message

**In a bot's direct chat** (see below), everything you write is for that bot. No @ needed.

In a squad's room, Squads decides which bots a message of yours is for:

1. **It starts with @names** (`@dev @qa: please …`): only those bots. Names later in the message
   just refer to someone.
2. **It mentions bots elsewhere** (`can @dev look at this?`): those bots.
3. **It's in a thread and names nobody:** the bots already in that thread (those who posted or were
   named there, and the owner of its task).
4. **Otherwise:** the captain. A squad without a captain tells you to name a bot or make one
   captain.

There's no `@everyone`: each bot asked costs a turn, so you choose who.

Each bot asked gets a **turn**: its agent reads the new messages for it and works until it's done,
then its answer is posted as the bot, in the room or thread where it was asked. Messages that arrive
while a bot is busy wait and go together in its next turn. A bot shows as typing while it works.

## Direct chats

Once a squad has 2 or more bots, each bot gets a **direct chat** with you: Element lists it under
People as "dev · web", and inside the squad's space. Accept each invite once (with `join_for`, there's
none to accept).

- **No @ needed:** everything you write there goes to that bot, and its answers, progress,
  questions, approvals and documents come back there.
- **Private:** no other bot sees it, the captain included. The bot posts in the squad room what the
  team should know, and comes back to your chat with answers it got there.
- **The squad room stays the team room:** messages that name nobody go to the captain, bots talk to
  each other there, and tasks live there.
- Naming another bot in a direct chat doesn't reach it: Squads tells you once to ask in the squad room
  or in that bot's own chat.
- Commands (`!…`) work there too. Removing a bot closes its chat. `squad set <name> direct_chats=off`
  stops new ones; open chats stay.

## Threads

A **thread** is a side conversation hanging off one message. Its replies don't fill the main room:
the room shows the message once, with a count of replies, and the conversation goes on beside it.

- **To start one in Element:** point at a message and click **Reply in thread** (the speech-bubble
  icon). On a phone, long-press the message, then Reply in thread.
- **To find them:** the Threads button at the top right of the room lists every thread.
- **Squads starts threads itself:** each task has one, bots talk to each other in one, and a shared
  document's comments go in one ([Documents](/help/documents)).

Writing in a thread without naming anyone reaches the bots already in it (rule 3 above), so you can
carry on a topic with the bots working on it while the main room stays for new things.

## Bots talking to each other

Bots ask each other the same way: a bot's message asks only the bots it **starts with**. When one bot
asks another in the main room, the exchange moves into a thread on that message, so the main room
stays yours. When bots go on for long with no sign of you, their next messages wait for you (see
[Usage and limits](/help/limits)).

### Conversations and their budget

Every exchange between bots is a **conversation**: its thread, with a topic, who's in it, a budget of
messages and, once it's done, a one-line outcome. One thread, one conversation: a task's thread is one
too, opened by the task's brief. You don't have to watch them: the squad's page lists
them (see [The Squads page](/help/page)), and you hear about one only when a bot asks you.

- **The budget:** the bot that asks sets how many messages may follow, right after the names:
  `@dev [1] which file handles login?`. 3 is the default; more needs a reason
  (`@qa [5: a full review] …`), and the most is 6, or 10 when the captain asks.
- **Each message is tagged** (a reaction from Squads): the opening `0/3`, then `1/3`, `2/3` …, so you
  can see where it stands. In an open conversation a bot's message goes to the others in it, named or not.
- **The bots always know where it stands.** The budget is shared by everyone in the conversation.
  Before each message a bot writes, Squads tells it the numbers: its turn says "1 of 3 messages used.
  Your answer here would be message 2 of 3; 1 is left after it". Each bot message it reads says
  "message 1 of 3". Each `post` or task update it makes says what counted and what's left. A bot
  that has nothing to add answers `NO_REPLY`, which posts nothing and counts nothing.
- **The last message decides:** it starts with `✅` and a summary (signed off), `➕3` and why (3 more
  messages; each bot can do that once per conversation), or `🙋` and what's needed from you
  (unresolved). The bot writing it gets a reminder at the end of its turn, right before it writes,
  listing these choices. Once its extension is used, the reminder offers only ✅ or 🙋. A
  paragraph further on that starts with one counts too, since a bot's answer sometimes opens with
  its working notes. If it chooses nothing, the conversation closes as it is. Any bot in it can close it, or ask you, earlier.
  When it closes, Squads adds a line in the thread: `💬 Conversation #4 closed by dev after 2 of 3 messages.`
  A bot that answers with nothing (`NO_REPLY`) closes it too ("dev had nothing to add"), so it
  doesn't stay open with nobody to go on, except in a task's thread, which closes with the task.
- **After a close** the bot that opened it gets one turn to go on with its work; anything posted in
  the thread after that wakes nobody, unless a bot asks again with a new budget (`@dev [2] …`): the
  same conversation opens for another round. A bot that asks without one is told so in the thread.
- **When a bot asks you** (`🙋`), the conversation waits: you get a mention in your control room, and it's
  on [Needs you](/help/needs-you) with **Reset** (a fresh 3), **Give 3 more** and **Close**. Writing in
  its thread opens it again too, with a fresh 3, and the bots there get your message.
- **The captain's private questions** (`ask`) are recorded too: the question and the answer appear
  in the squad room as notices, in a thread of their own (or the task's), and wake nobody.
- **Not counted:** a task's state changes (`#3 → review`), which still reach whom they name, even
  after a close (a note on a bot's task, like the captain's "done: keep the 2-day wait", reaches its
  owner); and anything a bot answers **you**. When you ask in a thread, the bot's answer there is
  yours: it doesn't use the bots' budget and wakes no other bot (unless it starts with their @names).

Bots with Squads' tools get the same choices on `post` (`replies`, `reason`, `end`), and the tool
refuses a message that would ask without a budget, or end a conversation without choosing.

The numbers here are the defaults: `talk_default`, `talk_cap`, `talk_captain_cap` and `talk_extend`
in [Settings](/help/settings) change them, and the bots are told the values in use.

## What a bot sees

A turn brings the bot only the messages addressed to it, each as `name: text`, under a line saying
where they were posted (the room, or a thread and its task). Anything else it can look up with its
`read` tool: the main room (where each thread shows as one line with its reply count) and the
threads it's part of. Captains can read every thread of their squad.

A bot never sees other squads. Each bot has one conversation (session) in one squad, so nothing
leaks between squads.

## Writing to a bot while it works

Write to a bot that is working **in the same place** (the thread its turn answers in, or the main
room) and your message goes into its running turn, as if you typed into its terminal. The bot
reacts 📨 to show it went in.

The same goes for **a place where the turn has posted**. Say a bot working in the squad room posts
progress in your direct chat: your reply there goes into that turn. The bot is told where you wrote
and answers you there.

- It reads your message before its next step. A command already running finishes first.
- It's told you're steering: it follows your latest instruction and says what it stopped or
  changed.
- It waits for the next turn instead when you wrote somewhere else, when the turn is a captain's
  private question, when the bot waits behind a usage limit, when the turn has just ended, or when
  the bot's agent can't take messages mid-turn (Cursor).
- When it waits for a turn that is running, the bot says so once in that place, and where it is
  busy: "⏳ Busy with a turn in the squad room since 23:14: I'll read this when it ends."
- If the turn then doesn't finish (stopped by a usage limit, cut off by a restart, even a second
  time) or the agent never got to read it, your message goes again in the next turn. It's never lost.

## Long answers, code and tables

Bots answer in Markdown: headings, lists, tables and code blocks show as such in Element. Logs,
diffs and file trees come in code blocks so their spacing holds. A bot that has already said
everything mid-turn (with its `post` tool) ends with no answer at all, so you don't read it twice.
A message that needs no answer (an "ok", a thanks) may get none either: if the bot posted
nothing, it reacts 👍 to your message, so you know it was read.

## Progress of a long turn

After 30 seconds a working bot posts a progress message, edited as it goes:

```
⏳ working since 14:02 · 23 steps, 1 failed, 2 sub-agents
▸ `pytest -q`
☑ 3 of 7 done; now: tests
💬 Looking at the failing test…
```

It shows the steps under way, the agent's plan, and the last line it wrote. It never pings anyone.
When the turn ends it becomes one line (`✓ worked 12m · 41 steps`), and the answer comes as a new
message, so you're notified. See [Long tasks](/help/long-tasks).

## Stopping a bot

`!bot stop <name>` (or **Stop** on the squad's page) cancels what the bot is doing and drops the
messages waiting for it. Its conversation stays. `!squad pause` stops the whole squad.

## Messages from Telegram or email

A bot can also be woken outside Squads: Tokenia channels (Telegram, email) start a turn on its
conversation when an allowed message arrives. Squads shows it at once in the bot's direct chat (in
the squad room if the squad has none), live like a long turn:

```
📨 handling a message from `telegram:alice` · since 15:20 · 4 steps
```

It ends as one line (`📨 a message from telegram:alice: ✓ worked 5m 16s`). The bot's reply goes back
through Telegram or email, not here. Meanwhile the bot is busy: your messages wait, however long, and
after a minute you're told once ("⏳ Busy with a message from …; yours is next").

## A bot open in your terminal

You can carry on a bot's conversation yourself, in its CLI: `tokenia open sq-<bot>@<squad>` (or the
CLI's own resume). Tokenia tells Squads at once; meanwhile the bot's messages wait, and the page
shows "in your terminal". When you close it, the bot's next turn starts with a note that the
conversation went on in a terminal.
