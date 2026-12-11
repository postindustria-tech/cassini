"""A placed full run starts with its machine's sizing, not the box's (cassini-9rx5.13).

`box_defaults()` (cassini/runenv.py, cassini-2i57.10; main.py's
`_run_hot_env_defaults` before it) is salesagent's box profile, sized for
worker-a-vm. Forwarded to every full run whatever machine placement chose, it
put BDD_XDIST_N=16 and E2E_WORKERS=8 on a 30 GB server. `runenv.choose()`
is the one place that chooses between it and the chosen machine's `env` table
from the fleet configuration.

AST over cassini/*.py, the shape test_guards_full_run_launch_asks_the_fleet.py
uses. Three rules:

1. Only `choose` calls `box_defaults`. A second caller would forward the box
   profile without asking which machine the run is on, or how much memory it
   has: the chooser applies it only at run_all_tests.sh's 86 GB high tier
   (cassini-9rx5.19), and that check lives nowhere else.
2. A function that places a run (`_place_on_fleet(...)`) builds its variables
   with `choose(...)`, so the env placement returned is used.
3. That function also asks `_machine_type_entry(...)` (cassini-9rx5.32), so
   the profile's measured values for the chosen machine's type reach the
   chooser: a placed run that passed None there would start a c7a.24xlarge
   with the box's sizing again, and mypy cannot tell None from a lookup.

The behaviour, one case per row of the precedence, is
tests/test_run_variables.py's, through `cassini run`.
"""

from __future__ import annotations

import ast
import textwrap

from tests.package_scan import modules, rel

BOX_DEFAULTS = "box_defaults"
CHOOSER = "choose"
PLACER = "_place_on_fleet"
TYPE_LOOKUP = "_machine_type_entry"


def _calls(node: ast.AST, name: str) -> bool:
    """Whether `node` calls `name`, bare or as an attribute (`main.name(...)`)."""
    for n in ast.walk(node):
        if not isinstance(n, ast.Call):
            continue
        func = n.func
        if (isinstance(func, ast.Name) and func.id == name) or (isinstance(func, ast.Attribute) and func.attr == name):
            return True
    return False


def _functions(source: str) -> list[ast.FunctionDef]:
    return [fn for fn in ast.walk(ast.parse(source)) if isinstance(fn, ast.FunctionDef)]


def _box_default_callers(source: str) -> set[str]:
    return {fn.name for fn in _functions(source) if fn.name != CHOOSER and _calls(fn, BOX_DEFAULTS)}


def _placers_ignoring_the_machine(source: str) -> set[str]:
    return {fn.name for fn in _functions(source) if _calls(fn, PLACER) and not _calls(fn, CHOOSER)}


def _placers_ignoring_the_type(source: str) -> set[str]:
    return {fn.name for fn in _functions(source) if _calls(fn, PLACER) and not _calls(fn, TYPE_LOOKUP)}


def _sources() -> dict[str, str]:
    return {rel(p): p.read_text() for p in modules()}


def test_only_the_chooser_forwards_the_box_defaults():
    offenders = {f"{name}:{fn}" for name, src in _sources().items() for fn in _box_default_callers(src)}
    assert not offenders, (
        f"{sorted(offenders)} call {BOX_DEFAULTS}() directly: call "
        f"{CHOOSER}(args, exported=..., machine_env=..., type_env=..., mem_total_gb=...) "
        "so a run placed on a machine with an env table starts with that table."
    )


def test_every_placed_run_builds_its_defaults_from_the_chosen_machine():
    offenders = {f"{name}:{fn}" for name, src in _sources().items() for fn in _placers_ignoring_the_machine(src)}
    assert not offenders, (
        f"{sorted(offenders)} place a run with {PLACER}() but never call {CHOOSER}(): "
        "pass the env it returns to it, or the run starts with the box's sizing."
    )


def test_every_placed_run_asks_for_its_machine_types_measured_values():
    offenders = {f"{name}:{fn}" for name, src in _sources().items() for fn in _placers_ignoring_the_type(src)}
    assert not offenders, (
        f"{sorted(offenders)} place a run with {PLACER}() but never call {TYPE_LOOKUP}(): "
        "pass what it returns to the chooser, or the run ignores the profile's measured values for its type."
    )


def test_the_detector_flags_a_second_caller_of_the_box_defaults():
    source = textwrap.dedent(
        """
        def a_new_entry_point(args):
            return {**box_defaults(args)}

        def another(args):
            return runenv.box_defaults(args)
        """
    )
    assert _box_default_callers(source) == {"a_new_entry_point", "another"}


def test_the_detector_flags_a_placed_run_that_drops_the_machine_env():
    source = textwrap.dedent(
        """
        def run():
            _place_on_fleet(wid, prof, 0, attach_only=False)
            forward = runenv.box_defaults(args)
        """
    )
    assert _placers_ignoring_the_machine(source) == {"run"}


def test_the_detector_flags_a_placed_run_that_skips_the_type_lookup():
    """The would-be-missed variant: the chooser IS called (rule 2 passes),
    with None where the type's values belong."""
    source = textwrap.dedent(
        """
        def run():
            placement = main._place_on_fleet(wid, prof, 0, attach_only=False)
            forward = runenv.choose(args, exported={}, machine_env=placement.env, type_env=None,
                                    mem_total_gb=placement.mem_total_gb).env
        """
    )
    assert _placers_ignoring_the_machine(source) == set()
    assert _placers_ignoring_the_type(source) == {"run"}


def test_the_detector_passes_the_chooser_and_a_run_that_uses_it():
    source = textwrap.dedent(
        """
        def choose(args, *, exported, machine_env, type_env, mem_total_gb):
            base = {} if machine_env else (box_defaults(args) if mem_total_gb >= 86 else {})
            return {**base, **(type_env or {}), **machine_env, **exported}

        def run():
            placement = _place_on_fleet(wid, prof, 0, attach_only=False)
            typed = _machine_type_entry(prof, placement)
            forward = runenv.choose(args, exported={}, machine_env=placement.env, type_env=typed,
                                    mem_total_gb=placement.mem_total_gb)
        """
    )
    assert _box_default_callers(source) == set()
    assert _placers_ignoring_the_machine(source) == set()
    assert _placers_ignoring_the_type(source) == set()
