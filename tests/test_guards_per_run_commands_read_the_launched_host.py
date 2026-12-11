"""Every command that takes a run id starts from the one preamble (cassini-2i57.6).

With a fleet configured, `cassini run` places a full run on some machine and
the launch record remembers which (cassini-9rx5.12). A command about that run
that reads the single-host default describes a machine that never saw it and
reports, quite plausibly, that the run does not exist (cassini-dche's
pattern).

Six commands used to route themselves: each resolved its worktree id, then
called `_route_to_launched_host()`, and a guard with an allowlist and a list
of commands allowed to route without the run id kept them in step. A prefix
was routed uncompleted, so it read the default host (LR-09 (5)), and a seventh
command had only to forget the call. Now `main._per_run(id_)` is the one way
in: it resolves the worktree id, resolves the host once
(`main.resolve_run_host()`: REMOTE_TEST_HOST, then the launch record of the
run named, its prefix completed, then the newest full run, then the default),
refuses a prefix two recorded runs share, applies the host, and only then
builds the command's one observer. So the rule is short:

  * a Typer command in main.py that takes a run id (an `id_` parameter, or a
    call to `resolve_wid()` / `requested_run_id()`, the two parsers of one)
    calls `_per_run()`;
  * and resolves no worktree id, run id, host or reader of its own: no
    `resolve_wid`, `requested_run_id`, `worktree_id`, `resolve_run_host`,
    `_pin_host`, `resolve_target`, `_completed_run_id` or `daemon.observer()`
    in its body. It reads them off the preamble (`PerRun.wid`, `.observer`,
    `.target()`, `.completed_run_id()`), which only exists once the host is
    applied.

tests/test_fleet_routing.py proves the routing through the CLI, command by
command; the last test here holds its list of commands to the set that calls
the preamble, so a new per-run command is driven there too.
"""

from __future__ import annotations

import ast
import textwrap

from cassini import main
from tests.package_scan import PKG
from tests.test_fleet_routing import PER_RUN

MAIN_PY = PKG / "main.py"

PREAMBLE = "_per_run"
PARSES_A_RUN_ID = frozenset({"resolve_wid", "requested_run_id"})
# What the preamble resolves. A command calling one of these has reached past it.
OWN_RESOLUTION = frozenset(
    {
        "resolve_wid",
        "requested_run_id",
        "worktree_id",
        "resolve_run_host",
        "_pin_host",
        "resolve_target",
        "_completed_run_id",
        "daemon.observer",
    }
)


def _is_command(fn: ast.FunctionDef) -> bool:
    for decorator in fn.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        if isinstance(target, ast.Attribute) and target.attr == "command":
            return True
    return False


def _called(fn: ast.AST) -> set[str]:
    """Every name the body calls: `f()` as "f", `mod.f()` as "mod.f"."""
    out: set[str] = set()
    for node in ast.walk(fn):
        if not isinstance(node, ast.Call):
            continue
        if isinstance(node.func, ast.Name):
            out.add(node.func.id)
        elif isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            out.add(f"{node.func.value.id}.{node.func.attr}")
    return out


def _takes_a_run_id(fn: ast.FunctionDef) -> bool:
    params = {a.arg for a in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]}
    return "id_" in params or bool(_called(fn) & PARSES_A_RUN_ID)


def _findings(source: str) -> dict[str, str]:
    """command -> what it does wrong, for every command that takes a run id."""
    out: dict[str, str] = {}
    for fn in ast.walk(ast.parse(source)):
        if not (isinstance(fn, ast.FunctionDef) and _is_command(fn) and _takes_a_run_id(fn)):
            continue
        called = _called(fn)
        if PREAMBLE not in called:
            out[fn.name] = f"takes a run id and never calls {PREAMBLE}()"
        elif own := sorted(called & OWN_RESOLUTION):
            out[fn.name] = f"resolves {', '.join(own)} itself instead of reading it off {PREAMBLE}()"
    return out


def _preamble_callers(source: str) -> set[str]:
    return {
        fn.name
        for fn in ast.walk(ast.parse(source))
        if isinstance(fn, ast.FunctionDef) and _is_command(fn) and PREAMBLE in _called(fn)
    }


def test_every_command_that_takes_a_run_id_calls_the_one_preamble():
    findings = _findings(MAIN_PY.read_text())
    assert not findings, (
        f"cassini/main.py: {findings}. A command about one run starts with `run = {PREAMBLE}(id_)` and "
        "reads the worktree id, the observer and the run off it, so nothing reads a host before the "
        "run's host is resolved and applied (cassini-2i57.6)."
    )


def test_the_commands_that_call_it_are_the_ones_the_routing_tests_drive():
    """By the names an agent types: `fetch` is `status` registered twice."""
    callers = _preamble_callers(MAIN_PY.read_text())
    assert callers, "no command calls the preamble; the rule above would hold vacuously"
    typed = {
        command.name or command.callback.__name__.replace("_", "-")
        for command in main.app.registered_commands
        if command.callback is not None and command.callback.__name__ in callers
    }
    assert typed == {argv[0] for argv in PER_RUN}


def _found(source: str) -> dict[str, str]:
    return _findings(textwrap.dedent(source))


def test_the_detector_flags_a_command_that_never_calls_the_preamble():
    assert _found("""
        @app.command()
        def peek(id_=None):
            wid = resolve_wid(id_) or worktree_id(repo.repo_root())
            return state.list_runs(daemon.observer())

        @app.command()
        def poke(run=None):
            return requested_run_id(run)
    """) == {
        "peek": "takes a run id and never calls _per_run()",
        "poke": "takes a run id and never calls _per_run()",
    }


def test_the_detector_flags_a_command_that_calls_it_and_reaches_past_it():
    """The stopgap's own shape: the right call, beside a wid and an observer
    of the command's own."""
    assert _found("""
        @app.command()
        def logs(id_=None):
            run = _per_run(id_)
            wid = resolve_wid(id_)
            observer = daemon.observer()
    """) == {"logs": "resolves daemon.observer, resolve_wid itself instead of reading it off _per_run()"}


def test_the_detector_passes_a_preamble_command_a_helper_and_a_host_wide_one():
    assert (
        _found("""
        @app.command()
        def kill(id_=None):
            run = _per_run(id_)
            return kill_mod.kill_run(run.observer, daemon.mutator(), run.wid, run_id=run.completed_run_id())

        def helper(id_):
            return resolve_wid(id_) or worktree_id(repo.repo_root())

        @app.command("top")
        def top():
            return runtime.host()
    """)
        == {}
    )
