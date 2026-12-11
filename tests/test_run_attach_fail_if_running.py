"""cassini-r17y: `cassini run --detach`'s ATTACH-vs-LAUNCH decision, made an
explicit, script-statable intent.

Reported live: the SAME `cassini run --detach` command, invoked three times in
a row on one worktree, did three different things -- hard-errored, silently
attached to an existing run, then launched a genuinely new one -- with nothing
in the invocation itself distinguishing which would happen. `--attach-if-running`
and `--fail-if-running` let a caller (a script, an agent) state its own
expectation and get a real, distinct exit code when that expectation is wrong,
instead of parsing prose to find out what happened.

Every case here stops BEFORE `lifecycle.launch()`/`sync_tree()`/`follow_supervisor()`
would run (either the flag conflict is caught first, the flag's own expectation
is violated first, or the MANY case is refused before ATTACHing) -- so only
`state.is_live()` and, on the live branch, `lifecycle.resolve_supervisor()` need
stubbing. `cassini-0xop`'s resolver itself is exercised for real here, only its
own inputs (the docker query `find_supervisor()` runs) are stubbed.
"""

from __future__ import annotations

import re

import pytest
from typer.testing import CliRunner

from cassini import lifecycle, main, profile, state, sync

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(output: str) -> str:
    """ANSI stripped and line-wrapping collapsed.

    Click/Rich renders a `BadParameter` inside a bordered, word-wrapped box --
    a message that reads as one sentence on a real terminal can land with a
    `\\n│ ` mid-phrase in `result.output`. Normalizing here is what lets an
    assertion be about the MESSAGE, not this test's own terminal width.
    """
    return " ".join(_ANSI.sub("", output).replace("│", " ").split())


@pytest.fixture
def fake_repo(monkeypatch, tmp_path):
    """A repo that resolves to SOME profile with a `run_command`, so `run()`
    gets past its own no-run_command refusal and reaches the ATTACH/LAUNCH
    decision this file is about.

    Stands IN the tree it claims to be, which is what a real invocation does:
    `repo.repo_root()` answers about the process's own cwd, so a fixture that
    stubs the root without moving there describes a state cassini-dche now
    refuses outright (git resolving a tree this process is not in). Nothing
    about the ATTACH/LAUNCH assertions below changes -- the chdir only stops
    every one of them from being answered by that refusal instead.
    """
    root = str(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main.repo, "repo_root", lambda: root)
    monkeypatch.setattr(
        main.profile,
        "load",
        lambda r: profile.Profile(compose_file="docker-compose.yml", service="tests", run_command=("true",)),
    )
    # `cassini run` reads the unplaced host's memory before it launches
    # (cassini-9rx5.19); a 196 GB box, where its defaults are the box defaults.
    monkeypatch.setattr(
        lifecycle.top,
        "host_stats",
        lambda: lifecycle.top.HostStats(
            cores=40, load1=1.0, load5=1.0, mem_total_gb=196.0, mem_used_gb=49.0, psi_cpu=None
        ),
    )
    return root


def _run_detach(*extra: str):
    return CliRunner().invoke(main.app, ["run", "--detach", *extra])


class TestFlagsAreMutuallyExclusive:
    def test_both_flags_together_is_refused_before_anything_else(self):
        """No repo/profile stubbing at all -- the conflict is caught before
        `repo.repo_root()` is even called, so this must fail regardless of cwd."""
        result = _run_detach("--attach-if-running", "--fail-if-running")
        assert result.exit_code != 0
        assert "state opposite expectations" in _plain(result.output)


class TestFailIfRunning:
    def test_refuses_rather_than_attaching_when_a_run_is_already_live(self, fake_repo, monkeypatch):
        # cassini-souh: `is_live` alone no longer says WHICH kind of live this
        # is. A worktree can read live because a full run is genuinely in
        # flight, or because an unsupervised leftover compose stack is still
        # occupying it -- and those now get different refusals, because
        # telling a caller "a run is in flight" when there is no run to attach
        # to is the bug that bead is about. This test means the first, so it
        # now has to say so; without the stub it was silently asserting the
        # first while describing the second.
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)
        monkeypatch.setattr(
            main.state,
            "resolve_supervisor",
            lambda *a, **k: state.SupervisorMatch(ids=("cid-one",)),
        )
        result = _run_detach("--fail-if-running")
        assert result.exit_code == 1, result.output
        assert "already in flight" in result.output
        assert "ATTACHING" not in result.output

    def test_launches_normally_when_nothing_is_running(self, fake_repo, monkeypatch):
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        monkeypatch.setattr(sync, "sync_tree", lambda *a, **k: None)
        monkeypatch.setattr(
            main.launch_mod, "launch", lambda *_caps, **kw: lifecycle.Launched(name="sup-abc123", run_id="run-r17y")
        )
        result = _run_detach("--fail-if-running")
        assert result.exit_code == 0, result.output
        assert "DETACHED" in result.output


class TestAttachIfRunning:
    def test_refuses_to_launch_when_nothing_is_running(self, fake_repo, monkeypatch):
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        result = _run_detach("--attach-if-running")
        assert result.exit_code == 1, result.output
        assert "no run" in result.output.lower()

        # And it genuinely never launched -- lifecycle.launch would fail loudly
        # if reached at all, since it's never stubbed in this test.
        def boom(*_caps, **kw):
            raise AssertionError("lifecycle.launch() must not be reached")

        monkeypatch.setattr(main.launch_mod, "launch", boom)
        result = _run_detach("--attach-if-running")
        assert result.exit_code == 1, result.output

    def test_attaches_when_exactly_one_supervisor_is_live(self, fake_repo, monkeypatch):
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)
        monkeypatch.setattr(
            main.state,
            "resolve_supervisor",
            lambda *a, **k: state.SupervisorMatch(ids=("cid-one",)),
        )
        result = _run_detach("--attach-if-running")
        assert result.exit_code == 0, result.output
        assert "ATTACHING" in result.output


class TestDefaultBehaviorIsUnchanged:
    """Neither flag was passed -- the historical ATTACH-if-live/LAUNCH-if-not
    behavior must be exactly preserved."""

    def test_attaches_by_default_when_something_is_already_live(self, fake_repo, monkeypatch):
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)
        monkeypatch.setattr(
            main.state,
            "resolve_supervisor",
            lambda *a, **k: state.SupervisorMatch(ids=("cid-one",)),
        )
        result = _run_detach()
        assert result.exit_code == 0, result.output
        assert "ATTACHING" in result.output

    def test_launches_by_default_when_nothing_is_live(self, fake_repo, monkeypatch):
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        monkeypatch.setattr(sync, "sync_tree", lambda *a, **k: None)
        monkeypatch.setattr(
            main.launch_mod, "launch", lambda *_caps, **kw: lifecycle.Launched(name="sup-abc123", run_id="run-r17y")
        )
        result = _run_detach()
        assert result.exit_code == 0, result.output
        assert "DETACHED" in result.output


class TestAmbiguousMatchIsRefusedRegardlessOfFlag:
    """Two-or-more live supervisors sharing this worktree's wid (a full run and
    a test slice, or two full runs) is a fact the ATTACH decision is now
    structurally forced to look at (cassini-0xop's resolver) -- it must never
    be silently collapsed into ATTACHing to one of them, no matter which flag
    (or no flag at all) was passed."""

    @pytest.mark.parametrize("extra", [(), ("--attach-if-running",)])
    def test_many_live_supervisors_is_a_hard_refusal(self, fake_repo, monkeypatch, extra):
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)
        monkeypatch.setattr(
            main.state,
            "resolve_supervisor",
            lambda *a, **k: state.SupervisorMatch(ids=("cid-one", "cid-two")),
        )
        result = _run_detach(*extra)
        assert result.exit_code == 75, result.output
        assert "cannot tell which" in result.output
        assert "ATTACHING" not in result.output
