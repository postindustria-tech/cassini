"""A refused create reports the variables a launch forwards without their values (cassini-2i57.44).

`daemon.Mutator.run_supervisor()` renders `SupervisorSpec.forward`, the
variables a run forwards from the caller's environment, as `-e NAME=value`
words of the supervisor's `docker run -d`. When docker refused the create,
`_cli`'s `check=True` raised a `CalledProcessError` holding that argv, and
nothing between the create and the command caught it, so the traceback
printed every forwarded value, a profile's `forward_env` secret among them.
The create now hands docker's error to `daemon.SupervisorRefused.of()`,
which names those variables without their values, and raises the result past
its handler, so no context chains docker's original to it.

The rule, AST over every module in cassini/ (tests/package_scan.py): a
function that reads a `.forward` attribute has a `try` whose handler catches
`CalledProcessError` and calls `SupervisorRefused.of()`, and that handler
raises nothing, since a raise inside it chains docker's original error as the
context. The CLI behaviour is tests/test_run_variables.py's
TestALaunchDockerRefusesNamesTheForwardedVariablesWithoutTheirValues; this
keeps a second rendering of the forwarded values from shipping without the
same handling.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel


def _names_called_process_error(node: ast.expr | None) -> bool:
    """The handler's type is `CalledProcessError`, bare, as an attribute
    (`subprocess.CalledProcessError`), or one of a tuple."""
    if isinstance(node, ast.Tuple):
        return any(_names_called_process_error(element) for element in node.elts)
    return (isinstance(node, ast.Name) and node.id == "CalledProcessError") or (
        isinstance(node, ast.Attribute) and node.attr == "CalledProcessError"
    )


def _calls_supervisor_refused_of(node: ast.AST) -> bool:
    """`SupervisorRefused.of(...)`, bare or through a module
    (`daemon.SupervisorRefused.of(...)`)."""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute) or node.func.attr != "of":
        return False
    owner = node.func.value
    return (isinstance(owner, ast.Name) and owner.id == "SupervisorRefused") or (
        isinstance(owner, ast.Attribute) and owner.attr == "SupervisorRefused"
    )


def _reports_without_values(handler: ast.ExceptHandler) -> bool:
    """The handler builds the report and raises nothing itself."""
    inside = [node for statement in handler.body for node in ast.walk(statement)]
    return any(_calls_supervisor_refused_of(node) for node in inside) and not any(
        isinstance(node, ast.Raise) for node in inside
    )


def _offences(source: str) -> list[tuple[str, int]]:
    """(function, line of its first `.forward` read) of each function that
    reads `.forward` without a handler reporting a refusal without values."""
    found: list[tuple[str, int]] = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        body = list(ast.walk(fn))
        reads = [
            node
            for node in body
            if isinstance(node, ast.Attribute) and node.attr == "forward" and isinstance(node.ctx, ast.Load)
        ]
        if not reads:
            continue
        handled = any(
            _names_called_process_error(handler.type) and _reports_without_values(handler)
            for node in body
            if isinstance(node, ast.Try)
            for handler in node.handlers
        )
        if not handled:
            found.append((fn.name, min(node.lineno for node in reads)))
    return found


def _scan(root: Path = PKG) -> list[str]:
    return [f"{rel(path, root)}:{line} in {fn}()" for path in modules(root) for fn, line in _offences(path.read_text())]


def test_every_reader_of_the_forwarded_variables_reports_a_refusal_without_their_values():
    offenders = _scan()
    assert not offenders, (
        f"{offenders}: these read the variables a launch forwards (SupervisorSpec.forward), which may hold "
        "a secret, without handing a refused docker call's CalledProcessError to "
        "daemon.SupervisorRefused.of() and raising its result past the handler. docker's own error holds "
        "the whole argv, so its traceback prints every forwarded value (cassini-2i57.44)."
    )


def test_the_scan_reads_the_create_that_forwards_them():
    """Non-vacuity: run_supervisor reads `spec.forward`, so the rule is about
    code that exists."""
    tree = ast.parse((PKG / "daemon.py").read_text())
    readers = {
        fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef)
        and any(isinstance(node, ast.Attribute) and node.attr == "forward" for node in ast.walk(fn))
    }
    assert "run_supervisor" in readers, readers


def _found(source: str) -> list[tuple[str, int]]:
    return _offences(textwrap.dedent(source))


def test_the_detector_sees_the_create_that_shipped_and_its_variants():
    assert _found("""
        def shipped(self, spec):
            args = ["run", "-d", *[a for k, v in sorted(spec.forward.items()) for a in ("-e", f"{k}={v}")]]
            _cli(args)
        def raised_in_the_handler(self, spec):
            try:
                _cli(["run", *spec.forward])
            except subprocess.CalledProcessError as exc:
                raise SupervisorRefused.of(exc, spec.forward) from None
        def another_error(self, spec):
            try:
                _cli(["run", *spec.forward])
            except OSError as exc:
                refused = SupervisorRefused.of(exc, spec.forward)
            raise refused
        def handled_but_not_reported(self, spec):
            try:
                _cli(["run", *spec.forward])
            except CalledProcessError:
                print("refused")
    """) == [("shipped", 3), ("raised_in_the_handler", 7), ("another_error", 12), ("handled_but_not_reported", 18)]


def test_the_detector_passes_the_fixed_create_and_code_that_forwards_nothing():
    assert (
        _found("""
        def fixed(self, spec):
            args = ["run", *[a for k, v in sorted(spec.forward.items()) for a in ("-e", f"{k}={v}")]]
            try:
                _cli(args)
            except subprocess.CalledProcessError as exc:
                refused = SupervisorRefused.of(exc, spec.forward)
            else:
                return ContainerRef(spec.name, _MINTED)
            raise refused
        def through_the_module_and_a_tuple(spec):
            try:
                run(spec.forward)
            except (OSError, subprocess.CalledProcessError) as exc:
                refused = daemon.SupervisorRefused.of(exc, spec.forward)
            raise refused
        def run_slice(self, spec):
            args = ["run", *[a for k, v in sorted(spec.env.items()) for a in ("-e", f"{k}={v}")]]
            return _cli(args, check=False)
        def builds_the_spec(forward):
            return SupervisorSpec(forward={k: v for k, v in forward.items()})
    """)
        == []
    )


def test_the_scan_reads_subpackages(tmp_path):
    """An offence planted under cassini/fleet/ is found and named by its
    subpackage path."""
    source = "def launch(spec):\n    return _cli(['run', *spec.forward])\n"
    root = plant(tmp_path, {"daemon.py": "def nothing():\n    return None\n", "fleet/launch.py": source})
    assert _scan(root) == ["fleet/launch.py:2 in launch()"]
