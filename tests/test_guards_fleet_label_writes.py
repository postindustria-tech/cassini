"""Every fleet label write goes through reconcile._write_stamps() (cassini-9rx5.37).

A provider's set_labels replaces a server's whole label map. A write built
from an earlier listing, `{**server.labels, **stamps}`, puts back whatever
was written since: reconcile's seen-at write after a failed archive copy
reverted the busy-at `cassini run` had stamped during the copy, and the
next tick deleted the server under the run placed on it. _write_stamps()
lists the server's pool at write time, starts from the labels it carries
then, keeps the later of each clock (policy.later_stamp), and leaves alone a
server no longer listed as the fleet's. This guard keeps it the only caller.

The behavior is pinned by tests/test_fleet_deletion_safety.py ("no label
write moves a clock back"), through `cassini fleet reconcile` and `cassini
run`. The adapters' own `def set_labels` are definitions, not calls.
"""

from __future__ import annotations

import ast

from tests.package_scan import PKG, modules, rel

# (module, enclosing function): the one writer.
_WRITER = ("fleet/reconcile.py", "_write_stamps")


def _offences(source: str, rel: str) -> list[tuple[str, int, str]]:
    """(enclosing function, line, what) for each set_labels call, and each
    set_labels handed on as a value, outside the one writer."""
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent

    def enclosing(node: ast.AST) -> str:
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node.name
        return "<module>"

    found = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Attribute) and node.attr == "set_labels"):
            continue
        function = enclosing(node)
        if (rel, function) == _WRITER:
            continue
        parent = parents.get(node)
        called = isinstance(parent, ast.Call) and parent.func is node
        found.append((function, node.lineno, f"{ast.unparse(node)}{'()' if called else ' handed on as a value'}"))
    return sorted(found, key=lambda offence: offence[1])


def test_every_label_write_goes_through_the_one_writer():
    offenders = []
    for path in modules():
        module = rel(path)
        for function, line, what in _offences(path.read_text(), module):
            offenders.append(f"{module}:{line} in {function}: {what}")
    assert not offenders, (
        "write a fleet server's labels through reconcile._write_stamps(), which starts from the labels "
        "listed at write time and never moves busy-at or seen-at back:\n  " + "\n  ".join(offenders)
    )


def test_the_writer_still_writes():
    """The exemption names a function that still calls set_labels: a renamed
    or removed writer would leave this guard exempting nothing."""
    module, function = _WRITER
    tree = ast.parse((PKG / module).read_text())
    [writer] = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == function]
    assert any(isinstance(n, ast.Attribute) and n.attr == "set_labels" for n in ast.walk(writer))


def test_the_guard_catches_a_write_from_an_old_listing():
    """Positive: the shapes the three writers had before cassini-9rx5.37,
    one in a module of its own, and the method handed on as a value."""
    caught = (
        "def _labelled():\n    provider().set_labels(server.id, {**server.labels, **stamps})\n"
        "def stamp_placement():\n    built(pool).set_labels(server.id, {**server.labels, **stamps})\n"
        "def later():\n    run(provider.set_labels)\n"
    )
    assert [(f, what) for f, _, what in _offences(caught, "fleet/reconcile.py")] == [
        ("_labelled", "provider().set_labels()"),
        ("stamp_placement", "built(pool).set_labels()"),
        ("later", "provider.set_labels handed on as a value"),
    ]
    elsewhere = "def _write_stamps():\n    provider.set_labels(sid, labels)\n"
    assert [f for f, _, _ in _offences(elsewhere, "fleet/service.py")] == ["_write_stamps"]


def test_the_guard_passes_the_writer_and_the_adapters_definitions():
    """Negative: the writer's own call, an adapter's `def set_labels`, and
    the name in prose."""
    passed = (
        "def _write_stamps(provider, server, pool, stamps):\n    provider.set_labels(server.id, labels)\n"
        "class FakeProvider:\n    def set_labels(self, server_id, labels):\n        return 1\n"
        '"""set_labels replaces every label."""\n'
    )
    assert _offences(passed, "fleet/reconcile.py") == []
