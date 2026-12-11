"""The reclaim watcher every fleet server carries (cassini-2i57.30).

EC2 posts a spot interruption notice two minutes before it takes the
instance back, at the instance metadata's `spot/instance-action`, "on a
best effort basis", and AWS suggests checking every 5 seconds (the Spot
Instance interruption notices page, fetched 2026-11-24; the sources are in
docs/architecture/fleet-state.md, "Provider mapping"). A run on the machine
is lost with it either way. So each server's cloud-init installs a watcher,
a stdlib Python script that systemd runs as root from boot: on a notice it
records the reclaim beside the run directories, naming each live run, and
then ends those runs, so whoever follows a run reads its end while the
machine still answers, pulls what it left, and exits 75 (main.py's
reconcile). The record lands before any run is ended, so no follower can
read an ended run without it.

Root, because the metadata block on every fleet server refuses the runs'
own uid that address (tests/test_fleet_metadata_block.py).

The render tests read what service.user_data() produces. The run tests take
the watcher script out of that rendered text, exactly as the server would
receive it, and run it against a fake `docker` and a fake IMDSv2 on
localhost. The script's own flags stand in for the paths and endpoints it
uses on a server.

The questions, and the tests that answer them:

    does every server run it from boot?        a root service, enabled right after the idle guard
    no notice?                                 nothing ended, nothing recorded
    a notice?                                  the record first, in both run roots, then every live run ended
    which containers are a run?                supervisors of cassini's own; never a sidecar or a stranger's
    one that ended on its own before its kill? not named in the record
    a run started after the notice?            ended at the next poll, and added to the record
    a link planted at the record's name?       replaced, never followed
    metadata that cannot be read?              nothing ended, nothing recorded, asked again
    a record it cannot write in one root?      logged; the other root is written and every run still ended
    a FIFO, or a record too large, at its name? not read, and the watcher does not hang
    a record from an earlier boot?             discarded, never merged: the record names this boot
    a supervisor with no run id?               ended, and recorded under its worktree and kind
    a run placed here inside the notice?       refused: the box is fenced before any run is ended
    a box no run has synced cassini to?        not fenced, said so, and every run still ended
    no IMDSv2 session token?                   refused by the metadata service, so nothing ended
    a Hetzner server?                          no notice to watch: it says so and stops
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from cassini import labels, model, reclaim, slots
from cassini.fleet import service
from tests.test_fleet_idle_guard import _aws_pool, _files, _pool, _runcmd

WATCH_SCRIPT = "/usr/local/lib/cassini-fleet/reclaim-watch.py"
WATCH_UNIT = "/etc/systemd/system/cassini-fleet-reclaim-watch.service"
GUARD_CONF = "/etc/cassini-fleet/idle-guard.conf"
IMDS_TOKEN = "imds-session-PLACEHOLDER-reclaim"
# The machine's boot id, shaped like Linux's (a UUID).
BOOT = "4b1d0c7e-0000-4000-8000-0000000b0071"
NOTICE = {"action": "terminate", "time": "2026-11-24T20:02:00Z"}

# Containers as `docker ps` sees them, by their labels (cassini/labels.py).
OWNED = {labels.OWNER: labels.OWNER_VALUE}


def supervisor(cid: str, run_id: str, wid: str, kind: labels.Kind = labels.Kind.RUN, **extra: Any) -> dict:
    return {
        "id": cid,
        "running": True,
        "labels": {
            **OWNED,
            labels.ROLE: labels.Role.SUPERVISOR.value,
            labels.RUN_ID: run_id,
            labels.WID: wid,
            labels.KIND: kind.value,
        },
        **extra,
    }


SIDECAR = {
    "id": "c-sidecar",
    "running": True,
    "labels": {**OWNED, labels.ROLE: labels.Role.SIDECAR.value, labels.WID: "sa-0000aaaa"},
}
SLICE = {
    "id": "c-slice",
    "running": True,
    "labels": {**OWNED, labels.ROLE: labels.Role.SLICE.value, labels.RUN_ID: "r-slice", labels.WID: "sa-0000aaaa"},
}
FOREIGN = {"id": "c-foreign", "running": True, "labels": {"com.docker.compose.project": "someone-else"}}


FAKE_DOCKER = r"""
import json, os, re, sys

# `docker -H unix://<socket> ps --filter label=<k>[=<v>] ... --format <f>`
# and `docker -H unix://<socket> kill <id>`, and nothing else. <socket>.ps
# holds the daemon's containers, a JSON list of {"id", "running", "labels"}.
# `ps` lists the running ones that carry every filtered label, each printed
# through --format, whose {{.ID}} and {{.Label "<key>"}} it fills in. `kill`
# stops a running one and logs it to <socket>.killed, with whether each path
# in FAKE_RECORDS existed at that moment; a container with "kill_fails"
# ended on its own first, and the kill fails as docker's does.
args = sys.argv[1:]
if args[:1] != ["-H"]:
    sys.exit(f"fake docker: unexpected {args}")
sock, verb, rest = args[1].removeprefix("unix://"), args[2], args[3:]
path = sock + ".ps"
containers = json.load(open(path)) if os.path.exists(path) else []
if verb == "kill":
    [cid] = rest
    for c in containers:
        if c["id"] == cid and c["running"] and not c.get("kill_fails"):
            c["running"] = False
            json.dump(containers, open(path, "w"))
            records = [p for p in os.environ.get("FAKE_RECORDS", "").split(os.pathsep) if p]
            with open(sock + ".killed", "a") as log:
                log.write(json.dumps({"id": cid, "records": [os.path.exists(p) for p in records]}) + "\n")
            print(cid)
            sys.exit(0)
    print(f"Error response from daemon: cannot kill container: {cid}: container is not running", file=sys.stderr)
    sys.exit(1)
if verb != "ps":
    sys.exit(f"fake docker: unexpected {args}")
wanted, fmt = [], None
while rest:
    flag, value, rest = rest[0], rest[1], rest[2:]
    if flag == "--filter" and value.startswith("label="):
        wanted.append(value.removeprefix("label=").partition("="))
    elif flag == "--format":
        fmt = value
    else:
        sys.exit(f"fake docker: unexpected {flag} {value}")
for c in containers:
    held = c["labels"]
    if not c["running"]:
        continue
    if all(k in held and (not sep or held[k] == v) for k, sep, v in wanted):
        line = fmt.replace("{{.ID}}", c["id"])
        line = re.sub(r'[{][{][.]Label "([^"]+)"[}][}]', lambda m: held.get(m.group(1), ""), line)
        print(line)
"""


class Imds:
    """EC2's instance metadata service, the slice the watcher reads: an
    IMDSv2 session token from PUT /latest/api/token, then
    /latest/meta-data/spot/instance-action, which answers 404 until EC2 is
    preparing to stop or terminate the instance, and then its action and
    time as JSON (the AWS page's own example shape)."""

    def __init__(self) -> None:
        self.notice: dict[str, str] | None = None
        self.down = False
        self.requests: list[tuple[str, str, bool]] = []

    def answer(self, method: str, path: str, headers: Any) -> tuple[int, bytes]:
        token = headers.get("X-aws-ec2-metadata-token") == IMDS_TOKEN
        self.requests.append((method, path, token))
        if self.down:
            return 500, b"internal error"
        if path == "/latest/api/token":
            if method != "PUT" or not headers.get("X-aws-ec2-metadata-token-ttl-seconds"):
                return 400, b"bad token request"
            return 200, IMDS_TOKEN.encode()
        if method != "GET" or not token:
            return 401, b"unauthorized"
        if path != "/latest/meta-data/spot/instance-action" or self.notice is None:
            return 404, b"not found"
        return 200, json.dumps(self.notice).encode()


@pytest.fixture
def imds() -> Iterator[tuple[Imds, str]]:
    fake = Imds()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            status, data = fake.answer(self.command, self.path, self.headers)
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_PUT = _serve

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield fake, f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


class Box:
    """One fleet server, as the watcher sees it: its two Docker daemons, its
    two run roots, its fleet config, and its instance metadata."""

    def __init__(self, tmp_path: Path, imds: tuple[Imds, str], pool) -> None:
        self.tmp = tmp_path
        self.imds, self.base = imds
        files = _files(service.user_data(pool, "spot-1"))
        self.script = tmp_path / "reclaim-watch.py"
        self.script.write_text(files[WATCH_SCRIPT]["content"])
        self.conf = tmp_path / "idle-guard.conf"
        self.conf.write_text(files[GUARD_CONF]["content"])
        self.sockets = [tmp_path / "docker.sock", tmp_path / "rootless-docker.sock"]
        for sock in self.sockets:
            sock.touch()
        self.roots = [tmp_path / "sa-runs", tmp_path / "sa-tests"]
        for root in self.roots:
            root.mkdir()
            root.chmod(0o1777)
        self.records = [root / reclaim.RECORD_NAME for root in self.roots]
        # cassini's own slots.py, which the watcher fences the box with from
        # the copy of cassini a run synced there (cassini-2i57.60), and any
        # other path whose existence each kill records.
        self.slot_script = Path(slots.__file__)
        self.watched: list[Path] = []
        self.docker = tmp_path / "docker"
        self.docker.write_text(f"#!{sys.executable} -I\n{FAKE_DOCKER}")
        self.docker.chmod(self.docker.stat().st_mode | stat.S_IXUSR)
        # This machine's boot id, which the watcher reads on Linux at
        # reclaim.BOOT_ID_PATH, and the flag stands in for.
        self.boot_id: Path | None = None
        self.booted(BOOT)

    def booted(self, boot_id: str) -> None:
        self.boot_id = self.tmp / "boot_id"
        self.boot_id.write_text(boot_id + "\n")

    def running(self, socket: int, *containers: dict) -> None:
        Path(f"{self.sockets[socket]}.ps").write_text(json.dumps(list(containers)))

    def killed(self, socket: int) -> list[dict]:
        log = Path(f"{self.sockets[socket]}.killed")
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def record(self, root: int = 0) -> dict:
        return json.loads(self.records[root].read_text())

    def watch(self, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        """One poll of the rendered watcher, then exit (`--once`)."""
        argv = [sys.executable, "-I", str(self.script), "--once", "--conf", str(self.conf)]
        argv += ["--imds", self.base, "--docker", str(self.docker), "--slots", str(self.slot_script)]
        for sock in self.sockets:
            argv += ["--socket", str(sock)]
        for root in self.roots:
            argv += ["--root", str(root)]
        if self.boot_id is not None:
            argv += ["--boot-id-file", str(self.boot_id)]
        env = {**os.environ, "FAKE_RECORDS": os.pathsep.join(str(r) for r in [*self.records, *self.watched])}
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False, env=env)


@pytest.fixture
def box(tmp_path, imds) -> Box:
    return Box(tmp_path, imds, _aws_pool(tmp_path))


# --- what the server is given ------------------------------------------------------


@pytest.mark.parametrize("provider", ["aws", "hetzner"])
def test_every_server_runs_the_watcher_as_a_root_service_from_boot(tmp_path, provider):
    """The script, a service that restarts it if it fails, and its start
    right after the idle guard's: a notice can come at any time, and Azure's
    Scheduled Events, when that provider arrives, answer a first request only
    after up to two minutes."""
    pool = _aws_pool(tmp_path) if provider == "aws" else _pool(tmp_path)
    text = service.user_data(pool, "spot-1")
    files = _files(text)

    assert files[WATCH_SCRIPT]["permissions"] == "0755"
    assert files[WATCH_SCRIPT]["content"].startswith("#!/usr/bin/env python3\n")
    unit = files[WATCH_UNIT]["content"]
    assert f"ExecStart=/usr/bin/python3 {WATCH_SCRIPT}" in unit
    assert "Restart=on-failure" in unit and "WantedBy=multi-user.target" in unit
    assert "User=" not in unit, "the watcher must run as root: the metadata block refuses the runs' uid"
    commands = _runcmd(text)
    guard = commands.index("systemctl enable --now cassini-fleet-idle-guard.timer")
    watcher = commands.index("systemctl enable --now cassini-fleet-reclaim-watch")
    assert guard < watcher < next(i for i, c in enumerate(commands) if c.startswith("getent group ci"))


def test_the_watcher_names_the_record_and_the_run_roots_cassini_reads(box):
    """One definition of where the record lives: cassini/reclaim.py's name,
    in model.py's run roots, which the client reads beside a run's own
    directory."""
    text = box.script.read_text()
    assert reclaim.RECORD_NAME in text
    assert model.RUN_ROOT in text and model.SLICE_ROOT in text


# --- what the watcher does on the server ---------------------------------------------


def test_with_no_notice_it_ends_nothing_and_records_nothing(box):
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"))

    done = box.watch()

    assert done.returncode == 0, done.stderr
    assert box.killed(1) == []
    assert not any(record.exists() for record in box.records)
    # IMDSv2: a session token first, then the notice read with it.
    assert ("PUT", "/latest/api/token", False) in box.imds.requests
    assert ("GET", "/latest/meta-data/spot/instance-action", True) in box.imds.requests


def test_a_notice_is_recorded_in_both_run_roots_before_every_live_run_is_ended(box):
    """A full run on the rootless daemon and a pinned one on the rootful:
    both supervisors are killed, and each kill found the record already in
    both roots. A sidecar, a slice's work container and a stranger's
    container are not runs: the machine's end takes them, the watcher does
    not."""
    box.imds.notice = NOTICE
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"), SIDECAR, SLICE, FOREIGN)
    box.running(0, supervisor("c-test", "r-2", "sa-0000bbbb", labels.Kind.TEST))

    done = box.watch()

    assert done.returncode == 0, done.stderr
    assert [k["id"] for k in box.killed(1)] == ["c-run"]
    assert [k["id"] for k in box.killed(0)] == ["c-test"]
    for kill in box.killed(0) + box.killed(1):
        assert kill["records"] == [True, True], "a run was ended before its reclaim was on record"
    for root in (0, 1):
        record = box.record(root)
        assert (record["provider"], record["action"], record["at"]) == ("aws", "terminate", NOTICE["time"])
        assert record["noticed_at"].endswith("Z") or record["noticed_at"].endswith("+00:00")
        assert sorted((r["run_id"], r["wid"], r["kind"]) for r in record["runs"]) == [
            ("r-1", "sa-0000aaaa", "run"),
            ("r-2", "sa-0000bbbb", "test"),
        ]
        assert stat.S_IMODE(box.records[root].stat().st_mode) == 0o644
    # The client's own reader takes it, and it ends exactly those two runs.
    notice = reclaim.read(box.record(0))
    assert notice is not None
    assert notice.boot_id == BOOT

    def this_boot() -> str:
        """The machine's boot id, as the client reads it."""
        return BOOT

    assert notice.ended("sa-0000aaaa", "r-1", "run", this_boot) and notice.ended(
        "sa-0000bbbb", "r-2", "test", this_boot
    )
    assert notice.ended("sa-0000aaaa", "r-other", "run", this_boot) is None
    assert "reclaim" in done.stdout and "c-run" in done.stdout, done.stdout


def test_a_run_that_ended_on_its_own_before_its_kill_is_not_named(box):
    """Listed live, gone by the kill: it wrote its own record, and the
    reclaim did not end it."""
    box.imds.notice = NOTICE
    box.running(
        1, supervisor("c-done", "r-done", "sa-0000aaaa", kill_fails=True), supervisor("c-run", "r-1", "sa-0000bbbb")
    )

    done = box.watch()

    assert done.returncode == 0, done.stderr
    assert [k["id"] for k in box.killed(1)] == ["c-run"]
    assert [r["run_id"] for r in box.record(0)["runs"]] == ["r-1"]
    assert [r["run_id"] for r in box.record(1)["runs"]] == ["r-1"]


def test_a_run_started_after_the_notice_is_ended_at_the_next_poll_and_added(box):
    box.imds.notice = NOTICE
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"))
    assert box.watch().returncode == 0
    first = box.record(0)

    containers = json.loads(Path(f"{box.sockets[1]}.ps").read_text())
    box.running(1, *containers, supervisor("c-late", "r-late", "sa-0000cccc"))
    done = box.watch()

    assert done.returncode == 0, done.stderr
    assert [k["id"] for k in box.killed(1)] == ["c-run", "c-late"]
    record = box.record(0)
    assert sorted(r["run_id"] for r in record["runs"]) == ["r-1", "r-late"]
    assert record["noticed_at"] == first["noticed_at"], "the notice was first seen at the first poll"


def test_a_link_planted_at_the_records_name_is_replaced_and_never_followed(box):
    """The run roots are world-writable (1777), and root writes there: a
    link another identity left at the record's name must not turn root's
    write into a write somewhere else."""
    victim = box.tmp / "victim"
    victim.write_text("untouched\n")
    box.records[0].symlink_to(victim)
    box.imds.notice = NOTICE
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"))

    done = box.watch()

    assert done.returncode == 0, done.stderr
    assert victim.read_text() == "untouched\n"
    assert not box.records[0].is_symlink()
    assert [r["run_id"] for r in box.record(0)["runs"]] == ["r-1"]


@pytest.mark.parametrize("why", ["down", "no-token"])
def test_metadata_it_cannot_read_ends_nothing_and_is_asked_again(box, monkeypatch, why):
    """A metadata service that fails, or one that refuses the session, says
    nothing about a reclaim: no run is ended on a guess."""
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"))
    if why == "down":
        box.imds.down = True
    else:
        box.imds.notice = NOTICE
        monkeypatch.setattr(box.imds, "answer", _refusing_sessions(box.imds))

    done = box.watch()

    assert done.returncode != 0
    assert box.killed(1) == []
    assert not any(record.exists() for record in box.records)
    assert "ended nothing" in done.stdout, done.stdout


def _refusing_sessions(imds: Imds):
    def answer(method: str, path: str, headers: Any) -> tuple[int, bytes]:
        imds.requests.append((method, path, False))
        return (403, b"forbidden") if path == "/latest/api/token" else (401, b"unauthorized")

    return answer


def test_a_hetzner_server_has_no_notice_to_watch_and_stops_saying_so(tmp_path, imds):
    """Hetzner Cloud has no market and posts no reclaim notice: the watcher
    asks nothing, ends nothing, and exits 0, so its service stays stopped."""
    box = Box(tmp_path, imds, _pool(tmp_path))
    box.imds.notice = NOTICE
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"))

    done = box.watch()

    assert done.returncode == 0, done.stderr
    assert box.imds.requests == []
    assert box.killed(1) == []
    assert "hetzner" in done.stdout and "no reclaim notice" in done.stdout, done.stdout


# --- the review of e5d68ae ---------------------------------------------------------


@pytest.fixture
def unwritable_root(box) -> Iterator[None]:
    box.roots[0].chmod(0o555)
    yield
    box.roots[0].chmod(0o1777)


@pytest.mark.parametrize("why", ["a-directory-at-its-name", "a-root-it-cannot-write"])
def test_a_record_it_cannot_write_in_one_root_still_ends_every_run_and_records_in_the_other(box, request, why):
    """A write that fails (a full disk, a directory planted at the name, a
    root it may not write) is said and passed over: the machine goes either
    way, and its runs are ended whatever the record could say."""
    if why == "a-directory-at-its-name":
        box.records[0].mkdir()
    else:
        request.getfixturevalue("unwritable_root")
    box.imds.notice = NOTICE
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"))

    done = box.watch()

    assert done.returncode == 0, done.stdout + done.stderr
    assert [k["id"] for k in box.killed(1)] == ["c-run"]
    assert [r["run_id"] for r in box.record(1)["runs"]] == ["r-1"]
    assert f"could not record the reclaim in {box.roots[0]}" in done.stdout, done.stdout


def test_a_fifo_at_the_records_name_does_not_hang_the_watcher(box):
    """The run roots are 1777: any identity can leave a FIFO there, and a
    blocking open of one for reading waits for a writer forever."""
    os.mkfifo(box.records[0])
    box.imds.notice = NOTICE
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"))

    done = box.watch(timeout=30)

    assert done.returncode == 0, done.stdout + done.stderr
    assert [k["id"] for k in box.killed(1)] == ["c-run"]
    assert stat.S_ISREG(box.records[0].lstat().st_mode), "the FIFO was not replaced by the record"
    assert [r["run_id"] for r in box.record(0)["runs"]] == ["r-1"]


def test_a_record_too_large_to_be_one_is_not_read(box):
    """A record names a machine's runs in well under a kilobyte, so a file
    past the read cap is not one, and its runs are never merged."""
    # Of this boot, so only its size can keep it out.
    planted = {"format": 2, "provider": "aws", **NOTICE, "noticed_at": "2026-11-24T19:00:00Z", "boot_id": BOOT}
    planted["runs"] = [{"run_id": "r-planted", "wid": "sa-0000ffff", "kind": "run"}]
    box.records[0].write_text(json.dumps(planted) + " " * (256 * 1024))
    box.imds.notice = NOTICE
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"))

    done = box.watch()

    assert done.returncode == 0, done.stdout + done.stderr
    assert [r["run_id"] for r in box.record(0)["runs"]] == ["r-1"]


def test_a_record_from_an_earlier_boot_is_discarded_and_the_new_one_names_this_boot(box):
    """A machine that came back with /srv intact still holds an old record;
    its runs, and its first sighting, belong to that boot."""
    box.booted("boot-now")
    old = {"format": 2, "provider": "aws", **NOTICE, "noticed_at": "2026-11-20T08:00:00Z", "boot_id": "boot-old"}
    old["runs"] = [{"run_id": "r-old", "wid": "sa-0000aaaa", "kind": "run"}]
    for record in box.records:
        record.write_text(json.dumps(old))
    box.imds.notice = NOTICE
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"))

    done = box.watch()

    assert done.returncode == 0, done.stdout + done.stderr
    for root in (0, 1):
        record = box.record(root)
        assert record["boot_id"] == "boot-now", record
        assert [r["run_id"] for r in record["runs"]] == ["r-1"], record
        assert record["noticed_at"] != old["noticed_at"], record
    notice = reclaim.read(box.record(0))
    assert notice is not None and notice.boot_id == "boot-now"


def test_a_supervisor_with_no_run_id_is_ended_and_recorded_under_its_worktree_and_kind(box):
    box.imds.notice = NOTICE
    box.running(1, supervisor("c-anon", "", "sa-0000aaaa", labels.Kind.TEST))

    done = box.watch()

    assert done.returncode == 0, done.stdout + done.stderr
    assert [k["id"] for k in box.killed(1)] == ["c-anon"]
    assert box.record(0)["runs"] == [{"run_id": "", "wid": "sa-0000aaaa", "kind": "test"}]


# --- the box fenced inside the notice (cassini-2i57.60) -----------------------------


def test_a_notice_fences_the_box_before_any_run_is_ended_so_a_run_placed_then_is_refused(box):
    """Inside the two minutes a run placed here would start and be ended at
    the next poll, and the next look could place one again. So the watcher
    fences the box first, through cassini's own slot script as the delete
    gate does, under its own operation id, for the pool's unreachable
    timeout: admission then refuses every reservation, `cassini run`
    places the run elsewhere, and the gate and the idle guard leave the
    box to it."""
    box.imds.notice = NOTICE
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"))
    box.watched = [box.roots[0] / slots.SLOTS_DIR / slots.FENCE_NAME]

    done = box.watch()

    assert done.returncode == 0, done.stderr
    [kill] = box.killed(1)
    assert kill["records"] == [True, True, True], "a run was ended before the box was fenced"
    held = slots.read_fence(str(box.roots[0]))
    assert held is not None and held.op == reclaim.FENCE_OP
    assert abs(held.until - held.created_at - 3600) < 1
    with pytest.raises(slots.SlotsBusy, match=reclaim.FENCE_OP):
        slots.reserve(str(box.roots[0]), "r-placed-inside-the-notice", count=2, limit=1)


def test_a_box_no_run_has_synced_cassini_to_is_not_fenced_and_every_run_is_still_ended(box):
    """The machine goes whatever the watcher could do: a fence it cannot
    take is said, and the record and the kills still run."""
    box.imds.notice = NOTICE
    box.slot_script = box.tmp / "no-cassini-here" / "slots.py"
    box.running(1, supervisor("c-run", "r-1", "sa-0000aaaa"))

    done = box.watch()

    assert done.returncode == 0, done.stderr
    assert [k["id"] for k in box.killed(1)] == ["c-run"]
    assert "the box is not fenced" in done.stdout, done.stdout
    assert slots.read_fence(str(box.roots[0])) is None
