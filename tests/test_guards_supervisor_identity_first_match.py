"""cassini-phdh: nothing may resolve "does this RunState own container X?" via
`RunState.supervisor` (the first `is_supervisor` match) again.

`RunState.supervisor` returns the first container in `.containers` where
`is_supervisor`, with no check against multiplicity -- the same shape
`find_supervisor()`'s `ids[0]` had before cassini-0xop
(tests/test_guards_supervisor_multiplicity.py), just reached through an
already-fetched RunState instead of a fresh docker query. `lifecycle.py`'s
`_run_for_supervisor` carried it: `sup = run.supervisor; if sup is not None
and sup.short_id == cid` silently ignored every OTHER supervisor container of
that run, so a run whose first supervisor was not `cid` read as owning
nothing even though `cid` was one of its own containers.

The fix checks membership across every supervisor-role container directly
(`any(c.short_id == cid for c in run.containers if c.is_supervisor)`), not
`RunState.supervisors` (that property is RUNNING-only via
`model.live_supervisors`, so it would silently narrow an any-running-state
identity check to running-only -- a second, subtler regression the review for
this ticket caught before it shipped).

This guard is narrower than "never read `.supervisor`" -- most of the 15
other places `.supervisor` is read (model.py's own derived properties,
main.py's `started=`/`latest_of`, top.py's display cells) derive a VALUE from
an already-run-scoped RunState, where multiplicity is not reachable today
(cassini-phdh's own research/disposition table). Banning every `.supervisor`
read would be an over-broad guard that flags safe code. What must never
recur is specifically an IDENTITY/CONTAINMENT comparison (`.short_id`/`.id`)
performed against the first-match `.supervisor`, whether chained directly
(`x.supervisor.short_id == cid`) or through an intermediate alias
(`sup = x.supervisor; ...; sup.short_id == cid`) -- both forms are caught.

Every guard here is meta-tested: a positive case (the shipped source passes),
a negative case (the exact bypass `_run_for_supervisor` used to carry is
caught), and a would-be-missed case (a bypass a naive matcher would let
through) -- same convention as tests/test_guards_supervisor_multiplicity.py.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

_IDENTITY_ATTRS = {"short_id", "id"}


def _is_supervisor_singular_access(node: ast.AST) -> bool:
    """Whether `node` is `<anything>.supervisor` -- not `.supervisors`."""
    return isinstance(node, ast.Attribute) and node.attr == "supervisor"


def _is_identity_attr(node: ast.AST) -> str | None:
    """`<base>` when `node` is `<base>.short_id` or `<base>.id`, else None."""
    if isinstance(node, ast.Attribute) and node.attr in _IDENTITY_ATTRS:
        return node.value
    return None


def first_match_supervisor_identity_checks(source: str) -> list[int]:
    """Line numbers of an identity/containment compare performed against the
    first-match `.supervisor`, in either the chained or aliased form."""
    found: list[int] = []
    tree = ast.parse(source)
    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        # Names simply assigned from `<expr>.supervisor` anywhere in this
        # function -- the aliased form's alias table. Deliberately name-based
        # (not scope-tracked across functions), matching the AST-shape
        # convention the sibling multiplicity guard already established.
        aliases: set[str] = set()
        for node in ast.walk(func):
            if (
                isinstance(node, ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], ast.Name)
                and _is_supervisor_singular_access(node.value)
            ):
                aliases.add(node.targets[0].id)

        for node in ast.walk(func):
            if not isinstance(node, ast.Compare):
                continue
            operands = [node.left, *node.comparators]
            for operand in operands:
                base = _is_identity_attr(operand)
                if base is None:
                    continue
                # Chained: `x.supervisor.short_id == cid`.
                if _is_supervisor_singular_access(base):
                    found.append(node.lineno)
                    break
                # Aliased: `sup = x.supervisor` earlier, then `sup.short_id == cid`.
                if isinstance(base, ast.Name) and base.id in aliases:
                    found.append(node.lineno)
                    break
    return found


def package_offenders(root: Path = PKG) -> dict[str, list[int]]:
    offenders: dict[str, list[int]] = {}
    for path in modules(root):
        hits = first_match_supervisor_identity_checks(path.read_text())
        if hits:
            offenders[rel(path, root)] = hits
    return offenders


class TestNoFirstMatchSupervisorIdentityCheck:
    def test_the_shipped_source_never_compares_identity_off_the_first_match(self):
        """The positive case: cassini/ as it stands today, subpackages included."""
        offenders = package_offenders()

        assert offenders == {}, (
            f"{offenders} compares container identity (.short_id/.id) against RunState.supervisor "
            f"(the first is_supervisor match) -- a run whose first supervisor is not the container "
            f"being looked up reads as owning nothing, even though it is one of the run's own "
            f"containers. Check membership over run.containers filtered by is_supervisor instead "
            f"(cassini-phdh) -- and NOT run.supervisors, which is running-only."
        )

    def test_the_original_bypass_is_caught(self):
        """The negative case: the exact shape lifecycle._run_for_supervisor carried
        before cassini-phdh."""
        bypass = textwrap.dedent("""
            def _run_for_supervisor(cid):
                for run in runs.values():
                    sup = run.supervisor
                    if sup is not None and sup.short_id == cid:
                        return run
                return None
        """)

        assert first_match_supervisor_identity_checks(bypass) == [5]

    def test_a_bypass_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        bypass = "def owner(run, cid):\n    return run.supervisor.short_id == cid\n"

        assert package_offenders(plant(tmp_path, {"fleet/reconcile.py": bypass})) == {"fleet/reconcile.py": [2]}

    def test_the_sanctioned_fix_is_not_caught(self):
        """The guard must not fire on the shipped fix, or it gets deleted."""
        sanctioned = textwrap.dedent("""
            def _run_for_supervisor(cid):
                for run in runs.values():
                    if any(c.short_id == cid for c in run.containers if c.is_supervisor):
                        return run
                return None
        """)

        assert first_match_supervisor_identity_checks(sanctioned) == []

    def test_deriving_a_value_off_supervisor_is_not_caught(self):
        """The guard must not flag the 15 legitimate value-derivation sites
        (orphaned/phase/duration/etc.) -- they read .running/.started_at/
        .exit_code off the first match, never compare identity."""
        legitimate = textwrap.dedent("""
            @property
            def duration(self):
                sup = self.supervisor
                if sup is None or sup.running:
                    return None
                return sup.finished_at - sup.started_at
        """)

        assert first_match_supervisor_identity_checks(legitimate) == []

    def test_a_chained_identity_check_with_no_intermediate_alias_is_still_caught(self):
        """Would-be-missed case. A matcher that only tracks the two-step
        `sup = x.supervisor` alias form walks straight past the equivalent
        chained one-liner -- which is exactly as reachable, just written
        without a named variable."""
        chained = textwrap.dedent("""
            def owns(run, cid):
                return run.supervisor.short_id == cid
        """)

        assert first_match_supervisor_identity_checks(chained) == [3]

    def test_a_renamed_alias_is_still_caught(self):
        """Would-be-missed case. A matcher hardcoded to the variable name `sup`
        (the name the real bypass happened to use) walks past a differently
        named alias -- same disease, different local name."""
        renamed = textwrap.dedent("""
            def owns(run, cid):
                owner = run.supervisor
                return owner.id == cid
        """)

        assert first_match_supervisor_identity_checks(renamed) == [4]
