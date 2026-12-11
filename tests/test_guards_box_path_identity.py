"""cassini-m2js: no function may hand a box-only path straight to a
primitive that assumes it can `open()` it, without first naming WHICH
execution context (orchestrator vs on-box vs inside-container) makes that
assumption true.

`srccache.py` (cassini-98u1) proved the shape for one violator: neither
`push_box_copy()` nor `_assert_image_matches_source()` asks `__file__`
anything any more, they ask `srccache.resolved_source_root()` — one
canonical resolver, explicit about what it promises. This ticket found two
more live violators of the SAME missing concept ("where does this process
actually run, and what does that identity let it safely touch"), both
`slots.py` call sites:

1. `cassini/main.py`'s `cap()` command called `slots.recorded_cap(base)`/
   `slots.set_cap(base, count)` — a bare local `open()`/`os.replace()` on
   `run_base()`, a path on the BOX — with no `on_workload_host()` gate,
   unlike every other command in this module. Silently read/wrote the
   WRONG machine's own filesystem unless the operator happened to be SSH'd
   onto the box.

2. `lifecycle.start_run()` called `slots.wid_lock(base, ...)` where `base`
   was `run_base()`, the BOX's own path — but `start_run()` executes on
   the ORCHESTRATING machine (wherever `cassini run` was invoked from), not
   necessarily the box. Merged, then REVERTED the same day after a real
   `REMOTE_TEST_HOST=worker-a-vm cassini run` on the Mac crashed with
   `OSError [Errno 30] Read-only file system: '/srv'` — no test caught it,
   because every test stubbed `base` as a writable `tmp_path`, so the REAL
   primitive was never exercised against the REAL production call site's
   REAL argument (cassini-djs9's own postmortem).

## Why AST, not regex

Matches code SHAPE, the same way `test_guards_source_root_derivation.py`
does: immune to formatting variants, and does not confuse a docstring/
comment (this file's own module docstring names `run_base()`, `slots.
wid_lock`, and `on_workload_host()` extensively) with the pattern actually
being CODE.

## Two guards, because the two violators had two different shapes

`wid_lock()`'s bug was a WRONG VALUE reaching a correct-looking call —
`base` names a box path, but the caller needed one local to itself. An
AST scan cannot always tell a safe `base` (ensure_sidecar's own parameter,
which its caller resolves via `mount_root(workdir)`, never `run_base()`)
from an unsafe one (start_run()'s `base`, which IS `run_base()`) by shape
alone, without also knowing the call site's own semantics — so this guard
is scoped by ENCLOSING FUNCTION NAME, the same way the source-root guard's
own ALLOWLIST is scoped by MODULE name: one narrow, explained exception
(`ensure_sidecar`), everything else banned from reaching for `base`/
`run_base()`/`model.run_root()` as `wid_lock()`'s first argument at all.

`cap()`'s bug was a MISSING GATE — the call itself was not wrong, calling
it unconditionally was. That shape is checkable directly: any function
outside `slots.py`/the allowlist that calls a `slots.*` primitive taking a
`base` (`recorded_cap`/`set_cap`/`provision`/`acquire`) must also reference
`on_workload_host` somewhere in its own body, textually — the same
best-effort, function-scoped heuristic in spirit as the rest of this file
matching SHAPE, not full control-flow analysis.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# --- Guard 1: wid_lock()'s first argument -----------------------------------

_WID_LOCK_BASE_ARG_ALLOWLIST: dict[str, tuple[str, str]] = {
    "ensure_sidecar": (
        "cassini-uhyn/cassini-m2js: ensure_sidecar()'s own `base` parameter is the "
        "box-SHARED, bind-mounted root its caller resolves via `mount_root(workdir)` "
        "before ever passing it in here -- never `run_base()`/`model.run_root()` "
        "directly -- and this function picks `slots.orchestrator_lock_base()` instead "
        "of `base` whenever `on_workload_host()` says this process is not genuinely on "
        "the box `base` names, unlike start_run() (the function cassini-djs9 crashed), "
        "which handed a box path to wid_lock() unconditionally.",
        "sidecar.py",
    ),
}


def _is_run_base_call(node: ast.expr) -> bool:
    """`run_base()` / `model.run_root()` / a bare `run_root()` — the box-root
    resolvers a `wid_lock()` caller must never hand straight through."""
    if not isinstance(node, ast.Call) or node.args or node.keywords:
        return False
    func = node.func
    if isinstance(func, ast.Name):
        return func.id in ("run_base", "run_root")
    if isinstance(func, ast.Attribute):
        return func.attr in ("run_base", "run_root")
    return False


def _is_bare_base_name(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id == "base"


def _wid_lock_first_arg(node: ast.Call) -> ast.expr | None:
    func = node.func
    is_wid_lock = (isinstance(func, ast.Name) and func.id == "wid_lock") or (
        isinstance(func, ast.Attribute) and func.attr == "wid_lock"
    )
    if not is_wid_lock:
        return None
    if node.args:
        return node.args[0]
    for kw in node.keywords:
        if kw.arg == "base":
            return kw.value
    return None


def _wid_lock_base_violations(source: str) -> list[tuple[int, str, str]]:
    """`(lineno, enclosing function name, what was passed)` for every
    `wid_lock(...)` call whose first argument is a bare `base` Name or a
    direct `run_base()`/`run_root()` call, outside the allowlist."""
    tree = ast.parse(source)
    found: list[tuple[int, str, str]] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self._stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self._stack.append(node.name)
            self.generic_visit(node)
            self._stack.pop()

        visit_AsyncFunctionDef = visit_FunctionDef  # noqa: N815 - ast visitor naming convention

        def visit_Call(self, node: ast.Call) -> None:
            arg = _wid_lock_first_arg(node)
            if arg is not None:
                enclosing = self._stack[-1] if self._stack else "<module>"
                if enclosing not in _WID_LOCK_BASE_ARG_ALLOWLIST:
                    if _is_bare_base_name(arg):
                        found.append((node.lineno, enclosing, "base"))
                    elif _is_run_base_call(arg):
                        name = arg.func.id if isinstance(arg.func, ast.Name) else arg.func.attr  # type: ignore[union-attr]
                        found.append((node.lineno, enclosing, f"{name}()"))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


# --- Guard 2: slots.* primitives called with no on_workload_host() gate -----

_UNGATED_SLOTS_CALL_ALLOWLIST: dict[str, tuple[str, str]] = {
    "supervisor.py": (
        "cassini-m2js: supervisor.py's `run()` calls slots.provision()/slots.acquire() "
        "directly with `base` -- safe unconditionally, because this module IS the code "
        "that runs INSIDE the supervisor container ON the box (main.py's own start_run() "
        "sets CASSINI_LOCAL=1 on that container specifically so on_workload_host() reads "
        "True there, per lifecycle.py's own comment beside that flag).",
        "run",
    ),
}

_GATED_SLOTS_FUNCS = {"recorded_cap", "set_cap", "provision", "acquire"}


def _references_on_workload_host(node: ast.AST) -> bool:
    return any(
        (isinstance(n, ast.Name) and n.id == "on_workload_host")
        or (isinstance(n, ast.Attribute) and n.attr == "on_workload_host")
        for n in ast.walk(node)
    )


def _ungated_slots_calls(source: str) -> list[tuple[int, str, str]]:
    """`(lineno, enclosing function, slots.* symbol)` for every direct call to
    a base-taking `slots.*` primitive whose enclosing function's own body
    never mentions `on_workload_host` at all."""
    tree = ast.parse(source)
    found: list[tuple[int, str, str]] = []

    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        gated = _references_on_workload_host(fn)
        if gated:
            continue
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "slots":
                if func.attr in _GATED_SLOTS_FUNCS:
                    found.append((node.lineno, fn.name, f"slots.{func.attr}"))
    return found


def _modules(root: Path = PKG) -> list[Path]:
    return [p for p in modules(root) if p.name != "__init__.py"]


def _wid_lock_offenders(root: Path = PKG) -> list[str]:
    offenders: list[str] = []
    for mod in _modules(root):
        found = _wid_lock_base_violations(mod.read_text())
        if found:
            offenders.append(
                f"{rel(mod, root)}: " + ", ".join(f"line {ln} (in {fn}, passed {what})" for ln, fn, what in found)
            )
    return offenders


def _ungated_slots_offenders(root: Path = PKG) -> list[str]:
    offenders: list[str] = []
    for mod in _modules(root):
        if rel(mod, root) == "slots.py":
            continue
        found = _ungated_slots_calls(mod.read_text())
        reason = _UNGATED_SLOTS_CALL_ALLOWLIST.get(rel(mod, root))
        if reason is not None:
            found = [f for f in found if f[1] != reason[1]]
        if found:
            offenders.append(f"{rel(mod, root)}: " + ", ".join(f"line {ln} (in {fn}) {sym}" for ln, fn, sym in found))
    return offenders


class TestTheGuardCatchesTheKnownShapes:
    """Meta-tests: prove the scanners distinguish the real bug shapes from
    safe code before trusting them against the real tree."""

    def test_wid_lock_with_a_bare_base_name_is_caught(self) -> None:
        source = "def start_run(*, base):\n    with slots.wid_lock(base, 'x-run-launch'):\n        pass\n"
        found = _wid_lock_base_violations(source)
        assert found == [(2, "start_run", "base")]

    def test_wid_lock_with_run_base_call_is_caught(self) -> None:
        source = "def f():\n    with slots.wid_lock(run_base(), 'x'):\n        pass\n"
        found = _wid_lock_base_violations(source)
        assert found and found[0][2] == "run_base()"

    def test_wid_lock_with_model_run_root_is_caught(self) -> None:
        source = "def f():\n    with slots.wid_lock(model.run_root(), 'x'):\n        pass\n"
        found = _wid_lock_base_violations(source)
        assert found and found[0][2] == "run_root()"

    def test_the_allowlisted_function_name_is_not_flagged(self) -> None:
        source = (
            "def ensure_sidecar(wid, *, worktree, base, db=None):\n"
            "    with slots.wid_lock(base, f'{wid}-sidecar'):\n"
            "        pass\n"
        )
        assert _wid_lock_base_violations(source) == []

    def test_a_resolver_call_with_a_different_name_is_not_flagged(self) -> None:
        """`orchestrator_lock_base()` -- the actual fix -- must never trip this."""
        source = (
            "def start_run(*, base, kind):\n"
            "    with slots.wid_lock(slots.orchestrator_lock_base(), 'x-run-launch'):\n"
            "        pass\n"
        )
        assert _wid_lock_base_violations(source) == []

    def test_a_docstring_mentioning_the_pattern_is_not_flagged(self) -> None:
        source = '"""Once called `slots.wid_lock(base, ...)` and `slots.wid_lock(run_base(), ...)`.\n"""\nimport os\n'
        assert _wid_lock_base_violations(source) == []

    def test_ungated_slots_recorded_cap_is_caught(self) -> None:
        source = "def cap(count):\n    base = run_base()\n    current = slots.recorded_cap(base)\n"
        found = _ungated_slots_calls(source)
        assert found == [(3, "cap", "slots.recorded_cap")]

    def test_a_gated_call_referencing_on_workload_host_is_not_flagged(self) -> None:
        source = (
            "def cap(count):\n"
            "    base = run_base()\n"
            "    local = on_workload_host()\n"
            "    current = slots.recorded_cap(base) if local else _remote_recorded_cap(base)\n"
        )
        assert _ungated_slots_calls(source) == []

    def test_a_call_via_the_runtime_module_attribute_also_counts_as_gated(self) -> None:
        source = (
            "def cap(count):\n"
            "    base = run_base()\n"
            "    current = slots.recorded_cap(base) if runtime.on_workload_host() else None\n"
        )
        assert _ungated_slots_calls(source) == []


class TestNoNewViolationExists:
    """The ratchet over the real source tree."""

    def test_no_function_hands_wid_lock_a_bare_box_root(self) -> None:
        offenders = _wid_lock_offenders()
        assert not offenders, (
            "these pass a box-only path (`base`/`run_base()`/`model.run_root()`) straight into "
            "slots.wid_lock() -- correct only for code guaranteed to already run ON the box "
            "(cassini-djs9 crashed a real orchestrator-side call shaped exactly like this); use "
            "`slots.orchestrator_lock_base()` for a lock that must be scoped to whichever machine "
            "is running THIS process instead:\n  " + "\n  ".join(offenders)
        )

    def test_no_function_calls_a_slots_base_primitive_with_no_on_workload_host_gate(self) -> None:
        offenders = _ungated_slots_offenders()
        assert not offenders, (
            "these call a slots.py primitive that assumes `base` is locally open()-able, with no "
            "on_workload_host() reference anywhere in the calling function to say when that is true "
            "(cassini-m2js: main.py's cap() command did exactly this, silently reading/writing "
            "whichever machine `cassini cap` happened to run on):\n  " + "\n  ".join(offenders)
        )

    def test_both_scans_read_the_fleet(self, tmp_path) -> None:
        """The scans read subpackages (cassini-2i57.2): a fleet module that
        hands wid_lock a box root, or calls an ungated slots primitive, is
        named by its path inside the package. Only the package's own slots.py
        is exempt from the second, not a fleet module of the same name."""
        ungated = "def cap(count):\n    base = run_base()\n    current = slots.recorded_cap(base)\n"
        root = plant(
            tmp_path,
            {
                "fleet/service.py": "def f():\n    with slots.wid_lock(run_base(), 'x'):\n        pass\n",
                "fleet/slots.py": ungated,
                "slots.py": ungated,
            },
        )

        assert _wid_lock_offenders(root) == ["fleet/service.py: line 2 (in f, passed run_base())"]
        assert _ungated_slots_offenders(root) == ["fleet/slots.py: line 3 (in cap) slots.recorded_cap"]

    def test_the_wid_lock_allowlist_only_shrinks(self) -> None:
        for fn, (_reason, mod) in _WID_LOCK_BASE_ARG_ALLOWLIST.items():
            src = (PKG / mod).read_text()
            assert f"def {fn}(" in src, f"{fn} no longer exists in {mod} -- delete its allowlist entry"

    def test_every_wid_lock_allowlist_entry_explains_itself_and_names_a_bead(self) -> None:
        for fn, (reason, _mod) in _WID_LOCK_BASE_ARG_ALLOWLIST.items():
            assert len(reason) > 60, f"{fn} has no real justification"
            assert "cassini-" in reason, f"{fn} does not name the bead(s) that decided this exception"

    def test_every_ungated_slots_allowlist_entry_explains_itself_and_names_a_bead(self) -> None:
        for mod, (reason, _fn) in _UNGATED_SLOTS_CALL_ALLOWLIST.items():
            assert len(reason) > 60, f"{mod} has no real justification"
            assert "cassini-" in reason, f"{mod} does not name the bead(s) that decided this exception"
