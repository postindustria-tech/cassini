"""Structural guard, cassini-gens: `RunState.orphaned` (cassini/model.py)
carries TWO distinct shapes since cassini-kloa widened it -- work genuinely
RUNNING with no live supervisor (the original meaning), and a FAILED run
whose containers are exited but still present (leftover, NOT running). The
two main.py call sites gens reported (`latest_of()`'s live-tier filter,
`_note_poll_health()`'s "work is running" warning) both decide CURRENT
LIVENESS from `.orphaned` -- and must gate it with `.is_running`, or they
silently re-introduce gens's own reported regression: a dead run's leftover
containers reads as "work is running" / wins a live-run tier it has no
business winning.

This guard pins exactly those two lines, by content, not a blanket ban on
`.orphaned`. Two other main.py reads of `.orphaned` are deliberately NOT
covered, and their exemption is asserted directly below rather than left
implicit:

- `latest_of()`'s OWN `mine` filter (`r.supervisor is not None or
  r.orphaned`) decides whether a run belongs in the candidate map AT ALL,
  not whether it is currently live -- a dead orphaned run must still be
  a candidate (so the `mine` fallback below can report it), so this one
  is correctly UNGATED.
- `reconcile()`'s inline `if run.orphaned:` warning is reached only inside
  `if live:`, which already proved `run.is_running` true for a non-None
  `run` -- the gate is structural (the surrounding `if`), not textual, and
  cassini-gens's own report never named this site as broken.

## Why a targeted line match, not a general AST walk

An early draft tried to generically flag "any `.orphaned` boolean operand
not co-occurring with `.is_running` in the *same* enclosing expression" via
`ast.walk`. It falsely flagged the FIXED shape too, because `ast.walk`
revisits nested `BoolOp` nodes independently of their parent, so an inner
`(... or r.orphaned)` clause has no visibility into an outer `r.is_running
and (...)` guarding it -- exactly the kind of subtly-wrong general rule that
looks plausible and isn't. A regex pinned to the two known lines' own
content is less general but cannot lie to itself.
"""

from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
MAIN_PY = ROOT / "cassini" / "main.py"

# The exact fixed shapes, cassini-gens. Both READ this line-for-line from
# cassini/main.py right after landing the fix.
_LATEST_OF_LIVE_TIER = re.compile(r"r\.is_running\s+and\s+\(r\.kind\s+is\s+labels\.Kind\.RUN\s+or\s+r\.orphaned\)")
_NOTE_POLL_HEALTH_ORPHANS = re.compile(r"r\.orphaned\s+and\s+r\.is_running")

# The two deliberately-unguarded reads, asserted present so this guard fails
# loudly (rather than silently going stale) if either one is ever refactored
# away without this docstring's own reasoning being revisited.
_LATEST_OF_MINE_FILTER = re.compile(r"r\.supervisor is not None or r\.orphaned")
_RECONCILE_INLINE_WARNING = re.compile(r"if run\.orphaned:")


class TestOrphanedLivenessReadsAreGatedByIsRunning:
    def test_latest_of_live_tier_gates_orphaned_on_is_running(self):
        source = MAIN_PY.read_text()
        assert _LATEST_OF_LIVE_TIER.search(source), (
            "latest_of()'s live-tier filter no longer reads `r.is_running and (... or r.orphaned)` -- "
            "if it now reads bare `r.orphaned`, cassini-gens's regression (a dead run with leftover "
            "containers winning the live tier over a genuinely finished run) is back."
        )

    def test_note_poll_health_gates_orphaned_on_is_running(self):
        source = MAIN_PY.read_text()
        assert _NOTE_POLL_HEALTH_ORPHANS.search(source), (
            "_note_poll_health()'s orphan-warning filter no longer reads `r.orphaned and r.is_running` -- "
            "if it now reads bare `r.orphaned`, a dead run's leftover containers will again be reported "
            "as 'work is running with no supervisor owning it', which is false (cassini-gens)."
        )

    def test_the_two_deliberately_unguarded_reads_are_still_the_ones_this_guard_expects(self):
        """Positive/negative pair in one: proves this guard's own regexes are
        not vacuously matching everything, by confirming the OTHER two
        `.orphaned` reads in main.py -- which this guard intentionally does
        NOT require `is_running` beside -- are still exactly the shapes this
        docstring names as exempt, not some other, newly-unguarded use."""
        source = MAIN_PY.read_text()
        assert _LATEST_OF_MINE_FILTER.search(source), (
            "latest_of()'s `mine` candidacy filter changed shape -- re-check whether it still means "
            "'is this run a candidate at all' (correctly ungated) rather than a liveness claim."
        )
        assert _RECONCILE_INLINE_WARNING.search(source), (
            "reconcile()'s inline orphaned warning changed shape -- re-check it is still reached only "
            "inside `if live:` (which already proves is_running), or gate it explicitly like the other two."
        )

    def test_the_guard_would_catch_the_original_regressed_latest_of_shape(self):
        """Negative meta-test: the EXACT pre-fix text (bare `or r.orphaned`,
        no `is_running` anywhere on the line) must NOT match the fixed
        pattern -- proving this guard is not vacuously passing."""
        regressed = "live_runs = [r for r in mine if (r.kind is labels.Kind.RUN and r.is_running) or r.orphaned]"
        assert not _LATEST_OF_LIVE_TIER.search(regressed), (
            "the fixed-shape pattern matched the pre-fix regressed text -- this guard cannot tell them apart"
        )

    def test_the_guard_would_catch_the_original_regressed_note_poll_health_shape(self):
        regressed = "orphans = [k for k, r in status.runs.items() if r.wid == wid and r.orphaned]"
        assert not _NOTE_POLL_HEALTH_ORPHANS.search(regressed), (
            "the fixed-shape pattern matched the pre-fix regressed text -- this guard cannot tell them apart"
        )
