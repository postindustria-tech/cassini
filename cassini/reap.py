"""The reap and the purge: what they read, and what they remove (cassini-ry7g.2).

`cassini reap` (main.py) and the launch's clean-at-start call these. Each one
verifies the daemon, reads what it will decide from, and hands that to
lifecycle.py, which decides and removes.

## Why the sequence is not in lifecycle.py

`lifecycle.py` receives a mutator and no observer
(docs/architecture/daemon-boundary.md, design step 4), so the listings a
removal decides from have to be made by someone else and handed to it. This
module holds both capabilities as parameters and makes no decision of its own:
every read is `state.py`'s or an `Observer` method's, every removal and every
decision about what to remove is `lifecycle.py`'s. The same split as
`kill.py`.

Both never raise. Cleanup is a courtesy that must not fail someone's run, and
a failure is NAMED through `on_error` instead of reading as a clean box
(cassini-qay.9, cassini-qay.26): main.py's `reap` command prints "reap
FAILED" and "purge FAILED" from it.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from datetime import datetime

from cassini import daemon, lifecycle, runtime, state


def _default_on_purge_error(what: str, exc: BaseException) -> None:
    print(f"[cassini] purge FAILED ({what}): {exc}", file=sys.stderr, flush=True)


def reap_expired(
    observer: daemon.Observer,
    mutator: daemon.Mutator,
    *,
    on_error: Callable[[str, BaseException], None] = lifecycle.report_reap_failure,
    now: datetime | None = None,
) -> list[str]:
    """Remove resources past their expiry. Returns what went.

    Verify, observe (`state.observe_reap()`), then remove
    (`lifecycle.remove_expired()`). `now` is the observation's clock, and the
    plan reads the observation's, so one value (or the real clock, if none is
    given) governs the expiry rule and the orphan grace (cassini-u4ku,
    cassini-rmo4.2). Every expiry is a Docker timestamp plus a TTL, so a
    replay test passes the instant its recording was reaped at.

    cassini-ockg: a WRITE-side operation, so it refuses to act on a failed
    handshake, checked before anything is read; "never raises" is the older
    contract, so the refusal routes to `on_error` like every other failure.
    """
    try:
        runtime.verified_daemon()
    except runtime.DaemonRefused as exc:
        on_error("verifying daemon identity before reaping", exc)
        return []
    return lifecycle.remove_expired(mutator, state.observe_reap(observer, now=now), on_error=on_error)


def purge_stale_data(
    observer: daemon.Observer,
    mutator: daemon.Mutator,
    *,
    on_error: Callable[[str, BaseException], None] = _default_on_purge_error,
) -> list[str]:
    """Remove per-worktree images for dormant worktrees, and old build cache.

    Verify, read which worktrees are dormant (`lifecycle.active_wids()`, the
    run directories' own mtimes) and which images the daemon holds, then
    remove (`lifecycle.remove_stale_images()`).

    Never raises: purging is housekeeping and must not fail a run, exactly like
    the reap, and like the reap before cassini-qay.9 this used to let a total
    failure and a genuinely clean box both return [] with nothing on stderr.
    Every failure in the sequence, a failed handshake (cassini-ockg) and a
    failed image listing included, reaches `on_error` (cassini-qay.26); the
    default prints, and a caller that needs to tell "purged nothing" from
    "could not purge" apart passes its own.
    """
    try:
        runtime.verified_daemon()
        wids = lifecycle.active_wids()
        listed = observer.image_repositories()
        return lifecycle.remove_stale_images(mutator, listed, active_wids=wids)
    except Exception as exc:
        on_error("purging stale images/cache", exc)
        return []
