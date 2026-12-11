"""cassini-ihks: the READ-side counterpart to
tests/test_guards_identity_free_truncating_writes.py.

cassini-x5ap made every run-scoped WRITE carry a per-run identity in its own
path (`supervisor_log_name(run_id)`) and left a fixed-name symlink behind as a
"latest run" pointer for compatibility. It deliberately did NOT migrate the
readers -- its own comment says so ("Every existing reader of this fixed name
keeps working unchanged"). That decision is what cassini-ihks then cost:
`cassini logs <run_id>` opened the fixed pointer for a run that had no log of
its own and printed a DIFFERENT run's suite results as though they were the
named run's, byte-identical to that other run's own log. A reader nearly
published a green gate for four cherry-picks that had never been tested.

THE DISEASE, in one line: a function that HOLDS a run identity answers from a
FIXED, identity-free path anyway.

The write-side guard cannot see this shape -- it looks for truncating writes,
and it only resolves constants defined in the SAME module, whereas the reported
instance reads `supervisor.SUPERVISOR_LOG_NAME` from main.py. So this is a
second guard, not an extra case in that one.

`run_id`/`expected_run_id` as a PARAMETER OR LOCAL is the identity test, on
purpose: a structural fact about the function, never a text match on its prose.
`remote_manifest_unchecked(dest)` reads a fixed `manifest.MANIFEST_NAME` and is
NOT an instance -- it holds no identity to have ignored, and its whole contract
is being the unchecked half of a pair whose other half
(`remote_manifest_verified(dest, expected_run_id=...)`) does the proving. A
guard that flagged it would be demanding a check the design puts one layer up.

The ALLOWLIST is a ratchet: it may shrink, never grow, and a stale entry FAILS.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# The names that make a function HOLD a run identity. Both are the real
# spellings this package uses for "which run is this about" (manifest.run_id,
# the cassini.run-id label, read_verified(expected_run_id=...)); nothing else
# in cassini/ names that fact.
IDENTITY_NAMES = frozenset({"run_id", "expected_run_id"})

# file -> {lineno: why}. DEFER/ALLOWLIST entries only; a MIGRATE is a code
# change, never an entry here.
#
# EMPTY as of cassini-ksd2, and empty is the only state that means anything
# here. Its one entry was supervisor.run()'s read of `lifecycle.SLICE_REPORT`
# -- a FIXED junit name in a workdir every sequential slice of one worktree
# shares, which this guard's own first scan found as a pre-existing sibling of
# the bug it was written for. Deferred, not excused: run-scoping that name
# reached the slice container's argv and sync.py's sweep protection, so it was
# a separate change with its own tests. It got them (cassini-ksd2), and the
# ratchet below closed the entry the only way an entry may be closed -- by the
# line ceasing to offend, never by widening the scan.
ALLOWLIST: dict[tuple[str, int], str] = {}


def _module_level_upper_constants(tree: ast.Module) -> set[str]:
    """Bare, ALL-CAPS names assigned at module level -- a name that carries no
    per-invocation identity of its own, as opposed to a call like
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


def _package_constants(root: Path = PKG) -> set[str]:
    """Every module-level constant in the package, as BARE names.

    Package-wide, unlike the write-side guard's same-module set, because the
    reported instance is a CROSS-module reference: main.py reads
    `supervisor.SUPERVISOR_LOG_NAME`. Matching the bare tail on a word boundary
    catches both spellings with one rule.
    """
    names: set[str] = set()
    for path in modules(root):
        names |= _module_level_upper_constants(ast.parse(path.read_text()))
    return names


def _bare_constant_reference(expr: ast.expr, constants: set[str]) -> str | None:
    """The constant name, if `expr`'s unparsed source references one of
    `constants` as a whole identifier -- word-boundary anchored, so
    `SUPERVISOR_LOG_NAME_V2` cannot slip past a `SUPERVISOR_LOG_NAME` check via
    bare substring containment (the same regex-slip the write-side guard's own
    meta-tests pin)."""
    source = ast.unparse(expr)
    for name in sorted(constants):
        if re.search(rf"\b{re.escape(name)}\b", source):
            return name
    return None


def _read_source_target(call: ast.Call) -> ast.expr | None:
    """The path expression, if `call` READS a path: `read_remote(path)` in any
    spelling (`sync_mod.read_remote`, `runtime.read_remote`, bare), or
    `open(path)` in a read mode (absent, "r", "rb")."""
    func = call.func
    is_read_remote = (isinstance(func, ast.Attribute) and func.attr == "read_remote") or (
        isinstance(func, ast.Name) and func.id == "read_remote"
    )
    if is_read_remote and call.args:
        return call.args[0]
    if isinstance(func, ast.Name) and func.id == "open" and call.args:
        mode: object = None
        if len(call.args) >= 2 and isinstance(call.args[1], ast.Constant):
            mode = call.args[1].value
        for kw in call.keywords:
            if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
                mode = kw.value.value
        if mode in (None, "r", "rb"):
            return call.args[0]
    return None


def _holds_a_run_identity(func: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    """Whether `func` has a run identity available to it -- as a parameter, or
    as a name it assigns itself.

    STRUCTURAL (arg names and assignment targets), never a text scan of the
    body: two earlier guards in this suite matched their own docstrings, and a
    check that trips on its own explanation gets deleted rather than fixed.
    """
    args = func.args
    for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
        if arg is not None and arg.arg in IDENTITY_NAMES:
            return True
    for node in ast.walk(func):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in IDENTITY_NAMES:
                    return True
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id in IDENTITY_NAMES:
                return True
    return False


def _resolve_one_hop(target: ast.expr, func: ast.FunctionDef | ast.AsyncFunctionDef) -> ast.expr:
    """`target`, or -- when it is a bare local name -- the value of the LAST
    simple assignment to that name inside `func`'s own body. One hop, same
    function only, exactly like the write-side guard: chasing across function
    boundaries needs real interprocedural analysis, which this suite's guard
    convention deliberately avoids."""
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


def _findings_in_source(source: str, constants: set[str] | None = None) -> list[tuple[int, str]]:
    """(lineno, constant name) for every identity-free READ in `source`: a read
    call, inside a function that holds a run identity, whose path expression --
    resolved one local hop -- references a module-level constant."""
    tree = ast.parse(source)
    known = _module_level_upper_constants(tree) if constants is None else constants
    if not known:
        return []
    found: list[tuple[int, str]] = []
    for func in [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        if not _holds_a_run_identity(func):
            continue
        for node in ast.walk(func):
            if not isinstance(node, ast.Call):
                continue
            target = _read_source_target(node)
            if target is None:
                continue
            hit = _bare_constant_reference(_resolve_one_hop(target, func), known)
            if hit is not None:
                found.append((node.lineno, hit))
    return sorted(set(found))


def package_offenders(root: Path = PKG) -> dict[str, list[tuple[int, str]]]:
    constants = _package_constants(root)
    offenders: dict[str, list[tuple[int, str]]] = {}
    for path in modules(root):
        unexplained = [
            (ln, const)
            for ln, const in _findings_in_source(path.read_text(), constants)
            if (rel(path, root), ln) not in ALLOWLIST
        ]
        if unexplained:
            offenders[rel(path, root)] = unexplained
    return offenders


def test_no_run_scoped_read_is_answered_from_an_identity_free_path():
    """THE GUARD. A finding names the exact file:line and constant -- the fix
    is to key the read by the identity the function already holds
    (`supervisor.supervisor_log_name(run_id)`, `manifest.log_path`), and to
    REFUSE when that run has no artifact of its own, rather than falling back
    to a shared name that resolves to somebody else's run."""
    offenders = package_offenders()
    assert offenders == {}, (
        f"{offenders} read a FIXED, identity-free path to answer a request that already carries a run "
        "identity -- so a run with no artifact of its own is silently answered from whichever run's "
        "artifact that shared name currently resolves to (cassini-ihks's own disease). Key the read by "
        "the run id and refuse when there is nothing of that run's own to serve, or add an ALLOWLIST "
        "entry here explaining why this one is safe or deliberately deferred."
    )


def test_the_allowlist_only_shrinks():
    """A stale entry documents debt already repaid -- the same ratchet the
    write-side guard's own ALLOWLIST enforces."""
    constants = _package_constants()
    for filename, lineno in ALLOWLIST:
        offending = {ln for ln, _c in _findings_in_source((PKG / filename).read_text(), constants)}
        assert lineno in offending, f"{filename}:{lineno} is allowlisted but no longer offends -- remove the entry."


class TestTheGuardWouldCatchANewIdentityFreeRead:
    """Meta-tests -- positive, negative, and (since this guard uses `re` for its
    word-boundary constant match) the regex-slip case this suite's guard-
    authoring convention requires."""

    def test_positive_a_read_remote_of_a_bare_constant_is_caught(self):
        source = "LOG_NAME = \".probe.log\"\ndef logs(dest, run_id):\n    return read_remote(f'{dest}/{LOG_NAME}')\n"
        assert _findings_in_source(source) == [(3, "LOG_NAME")]

    def test_positive_a_one_hop_open_of_a_bare_constant_is_caught(self):
        """The shape the reported instance actually had: the constant sits one
        assignment away from the call, not inside it."""
        source = (
            'LOG_NAME = ".probe.log"\n'
            "def run(workdir, run_id):\n"
            "    path = workdir + LOG_NAME\n"
            "    with open(path) as fh:\n"
            "        return fh.read()\n"
        )
        assert _findings_in_source(source) == [(4, "LOG_NAME")]

    def test_positive_a_fleet_read_of_a_fleet_constant_is_caught(self, tmp_path):
        """Both scans read subpackages (cassini-2i57.2): a constant defined in
        one fleet module, read in another, is found and named by the reading
        module's path inside the package."""
        root = plant(
            tmp_path,
            {
                "fleet/config.py": 'RESULTS_NAME = "results.json"\n',
                "fleet/archive.py": (
                    "def fetch(dest, run_id):\n    return read_remote(f'{dest}/{config.RESULTS_NAME}')\n"
                ),
            },
        )

        assert package_offenders(root) == {"fleet/archive.py": [(2, "RESULTS_NAME")]}

    def test_negative_a_run_scoped_read_is_not_caught(self):
        """The FIXED shape: the source is built from a call keyed by the
        identity the function holds, not from a bare constant."""
        source = (
            'LOG_NAME = ".probe.log"\n'
            "def _log_name(run_id):\n"
            '    return f".probe-{run_id}.log"\n'
            "def logs(dest, run_id):\n"
            "    return read_remote(f'{dest}/{_log_name(run_id)}')\n"
        )
        assert _findings_in_source(source) == []

    def test_negative_a_function_holding_no_identity_is_not_caught(self):
        """`remote_manifest_unchecked(dest)`'s own shape. It has no identity to
        have ignored, and demanding one here would be asking for a check the
        design deliberately puts in its verified counterpart instead."""
        source = 'NAME = "manifest.json"\ndef unchecked(dest):\n    return read_remote(f"{dest}/{NAME}")\n'
        assert _findings_in_source(source) == []

    def test_negative_a_write_is_not_caught_by_the_read_guard(self):
        """Scope: truncating writes are the OTHER guard's job
        (test_guards_identity_free_truncating_writes.py). Two guards, two
        shapes, neither silently covering for the other."""
        source = (
            'LOG_NAME = ".probe.log"\n'
            "def run(workdir, run_id):\n"
            "    path = workdir + LOG_NAME\n"
            '    with open(path, "w") as fh:\n'
            '        fh.write("x")\n'
        )
        assert _findings_in_source(source) == []

    def test_regex_slip_a_longer_constant_does_not_satisfy_a_shorter_one(self):
        """The would-be-missed case. A bare-substring check would let a read of
        `LOG_NAME_V2` be reported as a hit on `LOG_NAME` (and vice versa,
        masking the real name); word-boundary anchoring reports the constant
        actually referenced."""
        source = (
            'LOG_NAME = ".probe.log"\n'
            'LOG_NAME_V2 = ".probe2.log"\n'
            "def logs(dest, run_id):\n"
            "    return read_remote(f'{dest}/{LOG_NAME_V2}')\n"
        )
        assert _findings_in_source(source) == [(4, "LOG_NAME_V2")]
