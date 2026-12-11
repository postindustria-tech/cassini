"""cassini-5kxe: a function that kills a run must re-ask whether the run
actually stopped.

## The disease

`kill.kill_supervisor()` returns what it *attempted* -- the supervisors it
removed, the stack it reaped, what it spared. It cannot return whether the
worktree is now quiet, because the leftover that keeps it busy is created BY
the SIGKILL (run_all_tests.sh's `trap cleanup EXIT` never fires) and carries no
run-id label for a scoped query to find. So a caller that grades the kill from
that return value alone can, and did, report "killed supervisor f564073741f4"
about a worktree that went on refusing the next `cassini run`.

cassini-souh fixed that for `cassini kill`. The identical defect then shipped a
second time in `stats_app.py`'s TUI 'k' handler (cassini-5kxe) -- not because
anyone disagreed with souh, but because the predicate souh wrote lived in
main.py, which is the top of the import graph, so the second consumer could not
reach it and silently went without one.

`state.run_work_still_live()` is the cure: ONE predicate, in the module that
owns liveness reads, that every kill consumer calls. This guard is what stops a
third consumer from being added without it.

cassini-zz1l then gave the kill ONE consumer: `kill.kill_run` runs the kill,
its widening and fallback, and the re-poll, and builds the record both surfaces
render. The guard now also pins that nothing else calls the primitive.

## What counts as an offence

A function that calls `kill.kill_supervisor(...)` (or the bare
`kill_supervisor(...)`) anywhere in its body, and does NOT call
`run_work_still_live(...)` anywhere in that same function.

Deliberately function-scoped rather than module-scoped: "this file re-polls
somewhere" is not the claim worth pinning -- the re-poll has to be on the path
that reports the outcome, and a module-level check would pass for a file whose
kill and whose re-poll live in two functions that never run together.

## Why AST rather than a text scan

Same reason the sibling guards give (test_guards_host_named_in_prose_carries_
provenance.py): this file's own docstring names both functions repeatedly, and
a text scan would grade its own explanation as an offender. `ast.walk` never
sees a comment, and sees a docstring only as a `Constant` it never re-parses.

Being shape-based rather than regex-based, positive and negative meta-tests are
sufficient on their own -- there is no regex for a "would-be-missed" spelling
to slip past. The one genuine INDIRECTION (reaching the predicate through the
module, `state.run_work_still_live`, versus a bare imported name) is meta-tested
anyway, because that one is a shape rather than a spelling.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# (filename, function name) -> why this kill may stand without a re-poll.
#
# EMPTY, and that is the point. `lifecycle.kill_supervisor`'s own definition is
# not in here because it is the primitive, not a consumer: it is what the
# re-poll is asked ABOUT, and it already reports `still_live` as measured
# DURING the kill. Adding an entry is a decision -- it must say why, and it
# means one more place a user can be told a run stopped when it did not.
ALLOWLIST: dict[tuple[str, str], str] = {}

_KILL = "kill_supervisor"
_RECHECK = "run_work_still_live"


def _calls(node: ast.AST, name: str) -> bool:
    """A real Call to `name()` / `<module>.name()` anywhere inside `node`."""
    for n in ast.walk(node):
        if not isinstance(n, ast.Call):
            continue
        func = n.func
        if isinstance(func, ast.Name) and func.id == name:
            return True
        if isinstance(func, ast.Attribute) and func.attr == name:
            return True
    return False


def offending_functions(source: str, filename: str = "<source>") -> list[str]:
    """Every function killing a run without re-asking whether it stopped."""
    tree = ast.parse(source, filename=filename)
    offenders = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if (filename, node.name) in ALLOWLIST:
            continue
        # The primitive itself is not a consumer of its own outcome.
        if node.name == _KILL:
            continue
        if _calls(node, _KILL) and not _calls(node, _RECHECK):
            offenders.append(f"{filename}: {node.name}()")
    return offenders


def package_offenders(root: Path = PKG) -> list[str]:
    offenders: list[str] = []
    for path in modules(root):
        offenders += offending_functions(path.read_text(), filename=rel(path, root))
    return offenders


def _functions_calling(name: str, root: Path = PKG) -> set[tuple[str, str]]:
    """(module, function) for every function in the package that calls `name`."""
    return {
        (rel(path, root), node.name)
        for path in modules(root)
        for node in ast.walk(ast.parse(path.read_text(), filename=rel(path, root)))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _calls(node, name)
    }


def test_no_kill_reports_its_outcome_without_re_polling_liveness():
    offenders = package_offenders()
    assert offenders == [], (
        f"{offenders}\n\nA function that kills a run must call "
        f"state.run_work_still_live() before it reports the outcome -- cassini-5kxe. "
        f"kill_supervisor()'s return value says what was ATTEMPTED, not whether the "
        f"worktree is now quiet: the leftover that keeps it busy is created by the "
        f"SIGKILL itself and carries no run-id label, so a scoped kill genuinely "
        f"removes a supervisor and genuinely leaves work running. That is how "
        f"`cassini kill` (cassini-souh) and then the stats TUI (cassini-5kxe) each "
        f"came to report success about a run that never stopped."
    )


def test_the_allowlist_only_shrinks():
    assert len(ALLOWLIST) == 0, (
        f"the allowlist is empty by construction and must stay that way unless a kill "
        f"appears whose caller genuinely cannot be told whether it worked: {ALLOWLIST}"
    )


def _killers(root: Path = PKG) -> set[tuple[str, str]]:
    """Every function in the package that calls kill_supervisor, the primitive excepted."""
    return {(module, function) for module, function in _functions_calling(_KILL, root) if function != _KILL}


def test_the_one_kill_procedure_is_the_only_consumer_and_is_scanned():
    """A guard that silently stops matching is worse than none.

    cassini-zz1l: `cassini kill` and the stats TUI's 'k' handler each called
    kill_supervisor and re-polled for a verdict of their own, and this test
    pinned BOTH as consumers -- which kept the duplicate alive rather than
    merging it. The procedure is `kill.kill_run` now (cassini-ry7g.2 moved it out
    of lifecycle.py, which holds no observer), built once where the
    kill happens, and it must be the ONLY function that calls the primitive: a
    second caller is a second verdict. Pinned by name, so a rename cannot turn
    the scan above into a no-op that keeps passing.
    """
    assert _killers() == {("kill.py", "kill_run")}, (
        f"kill_supervisor is called outside kill.kill_run: {sorted(_killers())}. Call kill_run and "
        "render its Killed.verdict, so every surface reports one record of what the kill did (cassini-zz1l)."
    )


def test_both_surfaces_kill_through_the_one_procedure():
    """The two surfaces that kill on a user's word are still kills: they reach
    the daemon through kill_run, not around it."""
    seen = _functions_calling("kill_run")
    assert {("main.py", "kill"), ("stats_app.py", "_kill_and_notify")} <= seen, (
        f"cassini kill or the stats TUI kill handler no longer kills through kill.kill_run: {sorted(seen)}"
    )


class TestTheGuardItselfIsSound:
    def test_a_kill_with_no_recheck_is_caught(self):
        source = """
def _kill_and_notify(self, wid, run_id):
    killed = lifecycle.kill_supervisor(wid, run_id=run_id)
    if killed.supervisors:
        self.notify(f"killed {len(killed)} container(s) for {wid}")
"""
        assert offending_functions(source, filename="buggy.py") == ["buggy.py: _kill_and_notify()"]

    def test_a_kill_in_the_fleet_is_caught_and_counted_as_a_second_caller(self, tmp_path):
        """The scans read subpackages (cassini-2i57.2): a fleet function that
        kills without re-polling is an offender, and a second caller of the
        primitive, each named by its path inside the package."""
        source = (
            "def _kill_and_notify(self, wid, run_id):\n    killed = lifecycle.kill_supervisor(wid, run_id=run_id)\n"
        )
        root = plant(tmp_path, {"fleet/reconcile.py": source})

        assert package_offenders(root) == ["fleet/reconcile.py: _kill_and_notify()"]
        assert _killers(root) == {("fleet/reconcile.py", "_kill_and_notify")}

    def test_a_kill_that_rechecks_through_the_module_is_not_caught(self):
        """The real indirection: the predicate reached as `state.x()`, not `x()`."""
        source = """
def kill(wid, run_id):
    killed = lifecycle.kill_supervisor(wid, run_id=run_id)
    if not killed.conflicts and state.run_work_still_live(wid):
        note("STILL reads as in flight")
"""
        assert offending_functions(source, filename="fixed.py") == []

    def test_a_kill_that_rechecks_through_a_bare_import_is_not_caught(self):
        source = """
def kill(wid, run_id):
    killed = kill_supervisor(wid, run_id=run_id)
    if run_work_still_live(wid):
        note("STILL reads as in flight")
"""
        assert offending_functions(source, filename="fixed.py") == []

    def test_the_recheck_must_be_in_the_same_function(self):
        """A module that re-polls SOMEWHERE is not the claim: the re-poll has
        to be on the path that reports this kill's outcome."""
        source = """
def _kill_and_notify(self, wid, run_id):
    killed = lifecycle.kill_supervisor(wid, run_id=run_id)
    self.notify("killed")

def some_other_function(wid):
    return state.run_work_still_live(wid)
"""
        assert offending_functions(source, filename="buggy.py") == ["buggy.py: _kill_and_notify()"]

    def test_a_function_that_never_kills_is_not_caught(self):
        source = """
def status(wid):
    note(f"live: {state.is_live(wid)}")
"""
        assert offending_functions(source, filename="fine.py") == []

    def test_prose_naming_both_functions_is_not_caught(self):
        """A docstring discussing the rule -- which is what a text scan would
        have flagged, including this guard's own file."""
        source = '''
def unrelated():
    """kill_supervisor() is discussed here without run_work_still_live()."""
    note("a comment mentioning kill_supervisor(wid) proves nothing")
'''
        assert offending_functions(source, filename="fine.py") == []

    def test_the_primitive_itself_is_not_graded_as_its_own_consumer(self):
        source = """
def kill_supervisor(wid, *, run_id=None, force=False):
    return Killed(supervisors=(wid,))
"""
        assert offending_functions(source, filename="kill.py") == []
