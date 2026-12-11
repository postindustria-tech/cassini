"""A run whose server died at import must not be reported as 2086 failures.

Reproduced three times, most recently as run sa-602eec0b. Containers come up,
`cassini status` says RUNNING for the full duration, the run completes, and it
reports per-suite numbers. The server under test was dead from the first second:

    docker logs <wid>-adcp-server-1:
      File "/app/src/core/audit_logger.py", line 33, in <module>
        audit_handler = logging.FileHandler(LOG_DIR / "audit.log")
      PermissionError: [Errno 13] Permission denied: '/app/logs/audit.log'

Built at MODULE level, so the imports die rather than the tests — which is why it
reads as an application bug rather than an environment one. From that run's own
reports: bdd.json 2086 failures, 100% carrying one identical message about the
stack being unreachable; e2e.json 34 "Server not ready after 60s"; ui.json 5 of 5
errored.

Two independent halves, and only one of them is a regression.

HALF A WAS a deleted export, TEST_GID, and its tests lived here. It and every
test of it are GONE — not fixed, removed. The box runs a rootless daemon now, so
a container's files are owned by the invoking user and there is no uid:gid pair
to get right. Measured before deleting: container uid 0 -> host file uid=1003
(sacirunner). See cassini-qay.17.

HALF B never existed. RunState.unhealthy (model.py:454) already computes exactly
"which required services are failing their healthcheck", and its only consumers
are two display sites in top.py. The command people actually run during an
incident prints `state : RUNNING` and two hints. The tool knew, and did not say.
"""

from __future__ import annotations

from types import SimpleNamespace

from cassini import main, model, results
from tests import capabilities


class TestHalfBWhatTheRunIS:
    """`cassini status` must say what the run is DOING, not merely that it lives.

    Deliberately NOT keyed on healthchecks. Owner direction: compose's probes are
    too aggressive — containers read unhealthy while starting up or under load,
    which is not what is being tested — so a healthcheck must never gate a run.

    Nor is progress sufficient on its own, which is worth stating because it is
    the obvious next guess: run sa-602eec0b WAS progressing. It produced 2086
    failures briskly and was never quiet. Detecting that a run is graded against
    a stack that never came up is cassini-qay.18, at the RESULTS layer, where the
    distinctive fact lives — 2086 failures carrying one identical message.

    What belongs HERE is the smaller, honest half: the command people reach for
    during an incident should report the run's phase and whether work is running
    that nothing owns.
    """

    # A namespace with the real attribute names, so a typo in main.py is a
    # visible AttributeError rather than a silently-defaulted None.
    #
    # unhealthy_required/provisioning_services/containers/age were added for
    # cassini-2g5's provisioning diagnostics (main.reconcile() now reads them
    # unconditionally, before even checking phase) -- empty/None here so this
    # class's fakes keep meaning exactly what they meant before that ticket:
    # a run with nothing declared unhealthy and no provisioning containers to
    # name, which is what "not a `PROVISIONING`-phase, not a `Phase` enum at
    # all" already implied when `phase` was a bare string like "unit".
    #
    # suites/suites_may_be_truncated were added for cassini-5lzl (reconcile()
    # names a run whose suite table may have been cut off by the banner
    # channel's fixed tail) -- empty/False here so this class's fakes keep
    # meaning exactly what they meant before that ticket: a run with nothing
    # to have truncated.
    def _run(self, *, phase, orphaned=False, is_running=True, quiet_for=None):
        return SimpleNamespace(
            is_running=is_running,
            phase=phase,
            orphaned=orphaned,
            quiet_for=quiet_for,
            unhealthy_required=(),
            provisioning_services=(),
            containers=(),
            age=None,
            suites=(),
            suites_may_be_truncated=False,
        )

    def _reconcile(self, monkeypatch, capsys, *, run):
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        monkeypatch.setattr(
            main.results, "pull_reports", lambda *a, **k: results.PullResult(reports=True, manifest=True)
        )
        monkeypatch.setattr(main.results, "summarize", lambda root, **kw: [])
        # _note_poll_health() (called unconditionally on the live branch,
        # regardless of `run` already being supplied) makes its OWN separate
        # state.list_runs() poll -- reached via runtime.run_remote, wrapped
        # in contextlib.suppress(Exception) so an unmocked real attempt fails
        # silently rather than failing the test (cassini-ufr). None of this
        # class's assertions are about that poll's own output (all fixed on
        # `run`'s own attributes), so give it an empty, fully-healthy reply.
        monkeypatch.setattr(
            main.state,
            "list_runs",
            lambda *a, **k: model.PollStatus(
                reachable=model.Reading.YES,
                poll_complete=model.Reading.YES,
                container_census=0,
                observed_at=None,
                runs={},
            ),
        )
        main.reconcile(capabilities.observer(), "sa-aaa", "/srv/sa-runs/sa-aaa", run=run)
        return capsys.readouterr().err

    def test_status_says_which_phase_the_run_is_in(self, monkeypatch, capsys) -> None:
        """The bare state alone is what it said for thirty minutes while
        nothing ran (spelled `RUNNING` then, lowercase since cassini-evjt)."""
        run = self._run(phase="bdd_e2e")
        err = self._reconcile(monkeypatch, capsys, run=run)
        assert "state  : running" in err
        assert "bdd_e2e" in err, "status said only the state and not what the run was doing"

    def test_status_warns_when_work_is_running_that_nothing_owns(self, monkeypatch, capsys) -> None:
        """An orphaned stack was observed live at 3h43m and 11.1% CPU."""
        run = self._run(phase="bdd_e2e", orphaned=True)
        err = self._reconcile(monkeypatch, capsys, run=run)
        assert "no supervisor" in err, "work with nothing owning it was not reported"

    def test_a_healthy_looking_run_is_not_warned_about(self, monkeypatch, capsys) -> None:
        """Non-vacuity: the warning must not fire for an ordinary run.

        A status line that warns on every run is the alarm nobody reads, which is
        the same objection that removed UNHEALTHY from the live table.
        """
        run = self._run(phase="unit")
        err = self._reconcile(monkeypatch, capsys, run=run)
        assert "no supervisor" not in err

    def test_reconcile_does_not_re_poll_when_it_was_given_the_run(self, monkeypatch, capsys) -> None:
        """The seam REMOVES a round trip rather than adding one.

        status and fetch already call latest_run(wid), a full list_runs poll;
        reconcile then called state.is_live, which is a second one. Passing the
        RunState in makes the second unnecessary.
        """
        called = []
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: called.append(1) or True)
        run = self._run(phase="unit")
        self._reconcile(monkeypatch, capsys, run=run)
        assert not called, "reconcile polled the box again for liveness it was already handed"

    def test_status_names_how_long_the_run_has_been_quiet(self, monkeypatch, capsys) -> None:
        """cassini-qay.16: the third leg of this same class. quiet_for was
        already computed by the model but reachable only from `cassini top` —
        the difference between a healthy long run and a wedged one, which
        elapsed time alone cannot express (cassini-1g7)."""
        from datetime import timedelta

        run = self._run(phase="unit", quiet_for=timedelta(minutes=2))
        err = self._reconcile(monkeypatch, capsys, run=run)
        assert "quiet" in err and "2m" in err

    def test_a_run_that_has_never_printed_names_no_quiet_duration(self, monkeypatch, capsys) -> None:
        """None means 'never printed anything', not 'quiet for 0'."""
        run = self._run(phase="unit", quiet_for=None)
        err = self._reconcile(monkeypatch, capsys, run=run)
        assert "quiet" not in err

    def test_a_long_silence_is_flagged_not_just_reported(self, monkeypatch, capsys) -> None:
        """Past the same threshold `cassini top` colours by (top.TOO_QUIET) —
        imported, not duplicated, so status and the dashboard cannot disagree."""
        from datetime import timedelta

        from cassini.top import TOO_QUIET
        from cassini.ui import WARN

        run = self._run(phase="unit", quiet_for=TOO_QUIET + timedelta(seconds=1))
        err = self._reconcile(monkeypatch, capsys, run=run)
        line = next(x for x in err.splitlines() if "quiet" in x)
        assert line.startswith(WARN), f"a silence past the dashboard's own threshold was not flagged: {line!r}"
