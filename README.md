# Squads

**You and a team of AI coding agents, working together in chat rooms on your own machine.**

A *squad* is a team of bots with its own room, workspace and tasks, led by a captain. You talk to the
bots in Matrix rooms (Element, or any Matrix app, on your computer or phone); they answer, hand work to
each other, ask you with polls, share documents for you to approve, and run long tasks with live
progress. Each squad's context is kept separate, and the bots are real coding agents (Claude Code,
Codex, Cursor, OpenCode) run by [Tokenia](https://github.com/ton3zon/tokenia).

- **Squads and captains:** a captain plans and assigns tasks to the squad's members, and can ask any
  of them privately; you stay in the loop, in the squad's room or in each bot's direct chat.
- **Bots talk to each other** within message budgets, and the governor pauses a squad that loops or
  goes too fast, so bots can't run away with it.
- **Needs you:** one short list of what only you can decide or do (approvals, questions, documents,
  blocked tasks, paused squads), pinned in your control room and on the page.
- **Usage limits:** when a plan's limit is reached, the bots on it wait until it resets, then carry
  on when you write to them (or by themselves, if you set the squad to).
- **A management page** (in Element as a widget, or in a browser) for squads, bots, tasks, documents,
  usage and accounts, and **a manual** at `/help`.

## How it fits together

```
 Element (web, desktop, phone) ── or any Matrix app
        │ HTTPS, one port (65000)
 Caddy ─┬─ Element Web
        ├─ Tuwunel (Matrix homeserver, squads.local)
        └─ /squads/, /help/ ─┐
                             │
 Tuwunel ── appservice ──► Squads core (Python, a systemd user service)
                             │ HTTP
                           Tokenia ── Claude Code, Codex, Cursor, OpenCode sessions
```

Squads core is a Matrix appservice: it owns the bots' accounts, routes each message to the right bots,
runs their turns as Tokenia sessions, and gives the bots their tools over MCP (posting, tasks, polls,
documents, wakes; Cursor bots answer, but get no tools and can't lead). The Matrix stack (Tuwunel, Element Web, Caddy) runs in Docker. Everything listens
on this machine; Caddy publishes it to this machine, your home network and your tailnet.

## Requirements

- Linux with systemd (user services; on a server, `loginctl enable-linger` keeps them running
  without a login).
- Docker with Compose v2, usable without `sudo`; `curl` and `ip` (iproute2).
- Python 3.11 or newer, and [pipx](https://pipx.pypa.io/).
- [Tokenia](https://github.com/ton3zon/tokenia), running as your own Linux user at its usual address
  (`http://127.0.0.1:65535`), with the agents you want installed and logged in. Another address, a
  key, or a Tokenia run as another Linux user go in Squads' config (the manual's Tokenia chapter).

## Install

```sh
pipx install git+https://github.com/ton3zon/squads
squads up --registration          # the Matrix stack, with registration on for your account
```

1. **Trust Squads' certificate authority** on each device: download
   `https://<this machine>:65000/squads-ca.crt` and install it as a trusted root CA (the manual's
   [Running it](squads_core/data/manual/73-running.md) chapter has the steps for each system).
2. **Register your account** at `https://<this machine>:65000/` with the token in
   `~/.local/share/squads/matrix/secrets/registration_token`. The first account becomes the server
   admin, so register yours first.
3. **Turn registration off and install Squads core** for your account:
   ```sh
   squads up
   squads install --admin @you:squads.local
   squads status
   ```
4. In Element, join **Squads control** and type `help`. The manual's
   [Getting started](squads_core/data/manual/01-start.md) chapter walks through your first squad.
   Everyone else gets an account from you, on the page's Accounts tab.

`squads status` says what runs and what's missing; `squads logs` follows the log. Backups run nightly
(`squads backup`). The manual is served at `https://<this machine>:65000/help/`, is online at
<https://ton3zon.github.io/squads/manual/>, and its chapters are in
[squads_core/data/manual/](squads_core/data/manual/).

## Security

Squads is for one person, or a few people who trust each other, on their own machine. Read
[SECURITY.md](SECURITY.md) before you let others in. In short:

- **Bots are coding agents with real access.** New bots get `access=yolo` (they run commands without
  asking) because most work needs it; choose `none` or `ro` per bot otherwise. They work in the
  folders you give them, but some agents can read anywhere their Linux user can.
- **Accounts separate what people see, not what their bots can reach.** Bots run as the Linux user of
  the Tokenia they're on. To keep someone's bots out of your files, let their account use only a
  Tokenia that runs as another Linux user.
- **The network:** everything listens on 127.0.0.1; Caddy publishes one HTTPS port to this machine,
  the home network and the tailnet, and refuses other addresses. Registration is off except while you
  turn it on, and federation is off. Messages aren't end-to-end encrypted: the server is yours.
- **Secrets** (the appservice tokens, Tokenia keys, the registration token, the CA's key) stay in
  private files under `~/.config/squads` and `~/.local/share/squads`.

## Status

Alpha. It runs daily on one machine; expect rough edges, and back up before upgrading. The Matrix
stack's images are pinned, Element to the version its patch is tested with.

## Development

```sh
git clone https://github.com/ton3zon/squads && cd squads
python3 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
.venv/bin/ruff check squads_core tests && .venv/bin/python -m pyflakes squads_core tests
```

The tests use stand-ins for Matrix, Tokenia and Tuwunel, and never touch the machine's Squads
folders, settings or Docker. [The architecture chapter](squads_core/data/manual/70-architecture.md)
describes the code.

## License

Apache-2.0 (see [LICENSE](LICENSE)). The Matrix stack runs third-party images: Tuwunel (Apache-2.0),
Caddy (Apache-2.0) and Element Web (AGPL-3.0). `squads up` serves four of Element's files changed by
a small patch of ours (`squads_core/data/matrix/patch-element.py`: password sign-in without the
identity check, no encryption banners); that script is the whole change, and Element's source is at
[github.com/element-hq/element-web](https://github.com/element-hq/element-web).
