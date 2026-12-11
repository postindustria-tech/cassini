"""STRUCTURAL GUARD for cassini-18ht's disease: an `int = 0` field on one of
`reaper`'s decision-input dataclasses (`Candidate`, `ComposeContainer`), whose
real listing (`state.reap_candidates` / `compose_candidates`) does not
populate it for every resource kind. Downstream policy (`reaper.plan`) then
reads the unset `0` as a genuine measurement instead of "no data" -- exactly
what let a network's `exited_minutes` default to a falsely precise 0 and rely
on an accidental CORPSE_TTL comparison (and, before that, a role check a
future refactor could silently drop) to stay safe.

AST, not regex: the disease is a dataclass FIELD DECLARATION shape (an
annotation of exactly `int` paired with a `Constant(0)` default) on a specific
pair of classes, which has a real parse tree -- the same reasoning
test_guards_bounded_docker_wait.py gives for its own AST-over-regex choice.
Non-regex, so per this suite's own guard-authoring convention there is no
"would-be-missed" regex-slip case to add -- positive and negative meta-tests
suffice.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

REAPER = Path(__file__).resolve().parent.parent / "cassini" / "reaper.py"
DECISION_CLASSES = ("Candidate", "ComposeContainer")


@dataclass(frozen=True)
class ZeroDefaultField:
    cls: str
    field: str
    lineno: int


def _zero_default_int_fields(tree: ast.Module, classes: tuple[str, ...] = DECISION_CLASSES) -> list[ZeroDefaultField]:
    out: list[ZeroDefaultField] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.ClassDef) and node.name in classes):
            continue
        for stmt in node.body:
            if not isinstance(stmt, ast.AnnAssign) or not isinstance(stmt.target, ast.Name):
                continue
            ann_is_bare_int = isinstance(stmt.annotation, ast.Name) and stmt.annotation.id == "int"
            default_is_zero = isinstance(stmt.value, ast.Constant) and stmt.value.value == 0
            if ann_is_bare_int and default_is_zero:
                out.append(ZeroDefaultField(node.name, stmt.target.id, stmt.lineno))
    return out


def _offenders(fields: list[ZeroDefaultField], allowlist: dict[tuple[str, str], str]) -> list[ZeroDefaultField]:
    """The actual decision, isolated from file reading so the meta-tests below
    can drive it directly with a synthetic field list."""
    return [f for f in fields if (f.cls, f.field) not in allowlist]


# (class name, field name) -> reason. `attachments` is a REAL, already-found
# instance of this exact disease (never populated by _reap_candidates for any
# candidate in production, per cassini-18ht's trace-similar/codebase-scan
# notes) -- deliberately not fixed here (different bug, larger scope: needs a
# real docker attachment-count listing, not just a type change) and flagged to
# the team lead as a follow-up rather than silently left unguarded. Allowlist
# may only SHRINK -- test_the_allowlist_only_shrinks below is the ratchet, the
# same shape every other structural guard's ALLOWLIST in this suite uses.
ALLOWLIST: dict[tuple[str, str], str] = {
    ("Candidate", "attachments"): (
        "cassini-18ht's trace-similar notes: never populated by _reap_candidates for any "
        "candidate in production today, silently defeating the worktree-scoped 'in use' guard "
        "at reaper.py's plan(). Same disease shape as exited_minutes was, but a materially "
        "larger fix (needs a real docker attachment-count listing wired in) -- deferred, not "
        "fixed, and flagged to the team lead rather than filed unilaterally."
    ),
}


def test_no_new_unpopulated_zero_default_field_on_a_decision_class():
    tree = ast.parse(REAPER.read_text())
    offenders = _offenders(_zero_default_int_fields(tree), ALLOWLIST)
    assert offenders == [], (
        "the following fields on a reaper decision-input class default to a bare `int = 0`, "
        "which plan() can misread as a real measurement rather than 'no data' -- the exact "
        "shape cassini-18ht fixed for exited_minutes:\n"
        + "\n".join(f"  reaper.py:{f.lineno} {f.cls}.{f.field}" for f in offenders)
        + "\nEither confirm the real listing populates this field for every resource kind, "
        "type it `int | None = None` if it cannot, or add a reviewed ALLOWLIST entry here."
    )


def test_the_allowlist_only_shrinks():
    tree = ast.parse(REAPER.read_text())
    found = {(f.cls, f.field) for f in _zero_default_int_fields(tree)}
    for entry in ALLOWLIST:
        assert entry in found, (
            f"{entry} is allowlisted here but no longer matches -- the field moved, changed "
            "type, or was fixed. Remove the stale entry."
        )


class TestTheGuardWouldCatchANewUnpopulatedZeroField:
    """Meta-tests, positive and negative -- this guard's own equivalent of
    test_guards_bounded_docker_wait.py's TestTheGuardWouldCatchANewUnboundedCall."""

    def test_positive_a_new_bare_int_zero_field_on_candidate_is_caught(self):
        src = "class Candidate:\n    joined_at_minutes: int = 0\n"
        fields = _zero_default_int_fields(ast.parse(src))
        assert fields == [ZeroDefaultField("Candidate", "joined_at_minutes", 2)]
        assert _offenders(fields, allowlist={}) == fields

    def test_positive_the_same_shape_on_composecontainer_is_also_caught(self):
        src = "class ComposeContainer:\n    idle_minutes: int = 0\n"
        fields = _zero_default_int_fields(ast.parse(src))
        assert fields == [ZeroDefaultField("ComposeContainer", "idle_minutes", 2)]

    def test_negative_an_optional_int_field_is_not_caught(self):
        """The fix's own shape -- `int | None = None` -- must never itself
        trip this guard, or the fix would be unable to land."""
        src = "class Candidate:\n    exited_minutes: int | None = None\n"
        assert _zero_default_int_fields(ast.parse(src)) == []

    def test_negative_a_zero_default_on_an_unrelated_class_is_not_caught(self):
        """This guard is scoped to the reaper's own decision-input classes --
        a `= 0` default is an entirely ordinary, harmless thing elsewhere."""
        src = "class SomeUnrelatedThing:\n    count: int = 0\n"
        assert _zero_default_int_fields(ast.parse(src)) == []

    def test_negative_a_nonzero_default_is_not_caught(self):
        src = "class Candidate:\n    retries: int = 3\n"
        assert _zero_default_int_fields(ast.parse(src)) == []

    def test_negative_an_allowlisted_field_is_never_an_offender(self):
        field = ZeroDefaultField("Candidate", "attachments", 84)
        assert _offenders([field], allowlist={("Candidate", "attachments"): "reviewed, deferred"}) == []
