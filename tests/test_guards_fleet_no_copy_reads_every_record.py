"""Every no-copy route reads every record of a past complete reading (cassini-2i57.37).

docs/architecture/fleet-state.md, "Delete gate": the second no-copy case is
blocked by "any sign of a past complete reading", and "A record can block
the second case and can never enable it". policy.py offers that case by a
verdict's `shortcut`, and the facts that carry those records are a
server's seen-at (`seen_at_label`), a recorded phase that shows a reading
(`phase_shows_a_reading`), and a launch record (`launch_recorded`). Before
cassini-2i57.37 the failed rule read the first and the last only, so a
failed server recorded `active` whose seen-at was lost was offered the
route (tests/test_fleet_hetzner.py,
test_a_failed_create_whose_recorded_phase_shows_a_past_reading_is_copied_first).

The guard: every function of fleet/policy.py that sets a verdict's
`shortcut` reads all three facts. A new rule that offers the route without
one of them fails here.

The provisioning rule (`_decide_unreadable`) reads seen-at and launch
records, not the recorded phase. It is the one exception, held for the
lead's decision: cassini-2i57.37's instruction named the failed rule alone.

AST, not text: a comment or a docstring that names a fact does not count.
"""

from __future__ import annotations

import ast

from tests.package_scan import PKG

_POLICY = PKG / "fleet" / "policy.py"
# The facts that record a past complete reading, read off `ServerFacts`.
_RECORDS = frozenset({"seen_at_label", "phase_shows_a_reading", "launch_recorded"})
# Function -> the records it may leave unread, and why.
_HELD = {
    "_decide_unreadable": (
        frozenset({"phase_shows_a_reading"}),
        "the provisioning rule's route; cassini-2i57.37 named the failed rule alone, the lead decides",
    ),
}


def _offers_the_route(fn: ast.AST) -> bool:
    """Whether `fn` sets a verdict's `shortcut` to anything but False."""
    for node in ast.walk(fn):
        if isinstance(node, ast.keyword) and node.arg == "shortcut":
            if not (isinstance(node.value, ast.Constant) and node.value.value is False):
                return True
    return False


def _read(fn: ast.AST) -> set[str]:
    return {node.attr for node in ast.walk(fn) if isinstance(node, ast.Attribute)}


def _offenders(source: str, held: dict = _HELD) -> list[str]:
    found = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) or not _offers_the_route(fn):
            continue
        missing = _RECORDS - _read(fn) - held.get(fn.name, (frozenset(), ""))[0]
        if missing:
            found.append(f"{fn.name}: {', '.join(sorted(missing))} not read")
    return sorted(found)


def test_every_no_copy_route_in_policy_reads_every_record_of_a_past_reading():
    offenders = _offenders(_POLICY.read_text())
    assert not offenders, (
        "a verdict that may skip the copy must read every record of a past complete reading "
        "(docs/architecture/fleet-state.md, 'Delete gate'):\n  " + "\n  ".join(offenders)
    )


def test_the_held_exception_is_still_an_exception():
    """The held function still offers the route and still leaves its record
    unread: once it reads it, or stops offering the route, drop it from
    _HELD."""
    tree = ast.parse(_POLICY.read_text())
    functions = {fn.name: fn for fn in ast.walk(tree) if isinstance(fn, ast.FunctionDef)}
    for name, (unread, _why) in _HELD.items():
        fn = functions[name]
        assert _offers_the_route(fn), name
        assert unread <= _RECORDS - _read(fn), name


# --- meta-tests -------------------------------------------------------------


def test_meta_a_route_that_skips_the_recorded_phase_is_caught():
    """Positive: the failed rule's shape before cassini-2i57.37."""
    source = (
        "def _decide_down(facts):\n"
        "    shortcut = facts.seen_at_label is None and not facts.launch_recorded\n"
        "    return Verdict(DELETE, shortcut=shortcut)\n"
    )
    assert _offenders(source) == ["_decide_down: phase_shows_a_reading not read"]


def test_meta_a_route_that_reads_every_record_and_one_that_never_offers_it_pass():
    """Negative: every record read, and a verdict whose shortcut is False or
    absent, which offers nothing."""
    source = (
        "def _decide_down(facts):\n"
        "    read = facts.seen_at_label is not None or facts.phase_shows_a_reading\n"
        "    return Verdict(DELETE, shortcut=not read and not facts.launch_recorded)\n"
        "def _keep(facts):\n"
        "    return Verdict(KEEP, shortcut=False)\n"
        "def _idle(facts):\n"
        "    return Verdict(DELETE, archive=True)\n"
    )
    assert _offenders(source) == []


def test_meta_a_record_named_only_in_prose_does_not_count():
    """Would-be-missed: the docstring names the fact, the code never reads it."""
    source = (
        "def _decide_down(facts):\n"
        '    """Blocked by phase_shows_a_reading."""\n'
        "    return Verdict(DELETE, shortcut=facts.seen_at_label is None and not facts.launch_recorded)\n"
    )
    assert _offenders(source) == ["_decide_down: phase_shows_a_reading not read"]
