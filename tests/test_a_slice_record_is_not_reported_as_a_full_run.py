"""cassini-ihks: a `cassini test` SLICE's own record read as a full run's
provisioning failure, and `cassini status`'s process exit code said nothing
either way.

WHAT WAS ACTUALLY OBSERVED (salesagent worktree sa-0c74d963, 2026-09-02).
`cassini status` reported, for run d4e2af35:

    state  : finished, exit=0
    reports: the run's own record arrived but it produced no suite reports.

and the filed bug read that as "a full run provisioned nothing and still
exited 0". It was not. d4e2af35 was a `cassini test` slice, and the shape it
produced -- `exit_code=0`, `executed=6`, `results_dirs=()`, `log_path=None` --
is exactly, correctly, what a slice writes: a slice grades through its own
junit report (lifecycle.slice_report_name) and never creates a test-results
directory at all, so having none is not evidence of anything having gone
wrong. The real full run of that invocation was a DIFFERENT record on a
DIFFERENT box, and it exited 1 with real test failures.

So the defect is NOT "make a zero-report record exit non-zero" -- cassini-armt
already did that for full runs, and doing it for slices would redden every
green slice. The defect is that NOTHING IN THE RECORD SAYS WHICH KIND OF RUN
IT IS, so reconcile() has no way to tell the two apart and renders both
through the full-run provisioning-failure lens.

THREE GAPS THIS FILE PINS, each a separate class below:

  1. `manifest.Manifest` records no kind. supervisor.run() knows -- it branches
     on `slice_suite` -- and throws that fact away at write time.
  2. reconcile()'s own `not totals` disambiguation has no slice branch, and its
     `executed > 0, totals empty` branch is the ONE outcome branch in the whole
     function that prints no `cause` line at all: the caller sees `state  :
     finished, exit=0` and a `reports:` complaint with nothing explaining it.
  3. `cassini status`/`cassini fetch` never feed reconcile()'s diagnosis into
     their OWN process exit code. cassini-n2kh's exit_code_for_report() remap
     reaches exactly one call site -- non-detached `cassini run` -- while
     DETACHED is the default and `status` is what a detached caller polls with.
     Every outcome, including a full run that graded nothing, exits 0 there.

The invariant, stated once: A RECORD MUST BE READ THROUGH THE LENS OF THE KIND
OF RUN THAT WROTE IT, AND A COMMAND THAT DIAGNOSES AN OUTCOME MUST PUT THAT
DIAGNOSIS IN THE ONE SIGNAL ITS CALLER READS.
"""

from __future__ import annotations

import subprocess

import pytest
from typer.testing import CliRunner

from cassini import labels, lifecycle, main, manifest, model, results, runtime, supervisor
from cassini.labels import NS
from tests import capabilities
from tests.test_model import daemon_at


def _finished_run(*, run_id: str, wid: str) -> model.RunState:
    """A supervisor that has already exited -- same helper shape as
    tests/test_zero_report_full_run_is_never_green.py's."""
    obs = model.Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-09-02T12:00:00.000000000Z",
                "ExitCode": 0,
                "FinishedAt": "2026-09-02T12:05:00.000000000Z",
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
    return model.RunState(observed_at=daemon_at("2026-09-02T12:06:00.000000000Z"), containers=(obs,))


def _local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
    """reconcile()'s own remote manifest read, run for real against a local
    path with no network -- same substitution the armt suite makes."""
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)


@pytest.fixture
def reconcile_against_a_local_box(monkeypatch, tmp_path):
    """Everything reconcile() needs to read a real manifest off a real path:
    the ssh hop becomes a local shell, and the results pull reports that the
    manifest arrived and no suite reports did -- the exact `reports:` line the
    incident showed."""
    dest = tmp_path / "box" / "run"
    dest.mkdir(parents=True)
    root = tmp_path / "worktree"
    root.mkdir()
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
    monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
    monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: remote.endswith(manifest.MANIFEST_NAME))
    return dest


class TestTheRecordStatesWhichKindOfRunWroteIt:
    """Gap 1. supervisor.run() already branches on `slice_suite`; the manifest
    is where that fact has to survive, because the manifest is the only durable
    artefact any reader has once the container is reaped."""

    def test_a_slice_records_itself_as_a_slice(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            supervisor.slices,
            "run_slice_supervised",
            # cassini-s9p9: the real function returns a SliceExit now, so the stub
            # must too -- a bare 0 here would make the supervisor read `.returncode`
            # off an int and fail for a reason that has nothing to do with the
            # property under test.
            lambda *_caps, **kw: lifecycle.SliceExit(returncode=0, oom_killed=None),
        )
        (tmp_path / supervisor.lifecycle.slice_report_name("run-IHKS1")).write_text(
            '<testsuite tests="6" failures="0" errors="0" skipped="0"></testsuite>'
        )

        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="run-IHKS1",
            wid="sa-ihks",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("integration",),
            command=["true"],
            slice_suite="integration",
        )

        recorded = manifest.read_unchecked(str(tmp_path))
        assert recorded.kind == labels.Kind.TEST.value, (
            f"a slice's own record does not say it is a slice, so no reader can tell it apart from a "
            f"full run that provisioned nothing: {recorded!r}"
        )

    def test_a_full_run_records_itself_as_a_full_run(self, tmp_path):
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="run-IHKS2",
            wid="sa-ihks",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "mkdir -p test-results/innet_020926_1207"],
        )

        recorded = manifest.read_unchecked(str(tmp_path))
        assert recorded.kind == labels.Kind.RUN.value, (
            f"a full run's own record does not say it is a full run: {recorded!r}"
        )

    def test_a_record_written_before_this_field_existed_claims_nothing(self):
        """The tri-state, and the half that is easy to get wrong. An old
        manifest carries no kind at all, and defaulting it to "run" would state
        something the record never claimed -- which is this bug, re-created by
        the fix for it. Absent must read as "the record does not say"."""
        got = manifest.from_dict({"run_id": "run-OLD", "wid": "sa-ihks", "suites": [], "exit_code": 0})

        assert got is not None, "an old manifest must still load; every field here is additive"
        assert got.kind is None, (
            f"a manifest that never stated its kind was given one anyway: {got.kind!r}. "
            "A fabricated 'run' is exactly the misreading this field exists to stop."
        )


class TestASliceIsReportedAsASliceNotAsAProvisioningFailure:
    """Gap 2. The incident's own manifest shape, read back through reconcile()."""

    def _slice_record(self, dest) -> None:
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-IHKS3",
                wid="sa-ihks",
                suites=("integration",),
                exit_code=0,
                executed=6,
                results_dirs=(),
                kind=labels.Kind.TEST.value,
            ),
        )

    def test_reconcile_says_the_record_is_a_slice(self, reconcile_against_a_local_box, capsys):
        """The one sentence the caller needed and never got. Without it the
        reader is left with `finished, exit=0` plus a `reports:` complaint and
        no way to know the complaint is expected for this kind of record."""
        self._slice_record(reconcile_against_a_local_box)

        main.reconcile(
            capabilities.observer(),
            "sa-ihks",
            str(reconcile_against_a_local_box),
            started=None,
            run=_finished_run(run_id="run-IHKS3", wid="sa-ihks"),
        )
        err = capsys.readouterr().err.lower()

        assert "slice" in err, f"a test slice's record was reported without ever saying it is a slice:\n{err}"
        assert "integration" in err, f"the slice's own suite was never named:\n{err}"

    def test_the_reports_line_stops_complaining_about_an_expected_absence(self, reconcile_against_a_local_box, capsys):
        """The OTHER of the two lines the bug report quoted. "the run's own
        record arrived but it produced no suite reports" is a complaint, and
        for a slice it is a complaint about the slice working correctly -- a
        slice has no test-results directory for a pull to have found. Pinned
        separately from the `cause` line: a mutation of either alone must be
        caught, and the cause line saying "slice" was masking this one."""
        self._slice_record(reconcile_against_a_local_box)

        main.reconcile(
            capabilities.observer(),
            "sa-ihks",
            str(reconcile_against_a_local_box),
            started=None,
            run=_finished_run(run_id="run-IHKS3", wid="sa-ihks"),
        )
        reports_lines = [ln for ln in capsys.readouterr().err.splitlines() if "reports:" in ln]

        assert reports_lines, "reconcile said nothing at all about reports"
        assert not any("produced no suite reports" in ln for ln in reports_lines), (
            f"a slice was told off for not writing suite reports it never writes: {reports_lines!r}"
        )
        assert any("none expected" in ln for ln in reports_lines), (
            f"the reports line does not say the absence is expected for this kind of record: {reports_lines!r}"
        )

    def test_a_green_slice_is_not_diagnosed_as_a_failure(self, reconcile_against_a_local_box):
        """A slice's exit code IS a verdict: supervisor.run()'s own slice gate
        already refused to leave it 0 unless the junit report showed real
        executed tests. Rendering it as UNKNOWN/PROVISIONING_FAILED discards a
        check that already ran."""
        self._slice_record(reconcile_against_a_local_box)

        report = main.reconcile(
            capabilities.observer(),
            "sa-ihks",
            str(reconcile_against_a_local_box),
            started=None,
            run=_finished_run(run_id="run-IHKS3", wid="sa-ihks"),
        )

        assert report.outcome is main.Outcome.PASSED, (
            f"a green slice was graded {report.outcome} -- the full-run lens applied to a record that "
            f"is not a full run: {report!r}"
        )

    def test_a_failing_slice_is_still_a_failure(self, reconcile_against_a_local_box):
        """Non-vacuity in the other direction: the slice lens must not turn
        every slice green."""
        manifest.write(
            str(reconcile_against_a_local_box),
            manifest.Manifest(
                run_id="run-IHKS4",
                wid="sa-ihks",
                suites=("integration",),
                exit_code=1,
                executed=6,
                results_dirs=(),
                kind=labels.Kind.TEST.value,
            ),
        )

        report = main.reconcile(
            capabilities.observer(),
            "sa-ihks",
            str(reconcile_against_a_local_box),
            started=None,
            run=_finished_run(run_id="run-IHKS4", wid="sa-ihks"),
        )

        assert report.outcome is main.Outcome.FAILED, f"a failing slice was not reported as failed: {report!r}"

    def test_a_full_run_that_produced_nothing_keeps_the_full_run_lens(self, reconcile_against_a_local_box, capsys):
        """cassini-armt's own territory, pinned here so the slice branch cannot
        quietly swallow it. A FULL run with no results directory graded nothing
        and must still read as a provisioning failure."""
        manifest.write(
            str(reconcile_against_a_local_box),
            manifest.Manifest(
                run_id="run-IHKS5",
                wid="sa-ihks",
                suites=("unit", "integration"),
                exit_code=1,
                executed=0,
                results_dirs=(),
                kind=labels.Kind.RUN.value,
            ),
        )

        report = main.reconcile(
            capabilities.observer(),
            "sa-ihks",
            str(reconcile_against_a_local_box),
            started=None,
            run=_finished_run(run_id="run-IHKS5", wid="sa-ihks"),
        )
        err = capsys.readouterr().err.lower()

        assert report.outcome is main.Outcome.PROVISIONING_FAILED, (
            f"a full run that graded nothing stopped reading as a provisioning failure: {report!r}"
        )
        assert "slice" not in err, f"a full run was described as a slice:\n{err}"


class TestASliceThatProducedNoReportSaysSoInsteadOfClaimingAVerdict:
    """cassini-s9p9. The branch above, read back for the case it never had.

    WHAT WAS ACTUALLY OBSERVED (salesagent worktree a3-9421-on-1721, box
    example-b, 2026-09-27, four times across two agents). `cassini test bdd`
    (~8554 items) was SIGKILLed at ~91% with zero failures in what it had run.
    No junit report existed -- a killed pytest cannot have written one, because
    `--junitxml` is written once, in its sessionfinish hook. `cassini status`
    said:

        state  : finished, exit=137
        cause  : ... exit=137 is this slice's own verdict, already checked
                 against its report by the supervisor.

    That sentence is not merely unhelpful, it is FALSE: there was no report to
    check against. The claim is what makes it worse than silence -- a caller
    reading it cannot tell a slice that ran clean and finished from a slice that
    was killed with nothing gradable, which is the false-green shape this
    package exists to prevent.

    The evidence the branch needed was already in scope and read past:
    `executed` is supervisor._executed_count()'s own answer, and it is None
    exactly when the supervisor could not read this run's own junit report on
    the box. So the discriminator is `executed is not None`, the same signal the
    sibling full-run branches below already turn on.
    """

    def _slice_record(self, dest, *, exit_code: int, executed, oom_killed=None, run_id: str = "run-S9P9") -> None:
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id=run_id,
                wid="sa-ihks",
                suites=("bdd",),
                exit_code=exit_code,
                executed=executed,
                results_dirs=(),
                kind=labels.Kind.TEST.value,
                oom_killed=oom_killed,
            ),
        )

    def _reconcile(self, dest, capsys, **kw):
        run_id = kw.pop("run_id", "run-S9P9")
        self._slice_record(dest, run_id=run_id, **kw)
        report = main.reconcile(
            capabilities.observer(),
            "sa-ihks",
            str(dest),
            started=None,
            run=_finished_run(run_id=run_id, wid="sa-ihks"),
        )
        return report, capsys.readouterr().err

    def test_a_slice_with_no_report_never_claims_its_report_was_checked(self, reconcile_against_a_local_box, capsys):
        """The false claim, pinned by its own words. This is the whole bug: the
        one sentence the caller read said a check had happened against evidence
        that does not exist."""
        _report, err = self._reconcile(reconcile_against_a_local_box, capsys, exit_code=137, executed=None)

        assert "already checked" not in err, (
            f"a slice that produced no junit report was still described as having had its exit code "
            f"checked against one:\n{err}"
        )
        assert "no junit report" in err.lower(), (
            f"the absence that explains everything else -- no report, therefore nothing graded -- was "
            f"never stated:\n{err}"
        )
        assert "137" in err, f"the exit code the caller has to interpret was not carried into the cause:\n{err}"

    def test_a_slice_with_no_report_is_graded_neither_passed_nor_failed(self, reconcile_against_a_local_box, capsys):
        """Nothing was graded, so neither test verdict is available to give.
        INDETERMINATE for the reason its own docstring gives: the exit code
        cannot be believed as a test result, and a kill signal is the named
        example. Not INCOMPLETE, whose whole contrast with INDETERMINATE is that
        its exit code and its suite numbers AGREE and are merely narrower than
        the question asked -- a SIGKILL agrees with nothing."""
        report, _err = self._reconcile(reconcile_against_a_local_box, capsys, exit_code=137, executed=None)

        assert report.outcome is main.Outcome.INDETERMINATE, (
            f"a slice that graded nothing was given a test verdict anyway: {report.outcome}. "
            f"PASSED is the false green; FAILED claims a test failed when none was even graded."
        )

    def test_a_killed_slice_names_the_signal(self, reconcile_against_a_local_box, capsys):
        """cassini-78ep's own machinery, wired into the path that needed it.
        `signal_death()` was already computed above this branch and thrown away
        here -- so a slice killed by SIGKILL handed its caller a bare `exit=137`
        to decode, which is the very reading cassini-78ep exists to spare a
        full run."""
        _report, err = self._reconcile(reconcile_against_a_local_box, capsys, exit_code=137, executed=None)

        assert "SIGKILL" in err, f"a slice killed by signal 9 never said so:\n{err}"
        assert "128+9" in err, f"the arithmetic the reader actually needed is still theirs to do:\n{err}"

    def test_an_ordinary_nonzero_slice_with_no_report_is_not_called_a_kill(self, reconcile_against_a_local_box, capsys):
        """Non-vacuity: exit=1 is what a slice whose pytest refused to start
        exits with, and naming a signal there would be a fabrication."""
        _report, err = self._reconcile(reconcile_against_a_local_box, capsys, exit_code=1, executed=None)

        assert "no junit report" in err.lower(), err
        assert "SIGKILL" not in err, f"an ordinary exit code was reported as a signal death:\n{err}"

    def test_a_slice_that_did_produce_a_report_reads_exactly_as_before(self, reconcile_against_a_local_box, capsys):
        """The correct path, protected. A slice whose report the supervisor DID
        read has genuinely had its exit code checked against it -- that is
        cassini-ihks's whole finding, and this change must not touch it."""
        report, err = self._reconcile(reconcile_against_a_local_box, capsys, exit_code=0, executed=6)

        assert "already checked against its report" in err, (
            f"the checked-verdict sentence disappeared from the case it is TRUE for:\n{err}"
        )
        assert "no junit report" not in err.lower(), f"a slice with a report was told it had none:\n{err}"
        assert report.outcome is main.Outcome.PASSED, f"a green, graded slice stopped reading as passed: {report!r}"

    def test_a_failing_slice_with_a_report_is_still_failed(self, reconcile_against_a_local_box, capsys):
        """The other half of the unchanged path."""
        report, err = self._reconcile(reconcile_against_a_local_box, capsys, exit_code=1, executed=6)

        assert "already checked against its report" in err, err
        assert report.outcome is main.Outcome.FAILED, f"a graded, failing slice stopped reading as failed: {report!r}"

    def test_the_memory_ceiling_is_named_when_docker_says_it_hit_one(self, reconcile_against_a_local_box, capsys):
        """The reporter's own request #4: "if there's a ceiling being hit, name
        it in the output rather than leaving a bare signal number". Docker
        itself is the authority -- `.State.OOMKilled` on the slice's own tests
        container -- and the ceiling named is the one lifecycle actually
        applies, read from the constant so the sentence cannot outlive a change
        to it."""
        _report, err = self._reconcile(
            reconcile_against_a_local_box, capsys, exit_code=137, executed=None, oom_killed=True
        )

        assert "OOMKilled" in err, f"docker's own verdict on the kill was recorded and never said:\n{err}"
        assert lifecycle.TEST_MEMORY in err, (
            f"the ceiling that was hit is not named, so the reader is back to guessing which limit "
            f"killed it ({lifecycle.TEST_MEMORY!r} expected):\n{err}"
        )

    def test_a_kill_with_no_oom_record_does_not_blame_the_ceiling(self, reconcile_against_a_local_box, capsys):
        """Non-vacuity, and the more important direction. `oom_killed` is
        tri-state: None means the inspect never answered, and a record that
        does not say must never be rendered as a record that says yes -- a
        fabricated cause is worse than a bare integer, because a reader
        believes it."""
        _report, err = self._reconcile(reconcile_against_a_local_box, capsys, exit_code=137, executed=None)

        assert "OOMKilled" not in err, f"a kill nothing attributed to the cgroup was blamed on it anyway:\n{err}"
        assert lifecycle.TEST_MEMORY not in err, f"the memory ceiling was named with no evidence it was hit:\n{err}"

    def test_a_record_written_before_the_oom_field_existed_claims_nothing(self):
        """The additive contract every field in manifest.py follows, applied to
        this one: absent reads as None ("the record does not say"), never as
        False ("docker says it was not OOM-killed"). The distinction is the
        whole value of the field -- False is an observation, and a manifest
        written before the inspect existed made none."""
        got = manifest.from_dict(
            {"run_id": "run-OLD-S9P9", "wid": "sa-ihks", "suites": ["bdd"], "exit_code": 137, "kind": "test"}
        )

        assert got is not None, "an old manifest must still load; every field here is additive"
        assert got.oom_killed is None, (
            f"a manifest that never stated whether its container was OOM-killed was given an answer "
            f"anyway: {got.oom_killed!r}"
        )


class TestEveryOutcomeBranchSaysWhy:
    """Gap 2b. `executed > 0` with no attributable totals is the ONE branch in
    reconcile() that sets an outcome and prints nothing -- the caller sees the
    `reports:` complaint and is left to guess whether anything ran."""

    def test_an_executed_run_with_no_attributable_reports_states_its_cause(self, reconcile_against_a_local_box, capsys):
        manifest.write(
            str(reconcile_against_a_local_box),
            manifest.Manifest(
                run_id="run-IHKS6",
                wid="sa-ihks",
                suites=("unit",),
                exit_code=0,
                executed=412,
                results_dirs=(),
                kind=labels.Kind.RUN.value,
            ),
        )

        report = main.reconcile(
            capabilities.observer(),
            "sa-ihks",
            str(reconcile_against_a_local_box),
            started=None,
            run=_finished_run(run_id="run-IHKS6", wid="sa-ihks"),
        )
        err = capsys.readouterr().err

        assert report.cause, f"this branch reports an outcome with no stated cause at all: {report!r}"
        assert "cause" in err.lower(), f"nothing was printed to explain the outcome:\n{err}"
        assert "412" in err, (
            f"the one fact that distinguishes this branch -- real tests DID execute -- never reached the caller:\n{err}"
        )


class TestStatusPutsItsDiagnosisInItsOwnExitCode:
    """Gap 3. `cassini run --detach` is the default, so `cassini status` is what
    a caller polls -- and it exits 0 for every outcome, including a full run
    that graded nothing. cassini-armt's remap exists and never reaches here."""

    def _record(self, dest, *, exit_code: int, executed, kind: str, results_dirs=(), oom_killed=None) -> None:
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-IHKS7",
                wid="sa-ihks",
                suites=("unit",),
                exit_code=exit_code,
                executed=executed,
                results_dirs=results_dirs,
                kind=kind,
                oom_killed=oom_killed,
            ),
        )

    def _status(self, monkeypatch, dest, *, run_id: str = "run-IHKS7") -> int:
        monkeypatch.setattr(main, "_note_other_runs", lambda *a, **k: None)
        monkeypatch.setattr(
            main,
            "resolve_target",
            lambda observer, id_, wid: main.Target(_finished_run(run_id=run_id, wid="sa-ihks"), str(dest), None, None),
        )
        result = CliRunner().invoke(main.app, ["status", "sa-ihks"])
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        return result.exit_code

    def test_a_full_run_that_graded_nothing_does_not_exit_0(self, reconcile_against_a_local_box, monkeypatch):
        """The reported symptom, at the command a detached caller actually
        runs. exit=0 out of a run that produced no suite reports is
        indistinguishable from a run where every suite passed."""
        self._record(reconcile_against_a_local_box, exit_code=0, executed=0, kind=labels.Kind.RUN.value)

        assert self._status(monkeypatch, reconcile_against_a_local_box) != 0, (
            "cassini status reported a provisioning failure in its prose and handed its caller "
            "exit 0 -- the one signal a script or an agent actually keys on"
        )

    def test_a_green_slice_still_exits_0(self, reconcile_against_a_local_box, monkeypatch):
        """Non-vacuity, and the regression this whole ticket's reinterpretation
        turns on: a slice's zero-report shape is CORRECT, and reddening it
        would break every green `cassini test`."""
        self._record(reconcile_against_a_local_box, exit_code=0, executed=6, kind=labels.Kind.TEST.value)

        assert self._status(monkeypatch, reconcile_against_a_local_box) == 0, (
            "a legitimately green slice was reported as a failure by `cassini status`"
        )

    def test_a_killed_slice_does_not_exit_0(self, reconcile_against_a_local_box, monkeypatch):
        """cassini-s9p9, at the command the reporting agent actually ran. The
        box's own 137 must survive the outcome change above -- a slice that
        graded nothing is not allowed to reach the one code a caller reads as
        "the suite passed"."""
        self._record(reconcile_against_a_local_box, exit_code=137, executed=None, kind=labels.Kind.TEST.value)

        assert self._status(monkeypatch, reconcile_against_a_local_box) != 0, (
            "a slice that was killed with nothing gradable handed its caller exit 0"
        )
