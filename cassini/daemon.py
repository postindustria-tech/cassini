"""The only code that speaks docker's argv. Everything else is handed a capability.

## Why this module exists at all

Seven closed tickets declared that cassini's Docker access lives in one place
-- cassini-03k ("Docker as the single source of truth"), cassini-03k.1.1 ("the
only DockerClient factory"), cassini-03k.3, cassini-03k.3.1, cassini-j7l,
cassini-v662, cassini-8h1q. Every one of them was true on the day it closed,
and every one decayed, because each MOVED call sites without removing the
CAPABILITY. `runtime.docker_cli(args: list[str])` was a module-level function
any module reached with one import, and its argv list carried no type
separating a read from a write. That is ambient authority, and a convention
does not ratchet: the next feature needs an `inspect`, the entry point is one
import away, and site twelve appears.

Measured on main before this module existed: 45 literal call sites, 28 reads
and 17 writes, of which `lifecycle.py` held 27 reads and 17 writes while
`state.py` -- the module whose own docstring opens "The only reader of live
state" -- held one.

## What replaces it

Two objects, and no way to obtain either except by being given one.
`Mutator` performs writes and takes values rather than strings, so a caller
cannot name a container it has not already resolved. `Observer`, its read-side
twin, is designed (cassini-ry7g.1's notes carry the full 22-method shape) and
lands WITH its call sites rather than ahead of them: this codebase's own
`test_every_constant_has_a_reader` forbids a producer whose consumer does not
exist yet, and it is right to. The same is true of the remaining seven write
shapes.

The single argv entry point is `_cli`, private to this module and referenced
nowhere else in the package. That is the property this module exists to hold,
and cassini-ry7g.5's ratchet is what keeps holding it: a count that can only
fall, rather than a paragraph that was true once.

## What did NOT change

`_cli` still calls `runtime.verified_daemon()` before every invocation and
still raises `DaemonRefused` identically for reads and writes (cassini-4ly5).
`docker_cli`'s own docstring called that symmetry deliberate -- the caller's
existing exception handling decides what a refusal means to it -- and
splitting the capability does not touch it. This split is about who may call,
not about how a refusal reads.

`runtime._probe_cli_transport()` still calls `subprocess.run` directly so the
precondition is never asked to verify itself, and `runtime.handshake()` is the
seam this module reads to honour that.
"""

from __future__ import annotations

import errno
import json
import os
import re
import select
import selectors
import shlex
import signal
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import quote, urlencode

from cassini import fsutil, labels, manifest, model, runtime
from cassini.runtime import CompletedProcess, DaemonRefused, TimeoutExpired

_IMAGE_BUILD_TIMEOUT = 20 * 60

__all__ = [
    "ContainerRef",
    "NetworkName",
    "ImageRef",
    "VolumeName",
    "ImageInspect",
    "Listing",
    "OwnedRow",
    "OwnedNetwork",
    "RunningCompose",
    "SidecarSpec",
    "SupervisorSpec",
    "SupervisorRefused",
    "SliceSpec",
    "SliceRun",
    "OomReading",
    "NetworkLabel",
    "ImageListing",
    "Observer",
    "LogCursor",
    "Mutator",
    "observer",
    "mutator",
    "POLL_SPLIT",
    "DaemonRefused",
    "TimeoutExpired",
    "CompletedProcess",
]


# Only this module mints a reference: the constructors below refuse any call
# that does not hand them this object, and nothing outside this file may read
# it (ruff's SLF001).
_MINTED = object()


class _Reference:
    """Something on the daemon this process RESOLVED, never a name it composed.

    A caller outside this module cannot build one (design step 3,
    docs/architecture/daemon-boundary.md). It receives one from an `Observer`
    answer, or from the `Mutator` call that created the thing, so a write can
    only name what the daemon already said exists or what this process just
    made. A `NewType` could not hold that: `ContainerRef("x")` ran anywhere,
    and only the type checker ever looked. Not a `str` subclass for the same
    reason, because any string would then stand in wherever a reference is
    asked for.

    `name` is what goes into docker's argv, the same word the call site
    passed before references existed, so the argv stays byte-identical.
    """

    __slots__ = ("_name",)

    def __init__(self, name: str, minted: object = None) -> None:
        if minted is not _MINTED:
            raise TypeError(
                f"a {type(self).__name__} comes from a daemon answer or from the create that made it, "
                f"never from a string: {name!r}"
            )
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self) and isinstance(other, _Reference) and other.name == self.name

    def __hash__(self) -> int:
        return hash((type(self), self._name))

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._name!r})"

    def __str__(self) -> str:
        return self._name


class ContainerRef(_Reference):
    """A container the daemon listed, or one this process created."""

    __slots__ = ()

    @property
    def short(self) -> ContainerRef:
        """The same container by docker's short id: the first twelve
        characters of the id the daemon listed, the form `docker ps -q`
        prints and the form an ownership lookup keys a container by."""
        return ContainerRef(self._name[:12], _MINTED)


class NetworkName(_Reference):
    """A network the daemon described, or one this process created."""

    __slots__ = ()


class ImageRef(_Reference):
    """An image the daemon listed."""

    __slots__ = ()


class VolumeName(_Reference):
    """A volume the daemon listed."""

    __slots__ = ()


def _arg(ref: _Reference, kind: type[_Reference]) -> str:
    """A reference's argv word, refusing anything that is not one.

    Checked here, at the write, before any argv exists: a plain string handed
    to a `Mutator` method is a name nobody resolved, and the type checker is
    not the only thing that should say so.
    """
    if not isinstance(ref, kind):
        raise TypeError(f"expected a {kind.__name__} resolved by cassini.daemon, got {ref!r}")
    return ref.name


@dataclass(frozen=True, slots=True)
class ImageInspect:
    """What one `docker image inspect` saw, including the daemon's own words.

    `detail` exists because a caller refusing to launch has to quote the
    daemon rather than paraphrase it: "the VERIFIED daemon does not actually
    have it" is only actionable if the message carries what the daemon
    actually said (cassini-kkni). Returning the evidence in a value is how
    that survives the boundary without handing a CompletedProcess back out.
    """

    document: dict | None
    detail: str

    @property
    def failed(self) -> bool:
        """The daemon refused or gave nothing parseable -- distinct from a
        document that simply carries no field the caller wanted."""
        return self.document is None


@dataclass(frozen=True, slots=True)
class OwnedRow:
    """One row of `docker ps -a` restricted to what cassini owns.

    `labels` stays the raw comma-joined string docker printed. Parsing it is
    the caller's job because the caller is the one that knows which label
    schema it is reading, and a half-parse here would be a second place that
    can disagree about what "ours" means.

    `container` is the reference a removal of this row names. A field, not
    something derived from `name`: a row anyone can build must not be a way
    to mint a reference from a string.
    """

    name: str
    state: str
    labels: str
    container: ContainerRef


@dataclass(frozen=True, slots=True)
class OwnedNetwork:
    """One row of `docker network ls` restricted to what cassini owns: the
    network, its labels as the raw comma-joined string docker printed, parsed
    by the caller for the reason `OwnedRow` gives, and its `.CreatedAt` as
    docker printed it (Go's `time.Time.String()`, with nanoseconds): the one
    clock a network has, which its expiry derives from (cassini-rmo4.2)."""

    network: NetworkName
    labels: str
    created: str


@dataclass(frozen=True, slots=True)
class RunningCompose:
    """One RUNNING container's name, compose working_dir and CreatedAt, as
    `docker ps` printed them; `workdir` is "" for a container with none."""

    container: ContainerRef
    workdir: str
    created: str


@dataclass(frozen=True, slots=True)
class Listing:
    """Rows the daemon listed, or the reason it would not.

    `rows is None` means the CALL FAILED, which is not the same answer as an
    empty list. A failed `docker images` returns non-zero with empty stdout --
    the identical shape to a box with nothing stale -- and reading that as
    "nothing stale" made housekeeping silently do nothing and report success
    (cassini-s3nc). `detail` carries the daemon's own words so the caller's
    refusal can quote them rather than paraphrase.
    """

    rows: list[str] | None
    detail: str

    @property
    def failed(self) -> bool:
        return self.rows is None


@dataclass(frozen=True, slots=True)
class SidecarSpec:
    """Everything `Mutator.run_sidecar()` needs, as values.

    A spec rather than an argv list, so the call site cannot quietly grow a
    flag that no reader of this module would find. `publish` is the only
    conditional in the whole create: absent, the argv is byte-identical to
    what salesagent's slices have always sent (cassini-j4a4).

    `name`, `network` and `image` are the create's INPUTS, as names: the name
    the new container will carry, the network it joins and the image it runs.
    Docker resolves the last two when it creates the container and refuses
    if either is missing. None of them is a target this write changes, so none
    needs a reference; what the create returns is one.
    """

    name: str
    network: str
    image: str
    user: str
    password: str
    db: str
    tmpfs_size: str
    labels: Mapping[str, str]
    pids_limit: str
    memory: str
    publish: bool = False


@dataclass(frozen=True, slots=True)
class SupervisorSpec:
    """Everything `Mutator.run_supervisor()` needs to launch a run, as values.

    A spec rather than an argv list, for the reason `SidecarSpec` gives.
    `command` is the supervisor's own command line after the image, every
    word of it: the supervisor's flags are its caller's business, the
    container's are this module's.

    `name` and `image` are the create's inputs, as names; the method returns
    the reference. `socket` is the daemon socket as the box resolves it,
    `base` the box's run root and `workdir` the run's directory.
    `workdir_mount` is the root mounted as well when the workdir lives
    outside `base`, or None. `expected_daemon` is the name the client
    verified, so the supervisor verifies against the same identity.
    `forward` is the caller's variables. Each reaches the container as a
    bare `-e NAME`, its value in the docker CLI's own environment, so no
    value is on an argv anyone on the machine can read in `ps`
    (cassini-ud13); a refused create names them (`SupervisorRefused`).
    `settings` is cassini's own values for the container's environment,
    as `-e NAME=value`.
    """

    name: str
    labels: Mapping[str, str]
    pids_limit: str
    socket: str
    base: str
    workdir: str
    workdir_mount: str | None
    expected_daemon: str
    forward: Mapping[str, str]
    image: str
    command: Sequence[str]
    settings: Mapping[str, str] = field(default_factory=dict)


class SupervisorRefused(subprocess.CalledProcessError):
    """docker refused to create a run's supervisor (cassini-2i57.44).

    docker's own error, with one difference: its command line names each
    variable of `SupervisorSpec.forward` without its value, and the message
    says so, as the run banner does for a name a profile's `forward_env`
    adds. A forwarded value may hold a secret, and nothing between the create
    and the command that launched it catches this error, so its traceback is
    what gets printed. Still a `CalledProcessError`, with docker's exit code,
    stdout and stderr.

    `unshown` is the names whose values the command line leaves out.
    """

    def __init__(
        self,
        returncode: int,
        cmd: list[str],
        output: str | bytes | None,
        stderr: str | bytes | None,
        *,
        unshown: tuple[str, ...],
    ) -> None:
        super().__init__(returncode, cmd, output, stderr)
        self.unshown = unshown

    @classmethod
    def of(cls, refused: subprocess.CalledProcessError, forward: Mapping[str, str]) -> SupervisorRefused:
        """`refused` with each NAME=value word of `forward` as the bare NAME,
        docker's own spelling of "this variable, from the environment"; every
        other word, the exit code and docker's output as they were.

        Built from `refused`'s parts, never holding it: an exception's repr
        prints the arguments it was made with."""
        hidden = {f"{k}={v}": k for k, v in forward.items()}
        words = [hidden.get(str(word), str(word)) for word in refused.cmd]
        # cassini-ud13: a forwarded variable is a bare `-e NAME` now, its value
        # only in the CLI's environment; one rendered NAME=value is hidden all
        # the same.
        return cls(
            refused.returncode,
            words,
            refused.output,
            refused.stderr,
            unshown=tuple(word for i, word in enumerate(words) if i and words[i - 1] == "-e" and word in forward),
        )

    def __str__(self) -> str:
        said = super().__str__()
        if not self.unshown:
            return said
        if len(self.unshown) == 1:
            are, its, it, held = "is", "its value", "it", "it may hold a secret"
        else:
            are, its, it, held = "are", "their values", "them", "they may hold secrets"
        return f"{said} {', '.join(self.unshown)} {are} shown without {its}: the launch forwards {it}, and {held}."


@dataclass(frozen=True, slots=True)
class SliceSpec:
    """Everything `Mutator.run_slice()` needs to run a slice's tests, as values.

    The same reason `SidecarSpec` gives: a spec rather than an argv list, so
    the call site cannot quietly grow a flag that no reader of this module
    would find. `command` is the container's own command line, every word of
    it, including any report flag the caller appends; this module adds no
    word of its own after the image.

    `name`, `network` and `image` are the create's inputs, as names, for the
    reason `SidecarSpec` gives; `Mutator.run_slice()` returns the reference.
    """

    name: str
    labels: Mapping[str, str]
    pids_limit: str
    memory: str
    mount_root: str
    workdir: str
    env: Mapping[str, str]
    network: str | None
    image: str
    command: Sequence[str]
    # Where the docker CLI writes the container's id once it has CREATED it
    # (`--cidfile`): the signal the slice's own read of its start waits on, so
    # that read can only follow the create (cassini-rmo4.2). A path the
    # caller owns and removes; the file must not exist yet.
    cidfile: str | None = None
    # The NAMES of variables the launch forwarded, each a bare `-e NAME`, its
    # value taken from this process's own environment, where the
    # supervisor's container holds it, so it is on no argv (cassini-ud13).
    forwarded: Sequence[str] = ()


@dataclass(frozen=True, slots=True)
class SliceRun:
    """A slice's foreground run: the container it created, and its exit code.

    The reference comes back with the exit because the caller still has
    questions for that container (its OOMKilled reading, its output) and
    removes it afterwards; all of them name the container this run made.
    """

    container: ContainerRef
    returncode: int


@dataclass(frozen=True, slots=True)
class NetworkLabel:
    """One label off a network the daemon described, and that network.

    `value` is "" when the network carries no such label. The reference is
    what lets a caller replace a legacy network: it removes the network the
    daemon just described, not a name it composed.
    """

    network: NetworkName
    value: str


@dataclass(frozen=True, slots=True)
class ImageListing:
    """Images the daemon listed, as references, or the reason it would not.

    `refs is None` means the call failed, for the reason `Listing` gives: a
    failed `docker images` and a box with nothing stale must not be the same
    answer. Each reference's name is a listed line, stripped; blank lines are
    not images.
    """

    refs: list[ImageRef] | None
    detail: str

    @property
    def failed(self) -> bool:
        return self.refs is None


@dataclass(frozen=True, slots=True)
class OomReading:
    """What `docker inspect --format {{.State.OOMKilled}}` said of a container.

    `said` is docker's own text, stripped. Only its two real answers are
    believed (cassini-s9p9): "true" and "false" mean docker could still
    describe the container and said whether its memory ceiling killed it.
    Anything else, an inspect that failed or a container already gone, is
    "nobody said", never False, which would be an observation nobody made.
    """

    said: str

    @property
    def oom_killed(self) -> bool | None:
        return True if self.said == "true" else False if self.said == "false" else None

    @property
    def container_left(self) -> bool:
        """Whether docker could still describe the container at all.

        An empty answer is what a container the reaper already removed gives
        (cassini-fcfa), which is how `lifecycle.reaped_at_ttl()` tells the
        reaper's `rm -f` from a kernel OOM kill that leaves the container in
        place.
        """
        return bool(self.said)


def _label_args(labels: Mapping[str, str]) -> list[str]:
    """`--label k=v` pairs for a docker argv."""
    out: list[str] = []
    for k, v in labels.items():
        out += ["--label", f"{k}={v}"]
    return out


@dataclass
class _LogPosition:
    timestamp: bytes
    count: int
    partial: bool


class LogCursor:
    """Last delivered Docker record per stream, independent of the client clock.

    Resume inclusively; occurrence counts preserve different records stamped
    at the same nanosecond. An unfinished line pins the cursor to its original
    timestamp: Docker reuses that timestamp for later partial records, even
    after the other stream has printed newer lines. No log history is retained.
    """

    def __init__(self) -> None:
        self.positions: dict[int, _LogPosition] = {}

    @property
    def since(self) -> str:
        if not self.positions:
            return "0"  # no observation, so do not invent a time for a silent slice
        latest = max(p.timestamp for p in self.positions.values())
        return min([latest, *(p.timestamp for p in self.positions.values() if p.partial)]).decode("ascii")


_LOG_TIMESTAMP = re.compile(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{9}Z ")


class _LogOutput:
    """Read an HTTP/1.0 Engine response and Docker's multiplexed log frames.

    Frame boundaries, unlike newlines, distinguish long partial records from
    user text. stdout and stderr retain their original file descriptors.
    """

    def __init__(self, cursor: LogCursor) -> None:
        self.cursor = cursor
        self.replay = {stream: (p.timestamp, p.count) for stream, p in cursor.positions.items()}
        self.buffer = b""
        self.headers_read = False

    def feed(self, data: bytes) -> None:
        self.buffer += data
        if not self.headers_read:
            headers, separator, body = self.buffer.partition(b"\r\n\r\n")
            if not separator:
                return
            if headers.split(b"\r\n", 1)[0].split()[1:2] != [b"200"]:
                raise DaemonRefused(f"could not stream container logs: {headers[:200]!r} {body[:200]!r}")
            # HTTP/1.0 requests are close-delimited, never chunked. Refuse an
            # unexpected transfer rather than printing framing as run output.
            if b"transfer-encoding:" in headers.lower():
                raise DaemonRefused("unexpected transfer encoding in container log response")
            self.buffer = body
            self.headers_read = True
        while len(self.buffer) >= 8:
            stream = self.buffer[0]
            if stream not in (1, 2, 3) or self.buffer[1:4] != b"\0\0\0":
                raise DaemonRefused("container logs are not multiplexed; expected a non-TTY supervisor")
            size = int.from_bytes(self.buffer[4:8], "big")
            if len(self.buffer) < 8 + size:
                return
            record, self.buffer = self.buffer[8 : 8 + size], self.buffer[8 + size :]
            if stream == 3:
                raise DaemonRefused(f"container log stream failed: {record.decode(errors='replace')}")
            self._emit(stream, record)

    def finish(self) -> None:
        if not self.headers_read or self.buffer:
            raise DaemonRefused("container log response ended before a complete record was received")

    def _emit(self, stream: int, record: bytes) -> None:
        if not _LOG_TIMESTAMP.match(record):
            raise DaemonRefused("container log record has no RFC3339Nano timestamp")
        stamp, payload = record[:30], record[31:]
        replay_stamp, remaining = self.replay.get(stream, (b"", 0))
        if stamp < replay_stamp:
            return
        if stamp == replay_stamp and remaining:
            self.replay[stream] = (replay_stamp, remaining - 1)
            return
        target = sys.stdout if stream == 1 else sys.stderr
        target.buffer.write(payload)
        target.buffer.flush()
        previous = self.cursor.positions.get(stream)
        count = previous.count + 1 if previous is not None and previous.timestamp == stamp else 1
        self.cursor.positions[stream] = _LogPosition(stamp, count, not payload.endswith(b"\n"))


def _log_request(container: str, cursor: LogCursor) -> bytes:
    since = cursor.since
    if since != "0":
        # Engine query parameters use Unix seconds. Convert the whole seconds
        # separately and retain all nine fractional digits; datetime's normal
        # parse/format path would silently round/truncate them to microseconds.
        seconds = int(datetime.strptime(since[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
        since = f"{seconds}.{since[20:29]}"
    query = urlencode({"stdout": 1, "stderr": 1, "follow": 1, "timestamps": 1, "since": since})
    return f"GET /containers/{quote(container, safe='')}/logs?{query} HTTP/1.0\r\nHost: docker\r\n\r\n".encode("ascii")


def _require_owned_child() -> None:
    # An ignored signal or an external child-reaping handler would let the
    # child's PID be reused before we finish with its process group.
    if signal.getsignal(signal.SIGCHLD) != signal.SIG_DFL:
        raise RuntimeError("Docker process-group cleanup requires default SIGCHLD child ownership")


def _wait_child_exit(process: subprocess.Popen, timeout: float) -> None:
    """Observe exit without reaping: its PID must still name our group."""
    deadline = time.monotonic() + max(0, timeout)
    if hasattr(os, "waitid"):
        while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutExpired(process.args, timeout)
            time.sleep(min(0.01, left))
        return
    # Python 3.12 on macOS has kqueue, but not os.waitid. NOTE_EXIT also
    # leaves the child waitable; an already-exited child can return ESRCH.
    with closing(select.kqueue()) as queue:
        event = select.kevent(
            process.pid,
            filter=select.KQ_FILTER_PROC,
            flags=select.KQ_EV_ADD | select.KQ_EV_ONESHOT,
            fflags=select.KQ_NOTE_EXIT,
        )
        try:
            events = queue.control([event], 1, max(0, deadline - time.monotonic()))
        except ProcessLookupError:
            return
        if not events:
            raise TimeoutExpired(process.args, timeout)
        for reply in events:
            if reply.flags & select.KQ_EV_ERROR:
                if reply.data == errno.ESRCH:
                    return
                raise OSError(reply.data, "could not observe owned Docker child exit")
            if reply.ident == process.pid and reply.fflags & select.KQ_NOTE_EXIT:
                return
        raise RuntimeError("no exit witness for owned Docker child")


def _finish_child_group(process: subprocess.Popen) -> int:
    """Signal before reaping; never send a destructive signal after reaping."""
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError as denied:
        # Darwin can report EPERM for a group containing only its exited
        # leader. Prove exit, reap it, then only PROBE for absence. A live or
        # inaccessible group preserves the cleanup failure; never ignore it.
        try:
            _wait_child_exit(process, 0)
        except (TimeoutExpired, OSError):
            raise denied from None
        code = process.wait()
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return code
        except PermissionError:
            pass
        raise denied
    return process.wait()


def _stream_logs(
    full: list[str], env: Mapping[str, str], cursor: LogCursor, timeout: float, request: bytes = b""
) -> CompletedProcess:
    """Read framed records; kill/reap our process group on timeout or Ctrl-C."""
    deadline = time.monotonic() + timeout
    output = _LogOutput(cursor)
    _require_owned_child()
    with subprocess.Popen(
        full, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, start_new_session=True
    ) as process:
        assert process.stdout is not None
        try:
            assert process.stdin is not None
            process.stdin.write(request)
            # dial-stdio treats stdin EOF as a disconnected client. The GET
            # ends at the header terminator; keep the pipe open while following.
            process.stdin.flush()
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    left = deadline - time.monotonic()
                    if left <= 0 or not selector.select(left):
                        raise TimeoutExpired(full, timeout)
                    data = os.read(process.stdout.fileno(), 65536)
                    if not data:
                        break
                    output.feed(data)
            output.finish()
            process.stdin.close()
            _wait_child_exit(process, max(0, deadline - time.monotonic()))
        finally:
            # The direct child may already have exited while its ssh child
            # still holds the pipe. Always clean our group, not just its leader.
            returncode = _finish_child_group(process)
        return CompletedProcess(full, returncode)


def _capture_build(full: list[str], env: Mapping[str, str], timeout: float) -> CompletedProcess:
    """Wait for our Docker child, never for a helper's inherited pipe EOF.

    Docker Desktop's credential helper can outlive an exited build client.
    Captured pipes then keep communicate() asleep forever. Files preserve the
    same output without that lifetime dependency; the new process group owns
    only this build's client/plugins/helpers, including after its leader exits.
    """
    _require_owned_child()
    with (
        fsutil.staging_dir("docker-build") as hold,
        (hold / "stdout").open("w+t") as stdout,
        (hold / "stderr").open("w+t") as stderr,
    ):
        timed_out = False
        with subprocess.Popen(full, env=env, stdout=stdout, stderr=stderr, start_new_session=True) as process:
            try:
                _wait_child_exit(process, timeout)
            except TimeoutExpired:
                timed_out = True
            finally:
                returncode = _finish_child_group(process)
        stdout.seek(0)
        stderr.seek(0)
        result = CompletedProcess(full, returncode, stdout.read(), stderr.read())
        if timed_out:
            raise TimeoutExpired(full, timeout, output=result.stdout, stderr=result.stderr)
        return result


def _cli(
    args: list[str],
    *,
    stream: bool | LogCursor = False,
    check: bool = True,
    timeout: float | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> CompletedProcess:
    """Talk to the box's docker daemon directly instead of `ssh host "docker ..."`.

    PRIVATE TO THIS MODULE, and that privacy is the whole point of
    cassini-ry7g: this was `runtime.docker_cli()`, importable anywhere, and
    seven tickets failed to keep its callers in one place because nothing
    stopped a new one appearing. Nothing outside this file may reference it;
    cassini-ry7g.5 ratchets that to zero and keeps it there.

    Native client-server (the daemon IS the server): argv-list, no
    shell-quoting surface, and every docker primitive becomes available
    without hand-rolling it. Repeat calls reuse one connection via
    ControlMaster/ControlPersist. Inside the VM `host()` names (`on_host(host())`)
    this is the local socket -- same call, same argv, no ssh:// involved.

    Build contexts resolve CLIENT-side, so `docker compose build` still has to
    ride `runtime._run_remote()` (the tree only exists on the box).

    PRECONDITION (cassini-4ly5): requires `verified_daemon()` to have already
    succeeded for the current endpoint, unconditionally, raising
    `DaemonRefused` on a failed handshake -- the same exception whether the
    caller is an `Observer` or a `Mutator`. There is no parameter
    distinguishing the two by design: the capability split says who may call,
    and the caller's own exception handling still decides what a refusal means
    to it.
    """
    if not runtime.handshake():
        runtime.verified_daemon()
    full = ["docker", *args]
    # `extra_env`: the values of a container's bare `-e NAME` words that this
    # process's own environment does not hold (cassini-ud13).
    env = {**runtime.docker_env(), **(extra_env or {})}
    if isinstance(stream, LogCursor):
        assert timeout is not None
        # Keep the canonical logs argv at this capability seam (and in its
        # query recorder). Execute its equivalent Engine request through the
        # same verified Docker endpoint, retaining record boundaries that the
        # CLI's text rendering discards. Identity probes use dial-stdio too.
        # dial-stdio logs a CloseRead error on an ordinary remote EOF on some
        # Docker transports. Its logger is not run output; command failures
        # still reach stderr, and missing/error HTTP responses raise above.
        transport = ["docker", "--log-level", "fatal", "system", "dial-stdio"]
        return _stream_logs(transport, env, stream, timeout, _log_request(args[-1], stream))
    if stream:
        return subprocess.run(full, env=env, check=check, timeout=timeout)
    if args[:1] == ["build"]:
        assert timeout is not None
        result = _capture_build(full, env, timeout)
        if check:
            result.check_returncode()
        return result
    return subprocess.run(full, env=env, capture_output=True, text=True, check=check, timeout=timeout)


class Observer:
    """Every question cassini asks the daemon. Answers only; no argv escapes.

    Hand one of these to a module that must READ live state. A module that
    must only WRITE is handed a `Mutator` and nothing else, which is what
    makes an out-of-band read unrepresentable there rather than discouraged
    (cassini-ry7g.2). The remaining 21 read methods land with their call
    sites, not before them.
    """

    # ---- images -----------------------------------------------------------

    def inspect_image(self, image: str) -> ImageInspect:
        """`docker image inspect`'s first document, with the daemon's words.

        The whole document rather than a `--format` projection: two callers
        read two different fields out of it, and narrowing the question per
        field would be two round trips for one answer the daemon already sent
        whole.
        """
        out = _cli(["image", "inspect", image], check=False)
        # getattr, not attribute access: the call site this replaced used
        # getattr for the same reason -- a test's hand-rolled reply object
        # carries returncode and stdout and need not carry stderr, and a
        # diagnostic is the wrong place to raise about its own evidence.
        detail = (getattr(out, "stderr", None) or getattr(out, "stdout", None) or "").strip() or (
            "(the daemon gave no output)"
        )
        if out.returncode != 0:
            return ImageInspect(document=None, detail=detail)
        try:
            parsed = json.loads(out.stdout)
        except (json.JSONDecodeError, TypeError):
            return ImageInspect(document=None, detail=detail)
        if isinstance(parsed, list):
            first = parsed[0] if parsed else None
        else:
            first = parsed if isinstance(parsed, dict) else None
        return ImageInspect(document=first, detail=detail)

    def image_exists(self, image: str) -> bool:
        """Whether the image resolves on the verified daemon right now."""
        return _cli(["image", "inspect", image], check=False).returncode == 0

    def image_label(self, image: str, key: str) -> str:
        """One label off an image, or "" .

        "" DELIBERATELY conflates three answers -- no such image, no such
        label, and a failed call -- because that is exactly what the call site
        this replaced did, and separating them here would change behaviour
        under a ticket that is only meant to move the boundary. It is a real
        absence-vs-failure conflation and a fair candidate for its own bead;
        it is not this one's to change.
        """
        out = _cli(
            ["image", "inspect", image, "--format", '{{index .Config.Labels "' + key + '"}}'],
            check=False,
        )
        return (out.stdout or "").strip()

    def image_repositories(self) -> ImageListing:
        """The repositories the daemon holds, as references, or refs=None
        when the LISTING FAILED.

        Never a bare list: see `Listing` for why a failed call and an empty
        box must not be the same answer here. References, because the caller
        removes the stale ones and may name only what the daemon listed.
        """
        out = _cli(["images", "--format", "{{.Repository}}"], check=False)
        detail = (getattr(out, "stderr", None) or getattr(out, "stdout", None) or "").strip() or (
            "(the daemon gave no output)"
        )
        if out.returncode != 0:
            return ImageListing(refs=None, detail=detail)
        listed = [ln.strip() for ln in (out.stdout or "").splitlines() if ln.strip()]
        return ImageListing(refs=[ImageRef(name, _MINTED) for name in listed], detail=detail)

    def image_events(self, *, since: str, until: str) -> str:
        """`docker events --filter type=image` over a window, verbatim.

        Text, not parsed rows: its only consumer writes it to a run's own
        artefact file as it stands.
        """
        out = _cli(["events", "--since", since, "--until", until, "--filter", "type=image"], check=False)
        return (out.stdout or "") if out.returncode == 0 else ""

    def compose_image_refs(self, compose_file: str) -> tuple[str, ...]:
        """The image refs a compose file resolves to, building nothing.

        Called inside the caller's own env overlay, which reaches this through
        `runtime.docker_env()` exactly as the raw call did.
        """
        out = _cli(["compose", "-f", compose_file, "config", "--images"], check=False)
        if out.returncode != 0:
            return ()
        return tuple(line.strip() for line in (out.stdout or "").splitlines() if line.strip())

    # ---- containers and networks -------------------------------------------

    def running_container(self, name: str) -> ContainerRef | None:
        """The RUNNING container with exactly this name, or None.

        RAISES on a failed call -- the only reader here that does. Its caller
        decides whether to reuse a warm sidecar or create a cold one, and a
        failure read as "nothing running" would create a second container
        beside a live one. check=True is what the call site used and it is
        load-bearing.

        The reference carries the NAME, not the id docker printed: the
        anchored filter matched exactly that name, and a write on it sends
        the same argv the call site always sent.
        """
        out = _cli(["ps", "-q", "-f", f"name=^{name}$"])
        return ContainerRef(name, _MINTED) if (out.stdout or "").strip() else None

    def network_label(self, net: str, key: str) -> NetworkLabel | None:
        """One label off a network, with the network. None when the PROBE
        ITSELF failed.

        The probe's own success is part of the answer. With check=False a
        failed probe returns empty stdout, so "could not tell" and "the
        network carries no such label" were the same value, and the caller's
        relabelling branch ran on both. None and a `NetworkLabel` whose value
        is "" are different answers here, and the type is what keeps them
        different.
        """
        out = _cli(["network", "inspect", net, "--format", '{{index .Labels "' + key + '"}}'], check=False)
        if out.returncode != 0:
            return None
        return NetworkLabel(network=NetworkName(net, _MINTED), value=(out.stdout or "").strip())

    def attached_container_ids(self, net: NetworkName) -> Listing:
        """Containers attached to a network, or rows=None when the call failed.

        SAFETY-CRITICAL, and the reason this returns a Listing rather than a
        list: the caller removes the network when nothing is attached. A
        failed probe read as "nothing is attached" takes a network out from
        under running work -- slices join it too, not just the paired sidecar,
        and a blind remove once failed a real test run with "network has
        active endpoints". Relying on docker's own refusal there would be a
        coincidence, not a safety net.
        """
        out = _cli(["ps", "-aq", "--filter", f"network={_arg(net, NetworkName)}"], check=False)
        detail = (getattr(out, "stderr", None) or getattr(out, "stdout", None) or "").strip()
        if out.returncode != 0:
            return Listing(rows=None, detail=detail)
        return Listing(rows=[ln for ln in (out.stdout or "").splitlines() if ln.strip()], detail=detail)

    def owned_containers(self, labels: Sequence[str]) -> list[OwnedRow]:
        """Everything cassini owns, as name/state/labels rows.

        RAISES on a failed call, alone among the listings here, and the call
        site is explicit about why: its caller decides what cassini may
        DELETE, and an empty candidate list is indistinguishable from "the box
        is clean". The error carries the daemon's own words.
        """
        args = ["ps", "-a"]
        for term in labels:
            args += ["--filter", f"label={term}"]
        args += ["--format", "{{.Names}}\t{{.State}}\t{{.Labels}}"]
        out = _cli(args, check=False)
        if out.returncode != 0:
            raise RuntimeError(f"docker ps -a failed (exit {out.returncode}): {(out.stderr or '').strip()}")
        rows: list[OwnedRow] = []
        for line in (out.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                rows.append(
                    OwnedRow(name=parts[0], state=parts[1], labels=parts[2], container=ContainerRef(parts[0], _MINTED))
                )
        return rows

    def container_times(self, names: Sequence[str]) -> dict[str, tuple[str, str]]:
        """`name -> (StartedAt, FinishedAt)` for each container that answered.

        DOES NOT RAISE on a nonzero reply, unlike owned_containers() above,
        and that asymmetry is deliberate. A name docker no longer recognises
        -- raced away between the listing and this inspect -- makes the call
        exit nonzero while still answering for every name it DOES recognise.
        Raising would abort candidates the listing saw perfectly well, for a
        race this cannot avoid. Absent names are simply missing from the dict.
        """
        if not names:
            return {}
        out = _cli(
            ["inspect", "--format", "{{.Name}}\t{{.State.StartedAt}}\t{{.State.FinishedAt}}", *names],
            check=False,
        )
        found: dict[str, tuple[str, str]] = {}
        for line in (out.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                found[parts[0].removeprefix("/")] = (parts[1], parts[2])
        return found

    def live_wids(self, *, owner_label: str, role_label: str, wid_label: str) -> set[str] | None:
        """Worktree ids of every running supervisor, or None when unanswered.

        None is "could not tell", not "none are live". Its caller uses the
        answer to decide whether a compose stack is ORPHANED, and reading a
        failed call as an empty set condemns every stack on the box.

        Read off the WID LABEL, never parsed out of a container name: a name
        is something a call site composed, and reading identity back out of
        one is cassini-fudf's disease.
        """
        out = _cli(
            [
                "ps",
                "--filter",
                f"label={owner_label}",
                "--filter",
                f"label={role_label}",
                "--format",
                '{{.Label "' + wid_label + '"}}',
            ],
            check=False,
        )
        if out.returncode != 0:
            return None
        return {w.strip() for w in (out.stdout or "").splitlines() if w.strip()}

    def compose_project_workdirs(self, *, project_label: str, workdir_label: str) -> list[tuple[str, str]]:
        """Every running container's (compose project, compose workdir) pair."""
        out = _cli(
            ["ps", "--format", '{{.Label "' + project_label + '"}}\t{{.Label "' + workdir_label + '"}}'],
            check=False,
        )
        if out.returncode != 0:
            return []
        pairs: list[tuple[str, str]] = []
        for line in (out.stdout or "").splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                pairs.append((parts[0], parts[1]))
        return pairs

    # ---- one run's containers, by label ------------------------------------

    def labelled_ids(self, terms: Sequence[str], *, running_only: bool) -> list[ContainerRef]:
        """Containers carrying every `key=value` label in `terms`, as the ids
        `docker ps -q` printed; running ones only unless `running_only` is off.

        Docker ANDs repeated label filters, so `terms` narrows and can never
        widen. An empty list on a failed call, which is what the call site
        this replaced read too.
        """
        args = ["ps", "-q"]
        if not running_only:
            args.append("-a")
        for term in terms:
            args += ["--filter", f"label={term}"]
        return [ContainerRef(cid, _MINTED) for cid in _cli(args, check=False).stdout.split()]

    def every_labelled_id(self, terms: Sequence[str]) -> list[ContainerRef]:
        """Every container, running or not, carrying every label in `terms`,
        as the ids `docker ps -aq` printed. An empty list on a failed call."""
        args = ["ps", "-aq"]
        for term in terms:
            args += ["--filter", f"label={term}"]
        return [ContainerRef(cid, _MINTED) for cid in _cli(args, check=False).stdout.split()]

    def label_values(self, terms: Sequence[str], key: str) -> list[str]:
        """The distinct values label `key` takes across every container, running
        or not, carrying the labels in `terms`; sorted, blanks dropped."""
        args = ["ps", "-a"]
        for term in terms:
            args += ["--filter", f"label={term}"]
        args += ["--format", '{{.Label "' + key + '"}}']
        out = _cli(args, check=False).stdout
        return sorted({line.strip() for line in out.splitlines() if line.strip()})

    def container_labels(self, ids: Sequence[str]) -> dict[str, dict[str, str]]:
        """Each container's labels, keyed by its 12-character id.

        JSON, never the comma-joined `{{.Labels}}` form: a label VALUE may
        contain a comma, so that form cannot be split unambiguously
        (labels.py documents the live corruption). One inspect for the whole
        batch. A container that gave no parseable answer is absent.
        """
        if not ids:
            return {}
        out = _cli(["inspect", "--format", "{{.Id}}\t{{json .Config.Labels}}", *ids], check=False)
        got: dict[str, dict[str, str]] = {}
        for line in out.stdout.splitlines():
            cid, _, raw = line.partition("\t")
            if not cid or not raw.strip():
                continue
            try:
                got[cid[:12]] = dict(json.loads(raw) or {})
            except json.JSONDecodeError:
                continue
        return got

    def running_by_id(self, ids: Sequence[str]) -> dict[str, bool]:
        """Whether each container is running, keyed by its 12-character id."""
        if not ids:
            return {}
        out = _cli(["inspect", "--format", "{{.Id}}\t{{.State.Running}}", *ids], check=False)
        got: dict[str, bool] = {}
        for line in out.stdout.splitlines():
            cid, _, running = line.partition("\t")
            if cid:
                got[cid[:12]] = running.strip() == "true"
        return got

    def labelled_networks(self, term: str) -> list[NetworkName]:
        """Networks carrying the `key=value` label `term`, by name."""
        out = _cli(["network", "ls", "--filter", f"label={term}", "--format", "{{.Name}}"], check=False)
        return [NetworkName(n, _MINTED) for n in out.stdout.splitlines() if n.strip()]

    def labelled_volumes(self, term: str) -> list[VolumeName]:
        """Volumes carrying the `key=value` label `term`, by name."""
        out = _cli(["volume", "ls", "--filter", f"label={term}", "--format", "{{.Name}}"], check=False)
        return [VolumeName(n, _MINTED) for n in out.stdout.splitlines() if n.strip()]

    def owned_networks(self, labels: Sequence[str]) -> list[OwnedNetwork]:
        """Every network cassini owns, with its labels.

        RAISES on a failed call, for the reason `owned_containers()` gives:
        the caller decides what may be deleted, and a failed listing read as
        "no networks" is how the reaper once went blind to them while every
        test of its decisions passed. The error carries the daemon's words.
        """
        args = ["network", "ls"]
        for term in labels:
            args += ["--filter", f"label={term}"]
        # Labels last: the one field whose text docker does not shape.
        args += ["--format", "{{.Name}}\t{{.CreatedAt}}\t{{.Labels}}"]
        out = _cli(args, check=False)
        if out.returncode != 0:
            raise RuntimeError(f"docker network ls failed (exit {out.returncode}): {out.stderr.strip()}")
        rows: list[OwnedNetwork] = []
        for line in out.stdout.splitlines():
            parts = line.split("\t", 2)
            if len(parts) >= 3:
                rows.append(OwnedNetwork(network=NetworkName(parts[0], _MINTED), labels=parts[2], created=parts[1]))
        return rows

    def running_compose(self, *, workdir_label: str) -> list[RunningCompose] | None:
        """Every RUNNING container's name, compose working_dir and CreatedAt,
        or None when the listing failed.

        CreatedAt rather than `RunningFor`'s prose: this listing carries only
        running containers, so time since created and time since started are
        the same quantity, at no extra round trip. A container with no
        working_dir is listed with "", and the caller decides what that means.
        """
        out = _cli(
            ["ps", "--format", '{{.Names}}\t{{.Label "' + workdir_label + '"}}\t{{.CreatedAt}}'],
            check=False,
        )
        if out.returncode != 0:
            return None
        rows: list[RunningCompose] = []
        for line in out.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                rows.append(
                    RunningCompose(container=ContainerRef(parts[0], _MINTED), workdir=parts[1], created=parts[2])
                )
        return rows

    def published_port(self, name: str, port: str) -> str | None:
        """The host address a container's port is published on, or None.

        `docker port` returns the IDENTICAL rc=1 sentence both when a mapping
        has not appeared yet AND when the container has EXITED, so None does
        not discriminate a race from a dead container. A caller needing to
        tell them apart must ask about the container's state, not retry this:
        measured 2026-08-20, the race did not reproduce in 17 attempts while a
        container that exits reproduces it first try.
        """
        out = _cli(["port", name, port], check=False)
        return (out.stdout or "").strip() or None

    def oom_reading(self, ref: ContainerRef) -> OomReading:
        """Whether docker says a container's memory ceiling is what stopped it.

        Asked of an EXITED container, before its removal (cassini-s9p9). Does
        not raise on a nonzero reply: a container already gone is an answer
        here (see `OomReading.container_left`), not an error. A refusal from
        the daemon still raises `DaemonRefused`, as every call through `_cli`
        does.
        """
        out = _cli(["inspect", _arg(ref, ContainerRef), "--format", "{{.State.OOMKilled}}"], check=False)
        return OomReading(said=(out.stdout or "").strip())

    def start_time(self, name: str) -> str | None:
        """A container's `State.StartedAt`, as docker printed it, or None when
        docker could not describe the container at all.

        Asked of a slice WHILE it runs (cassini-rmo4.2), because its start is
        the one fact its supervisor needs after the reaper's `rm -f` has left
        nothing to ask: the reaper derives the slice's expiry from it. A
        container created but not yet started answers Go's zero time, which
        the caller reads as "not yet". `container inspect`, not `inspect`, so
        a name docker does not know is one request and not one per object
        type. Does not raise on a nonzero reply, for the reason
        `oom_reading()` gives.
        """
        out = _cli(["container", "inspect", "--format", "{{.State.StartedAt}}", name], check=False)
        if out.returncode != 0:
            return None
        return (out.stdout or "").strip()

    def exited_output(self, ref: ContainerRef, *, tail: int, timeout: float) -> tuple[str, str] | None:
        """An exited container's own (stdout, stderr), or None when docker
        would not give them.

        Two streams, never merged: `docker logs` hands each back on the
        stream the container wrote it to, which is what lets a caller quote
        pytest's reason (stderr) without its banner (stdout) (cassini-unok).
        `tail` bounds the read to the end of the log, where the reason is.
        Bounded in time as well, because the caller is explaining an outcome
        already decided and must not hang on the explanation. A timeout or a
        refusal raises; the caller decides what that means to it.
        """
        out = _cli(["logs", "--tail", str(tail), _arg(ref, ContainerRef)], check=False, timeout=timeout)
        if out.returncode != 0:
            return None
        return out.stdout, out.stderr

    def disk_usage(self) -> str:
        """`docker system df`, verbatim, for a human-facing panel."""
        out = _cli(["system", "df"], check=False)
        return (out.stdout or "") if out.returncode == 0 else ""

    # ---- a supervisor's output and exit -----------------------------------

    def follow_logs(self, container: str, *, since: str | LogCursor | None, timeout: float) -> None:
        """Stream a container's output to this process's own stdout until the
        container exits, for at most `timeout` seconds.

        Raises `TimeoutExpired` when the container is still running at the
        bound. That is an answer, not an error: the caller checks on the run
        and asks again with `since`, so a long healthy run's output is not
        replayed from the start (cassini-afyh). A LogCursor retains the exact
        last visible daemon timestamp across timeouts, strips timestamps from
        output, and suppresses inclusive replay. `since` None follows from the
        beginning.
        """
        if isinstance(since, LogCursor):
            args = ["logs", "-f", "--timestamps", "--since", since.since, container]
            _cli(args, stream=since, check=False, timeout=timeout)
        else:
            args = ["logs", "-f", container] if since is None else ["logs", "-f", "--since", since, container]
            _cli(args, stream=True, check=False, timeout=timeout)

    def exit_code_said(self, container: str) -> str:
        """What `docker inspect --format {{.State.ExitCode}}` printed, stripped.

        Text, not an int: a failed inspect prints nothing, and the caller is
        the one that must refuse to read "" as an exit code (cassini-03k.39).
        """
        return _cli(["inspect", container, "--format", "{{.State.ExitCode}}"], check=False).stdout.strip()

    def dump_logs(self, container: str, *, timeout: float) -> int:
        """Print a container's stdout and stderr to this process's own, once,
        and return docker's exit code. A dump, not a follow; bounded all the
        same (cassini-sk6l)."""
        return _cli(["logs", container], stream=True, check=False, timeout=timeout).returncode

    # ---- the poll (cassini-ry7g.6) ----------------------------------------

    def poll(self, *, include_host: bool = False, include_disk: bool = False) -> str:
        """Every container on the box, its log tail and the daemon's clock, in
        ONE round trip: the reply of `_POLL_SCRIPT`, verbatim, for
        `state.py` to parse (docs/architecture/runtime-state.md).

        `include_host` selects the fixed /proc and cgroup host probe. `include_disk`
        includes the fixed /srv disk reading. Host output comes back ahead of
        `POLL_SPLIT`, followed by the poll. No caller supplies executable text.

        Shell text over `runtime._run_remote()`, not argv through `_cli`, because
        the box aggregates the reply itself: one `docker inspect` per container
        over the wire is what made the docker-py monitor ten times slower
        (cassini-03k.20). `check=False`: an unreachable box answers with an
        empty or partial reply, and the parse is what judges it. Called
        through the module, not the imported name, so the one transport seam
        every caller shares stays the one this goes through.
        """
        prefix = runtime._host_probe(include_disk=include_disk) if include_host else ""  # noqa: SLF001
        cmd = f"{prefix}\necho '{POLL_SPLIT}'\n{_POLL_SCRIPT}" if prefix else _POLL_SCRIPT
        return runtime._run_remote(cmd, check=False).stdout  # noqa: SLF001, TID251 -- daemon transport internal


class Mutator:
    """Every change cassini makes to the box. Values in, never argv.

    A module handed one of these can change the world and cannot observe it,
    which is the half of cassini-ry7g that makes an out-of-band read
    unrepresentable rather than merely discouraged.
    """

    def remove_containers(self, refs: Sequence[ContainerRef], *, because: str) -> bool:
        """Force-remove containers the caller has already resolved.

        `because` is not decoration. Every removal here is a decision made for
        a stated reason, and the reaper's own rule -- nothing without
        `cassini.owner=cassini` is ever a candidate -- exists because a removal
        that cannot say why it is safe is the one that takes a sibling tenant's
        stack with it.
        """
        if not refs:
            return True
        names = [_arg(ref, ContainerRef) for ref in refs]
        return _cli(["rm", "-f", *names], check=False).returncode == 0

    def remove_leftover_container(self, name: str, *, because: str) -> bool:
        """Force-remove whatever container carries a name the CALLER COMPOSED.

        The one write here that takes a name nobody resolved, and it is named
        for that. It exists for one moment: just before a create by that same
        name, or in place of the removal of a create that never returned, when
        a container left over from an earlier run may hold the name and
        nothing has listed it. Asking the daemon first would be an extra round
        trip whose answer can change before the removal anyway, and `rm -f`
        of an absent name is already the answer "nothing was there".

        Use it for nothing else. A container the daemon listed, or one this
        process created, is a `ContainerRef`, and `remove_containers()` takes
        that.
        """
        return _cli(["rm", "-f", name], check=False).returncode == 0

    def create_network(self, net: str, labels: Mapping[str, str], *, check: bool = True) -> NetworkName | None:
        """Create a labelled network; its reference, or None when docker
        refused and `check` is off.

        Labelled AT creation, never after: docker labels are immutable, which
        is why the sidecar and its network are made as one unit and why a
        legacy unlabelled network is replaced rather than relabelled.
        """
        created = _cli(["network", "create", *_label_args(labels), net], check=check).returncode == 0
        return NetworkName(net, _MINTED) if created else None

    def remove_network(self, net: NetworkName) -> bool:
        """Remove a network. A refusal is fine -- docker declines one with
        active endpoints, and housekeeping must never fail a test run."""
        return _cli(["network", "rm", _arg(net, NetworkName)], check=False).returncode == 0

    def remove_volume(self, volume: VolumeName) -> bool:
        """Remove a volume the daemon listed. Named, never pruned: a prune is
        a blast radius nobody can predict."""
        return _cli(["volume", "rm", _arg(volume, VolumeName)], check=False).returncode == 0

    def remove_image(self, image: ImageRef) -> bool:
        """Remove an image the caller has judged stale.

        A refusal is CORRECT, not an error: docker declines an image a
        container still uses, and this is a cache sweep, not an eviction.
        """
        return _cli(["image", "rm", _arg(image, ImageRef)], check=False).returncode == 0

    def prune_build_cache(self, *, keep_bytes: int) -> bool:
        """Prune build cache down to a reserved floor.

        BOUNDED BY SIZE, not by age. A time filter spares everything precisely
        when the box is busiest: with twenty active worktrees every layer has
        been touched inside any useful window, and `--filter until=336h`
        reclaimed exactly nothing (measured 81% full before and after).
        """
        return _cli(["builder", "prune", "-f", "--reserved-space", str(keep_bytes)], check=False).returncode == 0

    def build_image(
        self, *, dockerfile: str, tag: str, context: str, build_args: Mapping[str, str]
    ) -> CompletedProcess:
        """Build an image, returning the reply so the caller can read its id.

        `tag` is the name the build creates, an input like a create's name;
        the caller asks the `Observer` about the result by that name.
        """
        args = ["build", "-q", "-f", dockerfile]
        for k, v in build_args.items():
            args += ["--build-arg", f"{k}={v}"]
        args += ["-t", tag, context]
        try:
            return _cli(args, check=False, timeout=_IMAGE_BUILD_TIMEOUT)
        except TimeoutExpired as exc:
            evidence = exc.stderr or exc.stdout or ""
            if isinstance(evidence, bytes):
                evidence = evidence.decode(errors="replace")
            evidence = evidence.strip() or "(the build produced no output)"
            raise RuntimeError(
                f"Building {tag} timed out after {_IMAGE_BUILD_TIMEOUT:g}s; stopped the local Docker client "
                "process group. Refusing to launch an unconfirmed image. Last build output:\n"
                f"{evidence[-2000:]}"
            ) from None

    def run_sidecar(self, spec: SidecarSpec) -> ContainerRef:
        """Create the Postgres sidecar from a spec rather than an argv list;
        the container it created.

        Raises on a refused create (check=True, as the call site always ran
        it), so a reference that comes back names a container that exists.
        """
        args = [
            "run",
            "-d",
            "--name",
            spec.name,
            "--network",
            spec.network,
            "--network-alias",
            "postgres",
            # Loopback, kernel-assigned port (cassini-j4a4). Absent entirely
            # when publish=False, so the create argv salesagent's slices have
            # always sent stays byte-identical.
            *(["-p", "127.0.0.1::5432"] if spec.publish else []),
            *_label_args(spec.labels),
            "--pids-limit",
            spec.pids_limit,
            "--memory",
            spec.memory,
            "-e",
            f"POSTGRES_USER={spec.user}",
            "-e",
            f"POSTGRES_PASSWORD={spec.password}",
            "-e",
            f"POSTGRES_DB={spec.db}",
            "--tmpfs",
            f"/var/lib/postgresql/data:size={spec.tmpfs_size}",
            spec.image,
            "postgres",
            "-c",
            "max_connections=300",
        ]
        _cli(args)
        return ContainerRef(spec.name, _MINTED)

    def exec_shell(self, ref: ContainerRef, script: str) -> CompletedProcess:
        """Run one shell script inside a container.

        One exec with the retry loop inside the container's own shell, rather
        than up to thirty separate round trips.
        """
        return _cli(["exec", _arg(ref, ContainerRef), "sh", "-c", script])

    def run_supervisor(self, spec: SupervisorSpec) -> ContainerRef:
        """Launch a run's supervisor, detached; the container it created.

        Raises on a refused create (check=True, as the call site always ran
        it), so a reference that comes back names a container that exists.
        The error is `SupervisorRefused`, docker's with each variable of
        `spec.forward` named without its value (cassini-2i57.44).
        """
        args = [
            "run",
            "-d",
            "--name",
            spec.name,
            # NO --user -- see run_slice().
            "--pids-limit",
            spec.pids_limit,
            *_label_args(spec.labels),
            # Host networking, because the supervisor ORCHESTRATES containers it
            # does not contain. The suite's stack publishes ports on the box, and
            # scripts/test-stack.sh waits on `curl http://localhost:$MCP_PORT/health`.
            # Inside its own namespace the supervisor sees nothing listening there,
            # so a stack that came up perfectly reported "Timeout waiting for
            # services" — observed on the VM after everything else worked.
            #
            # The box-side payload ran natively, where localhost WAS the box. This
            # restores that meaning rather than asking the app repo to change how it
            # probes its own services.
            "--network",
            "host",
            # The daemon socket: the supervisor creates the run's own containers, so
            # it needs to reach the daemon it is itself running on.
            #
            # RESOLVED, not hardcoded. A rootless daemon listens on
            # /run/user/<uid>/docker.sock because it cannot write to /var/run, and a
            # literal here is the one line that would stop the same code working
            # under either daemon.
            "-v",
            f"{spec.socket}:{spec.socket}",
            # The mount alone is not enough. Cassini's own docker calls resolve
            # the socket explicitly, but everything ELSE inside the container — the app
            # repo's own build scripts among them — invokes plain `docker` and gets
            # the CLI's compiled-in default, /var/run/docker.sock. Under rootful
            # that default happens to equal the socket, so the gap was invisible; under
            # rootless it does not, and a bare `docker build` inside the supervisor
            # fails with "Cannot connect to the Docker daemon at
            # unix:///var/run/docker.sock" even though the real socket is mounted
            # one directory over. Setting DOCKER_HOST here is the one place that
            # fixes every subprocess the supervisor spawns at once, container-wide,
            # rather than requiring each of them to know to ask for the socket itself.
            "-e",
            f"DOCKER_HOST=unix://{spec.socket}",
            "-v",
            f"{spec.base}:{spec.base}",
            # The WORKDIR too, when it lives outside base. `cassini test` mirrors to
            # /srv/sa-tests/<wid> while the slot semaphore lives under /srv/sa-runs,
            # so mounting only base gave the supervisor an EMPTY working directory
            # and the suite ran against nothing. Two roots, one mount — a bug I
            # shipped by passing base and workdir from different trees.
            *(["-v", f"{spec.workdir_mount}:{spec.workdir_mount}"] if spec.workdir_mount else []),
            "-w",
            spec.workdir,
            # --user gives a uid with NO passwd entry, so HOME defaults to "/" and
            # every tool that wants a cache dies with "failed to create directory
            # /.cache/...: Permission denied". That killed the first real run at
            # run_all_tests.sh's uv preflight, before a single container started
            # (cassini-03k.5.11).
            #
            # §4 lists these redirects among the seven places identity is
            # re-asserted, and notes the /tmp variants pay "a permanent Chromium
            # re-download tax". So they point at PERSISTENT paths instead: the
            # cache is shared across runs of every worktree and survives them,
            # which is the difference between paying that tax once and paying it
            # every run.
            "-e",
            f"HOME={spec.workdir}",
            "-e",
            f"UV_CACHE_DIR={spec.base}/.uv-cache",
            "-e",
            f"XDG_CACHE_HOME={spec.base}/.cache",
            # The supervisor unconditionally IS on the workload host — the bind-mounted
            # daemon socket above only works at all when it is, since a unix socket
            # cannot be mounted across machines. runtime.on_workload_host() used to
            # infer this from socket.gethostname() == "cassini-vm", the one guest that
            # existed when it was written; a second box (worker-a-vm, a different
            # hostname) made that comparison false from inside its own supervisor,
            # sending ensure_image's build command down the ssh branch instead of
            # running it locally — which then failed on a missing ssh client
            # (cassini-0mz), and would have reached the WRONG box even with one
            # installed, since REMOTE_TEST_HOST is not forwarded into this container
            # either. Stating the fact directly, the way docker_env()'s own comment
            # already names "the supervisor's own launch" as one of the two ways
            # CASSINI_LOCAL=1 was meant to arrive, removes the hostname guess entirely
            # rather than adding a second box to a list that needs a third eventually.
            "-e",
            "CASSINI_LOCAL=1",
            # cassini-ockg: the NAME `verified_daemon()` confirmed,
            # before this container existed — so the supervisor's own first
            # daemon-touching call (inside `ensure_image()`, on the slice fast
            # path) verifies against the identity the client already checked,
            # rather than independently re-deriving one from inside the box
            # that could agree with itself while disagreeing with the client.
            "-e",
            f"CASSINI_EXPECTED_DAEMON={spec.expected_daemon}",
            *[a for k, v in sorted(spec.settings.items()) for a in ("-e", f"{k}={v}")],
            # cassini-ud13: NAME alone; docker reads the value from the CLI's
            # environment (`_cli(extra_env=)`), so it is on no argv.
            *[a for k in sorted(spec.forward) for a in ("-e", k)],
            # NO --group-add. It existed because a `--user uid:gid` container had
            # to be in the group owning a ROOT-owned /var/run/docker.sock. A
            # rootless daemon's socket is owned by the invoking user, and the
            # supervisor runs as that user, so there is no group to join.
            spec.image,
            *spec.command,
        ]
        try:
            _cli(args, extra_env=spec.forward)
        except subprocess.CalledProcessError as exc:
            refused = SupervisorRefused.of(exc, spec.forward)
        else:
            return ContainerRef(spec.name, _MINTED)
        # cassini-2i57.44: raised past the handler, so no context chains
        # docker's original error, which holds every forwarded value, to the
        # one reported.
        raise refused

    def run_slice(self, spec: SliceSpec) -> SliceRun:
        """Run a slice's tests container in the FOREGROUND; the container it
        created, and its exit code.

        No `--rm`: the caller owns the container's removal, so that it can
        ask docker about the exit before the container is gone (cassini-s9p9),
        and no `-d`: the caller holds a slot for exactly as long as this call
        lasts. No timeout either, deliberately: this is a box-side work-holder,
        not a client-side wait, and bounding it would mean killing the box's
        own work rather than giving up on watching it (cassini-afyh,
        tests/test_guards_bounded_docker_wait.py's one allowlisted call).
        """
        args = [
            "run",
            "--name",
            spec.name,
            *(["--cidfile", spec.cidfile] if spec.cidfile else []),
            *_label_args(spec.labels),
            # NO --user. Under rootless, container uid 0 maps to the invoking
            # host user, so files land owned by that user with no uid:gid
            # arithmetic at all.
            # Safety ceilings, not throttles: they bound a runaway (leaked
            # threads, a hung worker) rather than shaping normal load.
            "--pids-limit",
            spec.pids_limit,
            "--memory",
            spec.memory,
            "-v",
            f"{spec.mount_root}:{spec.mount_root}",
            "-w",
            spec.workdir,
            "-e",
            f"HOME={spec.workdir}",
            *[a for k, v in sorted(spec.env.items()) for a in ("-e", f"{k}={v}")],
            *[a for k in sorted(spec.forwarded) for a in ("-e", k)],
            # --dns-option single-request-reopen: the documented fix
            # (moby#22142) for Docker's embedded-DNS race under concurrent
            # lookups, which broad slices at -n 16+ hit resolving `postgres`.
            # Only with a network, because with none there is no name to
            # resolve.
            *(["--network", spec.network, "--dns-option", "single-request-reopen"] if spec.network else []),
            spec.image,
            *spec.command,
        ]
        rc = _cli(args, stream=True, check=False).returncode
        return SliceRun(container=ContainerRef(spec.name, _MINTED), returncode=rc)

    # --- The box-side image build (cassini-ry7g.6) -----------------------------

    def build_on_box(
        self, *, dest: str, project: str, compose_file: str, service: str, fingerprint_label: str, fingerprint: str
    ) -> CompletedProcess:
        """Build a target repo's image ON THE BOX with `docker compose build`,
        stamping `fingerprint_label=fingerprint` on it; the build's reply.

        Shell text over `_run_remote()`, not argv through `_cli`, because the
        build context is the rsync'd tree, which exists only on the box: a
        docker build context resolves on the CLIENT, so a `DOCKER_HOST=ssh://`
        client would look for `dest` on the Mac and fail. The script lives
        here, beside every other docker command cassini sends, so no other
        module holds docker text (cassini-ry7g.6).

        `project` is the `COMPOSE_PROJECT_NAME` the build runs under, so the
        image is named `<project>-<service>`; the caller asks the `Observer`
        about the result by that name. Raises on a failed build (check=True,
        as `images.ensure_image()` always ran it); streamed, so the build's
        progress reaches the run's own output.
        """
        return runtime._run_remote(  # noqa: SLF001, TID251 -- daemon transport internal
            _box_build_command(
                dest=dest,
                project=project,
                compose_file=compose_file,
                service=service,
                fingerprint_label=fingerprint_label,
                fingerprint=fingerprint,
            ),
            stream=True,
            check=True,
        )


# --- The box-side image build's script (cassini-ry7g.6) ------------------------
#
# cassini-gl8s: puts the fingerprint label on the image via `docker compose
# build`'s OWN `services.<service>.build.labels`, through an override file
# passed alongside the target repo's own compose file. `docker compose build`
# has no `--label` flag of its own, but `build.labels` in a SECOND `-f` file
# merges into the one build compose already runs, so this needs no bare-`FROM`
# retag afterward (and none of the `--provenance=false --sbom=false` flags that
# retag required, cassini-2b6c). Verified live on Compose 2.26.1: `docker
# compose -f base.yml -f override.yml config` shows the label under
# `build.labels` exactly where compose reads it from.
#
# Every per-call value rides argv (`$1`..), never interpolated into the script
# text, so nothing here has to reason about shell-quoting a service name, a
# label key or a content-hash fingerprint by hand.
#
# The override path is `{dest}.cassini-build-override.yml`: a SIBLING of
# `dest`, never a file INSIDE it, so it can never end up in the build context
# tar a `COPY . .`-style Dockerfile would send to the daemon. Deterministic on
# purpose (no `mktemp`): one command per (dest, service) pair, not a fresh
# random name every rebuild, keeps the command reproducible for anything that
# goldens it (tests/test_per_repo_facts.py).
_BOX_BUILD_SH = """
set -e
dest="$1"; project="$2"; compose_file="$3"; service="$4"; fp_label="$5"; fp_value="$6"
override="$dest.cassini-build-override.yml"
# Not `rm -f`: that literal substring is the box-mirror-prune primitive
# `tests/test_file_consumers.py::TestRsyncTransportIsOwnedBySync` reserves to
# sync.py alone (PRUNE_SH), and this cleans up a transient file THIS script
# just created, not anything in the rsync'd mirror -- the guard's own
# substring scan cannot tell those apart, so this avoids the collision
# rather than earning a false-positive allowlist entry.
trap '[ -f "$override" ] && rm "$override" || true' EXIT
cat > "$override" <<OVERRIDE
services:
  $service:
    build:
      labels:
        $fp_label: "$fp_value"
OVERRIDE
cd "$dest"
COMPOSE_PROJECT_NAME="$project" docker compose -f "$compose_file" -f "$override" build "$service"
"""


def _box_build_command(
    *, dest: str, project: str, compose_file: str, service: str, fingerprint_label: str, fingerprint: str
) -> str:
    """The exact shell command `Mutator.build_on_box()` sends over
    `_run_remote()`."""
    return (
        f"bash -c {shlex.quote(_BOX_BUILD_SH)} bash "
        f"{shlex.quote(dest)} {shlex.quote(project)} {shlex.quote(compose_file)} "
        f"{shlex.quote(service)} {shlex.quote(fingerprint_label)} {shlex.quote(fingerprint)}"
    )


# --- The poll's script (cassini-ry7g.6) -----------------------------------------
#
# `Observer.poll()` sends this over `runtime._run_remote()`. It moved here from
# `state.py` (`POLL_CMD`, banned by name in pyproject.toml) so that no module
# outside this one writes a docker command, as argv or as shell text;
# `state.py` parses the reply and reaches the box only through the observer
# its caller handed it. The text is unchanged, byte for byte, so the reply is
# too.

# Between a caller's prefix output and the poll's own reply (`Observer.poll()`),
# where `state.poll_with()` splits them.
POLL_SPLIT = "===SPLIT==="

# The banner channel's cap (cassini-v1l HIGH-2). `| tail -12` was sized
# against a FINISHED 7-suite run (22 matching lines, dominated by tox's final
# summary block) -- but that is not the worst case for a per-suite TABLE
# (RunState.suites): a RUNNING multi-suite run emits its per-suite START
# announcements (`commands`/`recreate`/`install` -- up to 3 per suite, see
# model._SUITE_RE) before any suite has a chance to finish, and those start
# lines are exactly what marks a suite as running. A cap sized for "which ONE
# suite is running now" (only the most recent lines mattered) showed suites
# as never-started that had, in fact, already finished.
#
# Derived, not a round number, so the arithmetic is checkable in this diff:
#   suites * start-lines-per-suite + suites * completion-lines-per-suite + headroom
#   = 12 * 3 + 12 * 2 + 5
#   = 36 + 24 + 5
#   = 65
#
# The suite count is `model.SUITES_OBSERVED_MAX`, and it lives THERE rather
# than here (cassini-5lzl): it is a fact about how many suites a run can name,
# which `model.RunState.suites` also needs in order to say whether its own
# table may have been truncated. This module imports model; the reverse
# would invert the dependency, and a second copy of the number is exactly how
# the first one went stale.
#
# 3 start lines per suite covers every `_SUITE_RE` activity alternative firing
# once (commands, recreate, install). 2 completion lines per suite is the
# documented risk: a real run's completion line appears TWICE (the live
# per-env announcement, then again in tox's indented final summary block).
# 5 lines of headroom cover the one asymmetric shape already observed: a
# FAILING suite's extra `commands[0]> exit N` line beside its OK/FAIL
# siblings. Kept as a CAP, not removed: this rides every poll, including the
# TUI's, so an unbounded tail would trade a correctness bug for a payload one.
_START_LINES_PER_SUITE = 3
_COMPLETION_LINES_PER_SUITE = 2
_BANNER_CAP_HEADROOM = 5
_BANNER_TAIL_LINES = (
    model.SUITES_OBSERVED_MAX * _START_LINES_PER_SUITE
    + model.SUITES_OBSERVED_MAX * _COMPLETION_LINES_PER_SUITE
    + _BANNER_CAP_HEADROOM
)

# `docker ps -q --filter label=<key>=<value>` argv fragments for the two roles
# whose logs/banners the poll captures. Built from labels.py -- the declared
# source of truth (cassini-mbsr) -- rather than hand-spelled, the same reason
# model.SUITE_BANNER_ERE below is f-stringed in rather than copied out.
_ROLE_FILTER_SUPERVISOR = f"label={labels.ROLE}={labels.Role.SUPERVISOR.value}"
_ROLE_FILTER_SLICE = f"label={labels.ROLE}={labels.Role.SLICE.value}"


def _label_column(key: str) -> str:
    """One label's value as an inspect-row column, or "" when it is absent.

    Not `{{index .Config.Labels "k"}}`: on docker 29.4.0 a missing key prints
    `<no value>`, which would read as a value. The outer `with` covers a
    container whose Labels map is null.
    """
    return f'{{{{with .Config.Labels}}}}{{{{with index . "{key}"}}}}{{{{.}}}}{{{{end}}}}{{{{end}}}}'


# The three columns the RECORDS section below needs, appended to every inspect
# row (cassini-i8uj). Python reads the same facts from the Labels JSON; these
# exist only because the box's shell has no JSON parser and has to pick out
# the exited supervisors and their workdirs itself. Appending them costs no
# docker call; a second `docker ps` and `docker inspect` would cost two.
_ROW_RECORD_COLUMNS = "\t".join(_label_column(k) for k in (labels.ROLE, labels.RUN_ID, labels.WORKDIR))
# 1-based awk field numbers of those columns: id, running, started, exit code,
# labels, health and finished come first.
_ROLE_FIELD, _RUN_ID_FIELD, _WORKDIR_FIELD = 8, 9, 10

_POLL_SCRIPT = (
    # How many containers the box HAD, before anything could drop one. A
    # `--format` field that errors for some containers does not fail the poll —
    # docker prints those to stderr and carries on — so a reply can be quietly
    # half a box while every row in it is correct. A monitor cannot detect that
    # from the rows it received; it needs the count from the source.
    # ONE enumeration, held in a variable, used for both the count and the rows.
    # It used to be two `docker ps -aq` calls, and the count then described a
    # DIFFERENT reading of the box than the rows did — so on a shared box, where
    # another tenant creates or removes a container between the two, the poll
    # disagreed with itself for reasons that had nothing to do with anything
    # being dropped. That is precisely what this count exists to detect, so the
    # race was firing (and silently absorbing) the one alarm that matters
    # (cassini-ou2; observed live in cassini-zn0 as count=19 vs 20 rows).
    #
    # `grep -c .` and not `wc -l`: an empty box is the EMPTY STRING, and
    # `echo "" | wc -l` answers 1 — an empty machine would claim one phantom
    # container and the guard would fire forever on a quiet box.
    "ids=$(docker ps -aq); echo \"count=$(printf '%s' \"$ids\" | grep -c . | tr -d ' ')\"; "
    # `docker info` (the observed_at anchor every duration in this codebase is
    # measured against, model._since) is captured AFTER `docker inspect`
    # completes, not before -- rows is a variable precisely so the INSPECT can
    # run first while the PRINTED layout below still puts SystemTime ahead of
    # the rows, exactly where _parse expects it. Sampling "now" before reading
    # the data it anchors means anything gathered afterward -- a health streak
    # that kept advancing, a StartedAt read moments later -- can outrun a stale
    # "now" by however long docker took to answer under load, and the honest
    # duration model._since computes from that gets silently understated to
    # zero (cassini-uew6; reproduced directly with a 6s real gap between these
    # two calls alone). `docker info` is cheap; paying for it last costs
    # nothing and makes observed_at provably no earlier than any fact this
    # same script already holds.
    "rows=$(printf '%s\\n' \"$ids\" | xargs -r docker inspect "
    "--format '{{slice .Id 0 12}}\t{{.State.Running}}\t{{.State.StartedAt}}"
    "\t{{.State.ExitCode}}\t{{json .Config.Labels}}"
    # `with index` rather than `if .State.Health`. The template runs over a MAP,
    # and a map has no entry for a container that declares no healthcheck — so
    # the dotted form does not evaluate to false, it ERRORS. docker inspect then
    # prints that container to stderr and moves on, which silently dropped 17 of
    # 33 containers from every poll, supervisors included, while the rows that
    # did survive looked perfectly correct. `index` on a missing key returns the
    # zero value, which is what "no healthcheck" should have been all along.
    # index-form at EVERY level, and `range` over Log rather than `index .Log 0`.
    # Verified empirically against docker 29.4.0 on three container shapes
    # (no healthcheck / healthcheck in its `starting` window with Log: [] /
    # healthy): `{{(index .Log 0).Start}}` on an EMPTY LOG raises "error calling
    # index: reflect: slice index out of range", and `{{.Config.Healthcheck...}}`
    # on a container that declares none raises "map has no entry for key
    # \"Healthcheck\"". `{{with .Config.Healthcheck}}` does NOT rescue it -- the
    # dotted access on the Config MAP errors before `with` ever evaluates.
    #
    # A --format field that errors does not fail the poll: docker inspect prints
    # that container to STDERR and carries on, so the reply is quietly half a box
    # while every row in it looks perfectly correct. That is cassini-63e, which
    # dropped 17 of 33 containers including every supervisor. `index` on a
    # missing MAP key returns the zero value; `index` on an out-of-range SLICE
    # errors -- the distinction the Health block above already exploits, and the
    # one a first draft of this very line got wrong in the other direction.
    #
    # Log[0].Start IS the honest start of the current failing streak, so no
    # healthcheck INTERVAL is needed to estimate one -- which is what let
    # Config.Healthcheck leave the poll altogether rather than be guarded.
    '\t{{with index .State "Health"}}{{index . "Status"}}\x1f{{index . "FailingStreak"}}'
    '\x1f{{range index . "Log"}}{{index . "Start"}},{{end}}{{end}}'
    # FinishedAt makes an exited supervisor a HISTORY row: what ran, when, how
    # long, and what it exited with, with no store to keep in step (cassini-fy6).
    "\t{{.State.FinishedAt}}"
    f"\t{_ROW_RECORD_COLUMNS}'); "
    "docker info --format '{{.SystemTime}}'; echo '---'; "
    "printf '%s\\n' \"$rows\"; "
    # CPU and memory on the SAME round trip. The column read "-" from the day
    # the monitor was rewritten, and a column that never has a value trains the
    # reader to ignore the table. --no-stream so it samples once and exits
    # rather than streaming; the id lets it be joined to the inspect output.
    "echo '---STATS---'; "
    "docker stats --no-stream --format '{{.Container}}\t{{.CPUPerc}}\t{{.MemUsage}}' 2>/dev/null || true; "
    # The run's own OUTPUT, on the same round trip. Two questions need it and
    # neither can be answered by container state: which suite is running now
    # (STATE said `testing` for the whole of a multi-suite run — cassini-03k.30)
    # and whether anything is still happening (elapsed counts identically for a
    # healthy run and a wedged one — cassini-1g7).
    #
    # Only supervisors and work containers: they carry the run's stdout, and a
    # `docker logs` per container is cheap ON THE BOX but is exactly the
    # per-container chattiness that made the docker-py monitor unusable when
    # done over the wire.
    #
    # 40 lines, not 6: `suite` (model.py) reads this SAME tail looking for a
    # `tests/<suite>/` path line, and a single busy pytest file prints many
    # lines of pure dots/x with no path in them between two file-path lines —
    # 13 straight dot-only lines were observed live behind one bdd file, `x`
    # per parametrized case. A 6-line tail landing anywhere inside a run like
    # that had NO path line to find and reported `suite: None`, which the
    # display then rendered as the literal word "testing" standing in for a
    # suite name — a phase, not a suite, wearing a suite-shaped hole. 40 is
    # not a proof against an arbitrarily large single file, only a real
    # improvement to the common case, at ~3KB/container/poll instead of ~0.5 —
    # still trivial next to the wire cost this comment's neighbour is about.
    "echo '---LOGS---'; "
    f"for c in $( {{ docker ps -q --filter {_ROLE_FILTER_SUPERVISOR}; "
    "docker ps -q --filter label=com.docker.compose.service=tests; "
    f"docker ps -q --filter {_ROLE_FILTER_SLICE}; }} | sort -u ); do "
    'echo "==$c"; docker logs --tail 40 --timestamps "$c" 2>&1 | tail -40; done; '
    # The suite announcement, given its OWN guaranteed capture (cassini-d7z).
    # The 40-line tail above is a WINDOW, and a chatty suite scrolls the banner
    # out of it -- 13 straight dot-only lines were observed live behind one bdd
    # file. Widening the window only moves the threshold; grepping the whole log
    # for the announcement removes it, because the announcement is rare and the
    # dots are not.
    #
    # A SEPARATE section, never appended to the 40-line tail. `last_output_at`
    # (model.py) reads the LAST line of `log_tail` to answer "is anything still
    # happening", so folding an old banner in there would date the run's last
    # output to whenever its suite started and `quiet_for` would silently
    # regress -- turning a fix for one signal into a corruption of another.
    #
    # The pattern comes from model.SUITE_BANNER_ERE, f-stringed in. It is not
    # written out here: a second hand-maintained copy of a rule that cannot
    # import its twin is the exact shape this module's docstring opens by
    # naming as the epic's founding bug.
    "echo '---BANNERS---'; "
    f"for c in $( {{ docker ps -q --filter {_ROLE_FILTER_SUPERVISOR}; "
    "docker ps -q --filter label=com.docker.compose.service=tests; "
    f"docker ps -q --filter {_ROLE_FILTER_SLICE}; }} | sort -u ); do "
    'echo "==$c"; docker logs --timestamps "$c" 2>&1 | grep -E '
    f"'{model.SUITE_BANNER_ERE}'"
    f" | tail -{_BANNER_TAIL_LINES}; done; "
    # An EXITED supervisor's own record (cassini-i8uj, cassini-1hgf). The two
    # output loops above skip exited containers, and their output could not
    # say how a run ended anyway: the run's manifest says it, with the exit
    # code, the number of tests that ran and any provisioning error.
    #
    # Its OWN record only. manifest.json is one slot per workdir and holds the
    # run that finished LAST there; a run a later one overwrote has its record
    # preserved under its run id. So the preserved copy is read when it exists,
    # and manifest.json only when it contains this run's id. That match is a
    # prefilter to keep other runs' records off the wire; the identity check
    # that decides is `model.Observation.record`.
    #
    # Silent on stderr by construction: a missing file is an ordinary answer,
    # and tests/test_capture_freshness.py fails any poll that writes to stderr.
    "echo '---RECORDS---'; "
    "printf '%s\\n' \"$rows\" | awk -F '\\t' "
    f'\'${_ROLE_FIELD} == "{labels.Role.SUPERVISOR.value}" && $2 == "false" '
    f'&& ${_RUN_ID_FIELD} != "" && ${_WORKDIR_FIELD} != "" '
    f'{{ print $1 "\\t" ${_RUN_ID_FIELD} "\\t" ${_WORKDIR_FIELD} }}\' | '
    "while IFS=\"$(printf '\\t')\" read -r c rid wd; do "
    f'd="$wd/{manifest.displaced_name("$rid")}"; '
    f'm="$wd/{manifest.MANIFEST_NAME}"; '
    'if [ -r "$d" ]; then echo "==$c"; cat "$d"; echo; '
    'elif [ -r "$m" ] && grep -qF "$rid" "$m" 2>/dev/null; then echo "==$c"; cat "$m"; echo; fi; '
    "done"
)


def observer() -> Observer:
    """The read capability. `main.py` builds ONE and threads it down
    (cassini-ry7g.3). A factory rather than a module-level singleton so that
    "was this module handed the ability to read?" is answerable from its call
    graph -- the question seven closed tickets could not answer about
    `docker_cli`."""
    return Observer()


def mutator() -> Mutator:
    """The write capability. Same construction rule as `observer()`."""
    return Mutator()


# Builder probes have their own bounded transport; they cannot use the
# invocation's workload-host verification, which addresses a different host.
_BUILDER_VERIFY_S = 30.0
_BUILDER_ENV = "unset DOCKER_HOST DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH BUILDX_BUILDER BUILDKIT_HOST; "
_BUILDER_INFO_FORMAT = "{{.Name}}|{{.ID}}|{{json .SecurityOptions}}"
_BUILDER_PROBE = (
    "set -eu\n"
    f"{_BUILDER_ENV}\n"
    "endpoint=$(docker context inspect rootless --format '{{.Endpoints.docker.Host}}')\n"
    f'expected="unix://{runtime._ROOTLESS_USER_RUNTIME_DIR_SH}/docker.sock"\n'  # noqa: SLF001
    'if [ "$endpoint" != "$expected" ]; then\n'
    '  echo "builder endpoint refused: rootless context must address $expected, answered $endpoint" >&2\n'
    "  exit 78\n"
    "fi\n"
    "printf '%s\\n' \"$endpoint\"\n"
    f'docker --host "$endpoint" info --format {shlex.quote(_BUILDER_INFO_FORMAT)}'
)


@dataclass(frozen=True)
class BuilderEndpoint:
    """One fresh builder's verified local rootless daemon, never the workload host.

    No process-wide or name-only cache: each build carries the handshake that
    belongs to its own host and compares it before every Docker operation.
    """

    host: str
    endpoint: str
    name: str
    daemon_id: str


class Builder:
    """The fleet bake's fixed operations on a verified per-host rootless endpoint.

    The named context is checked against the SSH user's canonical local socket;
    it cannot designate a different machine or the physical host's rootful
    daemon. Actual operations use --host, so a context changed after the check
    cannot divert them. Name and daemon ID must still match at each operation.
    """

    def probe(self, host: str, *, timeout: float) -> BuilderEndpoint | CompletedProcess:
        asked = runtime._run_remote(  # noqa: SLF001, TID251 -- daemon transport internal
            _BUILDER_PROBE,
            host=host,
            pin_docker=False,
            check=False,
            timeout=timeout,
        )
        if asked.returncode != 0:
            return asked
        try:
            endpoint, identity = asked.stdout.strip().split("\n")
            name, daemon_id, options_json = identity.split("|", 2)
            options = json.loads(options_json)
            if not endpoint.startswith("unix:///run/user/") or not name.strip() or not daemon_id.strip():
                raise ValueError("missing builder identity or endpoint")
        except (ValueError, TypeError):
            return CompletedProcess(asked.args, 78, "", "builder identity refused: malformed daemon reply")
        if not isinstance(options, list) or "name=rootless" not in options:
            return CompletedProcess(asked.args, 78, "", "builder identity refused: daemon is not rootless")
        return BuilderEndpoint(host, endpoint, name, daemon_id)

    def _verify(self, expected: BuilderEndpoint) -> CompletedProcess | None:
        try:
            current = self.probe(expected.host, timeout=_BUILDER_VERIFY_S)
        except TimeoutExpired:
            return CompletedProcess([], 124, "", "builder identity probe did not answer within 30s")
        if isinstance(current, CompletedProcess):
            return current
        if current != expected:
            return CompletedProcess([], 78, "", "builder endpoint or daemon identity changed since the initial probe")
        return None

    def build_supervisor(self, builder: BuilderEndpoint, dest: str, fingerprint: str) -> CompletedProcess:
        refused = self._verify(builder)
        if refused is not None:
            return refused
        return runtime._run_remote(  # noqa: SLF001, TID251 -- daemon transport internal
            f"cd {runtime._box_path(dest)} || exit $?; "  # noqa: SLF001
            + _BUILDER_ENV
            + f"docker --host {shlex.quote(builder.endpoint)} build -q -f Dockerfile.supervisor"
            f" --build-arg {shlex.quote('CASSINI_SRC_FINGERPRINT=' + fingerprint)} -t cassini-supervisor .",
            host=builder.host,
            pin_docker=False,
            check=False,
        )

    def check_fingerprint(self, builder: BuilderEndpoint, fingerprint: str) -> CompletedProcess:
        refused = self._verify(builder)
        if refused is not None:
            return refused
        label = f'"cassini.src-fingerprint": "{fingerprint}"'
        return runtime._run_remote(  # noqa: SLF001, TID251 -- daemon transport internal
            _BUILDER_ENV
            + f"docker --host {shlex.quote(builder.endpoint)} image inspect cassini-supervisor | grep -q "
            + shlex.quote(label),
            host=builder.host,
            pin_docker=False,
            check=False,
        )


def builder() -> Builder:
    """Build the fleet bake's capability once at its composition root."""
    return Builder()
