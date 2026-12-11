"""cassini-zz1l: what a kill did is one record, and both surfaces render it.

`cassini kill` (main.py) and the stats TUI's 'k' key (stats_app.py) each ran
the kill procedure themselves, merged two kill results by hand, re-polled
liveness for a verdict of their own and wrote their own sentences. The two
drifted: the TUI never said which stack it had deliberately spared, never ran
`cassini kill`'s unscoped fallback, and named the kind from the row it was
fired on rather than from what the kill found.

A decision is a record built once (docs/architecture/results-and-identity.md,
"One verdict, many renderers"). `kill.Killed` is that record: the kill
builds it, `Killed.verdict` states the outcome and its sentences, and a
renderer chooses only the channel.

These are logic tests: the record is built from values, the verdict is read
back, and no daemon is involved. The TUI half is in tests/test_stats_app.py
(textual pilot).
"""

from __future__ import annotations

from cassini import kill, labels, model

WID = "sa-abc"


def _member(cid: str, *, root: str, running: bool, run_id: str = "r1", role=labels.Role.SUPERVISOR) -> model.Member:
    return model.Member(
        id=cid, reach=model.Reach.LABEL, running=running, run_id=run_id, workdir=f"{root}/{WID}", role=role
    )


def _texts(verdict: kill.KillVerdict) -> list[str]:
    return [text for _tone, text in verdict.lines]


class TestTheVerdictSaysWhatTheKillDid:
    def test_a_stopped_run_names_each_supervisor_with_its_kind_and_state(self) -> None:
        killed = kill.Killed(
            wid=WID,
            supervisors=("abc123",),
            members=(_member("abc123", root=model.RUN_ROOT, running=True),),
        )
        verdict = killed.verdict

        assert verdict.outcome is kill.KillOutcome.STOPPED
        assert verdict.ok
        texts = _texts(verdict)
        assert texts[0] == f"killed supervisor abc123 for {WID}"
        assert any("abc123" in t and "FULL, was running" in t for t in texts[1:]), texts

    def test_a_leftover_only_cleanup_is_a_success_and_says_no_supervisor(self) -> None:
        killed = kill.Killed(
            wid=WID, removed=("tests1",), members=(_member("tests1", root=model.SLICE_ROOT, running=False),)
        )
        verdict = killed.verdict

        assert verdict.outcome is kill.KillOutcome.CLEANED_UP
        assert verdict.ok
        assert _texts(verdict)[0] == f"no supervisor found for {WID}, but removed its leftover compose stack"
        assert any("tests1" in t and "SLICE, was exited" in t for t in _texts(verdict)), _texts(verdict)

    def test_nothing_to_kill_is_a_failure_in_both_vocabularies(self) -> None:
        """One sentence carries what each surface has always said for this case."""
        verdict = kill.Killed(wid=WID).verdict

        assert verdict.outcome is kill.KillOutcome.NOTHING
        assert not verdict.ok
        assert verdict.warns
        (text,) = _texts(verdict)
        assert f"no in-flight run found for {WID}" in text and "nothing to kill" in text

    def test_a_kill_that_found_nothing_while_the_worktree_is_live_says_it_was_not_stopped(self) -> None:
        verdict = kill.Killed(wid=WID, still_live=True).verdict

        assert verdict.outcome is kill.KillOutcome.NOT_STOPPED
        assert not verdict.ok
        assert "NOT stopped" in _texts(verdict)[0]

    def test_a_kill_that_left_work_in_flight_is_a_failure(self) -> None:
        verdict = kill.Killed(wid=WID, supervisors=("abc123",), in_flight_after=True).verdict

        assert verdict.outcome is kill.KillOutcome.STILL_IN_FLIGHT
        assert not verdict.ok
        assert any("STILL reads as in flight" in t for t in _texts(verdict))


class TestTheVerdictReportsWhatItSpared:
    def test_a_spared_sibling_stack_is_named_with_its_kind_run_and_override(self) -> None:
        """The stack this kill deliberately did not touch is part of what it did."""
        sibling = _member("zzz999", root=model.SLICE_ROOT, running=True, run_id="r2", role=labels.Role.SLICE)
        verdict = kill.Killed(wid=WID, supervisors=("abc123",), conflicts=(sibling,)).verdict

        spared = [t for t in _texts(verdict) if "spared" in t]
        assert len(spared) == 1, _texts(verdict)
        assert "SLICE" in spared[0] and f"{model.SLICE_ROOT}/{WID}" in spared[0]
        assert "r2" in spared[0] and "zzz999" in spared[0]
        assert "cassini kill --force" in spared[0]
        assert verdict.ok, "a sibling spared on purpose is not a failed kill"

    def test_project_only_containers_are_counted_as_reported_not_removed(self) -> None:
        verdict = kill.Killed(wid=WID, supervisors=("abc123",), spared=("p1", "p2")).verdict

        assert any("2 container(s) share this compose project" in t for t in _texts(verdict)), _texts(verdict)


class TestTwoAttemptsAreOneRecord:
    def test_merging_keeps_both_attempts_work_once_and_the_later_liveness(self) -> None:
        first = kill.Killed(
            wid=WID,
            supervisors=("abc123",),
            spared=("p1",),
            members=(_member("abc123", root=model.RUN_ROOT, running=True),),
            still_live=True,
        )
        later = kill.Killed(
            wid=WID,
            removed=("tests1",),
            spared=("p1",),
            members=(_member("tests1", root=model.RUN_ROOT, running=True),),
        )
        merged = first.merged(later)

        assert merged.supervisors == ("abc123",)
        assert merged.removed == ("tests1",)
        assert merged.spared == ("p1",), "the same project-only container reported twice is one container"
        assert [m.id for m in merged.members] == ["abc123", "tests1"]
        assert merged.still_live is False, "liveness is the later attempt's reading"


class TestCassiniKillPrintsTheVerdict:
    def test_every_line_of_the_verdict_is_printed_and_the_exit_code_follows_it(self, monkeypatch) -> None:
        """The CLI renders the record: each sentence through note(), and the exit
        code from `verdict.ok`. It used to build the same sentences itself."""
        from typer.testing import CliRunner

        from cassini import main

        sibling = _member("zzz999", root=model.SLICE_ROOT, running=True, run_id="r2", role=labels.Role.SLICE)
        result = kill.Killed(
            supervisors=("abc123",),
            members=(_member("abc123", root=model.RUN_ROOT, running=True),),
            conflicts=(sibling,),
        )
        no_runs = model.PollStatus(
            reachable=model.Reading.YES,
            poll_complete=model.Reading.YES,
            container_census=0,
            observed_at=model.DaemonTime(info={"SystemTime": "2026-09-02T12:05:00.000000000Z"}),
            runs={},
        )
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: no_runs)
        monkeypatch.setattr(kill, "kill_supervisor", lambda observer, mutator, wid, *, run_id=None, force=False: result)

        out = CliRunner().invoke(main.app, ["kill", WID])

        expected = kill.Killed(
            wid=WID,
            supervisors=("abc123",),
            members=(_member("abc123", root=model.RUN_ROOT, running=True),),
            conflicts=(sibling,),
        ).verdict
        printed = out.output.splitlines()
        for _tone, text in expected.lines:
            assert any(line.endswith(text) for line in printed), f"{text!r} missing from:\n{out.output}"
        assert out.exit_code == (0 if expected.ok else 1), out.output
