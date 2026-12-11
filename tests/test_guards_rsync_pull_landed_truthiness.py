"""cassini-2y18: no function's TERMINAL return may be a bare
`any(line... for line in X.stdout.splitlines())`, with no fallback after it.

The disease: `rsync_pull()`'s old shape returned that expression directly as
its last statement. `-i` itemizes, printing one line per file rsync actually
MOVES this call -- so the expression answers "did anything transfer just
now", not "does the target exist". Those two facts coincide only on a
target's FIRST successful pull; every later call against a target already
fully synced by an earlier pull produces the identical empty output as "the
box has nothing at all", and a caller returning that expression straight
turns a courtesy, idempotent re-check into a false "nothing arrived" -- which
is the literal message this bug reported (cassini-2y18: `cassini status` on a
run whose artifacts genuinely existed on both ends printed "reports: nothing
was pulled ... the artifacts are not there").

The fix keeps the SAME expression (rsync's stdout is still the fastest signal
that something moved) but stops trusting its silence: an empty itemize list
after a successful rsync now falls through to an existence check on the local
target before answering "nothing arrived". This guard bans the shape the bug
had -- the itemize expression as a function's unconditional final answer --
from reappearing here or anywhere else in cassini/*.py.

AST-based, not regex: matches the SHAPE (a function whose last statement is
`return any(<comp> for <var> in <expr>.stdout.splitlines())`), immune to
whitespace/formatting variants and to the literal expression appearing
elsewhere as an intermediate step (as it correctly does in the fixed code,
guarded by `if` with a real fallback below it) -- so no regex-slip meta-test
applies (dev-practices `execute` skill's own sweep-verify atom: "a non-regex
guard has no regex-slip case; positive + negative suffice").
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel


def _is_itemize_splitlines_any(node: ast.expr) -> bool:
    """Matches `any(<comp> for <var> in <expr>.stdout.splitlines())` --
    the itemized-transfer-count expression rsync_pull() built its old,
    unconditional truthiness signal from."""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "any"):
        return False
    if len(node.args) != 1 or not isinstance(node.args[0], ast.GeneratorExp):
        return False
    gen = node.args[0]
    if len(gen.generators) != 1:
        return False
    it = gen.generators[0].iter
    return (
        isinstance(it, ast.Call)
        and isinstance(it.func, ast.Attribute)
        and it.func.attr == "splitlines"
        and isinstance(it.func.value, ast.Attribute)
        and it.func.value.attr == "stdout"
    )


def _bare_terminal_itemize_returns(source: str) -> list[tuple[int, str]]:
    """(lineno, function name) for every function whose LAST statement is a
    bare `return <itemize-any-expression>` -- no fallback follows it."""
    tree = ast.parse(source)
    found: list[tuple[int, str]] = []

    class Visitor(ast.NodeVisitor):
        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            if node.body:
                last = node.body[-1]
                if isinstance(last, ast.Return) and last.value is not None and _is_itemize_splitlines_any(last.value):
                    found.append((last.lineno, node.name))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def package_offenders(root: Path = PKG) -> list[str]:
    return [
        f"{rel(f, root)}:{lineno} (in {func})"
        for f in modules(root)
        for lineno, func in _bare_terminal_itemize_returns(f.read_text())
    ]


class TestNoBareItemizeTruthinessAsAFunctionsFinalAnswer:
    def test_no_instance_anywhere_in_cassini(self) -> None:
        offenders = package_offenders()
        assert not offenders, (
            f"a function's terminal answer is a bare rsync-itemize truthiness check with no "
            f"fallback for an already-synced target: {offenders} -- see cassini-2y18: this reports "
            f"'nothing arrived' on any re-check of a target a PRIOR call already landed correctly"
        )

    def test_positive_the_scanner_detects_the_original_disease_shape(self) -> None:
        """Proves the guard isn't passing vacuously: the scanner DOES catch
        the bug's own original shape (a bare terminal return, no fallback)."""
        original = (
            "def rsync_pull(remote_path, local_path):\n"
            "    args = ['rsync', '-i']\n"
            "    done = subprocess.run(args, capture_output=True, text=True, check=False)\n"
            "    if done.returncode != 0:\n"
            "        return False\n"
            "    return any(line.strip() for line in done.stdout.splitlines())\n"
        )
        matches = _bare_terminal_itemize_returns(original)
        assert any(func == "rsync_pull" for _, func in matches), (
            "scanner failed to detect the known original disease shape -- the guard above would pass vacuously"
        )

    def test_positive_an_instance_in_the_fleet_is_caught(self, tmp_path) -> None:
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        source = "def pulled(done):\n    return any(line.strip() for line in done.stdout.splitlines())\n"

        assert package_offenders(plant(tmp_path, {"fleet/archive.py": source})) == ["fleet/archive.py:2 (in pulled)"]

    def test_negative_the_actual_fix_shape_is_not_flagged(self) -> None:
        """The real fix's shape -- the same expression used as an `if`
        condition with a real fallback as the function's actual last
        statement -- must NOT trip the guard."""
        fixed = (
            "def rsync_pull(remote_path, local_path):\n"
            "    args = ['rsync', '-i']\n"
            "    done = subprocess.run(args, capture_output=True, text=True, check=False)\n"
            "    if done.returncode != 0:\n"
            "        return False\n"
            "    if any(line.strip() for line in done.stdout.splitlines()):\n"
            "        return True\n"
            "    return os.path.exists(local_path.rstrip('/'))\n"
        )
        matches = _bare_terminal_itemize_returns(fixed)
        assert not any(func == "rsync_pull" for _, func in matches), (
            "the fixed shape (itemize check with a real existence fallback) was flagged as if it were the disease"
        )

    def test_negative_the_real_fixed_sync_py_is_not_flagged(self) -> None:
        """The actual, current cassini/sync.py must not trip the guard --
        proves the fix landed in the real file, not just in a synthetic
        fixture."""
        offenders = _bare_terminal_itemize_returns((PKG / "sync.py").read_text())
        assert not offenders, f"the real, fixed sync.py still trips the guard: {offenders}"
