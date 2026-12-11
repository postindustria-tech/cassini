"""cassini-7d5r.1's subscriber: docker events beside cassini's own poll, in one log.

A throwaway spike, not part of the cassini package. It runs on a box beside
normal operation for several days and writes one log holding both sides of
the comparison the bead asks for: every container and network event the
daemon publishes, verbatim with its receive time, and every `--interval`
seconds the poll cassini's status commands take (`state.list_runs()` through
an `Observer`, the box's own cassini, not a copy of the poll). `report.py`
beside it turns the log into the verdict's numbers. An earlier run recorded
only the events side and could not be scored (cassini-7d5r.1's notes).

## What it asks Docker, and why not the label the bead names

`docker events --filter type=container --filter type=network` with an
allow-list of lifecycle actions, and no label filter. Docker ANDs label
filters, so `label=cassini.owner=cassini` drops every compose container (they
carry compose's labels, not ours), and a network event carries only the
network's name and type, so a label filter drops every one. Docker cannot
negate a filter, so exec and health events, which a healthcheck emits every
few seconds, are kept out by listing the actions that are wanted. Pinned at
moby docker-v29.7.2 (6a43e3d5afddf4111da0f864bbc7cae5d7e95001), the boxes'
version: daemon/internal/filters/parse.go `MatchKVList`, daemon/events.go
`LogNetworkEventWithAttributes`.

The daemon gives each listener 100 ms to take an event and then skips it
(daemon/events/events.go `PublishMessage`), so the pipe is drained at once,
and `--since` replays only what its 256-event buffer still holds, so the
report counts every reconnect as a gap whatever the replay recovered.

It only reads: `docker events` and the poll, nothing else on the daemon. It
writes only its own log, rotated at `--max-bytes` with `--keep` old files, so
the log never exceeds (keep + 1) x max-bytes.

## Deploy (as sacirunner, on each box)

It must run on the box whose events it records, so the poll runs there too:
it refuses to start (exit 2) unless cassini resolves the box as local, which
the unit below arranges the way the box's reap cron does (CASSINI_LOCAL=1 and
the rootless socket). It runs under the box's own cassini, the uv tool install
of ~/cassini that every run's `push_box_copy()` keeps current:

    box=worker-a-vm        # then worker-vm
    ssh $box 'mkdir -p ~/cassini-diag/7d5r ~/.config/systemd/user'
    scp scripts/events_spike/subscriber.py scripts/events_spike/report.py $box:cassini-diag/7d5r/
    scp scripts/events_spike/cassini-events-spike.service $box:.config/systemd/user/
    ssh $box 'systemctl --user daemon-reload && systemctl --user enable --now cassini-events-spike'

`journalctl --user -u cassini-events-spike` holds only what it prints when it
fails; the data is in ~/cassini-diag/7d5r/events-spike.jsonl and its rotated
siblings.

## Read

    ssh $box '~/.local/share/uv/tools/cassini/bin/python ~/cassini-diag/7d5r/report.py \\
        ~/cassini-diag/7d5r/events-spike.jsonl'

or pull the directory and run `uv run python -m scripts.events_spike.report
<log> [<log> ...]` from the repository. See report.py.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from cassini import daemon, model, runtime, state

FORMAT = 1
# The exit status of a start refused off the box. The unit does not restart it:
# the cause is the environment, and a restart loop would only repeat it.
REFUSED = 2

# Record kinds, the `t` of every line.
HELLO = "hello"
BYE = "bye"
EVENT = "event"
UNPARSED = "unparsed"
STREAM_OPEN = "stream_open"
STREAM_CLOSED = "stream_closed"
POLL = "poll"

TYPES = ("container", "network")
ACTIONS = (
    "create",
    "start",
    "restart",
    "die",
    "kill",
    "oom",
    "stop",
    "pause",
    "unpause",
    "destroy",
    "rename",
    "update",
    "connect",
    "disconnect",
)

DEFAULT_LOG = Path.home() / "cassini-diag" / "7d5r" / "events-spike.jsonl"
# A stream that is still running after this long, or that printed a line,
# reached the daemon; one that exited sooner never connected. The CLI prints
# nothing when it connects, so time is the only signal. A refused connect
# ends it in about 35 ms (measured on this Mac against a dead address); 5 s
# leaves a box under memory pressure room to be slow about failing.
CONFIRM_AFTER_S = 5.0
_TEXT_LIMIT = 2000
# How far back from the end of a log the last event is looked for at start.
_TAIL_BYTES = 1 << 20


def since_arg(ns: int) -> str:
    """`docker events --since` in seconds.nanoseconds, the form the CLI passes through."""
    return f"{ns // 1_000_000_000}.{ns % 1_000_000_000:09d}"


def events_argv(since_ns: int) -> list[str]:
    argv = ["docker", "events", "--since", since_arg(since_ns), "--format", "{{json .}}"]
    for kind in TYPES:
        argv += ["--filter", f"type={kind}"]
    for action in ACTIONS:
        argv += ["--filter", f"event={action}"]
    return argv


def _rotated(base: Path, n: int) -> Path:
    return base.with_name(f"{base.name}.{n}")


def log_files(base: Path) -> list[Path]:
    """The log and its rotated siblings, oldest first: base.N .. base.1, base."""
    base = Path(base)
    numbered = []
    for path in base.parent.glob(f"{base.name}.*"):
        suffix = path.name[len(base.name) + 1 :]
        if suffix.isdigit():
            numbered.append((int(suffix), path))
    files = [path for _, path in sorted(numbered, reverse=True)]
    if base.exists():
        files.append(base)
    return files


class LogWriter:
    """Append-only JSON lines, rotated by size, safe to share between threads.

    The JSON is built outside the lock, so the events reader never waits on a
    poll's serialisation. A writer that opens a file ending mid-line (its
    predecessor was killed while writing) starts a new line first, so one torn
    record does not take the next one with it.
    """

    def __init__(self, base: Path, *, max_bytes: int, keep: int, clock: Callable[[], int] = time.time_ns) -> None:
        self.base = Path(base)
        self.max_bytes = max_bytes
        self.keep = keep
        self.clock = clock
        self._lock = threading.Lock()
        self.base.parent.mkdir(parents=True, exist_ok=True)
        self._open()

    def _open(self) -> None:
        size = self.base.stat().st_size if self.base.exists() else 0
        self._file = self.base.open("a", encoding="utf-8")
        self._size = size
        if size and not self._ends_with_newline():
            self._file.write("\n")
            self._file.flush()
            self._size += 1

    def _ends_with_newline(self) -> bool:
        with self.base.open("rb") as raw:
            raw.seek(-1, os.SEEK_END)
            return raw.read(1) == b"\n"

    def write(self, kind: str, *, at_ns: int | None = None, **fields: Any) -> None:
        record = {"t": kind, "at_ns": self.clock() if at_ns is None else at_ns, **fields}
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"), default=str) + "\n"
        size = len(line.encode("utf-8"))
        with self._lock:
            if self._size and self._size + size > self.max_bytes:
                self._rotate_locked()
            self._file.write(line)
            self._file.flush()
            self._size += size

    def rotate(self) -> None:
        with self._lock:
            self._rotate_locked()

    def _rotate_locked(self) -> None:
        self._file.close()
        _rotated(self.base, self.keep).unlink(missing_ok=True)
        for n in range(self.keep - 1, 0, -1):
            if _rotated(self.base, n).exists():
                _rotated(self.base, n).rename(_rotated(self.base, n + 1))
        if self.base.exists():
            self.base.rename(_rotated(self.base, 1))
        self._open()

    def close(self) -> None:
        with self._lock:
            self._file.close()


def event_record(line: str, *, spawned_ns: int) -> tuple[str, dict[str, Any]]:
    """One line `docker events` printed, as the record kind and fields to write.

    The event is kept whole; reading meaning into it is the report's job, so a
    shape this code did not expect is still in the log. `replayed` marks an
    event older than the stream that delivered it, which `--since` sent from
    the daemon's buffer.
    """
    text = line.rstrip("\r\n")
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return UNPARSED, {"raw": text[:_TEXT_LIMIT]}
    stamp = payload.get("timeNano")
    return EVENT, {"event": payload, "replayed": isinstance(stamp, int) and stamp < spawned_ns}


def _iso(when: datetime | None) -> str | None:
    return None if when is None else when.isoformat()


def _row(run_key: str, o: model.Observation) -> dict[str, Any]:
    said = o.cassini
    return {
        "id": o.short_id,
        "run": run_key,
        "running": o.running,
        "started_at": _iso(o.started_at),
        "finished_at": _iso(o.finished_at),
        "exit_code": o.exit_code,
        "role": said.role.value if said.role else None,
        "wid": said.wid,
        "run_id": said.run_id,
        "kind": said.kind.value if said.kind else None,
        "service": o.compose_service or None,
    }


def poll_record(status: model.PollStatus) -> dict[str, Any]:
    """The poll's own verdicts and every container it attributed to a run."""
    return {
        "observed_at": str(status.observed_at.info.get("SystemTime", "")),
        "reachable": status.reachable.value,
        "complete": status.poll_complete.value,
        "census": status.container_census,
        "containers": [_row(key, o) for key, run in sorted(status.runs.items()) for o in run.containers],
    }


def poll_once(observer: daemon.Observer, *, clock: Callable[[], int] = time.time_ns) -> dict[str, Any]:
    """One status poll, timed on this box's clock. A poll that raised is a
    reading too: its error is the record, never an empty box."""
    started = clock()
    try:
        fields = poll_record(state.list_runs(observer))
    except Exception as exc:
        fields = {"error": f"{type(exc).__name__}: {exc}"[:_TEXT_LIMIT]}
    return {"t_start_ns": started, "t_end_ns": clock(), **fields}


class Poller:
    """Polls every `interval` seconds, each poll in its own thread, at most one
    outstanding. `run_remote()` puts no overall bound on the poll, so a poll
    that does not answer within `timeout` is recorded as timed out; while it
    still runs, a tick is recorded as skipped, and its answer, if it comes, is
    written marked abandoned."""

    def __init__(
        self,
        observer: daemon.Observer,
        writer: LogWriter,
        *,
        interval: float,
        timeout: float,
        stop: threading.Event,
        clock: Callable[[], int] = time.time_ns,
    ) -> None:
        self.observer = observer
        self.writer = writer
        self.interval = interval
        self.timeout = timeout
        self.stop = stop
        self.clock = clock
        self._outstanding: threading.Thread | None = None

    def tick(self) -> None:
        if self._outstanding is not None and self._outstanding.is_alive():
            now = self.clock()
            self.writer.write(
                POLL, t_start_ns=now, t_end_ns=now, skipped=True, error="skipped: the previous poll has not returned"
            )
            return
        guard = threading.Lock()
        outcome = {"done": False, "abandoned": False}

        def work() -> None:
            record = poll_once(self.observer, clock=self.clock)
            with guard:
                if outcome["abandoned"]:
                    record["abandoned"] = True
                self.writer.write(POLL, **record)
                outcome["done"] = True

        started = self.clock()
        worker = threading.Thread(target=work, name="spike-poll", daemon=True)
        worker.start()
        worker.join(self.timeout)
        with guard:
            if outcome["done"]:
                self._outstanding = None
                return
            outcome["abandoned"] = True
            self._outstanding = worker
            self.writer.write(
                POLL,
                t_start_ns=started,
                t_end_ns=self.clock(),
                timed_out=True,
                error=f"no answer within {self.timeout:g}s",
            )

    def run(self) -> None:
        while not self.stop.is_set():
            began = time.monotonic()
            self.tick()
            self.stop.wait(max(0.0, self.interval - (time.monotonic() - began)))


def _boot_ns(proc: Path) -> int | None:
    for line in (proc / "stat").read_text().splitlines():
        if line.startswith("btime "):
            return int(line.split()[1]) * 10**9
    return None


def dockerd_identity(proc: Path = Path("/proc"), uid: int | None = None) -> dict[str, int | None]:
    """The pid and start time of this user's dockerd, from /proc.

    A daemon that restarted fast enough to answer the first reconnect still
    changes these, so the report can name a restart the reconnect alone would
    read as a dropped stream. None for both when /proc does not say (another
    OS, a rootful daemon owned by root): unknown, not a guess.
    """
    unknown: dict[str, int | None] = {"pid": None, "start_ns": None}
    owner = os.getuid() if uid is None else uid
    try:
        pids = sorted(int(p.name) for p in proc.iterdir() if p.name.isdigit())
        boot = _boot_ns(proc)
    except (OSError, ValueError):
        return unknown
    for pid in pids:
        entry = proc / str(pid)
        try:
            if (entry / "comm").read_text().strip() != "dockerd" or entry.stat().st_uid != owner:
                continue
            # Field 22 of /proc/<pid>/stat is the start time in clock ticks;
            # fields count from the pid, and the name in parentheses may
            # itself hold spaces, so they are counted after its ")".
            ticks = int((entry / "stat").read_text().rsplit(")", 1)[1].split()[19])
        except (OSError, ValueError, IndexError):
            continue
        start = None if boot is None else boot + ticks * 10**9 // os.sysconf("SC_CLK_TCK")
        return {"pid": pid, "start_ns": start}
    return unknown


def backoff(failures: int) -> float:
    """Seconds before the next attempt: at once after a stream that ran, then
    doubling up to 30 s while the daemon does not answer."""
    return 1.0 if failures == 0 else min(30.0, 2.0 ** min(failures, 5))


class EventStream:
    """`docker events`, kept running.

    Each attempt spawns the CLI with `--since` the last event it wrote, reads
    every line at once, and writes a stream_open record once the stream has
    connected: it printed a line, or it is still running after
    `confirm_after` seconds. An attempt that ends before that never reached
    the daemon; the first of a run of those is written as a stream_closed
    with connected false, and the next stream_open says how many failed and
    since when, so an outage costs two records however long it lasts.
    """

    def __init__(
        self,
        writer: LogWriter,
        *,
        since_ns: int,
        stop: threading.Event,
        argv_for: Callable[[int], list[str]] = events_argv,
        env: Callable[[], dict[str, str]] = runtime.docker_env,
        confirm_after: float = CONFIRM_AFTER_S,
        retry_delay: Callable[[int], float] = backoff,
        identity: Callable[[], dict[str, int | None]] = dockerd_identity,
        clock: Callable[[], int] = time.time_ns,
    ) -> None:
        self.writer = writer
        self.since_ns = since_ns
        self.stop = stop
        self.argv_for = argv_for
        self.env = env
        self.confirm_after = confirm_after
        self.retry_delay = retry_delay
        self.identity = identity
        self.clock = clock
        self.attempts = 0
        self.failures = 0
        self.failing_since_ns: int | None = None
        self._proc: subprocess.Popen[str] | None = None

    def _failed(self, at_ns: int, rc: int | None, stderr: str) -> None:
        self.failures += 1
        if self.failures == 1:
            self.failing_since_ns = at_ns
            self.writer.write(STREAM_CLOSED, rc=rc, stderr=stderr, events=0, connected=False)

    def attempt(self) -> bool:
        """One stream, from spawn to end. True when it connected."""
        self.attempts += 1
        since = self.since_ns
        argv = self.argv_for(since)
        spawned = self.clock()
        try:
            proc = subprocess.Popen(
                argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=self.env(), bufsize=1
            )
        except OSError as exc:
            self._failed(spawned, None, str(exc)[:_TEXT_LIMIT])
            return False
        self._proc = proc
        if self.stop.is_set():
            proc.terminate()

        said: list[str] = []
        stderr = threading.Thread(target=lambda: said.append(proc.stderr.read() if proc.stderr else ""), daemon=True)
        stderr.start()
        confirmed = threading.Event()
        confirming = threading.Lock()

        def confirm(by_line: bool) -> None:
            with confirming:
                if confirmed.is_set() or (not by_line and proc.poll() is not None):
                    return
                confirmed.set()
                self.writer.write(
                    STREAM_OPEN,
                    spawned_ns=spawned,
                    since_ns=since,
                    pid=proc.pid,
                    argv=argv,
                    dockerd=self.identity(),
                    failed_attempts=self.failures,
                    failing_since_ns=self.failing_since_ns,
                )

        timer = threading.Timer(self.confirm_after, confirm, args=(False,))
        timer.daemon = True
        timer.start()
        events = 0
        assert proc.stdout is not None
        for line in proc.stdout:
            confirm(True)
            kind, fields = event_record(line, spawned_ns=spawned)
            self.writer.write(kind, recv_ns=self.clock(), **fields)
            if kind == EVENT:
                events += 1
                stamp = fields["event"].get("timeNano")
                if isinstance(stamp, int) and stamp > self.since_ns:
                    self.since_ns = stamp
        rc = proc.wait()
        timer.cancel()
        stderr.join(5)
        with confirming:
            connected = confirmed.is_set()
            confirmed.set()  # a timer that fires late writes nothing
        tail = "".join(said)[-_TEXT_LIMIT:].strip()
        if connected:
            self.writer.write(STREAM_CLOSED, rc=rc, stderr=tail, events=events, connected=True)
            self.failures = 0
            self.failing_since_ns = None
            return True
        self._failed(spawned, rc, tail)
        return False

    def run(self) -> None:
        while not self.stop.is_set():
            connected = self.attempt()
            if self.stop.is_set():
                break
            self.stop.wait(self.retry_delay(0 if connected else self.failures))

    def terminate(self) -> None:
        self.stop.set()
        proc = self._proc
        if proc is not None and proc.poll() is None:
            proc.terminate()


def _last_event_in(path: Path) -> int | None:
    with path.open("rb") as raw:
        size = raw.seek(0, os.SEEK_END)
        raw.seek(max(0, size - _TAIL_BYTES))
        tail = raw.read().decode("utf-8", "replace")
    for line in reversed(tail.splitlines()):
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict) and record.get("t") == EVENT:
            stamp = (record.get("event") or {}).get("timeNano")
            if isinstance(stamp, int):
                return stamp
    return None


def last_event_ns(base: Path) -> int | None:
    """The newest event already in the log, so a restarted subscriber asks
    `--since` from there; None for a log with none."""
    for path in reversed(log_files(base)):
        found = _last_event_in(path)
        if found is not None:
            return found
    return None


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="subscriber.py", description=__doc__.splitlines()[0])
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG, help="the log's path; rotated files sit beside it")
    parser.add_argument("--interval", type=float, default=60.0, help="seconds between polls")
    parser.add_argument("--poll-timeout", type=float, default=120.0, help="seconds a poll may take")
    parser.add_argument("--max-bytes", type=int, default=64 * 1024 * 1024, help="size at which the log rotates")
    parser.add_argument("--keep", type=int, default=7, help="rotated files kept")
    return parser.parse_args(argv)


def _verified() -> dict[str, Any]:
    try:
        found = runtime.verified_daemon()
    except Exception as exc:
        return {"error": f"{type(exc).__name__}: {exc}"[:_TEXT_LIMIT]}
    return {"name": found.name, "rootless": found.rootless, "endpoint": found.endpoint}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(sys.argv[1:] if argv is None else argv)
    if not runtime.on_host(runtime.host()):
        print(
            "subscriber: refusing to start: cassini would poll another machine over ssh while this one's events "
            "are recorded, and every count would compare two daemons. Run it on the box, with CASSINI_LOCAL=1 and "
            "DOCKER_HOST=unix:///run/user/<uid>/docker.sock, as the box's reap cron does (see the unit file).",
            file=sys.stderr,
        )
        return REFUSED

    writer = LogWriter(args.log, max_bytes=args.max_bytes, keep=args.keep)
    observer = daemon.observer()  # noqa: TID251 -- this script is its own entry point
    stop = threading.Event()
    since = last_event_ns(args.log) or time.time_ns()
    stream = EventStream(writer, since_ns=since, stop=stop)
    poller = Poller(observer, writer, interval=args.interval, timeout=args.poll_timeout, stop=stop)
    writer.write(
        HELLO,
        format=FORMAT,
        pid=os.getpid(),
        host=socket.gethostname(),
        args=vars(args),
        events_argv=events_argv(since),
        docker_host=os.environ.get("DOCKER_HOST"),
        cassini=state.__file__,
        daemon=_verified(),
        dockerd=dockerd_identity(),
    )

    crashed: list[str] = []

    def guarded(name: str, body: Callable[[], None]) -> Callable[[], None]:
        def run() -> None:
            try:
                body()
            except Exception as exc:
                crashed.append(f"{name}: {type(exc).__name__}: {exc}"[:_TEXT_LIMIT])
                stream.terminate()

        return run

    signal.signal(signal.SIGTERM, lambda *_: stream.terminate())
    signal.signal(signal.SIGINT, lambda *_: stream.terminate())
    threads = [
        # Daemon threads: a poll that hangs at shutdown must not hold the exit
        # past the service manager's stop timeout.
        threading.Thread(target=guarded("events", stream.run), name="spike-events", daemon=True),
        threading.Thread(target=guarded("polls", poller.run), name="spike-polls", daemon=True),
    ]
    for thread in threads:
        thread.start()
    while not stop.wait(1.0):
        pass
    for thread in threads:
        thread.join(10)
    writer.write(BYE, reason=crashed[0] if crashed else "stopped")
    writer.close()
    if crashed:
        print(f"subscriber: {crashed[0]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
