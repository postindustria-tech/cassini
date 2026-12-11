"""cassini-21hq -- `cassini kill`'s own CLI surface must not present an
ambiguous "found nothing" as an unambiguous clean success.

Reported live: a kill that found no supervisor of its own scope, while a run
for that wid was genuinely still in flight, printed only "no compose stack of
its own to remove" and exited 0 -- the ABSENCE of the "killed supervisor ..."
line was the only signal anything went wrong, easy to miss, and the caller's
next `cassini run --detach` silently attached to the survivor instead of
launching fresh.

These pin the CLI's own presentation of `kill.Killed.still_live`
(computed in cassini/lifecycle.py, tests/test_lifecycle.py's own
`TestAnEmptyKillIsNotAssumedQuiet`): `kill_supervisor` is mocked directly here
so this file is about main.py's WORDING and EXIT CODE, not about how
`still_live` itself gets computed.
"""

from __future__ import annotations

from typer.testing import CliRunner

from cassini import kill, main


def _status_with_no_runs():
    from cassini import model as _m

    return _m.PollStatus(
        reachable=_m.Reading.YES,
        poll_complete=_m.Reading.YES,
        container_census=0,
        observed_at=_m.DaemonTime(info={"SystemTime": "2026-08-21T09:00:00.000000000Z"}),
        runs={},
    )


class TestKillSurfacesAStillLiveRunLoudly:
    def test_still_live_gets_its_own_distinct_warning_and_stays_nonzero(self, monkeypatch):
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _status_with_no_runs())
        monkeypatch.setattr(
            kill,
            "kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(still_live=True),
        )
        result = CliRunner().invoke(main.app, ["kill", "sa-abc"])

        assert result.exit_code != 0, "a run that is still live must not exit 0"
        out = result.output.lower()
        assert "still" in out and ("live" in out or "in flight" in out), (
            f"still_live=True produced no distinct liveness warning: {result.output!r}"
        )
        assert "no in-flight run found" not in out, (
            "the still-live case must not reuse the ordinary no-op's wording -- "
            f"that is exactly the ambiguity this fix removes: {result.output!r}"
        )

    def test_genuinely_nothing_here_keeps_its_original_quiet_wording(self, monkeypatch):
        """The ordinary no-op this fix must not disturb: killing a wid with no
        run at all stays exactly what it read before (cassini-21hq's own
        acceptance bar)."""
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _status_with_no_runs())
        monkeypatch.setattr(
            kill,
            "kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(still_live=False),
        )
        result = CliRunner().invoke(main.app, ["kill", "sa-abc"])

        assert result.exit_code != 0
        assert "no in-flight run found for sa-abc" in result.output.lower()

    def test_a_successful_kill_is_unaffected(self, monkeypatch):
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _status_with_no_runs())
        monkeypatch.setattr(
            kill,
            "kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(supervisors=("abc123",)),
        )
        result = CliRunner().invoke(main.app, ["kill", "sa-abc"])

        assert result.exit_code == 0
        assert "killed supervisor abc123 for sa-abc" in result.output.lower()


class TestKillReportsALeftoverOnlyCleanupAsSuccess:
    """cassini-myky/cassini-0xop: `Killed.__bool__` was `bool(supervisors)`
    alone, so a kill that found no supervisor of ITS OWN scope but DID remove
    real leftover compose-stack containers/resources (killed.removed
    non-empty) fell through to `not killed` -> `still_live` False -> "no
    in-flight run found", exit 1 -- misreporting a genuine, successful
    cleanup as if nothing happened at all.
    """

    def test_a_leftover_only_cleanup_exits_zero_and_says_so(self, monkeypatch):
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _status_with_no_runs())
        monkeypatch.setattr(
            kill,
            "kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(removed=("net1", "vol1")),
        )
        result = CliRunner().invoke(main.app, ["kill", "sa-abc"])

        assert result.exit_code == 0, result.output
        out = result.output.lower()
        assert "no in-flight run found" not in out, (
            f"a real cleanup (removed non-empty) was reported as the ordinary no-op: {result.output!r}"
        )
