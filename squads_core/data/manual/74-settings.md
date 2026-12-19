# Settings: Squads' numbers

Every wait, limit and default that shapes how Squads behaves can be changed, in the `[tuning]` table
of Squads core's config (`core.toml`, where `SQUADS_CONFIG` points; see [Running it](/help/running)).
Anything you don't set keeps its default; the numbers the other chapters give are these defaults.
For example:

```toml
[tuning]
bot_settle = 30        # seconds a turn answering only bots waits for more of their messages
talk_default = 2       # a conversation's budget when the opener sets none
stall = 1800           # 30 minutes without activity before a turn is called quiet
```

- **Restart Squads core** after a change (`systemctl --user restart squads-core`): it reads them at start.
- **A value it can't use** (an unknown name, a word instead of a number, a decimal where a whole number
  goes, a negative number, or 0 where 0 makes no sense) is left out, with a warning in its log (`journalctl --user -u squads-core`), and
  the default stays.
- **Times are in seconds**, unless the list says otherwise.
- **A squad's own limits** (`chain`, `turns_per_hour`) are set per squad with `squad set`. The values
  here are the defaults for squads that set none.
- **Settings that must agree** are checked together: `talk_default ≤ talk_cap ≤ talk_captain_cap`,
  `typing_refresh` below `typing_timeout`, `events_read_timeout` above Tokenia's 15 s keep-alive, `space_child_level` above the user's 100, `media_batch` at
  most 900 (one command must fit in a Matrix event), `max_file_name` more than 10, `context_warn` at
  most 1.
- **What stays in the code** isn't a choice: the version of the setup bots' sessions are given
  (bumped with the code), Matrix's standard power levels (100 admin, 50 moderator), the grammar of
  names (up to 32 characters, as Matrix IDs, kept lowercase inside), unit conversions, and Matrix's
  64 KiB event limit: a message over it is posted without its formatting, and cut if still too big.

Below, **here:** marks a value this Squads uses that differs from the default.

<!-- settings -->
