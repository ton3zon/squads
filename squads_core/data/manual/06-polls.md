# Questions and approvals

When a bot needs you to decide something, it asks with a **poll** in the room (or in the thread its
turn answers in), posted as the bot. Only the squad's owner can answer.

## Answering

- **Vote** for an option, or
- **reply to the poll** (Element: hover the poll → Reply) in your own words. A reply of option
  numbers, like `2` or `1, 3`, picks those options (counting from the top), and an option's exact
  words pick it; anything else goes to the bot as you wrote it. When the options are numbers
  themselves (1, 2, 4, 8), a number is the option, not its place.

Once answered, the poll closes with "Answered: …". Apps without polls show the question as numbered
text, and replying with numbers works there too.

## A bot's question (`choose`)

A bot with tools asks with `choose`: a question and 2 to 10 options.

- **It waits up to 10 minutes** in its turn. If you answer later, your answer reaches the bot as a
  message (`(your question "…") <answer>`) and gives it a new turn; meanwhile it carries on with what
  doesn't depend on it, or ends its turn.
- **Several picks** (`multi`): Element lets a vote pick one option, and each click replaces the last.
  Such a poll says "Several? Reply to this poll with their numbers…": reply `1, 3`. A click alone
  counts 15 seconds after your last one, so you can still change your mind.

## Claude's own questions

Claude sometimes asks with its built-in question tool. Squads turns each of its questions into a poll
the same way ("Red — warm", "Blue — cool"). A question with nothing to pick shows "(reply to this
poll with your answer)" and Skip: reply with your answer (a vote for the first option is ignored).

## Approvals (Claude without `yolo`)

A Claude bot with `access` `none` or `ro` asks before it runs a command, or does anything beyond
editing files in its workspace:

> **May I run this command?**
> `npm test`
> (Run the test suite)
>
> ○ Allow  ○ Deny

- **Allow** runs it; **Deny** refuses it.
- **No answer within 30 minutes** is a no, and the poll closes. A vote after that says it came too
  late: ask the bot again.
- **Replying in your own words** is a no too, and the bot reads what you wrote: "no, run only the
  unit tests" steers it.
- A "no" is final for that request: the bot is told not to ask again for the same thing.

Codex, Cursor and OpenCode bots don't ask: outside `yolo`, their sandbox allows or refuses by itself.
If approvals get in the way of a trusted bot, give it `access=yolo`.

## After a restart

Open polls are kept by Squads, so an answer after a restart still reaches the bot (or, for an
approval, says it came too late).
