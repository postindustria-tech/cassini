"""cassini-zz1l: what a kill came to is decided in kill.py, and only rendered elsewhere.

`cassini kill` (main.py) and the stats TUI (stats_app.py) each merged two kill
results by hand (`lifecycle.Killed(supervisors=(*a, *b), ...)`) and branched on
`killed.still_live` to choose a sentence of their own; their copies drifted
until the TUI never said which stack it had spared. The record and its verdict
are built once now (`kill.kill_run`, `Killed.verdict`), and a renderer reads
`verdict.lines` and `verdict.ok`.

tests/test_guards_kill_rechecks_liveness.py already pins that only
`kill.kill_run` calls the kill primitive. This guard pins the other half:
outside kill.py, nothing builds a kill record, merges two, or branches on
the facts the verdict is derived from. Checked:

1. a call to `Killed(...)` (bare or as `kill.Killed(...)`);
2. a call to `.merged(...)`;
3. a read of `.still_live` or `.in_flight_after`, the facts only the kill
   record carries.

HONEST LIMIT: `.supervisors`, `.removed`, `.spared`, `.conflicts` and
`.outcome` are not checked, because `model.Attribution` and `ReconcileReport`
carry the same names and are read legitimately (`cassini containers`,
`cassini status`). The behavioural tests in
tests/test_one_kill_verdict.py and tests/test_stats_app.py pin that both surfaces
print exactly the verdict's lines.

AST-based, so prose naming these is not a hit; meta-tests below feed one
offending and one clean source for each form.
"""

from __future__ import annotations

import ast
import textwrap

from tests.package_scan import modules, rel

# kill.py since cassini-ry7g.2: the kill reads after it removes, and lifecycle.py
# holds no observer, so the procedure and its record moved out together.
OWNER = "kill.py"
_VERDICT_FACTS = frozenset({"still_live", "in_flight_after"})


def offences(source: str, filename: str) -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            if name == "Killed":
                found.append((filename, node.lineno, "builds a kill record"))
            elif name == "merged" and isinstance(func, ast.Attribute):
                found.append((filename, node.lineno, "merges kill records"))
        elif isinstance(node, ast.Attribute) and node.attr in _VERDICT_FACTS and isinstance(node.ctx, ast.Load):
            found.append((filename, node.lineno, f"reads .{node.attr} to decide a kill's outcome"))
    return found


def test_only_the_kill_module_decides_what_a_kill_came_to() -> None:
    # The whole package (tests/package_scan.py), subpackages included: the
    # fleet's own server-kill record shared the class name, and
    # cassini-2i57.9 renamed it (fleet/reconcile.py's ServerKill).
    offenders = [o for path in modules() if rel(path) != OWNER for o in offences(path.read_text(), rel(path))]

    assert offenders == [], (
        f"{offenders}: a kill's outcome is decided outside kill.py (cassini-zz1l). Call "
        "kill.kill_run and render its Killed.verdict (lines, ok, warns); a second derivation is how "
        "`cassini kill` and the stats TUI came to report the same kill differently."
    )


class TestTheGuardItselfIsSound:
    def test_a_hand_merge_is_caught(self) -> None:
        """The shipped shape, from both surfaces' cassini-souh widening."""
        source = textwrap.dedent("""
            def kill(wid):
                killed = kill.Killed(supervisors=(*a.supervisors, *b.supervisors))
        """)
        assert [o[2] for o in offences(source, "x.py")] == ["builds a kill record"]

    def test_a_merge_outside_the_kill_module_is_caught(self) -> None:
        source = textwrap.dedent("""
            def kill(first, later):
                return first.merged(later)
        """)
        assert [o[2] for o in offences(source, "x.py")] == ["merges kill records"]

    def test_branching_on_a_verdict_fact_is_caught(self) -> None:
        source = textwrap.dedent("""
            def kill(killed):
                if killed.still_live:
                    note("NOT stopped")
        """)
        assert [o[2] for o in offences(source, "x.py")] == ["reads .still_live to decide a kill's outcome"]

    def test_rendering_the_verdict_is_not_caught(self) -> None:
        """The cure must pass, or the guard gets deleted."""
        source = textwrap.dedent("""
            def kill(wid):
                verdict = kill.kill_run(wid).verdict
                for tone, text in verdict.lines:
                    note(text, COLOUR[tone])
                if not verdict.ok:
                    raise typer.Exit(1)

            def containers(found):
                return [m.id for m in found.supervisors]
        """)
        assert offences(source, "x.py") == []
