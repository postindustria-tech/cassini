"""STRUCTURAL GUARD for cassini-7950's disease: a SECOND place that spells the
FULL/SLICE kind rendering.

`labels.Kind` is `run`/`test` on the wire; every operator-facing surface renders
those as FULL/SLICE, because "run" and "test" read as internal jargon for what is
actually the difference between the whole suite and one slice of it. That mapping
was written out by hand TWICE in top.py -- `_phase_cell`'s STATE text and
`history_table`'s KIND cell -- with two different unknown sentinels, and the
reported incident is what a divergence there costs: a cleanup summary counted a
`cassini test` slice and a full `cassini run` as two indistinguishable "runs", so
one worktree read as two 16-container compose stacks racing when only one ever
existed.

`top.kind_label()` is now the one renderer. This guard makes a third copy fail to
exist rather than fail a review: the string literals "FULL" and "SLICE" may only
appear inside that function.

AST-based, not regex: the disease has several syntactic forms (a dict lookup, an
if/elif chain, a ternary, an f-string branch) that a single regex over source text
would have to enumerate, and the one thing they all share is the literal itself.
Walking for `ast.Constant` values equal to "FULL"/"SLICE" catches every form and
cannot be slipped by whitespace, quoting or line breaks. Because it is not
regex-based there is no regex-slip case to pin -- positive and negative
meta-tests suffice, the same reasoning
tests/test_guards_test_run_follow_daemon_refused_wrapped.py gives for its own
AST guard.

Prose is untouched: a docstring or comment saying "FULL RUN" is a sentence, not a
constant, and never compares equal to the bare word.

ALLOWLIST may only SHRINK, the same ratchet every other guard in this suite uses.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, rel

# The rendered words. Exactly these, as whole string constants -- "a FULL run"
# in prose is not one of them.
_KIND_WORDS = {"FULL", "SLICE"}

# The ONE sanctioned renderer: `top.kind_label`. Named as (filename, function)
# rather than by line, so the function may move within its file freely.
_RENDERER = ("top.py", "kind_label")

# (filename, function name) -> reason. Empty apart from the renderer itself.
ALLOWLIST: dict[tuple[str, str], str] = {}


def _enclosing_functions(tree: ast.AST) -> dict[int, str]:
    """node id -> the name of the innermost function containing it.

    Built by walking each function's own subtree rather than by tracking a
    parent chain, so a nested helper attributes to itself and not to its
    enclosing definition.
    """
    owner: dict[int, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for sub in ast.walk(node):
                owner[id(sub)] = node.name
    return owner


def kind_word_literals(source: str, filename: str = "probe.py") -> list[tuple[str, int]]:
    """(function name, line) for every bare "FULL"/"SLICE" string constant that
    is NOT inside the sanctioned renderer.

    A module-level occurrence (outside any function) is reported under "" -- it
    is still a second spelling, and giving it an empty owner keeps it
    unallowlistable by function name, which is deliberate.
    """
    tree = ast.parse(source, filename=filename)
    owner = _enclosing_functions(tree)
    out: list[tuple[str, int]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or node.value not in _KIND_WORDS:
            continue
        fn = owner.get(id(node), "")
        if (filename, fn) == _RENDERER:
            continue
        out.append((fn, node.lineno))
    # Source order. `ast.walk` is breadth-first, so an unsorted list reports two
    # offenders in the same function in whichever order the tree happened to
    # yield them -- a failure message that reads differently between runs is one
    # nobody trusts.
    return sorted(out, key=lambda pair: (pair[1], pair[0]))


def _offenders(path: Path) -> list[tuple[str, int]]:
    return [
        (fn, ln)
        for fn, ln in kind_word_literals(path.read_text(), filename=rel(path))
        if (rel(path), fn) not in ALLOWLIST
    ]


def test_only_kind_label_spells_full_or_slice():
    offenders: dict[str, list[tuple[str, int]]] = {}
    for path in modules():
        found = _offenders(path)
        if found:
            offenders[rel(path)] = found
    assert offenders == {}, (
        f"{offenders} spell the FULL/SLICE kind rendering outside cassini/top.py's "
        "kind_label() -- cassini-7950's disease: two copies of one mapping is how a live "
        "table, a history table and a cleanup summary come to describe the same run with "
        "different words. Call top.kind_label(kind) (or top.kind_from_workdir_label(workdir) "
        "when all you hold is a workdir), or add an ALLOWLIST entry here explaining why this "
        "site genuinely needs its own spelling."
    )


def test_the_sanctioned_renderer_actually_still_spells_them():
    """A guard whose one exemption has gone empty is a guard that stopped
    matching. If kind_label() no longer contains the words, this whole file is a
    no-op that keeps passing."""
    source = (PKG / "top.py").read_text()
    tree = ast.parse(source)
    owner = _enclosing_functions(tree)
    inside = {
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value in _KIND_WORDS and owner.get(id(node)) == "kind_label"
    }
    assert inside == _KIND_WORDS, f"top.kind_label() no longer spells both kind words: {inside}"


def test_the_allowlist_only_shrinks():
    """A stale entry documents debt already repaid -- the same ratchet every
    other guard's ALLOWLIST in this suite enforces."""
    for filename, fn in ALLOWLIST:
        found = {f for f, _ln in kind_word_literals((PKG / filename).read_text(), filename=filename)}
        assert fn in found, f"{filename}::{fn} is allowlisted but no longer offends -- remove the stale entry."


class TestTheGuardWouldCatchAThirdCopy:
    """Meta-tests -- positive and negative. AST-based, so there is no regex-slip
    case to pin (same reasoning as the sibling AST guards in this suite)."""

    def test_positive_a_dict_lookup_copy_is_caught(self):
        source = 'def cell(run):\n    return {"run": "FULL", "test": "SLICE"}.get(run.kind.value, "?")\n'
        assert kind_word_literals(source, filename="other.py") == [("cell", 2), ("cell", 2)]

    def test_positive_an_if_chain_copy_is_caught(self):
        """The form a regex over the dict literal would miss entirely."""
        source = 'def cell(k):\n    if k is Kind.RUN:\n        return "FULL"\n    return "SLICE"\n'
        assert kind_word_literals(source, filename="other.py") == [("cell", 3), ("cell", 4)]

    def test_positive_a_copy_inside_top_py_but_outside_kind_label_is_caught(self):
        """The exemption is the FUNCTION, not the file -- a second renderer in
        top.py itself is exactly how this disease started."""
        source = 'def other_cell(k):\n    return "SLICE"\n'
        assert kind_word_literals(source, filename="top.py") == [("other_cell", 2)]

    def test_positive_a_module_level_copy_is_caught(self):
        source = '_WORDS = {"run": "FULL"}\n'
        assert kind_word_literals(source, filename="other.py") == [("", 1)]

    def test_negative_the_sanctioned_renderer_is_not_caught(self):
        source = (
            'def kind_label(kind, unknown="?"):\n    if kind is Kind.RUN:\n        return "FULL"\n    return "SLICE"\n'
        )
        assert kind_word_literals(source, filename="top.py") == []

    def test_negative_prose_naming_a_full_run_is_not_caught(self):
        """A docstring or a sentence is not a constant equal to the bare word.
        Without this the guard would fire on every comment in main.py that says
        'FULL RUN', and a guard that cries wolf gets allowlisted into silence."""
        source = (
            'def run():\n    """Offload a FULL RUN to the box."""\n    note(" \\u2601  FULL RUN \\u2014 offloading")\n'
        )
        assert kind_word_literals(source, filename="main.py") == []

    def test_negative_a_call_to_the_shared_renderer_is_not_caught(self):
        source = "def cell(run):\n    return kind_label(run.kind)\n"
        assert kind_word_literals(source, filename="other.py") == []
