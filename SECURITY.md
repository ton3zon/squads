# Security

## Reporting a problem

Please report security problems privately, with GitHub's **Report a vulnerability** button on this
repository's Security tab, not in a public issue. Say what you found, how to reproduce it, and what it
lets someone do.

## What Squads protects, and what it doesn't

Squads is made for one person, or a few people who trust each other, running coding agents on their
own machine. It's not a multi-tenant service.

**Bots can do what their agent can do.** Each bot is a Claude Code, Codex, Cursor or OpenCode session
run by Tokenia, as the Linux user Tokenia runs as. With `access=yolo` (the default for new bots) it
runs commands without asking; with `none` or `ro` it's limited by the agent's own sandbox (Codex,
Cursor, OpenCode) or asks you first (Claude, with a poll), and some agents still read anywhere their
Linux user can. A bot told to by a message, a file or a web page can
act on it: treat what bots read as input you'd run yourself.

**Accounts separate views, not privileges.** Every account sees only its own squads, but any account's
bots can reach whatever the Linux user of their Tokenia can, Squads' own config included if that's
your user or root (don't run Tokenia as root). Squads itself reads files as your user, so for
another account's bots on another user's Tokenia it posts only what they could read themselves. To keep someone's bots out of your files, run a second Tokenia as another Linux user, with
a `root` folder, and let their account use only that one (the Accounts tab).

**The network.** Squads core, Tuwunel and Element listen on 127.0.0.1 only. Caddy publishes one HTTPS
port to this machine, the home network (`SQUADS_LAN_CIDR`) and, when Tailscale runs, the tailnet, and
answers `403` to every other address. Its certificates come from its own CA, which each device must
trust. Federation is off. Registration is off unless `squads up --registration` turned it on, and then
it needs the registration token.

**No end-to-end encryption.** Encryption is disallowed on the server, and Element is patched so a
password alone signs in (no device verification). Anyone who can read the server's database or this
machine's disk can read the messages, which is the point: the server and the machine are yours.

**Secrets**, all in files private to your user:

| Secret | Where | If it leaks |
|---|---|---|
| The appservice tokens | `core.toml`, and the registration under `~/.local/share/squads/matrix/appservices/` | `squads setup --force` |
| A bot's MCP token | only in Tokenia's session (Squads keeps its hash) | `bot reset <squad> <bot>` |
| Tokenia keys | `core.toml`, `[tokenias]` | make a new key in Tokenia |
| The registration token | `~/.local/share/squads/matrix/secrets/` | delete it, then `squads up` |
| The CA's private key | the `squads_caddy-data` Docker volume | a new CA, trusted again on every device |

The manual's *Running it* chapter has the details of each step. Backups hold all of these: keep them
private (they're made readable by your user only).
