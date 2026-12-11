"""cassini-d7v6 symptom B: `status`/`fetch` never say WHICH run they answered
about, so a poller watching one run cannot tell its subject was silently
replaced.

`cassini wid` is a pure function of the worktree PATH (cassini-zn0), so a
`cassini test` slice and every `cassini run` invocation from one worktree
share it. `main.latest_of` already picks exactly one "this worktree's run"
out of however many exist -- correctly, per cassini-zn0/cassini-0rz. But once
it has picked, `main.reconcile()` printed only the WID, never the run's own
`run_id`: a poller that launched run A, saved nothing but the wid (the only
thing `cassini run --detach` ever hands back), and later polled `cassini
status <wid>` again had no way to notice that A finished/was killed and a
DIFFERENT run B was now answering under the same wid. Two consecutive polls
of a genuinely different run read byte-identical on every field that
mattered.

The reported incident: a poller watched run A, run A was killed, a
replacement run B was dispatched under the same wid, the poller kept polling
and reported on B with no indication the subject had changed, then "completed"
on loop exhaustion -- reading exactly like run A finishing normally.

The fix: `reconcile()` always names the concrete run_id it is reporting on,
and when a caller supplied one explicitly (the `wid:run_id` composite
cassini stats/top's RUN column shows, cassini-qf6) that no longer matches
what the box actually answered, it says so LOUDLY rather than silently
substituting a different run's result.

Built the same way tests/test_model.py builds a RunState: real labelled
Observations, not a hand-rolled duck type, so `reconcile()`'s calls into
`run.phase`/`run.orphaned`/`run.unhealthy_required`/`run.quiet_for` are the
real properties, not stubs that could silently drift from the shipped shape.
"""

from __future__ import annotations

import pytest

from cassini import labels, main
from cassini.model import DaemonTime, Observation, PollStatus, Reading, RunState


def daemon_at(iso: str) -> DaemonTime:
    return DaemonTime(info={"SystemTime": iso})


def _supervisor_obs(*, wid: str, run_id: str, workdir: str, running: bool = True) -> Observation:
    return Observation(
        {
            "State": {"Running": running, "StartedAt": "2026-08-19T12:00:00.000000000Z", "ExitCode": 0},
            "Config": {
                "Labels": {
                    labels.OWNER: labels.OWNER_VALUE,
                    labels.ROLE: labels.Role.SUPERVISOR.value,
                    labels.KIND: labels.Kind.RUN.value,
                    labels.WID: wid,
                    labels.RUN_ID: run_id,
                    labels.WORKDIR: workdir,
                }
            },
        }
    )


def _run_state(*, wid: str, run_id: str, workdir: str, running: bool = True) -> RunState:
    obs = _supervisor_obs(wid=wid, run_id=run_id, workdir=workdir, running=running)
    return RunState(observed_at=daemon_at("2026-08-19T12:05:00.000000000Z"), containers=(obs,))


def _cli_output(monkeypatch, command, run, *, arg=None):
    """Stubs the POLL, not `latest_run_or_unknown`.

    `status`/`fetch` resolve through main.resolve_target(), which takes ONE poll
    and derives both the run it reports on and any sibling run it must disclose
    from that single reading (cassini-dc24). It therefore no longer calls
    `latest_run_or_unknown`, so stubbing that helper stubbed nothing and the
    command reached for a real box.

    Every assertion in this file is unchanged, and so is every scenario: the
    same RunState still comes back for the same wid. Only the seam moved, one
    layer down, to the poll the production code actually performs now.
    """
    status = PollStatus(
        reachable=Reading.YES,
        poll_complete=Reading.YES,
        container_census=1,
        observed_at=daemon_at("2026-08-19T12:05:00.000000000Z"),
        runs={f"{run.wid}:{run.run_id}": run},
    )
    monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: status)
    from typer.testing import CliRunner

    result = CliRunner().invoke(main.app, [command, arg or run.wid])
    return result.output


# `status` and `fetch` are both built on reconcile() (main.py's own docstring:
# "the plain idempotent primitive `status` is built from") and must not
# diverge -- parametrized over both rather than duplicated per-command, so a
# fix landing in one and not the other fails here instead of shipping silently
# half-done.
@pytest.mark.parametrize("command", ["status", "fetch"])
class TestStatusAndFetchNameWhichRunTheyAnswered:
    """The fix: the concrete run_id is always in the output, so a poller has
    something to diff between two polls."""

    def test_a_live_runs_own_run_id_appears_in_output(self, monkeypatch, command):
        run_a = _run_state(wid="sa-aaaaaaaa", run_id="run-AAAA1111", workdir="/srv/sa-runs/sa-aaaaaaaa")

        out = _cli_output(monkeypatch, command, run_a)

        assert "run-AAAA1111" in out, f"{command} never names the concrete run it is reporting on"

    def test_two_different_runs_of_the_same_wid_produce_distinguishable_text(self, monkeypatch, command):
        """Run A killed, run B dispatched under the same wid -- `cassini status
        <wid>` (all a poller ever had to ask with) must not read the same for
        both, or nothing distinguishes "A is still going" from "A is gone and
        this is B"."""
        run_a = _run_state(wid="sa-bbbbbbbb", run_id="run-AAAA1111", workdir="/srv/sa-runs/sa-bbbbbbbb")
        run_b = _run_state(wid="sa-bbbbbbbb", run_id="run-BBBB2222", workdir="/srv/sa-runs/sa-bbbbbbbb")

        out_a = _cli_output(monkeypatch, command, run_a)
        out_b = _cli_output(monkeypatch, command, run_b)

        assert out_a != out_b, f"two different runs of one wid produced identical {command} text"
        assert "run-AAAA1111" in out_a
        assert "run-BBBB2222" in out_b

    def test_a_caller_supplied_run_id_that_no_longer_matches_is_flagged_loudly(self, monkeypatch, command):
        """`status`/`fetch` accept a `wid:run_id` composite (the RUN column's own
        shape, cassini-qf6). Asking specifically about a run that has since
        been replaced must say so, not silently report the new run's result
        as though it were the one asked about."""
        run_b = _run_state(wid="sa-cccccccc", run_id="run-BBBB2222", workdir="/srv/sa-runs/sa-cccccccc")

        # Asking specifically about run A, which is no longer the answer.
        out = _cli_output(monkeypatch, command, run_b, arg="sa-cccccccc:run-AAAA1111")

        lowered = out.lower()
        assert any(w in lowered for w in ("mismatch", "replaced", "different run", "subject")), (
            f"a caller-requested run id that no longer matches was not flagged: {out!r}"
        )
        assert "run-BBBB2222" in out, "the run actually being reported must still be named"

    def test_a_caller_supplied_run_id_that_still_matches_is_not_flagged(self, monkeypatch, command):
        """The inverse -- otherwise a command that always screams 'mismatch'
        would pass the test above trivially."""
        run_a = _run_state(wid="sa-dddddddd", run_id="run-AAAA1111", workdir="/srv/sa-runs/sa-dddddddd")

        out = _cli_output(monkeypatch, command, run_a, arg="sa-dddddddd:run-AAAA1111")

        lowered = out.lower()
        assert not any(w in lowered for w in ("mismatch", "replaced", "different run", "subject")), (
            f"a matching run id was flagged as though it had changed: {out!r}"
        )


class TestFollowNamesWhichRunItWasAskedToFollow:
    """`follow` has the identical defect shape to `status`/`fetch` (same
    resolve_wid()-discards-run_id pattern, cassini-p0gc.4's codebase scan) but
    a different code path -- it streams a supervisor's logs via
    lifecycle.follow_supervisor rather than calling reconcile(), so it needs
    its own coverage rather than inheriting status/fetch's.
    """

    def _follow_output(self, monkeypatch, run, *, arg=None, follow_rc=0):
        """Stubs the POLL, for the same reason `_cli_output` does.

        `follow` resolves through main.resolve_target() now (cassini-dc24), so
        it no longer calls `latest_run_or_unknown` and stubbing that helper
        stubbed nothing. Every assertion below is unchanged; only the seam moved.
        """
        polled = PollStatus(
            reachable=Reading.YES,
            poll_complete=Reading.YES,
            container_census=1,
            observed_at=daemon_at("2026-08-19T12:05:00.000000000Z"),
            runs={f"{run.wid}:{run.run_id}": run},
        )
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: polled)
        monkeypatch.setattr(main.follow_mod, "follow_supervisor", lambda *a, **k: follow_rc)
        from typer.testing import CliRunner

        result = CliRunner().invoke(main.app, ["follow", arg or run.wid])
        return result.output

    def test_a_caller_supplied_run_id_that_no_longer_matches_is_flagged_loudly(self, monkeypatch):
        run_b = _run_state(wid="sa-eeeeeeee", run_id="run-BBBB2222", workdir="/srv/sa-runs/sa-eeeeeeee")

        out = self._follow_output(monkeypatch, run_b, arg="sa-eeeeeeee:run-AAAA1111")

        lowered = out.lower()
        assert any(w in lowered for w in ("mismatch", "replaced", "different run", "subject")), (
            f"follow did not flag a caller-requested run id that no longer matches: {out!r}"
        )

    def test_a_caller_supplied_run_id_that_still_matches_is_not_flagged(self, monkeypatch):
        run_a = _run_state(wid="sa-ffffffff", run_id="run-AAAA1111", workdir="/srv/sa-runs/sa-ffffffff")

        out = self._follow_output(monkeypatch, run_a, arg="sa-ffffffff:run-AAAA1111")

        lowered = out.lower()
        assert not any(w in lowered for w in ("mismatch", "replaced", "different run", "subject")), (
            f"follow flagged a matching run id as though it had changed: {out!r}"
        )

    def test_a_bare_wid_with_no_requested_run_id_is_never_flagged(self, monkeypatch):
        """The inverse of both -- otherwise a `follow` that always screams
        'mismatch' would pass the tests above trivially, and the ordinary
        `cassini follow` (no composite id at all) must stay silent."""
        run_a = _run_state(wid="sa-gggggggg", run_id="run-AAAA1111", workdir="/srv/sa-runs/sa-gggggggg")

        out = self._follow_output(monkeypatch, run_a)

        lowered = out.lower()
        assert not any(w in lowered for w in ("mismatch", "replaced", "different run", "subject")), (
            f"a bare wid with no requested run id was flagged: {out!r}"
        )
