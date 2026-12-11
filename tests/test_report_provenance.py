"""Run provenance beside pytest reports must not become an imaginary suite."""

import json

from cassini import manifest, results


def test_run_provenance_stays_on_disk_without_entering_suite_accounting(tmp_path):
    stamp = tmp_path / "test-results" / "innet_091226_1600"
    stamp.mkdir(parents=True)
    report = {"summary": {"total": 1, "passed": 1}, "tests": [{"nodeid": "test_ok", "outcome": "passed"}]}
    (stamp / "bdd_e2e.json").write_text(json.dumps(report))
    (stamp / ".suites").write_text("bdd_e2e\n")
    # Shape produced by SalesAgent scripts.audit.run_identity.document.
    metadata = {
        "schema": 1,
        "run": stamp.name,
        "started_utc": "2026-12-09T16:00:00Z",
        "host": "fixture-worker",
        "commit": "1" * 40,
        "branch": "work/fixture",
        "detached": False,
        "tree": "clean",
        "source": "git",
        "unidentified_because": None,
        "adcp": {"spec_version": "3.2.1", "distribution": "fixture"},
        "gam_network": "fixture",
    }
    provenance = stamp / "meta.json"
    provenance.write_text(json.dumps(metadata))
    original = provenance.read_bytes()
    record = manifest.Manifest(
        run_id="r1", wid="sa-fixture", exit_code=0, suites=("bdd_e2e",), results_dirs=(stamp.name,)
    )
    attributed = results.attributed_results(record, str(tmp_path))
    assert isinstance(attributed, results.AttributedResults)
    assert set(attributed.totals) == {"bdd_e2e"}
    assert [name for name, _ in attributed.loaded] == ["bdd_e2e"]
    gate = results.reconcile_gate(attributed, runner_declared=("bdd_e2e",), profile_declared=("bdd_e2e",))
    assert gate.undeclared == ()
    lines = "\n".join(results.summarize(record, attributed, str(tmp_path), declared=("bdd_e2e",)))
    assert "meta" not in lines
    assert "STALE" not in lines
    assert provenance.read_bytes() == original


def test_a_real_pytest_suite_named_meta_is_still_counted(tmp_path):
    (tmp_path / "meta.json").write_text(json.dumps({"summary": {"total": 1, "failed": 1}, "tests": []}))
    totals, unreadable, loaded = results._read_suite_reports(str(tmp_path))
    assert totals["meta"]["failed"] == 1
    assert [name for name, _ in loaded] == ["meta"]
    assert not unreadable


def test_unreadable_report_is_still_named_beside_provenance(tmp_path):
    (tmp_path / "unit.json").write_text('{"summary":')
    totals, unreadable, loaded = results._read_suite_reports(str(tmp_path))
    assert not totals and not loaded
    assert unreadable[0][0] == "unit"
