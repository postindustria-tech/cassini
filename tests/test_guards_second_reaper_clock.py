"""STRUCTURAL GUARD for cassini-ay66's disease: a function that computes its
OWN `datetime.now(...)` and assigns it directly to feed a TTL/expiry
DECISION, with no `now=` parameter of its own for a caller (or a replay test)
to override -- a second, un-injectable clock racing whatever `now` a caller
already froze elsewhere in the same call graph.

`lifecycle._reap_candidates()` had exactly this shape: its own unconditional
`now = datetime.now(timezone.utc)`, deaf to whatever `now` `reap_expired()`/
`reaper.plan()` had already been given for the label-expiry check. A test (or
production caller) could freeze the label-expiry clock and still watch a
corpse-TTL decision keep advancing with real wall-clock time regardless -- the
exact mechanism that let `tests/data/qay8_write_side.json`'s fixture decay
once and would have decayed it again on the same schedule.

AST, not regex: the disease is an ASSIGNMENT shape (`x = datetime.now(...)`,
or `x.y = datetime.now(...)`) that is not the sole body of an
`if now is None:` guard -- the shape `reap_expired()`'s own `now`,
`labels.build()`'s own `now`, and `reaper.plan()`'s own `now` all already use.
Those three use `now or datetime.now(...)`, a `BoolOp` embedded in a larger
expression, never a bare `Assign` whose `.value` is *directly* the
`datetime.now(...)` `Call` -- structurally distinct from the disease and never
flagged here. Non-regex, so per this suite's own guard-authoring convention
there is no "would-be-missed" regex-slip case to add -- positive and negative
meta-tests suffice.

Not every bare `datetime.now(...)` in the package is even this AST shape.
`supervisor._now_rfc3339()` RETURNS one directly, chained straight into
`.strftime(...)`, to build a `docker events --since/--until` window boundary
-- never assigned to a variable that a later decision reads, so it has no
`Assign` node for this guard to match at all; no allowlist entry is needed for
it, unlike the deliberate exclusions below.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, rel

# (filename, lineno) -> reason. A stale entry (naming a line that no longer
# offends) is caught by test_the_allowlist_only_shrinks below -- the same
# ratchet test_guards_bounded_docker_wait.py's ALLOWLIST uses.
#
# _compose_candidates()'s own now (feeding ComposeContainer.running_minutes ->
# reaper.orphaned_stacks()'s ORPHAN_GRACE_MINUTES check) used to be allowlisted
# here, deliberately deferred by cassini-ay66's own codebase-scan atom as out
# of that bead's stated scope. cassini-u4ku fixed it: _compose_candidates()
# now takes the same `now: datetime | None = None` parameter
# _reap_candidates() and reap_expired() already use, and reap_expired() passes
# its own now through to it -- one now (or the real clock, if none is given)
# now governs all three checks in a single reap pass, not three independent
# clocks.
ALLOWLIST: dict[tuple[str, int], str] = {
    ("slices.py", 240): (
        "run_slice_supervised()'s `died_at` (cassini-fcfa): an OBSERVATION of "
        "an event -- the instant the slice's foreground `docker run` returned "
        "-- not a 'current time' a later decision reads in place of an "
        "injectable one. It has to be read after the run returns, which a "
        "frozen `now: datetime | None` parameter cannot express. Since "
        "cassini-rmo4.2 it is compared with the expiry derived from the "
        "slice's own State.StartedAt, read from Docker while the slice ran; "
        "on the box both are that machine's clock. A replay pairs a RECORDED "
        "start with today's `died_at`, so the replay tests move the TTL "
        "policy rather than this clock (tests/"
        "test_a_slice_reaped_at_its_ttl_says_so.py's `_well_inside()`). The "
        "decision itself, lifecycle.reaped_at_ttl(), takes `died_at` as a "
        "parameter and is fully injectable. Line shifted from 1183 to 1223 by "
        "cassini-unok's "
        "SliceExit stdout/stderr fields and the two helpers above it, then to "
        "1192 by cassini-ry7g.1 moving the image and sidecar argv above it "
        "into cassini/daemon.py, then to 1171 by cassini-ry7g.1 moving the "
        "slice's own argv and the slice_logs_args() helper above it into "
        "cassini/daemon.py, then to 1177 by cassini-ry7g.1's SliceRun "
        "comment and binding above it, then to 1167 by cassini-ry7g.1 "
        "deleting the now-uncalled _label_args() helper above it, then to "
        "1166 by cassini-ry7g.2 dropping the unused os import, then to 1099 "
        "by cassini-ry7g.6 moving the box-side build script above it into "
        "cassini/daemon.py, then to 1097 by cassini-ry7g.2 dropping the "
        "follow's imports, then to slices.py:119 by cassini-ry7g.2 moving the "
        "slice's run-then-read sequence out of lifecycle.py, then to 126 by "
        "the sidecar call above it taking its capabilities, then to 212 by "
        "cassini-rmo4.2's _StartReading above it and the cidfile it waits "
        "on, then to 238 by that review's READS_AFTER_RETURN bound and the "
        "try/finally that now removes the cidfile's directory, then to 240 "
        "by cassini-ud13's `forwarded` parameter and its hand-on to "
        "plan_slice() above it -- same hit, not a new one."
    ),
}


def _is_now_is_none_guard(test: ast.expr) -> bool:
    """Whether an `if` test is exactly `now is None`."""
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "now"
        and len(test.ops) == 1
        and isinstance(test.ops[0], ast.Is)
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value is None
    )


def _is_datetime_now_call(node: ast.expr) -> bool:
    """Whether an expression is directly `datetime.now(...)` -- not embedded
    in a `BoolOp`/`return`/method chain, which is what makes this an
    assignment a later decision can read as "the current time", the disease
    shape, rather than the already-injectable `now or datetime.now(...)` seam
    the rest of this codebase uses."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "now"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "datetime"
    )


def _unguarded_now_assignments(path: Path) -> list[int]:
    """Line numbers of `x = datetime.now(...)` assignments in `path` that are
    not the sole body of an `if now is None:` guard."""
    tree = ast.parse(path.read_text())

    guarded_assign_ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.If) and _is_now_is_none_guard(node.test) and len(node.body) == 1:
            only = node.body[0]
            if isinstance(only, ast.Assign) and _is_datetime_now_call(only.value):
                guarded_assign_ids.add(id(only))

    offenders: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_datetime_now_call(node.value) and id(node) not in guarded_assign_ids:
            offenders.append(node.lineno)
    return offenders


def test_every_bare_datetime_now_assignment_is_guarded_or_allowlisted():
    offenders: dict[str, list[int]] = {}
    for path in modules():
        unexplained = [ln for ln in _unguarded_now_assignments(path) if (rel(path), ln) not in ALLOWLIST]
        if unexplained:
            offenders[rel(path)] = unexplained
    assert offenders == {}, (
        f"{offenders} assign datetime.now(...) directly to a variable with no `if now is None:` "
        "guard and no ALLOWLIST entry here -- a second, un-injectable clock, cassini-ay66's "
        "disease. Either thread a `now: datetime | None = None` parameter through the enclosing "
        "function (the `if now is None:\\n    x = datetime.now(...)` shape reap_expired() and "
        "_reap_candidates() already use), or add an ALLOWLIST entry here explaining why this one "
        "is safe or deliberately deferred."
    )


def test_the_allowlist_only_shrinks():
    """A stale entry documents debt already repaid -- the same ratchet
    test_guards_bounded_docker_wait.py's ALLOWLIST enforces."""
    for filename, lineno in ALLOWLIST:
        assert lineno in _unguarded_now_assignments(PKG / filename), (
            f"{filename}:{lineno} is allowlisted but no longer offends -- remove the stale entry."
        )


class TestTheGuardWouldCatchANewUnguardedClock:
    """Meta-tests -- positive and negative. AST-based, not regex, so there is
    no regex-slip case to pin (non-regex guards need only these two, per this
    suite's own guard-authoring convention)."""

    def test_positive_a_new_unguarded_assignment_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text(
            "from datetime import datetime, timezone\ndef f():\n    now = datetime.now(timezone.utc)\n    return now\n"
        )
        assert _unguarded_now_assignments(probe) == [3]

    def test_positive_an_attribute_target_assignment_is_also_caught(self, tmp_path):
        """The dotted-target form (`self.x = datetime.now(...)`) is the same
        disease under a different spelling -- proving the check is not merely
        a `\\w+\\s*=` regex that a leading `self.` would slip past."""
        probe = tmp_path / "probe.py"
        probe.write_text(
            "from datetime import datetime, timezone\n"
            "class C:\n"
            "    def f(self):\n"
            "        self.now = datetime.now(timezone.utc)\n"
            "        return self.now\n"
        )
        assert _unguarded_now_assignments(probe) == [4]

    def test_negative_the_guarded_fallback_shape_is_not_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text(
            "from datetime import datetime, timezone\n"
            "def f(now=None):\n"
            "    if now is None:\n"
            "        now = datetime.now(timezone.utc)\n"
            "    return now\n"
        )
        assert _unguarded_now_assignments(probe) == []

    def test_negative_the_now_or_real_clock_shape_is_not_caught(self, tmp_path):
        """The seam `reap_expired()`, `labels.build()`, and `reaper.plan()`
        already use -- already injectable, not this disease."""
        probe = tmp_path / "probe.py"
        probe.write_text(
            "from datetime import datetime, timezone\n"
            "def f(now=None):\n"
            "    stamp = now or datetime.now(timezone.utc)\n"
            "    return stamp\n"
        )
        assert _unguarded_now_assignments(probe) == []

    def test_negative_a_returned_datetime_now_with_no_assignment_is_not_caught(self, tmp_path):
        """`supervisor._now_rfc3339()`'s own shape -- returned directly, never
        assigned, so it has no `Assign` node for this guard to match at all."""
        probe = tmp_path / "probe.py"
        probe.write_text(
            "from datetime import datetime, timezone\n"
            "def f():\n"
            "    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')\n"
        )
        assert _unguarded_now_assignments(probe) == []
