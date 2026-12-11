"""cassini-a0ah's own structural backstop.

executed_total() must never be able to answer "how many tests did this run
execute" by guessing which directory in a SHARED, multi-writer test-results/
is newest -- it was doing exactly that, undetected, until a stale leftover
directory's total got recorded as a DIFFERENT run's own (a provisioning
failure that wrote nothing new inherited a previous run's count because
`workdir` is reused across every run of one worktree).

This guard pins two invariants a future "helpful" edit could reintroduce
without meaning to:

  1. `own_dirs` stays a REQUIRED parameter, never one with a default that
     lets a caller omit it and quietly fall back to "figure out which
     directory is mine yourself" -- the exact shape of the original bug.
  2. An empty `own_dirs` never falls through to reading whatever the shared
     root's test-results/ happens to hold, even when real, non-empty suite
     reports are sitting right there waiting to be misread as this run's.

Positive (mistakes the guard exists to prevent) and negative (real,
legitimate use the guard must not break) cases both included, per this
project's own guard-writing convention -- see
tests/test_guards_raw_readers_stay_private.py for the sibling guard that
pins the OTHER half of this same fix (the now-fully-removed
`_suite_totals_unchecked` wrapper).
"""

from __future__ import annotations

import inspect
import json

from cassini import results


class TestExecutedTotalCannotFallBackToGuessing:
    def test_own_dirs_is_a_required_parameter(self) -> None:
        """POSITIVE: the signature itself refuses the single-argument call
        shape that made cassini-a0ah possible -- a caller MUST state which
        directories are its own; there is no default that lets it not say."""
        sig = inspect.signature(results.executed_total)
        params = list(sig.parameters.values())
        assert len(params) == 2, f"executed_total() no longer takes exactly (root, own_dirs): {params}"
        own_dirs_param = params[1]
        assert own_dirs_param.name == "own_dirs"
        assert own_dirs_param.default is inspect.Parameter.empty, (
            "own_dirs has a default value -- a caller can once again omit it and fall back to "
            "guessing which directory in a shared root is 'the' run's, cassini-a0ah's exact mechanism"
        )

    def test_an_empty_own_dirs_never_reads_the_shared_root_anyway(self, tmp_path) -> None:
        """POSITIVE: even with real, readable, non-empty suite reports sitting
        in the shared root's test-results/, an empty own_dirs must return
        None -- never fall through to reading them regardless."""
        stamp = tmp_path / "test-results" / "innet_190826_0800"
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 999, "passed": 999}}))

        assert results.executed_total(str(tmp_path), ()) is None

    def test_a_named_own_dir_that_exists_is_still_read_correctly(self, tmp_path) -> None:
        """NEGATIVE: the guard above must not be satisfiable by a function
        that simply always returns None -- naming a real directory of its
        own must still produce the real total."""
        stamp = tmp_path / "test-results" / "innet_200826_1200"
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 7, "passed": 7}}))

        assert results.executed_total(str(tmp_path), ("innet_200826_1200",)) == 7

    def test_suite_totals_unchecked_is_gone_not_merely_unused(self) -> None:
        """The wrapper that used to make the shared-root guess on
        executed_total()'s behalf is removed outright, not left dead beside
        its retired caller (see tests/test_guards_raw_readers_stay_private.py
        for the fuller rationale)."""
        assert not hasattr(results, "_suite_totals_unchecked")
