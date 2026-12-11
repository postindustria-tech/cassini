"""The pull marker's keys are spelled in results.py alone (cassini-2i57.12).

A client writes `<run root>/.cassini-pulled-<run_id>.json` on a server once
its pull lands (results.mark_pulled), and the fleet archive reads it before
it copies that server's results. The writer built an untyped dict, and the
archive read it back by indexing the parsed JSON with the same four key
names written out again and re-checked the marker's form itself (the
review's PP-03, DRY-16, LR-10). A key renamed on one side would pass every
test that exercised only that side. Now `results.PullMarker` is the record,
and `results.read_pull_marker` its one reader, with every key and check.

This guard keeps it so. Outside results.py, a module that names the marker
(its file-name constants, `pull_marker_name`, `read_pull_marker`,
`PullMarker`, or the file name itself in a string) holds none of the
marker's key literals; and the file name appears as a string, docstrings
aside, in results.py only. The keys are read from the record's own
serialisation, so a key added to the marker joins the guard. The behaviour
is pinned by tests/test_fleet_archive_skips_pulled_runs.py.

AST, not text: a docstring may describe the file and name its keys.
"""

from __future__ import annotations

import ast
import dataclasses
import json
from pathlib import Path

from cassini import results
from tests.package_scan import PKG, modules, plant, rel

OWNER = "results.py"
# The names through which code reaches the marker. results.mark_pulled is
# not one: its one caller hands it a pull, never a key.
MARKER_NAMES = frozenset(
    {"PULL_MARKER_PREFIX", "PULL_MARKER_SUFFIX", "pull_marker_name", "read_pull_marker", "PullMarker"}
)


def _keys() -> frozenset[str]:
    """The marker's on-disk keys, as its own writer spells them."""
    marker = results.PullMarker(
        run_id="run-1", run_dir="wt", results_dirs=("innet_221126_0900",), slice_report=None, pulled_at="now"
    )
    return frozenset(json.loads(marker.to_json()))


def _prose(tree: ast.AST) -> set[int]:
    """The ids of every string that stands alone as a statement: docstrings
    and the like, prose rather than code."""
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    }


def _offences(source: str, keys: frozenset[str]) -> list[str]:
    tree = ast.parse(source)
    prose = _prose(tree)
    strings = sorted(
        (
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in prose
        ),
        key=lambda node: (node.lineno, node.col_offset),
    )
    file_names = [node for node in strings if results.PULL_MARKER_PREFIX in node.value]
    names_marker = bool(file_names) or any(
        (isinstance(node, ast.Name) and node.id in MARKER_NAMES)
        or (isinstance(node, ast.Attribute) and node.attr in MARKER_NAMES)
        for node in ast.walk(tree)
    )
    found = []
    for node in strings:
        if node in file_names:
            found.append(f"{node.lineno}: the marker's file name {node.value!r}")
        elif names_marker and node.value in keys:
            found.append(f"{node.lineno}: the marker's key {node.value!r}")
    return found


def _package_offences(root: Path = PKG) -> list[str]:
    keys = _keys()
    return [
        f"{rel(path, root)}:{offence}"
        for path in modules(root)
        if rel(path, root) != OWNER
        for offence in _offences(path.read_text(), keys)
    ]


def test_no_module_but_results_spells_the_pull_markers_keys():
    offenders = _package_offences()
    assert not offenders, (
        "read the marker through results.read_pull_marker and its fields, so its keys and checks stay in "
        "results.py beside the writer:\n  " + "\n  ".join(offenders)
    )


def test_the_guard_reads_the_markers_reader_in_the_archive():
    """Not vacuous: the archive names the marker, so the key rule applies
    to it, and the guard holds a key for every field the marker has."""
    archive = PKG / "fleet" / "archive.py"
    tree = ast.parse(archive.read_text())
    assert any(isinstance(node, ast.Attribute) and node.attr in MARKER_NAMES for node in ast.walk(tree))
    assert len(_keys()) == len(dataclasses.fields(results.PullMarker))


# The meta-tests below spell no key either: they take each one from the
# record's own serialisation, so a key renamed in results.py moves with them
# (the thin review of cassini-2i57.12).


def _before(keys: list[str]) -> str:
    """A reader in the shape fleet/archive.py had before cassini-2i57.12:
    each of `keys` indexed by literal, one per line from line 5, and named in
    its docstring as well."""
    return (
        "def pulled_skips(local_root):\n"
        f"    '''Each marked run's result directories, from its {', '.join(map(repr, keys))}.'''\n"
        "    for marker in sorted(local_root.glob(f'{results.PULL_MARKER_PREFIX}*{results.PULL_MARKER_SUFFIX}')):\n"
        "        raw = json.loads(marker.read_text())\n"
        + "".join(f"        field_{i} = raw[{key!r}]\n" for i, key in enumerate(keys))
    )


def test_the_guard_catches_the_archives_reader_from_before_in_a_subpackage(tmp_path):
    """Positive: the old reader, planted at fleet/archive.py, is caught for
    each key it indexes, and its docstring's key names are not."""
    keys = sorted(_keys())
    root = plant(tmp_path / "cassini", {"fleet/archive.py": _before(keys), "results.py": f"KEYS = {tuple(keys)!r}\n"})
    assert _package_offences(root) == [
        f"fleet/archive.py:{5 + i}: the marker's key {key!r}" for i, key in enumerate(keys)
    ]


def test_the_guard_catches_the_markers_file_name_spelled_outside_results():
    """Positive: a reader that globs the file name by hand names the marker
    without importing it, and its keys are caught as well."""
    name = f"{results.PULL_MARKER_PREFIX}*{results.PULL_MARKER_SUFFIX}"
    key = sorted(_keys())[0]
    source = f"paths = root.glob({name!r})\nrun = raw[{key!r}]\n"
    assert _offences(source, _keys()) == [f"1: the marker's file name {name!r}", f"2: the marker's key {key!r}"]


def test_the_guard_passes_the_reader_used_through_its_fields_and_unrelated_keys():
    """Negative: a module that reads markers through results' reader and
    their fields, a module holding a marker key as another record's key
    that names no marker, and a docstring describing the file and its keys."""
    keys = sorted(_keys())
    through_the_reader = (
        f'"""Copies leave out {results.pull_marker_name("<run_id>")}\'s {", ".join(map(repr, keys))}."""\n'
        "for path in sorted(root.glob(f'{results.PULL_MARKER_PREFIX}*{results.PULL_MARKER_SUFFIX}')):\n"
        "    marker = results.read_pull_marker(path)\n"
        "    skips = [f'/{marker.run_dir}/test-results/{name}/' for name in marker.results_dirs]\n"
    )
    other_record = f"reply = {{{keys[0]!r}: value, 'slot': slot}}\n"
    assert _offences(through_the_reader, _keys()) == []
    assert _offences(other_record, _keys()) == []
