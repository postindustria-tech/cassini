"""cassini-n1g1: `reached_work` must never assert NO from output the poll did
not read.

Reported twice on 2026-10-06 against one salesagent worktree. Run da2009f4 ran
6513 tests to completion (EXIT=1, 126 pre-existing failures) and `cassini
stats` then read `phase=failed supervisor=exited reached_work='no'`. Run
c056a11d was watched across the transition: `reached_work='yes'` at 93%, then
`'no'` once its supervisor had exited -- the same run id, yes then no.

The mechanism is in `state.POLL_CMD`, not in the field's arithmetic. Both of
its output loops (the 40-line tail and the whole-log banner grep) enumerate
containers with `docker ps -q` -- RUNNING containers only. So once a run's
supervisor exits, the reply carries no output section for it at all, and once
its own cleanup (or the next launch's `previous_runs()` sweep) removes the
`tests` container, nothing in the reply can name a suite. `self.suites` is then
empty because nobody LOOKED, not because the log was silent, and NO -- "this
run never reached work" -- was a claim made from evidence the poll never held.

Driven through the public surface `cassini stats --once` is built from:
`state.runs_from(<a reply shaped exactly as POLL_CMD prints it>)` then
`top.as_json`, the same two calls the real command makes over a real reply.
"""

from __future__ import annotations

import json

from cassini import labels, model, state, top

_NOW = "2026-10-06T14:20:00.000000000Z"
_STARTED = "2026-10-06T14:05:00.000000000Z"
_FINISHED = "2026-10-06T14:12:24.000000000Z"
_SUP_ID = "aaaaaaaaaaaa"
_WORK_ID = "bbbbbbbbbbbb"

_WORKDIR = f"{model.SLICE_ROOT}/sa-316fdf0a"

_HOST = top.HostStats(cores=8, load1=1.0, load5=1.0, mem_total_gb=32.0, mem_used_gb=8.0, psi_cpu=None)

# What a real slice's own output carries: cassini's own suite statement first
# (model._SUITE_RE's "a statement rather than an inference"), then pytest.
_SUITE_LINES = (
    "2026-10-06T14:05:03.000000000Z [cassini] suite=unit",
    "2026-10-06T14:05:04.000000000Z tests/unit/test_a.py ....F....",
)


def _supervisor_labels() -> str:
    return json.dumps(
        labels.build(
            role=labels.Role.SUPERVISOR,
            wid="sa-316fdf0a",
            worktree="salesagent-n1g1",
            run_id="da2009f4-0000-0000-0000-000000000000",
            kind=labels.Kind.TEST,
            workdir=_WORKDIR,
        )
    )


def _row(cid: str, *, running: bool, exit_code: int, lbls: str, finished: str = "") -> str:
    started = _STARTED
    finished_at = finished if not running else "0001-01-01T00:00:00Z"
    return f"{cid}\t{'true' if running else 'false'}\t{started}\t{exit_code}\t{lbls}\t\t{finished_at}"


def _reply(rows: list[str], *, output: dict[str, tuple[str, ...]]) -> str:
    """One POLL_CMD reply. `output` maps a container id to its log lines and
    is printed into BOTH output sections exactly as POLL_CMD's two loops would:
    a container the loops visit gets an `==<id>` header (even when it printed
    nothing); a container they do not visit gets no header at all."""
    logs = "".join(f"=={cid}\n" + "".join(f"{ln}\n" for ln in lines) for cid, lines in output.items())
    banners = "".join(
        f"=={cid}\n" + "".join(f"{ln}\n" for ln in lines if "[cassini] suite=" in ln or ": commands" in ln)
        for cid, lines in output.items()
    )
    return (
        f"count={len(rows)}\n{_NOW}\n---\n"
        + "".join(f"{r}\n" for r in rows)
        + "---STATS---\n---LOGS---\n"
        + logs
        + "---BANNERS---\n"
        + banners
    )


def _reached_work(reply: str) -> str:
    payload = json.loads(top.as_json(_HOST, state.runs_from(reply)))
    rows = [r for r in payload["runs"] if r["run_id"] and r["run_id"].startswith("da2009f4")]
    assert len(rows) == 1, f"expected exactly the one run under test, got {payload['runs']}"
    return rows[0]["reached_work"]


class TestACompletedRunWhoseSupervisorExited:
    def test_a_finished_torn_down_run_does_not_read_never_reached_work(self):
        """da2009f4, as `cassini stats` saw it: the supervisor has exited 1,
        the `tests` container is gone, and -- because POLL_CMD's output loops
        list running containers only -- the reply has no output section for
        the supervisor. Nothing was read, so nothing may be concluded."""
        reply = _reply(
            [_row(_SUP_ID, running=False, exit_code=1, lbls=_supervisor_labels(), finished=_FINISHED)], output={}
        )
        assert _reached_work(reply) != "no", (
            "a run whose output this poll never read was reported as never having reached work -- "
            "the reported false finding (da2009f4 ran 6513 tests)"
        )
        assert _reached_work(reply) == "unknown"

    def test_the_same_run_does_not_flip_from_yes_to_no_when_its_supervisor_exits(self):
        """c056a11d, watched across the transition: YES while running (its
        output was read and named a suite), and the very next reading after
        exit must not contradict it with NO."""
        live = _reply(
            [
                _row(_SUP_ID, running=True, exit_code=0, lbls=_supervisor_labels()),
            ],
            output={_SUP_ID: _SUITE_LINES},
        )
        assert _reached_work(live) == "yes", "sanity: a running supervisor naming a suite reads YES"

        after = _reply(
            [_row(_SUP_ID, running=False, exit_code=1, lbls=_supervisor_labels(), finished=_FINISHED)], output={}
        )
        assert _reached_work(after) != "no", "the same run read YES and then NO -- one of the two is false"


class TestNoStaysAvailableWhereTheEvidenceWasRead:
    """The contrast cases the fix must not soften: NO is a real answer when
    the supervisor's output WAS read and named no suite."""

    def test_a_live_run_still_building_reads_no(self):
        """A running supervisor is visited by both output loops; its log is
        read and names no suite yet. That absence is evidence: NO."""
        reply = _reply(
            [_row(_SUP_ID, running=True, exit_code=0, lbls=_supervisor_labels())],
            output={_SUP_ID: ("2026-10-06T14:05:01.000000000Z [sa] building test image...",)},
        )
        assert _reached_work(reply) == "no"

    def test_an_exited_supervisor_whose_output_was_read_and_named_a_suite_reads_yes(self):
        """cassini-rm9s's shape, through the parse: an exited supervisor whose
        output DID reach the reply (a poll that reads it) still reads YES."""
        reply = _reply(
            [_row(_SUP_ID, running=False, exit_code=1, lbls=_supervisor_labels(), finished=_FINISHED)],
            output={_SUP_ID: _SUITE_LINES},
        )
        assert _reached_work(reply) == "yes"

    def test_an_exited_supervisor_whose_output_was_read_and_named_nothing_reads_no(self):
        """cassini-1ufy's shape, through the parse: the log was read, the run
        died in its image build, and no suite was ever announced."""
        reply = _reply(
            [_row(_SUP_ID, running=False, exit_code=1, lbls=_supervisor_labels(), finished=_FINISHED)],
            output={_SUP_ID: ("2026-10-06T14:05:01.000000000Z unknown flag: --provenance",)},
        )
        assert _reached_work(reply) == "no"

    def test_a_work_container_still_present_reads_yes_whatever_was_read(self):
        """Presence of the work container is evidence on its own, read or not."""
        work = json.dumps({"com.docker.compose.service": "tests", model.COMPOSE_WORKDIR: _WORKDIR})
        reply = _reply(
            [
                _row(_SUP_ID, running=False, exit_code=1, lbls=_supervisor_labels(), finished=_FINISHED),
                _row(_WORK_ID, running=False, exit_code=1, lbls=work, finished=_FINISHED),
            ],
            output={},
        )
        assert _reached_work(reply) == "yes"


def test_the_model_reading_is_the_json_reading():
    """Guards the surface choice: the JSON field is the model's value, not a
    re-derivation that could drift from it."""
    reply = _reply(
        [_row(_SUP_ID, running=False, exit_code=1, lbls=_supervisor_labels(), finished=_FINISHED)], output={}
    )
    (run,) = state.runs_from(reply).runs.values()
    assert run.reached_work.value == _reached_work(reply)
    assert run.phase is model.Phase.FAILED, "sanity: this is the reported phase=failed shape"
