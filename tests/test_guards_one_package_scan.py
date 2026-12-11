"""No test globs the package itself: every guard reads it through tests/package_scan.py (cassini-2i57.17).

A guard that globbed `cassini/*.py` passed on code it never read: written
before `cassini/fleet/` existed, 36 guards never opened it, and one of them,
tests/test_file_consumers.py's box-mirror deletion scan, stayed green over
fleet/bake.py's builder `rm -f` lines until cassini-2i57.17 moved them into a
packaged resource and switched the scan. tests/package_scan.py's `modules()`
is the one listing of the package, subpackages included, so a guard cannot
narrow its own.

This guard finds a `.glob(...)` or `.rglob(...)` called on the package's
path, spelled the ways the suite names it (PKG, SRC, CASSINI, CASSINI_SRC,
PACKAGE, alone or joined with `/`), in any file under tests/ but
package_scan.py. Scans of anything else stay free: the repository
(test_every_constant_has_a_reader.py's ROOT.rglob), the tests themselves
(TESTS.glob, and ROOT where a module names tests/ so), and a test's own
directories. AST, not text: prose may name the old spelling.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import plant

TESTS = Path(__file__).resolve().parent
# The names the suite gives the package's path.
PACKAGE_ROOTS = frozenset({"PKG", "SRC", "CASSINI", "CASSINI_SRC", "PACKAGE"})


def _root_name(node: ast.expr) -> str | None:
    """The name a path expression starts from: `PKG` for `PKG`,
    `PKG / "fleet"` and `(PKG / "fleet" / "x")`; None for anything else."""
    while isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        node = node.left
    return node.id if isinstance(node, ast.Name) else None


def package_globs(source: str) -> list[int]:
    """The lines of `source` that glob the package's path."""
    return sorted(
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("glob", "rglob")
        and _root_name(node.func.value) in PACKAGE_ROOTS
    )


def offenders(root: Path = TESTS) -> dict[str, list[int]]:
    """Each file under `root` but package_scan.py that globs the package."""
    found = {}
    for path in sorted(root.rglob("*.py")):
        name = path.relative_to(root).as_posix()
        if name == "package_scan.py":
            continue
        if lines := package_globs(path.read_text()):
            found[name] = lines
    return found


def test_no_test_globs_the_package_outside_the_one_package_scan():
    assert offenders() == {}, (
        "these glob the package themselves, so they read only what their own pattern reaches; "
        "list it with tests/package_scan.modules() and name a module with rel():\n  "
        + "\n  ".join(f"{name}: lines {lines}" for name, lines in offenders().items())
    )


def test_the_guard_catches_every_spelling_of_a_package_glob(tmp_path):
    """Positive: the top-level glob the old guards had, a subpackage's,
    a recursive one, under each of the suite's names for the package."""
    root = plant(
        tmp_path,
        {
            "test_top.py": "for mod in sorted(PKG.glob('*.py')):\n    pass\n",
            "test_fleet.py": "mods = list((PKG / 'fleet').rglob('*.py'))\n",
            "test_src.py": "mods = SRC.rglob('*.py')\n",
            "test_named.py": "a = CASSINI.glob('*.py')\nb = CASSINI_SRC.glob('*.py')\nc = PACKAGE.rglob('*.toml')\n",
        },
    )
    assert offenders(root) == {
        "test_fleet.py": [1],
        "test_named.py": [1, 2, 3],
        "test_src.py": [1],
        "test_top.py": [1],
    }


def test_the_guard_leaves_every_scan_that_is_not_of_the_package(tmp_path):
    """Negative: the repository's, the tests', a test's own directory,
    the one package scan itself, and prose naming the old spelling."""
    root = plant(
        tmp_path,
        {
            "package_scan.py": "def modules(root=PKG):\n    return sorted(root.rglob('*.py'))\n",
            "test_repo.py": "for path in sorted(ROOT.rglob('*.py')):\n    pass\n",
            "test_tests.py": "mods = TESTS.glob('*.py')\nmine = (ROOT / 'tests').rglob('*.py')\n",
            "test_tmp.py": "left = list(tmp_path.glob('*.tmp'))\n",
            "test_prose.py": '"""It used to say PKG.glob("*.py")."""\n',
        },
    )
    assert offenders(root) == {}
