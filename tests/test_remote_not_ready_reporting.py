"""cassini-qwv9: the three `lifecycle.launch()` call sites already wrapped
for `DaemonRefused` (tests/test_daemon_refused_reporting.py's own
`TestTheLaunchAndSyncCallSitesDegradeCleanlyOnARefusal`) needed the same
treatment for `sync.RemoteNotReady` -- `remote_preflight()` raises it from
inside `start_run()`, right beside `verified_daemon()`, so an unwrapped call
site would surface it as a raw traceback instead of the honest
note()+typer.Exit(2) every sibling failure already gets.

Only the LAUNCH call is exercised here, not a separate sync_tree() site the
way DaemonRefused's own test class also covers -- RemoteNotReady is raised
from inside start_run() itself, never from sync_tree(), so there is no
second call site to prove independently.
"""

from __future__ import annotations

from typer.testing import CliRunner

from cassini import main, profile
from cassini import sync as sync_mod


def _invoke(*argv: str) -> tuple[str, int]:
    result = CliRunner().invoke(main.app, list(argv))
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result.output, result.exit_code


class TestTheLaunchCallSitesDegradeCleanlyOnARemoteNotReady:
    @staticmethod
    def _slice_profile(root: str) -> profile.Profile | None:
        return profile.Profile(compose_file="docker-compose.yml", service="tests", suites={"unit": "unit"})

    @staticmethod
    def _run_profile(root: str) -> profile.Profile | None:
        return profile.Profile(compose_file="docker-compose.yml", service="tests", run_command=("true",))

    @staticmethod
    def _boom(*a, **k):
        raise sync_mod.RemoteNotReady(
            "the box is not ready for this identity:\n  - uv is not installed for this identity on the box"
        )

    def _stand_in(self, monkeypatch, tmp_path):
        root = str(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(main.repo, "repo_root", lambda: root)
        # `cassini run` reads the unplaced host's memory before it launches
        # (cassini-9rx5.19); a 196 GB box, where its defaults are the box defaults.
        monkeypatch.setattr(
            main.lifecycle.top,
            "host_stats",
            lambda: main.lifecycle.top.HostStats(
                cores=40, load1=1.0, load5=1.0, mem_total_gb=196.0, mem_used_gb=49.0, psi_cpu=None
            ),
        )
        return root

    def test_the_slice_launch_call_is_reported_not_raised(self, monkeypatch, tmp_path):
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._slice_profile)
        monkeypatch.setattr(main, "on_workload_host", lambda: True)
        monkeypatch.setattr(main.launch_mod, "launch", self._boom)

        out, code = _invoke("test", "unit")

        assert code == 2, out
        assert "uv is not installed" in out

    def test_the_full_run_launch_call_is_reported_not_raised(self, monkeypatch, tmp_path):
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._run_profile)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        monkeypatch.setattr(sync_mod, "sync_tree", lambda *a, **k: None)
        monkeypatch.setattr(main.launch_mod, "launch", self._boom)

        out, code = _invoke("run", "--detach")

        assert code == 2, out
        assert "uv is not installed" in out

    def test_the_start_run_launch_call_is_reported_not_raised(self, monkeypatch, tmp_path):
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._run_profile)
        monkeypatch.setattr(main.launch_mod, "launch", self._boom)

        out, code = _invoke("start-run")

        assert code == 2, out
        assert "uv is not installed" in out

    def test_start_run_prints_nothing_to_stdout_on_a_remote_not_ready(self, monkeypatch, tmp_path):
        """Same contract test_daemon_refused_reporting.py's own
        test_start_run_prints_nothing_to_stdout_on_a_refusal asserts: stdout
        is bin/salesagent-remote-run's container-name channel, so an error
        must never land there."""
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._run_profile)
        monkeypatch.setattr(main.launch_mod, "launch", self._boom)

        out, code = _invoke("start-run")

        assert code == 2, out
        bare = [ln for ln in out.splitlines() if ln.strip() and "[sa]" not in ln]
        assert bare == [], f"start-run wrote a non-note line to stdout on a RemoteNotReady: {bare!r}"
