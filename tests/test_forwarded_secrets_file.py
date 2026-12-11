"""A profile's forwarded secrets come from its own file when the caller's shell does not set them (cassini-ud13).

Every salesagent full run recorded "GAM: not configured", so every GAM scenario
on e2e_rest xfailed: the profile's `forward_env` names (GAM_SERVICE_ACCOUNT_JSON
and three more) were read only from the caller's own environment, and no
agent's shell has them. The profile's secrets file,
`~/.config/cassini/<profile name>.env`, fills each name the shell leaves unset
or empty. The shell still wins. The file is refused, with nothing synced or
launched, unless it is a regular file of the caller's own that nobody else may
read or write, outside the repository the sync copies, and no value it holds
is printed, or put on any argv: a forwarded variable is a bare `-e NAME`, its
value in the docker CLI's own environment.

Every case drives the real CLI (`cassini run`, `cassini test`, `cassini
start-run`) against tests/test_per_repo_facts.py's `box`: a `docker` on PATH
that records the argv each launch hands the daemon, and the value its own
environment held for each bare `-e NAME`. A slice goes one leg further,
through the supervisor's own argv parser with the argv and the environment
the client gave its container, because a slice's tests run in a container
the supervisor starts. Each case uses values of its own, so a value found in
output is that case's.

    a name the shell leaves unset?        forwarded from the file; the banner names it and the file
    a name the shell sets?                the shell's value, and the file's is nowhere
    a name the shell sets empty?          the file's value
    quotes, comments, minified JSON?      quotes stripped, comments skipped, the JSON's escapes kept
    a name set twice?                     the later line's value
    a name no launch forwards?            ignored, named in one line without its value
    ... with no value, or only `=`?       counted as a line, never named
    a file others may read?               refused, exit 2, nothing synced or launched
    a symbolic link, a malformed line?    refused, naming the file and why, no line echoed
    a file inside the repository?         refused: the sync would copy it to the box
    a profile that forwards no name?      the file is not read at all, whatever it is
    a name cassini sets itself?           not forwarded, and said so; a supervisor told it refuses
    no file?                              silent, and the run launches as before
    XDG_CONFIG_HOME set?                  the file is under it
    an attach?                            the file is not read
    a launch that crashes?                its traceback prints no forwarded value
    cassini start-run?                    the same file; stdout stays the container name alone
    cassini test?                         the profile's names reach the slice's container by name;
                                          cassini's own tuning names still do not
"""

from __future__ import annotations

import os
import secrets
import sys
from pathlib import Path

import pytest
import typer.main
from typer.testing import CliRunner

from cassini import lifecycle, main, supervisor
from tests import test_per_repo_facts
from tests.test_fleet_burst import _plain
from tests.test_per_repo_facts import cassini_run, cassini_supervisor, cassini_test, make_repo, one

# tests/test_per_repo_facts.py's fixture: a real `docker` on PATH recording
# the argv every launch hands the daemon.
box = test_per_repo_facts.box

# A repo of its own, `acme`, forwarding two names cassini does not own.
FORWARDS = ("DEPLOY_TOKEN", "GAM_SERVICE_ACCOUNT_JSON")
_PROFILE = test_per_repo_facts.AGENT_STARK_PROFILE_WITH_RUN_COMMAND.replace(
    'needs_db = ["all"]',
    'needs_db = ["all"]\nforward_env = ["DEPLOY_TOKEN", "GAM_SERVICE_ACCOUNT_JSON"]',
)


def _acme(tmp_path: Path, profile: str = _PROFILE) -> Path:
    """The repo; its profile is named after its directory, `acme`."""
    return make_repo(tmp_path, "acme", files=(".devcontainer/docker-compose.yml",), profile=profile)


@pytest.fixture(autouse=True)
def _nothing_exported(monkeypatch):
    """The caller's shell sets nothing a launch forwards unless a case says so."""
    for name in (*main.FORWARD_ENV, *FORWARDS, "STRAY_SECRET", lifecycle.FORWARDED_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def secrets_dir(tmp_path, monkeypatch) -> Path:
    """The directory the profile's secrets file is read from, the test's own."""
    where = tmp_path / "secrets"
    where.mkdir(mode=0o700)
    monkeypatch.setenv("CASSINI_SECRETS_DIR", str(where))
    return where


def _write(where: Path, text: str, *, mode: int = 0o600, name: str = "acme") -> Path:
    path = where / f"{name}.env"
    path.write_text(text)
    path.chmod(mode)
    return path


def _value() -> str:
    return f"v-{secrets.token_hex(12)}"


def _said(result) -> str:
    """Everything the command printed, on either stream, without colour."""
    return _plain(result.output + result.stderr)


def _env_lines(result) -> list[str]:
    """The banner's `env :` lines, without the `[sa]` tag or the indent."""
    lines = (" ".join(_plain(line).split()) for line in (result.output + result.stderr).splitlines())
    return [line.removeprefix("[sa] ") for line in lines if line.removeprefix("[sa] ").startswith("env : ")]


def _supervisor(result, client) -> list[str]:
    run = one(client, "run", "-d")
    assert run is not None, f"no supervisor was launched (exit={result.exit_code})\n{_said(result)}"
    return run


def _bare(argv: list[str]) -> list[str]:
    """The names of an argv's bare `-e NAME` words."""
    return [argv[i + 1] for i, word in enumerate(argv[:-1]) if word == "-e" and "=" not in argv[i + 1]]


def _handed(box, argv: list[str], forwarded: dict[str, str], verb: tuple[str, ...] = ("run", "-d")) -> None:
    """Each of `forwarded` reached the container `argv` starts as a bare
    `-e NAME`, its value in docker's environment and on no word of the argv."""
    env = box.env_of(*verb)
    for name, value in forwarded.items():
        assert name in _bare(argv), f"{name} is not a bare `-e {name}` of {argv}"
        assert env.get(name) == value, f"docker's environment held {name}={env.get(name)!r}"
        assert not any(value in word for word in argv), f"{name}'s value is on the argv: {argv}"


class TestAFullRunTakesTheFilesValueForANameTheShellLeavesUnset:
    def test_the_files_value_is_forwarded_and_the_banner_names_the_key_and_the_file(
        self, box, tmp_path, monkeypatch, secrets_dir
    ):
        token = _value()
        path = _write(secrets_dir, f"DEPLOY_TOKEN={token}\n")

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        _handed(box, _supervisor(result, client), {"DEPLOY_TOKEN": token})
        assert token not in _said(result), "the run printed the file's value"
        lines = _env_lines(result)
        assert f"env : DEPLOY_TOKEN, from {path}, the acme profile's secrets file; shown without its value" in lines, (
            _said(result)
        )
        assert not any("exported by the caller" in line for line in lines), lines

    def test_the_shells_value_wins_and_the_files_is_nowhere(self, box, tmp_path, monkeypatch, secrets_dir):
        mine, filed = _value(), _value()
        _write(secrets_dir, f"DEPLOY_TOKEN={filed}\n")
        monkeypatch.setenv("DEPLOY_TOKEN", mine)

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        run = _supervisor(result, client)
        _handed(box, run, {"DEPLOY_TOKEN": mine})
        assert not any(filed in word for word in run), "the file's value reached the launch over the shell's"
        said = _said(result)
        assert mine not in said and filed not in said, "the run printed a forwarded value"
        assert any(line.startswith("env : DEPLOY_TOKEN, exported by the caller") for line in _env_lines(result)), said

    def test_a_name_the_shell_sets_empty_is_filled_from_the_file(self, box, tmp_path, monkeypatch, secrets_dir):
        token = _value()
        _write(secrets_dir, f"DEPLOY_TOKEN={token}\n")
        monkeypatch.setenv("DEPLOY_TOKEN", "")

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        _handed(box, _supervisor(result, client), {"DEPLOY_TOKEN": token})
        assert token not in _said(result)

    def test_quotes_are_stripped_comments_skipped_and_a_minified_jsons_escapes_kept(
        self, box, tmp_path, monkeypatch, secrets_dir
    ):
        token = _value()
        key = (
            f'{{"type":"service_account","private_key":"-----BEGIN-----\\n{secrets.token_hex(8)}\\n-----END-----\\n"}}'
        )
        _write(
            secrets_dir,
            f"# acme's secrets\n\n   # an indented comment\n"
            f"DEPLOY_TOKEN=\"{token}\"\nGAM_SERVICE_ACCOUNT_JSON='{key}'\n",
        )

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        _handed(box, _supervisor(result, client), {"DEPLOY_TOKEN": token, "GAM_SERVICE_ACCOUNT_JSON": key})
        said = _said(result)
        assert token not in said and key not in said and "BEGIN" not in said

    def test_a_name_set_twice_takes_the_later_lines_value(self, box, tmp_path, monkeypatch, secrets_dir):
        early, late = _value(), _value()
        _write(secrets_dir, f"DEPLOY_TOKEN={early}\nDEPLOY_TOKEN={late}\n")

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        _handed(box, _supervisor(result, client), {"DEPLOY_TOKEN": late})


class TestANameNoLaunchForwardsIsIgnored:
    def test_it_is_named_once_without_its_value_and_not_forwarded(self, box, tmp_path, monkeypatch, secrets_dir):
        stray, token = _value(), _value()
        path = _write(secrets_dir, f"STRAY_SECRET={stray}\nDEPLOY_TOKEN={token}\n")

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        run = _supervisor(result, client)
        assert not any("STRAY_SECRET" in word or stray in word for word in run), f"a stray name was forwarded: {run}"
        said = _said(result)
        assert stray not in said, "the run printed the stray name's value"
        notes = [line for line in said.splitlines() if "STRAY_SECRET" in line]
        assert len(notes) == 1 and str(path) in notes[0] and "ignor" in notes[0], said

    @pytest.mark.parametrize("padding", ["=", "===="], ids=["empty", "only-equals"])
    def test_one_set_to_no_value_is_counted_and_never_named(self, box, tmp_path, monkeypatch, secrets_dir, padding):
        """A base32 key fragment (capitals and digits) with its `=` padding
        parses as NAME=; the note must not print it as a name."""
        fragment = "JBSWY3DPEHPK3PXP" + secrets.token_hex(6).upper()
        token = _value()
        path = _write(secrets_dir, f"DEPLOY_TOKEN={token}\n{fragment}{padding}\n")

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        _handed(box, _supervisor(result, client), {"DEPLOY_TOKEN": token})
        said = _said(result)
        assert fragment not in said and fragment[16:] not in said, said
        notes = [line for line in said.splitlines() if "ignored" in line]
        assert len(notes) == 1 and "1 line" in notes[0] and str(path) in notes[0], said


class TestAFileItCannotTrustIsRefused:
    @pytest.mark.parametrize("mode", [0o644, 0o640, 0o604, 0o660])
    def test_a_file_others_may_read_or_write_refuses_the_run_with_nothing_synced_or_launched(
        self, box, tmp_path, monkeypatch, secrets_dir, mode
    ):
        token = _value()
        path = _write(secrets_dir, f"DEPLOY_TOKEN={token}\n", mode=mode)

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        assert result.exit_code == 2, _said(result)
        assert one(client, "run", "-d") is None, "a refused file still launched a supervisor"
        assert not (tmp_path / "runs").exists() or not any((tmp_path / "runs").iterdir()), "the tree was synced"
        said = _said(result)
        assert token not in said
        assert str(path) in said and "600" in said, said
        assert "nothing was synced" in said, said

    def test_a_symbolic_link_is_refused(self, box, tmp_path, monkeypatch, secrets_dir):
        token = _value()
        real = tmp_path / "elsewhere.env"
        real.write_text(f"DEPLOY_TOKEN={token}\n")
        real.chmod(0o600)
        (secrets_dir / "acme.env").symlink_to(real)

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        assert result.exit_code == 2, _said(result)
        assert one(client, "run", "-d") is None
        said = _said(result)
        assert token not in said and str(secrets_dir / "acme.env") in said and "link" in said, said

    def test_a_line_that_is_not_name_equals_value_is_refused_by_number_without_echoing_it(
        self, box, tmp_path, monkeypatch, secrets_dir
    ):
        token = _value()
        # The second line is what a key pasted across lines leaves: a
        # fragment with `=` padding that a looser rule would take for a
        # NAME, and then print as a name the launch does not forward.
        fragment = f"MIIEvQIBADANBgkq{secrets.token_hex(12)}"
        path = _write(secrets_dir, f"DEPLOY_TOKEN={token}\n{fragment}==\n")

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        assert result.exit_code == 2, _said(result)
        assert one(client, "run", "-d") is None
        said = _said(result)
        assert token not in said and fragment not in said and fragment[16:] not in said, said
        assert str(path) in said and "line 2" in said, said

    def test_a_line_with_no_equals_sign_is_refused_by_number_without_echoing_it(
        self, box, tmp_path, monkeypatch, secrets_dir
    ):
        token, fragment = _value(), _value()
        path = _write(secrets_dir, f"DEPLOY_TOKEN={token}\n\n  {fragment}\n")

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        assert result.exit_code == 2, _said(result)
        assert one(client, "run", "-d") is None
        said = _said(result)
        assert token not in said and fragment not in said, said
        assert str(path) in said and "line 3" in said, said

    def test_a_file_inside_the_repository_is_refused_because_the_sync_would_copy_it(self, box, tmp_path, monkeypatch):
        repo = _acme(tmp_path)
        inside = repo / "config"
        inside.mkdir()
        monkeypatch.setenv("CASSINI_SECRETS_DIR", str(inside))
        token = _value()
        path = _write(inside, f"DEPLOY_TOKEN={token}\n")

        result, client = cassini_run(box, repo, monkeypatch, "all")

        assert result.exit_code == 2, _said(result)
        assert one(client, "run", "-d") is None
        assert not (tmp_path / "runs").exists() or not any((tmp_path / "runs").iterdir()), "the tree was synced"
        said = _said(result)
        assert token not in said and str(path) in said and "inside the repository" in said, said


class TestAProfileThatForwardsNoNameOfItsOwnNeverReadsTheFile:
    @pytest.mark.parametrize(
        "text, mode",
        [("DEPLOY_TOKEN=x\n", 0o644), ("not a pair\n", 0o600)],
        ids=["mode-644", "malformed"],
    )
    @pytest.mark.parametrize("command", ["run", "test"])
    def test_a_launch_goes_ahead_as_before_whatever_the_file_is(
        self, box, tmp_path, monkeypatch, secrets_dir, text, mode, command
    ):
        path = _write(secrets_dir, text, mode=mode)
        repo = _acme(tmp_path, test_per_repo_facts.AGENT_STARK_PROFILE_WITH_RUN_COMMAND)

        if command == "run":
            result, client = cassini_run(box, repo, monkeypatch, "all")
        else:
            result, client = cassini_test(box, repo, monkeypatch, "fast")

        _supervisor(result, client)
        assert str(path) not in _said(result), _said(result)


class TestANameCassiniSetsItselfIsNotForwarded:
    def test_the_launch_says_so_and_hands_it_nowhere(self, box, tmp_path, monkeypatch, secrets_dir):
        profile = _PROFILE.replace('forward_env = ["DEPLOY_TOKEN"', 'forward_env = ["DOCKER_HOST", "DEPLOY_TOKEN"')
        token = _value()
        _write(secrets_dir, f"DOCKER_HOST=tcp://elsewhere:2375\nDEPLOY_TOKEN={token}\n")

        result, client = cassini_test(box, _acme(tmp_path, profile), monkeypatch, "fast")

        run = _supervisor(result, client)
        _handed(box, run, {"DEPLOY_TOKEN": token})
        assert "elsewhere" not in " ".join(run) and box.env_of("run", "-d").get("DOCKER_HOST") != "tcp://elsewhere:2375"
        assert f"{lifecycle.FORWARDED_ENV}=DEPLOY_TOKEN" in run, run
        assert "not forwarding DOCKER_HOST" in _said(result), _said(result)

    @pytest.mark.parametrize("named", ["PATH", lifecycle.MACHINE_MAX_RUNS_ENV, "not-a-name", "DOCKER_HOST"])
    def test_a_supervisor_told_to_forward_one_refuses_to_start(self, monkeypatch, capsys, named):
        started: list[dict] = []
        monkeypatch.setattr(supervisor, "run", lambda **kw: started.append(kw) or 0)
        monkeypatch.setenv(lifecycle.FORWARDED_ENV, f"DEPLOY_TOKEN,{named}")
        monkeypatch.setattr(
            sys,
            "argv",
            ["cassini-supervisor", "--run-id", "r1", "--wid", "as-1", "--base", "/b", "--workdir", "/w", "--", "true"],
        )

        with pytest.raises(SystemExit) as exited:
            supervisor.main()

        assert exited.value.code == 2 and not started, capsys.readouterr().err
        assert lifecycle.FORWARDED_ENV in capsys.readouterr().err


class TestWithNoFileARunIsAsBefore:
    def test_a_missing_file_is_silent(self, box, tmp_path, monkeypatch, secrets_dir):
        token = _value()
        monkeypatch.setenv("DEPLOY_TOKEN", token)

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        _handed(box, _supervisor(result, client), {"DEPLOY_TOKEN": token})
        assert str(secrets_dir) not in _said(result), _said(result)

    def test_the_file_lives_under_xdg_config_home(self, box, tmp_path, monkeypatch):
        monkeypatch.delenv("CASSINI_SECRETS_DIR", raising=False)
        config = tmp_path / "config"
        (config / "cassini").mkdir(parents=True)
        monkeypatch.setenv("XDG_CONFIG_HOME", str(config))
        token = _value()
        path = _write(config / "cassini", f"DEPLOY_TOKEN={token}\n")

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "all")

        _handed(box, _supervisor(result, client), {"DEPLOY_TOKEN": token})
        assert str(path) in _said(result) and token not in _said(result)

    def test_an_attach_does_not_read_the_file(self, box, tmp_path, monkeypatch, secrets_dir):
        """Read on the launch path only: `--attach-if-running` with nothing
        in flight is refused (exit 1) before any launch, and a file that
        would refuse a launch (exit 2) is never looked at."""
        path = _write(secrets_dir, f"DEPLOY_TOKEN={_value()}\n", mode=0o644)

        result, client = cassini_run(box, _acme(tmp_path), monkeypatch, "--attach-if-running", "all")

        assert result.exit_code == 1, _said(result)
        assert str(path) not in _said(result), _said(result)


class TestALaunchThatCrashesPrintsNoForwardedValue:
    def test_its_traceback_names_no_local_holding_one(self, box, tmp_path, monkeypatch, secrets_dir, capsys):
        """Typer's pretty traceback prints each frame's locals by default,
        and run()'s hold the forwarded values. Driven through the app itself
        (not CliRunner, which bypasses Typer's exception hook), and the hook
        the process would run."""
        token, mine = _value(), _value()
        _write(secrets_dir, f"DEPLOY_TOKEN={token}\n")
        monkeypatch.setenv("GAM_SERVICE_ACCOUNT_JSON", mine)

        def crash(*_caps, **kw):
            assert kw["forward"]["DEPLOY_TOKEN"] == token
            raise RuntimeError("the launch crashed")

        monkeypatch.setattr(main.launch_mod, "launch", crash)
        monkeypatch.setenv("TERM", "dumb")
        monkeypatch.delenv("TYPER_STANDARD_TRACEBACK", raising=False)
        monkeypatch.delenv("_TYPER_STANDARD_TRACEBACK", raising=False)
        monkeypatch.chdir(_acme(tmp_path))
        monkeypatch.setattr(sys, "argv", ["cassini", "run", "--detach", "all"])
        box.reset()

        with pytest.raises(RuntimeError) as crashed:
            main.app()
        capsys.readouterr()
        typer.main.except_hook(crashed.type, crashed.value, crashed.tb)

        printed = capsys.readouterr()
        said = printed.out + printed.err
        assert "the launch crashed" in said, said
        assert token not in said and mine not in said, "the traceback printed a forwarded value"


class TestStartRunReadsTheSameFile:
    def test_the_files_value_is_forwarded_and_stdout_stays_the_container_name(
        self, box, tmp_path, monkeypatch, secrets_dir
    ):
        token = _value()
        path = _write(secrets_dir, f"DEPLOY_TOKEN={token}\n")
        repo = _acme(tmp_path)
        box.reset()
        monkeypatch.chdir(repo)

        result = CliRunner().invoke(
            main.app, ["start-run", "--base", str(tmp_path / "runs"), "--suite", "all", "--", "true"]
        )

        _handed(box, _supervisor(result, box.calls()), {"DEPLOY_TOKEN": token})
        assert len(result.stdout.splitlines()) == 1, (
            f"start-run's stdout is more than the container name: {result.stdout!r}"
        )
        assert token not in _said(result)
        assert str(path) in result.stderr, result.stderr

    def test_a_file_others_may_read_launches_nothing(self, box, tmp_path, monkeypatch, secrets_dir):
        _write(secrets_dir, f"DEPLOY_TOKEN={_value()}\n", mode=0o644)
        box.reset()
        monkeypatch.chdir(_acme(tmp_path))

        result = CliRunner().invoke(
            main.app, ["start-run", "--base", str(tmp_path / "runs"), "--suite", "all", "--", "true"]
        )

        assert result.exit_code == 2, _said(result)
        assert one(box.calls(), "run", "-d") is None
        assert result.stdout == "", f"a refusal wrote to start-run's stdout: {result.stdout!r}"


class TestASliceGetsTheProfilesForwardedNames:
    def test_the_files_and_the_shells_values_reach_the_slices_container_by_name_and_cassinis_own_do_not(
        self, box, tmp_path, monkeypatch, secrets_dir
    ):
        token, key = _value(), _value()
        path = _write(secrets_dir, f"DEPLOY_TOKEN={token}\n")
        monkeypatch.setenv("GAM_SERVICE_ACCOUNT_JSON", key)
        # One of cassini's own full-run tuning names: a slice never forwarded
        # it, and still does not.
        monkeypatch.setenv("E2E_WORKERS", "7")

        result, client = cassini_test(box, _acme(tmp_path), monkeypatch, "fast")

        run = _supervisor(result, client)
        _handed(box, run, {"DEPLOY_TOKEN": token, "GAM_SERVICE_ACCOUNT_JSON": key})
        assert "E2E_WORKERS" not in _bare(run) and "E2E_WORKERS=7" not in run, (
            f"a slice now forwards cassini's own tuning name: {run}"
        )
        said = _said(result)
        assert token not in said and key not in said, "the slice printed a forwarded value"
        assert str(path) in said, said

        # The box leg: docker starts the supervisor with each `-e` of its argv
        # in its environment, the bare ones' values from the CLI's.
        given = box.env_of("run", "-d")
        for i, word in enumerate(run[:-1]):
            if word == "-e" and run[i + 1].startswith(f"{lifecycle.FORWARDED_ENV}="):
                monkeypatch.setenv(*run[i + 1].split("=", 1))
        for name in FORWARDS:
            monkeypatch.setenv(name, given[name])
        monkeypatch.delenv("E2E_WORKERS")
        boxed = cassini_supervisor(box, run, monkeypatch)

        sliced = [call for call in boxed if call[:1] == ["run"] and "-d" not in call]
        assert sliced, f"the supervisor started no slice container: {boxed}"
        _handed(box, sliced[0], {"DEPLOY_TOKEN": token, "GAM_SERVICE_ACCOUNT_JSON": key}, verb=("run", "--name"))

    def test_a_file_others_may_read_refuses_the_slice_with_nothing_synced_or_launched(
        self, box, tmp_path, monkeypatch, secrets_dir
    ):
        path = _write(secrets_dir, f"DEPLOY_TOKEN={_value()}\n", mode=0o644)

        result, client = cassini_test(box, _acme(tmp_path), monkeypatch, "fast")

        assert result.exit_code == 2, _said(result)
        assert one(client, "run", "-d") is None
        said = _said(result)
        assert str(path) in said and "nothing was synced" in said, said


def test_the_file_path_override_is_the_tests_own():
    """Every test reads an empty directory of its own unless it names a file:
    tests/conftest.py points CASSINI_SECRETS_DIR there, so none opens the
    owner's real ~/.config/cassini/*.env."""
    where = os.environ.get("CASSINI_SECRETS_DIR", "")
    assert where and not os.listdir(where), where
