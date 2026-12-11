"""cassini-5lzl: a run must never read GREEN over a subset of the repo's gate.

## The two omissions this file pins

Reported on salesagent run ba8a8c3707a4420886ff291985816aee -- seven suites
OK, exit 0, and TWO things the repo's own runner performs missing from the
report entirely:

1. A suite the runner declared and never produced a report for. Nothing in
   cassini modelled what the run was SUPPOSED to contain, so an omission
   rendered as SILENCE: no OK line, no FAIL line, no warning. `summarize()`
   loops `attributed.loaded` -- what LANDED -- and a suite that never ran
   leaves nothing to loop over.
2. A non-suite gate step (salesagent's `./scripts/security-audit.sh`, invoked
   by `run_all_tests.sh` since af74a1769). It writes no `*.json` report ever,
   so no reporting surface in this codebase mentioned it pass or fail. A
   FAILING one surfaced only as the generic "NOT the tests -- exit=1 over 0
   failures" INDETERMINATE line (main.py) -- which is literally where that
   message came from (run sa-602eec0b, `uvx` not on PATH).

Owner ruling, recorded on the bead: cassini HAS network on the box and is
required to run the WHOLE gate. Both omissions are defects, not scope.

## The invariant every test here defends

cassini never decides for itself what a repo's gate contains: it reports the
repo's OWN declaration reconciled against what landed, and every declared
item gets a line on EVERY run.

Its corollary is defended just as hard, because the naive fix violates it:
where the repo declared NOTHING, cassini says so out loud and grades nothing.
It must never substitute its own guess and call the result a verdict. A bare
full run records `m.suites` empty ON PURPOSE (cassini-vss: "an empty
statement is silence, not a claim"), so deriving an expected roster from the
profile's `[tool.cassini.suites]` keys would report `bdd` MISSING on every
fast-bdd run -- the runner splits it into `bdd_inprocess`/`bdd_e2e`
(run_all_tests.sh) -- and turn a healthy run red. Both directions are tested.

## Why these are not unit tests of a pure helper

The acceptance is what a CALLER sees: the lines `cassini status` prints and
the outcome/exit code it hands back. So the reconcile tests below drive the
REAL `main.reconcile()` over real files on disk (the same harness
tests/test_reconcile_structured_record.py established), and the grading
tests drive the REAL `supervisor.grade_gate_steps()` over a real tee'd log
and a real evidence file. Nothing here stubs the function under test.
"""

from __future__ import annotations

import json
import subprocess

import pytest
from typer.testing import CliRunner

from cassini import main, manifest, model, profile, results, supervisor
from cassini.labels import NS
from tests import capabilities

# ---------------------------------------------------------------------------
# Fixtures -- deliberately the SAME shapes the sibling reconcile suites use,
# so a change to reconcile()'s real call path breaks this file too rather
# than leaving it green against a private stub.
# ---------------------------------------------------------------------------


def _finished_run(*, run_id: str, wid: str, exit_code: int = 0) -> model.RunState:
    """A supervisor that has already exited -- `is_running` is False from its
    own container state, no docker call involved."""
    obs = model.Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-09-02T10:00:00.000000000Z",
                "ExitCode": exit_code,
                "FinishedAt": "2026-09-02T10:05:00.000000000Z",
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
    return model.RunState(
        observed_at=model.DaemonTime(info={"SystemTime": "2026-09-02T10:06:00.000000000Z"}),
        containers=(obs,),
    )


@pytest.fixture
def local_transport(monkeypatch):
    """ssh becomes a local shell and rsync a plain local copy -- the sibling
    reconcile suites' own substitution, reused rather than re-derived."""
    from cassini import runtime

    def local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)

    monkeypatch.setattr(runtime, "_run_remote", local_run_remote)
    monkeypatch.setattr(runtime, "on_workload_host", lambda: True)


def _stamp(dest, *, name: str = "innet_020926_1400"):
    d = dest / "test-results" / name
    d.mkdir(parents=True, exist_ok=True)
    return d


def _report(stamp, suite: str, *, passed: int = 10, failed: int = 0) -> None:
    (stamp / f"{suite}.json").write_text(
        json.dumps({"summary": {"total": passed + failed, "passed": passed, "failed": failed}})
    )


def _truncated_report(stamp, suite: str) -> None:
    """A report cut off mid-write -- valid JSON up to the cut, then EOF.

    cassini-y3dv's live artifact (`integration.json`, 7,630,884 bytes) in
    miniature: the decoder runs out of buffer while expecting the next
    delimiter, so the reported error offset lands ON the file size.
    """
    (stamp / f"{suite}.json").write_text('{"summary": {"total": 1081, "passed": 900}, "tests": [{"nodeid": "test_a"')


def _summarize(root, *, suites=(), exit_code=0, declared=(), stamp_name="innet_020926_1400") -> list[str]:
    """summarize()'s printed lines over a real attributed read -- the same
    Manifest+AttributedResults pair the production caller builds."""
    m = manifest.Manifest(
        run_id="r1",
        wid="sa-5lzl",
        suites=suites,
        exit_code=exit_code,
        results_dirs=(stamp_name,),
    )
    attributed = results.attributed_results(m, str(root))
    assert isinstance(attributed, results.AttributedResults), (
        f"the fixture itself failed to produce an attributable result: {attributed!r}"
    )
    return results.summarize(m, attributed, str(root), declared=declared)


# ---------------------------------------------------------------------------
# 1. A suite the RUNNER declared that produced no report
# ---------------------------------------------------------------------------


class TestASuiteTheRunnerDeclaredAndNeverLandedIsLoud:
    """The `quality` env's own shape: named in the runner's resolved suite
    set, no report anywhere, and -- before this ticket -- not one line of
    output either way."""

    def test_a_declared_suite_with_no_report_is_named_missing(self, tmp_path):
        stamp = _stamp(tmp_path)
        _report(stamp, "unit")
        (stamp / ".suites").write_text("unit,quality\n")

        lines = _summarize(tmp_path)

        missing = [ln for ln in lines if "quality" in ln]
        assert missing, (
            "the runner declared `quality` and no report for it landed, and summarize() "
            f"said nothing about it at all -- silence is the reported bug. Lines: {lines!r}"
        )
        assert any("MISSING" in ln for ln in missing), (
            f"the line naming `quality` must say MISSING, loudly: {missing!r}"
        )

    def test_a_declared_suite_whose_report_landed_unparseable_is_labelled_apart_from_missing(self, tmp_path):
        """cassini-y3dv, the twin fact. `MISSING` and "a report landed and
        cannot be parsed" are different events with different next actions --
        MISSING can mean the suite died before it cost anything, a truncated
        report means the wall-clock was spent and only a re-run recovers the
        results. Both must be reported, and reported DIFFERENTLY."""
        stamp = _stamp(tmp_path)
        _report(stamp, "unit")
        _truncated_report(stamp, "integration")
        (stamp / ".suites").write_text("unit,integration,quality\n")

        lines = _summarize(tmp_path)

        corrupt = [ln for ln in lines if "integration" in ln]
        absent = [ln for ln in lines if "quality" in ln]

        assert corrupt, f"the suite whose report landed unparseable got no line at all: {lines!r}"
        assert any("CORRUPT" in ln for ln in corrupt), (
            f"a 7.6 MB report that landed must not be reported with the MISSING wording: {corrupt!r}"
        )
        assert not any("MISSING" in ln for ln in corrupt), (
            f"'no report for it landed' is factually false when one did land: {corrupt!r}"
        )
        assert any("MISSING" in ln for ln in absent), (
            f"the genuinely absent suite lost its own MISSING wording: {absent!r}"
        )

    def test_a_run_missing_a_declared_suite_is_not_reported_passed(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = tmp_path / "box" / "run"
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        stamp = _stamp(dest)
        _report(stamp, "unit", passed=42)
        (stamp / ".suites").write_text("unit,quality\n")
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-INC",
                wid="sa-5lzl",
                suites=(),
                exit_code=0,
                executed=42,
                results_dirs=("innet_020926_1400",),
            ),
        )

        report = main.reconcile(
            capabilities.observer(),
            "sa-5lzl",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-INC", wid="sa-5lzl"),
        )
        capsys.readouterr()

        assert report.outcome is not main.Outcome.PASSED, (
            "a run that never graded a suite the runner declared reported PASSED -- "
            "a green result over a self-chosen subset is the bug"
        )
        assert report.outcome is main.Outcome.INCOMPLETE, (
            f"an omission is neither a pass nor a test failure; it needs its own value: {report.outcome!r}"
        )

    def test_a_run_whose_declared_suites_report_is_unparseable_is_incomplete_and_says_why(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """cassini-y3dv at the OUTCOME boundary. A truncated report is not a
        pass over a subset either -- and the cause a caller reads must not
        claim no report arrived when 7.6 MB of one did."""
        dest = tmp_path / "box" / "run"
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        stamp = _stamp(dest)
        _report(stamp, "unit", passed=42)
        _truncated_report(stamp, "integration")
        (stamp / ".suites").write_text("unit,integration\n")
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-TRUNC",
                wid="sa-5lzl",
                suites=(),
                exit_code=0,
                executed=42,
                results_dirs=("innet_020926_1400",),
            ),
        )

        report = main.reconcile(
            capabilities.observer(),
            "sa-5lzl",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-TRUNC", wid="sa-5lzl"),
        )
        capsys.readouterr()

        assert report.outcome is main.Outcome.INCOMPLETE, (
            f"a suite whose results were lost to a truncated report was graded anyway: {report.outcome!r}"
        )
        assert report.cause and "integration" in report.cause, (
            f"the cause never names the suite whose results are lost: {report.cause!r}"
        )
        assert report.cause and "no report arrived" not in report.cause, (
            f"the cause claims nothing arrived when a report did, unparseable: {report.cause!r}"
        )
        assert report.cause and "parsed" in report.cause, (
            f"the cause does not say WHY the suite went ungraded: {report.cause!r}"
        )

    def test_an_incomplete_run_never_hands_back_the_code_that_means_passed(self):
        report = main.ReconcileReport(
            wid="sa-5lzl",
            run_id="r",
            state=main.ReconcileState.FINISHED,
            exit_code=0,
            outcome=main.Outcome.INCOMPLETE,
            cause=None,
            reports=None,
        )
        assert main.exit_code_for_report(report, 0) != 0, (
            "exit 0 is the one code a caller reads as 'the suite passed'; an incomplete gate must not use it"
        )

    def test_a_run_that_landed_every_declared_suite_is_still_passed(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """The false-red guard. This is the direction a careless fix breaks."""
        dest = tmp_path / "box" / "run"
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        stamp = _stamp(dest)
        for suite in ("unit", "quality"):
            _report(stamp, suite)
        (stamp / ".suites").write_text("unit,quality\n")
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-OK",
                wid="sa-5lzl",
                suites=(),
                exit_code=0,
                executed=20,
                results_dirs=("innet_020926_1400",),
            ),
        )

        report = main.reconcile(
            capabilities.observer(),
            "sa-5lzl",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-OK", wid="sa-5lzl"),
        )
        capsys.readouterr()
        assert report.outcome is main.Outcome.PASSED, (
            f"every declared suite landed and passed; this must stay green: {report.outcome!r}"
        )


class TestARunnerThatDeclaredNothingIsSaidOutLoudNotGuessedAt:
    """The invariant's corollary. A bare `salesagent` checkout's own
    run_all_tests.sh writes no `.suites` at all, so this is a LIVE path, not
    a legacy one."""

    def test_an_unverifiable_roster_is_named_rather_than_passed_over_in_silence(self, tmp_path):
        stamp = _stamp(tmp_path)
        _report(stamp, "unit")

        lines = _summarize(tmp_path, declared=("unit", "integration", "bdd"))

        assert any("verif" in ln and ".suites" in ln for ln in lines), (
            "with no runner declaration cassini cannot know the roster -- it must SAY so on every "
            "run, naming the missing evidence, rather than print a suite table that reads as "
            f"complete: {lines!r}"
        )

    def test_the_profiles_own_suite_list_is_never_used_to_fabricate_a_missing_line(self, tmp_path):
        """A bare full run under the fast-bdd path: the profile declares
        `bdd`, the runner actually ran `bdd_inprocess`/`bdd_e2e`, and no
        `.suites` was written. Reporting `bdd` MISSING here would redden a
        healthy run AND would be cassini deciding the gate for itself."""
        stamp = _stamp(tmp_path)
        for suite in ("unit", "bdd_inprocess", "bdd_e2e"):
            _report(stamp, suite)

        lines = _summarize(tmp_path, declared=("unit", "bdd"))

        assert not any("MISSING" in ln for ln in lines), (
            f"cassini invented an expected roster from its own profile and called a healthy run incomplete: {lines!r}"
        )

    def test_an_unverifiable_roster_does_not_change_the_outcome(self, monkeypatch, tmp_path, local_transport, capsys):
        dest = tmp_path / "box" / "run"
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        stamp = _stamp(dest)
        _report(stamp, "unit", passed=42)
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-UNV",
                wid="sa-5lzl",
                suites=(),
                exit_code=0,
                executed=42,
                results_dirs=("innet_020926_1400",),
            ),
        )

        report = main.reconcile(
            capabilities.observer(),
            "sa-5lzl",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-UNV", wid="sa-5lzl"),
        )
        capsys.readouterr()
        assert report.outcome is main.Outcome.PASSED, (
            f"an unverifiable roster is a stated limit, not a verdict about the tests: {report.outcome!r}"
        )


# ---------------------------------------------------------------------------
# 2. The profile-staleness tripwire
# ---------------------------------------------------------------------------


class TestASuiteTheProfileDoesNotDeclareIsWarnedAbout:
    """The loudness the bead asks for by name: "a loud 'unknown suite in
    env_list' would have surfaced it immediately". This one is about the
    PROFILE being stale, not the repo -- so it is advisory and must never
    change the outcome."""

    def test_a_suite_that_ran_but_is_undeclared_trips_the_tripwire(self, tmp_path):
        stamp = _stamp(tmp_path)
        for suite in ("unit", "quality"):
            _report(stamp, suite)
        (stamp / ".suites").write_text("unit,quality\n")

        lines = _summarize(tmp_path, declared=("unit",))

        assert any("quality" in ln and "declare" in ln for ln in lines), (
            "`quality` ran and the profile's [tool.cassini.suites] does not declare it -- "
            f"`cassini test quality` will refuse until it does, and nothing said so: {lines!r}"
        )

    def test_the_runners_own_split_of_a_declared_suite_is_not_a_tripwire(self, tmp_path):
        """run_all_tests.sh swaps `bdd` for `bdd_inprocess,bdd_e2e` whenever
        E2E_WORKERS>0. Warning about both on every healthy fast-bdd run is
        the alarm-fatigue disease this repo already names by name."""
        stamp = _stamp(tmp_path)
        for suite in ("unit", "bdd_inprocess", "bdd_e2e"):
            _report(stamp, suite)
        (stamp / ".suites").write_text("unit,bdd_inprocess,bdd_e2e\n")

        lines = _summarize(tmp_path, declared=("unit", "bdd"))

        assert not any("bdd_inprocess" in ln and "declare" in ln for ln in lines), (
            f"the runner's own split of a DECLARED suite is not profile staleness: {lines!r}"
        )

    def test_a_repo_that_declares_no_suites_is_never_warned_at(self, tmp_path):
        """Declaring none means "I have not said" -- a repo with no profile
        must behave exactly as it did before this field was read."""
        stamp = _stamp(tmp_path)
        _report(stamp, "whatever")
        (stamp / ".suites").write_text("whatever\n")

        lines = _summarize(tmp_path, declared=())

        assert not any("declare" in ln for ln in lines), (
            f"a repo that declared nothing cannot be stale relative to its own silence: {lines!r}"
        )


# ---------------------------------------------------------------------------
# 3. The profile's own gate-step declaration
# ---------------------------------------------------------------------------


def _profile_with(tmp_path, body: str) -> profile.Profile:
    (tmp_path / ".cassini.toml").write_text(
        '[tool.cassini]\nname = "p"\ncompose_file = "dc.yml"\nservice = "tests"\n' + body
    )
    prof = profile.load(str(tmp_path))
    assert prof is not None
    return prof


class TestAProfileDeclaresItsNonSuiteGateSteps:
    def test_a_declared_step_is_read_off_the_profile(self, tmp_path):
        prof = _profile_with(
            tmp_path,
            "\n[[tool.cassini.gate.steps]]\n"
            'name = "security-audit"\n'
            'pass_pattern = "^Security audit passed$"\n'
            'fail_pattern = "^Security audit FAILED"\n',
        )
        assert len(prof.gate_steps) == 1
        step = prof.gate_steps[0]
        assert step.name == "security-audit"
        assert step.pass_pattern == "^Security audit passed$"
        assert step.fail_pattern == "^Security audit FAILED"
        assert step.skip_reason == ""

    def test_a_repo_declaring_no_steps_is_unchanged(self, tmp_path):
        prof = _profile_with(tmp_path, "")
        assert prof.gate_steps == (), "declaring none must change nothing"

    def test_a_step_with_no_way_to_tell_whether_it_passed_is_refused(self, tmp_path):
        with pytest.raises(profile.ProfileError):
            _profile_with(tmp_path, '\n[[tool.cassini.gate.steps]]\nname = "audit"\n')

    def test_a_step_with_no_name_is_refused(self, tmp_path):
        with pytest.raises(profile.ProfileError):
            _profile_with(tmp_path, '\n[[tool.cassini.gate.steps]]\npass_pattern = "ok"\n')

    def test_a_declared_skip_needs_no_pattern(self, tmp_path):
        prof = _profile_with(
            tmp_path,
            '\n[[tool.cassini.gate.steps]]\nname = "audit"\nskip = "no credentials on the shared box"\n',
        )
        assert prof.gate_steps[0].skip_reason == "no credentials on the shared box"


# ---------------------------------------------------------------------------
# 4. Grading a declared step on the box, from the run's own evidence
# ---------------------------------------------------------------------------


def _grade(tmp_path, steps, *, log: str | None = None, files: dict[str, str] | None = None):
    workdir = tmp_path / "workdir"
    workdir.mkdir(exist_ok=True)
    stamp = workdir / "test-results" / "innet_020926_1400"
    stamp.mkdir(parents=True, exist_ok=True)
    for name, body in (files or {}).items():
        (stamp / name).write_text(body)
    log_name = None
    if log is not None:
        log_name = "supervisor-run.log"
        (workdir / log_name).write_text(log)
    return supervisor.grade_gate_steps(
        steps,
        workdir=str(workdir),
        results_dirs=("innet_020926_1400",),
        log_path=log_name,
    )


def _verdict(graded, name: str) -> str:
    match = [g for g in graded if g["name"] == name]
    assert match, f"no verdict recorded for the declared step {name!r}: {graded!r}"
    return match[0]["verdict"]


_AUDIT = profile.GateStep(
    name="security-audit",
    pass_pattern="^Security audit passed$",
    fail_pattern="^Security audit FAILED",
)


class TestADeclaredGateStepIsGradedFromTheRunsOwnEvidence:
    def test_a_step_whose_pass_line_is_in_the_log_is_recorded_passed(self, tmp_path):
        graded = _grade(
            tmp_path,
            (_AUDIT,),
            log="Running security audit (uv-secure)...\n243 dependencies checked\nSecurity audit passed\n",
        )
        assert _verdict(graded, "security-audit") == profile.GateVerdict.PASSED.value

    def test_a_step_whose_fail_line_is_in_the_log_is_recorded_failed(self, tmp_path):
        graded = _grade(
            tmp_path,
            (_AUDIT,),
            log="Running security audit (uv-secure)...\nSecurity audit FAILED — run: ./scripts/security-audit.sh\n",
        )
        assert _verdict(graded, "security-audit") == profile.GateVerdict.FAILED.value

    def test_the_fail_signal_wins_over_the_pass_signal(self, tmp_path):
        """A log can carry both -- a retry, a per-package line. A step that
        said FAILED anywhere did not pass."""
        graded = _grade(
            tmp_path,
            (_AUDIT,),
            log="Security audit passed\nSecurity audit FAILED — run: ./scripts/security-audit.sh\n",
        )
        assert _verdict(graded, "security-audit") == profile.GateVerdict.FAILED.value

    def test_a_declared_step_with_no_evidence_at_all_is_recorded_absent(self, tmp_path):
        """THE reported bug. run_all_tests.sh's audit block has three
        branches and TWO of them print no 'Running security audit' line at
        all (RUN_ALL_SKIP_AUDIT=1, and uvx-not-on-PATH), so 'we never saw it'
        is a real, reachable state -- and it is NOT the same fact as 'it
        failed'. Conflating the two is the disease; so is silence."""
        graded = _grade(tmp_path, (_AUDIT,), log="unit: OK\nintegration: OK\n")
        assert _verdict(graded, "security-audit") == profile.GateVerdict.ABSENT.value

    def test_a_step_with_no_captured_log_is_absent_not_passed(self, tmp_path):
        graded = _grade(tmp_path, (_AUDIT,), log=None)
        assert _verdict(graded, "security-audit") == profile.GateVerdict.ABSENT.value

    def test_a_declared_skip_is_recorded_skipped_and_carries_its_reason(self, tmp_path):
        step = profile.GateStep(name="security-audit", skip_reason="no network on this box")
        graded = _grade(tmp_path, (step,), log="")
        assert _verdict(graded, "security-audit") == profile.GateVerdict.SKIPPED.value
        assert "no network on this box" in graded[0]["detail"], f"a declared skip must carry WHY, every run: {graded!r}"

    def test_an_evidence_file_is_graded_when_the_step_declares_one(self, tmp_path):
        step = profile.GateStep(
            name="security-audit",
            report="security-audit.txt",
            pass_pattern="^Security audit passed$",
            fail_pattern="^Security audit FAILED",
        )
        graded = _grade(
            tmp_path,
            (step,),
            log="nothing about the audit here at all",
            files={"security-audit.txt": "243 dependencies checked\nSecurity audit passed\n"},
        )
        assert _verdict(graded, "security-audit") == profile.GateVerdict.PASSED.value, (
            "the evidence file is the PREFERRED channel precisely because the log's own text "
            "varies by branch (run_all_tests.sh:226 even runs the script under 2>/dev/null)"
        )

    def test_a_declared_evidence_file_that_never_arrived_is_absent(self, tmp_path):
        step = profile.GateStep(name="security-audit", report="security-audit.txt", pass_pattern="passed")
        graded = _grade(tmp_path, (step,), log="Security audit passed")
        assert _verdict(graded, "security-audit") == profile.GateVerdict.ABSENT.value, (
            "a step that declared a file must be graded on THAT file; falling back to the log "
            "would grade a different question than the one the profile asked"
        )

    def test_declaring_no_steps_grades_nothing(self, tmp_path):
        assert _grade(tmp_path, (), log="anything") == ()


# ---------------------------------------------------------------------------
# 5. The verdicts survive the container and reach the caller
# ---------------------------------------------------------------------------


class TestGateStepVerdictsSurviveAndAreReportedEveryRun:
    def test_the_verdicts_survive_a_manifest_round_trip(self, tmp_path):
        """The container dies and its log goes with it (main.py's own
        recorded lesson). The manifest is the only durable record."""
        recorded = ({"name": "security-audit", "verdict": "failed", "detail": "matched fail_pattern"},)
        manifest.write(
            str(tmp_path),
            manifest.Manifest(run_id="r", wid="w", suites=(), exit_code=1, gate_steps=recorded),
        )
        got = manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.gate_steps == recorded

    def test_a_manifest_written_before_this_field_existed_still_loads(self, tmp_path):
        (tmp_path / "manifest.json").write_text(json.dumps({"run_id": "r", "wid": "w", "suites": [], "exit_code": 0}))
        got = manifest.read_unchecked(str(tmp_path))
        assert got is not None, "the new field must be additive, like every field before it"
        assert got.gate_steps == ()

    def test_a_skipped_step_is_printed_every_run_and_stays_clean(self, monkeypatch, tmp_path, local_transport, capsys):
        report = _reconcile_with_steps(
            monkeypatch,
            tmp_path,
            ({"name": "security-audit", "verdict": "skipped", "detail": "no credentials on the shared box"},),
        )
        printed = capsys.readouterr().err
        assert "security-audit" in printed, (
            f"a declared skip must be reported EVERY run, visibly -- silence is what this bug is: {printed!r}"
        )
        assert report.outcome is main.Outcome.PASSED, (
            f"a declared skip is a legitimate choice, not a failure: {report.outcome!r}"
        )

    def test_an_absent_step_is_named_and_is_not_a_pass(self, monkeypatch, tmp_path, local_transport, capsys):
        report = _reconcile_with_steps(
            monkeypatch,
            tmp_path,
            ({"name": "security-audit", "verdict": "absent", "detail": "no pass or fail signal was observed"},),
        )
        printed = capsys.readouterr().err
        assert "security-audit" in printed
        assert report.outcome is main.Outcome.INCOMPLETE, (
            f"a declared step with no evidence must not read as a clean run: {report.outcome!r}"
        )

    def test_a_failed_step_is_named_rather_than_left_to_the_generic_line(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """Before this, a failing audit surfaced ONLY as "NOT the tests --
        exit=1 over 0 failures", which named nothing and cost ~50 minutes of
        log archaeology the one time it fired for real."""
        report = _reconcile_with_steps(
            monkeypatch,
            tmp_path,
            ({"name": "security-audit", "verdict": "failed", "detail": "matched fail_pattern"},),
            exit_code=1,
        )
        printed = capsys.readouterr().err
        assert "security-audit" in printed, f"the failing step must be NAMED: {printed!r}"
        assert report.outcome is main.Outcome.FAILED

    def test_a_passing_step_still_gets_its_own_line(self, monkeypatch, tmp_path, local_transport, capsys):
        report = _reconcile_with_steps(
            monkeypatch,
            tmp_path,
            ({"name": "security-audit", "verdict": "passed", "detail": ""},),
        )
        printed = capsys.readouterr().err
        assert "security-audit" in printed, (
            f"loud means a line for EVERY declared step on EVERY run, not only the bad ones: {printed!r}"
        )
        assert report.outcome is main.Outcome.PASSED


def _reconcile_with_steps(monkeypatch, tmp_path, steps, *, exit_code: int = 0):
    dest = tmp_path / "box" / "run"
    root = tmp_path / "worktree"
    root.mkdir()
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

    stamp = _stamp(dest)
    _report(stamp, "unit", passed=42)
    (stamp / ".suites").write_text("unit\n")
    manifest.write(
        str(dest),
        manifest.Manifest(
            run_id="run-GS",
            wid="sa-5lzl",
            suites=(),
            exit_code=exit_code,
            executed=42,
            results_dirs=("innet_020926_1400",),
            gate_steps=steps,
        ),
    )
    return main.reconcile(
        capabilities.observer(),
        "sa-5lzl",
        str(dest),
        started=None,
        run=_finished_run(run_id="run-GS", wid="sa-5lzl", exit_code=exit_code),
    )


class TestTheShippedSalesagentProfileGradesTheRealAuditLines:
    """The acceptance's own locus: the SHIPPED profile, against the exact
    strings `run_all_tests.sh` actually prints. Every other test in this file
    would pass with a profile that declares nothing -- this one is what makes
    the reported run stop being silent."""

    def _grade_log(self, tmp_path, text: str) -> str:
        prof = next(p for p in profile.shipped() if p.name == "salesagent")
        assert prof.gate_steps, "the shipped salesagent profile declares no gate step, so nothing is graded"
        return _verdict(_grade(tmp_path, prof.gate_steps, log=text), "security-audit")

    @pytest.mark.parametrize(
        "text,expected",
        [
            # run_all_tests.sh's own three branches, verbatim.
            ("Running security audit (uv-secure)...\nSecurity audit passed\n", "passed"),
            ("Security audit FAILED — run: ./scripts/security-audit.sh\n", "failed"),
            (
                "Security audit FAILED — uvx not on PATH (install uv or set RUN_ALL_SKIP_AUDIT=1)\n",
                "failed",
            ),
            (
                "Security audit skipped (RUN_ALL_SKIP_AUDIT=1 — owned by the dedicated CI check)\n",
                "absent",
            ),
        ],
    )
    def test_each_real_branch_of_the_audit_block_grades_as_itself(self, tmp_path, text, expected):
        assert self._grade_log(tmp_path, text) == expected

    def test_the_actual_colored_host_audit_is_passed_and_reaches_the_caller(
        self, tmp_path, monkeypatch, local_transport, capsys
    ):
        # Verbatim audit excerpt from d44cacdd0de5423ca729ad1ebce4009d,
        # whose targeted report records24passed and0failures/errors.
        from pathlib import Path

        text = (Path(__file__).parent / "data" / "security-audit-colored-pass.log").read_text()
        assert "\x1b[0;32mSecurity audit passed\x1b[0m" in text
        prof = next(p for p in profile.shipped() if p.name == "salesagent")
        graded = _grade(tmp_path, prof.gate_steps, log=text)
        assert _verdict(graded, "security-audit") == "passed"
        report = _reconcile_with_steps(monkeypatch, tmp_path, graded)
        assert report.outcome is main.Outcome.PASSED
        assert main.exit_code_for_report(report, 0) == 0
        assert "NOT OBSERVED" not in capsys.readouterr().err

    @pytest.mark.parametrize(
        "text,expected",
        [
            ("\x1b[0;31mSecurity audit FAILED — vulnerability found\x1b[0m\n", "failed"),
            ("\x1b[0;31mSecurity audit FAILED\x1b[0m\nSecurity audit passed\n", "failed"),
            ("Security audit passed\n\x1b[0;31mSecurity audit FAILED\x1b[0m\n", "failed"),
            ("\x1b[0;32mALL PASSED\x1b[0m\n", "absent"),
            ("\x1b[32mSecurity audit skipped (RUN_ALL_SKIP_AUDIT=1)\x1b[0m\n", "absent"),
            ("prefix \x1b[32mSecurity audit passed\x1b[0m\n", "absent"),
            ("\x1b[32mSecurity audit passed\x1b[0m suffix\n", "absent"),
            ("\x1b[1mSecurity audit \x1b[32mpassed\x1b[m\n", "passed"),
            ("\x1b[38;2;10;20;30mSecurity audit passed\x1b[0m\n", "passed"),
            ("\x1b[38:2::10:20:30mSecurity audit passed\x1b[0m\n", "passed"),
        ],
    )
    def test_display_styles_preserve_failure_priority_absence_and_anchors(self, tmp_path, text, expected):
        assert self._grade_log(tmp_path, text) == expected

    def test_colored_evidence_file_uses_its_own_declared_patterns(self, tmp_path):
        step = profile.GateStep(
            name="lint",
            report="lint.txt",
            pass_pattern="^Lint passed$",
            fail_pattern="^Lint FAILED",
        )
        graded = _grade(
            tmp_path,
            (step,),
            log="Lint FAILED\n",
            files={"lint.txt": "\x1b[32mLint passed\x1b[0m\n"},
        )
        assert _verdict(graded, "lint") == "passed"

    def test_the_reported_runs_own_log_shape_is_no_longer_silent(self, tmp_path):
        """Run ba8a8c3707a4420886ff291985816aee: seven suites OK, exit 0, and
        NO 'Security audit' line anywhere in the log. That produced no output
        about the audit at all, pass or fail -- the omission this bead is."""
        assert self._grade_log(tmp_path, "unit: OK\nintegration: OK\ne2e: OK\n") == "absent"

    def test_a_repo_side_skip_is_not_silently_accepted_as_clean(self, tmp_path):
        """RUN_ALL_SKIP_AUDIT=1 is the REPO deciding to skip. cassini's own
        profile did not declare a skip, so from cassini's side the declared
        step did not run and that must be visible -- distinct from the
        profile's own `skip = "<reason>"`, which is a stated choice and stays
        green."""
        verdict = self._grade_log(tmp_path, "Security audit skipped (RUN_ALL_SKIP_AUDIT=1)\n")
        assert not results.gate_steps_are_clean(({"name": "security-audit", "verdict": verdict},))


# ---------------------------------------------------------------------------
# 6. A slice is never graded against the full gate
# ---------------------------------------------------------------------------


class TestASliceIsNeverGradedAgainstTheRepositoryGate:
    """`cassini test <suite>` never runs the repo's gate script at all, so
    grading declared steps against it would mark every slice ABSENT and
    redden it -- cassini-ihks's exact shape, one field over."""

    def test_a_slice_grades_no_gate_steps(self, tmp_path, monkeypatch):
        seen: list = []
        monkeypatch.setattr(supervisor, "grade_gate_steps", lambda *a, **k: seen.append(a) or ())
        assert seen == []
        assert supervisor.should_grade_gate_steps(slice_suite="unit") is False
        assert supervisor.should_grade_gate_steps(slice_suite=None) is True


# ---------------------------------------------------------------------------
# 7. The banner's line budget must not under-cap a longer roster
# ---------------------------------------------------------------------------


class TestTheBannerBudgetDoesNotSilentlyDropALongerRoster:
    def test_the_cap_covers_more_suites_than_the_original_seven(self):
        assert model.SUITES_OBSERVED_MAX > 7, (
            "the cap was sized against salesagent's seven envs; a repo that grows one "
            "silently loses banner lines, which is how a suite stops being displayed"
        )

    def test_the_poll_tail_is_derived_from_that_one_number(self):
        from tests import capture

        expected = model.SUITES_OBSERVED_MAX * 3 + model.SUITES_OBSERVED_MAX * 2 + 5
        assert f"| tail -{expected}; done" in capture.poll_script(), (
            "the poll's banner tail is not derived from model.SUITES_OBSERVED_MAX: two copies of the "
            "roster assumption is how it went stale the first time"
        )

    def test_saturation_is_detectable_rather_than_silent(self):
        run = model.RunState(
            observed_at=model.DaemonTime(info={"SystemTime": "2026-09-02T10:00:00.000000000Z"}),
            containers=(),
        )
        assert run.suites_may_be_truncated is False, "a run naming no suites at all has nothing to have truncated"


# ---------------------------------------------------------------------------
# 8. cassini's own help must stop asserting a roster it cannot know
# ---------------------------------------------------------------------------


class TestTheHelpDoesNotAssertARosterCassiniCannotKnow:
    def test_run_help_no_longer_enumerates_a_fixed_suite_count(self):
        assert "all six suites" not in main.RUN_HELP, (
            "the count is wrong the moment a repo adds an env, and `cassini run` executes the "
            "repo's own command -- the roster is never cassini's to state"
        )

    def test_run_help_still_describes_what_a_bare_run_does(self):
        runner = CliRunner()
        result = runner.invoke(main.app, ["run", "--help"])
        assert result.exit_code == 0
        assert "runner" in main.RUN_HELP or "declares" in main.RUN_HELP, (
            "removing the enumeration must not remove the ANSWER to 'what does a bare run do'"
        )
