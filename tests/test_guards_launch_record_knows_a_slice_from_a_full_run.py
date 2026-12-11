"""The launch record keeps a slice apart from a full run (cassini-9rx5.14).

A slice and a full run of one worktree share a wid, and both launch through
`lifecycle.launch()`. When the record had one meaning, a slice on another
machine overwrote the full run's host, and `status`, `follow`, `logs` and
`kill` then read a machine that never saw the full run. `cassini/launchstamp.py`
now keeps two records: `last_host()` (the last launch of either kind) and
each full run's `LaunchRecord` by run id, `complete()` / `full_runs()`
(cassini-9rx5.35, cassini-2i57.6).

Two ways to bring the bug back, both checked here by AST over cassini/:

  * a `launchstamp.record()` call that does not say `full_run=`: the flag
    defaults to False, so a full-run launcher that leaves it out silently
    stops routing, and one that passes True for every kind is the bug again;
  * a read of `launchstamp.last_host()` outside the HOST CHANGED warning,
    which is the one reader that wants either kind (cassini-dche's incident
    was a slice). Anything asking where a full run went reads
    `complete()` or `full_runs()`.

tests/test_fleet_routing.py proves the behavior through the CLI; this keeps
the next caller from reaching past it.
"""

from __future__ import annotations

import ast
import textwrap

from tests.package_scan import modules, rel

# (file relative to cassini/, enclosing function) -> why it wants the last
# launch of EITHER kind rather than the last full run.
LAST_HOST_READERS = {
    ("main.py", "_warn_if_this_is_not_the_host_it_launched_on"): (
        "HOST CHANGED names any launch this reading cannot see, a slice included: "
        "cassini-dche's own incident was a slice."
    ),
}


def _launchstamp_attr(node: ast.AST, name: str) -> bool:
    """`launchstamp.<name>` or `<anything>.launchstamp.<name>`."""
    if not (isinstance(node, ast.Attribute) and node.attr == name):
        return False
    owner = node.value
    return (isinstance(owner, ast.Name) and owner.id == "launchstamp") or (
        isinstance(owner, ast.Attribute) and owner.attr == "launchstamp"
    )


def _functions(tree: ast.AST):
    """(function name, node) for every node, innermost enclosing function first."""
    out: list[tuple[str, ast.AST]] = []

    def visit(node: ast.AST, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            here = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else fn
            out.append((here, child))
            visit(child, here)

    visit(tree, "<module>")
    return out


def _findings(source: str) -> tuple[set[int], set[tuple[str, int]]]:
    """(record() calls with no full_run=, (function, line) of every last_host read)."""
    unflagged: set[int] = set()
    reads: set[tuple[str, int]] = set()
    for fn, node in _functions(ast.parse(source)):
        if isinstance(node, ast.Call) and _launchstamp_attr(node.func, "record"):
            if not any(kw.arg == "full_run" for kw in node.keywords):
                unflagged.add(node.lineno)
        if _launchstamp_attr(node, "last_host"):
            reads.add((fn, node.lineno))
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith("launchstamp"):
            # `from cassini.launchstamp import record` would hide both checks.
            if any(alias.name in {"record", "last_host"} for alias in node.names):
                unflagged.add(node.lineno)
    return unflagged, reads


def _scan():
    unflagged: list[str] = []
    readers: dict[tuple[str, str], int] = {}
    for path in modules():
        module = rel(path)
        if module == "launchstamp.py":
            continue
        bad, reads = _findings(path.read_text())
        unflagged += [f"{module}:{line}" for line in sorted(bad)]
        for fn, line in reads:
            readers[(module, fn)] = line
    return unflagged, readers


def test_every_launch_record_write_says_whether_it_is_a_full_run():
    unflagged, _ = _scan()
    assert not unflagged, (
        f"launchstamp.record() without full_run= at {unflagged}: say whether this launch is a full "
        "run (`full_run=kind is lbl.Kind.RUN`), or a slice will once again move where status reads."
    )


def test_only_the_host_changed_warning_reads_the_either_kind_record():
    _, readers = _scan()
    offenders = {f"{rel}:{line} in {fn}()" for (rel, fn), line in readers.items() if (rel, fn) not in LAST_HOST_READERS}
    assert not offenders, (
        f"launchstamp.last_host() read at {sorted(offenders)}: that record includes slices. To ask "
        "where the full run went, read launchstamp.complete()/full_runs() (fleet.service.launch_host()); "
        "otherwise add a LAST_HOST_READERS entry saying why a slice's host is the right answer."
    )


def test_the_allowlist_only_shrinks():
    _, readers = _scan()
    stale = set(LAST_HOST_READERS) - set(readers)
    assert not stale, f"LAST_HOST_READERS entries {sorted(stale)} no longer read last_host(); remove them."


def test_the_detector_flags_an_unflagged_write_and_a_stray_read():
    source = textwrap.dedent(
        """
        def launch(wid):
            launchstamp.record(wid, host())

        def route(wid):
            return launchstamp.last_host(wid)
        """
    )
    unflagged, reads = _findings(source)
    assert unflagged == {3}
    assert {fn for fn, _ in reads} == {"route"}


def test_the_detector_sees_through_a_longer_chain_and_a_from_import():
    """Would-be-missed forms: `lifecycle.launchstamp.record(...)`, as a test
    stub reaches it, and a bare name imported from the module."""
    source = textwrap.dedent(
        """
        from cassini.launchstamp import record

        def launch(wid):
            lifecycle.launchstamp.record(wid, host())

        def route(wid):
            return cassini.launchstamp.last_host(wid)
        """
    )
    unflagged, reads = _findings(source)
    assert unflagged == {2, 5}
    assert {fn for fn, _ in reads} == {"route"}


def test_the_detector_passes_a_flagged_write_and_a_full_run_read():
    source = textwrap.dedent(
        """
        def launch(wid, kind):
            launchstamp.record(wid, host(), run_id=run_id, full_run=kind is lbl.Kind.RUN)

        def route(wid):
            return launchstamp.full_runs(wid)
        """
    )
    assert _findings(source) == (set(), set())
