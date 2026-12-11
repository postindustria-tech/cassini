"""The one scan of the cassini package that every structural guard reads.

A guard that globs only the package's top level passes on code it never
read: the guards written before `cassini/fleet/` existed never opened it, so
every rule they stated held for the fleet without reading a line of it
(cassini-2i57.2). A guard lists the package with `modules()` and names a
module with `rel()`, so `fleet/probe.py` is scanned and reported the way
`runtime.py` is, and an owner exemption written `"sync.py"` does not also
exempt a `fleet/sync.py`.

`plant()` builds a throwaway package for a guard's negative case: a guard
that takes `root=` proves it reads a subpackage by finding an offence planted
at `fleet/<x>.py`.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

PKG = Path(__file__).resolve().parent.parent / "cassini"


def modules(root: Path = PKG) -> list[Path]:
    """Every `.py` file under `root`, subpackages and `__init__.py` included,
    in sorted order."""
    return sorted(root.rglob("*.py"))


def rel(path: Path, root: Path = PKG) -> str:
    """`path` relative to `root`, as the guards spell a module:
    `runtime.py`, `fleet/probe.py`."""
    return path.relative_to(root).as_posix()


def dotted(path: Path, root: Path = PKG) -> str:
    """The import name of the module at `path`: `cassini.fleet.probe`, and
    `cassini.fleet` for `fleet/__init__.py`."""
    parts = list(Path(rel(path, root)).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join([PKG.name, *parts])


def plant(root: Path, files: Mapping[str, str]) -> Path:
    """Write each `{relative path: source}` under `root`, creating its
    directories, and return `root`."""
    for name, source in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(source)
    return root
