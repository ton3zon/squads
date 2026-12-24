"""The registry's key-value names: every prefix Squads keeps state under, in one place.

Each is a prefix (`<prefix><what>`) unless it says otherwise. Deleting a squad deletes its `board:`,
`resumed:`, `marked:`, `room-held:`, `sent-file:` and `gone-files:` entries with it (registry.delete_squad).
"""

from __future__ import annotations

# squads
BOARD = "board:"  # board:<squad> -> the event of its pinned task board
RESUMED = "resumed:"  # resumed:<squad> -> when it was last resumed: the governor counts turns from then
MARKED = "marked:"  # marked:<squad> -> the mark its names in Element carry now ("" none)
ROOM_HELD = "room-held:"  # room-held:<room> -> the governor's hold: {"since", "event", "messages"} waiting for the user

# bots and their sessions
JOINED = "joined:"  # joined:<squad>/<bot> -> an imported bot whose first turn in Squads is still to come
CONTEXT = "context:"  # context:<squad>/<bot> -> {"used", "window", "model", "at", "warned"}
TOOLS = "tools:"  # tools:<session> -> the tool servers Squads last gave it; others' (a channel's) are kept
SCOPE = "scope:"  # scope:<session> -> the folders Squads last put in its scope; others' are kept
ERASE = "erase:"  # erase:<session> -> "squad/bot[@tokenia]": still to delete in Tokenia (router.drop)
GONE_FILES = "gone-files:"  # gone-files:<squad>/<bot> -> files the user deleted after the bot got them, for its next turn

# turns
PROGRESS = "progress:"  # progress:<response> -> its progress message (room, event, bot, …), for a restart
STEERED_IN = "steered:"  # steered:<response> -> the user's messages Tokenia took into that running turn
QUEUES = "waiting"  # one key: the bots' queued messages when Squads stopped, given again at start

# plans' usage limits (limits.py)
LIMIT = "limit:"  # limit:<plan> -> the hold: {"until", "window", "rooms", "models"}
HELD = "held:"  # held:<squad>/<bot> -> the plan whose limit its work waits behind, until the user writes

# the user's side
POLL = "poll:"  # poll:<event> -> an open poll: project, bot, thread, question, answers, kind
REQUEST = "request:"  # request:<squad>:<time> -> a captain's request for a new bot (on Needs you)
SENT_FILE = "sent-file:"  # sent-file:<squad>/<event> -> a file the user sent that went to bots: {"path", "name", "bots"}
NEEDS = "needs:"  # needs:<mxid> -> the account's pinned Needs you message
NUDGED = "nudged:"  # nudged:<task id> -> the task's updated_at when Squads nudged its bot
PAGE = "page:"  # page:<sha256 of a token> -> a Squads page session (who, until when)
PURGE = "purge:"  # purge:<room> -> what's still to delete in Tuwunel's database (the next admin action)
