# Changelog

## Unreleased

- Bots may message each other 50 times (before: 8) with no sign of you. Past that, their next messages
  wait and none is lost; it's on Needs you, and anything you do in the squad, direct chats included,
  passes them on.
- A file you delete in Element is deleted from the squad's files too.

## 0.1.0 (2026-12-19)

The first public version.

- Squads with captains, tasks, polls, documents, long tasks with live progress, and the Needs-you list.
- Bots talk to each other within message budgets; the governor pauses a squad that runs away.
- Liaison rooms between linked squads.
- Plans' usage limits: bots wait until a limit resets, then carry on when you write to them, or by
  themselves.
- Accounts for the people you let in, each limited to the Tokenias you choose.
- More than one Tokenia, including one run as another Linux user.
- The Squads page, as an Element widget or in a browser, and the manual at `/help`.
- The `squads` command: `up`, `install`, `status`, `logs`, `backup`, `down`, `uninstall`; installs
  with pipx. The Matrix stack's images are pinned.
