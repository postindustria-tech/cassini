"""Durable controller observations, independent of provider metadata writers.

The exact provider resource identity keys both its record and its short lock.
Only a complete applying-controller observation updates this store. Locks
never span workload probes, copies, snapshot waits or the main reconcile lock.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from cassini import fsutil
from cassini.fleet import policy
from cassini.fleet.domain import CloudServer, Pool
from cassini.fleet.ports import ControlBusy, ControllerObservation


class _Observation:
    def __init__(self, path: Path, identity: dict[str, str]):
        self.path, self.identity = path, identity

    def read(self) -> str | None:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise OSError("controller observation is not a regular file")
            raw = handle.read(4097)
        try:
            value = json.loads(raw) if len(raw) <= 4096 else None
        except (ValueError, UnicodeError):
            return None
        if not isinstance(value, dict) or value.get("schema") != 1 or value.get("identity") != self.identity:
            return None
        stamp = value.get("observed_at")
        return stamp if isinstance(stamp, str) else None

    def renew(self, observed_at: datetime) -> None:
        stamp = policy.later_stamp(self.read(), policy.stamp_label(observed_at), observed_at)
        record = {"schema": 1, "identity": self.identity, "observed_at": stamp}
        fsutil.write_atomically(self.path, json.dumps(record) + "\n", fsync=True)
        fd = os.open(self.path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


class FileControllerObservations:
    def __init__(self, root: Path | None = None):
        self.root = (
            root
            if root is not None
            else Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
            / "cassini/controller-observations"
        )

    def _record(self, pool: Pool, server: CloudServer) -> _Observation:
        identity = {
            "provider": pool.provider.value,
            "pool": pool.name,
            "id": server.id,
            "created_at": server.created_at.astimezone(timezone.utc).isoformat(),
        }
        key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
        return _Observation(self.root / (key + ".json"), identity)

    def read(self, pool: Pool, server: CloudServer) -> str | None:
        # Atomic records allow a nonmutating plan without creating lock files.
        return self._record(pool, server).read()

    @contextmanager
    def hold(self, pool: Pool, server: CloudServer) -> Iterator[ControllerObservation]:
        record = self._record(pool, server)
        self.root.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd = os.open(record.path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError("controller observation lock is not a regular file")
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ControlBusy(f"controller observation for {server.name} is being published or reaped") from exc
            yield record
        finally:
            os.close(fd)
