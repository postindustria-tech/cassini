"""cassini-c5h1: `cassini test` ran the tests and handed back nothing.

WHAT WAS OBSERVED (salesagent worktree, 2026-09-04). `cassini run` syncs each
suite's report back to the client and the run stays fetchable afterwards.
`cassini test <suite>` does neither: after a slice finished, `ls test-results/`
held nothing newer than the last full run, and `cassini fetch <the slice's own
id>` answered `state: no run found for this id` once the slice's containers had
been reaped. The measured cost was three full re-runs of one suite inside
fifteen minutes, because each invocation was piped to `tail`/`grep` and thrown
away and the next question about the SAME result set had no artifact to ask.

It matters most on this exact path: the primer tells agents to prefer a narrow
slice over a full run during the edit-run loop, so the command with the worst
artifact story is the one that gets used most.

FOUR THINGS WERE MISSING, and they are the four classes below:

  1. `lifecycle.launch()` generated the run id and threw it away, so a caller
     could not name its OWN run without an identity-free poll match -- the
     shape tests/test_guards_identity_free_reads.py exists for.
  2. `main.test()` ended at `note(slice exit=rc)` + `typer.Exit(rc)` and never
     ran the reconcile tail `main.run()` already has. `reconcile()` is the ONLY
     thing that pulls artifacts client-side, so a slice synced nothing back by
     omission of one call, not for want of a mechanism.
  3. Even reached, `results.pull_reports()` pulled test-results/, coverage.json,
     htmlcov/ and manifest.json -- and a slice writes NONE of those by
     construction. Its only per-test artifact is
     `workdir/.cassini-slice-<run_id>.xml` (lifecycle.slice_report_name), and no
     leg fetched it.
  4. `resolve_target()` fell back to the FULL-RUN root when the poll could not
     show the named run, so a finished slice whose manifest was still sitting at
     `model.SLICE_ROOT/<wid>` was unreachable -- the reported "no run found for
     this id".

WHAT IS DELIBERATELY NOT DONE. The bug report's EXPECTED asks for "the same
per-suite JSON under a dated directory". A slice writes no test-results stamp
directory at all -- that absence is load-bearing in supervisor.py's slice gates
and in reconcile()'s own Kind.TEST branches (cassini-ihks) -- and pytest's JSON
report is a third-party plugin lifecycle.py deliberately refuses to inject
(every slice in a repo without it would die on "unrecognized arguments").
Pulling the junit XML the slice ALREADY writes gives the queryable client
artifact with no change to grading semantics.
"""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest
from typer.testing import CliRunner

from cassini import labels, lifecycle, main, manifest, model, profile, results, runtime, state
from cassini import launch as launch_mod
from cassini import sync as sync_mod
from cassini.labels import NS
from cassini.model import DaemonTime, Observation, PollStatus, Reading, RunState
from tests import capabilities

SLICE_RUN_ID = "run-C5H1SLICE"
FULL_RUN_ID = "run-C5H1FULL"


def _daemon_at(iso: str) -> DaemonTime:
    return DaemonTime(info={"SystemTime": iso})


def _supervisor(*, wid: str, run_id: str, workdir: str, kind: labels.Kind, running: bool, started: str) -> RunState:
    obs = Observation(
        {
            "State": {
                "Running": running,
                "StartedAt": started,
                "ExitCode": 0,
                "FinishedAt": None if running else started,
            },
            "Config": {
                "Labels": {
                    f"{NS}.owner": labels.OWNER_VALUE,
                    f"{NS}.role": labels.Role.SUPERVISOR.value,
                    f"{NS}.kind": kind.value,
                    f"{NS}.wid": wid,
                    f"{NS}.run-id": run_id,
                    f"{NS}.workdir": workdir,
                }
            },
        }
    )
    return RunState(observed_at=_daemon_at("2026-09-04T14:00:00.000000000Z"), containers=(obs,))


def _poll(runs: dict) -> PollStatus:
    return PollStatus(
        reachable=Reading.YES,
        poll_complete=Reading.YES,
        container_census=len(runs),
        observed_at=_daemon_at("2026-09-04T14:00:00.000000000Z"),
        runs=runs,
    )


def _record(run_id: str, *, kind: labels.Kind):
    """The shape `main.remote_manifest_unchecked()` actually returns -- an
    anonymous object carrying the manifest's fields, not a manifest.Manifest."""

    class _Anon:
        pass

    rec = _Anon()
    rec.run_id = run_id
    rec.wid = "sa-c5h1"
    rec.exit_code = 0
    rec.executed = 6
    rec.suites = ("unit",)
    rec.results_dirs = ()
    rec.kind = kind.value
    rec.worktree = None
    rec.branch = None
    rec.failure_excerpt = None
    return rec


def _local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
    """The ssh hop as a local shell -- same substitution
    tests/test_a_slice_record_is_not_reported_as_a_full_run.py makes."""
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)


def _copying_pull(remote: str, local: str) -> bool:
    """`sync.rsync_pull` against two LOCAL paths, so a test can assert on what
    actually landed on the client rather than on a boolean nobody copied."""
    src = remote.rstrip("/")
    if not os.path.exists(src):
        return False
    if os.path.isdir(src):
        shutil.copytree(src, local.rstrip("/"), dirs_exist_ok=True)
        return True
    os.makedirs(os.path.dirname(local) or ".", exist_ok=True)
    shutil.copy(src, local)
    return True


@pytest.fixture
def a_slice_on_a_local_box(monkeypatch, tmp_path):
    """A finished slice's own workdir on the "box" (a local directory), plus the
    client worktree its artifacts must land in."""
    dest = tmp_path / "box" / model.SLICE_ROOT.lstrip("/") / "sa-c5h1"
    dest.mkdir(parents=True)
    root = tmp_path / "worktree"
    root.mkdir()
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
    monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
    monkeypatch.setattr(results.sync, "rsync_pull", _copying_pull)
    manifest.write(
        str(dest),
        manifest.Manifest(
            run_id=SLICE_RUN_ID,
            wid="sa-c5h1",
            suites=("unit",),
            exit_code=0,
            executed=6,
            results_dirs=(),
            kind=labels.Kind.TEST.value,
        ),
    )
    (dest / lifecycle.slice_report_name(SLICE_RUN_ID)).write_text(
        '<testsuite tests="6" failures="0" errors="0" skipped="0"></testsuite>'
    )
    return dest, root


class TestLaunchHandsBackTheIdentityItStamped:
    """Gap 1. `launch()` minted `uuid.uuid4().hex` and discarded it, so the one
    process that certainly knows which run it just started -- the one that
    started it -- had to go looking for itself in a poll."""

    def test_launch_returns_the_run_id_it_gave_the_supervisor(self, monkeypatch):
        stamped = {}

        def fake_start_run(*_caps, **kw):
            stamped.update(kw)
            return "sup-c5h1"

        # start_run is stubbed wholesale below, so neither of these is reached
        # -- stubbed anyway, per tests/test_guards_push_box_copy_stub_required.
        # py's file-level rule: under CASSINI_LOCAL=1 both run REAL local
        # subprocesses against this machine's shared ~/cassini mirror, and a
        # guard that only fires once the stub is genuinely missing is a guard
        # that fires after the damage (cassini-0t68).
        monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda *a, **k: None)
        monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda *a, **k: None)
        monkeypatch.setattr(launch_mod, "start_run", fake_start_run)
        monkeypatch.setattr(launch_mod.launchstamp, "record", lambda *a, **k: None)

        got = launch_mod.launch(
            capabilities.observer(),
            capabilities.mutator(),
            kind=labels.Kind.TEST,
            wid="sa-c5h1",
            worktree="tree",
            branch=None,
            base=model.SLICE_ROOT,
            workdir=f"{model.SLICE_ROOT}/sa-c5h1",
            suites=("unit",),
            command=["pytest"],
        )

        assert got.name == "sup-c5h1", f"launch stopped handing back the supervisor's own name: {got!r}"
        assert got.run_id == stamped["run_id"], (
            f"launch stamped run {stamped['run_id']!r} onto the supervisor and told its caller {got.run_id!r} -- "
            "a caller that cannot name its own run has to guess from a poll, which is what "
            "tests/test_guards_identity_free_reads.py exists to stop"
        )


class TestTheSliceReportHasAPullLeg:
    """Gap 3. The junit XML is the ONLY per-test artifact a slice writes."""

    def test_the_named_slice_report_is_pulled(self, monkeypatch, tmp_path):
        seen: list[str] = []
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: bool(seen.append(remote)) or True)

        results.pull_reports("/srv/sa-tests/sa-c5h1", str(tmp_path), slice_report=".cassini-slice-run-X.xml")

        assert any(r.endswith(".cassini-slice-run-X.xml") for r in seen), (
            f"the slice's own junit report -- the only per-test artifact a slice writes -- has no pull leg: {seen}"
        )

    def test_nothing_extra_is_pulled_when_no_slice_report_is_named(self, monkeypatch, tmp_path):
        """Non-vacuity: a full run must not grow a leg for a file it never
        writes."""
        seen: list[str] = []
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: bool(seen.append(remote)) or True)

        results.pull_reports("/srv/sa-runs/sa-c5h1", str(tmp_path))

        assert not any(".cassini-slice-" in r for r in seen), f"a full run's pull reached for a slice report: {seen}"

    def test_the_client_side_path_is_reported_so_the_caller_can_be_told_it(self, monkeypatch, tmp_path):
        """The bug's stated minimum bar -- "at minimum print the client-side path
        of a saved report" -- needs the path to come BACK from the pull, not be
        re-derived by whoever prints it."""
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: True)

        got = results.pull_reports("/srv/sa-tests/sa-c5h1", str(tmp_path), slice_report=".cassini-slice-run-X.xml")

        assert got.slice_report == os.path.join(str(tmp_path), "test-results", ".cassini-slice-run-X.xml"), (
            f"the pull did not say where on the client it put the slice's report: {got!r}"
        )

    def test_a_slice_report_that_never_arrived_is_not_claimed_as_a_path(self, monkeypatch, tmp_path):
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: False)

        got = results.pull_reports("/srv/sa-tests/sa-c5h1", str(tmp_path), slice_report=".cassini-slice-run-X.xml")

        assert got.slice_report is None, f"a report that never landed was reported as sitting on the client: {got!r}"


class TestReconcileLandsTheSlicesReportOnTheClient:
    """Gap 3, from reconcile()'s side: the record says Kind.TEST, so the junit
    file named for THIS run is what there is to fetch."""

    def test_the_junit_report_lands_in_local_test_results(self, a_slice_on_a_local_box):
        dest, root = a_slice_on_a_local_box

        main.reconcile(
            capabilities.observer(),
            "sa-c5h1",
            str(dest),
            started=None,
            run=None,
            requested_run_id=SLICE_RUN_ID,
        )

        landed = root / "test-results" / lifecycle.slice_report_name(SLICE_RUN_ID)
        assert landed.exists(), (
            f"the slice's junit report never reached the client; {sorted(p.name for p in root.rglob('*'))}"
        )

    def test_the_client_side_path_is_printed(self, a_slice_on_a_local_box, capsys):
        dest, root = a_slice_on_a_local_box

        main.reconcile(
            capabilities.observer(), "sa-c5h1", str(dest), started=None, run=None, requested_run_id=SLICE_RUN_ID
        )
        err = capsys.readouterr().err

        assert str(root / "test-results" / lifecycle.slice_report_name(SLICE_RUN_ID)) in err, (
            f"the caller was never told where its own report is:\n{err}"
        )

    def test_it_is_named_for_the_run_so_slices_do_not_overwrite_each_other(self, a_slice_on_a_local_box):
        """A workdir is reused by every sequential slice of one worktree, which
        is why the box-side name is keyed on run_id (cassini-ksd2). The local
        copy inherits that or the client loses the same way the box did."""
        dest, root = a_slice_on_a_local_box

        main.reconcile(
            capabilities.observer(), "sa-c5h1", str(dest), started=None, run=None, requested_run_id=SLICE_RUN_ID
        )

        assert SLICE_RUN_ID in lifecycle.slice_report_name(SLICE_RUN_ID)
        assert (root / "test-results" / lifecycle.slice_report_name(SLICE_RUN_ID)).exists()


class TestTheSliceCommandReconcilesItsOwnRun:
    """Gap 2, and the trap in it. `latest_of()` deliberately prefers a LIVE full
    run over anything else in the worktree (cassini-zn0), so a tail copied
    verbatim from `run()` would reconcile -- and pull -- the wrong run whenever a
    slice finished beside an in-flight full run. That is the ordinary case here:
    the primer tells an agent to slice while a baseline run is in flight."""

    @staticmethod
    def _profile(root: str) -> profile.Profile | None:
        return profile.Profile(compose_file="docker-compose.yml", service="tests", suites={"unit": "unit"})

    @pytest.fixture
    def a_slice_beside_a_live_full_run(self, monkeypatch, tmp_path):
        root = str(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(main.repo, "repo_root", lambda: root)
        monkeypatch.setattr(main.profile, "load", self._profile)
        monkeypatch.setattr(main, "on_workload_host", lambda: False)
        monkeypatch.setattr(sync_mod, "sync_tree", lambda *a, **k: None)
        monkeypatch.setattr(main.sync_mod, "sync_tree", lambda *a, **k: None)
        monkeypatch.setattr(
            main.launch_mod, "launch", lambda *_caps, **kw: lifecycle.Launched(name="sup-c5h1", run_id=SLICE_RUN_ID)
        )
        monkeypatch.setattr(main.follow_mod, "follow_supervisor", lambda *a, **k: 0)

        wid = main.worktree_id(root)
        slice_workdir = f"{model.SLICE_ROOT}/{wid}"
        full_workdir = f"{model.RUN_ROOT}/{wid}"
        runs = {
            f"{wid}:{FULL_RUN_ID}": _supervisor(
                wid=wid,
                run_id=FULL_RUN_ID,
                workdir=full_workdir,
                kind=labels.Kind.RUN,
                running=True,
                started="2026-09-04T12:00:00.000000000Z",
            ),
            f"{wid}:{SLICE_RUN_ID}": _supervisor(
                wid=wid,
                run_id=SLICE_RUN_ID,
                workdir=slice_workdir,
                kind=labels.Kind.TEST,
                running=False,
                started="2026-09-04T13:00:00.000000000Z",
            ),
        }
        monkeypatch.setattr(state, "list_runs", lambda *a, **k: _poll(runs))
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _poll(runs))

        pulled: list[str] = []
        monkeypatch.setattr(
            main.results,
            "pull_reports",
            lambda dest, root_, **kw: (
                pulled.append(dest),
                results.PullResult(reports=False, manifest=True),
            )[1],
        )
        # Each workdir holds its OWN record; neither overwrites the other,
        # which is the fact that makes "which one did the tail read" a real
        # question rather than a cosmetic one.
        records = {
            slice_workdir: _record(SLICE_RUN_ID, kind=labels.Kind.TEST),
            full_workdir: _record(FULL_RUN_ID, kind=labels.Kind.RUN),
        }
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: records.get(dest))
        monkeypatch.setattr(
            main.results,
            "attribute",
            lambda root_, expected_id: results.Attribution(None, results.Unattributable("n/a")),
        )
        return pulled, slice_workdir, full_workdir

    def test_the_tail_pulls_the_slices_own_workdir(self, a_slice_beside_a_live_full_run):
        pulled, slice_workdir, full_workdir = a_slice_beside_a_live_full_run

        CliRunner().invoke(main.app, ["test", "unit"])

        assert pulled, "cassini test still ends without reconciling anything -- nothing was pulled at all"
        assert pulled[0] == slice_workdir, (
            f"the slice's tail pulled {pulled[0]!r}, the LIVE full run's workdir, instead of its own "
            f"({slice_workdir!r}) -- latest_of()'s live-run tie-break (cassini-zn0) applied to a caller "
            "that already knows its own run id"
        )

    def test_the_exit_code_goes_through_the_reports_own_diagnosis(self, a_slice_beside_a_live_full_run, monkeypatch):
        """The same remap `run()` and `status` already apply: a verdict
        reconcile() diagnosed must reach the one signal a script or an agent
        reads."""
        seen = {}

        def fake_exit_code(report, rc):
            seen["rc"] = rc
            return 42

        monkeypatch.setattr(main, "exit_code_for_report", fake_exit_code)

        result = CliRunner().invoke(main.app, ["test", "unit"])

        assert seen.get("rc") == 0, f"the slice's own exit code never reached exit_code_for_report: {seen}"
        assert result.exit_code == 42, f"cassini test ignored the diagnosis it had just made: {result.exit_code}"


class TestAReapedSliceIsStillFetchable:
    """Gap 4. `_dest_for(None, wid)` falls back to the FULL-RUN root, so once the
    slice's containers are reaped the manifest still sitting at
    `model.SLICE_ROOT/<wid>` becomes unreachable and reconcile reports "no run
    found for this id" -- the reported repro, exactly."""

    @pytest.fixture
    def a_reaped_slice(self, monkeypatch, tmp_path):
        wid = "sa-c5h1"
        slice_workdir = f"{model.SLICE_ROOT}/{wid}"
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
        monkeypatch.setattr(main, "worktree_id", lambda root: wid)
        monkeypatch.setattr(state, "list_runs", lambda *a, **k: _poll({}))
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _poll({}))
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        monkeypatch.setattr(main, "_note_other_runs", lambda *a, **k: None)

        record = _record(SLICE_RUN_ID, kind=labels.Kind.TEST)
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: record if dest == slice_workdir else None)
        pulled: list[str] = []
        monkeypatch.setattr(
            main.results,
            "pull_reports",
            lambda dest, root_, **kw: (
                pulled.append(dest),
                results.PullResult(reports=False, manifest=True),
            )[1],
        )
        monkeypatch.setattr(
            main.results,
            "attribute",
            lambda root, expected_id: results.Attribution(None, results.Unattributable("n/a")),
        )
        return pulled, slice_workdir, wid

    def _invoke(self, *argv) -> str:
        result = CliRunner().invoke(main.app, list(argv))
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        return result.output

    def test_fetch_finds_the_slice_at_its_own_root(self, a_reaped_slice):
        pulled, slice_workdir, wid = a_reaped_slice

        out = self._invoke("fetch", f"{wid}:{SLICE_RUN_ID}")

        assert "no run found for this id" not in out.lower(), (
            f"a finished slice whose manifest is still on the box read as a run that never existed -- "
            f"the reported repro:\n{out}"
        )
        assert pulled and pulled[0] == slice_workdir, (
            f"fetch looked in {pulled!r} for a run whose record is at {slice_workdir!r}"
        )

    def test_it_is_reported_as_the_slice_it_is(self, a_reaped_slice):
        _pulled, _slice_workdir, wid = a_reaped_slice

        out = self._invoke("fetch", f"{wid}:{SLICE_RUN_ID}").lower()

        assert "slice" in out, f"the record was reached but never rendered through the slice lens:\n{out}"

    def test_a_run_id_no_root_claims_is_still_flagged_not_invented(self, a_reaped_slice):
        """Non-vacuity, and cassini-d7v6's contract: probing the roots must not
        turn "that run is nowhere" into a confident answer about some other
        run."""
        _pulled, _slice_workdir, wid = a_reaped_slice

        out = self._invoke("fetch", f"{wid}:run-NOSUCHC5H1").lower()

        assert "no run found for this id" in out or "subject changed" in out or "mismatch" in out, (
            f"a run id nothing on the box names was answered as though it had been found:\n{out}"
        )
