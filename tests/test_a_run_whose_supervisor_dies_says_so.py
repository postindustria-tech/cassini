"""cassini-cuhw: a run whose supervisor was killed mid-run left `cassini
status` saying "no confirmed run identity", which tells the reader nothing.

WHAT WAS ACTUALLY OBSERVED (worker-a-vm, salesagent slot sa-ef9a3fcb, run
faddb7f4, 2026-11-21). The run's UI suite hung for about six hours, the
supervisor outlived its 6h TTL, and the next reap removed it with `docker rm
-f`, a SIGKILL. A killed process runs none of its own code, and the run's only
record (manifest.json) is written after the command returns, so nothing about
this run survived. `cassini status` then reported the slot's PREDECESSOR's
record as "finished" and added "no confirmed run identity to attribute local
test-results/ to", without saying a run had started at all.

The owner's ruling (2026-11-22) keeps the cassini side diagnostic: the
supervisor writes a separate "run started" marker (run id, wid, start time,
NOT manifest.json) before its command starts, so the reader can say plainly
that this run started and its supervisor died before writing a record.
manifest.json's meaning does not change, and a marker is never read as a
finished run. The reader matches on the marker's run id, never on timing or on
a file merely existing (bd memory cassini-shared-directory-no-ownership-marker).

Driven through the real supervisor.run(), killed with a real SIGKILL in a
forked child, then read back through main.reconcile(): what the supervisor
leaves behind is what `cassini status` says.
"""

from __future__ import annotations

import os
import signal
import warnings

import pytest

from cassini import lifecycle, main, manifest, model, results, runtime, slices, supervisor
from cassini.labels import NS
from tests import capabilities
from tests.test_a_slice_record_is_not_reported_as_a_full_run import _finished_run, _local_run_remote
from tests.test_model import daemon_at

WID = "sa-cuhw"
RUN_ID = "faddb7f4cuhw0000"
EARLIER = "run-EARLIER-cuhw"


def _live_run(*, run_id: str, wid: str) -> model.RunState:
    """A supervisor the daemon still reports running."""
    obs = model.Observation(
        {
            "State": {"Running": True, "StartedAt": "2026-11-21T02:09:00.000000000Z", "ExitCode": 0},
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
    return model.RunState(observed_at=daemon_at("2026-11-21T02:10:00.000000000Z"), containers=(obs,))


def _sigkill_mid_run(workdir: str, *, slice_suite: str | None = None) -> None:
    """Run supervisor.run() in a forked child and SIGKILL that child while its
    command is in flight. That is what the reaper's `docker rm -f` does to a
    supervisor: no handler, no `finally`, nothing after the kill runs.

    A full run kills its supervisor from inside its own command (`$PPID` is the
    supervisor process, since `_tee_command()` runs the command directly). A
    slice kills it from the call that would otherwise wait on the slice's
    tests container."""
    with warnings.catch_warnings():
        # Python warns that fork() in a multi-threaded process may deadlock.
        # The child only runs supervisor.run() and is killed or _exit()s.
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:  # pragma: no cover -- the child never returns to pytest
        try:
            if slice_suite:

                def killed_while_the_slice_runs(*_caps, **kw):
                    os.kill(os.getpid(), signal.SIGKILL)

                slices.run_slice_supervised = killed_while_the_slice_runs
                command = ["pytest", "tests/bdd"]
            else:
                command = [
                    "bash",
                    "-c",
                    "mkdir -p test-results/innet_211126_0209 && echo '{}' > test-results/innet_211126_0209/meta.json "
                    "&& echo 'tox: bdd_e2e running' && kill -KILL $PPID",
                ]
            supervisor.run(
                observer=capabilities.observer(),
                mutator=capabilities.mutator(),
                run_id=RUN_ID,
                wid=WID,
                base=workdir,
                workdir=workdir,
                suites=("bdd",) if slice_suite else (),
                command=command,
                slice_suite=slice_suite,
                needs_db=False,
            )
        finally:
            os._exit(70)
    _pid, status = os.waitpid(pid, 0)
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGKILL, (
        f"the supervisor was meant to die by SIGKILL mid-run and did not (wait status {status}); "
        "the test is not exercising the incident"
    )


@pytest.fixture
def a_box(monkeypatch, tmp_path):
    """A box directory and a client worktree, with reconcile()'s remote reads
    served from local paths."""
    dest = tmp_path / "box"
    dest.mkdir()
    root = tmp_path / "worktree"
    root.mkdir()
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
    monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
    monkeypatch.setattr(runtime, "_run_remote", _local_run_remote, raising=False)
    monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: remote.endswith(manifest.MANIFEST_NAME))
    # A bare `cassini status <wid>` whose supervisor container is gone asks the
    # daemon whether anything of the worktree is live, and nothing is.
    monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
    return dest


def _a_predecessor_finished_here(dest) -> None:
    """The slot's previous run, which wrote its record and finished green.
    This is the record the incident's `cassini status` reported as current."""
    manifest.write(
        str(dest),
        manifest.Manifest(run_id=EARLIER, wid=WID, suites=(), exit_code=0, kind="run", executed=12),
    )


def _status(dest, capsys, **kw):
    capsys.readouterr()
    report = main.reconcile(capabilities.observer(), WID, str(dest), started=None, **kw)
    return report, capsys.readouterr().err


class TestTheKilledRunIsNamedAsStartedWithNoRecord:
    def test_the_supervisor_leaves_its_marker_but_no_record(self, a_box):
        _a_predecessor_finished_here(a_box)
        _sigkill_mid_run(str(a_box))

        left = manifest.read_unchecked(str(a_box))
        assert left is not None and left.run_id == EARLIER, (
            f"a supervisor killed mid-command cannot have written a record of its own, yet one is here: {left!r}"
        )

    def test_a_bare_status_says_the_run_started_and_its_supervisor_died(self, a_box, capsys):
        _a_predecessor_finished_here(a_box)
        _sigkill_mid_run(str(a_box))

        report, err = _status(a_box, capsys, run=None)

        assert RUN_ID in err, f"the run that started and died is never named:\n{err}"
        assert "started" in err and "died before" in err, (
            f"the reader is not told the run started and its supervisor died before writing a record:\n{err}"
        )
        assert "no confirmed run identity" not in err, f"the uninformative line is still the answer:\n{err}"
        assert report.state is main.ReconcileState.UNKNOWN, report
        assert report.run_id == RUN_ID, report
        assert report.exit_code is None and report.outcome is None, (
            f"the predecessor's verdict was reported as the killed run's: {report!r}"
        )

    def test_naming_the_run_says_the_same(self, a_box, capsys):
        _a_predecessor_finished_here(a_box)
        _sigkill_mid_run(str(a_box))

        report, err = _status(a_box, capsys, run=None, requested_run_id=RUN_ID)

        assert "died before" in err and RUN_ID in err, err
        assert report.state is main.ReconcileState.UNKNOWN and report.run_id == RUN_ID, report
        assert report.exit_code is None, report

    def test_it_says_where_the_runs_own_output_is(self, a_box, capsys):
        """The reports are lost to cassini, so the account points at what is
        left: the run's own tee'd log, and where its runner writes results."""
        _a_predecessor_finished_here(a_box)
        _sigkill_mid_run(str(a_box))

        _report, err = _status(a_box, capsys, run=None)

        assert supervisor.supervisor_log_name(RUN_ID) in err, f"the run's own surviving log is not named:\n{err}"
        assert "tox: bdd_e2e running" in err, f"the log's last words are not shown as evidence:\n{err}"
        assert "test-results" in err, f"where the runner's own results go is not named:\n{err}"

    def test_with_no_predecessor_at_all_it_still_says_so(self, a_box, capsys):
        """The first run of a slot: no manifest.json at all. That used to be
        'no run found for this id', for a run that plainly existed."""
        _sigkill_mid_run(str(a_box))

        report, err = _status(a_box, capsys, run=None)

        assert "died before" in err and RUN_ID in err, err
        assert "no run found" not in err, err
        assert report.run_id == RUN_ID, report

    def test_a_killed_slice_says_so_and_names_its_junit_report(self, a_box, capsys):
        _a_predecessor_finished_here(a_box)
        _sigkill_mid_run(str(a_box), slice_suite="bdd")

        report, err = _status(a_box, capsys, run=None, requested_run_id=RUN_ID)

        assert "died before" in err and RUN_ID in err, err
        assert lifecycle.slice_report_name(RUN_ID) in err, f"the slice's own junit report path is not named:\n{err}"
        assert report.exit_code is None, report


class TestTheMarkerIsNeverReadAsAFinishedRun:
    """manifest.json's meaning does not change, and the marker must never pass
    for one."""

    def test_a_marker_alone_is_no_manifest(self, a_box):
        _sigkill_mid_run(str(a_box))

        assert manifest.read_unchecked(str(a_box)) is None, "the run-started marker was read as a run's record"
        with pytest.raises(manifest.ManifestMissing):
            manifest.read_verified(str(a_box), expected_run_id=RUN_ID)

    def test_a_marker_alone_never_reads_as_finished(self, a_box, capsys):
        _sigkill_mid_run(str(a_box))

        report, err = _status(a_box, capsys, run=None)

        assert report.state is not main.ReconcileState.FINISHED, report
        assert "finished" not in err.lower(), err


class TestEveryOtherRunKeepsItsOwnReading:
    """Non-vacuity. The marker speaks only about the run it names, and only
    when that run has no record."""

    def test_a_run_that_finished_reads_exactly_as_before(self, a_box, capsys):
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id=RUN_ID,
            wid=WID,
            base=str(a_box),
            workdir=str(a_box),
            suites=(),
            command=["bash", "-c", "mkdir -p test-results/innet_211126_0300 && echo ok"],
        )

        report, err = _status(a_box, capsys, run=_finished_run(run_id=RUN_ID, wid=WID))

        assert report.state is main.ReconcileState.FINISHED, report
        assert "died before" not in err, f"a run that wrote its record was called dead:\n{err}"

    def test_a_live_run_with_no_record_yet_is_not_called_dead(self, a_box, capsys):
        _a_predecessor_finished_here(a_box)
        _sigkill_mid_run(str(a_box))

        report, err = _status(a_box, capsys, run=_live_run(run_id=RUN_ID, wid=WID))

        assert report.state is main.ReconcileState.RUNNING, report
        assert "died before" not in err, err

    def test_a_question_about_a_different_run_gets_no_claim_about_this_one(self, a_box, capsys):
        """Asked about run X while the marker names RUN_ID: the marker says
        nothing about X, so the existing mismatch account stands."""
        _a_predecessor_finished_here(a_box)
        _sigkill_mid_run(str(a_box))

        _report, err = _status(a_box, capsys, run=None, requested_run_id="run-SOMEONE-ELSE")

        assert "died before" not in err, f"the marker's run was reported in answer to a question about another:\n{err}"
        assert RUN_ID not in err, err

    def test_a_run_whose_record_was_displaced_is_not_called_dead(self, a_box, capsys):
        """Two runs in one workdir can finish out of order (concurrent slices
        of one worktree). The marker then names the later STARTER, whose own
        record was overwritten by a slower sibling and preserved as displaced.
        That run wrote a record; it did not die."""
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id=RUN_ID,
            wid=WID,
            base=str(a_box),
            workdir=str(a_box),
            suites=(),
            command=["bash", "-c", "mkdir -p test-results/innet_211126_0400 && echo ok"],
        )
        manifest.write(str(a_box), manifest.Manifest(run_id=EARLIER, wid=WID, suites=(), exit_code=0, kind="run"))

        _report, err = _status(a_box, capsys, run=None)

        assert "died before" not in err, f"a run whose record exists (displaced) was called dead:\n{err}"


class TestStatusFindsAKilledSliceAtItsOwnRoot:
    """`cassini status <wid>:<run_id>` for a run the poll can no longer show
    looks for the workdir whose record names that run (main._root_holding,
    cassini-c5h1). A killed slice wrote no record, so the lookup fell back to
    the FULL-RUN root and never saw the slice root, where the marker is."""

    def test_status_names_the_killed_slice(self, monkeypatch, tmp_path):
        run_root = tmp_path / "srv" / "sa-runs"
        slice_root = tmp_path / "srv" / "sa-tests"
        (run_root / WID).mkdir(parents=True)
        slice_workdir = slice_root / WID
        slice_workdir.mkdir(parents=True)
        monkeypatch.setenv(model.BASE_ENV, str(run_root))
        monkeypatch.setattr(model, "SLICE_ROOT", str(slice_root))

        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        monkeypatch.setattr(main, "worktree_id", lambda root_: WID)
        monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: False)
        empty = model.PollStatus(
            reachable=model.Reading.YES,
            poll_complete=model.Reading.YES,
            container_census=0,
            observed_at=daemon_at("2026-11-21T08:00:00.000000000Z"),
            runs={},
        )
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: empty)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)

        _sigkill_mid_run(str(slice_workdir), slice_suite="bdd")

        from typer.testing import CliRunner

        result = CliRunner().invoke(main.app, ["status", "--json", f"{WID}:{RUN_ID}"])
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception

        assert str(slice_workdir) in result.output, (
            f"status looked somewhere other than the killed slice's own workdir:\n{result.output}"
        )
        assert "died before" in result.output and RUN_ID in result.output, result.output
