"""One local fleet launcher per worktree, until the supervisor takes over.

The kernel lock is authority for liveness; the adjacent record only names
its owner. A crashed launcher leaves no live intent, even if its file stays.
Cloud worktree claims cover recovery of servers that launcher created.
"""

from __future__ import annotations

import fcntl
import json
import math
import os
import re
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path

from cassini import fsutil, launchstamp, model, runtime
from cassini.fleet import controller

_WORKER_FD = runtime.PREPARATION_FD_ENV
_WORKER_WID = runtime.PREPARATION_WID_ENV
_WORKER_ID = runtime.PREPARATION_ID_ENV
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")


@dataclass(frozen=True)
class PreparationResult:
    wid: str
    run_id: str
    host: str | None
    actual_run_id: str | None
    phase: str
    exit_code: int
    cause: str | None
    log_path: str
    started_at: float


class CancellationPending(RuntimeError):
    """Cancellation was requested, but the worker still owns preparation."""


def child_run_id(wid: str) -> str | None:
    """The ID whose kernel lock this internal preparation worker inherited."""
    return os.environ.get(_WORKER_ID) if os.environ.get(_WORKER_WID) == wid else None


@dataclass
class Pending:
    wid: str
    run_id: str
    host: str | None = None
    owned: bool = False
    worker: bool = False
    started_at: float = field(default_factory=time.time)
    lock_fd: int | None = field(default=None, repr=False)
    transferred: bool = field(default=False, repr=False)
    stopping: threading.Event = field(default_factory=threading.Event, repr=False)
    watcher: threading.Thread | None = field(default=None, repr=False, compare=False)

    @property
    def log_path(self) -> str:
        return str(_directory() / "logs" / (os.path.basename(self.run_id) + ".log"))

    def background(self, run_arguments: tuple[str, ...], *, fleet_wait_s: float) -> None:
        """Transfer this held lock and exact request identity to the fixed worker."""
        if not self.owned or self.worker or self.lock_fd is None:
            raise RuntimeError("only an owning launcher can start preparation")
        request = runtime.PreparationRequest(self.wid, self.run_id, run_arguments, fleet_wait_s)
        runtime.start_preparation(request, lock_fd=self.lock_fd, log_path=self.log_path)
        self.transferred = True

    def completed(self, actual_run_id: str, *, attached: bool = False) -> None:
        """A supervisor accepted the run, or this request attached to one."""
        self.stop_watching()
        _store_result(
            PreparationResult(
                self.wid,
                self.run_id,
                self.host,
                actual_run_id,
                "attached" if attached else "handed_off",
                0,
                None,
                self.log_path,
                self.started_at,
            )
        )

    def watch_cancellation(self) -> None:
        """Only the owning worker interrupts itself; callers never signal a PID."""
        if self.watcher is not None:
            return

        def watch() -> None:
            while not self.stopping.wait(0.05):
                if self.cancel_requested():
                    if self.stopping.is_set():
                        return
                    # The launch stamp is written at actual handoff. A late
                    # cancellation then belongs to normal supervisor kill.
                    if launchstamp.complete(self.wid, self.run_id) is None and not self.stopping.is_set():
                        runtime.interrupt_preparation()
                    return

        self.watcher = threading.Thread(target=watch, name="cassini-preparation-cancel", daemon=True)
        self.watcher.start()

    def stop_watching(self) -> None:
        """Drain any in-flight local probe before its owner releases the context."""
        self.stopping.set()
        watcher = self.watcher
        if watcher is not None and watcher.ident is not None and watcher is not threading.current_thread():
            watcher.join()

    def cancel_requested(self) -> bool:
        try:
            value = json.loads(_cancel_path(self.run_id).read_text())
            return value == {"wid": self.wid, "run_id": self.run_id, "started_at": self.started_at}
        except (OSError, ValueError):
            return False

    def placed(self, host: str) -> None:
        """Publish the machine this launcher is preparing, before waiting."""
        if self.owned:
            self.host = host
            _write(self)


def _directory() -> Path:
    return fsutil.cache_dir("fleet-launching")


def _write(pending: Pending) -> None:
    fsutil.write_atomically(
        _directory() / (os.path.basename(pending.wid) + ".json"),
        json.dumps(
            {"wid": pending.wid, "run_id": pending.run_id, "host": pending.host, "started_at": pending.started_at}
        ),
    )


def _read(wid: str) -> Pending | None:
    try:
        record = json.loads((_directory() / (os.path.basename(wid) + ".json")).read_text())
        if (
            not isinstance(record, dict)
            or record.get("wid") != wid
            or not isinstance(record.get("run_id"), str)
            or not record["run_id"]
            or (record.get("host") is not None and not isinstance(record["host"], str))
        ):
            return None
        started = record.get("started_at", 0)
        if not isinstance(started, (float, int)):
            return None
        return Pending(record["wid"], record["run_id"], record["host"], started_at=float(started))
    except (OSError, ValueError, KeyError, TypeError):
        return None


@contextmanager
def hold(wid: str, run_id: str, *, enabled: bool = True) -> Iterator[Pending | None]:
    """Own preparation, or yield the existing launcher's identity.

    Lock files are never replaced or removed: all contenders lock the same
    inode. Metadata is written atomically while that lock is held.
    """
    if not enabled:
        yield None
        return
    directory = _directory()
    directory.mkdir(parents=True, exist_ok=True)
    inherited = os.environ.get(_WORKER_FD) if os.environ.get(_WORKER_WID) == wid else None
    if inherited is not None:
        try:
            fd = int(inherited)
            pending = _read(wid)
            expected = (directory / (os.path.basename(wid) + ".lock")).stat()
            actual = os.fstat(fd)
            if (
                pending is None
                or pending.run_id != run_id
                or (actual.st_dev, actual.st_ino) != (expected.st_dev, expected.st_ino)
            ):
                raise ValueError("worker identity or lock does not match")
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (OSError, ValueError):
            raise RuntimeError("preparation worker could not adopt its original lock and run id") from None
        os.environ.pop(_WORKER_FD, None)
        os.environ.pop(_WORKER_WID, None)
        os.environ.pop(_WORKER_ID, None)
        pending.owned, pending.worker, pending.lock_fd = True, True, fd
        with os.fdopen(fd, "r+"):
            try:
                yield pending
            except BaseException as exc:
                _failed(pending, exc)
                raise
            finally:
                pending.stop_watching()
                (directory / (os.path.basename(wid) + ".json")).unlink(missing_ok=True)
        return
    lock_fd = os.open(directory / (os.path.basename(wid) + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(lock_fd, "r+") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A contender can arrive between the lock and metadata write.
            # Missing identity still refuses a duplicate, never invents one.
            yield _read(wid) or Pending(wid, "")
            return
        pending = Pending(wid, run_id, owned=True, lock_fd=lock.fileno())
        try:
            _write(pending)
            yield pending
        finally:
            pending.stop_watching()
            if not pending.transferred:
                (directory / (os.path.basename(wid) + ".json")).unlink(missing_ok=True)


def find(run_id: str | None = None, *, wid: str | None = None) -> Pending | None:
    """Find a live preparation by worktree or run id; stale files never count."""
    directory = _directory()
    if not directory.exists():
        return None
    matches = []
    for path in directory.glob("*.lock"):
        if wid is not None and path.stem != wid:
            continue
        with path.open("r+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pending = _read(path.stem)
                if pending is not None and (run_id is None or pending.run_id.startswith(run_id)):
                    matches.append(pending)
    if len(matches) > 1:
        raise model.AmbiguousRunKey(model.RunKey(wid or "", run_id), [p.run_id for p in matches])
    return matches[0] if matches else None


def _result_path(run_id: str) -> Path:
    return _directory() / "results" / (os.path.basename(run_id) + ".json")


def _store_result(result: PreparationResult) -> None:
    target = _result_path(result.run_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    fsutil.write_atomically(target, json.dumps(asdict(result)))


def worker_exited(wid: str, run_id: str, error: BaseException | None) -> None:
    """Record an unsuccessful preparation even if it failed before hold()."""
    if _result_path(run_id).exists():
        return  # completed() already recorded the exact supervisor identity.
    pending = _read(wid) or Pending(wid, run_id)
    _failed(pending, error)


def _failed(pending: Pending, error: BaseException | None) -> None:
    if _result_path(pending.run_id).exists():
        return
    code = getattr(error, "code", 2) if error is not None else 2
    if not isinstance(code, int) or code == 0:
        code = 2
    reason = f"preparation exited with code {code} before supervisor handoff; see {pending.log_path}"
    if error is not None and not isinstance(error, SystemExit) and str(error):
        reason = f"preparation failed: {error}; see {pending.log_path}"
    if pending.cancel_requested():
        reason = f"preparation canceled by cassini kill before supervisor handoff; see {pending.log_path}"
    print(reason, file=sys.stderr, flush=True)
    _store_result(
        PreparationResult(
            pending.wid,
            pending.run_id,
            pending.host,
            None,
            "failed",
            code,
            reason,
            pending.log_path,
            pending.started_at,
        )
    )


def result(run_id: str | None = None, *, wid: str | None = None) -> PreparationResult | None:
    """A completed worker's outcome; live preparations remain pending.

    A request that attached elsewhere keeps its original identity as an alias
    of the supervisor's actual run. Failures are terminal preparation facts,
    never a test verdict inferred from a missing process.
    """
    directory = _directory() / "results"
    if not directory.exists():
        return None
    matches = []
    for path in directory.glob("*.json"):
        try:
            raw = json.loads(path.read_text())
            got = PreparationResult(**raw)
            if (
                not isinstance(got.wid, str)
                or not _IDENTIFIER.fullmatch(got.wid)
                or not isinstance(got.run_id, str)
                or not _IDENTIFIER.fullmatch(got.run_id)
                or path.stem != got.run_id
                or (got.host is not None and not isinstance(got.host, str))
                or (got.actual_run_id is not None and not isinstance(got.actual_run_id, str))
                or (got.actual_run_id is not None and not _IDENTIFIER.fullmatch(got.actual_run_id))
                or (got.cause is not None and not isinstance(got.cause, str))
                or not isinstance(got.log_path, str)
                or got.phase not in {"handed_off", "attached", "failed"}
                or not isinstance(got.started_at, (int, float))
                or isinstance(got.started_at, bool)
                or not math.isfinite(got.started_at)
                or not isinstance(got.exit_code, int)
                or isinstance(got.exit_code, bool)
                or (got.phase == "failed" and (got.actual_run_id is not None or got.exit_code == 0))
                or (got.phase != "failed" and (not got.actual_run_id or got.exit_code != 0))
            ):
                continue
            if got.host is not None:
                controller.validate_target(got.host)
        except (OSError, ValueError, TypeError):
            continue
        if (wid is None or got.wid == wid) and (run_id is None or got.run_id.startswith(run_id)):
            if find(got.run_id, wid=got.wid) is None:
                matches.append(got)
    if run_id is not None and len(matches) > 1:
        raise model.AmbiguousRunKey(model.RunKey(wid or "", run_id), [r.run_id for r in matches])
    return max(matches, key=lambda r: r.started_at, default=None)


def _cancel_path(run_id: str) -> Path:
    return _directory() / "cancel" / (os.path.basename(run_id) + ".json")


def cancel(run_id: str | None = None, *, wid: str | None = None, timeout_s: float = 5.0) -> Pending | None:
    """Request exact local cancellation and wait for ownership to end.

    An actual handoff wins a race and returns None, so the caller uses its
    normal run kill. A worker still cleaning up raises CancellationPending;
    merely writing the request is not a successful kill.
    """
    pending = find(run_id, wid=wid)
    if pending is None or launchstamp.complete(pending.wid, pending.run_id) is not None:
        return None
    target = _cancel_path(pending.run_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    fsutil.write_atomically(
        target, json.dumps({"wid": pending.wid, "run_id": pending.run_id, "started_at": pending.started_at})
    )
    until = time.monotonic() + timeout_s
    while find(pending.run_id, wid=pending.wid) is not None:
        if launchstamp.complete(pending.wid, pending.run_id) is not None:
            return None
        if time.monotonic() >= until:
            raise CancellationPending(
                f"cancellation requested for {pending.run_id}, but preparation is still cleaning up; "
                "check cassini status"
            )
        time.sleep(0.02)
    completed = result(pending.run_id, wid=pending.wid)
    if completed is not None and completed.phase in {"handed_off", "attached"}:
        return None
    return pending
