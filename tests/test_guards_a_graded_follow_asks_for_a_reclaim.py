"""A command that follows a run to grade it asks whether its machine was reclaimed before it gives up (cassini-2i57.30).

`cassini run --nodetach` and `cassini test` follow a run's supervisor and
then grade it (`reconcile_and_grade`). When the follow itself fails, the
machine may be gone because its provider took it back, and the honest
answer is `reclaimed` with exit 75, not "could not reach the daemon"
(cassini-9rx5.22). `cassini run` asked; `cassini test` did not, and exited
2 for a slice on a reclaimed machine (the codebase scan's row 5). This
guard keeps every command that follows-then-grades asking, in each handler
of a lost follow (`Unobserved`, `DaemonRefused`), before it exits.

`cassini follow` streams logs and returns the supervisor's own code without
grading anything, so it is outside this rule (the scan's DEFER row 7).

It also keeps the reclaim record's name in one place: the fleet cloud-init
gets it rendered from cassini/reclaim.py, so a literal in the template would
be a second definition that could drift from the reader's.

AST, not text: a comment may say anything.
"""

from __future__ import annotations

import ast
import pathlib
from importlib import resources

from cassini import reclaim

MAIN = pathlib.Path(__file__).resolve().parent.parent / "cassini" / "main.py"
LOST_FOLLOW = {"Unobserved", "DaemonRefused"}


def _calls(node: ast.AST) -> set[str]:
    names = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            func = sub.func
            names.add(func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", ""))
    return names


def _caught(handler: ast.ExceptHandler) -> set[str]:
    kinds = handler.type.elts if isinstance(handler.type, ast.Tuple) else [handler.type]
    return {k.attr if isinstance(k, ast.Attribute) else getattr(k, "id", "") for k in kinds if k is not None}


def _asks_before_exiting(handler: ast.ExceptHandler) -> bool:
    """`_exit_if_reclaimed(...)` comes before the handler's first raise."""
    for statement in handler.body:
        if "_exit_if_reclaimed" in _calls(statement):
            return True
        if any(isinstance(sub, ast.Raise) for sub in ast.walk(statement)):
            return False
    return False


def offenders(source: str) -> list[str]:
    """`function:line` of each lost-follow handler, in a function that both
    follows a supervisor and grades the run, that exits without asking."""
    found = []
    for function in ast.walk(ast.parse(source)):
        if not isinstance(function, ast.FunctionDef):
            continue
        if not {"follow_supervisor", "reconcile_and_grade"} <= _calls(function):
            continue
        for node in ast.walk(function):
            if not isinstance(node, ast.Try) or "follow_supervisor" not in _calls(ast.Module(node.body, [])):
                continue
            for handler in node.handlers:
                if _caught(handler) & LOST_FOLLOW and not _asks_before_exiting(handler):
                    found.append(f"{function.name}:{handler.lineno}")
    return found


def test_every_command_that_follows_and_grades_a_run_asks_for_a_reclaim_when_the_follow_is_lost():
    assert offenders(MAIN.read_text()) == []


def test_the_guard_reaches_both_commands_that_follow_and_grade():
    """Not vacuous: `run` and `test` are the functions it holds to the rule."""
    tree = ast.parse(MAIN.read_text())
    graded = {
        f.name
        for f in ast.walk(tree)
        if isinstance(f, ast.FunctionDef) and {"follow_supervisor", "reconcile_and_grade"} <= _calls(f)
    }
    assert {"run", "test"} <= graded, graded


def test_meta_a_handler_that_gives_up_without_asking_is_caught():
    source = """
def test(wid):
    try:
        rc = follow_mod.follow_supervisor(observer, wid)
    except follow_mod.Unobserved as exc:
        note(f"{exc}")
        raise typer.Exit(2) from None
    except (lifecycle.DaemonRefused, OSError) as exc:
        raise typer.Exit(2) from None
    raise typer.Exit(reconcile_and_grade(observer, wid, dest, rc))
"""
    assert offenders(source) == ["test:5", "test:8"]


def test_meta_asking_first_passes_and_asking_after_the_raise_does_not():
    asked = """
def run(wid):
    try:
        rc = follow_mod.follow_supervisor(observer, wid)
    except follow_mod.Unobserved as exc:
        _exit_if_reclaimed(wid)
        raise typer.Exit(75) from None
    raise typer.Exit(reconcile_and_grade(observer, wid, dest, rc))
"""
    late = """
def run(wid):
    try:
        rc = follow_mod.follow_supervisor(observer, wid)
    except lifecycle.DaemonRefused as exc:
        if exc:
            raise typer.Exit(2) from None
        _exit_if_reclaimed(wid)
    raise typer.Exit(reconcile_and_grade(observer, wid, dest, rc))
"""
    assert offenders(asked) == []
    assert offenders(late) == ["run:5"]


def test_meta_a_follow_that_grades_nothing_is_outside_the_rule():
    """`cassini follow`'s shape: it returns the supervisor's own code."""
    source = """
def follow(wid):
    try:
        raise typer.Exit(follow_mod.follow_supervisor(observer, wid))
    except follow_mod.Unobserved as exc:
        raise typer.Exit(2) from None
"""
    assert offenders(source) == []


def _record_name_lines(text: str) -> list[str]:
    return [
        line.strip() for line in text.splitlines() if not line.lstrip().startswith("#") and reclaim.RECORD_NAME in line
    ]


def test_the_cloud_init_spells_the_reclaim_records_name_nowhere_but_through_its_placeholder():
    template = resources.files("cassini.fleet").joinpath("cloud-init.yaml").read_text()
    assert _record_name_lines(template) == []
    assert "__RECLAIM_RECORD__" in template


def test_meta_the_record_name_spelled_in_the_template_is_caught():
    assert _record_name_lines(f'      RECORD = "{reclaim.RECORD_NAME}"\n  # {reclaim.RECORD_NAME} in a comment\n') == [
        f'RECORD = "{reclaim.RECORD_NAME}"'
    ]
