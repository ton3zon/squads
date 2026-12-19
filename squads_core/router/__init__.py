"""The router: squad-room messages become Tokenia turns for the right bots, and answers come back as
them. `Router` (core.py) is the inbound routing and the turn loop; each other module here is one part
of it, a mixin of `Router`, sharing its state:

- core.py: who gets a message, each bot's queue (`Worker`), starting, waiting for and finishing turns,
  messages sent into a running turn, restarts;
- sessions.py: each bot's session in its squad's Tokenia, made and kept up to date;
- posting.py: posting as bots: messages, files, reactions; the user's files kept for the bots;
- progress.py: a long turn's progress message;
- talks.py: conversations between bots (the rules are in squads_core/conversations.py);
- asks.py: a captain's private question to a member;
- liaison.py: liaison rooms between two squads' captains;
- terminals.py: bots open in the user's terminal, and turns Squads didn't start;
- limits.py: plans' usage limits as turns meet them (the holds themselves: squads_core/limits.py);
- context.py: how full bots' contexts are, and compacting them;
- waking.py: starting the turns of wakes when they're due;
- erasing.py: deleting removed bots' sessions in Tokenia;
- state.py: the pieces the parts share (the worker, the notes Squads adds to turns, session names).
"""

from .core import Router

__all__ = ["Router"]
