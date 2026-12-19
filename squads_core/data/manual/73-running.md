# Running it

For the admin of the machine.

## Installing

You need Linux with systemd, `curl` and `ip` (iproute2), Docker with Compose v2 (usable without `sudo`), Python 3.11 or newer
with [pipx](https://pipx.pypa.io/), and [Tokenia](https://github.com/ton3zon/tokenia) running as
your own Linux user, with the agents you want logged in. Squads looks for it at
`http://127.0.0.1:65535`; a Tokenia elsewhere, with a key, or run as another Linux user goes in the
config's `[tokenias]` ([Tokenia](/help/tokenia)).

```sh
pipx install git+https://github.com/ton3zon/squads
squads up --registration                     # the Matrix stack, with registration on, once
```

1. **Trust Squads' certificate authority on each device** (see below), then open
   `https://<this machine>:65000/` and **register your account** with the token in
   `~/.local/share/squads/matrix/secrets/registration_token`. The first account on the server
   becomes its admin, so register yours before anyone else's.
2. **Turn registration off again,** and install Squads core for your account:
   ```sh
   squads up
   squads install --admin @you:squads.local
   ```
3. In Element, join **Squads control** and type `help`. `squads status` says what runs and what's missing.

Everyone else gets an account from you, on the Squads page's **Accounts** tab: they need no
registration token. A Tokenia that isn't on `http://127.0.0.1:65535` with no key goes in the config's
`[tokenias]` (see [Tokenia](/help/tokenia)).

From a checkout instead: `python3 -m venv .venv && .venv/bin/pip install -e '.[test]'`, then
`.venv/bin/squads …` the same way. `squads install` writes the services for the Python it runs with.

### Trusting the certificate authority

Element Web needs HTTPS, so Caddy issues certificates from its own CA. Download
`https://<address>:65000/squads-ca.crt` (accept the browser's warning that one time), or copy
`~/.local/share/squads/matrix/.generated/squads-ca.crt`, and install it as a trusted root CA:

- **iPhone:** after installing the profile, also turn on full trust in *Settings → General → About →
  Certificate Trust Settings*.
- **Android:** *Settings → Security → Encryption & credentials → Install a certificate → CA certificate*.
- **macOS:** once in Keychain Access (open the certificate → *Trust* → *Always Trust*): every Chrome
  profile trusts it.
- **Windows, Chrome:** in Chrome itself: `chrome://certificate-manager` → *Local certificates* →
  *Installed by you* → *Trusted certificates* → *Import*, then quit Chrome fully. Windows' own
  *Trusted Root Certification Authorities* store may not be enough for Chrome.
- **Linux, Chrome:** `certutil -d sql:$HOME/.pki/nssdb -A -t "C,," -n "Squads CA" -i squads-ca.crt`
  (from `libnss3-tools`), or per profile in `chrome://certificate-manager`.
- **Chrome profiles:** a certificate added in Chrome belongs to that profile; import it in each.

"Failed to load service worker" in Element means the browser doesn't trust it yet (clicking past the
warning isn't enough), and Element can't show images and files until it does.

## The `squads` command

| Command | What |
|---|---|
| `squads up` | Render the Matrix stack's configs and start it (Tuwunel, Element, Caddy). Safe to re-run; run it after changing the port or the addresses. `--registration`: let someone register, until the next `squads up` |
| `squads install` | Squads core's config and appservice registration, its service and the nightly backup timer, then start it. `--admin` the first time |
| `squads status` | What runs, what answers (the stack, Squads core, the page, each Tokenia), the page's address, the last backup |
| `squads logs` · `squads logs matrix` | Follow Squads core's log, or the stack's |
| `squads backup` | A backup now |
| `squads down` | Stop the stack; its data is kept |
| `squads uninstall` | Remove the services; the config, data, stack and backups are kept |
| `squads setup` | Only the config and the registration (`install` does this too). `--force`: new tokens |
| `squads run` | Squads core in the foreground (the service runs this) |

`--config <file>` before the command points at another config.

## Where things are

| What | Where |
|---|---|
| This machine's settings | `~/.config/squads/env` (`$SQUADS_ENV`); the template is `env.example` in the package's `data/matrix/` |
| Squads core's config | `~/.config/squads/core.toml` (`$SQUADS_CONFIG`, or `SQUADS_CONFIG` in the settings) |
| Its data: registry, Matrix state, workspaces, files | `~/.local/share/squads` (`data_dir`) |
| The stack's secrets, appservice registration and rendered configs | `~/.local/share/squads/matrix` (`$SQUADS_STATE`) |
| Matrix's database and the CA | Docker volumes `squads_tuwunel-db` and `squads_caddy-data` |
| Backups | `~/.local/share/squads-backups` (`SQUADS_BACKUPS`) |

## This machine's settings

Every line of `~/.config/squads/env` is optional, and a variable set in the environment wins.

| Setting | Default | What |
|---|---|---|
| `SQUADS_PORT` | `65000` | The one HTTPS port everything is published on |
| `SQUADS_TAILSCALE` | `auto` | `auto`: also on the tailnet when Tailscale runs here; `off`: never |
| `SQUADS_LAN_IP`, `SQUADS_LAN_CIDR` | the default route's address, and the `/24` around it | This machine's home-network address, and the range let in: set the range for a larger home network |
| `SQUADS_PATCH_ELEMENT` | `on` | Element's small patch: password sign-in without the identity check, no encryption banners |
| `SQUADS_CONFIG` | `~/.config/squads/core.toml` | Squads core's config |
| `SQUADS_BACKUPS`, `SQUADS_BACKUPS_KEEP` | `~/.local/share/squads-backups`, `14` | Where nightly backups go, and how many are kept |

Caddy lets in this machine, the home network and the tailnet; every other address gets `403`.
Federation is off, and encryption is disallowed on the server and in Element.

## The services

| Service | How it runs |
|---|---|
| Tuwunel, Element, Caddy | Docker Compose, project `squads`: `squads up`, `squads logs matrix`, `squads down` |
| Squads core | systemd user unit `squads-core`: `systemctl --user restart squads-core`, `squads logs` |
| Backups | systemd user timer `squads-backup.timer`, nightly at about 04:30 |
| Tokenia | its own service; see Tokenia's manual |

**At boot,** Squads core waits for the Matrix server to answer before it starts ("waiting for the
homeserver" in its log), so the order in which services come up doesn't matter. Your user's services
start at boot only with systemd's *linger* on (`loginctl enable-linger`); otherwise they start when
you log in and stop when you log out. `squads install` says so when it's off.

**Restarting Squads core is safe while bots work:** running turns are picked up again from the
registry, progress messages too. **Restarting Tokenia** cuts running turns off; each carries on once
by itself ("↻ My turn was cut off"), but prefer a moment when nothing runs.

Messages that were waiting for a bot's next turn when Squads core stopped are given again when it's
back. That covers a bot's message held for a moment to gather replies, and messages behind a running
turn. A crash, unlike a stop or restart, still loses them.

**Tuwunel logs an ERROR about a loopback address** at start. It's expected: the container uses the
host's network, so `127.0.0.1` is this machine's.

Caddy serves Element's `config.json` and `/.well-known/matrix/client` itself, built from the address
the device used, so the same server works from the home network, the tailnet and this machine.

**Element is patched** (unless `SQUADS_PATCH_ELEMENT=off`) so the password is enough to sign in and
new rooms aren't encrypted. The patch is matched to Element's code: after an Element update,
`squads up` may say it couldn't patch; Element then works but asks for the identity check again.

## The config: `core.toml`

Where `SQUADS_CONFIG` says, else `~/.config/squads/core.toml`. `squads install` (or `setup`) makes
it; it refuses to make new tokens when Squads is already set up and only the config isn't where it's
looked for.

| Key | Default | What |
|---|---|---|
| `admin` | — | The admin's Matrix ID |
| `as_token`, `hs_token` | — | The appservice tokens (secret) |
| `homeserver` | `http://127.0.0.1:8008` | Tuwunel |
| `server_name` | `squads.local` | Fixed: the stack's templates use it |
| `listen_host`, `listen_port` | `127.0.0.1`, `8090` | Where Tuwunel pushes events to Squads core |
| `mcp_port` | `8091` | The bots' MCP servers (`/mcp`, `/crew`, `/gate`) |
| `page_port` | `8092` | The page and this manual. Fixed: Caddy's template uses it |
| `page_url` | the address `squads up` found | Where Element loads the page as a widget, and where links point (`https://<an address>:65000/squads/`). `squads up` picks the tailnet name if Tailscale runs here, else the home-network address |
| `tokenia_url` | `http://127.0.0.1:65535` | Tokenia |
| `data_dir` | `~/.local/share/squads` | The registry, Matrix state, default workspaces |
| `files_dir` | `<data_dir>/files` | Files sent in squad rooms |
| `bot_localpart`, `user_prefix` | `squads`, `sq_` | Squads' own account and the bots' prefix |
| `join_for` | (none) | Accounts Squads joins its rooms for, so they get no invites to accept, e.g. `["@you:squads.local"]`. Squads may then act as them on Tuwunel (they still log in as usual), and uses that only to join the rooms it makes for them. Changing it changes the registration: run `squads setup`, which restarts Tuwunel |
| `[tuning]` | (none) | Squads' numbers: waits, limits and defaults, by name. See [Settings](/help/settings) |

Restart Squads core after changing it.

## Backups and restoring

Each backup goes into `$SQUADS_BACKUPS/<date-time>/` (the last 14 are kept, private to you) and holds:

| File | What it restores |
|---|---|
| `registry.sqlite`, `matrix-state.json` | Squads core's squads, bots, tasks, turns, documents' history |
| `docs.tgz` | Squads' own copies of the shared documents |
| `core.toml`, `env` | Squads core's config (with the appservice tokens), and this machine's settings |
| `matrix-secrets.tgz` | The stack's registration token and appservice registration |
| `files-N.tgz`, `files.txt` | The files sent in squad rooms: each folder, and where it was (line N) |
| `tuwunel-db.tgz` | The Matrix server: accounts, rooms, all messages. Tuwunel stops for a few seconds while it's copied |
| `caddy-data.tgz` | The CA and its private key. Without it, every device must trust a new CA |

The bots' work isn't in it: the workspaces (yours, and the ones Squads makes for squads without one)
are code and files you keep the way you keep any other, in git, say.

Restoring from backup folder `B`, on this machine or a new one with Squads installed (written down,
not yet rehearsed). The paths are the defaults: use the backup's `env` and `core.toml` for the ones
you changed.

```sh
systemctl --user stop squads-core 2>/dev/null; squads down     # if it runs here; the volumes are kept
for v in tuwunel-db caddy-data; do
  docker run --rm -v squads_$v:/v -v "$B":/b alpine:3.24 \
    sh -c "find /v -mindepth 1 -delete && tar -xzf /b/$v.tgz -C /v"
done
mkdir -p ~/.config/squads ~/.local/share/squads/matrix
[ ! -f "$B/env" ] || cp "$B/env" ~/.config/squads/env     # it says where the config goes, if not the default
cp "$B/core.toml" ~/.config/squads/core.toml              # or where SQUADS_CONFIG says
cp "$B/registry.sqlite" ~/.local/share/squads/            # or the config's data_dir
[ ! -f "$B/matrix-state.json" ] || cp "$B/matrix-state.json" ~/.local/share/squads/
[ ! -f "$B/docs.tgz" ] || tar -xzf "$B/docs.tgz" -C ~/.local/share/squads
tar -xzf "$B/matrix-secrets.tgz" -C ~/.local/share/squads/matrix
n=0; [ ! -f "$B/files.txt" ] || while read -r folder; do n=$((n+1)); mkdir -p "$(dirname "$folder")"
  tar -xzf "$B/files-$n.tgz" -C "$(dirname "$folder")"; done < "$B/files.txt"
squads up && squads install      # keeps the restored config; writes and starts the services
```

## Upgrading

```sh
pipx upgrade squads
squads up                        # the stack's new configs and image versions
systemctl --user restart squads-core
```

Back up first (`squads backup`). The services keep working across upgrades: they run the Python pipx
keeps for Squads. The changelog says when an upgrade needs more.

## If a secret leaks

| What leaked | Do this |
|---|---|
| The appservice tokens (`core.toml`, the registration) | `squads setup --force`: new tokens, every other setting kept; Tuwunel restarts. Then `systemctl --user restart squads-core` |
| A bot's MCP token | `bot reset <squad> <bot>`: the old token stops working at once |
| The registration token | Delete `~/.local/share/squads/matrix/secrets/registration_token` and run `squads up`: a new one is made |
| The CA key | Remove the old CA from every device, `squads down`, delete the `squads_caddy-data` volume, `squads up`, and trust the new CA |

## Editing this manual

The chapters are Markdown files in `squads_core/data/manual/`, named `NN-<slug>.md`: `NN` orders them (01–49
using Squads, 50–69 reference, 70–99 running and extending) and the slug is the address
(`/help/<slug>`). The first `# ` line is the chapter's title. Changes show at once, with no restart.
Five markers are filled in from the code: `<!-- commands -->` (the `help` list),
`<!-- tools:squads -->`, `<!-- tools:crew -->`, `<!-- tools:gate -->` (the bots' tools) and
`<!-- settings -->` (the [Settings](/help/settings) list). `python -m squads_core.site <folder>` builds
the same chapters as a website, with a front page, as published on GitHub Pages.

## Tests

```sh
.venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest -q
```

The tests use stand-ins for Matrix, Tokenia and Tuwunel (`tests/fakes.py`; shared helpers are in
`tests/helpers.py`) and never touch the real data folders, the machine's settings or its Docker. Each test file covers one part of Squads. The code
is checked with [ruff](https://docs.astral.sh/ruff/) (`ruff check squads_core tests`), with the
settings in `pyproject.toml`.
