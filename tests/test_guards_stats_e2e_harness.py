"""Three structural guards from cassini-mwx/cassini-2w9: a set comprehension
built from `.get(key)` must filter out the falsy case before it is trusted
as a statement, `wait_until()`'s default timeout must not regress back
below a measured floor, and `_an_idle_worktree()` must keep checking a
candidate against concurrently-active runs sharing its own name.

## The bugs these pin

1. `_an_idle_worktree()` (tests/test_stats_tui_e2e.py:106) built
   `{r.get("worktree") for r in runs}` with no filter — a run with no
   `worktree` key put `None` in the set, and the later substring-collision
   check (`wt in other for other in all_worktrees`) crashed with
   `TypeError: argument of type 'NoneType' is not iterable` the moment
   `other` was `None`. Same disease shape as cassini-vss's
   `manifest.suites` guard, one file over: presence in the comprehension
   was trusted without checking the value itself was truthy.

2. `wait_until()`'s default `timeout` (tests/tmux_harness.py:79) was 6.0s
   against a measured ~4.0s median real render latency — ~33% headroom,
   enough to usually pass and just enough to intermittently fail under
   load, which is why a DIFFERENT specific test failed each run rather
   than the same one every time. Bumped to 12.0s (3x the median). A future
   edit dropping it back below a real margin would silently reintroduce
   the same class of flake.

3. `_an_idle_worktree()` (cassini-2w9) picked a worktree with a real
   idle/exited run while a DIFFERENT run under the exact SAME worktree
   name was concurrently active (phase=testing, supervisor=running) — the
   substring-collision check only ever guarded against DIFFERENT worktree
   names colliding, never against two runs sharing one name in different
   states. The active sibling's row kept the name visible in the default
   ('a'-untoggled) view regardless of the toggle, breaking the two
   `TestTheRunsTableAgainstTheRealBox` tests. Fixed by building a second
   set of worktree names with a non-idle-or-non-exited run and skipping
   any candidate whose name appears in it.

## Why AST rather than a text scan

Pattern 1: a grep for `.get(` would flag most of this codebase's own dict
access; the actual disease is a *set comprehension* built directly from a
`.get()` call with no truthiness filter on that same value, which is a
shape, not a string.

Pattern 2 is checked directly off the function's own default-argument AST
node — the one place the constant is defined — rather than grepping call
sites, since every call site inherits the same default and there is
nothing to find by scanning them.

Pattern 3 is checked off `_an_idle_worktree()`'s own AST body: a name bound
to a set comprehension whose filter mentions both `phase` and `supervisor`
(the active-run set), used in an `in` membership test somewhere in the same
function. A future edit that silently drops the membership check (but
keeps the set, or removes both) is exactly what this ratchets against —
text/regex would false-positive on the many unrelated `phase`/`supervisor`
mentions elsewhere in this file's docstrings and other tests.
"""

from __future__ import annotations

import ast
import pathlib

from tests.package_scan import modules

ROOT = pathlib.Path(__file__).resolve().parent.parent

# Measured median first-render latency was ~4.0s (three trials: 3.84s,
# 4.07s, 4.05s). The old floor was 10.0 — chosen when the default was still a
# BUDGET, an estimate of how long a render takes.
#
# cassini-1b7 changed what the number means. 6.0s (1.5x the median) lost the
# bet under load; 12.0s (3x) lost it again. Any value in that range is a
# guess about how busy the machine will be, so the floor now sits well above
# every plausible contention multiple: past this point the app is not slow,
# it is stuck. Raising this is fine; lowering it back toward the median is
# reintroducing the flake with a bigger number attached.
MINIMUM_WAIT_UNTIL_DEFAULT_TIMEOUT = 60.0


def unfiltered_get_based_set_comprehensions(source: str, filename: str = "<source>") -> list[str]:
    """Every set comprehension `{X.get(k) for ... in ...}` whose generator
    has no `if` clause checking that same `X.get(k)` (or `X[k]`) is truthy.
    Returns "filename:lineno" strings."""
    tree = ast.parse(source, filename=filename)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.SetComp) or not node.generators:
            continue
        gen = node.generators[0]
        if not isinstance(gen.target, ast.Name):
            continue
        loop_var = gen.target.id
        elt = node.elt
        is_get_call = (
            isinstance(elt, ast.Call)
            and isinstance(elt.func, ast.Attribute)
            and elt.func.attr == "get"
            and isinstance(elt.func.value, ast.Name)
            and elt.func.value.id == loop_var
        )
        if not is_get_call:
            continue
        key_src = ast.unparse(elt.args[0]) if elt.args else None
        filtered = any(
            key_src is not None and key_src in ast.unparse(cond) and loop_var in ast.unparse(cond) for cond in gen.ifs
        )
        if not filtered:
            offenders.append(f"{filename}:{node.lineno}")
    return offenders


def _module_level_numbers(tree: ast.Module) -> dict[str, float]:
    """Module-level `NAME = <number>` bindings, so a default expressed as a
    named constant can still be read as a number."""
    found: dict[str, float] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Constant):
            continue
        if not isinstance(node.value.value, (int, float)) or isinstance(node.value.value, bool):
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                found[target.id] = float(node.value.value)
    return found


def _wait_until_default_timeout(source: str) -> float | None:
    """The default bound to `wait_until`'s `timeout` parameter, as a number, or
    None if the function/parameter/default shape isn't found (so a caller can
    fail loudly rather than pass vacuously).

    Accepts either a literal or a module-level named constant. cassini-1b7
    moved the default to `HANG_AFTER`, and this guard correctly went red rather
    than quietly returning None-and-passing -- which is what "fails loudly" was
    written for. Resolving the name keeps that strictness: an unresolvable
    default is still None, still a loud failure.
    """
    tree = ast.parse(source)
    constants = _module_level_numbers(tree)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name == "wait_until"):
            continue
        args = node.args
        names = [a.arg for a in args.kwonlyargs]
        if "timeout" not in names:
            continue
        default = args.kw_defaults[names.index("timeout")]
        if isinstance(default, ast.Constant) and isinstance(default.value, (int, float)):
            return float(default.value)
        if isinstance(default, ast.Name) and default.id in constants:
            return constants[default.id]
    return None


def wait_calls_tighter_than_the_default(source: str, default: float, filename: str = "<source>") -> list[str]:
    """Every wait_until(...) call site passing a `timeout=` LITERAL below the
    module default. Returns "filename:lineno timeout=N" strings.

    The default being safe says nothing about the call sites, and cassini-1b7
    found one passing `timeout=4` -- a third of the measured ~4.0s median first
    render, used as a speed assertion. A per-call budget tighter than the
    default is the same defect as a tight default, in a place the existing
    floor guard cannot see.

    Only literal numbers are inspected. A computed or named timeout is not
    flagged, because this guard cannot evaluate it and a guess would be a false
    positive -- and a false positive here trains people to edit the guard.
    """
    tree = ast.parse(source, filename=filename)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name != "wait_until":
            continue
        for kw in node.keywords:
            if kw.arg != "timeout" or not isinstance(kw.value, ast.Constant):
                continue
            if isinstance(kw.value.value, (int, float)) and float(kw.value.value) < default:
                offenders.append(f"{filename}:{node.lineno} timeout={kw.value.value}")
    return offenders


def an_idle_worktree_guards_against_active_namesakes(source: str, function_name: str = "_an_idle_worktree") -> bool:
    """True iff `function_name`'s body binds a name to a set comprehension
    whose filter mentions both "phase" and "supervisor" (the active-run
    set cassini-2w9 added), AND uses that same name in an `in` membership
    test somewhere in the function — the shape of "skip a candidate whose
    name also has a concurrently-active run". False (guard trips) if either
    half is missing, e.g. the set is built but never checked, or removed
    entirely."""
    tree = ast.parse(source)
    func = next(
        (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == function_name),
        None,
    )
    if func is None:
        return False
    active_set_names = set()
    for node in ast.walk(func):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.SetComp):
            comp_src = ast.unparse(node.value)
            if "phase" in comp_src and "supervisor" in comp_src:
                active_set_names.update(t.id for t in node.targets if isinstance(t, ast.Name))
    if not active_set_names:
        return False
    for node in ast.walk(func):
        if (
            isinstance(node, ast.Compare)
            and len(node.ops) == 1
            and isinstance(node.ops[0], ast.In)
            and isinstance(node.comparators[0], ast.Name)
            and node.comparators[0].id in active_set_names
        ):
            return True
    return False


class TestTheGuardsCatchTheOriginalBugs:
    def test_the_unfiltered_comprehension_is_caught(self) -> None:
        source = """
def f(runs):
    all_worktrees = {r.get("worktree") for r in runs}
"""
        assert unfiltered_get_based_set_comprehensions(source, "buggy.py") == ["buggy.py:3"]

    def test_the_filtered_comprehension_is_not_flagged(self) -> None:
        source = """
def f(runs):
    all_worktrees = {r.get("worktree") for r in runs if r.get("worktree")}
"""
        assert unfiltered_get_based_set_comprehensions(source, "fixed.py") == []

    def test_a_differently_keyed_filter_does_not_satisfy_a_different_get(self) -> None:
        """Filtering on a DIFFERENT key must not silence the guard for this
        one -- the whole point is that THIS value's truthiness is checked."""
        source = """
def f(runs):
    all_worktrees = {r.get("worktree") for r in runs if r.get("phase") == "idle"}
"""
        assert unfiltered_get_based_set_comprehensions(source, "wrong_key.py") == ["wrong_key.py:3"]

    def test_a_set_comprehension_over_something_other_than_dot_get_is_not_flagged(self) -> None:
        source = """
def f(items):
    names = {item.name for item in items}
"""
        assert unfiltered_get_based_set_comprehensions(source, "unrelated.py") == []

    def test_the_old_default_would_have_failed_the_floor_check(self) -> None:
        assert _wait_until_default_timeout("def wait_until(*, timeout: float = 6.0, **kw): ...") == 6.0
        assert 6.0 < MINIMUM_WAIT_UNTIL_DEFAULT_TIMEOUT
        # 12.0 was the post-cassini-mwx default and it still flaked, so the
        # floor must reject it too -- that is the whole point of cassini-1b7.
        assert 12.0 < MINIMUM_WAIT_UNTIL_DEFAULT_TIMEOUT

    def test_the_default_is_read_whether_it_is_a_literal_or_a_named_constant(self) -> None:
        assert _wait_until_default_timeout("def wait_until(*, timeout: float = 12.0, **kw): ...") == 12.0
        named = "HANG_AFTER = 120.0\ndef wait_until(*, timeout: float = HANG_AFTER, **kw): ...\n"
        assert _wait_until_default_timeout(named) == 120.0

    def test_an_unresolvable_default_is_still_a_loud_none(self) -> None:
        """The would-be-missed case. If the extractor quietly returned a number
        it could not actually find, both floor guards would pass vacuously --
        which is the failure mode this helper's docstring exists to prevent."""
        assert _wait_until_default_timeout("def wait_until(*, timeout: float = SOME_IMPORTED, **kw): ...") is None
        assert _wait_until_default_timeout("def something_else(*, timeout: float = 1.0): ...") is None

    def test_the_present_active_namesake_guard_is_detected(self) -> None:
        source = """
def _an_idle_worktree():
    active_worktrees = {
        r.get("worktree") for r in runs
        if r.get("worktree") and (r.get("phase") != "idle" or r.get("supervisor") != "exited")
    }
    for run in runs:
        wt = run.get("worktree")
        if wt in active_worktrees:
            continue
        return wt
"""
        assert an_idle_worktree_guards_against_active_namesakes(source) is True

    def test_a_missing_membership_check_is_caught(self) -> None:
        """The set is built but never consulted -- the exact shape a
        careless refactor could leave behind (dead code that LOOKS like
        the guard but does nothing)."""
        source = """
def _an_idle_worktree():
    active_worktrees = {
        r.get("worktree") for r in runs
        if r.get("worktree") and (r.get("phase") != "idle" or r.get("supervisor") != "exited")
    }
    for run in runs:
        wt = run.get("worktree")
        return wt
"""
        assert an_idle_worktree_guards_against_active_namesakes(source) is False

    def test_a_missing_active_set_entirely_is_caught(self) -> None:
        """The pre-cassini-2w9 shape: no active-run set at all."""
        source = """
def _an_idle_worktree():
    all_worktrees = {r.get("worktree") for r in runs if r.get("worktree")}
    for run in runs:
        wt = run.get("worktree")
        if run.get("phase") != "idle" or run.get("supervisor") != "exited" or not wt:
            continue
        if any(other != wt and wt in other for other in all_worktrees):
            continue
        return wt
"""
        assert an_idle_worktree_guards_against_active_namesakes(source) is False


def test_no_unfiltered_get_based_set_comprehension_in_cassini_or_tests() -> None:
    """The ratchet for bug 1, over the real source tree."""
    offenders: list[str] = []
    for path in [*modules(), *sorted((ROOT / "tests").rglob("*.py"))]:
        offenders.extend(
            unfiltered_get_based_set_comprehensions(path.read_text(), filename=str(path.relative_to(ROOT)))
        )
    assert not offenders, (
        "a set comprehension built from `.get(key)` has no truthiness filter on that value -- a "
        "missing key lands None (or another falsy value) in the set, and any later membership/"
        "substring check against it can crash (cassini-mwx):\n  " + "\n  ".join(offenders)
    )


def test_wait_until_default_timeout_has_not_regressed_below_the_measured_floor() -> None:
    """The ratchet for bug 2. Fails loudly (rather than vacuously) if the
    function/parameter shape it looks for ever moves."""
    source = (ROOT / "tests" / "tmux_harness.py").read_text()
    timeout = _wait_until_default_timeout(source)
    assert timeout is not None, "wait_until()'s timeout default could not be found -- fix this guard, not the floor"
    assert timeout >= MINIMUM_WAIT_UNTIL_DEFAULT_TIMEOUT, (
        f"tests/tmux_harness.py's wait_until() default timeout dropped to {timeout}s, below the "
        f"{MINIMUM_WAIT_UNTIL_DEFAULT_TIMEOUT}s floor -- measured real first-render latency was "
        "~4.0s median; a tighter default reintroduces the same intermittent-timeout flake "
        "(cassini-mwx), just against a different specific test each time"
    )


def test_an_idle_worktree_still_guards_against_a_concurrently_active_namesake() -> None:
    """The ratchet for bug 3 (cassini-2w9), over the real source."""
    source = (ROOT / "tests" / "test_stats_tui_e2e.py").read_text()
    assert an_idle_worktree_guards_against_active_namesakes(source), (
        "_an_idle_worktree() no longer checks a candidate against worktree names with a concurrently-active "
        "(non-idle/non-exited) run under the SAME name -- removing this silently reintroduces returning a "
        "worktree whose active sibling keeps its name visible in the default view regardless of the 'a' "
        "toggle (cassini-2w9)"
    )


def test_no_wait_until_call_site_undercuts_the_default_budget() -> None:
    """The ratchet for cassini-1b7.

    A call site may ask for MORE time than the default -- waiting for something
    that genuinely takes longer is legitimate, and test_stats_tui_e2e.py's
    `timeout=20.0` for textual's own 5s notification timeout is the good case.
    Asking for LESS is the defect: it turns the wait into an assertion about how
    fast this machine is, which is precisely what the default's own floor exists
    to prevent.
    """
    source = (ROOT / "tests" / "tmux_harness.py").read_text()
    default = _wait_until_default_timeout(source)
    assert default is not None, "wait_until()'s timeout default could not be found -- fix this guard, not the floor"

    offenders: list[str] = []
    for path in sorted((ROOT / "tests").rglob("*.py")):
        offenders.extend(
            wait_calls_tighter_than_the_default(path.read_text(), default, filename=str(path.relative_to(ROOT)))
        )
    assert not offenders, (
        f"a wait_until() call site asks for less than the {default}s default, making the test a "
        "race against machine speed rather than a check on behaviour (cassini-1b7):\n  " + "\n  ".join(offenders)
    )


class TestTheTighterTimeoutScanner:
    """Meta-tests, matching this file's existing habit of proving each scanner
    both fires and stays silent before trusting it over the real tree."""

    def test_it_flags_a_call_site_below_the_default(self) -> None:
        assert wait_calls_tighter_than_the_default("wait_until(p, desc='x', timeout=4)", 12.0)

    def test_it_ignores_a_call_site_asking_for_more_time(self) -> None:
        assert wait_calls_tighter_than_the_default("wait_until(p, desc='x', timeout=20.0)", 12.0) == []

    def test_it_ignores_a_call_site_that_takes_the_default(self) -> None:
        assert wait_calls_tighter_than_the_default("wait_until(p, desc='x')", 12.0) == []

    def test_it_sees_through_a_module_qualified_call(self) -> None:
        """The would-be-missed case: the tree currently imports wait_until by
        name, so a scanner matching only ast.Name would wave through a later
        `tmux_harness.wait_until(..., timeout=1)`."""
        assert wait_calls_tighter_than_the_default("tmux_harness.wait_until(p, desc='x', timeout=1)", 12.0)

    def test_it_does_not_guess_at_a_non_literal_timeout(self) -> None:
        """False positives are worse than a narrow guard here -- they teach
        people that editing the guard is the normal response to it firing."""
        assert wait_calls_tighter_than_the_default("wait_until(p, desc='x', timeout=BUDGET)", 12.0) == []

    def test_it_does_not_flag_an_unrelated_function_with_a_timeout(self) -> None:
        assert wait_calls_tighter_than_the_default("subprocess.run(cmd, timeout=1)", 12.0) == []


# The two files that drive a real `cassini` binary through a PTY. Anything they
# launch must name the daemon it talks to, or it silently addresses whatever the
# developer's environment points at — which for this project is the shared box.
PTY_DRIVEN = ("tests/test_stats_tui_e2e.py", "tests/test_stats_sigcont_recovery.py")


def cassini_invocations_without_a_daemon(source: str, filename: str = "<source>") -> list[str]:
    """String literals that launch the cassini CLI without naming a DOCKER_HOST.

    Text-shaped on purpose: the thing being pinned is the COMMAND STRING handed
    to tmux, and a command string is text. There is no runtime observation of
    "this test would have used the ambient daemon" short of running it against a
    machine configured to prove it, which is the coupling being removed.
    """
    tree = ast.parse(source, filename=filename)

    # An f-string is a JoinedStr whose literal halves are separate Constants, so
    # scanning Constants alone splits `f"env DOCKER_HOST={h} ... cassini stats"`
    # into a half that names the daemon and a half that launches the CLI, and
    # then flags the second. That is the exact form the fix uses, so the scanner
    # has to read a JoinedStr as ONE string. Caught by this module's own
    # meta-test before it could make the guard unusable.
    # Docstrings in these files discuss `cassini stats` constantly — the module
    # docstring of test_stats_tui_e2e.py opens with the words. Prose is not an
    # invocation, and a guard that flagged it would be pure noise, which is how
    # guards get deleted. NOTE: a `#` comment cannot reach here at all (ast
    # discards them), so a meta-test written with one proves nothing — this
    # module's own meta-test made that mistake and was corrected.
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", None)
        if not body:
            continue
        first = body[0]
        if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
            docstrings.add(id(first.value))

    joined: dict[int, str] = {}
    inside: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.JoinedStr):
            continue
        joined[id(node)] = "".join(
            v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str)
        )
        for v in ast.walk(node):
            if isinstance(v, ast.Constant):
                inside.add(id(v))

    offenders: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.JoinedStr):
            text, lineno = joined[id(node)], node.lineno
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in inside
            and id(node) not in docstrings
        ):
            text, lineno = node.value, node.lineno
        else:
            continue
        # "run cassini", not "cassini stats". Both files also contain the bare
        # phrase in places that are NOT invocations — `"cassini stats" in pane`
        # is how _fully_rendered reads the SCREEN, and one assertion message
        # quotes the command name. Flagging those would be a false positive, and
        # a guard that cries wolf gets edited until it stops.
        if "run cassini" not in text:
            continue
        # DOCKER_HOST names a daemon to talk to; REMOTE_TEST_HOST names the box
        # to reach it through. Either is the command stating WHICH machine it
        # means, which is all this guard asks. The unreachable-daemon tests use
        # the second on purpose — they need a daemon that is not there, and a
        # .invalid hostname is deterministic in a way an ambient default is not.
        if "DOCKER_HOST" in text or "REMOTE_TEST_HOST" in text:
            continue
        offenders.append(f"{filename}:{lineno} {text!r}")
    return offenders


def test_no_pty_driven_test_launches_cassini_against_the_ambient_daemon() -> None:
    """cassini-1b7, second pass.

    The first pass raised a timeout from 12s to 120s and called the tests
    contention-independent. They were not: with the shared box at load 16-18,
    five of them failed and one reached the full 120s with the app still
    rendered on screen. No deadline fixes that, because the box was an INPUT.

    So these tests now drive an isolated dind daemon they created themselves,
    and this guard is what stops the next edit quietly handing the ambient one
    back.
    """
    offenders: list[str] = []
    for rel in PTY_DRIVEN:
        path = ROOT / rel
        offenders.extend(cassini_invocations_without_a_daemon(path.read_text(), filename=rel))
    assert not offenders, (
        "a PTY-driven test launches the cassini CLI without naming a daemon, so its verdict "
        "depends on whatever machine the developer's environment points at (cassini-1b7):\n  " + "\n  ".join(offenders)
    )


class TestTheAmbientDaemonScanner:
    def test_it_flags_a_bare_invocation(self) -> None:
        assert cassini_invocations_without_a_daemon('CMD = "uv run cassini stats"')

    def test_it_accepts_one_that_names_its_daemon(self) -> None:
        src = 'CMD = f"env DOCKER_HOST={host} CASSINI_LOCAL=1 uv run cassini stats"'
        assert cassini_invocations_without_a_daemon(src) == []

    def test_it_also_covers_the_top_cli_not_just_stats(self) -> None:
        """_an_idle_worktree() shells out to `cassini top --once`, not `stats`.
        A guard that watched only the TUI command would have left the helper
        that CHOOSES the test data still reading the live box."""
        assert cassini_invocations_without_a_daemon('x = "uv run cassini top --once"')

    def test_it_accepts_a_command_that_names_an_unreachable_box(self) -> None:
        """The unreachable-daemon tests state their target as REMOTE_TEST_HOST
        rather than DOCKER_HOST. Still explicit, still not the ambient default."""
        src = 'X = "env REMOTE_TEST_HOST=nonexistent.invalid.test.host uv run cassini stats"'
        assert cassini_invocations_without_a_daemon(src) == []

    def test_it_does_not_flag_a_screen_predicate(self) -> None:
        """_fully_rendered() asks whether the pane CONTAINS the words 'cassini
        stats'. That is a read of the screen, not a launch, and an earlier draft
        of this scanner flagged it — along with an assertion message quoting the
        command name."""
        src = 'def f(pane):\n    return "cassini stats" in pane\n'
        assert cassini_invocations_without_a_daemon(src) == []

    def test_it_ignores_prose_that_merely_mentions_the_command(self) -> None:
        """Docstrings in these files discuss `cassini stats` constantly. Flagging
        them would make the guard noise, and noise gets edited away.

        Written with a real DOCSTRING, not a `#` comment. The first version of
        this meta-test used a comment and passed while the scanner was in fact
        flagging every docstring in both files — ast discards comments entirely,
        so it was asserting that the scanner ignores something it can never see.
        """
        src = '"""A module docstring about cassini stats and cassini top."""\nx = 1\n'
        assert cassini_invocations_without_a_daemon(src) == []

    def test_it_still_flags_a_real_invocation_sitting_beside_prose(self) -> None:
        """Guards the exemption above: skipping docstrings must not skip code."""
        src = '"""Prose about cassini stats."""\nCMD = "uv run cassini stats"\n'
        assert len(cassini_invocations_without_a_daemon(src)) == 1


# cassini-13ma. The runs table has one layout, and it scrolls sideways when the
# runs do not fit (cassini-dgmv), so a run's column can sit past the right edge
# of a tmux pane. Reading a run's name off the pane after the 'a' toggle tests
# the toggle only if the test first put the column cursor on that run, which is
# what scrolls the column into view. Without that, the read depends on how many
# columns happen to fit: the two TestTheRunsTableAgainstTheRealBox tests waited
# for a run in column 5 of a 140-column pane and timed out on main.
_RUN_NAME_SOURCE = "_an_idle_worktree"
_CURSOR_MOVE = "_move_the_cursor_to"


def _called(call: ast.Call) -> str | None:
    """The bare name a call is made through: `f(...)` and `obj.f(...)` are both `f`."""
    if isinstance(call.func, ast.Name):
        return call.func.id
    if isinstance(call.func, ast.Attribute):
        return call.func.attr
    return None


def _run_name_reads(source: str, filename: str = "<source>") -> list[tuple[str, int, bool]]:
    """Every `<run> in <...>` read in the tests of `source`, as
    `(where, lineno, scrolled)`. `scrolled` is whether a `_move_the_cursor_to()`
    call came between the last `send_keys("a")` and the read; a read with no
    'a' before it in its function counts as scrolled, since the default view is
    not what is being proven.

    A run name is a variable assigned from `_an_idle_worktree(...)`. A
    `<run> not in <...>` read is not counted: after the second 'a' the run has
    no column to scroll to, and its absence is the claim. Order is source
    position. These tests run straight through, and a `wait_until(lambda: ...)`
    lambda runs at the line where the call is written.
    """
    tree = ast.parse(source, filename=filename)
    reads: list[tuple[str, int, bool]] = []
    for func in ast.walk(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        run_names = {
            target.id
            for node in ast.walk(func)
            if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
            if _called(node.value) == _RUN_NAME_SOURCE
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        if not run_names:
            continue
        events: list[tuple[int, int, str, ast.AST]] = []
        for node in ast.walk(func):
            if isinstance(node, ast.Call) and _called(node) == "send_keys":
                if node.args and isinstance(node.args[0], ast.Constant) and node.args[0].value == "a":
                    events.append((node.lineno, node.col_offset, "toggle", node))
            elif isinstance(node, ast.Call) and _called(node) == _CURSOR_MOVE:
                events.append((node.lineno, node.col_offset, "move", node))
            elif (
                isinstance(node, ast.Compare)
                and isinstance(node.left, ast.Name)
                and node.left.id in run_names
                and any(isinstance(op, ast.In) for op in node.ops)
            ):
                events.append((node.lineno, node.col_offset, "read", node))
        toggled = moved = False
        for lineno, _col, kind, node in sorted(events, key=lambda event: (event[0], event[1])):
            if kind == "toggle":
                toggled, moved = True, False
            elif kind == "move":
                moved = True
            else:
                reads.append((f"{filename}:{lineno} {ast.unparse(node)}", lineno, moved or not toggled))
    return reads


def run_reads_after_a_toggle_without_a_cursor_move(source: str, filename: str = "<source>") -> list[str]:
    """The reads `_run_name_reads()` found unscrolled, as "file:line read"."""
    return [where for where, _lineno, scrolled in _run_name_reads(source, filename) if not scrolled]


def test_no_run_is_read_off_the_pane_after_a_toggle_without_moving_the_cursor_to_it() -> None:
    """The ratchet for cassini-13ma, over the real source. It also requires
    that it found reads at all, so renaming the helpers cannot make it pass
    over nothing."""
    rel = "tests/test_stats_tui_e2e.py"
    source = (ROOT / rel).read_text()
    assert _run_name_reads(source, filename=rel), (
        f"found no `<run> in <pane>` read in {rel}: the guard no longer recognises "
        f"{_RUN_NAME_SOURCE}() or the reads, so fix this guard rather than pass over nothing"
    )
    offenders: list[str] = []
    for path in PTY_DRIVEN:
        offenders.extend(run_reads_after_a_toggle_without_a_cursor_move((ROOT / path).read_text(), filename=path))
    assert not offenders, (
        "a run's name is read off the pane after 'a' without first moving the column cursor to it with "
        f"{_CURSOR_MOVE}(); the runs table scrolls sideways, so the read depends on how many columns fit "
        "(cassini-13ma):\n  " + "\n  ".join(offenders)
    )


class TestTheUnscrolledRunReadScanner:
    """Each case is a test body in the shape test_stats_tui_e2e.py uses."""

    _BEFORE_THE_FIX = """
def test_reveal(stats_cmd, top_cmd):
    wt = _an_idle_worktree(top_cmd)
    with Session(stats_cmd, width=140, height=60) as s:
        before = s.capture()
        s.send_keys("a")
        wait_until(lambda: wt in s.capture(), desc="revealed")
"""

    def test_it_flags_the_shape_that_timed_out_on_main(self) -> None:
        assert len(run_reads_after_a_toggle_without_a_cursor_move(self._BEFORE_THE_FIX)) == 1

    def test_it_accepts_a_read_after_the_cursor_is_moved_to_the_run(self) -> None:
        src = self._BEFORE_THE_FIX.replace(
            "        wait_until(lambda: wt in",
            "        _move_the_cursor_to(s, column)\n        wait_until(lambda: wt in",
        )
        assert "_move_the_cursor_to" in src, "test setup: the replacement did not apply"
        assert run_reads_after_a_toggle_without_a_cursor_move(src) == []
        assert len(_run_name_reads(src)) == 1, "the read must still be seen, not skipped"

    def test_it_flags_a_read_of_a_stored_capture_too(self) -> None:
        """The would-be-missed form: the read is an `assert` on a capture taken
        earlier, not a lambda passed to wait_until()."""
        src = """
def test_reveal(top_cmd, s):
    wt = _an_idle_worktree(top_cmd)
    s.send_keys("a")
    after = s.capture()
    assert wt in after
"""
        assert len(run_reads_after_a_toggle_without_a_cursor_move(src)) == 1

    def test_a_second_toggle_needs_its_own_cursor_move(self) -> None:
        src = """
def test_twice(top_cmd, s):
    wt = _an_idle_worktree(top_cmd)
    s.send_keys("a")
    _move_the_cursor_to(s, 3)
    wait_until(lambda: wt in s.capture(), desc="revealed")
    s.send_keys("a")
    s.send_keys("a")
    wait_until(lambda: wt in s.capture(), desc="revealed again")
"""
        again = next(n for n, line in enumerate(src.splitlines(), start=1) if "revealed again" in line)
        flagged = run_reads_after_a_toggle_without_a_cursor_move(src)
        assert flagged == [f"<source>:{again} wt in s.capture()"], flagged

    def test_it_does_not_flag_an_absence_check_or_a_read_before_any_toggle(self) -> None:
        src = """
def test_hide(top_cmd, s):
    wt = _an_idle_worktree(top_cmd)
    assert wt in s.capture() or True
    s.send_keys("a")
    assert wt not in s.capture()
"""
        assert run_reads_after_a_toggle_without_a_cursor_move(src) == []

    def test_a_name_not_bound_from_the_picker_is_not_a_run(self) -> None:
        src = """
def test_other(s):
    title = "cassini stats"
    s.send_keys("a")
    assert title in s.capture()
"""
        assert _run_name_reads(src) == []
