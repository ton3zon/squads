# Getting started

**Squads** is a chat where you work with teams of AI bots. Each team is a **squad**: a few bots with
their own room, workspace (a folder or repo on this machine) and tasks, led by a **captain**. You talk
to the squad in its room; the captain breaks the job down, gives parts to the other bots, follows up,
and reports back. Each bot is a real coding agent (Claude Code, Codex, Cursor or OpenCode) running on
this machine through Tokenia, with its own long-lived conversation.

The chat itself is [Matrix](https://matrix.org), shown in **Element**. Everything happens there: you
type, the bots answer, tasks get threads, and a page beside the chat (the **Squads page**) shows the
squads and their bots and lets you change them without typing commands.

## Where it is

Squads is served on one HTTPS port, **65000** unless the admin chose another, at several addresses. All of them reach the same
server:

| From | Address |
|---|---|
| This machine | `https://localhost:65000` (or `https://127.0.0.1:65000`) |
| The home network | `https://<this machine's LAN IP>:65000` |
| The tailnet, if Tailscale runs here | `https://<this machine's tailnet name>:65000` |

Other addresses are refused. The same address with `/squads/` is the Squads page, and `/help/` is
this manual.

## The certificate, once per device

The certificates come from Squads' own certificate authority, so each device has to trust it once.
Without that, Element can't show images or files ("Failed to load service worker").

1. Open `https://<address>:65000/squads-ca.crt` (accept the browser's warning that one time) and save
   the file.
2. Install it as a trusted root certificate:
   - **Chrome on Windows: in each Chrome profile.** `chrome://certificate-manager` → Local
     certificates → **Installed by you** → Trusted certificates → Import. A certificate added there
     belongs to that profile, so another profile (or a Guest window) shows "Not secure" until it's
     imported there too. Installing it in Windows' own *Trusted Root Certification Authorities*
     may not be enough: Chrome can still refuse it, though it lists it under *Imported from
     Windows*.
   - **macOS: once, for every profile and browser but Firefox.** Open the file in Keychain Access,
     open the certificate → Trust → "When using this certificate": **Always Trust**.
   - **Linux: once, for every Chrome profile.** `sudo apt install libnss3-tools`, then
     `certutil -d sql:$HOME/.pki/nssdb -A -t "C,," -n "Squads CA" -i squads-ca.crt`. (Or per
     profile, in `chrome://certificate-manager` as on Windows.)
   - **Firefox** keeps its own: Settings → Privacy & Security → Certificates → View Certificates →
     Authorities → Import, "Trust this CA to identify websites".
   - **iPhone:** install the profile, then turn on full trust in Settings → General → About →
     Certificate Trust Settings.
   - **Android:** Settings → Security → Encryption & credentials → Install a certificate → CA
     certificate.
3. Quit the browser fully (every window; on Windows, the ^ icon by the clock → Chrome → Exit), then
   open it again.

Still "Not secure"? Click it → Certificate is not valid: `ERR_CERT_AUTHORITY_INVALID` means this
browser or profile doesn't trust the certificate yet (step 2); `ERR_CERT_COMMON_NAME_INVALID`
means the address isn't one of those above.

## Signing in

Open the address in a browser and sign in with your user name and password. There is no sign-up:
the admin makes accounts (on the Squads page's **Accounts** tab) and gives you yours. A password is
enough: Squads' Element doesn't ask you to verify devices, and nothing is encrypted (the server is
private to this machine, your network and your tailnet).

**Several accounts at once:** Element keeps one login per browser profile and address. To use two
accounts side by side, open them at two addresses (`https://localhost:65000` and
`https://127.0.0.1:65000`, say), or in two Chrome profiles, or in two browsers. Each account has its
own squads and its own control room.

## What you see in Element

- **Your control room** (`#squads-control`, or `#squads-control-<you>` for accounts other than the
  admin's): commands, alerts from Squads, and the Squads page pinned as a widget.
- **One space per squad**, holding the squad's room. The room is where you talk to the squad; each
  task gets a thread in it, and a pinned **task board** lists the tasks.
- **The bots** are members of their squad's room, shown by name (`dev`, `qa`, …). You mention one
  with `@dev`.

## Your first squad

In your control room:

```
squad open web workspace=~/code/web about="the company site"
bot add web cap agent=claude
bot add web dev agent=codex role="backend"
```

That opens the squad `web` (a space and a room appear in Element) and adds two bots. The first bot
that can lead becomes the captain: here `cap`. Then, in the squad's room:

```
Add a contact form to the site, with a test.
```

A message that mentions nobody goes to the captain. `cap` answers, opens tasks, gives them to `dev`
(each task is a thread), checks the result, and tells you when it's done. While a bot works you see
it typing; after 30 seconds a progress message shows what it's doing.

The same steps work on the Squads page: **Squads → Open a new squad**, then **Add a bot**.

## Where to go next

- [Talking to bots](/help/talking): who gets your message, direct chats, threads, and writing to a bot while it
  works.
- [Bots](/help/bots): agents, models, and what `access` lets a bot do.
- [Commands](/help/commands): every command.
