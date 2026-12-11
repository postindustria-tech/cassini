"""STRUCTURAL GUARD for cassini-yzhf's disease: a `results.pull_reports(...)`
call with no `try`/`except` naming `lifecycle.DaemonRefused` (or a broader
exception type that would still catch it) around it.

`results.pull_reports()` rides `sync.rsync_pull()` -> `sync._transport()`,
which (cassini-5e24) calls `runtime.verified_daemon()` unconditionally on its
remote branch -- so a genuine daemon handshake refusal during an ordinary,
READ-ONLY `cassini status`/`cassini fetch` can raise `lifecycle.DaemonRefused`
out of this call at any time. `reconcile()`'s own comment above its one call
site is explicit this pull "must never fail a run" -- an unwrapped call
crashes the whole invocation uncaught instead, exactly the incident cassini-
yzhf fixed at `main.py`'s one production call site (line ~1565).

The disease is one exact call shape (SYNTACTIC, per cassini-yzhf's own
codebase-scan notes -- `results.pull_reports()` has exactly one production
caller in the whole codebase), not a re-implemented rule under different
names, so an AST match on the call site -- and on whether it sits inside a
`try` whose handlers would catch `DaemonRefused` -- is the right tool, the
same reasoning tests/test_guards_bounded_docker_wait.py's own docstring gives
for its sibling guard.

Allowlist may only SHRINK, same ratchet as every other guard's ALLOWLIST in
this suite (test_import_boundaries.py, test_guards_bounded_docker_wait.py).
It is empty today: cassini-yzhf's fix wrapped the one real call site, and no
other production call exists to allowlist.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, rel

# (filename, lineno) -> reason. A stale entry (naming a line that no longer
# offends) is caught by test_the_allowlist_only_shrinks below. Empty today --
# see module docstring.
ALLOWLIST: dict[tuple[str, int], str] = {}


def _is_pull_reports_call(node: ast.AST) -> bool:
    """Matches `results.pull_reports(...)` -- the one production call shape
    cassini-yzhf's codebase-scan found (main.py's own `from cassini import
    results` binding, never a bare `pull_reports(...)` import elsewhere)."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return isinstance(func, ast.Attribute) and func.attr == "pull_reports"


def _exception_names(expr: ast.expr) -> set[str]:
    """The bare name(s) an `except` clause's type expression names --
    `lifecycle.DaemonRefused` (Attribute), a bare `DaemonRefused` (Name), or a
    tuple of either (`except (lifecycle.DaemonRefused, OSError):`)."""
    if isinstance(expr, ast.Attribute):
        return {expr.attr}
    if isinstance(expr, ast.Name):
        return {expr.id}
    if isinstance(expr, ast.Tuple):
        names: set[str] = set()
        for elt in expr.elts:
            names |= _exception_names(elt)
        return names
    return set()


def _handles_daemon_refused(node: ast.Try) -> bool:
    """Whether ANY handler on this `try` would catch a raised
    `DaemonRefused` -- an explicit `except lifecycle.DaemonRefused`/`except
    DaemonRefused`, a broader `except Exception`/`except BaseException` that
    would still catch it (the same tolerant shape
    `remote_manifest_unchecked()`/`_remote_recorded_cap()` already use
    elsewhere in main.py), or a bare `except:` (catches everything)."""
    for handler in node.handlers:
        if handler.type is None:
            return True
        names = _exception_names(handler.type)
        if names & {"DaemonRefused", "Exception", "BaseException"}:
            return True
    return False


def _unprotected_pull_reports_calls(path: Path) -> list[int]:
    """Line numbers of `results.pull_reports(...)` calls in `path` that are
    NOT inside a `try` block whose handlers would catch `DaemonRefused`."""
    tree = ast.parse(path.read_text())
    protected: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try) or not _handles_daemon_refused(node):
            continue
        for stmt in node.body:
            for sub in ast.walk(stmt):
                if _is_pull_reports_call(sub):
                    protected.add(id(sub))
    out: list[int] = []
    for node in ast.walk(tree):
        if _is_pull_reports_call(node) and id(node) not in protected:
            out.append(node.lineno)
    return out


def test_every_pull_reports_call_is_wrapped_or_allowlisted():
    offenders: dict[str, list[int]] = {}
    for path in modules():
        unexplained = [ln for ln in _unprotected_pull_reports_calls(path) if (rel(path), ln) not in ALLOWLIST]
        if unexplained:
            offenders[rel(path)] = unexplained
    assert offenders == {}, (
        f"{offenders} call results.pull_reports() with no try/except that would catch "
        "lifecycle.DaemonRefused, and no ALLOWLIST entry here -- cassini-yzhf's disease: a genuine "
        "daemon refusal during this courtesy pull crashes the whole invocation uncaught. Either wrap "
        "the call (see main.py's reconcile() for the pattern), or add an ALLOWLIST entry here "
        "explaining why an uncaught DaemonRefused is safe at that call site."
    )


def test_the_allowlist_only_shrinks():
    """A stale entry documents debt already repaid -- the same ratchet
    tests/test_guards_bounded_docker_wait.py's own ALLOWLIST test enforces."""
    for filename, lineno in ALLOWLIST:
        assert lineno in _unprotected_pull_reports_calls(PKG / filename), (
            f"{filename}:{lineno} is allowlisted but no longer offends -- remove the stale entry."
        )


class TestTheGuardWouldCatchANewUnwrappedCall:
    """Meta-tests -- positive and negative. AST-based, not regex, so there is
    no regex-slip case to pin (non-regex guards need only these two, same as
    test_guards_bounded_docker_wait.py's own meta-tests)."""

    def test_positive_a_bare_call_with_no_try_at_all_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("pulled = results.pull_reports(dest, root)\n")
        assert _unprotected_pull_reports_calls(probe) == [1]

    def test_positive_a_try_that_does_not_catch_daemon_refused_is_still_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text(
            "try:\n    pulled = results.pull_reports(dest, root)\nexcept manifest.ManifestMissing:\n    pulled = None\n"
        )
        assert _unprotected_pull_reports_calls(probe) == [2]

    def test_negative_a_try_except_lifecycle_daemon_refused_is_not_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text(
            "try:\n"
            "    pulled = results.pull_reports(dest, root)\n"
            "except lifecycle.DaemonRefused as exc:\n"
            "    pulled = results.PullResult(reports=False, manifest=False)\n"
        )
        assert _unprotected_pull_reports_calls(probe) == []

    def test_negative_a_try_except_bare_daemon_refused_is_not_caught(self, tmp_path):
        """`except DaemonRefused:` (no module qualifier) protects too -- a
        caller that imported the class directly."""
        probe = tmp_path / "probe.py"
        probe.write_text(
            "try:\n    pulled = results.pull_reports(dest, root)\nexcept DaemonRefused:\n    pulled = None\n"
        )
        assert _unprotected_pull_reports_calls(probe) == []

    def test_negative_a_broad_except_exception_is_not_caught(self, tmp_path):
        """A broader `except Exception` also catches DaemonRefused -- the
        same tolerant shape remote_manifest_unchecked()/_remote_recorded_cap()
        already use elsewhere in main.py."""
        probe = tmp_path / "probe.py"
        probe.write_text("try:\n    pulled = results.pull_reports(dest, root)\nexcept Exception:\n    pulled = None\n")
        assert _unprotected_pull_reports_calls(probe) == []

    def test_negative_a_non_pull_reports_call_is_not_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("pulled = results.attribute(root, run_id)\n")
        assert _unprotected_pull_reports_calls(probe) == []
