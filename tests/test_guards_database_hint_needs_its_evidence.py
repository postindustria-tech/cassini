"""STRUCTURAL GUARD for cassini-81ah's disease: a hint that blames the database
written where the evidence does not point at it.

The slice trust gate in supervisor.run() printed "Check DATABASE_URL and the
slice env." for every slice that graded nothing, including a slice pytest had
refused with a usage error (exit 4), where pytest itself had said why and the
database was irrelevant. The fix moves the line into one decision,
`supervisor.untrustworthy_slice_verdict()`, which names the database only
for the shape that evidence supports: tests collected, none run.

This guard keeps the hint in that one decision. Any other text in cassini that
tells a reader to check DATABASE_URL is a second, unconditional copy of a
cause that only that function is placed to judge. The behaviour is proven by
tests/test_a_refused_slice_is_not_sent_to_check_the_database.py; this only
stops the unconditional form from coming back somewhere else.

AST, over every string a function builds: plain literals and f-strings, with
an f-string's literal parts joined so a hint split across them is still read
whole.
"""

from __future__ import annotations

import ast
import re
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

DECISION = "untrustworthy_slice_verdict"

_HINT = re.compile(r"\bcheck\b[^.]*\bDATABASE_URL\b", re.IGNORECASE)


def _text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
    return None


def hints(source: str) -> list[tuple[str, int]]:
    """(enclosing function, line) of every string in `source` that tells a
    reader to check DATABASE_URL. '<module>' when outside any function."""
    tree = ast.parse(source)
    owner: dict[int, str] = {}
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            for n in ast.walk(fn):
                owner[id(n)] = fn.name
    # An f-string's literal parts are read as part of their f-string, whole.
    parts = {id(v) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for v in n.values}
    found: list[tuple[str, int]] = []
    for n in ast.walk(tree):
        if id(n) in parts:
            continue
        text = _text(n)
        if text and _HINT.search(text):
            found.append((owner.get(id(n), "<module>"), n.lineno))
    return found


def offenders(source: str) -> list[tuple[str, int]]:
    return [(fn, line) for fn, line in hints(source) if fn != DECISION]


def package_offenders(root: Path = PKG) -> dict[str, list[tuple[str, int]]]:
    hits = {rel(p, root): offenders(p.read_text()) for p in modules(root)}
    return {k: v for k, v in hits.items() if v}


def test_only_the_slice_verdict_tells_a_reader_to_check_the_database():
    hits = package_offenders()
    assert hits == {}, (
        f"{hits}: tells a reader to check DATABASE_URL outside supervisor.{DECISION}(). That hint is true "
        f"only for a slice that collected tests and ran none; route the line through {DECISION}() so it is "
        f"given only there (cassini-81ah)."
    )


def test_the_guard_sees_the_real_hint():
    """Non-vacuity on the real tree: the one legitimate hint is found, in its
    decision, or a passing run above proves nothing."""
    found = hints((PKG / "supervisor.py").read_text())
    assert [fn for fn, _line in found] == [DECISION], found


_OFFENDER = textwrap.dedent(
    """
    def gate(collected, executed):
        print(f"slice collected {collected}; refusing. Check DATABASE_URL and the slice env.")
    """
)


def test_meta_an_unconditional_hint_is_caught():
    assert [fn for fn, _ in offenders(_OFFENDER)] == ["gate"]


def test_meta_a_hint_in_the_fleet_is_caught(tmp_path):
    """The scan reads subpackages (cassini-2i57.2), and names a fleet module
    by its path inside the package."""
    assert package_offenders(plant(tmp_path, {"fleet/reconcile.py": _OFFENDER})) == {
        "fleet/reconcile.py": [("gate", 3)]
    }


def test_meta_a_hint_split_across_an_fstring_is_caught():
    """The would-be-missed case: the two words in different literal parts,
    with a value between them, and lower case."""
    split = textwrap.dedent(
        """
        def gate(n):
            print(f"slice ran {n}; check " f"the {n} DATABASE_URL")
        """
    )
    assert [fn for fn, _ in offenders(split)] == ["gate"]


def test_meta_the_hint_inside_the_decision_passes():
    inside = _OFFENDER.replace("def gate(", f"def {DECISION}(")
    assert offenders(inside) == [] and [fn for fn, _ in hints(inside)] == [DECISION]


def test_meta_the_variable_itself_is_not_a_hint():
    """The env key and prose about the variable are not advice to a reader."""
    env = textwrap.dedent(
        """
        def environment(dsn):
            env = {}
            env.setdefault("DATABASE_URL", dsn)
            return env
        """
    )
    assert offenders(env) == []
