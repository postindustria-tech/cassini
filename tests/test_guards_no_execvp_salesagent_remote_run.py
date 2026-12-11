"""`cassini` itself never execs the private `salesagent-remote-run` script.

## The bug this pins (cassini-59s.1)

`cassini run` used to be `os.execvp("salesagent-remote-run", [...])` — the
ONLY offload entry point that did not go through `lifecycle.launch()`
in-process, shelling out to a private, uncommitted script instead
(`bin/salesagent-remote-run`'s own header: "PRIVATE: lives in ~/.local/bin,
NEVER committed to the repo"). `cassini run` now builds its own supervisor
command from the repo's `profile.run_command`, the same way `cassini test`
already builds its slice command from `profile.command`/`profile.slice_command`
— one way to put work on the box (tests/test_one_way_in.py), for the full-run
path too.

Fixed in this repo by removing the exec call, not by teaching this test to
accept both shapes: a future edit that reintroduces `os.execvp(...,
"salesagent-remote-run", ...)` anywhere in `cassini/*.py` is exactly the
regression this guard exists to catch, so it fails by naming the file and
line rather than waiting to be rediscovered against a stale-labelled green
run. `bin/salesagent-remote-run` itself is UNTOUCHED and out of scope
(cassini-59s.6 owns retiring it) — this guard only checks `cassini/*.py`,
the package that decides how a run is LAUNCHED, not the wrapper script
cassini-59s.6 will eventually shim or delete.

## Why AST rather than a text scan

A plain `grep salesagent-remote-run cassini/*.py` also matches historical,
accurate prose (docstrings, comments) describing the still-untouched wrapper
script — main.py alone carries a dozen such mentions post-fix. The disease is
narrower: a `os.execvp`/`os.execv`/`os.execvpe` CALL naming the string, not
any mention of it in text. AST-walking for that specific call shape is what
lets this guard ratchet the real behaviour without also banning the prose
that documents the (still real, still tracked) private script.
"""

from __future__ import annotations

import ast
import pathlib

from tests.package_scan import modules

ROOT = pathlib.Path(__file__).resolve().parent.parent

EXEC_FUNCS = {"execvp", "execv", "execvpe", "execve", "execl", "execlp"}
NEEDLE = "salesagent-remote-run"


def _is_os_exec_call(call: ast.Call) -> bool:
    func = call.func
    if isinstance(func, ast.Attribute):
        return func.attr in EXEC_FUNCS and isinstance(func.value, ast.Name) and func.value.id == "os"
    return isinstance(func, ast.Name) and func.id in EXEC_FUNCS


def _mentions_needle(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Constant) and isinstance(n.value, str) and NEEDLE in n.value for n in ast.walk(node))


def execs_of_salesagent_remote_run(source: str, filename: str = "<source>") -> list[str]:
    """Every `os.exec*(...)` call whose argv names `salesagent-remote-run`,
    anywhere in the arg list (the binary name, or an argv element). Returns
    "filename:lineno" strings, one per offending call."""
    tree = ast.parse(source, filename=filename)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _is_os_exec_call(node) and _mentions_needle(node):
            offenders.append(f"{filename}:{node.lineno}")
    return offenders


class TestTheGuardCatchesTheOriginalBug:
    """Meta-tests: prove the checker distinguishes the removed shape from
    ordinary prose/other exec calls before trusting it against the real tree."""

    def test_the_removed_execvp_call_is_caught(self) -> None:
        source = """
def run(ctx):
    os.execvp("salesagent-remote-run", ["salesagent-remote-run", *ctx.args])
"""
        offenders = execs_of_salesagent_remote_run(source, filename="buggy.py")
        assert offenders == ["buggy.py:3"]

    def test_the_fixed_profile_driven_run_is_not_flagged(self) -> None:
        source = """
def run(ctx):
    name = lifecycle.launch(kind=labels.Kind.RUN, command=run_argv(prof, args=args, workdir=dest))
"""
        assert execs_of_salesagent_remote_run(source, filename="fixed.py") == []

    def test_a_docstring_or_comment_mentioning_the_name_is_not_flagged(self) -> None:
        """Prose describing the still-untouched `bin/salesagent-remote-run`
        script (main.py carries a dozen such lines post-fix) must stay legal —
        the disease is the CALL, not the mention."""
        source = '''
def sync():
    """`cassini sync` is what bin/salesagent-remote-run shells out to."""
'''
        assert execs_of_salesagent_remote_run(source, filename="prose.py") == []

    def test_an_unrelated_exec_call_is_not_flagged(self) -> None:
        """A real `os.execvp` of something else entirely (e.g. re-exec'ing
        this same process) must not trip on the function name alone."""
        source = """
def reexec():
    os.execvp(sys.executable, [sys.executable, *sys.argv])
"""
        assert execs_of_salesagent_remote_run(source, filename="other_exec.py") == []

    def test_the_needle_in_an_argv_element_rather_than_the_binary_name_is_caught(self) -> None:
        """Not anchored to argument POSITION — a call that names it only in
        the argv list (not as the binary itself) is the same disease."""
        source = """
def run(ctx):
    os.execvp("cassini-shim", ["salesagent-remote-run", *ctx.args])
"""
        offenders = execs_of_salesagent_remote_run(source, filename="argv_only.py")
        assert offenders == ["argv_only.py:3"]


def test_cassini_package_execs_salesagent_remote_run_nowhere() -> None:
    """The ratchet over the real source tree (cassini-59s.1's own codebase-scan
    row #1: main.py:1067's `os.execvp("salesagent-remote-run", ...)` was the
    ONLY exec of it; the other 16 hits were prose, allowlisted). Fails by
    naming the file and line so a reintroduction is caught immediately."""
    offenders: list[str] = []
    for path in modules():
        source = path.read_text()
        offenders.extend(execs_of_salesagent_remote_run(source, filename=str(path.relative_to(ROOT))))
    assert not offenders, (
        "cassini/*.py execs the private, uncommitted 'salesagent-remote-run' script again -- the "
        "exact disease cassini-59s.1 removed (a full run must go through lifecycle.launch() "
        "in-process, like every other entry point, built from the repo's own profile.run_command):\n  "
        + "\n  ".join(offenders)
    )
