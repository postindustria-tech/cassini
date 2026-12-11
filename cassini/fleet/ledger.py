"""The server-number ledger: this machine's record of the highest server
number it has handed out for each pool (cassini-2i57.16).

`FileLedger` is ports.NameLedger over one file per pool, which
fleet/context.py builds once per command, a fake world or not, as it builds
the journal and the bake's records: the names a provider's servers carry
are the provider's, but which this machine handed out is this machine's
own. Before the port, reconcile kept the store itself (the review's LR-06),
reaching for the lock and the atomic write a controller has no business
owning.

The record lives where `server_numbers_dir()` says, `$CASSINI_FLEET_SERVER_NUMBERS`
else `fsutil.cache_dir`'s `fleet-server-numbers`: a cache, so losing it
costs only the clock's protection. Each file holds the highest number
handed out for its pool, moved past
every name the ledger hands out with `reserve` under the directory's lock
(flock on `.<pool>.lock`), so a command that runs beside this one, or one
that follows a create the provider refused, never hands the same names out
again; the write itself is one atomic replace, so a process that dies
mid-reserve leaves the old record whole.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path

from cassini import fsutil
from cassini.fleet import policy

# The directory to keep the record in instead of the user's cache.
SERVER_NUMBERS_ENV = "CASSINI_FLEET_SERVER_NUMBERS"


def server_numbers_dir() -> Path:
    """`$CASSINI_FLEET_SERVER_NUMBERS`, else `fsutil.cache_dir`'s
    `fleet-server-numbers`."""
    given = os.environ.get(SERVER_NUMBERS_ENV)
    return Path(given) if given else fsutil.cache_dir("fleet-server-numbers")


def _handed_out(record: Path) -> int:
    """The highest number the record holds; 0 when there is none yet."""
    try:
        text = record.read_text().strip()
    except FileNotFoundError:
        return 0
    if not text.isdigit():
        raise ValueError(f"the server number record {record} holds {text[:20]!r}, not a number")
    return int(text)


class FileLedger:
    """ports.NameLedger: the server-number files of `directory()`, resolved
    from the environment at each call, as a real adapter reads its world."""

    def __init__(self, directory: Path | None = None) -> None:
        self._directory = directory

    def _dir(self) -> Path:
        return self._directory if self._directory is not None else server_numbers_dir()

    def names(self, pool: str, listed: Sequence[str], count: int, now: datetime, *, reserve: bool) -> tuple[str, ...]:
        """`count` names for new servers of `pool` that no earlier server of
        it had. With `reserve`, the record is moved past them first, under a
        lock, so the next command, or one running beside this one, never
        hands them out again even when a create fails or the process dies
        mid-create."""
        if count <= 0:
            return ()
        # A name is never handed out twice within a pool: every name is
        # `<pool>-<n>` (policy.next_names), with n past the highest number
        # the pool lists, past the highest this machine ever handed out for
        # the pool, and no lower than the second it is handed out in. The
        # clock keeps two machines that create servers (cron on example, a
        # laptop's `cassini run`) apart; the record keeps one machine's own
        # up, kill, up within a second, or a burst deleted early, apart.
        # Losing the record (it lives in a cache) leaves the clock. Ten
        # digits of Unix seconds fit config's 52-character pool name in one
        # DNS label.
        clock = int(policy.stamp_label(now))
        directory = self._dir()
        record = directory / pool

        def fresh(floor: int) -> tuple[str, ...]:
            # `<pool>-<floor - 1>` stands for every number below the floor,
            # so the one parser of `<pool>-<n>` decides.
            return policy.next_names(pool, [*listed, f"{pool}-{floor - 1}"], count)

        if not reserve:
            return fresh(max(clock, _handed_out(record) + 1))
        directory.mkdir(parents=True, exist_ok=True)
        with open(directory / f".{pool}.lock", "w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            names = fresh(max(clock, _handed_out(record) + 1))
            highest = policy.server_number(pool, names[-1])
            if highest is None:  # policy.next_names wrote it, so only a defect gets here
                raise RuntimeError(f"{names[-1]!r} is not a server name of pool {pool}")
            # One atomic write (fsutil.write_atomically, cassini-2i57.18), so
            # a process that dies mid-reserve leaves the old record whole.
            fsutil.write_atomically(record, f"{highest}\n")
        return names
