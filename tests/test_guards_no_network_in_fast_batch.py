"""Structural guard from cassini-ufr: the fast batch (`-m "not capture and
not tui"`) may not reach the network. `tests/conftest.py`'s
`_no_network_in_fast_batch`/`_default_docker_socket` autouse fixtures enforce
this live, in every test that isn't `capture`/`tui`/`network`-marked -- this
file pins the enforcement MECHANISM itself (its matching logic and its
wiring), not a single call site.

## The bug this pins

44 tests across 7 files reached worker-vm for real during the fast batch --
not through any one bug, but because nothing stopped them: any code path
resolving to `subprocess.run(["ssh", ...])` (directly, or one layer up via
`sync.py`'s rsync `-e ssh` hop) silently made a real, variable-latency SSH
round trip. See cassini-ufr's design field for the full root-cause and the
correction to the ticket's own originally-suggested fix (blocking
`run_remote()` wholesale breaks a real, established local-testing pattern --
see `tests/test_lifecycle.py`'s `docker_argv` fixture).

## Why this is NOT a regex guard

`_guarded_subprocess_run` matches on exact list membership (`"ssh" in
argv`), not a pattern over text -- there is no regex to slip past -- and on
the word ssh starting the value after an `-e`, which is how sync.py's
bounded rsync hop carries it (cassini-u1yd). The two
directions that DO matter for an exact-match guard are the ones the meta-
tests below cover: under-catching (a real ssh/rsync-over-ssh argv that
should raise but doesn't) and over-catching (a legitimate local argv where
"ssh" appears only as a SUBSTRING of one combined argument, never as its own
list element, that gets blocked when it shouldn't -- historically
`runtime.ensure_context()`'s `"host=ssh://worker-vm"` `docker context
create/update` argv; that function is deleted by the identity roadmap's step
2 (cassini-i388), which sets `DOCKER_HOST` directly rather than shelling out
to `docker context`, so this repo no longer HAS a live call site shaped this
way -- the substring-vs-element distinction the guard's own matching logic
depends on is still real, though, so the case below stays as a synthetic
regression check for the matcher itself rather than being deleted with its
former example).

## A `network`-marked test is exempt from the guard, not from a bound

The same matcher decides what a `network`-marked test's subprocess.run
bounds (cassini-2i57.21): ConnectTimeout and an overall timeout on every
call, and a skip naming the host when it does not answer a bounded probe.
TestANetworkTestsSshIsBounded pins those decisions;
tests/test_a_network_test_skips_a_host_that_never_answers.py proves them
end to end against a real ssh to a dark host.

## The docker CLI's own ssh hop is refused too

The matcher above sees an argv, and `["docker", ...]` has no `ssh` in it. But
the docker CLI runs ssh itself for an ssh:// daemon, found on its PATH:
DOCKER_HOST, `-H`, a context, and `docker buildx ls`, which asks the builder
of every context. Twelve unmarked fast-batch tests reached worker-vm that
way through daemon._cli, and six reached worker-vm and worker-a-vm through
the refusal message's `docker buildx ls` (cassini-2i57.33). The guard does
not predict where a docker CLI will connect; it puts a refusing ssh first on
the CLI's PATH and fails the test whose CLI ran it.
TestADockerCliAimedAtAnSshDaemonIsRefused plants such tests in a child
session and checks each one fails.
"""

from __future__ import annotations

import functools
import os
import subprocess

import pytest

from cassini import identity, runtime, sync
from tests import conftest
from tests.test_guards_fleet_tests_never_read_home_credentials import _session


class TestTheGuardCatchesBothRealNetworkShapes:
    """Positive cases: an argv that genuinely reaches the network raises."""

    def test_a_direct_ssh_argv_is_blocked(self):
        with pytest.raises(RuntimeError, match="cassini-ufr"):
            conftest._guarded_subprocess_run(["ssh", "worker-vm", "echo hi"])

    def test_rsyncs_ssh_hop_is_blocked(self):
        """A bare `["-e", "ssh"]` hop: "ssh" is its own element there."""
        with pytest.raises(RuntimeError, match="cassini-ufr"):
            conftest._guarded_subprocess_run(["rsync", "-a", "-e", "ssh", "src/", "worker-vm:dst/"])

    def test_the_hop_sync_really_builds_is_blocked(self, monkeypatch):
        """sync.py's hop carries ssh's connect bounds (cassini-u1yd), so
        rsync's argv holds the one element `ssh -o ConnectTimeout=... -o
        BatchMode=yes` and never "ssh" alone. The argv is the one
        `_transport()` builds, not a copy of it, so the matcher cannot drift
        from the hop's shape unseen."""
        monkeypatch.setattr(runtime, "on_workload_host", lambda: False)
        monkeypatch.setattr(runtime, "host", lambda: "worker-vm")
        verified = runtime.VerifiedDaemon(name="the-box", rootless=True, endpoint="stub")
        monkeypatch.setattr(runtime, "verified_daemon", lambda: verified)
        argv = ["rsync", "-a", *sync._transport("src/", "dst/", push=True)]

        with pytest.raises(RuntimeError, match="cassini-ufr"):
            conftest._guarded_subprocess_run(argv)


class TestTheGuardDoesNotOverCatchLocalWork:
    """Negative cases: a local subprocess call proceeds untouched -- this is
    the property the ORIGINAL guard design (blocking run_remote() itself)
    violated, breaking tests/test_lifecycle.py's docker_argv fixture and
    equivalents."""

    def test_a_local_bash_c_command_is_not_blocked(self):
        result = conftest._guarded_subprocess_run(["bash", "-c", "echo hi"], capture_output=True, text=True)
        assert result.stdout.strip() == "hi"

    def test_an_ssh_url_substring_argument_is_not_blocked(self, monkeypatch):
        """The would-be-missed case for an exact-match guard: "ssh" appears
        only as a SUBSTRING of one combined argument
        (host=ssh://worker-vm), never as its own argv element -- this used
        to be cassini/runtime.py's real ensure_context() shape (a LOCAL
        `docker context create/update` call; only the docker CLI's own
        internal connection, invisible to this argv, would ever touch the
        network). ensure_context() is deleted by the identity roadmap's step
        2 (cassini-i388: DOCKER_HOST is set directly, no docker context is
        ever created), so this repo no longer constructs this exact argv --
        but the guard's own exact-match logic must still not over-catch an
        arbitrary local argv shaped like it, so the case is kept as a
        synthetic regression check on the matcher rather than deleted with
        its former example.

        Spies on the REAL subprocess.run rather than actually invoking
        `docker` -- this test's only claim is "the guard did not raise and
        delegated", not "a real docker binary is installed here"."""
        seen = []
        monkeypatch.setattr(conftest, "_real_subprocess_run", lambda argv, **kw: seen.append(argv))

        conftest._guarded_subprocess_run(
            ["docker", "context", "create", "cassini-test", "--docker", "host=ssh://worker-vm"]
        )

        assert seen, "the guard raised instead of delegating to the real subprocess.run"


class TestTheGuardIsActuallyWiredByDefault:
    """It's not enough for _guarded_subprocess_run's own logic to be correct
    -- an ordinary, unmarked test must actually get it installed. This is the
    integration half: prove the autouse fixture, not just the function."""

    def test_an_ordinary_tests_subprocess_run_is_the_guarded_one(self):
        assert subprocess.run is conftest._guarded_subprocess_run

    def test_an_ordinary_tests_docker_socket_never_reaches_the_box(self):
        assert identity._resolve_docker_socket() == "/var/run/docker.sock"


@pytest.mark.network
class TestTheNetworkMarkerActuallyExempts:
    def test_a_network_marked_test_gets_the_bounded_subprocess_run(self):
        """Exempt from the guard, not from the bound (cassini-2i57.21): a
        network test's subprocess.run is neither the guard nor the bare real
        run, and each test starts with no host recorded as answering."""
        assert subprocess.run is not conftest._guarded_subprocess_run
        assert subprocess.run is not conftest._real_subprocess_run
        assert isinstance(subprocess.run, functools.partial)
        assert subprocess.run.func is conftest._bounded_subprocess_run
        assert subprocess.run.keywords == {"answered": {}}


class _Spy:
    """Stands in for the real subprocess.run under _bounded_subprocess_run:
    records each call, and answers the reachability probe (`ssh ... true`) as
    told -- exit 0, an exit with ssh's stderr, or a hang (TimeoutExpired)."""

    def __init__(self, probe: str | int = 0, stderr: str = "") -> None:
        self.probe, self.stderr = probe, stderr
        self.calls: list[tuple[list[str], dict]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if argv[-1] == "true" and argv[0] == "ssh":
            if self.probe == "hang":
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return subprocess.CompletedProcess(argv, self.probe, "", self.stderr)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def probes(self) -> list[list[str]]:
        return [argv for argv, _ in self.calls if argv[-1] == "true"]


class TestANetworkTestsSshIsBounded:
    """cassini-2i57.21: every real ssh a `network`-marked test makes carries a
    ConnectTimeout and an overall timeout, and a host that does not answer
    skips the test, naming the host. The rsync test once stalled the fast
    gate for 10.5 minutes on a hung worker-vm. The end-to-end proof, a real
    ssh to a dark host, is tests/test_a_network_test_skips_a_host_that_never_answers.py;
    these pin the runner's own decisions."""

    def test_a_direct_ssh_gets_the_connect_timeout_and_the_overall_timeout(self, monkeypatch):
        spy = _Spy()
        monkeypatch.setattr(conftest, "_real_subprocess_run", spy)

        conftest._bounded_subprocess_run(["ssh", "box-a", "echo hi"], answered={}, capture_output=True)

        [probe] = spy.probes()
        assert probe == ["ssh", *conftest.SSH_BOUNDS, "box-a", "true"]
        argv, kwargs = spy.calls[-1]
        assert argv == ["ssh", "-o", "ConnectTimeout=5", "-o", "BatchMode=yes", "box-a", "echo hi"]
        assert kwargs["timeout"] == conftest.SSH_CALL_TIMEOUT_S
        assert kwargs["capture_output"] is True

    def test_a_callers_shorter_timeout_is_kept_and_a_longer_one_capped(self, monkeypatch):
        spy = _Spy()
        monkeypatch.setattr(conftest, "_real_subprocess_run", spy)
        answered: dict[str, str | None] = {}

        conftest._bounded_subprocess_run(["ssh", "box-a", "docker info"], answered=answered, timeout=10.0)
        conftest._bounded_subprocess_run(["ssh", "box-a", "docker info"], answered=answered, timeout=3600)

        assert [kwargs["timeout"] for argv, kwargs in spy.calls if argv[-1] != "true"] == [10.0, 30]
        assert len(spy.probes()) == 1, "a host already probed in this test was probed again"

    def test_a_host_that_refuses_skips_the_test_naming_it_and_runs_nothing(self, monkeypatch):
        spy = _Spy(probe=255, stderr="kex_exchange_identification: read: Connection reset by peer\n")
        monkeypatch.setattr(conftest, "_real_subprocess_run", spy)

        with pytest.raises(pytest.skip.Exception) as skipped:
            conftest._bounded_subprocess_run(["ssh", "box-a", "echo hi"], answered={})

        assert str(skipped.value) == (
            "box-a did not answer ssh (ConnectTimeout=5s, 15s overall): "
            "exit 255: kex_exchange_identification: read: Connection reset by peer"
        )
        assert [argv for argv, _ in spy.calls] == spy.probes(), "the call ran against a host that did not answer"

    def test_a_host_that_refuses_the_connection_skips(self, monkeypatch):
        spy = _Spy(probe=255, stderr="ssh: connect to host box-a port 22: Connection refused\n")
        monkeypatch.setattr(conftest, "_real_subprocess_run", spy)

        with pytest.raises(pytest.skip.Exception, match=r"Connection refused$"):
            conftest._bounded_subprocess_run(["ssh", "box-a", "echo hi"], answered={})

    @pytest.mark.parametrize(
        "stderr",
        [
            "box-a: Permission denied (publickey).\n",
            "Host key verification failed.\n",
        ],
        ids=["key-refused", "host-key-changed"],
    )
    def test_a_host_that_answers_and_refuses_runs_the_call_instead_of_skipping(self, monkeypatch, stderr):
        """A broken key or a changed host key is not "no answer": skipping
        would turn every network test green on a machine that tests nothing.
        The test's own call runs and fails on its own."""
        spy = _Spy(probe=255, stderr=stderr)
        monkeypatch.setattr(conftest, "_real_subprocess_run", spy)

        try:
            conftest._bounded_subprocess_run(["ssh", "box-a", "echo hi"], answered={})
        except pytest.skip.Exception as skipped:
            pytest.fail(f"a host that answered and refused was skipped: {skipped}")

        assert spy.calls[-1][0][-1] == "echo hi", "the call did not run"

    def test_a_callers_own_ssh_options_are_kept_not_overridden(self, monkeypatch):
        """ssh takes the first value it sees, so a bound put in front of the
        caller's `-o ConnectTimeout=60` would silently replace it."""
        spy = _Spy()
        monkeypatch.setattr(conftest, "_real_subprocess_run", spy)

        conftest._bounded_subprocess_run(["ssh", "-o", "ConnectTimeout=60", "box-a", "echo hi"], answered={})

        argv, _ = spy.calls[-1]
        assert argv == ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=60", "box-a", "echo hi"]

    def test_a_probe_that_hangs_past_its_bound_skips_too(self, monkeypatch):
        """A wedged ControlMaster or a hung jump host: no exit at all, only
        the probe's own overall timeout ends it."""
        spy = _Spy(probe="hang")
        monkeypatch.setattr(conftest, "_real_subprocess_run", spy)

        with pytest.raises(pytest.skip.Exception, match=r"^box-a did not answer ssh .*: no answer within 15s$"):
            conftest._bounded_subprocess_run(["ssh", "box-a", "echo hi"], answered={})

        [(_, kwargs)] = spy.calls
        assert kwargs["timeout"] == conftest.SSH_PROBE_TIMEOUT_S

    def test_a_skip_is_remembered_for_the_rest_of_the_test(self, monkeypatch):
        spy = _Spy(probe=255, stderr="ssh: connect to host box-a port 22: Operation timed out\n")
        monkeypatch.setattr(conftest, "_real_subprocess_run", spy)
        answered: dict[str, str | None] = {}

        for _ in range(2):
            with pytest.raises(pytest.skip.Exception):
                conftest._bounded_subprocess_run(["ssh", "box-a", "echo hi"], answered=answered)

        assert len(spy.probes()) == 1

    def test_a_local_argv_passes_through_untouched(self, monkeypatch):
        """Negative: nothing that stays on this machine is probed, rewritten
        or given a timeout it did not ask for."""
        spy = _Spy()
        monkeypatch.setattr(conftest, "_real_subprocess_run", spy)

        conftest._bounded_subprocess_run(["bash", "-c", "echo hi"], answered={}, capture_output=True)

        assert spy.calls == [(["bash", "-c", "echo hi"], {"capture_output": True})]

    def test_rsyncs_ssh_hop_is_probed_and_capped_but_its_argv_is_left_alone(self, monkeypatch):
        """Negative: the rsync argv is what tests assert on, so it is never
        rewritten; its host is probed and its run capped."""
        spy = _Spy()
        monkeypatch.setattr(conftest, "_real_subprocess_run", spy)
        argv = ["rsync", "-a", "--rsync-path=sudo -n rsync", "-e", "ssh", "src/", "runner@box-b:/srv/dst/"]

        conftest._bounded_subprocess_run(argv, answered={}, check=True)

        [probe] = spy.probes()
        assert probe[-2:] == ["box-b", "true"]
        assert spy.calls[-1] == (argv, {"check": True, "timeout": conftest.SSH_CALL_TIMEOUT_S})

    @pytest.mark.parametrize(
        ("argv", "host"),
        [
            (["ssh", "worker-vm", "docker ps"], "worker-vm"),
            # Would-be-missed: an option's value taken for the destination.
            (["ssh", "-o", "ControlMaster=no", "-p", "2222", "-T", "runner@box-c", "uptime"], "runner@box-c"),
            (["ssh", "-oBatchMode=yes", "--", "box-d", "uptime"], "box-d"),
            (["rsync", "-a", "-e", "ssh", "box-e:/srv/x/", "local/"], "box-e"),
            (["rsync", "-a", "-e", "ssh", "/abs/src/", "./rel/"], None),
        ],
    )
    def test_the_destination_is_the_host_not_an_options_value(self, argv, host):
        assert conftest.ssh_destination(argv) == host


# The daemon every planted docker call below is aimed at. A name under
# .invalid (RFC 2606) resolves nowhere, so a guard that let a call through
# would still reach no host.
_DARK_HOST = "cassini-guard-probe.invalid"

# Only the guard: the planted tests run unmarked, as an ordinary fast-batch
# test does.
_GUARD_CONFTEST = """\
from tests.conftest import _no_network_in_fast_batch  # noqa: F401
"""

# Each test runs the REAL docker CLI. The first six reach for an ssh://
# daemon in each way the CLI comes to run ssh; the last three reach no real
# host.
_PLANTED = f"""\
import json
import os
import shutil
import subprocess

DARK = "ssh://{_DARK_HOST}"


def _docker(*args, env=None):
    return subprocess.run(["docker", *args], env=env, capture_output=True, text=True, check=False, timeout=60)


def _ssh_context(tmp_path):
    # A docker config of the test's own, whose one context is the dark ssh://
    # daemon, and which still finds the CLI's own plugins (buildx).
    config = tmp_path / "docker-config"
    config.mkdir()
    cli = os.path.realpath(shutil.which("docker"))
    plugins = os.path.join(os.path.dirname(os.path.dirname(cli)), "cli-plugins")
    (config / "config.json").write_text(json.dumps({{"cliPluginsExtraDirs": [plugins]}}))
    env = {{k: v for k, v in os.environ.items() if k not in ("DOCKER_HOST", "DOCKER_CONTEXT")}}
    env["DOCKER_CONFIG"] = str(config)
    made = _docker("context", "create", "probe", "--docker", f"host={{DARK}}", env=env)
    assert made.returncode == 0, made.stderr
    return env


def test_docker_host_in_its_env():
    _docker("ps", env={{**os.environ, "DOCKER_HOST": DARK}})


def test_docker_host_inherited(monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", DARK)
    _docker("ps")


def test_the_host_flag():
    _docker("-H", DARK, "ps")


def test_an_ssh_context(tmp_path):
    _docker("--context", "probe", "ps", env=_ssh_context(tmp_path))


def test_buildx_ls_over_an_ssh_context(tmp_path):
    env = _ssh_context(tmp_path)
    assert _docker("buildx", "version", env=env).returncode == 0, "no buildx plugin: this case would test nothing"
    assert _docker("buildx", "ls", env=env).returncode == 0, "buildx ls exits 0 whatever its builders said"


def test_a_refusal_the_code_swallows():
    try:
        _docker("ps", env={{**os.environ, "DOCKER_HOST": DARK}})
    except Exception:
        pass


def test_a_docker_call_that_runs_no_ssh():
    assert _docker("--version").returncode == 0


def test_a_local_daemon():
    _docker("ps", env={{**os.environ, "DOCKER_HOST": "unix:///nonexistent/docker.sock"}})


def test_its_own_ssh(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log = tmp_path / "ssh.log"
    ssh = bin_dir / "ssh"
    ssh.write_text(f'#!/bin/sh\\nprintf "%s\\\\n" "$*" >> {{log}}\\nexit 255\\n')
    ssh.chmod(0o755)
    _docker("ps", env={{**os.environ, "DOCKER_HOST": DARK, "PATH": f"{{bin_dir}}{{os.pathsep}}{{os.environ['PATH']}}"}})
    assert "{_DARK_HOST}" in log.read_text(), "the docker CLI did not run the test's own ssh"
"""

_REACHES_FOR_AN_SSH_DAEMON = [
    "test_docker_host_in_its_env",
    "test_docker_host_inherited",
    "test_the_host_flag",
    "test_an_ssh_context",
    "test_buildx_ls_over_an_ssh_context",
    "test_a_refusal_the_code_swallows",
]
_REACHES_NO_REAL_HOST = [
    "test_a_docker_call_that_runs_no_ssh",
    "test_a_local_daemon",
    "test_its_own_ssh",
]


@pytest.fixture(scope="module")
def outcomes(tmp_path_factory) -> dict[str, str]:
    """Each planted test's outcome, from one child session."""
    return _session(tmp_path_factory.mktemp("docker-ssh"), _PLANTED, conftest=_GUARD_CONFTEST)


class TestADockerCliAimedAtAnSshDaemonIsRefused:
    """cassini-2i57.33: an unmarked test whose real docker CLI runs ssh fails,
    naming the refusal, in every way the CLI comes to run it; a test whose
    docker call reaches no real host is left alone. Planted in a child
    session with only the guard, each test calling the real docker CLI."""

    @pytest.mark.parametrize("name", _REACHES_FOR_AN_SSH_DAEMON)
    def test_a_docker_cli_that_runs_ssh_fails_its_test_naming_the_refusal(self, outcomes, name):
        said = outcomes[name]
        assert said != "passed", f"{name}: the docker CLI's ssh hop to {_DARK_HOST} went through"
        assert "cassini-2i57.33" in said, f"{name} failed, but not on the guard: {said}"
        assert _DARK_HOST in said, f"{name}: the refusal does not name the hop: {said}"

    @pytest.mark.parametrize("name", _REACHES_NO_REAL_HOST)
    def test_a_docker_call_that_reaches_no_real_host_passes(self, outcomes, name):
        assert outcomes[name] == "passed", f"{name}: {outcomes[name]}"


def _executable(path, body: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    path.chmod(0o755)
    return path


class TestTheGuardRunsTheDockerCliWithoutSsh:
    """cassini-2i57.33, in process: what the guard does with one docker call.
    Each opens its own refusal frame, innermost, so a refusal it provokes on
    purpose lands there and not in this test's own."""

    def test_a_real_docker_cli_that_runs_ssh_is_refused_once_per_hop_and_recorded(self, tmp_path):
        argv = ["docker", "-H", f"ssh://{_DARK_HOST}", "ps"]
        with conftest.refusing_docker_ssh(tmp_path / "refusing", tmp_path / "own") as refused:
            with pytest.raises(RuntimeError, match=r"cassini-2i57\.33") as raised:
                conftest._guarded_subprocess_run(argv, capture_output=True, text=True, timeout=60)

        [said] = refused
        assert said.startswith(f"`docker -H ssh://{_DARK_HOST} ps` ran `ssh "), said
        assert f"-- {_DARK_HOST} docker system dial-stdio`" in said, said
        assert said.count("`ssh ") == 1, f"the CLI retries a refused ssh; each hop is named once: {said}"
        assert said in str(raised.value)
        assert not list((tmp_path / "refusing").glob("*.refused")), "a call's record file outlived the call"

    def test_a_tests_own_ssh_first_on_path_is_left_alone(self, tmp_path, monkeypatch):
        """Negative: the docker CLI runs the test's ssh, not the guard's, and
        the call goes out exactly as the test made it."""
        own = tmp_path / "own"
        _executable(own / "bin" / "ssh", "#!/bin/sh\nexit 255\n")
        env = {
            **os.environ,
            "DOCKER_HOST": f"ssh://{_DARK_HOST}",
            "PATH": f"{own / 'bin'}{os.pathsep}{os.environ['PATH']}",
        }
        seen = []
        monkeypatch.setattr(conftest, "_real_subprocess_run", lambda argv, **kw: seen.append((argv, kw)))

        with conftest.refusing_docker_ssh(tmp_path / "refusing", own):
            conftest._guarded_subprocess_run(["docker", "ps"], env=env)

        assert seen == [(["docker", "ps"], {"env": env})]

    def test_a_docker_that_is_not_the_real_cli_is_left_alone(self, tmp_path, monkeypatch):
        """Negative: a test's fake `docker` on PATH reaches nothing, so its
        call is not rewritten."""
        fake = _executable(tmp_path / "fakebin" / "docker", "#!/bin/sh\nexit 0\n")
        env = {**os.environ, "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}"}
        seen = []
        monkeypatch.setattr(conftest, "_real_subprocess_run", lambda argv, **kw: seen.append((argv, kw)))

        with conftest.refusing_docker_ssh(tmp_path / "refusing", tmp_path / "own"):
            conftest._guarded_subprocess_run(["docker", "ps"], env=env)

        assert seen == [(["docker", "ps"], {"env": env})]

    def test_with_no_frame_open_a_docker_call_runs_unchanged(self, monkeypatch):
        """Negative: between this fixture's teardown and monkeypatch's undo,
        or in a thread an earlier test left behind, there is no frame."""
        seen = []
        monkeypatch.setattr(conftest, "_real_subprocess_run", lambda argv, **kw: seen.append((argv, kw)))
        monkeypatch.setattr(conftest, "_DOCKER_SSH_GUARDS", [])

        conftest._guarded_subprocess_run(["docker", "ps"], capture_output=True)

        assert seen == [(["docker", "ps"], {"capture_output": True})]
