"""cassini-u1yn: a targeted run says what it does not grade, at launch.

## What was reported

    REMOTE_TEST_HOST=worker-a-vm cassini run ci <7 salesagent BDD modules>

collected 405 nodeids, 135 each on a2a/mcp/rest and ZERO on e2e_rest, and
went green. The caller was reproducing a CI "BDD In-Network (e2e_rest)"
failure, so the green graded nothing they were asking about.

cassini did not drop anything. `run_argv()` appends the caller's args to
`./run_all_tests.sh` verbatim, and that runner's own contract routes
`ci <pytest-target> [args...]` to its host runner, which has no in-network
stack. The form that grades e2e_rest is the whole leg, `cassini run bdd_e2e`.
What cassini owed the caller was the sentence: nothing at launch, and nothing
in `cassini run --help`, said a targeted run is in-process only.

## What this file pins

1. A profile that declares `targeted_run_note` gets that note printed at
   launch whenever the run takes the runner's targeted form, `ci <target>`.
2. Every other form (bare, bare `ci`, an explicit suite list such as
   `bdd_e2e`, `quick`) prints nothing: the note describes the targeted form
   only, and printing it beside a full run would be a false alarm.
3. A profile that declares nothing prints nothing. What a targeted run
   skips is the REPO'S fact, so cassini never invents one.
4. `cassini run --help` says a targeted run may be narrower than CI and names
   `cassini run bdd_e2e` as the form that grades e2e_rest.

The profile is read off disk from a real `.cassini.toml` rather than stubbed,
so the field is proven to survive `profile.load()` as well as to print. Only
the seams that would reach a box are replaced.
"""

from __future__ import annotations

import re

import pytest
from typer.testing import CliRunner

from cassini import lifecycle, main, profile, runtime

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

NOTE = "in-process transports only (a2a/mcp/rest); e2e_rest is graded only by `cassini run bdd_e2e`"

_BASE_PROFILE = """\
[tool.cassini]
name = "probe"
id_prefix = "pr-"
compose_file = "docker-compose.yml"
service = "tests"
run_command = ["./run_all_tests.sh"]

[tool.cassini.suites]
unit = ""
bdd = ""
"""


def _plain(text: str) -> str:
    """ANSI stripped and wrapping collapsed, so an assertion is about the
    MESSAGE and not this test's terminal width (same helper, same reason, as
    tests/test_run_attach_fail_if_running.py's)."""
    return " ".join(_ANSI.sub("", text).replace("│", " ").split())


@pytest.fixture
def tree(monkeypatch, tmp_path):
    """A repo root with every box-reaching seam replaced, so `cassini run`
    reaches its launch banner and a stubbed launch, and stops there."""
    root = tmp_path / "tree"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.delenv(profile.ENV_VAR, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
    monkeypatch.setattr(runtime, "on_workload_host", lambda: False)
    monkeypatch.setattr(main, "on_workload_host", lambda: False)
    monkeypatch.setattr(main, "latest_run_or_unknown", lambda observer, wid: (None, True))
    monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
    monkeypatch.setattr(main.sync_mod, "sync_tree", lambda *a, **k: None)
    monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
    monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
    launched: list[list[str]] = []

    def fake_launch(*_caps, **kw):
        launched.append(list(kw["command"]))
        return lifecycle.Launched(name="sup-u1yn", run_id="run-U1YN")

    # `cassini run` reads the unplaced host's memory before it launches
    # (cassini-9rx5.19); a 196 GB box, where its defaults are the box defaults.
    monkeypatch.setattr(
        lifecycle.top,
        "host_stats",
        lambda: lifecycle.top.HostStats(
            cores=40, load1=1.0, load5=1.0, mem_total_gb=196.0, mem_used_gb=49.0, psi_cpu=None
        ),
    )
    monkeypatch.setattr(main.launch_mod, "launch", fake_launch)
    return root, launched


def _declare(root, *, note: str | None) -> None:
    body = _BASE_PROFILE
    if note is not None:
        # Top-level key, so it must precede the first [table] header.
        body = body.replace(
            'run_command = ["./run_all_tests.sh"]\n',
            f'run_command = ["./run_all_tests.sh"]\ntargeted_run_note = "{note}"\n',
        )
    (root / profile.LOCAL_NAME).write_text(body)


def _run(*args: str) -> str:
    result = CliRunner().invoke(main.app, ["run", *args])
    assert result.exit_code == 0, result.output
    return _plain(result.output)


class TestATargetedRunSaysWhatItDoesNotGrade:
    @pytest.mark.parametrize(
        "args",
        [
            ("ci", "tests/bdd/test_uc_005.py"),
            ("ci", "tests/bdd/test_uc_005.py", "-k", "creative"),
            # The runner delegates ANY `ci <x>`, a declared suite name included:
            # its `ci)` branch tests only that a second argument is present.
            ("ci", "bdd"),
        ],
    )
    def test_the_declared_note_is_printed_at_launch(self, tree, args):
        root, launched = tree
        _declare(root, note=NOTE)
        out = _run(*args)
        assert NOTE in out, f"a targeted launch must say what it does not grade; got:\n{out}"
        assert launched, "the run must still launch: the note informs, it does not refuse"
        assert launched[0][-len(args) :] == list(args), "the caller's args still reach the runner verbatim"

    def test_the_note_is_framed_as_being_about_the_targeted_form(self, tree):
        root, _ = tree
        _declare(root, note=NOTE)
        out = _run("ci", "tests/bdd/test_uc_005.py")
        assert f"targeted run: {NOTE}" in out


class TestEveryOtherFormSaysNothing:
    @pytest.mark.parametrize("args", [(), ("ci",), ("bdd_e2e",), ("unit,bdd",), ("quick",)])
    def test_no_note_beside_a_form_that_is_not_targeted(self, tree, args):
        root, launched = tree
        _declare(root, note=NOTE)
        out = _run(*args)
        assert launched, "the launch path must have been reached, or this assertion proves nothing"
        assert NOTE not in out
        assert "targeted run:" not in out


class TestARepoThatDeclaresNothingGetsNothing:
    def test_no_note_is_invented(self, tree):
        root, launched = tree
        _declare(root, note=None)
        out = _run("ci", "tests/bdd/test_uc_005.py")
        assert launched
        assert "targeted run:" not in out
        assert "e2e_rest" not in out

    def test_the_field_defaults_to_empty(self, tree):
        root, _ = tree
        _declare(root, note=None)
        assert profile.load(str(root)).targeted_run_note == ""

    def test_a_declared_note_survives_load(self, tree):
        root, _ = tree
        _declare(root, note=NOTE)
        assert profile.load(str(root)).targeted_run_note == NOTE


class TestTheHelpSaysSo:
    def test_run_help_says_a_targeted_run_may_not_grade_e2e_rest(self):
        out = _plain(CliRunner().invoke(main.app, ["run", "--help"]).output)
        assert "e2e_rest" in out
        assert "cassini run bdd_e2e" in out
        assert "in-process" in out
