"""STRUCTURAL GUARD for cassini-1k59's disease: the TAIL of a run's output
cut back to its HEAD.

`supervisor._failure_excerpt()` took the last forty lines of a full run's log,
the right end, and then bounded them with `_truncate()`, which keeps the
front. A tail longer than FAILURE_EXCERPT_CHARS (an `INTERNALERROR>`
traceback, long progress lines) lost its last lines, which is where pytest and
most runners say why they stopped. The fix bounds a tail with
`supervisor.truncate_keeping_end()`. This guard stops the next tail from
being bounded the other way.

The disease is one data-flow shape inside a function, so an AST match is the
right instrument: a name bound from `<text>.splitlines()[-N:]` (a tail) that
is then passed to `_truncate()` or sliced from its front (`tail[:N]`). The
behaviour itself is proven by tests/test_a_full_run_excerpt_keeps_the_reason.py
through the real supervisor.run(). This only stops a second excerpt from
quietly keeping the wrong end.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

HEAD_KEEPER = "_truncate"


def _is_tail_slice(node: ast.AST) -> bool:
    """`<anything>.splitlines()[-N:]`: the last N lines of some output."""
    if not isinstance(node, ast.Subscript) or not isinstance(node.slice, ast.Slice):
        return False
    sl = node.slice
    negative_start = isinstance(sl.lower, ast.UnaryOp) and isinstance(sl.lower.op, ast.USub)
    is_lines = (
        isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Attribute)
        and node.value.func.attr == "splitlines"
    )
    return negative_start and sl.upper is None and is_lines


def _holds_a_tail(node: ast.AST, tails: set[str]) -> bool:
    return any(_is_tail_slice(n) or (isinstance(n, ast.Name) and n.id in tails) for n in ast.walk(node))


def _tail_names(fn: ast.AST) -> set[str]:
    names: set[str] = set()
    for n in ast.walk(fn):
        if isinstance(n, ast.Assign) and any(_is_tail_slice(v) for v in ast.walk(n.value)):
            names.update(t.id for t in n.targets if isinstance(t, ast.Name))
    return names


def _called_name(call: ast.Call) -> str | None:
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def offenders(source: str) -> list[str]:
    """Names of functions in `source` that cut an output tail back to its head."""
    found: list[str] = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        tails = _tail_names(fn)
        for n in ast.walk(fn):
            head_kept_by_helper = (
                isinstance(n, ast.Call)
                and _called_name(n) == HEAD_KEEPER
                and n.args
                and _holds_a_tail(n.args[0], tails)
            )
            head_kept_inline = (
                isinstance(n, ast.Subscript)
                and isinstance(n.value, ast.Name)
                and n.value.id in tails
                and isinstance(n.slice, ast.Slice)
                and n.slice.lower is None
                and n.slice.upper is not None
            )
            if head_kept_by_helper or head_kept_inline:
                found.append(fn.name)
                break
    return found


def tail_readers(source: str) -> list[str]:
    """Every function in `source` that takes the tail of some output at all."""
    return [
        fn.name
        for fn in ast.walk(ast.parse(source))
        if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and any(_is_tail_slice(n) for n in ast.walk(fn))
    ]


def package_offenders(root: Path = PKG) -> dict[str, list[str]]:
    hits = {rel(p, root): offenders(p.read_text()) for p in modules(root)}
    return {k: v for k, v in hits.items() if v}


def test_no_output_tail_is_cut_back_to_its_head():
    hits = package_offenders()
    assert hits == {}, (
        f"{hits}: takes the last lines of some output and then keeps their FRONT. Bound a tail with "
        f"supervisor.truncate_keeping_end(): its last lines are where the reason is (cassini-1k59)."
    )


def test_the_guard_sees_the_real_excerpts():
    """Non-vacuity on the real tree: the guard must actually be looking at
    both of the supervisor's excerpts, or a passing run above proves nothing."""
    readers = tail_readers((PKG / "supervisor.py").read_text())
    assert {"_failure_excerpt", "slice_failure_excerpt"} <= set(readers), readers


_OFFENDER = textwrap.dedent(
    """
    def excerpt(body):
        tail = "\\n".join(body.splitlines()[-40:]).strip()
        return _truncate(tail, 2000)
    """
)


def test_meta_a_tail_bounded_by_the_head_keeper_is_caught():
    assert offenders(_OFFENDER) == ["excerpt"]


def test_meta_a_tail_in_the_fleet_is_caught(tmp_path):
    """The scan reads subpackages (cassini-2i57.2), and names a fleet module
    by its path inside the package."""
    assert package_offenders(plant(tmp_path, {"fleet/probe.py": _OFFENDER})) == {"fleet/probe.py": ["excerpt"]}


def test_meta_a_tail_sliced_from_its_front_is_caught():
    inline = _OFFENDER.replace("return _truncate(tail, 2000)", "return tail[:2000]")
    assert offenders(inline) == ["excerpt"]


def test_meta_a_tail_passed_straight_to_the_head_keeper_is_caught():
    """The would-be-missed case: no intermediate name to track."""
    direct = textwrap.dedent(
        """
        def excerpt(body):
            return _truncate("\\n".join(body.splitlines()[-40:]), 2000)
        """
    )
    assert offenders(direct) == ["excerpt"]


def test_meta_a_tail_bounded_by_its_end_passes():
    keeps = _OFFENDER.replace("_truncate(tail", "truncate_keeping_end(tail")
    assert offenders(keeps) == [] and tail_readers(keeps) == ["excerpt"]


def test_meta_a_head_bounded_by_the_head_keeper_passes():
    """stderr's first lines are pytest's usage error: keeping their front is right."""
    head = textwrap.dedent(
        """
        def excerpt(stderr):
            head = "\\n".join(stderr.splitlines()[:40]).strip()
            return _truncate(head, 2000)
        """
    )
    assert offenders(head) == []
