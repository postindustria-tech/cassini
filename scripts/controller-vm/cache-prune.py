#!/usr/bin/env python3
"""Use uv's cache lock to prune one owner's dependency cache."""

import argparse
import os
import pwd
import re
import stat
import subprocess
from pathlib import Path

CACHE_TAG = b"Signature: 8a477f597d28d172789f06886806bc55"
CACHE_BUCKET = re.compile(
    r"(archive|binaries|builds|flat-index|git|interpreter|osv|python|sdists|simple|wheels)-v[0-9]+"
)
CACHE_MARKERS = {".git", ".gitignore", ".lock", "CACHEDIR.TAG"}


def cache_for(uid: int, home: Path) -> Path:
    cache = home / ".cache" / "uv"
    if cache.resolve(strict=True) != cache:
        raise ValueError("cache path must be canonical and must not traverse symlinks")
    metadata = cache.stat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != uid:
        raise ValueError("expected an existing cache directory owned by the service user")
    # uv prunes unknown top-level entries and cached project environments.
    # Require a dedicated dependency cache with recognized buckets only.
    for entry in cache.iterdir():
        metadata = entry.lstat()
        if metadata.st_uid != uid:
            raise ValueError(f"cache entry is not owned by the service user: {entry.name}")
        if entry.name in CACHE_MARKERS and stat.S_ISREG(metadata.st_mode):
            continue
        if CACHE_BUCKET.fullmatch(entry.name) and stat.S_ISDIR(metadata.st_mode):
            continue
        raise ValueError(f"unexpected cache entry: {entry.name}")
    with (cache / "CACHEDIR.TAG").open("rb") as tag:
        if tag.readline(128).rstrip(b"\r\n") != CACHE_TAG:
            raise ValueError("invalid CACHEDIR.TAG")
    return cache


def prune(uv: Path, cache: Path, home: Path) -> None:
    if not uv.is_absolute():
        raise ValueError("the uv executable path must be absolute")
    subprocess.run(
        [uv, "--offline", "--no-config", "--cache-dir", cache, "cache", "prune"],
        check=True,
        cwd="/",
        env={"HOME": str(home), "PATH": os.defpath},
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("uv", type=Path)
    args = parser.parse_args()
    uid = os.geteuid()
    if uid == 0:
        parser.exit(1, "cache prune failed: run as the nonroot cache owner\n")
    try:
        home = Path(pwd.getpwuid(uid).pw_dir)
        prune(args.uv, cache_for(uid, home), home)
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as exc:
        parser.exit(1, f"cache prune failed: {exc}\n")


if __name__ == "__main__":
    main()
