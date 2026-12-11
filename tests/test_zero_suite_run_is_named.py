"""A run that executed nothing says so, instead of reporting a bare exit code.

cassini-i480. A provisioning failure -- the stack never came up, so no suite ever
ran -- finishes with a non-zero exit and no reports at all. `cassini status` then
prints `state : finished, exit=1` and stops, which is indistinguishable from a
real test failure. The person reading it goes looking for a broken test that does
not exist.

reconcile() already has the sentence for this. It attributes a cause when the
exit code and the suite totals disagree, and it was built for exactly this shape
(run sa-602eec0b exited 1 over 0 bad outcomes because a security audit could not
find `uvx`). But it is gated on `if totals:` -- so the branch that exists to say
"NOT the tests" cannot fire in the one case where there are no numbers at all.
Absence of evidence renders as a bare exit code.

The fix needs the RECORD to carry what executed, because nothing else can tell
the two silences apart. Manifest.suites is the DECLARED suite list and is
legitimately empty for an ordinary bare full run (cassini-vss: "an empty
statement is silence, not a claim"), so it cannot answer this.

TRI-STATE, and that is the whole difficulty. "Zero suites executed" and "I could
not read what executed" both arrive as no numbers, and only the first is a
provisioning failure. Collapsing them would redden every full run whose reports
could not be read -- the false-red supervisor.py:242-269's own gate comment warns
about, and cassini-n782's disease in a new place.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cassini import labels, main, results, state
from cassini.model import DaemonTime, Observation, PollStatus, Reading, RunState

WID = "sa-i4800001"
RUN_ID = "run-PROV1111"
WORKDIR = f"/srv/sa-runs/{WID}"


def _finished_run() -> RunState:
    obs = Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-08-19T12:00:00.000000000Z",
                "ExitCode": 1,
                "FinishedAt": "2026-08-19T12:04:00.000000000Z",
            },
            "Config": {
                "Labels": {
                    labels.OWNER: labels.OWNER_VALUE,
                    labels.ROLE: labels.Role.SUPERVISOR.value,
                    labels.KIND: labels.Kind.RUN.value,
                    labels.WID: WID,
                    labels.RUN_ID: RUN_ID,
                    labels.WORKDIR: WORKDIR,
                }
            },
        }
    )
    return RunState(observed_at=DaemonTime(info={"SystemTime": "2026-08-19T12:05:00.000000000Z"}), containers=(obs,))


@pytest.fixture
def a_finished_run_with_no_reports(monkeypatch):
    """A run that ended non-zero and produced no suite reports at all."""
    run = _finished_run()
    polled = PollStatus(
        reachable=Reading.YES,
        poll_complete=Reading.YES,
        container_census=1,
        observed_at=DaemonTime(info={"SystemTime": "2026-08-19T12:05:00.000000000Z"}),
        runs={f"{WID}:{RUN_ID}": run},
    )
    monkeypatch.setattr(state, "list_runs", lambda *a, **k: polled)
    monkeypatch.setattr(
        main.results, "pull_reports", lambda dest, root, **kw: results.PullResult(reports=True, manifest=True)
    )
    monkeypatch.setattr(main.results, "summarize", lambda *a, **k: [])
    # No local pulled manifest exists in this fixture's tmp-less world, so
    # attribution genuinely cannot succeed -- Unattributable is the honest
    # answer, not a mock standing in for a real one (cassini-8aob:
    # attribute() is the single accessor reconcile() now goes through, in
    # place of the old identity-free suite_totals()/latest_stamp_dir() pair).
    monkeypatch.setattr(
        main.results, "attribute", lambda root, expected_id: results.Attribution(None, results.Unattributable("n/a"))
    )
    return monkeypatch


def _status_with(monkeypatch, *, executed) -> str:
    record = SimpleNamespace(run_id=RUN_ID, wid=WID, exit_code=1, worktree=None, branch=None, executed=executed)
    # remote_manifest_verified() calls remote_manifest_unchecked() internally
    # (cassini-8aob), so mocking the unchecked read alone satisfies BOTH of
    # reconcile()'s remote-manifest call sites (the header's unfiltered read,
    # and the identity-verified check below it) -- record.run_id == RUN_ID
    # matches `run.run_id` exactly, so the verified call's own comparison
    # passes for real rather than being separately mocked away.
    monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: record)
    from typer.testing import CliRunner

    result = CliRunner().invoke(main.app, ["status", WID])
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result.output.lower()


class TestARunThatExecutedNothingIsNamed:
    def test_zero_executed_reads_as_a_provisioning_failure(self, a_finished_run_with_no_reports):
        """cassini-i480 itself. The run is known to have executed nothing, so
        the exit code is known NOT to be a test result."""
        out = _status_with(a_finished_run_with_no_reports, executed=0)

        assert any(w in out for w in ("provision", "executed nothing", "no suites ran")), (
            f"a run that executed zero suites reported only its exit code, which reads exactly like "
            f"a real test failure: {out!r}"
        )

    def test_an_unknown_executed_count_is_not_called_a_provisioning_failure(self, a_finished_run_with_no_reports):
        """The tri-state, and the half that is easy to get wrong. An unreadable
        report is not evidence that nothing ran. Calling it a provisioning
        failure would redden every full run whose reports could not be read."""
        out = _status_with(a_finished_run_with_no_reports, executed=None)

        assert "provision" not in out, (
            f"an UNKNOWN executed count was reported as a provisioning failure — absence of evidence "
            f"rendered as evidence of absence: {out!r}"
        )
        assert any(w in out for w in ("could not", "unknown", "no report")), (
            f"an unknown executed count said nothing at all, leaving a bare exit code: {out!r}"
        )

    def test_a_run_that_did_execute_is_not_called_a_provisioning_failure(self, a_finished_run_with_no_reports):
        """The other negative. Tests ran and the reports are merely missing
        locally; that is not a provisioning failure either."""
        out = _status_with(a_finished_run_with_no_reports, executed=42)

        assert "provision" not in out, f"a run that executed 42 tests was called a provisioning failure: {out!r}"
