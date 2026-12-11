"""STRUCTURAL GUARD for cassini-2i57.25: a reading includes the box's run slots; idleness is judged once.

The disease: the fleet decided a machine's capacity and idleness from its run
list alone (`cassini top --once`), never from the box's `.slots`, so a slot
`cassini run` reserved before its sync counted as free, and a deletion's last
reading missed it. The fix reads the slots inside every reading
(probe.with_slots) and has the policy judge "occupied" in one function
(policy.occupied: live runs, reserved slots, held slots). The behaviour is
pinned through the CLI by tests/test_fleet_look_reads_slots.py; these
guards keep the shape that makes a new path inherit it:

1. Every function in the package that turns a `top --once` payload into a
   reading (calls `parse_top_once`) also calls `with_slots`: a new probe
   adapter that reads runs and forgets slots fails here. domain.py, which
   defines the parser, is exempt.
2. In fleet/policy.py, a server's run count (`.live_runs`) is read only by
   `occupied()`: a new rule that tests `facts.live_runs` alone would call a
   server with a reservation idle. `too_small()` reads a created server's
   run count to judge its size, never its idleness (CreatedFacts).
3. The slot listing's functions in slots.py test no existence with
   os.path.exists, lexists, isdir or isfile, which answer False for any
   error: an unsearchable run root then read as a box with nothing taken
   (the coordinator's review). They use os.lstat and catch only the errors
   that mean absent.

AST, not text: a docstring may name either function. Not regex-based, so no
regex-slip case: positive and negative meta-tests suffice.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

_PARSER, _SLOTS = "parse_top_once", "with_slots"
_PARSER_HOME = "fleet/domain.py"
_POLICY = "fleet/policy.py"
_JUDGE = "occupied"
# (module, function) -> why it may read `.live_runs` without occupied().
ALLOWLIST: dict[tuple[str, str], str] = {
    (_POLICY, "too_small"): "a created server's run count says whether its memory is free, not whether it is idle",
}


def _functions(tree: ast.AST) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _calls(fn: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            func = node.func
            names.add(func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else "")
    return names


def _readings_without_slots(root: Path = PKG) -> list[str]:
    """`<module>:<function>` for every function that parses a reading and
    never adds the slots to it."""
    found = []
    for path in modules(root):
        name = rel(path, root)
        if name == _PARSER_HOME:
            continue
        for fn in _functions(ast.parse(path.read_text())):
            calls = _calls(fn)
            if _PARSER in calls and _SLOTS not in calls:
                found.append(f"{name}:{fn.name}")
    return sorted(found)


def _run_counts_outside_the_judge(root: Path = PKG) -> list[str]:
    """`<function>:<line>` for every `.live_runs` read in fleet/policy.py
    outside occupied() and the allowlist."""
    path = root / _POLICY
    if not path.exists():
        return []
    found = []
    for fn in _functions(ast.parse(path.read_text())):
        if fn.name == _JUDGE or (_POLICY, fn.name) in ALLOWLIST:
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute) and node.attr == "live_runs" and isinstance(node.ctx, ast.Load):
                found.append(f"{fn.name}:{node.lineno}")
    return sorted(found)


def test_every_reading_of_a_machines_runs_also_reads_its_slots():
    offenders = _readings_without_slots()
    assert not offenders, (
        f"{offenders} turn a `cassini top --once` payload into a reading without the box's run slots: "
        "call probe.with_slots on it, or a reserved slot reads as free there (cassini-2i57.25)"
    )


def test_the_policy_reads_a_servers_runs_only_through_occupied():
    offenders = _run_counts_outside_the_judge()
    assert not offenders, (
        f"fleet/policy.py reads .live_runs in {offenders}: ask occupied(facts), which counts the run slots "
        "reserved and held too, or a server with a reservation reads idle (cassini-2i57.25)"
    )


# The listing's own functions, and the existence tests that answer False for
# any error, an unsearchable directory included (the review of
# cassini-2i57.25): one of them in the listing reads "cannot tell" as
# "nothing there". os.lstat, catching only the errors that mean absent, is
# the listing's form.
_LISTING_FUNCTIONS = {"listing", "_listed_reservation", "_holder"}
_ERROR_BLIND = {"exists", "lexists", "isdir", "isfile"}


def _error_blind_tests(root: Path = PKG) -> list[str]:
    """`<function>:<line>` for every os.path existence test in the slot
    listing's functions in slots.py."""
    path = root / "slots.py"
    if not path.exists():
        return []
    found = []
    for fn in _functions(ast.parse(path.read_text())):
        if fn.name not in _LISTING_FUNCTIONS:
            continue
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _ERROR_BLIND:
                found.append(f"{fn.name}:{node.lineno}")
    return sorted(found)


def test_the_slot_listing_never_reads_an_error_as_absent():
    offenders = _error_blind_tests()
    assert not offenders, (
        f"slots.py's listing tests existence with os.path in {offenders}: that answers False for an "
        "unsearchable directory too, and a box nobody could read then has nothing taken. Use os.lstat and "
        "catch only FileNotFoundError and NotADirectoryError (cassini-2i57.25)"
    )


def test_every_allowlisted_function_still_exists():
    tree = ast.parse((PKG / _POLICY).read_text())
    names = {fn.name for fn in _functions(tree)}
    stale = sorted(f"{module}:{function}" for module, function in ALLOWLIST if function not in names)
    assert not stale, f"remove {stale} from the allowlist"


# --- The guards' own cases ------------------------------------------------------


def test_a_probe_that_parses_a_reading_without_its_slots_is_found(tmp_path):
    root = plant(
        tmp_path,
        {
            "fleet/__init__.py": "",
            "fleet/newprobe.py": "def observe(m):\n    return parse_top_once(read(m))\n",
            "fleet/goodprobe.py": "def observe(m):\n    return with_slots(m, parse_top_once(read(m)))\n",
            "fleet/domain.py": "def parse_top_once(p):\n    return _observation(p)\n",
        },
    )

    assert _readings_without_slots(root) == ["fleet/newprobe.py:observe"]


def test_a_reading_with_its_slots_is_not_found(tmp_path):
    root = plant(
        tmp_path,
        {"fleet/probe.py": "def observe(m):\n    reading = parse_top_once(x)\n    return with_slots(m, reading)\n"},
    )

    assert _readings_without_slots(root) == []


def test_a_rule_that_reads_live_runs_alone_is_found_and_occupied_is_not(tmp_path):
    root = plant(
        tmp_path,
        {
            _POLICY: (
                "def occupied(facts):\n    return facts.live_runs or facts.reserved\n\n"
                "def new_rule(facts):\n    if not facts.live_runs:\n        return 'idle'\n\n"
                "def too_small(server):\n    return not server.live_runs\n"
            )
        },
    )

    assert _run_counts_outside_the_judge(root) == ["new_rule:5"]


def test_an_existence_test_in_the_listing_is_found_and_one_elsewhere_or_an_lstat_is_not(tmp_path):
    root = plant(
        tmp_path,
        {
            "slots.py": (
                "import os\n\n"
                "def listing(base):\n    if not os.path.lexists(base):\n        return ()\n\n"
                "def _listed_reservation(base, i):\n    os.lstat(base)\n\n"
                "def provision(base):\n    return os.path.exists(base)\n"
            )
        },
    )

    assert _error_blind_tests(root) == ["listing:4"]
