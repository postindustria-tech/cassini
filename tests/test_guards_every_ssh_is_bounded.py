"""STRUCTURAL GUARD for cassini-074f's disease: an ssh that cassini starts with
no connect bound, so a box that does not answer hangs the command that asked
it instead of being reported.

run_remote() built `["ssh", host, cmd]` with no ConnectTimeout, and a dark box
hung every command that touches the daemon. The fix splices
`runtime._SSH_BOUNDS` (ConnectTimeout and BatchMode) into that argv, the one
ssh argv the package builds. This guard keeps a second one from arriving
without them: every list or tuple literal in the package whose first element
is "ssh" must splice `_SSH_BOUNDS`, and every rsync hop spelled `"-e", "ssh"`
without a ConnectTimeout must be allowlisted here with a reason.

cassini-074f allowlisted sync.py's two rsync hops, and cassini-u1yd then gave
them the same bounds: both pass `-e`, `sync._RSYNC_SSH`, a string built from
`runtime._SSH_BOUNDS`. The allowlist has been empty since.

The disease is one literal shape (SYNTACTIC, per cassini-074f's codebase-scan
notes), so an AST match is the tool. The behaviour is proven by
tests/test_a_host_that_never_answers_is_named_within_a_bound.py and, for
rsync's hops,
tests/test_an_rsync_copy_from_a_host_that_never_answers_ends_within_a_bound.py;
this guard only stops a new instance from landing unseen.

The allowlist names a module and the function that holds the hop, so it does
not drift with line numbers, and it may only shrink.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

BOUNDS = "_SSH_BOUNDS"

# (module, enclosing function) -> why its unbounded hop is left as it is.
# A stale entry is caught by test_the_allowlist_only_shrinks below. Empty since
# cassini-u1yd bounded sync.py's two rsync hops.
ALLOWLIST: dict[tuple[str, str], str] = {}


def _is_bounds(node: ast.expr) -> bool:
    """`*_SSH_BOUNDS` or `*runtime._SSH_BOUNDS`."""
    if not isinstance(node, ast.Starred):
        return False
    value = node.value
    return (isinstance(value, ast.Name) and value.id == BOUNDS) or (
        isinstance(value, ast.Attribute) and value.attr == BOUNDS
    )


def _is_ssh_word(node: ast.expr) -> bool:
    """A string constant whose first word is `ssh`."""
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.split()[:1] == ["ssh"]


def _mentions_bounds(node: ast.AST) -> bool:
    """`_SSH_BOUNDS` or `runtime._SSH_BOUNDS` anywhere inside `node`."""
    return any(
        (isinstance(n, ast.Name) and n.id == BOUNDS) or (isinstance(n, ast.Attribute) and n.attr == BOUNDS)
        for n in ast.walk(node)
    )


def _unbounded_hop(value: ast.expr) -> bool:
    """An rsync `-e` value that starts an ssh without a ConnectTimeout: a
    string, or an f-string that neither interpolates the shared bounds nor
    spells one out."""
    if isinstance(value, ast.Constant):
        return _is_ssh_word(value) and "ConnectTimeout=" not in value.value
    if isinstance(value, ast.JoinedStr) and value.values and _is_ssh_word(value.values[0]):
        spelled = "".join(v.value for v in value.values if isinstance(v, ast.Constant))
        return not _mentions_bounds(value) and "ConnectTimeout=" not in spelled
    return False


def _unbounded(node: ast.List | ast.Tuple, names: dict[str, ast.expr]) -> bool:
    """`names` holds the module's top-level assignments, so a hop passed by
    name, as sync.py passes `_RSYNC_SSH` (cassini-u1yd), is judged by the
    value it names."""
    elts = node.elts
    if elts and _is_ssh_word(elts[0]):
        return not any(_is_bounds(e) for e in elts[1:])
    hops = [b for a, b in zip(elts, elts[1:], strict=False) if isinstance(a, ast.Constant) and a.value == "-e"]
    return any(_unbounded_hop(names.get(b.id, b) if isinstance(b, ast.Name) else b) for b in hops)


def _top_level_names(tree: ast.Module) -> dict[str, ast.expr]:
    return {
        stmt.targets[0].id: stmt.value
        for stmt in tree.body
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name)
    }


def unbounded_ssh(path: Path) -> list[tuple[str, int]]:
    """(enclosing function, line) of every unbounded ssh argv or rsync hop in
    `path`. A literal at module level is reported as `<module>`."""
    tree = ast.parse(path.read_text())
    names = _top_level_names(tree)
    found: list[tuple[str, int]] = []

    def visit(node: ast.AST, function: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else function
            if isinstance(child, (ast.List, ast.Tuple)) and _unbounded(child, names):
                found.append((inner, child.lineno))
            visit(child, inner)

    visit(tree, "<module>")
    return found


def _offenders(root: Path = PKG) -> dict[tuple[str, str], list[int]]:
    out: dict[tuple[str, str], list[int]] = {}
    for path in modules(root):
        for function, line in unbounded_ssh(path):
            out.setdefault((rel(path, root), function), []).append(line)
    return out


def test_every_ssh_the_package_starts_is_bounded_or_allowlisted():
    unexplained = {key: lines for key, lines in _offenders().items() if key not in ALLOWLIST}
    assert unexplained == {}, (
        f"{unexplained}: an ssh argv without `*{BOUNDS}`, or an rsync `-e ssh` hop without a "
        "ConnectTimeout, and no ALLOWLIST entry. A box that does not answer would hang the command "
        "that asked it (cassini-074f). Build the ssh through runtime.run_remote(), splice "
        f"runtime.{BOUNDS} into the argv, or add an ALLOWLIST entry here saying why it may wait."
    )


def test_the_allowlist_only_shrinks():
    found = _offenders()
    for key in ALLOWLIST:
        assert key in found, f"{key} is allowlisted but holds no unbounded hop any more: remove the entry."


class TestTheGuardWouldCatchANewUnboundedSsh:
    """Meta-tests, positive and negative, and the would-be-missed shapes."""

    def test_positive_a_bare_ssh_argv_is_caught(self, tmp_path):
        probe = plant(tmp_path, {"m.py": "def go(h, c):\n    return ['ssh', h, c]\n"}) / "m.py"
        assert unbounded_ssh(probe) == [("go", 2)]

    def test_negative_an_argv_splicing_the_bounds_passes(self, tmp_path):
        source = "def go(h, c):\n    return ['ssh', *_SSH_BOUNDS, h, c] + ['ssh', *runtime._SSH_BOUNDS, h, c]\n"
        probe = plant(tmp_path, {"m.py": source}) / "m.py"
        assert unbounded_ssh(probe) == []

    def test_negative_a_local_argv_and_prose_pass(self, tmp_path):
        source = 'def go(c):\n    """Not ["ssh", host, cmd]."""\n    return ["bash", "-c", "ssh is a word"]\n'
        probe = plant(tmp_path, {"m.py": source}) / "m.py"
        assert unbounded_ssh(probe) == []

    def test_would_be_missed_a_tuple_and_a_spelled_out_timeout_are_caught(self, tmp_path):
        """A tuple is an argv too, and a ConnectTimeout written out by hand
        without the shared bounds drops BatchMode and the one value."""
        source = "def go(h, c):\n    a = ('ssh', h, c)\n    return ['ssh', '-o', 'ConnectTimeout=5', h, c]\n"
        probe = plant(tmp_path, {"m.py": source}) / "m.py"
        assert unbounded_ssh(probe) == [("go", 2), ("go", 3)]

    def test_would_be_missed_an_rsync_hop_with_options_is_caught_unless_bounded(self, tmp_path):
        source = (
            "def go(s, d):\n"
            "    a = ['rsync', '-a', '-e', 'ssh -p 2222', s, d]\n"
            "    return ['rsync', '-a', '-e', 'ssh -o ConnectTimeout=10 -o BatchMode=yes', s, d]\n"
        )
        probe = plant(tmp_path, {"m.py": source}) / "m.py"
        assert unbounded_ssh(probe) == [("go", 2)]

    def test_would_be_missed_a_hop_passed_by_name_is_judged_by_its_value(self, tmp_path):
        """sync.py passes its hop by name (cassini-u1yd). A name holding a
        bare ssh, or an f-string without the shared bounds, is caught where
        it is passed; one built from them passes."""
        source = (
            "BARE = 'ssh'\n"
            "PORTED = f'ssh -p {PORT}'\n"
            "BOUNDED = f'ssh {shlex.join(runtime._SSH_BOUNDS)}'\n"
            "def go(s, d):\n"
            "    a = ['rsync', '-e', BARE, s, d]\n"
            "    b = ['rsync', '-e', PORTED, s, d]\n"
            "    return ['rsync', '-e', BOUNDED, s, d]\n"
        )
        probe = plant(tmp_path, {"m.py": source}) / "m.py"
        assert unbounded_ssh(probe) == [("go", 5), ("go", 6)]

    def test_negative_a_name_that_is_no_module_constant_is_not_judged(self, tmp_path):
        """A parameter or a local carries no value the scan can read."""
        source = "def go(hop, s, d):\n    return ['rsync', '-e', hop, s, d]\n"
        probe = plant(tmp_path, {"m.py": source}) / "m.py"
        assert unbounded_ssh(probe) == []

    def test_the_real_hop_is_read_through_its_name(self):
        """Not vacuous: sync.py's two hops are judged by `_RSYNC_SSH`'s value,
        which is built from the shared bounds."""
        from cassini import sync

        names = _top_level_names(ast.parse((PKG / "sync.py").read_text()))
        assert _mentions_bounds(names["_RSYNC_SSH"])
        assert sync._RSYNC_SSH.split()[:1] == ["ssh"] and "ConnectTimeout=" in sync._RSYNC_SSH

    def test_positive_a_subpackage_is_read(self, tmp_path):
        root = plant(tmp_path / "pkg", {"fleet/x.py": "HOP = ['-e', 'ssh']\n"})
        assert _offenders(root) == {("fleet/x.py", "<module>"): [1]}
