"""The fleet's transition journal: append-only JSONL on the machine that writes it (cassini-2i57.23).

docs/architecture/fleet-state.md, "Tracing". One JSON object per line, in
`~/.local/state/cassini/fleet-journal.jsonl` ($XDG_STATE_HOME when it is
set, `$CASSINI_FLEET_JOURNAL` in its place for a test). The controller's
journal holds every change its looks observed and recorded, a client's the
lines of its own placements and creates. A line never holds user data or a
credential.

This is the one module that appends to the journal
(tests/test_guards_fleet_one_journal_writer.py): ports.Journal over the
file, which fleet/context.py builds once per command. Each append holds an
exclusive flock on the file and writes whole lines opened for append, so two
commands on one machine, a cron reconcile and a kill, interleave lines and
never bytes. It stamps each line with the writer's clock to the second and
the host, beside the command the caller names. Reading never raises for a
line it cannot parse: it skips it, and says how many it skipped.

Rotation (cassini-2i57.36, the page's `carried` lines). Past MAX_BYTES, or
MAX_AGE after its first line, the journal starts its next file with the
lines its caller's `carry` makes of every line the current one holds
(transitions.Look.carry: one `carried` line per open resource), and keeps
the current one beside it, `fleet-journal.<UTC time>.jsonl`. Only
`cassini fleet reconcile --apply` rotates, after its look's append: its
looks are the ones that record arrivals and ends. Every applying reconcile,
manual or scheduled, holds reconciling() from before its first reading to
its last mutation (cassini-2i57.46). That lock lives beside this journal,
separate from its append/rotation lock and cron's external flock, and is
never replaced or removed. No old journal file is removed.

No line is lost to a rotation, whoever appends while it runs (a kill on the
controller beside cron's reconcile):

- The rotation holds the same exclusive lock an append takes, on the file
  at the path, from before it reads the lines it carries until the next
  file stands at the path. An append made before it took the lock is in
  the lines it reads, so in the old file and in what it carries.
- The next file replaces the old one in one rename (os.replace), so the
  path names a complete file at every instant: the old one, or the next
  one with every carried line. A reader, which takes no lock, reads one or
  the other whole. Renaming the old file away first would leave the path
  empty for an instant, and an append that created a file there would then
  be overwritten.
- An append that opened the old file and waited on its lock while the
  rotation ran finds, once it holds the lock, that the file it holds is no
  longer the one at the path (another device or inode), lets it go, and
  appends to the file now there, after the carried lines.

A rotation by size is made only when the carried lines are under half the
file: a journal that is mostly open state would not shrink, and would
rotate at every look. The age bound still rotates it.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import socket
import stat
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import IO, Any

from cassini.fleet import controller
from cassini.fleet.billing import MAX_ENVELOPE_BYTES
from cassini.fleet.ports import ReconcileBusy

JOURNAL_ENV = "CASSINI_FLEET_JOURNAL"
FILE_NAME = "fleet-journal.jsonl"
# The bounds past which reconcile starts the next file (cassini-2i57.36). A
# look reads the whole file every two minutes (scripts/fleet-cron.sh), and 4
# MiB is a few thousand lines that parse in tens of milliseconds.
MAX_BYTES = 4 * 1024 * 1024
MAX_AGE = timedelta(days=30)
# How many times an append or a rotation opens the file again because a
# rotation replaced it while it waited for the lock.
_TRIES = 10

# What a rotation's caller makes of the old file's lines: the lines the next
# file starts with.
Carry = Callable[[tuple[dict[str, Any], ...]], Iterable[Mapping[str, Any]]]


def controller_lines(host: str, *, server: str, pool: str, wid: str, run_id: str) -> tuple[dict[str, Any], ...]:
    """Read one server's exact run evidence, including rotated controller journals.

    The remote script only transports records; transitions owns their
    meaning. It uses the standard library, so recovery does not depend on
    the controller having the client's cassini version installed.
    """
    query = {"server": server, "pool": pool, "wid": wid, "run_id": run_id}
    done = controller.read_journal(host, query)
    if done.returncode:
        detail = done.stderr.strip().splitlines()
        raise controller.ControllerError(
            f"controller {host} journal could not be read: {detail[-1] if detail else f'exit {done.returncode}'}"
        )
    try:
        payload = json.loads(done.stdout)
        records = payload["lines"]
        if (
            not isinstance(payload, dict)
            or not isinstance(records, list)
            or not all(isinstance(r, dict) for r in records)
        ):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise controller.ControllerError(f"controller {host} journal reader returned invalid records") from None
    return tuple(records)


_CONTROLLER_READER = r"""
import json
import os
import pathlib
import re
import sys


def main() -> None:
    query = json.load(sys.stdin)
    given = os.environ.get("CASSINI_FLEET_JOURNAL")
    state = pathlib.Path(os.environ.get("XDG_STATE_HOME") or pathlib.Path.home() / ".local" / "state")
    configured = pathlib.Path(given) if given else state / "cassini" / "fleet-journal.jsonl"
    current = configured.resolve()
    # Apply locks/writes/rotation use the canonical target. Earlier versions
    # kept rotations beside the configured alias, so retain that history too.
    # For the same timestamp, the legacy namespace precedes canonical rotation;
    # within either namespace same-second suffixes remain numeric, not lexical.
    rotated = []
    for namespace, base in enumerate(dict.fromkeys((configured, current))):
        pattern = re.compile(re.escape(base.stem) + r"\.(\d{8}T\d{6}Z)(?:-(\d+))?" + re.escape(base.suffix))
        for path in base.parent.glob(base.stem + ".*" + base.suffix):
            matched = pattern.fullmatch(path.name)
            if matched:
                rotated.append((matched.group(1), namespace, int(matched.group(2) or 1), path))
    paths = []
    seen = set()
    has_current = current.exists()
    if has_current:
        stat = current.stat()
        seen.add((stat.st_dev, stat.st_ino))
    for _, _, _, path in sorted(rotated):
        stat = path.stat()
        identity = (stat.st_dev, stat.st_ino)
        if identity not in seen:
            seen.add(identity)
            paths.append(path)
    if has_current:
        paths.append(current)
    if not paths:
        raise SystemExit("no fleet journal exists at " + str(current))
    found = []
    for path in paths:
        with path.open(encoding="utf-8", errors="replace") as handle:
            for raw in handle:
                try:
                    line = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(line, dict):
                    continue
                if line.get("server") != query["server"] or line.get("pool") != query["pool"]:
                    continue
                if line.get("run_id") not in (None, query["run_id"]) or line.get("wid") not in (None, query["wid"]):
                    continue
                found.append(line)
    print(json.dumps({"lines": found}))


if __name__ == "__main__":
    main()
"""


def journal_path() -> Path:
    """`$CASSINI_FLEET_JOURNAL`, else `$XDG_STATE_HOME/cassini/` or
    `~/.local/state/cassini/` with FILE_NAME, where the cron logs already go
    (scripts/fleet-cron.sh)."""
    given = os.environ.get(JOURNAL_ENV)
    if given:
        return Path(given)
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return Path(base) / "cassini" / FILE_NAME


def _at_path(handle: IO[bytes], path: Path) -> bool:
    """Whether the file `handle` holds is still the one at `path`: a
    rotation replaces it under the lock (the module docstring)."""
    try:
        there = os.stat(path)
    except FileNotFoundError:
        return False
    held = os.fstat(handle.fileno())
    return (held.st_dev, held.st_ino) == (there.st_dev, there.st_ino)


def _parsed(data: bytes) -> tuple[tuple[dict[str, Any], ...], int]:
    """Every line of `data` that is a JSON object, oldest first, and how many
    were not."""
    read: list[dict[str, Any]] = []
    skipped = 0
    for raw in data.decode("utf-8").splitlines():
        try:
            line = json.loads(raw)
        except json.JSONDecodeError:
            skipped += 1
            continue
        if isinstance(line, dict):
            read.append(line)
        else:
            skipped += 1
    return tuple(read), skipped


def _first_at(raw: bytes) -> datetime | None:
    """The `at` of a journal's first line, or None when it names none."""
    try:
        line = json.loads(raw)
        when = datetime.fromisoformat(line["at"])
    except (ValueError, TypeError, KeyError):
        return None
    return when if when.tzinfo is not None else None


def _reconcile_target(path: Path) -> Path:
    """Resolve journal aliases, tolerating missing components but no other lookup error."""
    allow_missing = getattr(os.path, "ALLOW_MISSING", None)
    if allow_missing is not None:
        return Path(os.path.realpath(path, strict=allow_missing))

    # Compatibility for older Python without realpath(ALLOW_MISSING).
    # Non-strict resolve suppresses more than ENOENT, and can normalize a
    # cyclic link out of the path before a later stat could find it.
    active: set[Path] = set()

    def resolve(current: Path) -> Path:
        target = Path(current.anchor)
        for part in current.parts[1:]:
            if part == "..":
                try:
                    mode = target.stat().st_mode
                except FileNotFoundError:
                    pass
                else:
                    if not stat.S_ISDIR(mode):
                        raise NotADirectoryError(errno.ENOTDIR, os.strerror(errno.ENOTDIR), str(target))
                target = target.parent
                continue
            child = target / part
            try:
                mode = child.lstat().st_mode
            except FileNotFoundError:
                target = child
                continue
            if stat.S_ISLNK(mode):
                if child in active:
                    raise OSError(errno.ELOOP, os.strerror(errno.ELOOP), str(child))
                link = child.readlink()
                active.add(child)
                try:
                    target = resolve(link if link.is_absolute() else child.parent / link)
                finally:
                    active.remove(child)
            else:
                target = child
        return target

    try:
        return resolve(path.absolute())
    except RecursionError as exc:
        raise OSError(errno.ELOOP, "too many nested journal symlinks", str(path)) from exc


class JsonlJournal:
    """`ports.Journal` over one JSONL file."""

    def __init__(self, path: Path | None = None, *, wait_for_lock: bool = True) -> None:
        self.path = path if path is not None else journal_path()
        self.skipped = 0
        self.wait_for_lock = wait_for_lock

    @contextmanager
    def reconciling(self) -> Iterator[None]:
        """One applying reconcile per configured journal (cassini-2i57.46).

        Resolve aliases to the same journal before naming its lock. Keep
        the lock file: unlinking it lets two processes lock different
        inodes at the same path. Neither rotation's replaced journal inode
        nor cron's already-held fleet-reconcile.lock can serve this role.
        Closing the descriptor releases the lock, including on exceptions;
        process death releases it too. Python opens it close-on-exec.
        """
        # Use the resolved target for rotation too: replacing a configured
        # symlink itself would change the next reconcile's lock identity.
        self.path = _reconcile_target(self.path)
        path = self.path.with_name(self.path.name + ".reconcile.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ReconcileBusy(
                    f"another fleet reconcile --apply holds {path}; nothing done, retry later"
                ) from None
            yield

    def _text(self, lines: Iterable[Mapping[str, Any]], at: datetime) -> str:
        """`lines`, each stamped `at` and its `writer` prefixed with this
        host's name, one JSON object per line."""
        stamp = at.isoformat(timespec="seconds")
        host = socket.gethostname()
        return "".join(
            json.dumps({**line, "at": stamp, "writer": f"{host} {line.get('writer') or 'cassini'}"}, sort_keys=False)
            + "\n"
            for line in lines
        )

    def append(self, lines: Iterable[Mapping[str, Any]]) -> None:
        """Append `lines`, each stamped `at` now and its `writer` prefixed
        with this host's name, under an exclusive lock, to the file at the
        path once the lock is held (the module docstring). Raises OSError
        when the file cannot be written."""
        text = self._text(lines, datetime.now(timezone.utc))
        if not text:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(_TRIES):
            with open(self.path, "ab+") as handle:
                # The independent resource reaper reports a busy audit log
                # instead of waiting behind a stuck main-journal rotation.
                fcntl.flock(handle, fcntl.LOCK_EX | (0 if self.wait_for_lock else fcntl.LOCK_NB))
                if not _at_path(handle, self.path):
                    # A rotation replaced the file while this append waited
                    # for its lock: append to the one at the path now.
                    continue
                # A write cut short by a crash leaves a line with no newline:
                # start on a line of our own, so this append is not glued onto
                # it and lost with it.
                if handle.seek(0, os.SEEK_END) > 0:
                    handle.seek(-1, os.SEEK_END)
                    if handle.read(1) != b"\n":
                        text = "\n" + text
                handle.write(text.encode("utf-8"))
                handle.flush()
                return
        raise OSError(f"{self.path} was replaced {_TRIES} times while an append waited for it")

    def lines(self) -> tuple[dict[str, Any], ...]:
        """Every line, oldest first; none when the file is not there. A line
        that is not a JSON object is skipped and counted in `skipped`.
        Raises OSError when the file is there and cannot be read."""
        try:
            data = self.path.read_bytes()
        except FileNotFoundError:
            return ()
        read, skipped = _parsed(data)
        self.skipped += skipped
        return read

    def history(self) -> tuple[dict[str, Any], ...]:
        """All canonical/legacy rotations and current bytes, stable or failed.

        Event meaning and carry deduplication belong to transitions alone.
        """
        from cassini.fleet.journal_history import read_history

        records, skipped = read_history(self.path)
        self.skipped += skipped
        return records

    def append_billing_set(self, line: Mapping[str, Any]) -> None:
        """Validate complete serialized size before the sole append path.

        Existing append/rotation mechanics remain unchanged. A torn JSONL
        tail is unparseable, so it cannot become a partial charge set.
        """
        encoded = self._text((line,), datetime.now(timezone.utc)).encode("utf-8")
        if len(encoded) > MAX_ENVELOPE_BYTES:
            raise OSError("billing charge-set envelope exceeds4MiB bound")
        self.append((line,))

    def rotate(self, carry: Carry, now: datetime | None = None) -> str | None:
        """Past MAX_BYTES, or MAX_AGE after its first line, start the next
        file with what `carry` makes of every line this one holds, and keep
        this one beside it (the module docstring). `now` is the clock the
        age is read at and the carried lines are stamped with, the wall
        clock when None. None when the journal is inside its bounds, is not
        there, or was rotated; else why it could not be, the journal then as
        it was. Never raises."""
        if now is None:
            now = datetime.now(timezone.utc)
        try:
            for _ in range(_TRIES):
                try:
                    handle = open(self.path, "rb")
                except FileNotFoundError:
                    return None
                with handle:
                    fcntl.flock(handle, fcntl.LOCK_EX)
                    if _at_path(handle, self.path):
                        self._rotate(handle, carry, now)
                        return None
            return f"the journal could not be rotated: {self.path} was replaced {_TRIES} times while it waited"
        except Exception as exc:  # noqa: BLE001 -- the old file stands as it was, and the command says why
            return f"the journal could not be rotated, so it goes on growing: {type(exc).__name__}: {exc}"

    def _rotate(self, handle: IO[bytes], carry: Carry, now: datetime) -> None:
        """The rotation itself, under the lock on `handle`, the file at the
        path, when it is past a bound at `now`."""
        size = os.fstat(handle.fileno()).st_size
        first = _first_at(handle.readline())
        aged = first is not None and now - first >= MAX_AGE
        if size < MAX_BYTES and not aged:
            return
        handle.seek(0)
        data = handle.read()
        read, _ = _parsed(data)
        carried = self._text(carry(read), now).encode("utf-8")
        if not aged and 2 * len(carried) >= len(data):
            return
        kept = self._keep(data, now)
        upcoming = self.path.with_name(self.path.name + ".next")
        try:
            with open(upcoming, "wb") as out:
                out.write(carried)
                out.flush()
                os.fsync(out.fileno())
            os.replace(upcoming, self.path)
        except BaseException:
            upcoming.unlink(missing_ok=True)
            kept.unlink(missing_ok=True)
            raise
        _synced(self.path.parent)

    def _keep(self, data: bytes, at: datetime) -> Path:
        """Write the old file's bytes beside it, under a name of its own:
        `fleet-journal.<UTC time>.jsonl`, with `-2`, `-3` and so on after
        the time for another rotation in the same second."""
        stamp = at.strftime("%Y%m%dT%H%M%SZ")
        for n in range(1, 100):
            suffix = stamp if n == 1 else f"{stamp}-{n}"
            kept = self.path.with_name(f"{self.path.stem}.{suffix}{self.path.suffix}")
            try:
                out = open(kept, "xb")
            except FileExistsError:
                continue
            try:
                with out:
                    out.write(data)
                    out.flush()
                    os.fsync(out.fileno())
            except BaseException:
                kept.unlink(missing_ok=True)
                raise
            return kept
        raise FileExistsError(f"every name for the old journal beside {self.path} is taken")


def _synced(directory: Path) -> None:
    """Flush a directory's entries, so the rename survives a crash."""
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
