"""cassini-0xop: nothing may take `find_supervisor(...)[0]` again.

`find_supervisor()` can return two-or-more live container ids for one wid --
a full run and a test slice of the same worktree carry the SAME cassini.wid.
Indexing `[0]` of that result silently picks an arbitrary one of them; this is
exactly the shape `lifecycle.follow_supervisor()`'s own wid-only ATTACH
fallback carried until this ticket (main.py's `follow()` docstring named it
"the disease this module keeps finding").

The fix is `resolve_supervisor()` / `SupervisorMatch` (`.count`/`.one`), which
makes a MANY match a fact a caller is structurally forced to look at. This
guard is what stops a future call site from reaching for the raw list and
`[0]` again -- `tests/test_guards_run_identity_lookups.py` already guards the
higher-level "no `follow_supervisor()` call without `container=`" shape in
main.py; this one guards the lower-level primitive itself, everywhere in
cassini/.

Every guard here is meta-tested: a positive case (the shipped source passes),
a negative case (a bypass is caught), and a would-be-missed case (a bypass a
naive matcher would let through) -- same convention as
tests/test_guards_run_identity_lookups.py.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

CALLED = "find_supervisor"


def _called_name(node: ast.Call) -> str:
    """The bare function name of a call, however it is addressed."""
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def zeroth_index_of_find_supervisor(source: str) -> list[int]:
    """Line numbers of `find_supervisor(...)[0]`, however the call is addressed."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Subscript):
            continue
        if not isinstance(node.value, ast.Call) or _called_name(node.value) != CALLED:
            continue
        idx = node.slice
        if isinstance(idx, ast.Constant) and idx.value == 0:
            found.append(node.lineno)
    return found


def package_offenders(root: Path = PKG) -> dict[str, list[int]]:
    offenders: dict[str, list[int]] = {}
    for path in modules(root):
        hits = zeroth_index_of_find_supervisor(path.read_text())
        if hits:
            offenders[rel(path, root)] = hits
    return offenders


class TestNoRawZerothIndexOfFindSupervisor:
    def test_the_shipped_source_never_indexes_find_supervisor_directly(self):
        """The positive case: cassini/ as it stands today, subpackages included."""
        offenders = package_offenders()

        assert offenders == {}, (
            f"{offenders} takes find_supervisor(...)[0] directly -- an arbitrary choice between "
            f"two-or-more live supervisors sharing one wid (a full run and a test slice carry the "
            f"SAME cassini.wid). Use resolve_supervisor(...).one / .count instead (cassini-0xop)."
        )

    def test_a_direct_zeroth_index_is_caught(self):
        """The negative case: the exact bypass follow_supervisor() used to carry."""
        bypass = textwrap.dedent("""
            def follow_supervisor(wid):
                cid = find_supervisor(wid, running_only=True)[0]
                return cid
        """)

        assert zeroth_index_of_find_supervisor(bypass) == [3]

    def test_a_zeroth_index_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        bypass = "def follow(wid):\n    return find_supervisor(wid)[0]\n"

        assert package_offenders(plant(tmp_path, {"fleet/service.py": bypass})) == {"fleet/service.py": [2]}

    def test_the_resolver_itself_is_not_caught(self):
        """The guard must not fire on the sanctioned form, or it gets deleted."""
        sanctioned = textwrap.dedent("""
            def resolve_supervisor(wid, *, running_only=True, run_id=None, kind=None):
                return SupervisorMatch(ids=tuple(find_supervisor(wid, running_only=running_only)))

            class SupervisorMatch:
                @property
                def one(self):
                    return self.ids[0] if len(self.ids) == 1 else None
        """)

        assert zeroth_index_of_find_supervisor(sanctioned) == []

    def test_a_bypass_behind_an_import_alias_is_still_caught(self):
        """Would-be-missed case. A matcher anchored on the literal text
        `lifecycle.find_supervisor` -- the obvious way to write this -- walks
        straight past an aliased module or a direct import, and the bypass then
        reads as ordinary local code. Matching the bare function name is what
        closes both, same as tests/test_guards_run_identity_lookups.py."""
        aliased = textwrap.dedent("""
            import cassini.lifecycle as lc
            from cassini.lifecycle import find_supervisor

            def one(wid):
                return lc.find_supervisor(wid)[0]

            def two(wid):
                return find_supervisor(wid)[0]
        """)

        assert zeroth_index_of_find_supervisor(aliased) == [6, 9]
