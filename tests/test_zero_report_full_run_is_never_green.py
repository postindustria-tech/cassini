"""cassini-armt: a full run that produced NO suite reports at all could exit 0.

Observed on a salesagent worktree, run id
sa-0c74d963, reproduced on three separate launches: `cassini run` (full, all six
suites) "finished" in under 90 seconds having graded nothing, and the caller got
`exit=0` on one launch and `exit=1` on another -- neither reflecting any suite
outcome. A caller that only checks the exit code reads that as a passing full
suite. That is the false green this file exists to close.

WHY THE EXISTING GATES DO NOT CATCH IT -- the structural hole:

  * supervisor.run()'s slice-trustworthiness gate ("a run that exercised nothing
    is not a pass") is gated on `slice_suite`, so a FULL run is excluded from it
    entirely. That exclusion is right for the check it guards -- a full run never
    writes a slice junit report, so applying THAT check would redden every full
    run -- but it left full runs with no equivalent gate of their own.
  * cassini-q1tg's `provisioning_error` path forces a nonzero exit and names a
    cause, but only for an EXCEPTION raised inside run(). A `command` that dies
    on its own -- exits 0 or 1 in its first seconds, before it ever writes a
    test-results directory -- raises nothing, so nothing records anything.
  * main.reconcile()'s own PROVISIONING_FAILED branch fires on `executed == 0`,
    which is UNREACHABLE for this shape: results.executed_total() maps an empty
    results_dirs to None by design (tri-state honesty), so the run lands in the
    `executed is None` -> Outcome.UNKNOWN branch instead, and
    exit_code_for_report() remaps only PROVISIONING_FAILED. The honest None
    starves the false-green gate.

The invariant all of this protects, stated once: A FULL RUN THAT PRODUCED NO
TEST-RESULTS DIRECTORY OF ITS OWN GRADED NOTHING, AND A RUN THAT GRADED NOTHING
IS NEVER A PASS -- not in the manifest `cassini status` reads, and not in the
exit code `cassini run` raises.

The second ask of the ticket is evidence: the run's own record must carry WHY,
because nothing else survives. Verified on the box for the reported run ids --
no supervisor log, no container (the reaper/next launch removes it), and
manifest.json is one per-worktree file the next launch overwrites. "Check the
supervisor log" is advice that dies with the container, so the cause has to be
IN the record, which is what `failure_excerpt` is for.
"""

from __future__ import annotations

import subprocess

from cassini import main, manifest, model, results, runtime, supervisor
from cassini.labels import NS
from tests import capabilities
from tests.test_model import daemon_at


def _finished_run(*, run_id: str, wid: str) -> model.RunState:
    """A supervisor that has already exited -- is_running False from its own
    container state, no docker call involved. Same helper shape as
    tests/test_provisioning_failure_is_reported.py's."""
    obs = model.Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-09-01T10:00:00.000000000Z",
                "ExitCode": 1,
                "FinishedAt": "2026-09-01T10:01:00.000000000Z",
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
    return model.RunState(observed_at=daemon_at("2026-09-01T10:02:00.000000000Z"), containers=(obs,))


def _local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
    """Runs reconcile()'s own manifest read for real against a local path,
    without reaching any network."""
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)


class TestAFullRunThatGradedNothingIsNotAPass:
    """The WRITE half: supervisor.run() must not record a zero-report full run
    as a success. This is the manifest `cassini status` reports from, so a
    manifest holding the original 0 restores the false green one layer down --
    the same reasoning the slice gate's own comment already gives for running
    BEFORE manifest.write()."""

    def test_a_full_run_that_produced_no_results_directory_does_not_exit_0(self, tmp_path):
        """The exact reported shape: the launched command exits 0 in its first
        seconds without ever creating a test-results directory. Nothing was
        graded, so 0 is not a verdict anyone may act on."""
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="run-ARMT1",
            wid="sa-armt",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit", "integration"),
            command=["true"],
        )

        assert code != 0, "a full run that produced no test-results directory reported success"
        recorded = supervisor.manifest.read_unchecked(str(tmp_path))
        assert recorded.results_dirs == (), "precondition: this run named no results directory of its own"
        assert recorded.exit_code != 0, (
            f"the manifest `cassini status` reads still records the uncorrected 0: {recorded!r}"
        )

    def test_the_runs_own_output_is_carried_in_its_own_record(self, tmp_path):
        """Ask 1 of the ticket. The container's log is gone by the time anyone
        looks and the shared manifest.json is overwritten by the next launch,
        so the underlying error must live IN the run's own record or nowhere."""
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="run-ARMT2",
            wid="sa-armt",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "echo 'compose up failed: no such image sa-tests:latest' >&2; exit 1"],
        )

        recorded = supervisor.manifest.read_unchecked(str(tmp_path))
        assert recorded.failure_excerpt, (
            f"the run failed and produced nothing, but its record names no evidence at all: {recorded!r}"
        )
        assert "no such image" in recorded.failure_excerpt, (
            f"the command's own error text did not reach the record: {recorded.failure_excerpt!r}"
        )

    def test_a_full_run_that_wrote_its_own_results_directory_is_left_alone(self, tmp_path):
        """Non-vacuity, and the false-red this gate must not become: a full run
        that DID produce a directory of its own keeps its own exit code, whatever
        can or cannot be read out of that directory afterwards."""
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="run-ARMT3",
            wid="sa-armt",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "mkdir -p test-results/net_010926_1023"],
        )

        assert code == 0, "a full run that produced its own results directory was reddened by the zero-report gate"
        recorded = supervisor.manifest.read_unchecked(str(tmp_path))
        assert recorded.results_dirs == ("net_010926_1023",)
        assert recorded.exit_code == 0
        assert recorded.failure_excerpt is None, "a passing run has no failure to excerpt"

    def test_a_slice_is_not_judged_by_the_full_runs_rule(self, tmp_path, monkeypatch):
        """A slice legitimately never writes a stamp directory at all, so the
        full-run gate must stay off it -- that is precisely the false-red the
        existing slice gate's own comment warns about, and reproducing it here
        would be the same defect with the sign flipped."""
        monkeypatch.setattr(
            supervisor.slices,
            "run_slice_supervised",
            # cassini-s9p9: a SliceExit, not a bare int -- see lifecycle.SliceExit.
            lambda *_caps, **kw: supervisor.lifecycle.SliceExit(returncode=0, oom_killed=None),
        )
        report = tmp_path / supervisor.lifecycle.slice_report_name("run-ARMT4")
        report.write_text('<testsuite tests="4" failures="0" errors="0" skipped="0"></testsuite>')

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="run-ARMT4",
            wid="sa-armt",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["true"],
            slice_suite="unit",
        )

        assert code == 0, "a passing slice was reddened by a gate meant for full runs"
        assert supervisor.manifest.read_unchecked(str(tmp_path)).exit_code == 0


class TestTheClientNeverPassesAZeroReportRunThrough:
    """The READ half, and the backstop. Even for a manifest written by a
    supervisor that predates the gate above, `cassini run` must not hand a
    caller exit 0 for a run whose reports it could not attribute at all."""

    def _unknown_report(self, exit_code: int) -> main.ReconcileReport:
        """Exactly what reconcile()'s `not totals` + `executed is None` branch
        builds: finished, nothing attributable, no verdict either way.
        Outcome.UNKNOWN is set in that branch and nowhere else -- every other
        UNKNOWN path in reconcile() returns `outcome=None`."""
        return main.ReconcileReport(
            wid="sa-armt",
            run_id="run-ARMT5",
            state=main.ReconcileState.FINISHED,
            exit_code=exit_code,
            outcome=main.Outcome.UNKNOWN,
            cause="could not determine — no suite reports were pulled",
            reports=None,
        )

    def test_a_run_that_graded_nothing_never_exits_0(self):
        """The reported symptom in one line: exit=0 out of a run that produced
        no reports. 2 is this project's own existing "not a real test verdict"
        code, the same one PROVISIONING_FAILED already remaps to."""
        assert main.exit_code_for_report(self._unknown_report(exit_code=0), rc=0) == 2

    def test_a_nonzero_code_from_an_unattributable_run_survives(self):
        """Non-vacuity in the other direction: this narrows the one case that
        lied. A caller already being told "nonzero" is not being lied to, and
        its own code carries information this must not overwrite."""
        assert main.exit_code_for_report(self._unknown_report(exit_code=1), rc=1) == 1

    def test_a_passing_attributed_run_still_exits_0(self):
        """Non-vacuity: a real green run is still green."""
        report = main.ReconcileReport(
            wid="sa-armt",
            run_id="run-ARMT6",
            state=main.ReconcileState.FINISHED,
            exit_code=0,
            outcome=main.Outcome.PASSED,
            cause=None,
            reports=None,
        )
        assert main.exit_code_for_report(report, rc=0) == 0

    def test_reconcile_prints_the_recorded_evidence_instead_of_only_check_the_log(self, monkeypatch, tmp_path, capsys):
        """The two asks meeting: once the record carries the cause, the client
        must SAY it. "Check the supervisor log" is advice that dies with the
        container -- verified on the box, no log survived for the reported run
        ids at all."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: remote.endswith(manifest.MANIFEST_NAME))

        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-ARMT7",
                wid="sa-armt",
                suites=("unit",),
                exit_code=1,
                failure_excerpt="run_all_tests.sh: line 186: docker: command not found",
            ),
        )

        main.reconcile(
            capabilities.observer(),
            "sa-armt",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-ARMT7", wid="sa-armt"),
        )
        err = capsys.readouterr().err

        assert "docker: command not found" in err, f"the run's own recorded evidence never reached the caller:\n{err}"
