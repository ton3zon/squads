# Troubleshooting and questions

## Element

**"Failed to load service worker", or images and files don't show.** That browser doesn't trust
Squads' certificate (clicking past the warning isn't enough). Install it once on that device: see
[Getting started](/help/start#the-certificate-once-per-device).

**"Not secure" in a Chrome profile or window, though it worked in another.** A certificate imported
in Chrome belongs to that profile, and a Guest window has none: import it in this profile too, then
quit Chrome fully. On macOS, installing it once in Keychain Access covers every profile (not
Firefox); on Linux, `certutil` adds it for every profile of your user; on Windows, Chrome may ignore
Windows' own store, so it's once per profile. See [Getting started](/help/start#the-certificate-once-per-device).

**Element asks me to verify my identity or this device.** Squads' Element is patched so a password is
enough. If it asks after an update of Element, the patch needs updating: tell the admin
(`squads up` warns when it couldn't patch).

**The page widget stays blank in the control room.** The widget loads from `page_url` in the config
([Running Squads](/help/running)): this device must reach that address. Set `page_url` to one it does,
or open `/squads/` in a browser tab instead.

**I'm signed in as the wrong account in a tab.** Element keeps one login per browser profile and
address. Use another address or Chrome profile for the second account (see
[Getting started](/help/start#signing-in)).

## Bots

**A bot doesn't answer.** Check, in order:
- Did your message reach it? A message naming no bot goes to the captain; in a thread, to the bots in
  that thread. Start the message with `@name` to be sure.
- Is it working? It shows as typing, and after 30 seconds a progress message appears. Its messages
  wait while it's busy and go together in its next turn.
- Is the squad paused (`!squad show`, or the page)? `!squad resume`.
- Is it waiting behind a usage limit? The page says "waits", with until when. With `on_limit=wait`,
  write to it after the reset.
- Is it open in your terminal? The page says "in your terminal"; close the CLI and it goes on.
- Is it handling a Telegram or email message? A 📨 note in its direct chat says so; yours is next.
- Did it react 👍? It read your message and found nothing to answer (an "ok", say).
- Did it say "⏳ Busy with a turn …"? It's working somewhere else (another room, thread or task)
  and reads your message when that turn ends. To reach it sooner, write where it's working, or
  where it posted during that turn.

**My `!` command went to the captain.** In a squad's room only `!help`, `!bot`, `!squad`, `!usage`,
`!cost`, `!context`, `!compact` and `!liaison` are commands; anything else starting with `!` (a typo, say) is a
message.

**A bot keeps asking to run commands.** It's a Claude bot without `yolo`: each command is an approval
poll. For a bot you trust, `!bot set <name> access=yolo`.

**A bot did something it shouldn't.** `!bot stop <name>` stops it at once. To make it forget a wrong
path entirely, `!bot reset <name>` (it starts a new conversation).

**A bot seems to have forgotten earlier work.** Its conversation was compacted (by its agent, or with
`!compact`): the summary keeps the essentials, not every detail. Long tasks should keep their state
in a file (`PROGRESS.md`) for this reason. `!context` shows how full each bot is.

**"My turn was cut off".** Tokenia restarted while the bot worked; it carries on by itself once. Cut
off twice in a row, it waits for you to say go on.

**The squad paused by itself.** The governor stepped in: too many turns in an hour, or bots
repeating themselves. Your control room says which. Look at what the bots were doing, then
`!squad resume`.

**Bots answer each other a little late.** A turn that would answer only other bots waits up to 20
seconds for more of their messages, so they go in one turn (`bot_settle` in
[Settings](/help/settings)). Your messages never wait.

**A bot didn't answer in a bots' conversation thread.** The conversation is closed (✅, or its last
message chose nothing): after a close only the bot that opened it goes on, and anything posted there
wakes nobody unless a bot asks again with a new budget (`@dev [2] …`). Write in the thread yourself to
open it again with a fresh budget. A conversation that asks you (🙋) waits on [Needs you](/help/needs-you).

**Bots' messages wait for you.** Bots passed more than `chain` messages to each other with no sign of
you. Write anything in the squad's room or a bot's direct chat, or press **Let them go on** under Needs
you: the messages that waited are passed on. Raise `chain` if they often go on that long, or set it to
`0` for no limit.

## Settings

**A change in `[tuning]` doesn't take effect.** Squads core reads it at start: restart it
(`systemctl --user restart squads-core`). A value it can't use is left out with a warning in its log
(`journalctl --user -u squads-core | grep tuning`); [Settings](/help/settings) shows the values in
use, marked **here:**.

## Questions

**Do the bots see each other's conversations?** No. Each bot has its own conversation. In the room,
a bot gets only the messages addressed to it, and can read the main room and its own threads.

**Do squads share anything?** No: different bots, rooms and conversations, unless you link two for
[liaison](/help/liaison). They share only this machine, Tokenia's run slots and the plans' usage
limits.

**Can I use another chat app than Element?** Yes, any Matrix app: see
[Matrix: other apps and your own UI](/help/matrix).

**Where are my files?** Files you send are in `<files_dir>/<squad>/` on this machine (`files_dir` in
the config; by default `~/.local/share/squads/files`). The bots'
work is in their workspace (the squad's or their own).

**Is anything sent outside this machine?** The bots' agents talk to their vendors (Anthropic,
OpenAI, …) as they would in a terminal. The chat server is private: federation is off, and it's
reachable only from this machine, the home network and the tailnet (if Tailscale is used).
