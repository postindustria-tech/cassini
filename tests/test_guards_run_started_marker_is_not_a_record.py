"""cassini-cuhw: the run-started marker is never read as a run's record, and
nothing answers about a run from it without matching its run id.

The marker (manifest.RUN_STARTED_NAME, manifest.RunStarted) is written by
supervisor.run() BEFORE its command, so a supervisor killed mid-run still
leaves a statement that the run started. It records no exit code and no
results, on purpose. The owner's ruling that introduced it fixed two rules:

1. manifest.json's meaning does not change, and a marker must never be read as
   a finished run. So the marker's file name may be opened only by its own
   reader, and that reader must parse with the marker's own parser, never with
   a manifest parser (`from_dict`, `read_unchecked`, `read_verified`).
2. Identity, not proxy (bd memory cassini-shared-directory-no-ownership-
   marker). The marker is one slot per workdir, shared by every run of the
   worktree. So every function that obtains a marker must compare its
   `run_id`: "a marker exists here" or "it is recent" says nothing about
   WHICH run it describes.

AST-based, so there is no regex to slip; the meta-tests below feed one
offending and one clean source for each rule.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

MARKER_NAME = "RUN_STARTED_NAME"
MARKER_READER = "remote_run_started"
MANIFEST_PARSERS = frozenset({"from_dict", "read_unchecked", "read_verified"})

# The functions that may touch the marker's file name, and why.
NAME_OWNERS: dict[tuple[str, str], str] = {
    ("manifest.py", "run_started_path_for"): "the writer's path; write_run_started() goes through it",
    ("main.py", MARKER_READER): "the one reader; parses with run_started_from_dict()",
    # cassini-2i57.60: the idle guard runs on the server's own Python and
    # cannot import cassini, so user_data() renders the name into it. The
    # guard reads only the marker's run_id, to name the run directory's
    # current run, and compares it with a pull marker's run_id: identity,
    # and never a finished run's record (a run it names that never finished
    # is one no client pulled).
    ("fleet/cloudinit.py", "user_data"): "renders the name into the idle guard, which compares its run_id",
}


def _functions(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            yield node


def _names_in(node: ast.AST) -> set[str]:
    found: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Name):
            found.add(sub.id)
        elif isinstance(sub, ast.Attribute):
            found.add(sub.attr)
    return found


def _called(node: ast.AST) -> set[str]:
    called: set[str] = set()
    for sub in ast.walk(node):
        if isinstance(sub, ast.Call):
            func = sub.func
            if isinstance(func, ast.Name):
                called.add(func.id)
            elif isinstance(func, ast.Attribute):
                called.add(func.attr)
    return called


def _compares_run_id(node: ast.AST) -> bool:
    for sub in ast.walk(node):
        if isinstance(sub, ast.Compare):
            operands = [sub.left, *sub.comparators]
            if any(isinstance(o, ast.Attribute) and o.attr == "run_id" for o in operands):
                return True
    return False


def violations(source: str, filename: str) -> list[str]:
    found: list[str] = []
    for fn in _functions(ast.parse(source)):
        names = _names_in(fn)
        if MARKER_NAME in names:
            if (filename, fn.name) not in NAME_OWNERS:
                found.append(f"{filename}:{fn.lineno} {fn.name}() touches {MARKER_NAME} and is not its owner")
            parsers = _called(fn) & MANIFEST_PARSERS
            if parsers:
                found.append(
                    f"{filename}:{fn.lineno} {fn.name}() reads the marker with a manifest parser "
                    f"({', '.join(sorted(parsers))}); a marker read as a record reports an unfinished run as finished"
                )
        if fn.name != MARKER_READER and MARKER_READER in _called(fn) and not _compares_run_id(fn):
            found.append(
                f"{filename}:{fn.lineno} {fn.name}() obtains a run-started marker without comparing its run_id; "
                "existence or recency is not identity"
            )
    return found


def package_violations(root: Path = PKG) -> list[str]:
    found: list[str] = []
    for path in modules(root):
        found += violations(path.read_text(), rel(path, root))
    return found


def test_the_package_honours_both_rules():
    found = package_violations()
    assert not found, "\n".join(found)


def test_every_owner_still_exists():
    """A stale owner entry would let a future function of the same name pass
    unexamined. The table may only name functions that really touch the
    marker's file name."""
    present = set()
    for path in modules():
        for fn in _functions(ast.parse(path.read_text())):
            if MARKER_NAME in _names_in(fn):
                present.add((rel(path), fn.name))
    assert set(NAME_OWNERS) <= present, f"stale owner entries: {sorted(set(NAME_OWNERS) - present)}"


def test_the_marker_and_the_manifest_never_share_a_name():
    from cassini import manifest

    assert manifest.RUN_STARTED_NAME != manifest.MANIFEST_NAME
    assert not (
        manifest.RUN_STARTED_NAME.startswith(manifest.MANIFEST_DISPLACED_PREFIX)
        and manifest.RUN_STARTED_NAME.endswith(manifest.MANIFEST_DISPLACED_SUFFIX)
    ), "the marker's name falls inside the displaced-record family, which manifest readers open"


class TestTheGuardItself:
    def test_a_marker_parsed_as_a_manifest_is_caught(self):
        src = (
            "def remote_run_started(dest):\n"
            "    payload = _remote_manifest_payload(f'{dest}/{manifest.RUN_STARTED_NAME}')\n"
            "    return manifest.from_dict(payload)\n"
        )
        assert any("manifest parser" in v for v in violations(src, "main.py"))

    def test_a_second_reader_of_the_marker_name_is_caught(self):
        src = "def peek(dest):\n    return read_remote(f'{dest}/{manifest.RUN_STARTED_NAME}')\n"
        assert any("not its owner" in v for v in violations(src, "main.py"))

    def test_a_caller_that_trusts_the_markers_existence_is_caught(self):
        src = "def died(dest):\n    marker = remote_run_started(dest)\n    return marker is not None\n"
        assert any("without comparing its run_id" in v for v in violations(src, "main.py"))

    def test_a_reader_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2). An owner is named by
        its path inside the package, so main.py's reader does not license a
        fleet function of the same name."""
        src = "def remote_run_started(dest):\n    return read_remote(f'{dest}/{manifest.RUN_STARTED_NAME}')\n"
        root = plant(tmp_path, {"main.py": src, "fleet/main.py": src})

        assert package_violations(root) == [
            "fleet/main.py:1 remote_run_started() touches RUN_STARTED_NAME and is not its owner"
        ]

    def test_the_real_shapes_pass(self):
        src = (
            "def remote_run_started(dest):\n"
            "    payload = _remote_manifest_payload(f'{dest}/{manifest.RUN_STARTED_NAME}')\n"
            "    return None if payload is None else manifest.run_started_from_dict(payload)\n"
            "\n"
            "def account(dest, asked):\n"
            "    marker = remote_run_started(dest)\n"
            "    if marker is None or marker.run_id != asked:\n"
            "        return None\n"
            "    return marker\n"
        )
        assert violations(src, "main.py") == []
