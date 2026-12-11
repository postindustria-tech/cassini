"""A full run's variables: one rule for every `env` table, and a banner that follows the precedence (cassini-2i57.10).

Two files hold `env` tables for a full run: the fleet configuration, on a
machine or a pool (cassini-9rx5.13), and the repo's profile, per machine type
(cassini-9rx5.32). They had two parsers that promised to agree (the review's
DRY-02), and they did not word their refusals alike. One parser serves both
now, so one table of bad values is refused in the same words by either file.

What a full run starts with is chosen key by key, highest row first
(docs/architecture/fleet.md, "Run variables"): the caller's export, the machine's
`env` table, the profile's entry for the machine's type, and cassini's box
defaults on a machine at the runner's high tier. The `env :` lines of `cassini
run`'s banner say which row each variable came from, and which of a row's
values a higher row overrides, so the banner and the launch cannot disagree.
Before this the banner said nothing of an export or of the box defaults, so
an export of E2E_WORKERS=5 over a pool's table printed the pool's 2.

Every case drives the real CLI: `cassini fleet status` over a fleet.toml,
`cassini run` over a profile file, and `cassini run --detach` over a fake
fleet world with its launch seam faked (tests/test_fleet_placement.py's
`cassini_run`), reading the banner it printed and the environment it launched
with. A launch docker refuses goes one seam lower, to a `docker` on PATH
(tests/test_per_repo_facts.py's `box`), so the error is the one the real
launch raises.

    a bad value in fleet.toml and in the profile?    refused in the same words, whatever the value
    row 1, an export over a pool's table?            the export wins, and the pool's line says so
    row 1, a name the profile forwards?              named without its value, which the run still gets
    row 1, from the profile's secrets file?          named with the file, never a value, and it wins over a pool
    row 2, a pool's table?                           its values, and no box defaults
    row 3, a type entry over the box defaults?       the entry's values, and the defaults' line says which it overrides
    row 4, no table on a 196 GB machine?             the box defaults, and the machine's memory
    row 4 on a host nobody placed?                   the same, naming the host and who chose it
    below the floor, with no table or entry?         no box defaults, and why
    a run without bdd?                               no E2E_WORKERS or BDD_XDIST_N from rows 2 to 4, shown or sent
    a launch docker refuses?                         its error names the forwarded variables without their values
"""

from __future__ import annotations

import os
import re
import secrets
import shutil
import subprocess
import traceback
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import main, profile, runtime
from tests import test_fleet_placement, test_per_repo_facts
from tests.fleet_world import IDLE, busy
from tests.test_fleet_burst import _plain
from tests.test_fleet_placement import (
    BOX_DEFAULTS,
    C7A_ENTRY,
    CONTROLLER_HOST,
    FULL_PERMANENT,
    ONLY_SPOT_FREE,
    PERMANENT,
    SMALL_ENV,
    SMALL_POOL,
    SPOT_BOTH_TYPES,
    _c7a_server,
    _launched_on,
    _reads,
    _small_server,
)

# tests/test_fleet_placement.py's fixtures: `cassini run --detach` against a
# fleet configuration and a fake world, with a plain profile or the shipped
# salesagent one.
cassini_run = test_fleet_placement.cassini_run
salesagent_run = test_fleet_placement.salesagent_run
# tests/test_per_repo_facts.py's fixture: a real `docker` on PATH recording
# the argv a launch hands the daemon, the box-native transport, and the run
# root in the test's own directory.
box = test_per_repo_facts.box

# The profile loader itself, before any fixture replaces it.
_LOAD_PROFILE = profile.load


@pytest.fixture(autouse=True)
def _nothing_exported(monkeypatch):
    """The caller exports nothing a full run forwards unless a case says so:
    neither cassini's own names nor the shipped profile's."""
    (salesagent,) = [p for p in profile.shipped() if p.name == "salesagent"]
    for name in (*main.FORWARD_ENV, *salesagent.forward_env):
        monkeypatch.delenv(name, raising=False)


# --- one table of bad values, refused alike by both files --------------------

BAD_ENV = [
    pytest.param('env = { "E2E-WORKERS" = 2 }', "E2E-WORKERS", id="bad-name"),
    pytest.param("env = { E2E_WORKERS = true }", "E2E_WORKERS", id="bool"),
    pytest.param("env = { E2E_WORKERS = -1 }", "E2E_WORKERS", id="negative"),
    pytest.param('env = { E2E_WORKERS = "" }', "E2E_WORKERS", id="empty-string"),
    pytest.param("env = { E2E_WORKERS = 2.5 }", "E2E_WORKERS", id="float"),
    pytest.param("env = { E2E_WORKERS = [2] }", "E2E_WORKERS", id="list"),
    pytest.param('env = "E2E_WORKERS=2"', "`env`", id="not-a-table"),
]

# A profile of the repo's own, in the worktree, with one machine-type entry.
_PROFILE = """\
compose_file = "docker-compose.yml"
service = "tests"
run_command = ["true"]
mem_gb = 65.0

[machine_types."worker-a-vm"]
measured = "a measurement"
"""


def _the_complaint(text: str) -> str:
    """What a refusal says about the table, from its `env` on: the part both
    files share, after each names where the table is."""
    flat = " ".join(text.split())
    assert "`env`" in flat, text
    return flat[flat.index("`env`") :]


class TestOneEnvTableRuleForBothFiles:
    @pytest.mark.parametrize("line, named", BAD_ENV)
    def test_a_bad_value_is_refused_in_the_same_words_by_the_fleet_file_and_the_profile(
        self, cassini_run, tmp_path, monkeypatch, line, named
    ):
        invoke, seen = cassini_run
        (tmp_path / "fleet.toml").write_text(PERMANENT.replace("max_runs = 1\n", f"max_runs = 1\n{line}\n"))
        fleet = CliRunner().invoke(main.app, ["fleet", "status"])
        assert fleet.exit_code == 2, fleet.output
        assert "invalid fleet configuration" in fleet.output, fleet.output

        monkeypatch.setattr(profile, "load", _LOAD_PROFILE)
        monkeypatch.delenv(profile.ENV_VAR, raising=False)
        (tmp_path / profile.LOCAL_NAME).write_text(_PROFILE + line + "\n")
        (tmp_path / "fleet.toml").write_text(PERMANENT)
        refused = invoke(None, {"worker-a-vm": IDLE})
        assert refused.exit_code == 2, refused.output
        assert refused.stdout == ""
        assert len(refused.stderr.splitlines()) == 1, refused.output
        assert refused.stderr.startswith("invalid cassini profile: "), refused.output
        assert seen == {}, "a run whose profile was refused reached a machine"

        said_by_fleet, said_by_profile = _the_complaint(fleet.output), _the_complaint(refused.stderr)
        assert named in said_by_fleet, said_by_fleet
        assert said_by_profile == said_by_fleet


# --- the banner, one case per row of the precedence ----------------------------


def _env_lines(output: str) -> list[str]:
    """The banner's `env :` lines, as printed, without their colours, the
    `[sa]` prefix every banner line carries, or the indent."""
    found = (re.match(r"(?:\[\w+\] )?(env : .*)", _plain(line)) for line in output.splitlines())
    return [line.group(1) for line in found if line is not None]


def _box_defaults_line(host: str, total_gb: float, tail: str = "") -> str:
    sized = " ".join(f"{k}={v}" for k, v in sorted(BOX_DEFAULTS.items()))
    floor = f"{host} has {total_gb:g} GB, at or above the 86 GB they are sized for"
    return f"env : {sized}, cassini's box defaults ({floor}){tail}"


SMALL_LINE = "env : BDD_XDIST_N=4 E2E_WORKERS=2 INTEGRATION_XDIST_N=4, from pool small's env in the fleet configuration"


class TestTheEnvBannerFollowsThePrecedence:
    def test_row_1_an_export_wins_over_a_pools_table_and_the_pools_line_says_so(self, cassini_run, monkeypatch):
        invoke, seen = cassini_run
        monkeypatch.setenv("E2E_WORKERS", "5")
        result = invoke(
            PERMANENT + SMALL_POOL, {**FULL_PERMANENT, "fleet-small-1": IDLE}, [_small_server("201", "small-1")]
        )
        assert _launched_on(result, seen) == "fleet-small-1"
        assert invoke.launched_with == {**SMALL_ENV, "E2E_WORKERS": "5"}
        assert _env_lines(result.output) == [
            "env : E2E_WORKERS=5, exported by the caller",
            SMALL_LINE + "; E2E_WORKERS overridden by the caller's export",
        ]

    def test_row_1_names_a_variable_the_profile_forwards_without_its_value(self, cassini_run, monkeypatch):
        """cassini-2i57.35. A profile's forward_env may list a secret, so the
        banner prints the value of cassini's own tuning names only
        (main.FORWARD_ENV) and names the profile's others. The run still
        starts with every value the caller exported."""
        invoke, seen = cassini_run
        monkeypatch.setattr(
            main.profile,
            "load",
            lambda root: profile.Profile(
                name="acme",
                compose_file="docker-compose.yml",
                service="tests",
                run_command=("true",),
                mem_gb=65.0,
                forward_env=("DEPLOY_TOKEN", "E2E_WORKERS"),
            ),
        )
        token = secrets.token_hex(16)
        monkeypatch.setenv("DEPLOY_TOKEN", token)
        monkeypatch.setenv("E2E_WORKERS", "5")

        result = invoke(
            PERMANENT + SMALL_POOL, {**FULL_PERMANENT, "fleet-small-1": IDLE}, [_small_server("201", "small-1")]
        )

        assert _launched_on(result, seen) == "fleet-small-1"
        assert token not in result.output, "the banner printed DEPLOY_TOKEN's value"
        assert invoke.launched_with == {**SMALL_ENV, "E2E_WORKERS": "5", "DEPLOY_TOKEN": token}
        assert _env_lines(result.output) == [
            "env : E2E_WORKERS=5 DEPLOY_TOKEN, exported by the caller; DEPLOY_TOKEN shown without its value: "
            "the acme profile forwards it, and it may hold a secret",
            SMALL_LINE + "; E2E_WORKERS overridden by the caller's export",
        ]

    def test_row_1_from_the_profiles_secrets_file_wins_over_a_pools_table_and_shows_no_value(
        self, cassini_run, monkeypatch
    ):
        """cassini-ud13. A name the shell leaves unset comes from the
        profile's secrets file, still row 1: it wins over the pool's table,
        and the pool's line names the file as what overrides it. No value
        the file gave is printed, cassini's own tuning names included."""
        invoke, seen = cassini_run
        monkeypatch.setattr(
            main.profile,
            "load",
            lambda root: profile.Profile(
                name="acme",
                compose_file="docker-compose.yml",
                service="tests",
                run_command=("true",),
                mem_gb=65.0,
                forward_env=("DEPLOY_TOKEN",),
            ),
        )
        token = secrets.token_hex(16)
        path = Path(os.environ["CASSINI_SECRETS_DIR"]) / "acme.env"
        path.write_text(f"DEPLOY_TOKEN={token}\nE2E_WORKERS=5\n")
        path.chmod(0o600)

        result = invoke(
            PERMANENT + SMALL_POOL, {**FULL_PERMANENT, "fleet-small-1": IDLE}, [_small_server("201", "small-1")]
        )

        assert _launched_on(result, seen) == "fleet-small-1"
        assert token not in result.output and "E2E_WORKERS=5" not in result.output, result.output
        assert invoke.launched_with == {**SMALL_ENV, "E2E_WORKERS": "5", "DEPLOY_TOKEN": token}
        assert _env_lines(result.output) == [
            f"env : DEPLOY_TOKEN E2E_WORKERS, from {path}, the acme profile's secrets file; shown without their values",
            SMALL_LINE + f"; E2E_WORKERS overridden by {path}",
        ]

    def test_row_2_a_pools_table_replaces_the_box_defaults(self, cassini_run):
        invoke, seen = cassini_run
        result = invoke(
            PERMANENT + SMALL_POOL, {**FULL_PERMANENT, "fleet-small-1": IDLE}, [_small_server("201", "small-1")]
        )
        assert _launched_on(result, seen) == "fleet-small-1"
        assert invoke.launched_with == SMALL_ENV
        assert _env_lines(result.output) == [SMALL_LINE]

    def test_row_3_a_type_entry_wins_over_the_box_defaults_and_their_line_says_which(self, salesagent_run):
        invoke, seen = salesagent_run
        (salesagent,) = [p for p in profile.shipped() if p.name == "salesagent"]
        measured = salesagent.machine_types["c7a.24xlarge"].measured
        result = invoke(
            PERMANENT + SPOT_BOTH_TYPES,
            {**ONLY_SPOT_FREE, "fleet-spot-1": _reads(184.0)},
            [_c7a_server("i-0abc0001", "spot-1")],
        )
        assert _launched_on(result, seen) == "fleet-spot-1"
        assert invoke.launched_with == {**BOX_DEFAULTS, **C7A_ENTRY}
        entry = "the salesagent profile's c7a.24xlarge entry"
        assert _env_lines(result.output) == [
            _plain(f"env : BDD_XDIST_N=32 E2E_WORKERS=12, from {entry} (measured: {measured})"),
            _box_defaults_line("spot-1", 184.0, f"; BDD_XDIST_N overridden by {entry}"),
        ]

    def test_row_4_a_machine_with_no_table_at_the_high_tier_gets_the_box_defaults(self, cassini_run):
        invoke, seen = cassini_run
        result = invoke(PERMANENT, {"worker-a-vm": IDLE, "worker-vm": busy(1)})
        assert _launched_on(result, seen) == "worker-a-vm"
        assert invoke.launched_with == BOX_DEFAULTS
        assert _env_lines(result.output) == [_box_defaults_line("worker-a-vm", 196.0)]

    def test_row_4_on_a_host_nobody_placed_names_it_and_who_chose_it(self, cassini_run, monkeypatch):
        """REMOTE_TEST_HOST skips placement: the memory read is the pinned
        host's, and the banner says the caller chose it (cassini-dche)."""
        invoke, seen = cassini_run
        monkeypatch.setenv(runtime.HOST_ENV, "worker-a-vm")
        result = invoke(PERMANENT, {})
        assert _launched_on(result, seen) == "worker-a-vm"
        assert invoke.launched_with == BOX_DEFAULTS
        assert _env_lines(result.output) == [_box_defaults_line("'worker-a-vm' (from REMOTE_TEST_HOST)", 196.0)]

    def test_below_the_floor_with_no_table_or_entry_the_banner_says_why_there_are_none(self, cassini_run):
        invoke, seen = cassini_run
        result = invoke(CONTROLLER_HOST, {"worker-vm": _reads(74.0)})
        assert _launched_on(result, seen) == "worker-vm"
        assert invoke.launched_with == {}
        assert _env_lines(result.output) == [
            "env : no box defaults (worker-vm has 74 GB, under the 86 GB they are sized for); "
            "the runner's own memory tier sizes this run"
        ]

    def test_a_run_without_bdd_is_shown_none_of_the_per_worker_variables_it_does_not_get(self, cassini_run):
        invoke, seen = cassini_run
        result = invoke(
            PERMANENT + SMALL_POOL,
            {**FULL_PERMANENT, "fleet-small-1": IDLE},
            [_small_server("201", "small-1")],
            "unit,integration",
        )
        assert _launched_on(result, seen) == "fleet-small-1"
        assert invoke.launched_with == {"INTEGRATION_XDIST_N": "4"}
        assert _env_lines(result.output) == [
            "env : INTEGRATION_XDIST_N=4, from pool small's env in the fleet configuration"
        ]


# --- a launch docker refuses ----------------------------------------------------

# A repo of its own that forwards a name cassini does not own, beside one it
# does (E2E_WORKERS is one of main.FORWARD_ENV's tuning names).
_FORWARDING_PROFILE = test_per_repo_facts.AGENT_STARK_PROFILE_WITH_RUN_COMMAND.replace(
    'needs_db = ["all"]',
    'needs_db = ["all"]\nforward_env = ["DEPLOY_TOKEN"]',
)

_REFUSAL = "docker: Error response from daemon: Conflict. The container name is already in use."


def _docker_refuses_the_supervisor(monkeypatch, tmp_path) -> None:
    """The daemon refuses the supervisor's `docker run -d` (exit 125, as docker
    does), after `box`'s recorder has seen the argv; every other docker call
    goes to the recorder as before."""
    recorder = shutil.which("docker")
    assert recorder is not None, "the box fixture puts its docker on PATH"
    refusing = tmp_path / "refusing-bin"
    refusing.mkdir()
    fake = refusing / "docker"
    fake.write_text(
        "#!/bin/sh\n"
        'if [ "$1 $2" = "run -d" ]; then\n'
        f'  "{recorder}" "$@" >/dev/null\n'
        f"  echo '{_REFUSAL}' >&2\n"
        "  exit 125\n"
        "fi\n"
        f'exec "{recorder}" "$@"\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{refusing}:{os.environ['PATH']}")


def _the_error(result) -> str:
    """What the command's error says when it leaves the command: the traceback
    Python's and typer's handlers print, and the words of every exception it
    was raised from or during, shown or suppressed, since a handler that
    ignores the suppression would print those too."""
    raised = result.exception
    if raised is None:
        return ""
    said = ["".join(traceback.format_exception(raised))]
    seen: list[BaseException] = []
    while raised is not None and raised not in seen:
        seen.append(raised)
        said.append(f"{raised!s} {raised!r}")
        raised = raised.__cause__ or raised.__context__
    return "\n".join(said)


# The two commands that launch a supervisor with the caller's variables.
LAUNCHES = [
    pytest.param(["run", "--detach", "all"], id="cassini-run"),
    pytest.param(["start-run", "--base", "{runs}", "--suite", "all", "--", "true"], id="cassini-start-run"),
]


class TestALaunchDockerRefusesNamesTheForwardedVariablesWithoutTheirValues:
    @pytest.mark.parametrize("argv", LAUNCHES)
    def test_the_error_names_each_forwarded_variable_and_no_value_the_caller_exported(
        self, box, tmp_path, monkeypatch, argv
    ):
        """cassini-2i57.44. The supervisor's `docker run -d` carries each
        variable the run forwards as `-e NAME=value`, and a refused create
        raised an error holding that whole command line. The error names the
        variables without their values; docker is still asked with every one."""
        repo = test_per_repo_facts.make_repo(
            tmp_path, "acme", files=(".devcontainer/docker-compose.yml",), profile=_FORWARDING_PROFILE
        )
        token = secrets.token_hex(16)
        monkeypatch.setenv("DEPLOY_TOKEN", token)
        monkeypatch.setenv("E2E_WORKERS", "5")
        _docker_refuses_the_supervisor(monkeypatch, tmp_path)
        box.reset()
        monkeypatch.chdir(repo)

        result = CliRunner().invoke(main.app, [a.format(runs=tmp_path / "runs") for a in argv])

        run = test_per_repo_facts.one(box.calls(), "run", "-d")
        assert run is not None, f"no supervisor launch reached docker (exit={result.exit_code})\n{result.output}"
        given = box.env_of("run", "-d")
        assert given.get("DEPLOY_TOKEN") == token and given.get("E2E_WORKERS") == "5", (
            f"the launch no longer forwards the caller's values: {run}"
        )
        assert not any(token in word for word in run), "a forwarded value is on the supervisor's argv"
        assert result.exit_code != 0, result.output
        error = _the_error(result)
        assert token not in result.output + error, "the refused launch printed DEPLOY_TOKEN's value"
        # Stricter than the banner, which shows cassini's own tuning values:
        # the error hides every value the launch forwards.
        assert "E2E_WORKERS=5" not in error, "the refused launch's error printed E2E_WORKERS's value"
        refused = result.exception
        assert isinstance(refused, subprocess.CalledProcessError), f"not docker's error: {refused!r}"
        assert refused.returncode == 125 and _REFUSAL in refused.stderr, "docker's own reply was dropped"
        assert "DEPLOY_TOKEN" in str(refused) and "E2E_WORKERS" in str(refused), str(refused)
