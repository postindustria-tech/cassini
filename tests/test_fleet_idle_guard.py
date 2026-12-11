"""The backup timer every fleet server carries (cassini-9rx5.23).

cron on example runs `cassini fleet reconcile --apply` every two minutes, and
reconcile deletes a server once its idle timeout has passed. If the
controller stops, nothing deletes the server, and it bills until someone
notices. So every server's cloud-init installs a guard of its own: a
systemd timer running a stdlib Python script that deletes the server
through its provider once nothing has kept it for the pool's idle timeout
plus 30 minutes.

The render tests read what service.user_data() produces. The run tests take
the guard script out of that rendered text, exactly as the server would
receive it, and run it against a fake `docker` and FakeHetzner on
localhost. The script's own flags stand in for the paths and endpoints it
uses on a server. The box's slots are cassini's own: the guard runs this
checkout's cassini/slots.py, as it runs the box's copy of it on a server,
and each test sets the box up through the same module (a reservation, a
held slot, another operation's fence).

Since cassini-2i57.60 the guard holds itself to the delete gate's rules as
far as it can run them on its own box (docs/architecture/fleet-state.md,
"Idle guard", invariants 6, 7 and 12): it fences the box before it decides,
reads the slots under the fence and again before the call, keeps a server
whose run nobody pulled, and records its intent first.

The questions, and the tests that answer them:

    does the timer get the pool's idle timeout?     rendered into its config, per pool
    which secret does the server get?               the pool's token file, once, in its 0600 file
    a Hetzner pool with no token file?              refused by setting name before a create
    a token file cassini cannot use?                refused by path, content never shown
    and an AWS pool?                                no credential at all; it powers off
    a running cassini run or slice?                 restarts the clock, asks nobody
    any other container, a leftover sidecar?        not life: the clock runs on
    idle, but inside the limit?                     asks nobody
    idle past the limit?                            deletes its own server, with the token
    a controller that still sees the server?        keeps it (cassini.seen-at, cassini.busy-at)
    a stamp more than ten minutes ahead?            keeps nothing, as if absent (on a fake clock)
    a pool kept warm (min_idle_servers)?            kept while a server of its pool was busy
    a builder, or a server that is not the fleet's? never deleted
    a daemon that cannot be read?                   decides nothing
    a new boot?                                     the clock starts afresh
    AWS, idle past the limit?                       powers off; the template makes that a termination
    AWS, a controller that still sees it?           stays on: its own tags, from instance metadata
    AWS, metadata that cannot be read?              decides nothing
    what fences the box, and for how long?          cassini's own slot script, the pool's unreachable timeout
    a slot held, or a live reservation?             kept, on either provider, and its own fence removed
    another operation's live fence?                 kept, the fence left as it is, nothing written
    another operation's expired fence?              replaced, and the server goes
    another operation's draining intent?            kept, with no fence taken
    a run directory no client pulled?               kept for a day after the newest run ended
    a pull marker naming the current run?           the server goes; one naming another run pulls nothing
    when is the intent written?                     under the fence, before the delete, over the labels read
    a controller back between intent and delete?    kept, its intent cleared, the controller's stamp kept
    AWS, which writes no tag?                       fenced, said so, then powers off
    a box no run has synced cassini to?             unfenced while its .slots holds only the cap file
    the box changing between its two readings?      kept: a slot, a live run, a fence lost or expired
    a fence take whose answer is lost?              kept, and the fence it may have made removed
    no cassini, a slot reserved mid-decision?       kept: .slots read again before the call
    no cassini, its .slots a day old, or fenced?    goes on unfenced; kept while another's fence is fresh
    a run-started record that cannot be read?       kept: no marker pulls a run nobody can name
    are fleet servers reaped?                       a cron.d job runs `cassini reap` as the runner
    does cron load that job on a new server?        runcmd touches it once sacirunner exists
    what does a server receive?                     every line it runs, none of the comments
"""

from __future__ import annotations

import ast
import base64
import contextlib
import fcntl
import gzip
import importlib.util
import io
import json
import os
import re
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from cassini import manifest, model, results, slots
from cassini.fleet import service
from cassini.fleet.domain import AwsOptions, Market, Pool, Provider
from tests.test_fleet_hetzner import FakeHetzner

# Placeholders shaped like the real credentials, so a test that leaks one
# leaks nothing.
TOKEN = "hcloudPLACEHOLDER0000000000000000000000000000000000000000000000000"
KEY = "tskey-auth-PLACEHOLDER0-NOTAREALKEY0000"
PUBKEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPLACEHOLDERPLACEHOLDERPLACEHOLDER0000 cassini-fleet"

GUARD_SCRIPT = "/usr/local/lib/cassini-fleet/idle-guard.py"
GUARD_CONF = "/etc/cassini-fleet/idle-guard.conf"
TOKEN_FILE = "/etc/cassini-fleet/hcloud-token"
REAP_CRON = "/etc/cron.d/cassini-reap"
GRACE_S = 30 * 60
# The session token the fake instance metadata service hands out for PUT
# /latest/api/token, and requires on every read after it (IMDSv2).
IMDS_TOKEN = "imds-session-PLACEHOLDER"

# Containers as `docker ps` sees them, by their labels (cassini/labels.py).
SUPERVISOR = {"cassini.owner": "cassini", "cassini.role": "supervisor"}
SLICE = {"cassini.owner": "cassini", "cassini.role": "slice"}
SIDECAR = {"cassini.owner": "cassini", "cassini.role": "sidecar"}
FOREIGN = {"com.docker.compose.project": "someone-else"}
# What the guard's config says a live run is: a supervisor or a slice of
# cassini's own, never a worktree-scoped sidecar or network.
LIVE_RUN = "owner_label=cassini.owner=cassini\nlive_roles=cassini.role=slice,supervisor\n"
# Where a server keeps cassini's own slot script: the copy of cassini every
# run syncs to the fleet user's ~/cassini (sync.push_box_copy).
SLOT_SCRIPT = "/home/sacirunner/cassini/cassini/slots.py"
# The guard's fence: its operation id, and how long it holds, the pool's
# unreachable timeout (domain.Pool's default, one hour), as the gate's does.
GUARD_OP = "guard"
FENCE_TTL_S = 3600


def _fencing(ttl_s: int = FENCE_TTL_S) -> str:
    """The lines of the guard's config that say how it fences its box."""
    return f"fence_ttl_s={ttl_s}\nslot_script={SLOT_SCRIPT}\n"


def _pool(tmp_path: Path, *, token: str | None = TOKEN, **overrides: Any) -> Pool:
    (tmp_path / "fleet-key").write_text("private key placeholder\n")
    (tmp_path / "fleet-key.pub").write_text(PUBKEY + "\n")
    (tmp_path / "tailscale-authkey").write_text(KEY + "\n")
    fields: dict[str, Any] = {
        "name": "burst",
        "max_servers": 2,
        "runs_per_server": 2,
        "server_types": ("cpx62",),
        "locations": ("hel1",),
        "image": "cassini-box",
        "identity_file": str(tmp_path / "fleet-key"),
        "tailscale_authkey_file": str(tmp_path / "tailscale-authkey"),
    }
    if token is not None:
        (tmp_path / "hcloud-token").write_text(token + "\n")
        fields["token_file"] = str(tmp_path / "hcloud-token")
    fields.update(overrides)
    return Pool(**fields)


def _aws_pool(tmp_path: Path, **overrides: Any) -> Pool:
    aws = AwsOptions(profile="cassini-fleet", market=Market.SPOT)
    return _pool(tmp_path, token=None, provider=Provider.AWS, aws=aws, **overrides)


def _unpacked(data: str) -> str:
    """A `gz+b64` entry's content as cloud-init's write_files writes it to
    the disk: base64-decoded, then gunzipped (cc_write_files.py's
    extract_contents, the order canonicalize_extraction gives)."""
    return gzip.decompress(base64.b64decode(data)).decode()


def _files(text: str) -> dict[str, dict[str, str]]:
    """Every write_files entry of a rendered cloud-init, by path: its
    permissions, its encoding when it has one, and its content as the
    server writes it, with a block scalar's indent removed and a `gz+b64`
    one decoded.

    A reader for the shapes the shipped template uses (a quoted one-line
    content, or `content: |`), not a YAML parser: the project has none."""
    lines = text.splitlines()
    start = lines.index("write_files:")
    end = next(i for i in range(start + 1, len(lines)) if lines[i] and not lines[i].startswith(" "))
    files: dict[str, dict[str, str]] = {}
    current: dict[str, str] | None = None
    i = start + 1
    while i < end:
        line = lines[i]
        if line.startswith("  - path: "):
            current = {}
            files[line.removeprefix("  - path: ")] = current
        elif current is not None and line.startswith("    permissions: "):
            current["permissions"] = line.removeprefix("    permissions: ").strip('"')
        elif current is not None and line.startswith("    encoding: "):
            current["encoding"] = line.removeprefix("    encoding: ")
        elif current is not None and line == "    content: |":
            body = []
            while i + 1 < end and (lines[i + 1].startswith("      ") or not lines[i + 1].strip()):
                i += 1
                body.append(lines[i][6:])
            current["content"] = "\n".join(body).rstrip("\n") + "\n"
        elif current is not None and line.startswith("    content: "):
            content = json.loads(line.removeprefix("    content: "))
            current["content"] = _unpacked(content) if current.get("encoding") == "gz+b64" else content
        i += 1
    return files


def _runcmd(text: str) -> list[str]:
    lines = text.splitlines()
    start = lines.index("runcmd:")
    return [line.removeprefix("  - ") for line in lines[start + 1 :] if line.startswith("  - ")]


# --- what the server is given ------------------------------------------------------


@pytest.mark.parametrize("minutes", [30, 120])
def test_the_timer_is_rendered_with_the_pools_idle_timeout(tmp_path, minutes):
    """The guard deletes the server the pool's idle timeout plus 30 minutes
    after its last sign of life, so a pool sized for short bursts is not
    held to another pool's two hours."""
    text = service.user_data(_pool(tmp_path, idle_timeout_s=minutes * 60), "burst-1")
    files = _files(text)

    assert files[GUARD_CONF]["content"] == (
        f"provider=hetzner\nidle_timeout_s={minutes * 60}\nmin_idle_servers=0\n{LIVE_RUN}{_fencing()}"
    )
    assert files[GUARD_SCRIPT]["permissions"] == "0755"
    assert files[GUARD_SCRIPT]["content"].startswith("#!/usr/bin/env python3\n")
    timer = files["/etc/systemd/system/cassini-fleet-idle-guard.timer"]["content"]
    assert "OnUnitActiveSec=5min" in timer and "WantedBy=timers.target" in timer
    unit = files["/etc/systemd/system/cassini-fleet-idle-guard.service"]["content"]
    assert f"ExecStart=/usr/bin/python3 {GUARD_SCRIPT} " in unit
    commands = _runcmd(text)
    enable = commands.index("systemctl enable --now cassini-fleet-idle-guard.timer")
    # Right after the tailnet join: a server whose later provisioning fails
    # is still deleted by its guard.
    assert enable < next(i for i, c in enumerate(commands) if c.startswith("getent group ci"))
    assert not re.search(r"__[A-Z_]+__", text), "a placeholder was left unsubstituted"


def test_the_only_secret_the_timer_adds_is_the_fleet_token_in_its_own_file(tmp_path):
    """The token reaches the server once, in a root-only file. The script,
    its config, and its units carry no credential, and the Tailscale key
    stays where it was, in its own file."""
    text = service.user_data(_pool(tmp_path), "burst-1")
    files = _files(text)

    assert text.count(TOKEN) == 1
    assert files[TOKEN_FILE] == {"permissions": "0600", "content": TOKEN}
    assert text.count(KEY) == 1
    assert files["/etc/cassini-fleet/tailscale-authkey"]["content"] == KEY
    for path, entry in files.items():
        if path not in (TOKEN_FILE, "/etc/cassini-fleet/tailscale-authkey"):
            assert TOKEN not in entry.get("content", "") and KEY not in entry.get("content", ""), path
    assert TOKEN not in "\n".join(_runcmd(text))


def test_a_hetzner_pool_without_a_token_file_is_refused_naming_the_setting(tmp_path):
    """A server created without its backup bills forever once the
    controller stops. The token must come from a file the pool names, never
    from the environment, which cron does not have."""
    with pytest.raises(service.FleetConfigError, match="token_file"):
        service.user_data(_pool(tmp_path, token=None), "burst-1")


@pytest.mark.parametrize(
    "content, why",
    [
        (None, "does not exist"),
        ("", "empty"),
        (TOKEN[:20] + " " + TOKEN[20:], "one line"),
        (TOKEN + "\n" + TOKEN, "one line"),
    ],
    ids=["missing", "empty", "space", "two-lines"],
)
def test_a_token_file_cassini_cannot_use_is_refused_by_path_never_by_content(tmp_path, content, why):
    pool = _pool(tmp_path)
    token_file = Path(pool.token_file or "")
    if content is None:
        token_file.unlink()
    else:
        token_file.write_text(content)
    with pytest.raises(service.FleetConfigError) as caught:
        service.user_data(pool, "burst-1")
    message = str(caught.value)
    assert str(token_file) in message and why in message
    assert TOKEN[:12] not in message


def test_an_aws_server_gets_no_credential_and_powers_itself_off(tmp_path):
    """No long-lived key goes onto an AWS server, and the guard signs no
    request: it reads its own tags from the instance metadata and powers
    the instance off, which its launch template makes a termination. No
    token file is read."""
    pool = _aws_pool(tmp_path, idle_timeout_s=1800, min_idle_servers=1, token_file=str(tmp_path / "never-read"))
    files = _files(service.user_data(pool, "spot-1"))

    assert files[GUARD_CONF]["content"] == (
        f"provider=aws\nidle_timeout_s=1800\nmin_idle_servers=1\n{LIVE_RUN}{_fencing()}"
    )
    assert files[TOKEN_FILE]["content"] == ""


@pytest.mark.parametrize("unreachable_minutes", [20, 90])
def test_the_guard_fences_with_cassinis_own_slot_script_for_the_pools_unreachable_timeout(
    tmp_path, unreachable_minutes
):
    """The guard's fence is the delete gate's: cassini's own slots.py, from
    the copy of cassini every run keeps on the box, and it expires when the
    gate's would, the pool's unreachable timeout after it is taken. So a
    look that times the guard's intent from its seen line finds the fence
    gone by the intent's deadline (docs/architecture/fleet-state.md, the
    intents table: "The fence has the same deadline"). It reads the run
    roots cassini syncs runs to, model.py's."""
    pool = _pool(tmp_path, unreachable_timeout_s=unreachable_minutes * 60)
    files = _files(service.user_data(pool, "burst-1"))

    assert files[GUARD_CONF]["content"].endswith(_fencing(unreachable_minutes * 60))
    script = files[GUARD_SCRIPT]["content"]
    assert f'ROOTS = "{model.RUN_ROOT} {model.SLICE_ROOT}".split()' in script
    assert f'OWN = "draining.{GUARD_OP}"' in script


# --- what the guard does on the server ----------------------------------------------


FAKE_DOCKER = """
import json, os, re, sys

# `docker -H unix://<socket> ps --filter label=<k>=<v> ... --format <f>`, and
# nothing else: the containers <socket>.ps lists (a JSON list of label maps)
# that carry every filtered label, each printed through --format, which is
# `{{.Label "<key>"}}` or absent (an id per line). <socket>.exit makes the
# daemon answer with that exit code instead.
args = sys.argv[1:]
if args[:1] != ["-H"] or args[2:3] != ["ps"]:
    sys.exit(f"fake docker: unexpected {args}")
sock = args[1].removeprefix("unix://")
if os.path.exists(sock + ".exit"):
    print("Cannot connect to the Docker daemon", file=sys.stderr)
    sys.exit(int(open(sock + ".exit").read()))
wanted, fmt, rest = [], None, args[3:]
while rest:
    flag, value, rest = rest[0], rest[1], rest[2:]
    if flag == "--filter" and value.startswith("label="):
        wanted.append(value.removeprefix("label=").split("=", 1))
    elif flag == "--format":
        fmt = re.fullmatch(r'[{][{][.]Label "([^"]+)"[}][}]', value).group(1)
    else:
        sys.exit(f"fake docker: unexpected {flag} {value}")
containers = json.load(open(sock + ".ps")) if os.path.exists(sock + ".ps") else []
for n, labels in enumerate(containers):
    if all(labels.get(k) == v for k, v in wanted):
        print(labels.get(fmt, "") if fmt else f"c{n:011x}")
"""


class Box:
    """One server, as the guard sees it: its two Docker daemons, its clock
    in /run, its config and token, its two run roots with the `.slots`
    cloud-init makes, cassini's own slot script, its metadata service, and
    FakeHetzner."""

    def __init__(self, tmp_path: Path, api: FakeHetzner, base: str, pool: Pool, name: str = "burst-1") -> None:
        self.tmp = tmp_path
        self.api = api
        self.base = base
        # /srv/sa-runs and /srv/sa-tests, each with the .slots directory and
        # the cap file cloud-init writes; no slot file yet (slots.provision
        # makes them on the first take).
        self.roots = [tmp_path / "sa-runs", tmp_path / "sa-tests"]
        for root in self.roots:
            (root / slots.SLOTS_DIR).mkdir(parents=True)
        (self.roots[0] / slots.SLOTS_DIR / slots.CAP_NAME).write_text(f"{pool.runs_per_server}\n")
        # cassini's own slots.py, which the guard runs on a server from the
        # copy of cassini a run synced there.
        self.slot_script = Path(slots.__file__)
        files = _files(service.user_data(pool, name))
        self.script = tmp_path / "idle-guard.py"
        self.script.write_text(files[GUARD_SCRIPT]["content"])
        self.conf = tmp_path / "idle-guard.conf"
        self.conf.write_text(files[GUARD_CONF]["content"])
        self.token = tmp_path / "hcloud-token-on-server"
        self.token.write_text(files[TOKEN_FILE]["content"])
        self.stamp = tmp_path / "run" / "cassini-fleet" / "busy-at"
        # The two daemons' sockets: rootful, and the runner's rootless one.
        self.sockets = [tmp_path / "docker.sock", tmp_path / "rootless-docker.sock"]
        for sock in self.sockets:
            sock.touch()
        self.docker = tmp_path / "docker"
        self.docker.write_text(f"#!{sys.executable} -I\n{FAKE_DOCKER}")
        self.docker.chmod(self.docker.stat().st_mode | stat.S_IXUSR)
        self.poweroff = tmp_path / "powered-off"

    def running(self, socket: int, *containers: dict[str, str]) -> None:
        Path(f"{self.sockets[socket]}.ps").write_text(json.dumps(list(containers)))

    def unreadable(self, socket: int) -> None:
        Path(f"{self.sockets[socket]}.exit").write_text("1")

    def idle_since(self, seconds_ago: int) -> None:
        self.stamp.parent.mkdir(parents=True, exist_ok=True)
        self.stamp.write_text(f"{int(time.time()) - seconds_ago}\n")

    def guard(self) -> subprocess.CompletedProcess[str]:
        argv = [sys.executable, "-I", str(self.script), *self._flags()]
        return subprocess.run(argv, capture_output=True, text=True, timeout=60, check=False)

    def guard_at(self, now: int) -> tuple[int, str]:
        """The same rendered script, run in this process on a fake clock
        that reads `now`: its exit code and what it logged."""
        spec = importlib.util.spec_from_file_location("cassini_idle_guard_under_test", self.script)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.time = SimpleNamespace(time=lambda: float(now))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = module.main(self._flags())
        return code, out.getvalue()

    def _flags(self) -> list[str]:
        argv = [
            "--conf",
            str(self.conf),
            "--token",
            str(self.token),
            "--stamp",
            str(self.stamp),
            "--docker",
            str(self.docker),
            "--api",
            f"{self.base}/v1",
            "--metadata",
            f"{self.base}/hetzner/v1/metadata",
            "--imds",
            self.base,
            "--poweroff",
            f"touch {self.poweroff}",
            "--slots",
            str(self.slot_script),
        ]
        for sock in self.sockets:
            argv += ["--socket", str(sock)]
        for root in self.roots:
            argv += ["--root", str(root)]
        return argv

    def deleted(self) -> list[dict[str, Any]]:
        return [r for r in self.api.requests if r["method"] == "DELETE"]

    def asked(self) -> list[dict[str, Any]]:
        return list(self.api.requests)

    # --- the box's slots, through cassini's own slots.py -----------------------

    @property
    def run_root(self) -> str:
        return str(self.roots[0])

    def fence(self) -> slots.Fence | None:
        return slots.read_fence(self.run_root)

    def reserve(self, run_id: str = "r-placed") -> slots.Reservation:
        """A run `cassini run` placed here reserves its slot before it syncs."""
        return slots.reserve(self.run_root, run_id, count=2, limit=1)

    def run_dir(
        self, wid: str, run_id: str | None, *, root: int = 0, finished: bool = True, pulled: str | None = None
    ) -> Path:
        """A run directory as a run leaves it: the record its supervisor
        writes when the run starts, and, once `finished`, its manifest. A
        client whose pull landed leaves a marker in the run root naming
        `pulled`, a run id, and this directory (results.PullMarker)."""
        where = self.roots[root] / wid
        if run_id is not None:
            manifest.write_run_started(str(where), manifest.RunStarted(run_id, wid, "2026-11-25T08:00:00+00:00"))
            if finished:
                manifest.write(str(where), manifest.Manifest(run_id=run_id, wid=wid, suites=(), exit_code=0))
        else:
            where.mkdir(parents=True)
        (where / ".cassini-supervisor-2026-11-25.log").write_text("[supervisor] done\n")
        if pulled is not None:
            marker = results.PullMarker(pulled, wid, ("innet_251125_0800",), None, "2026-11-25T09:00:00+00:00")
            (self.roots[root] / results.pull_marker_name(pulled)).write_text(marker.to_json())
        return where

    def ended(self, run_dir: Path, seconds_ago: float) -> None:
        """Make every entry of `run_dir`, and the directory itself, last
        changed `seconds_ago`."""
        when = time.time() - seconds_ago
        for path in [*run_dir.iterdir(), run_dir]:
            os.utime(path, (when, when), follow_symlinks=False)

    def puts(self) -> list[dict[str, Any]]:
        """Each label write the guard made, its body as sent."""
        return [r for r in self.api.requests if r["method"] == "PUT"]


class Imds:
    """EC2's instance metadata service, the slice the AWS guard reads: an
    IMDSv2 session token from PUT /latest/api/token, then the instance's
    tags under /latest/meta-data/tags/instance, which answer 404 unless the
    launch enabled InstanceMetadataTags (`tags` None)."""

    def __init__(self) -> None:
        self.tags: dict[str, str] | None = {}
        self.requests: list[tuple[str, str]] = []

    def answer(self, method: str, path: str, headers: Any) -> tuple[int, bytes]:
        self.requests.append((method, path))
        if path == "/latest/api/token":
            if method != "PUT" or not headers.get("X-aws-ec2-metadata-token-ttl-seconds"):
                return 400, b"bad token request"
            return 200, IMDS_TOKEN.encode()
        if method != "GET" or headers.get("X-aws-ec2-metadata-token") != IMDS_TOKEN:
            return 401, b"unauthorized"
        root = "/latest/meta-data/tags/instance"
        if self.tags is None or not (path == root or path.startswith(root + "/")):
            return 404, b"not found"
        if path == root:
            return 200, "\n".join(self.tags).encode()
        key = path.removeprefix(root + "/")
        return (200, self.tags[key].encode()) if key in self.tags else (404, b"not found")


@pytest.fixture
def hetzner_api() -> Iterator[tuple[FakeHetzner, str, dict[str, str], Imds]]:
    """FakeHetzner, a Hetzner metadata service whose instance-id is the
    server the test names in `metadata["instance-id"]`, and EC2's instance
    metadata service, all on one localhost port."""
    fake = FakeHetzner()
    metadata: dict[str, str] = {}
    imds = Imds()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self) -> None:
            url = urlparse(self.path)
            if url.path.startswith("/latest/"):
                status, data = imds.answer(self.command, url.path, self.headers)
                self.send_response(status)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            if url.path.startswith("/hetzner/v1/metadata/"):
                key = url.path.removeprefix("/hetzner/v1/metadata/")
                status, data = (200, metadata[key].encode()) if key in metadata else (404, b"not found")
                self.send_response(status)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            query = parse_qs(url.query)
            fake.requests.append(
                {
                    "method": self.command,
                    "path": url.path.removeprefix("/v1"),
                    "authorization": self.headers.get("Authorization"),
                    "body": body,
                }
            )
            status, payload = fake.handle(self.command, url.path, query, body)
            out = b"" if payload is None else json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        do_GET = do_DELETE = do_PUT = _serve

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield fake, f"http://127.0.0.1:{server.server_address[1]}", metadata, imds
    server.shutdown()
    server.server_close()


def _box(
    tmp_path, hetzner_api, *, labels: dict[str, str] | None = None, idle_minutes: int = 120, min_idle: int = 0
) -> Box:
    fake, base, metadata, _ = hetzner_api
    server = fake.add_server("burst-1", labels or {"cassini.fleet": "ephemeral", "cassini.pool": "burst"})
    metadata["instance-id"] = str(server["id"])
    return Box(tmp_path, fake, base, _pool(tmp_path, idle_timeout_s=idle_minutes * 60, min_idle_servers=min_idle))


LIMIT_S = 120 * 60 + GRACE_S


@pytest.mark.parametrize("socket", [0, 1], ids=["rootful", "rootless"])
@pytest.mark.parametrize("live", [SUPERVISOR, SLICE], ids=["run", "slice"])
def test_a_live_cassini_run_or_slice_on_either_daemon_restarts_the_clock_and_asks_nobody(
    tmp_path, hetzner_api, socket, live
):
    box = _box(tmp_path, hetzner_api)
    box.idle_since(LIMIT_S + 600)
    box.running(socket, FOREIGN, live)

    done = box.guard()

    assert done.returncode == 0, done.stderr
    assert abs(int(box.stamp.read_text()) - time.time()) < 60
    assert box.asked() == []


def test_a_leftover_sidecar_or_someone_elses_container_is_not_life(tmp_path, hetzner_api):
    """A worktree-scoped sidecar outlives its run, and a container that is
    not cassini's is none of the fleet's business: neither keeps an idle
    server billing. Only a run's supervisor or a slice restarts the clock
    (cassini-9rx5.29)."""
    old = str(int(time.time()) - LIMIT_S - 600)
    box = _box(
        tmp_path,
        hetzner_api,
        labels={"cassini.fleet": "ephemeral", "cassini.pool": "burst", "cassini.busy-at": old, "cassini.seen-at": old},
    )
    box.idle_since(LIMIT_S + 60)
    before = box.stamp.read_text()
    box.running(1, SIDECAR, FOREIGN)
    box.running(0, FOREIGN)

    done = box.guard()

    assert done.returncode == 0, done.stderr + done.stdout
    assert box.stamp.read_text() == before
    assert len(box.deleted()) == 1


def test_an_idle_server_inside_its_limit_asks_nobody(tmp_path, hetzner_api):
    box = _box(tmp_path, hetzner_api)
    box.idle_since(LIMIT_S - 600)

    done = box.guard()

    assert done.returncode == 0, done.stderr
    assert box.asked() == []
    assert box.api.servers


def test_an_idle_server_past_its_limit_deletes_itself_with_the_fleet_token(tmp_path, hetzner_api):
    """The controller stopped: no container, no busy-at or seen-at inside
    the limit. The server deletes itself, through the token it was given."""
    old = str(int(time.time()) - LIMIT_S - 600)
    box = _box(
        tmp_path,
        hetzner_api,
        labels={"cassini.fleet": "ephemeral", "cassini.pool": "burst", "cassini.busy-at": old, "cassini.seen-at": old},
    )
    box.idle_since(LIMIT_S + 60)

    done = box.guard()

    assert done.returncode == 0, done.stderr + done.stdout
    [delete] = box.deleted()
    assert delete["authorization"] == f"Bearer {TOKEN}"
    assert box.api.servers == {}
    assert TOKEN not in done.stdout + done.stderr


@pytest.mark.parametrize("label", ["cassini.seen-at", "cassini.busy-at"])
def test_a_controller_that_still_sees_the_server_keeps_it(tmp_path, hetzner_api, label):
    """A live controller whose archive copy is failing keeps an idle server
    on purpose, so its results are not lost. Its stamps are a sign of life
    the guard respects."""
    recent = str(int(time.time()) - 120)
    box = _box(tmp_path, hetzner_api, labels={"cassini.fleet": "ephemeral", "cassini.pool": "burst", label: recent})
    box.idle_since(LIMIT_S + 60)

    done = box.guard()

    assert done.returncode == 0, done.stderr
    assert box.deleted() == []
    assert box.api.servers


# A fixed clock for the guard: 2027-01-15 08:00 UTC.
GUARD_NOW = 1_800_000_000


@pytest.mark.parametrize("label", ["cassini.seen-at", "cassini.busy-at"])
@pytest.mark.parametrize(
    "ahead_s, kept",
    [(9 * 60, True), (10 * 60, True), (10 * 60 + 1, False), (11 * 60, False), (9_999_999_999 - GUARD_NOW, False)],
    ids=["9m", "10m", "10m1s", "11m", "9999999999"],
)
def test_a_stamp_more_than_ten_minutes_ahead_of_the_servers_clock_keeps_nothing(
    tmp_path, hetzner_api, label, ahead_s, kept
):
    """`now - stamp < limit` holds for any stamp in the future, so a clock
    that ran fast, or a value written by hand, would keep an idle server
    forever. Up to ten minutes ahead a stamp still keeps it, as the
    controller reads it (policy.readable_stamp); further ahead it is read as
    absent, and nothing else keeps the server."""
    labels = {"cassini.fleet": "ephemeral", "cassini.pool": "burst", label: str(GUARD_NOW + ahead_s)}
    box = _box(tmp_path, hetzner_api, labels=labels)
    box.stamp.parent.mkdir(parents=True, exist_ok=True)
    box.stamp.write_text(f"{GUARD_NOW - LIMIT_S - 60}\n")

    code, logged = box.guard_at(GUARD_NOW)

    assert code == 0, logged
    assert (box.deleted() == []) is kept, logged


@pytest.mark.parametrize("ahead_s, kept", [(9 * 60, True), (11 * 60, False)], ids=["9m", "11m"])
def test_a_sibling_busy_at_far_ahead_does_not_keep_the_pool_warm(tmp_path, hetzner_api, ahead_s, kept):
    """min_idle_servers keeps a server while a server of its pool was busy
    inside the idle timeout; a sibling's busy-at more than ten minutes ahead
    says nothing about when the pool was busy."""
    sibling = {"cassini.fleet": "ephemeral", "cassini.pool": "burst", "cassini.busy-at": str(GUARD_NOW + ahead_s)}
    old = str(GUARD_NOW - LIMIT_S - 600)
    box = _box(
        tmp_path,
        hetzner_api,
        labels={"cassini.fleet": "ephemeral", "cassini.pool": "burst", "cassini.busy-at": old, "cassini.seen-at": old},
        min_idle=1,
    )
    hetzner_api[0].add_server("burst-2", sibling)
    box.stamp.parent.mkdir(parents=True, exist_ok=True)
    box.stamp.write_text(f"{GUARD_NOW - LIMIT_S - 60}\n")

    code, logged = box.guard_at(GUARD_NOW)

    assert code == 0, logged
    assert (box.deleted() == []) is kept, logged


def _warm_pool(tmp_path, hetzner_api, *, min_idle: int, sibling: dict[str, str]) -> Box:
    """An idle server of pool burst (idle timeout 120 minutes) whose own
    stamps are older than the guard's limit, beside a sibling labelled
    `sibling`."""
    fake = hetzner_api[0]
    old = str(int(time.time()) - LIMIT_S - 600)
    box = _box(
        tmp_path,
        hetzner_api,
        labels={"cassini.fleet": "ephemeral", "cassini.pool": "burst", "cassini.busy-at": old, "cassini.seen-at": old},
        min_idle=min_idle,
    )
    fake.add_server("burst-2", sibling)
    box.idle_since(LIMIT_S + 60)
    return box


def _busy(seconds_ago: int, pool: str = "burst", fleet: str = "ephemeral") -> dict[str, str]:
    return {"cassini.fleet": fleet, "cassini.pool": pool, "cassini.busy-at": str(int(time.time()) - seconds_ago)}


def test_a_server_its_pool_keeps_warm_is_kept_while_a_server_of_the_pool_was_busy(tmp_path, hetzner_api):
    """min_idle_servers keeps idle servers while the pool is busy: one of
    its servers was busy inside the idle timeout (policy.keep_warm). The
    guard keeps the same promise, so a stopped controller does not take
    the warm server away from the next run."""
    box = _warm_pool(tmp_path, hetzner_api, min_idle=1, sibling=_busy(30 * 60))

    done = box.guard()

    assert done.returncode == 0, done.stderr + done.stdout
    assert box.deleted() == []
    assert "min_idle_servers" in done.stdout
    [listing] = box.api.calls("GET", "/servers")
    assert listing["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    "min_idle, sibling",
    [
        (0, _busy(30 * 60)),
        (1, _busy(120 * 60 + 60)),
        (1, _busy(30 * 60, pool="other")),
        (1, _busy(30 * 60, fleet="builder")),
    ],
    ids=["no-min-idle", "pool-idle-past-its-timeout", "another-pools-server", "a-builder"],
)
def test_a_pool_that_keeps_nothing_warm_lets_the_idle_server_go(tmp_path, hetzner_api, min_idle, sibling):
    box = _warm_pool(tmp_path, hetzner_api, min_idle=min_idle, sibling=sibling)

    done = box.guard()

    assert done.returncode == 0, done.stderr + done.stdout
    assert len(box.deleted()) == 1


@pytest.mark.parametrize("fleet", ["builder", None])
def test_a_server_not_labelled_ephemeral_is_never_deleted(tmp_path, hetzner_api, fleet):
    """A bake's builder boots the same cloud-init; it and any server without
    the fleet's label are not the guard's to delete."""
    labels = {"cassini.pool": "burst"} if fleet is None else {"cassini.fleet": fleet, "cassini.pool": "burst"}
    box = _box(tmp_path, hetzner_api, labels=labels)
    box.idle_since(LIMIT_S + 60)

    done = box.guard()

    assert done.returncode == 0, done.stderr
    assert box.deleted() == []


def test_a_daemon_that_cannot_be_read_decides_nothing(tmp_path, hetzner_api):
    """A missed reading must never delete a server: one daemon erroring
    leaves the clock where it was and asks nobody. The guard says so and
    ends well, so its unit does not fail every five minutes; a guard that
    crashed before deciding would also leave the clock and ask nobody."""
    box = _box(tmp_path, hetzner_api)
    box.idle_since(LIMIT_S + 60)
    before = box.stamp.read_text()
    box.unreadable(0)

    done = box.guard()

    assert done.returncode == 0, done.stderr
    assert "a daemon could not be read: nothing decided" in done.stdout.splitlines()
    assert box.stamp.read_text() == before
    assert box.asked() == []


def test_a_daemon_whose_socket_does_not_exist_runs_no_container(tmp_path, hetzner_api):
    """A server whose rootless install failed has no runner daemon, so
    nothing runs there, and the guard still times it out."""
    old = str(int(time.time()) - LIMIT_S - 600)
    box = _box(tmp_path, hetzner_api, labels={"cassini.fleet": "ephemeral", "cassini.seen-at": old})
    box.sockets[1].unlink()
    box.idle_since(LIMIT_S + 60)

    done = box.guard()

    assert done.returncode == 0, done.stderr
    assert len(box.deleted()) == 1


def test_a_new_boot_starts_the_clock_afresh(tmp_path, hetzner_api):
    """The stamp lives in /run, which every boot empties, so a server booted
    from a snapshot never inherits the builder's clock. The first run with
    no stamp starts it and deletes nothing."""
    box = _box(tmp_path, hetzner_api)

    done = box.guard()

    assert done.returncode == 0, done.stderr
    assert abs(int(box.stamp.read_text()) - time.time()) < 60
    assert box.asked() == []
    unit = _files(service.user_data(_pool(tmp_path), "burst-1"))["/etc/systemd/system/cassini-fleet-idle-guard.service"]
    assert "--stamp /run/cassini-fleet/busy-at" in unit["content"]


# --- the delete gate's rules, on the guard's own box (cassini-2i57.60) ----------------


def _idle_past(tmp_path, hetzner_api, *, labels: dict[str, str] | None = None) -> Box:
    """burst-1, idle past its limit, the controller's stamps on it older
    than that: nothing on the provider's side keeps it."""
    old = str(int(time.time()) - LIMIT_S - 600)
    stamps = {"cassini.fleet": "ephemeral", "cassini.pool": "burst", "cassini.busy-at": old, "cassini.seen-at": old}
    box = _box(tmp_path, hetzner_api, labels={**stamps, **(labels or {})})
    box.idle_since(LIMIT_S + 60)
    return box


def test_an_idle_server_is_fenced_and_its_intent_recorded_before_it_deletes_itself(tmp_path, hetzner_api):
    """Invariants 6 and 7, on the guard's own box: the fence first, then the
    intent, then the delete. The fence is the gate's, cassini's own
    `.slots/draining` holding the operation id `guard` until the pool's
    unreachable timeout. The intent is written over the labels as read just
    then, all of them kept, so a look that sees the server before it goes
    reads draining.guard and the deletion as the guard's."""
    box = _idle_past(tmp_path, hetzner_api)
    before = dict(next(iter(box.api.servers.values()))["labels"])
    fenced_at_put: list[slots.Fence | None] = []
    handle = box.api.handle

    def watching(method: str, path: str, query: dict, body: Any) -> tuple[int, Any]:
        if method == "PUT":
            fenced_at_put.append(box.fence())
        return handle(method, path, query, body)

    box.api.handle = watching  # type: ignore[method-assign]

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    methods = [r["method"] for r in box.asked()]
    assert methods.index("PUT") < methods.index("DELETE"), methods
    [put] = box.puts()
    assert put["body"] == {"labels": {**before, "cassini.intent": f"draining.{GUARD_OP}"}}
    assert put["authorization"] == f"Bearer {TOKEN}"
    [fence] = fenced_at_put
    assert fence is not None and fence.op == GUARD_OP, "the intent was written before the box was fenced"
    assert abs(fence.until - fence.created_at - FENCE_TTL_S) < 1
    assert len(box.deleted()) == 1
    assert box.fence() == fence, "the box goes with its fence; nothing removes it first"


@pytest.mark.parametrize("taken", ["held", "reserved"])
def test_a_slot_held_or_reserved_keeps_the_server_and_its_own_fence_is_removed(tmp_path, hetzner_api, taken):
    """A run `cassini run` placed here reserves its slot before it syncs,
    and its supervisor holds one while it runs: either keeps the server,
    whatever the clock says, as it keeps one from the delete gate. A slot
    held with no container seen is a supervisor admitted between the
    guard's look at the daemons and its fence. The guard removes only its
    own fence, writes no intent, and deletes nothing."""
    box = _idle_past(tmp_path, hetzner_api)
    with contextlib.ExitStack() as stack:
        if taken == "held":
            # As a supervisor does: its slots provisioned, then one held.
            slots.provision(box.run_root, count=2)
            stack.enter_context(slots.acquire(box.run_root, count=2, wait=False, reservation="r-held", kind="run"))
        else:
            box.reserve()

        done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert box.deleted() == [] and box.puts() == []
    assert "run slots are held or reserved" in done.stdout, done.stdout
    assert box.fence() is None, "the guard left its fence behind"
    if taken == "reserved":
        assert [r.run_id for r in slots.listing(box.run_root).reserved] == ["r-placed"]


def test_another_operations_live_fence_keeps_the_server_and_stays_its_own(tmp_path, hetzner_api):
    """A fence has one owner. The controller's gate, or the reclaim
    watcher, holds the box: the guard writes nothing, removes nothing, and
    the server stays for that operation to finish."""
    box = _idle_past(tmp_path, hetzner_api)
    theirs = slots.fence(box.run_root, "0a1b2c3d4e5f", ttl_s=3600)

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert box.deleted() == [] and box.puts() == []
    assert "its box was not fenced" in done.stdout and "0a1b2c3d4e5f" in done.stdout, done.stdout
    assert box.fence() == theirs


def test_another_operations_expired_fence_is_replaced_and_the_server_goes(tmp_path, hetzner_api):
    """A fence past its expiry fences nothing (its intent's deadline has
    passed too), so the guard's own fence replaces it, as the gate's does."""
    box = _idle_past(tmp_path, hetzner_api)
    slots.fence(box.run_root, "0a1b2c3d4e5f", ttl_s=60, now=time.time() - 3600)

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert len(box.deleted()) == 1
    fence = box.fence()
    assert fence is not None and fence.op == GUARD_OP


def test_another_operations_draining_intent_keeps_the_server_and_takes_no_fence(tmp_path, hetzner_api):
    """The controller's gate may wait for a snapshot of a box it cannot
    reach, and a kill's copy takes minutes: their draining intent keeps the
    server, before the guard fences anything."""
    box = _idle_past(tmp_path, hetzner_api, labels={"cassini.intent": "draining.0a1b2c3d4e5f"})

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert box.deleted() == [] and box.puts() == []
    assert "another operation is deleting it" in done.stdout, done.stdout
    assert box.fence() is None


@pytest.mark.parametrize(
    "held, written",
    [("requested.0a1b2c3d4e5f", True), ("draining", False), ("half-written", False)],
    ids=["a-creates-requested", "no-op-id", "unreadable"],
)
def test_the_guard_writes_its_intent_over_a_creates_and_over_nothing_it_cannot_read(
    tmp_path, hetzner_api, held, written
):
    """A create's requested intent is cleared by the first look that lists
    its server; a controller stopped before that look leaves it, and the
    guard writes its own over it. A value this version cannot read is left
    as it is (invariant 12): the guard says its intent is not on record,
    and the server still goes, as the gate's deletion does over one."""
    box = _idle_past(tmp_path, hetzner_api, labels={"cassini.intent": held})

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert len(box.deleted()) == 1
    assert [p["body"]["labels"]["cassini.intent"] for p in box.puts()] == ([f"draining.{GUARD_OP}"] if written else [])
    assert ("its intent is not on record" in done.stdout) is not written, done.stdout


def test_a_run_directory_no_client_pulled_keeps_the_server_for_a_day_after_the_newest_run_ended(tmp_path, hetzner_api):
    """The guard copies nothing, so a run whose results no client brought
    home keeps its server, until a day after the newest run on the box
    ended: a stopped controller costs at most a day of one server
    (docs/architecture/fleet-state.md, "Departures"). Its fence is removed
    and no intent written while it waits."""
    box = _idle_past(tmp_path, hetzner_api)
    run_dir = box.run_dir("sa-0000aaaa", "r-1", root=1)
    box.ended(run_dir, 23 * 3600)

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert box.deleted() == [] and box.puts() == []
    assert "no client pulled" in done.stdout and str(run_dir) in done.stdout, done.stdout
    assert box.fence() is None

    box.ended(run_dir, 24 * 3600 + 60)
    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert len(box.deleted()) == 1


@pytest.mark.parametrize(
    "started, finished, pulled, kept",
    [
        ("r-1", True, "r-1", False),
        ("r-1", True, "r-0", True),
        ("r-2", False, "r-1", True),
        ("r-1", True, None, True),
    ],
    ids=["its-current-run-pulled", "another-run-pulled", "a-later-run-never-finished", "no-marker"],
)
def test_a_pull_marker_counts_only_for_the_run_the_directory_records_as_its_current_one(
    tmp_path, hetzner_api, started, finished, pulled, kept
):
    """A worktree's runs share one run directory, so only a marker that
    names the run the directory's own record names now, and that
    directory, says its client has them. A later run that started there and
    never finished (killed, or its box rebooted) is its current run, and no
    client pulled it."""
    box = _idle_past(tmp_path, hetzner_api)
    if not finished:
        # The run before it finished there, and its client pulled it.
        box.run_dir("sa-0000aaaa", "r-1", pulled="r-1")
    run_dir = box.run_dir("sa-0000aaaa", started, finished=finished, pulled=pulled)

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert (box.deleted() == []) is kept, done.stdout
    if kept:
        assert str(run_dir) in done.stdout, done.stdout


def test_a_controller_back_between_the_intent_and_the_delete_keeps_the_server_and_its_stamp(tmp_path, hetzner_api):
    """The guard reads its labels again before the call. A controller that
    stamped cassini.seen-at after the guard wrote its intent keeps the
    server: the guard clears its own intent over the labels as they are
    then, so the controller's new stamp stays, and removes its fence."""
    box = _idle_past(tmp_path, hetzner_api)
    [server] = box.api.servers.values()
    fresh = str(int(time.time()))
    handle = box.api.handle

    def controller_returns(method: str, path: str, query: dict, body: Any) -> tuple[int, Any]:
        answer = handle(method, path, query, body)
        if method == "PUT" and body["labels"].get("cassini.intent") == f"draining.{GUARD_OP}":
            server["labels"]["cassini.seen-at"] = fresh
        return answer

    box.api.handle = controller_returns  # type: ignore[method-assign]

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert box.deleted() == []
    assert "the controller keeps it" in done.stdout, done.stdout
    assert "cassini.intent" not in server["labels"]
    assert server["labels"]["cassini.seen-at"] == fresh
    assert box.fence() is None


def test_a_box_no_run_has_synced_cassini_to_goes_unfenced_only_while_it_holds_no_slot(tmp_path, hetzner_api):
    """cassini reaches a server with its first run, so a server no run
    ever reached has no slot script to fence with. Its `.slots` then holds
    only the cap file cloud-init wrote, and the guard goes on, saying it is
    unfenced. A box that holds a slot or a reservation but no cassini (a
    client that stopped between its reservation and its sync) keeps the
    server, until nothing there changed for a day."""
    box = _idle_past(tmp_path, hetzner_api)
    box.slot_script = tmp_path / "no-cassini-here" / "slots.py"
    box.reserve()

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert box.deleted() == [] and box.puts() == []
    assert "to fence its box with" in done.stdout and "sa-reservation-0" in done.stdout, done.stdout

    for entry in (box.roots[0] / slots.SLOTS_DIR).iterdir():
        entry.unlink()
    (box.roots[0] / slots.SLOTS_DIR / slots.CAP_NAME).write_text("2\n")
    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert len(box.deleted()) == 1
    assert "it reads the box unfenced" in done.stdout, done.stdout
    assert box.fence() is None


def _when_the_intent_is_written(box: Box, change: Any) -> None:
    """Call `change()` once the guard has written its intent: after its
    first reading of the box, and before its second."""
    handle = box.api.handle

    def changing(method: str, path: str, query: dict, body: Any) -> tuple[int, Any]:
        answer = handle(method, path, query, body)
        if method == "PUT" and body["labels"].get("cassini.intent") == f"draining.{GUARD_OP}":
            change()
        return answer

    box.api.handle = changing  # type: ignore[method-assign]


def _fence_file(box: Box) -> Path:
    return box.roots[0] / slots.SLOTS_DIR / slots.FENCE_NAME


@pytest.mark.parametrize("change", ["reserved", "held", "live", "lost", "expired"])
def test_what_changes_on_the_box_between_its_two_readings_keeps_the_server(tmp_path, hetzner_api, change):
    """Invariant 7's second reading, the last thing before the call. A
    writer that ignores the fence (a supervisor of an older slots.py, the
    gate's "Mixed versions") reserves or holds a slot, a run goes live, the
    fence is replaced by another operation's, or expires by the box's
    clock: each keeps the server, though the first reading found the box
    empty. The guard clears its own intent, and removes its own fence,
    never another operation's."""
    box = _idle_past(tmp_path, hetzner_api)
    slots.provision(box.run_root, count=2)
    theirs: list[slots.Fence] = []
    with contextlib.ExitStack() as stack:

        def happen() -> None:
            now = time.time()
            if change == "reserved":
                late = {"slot": 1, "run_id": "r-late", "taken_at": now}
                Path(slots.reservation_path(box.run_root, 1)).write_text(json.dumps(late))
            elif change == "held":
                fd = os.open(slots.slot_paths(box.run_root, 2)[1], os.O_RDWR)
                stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            elif change == "live":
                box.running(1, SUPERVISOR)
            elif change == "lost":
                _fence_file(box).unlink()
                theirs.append(slots.fence(box.run_root, "0a1b2c3d4e5f", ttl_s=3600))
            else:
                expired = {"op": GUARD_OP, "created_at": now - 7200, "until": now - 60}
                _fence_file(box).write_text(json.dumps(expired))

        _when_the_intent_is_written(box, happen)
        done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert box.deleted() == [], done.stdout
    assert ": kept" in done.stdout, done.stdout
    [server] = box.api.servers.values()
    assert "cassini.intent" not in server["labels"], "its intent stayed after the keep"
    assert box.fence() == (theirs[0] if theirs else None), "the guard left its fence, or removed another's"
    if change in ("lost", "expired"):
        assert "its fence is not its own" in done.stdout, done.stdout


@pytest.mark.parametrize("how", ["no-reply", "traceback"])
def test_a_fence_take_whose_answer_is_lost_removes_the_fence_it_may_have_made(tmp_path, hetzner_api, how):
    """The slot script made the fence and then its answer never came back
    (a crash, a timeout, a lost reply). The guard keeps the server, and
    removes its own fence by its operation id all the same, as the gate
    does (docs/architecture/fleet-state.md, "Delete gate"): otherwise the
    box would admit no run for the fence's hour, every time it happened."""
    box = _idle_past(tmp_path, hetzner_api)
    ends = "sys.exit(1)" if how == "no-reply" else "raise RuntimeError('the box went away')"
    wrapper = tmp_path / "slots-that-loses-the-fence-answer.py"
    wrapper.write_text(
        "import contextlib, io, runpy, sys\n"
        f"REAL = {str(slots.__file__)!r}\n"
        "if sys.argv[1] == 'fence':\n"
        "    with contextlib.redirect_stdout(io.StringIO()):\n"
        "        try:\n"
        "            runpy.run_path(REAL, run_name='__main__')\n"
        "        except SystemExit:\n"
        "            pass\n"
        f"    {ends}\n"
        "sys.argv[0] = REAL\n"
        "runpy.run_path(REAL, run_name='__main__')\n"
    )
    box.slot_script = wrapper

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert box.deleted() == [] and box.puts() == []
    assert "its box was not fenced" in done.stdout, done.stdout
    assert box.fence() is None, "the fence its take made stays for its whole hour"


def test_a_box_with_no_cassini_reads_its_slots_again_before_the_call(tmp_path, hetzner_api):
    """With no slot script nothing fences the box, so a client can reserve a
    slot while the guard scans the run roots and writes its labels. The
    guard reads `.slots` again at its second reading, and that reservation
    keeps the server."""
    box = _idle_past(tmp_path, hetzner_api)
    box.slot_script = tmp_path / "no-cassini-here" / "slots.py"
    _when_the_intent_is_written(box, box.reserve)

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert box.deleted() == [], done.stdout
    assert "sa-reservation-0" in done.stdout, done.stdout
    assert [r.run_id for r in slots.listing(box.run_root).reserved] == ["r-placed"]


def test_a_box_with_no_cassini_whose_slots_changed_a_day_ago_goes_unfenced(tmp_path, hetzner_api):
    """A client that reserved a slot and stopped before its sync leaves the
    slot files and a lapsed reservation, and no cassini. Nothing there
    changed for a day: no run can hold or reserve a slot it has not touched
    since, so the guard goes on, unfenced."""
    box = _idle_past(tmp_path, hetzner_api)
    box.slot_script = tmp_path / "no-cassini-here" / "slots.py"
    box.reserve()
    old = time.time() - 24 * 3600 - 60
    for entry in (box.roots[0] / slots.SLOTS_DIR).iterdir():
        os.utime(entry, (old, old), follow_symlinks=False)

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert len(box.deleted()) == 1, done.stdout
    assert "it reads the box unfenced" in done.stdout, done.stdout


def test_a_box_with_no_cassini_that_another_operation_fenced_keeps_the_server(tmp_path, hetzner_api):
    """The delete gate pipes its own slot script to a box, so it fences one
    that holds no cassini. The guard cannot read that fence through a slot
    script, but its `.slots` holds it, fresh: the server is kept, and the
    fence is the gate's to remove."""
    box = _idle_past(tmp_path, hetzner_api)
    box.slot_script = tmp_path / "no-cassini-here" / "slots.py"
    theirs = slots.fence(box.run_root, "0a1b2c3d4e5f", ttl_s=3600)

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert box.deleted() == [] and box.puts() == []
    assert slots.FENCE_NAME in done.stdout, done.stdout
    assert box.fence() == theirs


def test_a_half_written_run_started_record_beside_a_pulled_manifest_keeps_the_server(tmp_path, hetzner_api):
    """A run started there after the one its client pulled, and the record
    it wrote when it started cannot be read. The directory's current run is
    then unknown, and no marker can say a client has it: the server is
    kept, never deleted on the older run's marker."""
    box = _idle_past(tmp_path, hetzner_api)
    run_dir = box.run_dir("sa-0000aaaa", "r-1", pulled="r-1")
    (run_dir / manifest.RUN_STARTED_NAME).write_text('{"run_id": "r-2", "wid": "sa-0')

    done = box.guard()

    assert done.returncode == 0, done.stdout + done.stderr
    assert box.deleted() == [], done.stdout
    assert "no client pulled" in done.stdout and str(run_dir) in done.stdout, done.stdout


AWS_LIMIT_S = 1800 + GRACE_S


def _aws_box(tmp_path, hetzner_api, tags: dict[str, str] | None, *, min_idle: int = 0) -> tuple[Box, Imds]:
    """An AWS server of pool spot (idle timeout 30 minutes) whose instance
    metadata shows `tags`, or no tags at all (None: InstanceMetadataTags off)."""
    fake, base, _, imds = hetzner_api
    imds.tags = tags
    return Box(tmp_path, fake, base, _aws_pool(tmp_path, idle_timeout_s=1800, min_idle_servers=min_idle)), imds


def _aws_tags(**stamps: int) -> dict[str, str]:
    """The tags an AWS fleet server carries (aws.py), with each named stamp
    (busy_at, seen_at) that many seconds old."""
    tags = {"Project": "cassini-fleet", "Owner": "maintainer.mirin", "Name": "spot-1"}
    tags |= {"cassini.fleet": "ephemeral", "cassini.pool": "spot"}
    now = int(time.time())
    tags |= {f"cassini.{key.replace('_', '-')}": str(now - age) for key, age in stamps.items()}
    return tags


def test_an_idle_aws_server_past_its_limit_powers_itself_off(tmp_path, hetzner_api):
    """Nothing kept it: no live run, and the controller's stamps on it are
    older than the limit. It powers off, and its launch template's
    InstanceInitiatedShutdownBehavior=terminate ends the instance and its
    volume with it. The tags come from instance metadata, IMDSv2 only, and
    no request goes anywhere else."""
    old = AWS_LIMIT_S + 600
    box, imds = _aws_box(tmp_path, hetzner_api, _aws_tags(busy_at=old, seen_at=old))
    box.idle_since(AWS_LIMIT_S + 60)

    done = box.guard()

    assert done.returncode == 0, done.stderr + done.stdout
    assert box.poweroff.exists()
    assert box.asked() == []
    assert imds.requests[0] == ("PUT", "/latest/api/token")


def test_an_aws_server_inside_its_limit_stays_on_and_asks_nobody(tmp_path, hetzner_api):
    box, imds = _aws_box(tmp_path, hetzner_api, _aws_tags())
    box.idle_since(AWS_LIMIT_S - 60)

    done = box.guard()

    assert done.returncode == 0, done.stderr
    assert not box.poweroff.exists()
    assert imds.requests == []


@pytest.mark.parametrize("stamp", ["seen_at", "busy_at"])
def test_an_aws_server_a_live_controller_still_sees_stays_on(tmp_path, hetzner_api, stamp):
    """The controller stamps cassini.seen-at on every server it reads and
    keeps, a warm one included, every two minutes; while either stamp is
    inside the limit the guard leaves the server to it (cassini-9rx5.29)."""
    box, _ = _aws_box(tmp_path, hetzner_api, _aws_tags(**{stamp: 120}), min_idle=1)
    box.idle_since(AWS_LIMIT_S + 60)

    done = box.guard()

    assert done.returncode == 0, done.stderr + done.stdout
    assert not box.poweroff.exists()
    assert "controller" in done.stdout


@pytest.mark.parametrize("fleet", ["builder", None])
def test_an_aws_server_not_labelled_ephemeral_stays_on(tmp_path, hetzner_api, fleet):
    """A bake's builder is powered off by the bake, never by the guard."""
    tags = _aws_tags()
    del tags["cassini.fleet"]
    if fleet is not None:
        tags["cassini.fleet"] = fleet
    box, _ = _aws_box(tmp_path, hetzner_api, tags)
    box.idle_since(AWS_LIMIT_S + 60)

    done = box.guard()

    assert done.returncode == 0, done.stderr
    assert not box.poweroff.exists()


def test_an_aws_server_whose_tags_cannot_be_read_decides_nothing(tmp_path, hetzner_api):
    """Without its tags the guard cannot tell a live controller from a
    stopped one, so a missed reading never powers a server off. It exits 1,
    so systemd records the failed run, and says why in its one line: the
    instance metadata answered 404, as it does with InstanceMetadataTags off
    (cassini-2i57.21: the word "metadata" anywhere in its output used to be
    the whole check)."""
    box, _ = _aws_box(tmp_path, hetzner_api, None)
    box.idle_since(AWS_LIMIT_S + 60)

    done = box.guard()

    assert not box.poweroff.exists()
    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stdout.splitlines() == [
        "the instance metadata gave no tags (HTTP Error 404: Not Found), so nothing is decided: "
        "is InstanceMetadataTags on?"
    ], done.stdout + done.stderr
    assert box.fence() is None


def test_an_idle_aws_server_is_fenced_and_says_its_fence_alone_records_its_intent(tmp_path, hetzner_api):
    """An AWS instance writes no tag: the guard holds no signer for
    CreateTags, and whether the instance role may call it is unverified
    (docs/architecture/fleet-state.md, "Gaps"). It fences its box as on
    Hetzner, says that the fence is its only record, and powers off with
    its fence still on the box."""
    old = AWS_LIMIT_S + 600
    box, _ = _aws_box(tmp_path, hetzner_api, _aws_tags(busy_at=old, seen_at=old))
    box.idle_since(AWS_LIMIT_S + 60)

    done = box.guard()

    assert done.returncode == 0, done.stderr + done.stdout
    assert box.poweroff.exists()
    assert "can write no tag: its fence alone records its intent" in done.stdout, done.stdout
    fence = box.fence()
    assert fence is not None and fence.op == GUARD_OP
    assert box.asked() == []


@pytest.mark.parametrize("keep", ["reserved", "unpulled"])
def test_an_aws_server_whose_box_holds_a_reservation_or_an_unpulled_run_stays_on(tmp_path, hetzner_api, keep):
    old = AWS_LIMIT_S + 600
    box, _ = _aws_box(tmp_path, hetzner_api, _aws_tags(busy_at=old, seen_at=old))
    box.idle_since(AWS_LIMIT_S + 60)
    if keep == "reserved":
        box.reserve()
    else:
        box.run_dir("sa-0000aaaa", "r-1")

    done = box.guard()

    assert done.returncode == 0, done.stderr + done.stdout
    assert not box.poweroff.exists()
    assert box.fence() is None


def _packages(text: str) -> list[str]:
    lines = text.splitlines()
    start = lines.index("packages:")
    end = next(i for i in range(start + 1, len(lines)) if not lines[i].startswith("  "))
    return [line.removeprefix("  - ") for line in lines[start + 1 : end]]


def _reap_job(tmp_path: Path, *, installed: bool) -> tuple[subprocess.CompletedProcess[str], Path, Path]:
    """Run the rendered cron.d job's command as cron would, through /bin/sh
    with the file's own variables, with the runner's home moved under
    tmp_path and a fake `cassini` recording how it was called."""
    entry = _files(service.user_data(_pool(tmp_path), "burst-1"))[REAP_CRON]
    lines = [line for line in entry["content"].splitlines() if line and not line.startswith("#")]
    env_lines = [line for line in lines if re.fullmatch(r"[A-Z_]+=\S*", line)]
    [job] = [line for line in lines if line not in env_lines]
    fields = job.split(None, 6)
    home = tmp_path / "home" / "sacirunner"
    (home / ".local" / "bin").mkdir(parents=True)
    called = tmp_path / "called"
    if installed:
        fake = home / ".local" / "bin" / "cassini"
        fake.write_text(
            f'#!/bin/sh\necho "$* CASSINI_LOCAL=$CASSINI_LOCAL DOCKER_HOST=$DOCKER_HOST" > {called}\necho reaped\n'
        )
        fake.chmod(0o755)
    env = {"PATH": "/usr/bin:/bin", "HOME": str(home), **dict(line.split("=", 1) for line in env_lines)}
    command = fields[6].replace("/home/sacirunner", str(home))
    done = subprocess.run(["/bin/sh", "-c", command], env=env, capture_output=True, text=True, timeout=60, check=False)
    return done, called, home / "cassini-reap.log"


def test_every_fleet_server_runs_the_reaper_as_the_runner_every_fifteen_minutes(tmp_path):
    """No fleet server used to reap, so a leftover sidecar or image stayed
    until the server went. The cloud-init installs cron and a cron.d job
    running `cassini reap` as sacirunner on the workload host itself
    (CASSINI_LOCAL=1), against the rootless daemon its runs use, logged
    where the boxes log it (cassini-9rx5.29)."""
    text = service.user_data(_pool(tmp_path), "burst-1")
    entry = _files(text)[REAP_CRON]

    assert "cron" in _packages(text)
    assert entry["permissions"] == "0644"
    [job] = [
        line
        for line in entry["content"].splitlines()
        if line and not line.startswith("#") and not re.fullmatch(r"[A-Z_]+=\S*", line)
    ]
    assert job.split(None, 6)[:6] == ["*/15", "*", "*", "*", "*", "sacirunner"]

    done, called, log = _reap_job(tmp_path, installed=True)

    assert done.returncode == 0, done.stderr
    assert called.read_text().split() == [
        "reap",
        "CASSINI_LOCAL=1",
        "DOCKER_HOST=unix:///run/user/1003/docker.sock",
    ]
    assert log.read_text() == "reaped\n"


@pytest.mark.parametrize("provider", ["hetzner", "aws"])
def test_the_reap_job_is_written_or_touched_after_its_user_exists(tmp_path, provider):
    """write_files runs before runcmd creates sacirunner, and cron, which
    the packages step has already started, rejects a line for a user it
    does not know and reads the file again only once its mtime changes. So
    on a stock image the job would never load; runcmd changes the file once
    sacirunner exists (cassini-9rx5.38)."""
    pool = _pool(tmp_path) if provider == "hetzner" else _aws_pool(tmp_path)
    commands = _runcmd(service.user_data(pool, "burst-1"))
    useradd = next(i for i, c in enumerate(commands) if "useradd" in c and "sacirunner" in c)

    assert [i for i, c in enumerate(commands) if REAP_CRON in c and i > useradd], commands[useradd:]


def test_the_reap_job_waits_quietly_for_cassini_to_be_installed(tmp_path):
    """cassini reaches a fleet server with its first run (sync.py
    push_box_copy installs it under the runner's ~/.local/bin). Until then
    the job does nothing, and says nothing cron would mail."""
    done, called, log = _reap_job(tmp_path, installed=False)

    assert done.returncode == 0, done.stderr
    assert done.stdout == done.stderr == ""
    assert not called.exists() and not log.exists()


def test_the_guard_script_runs_on_the_servers_python(tmp_path):
    """Ubuntu 24.04 ships Python 3.12, and the guard has nothing else: it
    must compile there, importing only the standard library."""
    script = _files(service.user_data(_pool(tmp_path), "burst-1"))[GUARD_SCRIPT]["content"]
    tree = ast.parse(script, GUARD_SCRIPT, feature_version=(3, 12))
    imported = {
        alias.name.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names
    }
    imported |= {
        node.module.split(".")[0] for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    }
    assert imported and imported <= set(sys.stdlib_module_names), imported - set(sys.stdlib_module_names)


def test_the_rendered_cloud_init_keeps_every_line_a_server_runs_and_no_comment(tmp_path):
    """The template's comments explain it to the repo's reader and are left
    out of what a server receives, which each provider caps (the limits,
    counted as sent: tests/test_fleet_cloud_init.py), while every line a
    server runs is kept: the #cloud-config marker, the AppArmor profile, and
    the guard script whole, its own comments included."""
    text = service.user_data(_aws_pool(tmp_path, min_idle_servers=1), "spot-1")

    lines = text.splitlines()
    assert lines[0] == "#cloud-config"
    assert not [line for line in lines[1:] if re.match(r" {0,2}#", line)]
    files = _files(text)
    assert (
        "/home/sacirunner/bin/rootlesskit flags=(unconfined) {"
        in files["/etc/apparmor.d/rootlesskit-sacirunner"]["content"]
    )
    assert files[GUARD_SCRIPT]["content"].startswith("#!/usr/bin/env python3\n")
