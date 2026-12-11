"""cassini-i8uj and cassini-1hgf: a finished run's ending comes from its own record.

Reported on one salesagent worktree (cassini-n1g1): run da2009f4 ran 6513 tests
to completion, 126 of them failing, and exited 1. `cassini stats` showed it as
`✗ FAILED (exit 1)`, the same words as a run whose stack never came up, and
`reached_work` could only say UNKNOWN once its work containers were removed.
`phase=failed` comes from any nonzero exit code, and the exit code cannot tell
"the suite has failures" from "the run broke".

The run's manifest can (docs/architecture/runtime-state.md, "A finished run
speaks for itself"): the supervisor writes the exit code, the number of tests
that ran and any provisioning error. The poll carries that record for an exited
supervisor, and these tests hand the model the record exactly as
`manifest.write()` puts it on the box. They never build a Docker reply.

`runs[].phase` keeps its value: the fleet's probe reads it. The ending is a
separate, additive field.
"""

from __future__ import annotations

import json
from pathlib import Path

from cassini import labels, manifest, model, top
from cassini.model import DaemonTime, Observation, Phase, Reading, RunState

_RUN_ID = "da2009f4-0000-0000-0000-000000000000"
_NEXT_RUN_ID = "c056a11d-0000-0000-0000-000000000000"
_WID = "sa-316fdf0a"
_NOW = "2026-10-06T14:20:00.000000000Z"
_HOST = top.HostStats(cores=8, load1=1.0, load5=1.0, mem_total_gb=32.0, mem_used_gb=8.0, psi_cpu=None)


def _record(tmp_path: Path, **fields) -> dict:
    """The record a supervisor leaves on the box, as the bytes the poll reads.

    Written by the production writer (`manifest.write`), read back as JSON: the
    same payload `state._parse` hands the model for an exited supervisor.
    """
    workdir = tmp_path / "box"
    m = manifest.Manifest(**{"run_id": _RUN_ID, "wid": _WID, "suites": (), "exit_code": 1, **fields})
    manifest.write(str(workdir), m)
    return json.loads((workdir / manifest.MANIFEST_NAME).read_text())


def _supervisor(*, exit_code: int = 1, record: dict | None = None, read: bool = True) -> Observation:
    attrs: dict = {
        "Id": "aaaaaaaaaaaa",
        "State": {
            "Running": False,
            "StartedAt": "2026-10-06T14:05:00.000000000Z",
            "ExitCode": exit_code,
            "FinishedAt": "2026-10-06T14:12:24.000000000Z",
        },
        "Config": {
            "Labels": labels.build(
                role=labels.Role.SUPERVISOR,
                wid=_WID,
                worktree="salesagent-n1g1",
                run_id=_RUN_ID,
                kind=labels.Kind.RUN,
                workdir=f"{model.RUN_ROOT}/{_WID}",
            )
        },
    }
    if read:
        attrs["cassini.record"] = record
    return Observation(attrs)


def _tests_container() -> Observation:
    return Observation(
        {
            "Id": "bbbbbbbbbbbb",
            "State": {"Running": False, "StartedAt": "2026-10-06T14:06:00.000000000Z", "ExitCode": 1},
            "Config": {
                "Labels": {
                    "com.docker.compose.service": "tests",
                    "com.docker.compose.project.working_dir": f"{model.RUN_ROOT}/{_WID}",
                }
            },
        }
    )


def _run(*containers: Observation) -> RunState:
    return RunState(observed_at=DaemonTime(info={"SystemTime": _NOW}), containers=containers)


def _json_row(run: RunState) -> dict:
    status = model.PollStatus(
        reachable=Reading.YES,
        poll_complete=Reading.YES,
        container_census=len(run.containers),
        observed_at=DaemonTime(info={"SystemTime": _NOW}),
        runs={str(model.RunKey(_WID, _RUN_ID)): run},
    )
    (row,) = json.loads(top.as_json(_HOST, status))["runs"]
    return row


def _cell(run: RunState) -> str:
    return top._phase_cell(run).plain


class TestASuiteWithFailuresFinished:
    """The reported run: 6513 tests ran and the suite exited 1."""

    def test_the_record_says_the_tests_ran(self, tmp_path):
        run = _run(_supervisor(record=_record(tmp_path, executed=6513)))
        assert run.phase is Phase.FAILED, "the phase keeps its meaning: over, with a nonzero exit"
        assert run.ended is model.Ended.TESTS_RAN
        assert run.executed == 6513

    def test_reached_work_is_yes_once_the_work_containers_are_gone(self, tmp_path):
        """cassini-1hgf: the record is the positive evidence the removed work
        containers and the unread supervisor log can no longer give."""
        run = _run(_supervisor(record=_record(tmp_path, executed=6513)))
        assert run.reached_work is Reading.YES

    def test_the_state_cell_says_finished_not_failed(self, tmp_path):
        cell = _cell(_run(_supervisor(record=_record(tmp_path, executed=6513))))
        assert "finished" in cell, cell
        assert "6513 tests ran" in cell, cell
        assert "FAILED" not in cell, cell
        assert "exit 1" in cell, cell

    def test_the_json_keeps_phase_and_adds_the_ending(self, tmp_path):
        row = _json_row(_run(_supervisor(record=_record(tmp_path, executed=6513))))
        assert row["phase"] == "failed", "runs[].phase is a contract the fleet's probe reads"
        assert row["ended"] == "tests_ran"
        assert row["executed"] == 6513
        assert row["provisioning_error"] is None
        assert row["reached_work"] == "yes"


class TestARunThatBroke:
    """The other shape the exit code alone cannot tell apart."""

    def test_a_recorded_provisioning_error_is_broke(self, tmp_path):
        rec = _record(tmp_path, provisioning_error="compose up: service adcp-server failed to start")
        run = _run(_supervisor(record=rec))
        assert run.ended is model.Ended.BROKE
        cell = _cell(run)
        assert cell.startswith("✗ FAILED (exit 1)"), cell
        assert "broke: provisioning error recorded" in cell, cell
        row = _json_row(run)
        assert row["ended"] == "broke"
        assert row["provisioning_error"] == "compose up: service adcp-server failed to start"

    def test_a_provisioning_error_wins_over_an_executed_count(self, tmp_path):
        """The order reconcile() already uses: a recorded exception is the
        run's own statement that it broke, whatever ran before it."""
        rec = _record(tmp_path, executed=12, provisioning_error="slice report unreadable")
        assert _run(_supervisor(record=rec)).ended is model.Ended.BROKE

    def test_zero_tests_ran_is_broke(self, tmp_path):
        run = _run(_supervisor(record=_record(tmp_path, executed=0)))
        assert run.ended is model.Ended.BROKE
        cell = _cell(run)
        assert "FAILED" in cell, cell
        assert "0 tests ran" in cell, cell
        assert "finished" not in cell, cell

    def test_the_cell_does_not_quote_the_command_the_error_opens_with(self, tmp_path):
        """supervisor records a failed command as '<command> exited N: <the
        daemon's words>', and the command alone can fill a cell. The cell
        names the shape; the JSON and `cassini status` carry the words."""
        error = "docker network create --label cassini.owner=cassini sa-x-net exited 1: network exists"
        run = _run(_supervisor(record=_record(tmp_path, provisioning_error=error)))
        assert "docker network create" not in _cell(run)
        assert _json_row(run)["provisioning_error"] == error


class TestNoRecordMeansUnknown:
    """Where the poll holds no record of THIS run, the answer is UNKNOWN."""

    def test_an_unread_record_is_unknown(self):
        run = _run(_supervisor(read=False))
        assert run.ended is model.Ended.UNKNOWN
        assert run.executed is None
        assert _json_row(run)["ended"] == "unknown"

    def test_a_record_naming_another_run_is_not_this_runs(self, tmp_path):
        """manifest.json is one slot per worktree; a later run's record there
        says nothing about this one."""
        rec = _record(tmp_path, run_id=_NEXT_RUN_ID, executed=6513)
        run = _run(_supervisor(record=rec))
        assert run.ended is model.Ended.UNKNOWN
        assert run.executed is None
        assert "finished" not in _cell(run)

    def test_a_record_with_no_run_id_proves_nothing(self, tmp_path):
        rec = _record(tmp_path, executed=6513)
        rec["run_id"] = ""
        assert _run(_supervisor(record=rec)).ended is model.Ended.UNKNOWN

    def test_a_provisional_record_has_no_executed_count(self, tmp_path):
        """cassini-3jj6's provisional copy is written before grading and
        carries no executed count, so it cannot say tests ran."""
        rec = _record(tmp_path, finalized=False)
        assert _run(_supervisor(record=rec)).ended is model.Ended.UNKNOWN

    def test_a_record_that_does_not_parse_is_no_record(self):
        run = _run(_supervisor(record={"run_id": _RUN_ID}))
        assert run.ended is model.Ended.UNKNOWN

    def test_reached_work_without_a_record_does_not_claim_a_mid_suite_death(self):
        """cassini-i8uj: 'died mid-suite' was printed for any run whose work
        container was seen, including one that completed with failures. With
        no record, how the run ended is not known."""
        cell = _cell(_run(_supervisor(read=False), _tests_container()))
        assert "died mid-suite" not in cell, cell
        assert "reached work" in cell, cell
        assert "unknown" in cell, cell


class TestALiveRunHasNoEnding:
    def test_a_running_supervisor_has_no_ending(self):
        sup = _supervisor()
        attrs = dict(sup.attrs)
        attrs["State"] = {**attrs["State"], "Running": True}
        run = _run(Observation(attrs))
        assert run.ended is None
        assert _json_row(run)["ended"] is None

    def test_a_passed_run_reads_its_tests_ran(self, tmp_path):
        """The ending is about the record, not a verdict: a passed run ran its
        tests too, and its phase and STATE cell stay as they were."""
        run = _run(_supervisor(exit_code=0, record=_record(tmp_path, exit_code=0, executed=40)))
        assert run.phase is Phase.IDLE
        assert run.ended is model.Ended.TESTS_RAN
        assert _cell(run) == "finished (residue)"


def _exit_cell(run: RunState):
    """The EXIT cell `cassini top --history` draws for `run`."""
    table = top.history_table({str(model.RunKey(_WID, _RUN_ID)): run})
    (cell,) = next(c for c in table.columns if c.header == "EXIT").cells
    return cell


class TestTheHistoryExitColumnSaysHowTheRunEnded:
    """cassini-vixt: `top --history` coloured any nonzero exit red and said
    nothing more, so the run that ran 6513 tests and the run that broke read
    alike there, as they once did in the STATE cell. The EXIT cell reads
    `run.ended`, the decision the STATE cell reads, and names it in the same
    word."""

    def test_a_suite_with_failures_says_its_tests_ran(self, tmp_path):
        run = _run(_supervisor(record=_record(tmp_path, executed=6513)))
        cell = _exit_cell(run)
        assert cell.plain == "1 · tests ran", cell.plain
        assert cell.style == "red"
        assert "tests ran" in _cell(run), "the STATE cell names the same ending in the same word"

    def test_a_run_that_broke_says_it_broke(self, tmp_path):
        rec = _record(tmp_path, provisioning_error="compose up: service adcp-server failed to start")
        run = _run(_supervisor(record=rec))
        cell = _exit_cell(run)
        assert cell.plain == "1 · broke", cell.plain
        assert cell.style == "bold red"
        assert "broke" in _cell(run), "the STATE cell names the same ending in the same word"

    def test_a_zero_exit_that_ran_no_tests_is_not_green(self, tmp_path):
        """No verdict without a witness: a run that graded nothing is never
        green, whatever its exit code says."""
        run = _run(_supervisor(exit_code=0, record=_record(tmp_path, exit_code=0, executed=0)))
        cell = _exit_cell(run)
        assert cell.plain == "0 · broke", cell.plain
        assert "green" not in str(cell.style), cell.style

    def test_a_passed_run_says_its_tests_ran_in_green(self, tmp_path):
        run = _run(_supervisor(exit_code=0, record=_record(tmp_path, exit_code=0, executed=40)))
        cell = _exit_cell(run)
        assert cell.plain == "0 · tests ran", cell.plain
        assert cell.style == "green"

    def test_no_record_says_the_ending_is_unknown(self):
        cell = _exit_cell(_run(_supervisor(read=False)))
        assert cell.plain == "1 · unknown", cell.plain
        assert cell.style == "red"

    def test_another_runs_record_does_not_say_how_this_one_ended(self, tmp_path):
        """The count in a later run's record is not this run's: the cell takes
        the model's answer and does not read the record a second time."""
        rec = _record(tmp_path, run_id=_NEXT_RUN_ID, executed=6513)
        assert _exit_cell(_run(_supervisor(record=rec))).plain == "1 · unknown"

    def test_the_ending_survives_an_eighty_column_terminal(self, tmp_path):
        """EXIT is never dropped, and its declared width holds the ending, so
        the branch is not given up to make room for it."""
        from rich.console import Console

        run = _run(_supervisor(record=_record(tmp_path, executed=6513)))
        console = Console(width=80, record=True)
        console.print(top.history_table({str(model.RunKey(_WID, _RUN_ID)): run}, width=80))
        out = console.export_text()
        assert "1 · tests ran" in out, out
        assert "BRANCH" in out, out
