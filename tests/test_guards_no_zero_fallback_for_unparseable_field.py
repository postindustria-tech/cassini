"""STRUCTURAL GUARD for cassini-muhx's disease: a ternary that falls back to
the literal `0` when a numeric-looking Docker field failed to parse.

`state.py:504` used to read
`int(code) if code.strip().lstrip("-").isdigit() else 0` for Docker's
`ExitCode` -- and 0 is Docker's OWN value for a genuinely clean exit, so an
unreadable field (an empty string, a `--format` template error) became
indistinguishable from a container that actually exited 0. A non-observation
read as a pass.

SYNTACTIC (one exact expression shape, from cassini-muhx's own codebase-scan:
`<value> if <...>.isdigit() else 0`), not a re-implemented rule under
different names, so an AST match on the expression shape is the right tool --
there is nothing semantic to chase.

Every conditional expression of this shape outside the ALLOWLIST below must
justify why 0 is a safe fallback there. Safe means: 0 is genuinely the "no
information" value for that field (e.g. a counter that starts at zero), and
no caller ever reads it as a pass/fail verdict. `None` is the fix for
anything that IS read as a verdict.

Allowlist may only SHRINK. A new entry is a decision, not a convenience.

Every module under cassini/, subpackages included, through the one package
scan (tests/package_scan.py, cassini-2i57.2), keyed by its path inside the
package. The fleet's newest-image sorts (`int(i.id) if i.id.isdigit() else
0` in fleet/bake.py and fleet/fake.py, so an image id that is not a number
sorted as 0) were this shape until cassini-2i57.4 gave the order one owner,
policy.newest_key.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# (module path inside the package, lineno) -> reason. A stale entry (naming a line that no longer
# offends) is caught by test_the_allowlist_only_shrinks below.
ALLOWLIST: dict[tuple[str, int], str] = {
    ("state.py", 565): (
        "FailingStreak's own consecutive-failure counter -- 0 is genuinely "
        "'no known failing streak', the correct no-info default for a "
        "counter, not a value any caller reads as a pass/fail verdict. See "
        "cassini-muhx's own codebase-scan disposition table. Line number "
        "shifted from 494 by the combined effect of cassini-d7tx's and "
        "cassini-mbsr's edits above it in the file, then to 570 by "
        "cassini-12bx's (wid, kind) pool re-key and its _kinds_agree helper "
        "above it, then to 725 by cassini-98i4's own _supervisor_finish/"
        "_could_own/_superseded_by helpers above it, then to 729 by "
        "cassini-ry7g.1's _OBSERVER construction above it, then to 783 by "
        "cassini-ry7g.3 removing that construction, then to 786 by "
        "cassini-ry7g.2's imports for the reads that left lifecycle.py, then "
        "to 787 by its enum import for SupervisorCount, then BACK to 565 by "
        "cassini-ry7g.6 moving the poll's script above it into "
        "cassini/daemon.py -- same hit, not a new one."
    ),
}


def _isdigit_ternaries_falling_back_to_zero(path: Path) -> list[int]:
    """Line numbers of `<value> if <...>.isdigit() else 0` conditional
    expressions in `path` -- the exact disease shape."""
    out: list[int] = []
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if not isinstance(node, ast.IfExp):
            continue
        # orelse must be the literal int 0 -- not None, not 0.0, not "0".
        orelse = node.orelse
        is_literal_zero = (
            isinstance(orelse, ast.Constant) and orelse.value == 0 and isinstance(orelse.value, int)
        ) and not isinstance(orelse.value, bool)
        if not is_literal_zero:
            continue
        # test must involve a `.isdigit()` call somewhere -- the parseability
        # check this disease's fallback answers.
        calls_isdigit = any(isinstance(n, ast.Attribute) and n.attr == "isdigit" for n in ast.walk(node.test))
        if calls_isdigit:
            out.append(node.lineno)
    return out


def test_every_isdigit_ternary_falling_back_to_zero_is_allowlisted_with_a_reason():
    offenders: dict[str, list[int]] = {}
    for path in modules():
        unexplained = [ln for ln in _isdigit_ternaries_falling_back_to_zero(path) if (rel(path), ln) not in ALLOWLIST]
        if unexplained:
            offenders[rel(path)] = unexplained
    assert offenders == {}, (
        f"{offenders} fall back to the literal 0 when a numeric field fails to parse, with no "
        "ALLOWLIST entry here -- cassini-muhx's disease (a non-observation read as a pass). "
        "Either fall back to None (the fix if 0 could be mistaken for a real verdict), or add an "
        "ALLOWLIST entry here explaining why 0 is genuinely safe."
    )


def test_the_allowlist_only_shrinks():
    """A stale entry documents debt already repaid -- the same ratchet
    tests/test_guards_bounded_docker_wait.py's ALLOWLIST enforces."""
    for filename, lineno in ALLOWLIST:
        assert lineno in _isdigit_ternaries_falling_back_to_zero(PKG / filename), (
            f"{filename}:{lineno} is allowlisted but no longer offends -- remove the stale entry."
        )


class TestTheGuardWouldCatchANewOffender:
    """Meta-tests -- positive and negative. AST-based, not regex, so there is
    no regex-slip case to pin (non-regex guards need only these two)."""

    def test_positive_a_new_isdigit_ternary_falling_back_to_zero_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("x = int(code) if code.strip().isdigit() else 0\n")
        assert _isdigit_ternaries_falling_back_to_zero(probe) == [1]

    def test_negative_falling_back_to_none_is_not_caught(self, tmp_path):
        """The fix's own shape must not itself trip the guard."""
        probe = tmp_path / "probe.py"
        probe.write_text("x = int(code) if code.strip().isdigit() else None\n")
        assert _isdigit_ternaries_falling_back_to_zero(probe) == []

    def test_positive_an_offender_in_a_fleet_subpackage_is_reported_by_its_path(self, tmp_path):
        """The scan reads subpackages, and an allowlist key names a module by
        its path inside the package: `state.py` does not cover a
        `fleet/state.py`."""
        root = plant(
            tmp_path,
            {"state.py": "x = 0\n", "fleet/state.py": "x = int(i.id) if i.id.isdigit() else 0\n"},
        )
        found = {rel(p, root): _isdigit_ternaries_falling_back_to_zero(p) for p in modules(root)}
        assert found == {"state.py": [], "fleet/state.py": [1]}

    def test_negative_a_zero_fallback_with_no_isdigit_check_is_not_caught(self, tmp_path):
        """Not every '... else 0' is this disease -- only the ones guarding a
        parseability check on the value they then discard."""
        probe = tmp_path / "probe.py"
        probe.write_text("x = float(load[0]) if load else 0.0\n")
        assert _isdigit_ternaries_falling_back_to_zero(probe) == []
