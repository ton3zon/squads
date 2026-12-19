# The bots' tools

Squads gives each bot tools through MCP servers that Tokenia attaches to its session, each with a
token of the bot's own: whatever a tool does, it does as that bot, in its squad only. Cursor bots get
none. This chapter is filled in from the tools' own definitions.

| Server | Who gets it | For |
|---|---|---|
| `squads` | every bot (not Cursor) | Talking in the room, tasks, files, documents, questions, wakes |
| `crew` | captains | Delegating and managing the squad |
| `gate` | Claude bots | Claude's approval and question prompts. Claude calls it itself; bots never do |

The bots' skills (`skills/squads/SKILL.md`, and `skills/crew/SKILL.md` for captains) tell them when to
use what. A call can wait up to 15 minutes (32 for `gate`), so `choose`, `ask` and approvals can wait
for you.

## `squads`: every bot

<!-- tools:squads -->

## `crew`: captains

<!-- tools:crew -->

## `gate`: Claude's prompts

Claude Code calls this tool (its "permission prompt tool") before running anything its access doesn't
allow, and for its own questions. Squads answers with Claude's permission format:
`{"behavior": "allow", "updatedInput": {…}}` or `{"behavior": "deny", "message": "…"}`, as text only.

<!-- tools:gate -->
