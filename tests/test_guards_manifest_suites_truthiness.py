"""A loaded manifest's `suites` field must be truthiness-checked, not just
presence-checked, before it is trusted as a statement of what ran.

## The bug this pins (cassini-vss)

`cassini/results.py:summarize()` read `manifest.load(root)`'s result with a
presence-only guard — `if stated is not None:` — then treated `stated.suites`
as the run's complete list of what ran. An empty tuple is a legitimate value
there: `bin/salesagent-remote-run` only fills `--suite` for a named
suite/`ci <suite>`/`quick <suite>`; a bare `cassini run --detach` (the normal
run-everything mode) launches before the box knows the suite list, so the
manifest states `suites: []`. That is the launcher staying silent, not the run
declaring it invoked nothing — but the presence-only guard read it as
authoritative, and every suite of a genuinely fresh run came back marked
`STALE — this suite did NOT run in this invocation`.

## Why AST rather than a text scan

The disease is a specific missing conjunct paired with a specific source —
`manifest.load(...)` — not a string anyone would grep for. A plain
`is not None` scan would flag dozens of unrelated `Optional[str]`/
`Optional[int]`/`Optional[Callable]` guards that are already correct as
written: cassini-vss's own codebase-scan found 30 of 31 `is not None:` sites
in this repo guard a scalar, where presence IS the complete question, and
only one is this disease. A guard broad enough to need triage on every future
`Optional` check would train the same "just silence it" reflex the ticket
describes for `cassini status`'s original STALE warning.

## The rule

Anywhere a name is bound directly from a `manifest.load(...)` call, an
`if <name> is not None:` guard (bare, or `and`-joined) whose body reads
`<name>.suites` must also test `<name>.suites` truthiness in that same
condition — the exact shape `stated is not None and stated.suites`. A guard
that checks presence alone and then uses `.suites` inside is the bug.
"""

from __future__ import annotations

import ast
import pathlib

from tests.package_scan import modules

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _is_manifest_load_call(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute) and func.attr == "load":
        return isinstance(func.value, ast.Name) and func.value.id == "manifest"
    return isinstance(func, ast.Name) and func.id == "load"


def _manifest_bound_names(tree: ast.AST) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and _is_manifest_load_call(node.value):
            names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
    return names


def _references_attr(node: ast.AST, name: str, attr: str) -> bool:
    return any(
        isinstance(n, ast.Attribute) and n.attr == attr and isinstance(n.value, ast.Name) and n.value.id == name
        for n in ast.walk(node)
    )


def _is_not_none_check(test: ast.expr, name: str) -> bool:
    """`name is not None`, bare or as one conjunct of an `and`-chain."""

    def _bare(t: ast.expr) -> bool:
        return (
            isinstance(t, ast.Compare)
            and isinstance(t.left, ast.Name)
            and t.left.id == name
            and len(t.ops) == 1
            and isinstance(t.ops[0], ast.IsNot)
            and len(t.comparators) == 1
            and isinstance(t.comparators[0], ast.Constant)
            and t.comparators[0].value is None
        )

    if _bare(test):
        return True
    return isinstance(test, ast.BoolOp) and isinstance(test.op, ast.And) and any(_bare(v) for v in test.values)


def presence_only_manifest_suites_guards(source: str, filename: str = "<source>") -> list[str]:
    """Every `if <manifest-bound var> is not None:`-shaped guard whose body
    reads `.suites` but whose own test never checks `.suites` truthiness.
    Returns "filename:lineno" strings, one per offending `if`."""
    tree = ast.parse(source, filename=filename)
    bound = _manifest_bound_names(tree)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.If):
            continue
        for name in bound:
            if not _is_not_none_check(node.test, name):
                continue
            if _references_attr(node.test, name, "suites"):
                continue  # already truthiness-guarded in the condition itself
            if any(_references_attr(stmt, name, "suites") for stmt in node.body):
                offenders.append(f"{filename}:{node.lineno}")
    return offenders


class TestTheGuardCatchesTheOriginalBug:
    """Meta-tests: prove the checker distinguishes buggy from fixed shapes
    before trusting it to grade the real source tree."""

    def test_the_presence_only_guard_is_caught(self) -> None:
        source = """
def summarize(root):
    stated = manifest.load(root)
    if stated is not None:
        ran = set(stated.suites)
"""
        offenders = presence_only_manifest_suites_guards(source, filename="buggy.py")
        assert offenders == ["buggy.py:4"]

    def test_the_truthiness_guarded_fix_is_not_flagged(self) -> None:
        source = """
def summarize(root):
    stated = manifest.load(root)
    if stated is not None and stated.suites:
        ran = set(stated.suites)
"""
        assert presence_only_manifest_suites_guards(source, filename="fixed.py") == []

    def test_a_reordered_and_clause_is_still_recognised(self) -> None:
        """A regex anchored to the exact fixed phrasing would miss this --
        `stated.suites` still guards the read, just written the other way
        round. The AST check must not depend on conjunct order."""
        source = """
def summarize(root):
    stated = manifest.load(root)
    if stated.suites and stated is not None:
        ran = set(stated.suites)
"""
        assert presence_only_manifest_suites_guards(source, filename="reordered.py") == []

    def test_an_is_not_none_guard_on_an_unrelated_name_is_not_flagged(self) -> None:
        """The whole point of scoping to manifest-bound names: a plain
        Optional[str] guard elsewhere in the same function must stay silent,
        or every one of the 30 unrelated `is not None:` sites cassini-vss's
        codebase-scan found would need its own allowlist entry."""
        source = """
def summarize(root):
    verdict = stack_unreachable_verdict(root)
    if verdict is not None:
        return [verdict]
    stated = manifest.load(root)
    if stated is not None and stated.suites:
        ran = set(stated.suites)
"""
        assert presence_only_manifest_suites_guards(source, filename="unrelated.py") == []

    def test_a_guard_that_never_reads_dot_suites_is_not_flagged(self) -> None:
        """Presence-only is fine when the body never trusts `.suites` as a
        statement -- e.g. reading `.run_id` or `.exit_code` instead."""
        source = """
def whatever(root):
    stated = manifest.load(root)
    if stated is not None:
        return stated.exit_code
"""
        assert presence_only_manifest_suites_guards(source, filename="other_field.py") == []


def test_cassini_results_no_longer_carries_the_presence_only_guard() -> None:
    """The ratchet over the real source tree. Fails by naming the file and
    line, so a reintroduction (e.g. a future refactor that inlines
    `manifest.load` differently) is caught immediately rather than rediscovered
    by a stale-labelled green run."""
    offenders: list[str] = []
    for path in modules():
        source = path.read_text()
        offenders.extend(presence_only_manifest_suites_guards(source, filename=str(path.relative_to(ROOT))))
    assert not offenders, (
        "a manifest's `suites` is trusted from a presence-only `is not None` guard without also "
        "checking it is non-empty -- an empty statement (the launcher didn't know the suite list, "
        "e.g. a bare `cassini run --detach`) will be read as 'declared zero suites ran' and every "
        "suite of a fresh run will come back STALE (cassini-vss):\n  " + "\n  ".join(offenders)
    )
