"""STRUCTURAL GUARD for cassini-i8uj's disease: a renderer that says FAILED
for a finished run because its phase is FAILED, without reading how the run
ended.

`Phase.FAILED` means "the supervisor exited with a known nonzero code". It
cannot tell a suite that ran 6513 tests and had failures from a run that broke
before testing anything; the run's own record can, and `RunState.ended` reads
it (model.Ended). `top._phase_cell` used to print "✗ FAILED" for both. The fix
reads `run.ended` first and keeps the word FAILED for the run that broke.

The guard pins the shape that would bring the disease back in a second
renderer: a function that tests `Phase.FAILED` and puts the word FAILED into a
string, but never reads `.ended`. AST, not grep, so prose about the rule (this
docstring, model.Ended's) cannot trip it. The behaviour itself is proven by
tests/test_a_finished_run_says_how_it_ended.py; this only stops the next
renderer from deciding the ending from the phase alone.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel


def _docstring_ids(tree: ast.AST) -> set[int]:
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    }


def _tests_phase_failed(fn: ast.AST) -> bool:
    return any(
        isinstance(n, ast.Attribute)
        and n.attr == "FAILED"
        and (
            (isinstance(n.value, ast.Name) and n.value.id == "Phase")
            or (isinstance(n.value, ast.Attribute) and n.value.attr == "Phase")
        )
        for n in ast.walk(fn)
    )


def _says_failed(fn: ast.AST, prose: set[int]) -> bool:
    return any(
        isinstance(n, ast.Constant) and isinstance(n.value, str) and "FAILED" in n.value and id(n) not in prose
        for n in ast.walk(fn)
    )


def _reads_ended(fn: ast.AST) -> bool:
    return any(isinstance(n, ast.Attribute) and n.attr == "ended" for n in ast.walk(fn))


def _offenders(source: str) -> list[str]:
    tree = ast.parse(source)
    prose = _docstring_ids(tree)
    return [
        fn.name
        for fn in ast.walk(tree)
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef)
        and _tests_phase_failed(fn)
        and _says_failed(fn, prose)
        and not _reads_ended(fn)
    ]


def package_offenders(root: Path = PKG) -> dict[str, list[str]]:
    return {rel(p, root): names for p in modules(root) if (names := _offenders(p.read_text()))}


def test_no_renderer_says_failed_from_the_phase_alone():
    offenders = package_offenders()
    assert offenders == {}, (
        f"{offenders} print FAILED for Phase.FAILED without reading RunState.ended -- cassini-i8uj's "
        "disease: a run that finished with failing tests reads the same as one that broke. Read "
        "run.ended (model.Ended) first; keep FAILED for Ended.BROKE and an unknown ending."
    )


def test_the_fix_site_is_still_where_the_guard_looks():
    """Guards the guard against going vacuous: top._phase_cell must still be a
    function the scan inspects, or the empty offender list proves nothing."""
    tree = ast.parse((PKG / "top.py").read_text())
    prose = _docstring_ids(tree)
    (cell,) = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_phase_cell"]
    assert _tests_phase_failed(cell) and _says_failed(cell, prose) and _reads_ended(cell)


class TestTheGuardWouldCatchANewOffender:
    """Meta-tests, positive and negative. AST-based, so there is no regex-slip
    case to pin; the spelling variants of the phase test are covered instead."""

    def test_positive_a_cell_that_says_failed_from_the_phase_is_caught(self):
        src = textwrap.dedent(
            """
            def cell(run):
                if run.phase is Phase.FAILED:
                    return f"FAILED (exit {run.exit_code})"
            """
        )
        assert _offenders(src) == ["cell"]

    def test_positive_the_module_qualified_phase_is_caught_too(self):
        src = textwrap.dedent(
            """
            def cell(run):
                if run.phase is model.Phase.FAILED:
                    return "✗ FAILED"
            """
        )
        assert _offenders(src) == ["cell"]

    def test_positive_a_cell_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        src = "def cell(run):\n    if run.phase is Phase.FAILED:\n        return 'FAILED'\n"

        assert package_offenders(plant(tmp_path, {"fleet/cli.py": src})) == {"fleet/cli.py": ["cell"]}

    def test_negative_a_cell_that_reads_the_ending_first_is_not_caught(self):
        src = textwrap.dedent(
            """
            def cell(run):
                if run.phase is Phase.FAILED:
                    if run.ended is model.Ended.TESTS_RAN:
                        return "finished"
                    return "FAILED"
            """
        )
        assert _offenders(src) == []

    def test_negative_prose_about_failed_is_not_a_rendering(self):
        src = textwrap.dedent(
            '''
            def phase(self):
                """Returns FAILED for a known nonzero exit."""
                return Phase.FAILED
            '''
        )
        assert _offenders(src) == []
