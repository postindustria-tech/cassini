"""`cassini env` says what a launch from this repo forwards, by name and source, never a value (cassini-vqdy).

The forwarded environment (cassini-ud13) fills each name a profile forwards
from the caller's shell, else from the profile's secrets file. Nothing showed
an owner which names those are, where the file must be, or why a launch
refused it. `cassini env` answers from the same reader every launch uses, so
what it reports is what a launch would do, and it refuses nothing: a file a
launch would refuse is reported with the reason.

Every case drives the real CLI against a repository on disk and a secrets
directory of the test's own (tests/conftest.py points every test at an empty
one, and a case that writes a file points at its own).

    a name the shell sets, one only the file sets, one neither sets?
                                        shell, file, missing; the same in --json
    which names does a slice forward?   the profile's forward_env only; a full run adds FORWARD_ENV's
    every value set?                    no value, and no value's length, in the report or in --json
    a file a launch refuses?            reported with the reason, exit 0; the shell's names still listed
    a malformed line, a symbolic link, a file inside the repository?
                                        the reason, never the line's text
    no file?                            said, and every name comes from the shell or nowhere
    a profile that forwards no name?    the file is not read, and the command says so
    a name cassini sets itself?         not forwarded, and said so
    a name the file sets that no launch forwards?
                                        named, without its value
    no profile here?                    one line saying so, exit 0
    the reference's salesagent example? a file written from it passes the checks
    and a real launch?                  `cassini run` takes each name from where `cassini env` said
    the help and the primer?            name `cassini env`
"""

from __future__ import annotations

import json
import re
import secrets
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import lifecycle, main
from tests import test_per_repo_facts
from tests.test_forwarded_secrets_file import _acme, _env_lines, _said, _write
from tests.test_per_repo_facts import cassini_run, make_repo, salesagent_repo

box = test_per_repo_facts.box

# The acme profile's forward_env (tests/test_forwarded_secrets_file.py).
FORWARDS = ("DEPLOY_TOKEN", "GAM_SERVICE_ACCOUNT_JSON")
SALESAGENT_GAM = (
    "GAM_SERVICE_ACCOUNT_JSON",
    "GAM_SUITE_NETWORK_CODE",
    "GAM_SUITE_ADVERTISER_ID",
    "GAM_SUITE_AD_UNIT_IDS",
)
SOURCES = {"shell", "file", "missing", "unread", "cassini"}


@pytest.fixture(autouse=True)
def _nothing_exported(monkeypatch):
    """The caller's shell sets nothing a launch forwards unless a case says so."""
    salesagent = ("BDD_SHARD_XDIST_N", "SA_RUN_COMMIT", "SA_RUN_BRANCH", "SA_RUN_TREE", *SALESAGENT_GAM)
    for name in (*main.FORWARD_ENV, *FORWARDS, *salesagent, "STRAY_SECRET", lifecycle.FORWARDED_ENV):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def secrets_dir(tmp_path, monkeypatch) -> Path:
    where = tmp_path / "secrets"
    where.mkdir(mode=0o700)
    monkeypatch.setenv("CASSINI_SECRETS_DIR", str(where))
    return where


def _env(repo: Path, monkeypatch, *args: str):
    monkeypatch.chdir(repo)
    return CliRunner().invoke(main.app, ["env", *args])


def _record(repo: Path, monkeypatch) -> dict:
    result = _env(repo, monkeypatch, "--json")
    assert result.exit_code == 0, _said(result)
    return json.loads(result.stdout)


def _rows(result) -> dict[str, tuple[str, str]]:
    """The report's table: each name's source and what forwards it."""
    rows: dict[str, tuple[str, str]] = {}
    lines = result.stdout.splitlines()
    start = next(i for i, line in enumerate(lines) if line.split()[:2] == ["NAME", "SOURCE"])
    for line in lines[start + 1 :]:
        if not line.strip():
            break
        name, source, by = line.split(None, 2)
        rows[name] = (source, by)
    return rows


def _sources(record: dict) -> dict[str, str]:
    return {entry["name"]: entry["source"] for entry in record["names"]}


def _value(length: int = 0) -> str:
    token = f"v-{secrets.token_hex(12)}"
    return token + "x" * (length - len(token)) if length else token


class TestEachNameIsListedWithWhereALaunchTakesIt:
    def test_shell_file_and_missing_names_are_told_apart(self, tmp_path, monkeypatch, secrets_dir):
        path = _write(secrets_dir, f"GAM_SERVICE_ACCOUNT_JSON={_value()}\n")
        monkeypatch.setenv("DEPLOY_TOKEN", _value())
        repo = _acme(tmp_path)

        result = _env(repo, monkeypatch)

        assert result.exit_code == 0, _said(result)
        rows = _rows(result)
        assert rows["DEPLOY_TOKEN"][0] == "shell", rows
        assert rows["GAM_SERVICE_ACCOUNT_JSON"][0] == "file", rows
        assert rows["BDD_XDIST_N"][0] == "missing", rows
        assert str(path) in result.stdout
        assert "acme" in result.stdout
        record = _record(repo, monkeypatch)
        assert record["profile"] == "acme"
        assert record["file"]["path"] == str(path)
        assert record["file"]["verdict"] == "passed"
        assert record["file"]["why"] is None
        assert _sources(record) == {
            **dict.fromkeys(main.FORWARD_ENV, "missing"),
            "DEPLOY_TOKEN": "shell",
            "GAM_SERVICE_ACCOUNT_JSON": "file",
        }

    def test_a_name_the_shell_sets_empty_comes_from_the_file(self, tmp_path, monkeypatch, secrets_dir):
        _write(secrets_dir, f"DEPLOY_TOKEN={_value()}\n")
        monkeypatch.setenv("DEPLOY_TOKEN", "")

        assert _sources(_record(_acme(tmp_path), monkeypatch))["DEPLOY_TOKEN"] == "file"

    def test_a_slice_forwards_only_the_profiles_own_names(self, tmp_path, monkeypatch, secrets_dir):
        repo = _acme(tmp_path)

        record = _record(repo, monkeypatch)
        rows = _rows(_env(repo, monkeypatch))

        by_name = {entry["name"]: entry for entry in record["names"]}
        assert [entry["name"] for entry in record["names"]] == [*main.FORWARD_ENV, *FORWARDS]
        for name in FORWARDS:
            assert by_name[name]["run"] and by_name[name]["slice"], by_name[name]
            assert rows[name][1] == "cassini run, cassini test", rows[name]
        for name in main.FORWARD_ENV:
            assert by_name[name]["run"] and not by_name[name]["slice"], by_name[name]
            assert rows[name][1] == "cassini run", rows[name]

    def test_the_json_carries_names_and_sources_only(self, tmp_path, monkeypatch, secrets_dir):
        _write(secrets_dir, f"DEPLOY_TOKEN={_value()}\nSTRAY_SECRET={_value()}\n")

        record = _record(_acme(tmp_path), monkeypatch)

        assert set(record) == {"profile", "profile_source", "file", "names"}, record
        assert set(record["file"]) == {"path", "verdict", "why", "ignored", "ignored_lines"}, record["file"]
        for entry in record["names"]:
            assert set(entry) == {"name", "source", "run", "slice"}, entry
            assert entry["source"] in SOURCES, entry
        assert record["file"]["ignored"] == ["STRAY_SECRET"]


class TestNoValueIsPrinted:
    def test_not_a_value_nor_its_length_even_when_every_value_is_set(self, tmp_path, monkeypatch, secrets_dir):
        # Lengths no path or count in the report has reason to contain.
        filed = {name: _value(7919 + i) for i, name in enumerate(main.FORWARD_ENV)}
        shell = {"DEPLOY_TOKEN": _value(6143), "GAM_SERVICE_ACCOUNT_JSON": _value(5281)}
        stray = _value(4447)
        _write(secrets_dir, "".join(f"{k}={v}\n" for k, v in filed.items()) + f"STRAY_SECRET={stray}\n")
        for name, value in shell.items():
            monkeypatch.setenv(name, value)
        repo = _acme(tmp_path)

        said = _said(_env(repo, monkeypatch)) + _said(_env(repo, monkeypatch, "--json"))

        for value in (*filed.values(), *shell.values(), stray):
            assert value[:16] not in said, "the report printed a forwarded value"
            assert str(len(value)) not in said, f"the report printed a value's length ({len(value)})"
        assert set(_sources(_record(repo, monkeypatch)).values()) == {"shell", "file"}


class TestAFileALaunchRefusesIsReportedNotRefused:
    def test_a_file_others_may_read_is_named_with_the_reason_and_the_shells_names_still_listed(
        self, tmp_path, monkeypatch, secrets_dir
    ):
        path = _write(secrets_dir, f"GAM_SERVICE_ACCOUNT_JSON={_value()}\n", mode=0o644)
        monkeypatch.setenv("DEPLOY_TOKEN", _value())
        repo = _acme(tmp_path)

        result = _env(repo, monkeypatch)
        record = _record(repo, monkeypatch)

        assert result.exit_code == 0, _said(result)
        assert "its mode is 644" in result.stdout, result.stdout
        assert record["file"]["verdict"] == "refused"
        assert record["file"]["path"] == str(path)
        assert "its mode is 644" in record["file"]["why"]
        sources = _sources(record)
        assert sources["DEPLOY_TOKEN"] == "shell"
        assert sources["GAM_SERVICE_ACCOUNT_JSON"] == "unread"

    def test_a_malformed_line_is_named_by_its_number_never_its_text(self, tmp_path, monkeypatch, secrets_dir):
        fragment = secrets.token_hex(16)
        _write(secrets_dir, f"DEPLOY_TOKEN={_value()}\n{fragment}\n")
        repo = _acme(tmp_path)

        result = _env(repo, monkeypatch)
        record = _record(repo, monkeypatch)

        assert result.exit_code == 0
        assert record["file"]["verdict"] == "refused"
        assert "line 2" in record["file"]["why"]
        assert fragment not in _said(result) + json.dumps(record)

    def test_a_symbolic_link_is_refused_by_name(self, tmp_path, monkeypatch, secrets_dir):
        real = _write(tmp_path, f"DEPLOY_TOKEN={_value()}\n", name="elsewhere")
        (secrets_dir / "acme.env").symlink_to(real)

        record = _record(_acme(tmp_path), monkeypatch)

        assert record["file"]["verdict"] == "refused"
        assert "symbolic link" in record["file"]["why"]

    def test_a_file_inside_the_repository_is_refused(self, tmp_path, monkeypatch):
        repo = _acme(tmp_path)
        inside = repo / "secrets"
        inside.mkdir(mode=0o700)
        _write(inside, f"DEPLOY_TOKEN={_value()}\n")
        monkeypatch.setenv("CASSINI_SECRETS_DIR", str(inside))

        record = _record(repo, monkeypatch)

        assert record["file"]["verdict"] == "refused"
        assert "inside the repository" in record["file"]["why"]


class TestWhatTheFileIsNotAskedFor:
    def test_no_file_is_said_and_nothing_comes_from_one(self, tmp_path, monkeypatch, secrets_dir):
        repo = _acme(tmp_path)

        record = _record(repo, monkeypatch)

        assert record["file"]["verdict"] == "missing"
        assert record["file"]["path"] == str(secrets_dir / "acme.env")
        assert set(_sources(record).values()) == {"missing"}

    def test_a_profile_that_forwards_no_name_does_not_read_the_file(self, tmp_path, monkeypatch, secrets_dir):
        _write(secrets_dir, "this is not a pair\n", mode=0o644)
        repo = make_repo(
            tmp_path,
            "acme",
            files=(".devcontainer/docker-compose.yml",),
            profile=test_per_repo_facts.AGENT_STARK_PROFILE_WITH_RUN_COMMAND,
        )

        result = _env(repo, monkeypatch)
        record = _record(repo, monkeypatch)

        assert result.exit_code == 0
        assert record["file"]["verdict"] == "not-read", record["file"]
        assert [e["name"] for e in record["names"]] == list(main.FORWARD_ENV)
        assert not any(e["slice"] for e in record["names"])
        assert "forward_env" in result.stdout

    def test_a_name_cassini_sets_itself_is_not_forwarded(self, tmp_path, monkeypatch, secrets_dir):
        profile = test_per_repo_facts.AGENT_STARK_PROFILE_WITH_RUN_COMMAND.replace(
            'needs_db = ["all"]', 'needs_db = ["all"]\nforward_env = ["DEPLOY_TOKEN", "DOCKER_HOST"]'
        )
        repo = make_repo(tmp_path, "acme", files=(".devcontainer/docker-compose.yml",), profile=profile)

        record = _record(repo, monkeypatch)
        rows = _rows(_env(repo, monkeypatch))

        entry = next(e for e in record["names"] if e["name"] == "DOCKER_HOST")
        assert entry == {"name": "DOCKER_HOST", "source": "cassini", "run": False, "slice": False}
        assert rows["DOCKER_HOST"][0] == "cassini", rows

    def test_a_name_no_launch_forwards_is_named_without_its_value(self, tmp_path, monkeypatch, secrets_dir):
        stray = _value()
        _write(secrets_dir, f"STRAY_SECRET={stray}\n")
        repo = _acme(tmp_path)

        result = _env(repo, monkeypatch)

        assert "STRAY_SECRET" in result.stdout
        assert stray not in _said(result)


class TestOutsideAProfiledRepo:
    def test_one_line_says_why_and_the_command_succeeds(self, tmp_path, monkeypatch):
        repo = make_repo(tmp_path, "some-other-project")

        result = _env(repo, monkeypatch)
        record = _record(repo, monkeypatch)

        assert result.exit_code == 0, _said(result)
        first = result.stdout.splitlines()[0]
        assert "no cassini profile" in first, first
        assert record["profile"] is None
        assert record["names"] == []


class TestTheReference:
    def test_the_salesagent_example_passes_the_checks(self, tmp_path, monkeypatch, secrets_dir):
        repo = salesagent_repo(tmp_path)
        reference = _env(repo, monkeypatch).stdout
        example = [line.strip() for line in reference.splitlines() if re.match(r"^\s+GAM_[A-Z_]+=", line)]
        assert [line.split("=", 1)[0] for line in example] == list(SALESAGENT_GAM), reference
        assert all("<" in line.split("=", 1)[1] for line in example), "an example value looks real"
        _write(secrets_dir, "\n".join(example) + "\n", name="salesagent")

        record = _record(repo, monkeypatch)

        assert record["profile"] == "salesagent"
        assert record["file"]["verdict"] == "passed", record["file"]
        sources = _sources(record)
        assert all(sources[name] == "file" for name in SALESAGENT_GAM), sources

    def test_the_reference_covers_the_format_precedence_and_the_refusals(self, tmp_path, monkeypatch):
        said = " ".join(_env(_acme(tmp_path), monkeypatch).stdout.split())
        for words in ("NAME=value", "chmod 600", "symbolic link", "-e NAME", "docker inspect", "later line"):
            assert words in said, f"the reference does not say {words!r}"


class TestALaunchTakesEachNameFromWhereCassiniEnvSaid:
    def test_cassini_run_forwards_the_names_from_the_sources_cassini_env_reports(
        self, box, tmp_path, monkeypatch, secrets_dir
    ):
        path = _write(secrets_dir, f"GAM_SERVICE_ACCOUNT_JSON={_value()}\n")
        monkeypatch.setenv("DEPLOY_TOKEN", _value())
        repo = _acme(tmp_path)
        sources = _sources(_record(repo, monkeypatch))

        result, _ = cassini_run(box, repo, monkeypatch, "all")

        lines = _env_lines(result)
        filed = [k for k, v in sources.items() if v == "file"]
        shell = [k for k, v in sources.items() if v == "shell"]
        assert any(line.startswith(f"env : {' '.join(filed)}, from {path}") for line in lines), lines
        assert any(line.startswith(f"env : {' '.join(shell)}, exported by the caller") for line in lines), lines


class TestTheHelpAndThePrimerPointAtIt:
    def test_cassini_run_help_names_cassini_env(self, tmp_path, monkeypatch):
        monkeypatch.chdir(_acme(tmp_path))
        assert "cassini env" in CliRunner().invoke(main.app, ["run", "--help"]).output

    def test_cassini_test_help_names_cassini_env(self):
        result = CliRunner().invoke(main.app, ["test", "--help"], env={"COLUMNS": "200"})
        assert "cassini env" in " ".join(result.output.split())

    def test_the_primer_names_cassini_env(self, tmp_path, monkeypatch):
        monkeypatch.chdir(salesagent_repo(tmp_path))
        assert "cassini env" in CliRunner().invoke(main.app, ["prime"]).output
