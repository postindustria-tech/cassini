"""One module reads what a fleet journal line says (cassini-2i57.36).

tests/test_guards_fleet_one_journal_writer.py pins the writer: only
fleet/journal.py opens the file and appends to it. This pins the reader.
Since a rotation (fleet/journal.py, cassini-2i57.36) the next file starts
with `carried` lines, each standing for what the old file held of one open
resource. fleet/transitions.py reads them back (histories(), operations())
and makes them (carried()), so a look of the next file reads what it would
have of the old one. A second module that reads a line's `event` on its own
would read a carried line as a step it does not know, or miss the history
the rotation moved into the archive. The page's `cassini fleet trace`
(cassini-2i57.28) reads lines too: through transitions, or by extending it.

Two rules, over every module under fleet/ (tests/package_scan.py), where
every reader of the journal lives; an `event` key elsewhere (a docker event)
is another system's:

- no fleet module but fleet/transitions.py reads a line's `event`:
  `.get("event")` or a `["event"]` subscript that is read, not built;
- no fleet module but fleet/transitions.py names the event `carried` as a
  value.

AST, not text: a docstring or a comment may say "carried" freely, a message
may hold the word, and a JSON document may be built with an `event` key.
"""

from __future__ import annotations

import ast

from tests.package_scan import PKG, modules, plant, rel

_READER = "fleet/transitions.py"
_EVENT = "event"
_CARRIED = "carried"


def _docstring_ids(tree: ast.AST) -> set[int]:
    ids = set()
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if (
            isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and body
            and isinstance(body[0], ast.Expr)
            and isinstance(body[0].value, ast.Constant)
        ):
            ids.add(id(body[0].value))
    return ids


def _is(node: ast.AST | None, value: str) -> bool:
    return isinstance(node, ast.Constant) and node.value == value


def _offences(source: str) -> list[tuple[int, str]]:
    """(line, what) for each read of a line's `event` and each `carried`
    named as a value."""
    tree = ast.parse(source)
    prose = _docstring_ids(tree)
    found = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "get"
            and node.args
            and _is(node.args[0], _EVENT)
        ):
            found.append((node.lineno, f"reads {ast.unparse(node)}"))
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load) and _is(node.slice, _EVENT):
            found.append((node.lineno, f"reads {ast.unparse(node)}"))
        elif _is(node, _CARRIED) and id(node) not in prose:
            found.append((node.lineno, f"names {_CARRIED!r}"))
    return sorted(found)


def _offenders(root=PKG) -> list[str]:
    return [
        f"{module}:{line} {what}"
        for path in modules(root)
        if (module := rel(path, root)).startswith("fleet/") and module != _READER
        for line, what in _offences(path.read_text())
    ]


def test_only_transitions_reads_what_a_journal_line_says():
    offenders = _offenders()
    assert not offenders, (
        "read the fleet journal's lines through fleet/transitions.py (histories(), operations(), compare()), "
        "which knows the carried lines a rotation starts a file with:\n  " + "\n  ".join(offenders)
    )


def test_the_reader_still_reads():
    """The exemption names a module that still reads lines and carries
    them: a moved reader would leave this guard exempting nothing."""
    assert _offences((PKG / _READER).read_text()), "fleet/transitions.py no longer reads a line's event"


# --- meta-tests -------------------------------------------------------------


def test_meta_a_second_reader_in_any_spelling_is_caught(tmp_path):
    """Positive: `.get("event")`, a read subscript, and `carried` compared,
    collected, or keyed, in a fleet subpackage module."""
    root = plant(
        tmp_path / "cassini",
        {
            "fleet/trace.py": (
                'if line.get("event") == "carried":\n'
                '    kind = line["event"]\n'
                'SKIP = {"carried"}\n'
                'by = {"carried": 1}\n'
            ),
        },
    )
    assert [o.split(" ", 1)[0] for o in _offenders(root)] == [
        "fleet/trace.py:1",
        "fleet/trace.py:1",
        "fleet/trace.py:2",
        "fleet/trace.py:3",
        "fleet/trace.py:4",
    ]


def test_meta_a_document_built_prose_messages_and_other_systems_pass(tmp_path):
    """Negative: a JSON row built with an `event` key, a subscript store,
    the word in a docstring and inside a message, and a docker event read
    outside the fleet."""
    root = plant(
        tmp_path / "cassini",
        {
            "fleet/wire.py": (
                '"""Each carried line is read by transitions."""\n'
                'row = {"event": step.event}\n'
                'row["event"] = "transition"\n'
                'why = "the carried lines are read by transitions"\n'
            ),
            "supervisor.py": 'if message.get("event") == "die":\n    pass\n',
        },
    )
    assert _offenders(root) == []
