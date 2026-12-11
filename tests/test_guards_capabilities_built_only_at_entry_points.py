"""A daemon capability is built only by an entry point, and the linter refuses any other.

cassini-ry7g.3. `daemon.observer()` and `daemon.mutator()` build the read and
write capabilities. A module that was not handed one must not be able to make
one, so "can this code reach the daemon?" is answered by its call graph
(docs/architecture/daemon-boundary.md, design steps 5 and 6).

`ruff check` refuses both constructors everywhere (TID251, pyproject.toml's
banned-api). An entry point builds them anyway, once per invocation, and marks
each construction line with `# noqa: TID251`; that marker suppresses only its
own line, so the `daemon._cli` and docker-py bans still hold in the same file.
Tests build capabilities through `tests/capabilities.py`, the one test module
that carries the marker.

This file covers what the linter cannot express by itself:

- A `# noqa: TID251` is accepted wherever it is written, and two test files
  are exempt from TID251 altogether (cassini-ry7g.5's ratchet). This file asks
  ruff where the constructors are named with every marker and exemption
  ignored, and pins that set to the entry points below.
- The ban names the factories. A direct `daemon.Observer()` or
  `daemon.Mutator()` would build a capability around them, and banning the
  class names would ban their use as annotations too, so this file counts
  those calls outside daemon.py, and the count is zero.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

from tests.package_scan import PKG, modules, plant

ROOT = PKG.parent
OWNER = "cassini/daemon.py"

CONSTRUCTORS = frozenset({"cassini.daemon.observer", "cassini.daemon.mutator", "cassini.daemon.builder"})
CLASSES = frozenset({"Observer", "Mutator", "Builder"})

# The modules that may build a capability, each with its reason. Remove an
# entry when its module stops building one; adding one needs an entry point.
ENTRY_POINTS: dict[str, str] = {
    "cassini/fleet/context.py": "fleet command composition root builds the fresh builder port",
    "cassini/main.py": "each command that reaches the daemon builds what it needs once",
    "cassini/supervisor.py": "the supervisor's main(), a process on the box no command hands anything to",
    "cassini/top.py": "its own __main__ block",
    "cassini/stats_app.py": "its own __main__ block",
    "tests/capabilities.py": "the one module tests build a capability through",
}

_RUFF_TIMEOUT_S = 60


def _ruff(*args: str, stdin: str | None = None) -> list[dict]:
    out = subprocess.run(
        [sys.executable, "-m", "ruff", "check", "--output-format", "json", "--no-cache", *args],
        cwd=ROOT,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=_RUFF_TIMEOUT_S,
        check=False,
    )
    assert out.returncode in (0, 1), f"ruff did not run: {out.stderr}"
    return json.loads(out.stdout)


def _refusals(source: str, *, as_path: str) -> set[str]:
    """The rule codes ruff refuses `source` with if it were the file at `as_path`."""
    return {f["code"] for f in _ruff("--stdin-filename", as_path, "-", stdin=source)}


def _names_a_constructor(finding: dict) -> bool:
    return finding["code"] == "TID251" and any(f"`{name}`" in finding["message"] for name in CONSTRUCTORS)


def constructions(*paths: str, stdin: str | None = None, as_path: str | None = None) -> dict[str, list[int]]:
    """Lines that name a capability constructor, per file, as ruff resolves
    them (aliases and attribute chains included), with every `# noqa` and
    every per-file exemption ignored."""
    args = ["--select", "TID251", "--ignore-noqa", "--config", "lint.per-file-ignores = {}"]
    if stdin is not None:
        args += ["--stdin-filename", str(as_path), "-"]
    found: dict[str, list[int]] = {}
    for f in _ruff(*args, *paths, stdin=stdin):
        if _names_a_constructor(f):
            path = Path(f["filename"])
            name = str(path.relative_to(ROOT)) if path.is_absolute() else str(path)
            found.setdefault(name, []).append(f["location"]["row"])
    return {name: sorted(rows) for name, rows in found.items()}


def class_constructions(source: str) -> list[int]:
    """Lines that call `Observer(...)` or `Mutator(...)` directly, bare or as
    an attribute of any module."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else ""
            if name in CLASSES:
                lines.append(node.lineno)
    return sorted(lines)


def test_only_the_entry_points_build_a_capability():
    built = constructions("cassini", "tests")
    assert set(built) == set(ENTRY_POINTS), (
        f"capability constructors are named in {sorted(built)}; only {sorted(ENTRY_POINTS)} may build one. "
        "Take the observer or mutator as a parameter from the entry point that built it; a test builds one "
        "through tests/capabilities.py. An entry point that no longer builds one leaves this list."
    )


def files_calling_the_classes(paths: list[Path], root: Path = ROOT) -> dict[str, list[int]]:
    """`class_constructions()` per file, named relative to `root`, daemon.py aside."""
    found = {}
    for path in paths:
        name = path.relative_to(root).as_posix()
        if name == OWNER:
            continue
        lines = class_constructions(path.read_text())
        if lines:
            found[name] = lines
    return found


def test_nothing_outside_daemon_py_calls_the_capability_classes():
    """The package through `tests/package_scan.modules()`, so `cassini/fleet/`
    is read too (cassini-2i57.2), and every test file."""
    found = files_calling_the_classes([*modules(), *sorted(ROOT.glob("tests/**/*.py"))])
    assert found == {}, (
        f"{found} build daemon.Observer or daemon.Mutator directly. Take the capability as a parameter "
        "from an entry point (cassini-ry7g.3)."
    )


class TestTheGuardSeesWhatItClaims:
    """Negative controls: a fixture that breaks only the rule must fail it."""

    def test_ruff_refuses_building_a_capability_below_an_entry_point(self):
        assert "TID251" in _refusals(
            "from cassini import daemon\n\n\ndef read():\n    return daemon.observer()\n", as_path="cassini/state.py"
        )
        assert "TID251" in _refusals(
            "from cassini.daemon import mutator\n\nwrite = mutator()\n", as_path="cassini/lifecycle.py"
        )
        assert "TID251" in _refusals(
            "import cassini.daemon as d\n\nobserver = d.observer()\n", as_path="tests/test_a_new_file.py"
        )

    def test_ruff_allows_a_handed_capability_and_the_test_helper(self):
        assert "TID251" not in _refusals(
            "from cassini import daemon\n\n\ndef read(observer: daemon.Observer):\n    return observer.poll()\n",
            as_path="cassini/state.py",
        )
        assert "TID251" not in _refusals(
            "from tests import capabilities\n\nobserver = capabilities.observer()\n",
            as_path="tests/test_a_new_file.py",
        )

    def test_a_marked_construction_outside_the_entry_points_is_still_found(self):
        """The marker silences ruff, not this guard."""
        source = "from cassini import daemon\n\nobserver = daemon.observer()  # noqa: TID251\n"
        assert _refusals(source, as_path="cassini/state.py") == set()
        assert constructions(stdin=source, as_path="cassini/state.py") == {"cassini/state.py": [3]}

    def test_a_construction_in_a_tid251_exempt_file_is_still_found(self):
        source = "from cassini import daemon\n\nobserver = daemon.observer()\n"
        assert constructions(stdin=source, as_path="tests/capture.py") == {"tests/capture.py": [3]}

    def test_the_other_bans_are_not_counted_as_constructions(self):
        source = "from cassini import daemon\nimport docker\n\nrun = daemon._cli\n"
        assert constructions(stdin=source, as_path="cassini/state.py") == {}

    def test_the_class_scan_reads_the_fleet(self, tmp_path):
        """The package scan reads subpackages (cassini-2i57.2). Only the
        package's own daemon.py is the owner, not a fleet module of the same name."""
        source = "from cassini import daemon\n\nobserver = daemon.Observer()\n"
        pkg = plant(tmp_path / "cassini", {"daemon.py": source, "fleet/daemon.py": source, "fleet/probe.py": source})

        assert files_calling_the_classes(modules(pkg), tmp_path) == {
            "cassini/fleet/daemon.py": [3],
            "cassini/fleet/probe.py": [3],
        }

    def test_a_direct_class_call_is_counted(self):
        assert class_constructions("from cassini import daemon\n\nobserver = daemon.Observer()\n") == [3]
        assert class_constructions("from cassini.daemon import Mutator\n\nmutator = Mutator()\n") == [3]

    def test_the_class_as_an_annotation_is_not_counted(self):
        source = "from cassini import daemon\n\n\ndef read(observer: daemon.Observer) -> daemon.Mutator: ...\n"
        assert class_constructions(source) == []
