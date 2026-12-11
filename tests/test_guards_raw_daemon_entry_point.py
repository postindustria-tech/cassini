"""References to the raw daemon entry point stay at zero, and the count only falls.

cassini-ry7g.5. `cassini/daemon.py`'s private `_cli` is the one function that
turns an argv list into a docker invocation. Seven closed tickets each moved
docker call sites into one place and each decayed, because the entry point
stayed one import away (docs/architecture/daemon-boundary.md). This file does
not count call sites. It measures whether code outside daemon.py can reach the
entry point at all.

The linter does most of the work, and this file only covers what the linter
cannot express:

- `ruff check` refuses `cassini.daemon._cli` and the deleted
  `cassini.runtime.docker_cli` by import or by attribute, under any alias
  (TID251), and SLF001 refuses `<anything>._cli` in the package. B009 and
  B010 refuse `getattr`/`setattr` with the name as a constant, and TID251
  refuses docker-py, a second client to the daemon. Those rules run
  in the lint step, before any test.
- Two test files are exempt from TID251 because they still replace
  `daemon._cli` by attribute (cassini-5zqh). pyproject.toml lists them, and
  this file pins that list and each file's count, so the exemption can only
  shrink.
- No lint rule reads the name when it is a plain string, as in
  `vars(daemon)["_cli"]` or a variable passed to `getattr`, and none refuses a
  second definition of the entry point. This file counts both in the
  package, and the count is zero.

Monkeypatched fakes in tests (`monkeypatch.setattr(daemon, "_cli", fake)`)
are ratcheted per file by tests/test_guards_no_new_docker_reply_fakes.py.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

import tomllib

from tests.package_scan import PKG, modules, plant, rel

ROOT = PKG.parent
OWNER = "daemon.py"

# The entry point's name, and the name it had before cassini-ry7g.1 moved it
# into daemon.py.
ENTRY_POINT_NAMES = frozenset({"_cli", "docker_cli"})

# Test files exempt from TID251, with the number of `daemon._cli` references
# ruff finds in each when the exemption is lifted. Lower a count when a test
# moves onto a recording, and remove the entry and its pyproject.toml line at
# zero. Nothing may be added.
TID251_EXEMPT: dict[str, int] = {
    "tests/capture.py": 5,
    "tests/test_write_side_queries.py": 6,
}

_RUFF_TIMEOUT_S = 60


def string_references(source: str) -> list[int]:
    """Lines, outside daemon.py, that name the entry point in a form no lint
    rule reads: the name as a string constant, or a function definition that
    gives it a second home. An attribute or an import is not counted here,
    because ruff already refuses it."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Constant) and node.value in ENTRY_POINT_NAMES:
            lines.append(node.lineno)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in ENTRY_POINT_NAMES:
            lines.append(node.lineno)
    return sorted(lines)


def _ruff(*args: str, stdin: str | None = None) -> list[dict]:
    """ruff's findings as JSON, with this project's configuration."""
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


def _tid251_exempt_paths() -> set[str]:
    """pyproject.toml's per-file-ignores entries that lift TID251."""
    lint = tomllib.loads((ROOT / "pyproject.toml").read_text())["tool"]["ruff"]["lint"]
    lifts = ("TID251", "TID25", "TID2", "TID", "ALL")
    return {pattern for pattern, codes in lint.get("per-file-ignores", {}).items() if set(codes) & set(lifts)}


def package_references(root: Path = PKG) -> dict[str, list[int]]:
    found = {}
    for path in modules(root):
        if rel(path, root) == OWNER:
            continue
        lines = string_references(path.read_text())
        if lines:
            found[rel(path, root)] = lines
    return found


def test_the_package_names_the_entry_point_nowhere_but_daemon_py():
    found = package_references()
    assert found == {}, (
        f"{found} name or redefine daemon.py's raw argv entry point. Ask daemon.Observer for an answer "
        "or daemon.Mutator for a change; nothing else speaks docker's argv (cassini-ry7g)."
    )


def test_the_tid251_exemption_lists_only_the_recorded_files():
    assert _tid251_exempt_paths() == set(TID251_EXEMPT), (
        f"pyproject.toml lifts TID251 for {sorted(_tid251_exempt_paths())}, but the recorded list is "
        f"{sorted(TID251_EXEMPT)}. The list only shrinks: replay a recording instead "
        "(tests/engine_replay.py) of exempting another file."
    )


def test_each_exempt_file_references_the_entry_point_no_more_than_recorded():
    """Lifts every per-file exemption and asks ruff itself to count, so an
    alias or an attribute chain is resolved the way the lint step resolves it."""
    findings = _ruff("--select", "TID251", "--config", "lint.per-file-ignores = {}", "cassini", "tests")
    counts = Counter(
        str(Path(f["filename"]).relative_to(ROOT)) for f in findings if "`cassini.daemon._cli`" in f["message"]
    )
    assert dict(counts) == TID251_EXEMPT, (
        f"daemon._cli references per file (found, recorded): "
        f"{ {p: (counts.get(p, 0), TID251_EXEMPT.get(p, 0)) for p in set(counts) | set(TID251_EXEMPT)} }. "
        "A count above its record is a new reference; one below it is debt repaid, so lower the record."
    )


class TestTheRatchetSeesWhatItClaims:
    """Negative controls: a fixture that breaks only the rule must fail it."""

    def test_the_name_as_a_string_is_counted(self):
        assert string_references('from cassini import daemon\nrun = vars(daemon)["_cli"]\n') == [2]
        assert string_references('name = "_cli"\nrun = getattr(daemon, name)\n') == [1]

    def test_the_package_scan_reads_the_fleet(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2). Only the package's own
        daemon.py is the owner, not a fleet module of the same name."""
        source = "def _cli(args):\n    return args\n"
        root = plant(tmp_path, {"daemon.py": source, "fleet/daemon.py": source, "fleet/bake.py": 'NAME = "_cli"\n'})

        assert package_references(root) == {"fleet/bake.py": [1], "fleet/daemon.py": [1]}

    def test_a_second_definition_is_counted(self):
        assert string_references("def docker_cli(args):\n    return args\n") == [1]

    def test_prose_and_the_forms_ruff_refuses_are_not_counted(self):
        source = (
            '"""Once reached `daemon._cli` and `runtime.docker_cli()` directly."""\n'
            "# daemon._cli([...])\n"
            "daemon._cli(['ps'])\n"
        )
        assert string_references(source) == []

    def test_ruff_refuses_the_entry_point_in_the_package(self):
        assert "TID251" in _refusals("from cassini.daemon import _cli\n_cli(['ps'])\n", as_path="cassini/main.py")
        assert "TID251" in _refusals("import cassini.daemon as d\nd._cli(['ps'])\n", as_path="cassini/lifecycle.py")
        assert "TID251" in _refusals(
            "from cassini.runtime import docker_cli\ndocker_cli(['ps'])\n", as_path="cassini/state.py"
        )

    def test_ruff_refuses_the_entry_point_in_a_test_that_is_not_exempt(self):
        fake = "from cassini import daemon\ndaemon._cli = lambda *a, **k: None\n"
        assert "TID251" in _refusals(fake, as_path="tests/test_a_new_file.py")
        assert "TID251" not in _refusals(fake, as_path="tests/capture.py"), (
            "the exemption this file records no longer exempts anything"
        )

    def test_ruff_refuses_a_second_client_library(self):
        """docker-py was a second way to the daemon. Its ban replaced the
        guard tests that scanned for the import (cassini-ry7g.4)."""
        assert "TID251" in _refusals("import docker\n", as_path="cassini/runtime.py")
        assert "TID251" in _refusals("from docker import DockerClient\n", as_path="cassini/state.py")


class TestThePollScriptHasNoHomeButDaemonPy:
    """The poll's docker script is the other route to the daemon: shell text
    over `run_remote()`, which no argv rule reads. Since cassini-ry7g.6 it is
    `daemon._POLL_SCRIPT`, sent only by `Observer.poll()`, and ruff refuses
    the name anywhere else, as it refuses the old `state.POLL_CMD`."""

    def test_ruff_refuses_the_script_outside_daemon_py(self):
        assert "TID251" in _refusals("from cassini.daemon import _POLL_SCRIPT\n", as_path="cassini/state.py")
        assert "TID251" in _refusals(
            "from cassini import daemon\n\nscript = daemon._POLL_SCRIPT\n", as_path="tests/test_a_new_file.py"
        )

    def test_ruff_refuses_the_script_reached_through_an_alias(self):
        """Would-be-missed by a text match on `daemon._POLL_SCRIPT`."""
        assert "TID251" in _refusals(
            "import cassini.daemon as d\n\nscript = d._POLL_SCRIPT\n", as_path="cassini/top.py"
        )

    def test_ruff_refuses_the_constant_s_old_name(self):
        assert "TID251" in _refusals("from cassini.state import POLL_CMD\n", as_path="cassini/main.py")

    def test_ruff_allows_the_script_in_its_own_module_and_the_method_everywhere(self):
        assert "TID251" not in _refusals(
            '_POLL_SCRIPT = "ids=$(docker ps -aq)"\nprint(_POLL_SCRIPT)\n', as_path="cassini/daemon.py"
        )
        assert "TID251" not in _refusals(
            "from cassini import daemon\n\n\ndef read(observer: daemon.Observer):\n    return observer.poll()\n",
            as_path="cassini/state.py",
        )


TRANSPORT_NAMES = frozenset({"run_remote", "ssh", "_run_remote"})


def raw_transport_references(root: Path = PKG) -> dict[str, list[int]]:
    found = {}
    for path in modules(root):
        if rel(path, root) in {"runtime.py", "daemon.py"}:
            continue
        lines = []
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Constant) and node.value in TRANSPORT_NAMES:
                lines.append(node.lineno)
            elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name in TRANSPORT_NAMES:
                lines.append(node.lineno)
        if lines:
            found[rel(path, root)] = sorted(lines)
    return found


def test_raw_shell_transport_has_no_second_home_or_string_escape():
    assert raw_transport_references() == {}


def test_only_daemon_internals_can_name_the_private_shell_transport():
    findings = _ruff(
        "--select", "TID251", "--ignore-noqa", "--config", "lint.per-file-ignores = {}", "cassini", "tests"
    )
    private = Counter(
        str(Path(f["filename"]).relative_to(ROOT)) for f in findings if "`cassini.runtime._run_remote`" in f["message"]
    )
    assert private == {"cassini/daemon.py": 5}


def test_raw_transport_scan_catches_strings_and_redefinitions_in_subpackages(tmp_path):
    root = plant(
        tmp_path,
        {
            "runtime.py": "def _run_remote(cmd): pass\n",
            "daemon.py": 'RAW = "_run_remote"\n',
            "fleet/runtime.py": "def run_remote(cmd): pass\n",
            "fleet/new.py": 'name = "_run_remote"\n',
        },
    )
    assert raw_transport_references(root) == {"fleet/new.py": [1], "fleet/runtime.py": [1]}
