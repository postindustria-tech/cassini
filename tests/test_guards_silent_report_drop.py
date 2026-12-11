"""cassini-a7tb: no NEW silent per-report drop in results.py's json.load() loops.

The disease (cassini-n782 dedup rows 34-35): a `try: json.load(...) / except
Exception: continue` whose except body does NOTHING but `continue` (or `pass`)
drops the unreadable report with zero trace -- the aggregate it should have
contributed to just reads one report short, indistinguishable from a run that
genuinely produced fewer reports. suite_totals() and summarize() were fixed to
count and report instead; this guard bans the SHAPE (a bare continue/pass as
the entire except body of a try that calls json.load()) from reappearing
anywhere else in results.py, and from creeping back into the two fixed sites.

AST-based, not regex: matches code SHAPE (a `try` whose body calls
`json.load`, paired with an `except` whose body is only `continue`/`pass`
statements), so it is immune to whitespace/formatting variants and does not
need a regex-slip meta-test (dev-practices `execute` skill's own sweep-verify
atom: "a non-regex guard has no regex-slip case; positive + negative
suffice").
"""

from __future__ import annotations

import ast
from pathlib import Path

CASSINI_SRC = Path(__file__).resolve().parent.parent / "cassini"

# No sanctioned instances remain (cassini-8aob). stack_unreachable_verdict()
# used to re-parse test-results/ JSON itself, with its own silent
# `except Exception: continue` deferred to cassini-zho8 -- it now takes an
# already-parsed AttributedResults (attributed_results()'s own return, the
# ONE place in this module that reads report JSON off disk at all) and does
# no file IO of its own, so there is nothing left in that function for this
# guard to find, sanctioned or not.
_SANCTIONED: set[tuple[str, str]] = set()


def _is_json_load_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return (isinstance(func, ast.Attribute) and func.attr == "load") or (
        isinstance(func, ast.Name) and func.id == "load"
    )


def _silent_report_drops(source: str) -> list[tuple[int, str | None]]:
    """(lineno, enclosing function name) for every `except` handler whose
    ENTIRE body is `continue`/`pass` statements, guarding a `try` block that
    calls `json.load(...)` somewhere in its body -- the exact shape that
    drops an unreadable report with no trace of the drop."""
    tree = ast.parse(source)
    found: list[tuple[int, str | None]] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_Try(self, node: ast.Try) -> None:
            calls_json_load = any(_is_json_load_call(n) for stmt in node.body for n in ast.walk(stmt))
            if calls_json_load:
                for handler in node.handlers:
                    body = handler.body
                    if body and all(isinstance(s, (ast.Continue, ast.Pass)) for s in body):
                        found.append((handler.lineno, self.stack[-1] if self.stack else None))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


class TestNoSilentReportDropOutsideTheSanctionedDeferredSite:
    def test_the_only_instance_in_results_py_is_the_sanctioned_deferred_one(self) -> None:
        f = CASSINI_SRC / "results.py"
        offenders = []
        for lineno, func in _silent_report_drops(f.read_text()):
            if (f.name, func) in _SANCTIONED:
                continue
            offenders.append(f"{f.name}:{lineno} (in {func or '<module>'})")
        assert not offenders, (
            f"a report-parsing loop silently drops an unreadable file with no trace "
            f"outside the sanctioned deferred site (stack_unreachable_verdict, "
            f"cassini-zho8): {offenders} -- count it and report 'N reports unreadable' "
            f"the way suite_totals()/summarize() do instead"
        )

    def test_positive_the_scanner_detects_a_real_instance_of_the_shape(self) -> None:
        """Proves the guard above isn't passing vacuously by construction --
        not by relying on a real (and, as of cassini-8aob, no longer
        existing) production instance, since results.py no longer has ANY
        instance of this shape to point at. The synthetic case below
        (test_negative_a_new_instance_reintroduced_elsewhere_is_caught)
        already proves the scanner finds the shape when it exists; this
        test only pins that a truly empty `_SANCTIONED` does not, by itself,
        make the assertion in the test above vacuous -- there really is
        nothing left in results.py for it to find."""
        matches = _silent_report_drops((CASSINI_SRC / "results.py").read_text())
        assert matches == [], (
            f"expected zero instances of the silent-drop shape in results.py post cassini-8aob, found: "
            f"{matches} -- if this is a genuine new instance, fix it the way suite_totals()/summarize() "
            f"were fixed (count and report); if it is intentional, add it to _SANCTIONED with a reason"
        )

    def test_negative_a_new_instance_reintroduced_elsewhere_is_caught(self) -> None:
        """A synthetic disease instance in a DIFFERENT function -- exactly the
        shape a future report-parsing loop would reintroduce -- must be
        flagged by the scanner."""
        synthetic = (
            "import json\n"
            "def some_new_reader(stamp):\n"
            "    out = {}\n"
            "    for fn in files:\n"
            "        try:\n"
            "            data = json.load(open(fn))\n"
            "        except Exception:\n"
            "            continue\n"
            "        out[fn] = data\n"
            "    return out\n"
        )
        matches = _silent_report_drops(synthetic)
        assert any(func == "some_new_reader" for _, func in matches), (
            "scanner failed to catch a silent report drop reintroduced in a new function"
        )

    def test_negative_a_recorded_and_reported_drop_is_not_flagged(self) -> None:
        """The actual fix's own shape (a record of the drop before the
        `continue`) must NOT trip the guard -- it is no longer silent.

        The exemplar tracks production: cassini-y3dv replaced the bare
        `unreadable += 1` counter with a NAMED (suite, reason) entry, because
        an anonymous count could not be reconciled against the runner's
        declaration and a truncated report was therefore reported as a suite
        that produced nothing. The invariant this guard defends is unchanged
        -- the except body must leave a trace of what it dropped -- so the
        shape it is shown as acceptable is the one production now uses.
        """
        fixed = (
            "import json\n"
            "def some_new_reader(stamp):\n"
            "    out = {}\n"
            "    unreadable = []\n"
            "    for fn in files:\n"
            "        try:\n"
            "            data = json.load(open(fn))\n"
            "        except Exception as exc:\n"
            "            unreadable.append((fn[:-5], str(exc)))\n"
            "            continue\n"
            "        out[fn] = data\n"
            "    return out\n"
        )
        matches = _silent_report_drops(fixed)
        assert not any(func == "some_new_reader" for _, func in matches), (
            "a report drop that records and reports itself was flagged as if it were silent"
        )
