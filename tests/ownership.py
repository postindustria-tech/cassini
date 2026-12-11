"""Who owns a resource, and how a sweep proves it may destroy one.

Two harnesses in this repo start things that outlive a crashed process -- dind
daemons (tests/capture.py) and tmux sessions (tests/tmux_harness.py) -- and both
clean up in an exit hook that SIGKILL skips. cassini/lifecycle.py already states
the consequence: "every leak in this system lives on the crash path: the happy
path tidies up, the crash path leaves everything behind forever."

So both sweep at SETUP instead, and both need the same question answered: is the
process that created this thing still running? That question has exactly one
correct answer and one correct bias, so it lives in one place rather than being
written twice slightly differently.
"""

from __future__ import annotations

import os


def creator_is_gone(pid_label: str) -> bool:
    """Whether the process that created a resource has exited.

    The whole safety of every sweep built on this rests here, so the bias is
    deliberate and one directional: anything this cannot READ as a live-or-dead
    pid answers False (leave it alone). An unparseable label, an absent one, a
    pid of 0 — none of those prove abandonment, and unprovable means untouched.

    A recycled pid answers "alive" and spares a resource that really was
    abandoned. That is the failure this design chooses: it costs one more cycle
    of leak, against an age gate whose failure is destroying a peer session's
    live daemon — or live TUI — mid-run. On a machine running concurrent agent
    sessions that is not a hypothetical trade.
    """
    try:
        pid = int(pid_label)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # It exists and belongs to another user. Exists is the answer.
        return False
    except OSError:
        return False
    return False
