"""A pull that copied nothing says so, instead of printing an empty summary.

cassini-7k4l's compounder. `sync.rsync_pull` runs rsync with `check=False` and
throws the result away -- it keeps neither the return code nor the transfer
list, so it cannot report failure and cannot report "I copied nothing". Its
caller `results.pull_reports` loops it over three paths and also returns None.
`results.summarize` then finds no reports and returns an empty list, so `fetch`
prints a header and stops.

Every one of those steps behaves as documented. Together they turn "the reports
never arrived" into output that looks like "the run produced no output", which
are different facts and want different responses from the reader.

Keeping `never raises` is deliberate. Callers depend on a pull not failing a
run -- cleanup and reporting are courtesies. The fix is a return value, not an
exception.
"""

from __future__ import annotations

import subprocess

from cassini import results, sync


class TestRsyncPullReportsWhatItDid:
    def test_it_reports_copying_nothing(self, monkeypatch, tmp_path):
        """rsync succeeded and transferred no files. That is the silent case."""
        monkeypatch.setattr(sync.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, "", ""))
        assert sync.rsync_pull("box:/srv/x/", str(tmp_path / "x")) is False

    def test_it_reports_copying_something(self, monkeypatch, tmp_path):
        """An itemized line per transferred file is how rsync says it moved
        something. Without this half, returning a constant False would pass the
        test above and report every pull as empty."""
        monkeypatch.setattr(
            sync.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess([], 0, ">f+++++++++ report.json\n", ""),
        )
        assert sync.rsync_pull("box:/srv/x/", str(tmp_path / "x")) is True

    def test_a_failed_transport_is_not_reported_as_an_empty_copy(self, monkeypatch, tmp_path):
        """A non-zero rsync is a different fact from an empty one, and it still
        must not raise."""
        monkeypatch.setattr(sync.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 23, "", "boom"))
        assert sync.rsync_pull("box:/srv/x/", str(tmp_path / "x")) is False

    def test_a_re_pull_of_an_already_synced_target_still_says_it_landed(self, monkeypatch, tmp_path):
        """cassini-2y18: rsync -i prints an itemized line ONLY for bytes it
        actually moves in THIS invocation, so a SECOND pull of a target already
        fully synced by an earlier, successful call prints nothing -- byte-for-
        byte identical to "there was nothing on the box to copy" (the case
        `test_it_reports_copying_nothing` above pins). Those are different
        facts: one means the artifacts are not there, the other means they are
        exactly where the caller left them last time.

        Live reproduction (worker-vm, run sa-858f3b3a / supervisor
        643584d5dd9449ce826ae97be88495c0): the box genuinely has the run's full
        test-results/ tree and manifest.json. A first `rsync -i -az` pull of
        that tree transfers every file and reports them. An immediate SECOND,
        identical pull -- exactly what a repeat `cassini status`/`cassini
        fetch` on an already-checked run does -- prints nothing at all, even
        though every file is still sitting there, correctly synced, on both
        ends. `pull_reports()` documents itself as "idempotent, safe to call
        any number of times"; a return value that flips to False on the second
        of two calls against unchanged content breaks that promise and is
        exactly what produced the reported "reports: nothing was pulled ... the
        artifacts are not there" -- while the box's own manifest read (a
        separate, non-rsync code path) correctly showed `state: finished,
        exit=1` moments earlier, for the SAME run.
        """
        target = tmp_path / "x"
        target.mkdir()
        (target / "already-here.json").write_text("{}")
        # rsync succeeded and moved nothing new -- the exact shape a fully
        # up-to-date re-pull produces, indistinguishable by stdout alone from
        # "the box has nothing at all".
        monkeypatch.setattr(sync.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, "", ""))
        assert sync.rsync_pull("box:/srv/x/", str(target)) is True, (
            "a target that already exists, fully synced from an earlier successful pull, was "
            "reported as if nothing had ever arrived"
        )


class TestPullReportsSaysWHATArrived:
    """Split by kind, because one boolean answered two questions wrongly.

    The first version OR-ed the manifest into a single "did anything arrive"
    flag. That is the right answer for the warning -- a run that provisioned
    badly writes its record and no reports, and saying nothing came back would
    be false -- and the WRONG answer for the suite table, which needs to know
    whether the local test-results/ are THIS run's. A manifest arriving means
    yes to the first and no to the second, so the bit could not be right for
    both (cassini-fiut).
    """

    def test_reports_and_manifest_are_reported_separately(self, monkeypatch, tmp_path):
        """The flagship case: a provisioning failure. No reports on the box, a
        manifest that landed. Anything that folds these together sends the
        caller to read stale local reports as this run's."""
        seen = []

        def only_the_manifest(remote, local):
            seen.append(remote)
            return remote.endswith("manifest.json")

        monkeypatch.setattr(results.sync, "rsync_pull", only_the_manifest)

        got = results.pull_reports("/srv/sa-runs/sa-x", str(tmp_path))

        assert got.manifest is True, f"the manifest landed but was not reported as landed; tried {seen}"
        assert got.reports is False, (
            "a manifest-only arrival was reported as reports arriving — the caller will now read "
            "this worktree's stale local test-results/ as if they belonged to this run"
        )

    def test_reports_arriving_is_reported_as_reports(self, monkeypatch, tmp_path):
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: True)
        got = results.pull_reports("/srv/sa-runs/sa-x", str(tmp_path))
        assert (got.reports, got.manifest) == (True, True)

    def test_nothing_arriving_is_reported_as_nothing(self, monkeypatch, tmp_path):
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: False)
        got = results.pull_reports("/srv/sa-runs/sa-x", str(tmp_path))
        assert (got.reports, got.manifest) == (False, False)

    def test_a_slices_junit_report_is_not_folded_into_the_reports_bit(self, monkeypatch, tmp_path):
        """cassini-c5h1's leg, and the same splitting discipline as above.
        `reports` means "test-results/, coverage.json or htmlcov/ landed" -- the
        full-run family. A slice writes NONE of those and grades through its own
        junit report instead, so folding that report in here would make
        reconcile()'s `reports: none expected -- this record is a test slice`
        line (cassini-ihks) stop firing for exactly the records it was written
        for, and a slice would once again be told off for an absence that is
        correct."""
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: ".cassini-slice-" in remote)

        got = results.pull_reports("/srv/sa-tests/sa-x", str(tmp_path), slice_report=".cassini-slice-run-7k4l.xml")

        assert got.reports is False, (
            "a slice's junit report was counted as suite reports arriving -- the caller will now read "
            "this worktree's stale local test-results/ as if they belonged to this slice"
        )
        assert got.slice_report is not None, "the leg that DID land was not reported at all"

    def test_the_result_is_not_a_bare_bool(self, monkeypatch, tmp_path):
        """A NamedTuple is always truthy, so a surviving `if pull_reports(...)`
        would read as "something arrived" unconditionally. Pinning the contract
        here makes that a loud change rather than a silent one."""
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: False)
        got = results.pull_reports("/srv/sa-runs/sa-x", str(tmp_path))
        assert not isinstance(got, bool)
        assert hasattr(got, "reports") and hasattr(got, "manifest")
