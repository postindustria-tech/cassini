"""Fixed worker inventory and private result snapshots for controller transport.

Descriptor-relative, no-follow reads never traverse workload links. Only the
private snapshot is exposed to rsync; workload paths are never reopened by it.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import shutil
import stat
import sys
from pathlib import Path

DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK


def signature(info: os.stat_result) -> tuple:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def directory_fd(path: Path) -> int:
    """Open every component without following a link, including parents."""
    fd = os.open(path.anchor, DIR_FLAGS)
    try:
        for part in path.parts[1:]:
            child = os.open(part, DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _regular(fd: int, name: str, expected: os.stat_result, target: Path | None) -> str:
    opened = os.open(name, FILE_FLAGS, dir_fd=fd)
    with os.fdopen(opened, "rb") as source:
        if not stat.S_ISREG(os.fstat(opened).st_mode) or signature(os.fstat(opened)) != signature(expected):
            raise ValueError("worker file changed before snapshot")
        digest = hashlib.sha256()
        sink = target.open("xb") if target is not None else None
        try:
            while block := source.read(1024 * 1024):
                digest.update(block)
                if sink is not None:
                    sink.write(block)
        finally:
            if sink is not None:
                sink.close()
        if signature(os.fstat(opened)) != signature(expected):
            raise ValueError("worker file changed during snapshot")
    if target is not None:
        os.utime(target, ns=(expected.st_atime_ns, expected.st_mtime_ns))
    if signature(os.stat(name, dir_fd=fd, follow_symlinks=False)) != signature(expected):
        raise ValueError("worker file replaced during snapshot")
    return digest.hexdigest()


def _walk(fd: int, prefix: str, target: Path | None, regular: list, nonregular: list) -> None:
    before = os.fstat(fd)
    for name in sorted(os.listdir(fd)):
        _item(fd, name, f"{prefix}/{name}" if prefix else name, target, regular, nonregular)
    if signature(os.fstat(fd)) != signature(before):
        raise ValueError("worker directory changed during snapshot")


def _item(fd: int, name: str, relative: str, target: Path | None, regular: list, nonregular: list) -> None:
    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    dest = target / name if target is not None else None
    if stat.S_ISDIR(info.st_mode):
        child = os.open(name, DIR_FLAGS, dir_fd=fd)
        try:
            if signature(os.fstat(child)) != signature(info):
                raise ValueError("worker directory replaced before snapshot")
            if dest is not None:
                dest.mkdir()
            _walk(child, relative, dest, regular, nonregular)
            if signature(os.stat(name, dir_fd=fd, follow_symlinks=False)) != signature(info):
                raise ValueError("worker directory replaced during snapshot")
        finally:
            os.close(child)
    elif stat.S_ISREG(info.st_mode):
        digest = _regular(fd, name, info, dest)
        regular.append({"path": relative, "size": info.st_size, "sha256": digest, "generation": signature(info)})
    else:
        kind = (
            "symlink"
            if stat.S_ISLNK(info.st_mode)
            else "socket"
            if stat.S_ISSOCK(info.st_mode)
            else "fifo"
            if stat.S_ISFIFO(info.st_mode)
            else "device"
        )
        item = {"path": relative, "kind": kind, "generation": signature(info)}
        if kind == "symlink":
            item["target"] = os.readlink(name, dir_fd=fd)
        nonregular.append(item)


def artifacts(directory: Path, payload: dict, files: list, target: Path | None = None) -> dict:
    """Snapshot one declared run, with exact byte witnesses, never link targets."""
    regular: list[dict] = []
    nonregular: list[dict] = []
    fd = directory_fd(directory)
    try:
        names = set(os.listdir(fd))
        for name in sorted(set(files)):
            if not isinstance(name, str) or name in {"", ".", ".."} or Path(name).name != name:
                raise ValueError("invalid worker artifact name")
            if name in names:
                _item(fd, name, name, target, regular, nonregular)
        if payload.get("results_dirs"):
            results_fd = os.open("test-results", DIR_FLAGS, dir_fd=fd)
            try:
                results_target = target / "test-results" if target is not None else None
                if results_target is not None:
                    results_target.mkdir()
                for name in payload["results_dirs"]:
                    if not isinstance(name, str) or name in {"", ".", ".."} or Path(name).name != name:
                        raise ValueError("invalid worker result directory")
                    if not stat.S_ISDIR(os.stat(name, dir_fd=results_fd, follow_symlinks=False).st_mode):
                        raise ValueError("declared worker result directory is not a directory")
                    _item(results_fd, name, f"test-results/{name}", results_target, regular, nonregular)
            finally:
                os.close(results_fd)
    finally:
        os.close(fd)
    return {
        "regular": sorted(regular, key=lambda x: x["path"]),
        "nonregular": sorted(nonregular, key=lambda x: x["path"]),
    }


def _declared_files(fd: int, name: str, target: Path | None) -> list[str]:
    """Use the copied record generation to discover its nonstandard log names."""
    opened = os.open(target / name, FILE_FLAGS) if target is not None else os.open(name, FILE_FLAGS, dir_fd=fd)
    with os.fdopen(opened, "rb") as handle:
        before = os.fstat(opened)
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("worker manifest is not a regular file")
        raw = handle.read(4 * 1024 * 1024 + 1)
        if len(raw) > 4 * 1024 * 1024 or signature(os.fstat(opened)) != signature(before):
            raise ValueError("worker manifest exceeds bound or changed during read")
        payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("worker manifest is not an object")
    found = []
    for key in ("log_path", "image_events_path"):
        value = payload.get(key)
        if value is not None:
            if not isinstance(value, str) or value in {"", ".", ".."} or Path(value).name != value:
                raise ValueError("unsafe declared worker artifact")
            found.append(value)
    return found


def whole_root(root: Path, request: dict, target: Path | None = None) -> dict:
    """All result-filter artifacts, including orphan directories and raw records."""
    regular: list[dict] = []
    nonregular: list[dict] = []
    try:
        fd = directory_fd(root)
    except FileNotFoundError:
        return {"regular": [], "nonregular": [], "absent": True}
    try:
        root_before = os.fstat(fd)
        for wid in sorted(os.listdir(fd)):
            if wid.startswith("."):
                continue
            info = os.stat(wid, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                # A non-directory cannot own a result tree; record it, don't follow it.
                nonregular.append(
                    {
                        "path": wid,
                        "kind": "symlink" if stat.S_ISLNK(info.st_mode) else "other",
                        "generation": signature(info),
                    }
                )
                continue
            child = os.open(wid, DIR_FLAGS, dir_fd=fd)
            try:
                if signature(os.fstat(child)) != signature(info):
                    raise ValueError("worker run directory replaced before snapshot")
                dest = target / wid if target is not None else None
                if dest is not None:
                    dest.mkdir()
                names = sorted(os.listdir(child))
                copied = set()
                for name in names:
                    if any(fnmatch.fnmatchcase(name, pattern) for pattern in request["patterns"]):
                        _item(child, name, f"{wid}/{name}", dest, regular, nonregular)
                        copied.add(name)
                for name in names:
                    if (
                        name == request["manifest"] or fnmatch.fnmatchcase(name, request["record_pattern"])
                    ) and stat.S_ISREG(os.stat(name, dir_fd=child, follow_symlinks=False).st_mode):
                        for declared in _declared_files(child, name, dest):
                            if declared in names and declared not in copied:
                                _item(child, declared, f"{wid}/{declared}", dest, regular, nonregular)
                                copied.add(declared)
                if signature(os.fstat(child)) != signature(info) or signature(
                    os.stat(wid, dir_fd=fd, follow_symlinks=False)
                ) != signature(info):
                    raise ValueError("worker run directory changed during snapshot")
            finally:
                os.close(child)
        if signature(os.fstat(fd)) != signature(root_before):
            raise ValueError("worker run root changed during snapshot")
    finally:
        os.close(fd)
    return {
        "regular": sorted(regular, key=lambda x: x["path"]),
        "nonregular": sorted(nonregular, key=lambda x: x["path"]),
        "absent": False,
    }


def snapshot_path(token: str) -> Path:
    if not isinstance(token, str) or len(token) != 32 or any(c not in "0123456789abcdef" for c in token):
        raise ValueError("invalid private snapshot token")
    return Path("/var/tmp").resolve() / f"cassini-results-{token}"


def read(request: dict) -> list[dict]:
    token = request.get("snapshot")
    stage = snapshot_path(token) if token is not None else None
    if "release" in request:
        path = snapshot_path(request["release"])
        if not path.exists():
            return []
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ValueError("private snapshot ownership mismatch")
        shutil.rmtree(path)
        return []
    if stage is not None:
        stage.mkdir(mode=0o700)
    found = []
    try:
        for root in request["roots"]:
            parent = Path(root)
            if request.get("whole") is True:
                target = stage / parent.name if stage is not None else None
                if target is not None:
                    target.mkdir()
                found.append(
                    {
                        "root": root,
                        "artifacts": whole_root(parent, request, target),
                        "snapshot": str(stage) if stage is not None else None,
                    }
                )
                continue
            if parent.is_symlink():
                raise ValueError("worker run root is a symlink")
            if not parent.exists():
                continue
            fd = directory_fd(parent)
            try:
                for wid in sorted(os.listdir(fd)):
                    selected = request.get("selected")
                    if wid.startswith(".") or (selected is not None and wid != selected["wid"]):
                        continue
                    info = os.stat(wid, dir_fd=fd, follow_symlinks=False)
                    if not stat.S_ISDIR(info.st_mode):
                        continue
                    child = os.open(wid, DIR_FLAGS, dir_fd=fd)
                    try:
                        for name in sorted(os.listdir(child)):
                            if selected is not None and name != selected["name"]:
                                continue
                            if name != request["manifest"] and not (
                                name.startswith(request["prefix"]) and name.endswith(request["suffix"])
                            ):
                                continue
                            # Open through the pinned directory rather than re-opening its pathname.
                            manifest_fd = os.open(name, FILE_FLAGS, dir_fd=child)
                            with os.fdopen(manifest_fd) as handle:
                                before = os.fstat(manifest_fd)
                                if not stat.S_ISREG(before.st_mode):
                                    raise ValueError("worker manifest is not a regular file")
                                payload = json.load(handle)
                                if signature(os.fstat(manifest_fd)) != signature(before):
                                    raise ValueError("worker manifest changed during inventory")
                            row = {
                                "root": root,
                                "wid": wid,
                                "name": name,
                                "record": payload,
                                "stamp": before.st_mtime_ns,
                            }
                            if request.get("artifacts") is True:
                                target = stage / parent.name / wid if stage is not None else None
                                if target is not None:
                                    target.mkdir(parents=True)
                                row["artifacts"] = artifacts(parent / wid, payload, request["files"], target)
                                row["snapshot"] = str(stage) if stage is not None else None
                            found.append(row)
                    finally:
                        os.close(child)
            finally:
                os.close(fd)
        return found
    except BaseException:
        if stage is not None:
            shutil.rmtree(stage)
        raise


if __name__ == "__main__":
    print(json.dumps(read(json.load(sys.stdin))))
