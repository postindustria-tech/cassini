"""cassini-8aob: the promoted reproduction.

A fresh, independent research agent proved this is STILL reproducible on
current main (with cassini-fiut/2y18/dc24/n782 all merged): seed a real
provisioning-failure run (manifest present, no results directories of its
own) alongside an unrelated earlier run's leftover local test-results/ data
in the same worktree, run the REAL `cassini status`/`reconcile()` code path
end to end, and it prints a clean, plausible, UNMARKED table of the WRONG
run's numbers.

Root cause in one sentence: the manifest was the only artifact that carried
a run's identity, but it never recorded WHICH result files it produced --
every reader instead inferred attribution from location/timing/transfer
side-effects, all of which are shared, multi-writer spaces.

## This file is the load-bearing proof, not a new unit test written to match
the fix

Every test below drives `main.reconcile()` for real, through a REAL local
rsync subprocess (`local_transport`, below -- the same substitution
`test_reconcile_manifest_identity.py` uses for its own real-transport
coverage), never a stubbed `pull_reports()`/`summarize()`. Nothing here
mocks `results.attribute()`/`results.attributed_results()` either: the
actual manifest-scoped read runs, against actual files on disk, the same way
`cassini status` would encounter them live.

Mutation-verified by hand (`git stash` of cassini/main.py, manifest.py,
results.py, supervisor.py, sync.py, rerun, `git stash pop`): reverting to
the pre-cassini-8aob shape reproduces
`test_a_provisioning_failure_never_prints_an_unrelated_earlier_runs_numbers`'s
failure exactly --

    cause  : NOT the tests — 0 failures/errors across 1 suite(s) but exit=1.
    unit           5993p  (5993 total)
    results → test-results/innet_100826_0500/

the earlier, unrelated run's own numbers, printed unmarked as run-PROV's own.
Restoring the fix makes the same test pass again. Not repeated as an
in-suite mutation test: a real revert-and-rerun cannot be expressed as a
runnable pytest case without reintroducing the disease into a file this
suite imports.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from cassini import main, manifest, model, runtime
from cassini.labels import NS
from tests import capabilities
from tests.test_model import daemon_at


def _finished_run(*, run_id: str, wid: str, exit_code: int = 0) -> model.RunState:
    """A supervisor that has already exited -- is_running is False purely
    from its own container state, no docker call involved."""
    obs = model.Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-08-20T10:00:00.000000000Z",
                "ExitCode": exit_code,
                "FinishedAt": "2026-08-20T10:05:00.000000000Z",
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
    return model.RunState(observed_at=daemon_at("2026-08-20T10:06:00.000000000Z"), containers=(obs,))


@pytest.fixture
def local_transport(monkeypatch):
    """The REAL transport, routed locally -- not a stub of pull_reports()'s
    return value, not a stub of sync.rsync_pull(). `on_workload_host()=True`
    makes sync.py's own `_transport()` treat the pull as a plain local copy
    (real `rsync` subprocess, real files, no ssh hop); `run_remote` becomes a
    local bash invocation so `remote_manifest_unchecked()`/
    `remote_manifest_verified()`'s own `read_remote()` call also hits real
    files rather than a network. This is the same substitution
    test_reconcile_manifest_identity.py's own local_transport fixture makes,
    for the same reason: cassini-fiut's original bug survived a version of
    this fix whose tests stubbed pull_reports() directly and never drove the
    real aggregation the disease actually lived in."""

    def local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)

    monkeypatch.setattr(runtime, "_run_remote", local_run_remote)
    monkeypatch.setattr(runtime, "on_workload_host", lambda: True)


def _seed_unrelated_leftover_local_data(root, *, stamp="innet_100826_0500"):
    """An UNRELATED, earlier run's leftover local test-results/ -- present
    regardless of what THIS run's own pull brings back, exactly the shape
    the fable agent's own reproduction (and cassini-fiut before it) used:
    plausible, complete-looking numbers with nothing connecting them to the
    run actually being asked about."""
    stamp_dir = root / "test-results" / stamp
    stamp_dir.mkdir(parents=True)
    (stamp_dir / "unit.json").write_text(json.dumps({"summary": {"total": 5993, "passed": 5993, "failed": 0}}))
    (stamp_dir / ".suites").write_text("unit")
    return stamp_dir


class TestTheProvenFalseGreenNoLongerReproduces:
    def test_a_provisioning_failure_never_prints_an_unrelated_earlier_runs_numbers(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """The flagship reproduction, promoted to the acceptance test
        cassini-8aob's own bead requires: a genuine provisioning failure
        (manifest present, no results directories of its own -- exactly what
        supervisor.run()'s snapshot-diff records when the run's command never
        wrote into workdir/test-results/ at all) sits next to an unrelated
        earlier run's leftover local data in the SAME worktree. The real
        reconcile() must refuse to print that leftover data as this run's
        own."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        # The run being reported on: written for real, at the REMOTE path a
        # real supervisor would use -- exit=1, executed=0, and (the load-
        # bearing field) results_dirs=() because its own command never wrote
        # a test-results/ directory of its own. The remote test-results/
        # directory EXISTS but is EMPTY -- a real, plausible provisioning-
        # failure shape (run_all_tests.sh creates the directory before it
        # fails) and the exact one that makes rsync succeed with an empty
        # itemize list, which is what makes the OLD rsync_pull() existence
        # fallback (cassini-2y18) misread the LOCAL leftover directory below
        # as this run's own arrival (cassini-wico's proxy of the same
        # disease) -- the specific shape the fable agent's own research
        # reproduced against current main.
        (dest / "test-results").mkdir(parents=True)
        manifest.write(
            str(dest), manifest.Manifest(run_id="run-PROV", wid="sa-8aob", suites=(), exit_code=1, executed=0)
        )

        # An unrelated, earlier run's leftover LOCAL data, already sitting in
        # this worktree before this run was ever asked about.
        _seed_unrelated_leftover_local_data(root)

        run = _finished_run(run_id="run-PROV", wid="sa-8aob", exit_code=1)
        main.reconcile(capabilities.observer(), "sa-8aob", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "5993" not in err, (
            f"the earlier, unrelated run's own numbers were printed as if they were this run's own "
            f"(cassini-8aob's exact reproduction):\n{err}"
        )
        assert not any(line.strip().startswith("unit") for line in err.splitlines()), (
            f"a per-suite table line sourced from unrelated local leftover data was printed:\n{err}"
        )
        assert "results →" not in err, f"a results path pointing at unrelated local leftover data was printed:\n{err}"
        assert "cannot" in err.lower() or "cannot be attributed" in err.lower() or "attribut" in err.lower(), (
            f"reconcile() neither printed the stale table NOR said anything about being unable to "
            f"attribute local data to this run -- it must say ONE of these things explicitly:\n{err}"
        )
        assert "cause  : provisioning failed" in err, (
            f"the genuine provisioning failure (executed=0, from the run's OWN manifest) was not "
            f"diagnosed as such:\n{err}"
        )
        assert "state  : finished, exit=1" in err, f"the run's own exit code must still print:\n{err}"


class TestAGenuinelySuccessfulRunStillGetsItsOwnRealTable:
    """(a) from the bead's own acceptance criteria: fixing the broken path
    must not break the working one. Driven through the SAME real transport
    as the reproduction above -- an actual rsync copies actual files."""

    def test_a_fresh_successful_run_prints_its_own_complete_table(self, monkeypatch, tmp_path, local_transport, capsys):
        dest = tmp_path / "box" / "run"
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        # The run's OWN real results, on the box side -- rsync will copy
        # this for real.
        stamp = dest / "test-results" / "innet_200826_1400"
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 42, "passed": 42, "failed": 0}}))
        (stamp / ".suites").write_text("unit")
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-OK",
                wid="sa-8aob",
                suites=("unit",),
                exit_code=0,
                executed=42,
                results_dirs=("innet_200826_1400",),
            ),
        )

        run = _finished_run(run_id="run-OK", wid="sa-8aob", exit_code=0)
        main.reconcile(capabilities.observer(), "sa-8aob", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "state  : finished, exit=0" in err, f"a genuinely successful run's exit code must print:\n{err}"
        assert "unit" in err and "42p" in err, f"the run's own real suite table must print in full:\n{err}"
        assert "results →" in err, f"the run's own real results path must print:\n{err}"
        assert "cannot" not in err.lower(), f"a genuinely successful, attributable run was refused:\n{err}"


class TestAConcurrentLocalPytestRunNeverGetsAttributed:
    """(b) from the bead's own acceptance criteria, cassini-bni4's scenario:
    a concurrent LOCAL pytest process writing into test-results/ during a
    pull must never get attributed to the run being reported on, because its
    directory was never in that run's manifest enumeration. This is closed
    STRUCTURALLY here: attributed_results() reads only the directories
    m.results_dirs names, so a directory it never named cannot appear in the
    output no matter when it was written relative to the pull."""

    def test_a_directory_the_manifest_never_named_is_excluded_even_though_it_exists_locally(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = tmp_path / "box" / "run"
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        # This run's own real results.
        stamp = dest / "test-results" / "innet_200826_1400"
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 42, "passed": 42, "failed": 0}}))
        (stamp / ".suites").write_text("unit")
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-OK",
                wid="sa-8aob",
                suites=("unit",),
                exit_code=0,
                executed=42,
                results_dirs=("innet_200826_1400",),
            ),
        )

        # A CONCURRENT local pytest process's own directory, written directly
        # into the worktree's test-results/ -- simulating it landing there
        # WHILE (or just before) reconcile() runs, never named by this run's
        # own manifest.
        concurrent = root / "test-results" / "innet_200826_1359"
        concurrent.mkdir(parents=True)
        (concurrent / "unit.json").write_text(json.dumps({"summary": {"total": 999, "passed": 500, "failed": 499}}))

        run = _finished_run(run_id="run-OK", wid="sa-8aob", exit_code=0)
        main.reconcile(capabilities.observer(), "sa-8aob", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        # The `remote :` line carries a filesystem path -- pytest's own tmp dir,
        # e.g. .../pytest-of-maintainer/pytest-6499/ -- whose digits can contain these
        # sentinels by coincidence. Observed live: run 6499 matched "499" and
        # failed this assertion with output that was in fact correct. Scope the
        # check to the lines that report RESULTS, which is what it is about.
        reported = "\n".join(line for line in err.splitlines() if "remote :" not in line)
        assert "999" not in reported and "499" not in reported, (
            f"a concurrent local pytest run's own numbers, never named by this run's manifest, "
            f"leaked into the printed output (cassini-bni4):\n{err}"
        )
        assert "42p" in err, f"the run's own real numbers must still print:\n{err}"


class TestANamedRunWhoseContainersHaveBeenReapedStillGetsIdentityChecked:
    """(c) from the bead's own acceptance criteria -- the gap the fable
    agent flagged but did not confirm: a caller naming a specific run whose
    containers are already gone falls through resolve_target()/latest_of()
    to `run=None` (there is no docker poll row left to resolve it from).
    The ORIGINAL code's identity check was gated on `run is not None`, so
    this path skipped it entirely and read on into whatever manifest.json
    happened to sit at `dest` -- unverified.

    Closed automatically by this design: `expected_id` in reconcile() falls
    back to the caller's own `requested_run_id` when `run` is None, so a
    caller who NAMED a run still gets it verified even with no live poll
    row to confirm it independently. There is no verified manifest to hand
    attributed_results() unless that check passes, so there is no remaining
    path that silently falls back to an unchecked read."""

    def test_a_named_run_with_no_live_poll_row_is_still_identity_checked(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        # dest holds a DIFFERENT run's manifest than the one being asked
        # about -- the exact shape that would silently reattribute if the
        # identity check were skipped because `run` is None.
        manifest.write(str(dest), manifest.Manifest(run_id="run-OLD", wid="sa-8aob", suites=("unit",), exit_code=0))
        _seed_unrelated_leftover_local_data(root)

        # run=None: no live poll row resolved this id at all (containers
        # already reaped) -- but the caller NAMED "run-WANTED" explicitly.
        main.reconcile(
            capabilities.observer(), "sa-8aob", str(dest), started=None, run=None, requested_run_id="run-WANTED"
        )
        err = capsys.readouterr().err

        assert "5993" not in err, (
            f"a named-but-unresolved run's identity check was skipped, and an unrelated manifest's "
            f"data was reported as if it were the named run's own:\n{err}"
        )
        assert not any(line.strip().startswith("unit") for line in err.splitlines()), (
            f"a per-suite table line sourced from unrelated local leftover data was printed:\n{err}"
        )

    def test_a_named_run_with_no_live_poll_row_and_no_manifest_anywhere_refuses_cleanly(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """The other half: `run=None` AND nothing at `dest` at all. Must
        read as 'no run found', never crash, never fall through to local
        leftover data."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        _seed_unrelated_leftover_local_data(root)

        main.reconcile(
            capabilities.observer(), "sa-8aob", str(dest), started=None, run=None, requested_run_id="run-WANTED"
        )
        err = capsys.readouterr().err

        assert "5993" not in err, f"unrelated local leftover data was reported with no run resolved at all:\n{err}"
        assert not any(line.strip().startswith("unit") for line in err.splitlines()), (
            f"a per-suite table line sourced from unrelated local leftover data was printed:\n{err}"
        )


class TestAnEmptyResultsDirectoryNeverShadowsARealBaseline:
    """cassini-7hx4: supervisor.run()'s own before/after snapshot diff can
    legitimately name a NEW test-results/<stamp>/ directory as this run's
    own -- run_all_tests.sh creates the stamp directory before the first
    suite writes into it, so a run that dies in that window leaves a real,
    empty directory behind, and the diff correctly attributes it (nothing
    about cassini-8aob's identity check is wrong here; the directory really
    is this run's own). Pulling it locally used to leave that empty
    directory sitting in test-results/, newer by its own stamp than a real
    baseline sitting right next to it, with `cassini fetch`'s own
    'results -> <path>' line pointing at that empty path on the SAME screen
    as 'no suite reports were pulled' -- both the shadowing and the
    self-contradiction this ticket exists to close."""

    def test_a_run_that_produced_only_an_empty_stamp_directory_does_not_shadow_the_real_baseline(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = tmp_path / "box" / "run"
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        # A REAL prior baseline, already sitting in the worktree from an
        # earlier, successful run -- untouched by THIS run's own manifest.
        baseline = root / "test-results" / "innet_210826_2132"
        baseline.mkdir(parents=True)
        (baseline / "unit.json").write_text(json.dumps({"summary": {"total": 42, "passed": 42, "failed": 0}}))
        (baseline / ".suites").write_text("unit")

        # THIS run's own box-side directory: real (supervisor's before/after
        # diff named it as new, exactly as it would for a run that died
        # right after run_all_tests.sh's own `mkdir` and before the first
        # suite wrote a report) -- but empty. rsync pulls it faithfully.
        (dest / "test-results" / "innet_210826_2221").mkdir(parents=True)
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-EMPTY",
                wid="sa-8aob",
                suites=(),
                exit_code=1,
                executed=None,
                results_dirs=("innet_210826_2221",),
            ),
        )

        run = _finished_run(run_id="run-EMPTY", wid="sa-8aob", exit_code=1)
        main.reconcile(capabilities.observer(), "sa-8aob", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "results →" not in err, (
            f"'results -> ' pointed at a path holding nothing, contradicting the same screen's own "
            f"'no suite reports were pulled':\n{err}"
        )
        assert "cause  : could not determine" in err or "cause  : provisioning failed" in err, (
            f"the honest 'no reports, cannot attribute this exit code' cause must still print:\n{err}"
        )
        assert not (root / "test-results" / "innet_210826_2221").exists(), (
            f"the empty stamp directory this run produced was left on disk, newer than the real "
            f"baseline beside it -- exactly the shadowing shape cassini-7hx4 reports:\n{err}"
        )
        assert (baseline / "unit.json").exists(), "the real prior baseline must survive untouched"
        assert not any(line.strip().startswith("unit") for line in err.splitlines()), (
            f"the real baseline's own numbers must not be printed as if they belonged to this run "
            f"-- attribution is scoped to results_dirs, not 'whichever directory sorts newest':\n{err}"
        )
