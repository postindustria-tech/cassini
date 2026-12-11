"""cassini-7hx4's own structural backstop.

results.attributed_results() must never treat a directory's bare existence
under `root/test-results/` -- `os.path.isdir(path)` alone -- as sufficient
proof it may be attributed to a run. supervisor.run()'s before/after
snapshot diff can genuinely, honestly name a NEW directory as a run's own
(run_all_tests.sh creates the stamp directory before the first suite writes
into it, so a run killed or that died in that window leaves a real, empty
directory behind), and rsync's own archive mode (`-az`) mirrors that empty
directory locally exactly as faithfully as a populated one. None of that is
a defect -- the defect was treating "exists, and is named" as "has content",
which let an empty directory sail through as a real AttributedResults with
empty totals: printed via `results -> <path>` on the same screen as "no
suite reports were pulled", and left on disk -- newest by its own stamp --
to shadow a real, populated results directory one run back.

This is a BEHAVIORAL guard, not AST/regex-based: the disease is a missing
runtime content check, not a banned syntax shape a source-text/AST scan
could reliably characterize without either missing the real regression (the
fix reassigns `existing` to the content-filtered set under the SAME name
before it reaches the return, so a naive "does this NAME feed the return"
check cannot tell fixed from broken by variable name alone) or false-
positively flagging the two SANCTIONED bare-`os.path.isdir` uses elsewhere
in this module (executed_total() and the private, unused-in-production
_latest_stamp_dir_unchecked()) that legitimately don't need a content
check (see cassini-7hx4's own bead notes, Codebase Disease Scan, rows 2-3,
for why). A non-regex guard has no regex-slip case -- positive and negative
cases suffice, per this project's own guard-writing convention (see
tests/test_guards_executed_total_scoped_to_own_dirs.py for the sibling
guard this one is modelled on).
"""

from __future__ import annotations

import json

from cassini import manifest, results


def _write_manifest_owned(root: str, *, results_dirs: tuple[str, ...]) -> manifest.Manifest:
    return manifest.Manifest(
        run_id="run-guard",
        wid="sa-guard",
        suites=(),
        exit_code=1,
        results_dirs=results_dirs,
    )


class TestAnEmptyNamedResultsDirIsNeverAttributed:
    def test_positive_a_directory_that_exists_but_is_completely_empty_is_unattributable(self, tmp_path) -> None:
        """POSITIVE: the mistake this guard exists to prevent. A directory
        genuinely named by the manifest's own results_dirs (not a guess),
        genuinely existing locally, and genuinely empty -- exactly the shape
        run_all_tests.sh's own pre-suite mkdir plus a run killed in that
        window produces."""
        stamp = tmp_path / "test-results" / "innet_210826_2221"
        stamp.mkdir(parents=True)
        m = _write_manifest_owned(str(tmp_path), results_dirs=("innet_210826_2221",))

        got = results.attributed_results(m, str(tmp_path))

        assert isinstance(got, results.Unattributable), (
            f"an empty, existing, manifest-named directory was attributed as if it held real results: {got!r}"
        )
        assert not stamp.exists(), (
            "the empty directory was left on disk -- newer by its own stamp than any real baseline "
            "sitting beside it, exactly the shadowing shape cassini-7hx4 reports"
        )

    def test_positive_a_directory_holding_only_a_non_json_marker_is_also_unattributable(self, tmp_path, capsys) -> None:
        """POSITIVE: a directory that holds SOMETHING (a `.suites` marker,
        say, written before the first suite finished) but zero `.json`
        report files is the same disease, not a smaller case of it -- there
        is still nothing here for a reader to attribute to this run.

        It is NOT, however, removed. cassini-4mjo C1 split the two judgements
        this test used to make in one breath: "holds no suite report" (which
        decides attribution, and is still a top-level `*.json` question) and
        "holds nothing at all" (which decides deletion, and is a question
        about the whole subtree). A directory holding a real file is not
        empty, whatever its contents mean to THIS reader, and deleting it on
        a predicate that never looked at most of it is how a
        differently-shaped report set would be destroyed."""
        stamp = tmp_path / "test-results" / "innet_210826_2221"
        stamp.mkdir(parents=True)
        (stamp / ".suites").write_text("unit")
        m = _write_manifest_owned(str(tmp_path), results_dirs=("innet_210826_2221",))

        got = results.attributed_results(m, str(tmp_path))

        assert isinstance(got, results.Unattributable), (
            f"a directory with no .json reports (only a marker file) was attributed: {got!r}"
        )
        assert stamp.exists(), (
            "a directory holding a real file was deleted on an 'is it empty' predicate that only ever "
            "looked at top-level *.json (cassini-4mjo C1)"
        )
        err = capsys.readouterr().err
        assert ".suites" in err, f"the refusal to remove it did not name what was actually found:\n{err}"

    def test_positive_a_directory_whose_only_content_is_nested_is_never_judged_empty(self, tmp_path, capsys) -> None:
        """POSITIVE, cassini-4mjo C1's own shape: a manifest-named directory
        whose reports live in a SUBDIRECTORY (a `payloads/` folder, a nested
        junit tree) holds real data and a top-level `*.json` scan sees none of
        it. Judging that empty and calling `rmtree` on it destroys exactly the
        artifacts the run was launched to produce."""
        stamp = tmp_path / "test-results" / "innet_210826_2221"
        (stamp / "payloads").mkdir(parents=True)
        (stamp / "payloads" / "unit.xml").write_text("<testsuite/>")
        m = _write_manifest_owned(str(tmp_path), results_dirs=("innet_210826_2221",))

        got = results.attributed_results(m, str(tmp_path))

        assert isinstance(got, results.Unattributable), (
            f"a directory with no top-level .json suite report was attributed: {got!r}"
        )
        assert (stamp / "payloads" / "unit.xml").exists(), (
            "a directory whose only content was NESTED was judged empty and removed with its data "
            "inside it (cassini-4mjo C1)"
        )
        err = capsys.readouterr().err
        assert "payloads" in err, f"the refusal to remove it did not name what was actually found:\n{err}"

    def test_negative_a_directory_with_a_real_report_is_still_attributed_normally(self, tmp_path) -> None:
        """NEGATIVE: the guard above must not be satisfiable by a function
        that refuses everything -- a directory that genuinely holds a suite
        report must still be attributed, with its real numbers intact."""
        stamp = tmp_path / "test-results" / "innet_210826_2132"
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 42, "passed": 42, "failed": 0}}))
        m = _write_manifest_owned(str(tmp_path), results_dirs=("innet_210826_2132",))

        got = results.attributed_results(m, str(tmp_path))

        assert isinstance(got, results.AttributedResults), f"a directory with a real report was refused: {got!r}"
        assert got.totals.get("unit", {}).get("total") == 42
        assert stamp.exists(), "a directory that genuinely holds a report must not be deleted"

    def test_negative_an_unreadable_json_report_is_attributed_not_treated_as_empty(self, tmp_path) -> None:
        """NEGATIVE: a directory holding a `.json` file that fails to PARSE
        is a different fact from a directory holding none at all (cassini-
        a7tb's own distinction, preserved here) -- it must still count as
        attributed (and be reported via `unreadable`, which since cassini-y3dv
        NAMES the suite and the reason rather than counting anonymously),
        never silently swept as if it were empty."""
        stamp = tmp_path / "test-results" / "innet_210826_2132"
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text("{not valid json")
        m = _write_manifest_owned(str(tmp_path), results_dirs=("innet_210826_2132",))

        got = results.attributed_results(m, str(tmp_path))

        assert isinstance(got, results.AttributedResults), (
            f"a directory whose only report failed to PARSE was treated as empty and refused: {got!r}"
        )
        assert len(got.unreadable) == 1, f"the unparseable report was not recorded at all: {got.unreadable!r}"
        assert got.unreadable[0][0] == "unit", (
            f"the unreadable record does not name the suite it belongs to: {got.unreadable!r}"
        )
        assert stamp.exists(), "a directory holding a real (if corrupt) report must not be deleted"

    def test_mixed_only_the_empty_directory_is_dropped_the_real_one_still_reports(self, tmp_path) -> None:
        """A run whose manifest names TWO of its own directories, one real
        and one empty -- the empty one is dropped and removed, the real
        one's numbers still surface untouched."""
        real = tmp_path / "test-results" / "innet_210826_2000"
        real.mkdir(parents=True)
        (real / "unit.json").write_text(json.dumps({"summary": {"total": 5, "passed": 5}}))
        empty = tmp_path / "test-results" / "innet_210826_2010"
        empty.mkdir(parents=True)
        m = _write_manifest_owned(str(tmp_path), results_dirs=("innet_210826_2000", "innet_210826_2010"))

        got = results.attributed_results(m, str(tmp_path))

        assert isinstance(got, results.AttributedResults), f"the real directory's data was refused entirely: {got!r}"
        assert got.totals.get("unit", {}).get("total") == 5
        assert not empty.exists(), "the empty sibling directory must still be removed"
        assert real.exists(), "the real sibling directory must survive"
