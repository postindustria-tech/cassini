"""What came of one mutation a fleet command made or refused (cassini-2i57.13).

Before this, an outcome was a string: `"done"`, `"kept"`, and sentences such
as `"failed: ..."`, `"blocked: ..."`, `"out of capacity: ..."` and
`"<outcome>; labels not written: ..."`, compared by hand to decide an exit and
parsed by whoever read the JSON (the review's AR-05, CON-03). An `Outcome`
is a code an agent switches on, the sentence a person reads, and, where the
cause has a name, a reason code. fleet/render.py turns one into text,
fleet/wire.py into JSON, and fleet/exits.py into an exit status.

`describe()` is the one way the fleet names an exception it caught (the
review's DRY-15). It lives here, beside the outcome that carries its text,
because the application loop names a failure where it catches it and sits
below the rendering layer.

This module imports the standard library and the ports' exception types
only, so the application loop and every transport can share it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from cassini.fleet.ports import OutOfCapacity


class Code(str, Enum):
    """What came of a mutation.

    `kept` is the fleet changing its own mind on a fresh reading: a deletion
    the second reading called off, an archive entry copied to again since it
    was listed, an image no longer stuck when read again. `refused` is the
    fleet declining what it was asked: `cassini fleet kill`'s policy
    refusal, or its second reading's, of the server the operator named; a
    bake without the salesagent to pre-build. One keep of the delete gate is
    `kept` under reconcile and `refused` under kill, because only kill was
    asked for that server by name; its reason names which keep it was
    (cassini-2i57.50).
    """

    # The mutation went through.
    DONE = "done"
    KEPT = "kept"
    REFUSED = "refused"
    # A deletion that copies first did not go ahead: its copy did not
    # complete, so the server stays.
    BLOCKED = "blocked"
    # A deletion waiting for the snapshot that stands in for its copy to be
    # ready (cassini-9rx5.16). Not a failure: the next look deletes it then.
    SNAPSHOTTING = "snapshotting"
    # A deletion whose snapshot failed, waiting for the one fresh snapshot
    # taken in its place (cassini-9rx5.20). Not a failure: the fleet retried.
    SNAPSHOT_RETRIED = "snapshot-retried"
    # A deletion that went ahead without the server's results: its copy, its
    # snapshot and the retry all failed (cassini-9rx5.20).
    UNPRESERVED = "deleted-unpreserved"
    # The provider refused or failed the call, or the call raised.
    FAILED = "failed"


# The codes that mean a mutation the command applied failed: exit 1
# (fleet/exits.py).
FAILURES = frozenset({Code.FAILED, Code.BLOCKED, Code.UNPRESERVED})


class Reason(str, Enum):
    """Why a mutation did not go as asked, for an agent to switch on. A
    policy refusal carries the policy's own code instead (policy.py imports
    only the standard library, so its codes are its own)."""

    # The provider had no stock of any (type, location) the request named.
    OUT_OF_CAPACITY = "out-of-capacity"
    # The provider refused or failed the call.
    PROVIDER_ERROR = "provider-error"
    # The server, builder or image was no longer listed as the pool's when
    # it was read again or written to: deleted or relabelled since.
    NOT_LISTED = "not-listed"
    # The copy of the server's results did not complete.
    COPY_FAILED = "copy-failed"
    # The pool names no archive_root, so nothing can copy the results first.
    NO_ARCHIVE = "no-archive"
    # The verdict of a fresh reading just before the call no longer called
    # for it: the rule no longer deletes it, or the box, read under the
    # fence, holds a run slot. A kill's fresh verdict says the kill
    # policy's own code instead.
    READ_AGAIN = "read-again"
    CONTROL_BUSY = "control-busy"
    IDENTITY_CHANGED = "identity-changed"
    # Another operation's intent is open on the server (cassini-2i57.23).
    INTENT_OPEN = "intent-open"
    # The delete gate could not fence the machine before its copy: another
    # operation's live fence holds the box, or the box could not be asked.
    # Nothing was copied (cassini-2i57.50).
    NOT_FENCED = "not-fenced"
    # At the gate's last step the box's fence no longer held this deletion's
    # id: another operation fenced the box during the copy.
    FENCE_LOST = "fence-lost"
    # The gate's own fence expired by the box's clock before its last
    # reading: admission reopened during the copy, so that reading cannot
    # vouch for the gap. `kill --force` overrides this keep.
    FENCE_EXPIRED = "fence-expired"


@dataclass(frozen=True)
class Outcome:
    """One mutation's outcome: its code, the sentence that says why when
    there is more to say than the code, and a reason code (a `Reason`, or a
    policy code: any str enum member) when the cause has a name."""

    code: Code
    why: str | None = None
    reason: str | None = None

    @property
    def failed(self) -> bool:
        """A mutation the command applied failed (exits.FAILED)."""
        return self.code in FAILURES

    @property
    def refused(self) -> bool:
        return self.code is Code.REFUSED


DONE = Outcome(Code.DONE)
SNAPSHOTTING = Outcome(Code.SNAPSHOTTING)
SNAPSHOT_RETRIED = Outcome(Code.SNAPSHOT_RETRIED)


def kept(why: str | None = None, reason: str | None = None) -> Outcome:
    return Outcome(Code.KEPT, why, reason)


def refused(why: str, reason: str | None = None) -> Outcome:
    return Outcome(Code.REFUSED, why, reason)


def blocked(why: str, reason: str | None = Reason.COPY_FAILED) -> Outcome:
    return Outcome(Code.BLOCKED, why, reason)


def unpreserved(why: str) -> Outcome:
    return Outcome(Code.UNPRESERVED, why)


def failed(why: str, reason: str | None = Reason.PROVIDER_ERROR) -> Outcome:
    return Outcome(Code.FAILED, why, reason)


def failure(exc: BaseException) -> Outcome:
    """The outcome of a call that raised `exc`: out of capacity, or failed,
    with describe()'s sentence."""
    if isinstance(exc, OutOfCapacity):
        return Outcome(Code.FAILED, describe(exc), Reason.OUT_OF_CAPACITY)
    return Outcome(Code.FAILED, describe(exc), Reason.PROVIDER_ERROR)


class Said:
    """Mixed into an exception whose message is already the whole sentence
    (a NotListed write, a bake step that failed or a stop it was given):
    describe() shows it bare, without its type's name."""


def describe(exc: BaseException) -> str:
    """The one way the fleet names an exception it caught: Ctrl-C as
    itself, a stock-out as such, an exception whose message is the sentence
    (`Said`) bare, and every other as its type and message, so a
    ProviderError reads the same in every command."""
    if isinstance(exc, KeyboardInterrupt):
        return "interrupted (Ctrl-C)"
    if isinstance(exc, OutOfCapacity):
        return f"out of capacity: {exc}"
    if isinstance(exc, Said):
        return str(exc)
    return f"{type(exc).__name__}: {exc}"
