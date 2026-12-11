"""cassini-sk6l: `cassini logs <id>` — closing "no diagnostics survive a
failed run" (three independent live reports the same session, one a real
~10-minute run with zero recoverable diagnosis).

`follow` refuses on purpose to replay an EXITED container's own log
(cassini-03k.16 — presenting a finished run's output as though it were a
live one's), which is right for a live follow and leaves an ordinary
FINISHED run with nothing to show for it once its process moves on, and a
REAPED one with nothing at all. This command asks the daemon first — running
OR merely exited-but-not-yet-reaped both answer — and only when the daemon
has genuinely nothing left falls back to the durable copy supervisor.run()
now tees a full run's own stdout/stderr into, beside its manifest.

Substituted at the transport boundary only, same convention as
tests/test_reconcile_manifest_identity.py's `local_transport`: the ssh hop
becomes a local shell, so `read_remote()` runs for real against a tmp_path
standing in for the box.
"""

from __future__ import annotations

import subprocess

import pytest
from typer.testing import CliRunner

from cassini import daemon, main, runtime, state, supervisor
from cassini.model import DaemonTime, PollStatus, Reading


def _daemon_at(iso: str) -> DaemonTime:
    return DaemonTime(info={"SystemTime": iso})


def _invoke(*argv) -> tuple[str, int]:
    result = CliRunner().invoke(main.app, list(argv))
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result.output, result.exit_code


@pytest.fixture
def local_transport(monkeypatch):
    """Real `cat`/local shell instead of ssh — read_remote() reads an actual
    tmp_path file, same substitution test_reconcile_manifest_identity.py's
    own fixture of the same name makes.

    Patches `runtime.run_remote`, not `main.run_remote`: cassini-1u9o moved
    read_remote() (the only thing `logs()` calls here) into sync.py, which
    calls the qualified `runtime.run_remote(...)`, a DIFFERENT namespace
    binding than the bare name main.py used to resolve internally.
    """

    def local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)

    monkeypatch.setattr(runtime, "_run_remote", local_run_remote)


@pytest.fixture
def no_runs_polled(monkeypatch):
    """The daemon answers, but nothing matches this wid at all — the poll
    half of a REAPED run: its container is gone, so state.list_runs() simply
    never mentions it."""
    status = PollStatus(
        reachable=Reading.YES,
        poll_complete=Reading.YES,
        container_census=0,
        observed_at=_daemon_at("2026-08-21T12:00:00.000000000Z"),
        runs={},
    )
    monkeypatch.setattr(state, "list_runs", lambda *a, **k: status)


WID = "sa-sk6l001"


class TestALiveOrExitedContainerAnswersFirst:
    def test_a_single_matching_supervisor_is_streamed_via_docker_logs(self, monkeypatch, no_runs_polled):
        """The daemon still has SOMETHING under this wid — running or merely
        exited-but-not-yet-reaped, `resolve_supervisor(running_only=False)`
        makes no distinction — and that beats the persisted file every time:
        it is the actual container's own record, not a copy of it."""
        monkeypatch.setattr(
            state, "resolve_supervisor", lambda observer, wid, **kw: state.SupervisorMatch(ids=("cid-abc123",))
        )
        seen = {}

        def fake_docker_cli(args, **kw):
            seen["args"] = args
            seen["kw"] = kw
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr(daemon, "_cli", fake_docker_cli)

        _out, code = _invoke("logs", WID)

        assert code == 0
        assert seen["args"] == ["logs", "cid-abc123"]
        assert seen["kw"].get("stream") is True, "must stream directly, not capture-and-reprint"

    def test_many_matching_supervisors_is_reported_not_guessed(self, monkeypatch, no_runs_polled):
        monkeypatch.setattr(
            state, "resolve_supervisor", lambda observer, wid, **kw: state.SupervisorMatch(ids=("cid-1", "cid-2"))
        )

        out, code = _invoke("logs", WID)

        assert code == 2
        assert "cid-1" in out and "cid-2" in out, f"the ambiguity was not disclosed: {out!r}"


class TestTheDaemonHasNothingLeft:
    def test_falls_back_to_the_persisted_log_when_the_container_is_gone(
        self, monkeypatch, tmp_path, no_runs_polled, local_transport
    ):
        """The exact shape this ticket's own corroboration describes: exit
        nonzero, results dir empty, and — before this fix — nothing else
        retrievable through any cassini subcommand. The persisted copy is
        what now answers instead."""
        monkeypatch.setattr(state, "resolve_supervisor", lambda observer, wid, **kw: state.SupervisorMatch(ids=()))
        monkeypatch.setattr(main, "run_base", lambda: str(tmp_path))
        dest = tmp_path / WID
        dest.mkdir()
        (dest / supervisor.SUPERVISOR_LOG_NAME).write_text("suite output line 1\nsuite output line 2\n")

        result = CliRunner().invoke(main.app, ["logs", WID])

        assert result.exit_code == 0
        assert "suite output line 1" in result.stdout
        assert "suite output line 2" in result.stdout

    def test_nothing_retrievable_at_all_is_reported_not_silently_empty(
        self, monkeypatch, tmp_path, no_runs_polled, local_transport
    ):
        """No container, and no persisted file either — the pre-fix state
        for a reaped run this whole ticket is about. Must say so loudly, not
        print nothing and exit 0."""
        monkeypatch.setattr(state, "resolve_supervisor", lambda observer, wid, **kw: state.SupervisorMatch(ids=()))
        monkeypatch.setattr(main, "run_base", lambda: str(tmp_path))

        out, code = _invoke("logs", WID)

        assert code == 2
        assert WID in out
        assert "no" in out.lower()
