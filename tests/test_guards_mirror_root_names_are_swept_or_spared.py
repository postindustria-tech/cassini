"""cassini-9nau: every name cassini joins onto a run's workdir is either spared
by sync.clean_sweep_protects() or allowlisted here with its reason.

The workdir IS the worktree's mirror root on the box (`base/wid`), and
`sync.sync_tree()`'s full sweep deletes everything there that the local
worktree neither tracks nor gitignores. A cassini-invented file name is one no
target repo has reason to gitignore, so a record cassini writes into that root
is deleted by the next launch unless `clean_sweep_protects()` names it. That
has now happened four times, one new record at a time: manifest.json
(cassini-5j42), the slice report (cassini-ksd2), the displaced records
(cassini-98i4), and the run-started marker (cassini-9nau). Each was found after
the fact, by its loss.

The rule, checked over every `os.path.join(workdir | results_dir, X)` and every
`f"{workdir}/{X}"` in the package:

1. X resolves to a concrete name: a string literal, a module constant, a
   name function called with a sample run id, or a local variable that every
   assignment in the function sets to one of those; and
2. `sync.clean_sweep_protects()` spares that name.

A site that breaks either rule must be in ALLOWLIST with its reason: a path the
target repo owns or a read of a path cassini never writes (NOT_RUN_RECORDS), or
a known gap with its follow-up (KNOWN_GAPS). The allowlist only shrinks: an
entry that no longer matches a violating site fails the ratchet test.

AST-based, so there is no regex to slip; the meta-tests feed one offending and
one clean source for each rule.
"""

from __future__ import annotations

import ast
import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from cassini import lifecycle, manifest, supervisor, sync
from tests.package_scan import PKG, dotted, modules, plant, rel

ROOT_VARS = frozenset({"workdir", "results_dir"})
# Shaped as lifecycle.launch() mints a run id (uuid.uuid4().hex), because
# sync.clean_sweep_protects() spares a per-run name (slice report, displaced
# record, run log, image-events log) only when it carries a real run id
# (cassini-3y1j).
SAMPLE_RUN_ID = "9a1d0c55e2b84f6c8d3e7f1a2b4c6d8e"

# (file, function, the joined expression as ast.unparse() spells it) -> reason.
#
# Records cassini writes that the next launch's sweep deletes. Empty since
# cassini-p1dx protected the supervisor's logs; an entry must name the bead
# that removes it.
KNOWN_GAPS: dict[tuple[str, str, str], str] = {}

# Joins that are not cassini's own run records: paths the target repo owns,
# and reads of paths cassini never writes.
NOT_RUN_RECORDS: dict[tuple[str, str, str], str] = {
    ("supervisor.py", "_evidence_for", "'test-results'"): (
        "the target repo's runner writes test-results/; a read of a repo-owned path"
    ),
    ("supervisor.py", "_evidence_for", "step.report"): "a gate step's report path from the repo's profile; read only",
    ("supervisor.py", "grade_gate_steps", "log_path"): "a read of a log path the caller passes in",
    ("supervisor.py", "prepare_run_dir", "'.git'"): (
        "the box's reconstructed repo; .git is in sync.FIND_SKIP_DIRS, never walked by the sweep"
    ),
    ("supervisor.py", "_test_results_snapshot", "'test-results'"): (
        "the target repo's runner writes test-results/; a read of a repo-owned path"
    ),
}

ALLOWLIST: dict[tuple[str, str, str], str] = {**KNOWN_GAPS, **NOT_RUN_RECORDS}


@dataclass(frozen=True)
class Site:
    filename: str
    function: str
    expr: str
    lineno: int
    name: str | None  # the resolved name, or None when the expression does not resolve


def _is_os_path_join(func: ast.expr) -> bool:
    return (
        isinstance(func, ast.Attribute)
        and func.attr == "join"
        and isinstance(func.value, ast.Attribute)
        and func.value.attr == "path"
        and isinstance(func.value.value, ast.Name)
        and func.value.value.id == "os"
    )


def _is_root(node: ast.expr) -> bool:
    return isinstance(node, ast.Name) and node.id in ROOT_VARS


def _joined(node: ast.AST) -> list[ast.expr]:
    """The expressions `node` joins onto a workdir, if any."""
    if isinstance(node, ast.Call) and _is_os_path_join(node.func) and len(node.args) >= 2 and _is_root(node.args[0]):
        return [node.args[1]]
    if isinstance(node, ast.JoinedStr):
        parts = node.values
        return [
            parts[i + 2].value
            for i in range(len(parts) - 2)
            if isinstance(parts[i], ast.FormattedValue)
            and _is_root(parts[i].value)
            and isinstance(parts[i + 1], ast.Constant)
            and parts[i + 1].value == "/"
            and isinstance(parts[i + 2], ast.FormattedValue)
        ]
    return []


def _lookup(expr: ast.expr, namespace: Mapping[str, object]) -> object | None:
    if isinstance(expr, ast.Name):
        return namespace.get(expr.id)
    if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
        owner = namespace.get(expr.value.id)
        return getattr(owner, expr.attr, None) if owner is not None else None
    return None


def _locals(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> dict[str, list[ast.expr] | None]:
    """Each local name of `fn` -> the values its plain assignments give it, or
    None when anything else also binds it (a parameter, a loop target, a `with`
    target, an augmented assignment, a tuple unpacking), since then the value
    the join sees is not readable from the source."""
    params = [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs, fn.args.vararg, fn.args.kwarg]
    plain: dict[str, list[ast.expr]] = {}
    plain_targets: set[int] = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            plain.setdefault(node.targets[0].id, []).append(node.value)
            plain_targets.add(id(node.targets[0]))
        elif isinstance(node, ast.AnnAssign) and node.value is not None and isinstance(node.target, ast.Name):
            plain.setdefault(node.target.id, []).append(node.value)
            plain_targets.add(id(node.target))
    out: dict[str, list[ast.expr] | None] = dict(plain)
    for arg in params:
        if arg is not None:
            out[arg.arg] = None
    for node in ast.walk(fn):
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store) and id(node) not in plain_targets:
            out[node.id] = None
    return out


def _resolve_local(values: list[ast.expr] | None, namespace: Mapping[str, object]) -> str | None:
    """The one name every assignment gives a local, or None. An assignment of
    None is skipped: a None is "no file yet", and joining it would raise."""
    if values is None:
        return None
    named = {_resolve(v, namespace) for v in values if not (isinstance(v, ast.Constant) and v.value is None)}
    return named.pop() if len(named) == 1 else None


def _resolve(
    expr: ast.expr,
    namespace: Mapping[str, object],
    local: Mapping[str, list[ast.expr] | None] | None = None,
) -> str | None:
    if local is not None and isinstance(expr, ast.Name) and expr.id in local:
        return _resolve_local(local[expr.id], namespace)
    if isinstance(expr, ast.Constant):
        return expr.value if isinstance(expr.value, str) else None
    if isinstance(expr, ast.Call):
        fn = _lookup(expr.func, namespace)
        if not callable(fn) or expr.keywords:
            return None
        try:
            value = fn(*(SAMPLE_RUN_ID for _ in expr.args))
        except Exception:  # noqa: BLE001 -- a call that cannot run on a sample id does not resolve
            return None
        return value if isinstance(value, str) else None
    value = _lookup(expr, namespace)
    return value if isinstance(value, str) else None


def sites(source: str, filename: str, namespace: Mapping[str, object]) -> list[Site]:
    found: list[Site] = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        local = _locals(fn)
        for node in ast.walk(fn):
            for expr in _joined(node):
                found.append(Site(filename, fn.name, ast.unparse(expr), node.lineno, _resolve(expr, namespace, local)))
    return found


def _violates(site: Site) -> bool:
    return site.name is None or not sync.clean_sweep_protects(site.name)


def violations(found: list[Site], allowlist: Mapping[tuple[str, str, str], str]) -> list[str]:
    out: list[str] = []
    for site in found:
        if not _violates(site) or (site.filename, site.function, site.expr) in allowlist:
            continue
        what = (
            f"joins {site.expr}, which does not resolve to a name"
            if site.name is None
            else f"joins {site.name!r} ({site.expr}), which sync.clean_sweep_protects() does not spare"
        )
        out.append(
            f"{site.filename}:{site.lineno} {site.function}() {what}; the next launch's full sweep deletes "
            "a cassini-invented file there. Add it to the protected names, or allowlist it here with its reason."
        )
    return out


def _imported(name: str) -> Mapping[str, object]:
    return vars(importlib.import_module(name))


def _package_sites(root: Path = PKG, namespace_of: Callable[[str], Mapping[str, object]] = _imported) -> list[Site]:
    """Every workdir join in the package, subpackages included, each resolved
    against the namespace of the module it is written in."""
    found: list[Site] = []
    for path in modules(root):
        source = path.read_text()
        if not any(f"{v}" in source for v in ROOT_VARS):
            continue
        found.extend(sites(source, rel(path, root), namespace_of(dotted(path, root))))
    return found


def test_every_name_joined_onto_a_workdir_is_spared_or_allowlisted():
    found = _package_sites()
    assert found, "the scan found no workdir joins at all; the guard is looking in the wrong place"
    assert violations(found, ALLOWLIST) == []


def test_the_allowlist_only_shrinks():
    live = {(s.filename, s.function, s.expr) for s in _package_sites() if _violates(s)}
    stale = sorted(set(ALLOWLIST) - live)
    assert stale == [], f"allowlist entries that no longer match a violating site; remove them: {stale}"


def test_the_records_cassini_writes_are_resolved_and_spared():
    """Non-vacuity: the guard really resolves the records the fixed bugs were
    about, rather than passing because it resolved nothing."""
    spared = {s.name for s in _package_sites() if s.name is not None and not _violates(s)}
    assert {
        manifest.MANIFEST_NAME,
        manifest.RUN_STARTED_NAME,
        manifest.displaced_name(SAMPLE_RUN_ID),
        lifecycle.slice_report_name(SAMPLE_RUN_ID),
        supervisor.supervisor_log_name(SAMPLE_RUN_ID),
        supervisor.SUPERVISOR_LOG_NAME,
        supervisor.image_events_log_name(SAMPLE_RUN_ID),
    } <= spared


class TestTheGuardItself:
    NAMESPACE: Mapping[str, object] = {
        "manifest": manifest,
        "lifecycle": lifecycle,
        "MANIFEST_NAME": manifest.MANIFEST_NAME,
        "RUN_STARTED_NAME": manifest.RUN_STARTED_NAME,
        "NEW_RECORD_NAME": "cassini-new-record.json",
        "supervisor_log_name": supervisor.supervisor_log_name,
        "new_record_name": lambda run_id: f"cassini-new-record-{run_id}.json",
    }

    def _violations(self, source: str) -> list[str]:
        return violations(sites(source, "x.py", self.NAMESPACE), {})

    def test_a_new_unprotected_record_constant_is_caught(self):
        src = "def write(workdir):\n    open(os.path.join(workdir, NEW_RECORD_NAME), 'w')\n"
        assert len(self._violations(src)) == 1

    def test_a_join_in_the_fleet_is_caught_and_resolved_in_its_own_module(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2): a fleet module's join
        is named by its path inside the package, and its names resolve in
        that fleet module, not in a top-level one."""
        src = "def write(results_dir):\n    return os.path.join(results_dir, 'cassini-new-record.json')\n"
        asked: list[str] = []

        def namespace_of(name: str) -> Mapping[str, object]:
            asked.append(name)
            return {}

        found = _package_sites(plant(tmp_path, {"fleet/archive.py": src}), namespace_of)

        assert [v.split(" ")[:2] for v in violations(found, {})] == [["fleet/archive.py:2", "write()"]]
        assert asked == ["cassini.fleet.archive"]

    def test_a_new_unprotected_literal_is_caught(self):
        src = "def write(results_dir):\n    return os.path.join(results_dir, 'cassini-new-record.json')\n"
        assert len(self._violations(src)) == 1

    def test_a_name_that_does_not_resolve_is_caught(self):
        src = "def write(workdir, name):\n    return os.path.join(workdir, name)\n"
        assert len(self._violations(src)) == 1

    def test_an_fstring_join_is_caught(self):
        src = "def argv(workdir):\n    return f'--out={workdir}/{NEW_RECORD_NAME}'\n"
        assert len(self._violations(src)) == 1

    def test_the_real_protected_shapes_pass(self):
        src = (
            "def a(results_dir):\n    return os.path.join(results_dir, MANIFEST_NAME)\n"
            "def b(results_dir):\n    return os.path.join(results_dir, RUN_STARTED_NAME)\n"
            "def c(results_dir, run_id):\n    return os.path.join(results_dir, manifest.displaced_name(run_id))\n"
            "def d(workdir, run_id):\n    return f'--junitxml={workdir}/{lifecycle.slice_report_name(run_id)}'\n"
        )
        assert self._violations(src) == []

    def test_a_join_onto_another_directory_is_out_of_scope(self):
        src = "def other(dest):\n    return os.path.join(dest, NEW_RECORD_NAME)\n"
        assert self._violations(src) == []

    def test_a_local_name_set_to_an_unprotected_record_is_caught(self):
        src = (
            "def write(workdir, run_id):\n"
            "    name = new_record_name(run_id)\n"
            "    open(os.path.join(workdir, name), 'w')\n"
        )
        assert len(self._violations(src)) == 1

    def test_a_local_name_set_to_a_protected_record_passes(self):
        """The shape supervisor.run() has: declared None, assigned once."""
        src = (
            "def run(workdir, run_id):\n"
            "    run_log_name: str | None = None\n"
            "    run_log_name = supervisor_log_name(run_id)\n"
            "    return os.path.join(workdir, run_log_name)\n"
        )
        assert self._violations(src) == []

    def test_a_local_name_assigned_two_different_names_is_caught(self):
        src = (
            "def run(workdir, run_id, retry):\n"
            "    name = supervisor_log_name(run_id)\n"
            "    if retry:\n"
            "        name = new_record_name(run_id)\n"
            "    return os.path.join(workdir, name)\n"
        )
        assert len(self._violations(src)) == 1

    def test_a_local_name_bound_another_way_is_caught(self):
        src = (
            "def run(workdir, run_ids):\n"
            "    name = supervisor_log_name(run_ids[0])\n"
            "    for name in run_ids:\n"
            "        open(os.path.join(workdir, name), 'w')\n"
        )
        assert len(self._violations(src)) == 1

    def test_a_parameter_reassigned_in_the_body_is_caught(self):
        """The caller's value reaches the join whenever the branch is not taken."""
        src = (
            "def run(workdir, run_id, name=None):\n"
            "    if name is None:\n"
            "        name = supervisor_log_name(run_id)\n"
            "    return os.path.join(workdir, name)\n"
        )
        assert len(self._violations(src)) == 1
