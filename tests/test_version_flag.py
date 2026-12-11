"""cassini --version -- cassini-8pqf.

Previously `cassini --version` had no version flag at all: Typer's default
"no such option" handling printed the top-level usage/help to stderr and
exited non-zero, so nothing -- human or agent -- could ask a `cassini`
invocation which version it was running.
"""

import importlib.metadata

from typer.testing import CliRunner

from cassini import main


def test_version_prints_the_installed_package_version_and_exits_zero():
    result = CliRunner().invoke(main.app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout.strip() == f"cassini {importlib.metadata.version('cassini')}"


def test_version_does_not_hardcode_a_string_that_can_drift(monkeypatch):
    """Pin the read to importlib.metadata, not a copy-pasted literal.

    A hardcoded "0.1.0" would pass the test above too until pyproject.toml's
    own version next moves -- this asserts the flag actually reads the
    installed package's metadata rather than restating it.
    """

    def fake_version(name: str) -> str:
        assert name == "cassini"
        return "9.9.9-test"

    monkeypatch.setattr(importlib.metadata, "version", fake_version)

    result = CliRunner().invoke(main.app, ["--version"])

    assert result.exit_code == 0
    assert result.stdout.strip() == "cassini 9.9.9-test"


def test_version_is_eager_and_does_not_require_a_subcommand():
    """--version alone (no_args_is_help otherwise fires on a bare invocation)."""
    result = CliRunner().invoke(main.app, ["--version"])

    assert "Usage:" not in result.stdout


def test_no_flag_still_falls_through_to_the_existing_help_behaviour():
    result = CliRunner().invoke(main.app, [])

    assert "Usage:" in result.stdout
