"""One module appends to the fleet's journal (cassini-2i57.23).

docs/architecture/fleet-state.md, "Layers": "One module appends to the
journal." The journal is the controller's only record of a server the
provider no longer lists, so a second writer, one that opened the file for
appending by its own path or spelled its name to find it, could interleave
half lines with the adapter's locked whole ones, or write lines the page's
fields do not hold. fleet/journal.py is that module: ports.Journal over the
file. Everything else hands it lines through the port that
fleet/context.py builds.

Two rules, over every module of the package (tests/package_scan.py):

- the journal's file name, `fleet-journal.jsonl`, and the variable that
  moves it, `CASSINI_FLEET_JOURNAL`, are spelled only in fleet/journal.py
  and the fixed read-only fleet/journal_history.py adapter;
- no module but fleet/journal.py opens a file for appending: `open(...,
  "a")` in any spelling of the mode, `.open("a")`, or `os.open` with
  `O_APPEND`.

The behaviour is pinned through the CLI by tests/test_fleet_transitions.py.
AST, not text: a comment or a docstring may name the file freely.
"""

from __future__ import annotations

import ast

from cassini.fleet import journal
from tests.package_scan import PKG, modules, plant, rel

_WRITER = "fleet/journal.py"
_READER = "fleet/journal_history.py"
_NAMES = frozenset({journal.FILE_NAME, journal.JOURNAL_ENV})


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


def _appends(node: ast.Call) -> bool:
    """Whether a call opens a file for appending."""
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
    if name == "open":
        modes = [a for a in node.args[1:2]] + [k.value for k in node.keywords if k.arg == "mode"]
        if isinstance(func, ast.Attribute) and not node.args[1:2]:
            # Path.open("a"): the mode is the first argument.
            modes += node.args[:1]
        if any(isinstance(m, ast.Constant) and isinstance(m.value, str) and "a" in m.value for m in modes):
            return True
        return any(isinstance(n, ast.Attribute) and n.attr == "O_APPEND" for a in node.args for n in ast.walk(a))
    return False


def _offences(source: str, *, appends: bool = True, names: bool = True) -> list[tuple[int, str]]:
    """(line, what) for each spelling of the journal's name, and with
    `appends` each open for appending."""
    tree = ast.parse(source)
    prose = _docstring_ids(tree)
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in prose:
            if names and any(name in node.value for name in _NAMES):
                found.append((node.lineno, f"names {node.value!r}"))
        elif appends and isinstance(node, ast.Call) and _appends(node):
            found.append((node.lineno, f"appends: {ast.unparse(node)}"))
    return sorted(found)


def _offenders(root=PKG) -> list[str]:
    """Every offence outside the writer: the journal's name anywhere in the
    package, and an append anywhere under fleet/, where every file the
    fleet writes lives."""
    return [
        f"{module}:{line} {what}"
        for path in modules(root)
        if (module := rel(path, root)) != _WRITER
        for line, what in _offences(path.read_text(), appends=module.startswith("fleet/"), names=module != _READER)
    ]


def test_only_the_journal_adapter_appends_to_the_journal():
    offenders = _offenders()
    assert not offenders, (
        "append to the fleet's journal through ports.Journal, the one fleet/journal.py implements (FleetContext."
        "journal), never by opening the file or a file for appending yourself:\n  " + "\n  ".join(offenders)
    )


def test_the_writer_still_appends():
    """The exemption names a module that still appends: a moved writer would
    leave this guard exempting nothing."""
    assert _offences((PKG / _WRITER).read_text()), "fleet/journal.py no longer appends or names its file"


# --- meta-tests -------------------------------------------------------------


def test_meta_a_second_writer_in_any_spelling_is_caught(tmp_path):
    """Positive: the file's name spelled, the variable read, and an append
    by open's mode positionally, by keyword, by Path.open, and by os.open."""
    root = plant(
        tmp_path / "cassini",
        {
            "fleet/reconcile.py": (
                'PATH = "~/.local/state/cassini/fleet-journal.jsonl"\n'
                'where = os.environ.get("CASSINI_FLEET_JOURNAL")\n'
                'open(path, "a").write(line)\n'
                'open(path, mode="ab")\n'
                'Path(p).open("a")\n'
                "os.open(path, os.O_WRONLY | os.O_APPEND)\n"
            ),
        },
    )
    assert [o.split(" ", 1)[0] for o in _offenders(root)] == [f"fleet/reconcile.py:{n}" for n in range(1, 7)]


def test_meta_reads_writes_and_prose_pass(tmp_path):
    """Negative: a read, a whole-file write, and the file's name in a
    docstring."""
    root = plant(
        tmp_path / "cassini",
        {
            "fleet/cli.py": (
                '"""Reads ~/.local/state/cassini/fleet-journal.jsonl through the port."""\n'
                "open(path).read()\n"
                'open(path, "w").write(text)\n'
                'Path(p).open("rb")\n'
            ),
        },
    )
    assert _offenders(root) == []


def test_meta_fixed_reader_can_locate_but_never_append_to_journal(tmp_path):
    root = plant(tmp_path / "cassini", {_READER: 'PATH = "fleet-journal.jsonl"\nopen(PATH, "rb").read()\n'})
    assert _offenders(root) == []
    (root / _READER).write_text('PATH = "fleet-journal.jsonl"\nopen(PATH, "a").write(line)\n')
    assert _offenders(root) == ["fleet/journal_history.py:2 appends: open(PATH, 'a')"]
