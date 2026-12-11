"""Structural guard from cassini-v1l: `run_environment()` must keep setting
`PYTHONUNBUFFERED=1` for the full (non-slice) run path, rather than reverting
to inheriting whatever buffering the child process defaults to.

## The bug this pins

`supervisor.run()`'s full-run branch (cassini/supervisor.py) invokes the run's
command via `subprocess.run(command, cwd=workdir, env=env)`, where `env` is
built from `run_environment(wid=wid)`. That command ultimately runs
`tox -p -o > >(tee tox.log) 2>&1` (a project's own `run_all_tests_host.sh`) --
a bash process-substitution PIPE, not a TTY. CPython block-buffers stdout by
default when it is not a TTY, so without `PYTHONUNBUFFERED=1` in the child's
environment, tox's relayed output arrives in one late burst instead of as it
happens.

Live-observed effect: `RunState.quiet_for` (cassini/model.py) climbed
monotonically for 18 straight minutes across a genuinely busy 4-suite run,
because cassini's `docker logs --tail 40` never saw a new recognized line
until the buffer flushed -- a fully healthy run read as "possibly stuck".

## Why AST rather than a text scan

A grep for the string "PYTHONUNBUFFERED" would pass even if it were set to an
empty string, commented out, or set on the wrong dict (e.g. only on
`prepare_run_dir`'s unrelated `chmod`/`git` subprocess calls). This checks the
specific shape: `run_environment()`'s own returned dict literal has a
`"PYTHONUNBUFFERED": "1"` key/value pair.
"""

from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
SUPERVISOR_PY = ROOT / "cassini" / "supervisor.py"


def run_environment_sets_pythonunbuffered(source: str) -> bool:
    """True iff `run_environment()`'s returned dict literal has a string key
    "PYTHONUNBUFFERED" mapped to the string value "1". False if the function
    is missing, returns something other than a dict literal, or the key is
    absent, differently-cased, or holds a different/falsy value."""
    tree = ast.parse(source)
    func = next(
        (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "run_environment"),
        None,
    )
    if func is None:
        return False
    ret = next((n for n in ast.walk(func) if isinstance(n, ast.Return)), None)
    if ret is None or not isinstance(ret.value, ast.Dict):
        return False
    for key, value in zip(ret.value.keys, ret.value.values, strict=True):
        if (
            isinstance(key, ast.Constant)
            and key.value == "PYTHONUNBUFFERED"
            and isinstance(value, ast.Constant)
            and value.value == "1"
        ):
            return True
    return False


class TestTheGuardCatchesTheOriginalBug:
    def test_the_unbuffered_shape_is_detected(self) -> None:
        source = """
def run_environment(*, wid):
    return {
        "COMPOSE_PROJECT_NAME": wid,
        "REMOTE_TEST_ACTIVE": "1",
        "PYTHONUNBUFFERED": "1",
    }
"""
        assert run_environment_sets_pythonunbuffered(source) is True

    def test_a_missing_key_is_caught(self) -> None:
        """The pre-cassini-v1l shape: no PYTHONUNBUFFERED at all."""
        source = """
def run_environment(*, wid):
    return {
        "COMPOSE_PROJECT_NAME": wid,
        "REMOTE_TEST_ACTIVE": "1",
    }
"""
        assert run_environment_sets_pythonunbuffered(source) is False

    def test_a_falsy_value_is_caught(self) -> None:
        """The key is present but disabled -- would slip a plain string-membership grep."""
        source = """
def run_environment(*, wid):
    return {
        "PYTHONUNBUFFERED": "0",
    }
"""
        assert run_environment_sets_pythonunbuffered(source) is False

    def test_a_differently_cased_key_is_caught(self) -> None:
        """A regex-slip case: lowercase or otherwise-cased key would pass a naive
        case-insensitive text search but must not satisfy this guard."""
        source = """
def run_environment(*, wid):
    return {
        "pythonunbuffered": "1",
    }
"""
        assert run_environment_sets_pythonunbuffered(source) is False

    def test_a_different_function_with_the_shape_does_not_satisfy_this_one(self) -> None:
        """Scoped to run_environment specifically."""
        source = """
def some_other_function():
    return {"PYTHONUNBUFFERED": "1"}

def run_environment(*, wid):
    return {"COMPOSE_PROJECT_NAME": wid}
"""
        assert run_environment_sets_pythonunbuffered(source) is False


def test_run_environment_still_sets_pythonunbuffered() -> None:
    """The ratchet for cassini-v1l, over the real source."""
    source = SUPERVISOR_PY.read_text()
    assert "def run_environment(" in source, (
        "run_environment not found in cassini/supervisor.py -- fix this guard, not the check"
    )
    assert run_environment_sets_pythonunbuffered(source), (
        "run_environment() no longer sets PYTHONUNBUFFERED=1 -- this is the cassini-v1l regression: a full run's "
        "tox -p -o output is piped through a non-tty (run_all_tests_host.sh's `> >(tee ...)`), so its stdout "
        "block-buffers again and cassini's log-tail-derived facts (.suite, quiet_for) go stale for the whole run"
    )
