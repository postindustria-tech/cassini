"""cassini-2amt: a caller polling `test-results/` locally while a pull is in
flight must never observe it emptied of content it already had, or a
freshly-arriving run directory in a visibly torn (partially-written) state.

## The live report this pins

A reporter polling `test-results/` mid-collection saw `ls` return only
`manifest.json` -- every `innet_*` run directory apparently gone, including
two runs an already-made commit had cited by name. Minutes later everything
was back. The reporter concluded the directory had been cleared and re-pulled
non-atomically, reported "destroyed evidence" to their operator, and had to
retract both that report and a fabricated bd memory describing it.

## What this file actually proves, and what it does not

Tracing `cassini/sync.py`'s `sync_tree()`/`prune_remote()` against a
target repo that gitignores `test-results/` (salesagent has since June 2026)
shows the box-side full sweep never touches it at all -- `repo.gitignored()`
excludes every `test-results/*` path from the prune candidate set before
`prune_remote()` ever runs (verified live against the real gitignore rule,
not assumed). That mechanism, taken literally, does not reproduce the report.

`cassini/sync.py`'s `rsync_pull()` (the LOCAL pull side -- what a caller
polling their own worktree's `test-results/` actually observes) has never run
`--delete`, so pre-existing content is never REMOVED by a pull either -- this
file's own concurrency test confirms that holds for the current code too.

What IS real and reproducible on the local pull side: before this fix,
`rsync_pull()` ran rsync directly against the live target directory, so a
freshly-arriving multi-file run directory was visible to a concurrent reader
PARTWAY through its own transfer -- existing (as a directory entry) but empty
or holding only a fraction of its eventual files, for as long as the transfer
took. `TestTheNaiveDirectPullTearsUnderConcurrency` below proves that shape
reproduces reliably; `TestRsyncPullNeverExposesATornOrMissingTarget` proves
the actual, current `sync.rsync_pull()` does not, under the same load and the
same busy-polling reader.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

from cassini import results, runtime, sync

N_FILES = 600
"""Large enough that a real rsync transfer of this many small files takes
long enough (tens to low hundreds of ms on this machine) for a busy-polling
reader thread to reliably sample it mid-transfer -- small enough that the
whole test still runs in well under a second."""


@pytest.fixture(autouse=True)
def force_local_transport(monkeypatch):
    """CASSINI_LOCAL=1 collapses rsync's transport to real local subprocess
    calls (`sync._transport()`'s own on_workload_host() branch) -- no ssh hop,
    no network, so this stays inside the fast batch's own rules (see
    `tests/test_guards_no_network_in_fast_batch.py`: a plain local argv with
    no "ssh" element passes the guard untouched).

    Used to also pin `runtime._SELF_CONTEXT_PRUNED` off, to keep this file off
    the shared Docker daemon (cassini-79hj found `docker_env()`'s on-box
    branch touching it without that). The docker context mechanism that
    guarded is deleted by the identity roadmap's step 2 (cassini-i388):
    `docker_env()`'s on-box branch is now pure in-memory environment
    manipulation, so this file already reaches no daemon at all.
    """
    monkeypatch.setenv("CASSINI_LOCAL", "1")
    assert runtime.on_workload_host() is True, "test setup: CASSINI_LOCAL=1 must force the local branch"


def _seed_box_run(dest: Path, n_files: int = N_FILES) -> Path:
    """A box-side run directory (`dest/test-results/innet_new/`) with
    `n_files` small artifacts plus one file whose name sorts last -- the
    marker `_wait_for_marker()` waits for, so the poller's own observation
    window covers the transfer's full duration rather than only its start."""
    run_dir = dest / "test-results" / "innet_new"
    run_dir.mkdir(parents=True)
    for i in range(n_files):
        (run_dir / f"f{i:05d}.json").write_text("{}\n")
    (run_dir / "zz_last.json").write_text("{}\n")
    (dest / "manifest.json").write_text('{"run": "new"}\n')
    return run_dir


def _seed_local_prior_run(root: Path) -> Path:
    """A PRE-EXISTING local run, standing in for the "two runs cited in an
    already-made commit" the live report described -- already pulled, already
    sitting in `test-results/`, before the pull under test even starts."""
    old_dir = root / "test-results" / "innet_old"
    old_dir.mkdir(parents=True)
    marker = old_dir / "report.json"
    marker.write_text('{"status": "done"}\n')
    return marker


class _Poller:
    """Busy-polls `test-results/` on a background thread for as long as the
    pull under test runs, recording every observation of the two facts that
    matter: did the pre-existing run's marker file stop existing, and did the
    new run's directory exist while holding fewer than its full file count."""

    def __init__(self, root: Path, prior_marker: Path, new_dir: Path, full_count: int) -> None:
        self.root = root
        self.prior_marker = prior_marker
        self.new_dir = new_dir
        self.full_count = full_count
        self.prior_missing = 0
        self.torn = 0
        self.min_torn_count: int | None = None
        self.samples = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run)

    def _run(self) -> None:
        while not self._stop.is_set():
            self.samples += 1
            if not self.prior_marker.exists():
                self.prior_missing += 1
            if self.new_dir.is_dir():
                n = len(os.listdir(self.new_dir))
                if n < self.full_count:
                    self.torn += 1
                    self.min_torn_count = n if self.min_torn_count is None else min(self.min_torn_count, n)

    def __enter__(self) -> _Poller:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._thread.join()


def _naive_direct_pull(remote_path: str, local_path: str) -> None:
    """Stand-in for `rsync_pull()`'s shape BEFORE cassini-2amt: rsync writes
    straight into the live target, no temp dir, no atomic land. This is what
    reproduces the live report's own symptom -- kept here, not restored in
    `sync.py`, purely so `TestTheNaiveDirectPullTearsUnderConcurrency` can
    prove this file's own poller actually catches the disease it claims to."""
    os.makedirs(local_path, exist_ok=True)
    subprocess.run(["rsync", "-az", remote_path, local_path], check=True)


class TestTheNaiveDirectPullTearsUnderConcurrency:
    """Proves the concurrency test methodology is not vacuous: the shape
    `rsync_pull()` had before this fix DOES reproduce a torn read under a
    concurrent poller, reliably, on this machine."""

    def test_the_pre_fix_shape_reproduces_a_torn_new_run_directory(self, tmp_path):
        root = tmp_path / "root"
        dest = tmp_path / "box" / "run1"
        root.mkdir()
        dest.mkdir(parents=True)

        prior_marker = _seed_local_prior_run(root)
        run_dir = _seed_box_run(dest)
        full_count = len(os.listdir(run_dir))

        local_tr = root / "test-results"
        local_new_dir = local_tr / "innet_new"

        with _Poller(root, prior_marker, local_new_dir, full_count) as poller:
            _naive_direct_pull(f"{dest}/test-results/", str(local_tr))

        assert poller.samples > 0, "test setup: the poller never got a chance to sample"
        assert poller.torn > 0, (
            "test setup failure: the naive direct-into-target pull was expected to reproduce a "
            "torn read (this pins that the test methodology itself is meaningful) but never did -- "
            f"samples={poller.samples}"
        )


class TestRsyncPullNeverExposesATornOrMissingTarget:
    """The actual fix, under the identical load and the identical poller."""

    def test_a_concurrent_poller_never_sees_prior_content_vanish_or_a_new_run_torn(self, tmp_path):
        root = tmp_path / "root"
        dest = tmp_path / "box" / "run1"
        root.mkdir()
        dest.mkdir(parents=True)

        prior_marker = _seed_local_prior_run(root)
        run_dir = _seed_box_run(dest)
        full_count = len(os.listdir(run_dir))

        local_tr = root / "test-results"
        local_new_dir = local_tr / "innet_new"

        with _Poller(root, prior_marker, local_new_dir, full_count) as poller:
            result = results.pull_reports(str(dest), str(root))

        assert poller.samples > 0, "test setup: the poller never got a chance to sample"
        assert poller.prior_missing == 0, (
            "the pre-existing run's own marker file was observed missing during the pull -- "
            "exactly the false 'evidence destroyed' symptom cassini-2amt reports"
        )
        assert poller.torn == 0, (
            f"the new run's directory was observed torn (present but incomplete) {poller.torn}/"
            f"{poller.samples} times, minimum {poller.min_torn_count} of {full_count} files -- a pull "
            "must publish a freshly-arriving run directory as a single atomic unit, not build it "
            "file-by-file where a concurrent reader can see it"
        )
        assert result.reports is True
        # The pre-existing run must still be there, and the new one must have
        # landed completely -- a final-state check ALONE would miss the bug
        # this file exists for (that's why it's paired with the poller above,
        # per cassini-2amt's own acceptance criteria), but it still belongs
        # here as the baseline correctness check.
        assert prior_marker.exists(), "pre-existing local content did not survive the pull"
        assert sorted(os.listdir(local_new_dir)) == sorted(os.listdir(run_dir))

    def test_repeated_pulls_of_a_growing_in_progress_run_never_remove_the_directory_node(self, tmp_path):
        """The OTHER shape a live run's own repeated `cassini status` polling
        produces: the SAME box-side run directory growing across several
        pulls, not a brand new one appearing once. `test-results/innet_live/`
        must never be observed absent from a directory listing between polls
        -- it should only ever gain files."""
        root = tmp_path / "root"
        dest = tmp_path / "box" / "run1"
        root.mkdir()
        dest.mkdir(parents=True)

        run_dir = dest / "test-results" / "innet_live"
        run_dir.mkdir(parents=True)
        (dest / "manifest.json").write_text('{"run": "live"}\n')

        local_new_dir = root / "test-results" / "innet_live"
        vanished = []
        stop = threading.Event()

        def poll() -> None:
            seen_once = False
            while not stop.is_set():
                exists = local_new_dir.is_dir()
                if exists:
                    seen_once = True
                elif seen_once:
                    vanished.append(time.monotonic())

        poller = threading.Thread(target=poll)
        poller.start()
        try:
            for batch in range(4):
                for i in range(40):
                    (run_dir / f"b{batch}-{i:03d}.json").write_text("{}\n")
                results.pull_reports(str(dest), str(root))
        finally:
            stop.set()
            poller.join()

        assert not vanished, (
            f"the in-progress run's own directory disappeared from a listing {len(vanished)} time(s) "
            "between polls of the SAME growing run -- it must only ever gain files"
        )
        assert len(list(local_new_dir.iterdir())) == 160


class TestRsyncPullStillReportsArrivalCorrectly:
    """Guards the atomic rewrite against silently breaking rsync_pull()'s own
    documented return-value contract (cassini-7k4l/cassini-2y18/cassini-wico)
    -- a real, non-mocked exercise of the new temp-and-land code path, not a
    repeat of tests/test_a_pull_that_copied_nothing_says_so.py's mocked ones."""

    def test_a_real_pull_into_a_brand_new_target_reports_arrival(self, tmp_path):
        dest = tmp_path / "box"
        dest.mkdir()
        (dest / "test-results").mkdir()
        (dest / "test-results" / "r.json").write_text("{}\n")

        target = tmp_path / "root" / "test-results"
        assert sync.rsync_pull(f"{dest}/test-results/", str(target)) is True
        assert (target / "r.json").exists()

    def test_a_pull_from_a_remote_path_that_does_not_exist_does_not_fabricate_a_target(self, tmp_path):
        """A genuinely ABSENT remote directory (not merely empty) is a
        transport failure -- real rsync exits non-zero (it cannot even stat
        the source) rather than itemizing a directory-creation line the way
        an EXISTING-but-empty remote dir does (see the sibling test below).
        Nothing must land locally either way."""
        dest = tmp_path / "box"
        dest.mkdir()  # "test-results" itself never created -- genuinely absent

        target = tmp_path / "root" / "test-results"
        assert sync.rsync_pull(f"{dest}/test-results/", str(target)) is False
        assert not target.exists(), (
            "a pull from a source rsync could not even find fabricated a target directory as a side "
            "effect of the temp-dir-and-rename land, instead of leaving 'does this exist' meaning "
            "what it did"
        )

    def test_a_pull_from_an_existing_but_empty_remote_directory_reports_true_but_lands_nothing(self, tmp_path):
        """Real rsync itemizes changed directory metadata with zero files.

        The staging directory already exists. Its metadata can match a newly
        made source directory, yielding no itemization at all; pin the source
        mtime in the past so this True case actually exercises a metadata
        change, independent of umask and same-second directory creation.
        This matches rsync_pull()'s diagnostic-only contract. Unlike the
        pre-fix direct-into-target rsync, this does NOT fabricate an empty
        target directory locally: there is no actual content to land, and
        publishing "an empty directory now exists" as a side effect of the
        temp-dir dance -- rather than of the box genuinely holding
        something -- is exactly the kind of side effect this fix exists to
        stop being observable. The return value stays diagnostic-only either
        way (its own docstring already says so); callers that need
        `test-results/` to exist regardless call `os.makedirs()` themselves
        (`results.pull_reports()` already does, for the manifest)."""
        dest = tmp_path / "box"
        remote = dest / "test-results"
        remote.mkdir(parents=True)  # exists, holds nothing
        os.utime(remote, (1_700_000_000, 1_700_000_000))

        target = tmp_path / "root" / "test-results"
        assert sync.rsync_pull(f"{dest}/test-results/", str(target)) is True
        assert not target.exists()

    def test_a_successful_empty_pull_with_equal_metadata_reports_false_and_lands_nothing(self, tmp_path, monkeypatch):
        """Equal metadata yields no itemization, despite a successful real pull."""
        remote = tmp_path / "box" / "test-results"
        remote.mkdir(parents=True)
        remote.chmod(0o700)
        stamp = 1_700_000_000
        os.utime(remote, (stamp, stamp))
        real_mkdtemp = sync.tempfile.mkdtemp
        real_run = sync.subprocess.run
        answers = []

        def matching_stage(*args, **kwargs):
            directory = real_mkdtemp(*args, **kwargs)
            os.chmod(directory, 0o700)
            os.utime(directory, (stamp, stamp))
            return directory

        def observed_run(*args, **kwargs):
            answer = real_run(*args, **kwargs)
            answers.append(answer)
            return answer

        monkeypatch.setattr(sync.tempfile, "mkdtemp", matching_stage)
        monkeypatch.setattr(sync.subprocess, "run", observed_run)
        target = tmp_path / "root" / "test-results"
        assert sync.rsync_pull(f"{remote}/", str(target)) is False
        assert len(answers) == 1
        assert answers[0].returncode == 0
        assert answers[0].stdout == ""
        assert not target.exists()

    def test_a_second_pull_of_an_unchanged_target_still_reports_true(self, tmp_path):
        dest = tmp_path / "box"
        dest.mkdir()
        (dest / "test-results").mkdir()
        (dest / "test-results" / "r.json").write_text("{}\n")
        target = tmp_path / "root" / "test-results"

        assert sync.rsync_pull(f"{dest}/test-results/", str(target)) is True
        # cassini-2y18: a second, otherwise-successful pull of an already-synced
        # target must not read as "nothing arrived".
        assert sync.rsync_pull(f"{dest}/test-results/", str(target)) is True
        assert (target / "r.json").exists()

    def test_no_leftover_temp_directories_survive_a_pull(self, tmp_path):
        dest = tmp_path / "box"
        dest.mkdir()
        (dest / "test-results").mkdir()
        (dest / "test-results" / "r.json").write_text("{}\n")
        target_parent = tmp_path / "root"
        target = target_parent / "test-results"

        sync.rsync_pull(f"{dest}/test-results/", str(target))

        leftovers = list(target_parent.glob(".cassini-pull-*"))
        assert not leftovers, f"a pull left temp scratch directories behind: {leftovers}"


class TestTheLocalVanishWitnessLedger:
    """cassini-4mjo: a pull keeps a witness ledger of what was in the local
    `test-results/` last time, so the NEXT disappearance is a named,
    timestamped, bounded event instead of an archaeology exercise.

    The reported incident lost 40 of 41 `innet_*` directories -- including the
    baseline a whole epic's membership diff was measured against -- between two
    `cassini fetch` invocations ~30 minutes apart. Filesystem birth times on
    two machines later showed the whole `test-results/` NODE had been removed
    and recreated, by something outside cassini's own code (a pull only ever
    adds; the per-run cleanup is scoped to the directories the run's own
    manifest names, and removes children of `test-results/`, not the node).
    Nothing in cassini had recorded what was there beforehand, so the window
    and the names had to be reconstructed from `stat` output after the fact.

    This ledger is DIAGNOSTIC instrumentation, not part of the pull's
    contract -- hence the third test: every way it can fail is a way a real
    pull must still succeed.
    """

    @pytest.fixture(autouse=True)
    def _private_cache(self, tmp_path, monkeypatch):
        """The ledger lives under `$XDG_CACHE_HOME/cassini/...`, never inside
        the worktree being measured (cassini-qnur: a cassini-owned file in a
        target repo's root shows up in every `git status` of that repo
        forever). Redirected per-test so nothing touches this machine's real
        cache, the same way test_srccache.py/test_slots.py redirect theirs."""
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))

    @staticmethod
    def _seed_box(dest: Path, stamp: str) -> None:
        run_dir = dest / "test-results" / stamp
        run_dir.mkdir(parents=True)
        (run_dir / "unit.json").write_text("{}\n")

    def test_a_successful_pull_records_what_is_now_under_local_test_results(self, tmp_path):
        dest = tmp_path / "box"
        dest.mkdir()
        self._seed_box(dest, "innet_110926_1612")
        root = tmp_path / "root"
        root.mkdir()
        (root / "test-results" / "innet_110926_1106").mkdir(parents=True)

        results.pull_reports(str(dest), str(root), wid="sa-ledger")

        recorded = results.witnessed_results_dirs("sa-ledger")
        assert recorded == {"innet_110926_1106", "innet_110926_1612"}, (
            f"the ledger did not record the directories actually present after the pull: {recorded}"
        )

    def test_a_previously_witnessed_directory_that_is_gone_is_reported_loudly_by_name(self, tmp_path, capsys):
        dest = tmp_path / "box"
        dest.mkdir()
        self._seed_box(dest, "innet_110926_1541")
        root = tmp_path / "root"
        root.mkdir()
        baseline = root / "test-results" / "innet_110926_1106"
        baseline.mkdir(parents=True)

        # Pull one: the baseline is present and gets witnessed.
        results.pull_reports(str(dest), str(root), wid="sa-ledger")
        capsys.readouterr()

        # The incident: the whole local tree goes away between the two pulls,
        # by something that is not cassini. Reproduced here as the same
        # OBSERVABLE end state -- the previously-witnessed name is no longer
        # on disk when the next pull looks.
        shutil.rmtree(root / "test-results")
        self._seed_box(dest, "innet_110926_1612")

        results.pull_reports(str(dest), str(root), wid="sa-ledger")
        err = capsys.readouterr().err

        assert "innet_110926_1106" in err, f"the vanished directory was not named:\n{err}"
        assert "innet_110926_1541" in err, f"the vanished directory was not named:\n{err}"
        assert "vanish" in err.lower(), f"the disappearance was not called out as one:\n{err}"
        assert "last seen" in err.lower(), (
            f"no time window was given -- 'last witnessed at -> now' is the whole point of a ledger:\n{err}"
        )

        # Tombstoned: the same loss must not be re-reported on every later
        # pull of this worktree forever.
        results.pull_reports(str(dest), str(root), wid="sa-ledger")
        again = capsys.readouterr().err
        assert "innet_110926_1106" not in again, (
            f"the same vanish was reported a second time -- it must be tombstoned once witnessed:\n{again}"
        )

        # And the new state -- what is ACTUALLY on disk after pull two, which
        # includes the box-side directory the pull put back -- is the new
        # baseline. `innet_110926_1106` never comes back: it only ever existed
        # locally, which is exactly why losing it locally was unrecoverable.
        assert results.witnessed_results_dirs("sa-ledger") == {"innet_110926_1541", "innet_110926_1612"}

    def test_a_ledger_that_cannot_be_written_never_breaks_the_pull(self, tmp_path, monkeypatch, capsys):
        """Best-effort, in the direction that matters: this is a diagnostic,
        and a diagnostic that can fail a real pull is a worse defect than the
        one it was added to catch. A cache path that is a FILE (so every
        makedirs/open under it fails for real) stands in for every way the
        ledger's own I/O can go wrong."""
        broken = tmp_path / "not-a-directory"
        broken.write_text("")
        monkeypatch.setenv("XDG_CACHE_HOME", str(broken))

        dest = tmp_path / "box"
        dest.mkdir()
        self._seed_box(dest, "innet_110926_1612")
        root = tmp_path / "root"
        root.mkdir()

        got = results.pull_reports(str(dest), str(root), wid="sa-ledger")

        assert got.reports is True, "a ledger failure stopped real reports from being reported as arrived"
        assert (root / "test-results" / "innet_110926_1612" / "unit.json").exists(), (
            "a ledger failure stopped the pull itself"
        )
