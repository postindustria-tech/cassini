"""STRUCTURAL GUARD for cassini-akxs's disease: an OUTPUT message telling the
reader that a reading is impossible.

## The disease

`capacity_error` reported "container census N containers exceeds M host cores —
a physically impossible reading" whenever `docker ps -aq`'s count exceeded the
core count. Two things were wrong, and the second is why this guard exists
rather than just a better constant:

  the calibration  assumed ~1 container per core. One salesagent full-run stack
                   is ~16 containers and the box admits 5 concurrent runs, so it
                   fired on any busy day -- live at 78 containers, and again at
                   55 an hour later under unremarkable load.

  the CLAIM        the census counts EXITED containers (`docker ps -aq`, and the
                   `-a` is load-bearing in state.py: "a container that has
                   exited is still visible; it is what distinguishes finished
                   from never existed"). A stopped container occupies no core.
                   The two numbers are not commensurable, so NO threshold could
                   have made "physically impossible" a supportable claim.

The second is the one a rescale would not have fixed. A number can be
re-derived; a category error in the sentence survives every re-derivation, and
the next person to add a sanity floor is exactly as likely to reach for the same
words. cassini's own culture calls a confident wrong statement worse than
silence -- this makes that specific confident wrong statement fail to exist.

## What counts as an offence

A string CONSTANT in `cassini/` claiming impossibility, in a message position.

Docstrings and comments are exempt, and not by accident: `capacity_error`'s own
rewritten docstring explains at length why the old claim was unsupportable, and
this file's docstring quotes the offending sentence twice above. Prose ABOUT the
claim is how the reasoning survives; the claim itself in something a user reads
is the defect. `ast.walk` never sees a comment, and a docstring is recognised
structurally (the first `Expr` of a module/class/function body) rather than by
guessing.

`impossible` used about a STRUCTURAL invariant is a different word doing a
different job -- "the bug this module exists to make impossible", "a race the
single enumeration makes impossible". Those are claims about code, provable and
true, and they live in comments and docstrings, so they are already outside what
this scans.

## Why AST rather than a text scan

A text scan would grade this file's own explanation, and `top.py`'s, as
offenders -- the same reason every sibling guard in this suite gives.
"""

from __future__ import annotations

import ast

from tests.package_scan import PKG, modules, rel

# Claim words, matched case-insensitively on the SUBSTRING so a reworded
# variant ("this is impossible", "an impossible count") is caught too.
_CLAIMS = ("impossible", "cannot happen", "can't happen")

# (filename, line) -> why a message may claim impossibility there.
#
# EMPTY, and that is the point.
ALLOWLIST: dict[tuple[str, int], str] = {}


def _docstring_nodes(tree: ast.AST) -> set[int]:
    """`id()` of every Constant that IS a docstring -- the first statement of a
    module, class or function body. Recognised structurally rather than by
    position heuristics, so a module with a comment above its docstring is
    still handled."""
    out: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", [])
        if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
            if isinstance(body[0].value.value, str):
                out.add(id(body[0].value))
    return out


def impossibility_claims(source: str, filename: str = "probe.py") -> list[int]:
    """Line numbers of non-docstring string constants claiming impossibility."""
    tree = ast.parse(source, filename=filename)
    docstrings = _docstring_nodes(tree)
    out: list[int] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        if id(node) in docstrings:
            continue
        low = node.value.lower()
        if any(claim in low for claim in _CLAIMS):
            out.append(node.lineno)
    return sorted(out)


def test_no_message_tells_the_reader_a_reading_is_impossible():
    offenders: dict[str, list[int]] = {}
    for path in modules():
        found = [
            ln for ln in impossibility_claims(path.read_text(), filename=rel(path)) if (rel(path), ln) not in ALLOWLIST
        ]
        if found:
            offenders[rel(path)] = found
    assert offenders == {}, (
        f"{offenders} tell the reader a READING is impossible -- cassini-akxs's disease. "
        "`capacity_error` said 'a physically impossible reading' about a container census that "
        "counts EXITED containers, which occupy no core: the two numbers were never "
        "commensurable, so no threshold could make the claim true. Say what the reading IS "
        "(far above what this box is provisioned to run) and what it most likely MEANS, or add "
        "an ALLOWLIST entry here justifying an impossibility a message can actually support. "
        "Prose about such a claim -- a docstring or a comment -- is not an offence and is how "
        "the reasoning survives."
    )


def test_the_allowlist_only_shrinks():
    for filename, lineno in ALLOWLIST:
        assert lineno in impossibility_claims((PKG / filename).read_text(), filename=filename), (
            f"{filename}:{lineno} is allowlisted but no longer offends -- remove the stale entry."
        )


class TestTheGuardItselfIsSound:
    def test_positive_a_returned_message_is_caught(self):
        source = 'def check(n, cores):\n    if n > cores:\n        return "a physically impossible reading"\n'
        assert impossibility_claims(source) == [3]

    def test_positive_an_f_string_message_is_caught(self):
        source = 'def check(n):\n    note(f"census {n} — an impossible reading")\n'
        assert impossibility_claims(source) == [2]

    def test_positive_a_case_variant_is_caught(self):
        """The wording-slip case: the claim reworded or recapitalised must not
        walk past a guard that only knew one spelling."""
        source = 'def check(n):\n    return "This Is IMPOSSIBLE for one box"\n'
        assert impossibility_claims(source) == [2]

    def test_positive_a_module_level_message_constant_is_caught(self):
        source = '_MSG = "impossible reading"\n'
        assert impossibility_claims(source) == [1]

    def test_negative_an_honest_message_is_not_caught(self):
        source = (
            "def check(n, ceiling):\n"
            "    if n > ceiling:\n"
            '        return f"census {n} is far above the ~{ceiling} this box is provisioned to hold"\n'
        )
        assert impossibility_claims(source) == []

    def test_negative_a_docstring_explaining_the_claim_is_not_caught(self):
        """How the reasoning survives the fix. `capacity_error`'s own rewritten
        docstring quotes the old claim in order to explain why it was
        unsupportable, and must not be graded as making it."""
        source = (
            "def check(n):\n"
            '    """This used to say a physically impossible reading, which was false."""\n'
            "    return None\n"
        )
        assert impossibility_claims(source) == []

    def test_negative_a_module_docstring_is_not_caught(self):
        source = '"""The bug this module exists to make impossible, stated once."""\nX = 1\n'
        assert impossibility_claims(source) == []

    def test_negative_a_comment_is_not_caught(self):
        """A structural invariant described in a comment -- "a race the single
        enumeration makes impossible" -- is a provable claim about CODE, not a
        claim about a reading, and `ast.walk` never sees a comment anyway."""
        source = "# this combination is impossible from a race\nX = 1\n"
        assert impossibility_claims(source) == []
