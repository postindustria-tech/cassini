"""cassini-zoq2 (with cassini-n2kh, cassini-l9mi, cassini-gens, and the
reconcile()/status()/fetch()-prose half of cassini-sk6l folded in per
dispatch): `reconcile()` computed a rich diagnosis -- provisioning failure
vs. test failure, the exact cause, whatever arrival detail was available --
but only ever handed it to `note()`, a colored line to stderr for a human's
eyeballs. Nothing structured came back, so:

- n2kh: a provisioning failure and a genuine test failure both surfaced as
  bare `exit=1`, unparseable by anything reading the exit code alone.
- l9mi: the one thing that WAS somewhat structured (the `state` line) fused
  the exit code into the same string with inconsistent casing.
- gens: two main.py sites read `RunState.orphaned` under its pre-kloa,
  narrower meaning (only ever "work running with no supervisor"), silently
  bypassing kloa's widened meaning (also true for a FAILED run whose
  containers are exited but still present).
- sk6l (prose half only -- the supervisor.py/lifecycle.py stdout/stderr
  persistence half is a separate ticket): whatever diagnostic detail
  reconcile() already computes (the cause, the reports-arrival detail) never
  reached anything beyond one prose line.

This file pins the fix: `reconcile()` now builds and returns ONE
`ReconcileReport` -- state and exit_code as separate typed fields, an
`outcome` enum distinguishing provisioning failure from a real test result,
and `cause`/`reports` fields carrying the same diagnostic detail the prose
lines already say. The existing note() lines are unchanged renderings of
these same values, so this suite drives the SAME real reconcile() code path
`test_reconcile_manifest_identity.py`/`test_result_attribution_end_to_end.py`
already do, never a stub of reconcile() itself.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from typer.testing import CliRunner

from cassini import labels, main, manifest, model
from cassini.labels import NS
from tests import capabilities
from tests.test_model import daemon_at, inspect_payload


def _finished_run(*, run_id: str, wid: str, exit_code: int = 0) -> model.RunState:
    """A supervisor that has already exited -- is_running is False purely
    from its own container state, no docker call involved. Copied shape from
    the sibling reconcile test files."""
    obs = model.Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-08-21T10:00:00.000000000Z",
                "ExitCode": exit_code,
                "FinishedAt": "2026-08-21T10:05:00.000000000Z",
            },
            "Config": {
                "Labels": {
                    f"{NS}.owner": "cassini",
                    f"{NS}.role": "supervisor",
                    f"{NS}.wid": wid,
                    f"{NS}.run-id": run_id,
                }
            },
        }
    )
    return model.RunState(observed_at=daemon_at("2026-08-21T10:06:00.000000000Z"), containers=(obs,))


def _dead_orphaned_run(*, wid: str, run_id: str, started: str) -> model.RunState:
    """cassini-kloa's OTHER `orphaned` shape: a supervisor that exited with a
    KNOWN nonzero code, beside its own leftover (also-exited) stack
    containers -- NOT running, but still occupying the box. Copied shape
    from tests/test_model.py's own TestADeadRunIsNotIdle fixtures, the
    kloa acceptance test this reuses rather than re-deriving."""
    sup = model.Observation(
        {
            "State": {"Running": False, "StartedAt": started, "ExitCode": 255},
            "Config": {"Labels": labels.build(role=labels.Role.SUPERVISOR, wid=wid, worktree="w", run_id=run_id)},
        }
    )
    stack = model.Observation(inspect_payload(service="adcp-server", running=False, exit_code=255))
    proxy = model.Observation(inspect_payload(service="proxy", running=False, exit_code=255))
    return model.RunState(observed_at=daemon_at("2026-08-21T10:50:00.000000000Z"), containers=(sup, stack, proxy))


def _running_orphan(*, wid: str, started: str) -> model.RunState:
    """The OLD, narrower `orphaned` meaning kloa's fix preserved: work
    genuinely RUNNING with no live supervisor owning it."""
    work = model.Observation(
        inspect_payload(
            service="tests",
            running=True,
            started=started,
            label_overrides={f"{NS}.wid": wid, f"{NS}.role": "slice"},
        )
    )
    return model.RunState(observed_at=daemon_at("2026-08-21T10:50:00.000000000Z"), containers=(work,))


@pytest.fixture
def local_transport(monkeypatch):
    """The same real-transport substitution the sibling reconcile test files
    use: ssh becomes a local shell, rsync becomes a plain local copy."""
    from cassini import runtime

    def local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)

    monkeypatch.setattr(runtime, "_run_remote", local_run_remote)
    monkeypatch.setattr(runtime, "on_workload_host", lambda: True)


class TestReconcileReturnsOneStructuredRecord:
    """The Core Invariant: reconcile() builds ONE ReconcileReport; state and
    exit_code are SEPARATE typed fields (l9mi), never a fused/mixed-case
    string a caller has to re-parse."""

    def test_a_successful_finished_run_separates_state_from_exit_code(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = tmp_path / "box" / "run"
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        stamp = dest / "test-results" / "innet_210826_1400"
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 42, "passed": 42, "failed": 0}}))
        (stamp / ".suites").write_text("unit")
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-OK",
                wid="sa-zoq2",
                suites=("unit",),
                exit_code=0,
                executed=42,
                results_dirs=("innet_210826_1400",),
            ),
        )

        run = _finished_run(run_id="run-OK", wid="sa-zoq2", exit_code=0)
        report = main.reconcile(capabilities.observer(), "sa-zoq2", str(dest), started=None, run=run)
        capsys.readouterr()

        assert report is not None, "reconcile() must return a structured record, not None"
        assert report.state is main.ReconcileState.FINISHED
        assert report.exit_code == 0
        assert isinstance(report.exit_code, int), "exit_code must be its own typed field, never fused into state"
        assert report.state.value == "finished", "state must be lowercase, consistent with the running case"
        assert report.outcome is main.Outcome.PASSED

    def test_a_live_run_reports_running_state_with_no_exit_code_yet(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        work = model.Observation(
            inspect_payload(service="tests", running=True, label_overrides={f"{NS}.wid": "sa-zoq2"})
        )
        run = model.RunState(observed_at=daemon_at("2026-08-21T10:50:00.000000000Z"), containers=(work,))

        report = main.reconcile(capabilities.observer(), "sa-zoq2", str(tmp_path / "dest"), started=None, run=run)
        capsys.readouterr()

        assert report.state is main.ReconcileState.RUNNING
        assert report.state.value == "running", "must be lowercase, matching the finished case's own casing"
        assert report.exit_code is None, "a live run has no exit code yet -- never fabricated"


class TestOutcomeDistinguishesProvisioningFromATestFailure:
    """cassini-n2kh's own acceptance criterion: seed a provisioning-failure
    run and a genuine test-failure run and confirm the record's outcome
    field distinguishes them -- not just the prose."""

    def test_a_provisioning_failure_reports_the_provisioning_failed_outcome(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = tmp_path / "box" / "run"
        (dest / "test-results").mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        manifest.write(
            str(dest), manifest.Manifest(run_id="run-PROV", wid="sa-n2kh", suites=(), exit_code=1, executed=0)
        )

        run = _finished_run(run_id="run-PROV", wid="sa-n2kh", exit_code=1)
        report = main.reconcile(capabilities.observer(), "sa-n2kh", str(dest), started=None, run=run)
        capsys.readouterr()

        assert report.exit_code == 1
        assert report.outcome is main.Outcome.PROVISIONING_FAILED, (
            f"a provisioning failure (executed=0, no results dirs) did not report a distinct "
            f"outcome from a real test failure: {report!r}"
        )

    def test_a_genuine_test_failure_reports_the_failed_outcome(self, monkeypatch, tmp_path, local_transport, capsys):
        dest = tmp_path / "box" / "run"
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        stamp = dest / "test-results" / "innet_210826_1500"
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 10, "passed": 8, "failed": 2}}))
        (stamp / ".suites").write_text("unit")
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-FAIL",
                wid="sa-n2kh",
                suites=("unit",),
                exit_code=1,
                executed=10,
                results_dirs=("innet_210826_1500",),
            ),
        )

        run = _finished_run(run_id="run-FAIL", wid="sa-n2kh", exit_code=1)
        report = main.reconcile(capabilities.observer(), "sa-n2kh", str(dest), started=None, run=run)
        capsys.readouterr()

        assert report.exit_code == 1
        assert report.outcome is main.Outcome.FAILED, (
            f"a genuine test failure (2 real failures matching exit=1) must not report the same "
            f"outcome as a provisioning failure: {report!r}"
        )


class TestExitCodeForReportDistinguishesProvisioningFailure:
    """n2kh's own reporter-suggested fix: a distinct exit code for a
    provisioning failure, so a caller keying on the process exit code ALONE
    (CI, a wrapper script, an agent) need not parse --json to tell the two
    apart. Reuses this project's existing "not a real test verdict"
    convention (exit=2, already used by test()'s own Unobserved branch and
    run()'s own "could not tell if live" branch) rather than inventing a new
    number."""

    def test_provisioning_failed_remaps_to_exit_2(self):
        report = main.ReconcileReport(
            wid="sa-n2kh",
            run_id="run-PROV",
            state=main.ReconcileState.FINISHED,
            exit_code=1,
            outcome=main.Outcome.PROVISIONING_FAILED,
            cause="provisioning failed",
            reports=None,
        )
        assert main.exit_code_for_report(report, rc=1) == 2

    def test_a_real_test_failures_own_exit_code_is_never_remapped(self):
        report = main.ReconcileReport(
            wid="sa-n2kh",
            run_id="run-FAIL",
            state=main.ReconcileState.FINISHED,
            exit_code=1,
            outcome=main.Outcome.FAILED,
            cause=None,
            reports=None,
        )
        assert main.exit_code_for_report(report, rc=1) == 1, "a genuine test failure's own exit code must survive"

    def test_a_passed_runs_exit_code_is_never_remapped(self):
        report = main.ReconcileReport(
            wid="sa-n2kh",
            run_id="run-OK",
            state=main.ReconcileState.FINISHED,
            exit_code=0,
            outcome=main.Outcome.PASSED,
            cause=None,
            reports=None,
        )
        assert main.exit_code_for_report(report, rc=0) == 0


class TestReportsFieldSurfacesDiagnosticDetail:
    """sk6l's prose half, folded in: whatever diagnostic detail reconcile()
    already computes about arrival/cause must reach a typed field too, not
    only a discarded stderr line."""

    def test_a_provisioning_errors_own_recorded_cause_reaches_the_record(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = tmp_path / "box" / "run"
        (dest / "test-results").mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-X",
                wid="sa-sk6l",
                suites=(),
                exit_code=1,
                provisioning_error="CalledProcessError: pg_isready: could not connect to server",
            ),
        )
        run = _finished_run(run_id="run-X", wid="sa-sk6l", exit_code=1)
        report = main.reconcile(capabilities.observer(), "sa-sk6l", str(dest), started=None, run=run)
        capsys.readouterr()

        assert report.cause is not None and "pg_isready" in report.cause, (
            f"the manifest's own recorded cause did not reach the structured record: {report!r}"
        )

    def test_nothing_pulled_is_named_in_the_reports_field(self, monkeypatch, tmp_path, local_transport, capsys):
        dest = tmp_path / "box" / "run"  # deliberately never created -- nothing to pull
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        dest.mkdir(parents=True)
        manifest.write(str(dest), manifest.Manifest(run_id="run-X", wid="sa-sk6l", suites=("unit",), exit_code=1))

        run = _finished_run(run_id="run-X", wid="sa-sk6l", exit_code=1)
        report = main.reconcile(capabilities.observer(), "sa-sk6l", str(dest), started=None, run=run)
        capsys.readouterr()

        assert report.reports is not None, (
            f"no structured diagnostic detail was carried for a run whose reports never arrived: {report!r}"
        )


class TestLatestOfHonorsKloasWidenedOrphanedMeaning:
    """cassini-gens: `latest_of()`'s live-tier filter used to read bare
    `r.orphaned`, which was safe ONLY under orphaned's pre-kloa meaning
    (orphaned implied running). Post-kloa, orphaned is also true for a DEAD
    run with leftover containers -- which must NOT win the live tier over a
    genuinely more recent finished run of the same wid."""

    def test_a_dead_run_with_leftover_containers_does_not_win_the_live_tier(self):
        # `_finished_run`'s supervisor is hardcoded to start at 10:00 -- the
        # dead run must start EARLIER, so a fix that merely falls through to
        # the `mine` (clock-ordered) fallback still has to prefer the newer,
        # finished run rather than winning by accident on start time alone.
        dead = _dead_orphaned_run(wid="sa-gens", run_id="dead-1", started="2026-08-21T09:00:00.000000000Z")
        finished = _finished_run(run_id="fin-2", wid="sa-gens", exit_code=0)
        assert dead.orphaned is True and dead.is_running is False, "sanity: the fixture is the kloa E2 shape"

        runs = {"sa-gens:dead-1": dead, "sa-gens:fin-2": finished}
        result = main.latest_of(runs, "sa-gens")

        assert result is not None and result.run_id == "fin-2", (
            f"a dead run with leftover containers was preferred over a genuinely more recent "
            f"finished run of the same wid -- exactly cassini-gens's own reported regression: "
            f"got run_id={result.run_id if result else None!r}"
        )

    def test_genuinely_running_orphaned_work_still_wins_the_live_tier(self):
        """Non-regression: the OLD orphaned meaning (work actually running
        with no supervisor) must still be preferred -- this is the scenario
        latest_of's own live-tier filter was built for."""
        running = _running_orphan(wid="sa-gens", started="2026-08-21T11:00:00.000000000Z")
        assert running.orphaned is True and running.is_running is True, "sanity: genuinely live orphaned work"
        finished = _finished_run(run_id="fin-old", wid="sa-gens", exit_code=0)

        runs = {"sa-gens:orphan": running, "sa-gens:fin-old": finished}
        result = main.latest_of(runs, "sa-gens")

        assert result is running, "genuinely running orphaned work must still be reported over a finished run"


class TestNotePollHealthHonorsKloasWidenedOrphanedMeaning:
    """The second gens call site: `_note_poll_health()` (reached from
    reconcile(), both live and finished paths) used the same bare
    `r.orphaned` read to print 'work is running with no supervisor owning
    it' -- false for a dead run whose containers are merely leftover."""

    def test_a_dead_orphaned_run_does_not_claim_work_is_running(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        run = _finished_run(run_id="fin-1", wid="sa-gens2", exit_code=0)
        dead = _dead_orphaned_run(wid="sa-gens2", run_id="dead-2", started="2026-08-21T09:00:00.000000000Z")
        polled = model.PollStatus(
            reachable=model.Reading.YES,
            poll_complete=model.Reading.YES,
            container_census=2,
            observed_at=daemon_at("2026-08-21T10:00:00.000000000Z"),
            runs={"sa-gens2:fin-1": run, "sa-gens2:dead-2": dead},
        )

        main.reconcile(
            capabilities.observer(), "sa-gens2", str(tmp_path / "dest"), started=None, run=run, polled=polled
        )
        err = capsys.readouterr().err

        assert "work is running with no supervisor owning it" not in err, (
            f"a dead run's leftover containers were reported as 'work is running', which they are "
            f"not (cassini-gens):\n{err}"
        )

    def test_genuinely_running_orphaned_work_still_warns(self, monkeypatch, tmp_path, capsys):
        """Non-regression: the warning must still fire for the shape it
        exists to report."""
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        run = _finished_run(run_id="fin-1", wid="sa-gens3", exit_code=0)
        running_orphan = _running_orphan(wid="sa-gens3", started="2026-08-21T09:30:00.000000000Z")
        polled = model.PollStatus(
            reachable=model.Reading.YES,
            poll_complete=model.Reading.YES,
            container_census=2,
            observed_at=daemon_at("2026-08-21T10:00:00.000000000Z"),
            runs={"sa-gens3:fin-1": run, "sa-gens3:orphan": running_orphan},
        )

        main.reconcile(
            capabilities.observer(), "sa-gens3", str(tmp_path / "dest"), started=None, run=run, polled=polled
        )
        err = capsys.readouterr().err

        assert "work is running with no supervisor owning it" in err, (
            f"genuinely running orphaned work must still be warned about:\n{err}"
        )


class TestJsonFlagExposesTheStructuredRecord:
    """cassini-zoq2 item 3: `--json` on status/fetch, following
    top.as_json()'s own established precedent -- additive, printed to
    stdout, prose unchanged on stderr."""

    def test_status_json_never_fuses_state_and_exit_code(self, monkeypatch, tmp_path, local_transport):
        from cassini import runtime

        dest = tmp_path / "box" / "run"
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        monkeypatch.setattr(runtime, "host", lambda: "test-host")
        monkeypatch.setattr(main, "worktree_id", lambda root: "sa-json")
        monkeypatch.setattr(main, "resolve_wid", lambda id_: "sa-json")
        run = _finished_run(run_id="run-JSON", wid="sa-json", exit_code=0)
        monkeypatch.setattr(main, "resolve_target", lambda observer, id_, wid: main.Target(run, str(dest), None, None))
        monkeypatch.setattr(main, "requested_run_id", lambda id_: None)
        monkeypatch.setattr(main, "_note_other_runs", lambda *a, **k: None)

        stamp = dest / "test-results" / "innet_210826_1600"
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 5, "passed": 5, "failed": 0}}))
        (stamp / ".suites").write_text("unit")
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-JSON",
                wid="sa-json",
                suites=("unit",),
                exit_code=0,
                executed=5,
                results_dirs=("innet_210826_1600",),
            ),
        )

        result = CliRunner().invoke(main.app, ["status", "sa-json", "--json"])
        assert result.exit_code == 0, result.output

        json_lines = [line for line in result.output.splitlines() if line.startswith("{")]
        assert json_lines, f"no JSON line was printed on --json:\n{result.output}"
        payload = json.loads(json_lines[-1])

        assert payload["state"] == "finished"
        assert payload["exit_code"] == 0
        assert isinstance(payload["exit_code"], int), "exit_code must be a separate field, never fused into state"
        assert payload["outcome"] == "passed"
