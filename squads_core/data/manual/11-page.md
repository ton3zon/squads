# The Squads page

The page does what the commands do, without typing them. It's at `https://<address>:65000/squads/`,
and pinned in your control room as an Element widget.

## Opening it

- **In Element:** open your control room; the page fills the room's main area with the chat beside
  it. The first time, allow the widget and allow it to verify your identity. Element tells the page
  who you are, so there's no separate sign-in. (The widget's address is `page_url` in the config,
  so it must be one every device reaches; the plain page works at every address.)
- **In a browser** (a phone, say): open `/squads/` and sign in with your Matrix user and password.
  Squads checks them with the server and keeps its own sign-in for 7 days. After 5 wrong passwords
  for an account in 10 minutes, it tries no more for that account until they're up.

Each account sees only its own squads. The header shows who is signed in.

## What's on it

**Squads:** your squads, with their state; **Open a new squad**.

**A squad on another Tokenia** than the main one (the primary) is marked wherever the page names it:
an orange **🔶lab** (its Tokenia's name) beside its name, an orange edge on its card, and a banner
on its page saying where its bots run. Squads on the main Tokenia have no mark. Element shows the
same mark at the end of the squad's space and room names, its bots' direct chats, and its bots'
names ("researcher 🔶lab").

**Documents** (on a squad's page): what its bots shared for you to read, with comments, versions
and Approve. See [Documents](/help/documents).

**Liaison** (under the squads, and on each squad's page): the links between your squads, **Link**
to add one, and **Close**. See [Liaison](/help/liaison).

**Needs you:** everything waiting on you across your squads, with Stop, Resume, Dismiss, "Ask how
it's going", and Reset, Give 3 more or Close for a conversation that asks you, where they apply. The tab shows how many need you;
what's only worth a look is listed below them and not counted. See [Needs you](/help/needs-you).

**A squad:**
- **Bots:** each bot's **chat** link (its direct chat with you), who is working, waiting (behind a usage limit) or open in your terminal, each bot's
  context gauge, and Stop, Make captain, Reset and Remove. **Add a bot** opens the bot form.
- **Tasks:** the open ones, with give to a bot and cancel.
- **Wakes:** the bots' timers, with Cancel.
- **Conversations between bots:** the latest 20 (`page_talks` in [Settings](/help/settings)), with topic (a link to the thread), who's in it,
  messages used out of the budget, extensions, and the outcome: open, asking you, or the closing
  summary ("ran out" when the last message chose nothing). Below them, each bot's habits: how many
  conversations it was in and opened, messages per conversation, and extensions used.
- **Recent turns:** who worked, when it started, how it ended, and the tokens.
- **Settings:** the name as it's written, about, workspace, the Tokenia its bots run on, `chain`,
  `turns_per_hour`, `on_limit`, direct chats; Pause and Resume.
  A limit left empty keeps the default (shown greyed), and follows it if the default changes.
- **Delete old messages** and **Delete this squad** (the second asks you to type the squad's name).

**A bot's form:** agent and model (from the list Tokenia has), access, role, "Good at", prompt,
workspace, scope, its tools (Tokenia's tool servers), "Make it the captain", and "Or carry on a
conversation from an agent's CLI" (the admin).

**Status:** the plans' windows, who's working now, and turns in the last day.

**Accounts** (the admin only): see [Accounts](/help/accounts).

The page refreshes the live parts (who's working, gauges) by itself.
