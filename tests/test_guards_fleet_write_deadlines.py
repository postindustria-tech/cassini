"""A write the fleet waits on is judged in one place, and a builder by the longest budget (cassini-2i57.27).

Two waits once had no deadline, and one fallback the wrong one:

- An image left being written by a bake that stopped, and a disk snapshot
  being written, had no deadline: the image was never deleted or reported,
  and a server could wait on the snapshot for ever. Their deadlines read
  `policy.writing`, which is the provider's own word for it, set by each
  adapter (`CloudImage.writing`: EC2's `pending`, Hetzner's `creating`).
  The first fix inferred it from "neither ready nor failed", and so aged
  out a disabled or `transient` AMI and an `unavailable` Hetzner snapshot,
  and deleted them (cassini-2i57.27's review). A new
  `not x.ready and not x.failed` in the fleet is that inference again.
- A builder whose `cassini.deadline` could not be read was judged by a
  budget its caller chose: the sweep the default bake's, the bake its own.
  Both were shorter than a bake given a longer `--timeout-minutes` owns its
  builder. `policy.stale_builder` now falls back to `policy.LONGEST_BAKE`,
  the budget at the 300-minute ceiling, takes no budget, and caps a
  readable deadline there too. A new call of `builder_budget()` is the way
  such a judge would come back.

The behaviour is pinned through the CLI by tests/test_fleet_bake.py,
tests/test_fleet_snapshot.py and tests/test_fleet_sweep.py. This guard keeps
a new site from re-creating either.

AST, not text: a docstring may say either freely.
"""

from __future__ import annotations

import ast

from tests.package_scan import PKG, modules, plant, rel

# (module, enclosing function) -> why it calls builder_budget().
BUDGET_CALLS = {
    ("fleet/policy.py", "<module>"): "LONGEST_BAKE, the budget at the 300-minute ceiling",
    ("fleet/bake.py", "plan"): "the bake's own cassini.deadline label, from its own --timeout-minutes",
}

# (module, enclosing function) -> why it reads "neither ready nor failed",
# though that never means being written.
WRITING_STATED = {
    ("fleet/render.py", "_blocked"): (
        "renders a server's wait on its snapshot: policy.snapshot_cover keeps the server while a snapshot is "
        "neither ready nor failed, whatever else it is; no deadline is decided here"
    ),
}


def _functions(tree: ast.AST) -> dict[ast.AST, str]:
    """Each node of `tree` -> the name of its innermost enclosing function,
    `<module>` outside any."""
    owner: dict[ast.AST, str] = {}

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            owner[child] = name
            visit(child, name)

    visit(tree, "<module>")
    return owner


def _budget_calls(source: str) -> list[tuple[str, int]]:
    """(enclosing function, line) of every call of builder_budget, by a bare
    name or as an attribute."""
    tree = ast.parse(source)
    owner = _functions(tree)
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
        if name == "builder_budget":
            found.append((owner[node], node.lineno))
    return sorted(found, key=lambda site: site[1])


def _negated(node: ast.AST, attr: str) -> bool:
    return (
        isinstance(node, ast.UnaryOp)
        and isinstance(node.op, ast.Not)
        and isinstance(node.operand, ast.Attribute)
        and node.operand.attr == attr
    )


def _writing_stated(source: str) -> list[tuple[str, int]]:
    """(enclosing function, line) of every `and` that holds both
    `not <x>.ready` and `not <x>.failed`, in either order, among any others."""
    tree = ast.parse(source)
    owner = _functions(tree)
    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.BoolOp) and isinstance(node.op, ast.And)):
            continue
        if any(_negated(v, "ready") for v in node.values) and any(_negated(v, "failed") for v in node.values):
            found.append((owner[node], node.lineno))
    return sorted(found, key=lambda site: site[1])


def _sites(scan, root=PKG) -> dict[tuple[str, str], list[int]]:
    sites: dict[tuple[str, str], list[int]] = {}
    for path in modules(root):
        for function, line in scan(path.read_text()):
            sites.setdefault((rel(path, root), function), []).append(line)
    return sites


def test_builder_budget_is_called_only_where_a_bake_states_its_own_or_the_longest():
    offenders = {site: lines for site, lines in _sites(_budget_calls).items() if site not in BUDGET_CALLS}
    assert not offenders, (
        "a builder_budget() call outside the allowlist; a builder with no readable deadline is judged by "
        "policy.LONGEST_BAKE inside policy.stale_builder, never by a caller's budget, else allowlist it with why:\n  "
        + "\n  ".join(f"{module}:{lines} in {function}()" for (module, function), lines in offenders.items())
    )


def test_being_written_is_never_inferred_from_neither_ready_nor_failed():
    offenders = {site: lines for site, lines in _sites(_writing_stated).items() if site not in WRITING_STATED}
    assert not offenders, (
        "`not x.ready and not x.failed` outside the allowlist; being written is the provider's own state, "
        "read as policy.writing (CloudImage.writing), else allowlist it with why:\n  "
        + "\n  ".join(f"{module}:{lines} in {function}()" for (module, function), lines in offenders.items())
    )


def test_the_allowlists_only_name_sites_that_still_exist():
    stale = (set(BUDGET_CALLS) - set(_sites(_budget_calls))) | (set(WRITING_STATED) - set(_sites(_writing_stated)))
    assert not stale, f"no longer such a site; drop it from its allowlist: {sorted(stale)}"


def test_the_budget_scan_catches_a_caller_that_picks_a_budget():
    """Positive: the sweep's call before cassini-2i57.27, as an attribute,
    and a bare name at module level."""
    before = (
        "def sweep(server, now):\n    return stale(server, now, policy.builder_budget())\nB = builder_budget(3600)\n"
    )
    assert _budget_calls(before) == [("sweep", 2), ("<module>", 3)]


def test_the_budget_scan_passes_a_reference_and_the_longest():
    """Negative: the name referenced without a call, in a string, and the
    constant the judge reads."""
    after = (
        "f = policy.builder_budget\ntext = 'builder_budget()'\ndef judge(now):\n    return now > policy.LONGEST_BAKE\n"
    )
    assert _budget_calls(after) == []


def test_the_writing_scan_catches_either_order_inside_a_longer_test():
    """Positive, and would-be-missed: the two negations in the other order,
    and among other operands, as a filter would write them."""
    source = (
        "def wait(i):\n"
        "    return not i.ready and not i.failed\n"
        "def keep(images):\n"
        "    return [i for i in images if i.labels and not i.failed and not i.ready]\n"
    )
    assert _writing_stated(source) == [("wait", 2), ("keep", 4)]


def test_the_writing_scan_passes_one_negation_and_the_one_statement():
    """Negative: `ready` alone, `ready or failed`, and a call of policy.writing."""
    source = (
        "def a(i):\n    return not i.ready\n"
        "def b(i):\n    return i.ready or i.failed\n"
        "def c(i):\n    return policy.writing(i) and i.labels\n"
    )
    assert _writing_stated(source) == []


def test_the_scans_read_every_level_of_the_package(tmp_path):
    """A subpackage is read too, and named by its path inside the package."""
    root = plant(
        tmp_path,
        {
            "fleet/azure/bake.py": "def wait(i):\n    return not i.ready and not i.failed\n",
            "fleet/azure/sweep.py": "def sweep(s, now):\n    return stale(s, now, builder_budget())\n",
        },
    )
    assert _sites(_writing_stated, root) == {("fleet/azure/bake.py", "wait"): [2]}
    assert _sites(_budget_calls, root) == {("fleet/azure/sweep.py", "sweep"): [2]}
