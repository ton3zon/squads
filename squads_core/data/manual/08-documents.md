# Documents

For anything longer than a screen (a plan, a design, a report), a bot can **share a document**
instead of posting it as a message. You read it on the Squads page, comment on the parts you mean,
and approve it when it's right.

## What you see

A card in the chat, posted by the bot:

> 📄 **Plan: per-bot tools** · v1
> _Storage · The page · Element_
> [Read it and comment](#)

The link opens the document on the Squads page (in Element it opens in your browser). Every squad's
documents are also on its page, under **Documents**.

In Element you can keep them beside the chat: once a squad has a document, its room has a
**Documents** extension. Open Room info › Extensions › Documents, and it stays in the right-hand panel
of that room.

## Commenting and approving

- **On one part:** point at a heading, a paragraph, a list or a table and click 💬. Your comment goes
  with that part quoted, so the bot knows what you mean.
- **On the whole document:** the box under it.
- **Approve** tells the bot to go ahead with it.

Comments and approvals appear in the document's thread in the chat, and reach the bot that shared it
as a message from you. You can also just reply in that thread: it reaches the same bot.

## Versions

When the bot revises the document, a new card **v2 · what changed** appears in the same thread.
The page shows every version, and **What changed since v1** shows the lines added and removed.

## On your Needs you list

A document waits on your Needs you list until you comment on it, approve it, or dismiss it. A new
version puts it back.

## For each agent

- **Claude, Codex and OpenCode bots** share with their `share` tool, or by posting a Markdown file.
- **Cursor bots** have no Squads tools: they share by starting their answer with a line
  `📄 <title>`. Any bot can do that too.

Comments reach every agent the same way. Squads keeps each version in its own data folder, out of
the bots' reach, and puts a copy in the squad's files folder, under `docs/`, so bots can read earlier
ones. The page always shows Squads' own copy: a bot changing its copy changes nothing you read.
