"""A fleet test holds a cloud-init to its provider's limit in one place (cassini-9rx5.42).

Before cassini-9rx5.42 the fleet tests held the rendered cloud-init to
budgets of their own, in raw bytes: 13 KiB for an AWS server, from before
AWS user data was gzip-compressed (cassini-9rx5.39), with two bytes left,
and 32 KiB for a Hetzner server with no room at all. Neither was a limit a
provider applies, and the first blocked every change to the template.
tests/test_fleet_cloud_init.py now holds every render, a server's and a
builder's on both providers, to the provider's own limit counted as the
provider receives it (AWS: aws.py `_compressed` against `_USER_DATA_LIMIT`;
Hetzner: the text against its documented 32 KiB), with room to spare.

This guard keeps a new fleet test from bringing back a byte budget of its
own: any `len(...)` compared with a KiB figure (`N * 1024`, or a multiple
of 1024) in tests/test_fleet*.py is either in the allowlist below, with why,
or an offender. AST, not text: a docstring or comment may say 16 KiB freely.
"""

from __future__ import annotations

import ast
import pathlib

TESTS = pathlib.Path(__file__).resolve().parent

# (test module, enclosing function) -> why it compares a length with a KiB figure.
ALLOWLIST = {
    ("test_fleet_aws.py", "_sent_user_data"): "FakeAWS applying EC2's own limit to what it receives",
    ("test_fleet_aws.py", "test_the_rendered_cloud_init_reaches_ec2_whole"): (
        "that the adapter compresses: the sent bytes are under half of the limit the raw text comes close to"
    ),
    ("test_fleet_aws.py", "test_user_data_over_16k_raw_that_compresses_under_it_is_sent"): (
        "the input is over the raw limit, so the test shows the limit counts the compressed bytes"
    ),
}


def _is_kib(node: ast.expr) -> bool:
    """`N * 1024` anywhere in an arithmetic expression, or a whole-KiB constant."""
    if isinstance(node, ast.BinOp):
        if isinstance(node.op, ast.Mult) and any(
            isinstance(side, ast.Constant) and side.value == 1024 for side in (node.left, node.right)
        ):
            return True
        return _is_kib(node.left) or _is_kib(node.right)
    value = node.value if isinstance(node, ast.Constant) else None
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1024 and value % 1024 == 0


def _is_len(node: ast.expr) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "len"


def _budgets(source: str) -> list[tuple[str | None, int]]:
    """(enclosing function, line) of every comparison of a `len(...)` with a KiB figure."""
    found: list[tuple[str | None, int]] = []

    def visit(node: ast.AST, function: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if isinstance(child, ast.Compare):
                operands = [child.left, *child.comparators]
                if any(_is_len(o) for o in operands) and any(_is_kib(o) for o in operands):
                    found.append((function, child.lineno))
            visit(child, function)

    visit(ast.parse(source), None)
    return found


def _sites() -> dict[tuple[str, str | None], list[int]]:
    sites: dict[tuple[str, str | None], list[int]] = {}
    for path in sorted(TESTS.glob("test_fleet*.py")):
        for function, line in _budgets(path.read_text()):
            sites.setdefault((path.name, function), []).append(line)
    return sites


def test_no_fleet_test_holds_a_cloud_init_to_a_byte_budget_of_its_own():
    offenders = {site: lines for site, lines in _sites().items() if site not in ALLOWLIST}
    assert not offenders, (
        "a length compared with a KiB figure outside the allowlist; if it holds a rendered cloud-init "
        "to a size, it belongs in tests/test_fleet_cloud_init.py's per-provider limit test, else "
        "allowlist it with why:\n  "
        + "\n  ".join(f"{module}:{lines} in {function}()" for (module, function), lines in offenders.items())
    )


def test_the_allowlist_only_names_sites_that_still_exist():
    stale = set(ALLOWLIST) - set(_sites())
    assert not stale, f"no longer compares a length with a KiB figure; drop from ALLOWLIST: {sorted(stale)}"


def test_the_scan_catches_the_raw_budget_this_ticket_removed():
    """Positive: the shape tests/test_fleet_idle_guard.py had before cassini-9rx5.42."""
    before = "def test_fits(tmp_path):\n    text = render()\n    assert len(text.encode()) < 13 * 1024\n"
    assert _budgets(before) == [("test_fits", 3)]


def test_the_scan_passes_the_limit_counted_as_sent():
    """Negative: the shape the per-provider limit test has now."""
    after = (
        "def test_fits(tmp_path):\n"
        "    size, limit = len(aws._compressed(text)), aws._USER_DATA_LIMIT\n"
        "    assert size <= limit - _ROOM\n"
    )
    assert _budgets(after) == []


def test_the_scan_catches_a_budget_spelled_in_bytes_or_on_the_right():
    """Would-be-missed: `13312` rather than `13 * 1024`, a chained
    comparison with the length in the middle, and a budget less a margin."""
    assert _budgets("assert len(t) < 13312\n") == [(None, 1)]
    assert _budgets("assert 0 < len(t) < 16 * 1024 / 2\n") == [(None, 1)]
    assert _budgets("assert len(t) <= 32 * 1024 - 4096\n") == [(None, 1)]
