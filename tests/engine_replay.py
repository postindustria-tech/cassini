"""Record and replay the Docker Engine API, with the real `docker` CLI in the loop.

cassini-5zqh. A replay test runs cassini's own code, which runs the real
`docker` binary, which speaks HTTP to `DOCKER_HOST=tcp://127.0.0.1:<port>`.
That port is this module. While RECORDING it is a reverse proxy in front of a
disposable dind daemon and keeps every exchange; while REPLAYING it answers
each request with the bytes the daemon sent for the same request. Nothing in
between is faked, so cassini's `--format` templates and `--filter` arguments,
and the CLI's own translation of an argv into API calls, run for real every
time. docs/architecture/test-strategy.md ("Replay: recordings that stay
realistic", and "Replay decisions, measured") is the design this implements.

## Why not mitmproxy

The design named mitmproxy's reverse mode. Measured 2026-11-23 (mitmproxy
12.3.1, docker CLI 29.4.0): an attached `docker run` through it never returned.
The CLI hijacks `POST /containers/{id}/attach` with `Upgrade: tcp` and, having
no stdin to send, half-closes its write side at once; mitmproxy turned that
half-close into a full close of both connections 3 ms after the 101, so the
container's output and exit never arrived (killed at 565 s). A slice's
foreground `docker run` IS that call. This module is the smallest proxy that
carries it: HTTP/1.1 framing (Content-Length, chunked, read-to-close, 101), the
half-close passed on, every piece relayed as it arrives. It parses only what
Go's net/http client and server send each other.

## Keys, not age, and not call order

A recording is matched by what was asked, never by when it was made: the
method, the path with its API-version prefix, the sorted query, a hash of the
normalised body, and a count for repeated identical requests. Identical
requests are answered in the order they were recorded, so a loop that asks
until the daemon says "ready" sees the answers it saw live. Requests on
different keys may arrive in any order, which is what lets the concurrent
connections of one `docker run` (an attach, a wait and a start) replay
deterministically.

A request with no recording is answered with an error naming the scenario to
re-record, and counted: `Replay.check()` fails the test on it, and on any
recorded exchange the code no longer asked for (a DROPPED query is how the
reaper once went blind to networks).

## Raw bytes on disk, normalisation only when comparing

The response head and body are committed exactly as the daemon sent them,
chunk framing included. `normalise()` runs only inside a comparison: on request
bodies before they are hashed into a key (a label stamped with today's expiry
must match the one stamped at recording time), and between a committed
recording and a fresh one (`comparable()`). Ids become `<id1>`, `<id2>` in
order of first appearance, timestamps become `<time>`, machine figures
become `<n>`, and a slice's scratch `--cidfile` path becomes `<cidfile>`.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import re
import threading
from collections import defaultdict
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

SCENARIOS = Path(__file__).parent / "data" / "engine"
RERECORD = "python tests/capture.py --scenario {name}"

# --------------------------------------------------------------- normalising

_LONG_ID = re.compile(r"\b[0-9a-f]{64}\b")
_SHORT_ID = re.compile(r"\b[0-9a-f]{12}\b")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})")
# Figures that describe the machine at the moment of the reading: CPU, memory,
# sizes, pids and unix times, reduced to their type.
_FIGURE = re.compile(
    r'("(?:cpu_usage|total_usage|usage_in_kernelmode|usage_in_usermode|system_cpu_usage|online_cpus|usage|'
    r"max_usage|limit|MemTotal|NCPU|NGoroutines|NFd|NEventsListener|Created|SizeRw|SizeRootFs|Size|"
    r'SharedSize|VirtualSize|Pid)"\s*:\s*)-?\d+(?:\.\d+)?'
)
# Where the docker CLI was told to write a container's id (`--cidfile`): a
# scratch file of whichever process ran the slice (cassini-rmo4.2), so it names
# a different temporary directory every time. The CLI sends it in the create's
# HostConfig, where the daemon keeps but never reads it.
_CIDFILE = re.compile(r'("ContainerIDFile"\s*:\s*)"[^"]*"')


def normalise(text: str) -> str:
    """`text` with ids, timestamps and machine figures replaced, for comparing.

    Ids are numbered in order of first appearance, so two recordings of the
    same world compare equal while a recording that confuses two containers
    does not. A short id is the first twelve characters of a long one already
    seen, and gets the same number.
    """
    seen: dict[str, str] = {}

    def _number(token: str) -> str:
        return seen.setdefault(token, f"<id{len(seen) + 1}>")

    out = _UUID.sub("<uuid>", text)
    out = _LONG_ID.sub(lambda m: _number(m.group(0)), out)
    for full, alias in list(seen.items()):
        out = out.replace(full[:12], alias)
    out = _SHORT_ID.sub(lambda m: _number(m.group(0)), out)
    out = _TIME.sub("<time>", out)
    out = _CIDFILE.sub(lambda m: m.group(1) + '"<cidfile>"', out)
    return _FIGURE.sub(lambda m: m.group(1) + "<n>", out)


# JSON lists whose order the CLI does not keep. `docker run`/`create` merges
# `-e` values with the config file's proxy variables through a Go map, so the
# same argv sends `Env` in a different order from one invocation to the next
# (found by the first drift check: one recording had HOME before DATABASE_URL,
# the next the reverse). Order means nothing there; everywhere else it might.
# `HostConfig.Binds` is the same: the CLI gathers `-v` mounts into a map, so
# the supervisor's two binds (its socket and the run root) arrived in one
# order when the start-run scenario was recorded and the other on replay.
_UNORDERED = frozenset({"Env", "Binds"})


def _canonical(text: str) -> str:
    """A JSON document with its unordered lists sorted; anything else unchanged."""
    try:
        doc = json.loads(text)
    except ValueError:
        return text

    def walk(node: object) -> object:
        if isinstance(node, dict):
            return {
                k: sorted(v, key=str) if k in _UNORDERED and isinstance(v, list) else walk(v) for k, v in node.items()
            }
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node

    return json.dumps(walk(doc), sort_keys=True)


def _substitute(text: str, subst: Mapping[str, str]) -> str:
    """Replace each run-specific value (a tmp path) by its placeholder, longest first."""
    for placeholder, value in sorted(subst.items(), key=lambda kv: -len(kv[1])):
        if value:
            text = text.replace(value, placeholder)
    return text


Key = tuple[str, str, tuple[tuple[str, str], ...], str]


def request_key(method: str, target: str, body: bytes, subst: Mapping[str, str] | None = None) -> Key:
    """What a request ASKED, independent of when it was asked.

    The path keeps its `/v1.54` prefix on purpose: a CLI or daemon upgrade that
    negotiates another API version asks a different question and must be
    re-recorded, not answered with the old reply.
    """
    subst = subst or {}
    parts = urlsplit(_substitute(target, subst))
    query = tuple(sorted(parse_qsl(parts.query, keep_blank_values=True)))
    text = _canonical(_substitute(body.decode("utf-8", errors="surrogateescape"), subst))
    digest = hashlib.sha256(normalise(text).encode("utf-8", errors="surrogateescape")).hexdigest()[:16]
    return (method, parts.path, query, digest)


# ------------------------------------------------------------------- storage


def _pack(data: bytes) -> dict[str, str]:
    """Raw bytes as JSON: text when they are UTF-8, base64 otherwise."""
    try:
        return {"text": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"b64": base64.b64encode(data).decode("ascii")}


def _unpack(packed: Mapping[str, str]) -> bytes:
    if "b64" in packed:
        return base64.b64decode(packed["b64"])
    return packed.get("text", "").encode("utf-8")


@dataclass
class Exchange:
    """One request and the daemon's reply to it, as bytes."""

    seq: int
    method: str
    target: str
    request_body: bytes
    head: bytes = b""
    body: bytes = b""
    upgraded: bytes = b""
    closes: bool = False

    @property
    def status(self) -> int:
        line = self.head.split(b"\r\n", 1)[0].split(b" ")
        return int(line[1]) if len(line) > 1 else 0

    @property
    def path(self) -> str:
        return urlsplit(self.target).path

    def json_body(self) -> dict:
        """The request's JSON document (a create's container config)."""
        return json.loads(self.request_body or b"{}")

    def json_reply(self) -> object:
        """The reply's JSON document (an inspect's container), chunk framing
        removed; None when the reply carried none."""
        chunked = "chunked" in _headers(self.head).get("transfer-encoding", "").lower()
        body = _dechunk(self.body) if chunked else self.body
        try:
            return json.loads(body or b"null")
        except ValueError:
            return None

    def to_json(self) -> dict[str, object]:
        out: dict[str, object] = {
            "method": self.method,
            "target": self.target,
            "request_body": _pack(self.request_body),
            "status": self.status,
            "head": self.head.decode("latin-1"),
            "body": _pack(self.body),
        }
        if self.upgraded:
            out["upgraded"] = _pack(self.upgraded)
        if self.closes:
            out["closes"] = True
        return out

    @classmethod
    def from_json(cls, seq: int, raw: Mapping) -> Exchange:
        return cls(
            seq=seq,
            method=str(raw["method"]),
            target=str(raw["target"]),
            request_body=_unpack(raw["request_body"]),
            head=str(raw["head"]).encode("latin-1"),
            body=_unpack(raw["body"]),
            upgraded=_unpack(raw["upgraded"]) if "upgraded" in raw else b"",
            closes=bool(raw.get("closes", False)),
        )


@dataclass
class Case:
    """One driven call and every exchange it caused, in request order."""

    scenario: str
    name: str
    exchanges: list[Exchange]
    subst: dict[str, str] = field(default_factory=dict)
    facts: dict[str, object] = field(default_factory=dict)

    @property
    def label(self) -> str:
        return f"{self.scenario}/{self.name}"

    def creates(self) -> list[dict]:
        """The container configs every `docker run`/`create` sent the daemon."""
        return [x.json_body() for x in self.exchanges if x.method == "POST" and x.path.endswith("/containers/create")]

    def to_json(self) -> dict[str, object]:
        return {
            "facts": self.facts,
            "subst": self.subst,
            "exchanges": [x.to_json() for x in sorted(self.exchanges, key=lambda x: x.seq)],
        }


@dataclass
class Scenario:
    """A recorded world: its cases, and the facts the drift job compares."""

    name: str
    cases: dict[str, Case]
    facts: dict[str, object] = field(default_factory=dict)

    @classmethod
    def load(cls, name: str, root: Path = SCENARIOS) -> Scenario:
        path = root / f"{name}.json"
        if not path.exists():
            raise FileNotFoundError(
                f"no recording of scenario {name!r} at {path}; record it: {RERECORD.format(name=name)}"
            )
        raw = json.loads(path.read_text())
        cases = {
            case: Case(
                scenario=name,
                name=case,
                exchanges=[Exchange.from_json(i, x) for i, x in enumerate(body["exchanges"])],
                subst=dict(body.get("subst", {})),
                facts=dict(body.get("facts", {})),
            )
            for case, body in raw["cases"].items()
        }
        return cls(name=name, cases=cases, facts=dict(raw.get("facts", {})))

    def save(self, root: Path = SCENARIOS) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        path = root / f"{self.name}.json"
        doc = {
            "scenario": self.name,
            "rerecord": RERECORD.format(name=self.name),
            "facts": self.facts,
            "cases": {name: case.to_json() for name, case in self.cases.items()},
        }
        path.write_text(json.dumps(doc, indent=1) + "\n")
        return path


def _readable(payload: bytes, subst: Mapping[str, str]) -> list[str]:
    """A payload as normalised lines: one per JSON field, so a diff names the
    field that moved rather than the one long line it sits on."""
    text = _canonical(_substitute(payload.decode("utf-8", "replace"), subst))
    with contextlib.suppress(ValueError):
        text = json.dumps(json.loads(text), indent=1, sort_keys=True)
    return [line for line in normalise(text).splitlines() if line.strip()]


def comparable(case: Case) -> list[str]:
    """A case reduced to what must stay equal across re-records: each request
    and its body, and the status and body of the reply. Bodies are compared
    as payloads, so chunk framing (whose sizes move with any substituted
    path) never shows as drift."""
    out: list[str] = []
    for x in sorted(case.exchanges, key=lambda x: x.seq):
        out.append(normalise(_substitute(f"{x.method} {x.target}", case.subst)))
        out += [f"  > {line}" for line in _readable(x.request_body, case.subst)]
        out.append(f"  <- {x.head.decode('latin-1').split(chr(13), 1)[0]}")
        headers = _headers(x.head)
        body = _dechunk(x.body) if "chunked" in headers.get("transfer-encoding", "").lower() else x.body
        out += [f"  < {line}" for line in _readable(body, case.subst)]
        if x.upgraded:
            multiplexed = "multiplexed" in headers.get("content-type", "")
            for stream, data in _demux(x.upgraded) if multiplexed else [("raw", x.upgraded)]:
                out += [f"  < [{stream}] {line}" for line in _readable(data, case.subst)]
    return out


def _demux(data: bytes) -> list[tuple[str, bytes]]:
    """Docker's multiplexed attach stream as (stream name, payload) frames:
    an 8-byte header per frame, the stream in byte 0, the size big-endian in
    bytes 4-7. Comparing payloads rather than frames keeps a frame boundary
    that moved from reading as drift."""
    names = {0: "stdin", 1: "stdout", 2: "stderr"}
    frames: dict[str, bytes] = {}
    while len(data) >= 8:
        size = int.from_bytes(data[4:8], "big")
        name = names.get(data[0], str(data[0]))
        frames[name] = frames.get(name, b"") + data[8 : 8 + size]
        data = data[8 + size :]
    return sorted(frames.items())


# --------------------------------------------------------------- HTTP/1.1


class _Closed(Exception):
    """The peer closed the connection between messages."""


async def _read_head(reader: asyncio.StreamReader) -> bytes:
    try:
        return await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as e:
        if not e.partial:
            raise _Closed from e
        raise


def _headers(head: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in head.split(b"\r\n")[1:]:
        if b":" in line:
            k, v = line.split(b":", 1)
            out[k.decode("latin-1").strip().lower()] = v.decode("latin-1").strip()
    return out


async def _put(data: bytes, sink: list[bytes], writer: asyncio.StreamWriter | None) -> None:
    sink.append(data)
    if writer is not None:
        writer.write(data)
        await writer.drain()


async def _relay_body(
    reader: asyncio.StreamReader, headers: Mapping[str, str], sink: list[bytes], writer: asyncio.StreamWriter | None
) -> bool:
    """Read one framed message body, relaying each piece as it arrives.

    Returns False when the message carried no framing at all, which for a
    response means its body runs until the connection closes.
    """
    if "chunked" in headers.get("transfer-encoding", "").lower():
        while True:
            line = await reader.readuntil(b"\r\n")
            await _put(line, sink, writer)
            size = int(line.split(b";", 1)[0].strip(), 16)
            if size == 0:
                while True:
                    trailer = await reader.readuntil(b"\r\n")
                    await _put(trailer, sink, writer)
                    if trailer == b"\r\n":
                        return True
            await _put(await reader.readexactly(size + 2), sink, writer)
    if "content-length" in headers:
        remaining = int(headers["content-length"])
        while remaining:
            data = await reader.read(min(remaining, 65536))
            if not data:
                raise asyncio.IncompleteReadError(b"", remaining)
            remaining -= len(data)
            await _put(data, sink, writer)
        return True
    return False


def _dechunk(raw: bytes) -> bytes:
    out, rest = [], raw
    while rest:
        line, _, rest = rest.partition(b"\r\n")
        size = int(line.split(b";", 1)[0].strip() or b"0", 16)
        if size == 0:
            break
        out.append(rest[:size])
        rest = rest[size + 2 :]
    return b"".join(out)


async def _read_request(reader: asyncio.StreamReader) -> tuple[bytes, bytes, str, str, bytes]:
    """(raw head, raw body, method, target, decoded body) of the next request."""
    head = await _read_head(reader)
    method, target, _version = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ", 2)
    headers = _headers(head)
    pieces: list[bytes] = []
    await _relay_body(reader, headers, pieces, None)
    raw = b"".join(pieces)
    body = _dechunk(raw) if "chunked" in headers.get("transfer-encoding", "").lower() else raw
    return head, raw, method, target, body


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, sink: list[bytes] | None) -> None:
    """Copy until EOF, then half-close `dst` -- the step mitmproxy would not take."""
    try:
        while data := await src.read(65536):
            if sink is not None:
                sink.append(data)
            dst.write(data)
            await dst.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        with contextlib.suppress(Exception):
            if dst.can_write_eof():
                dst.write_eof()


# ------------------------------------------------------------------ servers


class _Server:
    """An asyncio server on 127.0.0.1:<ephemeral>, on a thread of its own."""

    def __init__(self) -> None:
        self.loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self.loop.run_forever, daemon=True, name=type(self).__name__)
        self._server: asyncio.Server | None = None
        self.port = 0

    def start(self) -> _Server:
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self._listen(), self.loop).result(timeout=10)
        return self

    async def _listen(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        raise NotImplementedError

    @property
    def host(self) -> str:
        return f"tcp://127.0.0.1:{self.port}"

    def stop(self) -> None:
        async def _close() -> None:
            if self._server is not None:
                self._server.close()

        with contextlib.suppress(Exception):
            asyncio.run_coroutine_threadsafe(_close(), self.loop).result(timeout=5)
        self.loop.call_soon_threadsafe(self.loop.stop)
        self._thread.join(timeout=5)


class Recorder(_Server):
    """A reverse proxy in front of a real daemon that keeps every exchange."""

    def __init__(self, upstream: str) -> None:
        super().__init__()
        host, _, port = upstream.removeprefix("tcp://").rpartition(":")
        self._upstream = (host, int(port))
        self._seq = 0
        self._lock = threading.Lock()
        self.exchanges: list[Exchange] = []

    def _next(self) -> int:
        with self._lock:
            self._seq += 1
            return self._seq

    def so_far(self) -> list[Exchange]:
        """Every exchange recorded so far, in request order, keeping them."""
        with self._lock:
            return sorted(self.exchanges, key=lambda x: x.seq)

    def take(self) -> list[Exchange]:
        """Every exchange recorded so far, in request order, and start afresh."""
        with self._lock:
            out, self.exchanges = sorted(self.exchanges, key=lambda x: x.seq), []
            return out

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        up_reader, up_writer = await asyncio.open_connection(*self._upstream)
        try:
            while True:
                try:
                    head, raw_body, method, target, body = await _read_request(reader)
                except (_Closed, asyncio.IncompleteReadError, ConnectionError):
                    return
                exchange = Exchange(self._next(), method, target, body)
                up_writer.write(head + raw_body)
                await up_writer.drain()
                exchange.head = await _read_head(up_reader)
                writer.write(exchange.head)
                await writer.drain()
                status = int(exchange.head.split(b" ", 2)[1])
                if status == 101:
                    sink: list[bytes] = []
                    await asyncio.gather(_pipe(reader, up_writer, None), _pipe(up_reader, writer, sink))
                    exchange.upgraded, exchange.closes = b"".join(sink), True
                    with self._lock:
                        self.exchanges.append(exchange)
                    return
                pieces: list[bytes] = []
                headers = _headers(exchange.head)
                if method != "HEAD" and status not in (204, 304) and not 100 <= status < 200:
                    if not await _relay_body(up_reader, headers, pieces, writer):
                        await _pipe(up_reader, writer, pieces)
                        exchange.closes = True
                exchange.body = b"".join(pieces)
                exchange.closes = exchange.closes or headers.get("connection", "").lower() == "close"
                with self._lock:
                    self.exchanges.append(exchange)
                if exchange.closes:
                    return
        finally:
            for w in (writer, up_writer):
                with contextlib.suppress(Exception):
                    w.close()


_WAIT = re.compile(r"\A/v[\d.]+/containers/([0-9a-f]{64})/wait\Z")


def detached_ids(exchanges: list[Exchange]) -> set[str]:
    """The ids of the containers a DETACHED `docker run -d` created.

    Their `POST /containers/{id}/wait` is a request the CLI may or may not
    send. A detached run starts that wait from a goroutine and then exits
    without joining it, so whether the request leaves before the process
    ends is a race inside the CLI, not a question cassini asked: of the three
    `docker run -d` the start-run scenario first recorded, one sent it and
    two did not. An attached run reads its exit code from the same
    wait, so for an attached run the request is always sent and stays
    demanded. Read from the recorded create's own body (`AttachStdout` and
    `AttachStderr` both false) and the id its reply named.
    """
    ids: set[str] = set()
    for x in exchanges:
        if x.method != "POST" or not x.path.endswith("/containers/create") or x.status != 201:
            continue
        try:
            config = x.json_body()
        except ValueError:
            continue
        if config.get("AttachStdout") or config.get("AttachStderr"):
            continue
        body = _dechunk(x.body) if "chunked" in _headers(x.head).get("transfer-encoding", "").lower() else x.body
        with contextlib.suppress(ValueError, AttributeError):
            ids.add(str(json.loads(body).get("Id", "")))
    return ids - {""}


class Replay(_Server):
    """Answers each request with the reply recorded for the same request."""

    def __init__(self, case: Case, subst: Mapping[str, str] | None = None) -> None:
        super().__init__()
        self.case = case
        self._subst = dict(subst or {})
        self._queues: dict[Key, list[Exchange]] = defaultdict(list)
        for x in sorted(case.exchanges, key=lambda x: x.seq):
            self._queues[request_key(x.method, x.target, x.request_body, case.subst)].append(x)
        self._detached = detached_ids(case.exchanges)
        self._lock = threading.Lock()
        self.misses: list[str] = []
        # What the code under test ASKED, in arrival order, each paired with
        # the recorded reply it got: the request half is today's bytes, not
        # the recording's, so a test can read what reached the daemon.
        self.served: list[Exchange] = []

    def _take(self, method: str, target: str, body: bytes) -> Exchange | None:
        key = request_key(method, target, body, self._subst)
        with self._lock:
            queue = self._queues.get(key)
            if not queue:
                return None
            exchange = queue.pop(0)
            self.served.append(
                Exchange(
                    seq=exchange.seq,
                    method=method,
                    target=target,
                    request_body=body,
                    head=exchange.head,
                    body=exchange.body,
                    upgraded=exchange.upgraded,
                    closes=exchange.closes,
                )
            )
            return exchange

    def _optional(self, method: str, target: str) -> bool:
        """A detached run's wait: see `detached_ids()`."""
        match = _WAIT.match(urlsplit(target).path)
        return method == "POST" and match is not None and match.group(1) in self._detached

    def unused(self) -> list[Exchange]:
        with self._lock:
            left = (x for q in self._queues.values() for x in q if not self._optional(x.method, x.target))
            return sorted(left, key=lambda x: x.seq)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        rerecord = RERECORD.format(name=self.case.scenario)
        try:
            while True:
                try:
                    _head, _raw, method, target, body = await _read_request(reader)
                except (_Closed, asyncio.IncompleteReadError, ConnectionError):
                    return
                exchange = self._take(method, target, body)
                if exchange is None:
                    shown = normalise(_substitute(body.decode("utf-8", "replace"), self._subst))
                    if not self._optional(method, target):
                        with self._lock:
                            self.misses.append(f"{method} {target} {shown}".strip())
                    message = json.dumps(
                        {
                            "message": f"no recording in {self.case.label} for {method} {target}; "
                            f"re-record scenario {self.case.scenario}: {rerecord}"
                        }
                    ).encode()
                    writer.write(
                        b"HTTP/1.1 500 Internal Server Error\r\nContent-Type: application/json\r\n"
                        + f"Content-Length: {len(message)}\r\nConnection: close\r\n\r\n".encode()
                        + message
                    )
                    await writer.drain()
                    return
                writer.write(exchange.head + exchange.body)
                await writer.drain()
                if exchange.status == 101:
                    # The stream ends where the daemon ended it. The client
                    # half-closed its side already, or will; drain it so the
                    # close below is not a reset.
                    writer.write(exchange.upgraded)
                    await writer.drain()
                    with contextlib.suppress(Exception):
                        writer.write_eof()
                    with contextlib.suppress(Exception):
                        while await reader.read(65536):
                            pass
                    return
                if exchange.closes:
                    return
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    def check(self, *, allow_unused: bool = False) -> None:
        """Fail on a request nobody recorded, and on a recorded one nobody made."""
        rerecord = RERECORD.format(name=self.case.scenario)
        assert not self.misses, (
            f"cassini asked the daemon {len(self.misses)} question(s) {self.case.label} never recorded; "
            f"re-record scenario {self.case.scenario}: {rerecord}\n  " + "\n  ".join(self.misses)
        )
        if allow_unused:
            return
        left = self.unused()
        assert not left, (
            f"cassini no longer asks {len(left)} question(s) recorded in {self.case.label} -- a DROPPED query, "
            f"or re-record scenario {self.case.scenario}: {rerecord}\n  "
            + "\n  ".join(f"{x.method} {x.target}" for x in left)
        )

    def served_creates(self) -> list[dict]:
        """The container configs the code under test actually sent."""
        with self._lock:
            served = list(self.served)
        return [x.json_body() for x in served if x.method == "POST" and x.path.endswith("/containers/create")]


# -------------------------------------------------------------- entry points


@contextlib.contextmanager
def recording(upstream: str) -> Iterator[Recorder]:
    """Proxy to `upstream` on an ephemeral port, keeping every exchange."""
    server = Recorder(upstream)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@contextlib.contextmanager
def replaying(case: Case, subst: Mapping[str, str] | None = None) -> Iterator[Replay]:
    """Serve one recorded case on an ephemeral port until the block ends."""
    server = Replay(case, subst)
    server.start()
    try:
        yield server
    finally:
        server.stop()


@contextlib.contextmanager
def replayed(
    monkeypatch,
    scenario: str,
    case: str,
    *,
    subst: Mapping[str, str] | None = None,
    config_dir: str,
    allow_unused: bool = False,
    root: Path = SCENARIOS,
) -> Iterator[Replay]:
    """Aim the real docker CLI at a replay of `scenario/case` for one block.

    The CLI reaches the replay because `runtime.docker_env()` honours a
    deliberately set tcp:// `DOCKER_HOST`; nothing in cassini/ is replaced.
    `DOCKER_CONFIG` is an empty directory so a developer's own
    `~/.docker/config.json` (a current context, `proxies` the CLI would inject
    into every created container's environment) cannot change what is asked.
    The block fails on any question the recording does not hold, and, unless
    `allow_unused`, on any recorded question the code did not ask.
    """
    loaded = Scenario.load(scenario, root).cases.get(case)
    assert loaded is not None, (
        f"scenario {scenario!r} has no case {case!r}; re-record: {RERECORD.format(name=scenario)}"
    )
    with replaying(loaded, subst) as server:
        monkeypatch.setenv("DOCKER_HOST", server.host)
        monkeypatch.setenv("DOCKER_CONFIG", config_dir)
        monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
        yield server
        server.check(allow_unused=allow_unused)


@contextlib.contextmanager
def nothing_asked(monkeypatch, *, config_dir: str) -> Iterator[Replay]:
    """Aim the real docker CLI at a daemon that holds no recording at all, for
    a block whose claim is that cassini asks the daemon NOTHING.

    No reply is invented: every request is answered with the replay's own
    "no recording" refusal and counted, and the block fails if there was one.
    This is what a test asserting "no daemon call" stands on instead of a
    stand-in for the transport that raises when called.
    """
    with replaying(Case(scenario="nothing", name="nothing-asked", exchanges=[])) as server:
        monkeypatch.setenv("DOCKER_HOST", server.host)
        monkeypatch.setenv("DOCKER_CONFIG", config_dir)
        monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
        yield server
        asked = list(server.misses)
        assert not asked, f"cassini asked the daemon {len(asked)} question(s) where it should ask none:\n  " + (
            "\n  ".join(asked)
        )
