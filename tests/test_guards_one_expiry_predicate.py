"""STRUCTURAL GUARD for the disease cassini-fcfa's fix codifies a helper for:
deciding "is this resource past its expiry" anywhere other than the one
predicate, `reaper.expired()`. Since cassini-rmo4.2 that expiry is derived
(`reaper.expiry()`, `lifecycle.slice_expiry()`), and the comparison is still
made in one place only.

Two places ask that question. reaper.plan() asks it before removing a
resource, and the supervisor asks it about a slice that died, to say whether
the reaper is what killed it (lifecycle.reaped_at_ttl()). The second answer is
only worth printing if it is the SAME answer: if the two ever disagree on the
boundary (`>` against `>=`, a naive datetime, a different field), a slice the
reaper really removed would be reported as an unexplained SIGKILL again, or a
kernel kill would be blamed on the TTL. That would be cassini-fcfa back,
reached by a different route.

AST, not regex: the disease is a COMPARISON (`ast.Compare`) with an ordering
operator, one of whose operands is an `expires_at` name or attribute. A
non-ordering use (passing it along, `is None`, formatting it into a message)
is not a decision and is not flagged. Non-regex, so per this suite's own
guard-authoring convention there is no regex-slip case; positive and negative
meta-tests suffice.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# The one place the comparison is allowed to live.
HOME = ("reaper.py", "expired")

_ORDERING = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)


def _names_expires_at(node: ast.expr) -> bool:
    return (isinstance(node, ast.Name) and node.id == "expires_at") or (
        isinstance(node, ast.Attribute) and node.attr == "expires_at"
    )


def _expiry_comparisons(path: Path) -> list[tuple[int, str | None]]:
    """(line, enclosing function name) for every ordering comparison against
    an `expires_at` operand in `path`."""
    tree = ast.parse(path.read_text())
    found: list[tuple[int, str | None]] = []

    def visit(node: ast.AST, func: str | None) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            func = node.name
        if (
            isinstance(node, ast.Compare)
            and any(isinstance(op, _ORDERING) for op in node.ops)
            and any(_names_expires_at(operand) for operand in (node.left, *node.comparators))
        ):
            found.append((node.lineno, func))
        for child in ast.iter_child_nodes(node):
            visit(child, func)

    visit(tree, None)
    return found


def package_offenders(root: Path = PKG) -> set[str]:
    return {
        f"{rel(path, root)}:{line} (in {func})"
        for path in modules(root)
        for line, func in _expiry_comparisons(path)
        if (rel(path, root), func) != HOME
    }


def test_the_expiry_decision_lives_only_in_reaper_expired():
    offenders = package_offenders()
    assert offenders == set(), (
        f"{sorted(offenders)} compare against `expires_at` outside reaper.expired(). The reaper's "
        "removal and the supervisor's 'was this slice reaped at its TTL' verdict must use the one "
        "predicate (cassini-fcfa), or the two can disagree on the boundary. Call reaper.expired() instead."
    )


def test_the_one_predicate_is_still_where_this_guard_says():
    """Non-vacuity for the guard itself: if reaper.expired() were renamed or
    moved, the check above would pass trivially by finding nothing to
    exempt."""
    assert any(func == HOME[1] for _line, func in _expiry_comparisons(PKG / HOME[0])), (
        f"no expiry comparison found in {HOME[0]}:{HOME[1]}() -- the guard's HOME has moved"
    )


class TestTheGuardWouldCatchASecondExpiryPredicate:
    def test_positive_an_attribute_comparison_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("def f(parsed, now):\n    return now >= parsed.expires_at\n")
        assert _expiry_comparisons(probe) == [(2, "f")]

    def test_positive_a_bare_name_on_the_left_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("def g(expires_at, now):\n    if expires_at < now:\n        return True\n")
        assert _expiry_comparisons(probe) == [(2, "g")]

    def test_positive_a_comparison_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2). Only reaper.py's
        expired() is the home, not a fleet function of the same name."""
        source = "def expired(parsed, now):\n    return now >= parsed.expires_at\n"
        root = plant(tmp_path, {"reaper.py": source, "fleet/reaper.py": source})

        assert package_offenders(root) == {"fleet/reaper.py:2 (in expired)"}

    def test_negative_a_none_check_is_not_a_decision(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("def f(parsed):\n    return parsed.expires_at is None\n")
        assert _expiry_comparisons(probe) == []

    def test_negative_passing_or_formatting_it_is_not_a_decision(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text(
            "def f(parsed, now, other):\n"
            "    print(f'{parsed.expires_at.isoformat()}')\n"
            "    return other(parsed.expires_at) and now > other\n"
        )
        assert _expiry_comparisons(probe) == []
