"""cassini-3y1j: no code recognises a per-run file by its name's start and end.

A per-run file in the mirror root (a slice report, a displaced record, a run
log, an image-events log) carries the run id that wrote it.
`sync.clean_sweep_protects()` recognises one by a single rule: the kind's
prefix, a run id in the shape `lifecycle.launch()` mints, and the kind's
suffix, over the whole path. The slice-report and displaced-record rules used to
test only `startswith(prefix)` and `endswith(suffix)`, and so also spared files
no run wrote, such as a file inside a directory named like a slice report. A
second recogniser written that way would bring the same hole back, in whichever
direction it acts.

The rule, checked over every call to `startswith`, `endswith`, `glob`, `iglob`
and `fnmatch` in the package: no argument may resolve to a string that begins
with a per-run prefix. The prefixes come from the four real name functions, so
a renamed kind is still covered. A site that breaks the rule must be in
KNOWN_GAPS with its reason, and the list only shrinks.

AST-based: an argument is resolved as a string literal, a module constant, or
an attribute of an imported module, so the prefix is caught however it is
spelled. The meta-tests feed each spelling.
"""

from __future__ import annotations

import ast
import importlib
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from cassini import lifecycle, manifest, supervisor
from tests.package_scan import PKG, dotted, modules, plant, rel

MATCHERS = frozenset({"startswith", "endswith", "glob", "iglob", "fnmatch", "fnmatchcase"})
_SENTINEL = "\x00"
PER_RUN_PREFIXES = tuple(
    name_for(_SENTINEL).split(_SENTINEL)[0]
    for name_for in (
        lifecycle.slice_report_name,
        manifest.displaced_name,
        supervisor.supervisor_log_name,
        supervisor.image_events_log_name,
    )
)

# (file, function) -> reason. Only shrinks.
KNOWN_GAPS: dict[tuple[str, str], str] = {}


@dataclass(frozen=True)
class Site:
    filename: str
    function: str
    lineno: int
    call: str
    matched: str


def _strings(node: ast.AST, namespace: Mapping[str, object]) -> list[str]:
    """Every string an argument subtree resolves to: literals, module
    constants, and attributes of objects in the module's namespace."""
    out: list[str] = []
    for sub in ast.walk(node):
        value: object = None
        if isinstance(sub, ast.Constant):
            value = sub.value
        elif isinstance(sub, ast.Name):
            value = namespace.get(sub.id)
        elif isinstance(sub, ast.Attribute) and isinstance(sub.value, ast.Name):
            owner = namespace.get(sub.value.id)
            value = getattr(owner, sub.attr, None) if owner is not None else None
        if isinstance(value, str):
            out.append(value)
    return out


def _callee(func: ast.expr) -> str | None:
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def sites(source: str, filename: str, namespace: Mapping[str, object]) -> list[Site]:
    found: list[Site] = []
    tree = ast.parse(source)
    scopes: list[tuple[str, ast.AST]] = [("<module>", tree)]
    scopes += [(n.name, n) for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
    seen: set[int] = set()
    # Innermost function first, so a call is attributed to the function it is in.
    for name, scope in reversed(scopes):
        for node in ast.walk(scope):
            if not isinstance(node, ast.Call) or id(node) in seen or _callee(node.func) not in MATCHERS:
                continue
            seen.add(id(node))
            for text in (
                s for arg in [*node.args, *(k.value for k in node.keywords)] for s in _strings(arg, namespace)
            ):
                if any(text.startswith(p) for p in PER_RUN_PREFIXES):
                    found.append(Site(filename, name, node.lineno, ast.unparse(node), text))
                    break
    return found


def violations(found: list[Site], gaps: Mapping[tuple[str, str], str]) -> list[str]:
    return [
        f"{s.filename}:{s.lineno} {s.function}() recognises a per-run file by its prefix {s.matched!r} ({s.call}); "
        "match the whole name with the run id instead, as sync.clean_sweep_protects() does (cassini-3y1j)"
        for s in found
        if (s.filename, s.function) not in gaps
    ]


def _imported(name: str) -> Mapping[str, object]:
    return vars(importlib.import_module(name))


def _package_sites(root: Path = PKG, namespace_of: Callable[[str], Mapping[str, object]] = _imported) -> list[Site]:
    """Every matcher call in the package, subpackages included, each
    resolved against the namespace of the module it is written in."""
    found: list[Site] = []
    for path in modules(root):
        found.extend(sites(path.read_text(), rel(path, root), namespace_of(dotted(path, root))))
    return found


def test_no_code_recognises_a_per_run_file_by_its_prefix():
    assert violations(_package_sites(), KNOWN_GAPS) == []


def test_the_known_gaps_only_shrink():
    live = {(s.filename, s.function) for s in _package_sites()}
    stale = sorted(set(KNOWN_GAPS) - live)
    assert stale == [], f"KNOWN_GAPS entries that no longer match a site; remove them: {stale}"


def test_the_prefixes_come_from_the_real_name_functions():
    """Non-vacuity: the guard looks for the four kinds' real prefixes."""
    assert PER_RUN_PREFIXES == (
        ".cassini-slice-",
        manifest.MANIFEST_DISPLACED_PREFIX,
        ".cassini-supervisor-",
        ".cassini-image-events-",
    )


class TestTheGuardItself:
    NAMESPACE: Mapping[str, object] = {
        "manifest": manifest,
        "SLICE_REPORT_PREFIX": ".cassini-slice-",
        "PULL_PREFIX": ".cassini-pull-",
    }

    def _violations(self, source: str) -> list[str]:
        return violations(sites(source, "x.py", self.NAMESPACE), {})

    def test_a_literal_prefix_is_caught(self):
        src = "def f(p):\n    return p.startswith('.cassini-slice-') and p.endswith('.xml')\n"
        assert len(self._violations(src)) == 1

    def test_a_prefix_in_the_fleet_is_caught_and_resolved_in_its_own_module(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2): a fleet module's
        matcher is named by its path inside the package, and its names resolve
        in that fleet module, not in a top-level one."""
        src = "def f(p):\n    return p.startswith(SLICE_REPORT_PREFIX)\n"
        asked: list[str] = []

        def namespace_of(name: str) -> Mapping[str, object]:
            asked.append(name)
            return {"SLICE_REPORT_PREFIX": ".cassini-slice-"}

        found = _package_sites(plant(tmp_path, {"fleet/sweep.py": src}), namespace_of)

        assert [(s.filename, s.function, s.lineno) for s in found] == [("fleet/sweep.py", "f", 2)]
        assert asked == ["cassini.fleet.sweep"]

    def test_a_module_constant_prefix_is_caught(self):
        src = "def f(p):\n    return p.startswith(SLICE_REPORT_PREFIX)\n"
        assert len(self._violations(src)) == 1

    def test_a_prefix_read_from_another_module_is_caught(self):
        """The spelling the bug had: manifest's own constant, not a literal."""
        src = "def f(p):\n    return p.startswith(manifest.MANIFEST_DISPLACED_PREFIX)\n"
        assert len(self._violations(src)) == 1

    def test_a_prefix_inside_a_tuple_argument_is_caught(self):
        src = "def f(p):\n    return p.startswith(('.notes-', '.cassini-image-events-'))\n"
        assert len(self._violations(src)) == 1

    def test_a_glob_built_from_a_prefix_is_caught(self):
        src = "def f(d):\n    return glob.glob(os.path.join(d, '.cassini-supervisor-*.log'))\n"
        assert len(self._violations(src)) == 1

    def test_a_module_level_matcher_is_caught(self):
        src = "FOUND = [n for n in NAMES if fnmatch.fnmatch(n, 'manifest-displaced-*')]\n"
        assert len(self._violations(src)) == 1

    def test_an_unrelated_prefix_passes(self):
        src = (
            "def f(d, p):\n"
            "    glob.glob(os.path.join(d, '.cassini-pull-*'))\n"
            "    return p.startswith(PULL_PREFIX) or p.endswith('.xml')\n"
        )
        assert self._violations(src) == []

    def test_naming_a_prefix_outside_a_matcher_passes(self):
        """sync.py's one rule spells the prefixes to build its pattern; that is
        not a prefix match."""
        src = (
            "RE = re.compile('|'.join(f'{re.escape(p)}[0-9a-f]{{32}}' for p in ('.cassini-slice-',)))\n"
            "def f(p):\n    return RE.fullmatch(p) is not None\n"
        )
        assert self._violations(src) == []
