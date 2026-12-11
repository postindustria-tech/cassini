"""Every fleet clock is read at the reader's own time, through policy.readable_stamp() (cassini-9rx5.40).

policy.parse_stamp() reads any 1-10 digit busy-at or seen-at as a time,
9999999999 included. A clock more than ten minutes ahead of the reader's,
from a host whose clock runs fast or a value written by hand, read that way
is the latest clock forever: every label write keeps the later one, so it
was never lowered, and it kept an idle server past its timeout and an
unreadable one past its unreachable timeout. readable_stamp(raw, now) reads
such a value as unreadable, so decide() restarts it and the next write
replaces it. This guard keeps parse_stamp() out of every other reader.

The behavior is pinned by tests/test_fleet_deletion_safety.py ("a clock more
than ten minutes ahead of the reader's") through `cassini fleet reconcile`
and `cassini run`; the server's own idle guard, which is not Python in this
package, by tests/test_fleet_idle_guard.py on a fake clock.
"""

from __future__ import annotations

import ast

from tests.package_scan import PKG, modules, rel

# (module, enclosing function): where parse_stamp() may be used, and the
# one argument it may be called with there (None: any).
_ALLOWED: dict[tuple[str, str], str | None] = {
    # The reader itself: parse, then refuse a time more than ten minutes on.
    ("fleet/policy.py", "readable_stamp"): None,
    # Only `new`, the writer's own stamp_label(now): the listed clock it
    # compares against is read through readable_stamp().
    ("fleet/policy.py", "later_stamp"): "new",
    # Says why readable_stamp() read nothing: garbage, or a time to come.
    ("fleet/policy.py", "_unreadable"): None,
    # `cassini fleet status --json` shows each label's raw time as a record;
    # the reconcile verdict beside it is decide()'s, read at the snapshot.
    ("fleet/wire.py", "machine"): None,
    # A builder's cassini.deadline (cassini-9rx5.39), not busy-at or seen-at:
    # a deadline is meant to lie ahead, so the ten-minute rule does not apply.
    # Only the label handed in (cassini-2i57.4 moved the judge here).
    ("fleet/policy.py", "stale_builder"): "deadline_label",
}


def _offences(source: str, rel: str) -> list[tuple[str, int, str]]:
    """(enclosing function, line, what) for each use of parse_stamp, called
    or handed on as a value, outside the allowed readers."""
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
        named = (isinstance(node, ast.Name) and node.id == "parse_stamp") or (
            isinstance(node, ast.Attribute) and node.attr == "parse_stamp"
        )
        if not named:
            continue
        function = enclosing(node)
        parent = parents.get(node)
        called = isinstance(parent, ast.Call) and parent.func is node
        if (rel, function) in _ALLOWED:
            only = _ALLOWED[(rel, function)]
            args = parent.args if isinstance(parent, ast.Call) and called else []
            if only is None or [ast.unparse(arg) for arg in args] == [only]:
                continue
        found.append((function, node.lineno, f"{ast.unparse(node)}{'()' if called else ' handed on as a value'}"))
    return sorted(found, key=lambda offence: offence[1])


def test_every_clock_is_read_at_the_readers_time():
    offenders = []
    for path in modules():
        module = rel(path)
        for function, line, what in _offences(path.read_text(), module):
            offenders.append(f"{module}:{line} in {function}: {what}")
    assert not offenders, (
        "read a cassini.busy-at or cassini.seen-at through policy.readable_stamp(raw, now), which reads a "
        "value more than ten minutes ahead of `now` as unreadable:\n  " + "\n  ".join(offenders)
    )


def test_every_exemption_still_reads_a_stamp():
    """Each allowed function still uses parse_stamp: a renamed or removed
    one would leave this guard exempting nothing."""
    for module, function in _ALLOWED:
        tree = ast.parse((PKG / module).read_text())
        [fn] = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == function]
        assert any(
            (isinstance(n, ast.Name) and n.id == "parse_stamp")
            or (isinstance(n, ast.Attribute) and n.attr == "parse_stamp")
            for n in ast.walk(fn)
        ), (rel, function)


def test_the_guard_catches_a_clock_read_with_no_reference_to_now():
    """Positive: the shapes the readers had before cassini-9rx5.40, the
    name taken through the module, and the function handed on as a value."""
    caught = (
        "def busy_since(facts):\n    stamp = parse_stamp(facts.busy_at_label)\n"
        "def _decide_unreadable(facts):\n    stamp = parse_stamp(facts.seen_at_label)\n"
        "def snapshot_cover(seen_at_label):\n    seen = policy.parse_stamp(seen_at_label)\n"
        "def later():\n    return map(parse_stamp, labels)\n"
        "def later_stamp(listed, new):\n    was = parse_stamp(listed)\n    given = parse_stamp(new)\n"
    )
    assert [(f, what) for f, _, what in _offences(caught, "fleet/policy.py")] == [
        ("busy_since", "parse_stamp()"),
        ("_decide_unreadable", "parse_stamp()"),
        ("snapshot_cover", "policy.parse_stamp()"),
        ("later", "parse_stamp handed on as a value"),
        ("later_stamp", "parse_stamp()"),
    ]
    elsewhere = "def readable_stamp(raw, now):\n    return parse_stamp(raw)\n"
    assert [f for f, _, _ in _offences(elsewhere, "fleet/reconcile.py")] == ["readable_stamp"]


def test_the_guard_passes_the_reader_its_definition_and_prose():
    """Negative: the reader's own call, the definition itself, and the name
    in prose."""
    passed = (
        "def parse_stamp(raw):\n    return None\n"
        "def readable_stamp(raw, now):\n    stamp = parse_stamp(raw)\n"
        '"""parse_stamp reads any ten digits."""\n'
    )
    assert _offences(passed, "fleet/policy.py") == []
