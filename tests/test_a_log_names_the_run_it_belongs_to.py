"""cassini-ihks, second half: `cassini logs <run_id>` served a DIFFERENT
run's output, and nothing in the bytes or around them said so.

WHAT WAS ACTUALLY OBSERVED (salesagent worktree sa-0c74d963, 2026-09-02).
`cassini logs` was asked about run d4e2af35 and printed the suite lines and
tox timings of run 99e7591a -- byte-identical to that other run's own log,
down to the hundredth of a second (e2e 449.04s, unit 778.24s, ui 424.44s).
Nothing in the output named d4e2af35. The reporter nearly published a green
gate for four cherry-picks that had never been tested, and detecting it took
noticing that the timings matched another run's to the digit.

TWO STACKED MECHANISMS, neither of them touched by cassini-sk6l or
cassini-x5ap:

  1. THE READER IGNORES THE RUN ID IT WAS GIVEN. cassini-x5ap made the WRITER
     run-scoped -- supervisor.run() tees into `.cassini-supervisor-<run_id>.log`
     and re-aims a fixed-name SYMLINK at whichever run finished last -- but
     deliberately left every READER on the fixed name. So `cassini logs`'s
     reaped-run fallback opens `.cassini-supervisor.log` for ANY requested
     run_id. When the named run has no log of its own -- a slice (log_path is
     None by design) or a full run that died before `tee` started -- that
     symlink still resolves, to somebody else's run, and its bytes are printed
     as though they were the named run's own.

  2. THE ARTEFACT DOES NOT SELF-IDENTIFY. supervisor.run()'s identity banner
     ("slot N acquired for <wid> (run <id>)") prints to container stdout BEFORE
     `tee` is started, so the durable file holds only the suite command's own
     output. Grepping a run's persisted log for its own run id is structurally
     guaranteed to find nothing -- which is exactly why the substitution above
     was undetectable.

The invariant, stated once: A LOG IS ONLY EVER SERVED AS A RUN'S OWN WHEN IT
PROVABLY IS, AND EVERY LOG CASSINI HANDS OVER OR PERSISTS SAYS WHICH RUN IT
BELONGS TO.
"""

from __future__ import annotations

import subprocess

import pytest
from typer.testing import CliRunner

from cassini import main, runtime, state, supervisor
from cassini.model import DaemonTime, PollStatus, Reading
from tests import capabilities

WID = "sa-ihks002"
NAMED_RUN = "run-IHKSNAMED"
OTHER_RUN = "run-IHKSOTHER"


def _daemon_at(iso: str) -> DaemonTime:
    return DaemonTime(info={"SystemTime": iso})


def _invoke(*argv) -> tuple[str, int]:
    result = CliRunner().invoke(main.app, list(argv))
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result.output, result.exit_code


@pytest.fixture
def local_transport(monkeypatch):
    """The ssh hop becomes a local shell, so read_remote() reads a real
    tmp_path file -- same substitution tests/test_logs_command.py makes."""

    def local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)

    monkeypatch.setattr(runtime, "_run_remote", local_run_remote)


@pytest.fixture
def a_reaped_box(monkeypatch, tmp_path, local_transport):
    """The daemon has nothing left under this wid at all -- the REAPED case,
    which is the only one that reaches the persisted-file fallback. Returns
    the box-side directory both runs of this worktree share."""
    polled = PollStatus(
        reachable=Reading.YES,
        poll_complete=Reading.YES,
        container_census=0,
        observed_at=_daemon_at("2026-09-02T13:05:00.000000000Z"),
        runs={},
    )
    monkeypatch.setattr(state, "list_runs", lambda *a, **k: polled)
    monkeypatch.setattr(state, "resolve_supervisor", lambda observer, wid, **kw: state.SupervisorMatch(ids=()))
    monkeypatch.setattr(main, "run_base", lambda: str(tmp_path))
    dest = tmp_path / WID
    dest.mkdir()
    return dest


class TestANamedRunIsNeverAnsweredFromAnotherRunsLog:
    def test_a_run_with_no_log_of_its_own_is_refused_not_substituted(self, a_reaped_box):
        """THE REPORTED BUG, reduced. `OTHER_RUN` finished last, so the shared
        fixed-name pointer resolves to ITS log. `NAMED_RUN` never wrote one.
        Asking about NAMED_RUN must not print OTHER_RUN's suite results."""
        other_log = a_reaped_box / supervisor.supervisor_log_name(OTHER_RUN)
        other_log.write_text("e2e: 449.04s\nunit: 778.24s\nALL SUITES PASSED\n")
        (a_reaped_box / supervisor.SUPERVISOR_LOG_NAME).symlink_to(other_log.name)

        out, code = _invoke("logs", f"{WID}:{NAMED_RUN}")

        assert "ALL SUITES PASSED" not in out, (
            f"`cassini logs {NAMED_RUN}` printed run {OTHER_RUN}'s results as though they were its "
            f"own -- the exact substitution that nearly shipped a green gate for untested "
            f"cherry-picks:\n{out}"
        )
        assert code != 0, "a run with no log of its own was answered with exit 0 and someone else's bytes"
        assert NAMED_RUN in out, f"the refusal never named the run that was actually asked about:\n{out}"

    def test_a_run_with_its_own_log_is_served_from_its_own_file(self, a_reaped_box):
        """Non-vacuity: the run-scoped read must actually find a real log. The
        pointer here aims at the OTHER run, so serving the right bytes proves
        the reader used the run id rather than the symlink."""
        (a_reaped_box / supervisor.supervisor_log_name(NAMED_RUN)).write_text("this is the named run's own output\n")
        other_log = a_reaped_box / supervisor.supervisor_log_name(OTHER_RUN)
        other_log.write_text("this belongs to a different run\n")
        (a_reaped_box / supervisor.SUPERVISOR_LOG_NAME).symlink_to(other_log.name)

        out, code = _invoke("logs", f"{WID}:{NAMED_RUN}")

        assert code == 0, f"a run with a persisted log of its own was refused:\n{out}"
        assert "this is the named run's own output" in out
        assert "this belongs to a different run" not in out, (
            f"the fixed-name pointer won over the run's own file:\n{out}"
        )


class TestEveryLogSaysWhoseItIs:
    def test_the_served_output_is_headered_with_the_run_id_and_its_source(self, a_reaped_box):
        """Staleness has to be DETECTABLE even if a future bug reintroduces
        cross-run leakage -- which is the only reason the incident above went
        unnoticed long enough to nearly be published."""
        (a_reaped_box / supervisor.supervisor_log_name(NAMED_RUN)).write_text("suite output\n")

        out, code = _invoke("logs", f"{WID}:{NAMED_RUN}")

        assert code == 0, out
        assert NAMED_RUN in out, f"the output never named the run it is serving:\n{out}"
        assert supervisor.supervisor_log_name(NAMED_RUN) in out, (
            f"the output never named WHERE it came from, so a reader cannot tell a persisted file "
            f"from a live container's own log:\n{out}"
        )

    def test_a_bare_wid_discloses_that_it_cannot_prove_whose_log_this_is(self, a_reaped_box):
        """The one case where the shared pointer is still the only thing that
        can answer. It may answer -- but never silently, because whichever run
        finished last in this worktree is exactly what it resolves to."""
        run_log = a_reaped_box / supervisor.supervisor_log_name(OTHER_RUN)
        run_log.write_text("whichever run finished last\n")
        (a_reaped_box / supervisor.SUPERVISOR_LOG_NAME).symlink_to(run_log.name)

        out, code = _invoke("logs", WID)

        assert code == 0, out
        assert "whichever run finished last" in out
        lowered = out.lower()
        assert any(w in lowered for w in ("latest", "may belong", "cannot", "not resolved", "unresolved")), (
            f"a bare-wid read of the shared pointer was presented as if it were a specific run's own log:\n{out}"
        )


class TestThePersistedArtefactNamesItsOwnRun:
    def test_the_first_line_of_the_teed_log_names_the_run(self, tmp_path):
        """Mechanism 2. The banner goes to container stdout BEFORE `tee`
        starts, so the file that OUTLIVES the container -- the only copy anyone
        can read after a reap -- never mentions the run at all. Grep-for-your-
        own-run-id must work on the artefact itself."""
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="run-IHKSBANNER",
            wid="sa-ihks",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "mkdir -p test-results/innet_020926_1300; echo 'suite output'"],
        )

        persisted = tmp_path / supervisor.supervisor_log_name("run-IHKSBANNER")
        assert persisted.exists(), "precondition: the full-run path tees a log of its own"
        lines = persisted.read_text().splitlines()

        assert lines, "the persisted log is empty"
        assert "run-IHKSBANNER" in lines[0], (
            f"the durable artefact does not name its own run on its first line, so grepping it for "
            f"its own run id finds nothing and staleness stays undetectable: {lines[:3]!r}"
        )
        assert "suite output" in "\n".join(lines), "the banner displaced the command's own output"
