"""cassini-4mjo's box-side witness, and the honesty of the snapshot it rests on.

## What this file pins

`supervisor.run()` already brackets the run's own command with a before/after
snapshot of `workdir/test-results/`, and records the ADDED names as
`manifest.results_dirs` (cassini-8aob). The reported incident needed the other
half of that same diff: on the box, `/srv/sa-runs/<wid>/test-results` was
deleted and recreated WHILE a run was in flight (its birth time, 16:52:24Z,
post-dates that supervisor's own start banner at 16:41:54Z), and the run's own
stamp directory -- minted at 16:41 inside the old tree -- went with it. The
supervisor held both halves of the evidence at the moment it mattered and
threw one of them away.

  1. `results_dirs_vanished` on the manifest, plus a `[supervisor] ...`
     line on the run's own log, name what disappeared while the run ran.
  2. A run where nothing vanishes carries an EMPTY field and is otherwise
     unchanged -- the additive discipline every optional manifest field here
     follows.

## And the snapshot's own failure mode (cassini-4mjo C2)

`_test_results_snapshot()` used to swallow EVERY `OSError` into an empty
`frozenset()`. `FileNotFoundError` genuinely means "nothing here yet" and is a
real observation; any OTHER `OSError` -- an `EACCES` from the cross-identity
ownership shape this box has produced before, a `NotADirectoryError` -- means
the snapshot is UNAVAILABLE, which is not the same fact. Read as an empty
BEFORE set, it would attribute every pre-existing directory in a shared,
reused workdir to the current run; `results.attributed_results()` then owns
them, and its own housekeeping may remove the ones holding no reports. So an
unavailable snapshot must degrade to "this run records no directories of its
own" -- `supervisor.run()`'s own existing convention for a failure it cannot
see through ("records an empty results_dirs, not a guess").

Positive (the mistakes these guards exist to prevent) and negative (the
ordinary behaviour they must not break) cases both included, per this
project's own guard-writing convention -- see
tests/test_guards_executed_total_scoped_to_own_dirs.py for the sibling guard
this file is modelled on.
"""

from __future__ import annotations

import json
import os
import subprocess

import pytest

from cassini import main, manifest, runtime, supervisor
from tests import capabilities

# One already-exited supervisor, built from the same helper the end-to-end
# attribution suite uses -- the same cross-test-module import
# `test_result_attribution_end_to_end.py` itself makes of
# `tests.test_model.daemon_at`, rather than a second hand-built Observation.
from tests.test_result_attribution_end_to_end import _finished_run


@pytest.fixture
def local_transport(monkeypatch):
    """The REAL transport, routed locally: a real `rsync` subprocess over real
    files and a real `bash -c` for the manifest read, with no ssh hop. Copied
    in rather than imported, because importing a fixture and then naming it as
    a test parameter in the same module is a redefinition ruff rejects; the
    substitution itself is the one `test_result_attribution_end_to_end.py` and
    `test_reconcile_manifest_identity.py` both make, for the reason they both
    give -- a reconcile test that stubs the pull grades nothing."""

    def local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)

    monkeypatch.setattr(runtime, "_run_remote", local_run_remote)
    monkeypatch.setattr(runtime, "on_workload_host", lambda: True)


_PRE_EXISTING = "innet_010926_0900"
_THIS_RUNS_OWN = "innet_110926_1612"


def _run(workdir, *, command: list[str], run_id: str = "r-4mjo") -> int:
    return supervisor.run(
        observer=capabilities.observer(),
        mutator=capabilities.mutator(),
        run_id=run_id,
        wid="sa-4mjo",
        base=str(workdir),
        workdir=str(workdir),
        suites=("unit",),
        command=command,
    )


class TestADirectoryThatVanishesMidRunIsNamedByTheRun:
    def test_positive_a_pre_existing_directory_removed_while_the_run_ran_is_recorded_and_printed(
        self, tmp_path, capsys
    ) -> None:
        """POSITIVE: the reported box-side shape. A directory that was already
        under `test-results/` when the run started is gone by the time the run
        looks again -- the run says so, by name, in its own record and on its
        own log."""
        (tmp_path / "test-results" / _PRE_EXISTING).mkdir(parents=True)

        _run(
            tmp_path,
            command=[
                "bash",
                "-c",
                f"rm -rf test-results/{_PRE_EXISTING} && mkdir -p test-results/{_THIS_RUNS_OWN}",
            ],
        )

        m = manifest.read_unchecked(str(tmp_path))
        assert m is not None
        assert m.results_dirs_vanished == (_PRE_EXISTING,), (
            f"the run did not record the directory that disappeared under it: {m.results_dirs_vanished!r}"
        )
        assert m.results_dirs == (_THIS_RUNS_OWN,), (
            f"recording the vanished directory disturbed the run's own results_dirs: {m.results_dirs!r}"
        )
        out = capsys.readouterr().out
        assert "vanished" in out, f"nothing was printed about the disappearance:\n{out}"
        assert _PRE_EXISTING in out, f"the printed line does not name what disappeared:\n{out}"

    def test_negative_an_ordinary_run_records_an_empty_vanished_field_and_is_otherwise_unchanged(
        self, tmp_path, capsys
    ) -> None:
        """NEGATIVE: an ordinary run -- a pre-existing directory it leaves
        alone, plus one of its own -- must read EXACTLY as it did before this
        field existed, and must not print a disappearance it did not see."""
        (tmp_path / "test-results" / _PRE_EXISTING).mkdir(parents=True)

        code = _run(tmp_path, command=["bash", "-c", f"mkdir -p test-results/{_THIS_RUNS_OWN}"])

        assert code == 0
        m = manifest.read_unchecked(str(tmp_path))
        assert m is not None
        assert m.results_dirs_vanished == (), (
            f"a run where nothing vanished claims something did: {m.results_dirs_vanished!r}"
        )
        assert m.results_dirs == (_THIS_RUNS_OWN,)
        out = capsys.readouterr().out
        assert "vanished" not in out, f"a disappearance was announced for a run where nothing disappeared:\n{out}"

    def test_the_field_defaults_to_empty_on_a_manifest_written_before_it_existed(self, tmp_path) -> None:
        """Additive, like every optional field on this record: a payload with
        no `results_dirs_vanished` key at all loads, and reads as 'this record
        does not say anything vanished' -- never as a claim that something
        did."""
        m = manifest.from_dict(
            {"run_id": "r-old", "wid": "sa-4mjo", "suites": [], "exit_code": 0, "results_dirs": [_THIS_RUNS_OWN]}
        )
        assert m is not None
        assert m.results_dirs_vanished == ()


class TestAnUnreadableSnapshotIsNotReadAsAnEmptyOne:
    def test_positive_an_eacces_on_the_snapshot_is_not_an_observation_of_emptiness(self, tmp_path, monkeypatch):
        """POSITIVE: the disease. A permission error reaching
        `test-results/` is a failure to observe, not an observation that it
        holds nothing."""
        (tmp_path / "test-results" / _PRE_EXISTING).mkdir(parents=True)

        def denied(path, *a, **kw):
            raise PermissionError(13, "Permission denied", str(path))

        monkeypatch.setattr(os, "listdir", denied)

        assert supervisor._test_results_snapshot(str(tmp_path)) is None, (
            "an unreadable test-results/ read back as an empty snapshot -- indistinguishable from a "
            "worktree that genuinely holds nothing, which is how every pre-existing directory in a "
            "reused workdir gets attributed to the current run"
        )

    def test_negative_a_missing_test_results_directory_still_reads_as_nothing_here_yet(self, tmp_path):
        """NEGATIVE: the legitimately empty case must keep degrading to an
        empty set, not to None -- a fresh workdir before its first run has
        genuinely nothing here, and that IS an observation."""
        assert supervisor._test_results_snapshot(str(tmp_path)) == frozenset()

    def test_negative_an_ordinary_directory_is_still_snapshotted_normally(self, tmp_path):
        (tmp_path / "test-results" / _PRE_EXISTING).mkdir(parents=True)
        (tmp_path / "test-results" / "a-file.json").write_text("{}\n")

        assert supervisor._test_results_snapshot(str(tmp_path)) == frozenset({_PRE_EXISTING})

    def test_positive_a_run_whose_before_snapshot_failed_attributes_nothing_to_itself(self, tmp_path, monkeypatch):
        """POSITIVE, at the level that matters: the caller. With the BEFORE
        snapshot unavailable, the run must record `results_dirs=()` rather
        than claiming the pre-existing directory it can now see is its own --
        `supervisor.run()`'s own stated convention for a failure it cannot see
        through.

        `os.listdir` is intercepted only for the FIRST call naming a
        `test-results` path (the before snapshot); every other listing in the
        process, this workdir's own included, runs untouched."""
        (tmp_path / "test-results" / _PRE_EXISTING).mkdir(parents=True)
        real = os.listdir
        seen: list[str] = []

        def flaky(path, *a, **kw):
            if str(path).endswith("test-results"):
                seen.append(str(path))
                if len(seen) == 1:
                    raise PermissionError(13, "Permission denied", str(path))
            return real(path, *a, **kw)

        monkeypatch.setattr(os, "listdir", flaky)

        _run(tmp_path, command=["bash", "-c", f"mkdir -p test-results/{_THIS_RUNS_OWN}"])

        monkeypatch.undo()
        m = manifest.read_unchecked(str(tmp_path))
        assert m is not None
        assert m.results_dirs == (), (
            f"a run whose before-snapshot was unavailable claimed directories as its own: {m.results_dirs!r}"
        )
        assert m.results_dirs_vanished == (), (
            f"a run whose before-snapshot was unavailable claimed to have witnessed a disappearance: "
            f"{m.results_dirs_vanished!r}"
        )


class TestAVanishedDirectoryReachesTheReaderNotJustTheRecord:
    """A field nobody reads is the same as no field. `reconcile()` -- what
    `cassini status`/`cassini fetch` actually print -- says so."""

    @staticmethod
    def _seed(tmp_path, monkeypatch, *, vanished: tuple[str, ...]):
        dest = tmp_path / "box" / "run"
        stamp = dest / "test-results" / _THIS_RUNS_OWN
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 1, "passed": 1, "failed": 0}}))
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        # The pull's own witness ledger is a separate mechanism with its own
        # tests; redirected to tmp so this test grades the MANIFEST's field
        # and nothing else.
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-WITNESS",
                wid="sa-4mjo",
                suites=("unit",),
                exit_code=0,
                executed=1,
                results_dirs=(_THIS_RUNS_OWN,),
                results_dirs_vanished=vanished,
            ),
        )
        return dest

    def test_positive_reconcile_names_what_the_run_says_disappeared_under_it(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = self._seed(tmp_path, monkeypatch, vanished=(_PRE_EXISTING,))

        main.reconcile(
            capabilities.observer(),
            "sa-4mjo",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-WITNESS", wid="sa-4mjo"),
        )
        err = capsys.readouterr().err

        assert "vanish" in err.lower(), f"the run's own record named a disappearance and nothing said so:\n{err}"
        assert _PRE_EXISTING in err, f"the reported disappearance does not name the directory:\n{err}"

    def test_negative_an_ordinary_run_reports_exactly_as_it_did_before(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = self._seed(tmp_path, monkeypatch, vanished=())

        main.reconcile(
            capabilities.observer(),
            "sa-4mjo",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-WITNESS", wid="sa-4mjo"),
        )
        err = capsys.readouterr().err

        assert "vanish" not in err.lower(), f"a run where nothing vanished was reported as if something had:\n{err}"
        assert "state  : finished, exit=0" in err, f"the ordinary report itself changed shape:\n{err}"
        assert "1p" in err, f"the run's own suite table no longer prints:\n{err}"
