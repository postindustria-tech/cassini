"""STRUCTURAL GUARD for cassini-x5ap's disease: a TRUNCATING write --
`open(path, "w")`, or `subprocess.Popen(["tee", path])` with no `-a` --
whose own destination bare-references a MODULE-LEVEL constant, a name that
carries no per-invocation identity of its own.

`supervisor.py`'s `_tee_command()` had exactly this shape: `Popen(["tee",
log_path])` where `log_path` was built from `SUPERVISOR_LOG_NAME`, a bare
constant unchanged across runs. `tee` truncates on open, so a SECOND
sequential run of the same worktree destroyed the FIRST run's entire
persisted log before writing a byte of its own -- the one artefact
`test-results/`'s own timestamped, retained directories never lose. A
sibling instance (`IMAGE_EVENTS_LOG_NAME`, `open(dest, "w")`) was found by
this same bug's own codebase-wide scan and fixed alongside it.

The fix in both cases: key the filename by something identity-scoped
(`run_id`, via `supervisor_log_name()`/`image_events_log_name()`) instead
of a bare constant. This guard makes reintroducing the bare-constant shape a
caught regression rather than a rediscovery.

AST, not regex, for the CALL shapes (`open(..., "w")`, `Popen(["tee", ...])`)
-- matched structurally, never by scanning source text for the words `open`
or `tee`. The one place this guard reaches for `re` is checking whether the
destination expression's OWN unparsed source mentions a known module-level
constant NAME as a whole identifier (so `_MY_CONST_2` cannot slip past a
`MY_CONST` check via bare substring containment) -- a single, narrow,
word-boundary anchor, not a hand-rolled parser. Per this suite's own
guard-authoring convention, a guard that uses `re` at all carries a
"would-be-missed" regex-slip meta-test (see
`test_a_name_that_merely_prefixes_the_constant_is_not_caught` below) in
addition to the ordinary positive/negative pair.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# Deliberately empty: both instances this guard's own disease scan found
# (SUPERVISOR_LOG_NAME, IMAGE_EVENTS_LOG_NAME) were MIGRATED in the same
# commit that added this guard, not deferred -- there is nothing to
# allowlist today. A future DEFER would add an entry here, verified
# shrink-only by test_the_allowlist_only_shrinks below, the same ratchet
# test_guards_second_reaper_clock.py's own ALLOWLIST uses.
ALLOWLIST: dict[tuple[str, int], str] = {}


def _module_level_upper_constants(tree: ast.Module) -> set[str]:
    """Bare, ALL-CAPS names assigned at module level -- a name that carries
    no per-invocation identity of its own, as opposed to a call like
    `supervisor_log_name(run_id)`, which does."""
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.isupper():
                    names.add(target.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.target.id.isupper():
            names.add(node.target.id)
    return names


def _bare_constant_reference(expr: ast.expr, constants: set[str]) -> str | None:
    """The constant name, if `expr`'s own unparsed source references one of
    `constants` as a whole identifier -- word-boundary anchored, so
    `SUPERVISOR_LOG_NAME_V2` cannot slip past a `SUPERVISOR_LOG_NAME` check
    via bare substring containment."""
    source = ast.unparse(expr)
    for name in constants:
        if re.search(rf"\b{re.escape(name)}\b", source):
            return name
    return None


def _write_truncate_target(call: ast.Call) -> ast.expr | None:
    """The path expression, if `call` is `open(path, "w")` or
    `open(path, mode="w")` -- the truncate-on-open shape this disease needs."""
    if not (isinstance(call.func, ast.Name) and call.func.id == "open"):
        return None
    mode: object = None
    if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant):
        mode = call.args[1].value
    for kw in call.keywords:
        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
            mode = kw.value.value
    if mode == "w" and call.args:
        return call.args[0]
    return None


def _unappended_tee_target(call: ast.Call) -> ast.expr | None:
    """The path expression, if `call` is `subprocess.Popen(["tee", path], ...)`
    (or a bare `Popen(...)`) with no `"-a"` anywhere in that same list -- the
    exact shape `supervisor.py`'s own `_tee_command()` had before cassini-x5ap."""
    is_popen = (isinstance(call.func, ast.Attribute) and call.func.attr == "Popen") or (
        isinstance(call.func, ast.Name) and call.func.id == "Popen"
    )
    if not is_popen or not call.args or not isinstance(call.args[0], ast.List):
        return None
    elts = call.args[0].elts
    if len(elts) < 2 or not (isinstance(elts[0], ast.Constant) and elts[0].value == "tee"):
        return None
    if any(isinstance(e, ast.Constant) and e.value == "-a" for e in elts):
        return None
    return elts[1]


def _resolve_one_hop(target: ast.expr, func: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.expr:
    """`target`, or -- when `target` is a bare local variable reference --
    the value of the NEAREST preceding simple assignment to that name inside
    `func`'s own body (one hop, no further).

    This is the actual shape both migrated instances had: `IMAGE_EVENTS_LOG_NAME`'s
    own pre-fix write was `dest = os.path.join(workdir, IMAGE_EVENTS_LOG_NAME)`
    immediately followed, in the SAME function, by `open(dest, "w")` -- the
    constant reference sits one assignment away from the call, not inside it.
    Deliberately only one hop, and only within the SAME function: a guard
    that chased assignments across function boundaries (`_tee_command()`'s own
    `log_path` PARAMETER, filled by its caller's `os.path.join(workdir,
    SUPERVISOR_LOG_NAME)` kwarg one frame up) would need real interprocedural
    data-flow analysis, which is exactly the kind of guard this suite's own
    convention avoids -- see this module's docstring on AST vs regex scope.
    """
    if not isinstance(target, ast.Name):
        return target
    best: ast.expr | None = None
    best_lineno = -1
    for node in ast.walk(func):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == target.id
            and node.lineno > best_lineno
        ):
            best, best_lineno = node.value, node.lineno
    return best if best is not None else target


def _enclosing_functions(tree: ast.Module) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _findings_in_source(source: str) -> list[tuple[int, str]]:
    """(lineno, constant name) for every truncating-write or unappended-tee
    call in `source` whose own path expression -- resolved one local-variable
    hop within its enclosing function, if it is a bare name -- references a
    module-level ALL-CAPS constant defined in that SAME source."""
    tree = ast.parse(source)
    constants = _module_level_upper_constants(tree)
    if not constants:
        return []
    found: list[tuple[int, str]] = []
    for func in _enclosing_functions(tree):
        for node in ast.walk(func):
            if not isinstance(node, ast.Call):
                continue
            target = _write_truncate_target(node) or _unappended_tee_target(node)
            if target is None:
                continue
            resolved = _resolve_one_hop(target, func)
            hit = _bare_constant_reference(resolved, constants)
            if hit is not None:
                found.append((node.lineno, hit))
    return found


def _findings(path: Path) -> list[tuple[int, str]]:
    return _findings_in_source(path.read_text())


def package_offenders(root: Path = PKG) -> dict[str, list[tuple[int, str]]]:
    offenders: dict[str, list[tuple[int, str]]] = {}
    for path in modules(root):
        unexplained = [(ln, const) for ln, const in _findings(path) if (rel(path, root), ln) not in ALLOWLIST]
        if unexplained:
            offenders[rel(path, root)] = unexplained
    return offenders


def test_no_module_level_constant_is_a_truncating_write_target():
    """THE GUARD. A finding here names the exact file:line and constant --
    the fix is to key the write by a per-invocation identity (`run_id`, a
    timestamp) instead, mirroring `supervisor_log_name()`/
    `image_events_log_name()` (cassini-x5ap)."""
    offenders = package_offenders()
    assert offenders == {}, (
        f"{offenders} truncate a FIXED, identity-free path on open -- a later invocation for the "
        "same worktree/wid will destroy an earlier one's own record before writing anything of its "
        "own (cassini-x5ap's own disease). Key the destination by a per-invocation identity "
        "(run_id, a timestamp) instead, or add an ALLOWLIST entry here explaining why this one is "
        "safe or deliberately deferred."
    )


def test_the_allowlist_only_shrinks():
    """A stale entry documents debt already repaid -- the same ratchet
    test_guards_second_reaper_clock.py's own ALLOWLIST enforces."""
    for filename, lineno in ALLOWLIST:
        offending_lines = {ln for ln, _const in _findings(PKG / filename)}
        assert lineno in offending_lines, (
            f"{filename}:{lineno} is allowlisted but no longer offends -- remove the stale entry."
        )


class TestTheGuardWouldCatchANewIdentityFreeTruncatingWrite:
    """Meta-tests -- positive, negative, and (since this guard uses `re` for
    its word-boundary constant match) the regex-slip case this suite's own
    guard-authoring convention requires."""

    def test_positive_an_unappended_tee_against_a_bare_constant_is_caught(self):
        source = (
            "import subprocess\n"
            'LOG_NAME = ".probe.log"\n'
            "def f(workdir):\n"
            "    path = workdir + LOG_NAME\n"
            '    subprocess.Popen(["tee", path], stdin=subprocess.PIPE)\n'
        )
        assert _findings_in_source(source) == [(5, "LOG_NAME")]

    def test_positive_a_write_truncate_open_against_a_bare_constant_is_caught(self):
        source = (
            'LOG_NAME = ".probe.log"\n'
            "def f(workdir):\n"
            "    dest = workdir + LOG_NAME\n"
            '    with open(dest, "w") as fh:\n'
            '        fh.write("x")\n'
        )
        assert _findings_in_source(source) == [(4, "LOG_NAME")]

    def test_positive_a_truncating_write_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        source = (
            'LOG_NAME = ".probe.log"\n'
            "def f(workdir):\n"
            '    with open(workdir + LOG_NAME, "w") as fh:\n'
            '        fh.write("x")\n'
        )

        assert package_offenders(plant(tmp_path, {"fleet/bake.py": source})) == {"fleet/bake.py": [(3, "LOG_NAME")]}

    def test_negative_a_run_scoped_open_is_not_caught(self):
        """The FIXED shape: the destination is built from a function call
        keyed by an identity (`run_id`), not a bare constant -- exactly
        `supervisor_log_name(run_id)`/`image_events_log_name(run_id)`."""
        source = (
            "def _log_name(run_id):\n"
            '    return f".probe-{run_id}.log"\n'
            "def f(workdir, run_id):\n"
            "    dest = workdir + _log_name(run_id)\n"
            '    with open(dest, "w") as fh:\n'
            '        fh.write("x")\n'
        )
        assert _findings_in_source(source) == []

    def test_negative_an_appended_tee_is_not_caught(self):
        """`tee -a` never truncates -- option 1 from cassini-x5ap's own
        design fork, a legitimate alternative fix this guard must not ban."""
        source = (
            "import subprocess\n"
            'LOG_NAME = ".probe.log"\n'
            "def f(workdir):\n"
            "    path = workdir + LOG_NAME\n"
            '    subprocess.Popen(["tee", "-a", path], stdin=subprocess.PIPE)\n'
        )
        assert _findings_in_source(source) == []

    def test_negative_a_read_mode_open_is_not_caught(self):
        """Reading never truncates -- only `"w"` is the disease's own mode."""
        source = 'LOG_NAME = ".probe.log"\ndef f(workdir):\n    dest = workdir + LOG_NAME\n    open(dest).read()\n'
        assert _findings_in_source(source) == []

    def test_a_constant_that_is_merely_a_textual_substring_does_not_falsely_match(self):
        """Regex-slip case this suite's own convention asks for: a naive bare
        `name in source` substring check (no word-boundary anchor at all)
        would wrongly credit `WORKDIR_LOG_NAME` as a reference to the
        UNRELATED, shorter constant `LOG_NAME` merely because the second
        spells out the same characters inside the first. `\\bLOG_NAME\\b`
        must not match at that position -- the character immediately before
        it (`_`) is itself a word character, so there is no boundary there."""
        expr = ast.parse("WORKDIR_LOG_NAME", mode="eval").body
        assert _bare_constant_reference(expr, {"LOG_NAME"}) is None
