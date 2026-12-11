"""STRUCTURAL GUARD for cassini-4b97's disease: a call that reaches the daemon
through `runtime.verified_daemon()`'s blanket precondition, with no
`try`/`except` naming `lifecycle.DaemonRefused` (or a broader exception type
that would still catch it) around it.

Four call names are guarded, and the set has grown twice for the same reason
each time -- a fix reached only the sites its own ticket happened to name:

    resolve_supervisor  cassini-mni9 (containers/logs/follow), then
    follow_supervisor   cassini-4b97 (test()'s and run()'s own calls)
    launch              cassini-yzr3
    sync_tree           cassini-yzr3

All four reach the daemon (the first two through `docker_cli()`, the last two
through `run_remote()`), and `verified_daemon()` (cassini-ockg) raises
`lifecycle.DaemonRefused` unconditionally on a genuine handshake refusal. An
unwrapped call crashes the whole invocation with a traceback instead of
degrading to the honest `note(...)` + `typer.Exit(2)` every sibling command
already gives.

## One exit code, at every site

`typer.Exit(2)` everywhere, including at the write-side `sync_tree()` calls --
cassini-yzr3 settled that deliberately rather than giving the destructive
precondition a louder code of its own. cassini-i480's precedent (written down
at `run()`'s own follow handler, which gives up run's documented 75 to honour
it) is that "could not reach the daemon" must stay distinguishable from every
OTHER outcome across every command; a second code for one of these calls would
make one condition map to two codes depending on which of cassini's internal
calls ran first. Which step did not happen is information, and it belongs in
the message. See
tests/test_daemon_refused_reporting.py::TestTheLaunchAndSyncCallSitesDegradeCleanlyOnARefusal
for the full argument and the behavioural proof.

The disease is one exact call shape per name (SYNTACTIC, per cassini-4b97's and
cassini-yzr3's own codebase-scan notes -- all four functions have a small,
enumerable set of production callers, every one of them in `main.py`), not a
re-implemented rule under different names, so an AST match on the call site --
and on whether it sits inside a `try` whose handlers would catch
`DaemonRefused` -- is the right tool, same reasoning
tests/test_guards_pull_reports_daemon_refused_wrapped.py (cassini-yzhf's
sibling guard) already gives, and this file is deliberately that guard's shape
adapted to several call names instead of one.

Allowlist may only SHRINK, same ratchet as every other guard's ALLOWLIST in
this suite (test_import_boundaries.py, test_guards_bounded_docker_wait.py,
test_guards_pull_reports_daemon_refused_wrapped.py). It is empty today:
cassini-mni9, cassini-4b97 and cassini-yzr3 together wrapped every production
call site.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, rel

_GUARDED_ATTRS = {"resolve_supervisor", "follow_supervisor", "launch", "sync_tree"}

# (filename, lineno) -> reason. A stale entry (naming a line that no longer
# offends) is caught by test_the_allowlist_only_shrinks below. Empty today --
# see module docstring.
ALLOWLIST: dict[tuple[str, int], str] = {}


def _is_guarded_call(node: ast.AST) -> bool:
    """Matches `<anything>.<guarded name>(...)` -- the call shapes
    cassini-4b97's and cassini-yzr3's codebase-scans found (main.py's own
    `from cassini import lifecycle` / `from cassini import sync as sync_mod`
    bindings, never a bare unqualified import elsewhere).

    Matched on the ATTRIBUTE NAME alone, so an unrelated `something.launch(...)`
    added later would be flagged too. That is the safe direction: the failure
    mode is a false positive demanding an ALLOWLIST entry with a written reason,
    not a missed instance, and the scan finds no such call today."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return isinstance(func, ast.Attribute) and func.attr in _GUARDED_ATTRS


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
    would still catch it, or a bare `except:` (catches everything)."""
    for handler in node.handlers:
        if handler.type is None:
            return True
        names = _exception_names(handler.type)
        if names & {"DaemonRefused", "Exception", "BaseException"}:
            return True
    return False


def _unprotected_guarded_calls(path: Path) -> list[int]:
    """Line numbers of guarded calls in `path` that are NOT inside a `try` block
    whose handlers would catch `DaemonRefused`."""
    tree = ast.parse(path.read_text())
    protected: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try) or not _handles_daemon_refused(node):
            continue
        for stmt in node.body:
            for sub in ast.walk(stmt):
                if _is_guarded_call(sub):
                    protected.add(id(sub))
    out: list[int] = []
    for node in ast.walk(tree):
        if _is_guarded_call(node) and id(node) not in protected:
            out.append(node.lineno)
    return out


def test_every_daemon_precondition_call_is_wrapped_or_allowlisted():
    offenders: dict[str, list[int]] = {}
    for path in modules():
        unexplained = [ln for ln in _unprotected_guarded_calls(path) if (rel(path), ln) not in ALLOWLIST]
        if unexplained:
            offenders[rel(path)] = unexplained
    assert offenders == {}, (
        f"{offenders} call one of {sorted(_GUARDED_ATTRS)} with no try/except that would catch "
        "lifecycle.DaemonRefused, and no ALLOWLIST entry here -- cassini-4b97's/cassini-yzr3's "
        "disease: every one of these reaches runtime.verified_daemon(), so a genuine handshake "
        "refusal at this call site crashes the whole invocation uncaught. Either wrap the call "
        "(see main.py's test()/run() for the pattern -- note()+typer.Exit(2), the same code at "
        "every site), or add an ALLOWLIST entry here explaining why an uncaught DaemonRefused is "
        "safe at that call site."
    )


def test_the_allowlist_only_shrinks():
    """A stale entry documents debt already repaid -- the same ratchet
    tests/test_guards_pull_reports_daemon_refused_wrapped.py's own ALLOWLIST
    test enforces."""
    for filename, lineno in ALLOWLIST:
        assert lineno in _unprotected_guarded_calls(PKG / filename), (
            f"{filename}:{lineno} is allowlisted but no longer offends -- remove the stale entry."
        )


class TestTheGuardWouldCatchANewUnwrappedCall:
    """Meta-tests -- positive and negative. AST-based, not regex, so there is
    no regex-slip case to pin (non-regex guards need only these two, same as
    test_guards_pull_reports_daemon_refused_wrapped.py's own meta-tests)."""

    def test_positive_a_bare_resolve_supervisor_call_with_no_try_at_all_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("match = lifecycle.resolve_supervisor(wid, running_only=True)\n")
        assert _unprotected_guarded_calls(probe) == [1]

    def test_positive_a_bare_follow_supervisor_call_with_no_try_at_all_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("rc = lifecycle.follow_supervisor(wid, container=name)\n")
        assert _unprotected_guarded_calls(probe) == [1]

    def test_positive_a_bare_launch_call_with_no_try_at_all_is_caught(self, tmp_path):
        """cassini-yzr3's first half. A multi-line keyword call, because that is
        the shape all three real launch sites have -- the reported lineno must
        be the call's own first line, not the closing paren."""
        probe = tmp_path / "probe.py"
        probe.write_text("name = lifecycle.launch(\n    kind=labels.Kind.RUN,\n    wid=wid,\n)\n")
        assert _unprotected_guarded_calls(probe) == [1]

    def test_positive_a_bare_sync_tree_call_with_no_try_at_all_is_caught(self, tmp_path):
        """cassini-yzr3's second half -- the write-side precondition, guarded
        with the same exit code as everything else here."""
        probe = tmp_path / "probe.py"
        probe.write_text("sync_mod.sync_tree(root, BASE, wid, include=prof.sync_include)\n")
        assert _unprotected_guarded_calls(probe) == [1]

    def test_positive_a_try_that_does_not_catch_daemon_refused_is_still_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text(
            "try:\n    rc = lifecycle.follow_supervisor(wid, container=name)\n"
            "except lifecycle.Unobserved as exc:\n    rc = 2\n"
        )
        assert _unprotected_guarded_calls(probe) == [2]

    def test_negative_a_try_except_lifecycle_daemon_refused_is_not_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text(
            "try:\n"
            "    rc = lifecycle.follow_supervisor(wid, container=name)\n"
            "except lifecycle.DaemonRefused as exc:\n"
            "    note(f'could not reach the daemon: {exc}', WARN)\n"
            "    raise typer.Exit(2) from None\n"
        )
        assert _unprotected_guarded_calls(probe) == []

    def test_negative_a_try_except_bare_daemon_refused_is_not_caught(self, tmp_path):
        """`except DaemonRefused:` (no module qualifier) protects too -- a
        caller that imported the class directly."""
        probe = tmp_path / "probe.py"
        probe.write_text(
            "try:\n    match = lifecycle.resolve_supervisor(wid)\nexcept DaemonRefused:\n    match = None\n"
        )
        assert _unprotected_guarded_calls(probe) == []

    def test_negative_a_broad_except_exception_is_not_caught(self, tmp_path):
        """A broader `except Exception` also catches DaemonRefused -- the
        same tolerant shape remote_manifest_unchecked()/_remote_recorded_cap()
        already use elsewhere in main.py."""
        probe = tmp_path / "probe.py"
        probe.write_text(
            "try:\n    rc = lifecycle.follow_supervisor(wid, container=name)\nexcept Exception:\n    rc = 2\n"
        )
        assert _unprotected_guarded_calls(probe) == []

    def test_negative_a_wrapped_sync_tree_call_is_not_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text(
            "try:\n"
            "    sync_mod.sync_tree(root, BASE, wid)\n"
            "except lifecycle.DaemonRefused as exc:\n"
            "    note(f'could not reach the daemon: {exc}', WARN)\n"
            "    raise typer.Exit(2) from None\n"
        )
        assert _unprotected_guarded_calls(probe) == []

    def test_negative_a_call_with_a_different_attribute_name_is_not_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text("found = lifecycle.containers_for(wid, run_id=run_id)\n")
        assert _unprotected_guarded_calls(probe) == []
