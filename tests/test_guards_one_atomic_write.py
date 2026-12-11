"""The atomic write has one owner (cassini-2i57.18).

`tempfile.mkstemp` followed by `os.replace` is the atomic-write dance: a
temporary file in the target's directory, then one rename, so a reader sees
the old file or the new, whole. It grew one copy per writer (the review's
DRY-17: the archive's records, the ssh configuration, the server-number
ledger, the launch stamps, the identity files, the manifest), and copies
drift -- one forgets the unlink-on-failure, one the fsync, one leaves
mkstemp's 0600 on a file other identities must read. `cassini/fsutil.py`'s
`write_atomically` is the one implementation, its kwargs naming the honest
differences between the copies.

Two files may hold the shape itself:

- `fsutil.py`, the one implementation;
- `slots.py`, whose copy is piped to a box and runs there alone
  (cassini-ry7g), so it cannot import the helper.

This guard keeps it so, over every module of the package
(tests/package_scan.py): a module that calls both `tempfile.mkstemp` and
`os.replace` holds the dance, whatever its own docstring says. AST, not
text: prose may name the shape without performing it, and a module that
uses `os.replace` without mkstemp (results.py's PID-named ledger,
journal.py's rotation, supervisor.py's symlink swap, sync.py's mkdtemp
landings) is not the dance and passes.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, rel

# The only files whose own source may hold the mkstemp-then-replace dance.
OWNERS = {"fsutil.py", "slots.py"}


def _calls(path: Path) -> set[str]:
    """Every `a.b(...)` call `path`'s source makes, dotted and bare."""
    tree = ast.parse(path.read_text())
    found: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            base = func.value
            if isinstance(base, ast.Name):
                found.add(f"{base.id}.{func.attr}")
        elif isinstance(func, ast.Name):
            found.add(func.id)
    return found


def _offenders(root: Path) -> list[str]:
    return [
        module
        for path in modules(root)
        if (module := rel(path, root)) not in OWNERS and {"tempfile.mkstemp", "os.replace"} <= _calls(path)
    ]


def test_mkstemp_then_os_replace_has_one_owner():
    """No module but fsutil.py and slots.py holds the dance: every other
    writer goes through fsutil.write_atomically, whose one copy of it is
    the guard's own subject."""
    assert _offenders(PKG) == [], (
        "these modules write a file with tempfile.mkstemp and os.replace of their own; "
        "go through fsutil.write_atomically instead, the one atomic write"
    )


def test_the_guard_reads_a_subpackage(tmp_path: Path):
    """Negative: an offence planted in `fleet/` is found, so the guard
    cannot pass by never reading the subpackage (cassini-2i57.2)."""
    planted = tmp_path / "cassini"
    planted.mkdir()
    (planted / "fleet").mkdir()
    (planted / "fleet" / "offender.py").write_text(
        "import os\nimport tempfile\n\n\ndef write(path):\n"
        "    fd, tmp = tempfile.mkstemp(dir='.')\n    os.close(fd)\n    os.replace(tmp, path)\n"
    )
    (planted / "fleet" / "clean.py").write_text("import os\n\nos.replace('a', 'b')\n")
    assert _offenders(planted) == ["fleet/offender.py"]
