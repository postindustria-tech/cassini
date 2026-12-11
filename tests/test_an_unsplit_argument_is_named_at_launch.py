"""cassini-h5tj: `cassini test` says so at launch when ONE argument holds
several test paths, which is how an unsplit shell variable arrives.

cassini-unok's root cause: the caller's zsh does not word-split an unquoted
`$FILES`, so `cassini test unit $FILES` handed cassini one argument holding 17
space-joined paths, and pytest exited 4 with "file or directory not found".
cassini passes argv as a list, which is correct, so the slice still runs with
the argument exactly as given. What was missing is anyone saying, at the
moment it happens, that the argument looks like a list rather than a path.

"Names an existing test path" is read from the tree being launched, not
guessed from shape, so an argument that merely contains a space (a `-k`
expression, a path with a space in it, a parametrised node id) is left alone.

Logic tests through the CLI: the launch is stood in for with a recorder that
keeps the command it was handed and then refuses, so no daemon is reached.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import lifecycle, main, profile

WARNING_MARK = "test paths separated by spaces"


def _tree(tmp_path: Path, *files: str) -> None:
    for rel in files:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("def test_ok():\n    pass\n")


@pytest.fixture
def launch(monkeypatch, tmp_path):
    """Run `cassini test <argv>` in `tmp_path`; answer (output, command launched)."""
    root = str(tmp_path)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(main.repo, "repo_root", lambda: root)
    monkeypatch.setattr(
        main.profile,
        "load",
        lambda _root: profile.Profile(compose_file="docker-compose.yml", service="tests", suites={"unit": "unit"}),
    )
    monkeypatch.setattr(main, "on_workload_host", lambda: True)
    # The in-flight check polls the daemon; this file is about the arguments.
    monkeypatch.setattr(main, "warn_if_a_full_run_is_in_flight", lambda observer, wid: None)
    launched: list[list[str]] = []

    def recorder(*_caps, **kw):
        launched.append(list(kw["command"]))
        raise lifecycle.DaemonRefused("stand-in: the launch stops here")

    monkeypatch.setattr(main.launch_mod, "launch", recorder)

    def _run(*argv: str) -> tuple[str, list[str]]:
        result = CliRunner().invoke(main.app, ["test", *argv])
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        assert len(launched) == 1, result.output
        return result.output, launched.pop()

    return _run


def _warnings(out: str) -> list[str]:
    return [ln for ln in out.splitlines() if WARNING_MARK in ln]


class TestOneArgumentHoldingSeveralTestPathsIsNamed:
    def test_the_unsplit_shape_warns_once_and_runs_as_given(self, launch, tmp_path):
        files = ["tests/unit/test_a.py", "tests/unit/test_b.py", "tests/unit/test_c.py"]
        _tree(tmp_path, *files)
        joined = " ".join(files)

        out, command = launch("unit", joined)

        lines = _warnings(out)
        assert len(lines) == 1, out
        assert "3 test paths" in lines[0], lines[0]
        assert "${=" in lines[0], lines[0]
        # Unchanged: the one argument reaches pytest as one argument.
        assert joined in command, command
        assert not any(f in command for f in files), command

    def test_a_path_first_slice_is_named_too(self, launch, tmp_path):
        """`cassini test $FILES` -- the suite is inferred from the first token,
        which is then the whole unsplit list."""
        files = ["tests/unit/test_a.py", "tests/unit/test_b.py"]
        _tree(tmp_path, *files)
        joined = " ".join(files)

        out, command = launch(joined)

        assert len(_warnings(out)) == 1, out
        assert joined in command, command

    def test_node_ids_count_as_test_paths(self, launch, tmp_path):
        _tree(tmp_path, "tests/unit/test_a.py", "tests/unit/test_b.py")

        out, _ = launch("unit", "tests/unit/test_a.py::test_ok tests/unit/test_b.py::test_ok")

        assert len(_warnings(out)) == 1, out


class TestAnArgumentThatMerelyHoldsASpaceIsLeftAlone:
    def test_paths_passed_as_separate_arguments(self, launch, tmp_path):
        files = ["tests/unit/test_a.py", "tests/unit/test_b.py"]
        _tree(tmp_path, *files)

        out, command = launch("unit", *files)

        assert _warnings(out) == [], out
        assert all(f in command for f in files), command

    def test_a_k_expression(self, launch, tmp_path):
        _tree(tmp_path, "tests/unit/test_a.py")

        out, command = launch("unit", "-k", "test_brand and not slow")

        assert _warnings(out) == [], out
        assert "test_brand and not slow" in command, command

    def test_a_k_expression_whose_words_are_paths_in_the_tree(self, launch, tmp_path):
        """Its words may be paths in the tree, but an expression joins them with
        an operator, and the operator is not a path."""
        _tree(tmp_path, "tests/test_a.py", "cassini/test_b.py")

        out, _ = launch("unit", "-k", "tests or cassini")

        assert _warnings(out) == [], out

    def test_a_path_that_contains_a_space(self, launch, tmp_path):
        _tree(tmp_path, "tests/my dir/test_a.py", "tests/my", "dir/test_a.py")

        out, command = launch("unit", "tests/my dir/test_a.py")

        assert _warnings(out) == [], out
        assert "tests/my dir/test_a.py" in command, command

    def test_a_parametrised_node_id_with_a_space(self, launch, tmp_path):
        _tree(tmp_path, "tests/unit/test_a.py")

        out, _ = launch("unit", "tests/unit/test_a.py::test_ok[a b]")

        assert _warnings(out) == [], out

    def test_a_profile_template_that_joins_its_arguments_into_a_shell_line(self, launch, tmp_path, monkeypatch):
        """A `command` template substitutes {args} as text into its own shell
        line, so the argument never reaches pytest as ONE argument and the
        warning would describe something that does not happen."""
        files = ["tests/unit/test_a.py", "tests/unit/test_b.py"]
        _tree(tmp_path, *files)
        monkeypatch.setattr(
            main.profile,
            "load",
            lambda _root: profile.Profile(
                compose_file="docker-compose.yml",
                service="tests",
                suites={"unit": "unit"},
                command=("bash", "-lc", "cd {workdir} && pytest {args}"),
            ),
        )

        out, _ = launch("unit", " ".join(files))

        assert _warnings(out) == [], out

    def test_space_joined_words_that_do_not_exist_in_the_tree(self, launch, tmp_path):
        """Shape alone is not enough: the parts must name files that are here."""
        _tree(tmp_path, "tests/unit/test_a.py")

        out, _ = launch("unit", "tests/unit/test_a.py tests/unit/test_gone.py")

        assert _warnings(out) == [], out
