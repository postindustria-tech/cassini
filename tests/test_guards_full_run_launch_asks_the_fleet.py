"""Every client-side FULL-run launch asks the fleet where to go first (cassini-9rx5.2).

`cassini run` is placed on the fleet: `_place_on_fleet()` sets the host for
the process before the ATTACH check, the sync, and the launch read it. A
second full-run entry point added later, launching with `kind=Kind.RUN` and
never asking, would put every run it starts on whatever REMOTE_TEST_HOST
defaults to while a fleet machine sat idle, and nothing would say so.

cassini-2i57.59 widened the question: a run its caller pinned with
REMOTE_TEST_HOST is not placed, and a launcher that never asked
`_pinned_on_fleet()` launched it with no limit, so the box's cap alone
admitted it beside a placed run on a machine whose limit is one. Asking the
fleet is now both calls: where an unpinned run goes, and the limit of the
fleet machine a caller pinned.

AST over main.py, the shape the sibling guard
(test_guards_full_run_carries_box_facts.py) already uses: a function that
calls `launch_mod.launch(kind=labels.Kind.RUN, ...)` must also call
`_place_on_fleet(...)` and `_pinned_on_fleet(...)`, unless ALLOWLIST says why
its host is already chosen.
The launch moved from lifecycle.py into launch.py (cassini-ry7g.2), and main.py
imports that module as `launch_mod`, so the detector reads the call under each
name it has had; read under the old name only, it found no launch in main.py
at all and every test here passed with nothing checked.
Slices (`kind=labels.Kind.TEST`) are out of scope by design
(docs/architecture/fleet.md, "Goals": `cassini test` keeps its single host).
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

MAIN_PY = Path(__file__).resolve().parent.parent / "cassini" / "main.py"

# function name -> why its full-run launch does not ask the fleet.
ALLOWLIST = {
    "start_run_cmd": (
        "`cassini start-run` launches where its caller already synced the tree: "
        'bin/salesagent-remote-run resolves HOST="$(cassini host)", rsyncs there, then calls it. '
        "Placing here would launch on a machine the tree was never synced to. Nor does it carry a pinned "
        "fleet machine's limit (cassini-2i57.59): the wrapper is not `cassini run`, which the owner's "
        "decision names, so its supervisor is admitted against the box's cap."
    ),
}


# What a full-run launcher asks the fleet: where an unpinned run goes, and
# the limit of the fleet machine its caller pinned (cassini-2i57.59).
ASKS = ("_place_on_fleet", "_pinned_on_fleet")


# The modules `launch()` is called through: launch.py, as main.py imports it
# and by its own name, and lifecycle.py, where it lived before cassini-ry7g.2.
LAUNCH_MODULES = frozenset({"launch_mod", "launch", "lifecycle"})


def _is_full_run_launch(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr == "launch"):
        return False
    if not (isinstance(func.value, ast.Name) and func.value.id in LAUNCH_MODULES):
        return False
    kind = next((kw.value for kw in node.keywords if kw.arg == "kind"), None)
    return isinstance(kind, ast.Attribute) and kind.attr == "RUN"


def _calls(node: ast.AST, name: str) -> bool:
    return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == name for n in ast.walk(node))


def _full_run_launchers(source: str) -> dict[str, ast.FunctionDef]:
    """Functions that launch a full run, by name."""
    return {
        fn.name: fn
        for fn in ast.walk(ast.parse(source))
        if isinstance(fn, ast.FunctionDef) and any(_is_full_run_launch(n) for n in ast.walk(fn))
    }


def _unplaced_full_run_launchers(source: str) -> set[str]:
    """Names of functions that launch a full run without asking the fleet
    each of ASKS."""
    return {name for name, fn in _full_run_launchers(source).items() if not all(_calls(fn, ask) for ask in ASKS)}


def test_every_full_run_launch_in_main_asks_the_fleet():
    offenders = _unplaced_full_run_launchers(MAIN_PY.read_text()) - set(ALLOWLIST)
    assert not offenders, (
        f"cassini/main.py: {sorted(offenders)} launch a full run without {' and '.join(ASKS)}(): "
        "call _place_on_fleet() before the first runtime.host() read and _pinned_on_fleet() when it placed "
        "nothing, or add an ALLOWLIST entry saying who chose the host."
    )


def test_the_detector_reads_main_pys_full_run_launches():
    """Not vacuous: `cassini run` launches a full run in main.py and asks the
    fleet first, so the detector must find it, or it no longer reads the
    launch call main.py actually writes."""
    launchers = _full_run_launchers(MAIN_PY.read_text())
    placed = set(launchers) - _unplaced_full_run_launchers(MAIN_PY.read_text())
    assert "run" in placed, (
        f"the detector found full-run launches only in {sorted(launchers)} of cassini/main.py, none of them "
        "`run`: teach _is_full_run_launch() the name main.py calls launch() through."
    )


def test_the_allowlist_only_shrinks():
    """An entry whose function no longer launches unplaced must go."""
    still_unplaced = _unplaced_full_run_launchers(MAIN_PY.read_text())
    stale = set(ALLOWLIST) - still_unplaced
    assert not stale, f"ALLOWLIST entries {sorted(stale)} no longer launch an unplaced full run; remove them."


def test_the_detector_flags_a_full_run_launch_that_never_asks():
    source = textwrap.dedent(
        """
        def a_new_entry_point():
            return lifecycle.launch(kind=labels.Kind.RUN, wid=wid, box=None)
        """
    )
    assert _unplaced_full_run_launchers(source) == {"a_new_entry_point"}


def test_the_detector_flags_a_full_run_launch_through_launch_py_that_never_asks():
    source = textwrap.dedent(
        """
        def a_new_entry_point():
            return launch_mod.launch(observer, mutator, kind=labels.Kind.RUN, wid=wid, box=None)

        def another_entry_point():
            return launch.launch(observer, mutator, kind=labels.Kind.RUN, wid=wid, box=None)
        """
    )
    assert _unplaced_full_run_launchers(source) == {"a_new_entry_point", "another_entry_point"}


def test_the_detector_flags_a_placed_launch_that_never_asks_a_pinned_machines_limit():
    """cassini-2i57.59: placed, but a run its caller pinned would launch with
    no limit."""
    source = textwrap.dedent(
        """
        def placed_only():
            _place_on_fleet(wid, prof, 0, attach_only=False)
            return launch_mod.launch(observer, mutator, kind=labels.Kind.RUN, wid=wid, box=None)
        """
    )
    assert _unplaced_full_run_launchers(source) == {"placed_only"}


def test_the_detector_passes_a_placed_launch_and_a_slice():
    source = textwrap.dedent(
        """
        def run():
            placement = _place_on_fleet(wid, prof, 0, attach_only=False)
            pinned = _pinned_on_fleet() if placement is None else None
            return lifecycle.launch(kind=labels.Kind.RUN, wid=wid, box=None)

        def test():
            return lifecycle.launch(kind=labels.Kind.TEST, wid=wid, box=None)

        def placed_run():
            _place_on_fleet(wid, prof, 0, attach_only=False)
            _pinned_on_fleet()
            return launch_mod.launch(observer, mutator, kind=labels.Kind.RUN, wid=wid, box=None)

        def slice():
            return launch_mod.launch(observer, mutator, kind=labels.Kind.TEST, wid=wid, box=None)
        """
    )
    assert _unplaced_full_run_launchers(source) == set()
