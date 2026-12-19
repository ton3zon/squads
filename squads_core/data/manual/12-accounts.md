# Accounts

Squads is for you and the people you let in. Each person has their own Matrix account, their own
control room, and their own squads, kept apart: another account's squad answers as missing.

## The admin

The admin is the account Squads was set up for (`admin` in its config), normally the first account
registered on the server. Only the admin:
- makes, changes and deletes accounts;
- reads a bot's prompt from a file (`prompt=@file`);
- brings in a conversation from an agent's CLI (`bot add … session=…`);
- gets the plans' usage alerts.

The **admin password** is asked for each account change. It's typed on the page only, never in the
chat. Squads signs in as the admin with it for that one action and signs out again; Squads itself
never has the server's admin rights. Wrong passwords wait a second each, and after 5 within 10
minutes none is tried until that time passes.

**The server clean-up:** anyone deletes their own squads and old messages without it. Their text is
gone at once; the empty rooms and the files they uploaded leave the server's storage with the admin's
next account change, which does the clean-up first ([which files](/help/squads#old-messages)). When some wait, the Accounts tab says how many, with
a **Clean up the server** button.

## Managing accounts

On the Squads page, **Accounts** (the admin only):

| Action | What happens |
|---|---|
| **Create an account** | A Matrix account with the name (lowercase letters, digits, `.`, `_`, `-`) and password (8 characters or more) you give, and its own control room with the page pinned. Tell the person their user name and password |
| **Change… → Set password** | Sets a new one, for the person's next sign-in |
| **Suspend** | The account can't sign in and its sessions stop. Its running squads pause ("its account is suspended") |
| **Unsuspend** | It can sign in again, and the squads that were paused by the suspension resume |
| **Tokenias** (when Squads has more than one) | Which Tokenias its squads may run on: set when creating it and changed later. By default the primary one only; the admin may use all. Taking one away pauses its squads on it ("its Tokenia isn't allowed any more"), and they can't be resumed; allowing it again resumes them |
| **Change… → Delete** (type its name) | Deletes all its squads (as **Delete this squad** does), its control room and its page sign-ins, and deactivates its Matrix account: it can't sign in again, and as Matrix does, its name stays taken |

There's no sign-up form: registration on the server stays off.

## What each account can do

Any account can open squads, add bots, talk to them, and use the page for its own squads. Everything
an account's bots do runs on this machine, with the plans configured in Tokenia, so let in only people
you'd let use this machine.

## What keeps accounts apart

Accounts keep **what people see** apart: their squads, rooms and pages. **What their bots can reach** is
up to Linux. A bot runs as the Linux user of the Tokenia its squad is on:

- **On a Tokenia that runs as your Linux user, or as root** (marked **runs as you** on the Accounts tab), an
  account's bots can read your files, Squads' config included, at any `access`: Codex, Cursor and
  OpenCode read anywhere even in their sandbox. Fine for an account you made for yourself, or for
  someone you trust like yourself.
- **To keep an account apart,** run a Tokenia as another Linux user (see
  [Several Tokenias](/help/tokenia)) and allow the account only that one. Linux then keeps its bots
  out of your files; what they share is the folders that user may reach. Squads reads files as your
  user, so for such an account's bots it posts (`post_file`) only what they could read themselves:
  their Linux user's own files, and the squad's files folder.
