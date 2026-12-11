"""results.summarize()'s counts line — cassini-qay.23.

pytest-json-report reports FAILURES and ERRORS separately, and omits
zero-count keys entirely. The counts line only ever read `failed`, so a
suite whose every bad outcome was an ERROR (2086 of them, run sa-602eec0b)
rendered as `1781p 6021xf 4s (9892 total)` — no marker, no count, a clean
suite that was not one.

## cassini-8aob: summarize()/stack_unreachable_verdict() now require an
already-ATTRIBUTED result, not a bare path

`results.summarize(root, expected_run_id=...)` used to read test-results/
itself, identity-free, and only used the manifest to decide STALE markers --
never whether to read at all. It is now `summarize(m, attributed, root)`:
`m` is a `manifest.Manifest` and `attributed` is `attributed_results(m,
root)`'s own return, so every test below builds both explicitly via the
`_summarize()` helper rather than handing summarize() a path and letting it
find its own way to the files.
"""

from __future__ import annotations

import json
import os

from cassini import manifest, results, runtime


def _write_report(root: str, suite: str, summary: dict, tests: list[dict] | None = None, *, stamp=None) -> None:
    stamp = stamp or os.path.join(root, "test-results", "innet_140826_1200")
    os.makedirs(stamp, exist_ok=True)
    payload = {"summary": summary}
    if tests is not None:
        payload["tests"] = tests
    with open(os.path.join(stamp, f"{suite}.json"), "w") as fh:
        json.dump(payload, fh)


def _failed(nodeid: str, message: str) -> dict:
    return {"nodeid": nodeid, "outcome": "failed", "call": {"crash": {"message": message}}}


def _summarize(
    root: str,
    *,
    run_id: str = "r1",
    suites: tuple[str, ...] = (),
    exit_code: int = 0,
    unhealthy_required: tuple[dict, ...] = (),
    results_dirs: tuple[str, ...] = ("innet_140826_1200",),
) -> list[str]:
    """Build the verified Manifest + AttributedResults pair summarize() now
    requires, and return its printed lines. The one helper every test below
    goes through, so an API-shape test failure shows up once, not N times."""
    m = manifest.Manifest(
        run_id=run_id,
        wid="sa-x",
        suites=suites,
        exit_code=exit_code,
        unhealthy_required=unhealthy_required,
        results_dirs=results_dirs,
    )
    attributed = results.attributed_results(m, root)
    assert isinstance(attributed, results.AttributedResults), (
        f"the test fixture itself failed to produce an attributable result: {attributed!r}"
    )
    return results.summarize(m, attributed, root)


class TestTheCountsLineNamesErrorsNotJustFailures:
    def test_an_all_error_suite_is_not_reported_clean(self, tmp_path) -> None:
        """The exact shape of run sa-602eec0b's bdd.json: failed is ABSENT,
        every one of 2086 bad outcomes is an error."""
        _write_report(
            str(tmp_path), "bdd", {"passed": 1781, "error": 2086, "xfailed": 6021, "skipped": 4, "total": 9892}
        )
        lines = _summarize(str(tmp_path))
        line = next(line for line in lines if line.strip().startswith("bdd"))
        assert "2086" in line, f"2086 errors are invisible in the counts line: {line!r}"

    def test_errors_and_failures_stay_distinguishable(self, tmp_path) -> None:
        """An error is not a failed assertion — collapsing them loses the
        distinction that says 'the harness broke' rather than 'the code is
        wrong'. e2e.json's real shape: both present, different counts."""
        _write_report(str(tmp_path), "e2e", {"passed": 68, "failed": 3, "error": 34, "skipped": 26, "total": 140})
        lines = _summarize(str(tmp_path))
        line = next(line for line in lines if line.strip().startswith("e2e"))
        assert "3F" in line, f"the 3 real failures are missing: {line!r}"
        assert "34" in line, f"the 34 errors are missing: {line!r}"

    def test_an_error_only_suite_carries_no_failed_marker(self, tmp_path) -> None:
        """ui.json's real shape: only `error` and `total`, nothing else."""
        _write_report(str(tmp_path), "ui", {"error": 5, "total": 5})
        lines = _summarize(str(tmp_path))
        line = next(line for line in lines if line.strip().startswith("ui"))
        assert "5" in line, f"5 errors are invisible: {line!r}"
        assert "5F" not in line, f"a failed marker was invented for a suite with none: {line!r}"


class TestTheStalenessDetectorCanActuallyFire:
    """cassini-qay.21/qnur/8aob: the manifest is now handed to summarize()
    directly rather than re-read from a local pulled copy, so the STALE
    branch that depends on `m.suites` is reachable by construction -- there
    is no longer an intermediate file read that could silently fail to find
    it."""

    def test_a_report_for_an_undeclared_suite_is_marked_stale(self, tmp_path) -> None:
        """A report for a suite the manifest does NOT name — exactly the
        false-green shape: .tox is a persistent bind mount, so a suite that
        did not run this invocation still leaves its previous report behind
        for collection."""
        _write_report(str(tmp_path), "bdd", {"passed": 10, "total": 10})
        lines = _summarize(str(tmp_path), suites=("unit",))
        line = next(line for line in lines if line.strip().startswith("bdd"))
        assert "STALE" in line, f"a report for a suite the manifest never named was not marked stale: {line!r}"

    def test_a_report_for_a_stated_suite_is_not_marked_stale(self, tmp_path) -> None:
        _write_report(str(tmp_path), "unit", {"passed": 10, "total": 10})
        lines = _summarize(str(tmp_path), suites=("unit",))
        line = next(line for line in lines if line.strip().startswith("unit"))
        assert "STALE" not in line, f"a report the manifest DID name was marked stale: {line!r}"

    def test_an_empty_declared_suites_falls_back_to_the_dot_suites_file(self, tmp_path) -> None:
        """A bare `cassini run --detach` (no suite argument) launches before
        the box knows the suite list -- `m.suites` is empty, which is
        silence, not a claim (cassini-vss). Falls back to the `.suites` file
        the attributed directory itself carries."""
        stamp = os.path.join(str(tmp_path), "test-results", "innet_140826_1200")
        _write_report(str(tmp_path), "unit", {"passed": 10, "total": 10}, stamp=stamp)
        _write_report(str(tmp_path), "bdd", {"passed": 5, "total": 5}, stamp=stamp)
        with open(os.path.join(stamp, ".suites"), "w") as fh:
            fh.write("unit bdd")

        lines = _summarize(str(tmp_path), suites=())
        joined = "\n".join(lines)
        assert "STALE" not in joined, f"a run that executed everything (per .suites) was marked stale:\n{joined}"

    def test_a_suite_absent_from_the_declared_list_but_present_in_dot_suites_is_not_marked_stale(
        self, tmp_path
    ) -> None:
        """cassini-j7ts: `m.suites` is a DECLARATION (the launcher's --suite
        argument), not a complete inventory of what actually ran --
        run_all_tests.sh can and does execute more than a single named suite
        (a bare `ci`/`quick` invocation fanning out wider). A report for a
        suite the manifest never declared, but that `.suites` -- the run's
        own evidence of what it actually executed -- names, is real and must
        not be flagged: exactly the shape a reporter nearly re-ran ~16
        minutes of good work over."""
        stamp = os.path.join(str(tmp_path), "test-results", "innet_140826_1200")
        _write_report(str(tmp_path), "unit", {"passed": 10, "total": 10}, stamp=stamp)
        _write_report(str(tmp_path), "integration", {"passed": 5, "total": 5}, stamp=stamp)
        with open(os.path.join(stamp, ".suites"), "w") as fh:
            fh.write("unit integration")

        lines = _summarize(str(tmp_path), suites=("unit",))
        joined = "\n".join(lines)
        assert "STALE" not in joined, (
            f"a suite absent from the declared list but present in .suites (genuinely executed) "
            f"was marked stale:\n{joined}"
        )

    def test_a_leftover_report_is_still_marked_stale_with_a_dot_suites_file_present(self, tmp_path) -> None:
        """The false-positive fix above must not weaken real detection: a
        suite absent from BOTH the declaration AND `.suites` is a genuine
        leftover (.tox is a persistent bind mount) and must still be
        flagged."""
        stamp = os.path.join(str(tmp_path), "test-results", "innet_140826_1200")
        _write_report(str(tmp_path), "unit", {"passed": 10, "total": 10}, stamp=stamp)
        _write_report(str(tmp_path), "bdd", {"passed": 3, "total": 3}, stamp=stamp)
        with open(os.path.join(stamp, ".suites"), "w") as fh:
            fh.write("unit")

        lines = _summarize(str(tmp_path), suites=("unit",))
        line = next(line for line in lines if line.strip().startswith("bdd"))
        assert "STALE" in line, (
            f"a genuine leftover, absent from both suites and .suites, was not marked stale: {line!r}"
        )


class TestManifestLoadIsRenamedReadUnchecked:
    """cassini-8aob's naming split, pinned at the module boundary this test
    file already exercises: manifest.load() no longer exists at all."""

    def test_a_pulled_manifest_under_test_results_is_actually_read(self, tmp_path) -> None:
        manifest_dir = os.path.join(str(tmp_path), "test-results")
        manifest.write(manifest_dir, manifest.Manifest(run_id="r1", wid="sa-x", suites=("unit",), exit_code=0))
        assert manifest.read_unchecked(manifest_dir) is not None, "sanity: the manifest we just wrote must be readable"
        assert not hasattr(manifest, "load"), "manifest.load() must not still exist alongside its replacement"


class TestPullReportsKeepsManifestOutOfTheWorktreeRoot:
    """cassini-qnur: manifest.json used to be pulled straight to `root` —
    the actual worktree being measured — so it showed up as an untracked
    file in `git status` after every run, from the tool that is supposed to
    be measuring that tree rather than dirtying it. It must land beside the
    rest of the run's pulled artifacts, under test-results/, not at the
    worktree's own top level.
    """

    def test_manifest_is_pulled_under_test_results_not_the_worktree_root(self, tmp_path, monkeypatch) -> None:
        # The same substitution test_reconcile_manifest_identity.py's
        # local_transport fixture makes: on_workload_host()=True routes
        # sync.rsync_pull's transport to a plain local copy, so this exercises
        # the REAL rsync subprocess against two real local directories rather
        # than mocking pull_reports' own mechanics away.
        monkeypatch.setattr(runtime, "on_workload_host", lambda: True)

        dest = tmp_path / "box-run"
        root = tmp_path / "worktree"
        dest.mkdir()
        root.mkdir()
        manifest.write(str(dest), manifest.Manifest(run_id="r1", wid="sa-x", suites=("unit",), exit_code=0))

        results.pull_reports(str(dest), str(root))

        assert not (root / "manifest.json").exists(), (
            "manifest.json landed at the worktree root — exactly the git-status noise cassini-qnur closes"
        )
        assert (root / "test-results" / "manifest.json").exists(), (
            "manifest.json was not pulled to test-results/, alongside the rest of the run's own artifacts"
        )


class TestARunLevelOutageIsNamedNotCountedPerSuite:
    """cassini-qay.18. Run sa-602eec0b: 2086 failures across three suites,
    100% one identical message naming the stack, not the code — reported as
    per-suite pass/fail numbers, which read as a mass regression and cost
    ~50 minutes to trace back to "the server never started"."""

    _MSG = "BDD_E2E_ENABLED=true but the live E2E stack is unreachable (http://proxy:8000/health failed)"

    def test_overwhelming_uniform_infra_failures_replace_the_per_suite_numbers(self, tmp_path) -> None:
        tests = [_failed(f"tests/bdd/test_{i}.py::test_x", self._MSG) for i in range(20)]
        _write_report(str(tmp_path), "bdd", {"failed": 20, "total": 20}, tests=tests)
        lines = _summarize(str(tmp_path))
        joined = "\n".join(lines)
        assert "RUN-LEVEL FAILURE" in joined, f"no run-level verdict fired:\n{joined}"
        assert "20/20" in joined
        assert not any(line.strip().startswith("bdd ") for line in lines), (
            f"per-suite numbers were still printed alongside the run-level verdict:\n{joined}"
        )

    def test_a_real_mixed_failure_set_still_prints_per_suite_numbers(self, tmp_path) -> None:
        """The other half of the acceptance: a run with genuine, varied
        failures must not be swallowed by this detector."""
        tests = [_failed(f"tests/unit/test_{i}.py::test_x", f"AssertionError: got {i}, want {i + 1}") for i in range(5)]
        _write_report(str(tmp_path), "unit", {"failed": 5, "total": 20, "passed": 15}, tests=tests)
        lines = _summarize(str(tmp_path))
        joined = "\n".join(lines)
        assert "RUN-LEVEL FAILURE" not in joined, f"a real, varied failure set was swallowed:\n{joined}"
        assert any(line.strip().startswith("unit") for line in lines), f"per-suite numbers went missing:\n{joined}"


class TestTheLivePollFactAndThePostRunArtefactNowAgree:
    """cassini-zho8: `stack_unreachable_verdict()` used to be a SECOND,
    independent oracle for "a required service was unreachable", disjoint
    from `model.RunState.unhealthy_required` -- the live poll's own verdict,
    captured into the manifest at write-time by the supervisor. The two could
    disagree: a required service flagged unhealthy live, with too few (or
    non-uniform) failure messages to clear the text heuristic's own bar,
    reported NOTHING here -- an agreement gap this closes.
    """

    _MSG = "BDD_E2E_ENABLED=true but the live E2E stack is unreachable (http://proxy:8000/health failed)"

    def test_a_docker_confirmed_outage_fires_even_below_the_text_heuristics_own_bar(self, tmp_path) -> None:
        """3 failures is under _STACK_UNREACHABLE_MIN_COUNT (10) -- the OLD
        text-uniformity heuristic alone would have stayed silent and printed
        ordinary per-suite numbers here, even though the live poll already
        knew the stack was down. This is the exact divergence cassini-n782's
        disease scan flagged."""
        tests = [
            _failed(f"tests/bdd/test_{i}.py::test_x", "psycopg2.OperationalError: could not connect") for i in range(3)
        ]
        _write_report(str(tmp_path), "bdd", {"failed": 3, "total": 3}, tests=tests)

        lines = _summarize(
            str(tmp_path),
            suites=("bdd",),
            exit_code=1,
            unhealthy_required=({"service": "adcp-server", "since_s": 300, "exact": True},),
        )
        joined = "\n".join(lines)
        assert "RUN-LEVEL FAILURE" in joined, f"the manifest's own captured fact was not consulted:\n{joined}"
        assert "adcp-server" in joined, f"the actual unhealthy service was not named:\n{joined}"
        assert not any(line.strip().startswith("bdd ") for line in lines), (
            f"per-suite numbers were printed alongside a docker-confirmed outage:\n{joined}"
        )

    def test_no_captured_signal_falls_back_to_the_text_heuristic_unchanged(self, tmp_path) -> None:
        """sa-602eec0b's own shape (cassini-qay.18): docker's own healthcheck
        never caught it, so the manifest states an empty unhealthy_required
        -- and the text heuristic remains the ONLY detector for exactly this
        case. It must still fire on its own bar."""
        tests = [_failed(f"tests/bdd/test_{i}.py::test_x", self._MSG) for i in range(20)]
        _write_report(str(tmp_path), "bdd", {"failed": 20, "total": 20}, tests=tests)

        lines = _summarize(str(tmp_path), suites=("bdd",), exit_code=1, unhealthy_required=())
        joined = "\n".join(lines)
        assert "RUN-LEVEL FAILURE" in joined, f"the text-heuristic fallback stopped firing:\n{joined}"
        assert "20/20" in joined

    def test_a_fully_passing_run_is_never_suppressed_by_a_stray_unhealthy_blip(self, tmp_path) -> None:
        """The captured fact is only consulted when there is at least one
        failure to explain -- a required service reported unhealthy at the
        exact instant an otherwise fully PASSING run finished must not blank
        out that run's real, clean numbers."""
        _write_report(str(tmp_path), "unit", {"passed": 10, "total": 10})

        lines = _summarize(
            str(tmp_path),
            suites=("unit",),
            exit_code=0,
            unhealthy_required=({"service": "adcp-server", "since_s": 5, "exact": True},),
        )
        joined = "\n".join(lines)
        assert "RUN-LEVEL FAILURE" not in joined, f"a passing run was suppressed by a stray unhealthy blip:\n{joined}"
        assert any(line.strip().startswith("unit") for line in lines), f"per-suite numbers went missing:\n{joined}"

    def test_a_single_flaky_test_never_reads_as_a_mass_outage(self, tmp_path) -> None:
        """The floor. One test, even with a message that WOULD match the
        pattern, must not trigger a run-level verdict — that is a flake, not
        an outage."""
        _write_report(
            str(tmp_path),
            "e2e",
            {"failed": 1, "total": 50, "passed": 49},
            tests=[_failed("tests/e2e/test_x", self._MSG)],
        )
        lines = _summarize(str(tmp_path))
        joined = "\n".join(lines)
        assert "RUN-LEVEL FAILURE" not in joined, f"one flaky test read as a mass outage:\n{joined}"

    def test_a_busy_but_healthy_run_is_untouched(self, tmp_path) -> None:
        """Owner direction, verbatim: a run that is merely slow or busy must
        never be aborted or misreported — only a genuine uniform infra
        failure set qualifies."""
        tests = [_failed(f"tests/unit/test_{i}.py::test_x", "AssertionError: flaky under load") for i in range(15)]
        _write_report(str(tmp_path), "unit", {"failed": 15, "total": 100, "passed": 85}, tests=tests)
        lines = _summarize(str(tmp_path))
        joined = "\n".join(lines)
        assert "RUN-LEVEL FAILURE" not in joined, f"a busy-but-healthy run was misreported as an outage:\n{joined}"


class TestTheCountsLineIsBuiltOnAttributedTotalsNotASecondParser:
    """cassini-qay.25: suite_totals() was added BESIDE summarize()'s own
    counts loop rather than summarize() being rebuilt on it, so the two
    agreed by coincidence rather than by construction. cassini-8aob folded
    both into attributed_results()'s single read -- this proves the
    dependency is real: summarize()'s line moves with the `attributed` value
    it is handed, because it is the same read, not two independent ones.
    """

    def test_carries_xfailed_now_that_it_is_the_single_source(self, tmp_path) -> None:
        """attributed_results() carries xfailed for exactly this call site
        (cassini-qay.25) — confirm it actually reaches the counts line."""
        _write_report(str(tmp_path), "unit", {"passed": 5, "xfailed": 3, "total": 8})
        lines = _summarize(str(tmp_path))
        line = next(line for line in lines if line.strip().startswith("unit"))
        assert "3xf" in line, f"xfailed did not reach the counts line: {line!r}"

    def test_the_counts_line_reads_through_the_attributed_totals_not_the_raw_json(self, tmp_path) -> None:
        """Mutate the `totals` an AttributedResults carries (not the file on
        disk, not the report loop) and the counts line must move with it --
        proof this is one reader, not two that happen to agree."""
        _write_report(str(tmp_path), "unit", {"passed": 5, "total": 5})
        m = manifest.Manifest(run_id="r1", wid="sa-x", suites=(), exit_code=0, results_dirs=("innet_140826_1200",))
        attributed = results.attributed_results(m, str(tmp_path))
        assert isinstance(attributed, results.AttributedResults)
        mutated = attributed._replace(
            totals={"unit": {"total": 5, "passed": 0, "failed": 5, "error": 0, "skipped": 0, "xfailed": 0}}
        )
        lines = results.summarize(m, mutated, str(tmp_path))
        line = next(line for line in lines if line.strip().startswith("unit"))
        assert "5F" in line and "5p" not in line, (
            f"the counts line still reflects the raw file, not the AttributedResults it was handed: {line!r}"
        )


class TestAnUnreadableReportIsReportedNotSilentlyDropped:
    """cassini-a7tb (cassini-n782 dedup-lens rows 34-35): attributed_results()
    (and, before it, suite_totals()/summarize()) did `except Exception:
    continue` over each report file, so a report that failed to load VANISHED
    from the totals -- an incomplete result set then read as a complete one.
    Same disease as cassini-n782 (absence of evidence rendered as evidence of
    absence), on a different evidence source (post-run JSON, not the docker
    poll). Must say "N reports unreadable" instead of silently shrinking the
    denominator.
    """

    def _corrupt_report(self, root: str, suite: str) -> str:
        stamp = os.path.join(root, "test-results", "innet_140826_1200")
        os.makedirs(stamp, exist_ok=True)
        path = os.path.join(stamp, f"{suite}.json")
        with open(path, "w") as fh:
            fh.write("{not valid json")
        return stamp

    def test_attributed_results_warns_when_a_report_cannot_be_read(self, tmp_path, capsys) -> None:
        _write_report(str(tmp_path), "unit", {"passed": 5, "total": 5})
        self._corrupt_report(str(tmp_path), "bdd")

        m = manifest.Manifest(run_id="r1", wid="sa-x", suites=(), exit_code=0, results_dirs=("innet_140826_1200",))
        attributed = results.attributed_results(m, str(tmp_path))

        assert isinstance(attributed, results.AttributedResults)
        assert "unit" in attributed.totals, "the readable report must still be counted"
        assert "bdd" not in attributed.totals, "the corrupt report cannot contribute real numbers"
        assert len(attributed.unreadable) == 1
        assert attributed.unreadable[0][0] == "bdd", (
            f"the unreadable entry does not NAME the suite it belongs to: {attributed.unreadable!r}"
        )
        err = capsys.readouterr().err
        assert "1" in err and "unreadable" in err.lower(), (
            f"the unreadable report vanished with no warning at all: {err!r}"
        )
        assert "bdd" in err, f"the warning never names WHICH report could not be read: {err!r}"

    def test_attributed_results_says_nothing_when_every_report_is_readable(self, tmp_path, capsys) -> None:
        _write_report(str(tmp_path), "unit", {"passed": 5, "total": 5})

        m = manifest.Manifest(run_id="r1", wid="sa-x", suites=(), exit_code=0, results_dirs=("innet_140826_1200",))
        results.attributed_results(m, str(tmp_path))

        err = capsys.readouterr().err
        assert "unreadable" not in err.lower(), f"a false unreadable warning fired with nothing wrong: {err!r}"

    def test_summarize_names_the_unreadable_count_in_its_own_output(self, tmp_path) -> None:
        _write_report(str(tmp_path), "unit", {"passed": 5, "total": 5})
        self._corrupt_report(str(tmp_path), "bdd")

        lines = _summarize(str(tmp_path))
        joined = "\n".join(lines)

        assert "unreadable" in joined.lower(), (
            f"summarize()'s own printed output never names the unreadable report:\n{joined}"
        )
        assert "1" in joined, f"the unreadable count itself is missing:\n{joined}"

    def test_summarize_still_lists_the_readable_suites_totals(self, tmp_path) -> None:
        """The denominator shrinking silently is the actual disease -- confirm
        the readable suite's own numbers are untouched by the corrupt sibling."""
        _write_report(str(tmp_path), "unit", {"passed": 5, "total": 5})
        self._corrupt_report(str(tmp_path), "bdd")

        lines = _summarize(str(tmp_path))
        line = next(line for line in lines if line.strip().startswith("unit"))
        assert "5p" in line and "(5 total)" in line, f"the readable suite's own numbers moved: {line!r}"


class TestATruncatedReportForADeclaredSuiteIsNotCalledMissing:
    """cassini-y3dv. Run sa-8b2a9481's `integration.json` landed as 7,630,884
    bytes ending mid-string -- `json.loads` reported `Expecting ',' delimiter
    ... (char 7630884)`, an offset EQUAL to the file size, i.e. EOF mid-token.
    1081 test results and ~28 minutes of suite wall-clock were in that file.

    cassini said, correctly for a different fact and falsely for this one:

        integration    ⚠ MISSING -- the runner declared this suite for this
        invocation and no report for it landed

    A 7.6 MB report DID land. The two facts need different lines because they
    need different NEXT ACTIONS: MISSING can mean the suite crashed before it
    cost anything, while a report that landed unparseable means the wall-clock
    was spent and only a re-run recovers the results.
    """

    def _truncated_report(self, root: str, suite: str, *, declared: str | None = None) -> str:
        """A report cut mid-write: valid JSON up to the cut, then EOF. The
        live artifact's exact signature -- the decoder runs out of buffer
        while expecting the next delimiter, so `e.pos` lands ON the file
        size."""
        stamp = os.path.join(root, "test-results", "innet_140826_1200")
        os.makedirs(stamp, exist_ok=True)
        with open(os.path.join(stamp, f"{suite}.json"), "w") as fh:
            fh.write('{"summary": {"total": 1081, "passed": 900}, "tests": [{"nodeid": "test_a"')
        if declared is not None:
            with open(os.path.join(stamp, ".suites"), "w") as fh:
                fh.write(f"{declared}\n")
        return stamp

    def _lines(self, root: str) -> list[str]:
        return _summarize(root)

    def test_a_declared_suite_whose_report_is_truncated_is_not_reported_missing(self, tmp_path) -> None:
        _write_report(str(tmp_path), "unit", {"passed": 5, "total": 5})
        self._truncated_report(str(tmp_path), "integration", declared="unit,integration")

        joined = "\n".join(self._lines(str(tmp_path)))

        assert "no report for it landed" not in joined, (
            "a 7.6 MB report that landed and could not be parsed was described as "
            f"'no report for it landed' -- factually false:\n{joined}"
        )
        assert "MISSING" not in joined, f"a present-but-unparseable report was labelled MISSING:\n{joined}"

    def test_the_line_names_the_suite_and_says_a_report_landed_unparseable(self, tmp_path) -> None:
        _write_report(str(tmp_path), "unit", {"passed": 5, "total": 5})
        self._truncated_report(str(tmp_path), "integration", declared="unit,integration")

        lines = self._lines(str(tmp_path))
        named = [ln for ln in lines if "integration" in ln]

        assert named, f"the truncated suite got no line of its own at all: {lines!r}"
        assert any("CORRUPT" in ln for ln in named), (
            f"the line naming `integration` must label it distinctly, loudly: {named!r}"
        )
        joined = "\n".join(named)
        assert "truncated" in joined.lower(), (
            f"the truncation signature (EOF mid-token) never reached the reader: {joined!r}"
        )
        assert "re-run" in joined.lower(), (
            f"the only recovery -- a re-run -- is not stated, so the reader cannot act: {joined!r}"
        )

    def test_a_declared_suite_with_no_file_at_all_still_says_missing(self, tmp_path) -> None:
        """The twin fact keeps its own wording -- the distinction is only
        worth anything if BOTH halves stay distinguishable."""
        _write_report(str(tmp_path), "unit", {"passed": 5, "total": 5})
        stamp = os.path.join(str(tmp_path), "test-results", "innet_140826_1200")
        with open(os.path.join(stamp, ".suites"), "w") as fh:
            fh.write("unit,quality\n")

        joined = "\n".join(self._lines(str(tmp_path)))

        assert "MISSING" in joined and "no report for it landed" in joined, (
            f"a genuinely absent suite lost its own MISSING wording:\n{joined}"
        )
        assert "CORRUPT" not in joined, f"an absent suite was mislabelled as a corrupt report:\n{joined}"

    def test_the_corrupt_suite_is_not_also_counted_by_the_generic_unreadable_line(self, tmp_path) -> None:
        """One suite, one line. The generic "N report(s) unreadable" line
        still exists for reports of suites the runner never declared, but a
        suite already given a CORRUPT line of its own must not be reported a
        second time in a different shape."""
        _write_report(str(tmp_path), "unit", {"passed": 5, "total": 5})
        self._truncated_report(str(tmp_path), "integration", declared="unit,integration")

        lines = self._lines(str(tmp_path))
        generic = [ln for ln in lines if "unreadable" in ln.lower()]

        assert not generic, f"the corrupt suite was reported twice, in two different shapes: {generic!r}"

    def test_an_undeclared_suites_unreadable_report_still_gets_the_generic_line(self, tmp_path) -> None:
        """The generic line keeps its job: a report the runner never declared
        cannot be reconciled into `corrupt`, and must not vanish either."""
        _write_report(str(tmp_path), "unit", {"passed": 5, "total": 5})
        self._truncated_report(str(tmp_path), "integration", declared="unit")

        lines = self._lines(str(tmp_path))
        generic = [ln for ln in lines if "unreadable" in ln.lower()]

        assert generic, f"an unreadable report for an undeclared suite vanished entirely: {lines!r}"
        assert any("integration" in ln for ln in generic), (
            f"the generic unreadable line never names which report it means: {generic!r}"
        )

    def test_reconcile_gate_separates_corrupt_from_missing(self, tmp_path) -> None:
        """The partition itself, at the one function that decides it."""
        _write_report(str(tmp_path), "unit", {"passed": 5, "total": 5})
        self._truncated_report(str(tmp_path), "integration", declared="unit,integration,quality")

        m = manifest.Manifest(run_id="r1", wid="sa-x", suites=(), exit_code=0, results_dirs=("innet_140826_1200",))
        attributed = results.attributed_results(m, str(tmp_path))
        assert isinstance(attributed, results.AttributedResults)

        gate = results.reconcile_gate(
            attributed,
            runner_declared=results.runner_declared_suites(attributed.dirs),
            profile_declared=(),
        )

        assert gate.corrupt == ("integration",), (
            f"the suite whose report landed unparseable is not in `corrupt`: {gate!r}"
        )
        assert gate.missing == ("quality",), f"the genuinely absent suite is not in `missing` alone: {gate!r}"
