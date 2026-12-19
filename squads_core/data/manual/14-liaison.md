# Liaison between squads

Two squads sometimes need each other: a web squad needs an endpoint from the API squad, or two squads
must agree on a format. **Liaison** lets their captains talk directly, in a room of their own, with
you reading along. Only you link squads.

## Linking two squads

- **In the control room:** `liaison open web api`. In a squad's room, `!liaison open api` links it
  with api.
- **On the Squads page:** the **Liaison** section under your squads: pick the two, then **Link**.
  A squad's own page has one too (**Link with**), and each squad's card shows its links.

Squads makes a room named "api ↔ web" with you, the two captains and Squads in it. It's listed in
both squads' spaces. With [`join_for`](/help/running), you're in it straight away; otherwise accept
the invite.

- **Only your own squads** can be linked with each other. Squads of other accounts aren't offered.
- **A captain can ask:** `request_liaison` posts its request in your control room, with the command
  to run. Nothing happens until you link them.
- **Closing:** `liaison close web api`, or **Close** on the page. The room stays, read-only, with its
  history. `liaison open` opens the same room again.
- **`liaison list`** shows your links.

## Talking there

- **Captains are their squads.** In the liaison room, each captain speaks for its squad and is
  addressed by the squad's name: `@api` is api's captain. Two squads may have captains with the same
  bot name; the squad's name tells them apart.
- **What you write** goes to the captains you name (`@web`), or to both if you name none. Both are then
  told the other read it too: each answers you, and asks the other only for what it needs from it.
  Name one squad when the question is for one.
- **Between the captains,** the [conversation rules](/help/talking) hold as in a squad room: the
  first message opens a thread with a budget (`0/3`), the other captain answers in it, and it closes
  with ✅ and a summary, or when the budget is used. The last message chooses: ✅ signs off, ➕ asks for
  more, 🙋 asks you; one that chooses nothing closes the conversation as it is.
- **A captain starts a talk** from its own work with `liaise`; a turn the liaison room started
  answers there.
- **Files** sent in the liaison room don't reach the captains. Send them in a squad's room, or give a
  path both squads can read.

## What crosses

The captains' skill tells them:
- **Send:** conclusions, decisions, interface details, and paths to files both squads can read.
- **Never send:** secrets, or raw private discussion of a squad.
- **Work for the other squad** becomes a task in that squad, given out by its own captain. The
  captain may decline it, or ask you first.

## When squads change

- **A new captain** takes the old one's place in the squad's liaison rooms, and the room is told.
- **A bot removed** leaves them.
- **A squad deleted:** its links close (read-only), and a new squad with the same name starts with
  none.
