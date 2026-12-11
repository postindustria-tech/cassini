"""cassini-jwj0: sync_tree()'s default prune must not be limited to what the
PREVIOUS sync's manifest happened to record.

Before this fix, `sync_tree()`'s default (`clean=False`) computed `stale` as the
set difference between the PREVIOUS sync's manifest and the current file list --
an INCREMENTAL, chain-dependent mechanism that can only ever detect a file that
was present in last time's manifest and is absent from this time's list. It
structurally cannot detect or clean drift that entered the box any other way: a
gap before the manifest mechanism existed, a manual/bypass rsync (proven to have
happened once, for the OTHER sync path, in cassini-03k.36), or -- the case this
file exercises -- a destination directory whose very FIRST manifest postdates
content already sitting there. `worktree_id()` reuses the SAME box directory for
a worktree's entire lifetime, so that gap is PERMANENT under the old default:
cassini-jwj0 found it live -- a file `git rm`'d locally still existed on the box,
and a guard test that correctly failed against it locally kept passing against
the stale box copy, which means a green `cassini test`/`cassini run` was not
trustworthy evidence about the local tree.

`sync.push_box_copy()` already proves the fix pattern -- a real, unconditional
mirror -- for cassini's OWN source (cassini-03k.36's own lesson: "the drift is
not an event -- it recurs on every commit"). This file pins the same guarantee
for the worktree-under-test path `cassini test`/`cassini run` actually use, via
`sync_tree()`'s real DEFAULT (no explicit `clean=` kwarg) -- not a directly
selected `--clean` flag, because the defect was in the default, not in whether
`--clean` worked.

Why this is a LIVE-behavior proof, not a mock of the diff logic: `CASSINI_LOCAL=1`
makes `runtime.on_workload_host()` True, which collapses every "remote" hop
`sync_tree()` makes -- rsync's transport, `ssh()`, `scp_bytes()`, `run_remote()`
-- to real LOCAL subprocess calls (`runtime.run_remote`'s own docstring: "this
collapses to local exec with zero call-site changes"). So this test runs the
REAL rsync/bash/find pipeline `sync_tree()` uses in production, against real
files on disk standing in for "the box", and asserts on the actual filesystem
afterward -- a genuine external-side-effect proof, without touching the shared
remote box or the shared Docker daemon.

Used to also need a `reset_context_prune_cache` fixture: `run_remote()` pins
`DOCKER_HOST` on every call via `docker_env()`, which on the
`on_workload_host()==True` branch used to call
`_prune_self_referential_context()` -- an uncached real `docker context
inspect`/`rm`. That function (and the docker context mechanism it guarded) is
deleted by the identity roadmap's step 2 (cassini-i388): `docker_env()`'s
on-box branch is now pure in-memory environment manipulation, zero subprocess
calls, so this file already stays off the shared Docker daemon with nothing
extra to pin.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from cassini import labels, lifecycle, manifest, model, runtime, supervisor, sync
from cassini import launch as launch_mod
from tests import capabilities, conftest


def _make_repo(root: Path, *, files: tuple[str, ...] = ()) -> Path:
    """A real git repo with `files` committed. Real `git`, because sync_tree()'s
    own git_manifest()/gitignored() calls shell out to it -- a stubbed repo would
    prove nothing about what actually gets pushed and pruned."""
    root.mkdir(parents=True, exist_ok=True)
    for rel in files:
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("content\n")
    git_env = conftest.scrubbed_git_env()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=git_env)
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=root, check=True, env=git_env)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=git_env)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=root,
        check=True,
        env=git_env,
    )
    return root


class TestSyncTreeDefaultsToTheFullSweep:
    def test_a_file_absent_from_every_manifest_is_removed_by_a_default_sync(self, tmp_path, monkeypatch):
        """The exact drift class cassini-jwj0 found live: a destination whose
        first-ever manifest postdates content already sitting there -- no
        manifest exists yet for `wid`. The old default (clean=False) treated an
        absent manifest as "nothing to prune" and left the stale file forever."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        assert runtime.on_workload_host() is True, "test setup: CASSINI_LOCAL=1 must force the local branch"

        root = _make_repo(tmp_path / "repo", files=("kept/a.py",))
        base = tmp_path / "box"
        wid = "sa-jwj0test"
        dest = base / wid
        dest.mkdir(parents=True)
        stale = dest / "legacy" / "old_blocklist.py"
        stale.parent.mkdir(parents=True)
        stale.write_text("STALE -- not in the current worktree's tracked set\n")

        # DEFAULT flags only -- no explicit clean=, exactly what `cassini test`/
        # `cassini run` call.
        sync.sync_tree(str(root), str(base), wid)

        assert not stale.exists(), (
            "sync_tree()'s DEFAULT call left a file on the box that is not in the "
            "current worktree's tracked set -- this is cassini-jwj0's exact defect"
        )
        assert (dest / "kept" / "a.py").exists(), "the real rsync push did not land the tracked file"

    def test_no_clean_reproduces_the_old_incremental_only_gap(self, tmp_path, monkeypatch):
        """Documents WHY the default had to change: clean=False, still available
        as an explicit opt-out (`cassini sync --no-clean`), cannot see drift that
        entered outside the manifest chain -- pinned here so a future change to
        the default cannot quietly also change what clean=False itself does."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")

        root = _make_repo(tmp_path / "repo", files=("kept/a.py",))
        base = tmp_path / "box"
        wid = "sa-jwj0test-noclean"
        dest = base / wid
        dest.mkdir(parents=True)
        stale = dest / "legacy" / "old_blocklist.py"
        stale.parent.mkdir(parents=True)
        stale.write_text("STALE -- not in the current worktree's tracked set\n")

        sync.sync_tree(str(root), str(base), wid, clean=False)

        assert stale.exists(), (
            "clean=False is documented as unable to see this drift -- if it now "
            "removes the file too, sync_tree()'s docstring claim about it is stale"
        )
        assert (dest / "kept" / "a.py").exists(), "the real rsync push did not land the tracked file"


class TestSyncTreeProtectsRunStateFilesFromItsOwnSweep:
    """cassini-5j42: the full sweep this file's own class above pins must NOT
    catch the run-state files cassini itself writes into the SAME mirror root.

    `CLEAN_PROTECT_NAMES` used to be empty under a comment claiming "nothing
    writes run-state files any more" -- false. `manifest.write(workdir, ...)`
    (supervisor.py) puts `manifest.json` at exactly the mirror root
    `sync_tree()` sweeps, and it is not gitignored by a typical target repo
    (results.py's own cassini-qnur note). So the very NEXT launch on the same
    worktree -- which reuses the SAME box directory for the worktree's entire
    lifetime -- swept away the PREVIOUS run's manifest, destroying the sole
    identity-verified record cassini-8aob made of what that run did. Same
    mechanism, same fix, for the slice junit reports
    (lifecycle.slice_report_name(run_id)), the other files cassini writes
    directly into that root (a slice's --junitxml target).

    cassini-ksd2 made that second name run-scoped, so the protection is a
    rule over the run id in the name (cassini-3y1j) rather than an exact name,
    and there is no single literal left to compare. The drift check the old
    comment promised still happens here, one level up: these tests place a
    report at the name `lifecycle.slice_report_name()` really produces for a
    run id the real `launch()` minted, and sync.py decides on its own literals
    -- so the two spellings parting company fails this file rather than
    silently un-protecting every report.
    """

    def test_a_previous_runs_manifest_survives_the_next_launchs_full_sweep(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        assert runtime.on_workload_host() is True, "test setup: CASSINI_LOCAL=1 must force the local branch"

        root = _make_repo(tmp_path / "repo", files=("kept/a.py",))
        base = tmp_path / "box"
        wid = "sa-5j42test"
        dest = base / wid
        dest.mkdir(parents=True)
        # Stands in for supervisor.py's manifest.write(workdir, ...) from a
        # run that already finished on this same box directory -- untracked
        # by the local worktree's git manifest, same as the real file.
        prior_manifest = dest / manifest.MANIFEST_NAME
        prior_manifest.write_text('{"run_id": "prior-run"}\n')

        # The SECOND launch on the same worktree: this is the call that
        # triggers sync_tree()'s full sweep against a mirror root that
        # already holds the first run's manifest.
        sync.sync_tree(str(root), str(base), wid)

        assert prior_manifest.exists(), (
            "sync_tree()'s full sweep deleted the PREVIOUS run's manifest.json -- "
            "this is cassini-5j42: the sole attribution record cassini-8aob made "
            "authoritative does not survive the very next launch on this worktree"
        )
        assert (dest / "kept" / "a.py").exists(), "the real rsync push did not land the tracked file"

    def test_a_live_slices_junit_report_survives_a_sibling_launchs_full_sweep(self, tmp_path, monkeypatch):
        live_run = _launched_run_id(monkeypatch, "sa-5j42test-slice")
        monkeypatch.setenv("CASSINI_LOCAL", "1")

        root = _make_repo(tmp_path / "repo", files=("kept/a.py",))
        base = tmp_path / "box"
        wid = "sa-5j42test-slice"
        dest = base / wid
        dest.mkdir(parents=True)
        # Stands in for pytest's --junitxml={workdir}/<this run's report> output
        # from a slice still in flight on this same mirror root. Named by the
        # REAL production function, so sync.py's own literals and
        # lifecycle.slice_report_name() cannot drift apart unnoticed.
        live_report = dest / lifecycle.slice_report_name(live_run)
        live_report.write_text("<testsuite />\n")

        sync.sync_tree(str(root), str(base), wid)

        assert live_report.exists(), (
            f"sync_tree()'s full sweep deleted a slice's {live_report.name} report -- "
            "a concurrent launch on the same worktree can now force a false "
            "'collected 0, executed 0' red on an otherwise-fine sibling slice"
        )
        assert (dest / "kept" / "a.py").exists(), "the real rsync push did not land the tracked file"

    def test_a_previous_slices_report_is_protected_too_not_just_the_newest(self, tmp_path, monkeypatch):
        """cassini-ksd2: the protection is a FAMILY, not one name.

        Once the report is keyed on run_id, several can sit in one mirror root
        at once -- that is the whole point, and it is what lets two slices of a
        worktree be in flight together. A rule that spared only some of them
        would delete a live sibling's report exactly as the un-protected version
        did, just less often.
        """
        run_ids = [_launched_run_id(monkeypatch, "sa-ksd2test-slices") for _ in range(2)]
        monkeypatch.setenv("CASSINI_LOCAL", "1")

        root = _make_repo(tmp_path / "repo", files=("kept/a.py",))
        base = tmp_path / "box"
        wid = "sa-ksd2test-slices"
        dest = base / wid
        dest.mkdir(parents=True)
        reports = [dest / lifecycle.slice_report_name(rid) for rid in run_ids]
        for report in reports:
            report.write_text("<testsuite />\n")

        sync.sync_tree(str(root), str(base), wid)

        assert [r for r in reports if not r.exists()] == [], (
            "sync_tree()'s full sweep deleted a slice report it must spare; with run-scoped "
            "names, more than one can legitimately be live in this root at the same time"
        )

    def test_the_preserved_displaced_manifests_survive_the_next_launchs_full_sweep(self, tmp_path, monkeypatch):
        """cassini-98i4 leg A's required companion, and the reason it is not
        optional: `manifest-displaced-<run_id>.json` is a cassini-invented
        name a target repo's own .gitignore has no reason to know about, so
        `repo.gitignored()` never spares it. Unprotected, the very next launch
        that reuses this worktree's box directory deletes the record that was
        just preserved -- cassini-5j42's exact mechanism, on the one file that
        exists because the ORIGINAL record was already destroyed once.

        Named by the REAL production function, so sync.py's own rule and
        manifest.displaced_name() cannot drift apart unnoticed.
        """
        run_ids = [_launched_run_id(monkeypatch, "sa-98i4test") for _ in range(2)]
        monkeypatch.setenv("CASSINI_LOCAL", "1")

        root = _make_repo(tmp_path / "repo", files=("kept/a.py",))
        base = tmp_path / "box"
        wid = "sa-98i4test"
        dest = base / wid
        dest.mkdir(parents=True)
        preserved = [dest / manifest.displaced_name(rid) for rid in run_ids]
        for record in preserved:
            record.write_text('{"run_id": "displaced-run", "displaced_by": "later-run"}\n')

        sync.sync_tree(str(root), str(base), wid)

        assert [p for p in preserved if not p.exists()] == [], (
            "sync_tree()'s full sweep deleted a preserved displaced-run manifest -- the ONE "
            "surviving record of a run whose own manifest.json was already overwritten "
            "(cassini-98i4 leg A, destroyed by cassini-5j42's mechanism)"
        )
        assert (dest / "kept" / "a.py").exists(), "the real rsync push did not land the tracked file"

    def test_a_dead_runs_run_started_marker_survives_the_next_launchs_full_sweep(self, tmp_path, monkeypatch):
        """cassini-9nau: the run-started marker (cassini-cuhw) is the ONE record
        a run whose supervisor was killed mid-command leaves behind, and it sits
        in the same mirror root the next launch sweeps. `run-started.json` is a
        cassini-invented name no target repo gitignores, so unprotected, the
        next launch deletes the dead run's diagnosis before its own supervisor
        has written a new marker; if that launch then fails early, `cassini
        status` can no longer say the dead run started and lost its reports.

        Written by the REAL production writer, so the name sync.py spares and
        the name the supervisor writes cannot drift apart unnoticed. The stale
        files beside it prove the sweep still ran: protecting the marker must
        not turn the sweep off.
        """
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        assert runtime.on_workload_host() is True, "test setup: CASSINI_LOCAL=1 must force the local branch"

        root = _make_repo(tmp_path / "repo", files=("kept/a.py",))
        base = tmp_path / "box"
        wid = "sa-9nautest"
        dest = base / wid
        dest.mkdir(parents=True)
        manifest.write_run_started(
            str(dest),
            manifest.RunStarted(run_id="dead-run", wid=wid, started_at="2026-11-21T02:09:00Z", suites=("ui",)),
        )
        marker = Path(manifest.run_started_path_for(str(dest)))
        written = marker.read_bytes()
        stale = [dest / "stale-notes.txt", dest / "legacy" / "old_blocklist.py"]
        for path in stale:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("STALE -- not in the current worktree's tracked set\n")

        sync.sync_tree(str(root), str(base), wid)

        assert marker.exists(), (
            "sync_tree()'s full sweep deleted the dead run's run-started.json -- the next launch "
            "erased the only record that the run started and its supervisor died (cassini-9nau)"
        )
        assert marker.read_bytes() == written, "the sweep must leave the marker as the dead run wrote it"
        assert [p for p in stale if p.exists()] == [], (
            "the full sweep spared a stale file it must remove -- protecting the marker turned the sweep off"
        )
        assert (dest / "kept" / "a.py").exists(), "the real rsync push did not land the tracked file"


def _launched_run_id(monkeypatch, wid: str) -> str:
    """A run id minted by the real `lifecycle.launch()`, the one place run ids
    come from, so the names below carry the id a real run's files carry.

    `start_run` is stubbed: it would start a supervisor on the shared daemon,
    and only the minted id matters here. `push_box_copy` and `remote_preflight`
    are stubbed per tests/test_guards_push_box_copy_stub_required.py, because
    under CASSINI_LOCAL=1 they run real local subprocesses against this
    machine's shared ~/cassini mirror.
    """
    stamped: dict[str, object] = {}

    def start_run(*_caps, **kw):
        stamped.update(kw)
        return f"sup-{wid}"

    monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda *a, **k: None)
    monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda *a, **k: None)
    monkeypatch.setattr(launch_mod, "start_run", start_run)
    monkeypatch.setattr(launch_mod.launchstamp, "record", lambda *a, **k: None)
    got = launch_mod.launch(
        capabilities.observer(),
        capabilities.mutator(),
        kind=labels.Kind.RUN,
        wid=wid,
        worktree="tree",
        branch=None,
        base=model.SLICE_ROOT,
        workdir=f"{model.SLICE_ROOT}/{wid}",
        suites=("unit",),
        command=["true"],
    )
    assert got.run_id == stamped["run_id"], "test setup: launch() must hand back the id it gave the supervisor"
    return got.run_id


class TestSyncTreeKeepsTheSupervisorsLogs:
    """cassini-p1dx: the supervisor writes three cassini-invented files into the
    mirror root the next launch sweeps: the run's own log
    (`supervisor.supervisor_log_name(run_id)`), the latest-run pointer
    (`supervisor.SUPERVISOR_LOG_NAME`, a symlink) and, after a failure that
    names a missing image, the image-events window. No target repository has a
    reason to gitignore them, and the repository below has no `*.log` rule, so
    nothing but cassini's own protection can spare them.

    Every name comes from the real supervisor functions and every run id from
    the real `lifecycle.launch()`, so the names sync.py spares and the names a
    run writes cannot drift apart unnoticed.
    """

    def test_a_runs_logs_survive_the_next_launchs_full_sweep(self, tmp_path, monkeypatch):
        """Both a dead run's logs and a live sibling's: the sweep runs on every
        launch, before that launch's own command starts, so a sibling launch of
        the same worktree sweeps a root where another run is still teeing."""
        dead = _launched_run_id(monkeypatch, "sa-p1dxtest")
        live = _launched_run_id(monkeypatch, "sa-p1dxtest")
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        assert runtime.on_workload_host() is True, "test setup: CASSINI_LOCAL=1 must force the local branch"

        root = _make_repo(tmp_path / "repo", files=("kept/a.py",))
        base = tmp_path / "box"
        wid = "sa-p1dxtest"
        dest = base / wid
        dest.mkdir(parents=True)
        logs = {
            dest / supervisor.supervisor_log_name(dead): f"[supervisor] log for run {dead}\n",
            dest / supervisor.image_events_log_name(dead): "image untag sa-p1dxtest-app\n",
            dest / supervisor.supervisor_log_name(live): f"[supervisor] log for run {live}\n",
        }
        for path, text in logs.items():
            path.write_text(text)
        supervisor._update_latest_log_symlink(str(dest), supervisor.supervisor_log_name(live))
        pointer = dest / supervisor.SUPERVISOR_LOG_NAME
        assert pointer.is_symlink(), "test setup: the real pointer writer must have made the symlink"
        stale = [dest / "stale-notes.txt", dest / "legacy" / "old_blocklist.py"]
        for path in stale:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("STALE -- not in the current worktree's tracked set\n")

        sync.sync_tree(str(root), str(base), wid)

        lost = sorted(p.name for p in logs if not p.exists())
        assert lost == [], (
            f"sync_tree()'s full sweep deleted {lost}: a run's own log, the file `cassini status` "
            "points at when its supervisor died, does not survive the next launch (cassini-p1dx)"
        )
        assert {p: p.read_text() for p in logs} == logs, "the sweep must leave each log as its run wrote it"
        assert pointer.is_symlink(), "sync_tree()'s full sweep deleted the latest-run pointer (cassini-p1dx)"
        assert os.readlink(pointer) == supervisor.supervisor_log_name(live), "the sweep must not move the pointer"
        assert [p for p in stale if p.exists()] == [], (
            "the full sweep spared a stale file it must remove -- protecting the logs turned the sweep off"
        )
        assert (dest / "kept" / "a.py").exists(), "the real rsync push did not land the tracked file"

    def test_a_file_that_only_resembles_a_runs_log_is_still_swept(self, tmp_path, monkeypatch):
        """The other direction. The protection is a pattern, because each name
        carries a run id; it must spare exactly the names a run writes, at the
        mirror root, and nothing a repository or an older sync left there."""
        run_id = _launched_run_id(monkeypatch, "sa-p1dxtest-near")
        monkeypatch.setenv("CASSINI_LOCAL", "1")

        root = _make_repo(tmp_path / "repo", files=("kept/a.py",))
        base = tmp_path / "box"
        wid = "sa-p1dxtest-near"
        dest = base / wid
        dest.mkdir(parents=True)
        run_log = supervisor.supervisor_log_name(run_id)
        events_log = supervisor.image_events_log_name(run_id)
        lookalikes = [
            ".cassini-supervisor-notarunid.log",
            # 32 characters, one not hex. Not an upper-case id: this Mac's
            # file system folds case, so that file would BE the real log.
            f".cassini-supervisor-{run_id[:-1]}g.log",
            f".cassini-image-events-{run_id[:-1]}.log",
            f".cassini-supervisor-{run_id}{run_id}.log",
            f"{run_log}.orig",
            f"{supervisor.SUPERVISOR_LOG_NAME}.tmp-4242",
            f"{supervisor.SUPERVISOR_LOG_NAME}.orig",
            f"nested/{run_log}",
            f"nested/{events_log}",
            f"nested/{supervisor.SUPERVISOR_LOG_NAME}",
            f".cassini-supervisor-{run_id}/notes.log",
            f".cassini-image-events-{run_id}/notes.log",
            ".cassini-image-events-.log",
        ]
        for rel in lookalikes:
            path = dest / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("STALE -- not a file any run wrote\n")
        (dest / run_log).write_text(f"[supervisor] log for run {run_id}\n")

        sync.sync_tree(str(root), str(base), wid)

        assert sorted(rel for rel in lookalikes if (dest / rel).exists()) == [], (
            "the full sweep spared a file that only resembles a run's log; the protection must "
            "match the names a run writes at the mirror root, not anything with the same prefix"
        )
        assert (dest / run_log).exists(), "test control: the real run log beside the lookalikes must survive"


# Every per-run file a run writes into the mirror root, named by the real
# function that names it. The sweep spares all four by one rule, so the tests
# below run over all four rather than one kind at a time.
PER_RUN_NAMES = {
    "slice report": lifecycle.slice_report_name,
    "displaced manifest": manifest.displaced_name,
    "supervisor log": supervisor.supervisor_log_name,
    "image-events log": supervisor.image_events_log_name,
}


class TestSyncTreeSparesEveryPerRunFileByItsRunId:
    """cassini-3y1j: the clean-up spares a per-run file only when its whole
    name carries a real run id, in the shape `lifecycle.launch()` mints, at the
    top of the mirror root. The slice-report and displaced-manifest rules used
    to check only a name's start and end, so they also spared files no run
    wrote, such as a file inside a directory named like a slice report.

    Every run id comes from the real `launch()`, every name from the real
    function that names the file, and the displaced manifests from the real
    `manifest.write()`, so the names the sweep spares and the names a run writes
    cannot drift apart unnoticed.
    """

    def test_every_per_run_file_a_real_run_writes_survives_the_next_launchs_full_sweep(self, tmp_path, monkeypatch):
        wid = "sa-3y1jtest"
        first, second, third = (_launched_run_id(monkeypatch, wid) for _ in range(3))
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        assert runtime.on_workload_host() is True, "test setup: CASSINI_LOCAL=1 must force the local branch"

        root = _make_repo(tmp_path / "repo", files=("kept/a.py",))
        base = tmp_path / "box"
        dest = base / wid
        dest.mkdir(parents=True)
        # Three runs of one worktree, each writing its record over the one
        # before: the real writer preserves the two it displaces.
        for run_id in (first, second, third):
            manifest.write(str(dest), manifest.Manifest(run_id=run_id, wid=wid, suites=("unit",), exit_code=0))
        displaced = sorted(p.name for p in dest.glob(f"{manifest.MANIFEST_DISPLACED_PREFIX}*"))
        assert displaced == sorted(manifest.displaced_name(r) for r in (first, second)), (
            "test setup: the real manifest.write() must have preserved the two displaced records"
        )
        written = {dest / name: (dest / name).read_text() for name in displaced}
        for kind, name_for in PER_RUN_NAMES.items():
            if kind == "displaced manifest":
                continue
            for run_id in (second, third):
                path = dest / name_for(run_id)
                written[path] = f"{kind} of run {run_id}\n"
                path.write_text(written[path])
        supervisor._update_latest_log_symlink(str(dest), supervisor.supervisor_log_name(third))
        stale = [dest / "stale-notes.txt", dest / "legacy" / "old_blocklist.py"]
        for path in stale:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("STALE -- not in the current worktree's tracked set\n")

        sync.sync_tree(str(root), str(base), wid)

        lost = sorted(p.name for p in written if not p.exists())
        assert lost == [], f"sync_tree()'s full sweep deleted per-run files a real run wrote: {lost}"
        assert {p: p.read_text() for p in written} == written, "the sweep must leave each file as its run wrote it"
        assert (dest / manifest.MANIFEST_NAME).exists(), "the sweep deleted the latest run's manifest"
        assert (dest / supervisor.SUPERVISOR_LOG_NAME).is_symlink(), "the sweep deleted the latest-run pointer"
        assert [p for p in stale if p.exists()] == [], (
            "the full sweep spared a stale file it must remove -- protecting the run's files turned the sweep off"
        )
        assert (dest / "kept" / "a.py").exists(), "the real rsync push did not land the tracked file"

    def test_a_file_that_only_resembles_a_per_run_file_is_still_swept(self, tmp_path, monkeypatch):
        """The other direction, for all four kinds by the same rule: a middle
        that is not a run id, a run id with a suffix after it, a copy below the
        mirror root, and a file inside a directory named like a per-run file
        are what a repository or an older sync left there, not what a run
        wrote."""
        wid = "sa-3y1jtest-near"
        run_id, other = (_launched_run_id(monkeypatch, wid) for _ in range(2))
        monkeypatch.setenv("CASSINI_LOCAL", "1")

        root = _make_repo(tmp_path / "repo", files=("kept/a.py",))
        base = tmp_path / "box"
        dest = base / wid
        dest.mkdir(parents=True)
        lookalikes = []
        for name_for in PER_RUN_NAMES.values():
            real = name_for(run_id)
            suffix = os.path.splitext(real)[1]
            lookalikes += [
                name_for("x"),
                name_for(""),
                name_for("sa-run-one"),
                name_for(run_id[:-1]),
                # 32 characters, one not hex. Not an upper-case id: this Mac's
                # file system folds case, so that file would BE the real one.
                name_for(f"{run_id[:-1]}g"),
                name_for(run_id + run_id),
                f"{real}.orig",
                f"nested/{real}",
                f"{name_for('notarunid')}/notes{suffix}",
                f"{name_for(other)}/notes{suffix}",
            ]
        for rel in lookalikes:
            path = dest / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("STALE -- not a file any run wrote\n")
        real_files = [dest / name_for(run_id) for name_for in PER_RUN_NAMES.values()]
        for path in real_files:
            path.write_text(f"written by run {run_id}\n")

        sync.sync_tree(str(root), str(base), wid)

        assert sorted(rel for rel in lookalikes if (dest / rel).exists()) == [], (
            "the full sweep spared a file that only resembles a per-run file; the rule must "
            "match a run id in the shape launch() mints, at the mirror root, and nothing else"
        )
        assert [p.name for p in real_files if not p.exists()] == [], (
            "test control: the real per-run files beside the lookalikes must survive"
        )
