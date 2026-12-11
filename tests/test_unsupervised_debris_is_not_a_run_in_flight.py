"""cassini-souh: `cassini run`'s in-flight predicate answered "already in
flight" for a worktree with no supervisor to attach to, `cassini kill` could
not clear it, and both flags an automated caller has for getting a
deterministic answer refused -- so the caller could not make progress at all.

Observed on a salesagent worktree, run id
sa-0c74d963, seconds apart with no run launched in between:

    $ cassini run --nodetach --fail-if-running
    ✗ a run for this worktree is already in flight — refusing.   [exit 1]
    $ cassini status
    state : finished, exit=1
    $ cassini kill sa-0c74d963
    killed supervisor f564073741f4
    $ cassini run --nodetach --fail-if-running
    ✗ a run for this worktree is already in flight — refusing.   [exit 1]

THE SHARED INCIDENT: this is cassini-armt's fast-dying full run seen from the
other side. That run's command died in its first seconds; `cassini kill`
SIGKILLed the supervisor, so run_all_tests.sh's own `trap cleanup EXIT` never
fired and its compose stack outlived it. Those containers carry NO cassini
labels -- a full run's `tests` work container never has -- so state._group()
attributes them by compose working_dir alone and, when it cannot graft them
onto a supervisor, they become an orphan row whose kind falls back to RUN via
the mirror root and whose is_running is True.

WHAT IS NOT A BUG, and must not be "fixed": `state.is_live(kind=RUN)`
answering True for that row is correct and deliberate -- its own docstring
says a kind-scoped question is answerable at all only because the kind falls
back to the mirror root, precisely so an orphaned full-run stack that is
plainly running cannot read as False. Running work DOES occupy the worktree.

THE BUG IS WHAT THE TWO CALLERS DO WITH THAT TRUE:

  * `run()` conflates "occupied" with "in flight and attachable". It reports
    "already in flight" and, with no supervisor to follow, cannot attach --
    resolve_supervisor() returns count=NONE, which run() never handles (only
    MANY), so --attach-if-running falls through to an Unobserved exit 75.
    Both flags refuse; there is no third thing a caller can do.
  * `kill()` declares success on having removed a supervisor and never
    re-asks the question it exists to answer. Its one escalation path (the
    cassini-fca5 unscoped fallback) is gated on `not killed` -- a kill that
    removed a supervisor but left running work can never reach it. So the
    kill that CREATED the orphan reports success over it.

The invariant, stated once: CASSINI KILL SUCCEEDS ONLY WHEN THE WORKTREE HAS
STOPPED READING AS IN FLIGHT, OR SAYS WHY NOT; AND CASSINI RUN NEVER TELLS A
CALLER A RUN IS IN FLIGHT WHEN THERE IS NO RUN TO ATTACH TO.
"""

from __future__ import annotations

import re

import pytest
from typer.testing import CliRunner

from cassini import kill, main, profile, state

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(output: str) -> str:
    """ANSI stripped and wrapping collapsed, so an assertion is about the
    message rather than this test's own terminal width."""
    return " ".join(_ANSI.sub("", output).replace("│", " ").split())


@pytest.fixture
def fake_repo(monkeypatch, tmp_path):
    """A repo resolving to a profile with a run_command, so run() reaches the
    ATTACH/LAUNCH decision instead of refusing earlier. Same shape as
    tests/test_run_attach_fail_if_running.py's own fixture, including the
    chdir into the tree it claims to be (see that fixture for why
    cassini-dche makes standing elsewhere a refusal)."""
    root = str(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main.repo, "repo_root", lambda: root)
    monkeypatch.setattr(
        main.profile,
        "load",
        lambda r: profile.Profile(compose_file="docker-compose.yml", service="tests", run_command=("true",)),
    )
    return root


@pytest.fixture
def unsupervised_debris(monkeypatch):
    """The reported state exactly: the daemon still reports RUN-kind work
    occupying this worktree, and there is NO live supervisor behind it."""
    monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)
    monkeypatch.setattr(
        main.state,
        "resolve_supervisor",
        lambda *a, **k: state.SupervisorMatch(ids=()),
    )


def _run_detach(*extra: str):
    return CliRunner().invoke(main.app, ["run", "--detach", *extra])


class TestRunDistinguishesDebrisFromARunInFlight:
    """`run()` must not describe an unsupervised leftover as a run in flight,
    and must give an automated caller a next step that can actually change the
    outcome -- the reporter's own P1 complaint was that no invocation could
    make progress."""

    def test_fail_if_running_names_the_leftover_instead_of_claiming_a_run(self, fake_repo, unsupervised_debris):
        """Still refuses -- work really is occupying the worktree, and
        launching beside it is what cassini-ai07 warns about -- but it must
        say WHAT is there. 'already in flight' sent the reporter looking for a
        run that did not exist."""
        result = _run_detach("--fail-if-running")
        out = _plain(result.output)

        assert result.exit_code == 1, result.output
        assert "no supervisor" in out.lower() or "unsupervised" in out.lower(), (
            f"the refusal does not say the leftover has no supervisor behind it:\n{out}"
        )
        assert "cassini kill" in out, f"no next step that can actually clear the leftover:\n{out}"

    def test_attach_if_running_refuses_deterministically_instead_of_wedging(self, fake_repo, unsupervised_debris):
        """The other half of the wedge. There is nothing to attach TO, so the
        caller's stated expectation is violated and it must be told so with
        the flags' own documented exit 1 -- not carried into the ATTACH path
        to die at follow_supervisor with an Unobserved 75, which is what
        `count=NONE` being unhandled produced."""
        result = _run_detach("--attach-if-running")
        out = _plain(result.output)

        assert result.exit_code == 1, result.output
        assert "cassini kill" in out, f"no next step offered to an automated caller:\n{out}"
        assert "ATTACHING" not in out, "it claimed to attach to a run with no supervisor"

    def test_a_bare_run_refuses_to_attach_to_a_supervisorless_leftover(self, fake_repo, unsupervised_debris):
        """With no flag at all: it must not claim to ATTACH. 75 is this
        command's own documented ambiguous/incomplete code, and it was already
        what this path produced -- but by accident, via Unobserved, after
        claiming to attach and with no usable advice."""
        result = _run_detach()
        out = _plain(result.output)

        assert result.exit_code == 75, result.output
        assert "ATTACHING" not in out, "it claimed to attach to a run with no supervisor"
        assert "cassini kill" in out, f"no next step offered:\n{out}"

    def test_a_genuinely_live_run_still_reads_as_in_flight(self, fake_repo, monkeypatch):
        """Non-vacuity, and the false-negative this must not become: when a
        supervisor really IS live, nothing about the reporting changes."""
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)
        monkeypatch.setattr(
            main.state,
            "resolve_supervisor",
            lambda *a, **k: state.SupervisorMatch(ids=("cid-one",)),
        )
        result = _run_detach("--fail-if-running")
        out = _plain(result.output)

        assert result.exit_code == 1, result.output
        assert "already in flight" in out, f"a genuinely live run stopped reading as in flight:\n{out}"


class TestKillIsJudgedByThePredicateItExistsToClear:
    """`cassini kill` reported success while the worktree went on reading as
    in flight -- and the kill itself is what created the orphan, by SIGKILLing
    the supervisor so run_all_tests.sh's cleanup trap never ran."""

    @pytest.fixture(autouse=True)
    def _quiet_wid(self, monkeypatch, tmp_path):
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
        monkeypatch.setattr(main, "worktree_id", lambda root: "sa-souh")
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _EmptyPoll())

    def test_a_kill_that_leaves_the_worktree_live_escalates(self, monkeypatch):
        """The reported sequence exactly: `cassini kill <wid>:<run_id>` -- a
        RUN-ID-SCOPED kill -- removes the supervisor and reports success, while
        the leftover compose stack keeps running. The stack carries no run-id
        label, so only the UNSCOPED query can reach it. The cassini-fca5
        escalation that does exactly that already existed; it was just gated on
        having killed NOTHING, which this kill did not."""
        attempts = []

        def fake_kill(observer, mutator, wid, *, run_id=None, force=False):
            attempts.append(run_id)
            if len(attempts) == 1:
                return kill.Killed(supervisors=("f564073741f4",))
            return kill.Killed(removed=("sa-souh-tests-run-1", "sa-souh-postgres"))

        # Live after the scoped kill, quiet once the escalation has run.
        polls = iter([True, False])
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: next(polls, False))
        monkeypatch.setattr(main.kill_mod, "kill_supervisor", fake_kill)

        result = CliRunner().invoke(main.app, ["kill", "sa-souh:0c74d963"])

        assert len(attempts) == 2, (
            f"kill stopped after the scoped attempt while the worktree still read as in flight; attempts={attempts}"
        )
        assert attempts[0] == "0c74d963", "the first attempt must keep the caller's own run-id scope"
        assert attempts[1] is None, "the escalation must drop the run_id scope, per cassini-fca5's own fallback"
        assert result.exit_code == 0, result.output
        out = _plain(result.output)
        assert "killed supervisor f564073741f4" in out, (
            f"the escalation swallowed what the first attempt already reported:\n{out}"
        )

    def test_a_kill_that_cannot_clear_the_worktree_says_so_instead_of_reporting_success(self, monkeypatch):
        """The invariant's second half. When even the escalation cannot clear
        it, success is a false report -- the reporter acted on exactly such a
        success and then could not launch anything."""
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)
        monkeypatch.setattr(
            main.kill_mod,
            "kill_supervisor",
            lambda observer, mutator, wid, *, run_id=None, force=False: kill.Killed(supervisors=("f564073741f4",)),
        )

        result = CliRunner().invoke(main.app, ["kill", "sa-souh:0c74d963"])
        out = _plain(result.output)

        assert result.exit_code != 0, f"kill reported success while the worktree still reads as in flight:\n{out}"
        assert "still" in out.lower(), f"the refusal does not say the worktree is still occupied:\n{out}"

    def test_a_kill_that_clears_the_worktree_reports_success_once(self, monkeypatch):
        """Non-vacuity: the ordinary kill must not grow a second attempt or a
        spurious failure just because the check now exists."""
        attempts = []

        def fake_kill(observer, mutator, wid, *, run_id=None, force=False):
            attempts.append(run_id)
            return kill.Killed(supervisors=("f564073741f4",), removed=("sa-souh-postgres",))

        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        monkeypatch.setattr(main.kill_mod, "kill_supervisor", fake_kill)

        result = CliRunner().invoke(main.app, ["kill", "sa-souh"])

        assert result.exit_code == 0, result.output
        assert len(attempts) == 1, f"an ordinary, successful kill escalated anyway: attempts={attempts}"
        assert "killed supervisor f564073741f4" in _plain(result.output)


class _EmptyPoll:
    """A poll with no runs -- kill()'s own `latest_of` narrowing finds nothing
    to scope to, which is the reported case (the run had already finished)."""

    runs: dict = {}
