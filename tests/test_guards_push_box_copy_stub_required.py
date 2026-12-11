"""cassini-0t68: a test that reaches `lifecycle.launch()`/`lifecycle.start_run()`
in-process without stubbing `sync_mod.push_box_copy()` somewhere in the same
file runs push_box_copy() for real (it is called unconditionally at
lifecycle.py:1220, before any docker-specific setup). Under CASSINI_LOCAL=1 --
the exact override several of this project's own test fixtures set on
purpose, to exercise the local-exec branch against a fake `docker` on PATH --
push_box_copy()'s own rsync and (conditionally) `uv tool install --reinstall`
subprocess calls are LOCAL too: neither carries an "ssh" token in its argv, so
tests/conftest.py's network guard (deliberately scoped to only the real
network hop -- see tests/test_guards_no_network_in_fast_batch.py) never
catches them. Confirmed the actual mechanism behind cassini-4ykl's
install-drift bug, which reverted a manual fix 3+ times in one night: any
worktree's `make quality-fast`/pre-commit run could silently rsync its own
tree over this machine's shared `~/cassini` mirror and repoint the shared
`uv tool install` pointer.

tests/test_lifecycle.py's and tests/test_supervisor.py's `docker_argv`
fixtures, plus four standalone `lifecycle.start_run()` callers in
tests/test_lifecycle.py, had this exact gap; cassini-0t68 stubbed all of them
following the pattern tests/test_write_side_queries.py and tests/capture.py
already used correctly. This file pins the STRUCTURAL absence of the gap
across the whole suite going forward, not just the two files fixed today.

## Why AST rather than a text scan

A plain text/regex scan for "lifecycle.launch(" or ".start_run(" would also
match historical, accurate PROSE describing this exact function (docstrings,
comments, f-string assertion messages -- tests/test_one_way_in.py alone
carries several) and a meta-test's own STRING LITERAL fixture data
(tests/test_guards_no_execvp_salesagent_remote_run.py builds source snippets
containing "lifecycle.launch(...)" to feed its own nested AST parser). AST
node-typing distinguishes a real `ast.Call` naming `.launch`/`.start_run` from
either: a `Constant` string never re-parsed by this scan, a comment (which
`ast.parse` never sees at all), or an f-string's literal text segments.

## Why this is not a regex guard

The three checks below (`_calls_launch_or_start_run`, `_stubs_push_box_copy`,
and the file-level `is_offender`) all match on `ast.Call`/`ast.Assign` node
SHAPE, not a pattern over source text -- there is no regex to slip past, so
the positive/negative meta-tests below suffice on their own (no additional
"would-be-missed regex variant" case applies, the same carve-out
tests/test_guards_no_execvp_salesagent_remote_run.py's own AST guard uses).
"""

from __future__ import annotations

import ast
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent


def _calls_launch_or_start_run(tree: ast.AST) -> bool:
    """A real `Call` node naming `.launch(`/`.start_run(` as an attribute --
    e.g. `lifecycle.launch(...)`, `lifecycle.start_run(...)`, or this
    project's own `def launch(**kw): ... lifecycle.start_run(**defaults)`
    indirection. Never true for a string literal or comment mentioning the
    same text, because `ast.walk` only sees a `Constant` for those, not a
    nested `Call`."""
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("launch", "start_run")
        for node in ast.walk(tree)
    )


def _stubs_attr(tree: ast.AST, name: str) -> bool:
    """Either of this codebase's two real stubbing shapes, anywhere in the
    file (not necessarily the same function -- a shared fixture stubbing it
    once for every test in the file, tests/test_lifecycle.py's own
    `docker_argv`/tests/test_supervisor.py's own `docker_argv`, is exactly
    the pattern cassini-0t68 used):

    1. `monkeypatch.setattr(<anything>, name, <anything>)` -- the
       attribute-name argument is what matters, not which module object it
       is patched on (this codebase spells the target three different ways:
       `lifecycle.sync_mod`, `sync_mod`, `sync`).
    2. `<anything>.<name> = <anything>` -- a plain attribute assignment
       (tests/capture.py's own save/restore pattern, since it is a
       standalone recording script rather than a pytest test using
       `monkeypatch`).
    3. `_patched(<anything>, name, <anything>)` -- tests/engine_scenarios.py's
       setattr for the length of a block, which its recorders use for the
       same reason capture.py assigns: they run outside pytest.
    """
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "setattr":
            if any(isinstance(a, ast.Constant) and a.value == name for a in node.args):
                return True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_patched":
            if any(isinstance(a, ast.Constant) and a.value == name for a in node.args):
                return True
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute) and target.attr == name:
                    return True
    return False


def is_offender(source: str, filename: str = "<source>") -> bool:
    """True when `source` reaches `lifecycle.launch()`/`start_run()` for
    real anywhere in the file, and stubs `push_box_copy()` and/or
    `remote_preflight()` nowhere in it -- cassini-qwv9 added the second call
    right beside the first at the same point in `start_run()`, with the same
    real-subprocess-reach consequence for an unstubbed test."""
    tree = ast.parse(source, filename=filename)
    if not _calls_launch_or_start_run(tree):
        return False
    return not _stubs_attr(tree, "push_box_copy") or not _stubs_attr(tree, "remote_preflight")


class TestTheGuardCatchesTheOriginalGap:
    """Meta-tests: prove the checker distinguishes the removed shape from
    prose/an already-stubbed file before trusting it against the real tree."""

    def test_an_unstubbed_start_run_call_is_caught(self) -> None:
        source = """
def test_something(docker_argv):
    lifecycle.start_run(wid="x", worktree="w", branch=None, run_id="r",
                         base="/tmp", workdir="/tmp/w", suites=(), command=["true"])
"""
        assert is_offender(source, filename="buggy.py")

    def test_an_unstubbed_launch_call_is_caught(self) -> None:
        source = """
def test_something(docker_argv):
    lifecycle.launch(kind=labels.Kind.TEST, wid="x", worktree="w", branch="main",
                      base="/tmp", workdir="/tmp/w", suites=("unit",), command=["true"])
"""
        assert is_offender(source, filename="buggy2.py")

    def test_stubbing_via_lifecycle_sync_mod_clears_it(self) -> None:
        """The exact pattern this ticket's own fix uses."""
        source = """
def docker_argv(monkeypatch):
    monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
    monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)


def test_something(docker_argv):
    lifecycle.start_run(wid="x", worktree="w", branch=None, run_id="r",
                         base="/tmp", workdir="/tmp/w", suites=(), command=["true"])
"""
        assert not is_offender(source, filename="fixed.py")

    def test_stubbing_via_a_bare_sync_module_reference_also_clears_it(self) -> None:
        """tests/test_write_side_queries.py's own spelling of the same stub."""
        source = """
def test_something(monkeypatch):
    monkeypatch.setattr(sync, "push_box_copy", lambda: None)
    monkeypatch.setattr(sync, "remote_preflight", lambda base: None)
    lifecycle.start_run(wid="x", worktree="w", branch=None, run_id="r",
                         base="/tmp", workdir="/tmp/w", suites=(), command=["true"])
"""
        assert not is_offender(source, filename="fixed2.py")

    def test_stubbing_via_plain_attribute_assignment_also_clears_it(self) -> None:
        """tests/capture.py's own save/restore shape (no `monkeypatch`, a
        standalone script)."""
        source = """
def record():
    real_push = sync_mod.push_box_copy
    real_preflight = sync_mod.remote_preflight
    sync_mod.push_box_copy = lambda: None
    sync_mod.remote_preflight = lambda base: None
    try:
        lifecycle.start_run(wid="x", worktree="w", branch=None, run_id="r",
                             base="/tmp", workdir="/tmp/w", suites=(), command=["true"])
    finally:
        sync_mod.push_box_copy = real_push
        sync_mod.remote_preflight = real_preflight
"""
        assert not is_offender(source, filename="fixed3.py")

    def test_stubbing_via_the_scenario_recorders_block_setattr_also_clears_it(self) -> None:
        """tests/engine_scenarios.py's own shape: `_patched()` for a block."""
        source = """
def stand_ins():
    with _patched(lifecycle.sync_mod, "push_box_copy", lambda: None):
        with _patched(lifecycle.sync_mod, "remote_preflight", lambda base: None):
            lifecycle.start_run(wid="x", worktree="w", branch=None, run_id="r",
                                 base="/tmp", workdir="/tmp/w", suites=(), command=["true"])
"""
        assert not is_offender(source, filename="fixed4.py")

    def test_another_call_naming_the_attribute_does_not_clear_it(self) -> None:
        """Only the two setattr shapes count: a call that merely passes the
        name as a string is not a stub."""
        source = """
def test_something():
    print("push_box_copy", "remote_preflight")
    lifecycle.start_run(wid="x", worktree="w", branch=None, run_id="r",
                         base="/tmp", workdir="/tmp/w", suites=(), command=["true"])
"""
        assert is_offender(source, filename="not-fixed.py")

    def test_push_box_copy_stubbed_alone_is_still_caught(self) -> None:
        """cassini-qwv9: remote_preflight() sits right beside push_box_copy()
        at the same point in start_run() -- stubbing only the first still
        leaves the second reaching the network for real."""
        source = """
def docker_argv(monkeypatch):
    monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)


def test_something(docker_argv):
    lifecycle.start_run(wid="x", worktree="w", branch=None, run_id="r",
                         base="/tmp", workdir="/tmp/w", suites=(), command=["true"])
"""
        assert is_offender(source, filename="half-fixed.py")

    def test_prose_mentioning_launch_is_not_flagged(self) -> None:
        """Docstrings, comments and f-string assertion messages naming
        `lifecycle.launch()`/`.start_run(` in plain text -- never a `Call`
        node -- must stay legal. tests/test_one_way_in.py alone carries
        several of these post-fix."""
        source = '''
def test_it():
    """main.py calls lifecycle.launch(), which is THE one entry point."""
    assert "lifecycle.launch(" in src, f"expected lifecycle.launch() in {src}"
'''
        assert not is_offender(source, filename="prose.py")

    def test_a_string_literal_fixture_naming_the_call_is_not_flagged(self) -> None:
        """tests/test_guards_no_execvp_salesagent_remote_run.py's own shape:
        a source SNIPPET, as a string, fed to a nested `ast.parse()` this
        scan never re-parses."""
        source = '''
def test_the_fixed_profile_driven_run_is_not_flagged() -> None:
    source = """
def run(ctx):
    name = lifecycle.launch(kind=labels.Kind.RUN, command=run_argv(prof, args=args, workdir=dest))
"""
    assert execs_of_salesagent_remote_run(source, filename="fixed.py") == []
'''
        assert not is_offender(source, filename="meta_guard.py")

    def test_a_file_with_no_launch_reach_at_all_is_not_flagged(self) -> None:
        """`sidecar.ensure_sidecar(daemon.observer(), daemon.mutator(), )`-only tests never reach push_box_copy
        -- there is nothing here for this guard to require a stub for."""
        source = """
def test_something(docker_argv):
    sidecar.ensure_sidecar(daemon.observer(), daemon.mutator(), "sa-deadbeef", worktree="w")
"""
        assert not is_offender(source, filename="unrelated.py")


class TestNoTestFileReintroducesTheGap:
    """The ratchet over the real source tree. Fails by naming the file so a
    reintroduction (a new fixture, a new direct start_run() caller) is caught
    immediately rather than rediscovered the way cassini-0t68 was."""

    def test_no_test_file_reaches_launch_without_stubbing_push_box_copy(self) -> None:
        offenders: list[str] = []
        for path in sorted(ROOT.glob("*.py")):
            if path.name == "test_guards_push_box_copy_stub_required.py":
                continue  # this file's own meta-test fixtures are source SNIPPETS, not real calls
            source = path.read_text()
            if is_offender(source, filename=path.name):
                offenders.append(path.name)
        assert not offenders, (
            "the following test files reach lifecycle.launch()/start_run() without stubbing "
            "sync_mod.push_box_copy() and/or sync_mod.remote_preflight() anywhere in the file -- under "
            "CASSINI_LOCAL=1 the first runs a REAL local rsync/uv-tool-install against this machine's "
            "shared ~/cassini mirror and install pointer (cassini-0t68, the confirmed mechanism behind "
            "cassini-4ykl's install-drift bug), and the second (cassini-qwv9) reaches a real local "
            "subprocess right beside it:\n  " + "\n  ".join(offenders)
        )
