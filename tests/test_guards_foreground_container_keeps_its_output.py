"""STRUCTURAL GUARD for cassini-unok's disease: a FOREGROUND work container
(`docker run` with no `-d`, its output only streamed) whose output is never
read back before cassini removes it.

`run_slice_supervised()` streamed the slice's pytest output to the
supervisor's own stdout, then removed the container. When pytest refused the
slice (exit 4, `file or directory not found`), its reason lived only in a
supervisor log that the worktree's next launch deletes, so nothing anywhere
could say why the slice graded nothing. The fix reads the exited container's
output through `slices._slice_output()` before the removal. This guard
makes the next foreground work container do the same.

The disease is one call shape, so an AST match is the right instrument (the
same reasoning as tests/test_guards_bounded_docker_wait.py): a function that
builds a `docker run` argv without `-d` and runs it with `stream=True` is a
foreground work container, and that function must call `_slice_output`. The
behaviour itself is proven by tests/test_a_slice_pytest_refused_says_why.py,
against real pytest and the real daemon. This only stops a second launcher
from quietly skipping it.

## Following the call into the capability (cassini-ry7g.1)

The `docker run` argv now lives in cassini/daemon.py, behind
`Mutator.run_slice()`, so the function that BUILDS the foreground argv is no
longer the one that decides what happens to its container. The guard follows
it in two steps: a launcher is any function, in daemon.py or anywhere else,
that builds the foreground argv and streams it through the raw entry point
(daemon.py's private `_cli`); then every function outside
daemon.py that runs one -- by building the argv itself, or by calling a
daemon.py launcher by name -- must read the output back. daemon.py's own
launchers are exempt from reading: the capability starts the container and
cannot know whether its caller still needs the output.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

READER = "_slice_output"

CAPABILITY = PKG / "daemon.py"

# daemon.py's private argv entry point, the only one left (cassini-ry7g.5).
RAW_ENTRY_POINTS = frozenset({"_cli"})


def _is_foreground_run_argv(node: ast.AST) -> bool:
    """A list literal that starts `"run"` and holds no `"-d"`."""
    if not isinstance(node, ast.List) or not node.elts:
        return False
    first = node.elts[0]
    if not (isinstance(first, ast.Constant) and first.value == "run"):
        return False
    return not any(isinstance(e, ast.Constant) and e.value in ("-d", "--detach") for e in node.elts)


def _streams(call: ast.Call) -> bool:
    return any(k.arg == "stream" and isinstance(k.value, ast.Constant) and k.value.value is True for k in call.keywords)


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def offenders(source: str, launchers: frozenset[str] = frozenset()) -> list[str]:
    """Names of functions in `source` that run a foreground work container
    and never read its output back.

    A function runs one either by building the argv and streaming it itself,
    or by calling one of `launchers` -- the capability methods that do (see
    `foreground_launchers()`).
    """
    found: list[str] = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        nodes = list(ast.walk(fn))
        builds_foreground_run = any(_is_foreground_run_argv(n) for n in nodes)
        calls = [n for n in nodes if isinstance(n, ast.Call)]
        runs_it_streamed = any(_called_name(c) in RAW_ENTRY_POINTS and _streams(c) for c in calls)
        calls_a_launcher = any(_called_name(c) in launchers for c in calls)
        reads_output = any(_called_name(c) == READER for c in calls)
        if ((builds_foreground_run and runs_it_streamed) or calls_a_launcher) and not reads_output:
            found.append(fn.name)
    return found


def launching_functions(source: str, launchers: frozenset[str]) -> list[str]:
    """Every function in `source` that calls one of `launchers` by name."""
    names: list[str] = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if any(isinstance(n, ast.Call) and _called_name(n) in launchers for n in ast.walk(fn)):
            names.append(fn.name)
    return names


def foreground_launchers(source: str) -> list[str]:
    """Every function in `source` that runs a foreground work container at all."""
    names: list[str] = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        nodes = list(ast.walk(fn))
        if any(_is_foreground_run_argv(n) for n in nodes) and any(
            isinstance(n, ast.Call) and _called_name(n) in RAW_ENTRY_POINTS and _streams(n) for n in nodes
        ):
            names.append(fn.name)
    return names


def _capability_launchers() -> frozenset[str]:
    return frozenset(foreground_launchers(CAPABILITY.read_text()))


def package_offenders(launchers: frozenset[str], root: Path = PKG) -> dict[str, list[str]]:
    """Every module but the capability itself, subpackages included."""
    hits = {rel(p, root): offenders(p.read_text(), launchers) for p in modules(root) if rel(p, root) != CAPABILITY.name}
    return {k: v for k, v in hits.items() if v}


def test_no_foreground_work_container_drops_its_output():
    hits = package_offenders(_capability_launchers())
    assert hits == {}, (
        f"{hits}: runs a foreground `docker run` and removes nothing it read back. Call "
        f"{READER}() on the exited container before removing it, or the reason it stopped "
        f"dies with it (cassini-unok)."
    )


def test_the_guard_sees_the_one_real_launcher():
    """Non-vacuity on the real tree: the guard must actually be looking at
    run_slice_supervised(), through the capability method that now builds its
    argv, or a passing run above proves nothing."""
    launchers = _capability_launchers()
    assert "run_slice" in launchers, f"daemon.py's foreground launchers are {sorted(launchers)}"
    assert "run_slice_supervised" in launching_functions((PKG / "slices.py").read_text(), launchers)


_OFFENDER = textwrap.dedent(
    """
    def launch(container):
        args = ["run", "--name", container, "img", "pytest"]
        rc = _cli(args, stream=True, check=False).returncode
        _cli(["rm", "-f", container], check=False)
        return rc
    """
)


def test_meta_a_launcher_that_never_reads_its_output_is_caught():
    assert offenders(_OFFENDER) == ["launch"]


def test_meta_a_launcher_in_the_fleet_is_caught(tmp_path):
    """The scan reads subpackages (cassini-2i57.2). Only the package's own
    daemon.py is exempt, not a fleet module that shares its name."""
    root = plant(tmp_path, {"daemon.py": _OFFENDER, "fleet/bake.py": _OFFENDER, "fleet/daemon.py": _OFFENDER})

    assert package_offenders(frozenset(), root) == {"fleet/bake.py": ["launch"], "fleet/daemon.py": ["launch"]}


def test_meta_a_launcher_that_reads_its_output_passes():
    keeps = _OFFENDER.replace(
        '    _cli(["rm", "-f", container], check=False)\n',
        '    out, err = _slice_output(container)\n    _cli(["rm", "-f", container], check=False)\n',
    )
    assert "_slice_output" in keeps
    assert offenders(keeps) == []


_CAPABILITY_CALLER = textwrap.dedent(
    """
    def launch(container):
        rc = _MUTATOR.run_slice(spec)
        _MUTATOR.remove_containers([container], because="done")
        return rc
    """
)


def test_meta_a_caller_of_a_capability_launcher_that_never_reads_is_caught():
    assert offenders(_CAPABILITY_CALLER, frozenset({"run_slice"})) == ["launch"]


def test_meta_a_caller_of_a_capability_launcher_that_reads_passes():
    keeps = _CAPABILITY_CALLER.replace(
        "    _MUTATOR.remove_containers(", "    out, err = _slice_output(container)\n    _MUTATOR.remove_containers("
    )
    assert "_slice_output" in keeps
    assert offenders(keeps, frozenset({"run_slice"})) == []


def test_meta_the_capabilitys_own_entry_point_makes_a_launcher():
    assert "_cli(args, stream=True" in _OFFENDER
    assert foreground_launchers(_OFFENDER) == ["launch"]


def test_meta_a_detached_run_is_not_a_foreground_launcher():
    """`docker run -d` returns at once and its container outlives the call,
    so there is no exited output to read yet. The supervisor and the sidecar
    are launched this way and are not this guard's business."""
    detached = _OFFENDER.replace('["run", "--name"', '["run", "-d", "--name"')
    assert offenders(detached) == [] and foreground_launchers(detached) == []
