"""cassini-b2fp: no NEW `uv tool install ... --editable ...` reinstall command
built as a single hardcoded literal, outside the one place that is allowed to
be conditional about it.

The bug this guards against: `sync.py::_run_reinstall_locked()` used to build
`f"uv tool install --reinstall --editable {_BOX_ROOT}"` as ONE hardcoded
f-string, forcing `--editable` unconditionally regardless of which machine
the command targets. Fixed by making the flag a variable, chosen by
`runtime.on_workload_host()`, so `--editable` never appears as fixed text in
the same f-string as `uv tool install` any more -- see that function's own
docstring for the full asymmetry (the box's reaper cron genuinely still needs
its own copy editable; the CALLER's own machine, reached when
`on_workload_host()` is True, must not have that forced onto its interactive
install).

AST-based, not regex: matches code SHAPE (a JoinedStr/f-string whose static
text parts contain both "uv tool install" and "--editable"), so it is immune
to whitespace/formatting variants and does not need a regex-slip meta-test
(dev-practices `execute` skill's own sweep-verify atom: "a non-regex guard
has no regex-slip case; positive + negative suffice").
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel


def _hardcoded_editable_reinstall_literals(source: str) -> list[tuple[int, str | None]]:
    """(lineno, enclosing function name) for every f-string being built AS A
    COMMAND -- its STATIC text, stripped, starts with "uv tool install" --
    whose static text also contains "--editable". That shape is a reinstall
    command that forces `--editable` unconditionally, with no seam for a
    caller to omit it.

    Deliberately narrower than "any string mentioning both substrings
    anywhere": a docstring/error-message sentence that merely QUOTES the
    command as prose (e.g. "...use \\`uv tool install --editable .\\`...")
    has "uv tool install" appearing mid-sentence, never leading the string --
    only an f-string actually being ASSEMBLED as a command starts with it.
    """
    tree = ast.parse(source)
    found: list[tuple[int, str | None]] = []

    def static_text(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(static_text(v) for v in node.values if isinstance(v, ast.Constant))
        return ""

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
            text = static_text(node)
            if text.lstrip().startswith("uv tool install") and "--editable" in text:
                found.append((node.lineno, self.stack[-1] if self.stack else None))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def package_offenders(root: Path = PKG) -> list[str]:
    return [
        f"{rel(f, root)}:{lineno} (in {func or '<module>'})"
        for f in modules(root)
        for lineno, func in _hardcoded_editable_reinstall_literals(f.read_text())
    ]


class TestNoHardcodedEditableReinstallAnywhereInCassiniSource:
    def test_no_source_file_hardcodes_uv_tool_install_editable_together(self) -> None:
        offenders = package_offenders()
        assert not offenders, (
            f"a reinstall command hardcodes --editable unconditionally: {offenders} -- see "
            "sync.py::_run_reinstall_locked()'s own docstring for why this must branch on "
            "runtime.on_workload_host() instead of being one fixed literal (cassini-b2fp)"
        )

    def test_negative_a_reintroduced_hardcoded_instance_is_caught(self) -> None:
        """A synthetic disease instance -- exactly the shape a future edit
        that reverts sync.py's conditional back to one fixed f-string would
        add -- must be flagged by the scanner."""
        synthetic = (
            'def some_new_reinstall_helper(root):\n    return f"uv tool install --reinstall --editable {root}"\n'
        )
        matches = _hardcoded_editable_reinstall_literals(synthetic)
        assert any(func == "some_new_reinstall_helper" for _, func in matches), (
            "scanner failed to catch a hardcoded --editable reinstall reintroduced in a new function"
        )

    def test_negative_an_instance_in_the_fleet_is_caught(self, tmp_path) -> None:
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        synthetic = 'def reinstall(root):\n    return f"uv tool install --reinstall --editable {root}"\n'

        assert package_offenders(plant(tmp_path, {"fleet/bake.py": synthetic})) == ["fleet/bake.py:2 (in reinstall)"]

    def test_positive_a_conditional_flag_like_the_real_fix_is_not_flagged(self) -> None:
        """Proves the guard isn't vacuously strict: the real fix's shape --
        `--editable` folded into a variable chosen by on_workload_host(),
        never appearing as fixed text beside "uv tool install" -- must NOT be
        flagged."""
        fixed_shape = (
            "def _run_reinstall_locked():\n"
            '    editable = "" if runtime.on_workload_host() else " --editable"\n'
            '    inner = f"uv tool install --reinstall{editable} {_BOX_ROOT}"\n'
            "    return inner\n"
        )
        matches = _hardcoded_editable_reinstall_literals(fixed_shape)
        assert not matches, f"the real fix's own conditional shape was flagged as an offender: {matches}"
