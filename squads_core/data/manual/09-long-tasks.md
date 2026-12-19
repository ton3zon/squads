# Long tasks

A bot's agent runs only during a turn: when the turn ends, so does its process, with any timers or
loops it started. Squads makes long work possible around that.

## The progress message

A turn still running after 30 seconds gets a progress message from its bot, edited as it works:

- the count of steps (and failed ones, and sub-agents);
- the steps under way: `▸` a command, `✎` an edit, `🔍` a read, `🤖` a sub-agent;
- the agent's plan (`☑ 3 of 7 done; now: …`) and the last line it wrote.

It's edited only when something changed (every 8 seconds at first, once a minute after 20 minutes).
When the turn ends it becomes one line: `✓ worked 12m · 41 steps`, `⏹ stopped after…`,
`✗ failed after…`, `⏸ stopped by the usage limit after…` or `↻ cut off after…`, plus anything the
agent left running. It never pings anyone.

## Wakes: coming back later

A bot can ask Squads for a turn later with its `wake` tool, with a note saying what for:

- **once:** `after` (20m, 2h, 1h30m, 1d) or `at` (15:00, or 2026-12-15 09:00, local time);
- **recurring:** `every` (at least 5 minutes), optionally `until` a time or for a while (8h).

When it's due the bot gets a turn with `⏰ Your wake #3 went off: <note>`, in the room or the thread
it named. Wakes survive restarts. While the squad is paused they wait, and go off once when it
resumes; a recurring wake missed while Squads was down goes off once, then keeps its rhythm.

Up to 20 per bot, 30 days ahead, notes up to 500 characters. The squad's page lists them under
**Wakes**, with Cancel; bots have `wakes` and `wake_cancel`.

## Jobs longer than a turn

A bot that can run commands outside a sandbox (`access=yolo`) starts a long job (a build, a long test
run, a download) detached, with its output in a file, sets a wake to check the log, and ends its
turn. When the wake goes off it reads the end of the log and speaks up only if something changed or
needs you. In a sandbox nothing outlives the turn, so the bot runs the job within it.

For long tasks, bots work in chunks (minutes, not hours) and keep their plan and progress in a file
in the workspace (`PROGRESS.md`), so any turn can pick up where the last stopped.

## Steering

Write to a working bot in the same thread (or the main room) and your message goes into its running
turn, marked 📨. See [Talking to bots](/help/talking#writing-to-a-bot-while-it-works).

## Turns that are cut off

A turn can stop before it's done for two reasons. Either way the work carries on in a turn of its
own, which tells the agent to check the current state first and not redo finished steps.

- **Tokenia restarted mid-turn:** the bot says "↻ My turn was cut off … I'm carrying on" and goes on
  at once. Cut off a second time in a row, it stops and asks you to say when to go on.
- **The plan's usage limit:** see [Usage and limits](/help/limits#usage-limits-of-the-plans). The cut-off
  turn goes again after the reset, with its messages (and any you sent into it).

## Context and compacting

Each bot's conversation fills its model's context window as it works. When it's nearly full the
agent compacts it by itself (summarizes the older part), at a moment you didn't choose. Squads shows
how full each bot is and lets you compact on purpose.

- **`!context [name]`** shows each bot's fill as a bar:
  `cap · claude-opus: ▓▓▓▓▓▓▓▓▓░ 90% (180k of 200k tokens) · !compact frees room`.
  It asks Tokenia, so use in a terminal counts too. Only reads; costs nothing.
- **At 85%**, the room hears it once: "📦 @cap's context is 90% full …". Again only after it has
  dropped below 85%.
- **`!compact <name> [keep="…"]`** summarizes the bot's conversation now, after what it's doing. The
  room is told the result: "🗜️ Compacted @cap's conversation: 180k → 20k tokens of 200k".
  `keep` says what the summary must keep (Claude only). Cursor can't compact on request.
- **On the page,** each bot shows a gauge under its agent.
