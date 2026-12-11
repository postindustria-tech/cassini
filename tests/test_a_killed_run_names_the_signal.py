"""cassini-78ep, third ask: an OOM-killed run arrived as `exit=247`, an empty
results directory, and nothing else.

To read that, an operator had to already know that 247 is 256-9, that -9 is
SIGKILL, and that on a starved box SIGKILL almost always means the kernel's
OOM-killer. Three inferences, none of them written down anywhere the reader
was looking, for a run that had already cost twenty minutes of box time.

A cause REFINEMENT, deliberately, not a new `ReconcileState`: a run that was
killed and still left a manifest IS finished, and its exit code IS what
`reconcile()` already reports -- what was missing is the sentence saying what
that integer encodes. And it is stated as EVIDENCE, not as a diagnosis: "the
process was killed by signal 9" is exactly what the number says, and the
OOM-killer is named as the usual cause rather than as a finding.

The write-side half (which encodings can actually occur) is
`model.signal_death`'s own docstring; the unit class below pins all three.
"""

from __future__ import annotations

import subprocess

import pytest

from cassini import main, manifest, model, results, runtime
from cassini.labels import NS
from tests import capabilities
from tests.test_model import daemon_at


def _finished_run(*, run_id: str, wid: str, exit_code: int) -> model.RunState:
    """A supervisor that has already exited. Same helper shape
    tests/test_provisioning_failure_is_reported.py uses for the same reason:
    liveness comes off the container's own recorded state, no docker call."""
    obs = model.Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-09-08T10:00:00.000000000Z",
                "ExitCode": exit_code,
                "FinishedAt": "2026-09-08T10:35:00.000000000Z",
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
    return model.RunState(observed_at=daemon_at("2026-09-08T10:36:00.000000000Z"), containers=(obs,))


def _local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
    """reconcile()'s own manifest read, run for real against a local path and
    no network."""
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)


def _reconcile_with(monkeypatch, tmp_path, capsys, *, exit_code: int, executed=None, pulled=True) -> str:
    dest = tmp_path / "box" / "run"
    dest.mkdir(parents=True)
    root = tmp_path / "worktree"
    root.mkdir()
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
    monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
    monkeypatch.setattr(
        results.sync,
        "rsync_pull",
        lambda remote, local: pulled and remote.endswith(manifest.MANIFEST_NAME),
    )
    manifest.write(
        str(dest),
        manifest.Manifest(run_id="run-K", wid="sa-oom", suites=(), exit_code=exit_code, executed=executed),
    )
    run = _finished_run(run_id="run-K", wid="sa-oom", exit_code=exit_code)
    main.reconcile(capabilities.observer(), "sa-oom", str(dest), started=None, run=run)
    return capsys.readouterr().err


class TestSignalDeathReadsAllThreeEncodings:
    """One kill, three integers, depending on who did the arithmetic:
    `subprocess` hands back -9, docker reports 137, and -9 through `sys.exit()`
    (or a shell script's `exit -9`) wraps to 247. A helper that recognised only
    the encoding someone happened to have seen would go quiet on the next one.
    """

    @pytest.mark.parametrize("code", [-9, 137, 247])
    def test_every_sigkill_encoding_is_named(self, code):
        said = model.signal_death(code)
        assert said is not None, f"exit={code} was not recognised as a signal death"
        assert "SIGKILL" in said
        assert "OOM-killer" in said

    @pytest.mark.parametrize("code", [-15, 143, 241])
    def test_sigterm_is_named_without_blaming_the_kernel(self, code):
        """An orderly stop -- `cassini kill`, a reaper sweep, `docker stop` --
        is a signal death too, and attaching the OOM-killer to it would be
        fabricating a cause the integer does not support."""
        said = model.signal_death(code)
        assert said is not None, f"exit={code} was not recognised as a signal death"
        assert "SIGTERM" in said
        assert "OOM" not in said

    @pytest.mark.parametrize("code", [0, 1, 2, 100])
    def test_an_ordinary_exit_code_is_not_a_signal(self, code):
        """The non-vacuity that matters: every failing run in this codebase
        exits 1 or 2, and reading those as kills would put a fabricated
        sentence on almost every red report."""
        assert model.signal_death(code) is None

    @pytest.mark.parametrize("code", [129, 139, 134])
    def test_an_unnamed_signal_stays_unnamed(self, code):
        """SIGHUP, SIGSEGV, SIGABRT are signal-shaped, and this says nothing
        about them on purpose -- a wrong signal name is worse than a bare
        integer, because a reader believes it."""
        assert model.signal_death(code) is None

    def test_the_arithmetic_is_shown_not_just_the_name(self):
        """The reader's actual problem was the arithmetic, not the name: 247
        looks like nothing until someone writes 256-9 beside it."""
        assert "256-9" in (model.signal_death(247) or "")
        assert "128+9" in (model.signal_death(137) or "")


class TestReconcileNamesTheKillOnARunThatProducedNothing:
    def test_a_run_that_executed_nothing_and_exited_247_says_it_was_killed(self, monkeypatch, tmp_path, capsys):
        """The incident's exact shape: no reports, `executed` recorded as 0, an
        exit code that is 256 minus a signal number."""
        err = _reconcile_with(monkeypatch, tmp_path, capsys, exit_code=247, executed=0)

        assert "provisioning failed" in err, err
        assert "SIGKILL" in err and "OOM-killer" in err, err

    def test_a_run_with_no_executed_count_at_all_still_says_it_was_killed(self, monkeypatch, tmp_path, capsys):
        """The honest-but-vague `could not determine` branch. Naming the signal
        does not make it determinate -- the run still attributed nothing -- but
        "it was killed" is a fact the record carries and used to discard."""
        err = _reconcile_with(monkeypatch, tmp_path, capsys, exit_code=137, executed=None)

        assert "could not determine" in err, err
        assert "SIGKILL" in err and "OOM-killer" in err, err

    def test_an_ordinary_failure_is_untouched(self, monkeypatch, tmp_path, capsys):
        """Non-vacuity at the reporting level: exit=1 with nothing pulled is
        the pre-existing residual case, and it must read exactly as it did."""
        err = _reconcile_with(monkeypatch, tmp_path, capsys, exit_code=1, executed=None)

        assert "could not determine" in err, err
        assert "SIGKILL" not in err and "signal death" not in err, err

    def test_the_signal_sentence_precedes_the_evidence_pointer(self, monkeypatch, tmp_path, capsys):
        """Ordering, because a one-sentence explanation appended AFTER a
        multi-line log excerpt is an explanation nobody reads."""
        err = _reconcile_with(monkeypatch, tmp_path, capsys, exit_code=247, executed=0)

        assert err.index("SIGKILL") < err.index("cassini logs"), err


@pytest.fixture
def local_transport(monkeypatch):
    """The REAL pull, routed locally -- the same substitution
    tests/test_result_attribution_end_to_end.py makes, so the branch below is
    reached through a genuine attribution rather than a stubbed one."""

    monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
    monkeypatch.setattr(runtime, "on_workload_host", lambda: True)


class TestAKillAfterTheSuitesPassedIsNamedToo:
    """The OTHER home of the anonymous kill. `reconcile()`'s "NOT the tests --
    0 failures/errors ... Something else failed the run (a missing tool, a
    kill)" sentence is honest and says nothing: it was born from a security
    audit that could not find `uvx`, and it covers a SIGKILL just as vaguely.

    When the integer is signal-shaped the run's own record already says which
    of the two it was, so it is said. Still INDETERMINATE -- naming the signal
    refines the cause, it does not decide the outcome.
    """

    def _seed(self, tmp_path, monkeypatch, *, exit_code: int):
        import json

        dest = tmp_path / "box" / "run"
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        stamp = dest / "test-results" / "innet_080926_1000"
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 42, "passed": 42, "failed": 0}}))
        (stamp / ".suites").write_text("unit")
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-K",
                wid="sa-oom",
                suites=("unit",),
                exit_code=exit_code,
                executed=42,
                results_dirs=("innet_080926_1000",),
            ),
        )
        return dest

    def test_a_signal_shaped_code_over_clean_suites_names_the_kill(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = self._seed(tmp_path, monkeypatch, exit_code=137)
        run = _finished_run(run_id="run-K", wid="sa-oom", exit_code=137)

        main.reconcile(capabilities.observer(), "sa-oom", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "NOT the tests" in err, err
        assert "SIGKILL" in err and "OOM-killer" in err, err
        assert "a missing tool, a kill" not in err, (
            f"the anonymous phrasing survived beside a code that says exactly which kill it was:\n{err}"
        )

    def test_an_ordinary_nonzero_code_keeps_the_anonymous_sentence(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """Non-vacuity: exit=1 over clean suites is the `uvx`-missing shape
        this sentence was written for, and nothing here knows which it was."""
        dest = self._seed(tmp_path, monkeypatch, exit_code=1)
        run = _finished_run(run_id="run-K", wid="sa-oom", exit_code=1)

        main.reconcile(capabilities.observer(), "sa-oom", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "NOT the tests" in err, err
        assert "a missing tool, a kill" in err, err
        assert "SIGKILL" not in err, err
