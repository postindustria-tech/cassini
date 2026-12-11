"""Writing a file so a reader sees it whole, and where this machine keeps
its caches (cassini-2i57.18).

`write_atomically` is the one atomic write in the package: a temporary file
in the target's own directory (`tempfile.mkstemp`'s own name, so two writers
never share one, and its 0600, so no reader but the writer's identity sees
the content mid-flight), then one `os.replace`, which a reader meets as the
old file or the new, never half of either. The review's DRY-17: archive
records, the ssh configuration, the server-number ledger, the launch
stamps, the identity files and the manifest each grew a copy of the dance,
and one of them would drift -- a copy that forgot the unlink-on-failure
left a temp file behind, one that forgot `fsync` could publish a file the
machine's last word had not reached, one that left mkstemp's 0600 on a file
several identities must read. The kwargs are the honest differences between
the copies, each named at its call site.

`cassini/slots.py` keeps its own copy, deliberately: it is piped to a box
and runs there alone (cassini-ry7g), so it cannot import this module. A
guard holds the shape to these two files
(tests/test_guards_one_atomic_write.py).

`cache_dir` is the one XDG cache base: `$XDG_CACHE_HOME/cassini/<name>`, or
`~/.cache/cassini/<name>`, the convention this machine's own cassini state
has always spelled out inline (DRY-17 again: launchstamp's stamps, the
fleet's server-number ledger, the source mirror, the results ledger, the
orchestrator locks and the source cache each held a line of it).

`staging_dir` is the one transient copy-aside: `$TMPDIR`'s own private
directory, gone again when its block ends. A caller copies into it what it
is about to check and then hand on, so what it hands on is frozen: the
file it copied from may be rewritten under it by its own owner while the
copy travels (the source cache resets itself on every reader, and a bake
ships a tree whose fingerprint it has already staked), and the copy must
still be the tree that was checked (cassini-2i57.19).
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path


def write_atomically(path: Path | str, content: str | bytes, *, fsync: bool = False, mode: int | None = None) -> None:
    """Write `content` to `path` so a reader sees the old file or the new
    one, whole: a temporary file in `path`'s own directory, then one
    `os.replace`.

    `fsync` flushes and syncs the temporary file before the replace, for a
    record whose loss a crash must not silently undo. `mode` chmods the
    temporary file before the replace, for a file other identities must
    read (mkstemp's own 0600 is kept when None). The temporary file is
    unlinked, best-effort, when the write fails, so nothing but the target
    name is left behind. Raises whatever the write raised."""
    target = Path(path)
    fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "wb" if isinstance(content, bytes) else "w") as handle:
            handle.write(content)
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            Path(tmp).unlink(missing_ok=True)
        raise


def cache_dir(name: str) -> Path:
    """This machine's cache directory for `name`:
    `$XDG_CACHE_HOME/cassini/<name>`, or `~/.cache/cassini/<name>`. A cache:
    removing it costs re-computation, never correctness, so every caller
    must be able to rebuild what it holds."""
    given = os.environ.get("XDG_CACHE_HOME")
    base = Path(given) if given else Path(os.path.expanduser("~"), ".cache")
    return base / "cassini" / name


@contextlib.contextmanager
def staging_dir(name: str) -> Iterator[Path]:
    """A private directory under `$TMPDIR` for `name` to fill with a copy
    it is about to check and hand on, removed again — best-effort, on the
    exception too — when the block ends. `tempfile.mkdtemp`'s own name, so
    two stagings never share one directory.

    Raises nothing it does not raise itself; a copy made into it is the
    caller's own."""
    hold = tempfile.mkdtemp(prefix=f"cassini-{name}-")
    try:
        yield Path(hold)
    finally:
        shutil.rmtree(hold, ignore_errors=True)


__all__ = ["cache_dir", "staging_dir", "write_atomically"]
