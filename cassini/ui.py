"""Terminal output. Deliberately tiny, and deliberately its own module.

`note()` has 26 call sites in main.py and is also wanted by lifecycle.py, so
leaving it in main.py would force `lifecycle -> main` at module scope — an
import cycle, for a two-line print helper. It was never main's own; it was
shared infrastructure that happened to live there.

Nothing here knows about docker, ssh, or the box.
"""

from __future__ import annotations

import sys

PASS = "\033[32m"
WARN = "\033[33m"
INFO = "\033[36m"
DIM = "\033[2m"
END = "\033[0m"


def note(msg: str, color: str = INFO) -> None:
    """Every line gets the `[sa]` tag, not just the first.

    A multi-line `msg` (e.g. an exception whose text is a header plus a
    bulleted list of problems) used to get the tag on line one only --
    every continuation line printed bare. On start-run specifically, stdout
    doubles as bin/salesagent-remote-run's container-name channel, so a
    bare line there is read as data, not a message (cassini-qwv9).
    """
    for line in msg.splitlines() or [""]:
        print(f"{color}[sa]{END} {line}", file=sys.stderr)
