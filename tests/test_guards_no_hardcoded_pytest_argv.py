"""cassini-c9w.3: no NEW hardcoded pytest-argv literal outside the default.

The ticket's whole point is that cassini's own code must not hardcode a
pytest invocation anywhere a profile cannot override it. Before this ticket,
`lifecycle.slice_command()`'s `["pytest", ...]` literal was the ONLY way a
slice ever ran, for every repo, unconditionally. It now survives as the
DOCUMENTED DEFAULT — reached from `main.slice_argv()` only when a profile
declares neither `slice_command` nor `command` — so this guard does not ban
the pattern outright; it bans it from reappearing anywhere ELSE, which is
exactly how the same disease would sneak back in (a second call site that
bypasses the profile mechanism entirely, the way `slice_command()` itself
used to be the ONLY option).

AST-based, not regex: matches code SHAPE (a list/tuple literal whose first
element is the string "pytest"), so it is immune to whitespace/formatting
variants and does not need a regex-slip meta-test (dev-practices `execute`
skill's own sweep-verify atom: "a non-regex guard has no regex-slip case;
positive + negative suffice").
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# The one sanctioned instance: lifecycle.slice_command() IS the default this
# ticket's design intentionally keeps as a real, callable function body.
_SANCTIONED = {("lifecycle.py", "slice_command")}


def _pytest_argv_literals(source: str) -> list[tuple[int, str | None]]:
    """(lineno, enclosing function name) for every list/tuple literal whose
    first element is the string constant "pytest" -- the shape a hardcoded
    pytest invocation takes."""
    tree = ast.parse(source)
    found: list[tuple[int, str | None]] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def _check(self, node: ast.List | ast.Tuple) -> None:
            if node.elts and isinstance(node.elts[0], ast.Constant) and node.elts[0].value == "pytest":
                found.append((node.lineno, self.stack[-1] if self.stack else None))

        def visit_List(self, node: ast.List) -> None:
            self._check(node)
            self.generic_visit(node)

        def visit_Tuple(self, node: ast.Tuple) -> None:
            self._check(node)
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def package_offenders(root: Path = PKG) -> list[str]:
    return [
        f"{rel(f, root)}:{lineno} (in {func or '<module>'})"
        for f in modules(root)
        for lineno, func in _pytest_argv_literals(f.read_text())
        if (rel(f, root), func) not in _SANCTIONED
    ]


class TestNoHardcodedPytestArgvOutsideTheSanctionedDefault:
    def test_the_only_instance_in_cassini_source_is_the_sanctioned_default(self) -> None:
        offenders = package_offenders()
        assert not offenders, (
            f"hardcoded pytest argv outside the sanctioned default "
            f"(lifecycle.slice_command): {offenders} -- a slice command must "
            f"reach the profile-driven template (main.slice_argv) instead"
        )

    def test_positive_the_scanner_detects_the_known_sanctioned_instance(self) -> None:
        """Proves the guard above isn't passing vacuously: the scanner DOES
        find the real instance in lifecycle.py, and the assertion above
        excludes it by name deliberately, not because the scanner missed it."""
        matches = _pytest_argv_literals((PKG / "lifecycle.py").read_text())
        assert any(func == "slice_command" for _, func in matches), (
            "scanner failed to detect the known-good instance in "
            "lifecycle.slice_command -- the guard above would pass vacuously"
        )

    def test_negative_a_new_instance_reintroduced_elsewhere_is_caught(self) -> None:
        """A synthetic disease instance in a DIFFERENT function -- exactly
        the shape a future PR bypassing the profile mechanism would add --
        must be flagged by the scanner."""
        synthetic = "def some_new_helper(suite):\n    return ['pytest', f'tests/{suite}']\n"
        matches = _pytest_argv_literals(synthetic)
        assert any(func == "some_new_helper" for _, func in matches), (
            "scanner failed to catch a hardcoded pytest argv reintroduced in a new function"
        )

    def test_negative_an_instance_in_the_fleet_is_caught(self, tmp_path) -> None:
        """The scan reads subpackages (cassini-2i57.2). Only lifecycle.py's
        slice_command is sanctioned, not a fleet function of the same name."""
        synthetic = "def slice_command(suite):\n    return ['pytest', f'tests/{suite}']\n"
        root = plant(tmp_path, {"lifecycle.py": synthetic, "fleet/lifecycle.py": synthetic})

        assert package_offenders(root) == ["fleet/lifecycle.py:2 (in slice_command)"]
