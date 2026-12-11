"""The one exit table of the fleet's commands (cassini-2i57.13).

`cassini fleet *` once exited 1 for a refusal while `cassini run`'s fleet
path exited 2 for one, and `fleet bake` kept its own copy of both numbers
(the review's CON-08, CON-11). main.py's table is the rule, since the fleet
commands are mounted on the same binary, where 1 also means "tests failed"
for `cassini run`:

    0   ok: done, or a dry run that planned it
    1   failed: a mutation the command applied failed (the provider refused
        or failed it, a copy did not complete, a server went without its
        results), a listing it needed failed, or a write is stuck past its
        deadline
    2   refused: the command refused what it was asked (a named target, a
        placement, a bake without its source, a reconcile whose controller
        is suspect), or no fleet is configured, or its configuration is
        invalid
    75  retry: nothing was done, and the same command may succeed later
        unchanged (EX_TEMPFAIL): the cron or internal reconcile lock was
        held, a run's server was reclaimed

When one command both failed and refused, it exits 1: a failed mutation is
what an operator must look at first.

A journal that cannot be read or written fails `cassini fleet reconcile`
(1): the controller's journal is the record its next look compares
against. `kill` and `up` warn of one and exit by their outcome: their
intent is on the server's label, which that look reads
(docs/architecture/fleet-state.md, cassini-2i57.50).

`cassini is-live` keeps its own three answers, which bin/salesagent-remote-run
reads (0 live, 1 not live, 2 could not ask the daemon), and refuses an id
that is not a bare worktree id with USAGE, never 2, which the wrapper would
read as "could not verify" (cassini-2i57.6's review).

fleet/cli.py, the bake and main.py's fleet path exit through `status()`;
`cassini fleet --help` states `TABLE`, so the help, the runbook and the code
say one thing.
"""

from __future__ import annotations

from collections.abc import Iterable

from cassini.fleet.outcome import Outcome

OK = 0
FAILED = 1
REFUSED = 2
RETRY = 75
# EX_USAGE (sysexits.h): `cassini is-live` given anything but a bare worktree id.
USAGE = 64

# Each code a fleet command exits with, and what it means, as the help says it.
TABLE = (
    (OK, "done, or a dry run planned it"),
    (FAILED, "a mutation it applied failed, a listing it needed failed, or a write is stuck past its deadline"),
    (REFUSED, "refused what it was asked, or no fleet is configured, or the configuration is invalid"),
    (RETRY, "nothing done, and the same command may succeed if tried again later"),
)

# When a fleet command acts without --apply.
APPLY_RULE = (
    "A command that acts on more than the one target it names (reconcile, reap, up, bake) only prints what it "
    "would do unless given --apply; kill names its target and acts."
)


def status(outcomes: Iterable[Outcome | None] = (), *, failed: bool = False, refused: bool = False) -> int:
    """The exit status of a command whose mutations came to `outcomes`,
    which also `failed` (a listing, a stuck write) or `refused` as a whole:
    FAILED over REFUSED over OK."""
    seen = [o for o in outcomes if o is not None]
    if failed or any(o.failed for o in seen):
        return FAILED
    if refused or any(o.refused for o in seen):
        return REFUSED
    return OK


def help_text() -> str:
    """The exit table and the --apply rule, as `cassini fleet --help` ends."""
    table = "; ".join(f"{code} {meaning}" for code, meaning in TABLE)
    return f"Exit status: {table}. {APPLY_RULE}"
