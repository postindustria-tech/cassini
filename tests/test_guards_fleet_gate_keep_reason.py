"""A keep's reason is the delete gate's own, never a caller's guess (cassini-2i57.50).

Before this, gate.Kept carried a sentence and no code, so reconcile's
_gated and _killed, the sweep and the bake each stamped every keep
`read-again`: an intent conflict, a fence another operation held and a
server no longer listed all read as a re-judgement to an agent switching on
`reason`. The fix gives gate.Kept a required reason, and every keep names
its own where the gate makes it.

Two guards hold it:

- `read-again` is given only where a fresh verdict is judged: the gate's
  last reading and its judges, the builder gate, and an image read again
  before its delete. A comparison with it gives no cause, so kill's test of
  whether a keep came from a reading may sit anywhere. A caller that gives
  it anywhere else is guessing a keep's cause again,
  whether it spells it `Reason.READ_AGAIN`, `outcome.Reason.READ_AGAIN`, a
  bare imported `READ_AGAIN`, or the literal `"read-again"`, which a str
  enum accepts as well.
- gate.Kept's and gate.Unrecorded's `reason` have no default, so no keep is
  built without one.
"""

from __future__ import annotations

import ast
import dataclasses
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

FLEET = "fleet/"
# Where the code is defined.
DEFINED = "fleet/outcome.py"
READ_AGAIN = "READ_AGAIN"
WORD = "read-again"

# Each function that may give read-again, and the fresh verdict judged there.
JUDGED = {
    ("fleet/gate.py", "control_expiry"): "fresh canonical controller observation no longer expires the instance",
    ("fleet/gate.py", "_finish"): "the last reading, under the fence, finds a run slot taken",
    ("fleet/gate.py", "judge"): "reconcile's fresh verdict no longer deletes by the rule",
    ("fleet/gate.py", "delete_builder"): "a builder a bake may own again, listed again",
    ("fleet/reconcile.py", "_retire_image"): "an image a fresh verdict keeps, listed again",
}


def _named(node: ast.AST) -> bool:
    """`node` names read-again: the member through any attribute chain, a
    bare imported name, or the code's own string."""
    if isinstance(node, ast.Attribute):
        return node.attr == READ_AGAIN
    if isinstance(node, ast.Name):
        return node.id == READ_AGAIN
    return isinstance(node, ast.Constant) and node.value == WORD


def _uses(path: Path) -> list[tuple[str, int]]:
    """(the innermost function, line) of each place `path` gives read-again,
    the module level being `<module>`. A comparison with it gives nothing,
    and is not one."""
    tree = ast.parse(path.read_text())
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Compare):
                continue
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if _named(child):
                found.append((function, child.lineno))
            visit(child, inner)

    visit(tree, "<module>")
    return found


def _guessed(root: Path = PKG) -> list[str]:
    """Every place a fleet module under `root` gives read-again outside the
    functions that judge a fresh verdict."""
    stray = []
    for mod in modules(root):
        name = rel(mod, root)
        if not name.startswith(FLEET) or name == DEFINED:
            continue
        stray += [f"{name}:{line} in {function}" for function, line in _uses(mod) if (name, function) not in JUDGED]
    return stray


def test_read_again_is_given_only_where_a_fresh_verdict_is_judged():
    stray = _guessed()
    assert not stray, f"{stray} give read-again: give the keep the gate's own reason (gate.Kept.reason)"


def test_every_function_allowed_to_give_read_again_exists_and_gives_it():
    """An exemption for a function that is gone, or no longer judges a
    fresh verdict, would exempt the next function given its name."""
    used = {(rel(mod), function) for mod in modules() for function, _ in _uses(mod)}
    stale = sorted(f"{module}::{function}" for module, function in JUDGED if (module, function) not in used)
    assert not stale, f"these no longer give read-again, so delete their exemption: {stale}"


def test_the_scan_catches_every_spelling_in_the_fleet_and_nothing_else(tmp_path):
    """Positive: Reason.READ_AGAIN, outcome.Reason.READ_AGAIN, a bare
    imported READ_AGAIN, and the literal "read-again", the one a name-only
    scan would miss, each given by a caller; and _killed giving it, as it
    did before cassini-2i57.50. Negative: the functions that judge a fresh
    verdict, a comparison with it, outcome.py's definition, a module outside
    the fleet, and prose that mentions read-again."""
    root = plant(
        tmp_path,
        {
            "fleet/reconcile.py": (
                "def _gated(said):\n    return outcome.kept(said.why, Reason.READ_AGAIN)\n"
                "def _sweep(said):\n    return outcome.kept(said.why, outcome.Reason.READ_AGAIN)\n"
                "def _retire_image(judgment):\n    return outcome.kept(judgment.why, Reason.READ_AGAIN)\n"
            ),
            "fleet/bake.py": (
                "from cassini.fleet.outcome import READ_AGAIN\n"
                "def _delete_builder(said):\n    return outcome.kept(said.why, READ_AGAIN)\n"
            ),
            "fleet/sweep.py": 'def swept(said):\n    return outcome.kept(said.why, "read-again")\n',
            "fleet/cli.py": (
                "def _killed(said):\n    return outcome.refused(said.why, Reason.READ_AGAIN)\n"
                "def _read(said):\n    return said.reason is Reason.READ_AGAIN or said.reason == 'read-again'\n"
            ),
            "fleet/gate.py": "def judge(view, at):\n    return Kept('why', Reason.READ_AGAIN)\n",
            "fleet/outcome.py": 'class Reason:\n    READ_AGAIN = "read-again"\n',
            "main.py": "x = Reason.READ_AGAIN\n",
            "fleet/render.py": '"""A keep the gate read again says read-again as its reason."""\n',
        },
    )
    assert sorted(_guessed(root)) == [
        "fleet/bake.py:3 in _delete_builder",
        "fleet/cli.py:2 in _killed",
        "fleet/reconcile.py:2 in _gated",
        "fleet/reconcile.py:4 in _sweep",
        "fleet/sweep.py:2 in swept",
    ]


# --- a keep is never built without its reason ------------------------------------------


def _defaulted(record: type, field: str) -> bool:
    """Whether `record`'s `field` has a default, so it can be built without one."""
    [found] = [f for f in dataclasses.fields(record) if f.name == field]
    return found.default is not dataclasses.MISSING or found.default_factory is not dataclasses.MISSING


def test_a_gate_keep_and_an_unrecorded_intent_are_never_built_without_a_reason():
    from cassini.fleet import gate

    defaulted = [r.__qualname__ for r in (gate.Kept, gate.Unrecorded) if _defaulted(r, "reason")]
    assert not defaulted, f"{defaulted} default their reason: a keep would be built without its cause"


def test_the_default_check_tells_a_required_field_from_a_defaulted_one():
    @dataclasses.dataclass(frozen=True)
    class Required:
        why: str
        reason: str

    @dataclasses.dataclass(frozen=True)
    class Defaulted:
        why: str
        reason: str | None = None

    @dataclasses.dataclass(frozen=True)
    class Factory:
        why: str
        reason: str = dataclasses.field(default_factory=str)

    assert [_defaulted(r, "reason") for r in (Required, Defaulted, Factory)] == [False, True, True]
