"""The archive writes each of its records whole (cassini-2i57.26).

An archive entry says how its last copy ended through three records: the
start record a copy writes first, the failure record of a copy that failed,
and the completion record a copy writes last, once every part of it landed.
A reader that met half a record would read a stopped or failed copy as
something else, and the failure record was written with `write_text`, so a
reader could meet half of one. Every record now goes through
`archive._write_atomically`, a temporary file and one `os.replace`, so a
reader sees the old record or the new one, whole.

This guard keeps it so: in fleet/archive.py nothing writes a file but
`_write_atomically` itself (no `write_text`, no `write_bytes`, no `open` for
writing elsewhere). The behaviour is pinned by
tests/test_fleet_archive_results.py ("a copy's completion").

AST, not text: a docstring may name a writer without calling it.
"""

from __future__ import annotations

import ast

from tests.package_scan import PKG

ARCHIVE = PKG / "fleet" / "archive.py"
# The one function in fleet/archive.py that may write a file.
WRITER = "_write_atomically"


def _writes(node: ast.Call) -> str | None:
    """What `node` writes a file with, or None when it writes none."""
    func = node.func
    name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
    if name in {"write_text", "write_bytes"}:
        return name
    if name in {"open", "fdopen"}:
        modes = list(node.args[1:2]) + [kw.value for kw in node.keywords if kw.arg == "mode"]
        for mode in modes:
            if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and set(mode.value) & set("wax+"):
                return f"{name}(..., {mode.value!r})"
    return None


def _offences(source: str) -> list[str]:
    tree = ast.parse(source)
    allowed = {
        id(inner)
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == WRITER
        for inner in ast.walk(node)
    }
    found = [
        (node.lineno, how)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and id(node) not in allowed and (how := _writes(node)) is not None
    ]
    return [f"{line}: {how}" for line, how in sorted(found)]


def test_the_archive_writes_its_records_only_through_the_atomic_writer():
    offenders = _offences(ARCHIVE.read_text())
    assert not offenders, (
        f"write each archive record through {WRITER}, so a reader sees it whole or not at all:\n  "
        + "\n  ".join(offenders)
    )


def test_the_guard_reads_the_archive_and_its_writer():
    """Not vacuous: the archive defines the writer and calls it."""
    tree = ast.parse(ARCHIVE.read_text())
    assert any(isinstance(node, ast.FunctionDef) and node.name == WRITER for node in ast.walk(tree))
    assert any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == WRITER
        for node in ast.walk(tree)
    )


def test_the_guard_catches_the_failure_record_written_in_place():
    """Positive: the failure record as it was written before cassini-2i57.26,
    and the other ways to write a file in place."""
    before = (
        "failure.write_text(json.dumps({'at': at, 'reason': reason}))\n"
        "path.write_bytes(data)\n"
        "with open(path, 'w') as out:\n    json.dump(record, out)\n"
        "with open(path, mode='a') as out:\n    pass\n"
    )
    assert _offences(before) == ["1: write_text", "2: write_bytes", "3: open(..., 'w')", "5: open(..., 'a')"]


def test_the_guard_passes_the_atomic_writer_reads_and_a_mention():
    """Negative: the writer's own body, a call to it, two reads, and the
    names in text."""
    fine = (
        "def _write_atomically(path, record):\n"
        "    fd, tmp = tempfile.mkstemp(dir=path.parent)\n"
        "    with os.fdopen(fd, 'w') as out:\n"
        "        json.dump(record, out)\n"
        "    os.replace(tmp, path)\n"
        "_write_atomically(dest / FAILURE_FILE, record)\n"
        "raw = json.loads((path / MARKER_FILE).read_text())\n"
        "with open(path) as fh:\n    pass\n"
        "'failure.write_text(...)'\n"
    )
    assert _offences(fine) == []
