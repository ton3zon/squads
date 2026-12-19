"""`python -m squads_core …`: the same as the `squads` command (cli.py)."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
