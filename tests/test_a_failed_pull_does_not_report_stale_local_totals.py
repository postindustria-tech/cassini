"""cassini-fiut: `reconcile()` (and `fetch`, which is only ever a thin
wrapper around it — see below) printed a full six-suite results table, a
`cause` diagnosis, and a `results -> ...` path even when this run's own
test-results/ never arrived. Every number in that table came from whatever
this worktree's local `test-results/` directory already held — leftover data
from some earlier, unrelated invocation — with zero connection to the run
just asked about.

## Two layers, not one

Layer 1 (this file's original scope): `reconcile()` checked
`results.pull_reports()`'s return value only to print a warning, then
unconditionally read totals/cause/the suite table from local disk regardless
of that result.

Layer 2 (cassini-1e's own follow-up, `results.pull_reports()` itself,
landed as commit b31e6fe before this fix reached main): `pull_reports()` used
to OR the run's own MANIFEST landing into the SAME boolean as the suite
reports landing. A provisioning failure lands its manifest (so the box is
reachable and the run is diagnosable) but produces no suite reports at all --
and the combined boolean called that "something arrived", so a Layer-1 fix
gated on the bare boolean would still walk straight past the warning into the
stale local table for exactly this case. `pull_reports()` now returns a
`PullResult(reports: bool, manifest: bool)` NamedTuple so the two facts can
never be silently conflated again.

## The fix under test

`reconcile()` reads `pulled = results.pull_reports(dest, root)` once.
`pulled.reports` (never the tuple itself, which is a NamedTuple and therefore
ALWAYS TRUTHY) gates whether `results.suite_totals(root)` runs at all
(forced to `{}` instead when False), and whether `stale_report_note()` /
`results.summarize()` (the table) run at all. `pulled.manifest` is consulted
ONLY for the warning's wording -- "the run's own record arrived but it
produced no suite reports" vs. "nothing was pulled at all" -- never to decide
whether local test-results/ can be trusted.

Forcing `totals = {}` (rather than skipping the whole diagnosis block)
routes a failed pull through the SAME "no reports" diagnosis (`elif not
totals:`, keyed off the MANIFEST's own `executed` count via the separate
`run_manifest()`/`read_remote()` read at the top of `reconcile()` -- not off
`pulled.manifest`) that a genuinely empty pull already took, instead of
adding a third branch that could drift from those two. Before this fix, a
real zero-suite provisioning failure with stale-but-non-empty local totals
sitting around made `totals` truthy, defeating that diagnosis (cassini-i480,
silently reopened) and misrouting into "cause: NOT the tests" using numbers
from a run that never produced them.

`stale_report_note()` itself is untouched: its own docstring names its
soft-warning shape (state a caveat, but still print the table) as
INTENTIONAL for the slice case, and this fix does not touch that -- it only
gates whether `stale_report_note()` is reached, on `pulled.reports`, not what
it does once reached.

## Why `fetch` needs no separate fix

`fetch()` (main.py) resolves a target and calls `main.reconcile(...)`
directly -- it has no totals-printing logic of its own. Fixing `reconcile()`
fixes `fetch` and `status` (also built on `reconcile()`) together.

## Why these tests stub `sync.rsync_pull`, not `results.pull_reports()`

A test that stubs `pull_reports()`'s return value directly never exercises
the aggregation `pull_reports()` itself does over its three transfers
(test-results/, coverage.json, htmlcov/) plus the manifest -- which is
exactly the boundary Layer 2's bug lived on. Stubbing `sync.rsync_pull`
instead, keyed on which path it was asked to copy, produces the real
`PullResult` shape `pull_reports()` actually builds, the same substitution
`tests/test_a_pull_that_copied_nothing_says_so.py` uses one layer down.
"""

from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone

import pytest

from cassini import main, manifest, model, results, runtime
from cassini.labels import NS
from tests import capabilities
from tests.test_model import daemon_at


def _finished_run(*, run_id: str, wid: str) -> model.RunState:
    """A supervisor that has already exited -- is_running is False purely
    from its own container state, no docker call involved. Copied from
    test_reconcile_manifest_identity.py's own helper of the same shape."""
    obs = model.Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-08-17T10:00:00.000000000Z",
                "ExitCode": 0,
                "FinishedAt": "2026-08-17T10:05:00.000000000Z",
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
    return model.RunState(observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"), containers=(obs,))


@pytest.fixture
def local_transport(monkeypatch):
    """The transport substitution `reconcile()`'s own manifest read
    (`run_manifest` -> `read_remote`) needs to run for real against a local
    path, without reaching any network. `results.pull_reports()`'s own
    internal `sync.rsync_pull` calls are stubbed per-test below -- never
    `pull_reports()` itself -- so its real aggregation logic runs.

    Patches `runtime.run_remote`, not `main.run_remote`: cassini-1u9o moved
    read_remote() into sync.py, which calls the qualified
    `runtime.run_remote(...)` -- a different namespace binding than the bare
    name main.py used to resolve internally.
    """

    def local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)

    monkeypatch.setattr(runtime, "_run_remote", local_run_remote)


def _stub_rsync_pull(monkeypatch, *, manifest_arrives: bool, reports_arrive: bool):
    """Drives `results.pull_reports()`'s REAL aggregation over its four
    transfers, keyed on which path it was asked to copy -- the same shape
    `test_a_pull_that_copied_nothing_says_so.py` uses one layer down. Never
    stubs `pull_reports()`'s return value directly: that would skip the exact
    aggregation Layer 2's bug lived in."""

    def rsync_pull(remote: str, local: str) -> bool:
        if remote.endswith(manifest.MANIFEST_NAME):
            return manifest_arrives
        return reports_arrive

    monkeypatch.setattr(results.sync, "rsync_pull", rsync_pull)


def _leftover_stale_reports(root, *, stamp="innet_100826_0900", suites=None):
    """A non-empty local test-results/ directory with plausible-looking
    per-suite numbers -- exactly the shape the bug report's own leftover
    directory had. Present regardless of whether THIS run's pull succeeds;
    that is the whole point of this bug. Since `sync.rsync_pull` is stubbed
    above (no real file copy happens), this is the only source of whatever
    reconcile() might read from local disk."""
    suites = suites or {"unit": {"total": 100, "passed": 100, "failed": 0}}
    stamp_dir = root / "test-results" / stamp
    stamp_dir.mkdir(parents=True)
    for name, summary in suites.items():
        (stamp_dir / f"{name}.json").write_text(json.dumps({"summary": summary}))
    return stamp_dir


class TestAFailedPullPrintsNoTotalsCauseOrTable:
    def test_manifest_only_arrival_suppresses_totals_cause_and_table(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """The flagship, previously-unreached case (cassini-1e's own flag): a
        provisioning failure lands its MANIFEST and no suite reports --
        `PullResult(reports=False, manifest=True)`. This is what let the bug
        survive a naive `if not pull_reports(...)` gate, since the old combined
        boolean read this as "something arrived"."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        manifest.write(
            str(dest),
            manifest.Manifest(run_id="run-X", wid="sa-fiut", suites=(), exit_code=1, executed=0),
        )
        # Non-empty LOCAL leftover data, unrelated to this run -- the exact
        # shape that let the bug through: an empty local dir was already
        # caught by the pre-existing `elif not totals:` branch.
        _leftover_stale_reports(root)

        _stub_rsync_pull(monkeypatch, manifest_arrives=True, reports_arrive=False)

        run = _finished_run(run_id="run-X", wid="sa-fiut")
        main.reconcile(capabilities.observer(), "sa-fiut", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "reports: the run's own record arrived but it produced no suite reports" in err, (
            f"the manifest-only-arrival case must be named as such, not as 'nothing was pulled' (which "
            f"would be false) or silently passed through:\n{err}"
        )
        assert "state  : finished, exit=1" in err, (
            f"the manifest's own exit code is independent of the local pull and must still print:\n{err}"
        )
        # `executed=0` on the manifest read at the top of reconcile() (a
        # SEPARATE read_remote() call, not `pulled.manifest`) makes this
        # diagnosable as a genuine provisioning failure -- sourced from the
        # manifest, not from the unrelated local leftover data.
        assert "cause  : provisioning failed" in err, (
            f"a zero-suite provisioning failure must still be diagnosed as such, sourced from the "
            f"manifest's own executed count:\n{err}"
        )
        assert "NOT the tests" not in err, (
            f"a diagnosis derived from the unrelated local leftover totals was printed despite reports "
            f"never arriving:\n{err}"
        )
        assert "unit" not in err, (
            f"a per-suite table line sourced from unrelated local leftover data was printed:\n{err}"
        )
        assert "results →" not in err, f"a results path pointing at unrelated local leftover data was printed:\n{err}"

    def test_nothing_at_all_arriving_suppresses_totals_cause_and_table(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """The simpler case -- `PullResult(reports=False, manifest=False)` --
        already caught by the original Layer-1 fix, kept as a regression guard
        now that the gate is `.reports` on a NamedTuple rather than a bare
        bool."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        manifest.write(str(dest), manifest.Manifest(run_id="run-X", wid="sa-fiut", suites=("unit",), exit_code=1))
        _leftover_stale_reports(root)

        _stub_rsync_pull(monkeypatch, manifest_arrives=False, reports_arrive=False)

        run = _finished_run(run_id="run-X", wid="sa-fiut")
        main.reconcile(capabilities.observer(), "sa-fiut", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "reports: nothing was pulled" in err, f"the existing warning must still print:\n{err}"
        assert "state  : finished, exit=1" in err, (
            f"the manifest's own exit code is independent of the local pull and must still print:\n{err}"
        )
        # An honest "could not determine" cause line is fine here -- it is
        # sourced from the MANIFEST's own (absent) `executed` count, not from
        # the local leftover directory, and claims nothing about it.
        assert "cause  : could not determine" in err, (
            f"an honest 'could not determine', sourced only from the manifest, should still print:\n{err}"
        )
        assert "NOT the tests" not in err, (
            f"a diagnosis derived from the unrelated local leftover totals was printed despite a failed pull:\n{err}"
        )
        assert "unit" not in err, (
            f"a per-suite table line sourced from unrelated local leftover data was printed:\n{err}"
        )
        assert "results →" not in err, f"a results path pointing at unrelated local leftover data was printed:\n{err}"

    def test_pull_success_still_prints_totals_cause_and_table(self, monkeypatch, tmp_path, local_transport, capsys):
        """Not a regression guard against fixing the wrong thing: the working
        path -- `PullResult(reports=True, manifest=True)` -- must still print
        its normal summary."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        manifest.write(str(dest), manifest.Manifest(run_id="run-X", wid="sa-fiut", suites=("unit",), exit_code=0))
        stamp_dir = _leftover_stale_reports(
            root, stamp="innet_170826_1200", suites={"unit": {"total": 5993, "passed": 5993, "failed": 0}}
        )
        (stamp_dir / ".suites").write_text("unit")
        # The LOCAL pulled copy `results.attribute()` now reads (cassini-8aob)
        # -- `_stub_rsync_pull` below fakes the transfer signal only, it does
        # not copy real bytes, so this simulates what a real pull_reports()
        # would have landed: this run's OWN manifest, naming its own stamp
        # directory as its results_dirs.
        manifest.write(
            str(root / "test-results"),
            manifest.Manifest(
                run_id="run-X", wid="sa-fiut", suites=("unit",), exit_code=0, results_dirs=("innet_170826_1200",)
            ),
        )

        _stub_rsync_pull(monkeypatch, manifest_arrives=True, reports_arrive=True)

        run = _finished_run(run_id="run-X", wid="sa-fiut")
        main.reconcile(capabilities.observer(), "sa-fiut", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "reports: nothing was pulled" not in err, f"a successful pull must not print the failure warning:\n{err}"
        assert "reports: the run's own record arrived" not in err, (
            f"a successful pull must not print the manifest-only-arrival warning either:\n{err}"
        )
        assert "state  : finished, exit=0" in err
        assert "unit" in err, f"a successful pull's own suite table must still print:\n{err}"


class TestStaleReportNotesOwnSliceCaseBehaviorIsUnchanged:
    """cassini-fiut's fix must not touch `stale_report_note()`'s own
    behavior for the case its docstring names as intentional: a slice's
    fresher local report sitting next to an OLDER full run's own totals
    still prints the totals table, with only a warning caveat above it --
    never a suppression. Exercised here through a SUCCESSFUL pull
    (`PullResult(reports=True, manifest=True)`), matching the bug report's
    own account of why this reproduces: local `cassini test <suite>` activity
    concurrent with a box run does not stop that box run's own pull from
    succeeding."""

    def test_a_stale_local_report_still_warns_without_suppressing_the_table(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        manifest.write(str(dest), manifest.Manifest(run_id="run-X", wid="sa-fiut", suites=("unit",), exit_code=0))
        # Written well BEFORE run_started -- stale_report_note()'s own
        # trigger condition.
        stamp_dir = _leftover_stale_reports(
            root, stamp="innet_100826_0500", suites={"unit": {"total": 42, "passed": 42, "failed": 0}}
        )
        (stamp_dir / ".suites").write_text("unit")
        # The LOCAL pulled copy `results.attribute()` now reads (cassini-8aob)
        # -- see the sibling test above for why this is written directly
        # rather than relying on `_stub_rsync_pull`'s fake transfer signal.
        manifest.write(
            str(root / "test-results"),
            manifest.Manifest(
                run_id="run-X", wid="sa-fiut", suites=("unit",), exit_code=0, results_dirs=("innet_100826_0500",)
            ),
        )

        _stub_rsync_pull(monkeypatch, manifest_arrives=True, reports_arrive=True)

        run_started = datetime(2026, 8, 10, 9, 0, tzinfo=timezone.utc)
        run = _finished_run(run_id="run-X", wid="sa-fiut")
        main.reconcile(capabilities.observer(), "sa-fiut", str(dest), started=run_started, run=run)
        err = capsys.readouterr().err

        assert "before this run started" in err, f"stale_report_note()'s own warning must still fire:\n{err}"
        assert "unit" in err, (
            f"stale_report_note()'s docstring is explicit this is a warning, not a suppression -- the table "
            f"must still print alongside it:\n{err}"
        )
