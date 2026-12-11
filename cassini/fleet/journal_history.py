"""Bounded byte snapshot of current and rotated controller journals.

No semantic event interpretation lives here. The same stdlib-only source is
sent over the fixed controller transport; clients never choose a path.
"""

from __future__ import annotations

import json
import os
import re
import stat as file_stat
import sys
from pathlib import Path

MAX_BYTES = 64 * 1024 * 1024
MAX_LINES = 250000
MAX_FILES = 4096
MAX_RECORD_BYTES = 4 * 1024 * 1024


def configured_path() -> Path:
    state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return Path(os.environ.get("CASSINI_FLEET_JOURNAL") or state / "cassini" / "fleet-journal.jsonl")


def _paths(configured: Path) -> tuple[Path, ...]:
    current = configured.resolve()
    rotated = []
    for namespace, base in enumerate(dict.fromkeys((configured, current))):
        pattern = re.compile(r"(\d{8}T\d{6}Z)(?:-(\d+))?")
        for path in base.parent.glob(base.stem + ".*" + base.suffix):
            matched = pattern.fullmatch(path.name.removeprefix(base.stem + ".").removesuffix(base.suffix))
            if matched:
                rotated.append((matched.group(1), namespace, int(matched.group(2) or 1), path))
                if len(rotated) > MAX_FILES:
                    raise OSError("billing history exceeds file limit; narrow authoritative retention/backup first")
    paths = []
    seen = set()
    if current.exists():
        stat = current.stat()
        seen.add((stat.st_dev, stat.st_ino))
    for _, _, _, path in sorted(rotated):
        stat = path.stat()
        identity = stat.st_dev, stat.st_ino
        if identity not in seen:
            seen.add(identity)
            paths.append(path)
    if current.exists():
        paths.append(current)
    return tuple(paths)


def _signature(paths: tuple[Path, ...]) -> tuple:
    out = []
    for path in paths:
        metadata = path.stat()
        if not file_stat.S_ISREG(metadata.st_mode):
            raise OSError(f"billing journal must be a regular file: {path}")
        out.append((str(path), metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns))
    return tuple(out)


def read_history(configured: Path) -> tuple[tuple[dict, ...], int]:
    """Stable snapshot or an explicit failure, never a partial success.

    Re-enumeration detects rotation and concurrent append. This avoids
    taking the reconcile lock for a read (which could wait behind copies).
    """
    for _ in range(3):
        try:
            paths = _paths(configured)
            if not paths:
                raise OSError("no controller billing journal exists")
            before = _signature(paths)
            if sum(item[3] for item in before) > MAX_BYTES:
                raise OSError("billing history exceeds 64MiB snapshot bound")
            lines: list[dict] = []
            skipped = 0
            total = 0
            for path, expected in zip(paths, before, strict=True):
                # NONBLOCK prevents a regular->FIFO replacement from
                # hanging before fstat. Symlink aliases remain supported.
                fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                with os.fdopen(fd, "rb") as handle:
                    opened = os.fstat(handle.fileno())
                    if not file_stat.S_ISREG(opened.st_mode):
                        raise OSError(f"billing journal must be a regular file: {path}")
                    if (opened.st_dev, opened.st_ino) != expected[1:3]:
                        raise FileNotFoundError("journal identity changed before bounded read")
                    while raw := handle.readline(MAX_RECORD_BYTES + 1):
                        if len(raw) > MAX_RECORD_BYTES:
                            raise OSError("billing history record exceeds 4MiB bound")
                        total += len(raw)
                        if total > MAX_BYTES or len(lines) + skipped >= MAX_LINES:
                            raise OSError("billing history exceeds bounded snapshot capacity")
                        try:
                            row = json.loads(raw)
                        except (ValueError, UnicodeDecodeError):
                            skipped += 1
                            continue
                        if isinstance(row, dict):
                            lines.append(row)
                        else:
                            skipped += 1
            if before == _signature(_paths(configured)):
                return tuple(lines), skipped
        except FileNotFoundError:
            continue
    raise OSError("billing history changed during three snapshot attempts; retry")


def main() -> None:
    request = json.load(sys.stdin)
    if request != {"operation": "costs-history", "version": 1}:
        raise ValueError("unsupported fixed costs history request")
    lines, skipped = read_history(configured_path())
    print(json.dumps({"version": 1, "lines": lines, "skipped": skipped}))


if __name__ == "__main__":
    main()
