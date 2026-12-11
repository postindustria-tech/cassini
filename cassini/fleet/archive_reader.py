"""Standalone controller archive reader, sent over SSH without an install.

Only Python's standard library is needed on the controller. The caller sends
record names and the wanted identity as JSON on stdin; stdout is one compressed
snapshot envelope. No report content is printed outside that envelope.
"""

from __future__ import annotations

import base64
import contextlib
import fcntl
import io
import json
import os
import stat
import sys
import tarfile
from pathlib import Path

import tomllib


def _read(path: Path) -> dict:
    try:
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def _name(value: object) -> bool:
    return isinstance(value, str) and bool(value) and value not in {".", ".."} and Path(value).name == value


def _signature(path: Path) -> tuple[int, int, int]:
    value = path.stat(follow_symlinks=False)
    return value.st_dev, value.st_ino, value.st_mtime_ns


def _add(tar: tarfile.TarFile, source: Path, name: str, seen: dict[Path, tuple[int, int, int]]) -> None:
    info = source.lstat()
    if stat.S_ISDIR(info.st_mode):
        seen[source] = _signature(source)
        tar.add(source, arcname=name, recursive=False)
        for child in sorted(source.iterdir()):
            _add(tar, child, f"{name}/{child.name}", seen)
    elif stat.S_ISREG(info.st_mode):
        tar.add(source, arcname=name, recursive=False)
    # Links/devices do not belong in a portable results snapshot.


def _snapshot(entry: Path, request: dict) -> dict | None:
    # A root may contain unrelated directories. Do not create any lock there,
    # or in another run's entry. This is only a prefilter: every fact is read
    # again after acquiring the locks below.
    before = _read(entry / request["marker"])
    completed = _read(entry / request["complete"])
    if not before.get("format") or not before.get("copied_at") or completed.get("copied_at") != before["copied_at"]:
        return None
    candidate = False
    for root in request["roots"]:
        for name in (request["manifest"], request["displaced"]):
            record = _read(entry / root / request["wid"] / name)
            candidate |= record.get("run_id") == request["run_id"] and record.get("wid") == request["wid"]
    if not candidate:
        return None
    with contextlib.ExitStack() as held:
        # Coordinate both current code's stable sibling and an older deployed
        # archiver's internal lock. Old retention may ignore both; directory
        # identities and generation are checked after the whole snapshot too.
        for path in (entry.parent / f"{request['lock']}-{entry.name}", entry / request["lock"]):
            fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            held.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        start = _read(entry / request["marker"])
        complete = _read(entry / request["complete"])
        generation = start.get("copied_at")
        if not start.get("format") or not generation or complete.get("copied_at") != generation:
            return None
        for root, original in request["roots"].items():
            run = entry / root / request["wid"]
            for name in (request["manifest"], request["displaced"]):
                record_path = run / name
                record = _read(record_path)
                if (
                    record.get("run_id") != request["run_id"]
                    or record.get("wid") != request["wid"]
                    or record.get("finalized") is False
                ):
                    continue
                directories = record.get("results_dirs", [])
                if not isinstance(directories, list) or not all(_name(value) for value in directories):
                    continue
                seen = {entry: _signature(entry), run: _signature(run)}
                buffer = io.BytesIO()
                with tarfile.open(fileobj=buffer, mode="w:gz", dereference=True) as tar:
                    _add(tar, record_path, request["manifest"], seen)
                    paths = [(run / "test-results" / value, f"test-results/{value}") for value in directories]
                    paths += [(run / value, value) for value in request["artifacts"]]
                    for path, target in paths:
                        if path.exists():
                            _add(tar, path, target, seen)
                        elif target.startswith("test-results/"):
                            skips = complete.get("left_out", {}).get(root, [])
                            if f"/{request['wid']}/{target}/" not in skips:
                                raise OSError(f"archive is missing a report directory its run names: {target}")
                # This also detects legacy retention tearing a directory
                # before its marker is removed. An unlinked open file stays
                # readable, but a missing file must never silently disappear
                # from the report snapshot's directory enumeration.
                if any(_signature(path) != value for path, value in seen.items()):
                    raise OSError("archive changed while its reports were read")
                if _read(entry / request["marker"]) != start or _read(entry / request["complete"]) != complete:
                    raise OSError("archive copy generation changed while its reports were read")
                return {
                    "version": 1,
                    "found": True,
                    "source": str(run),
                    "run_root": original,
                    "payload": base64.b64encode(buffer.getvalue()).decode("ascii"),
                }
    return None


def read(request: dict) -> dict:
    """Find one exact completed copy using this controller's actual config."""
    if not _name(request.get("wid")) or not _name(request.get("run_id")):
        raise ValueError("a safe worktree id and run id are required")
    config = os.environ.get("CASSINI_FLEET_CONFIG")
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    path = Path(config) if config else base / "cassini" / "fleet.toml"
    raw = tomllib.loads(path.read_text())
    pools = raw.get("pool", [])
    if isinstance(pools, dict):
        pools = [pools]
    roots = dict.fromkeys(pool["archive_root"] for pool in pools if isinstance(pool.get("archive_root"), str))
    if isinstance(raw.get("results_archive_root"), str):
        roots = {raw["results_archive_root"]: None, **roots}
    for root in roots:
        directory = Path(root).expanduser()
        if not directory.is_dir():
            continue
        for entry in sorted(directory.iterdir(), key=lambda path: (not path.name.startswith("run-"), path.name)):
            if entry.name.startswith(".ingest") or not entry.is_dir() or entry.is_symlink():
                continue
            try:
                found = _snapshot(entry, request)
            except BlockingIOError:
                continue
            except FileNotFoundError:
                # A concurrent retention made this candidate disappear.
                continue
            if found is not None:
                return found
    return {"version": 1, "found": False}


if __name__ == "__main__":
    print(json.dumps(read(json.load(sys.stdin))))
