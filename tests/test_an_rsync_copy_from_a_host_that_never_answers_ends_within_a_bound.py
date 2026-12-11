"""An rsync copy from a host that does not answer ends within a bound, naming
the host, instead of hanging (cassini-u1yd).

cassini-074f bounded run_remote()'s ssh with ConnectTimeout and BatchMode, but
the ssh hops rsync makes for cassini/sync.py were spelled `-e ssh` and carried
neither: rsync_pull_tree(), the fleet's results archive copy that deleting a
server waits on, and _transport(), a run's push and pull. A host that never
answers then held the copy until macOS gave up on the TCP connect (75 s) or,
for a host that accepts and never speaks, forever. macOS openrsync's own
`--timeout` does not end it: it reports the stall and goes on waiting for its
ssh (measured for cassini-074f and again here). So one dark server could hold
reconcile's lock and stop every later tick.

Each test runs the copy in a child process with the real rsync and the real
ssh, the host an alias in the test's own ssh config: the `ssh` first on the
child's PATH, which rsync starts too, from
tests/test_a_host_that_never_answers_is_named_within_a_bound.py, with that
file's two dark shapes: a local listener that accepts and never speaks, and
TEST-NET-1, which drops every packet. The last test copies from a local sshd
whose sessions start late, to show that only the connect is bounded: a copy
that takes longer than ConnectTimeout still lands.

    the archive copy ends within the connect bound, naming the host      tree copy
    `cassini fleet kill` of a dark server keeps it, within its bound      kill
    a run's pull and push after the handshake end within the bound        transport
    a copy that runs past the connect bound still lands                   negative
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from cassini.runtime import SSH_CONNECT_TIMEOUT_S
from tests.fleet_world import IDLE, World, server
from tests.test_a_host_that_never_answers_is_named_within_a_bound import (  # noqa: F401 -- two fixtures
    ALIAS,
    DARK_SHAPES,
    Finished,
    _alias,
    _hung,
    _key_alias_body,
    _run,
    _ssh_calls,
    _start_sshd,
    _stop,
    short_dir,
    silent_host,
)

# One hop against a dark host: the connect bound, plus Python's start-up and
# rsync's own. Past it the copy is hanging, or waiting out the OS's connect.
HOP_BOUND_S = SSH_CONNECT_TIMEOUT_S + 10
# What `cassini fleet kill` spends besides its hops: the CLI's start-up, the
# fake provider's listing and probe, the ssh file it writes.
KILL_OVERHEAD_S = 20

# rsync_pull_tree(host, remote_dir, local_dir), printed.
_TREE_COPY = "import sys; from cassini import sync; print(sync.rsync_pull_tree(*sys.argv[1:4]))"

# `cassini fleet kill <name>` through the fake provider and probe the world
# names, copying with the rsync archive instead of the fake one, the seam
# tests/test_fleet_archive_results.py's rsync_archive() uses in-process.
_KILL = """\
import sys
from dataclasses import replace
from pathlib import Path

from cassini import main
from cassini.fleet import archive, context

built = context.build
context.build = lambda *a, **k: replace(
    built(*a, **k), archiver=lambda root: archive.RsyncArchiver(Path(root).expanduser())
)
sys.argv = ["cassini", "fleet", "kill", sys.argv[1]]
main.app()
"""

# A run's pull or push, after this process's handshake with the box
# succeeded: verified_daemon() answers as its cache would, and the box has
# gone dark since.
_TRANSPORT = """\
import sys

from cassini import runtime, sync

runtime.verified_daemon = lambda: runtime.VerifiedDaemon(name="the-box", rootless=True, endpoint="stub")
if sys.argv[1] == "pull":
    print("arrived:", sync.rsync_pull("/srv/sa-runs/sa-x/test-results/", sys.argv[2]))
else:
    sync.rsync_push(sys.argv[2], "/srv/sa-tests/sa-x")
"""


def _dark_body(shape: str, silent_port: int) -> str:
    """An ssh config Host block's body for a host that `shape`."""
    hostname, port = ("127.0.0.1", silent_port) if shape == "never answers" else ("192.0.2.1", 22)
    return f"  HostName {hostname}\n  Port {port}\n  ControlMaster no\n"


def _python(script: str, *args: str) -> list[str]:
    return [sys.executable, "-c", script, *args]


def _assert_every_hop_bounded(record: Path) -> list[list[str]]:
    calls = _ssh_calls(record)
    assert calls, "rsync started no ssh"
    for argv in calls:
        assert any(a.startswith("ConnectTimeout=") for a in argv), f"rsync's ssh without a ConnectTimeout: {argv}"
        assert "BatchMode=yes" in argv, f"rsync's ssh without BatchMode: {argv}"
    return calls


def _within(done: Finished, bound: float, what: str) -> None:
    assert done.returncode is not None, _hung(done, what)
    assert done.elapsed < bound, f"{what} took {done.elapsed:.1f}s; its bound is {bound}s:\n{done.output}"


@pytest.mark.parametrize("shape", DARK_SHAPES)
def test_an_archive_copy_from_a_dark_host_fails_within_its_bound_naming_the_host(tmp_path, silent_host, shape):  # noqa: F811
    bin_dir, _, record = _alias(tmp_path, ALIAS, _dark_body(shape, silent_host))

    done = _run(_python(_TREE_COPY, ALIAS, "/srv/sa-runs", str(tmp_path / "copy")), bin_dir)

    _within(done, HOP_BOUND_S, f"the archive copy from a host that {shape}")
    assert done.returncode == 0, done.output
    said = done.output.strip().splitlines()[-1]
    assert said != "None", f"a copy from a host that {shape} reported success:\n{done.output}"
    assert ALIAS in said, f"the failure does not name the host: {said!r}"
    _assert_every_hop_bounded(record)


def test_a_fleet_kill_of_a_server_that_never_answers_keeps_it_within_its_bound_naming_it(
    tmp_path,
    silent_host,  # noqa: F811
    monkeypatch,
):
    """The bug's own path: the copy a deletion waits on. The server is idle
    and readable, so only its copy can hold the kill up; the copy fails
    within its bound and the server is kept, named by its ssh alias.

    The copy makes several hops (cassini/fleet/archive.py: a marker pass and
    a results pass per run root), so its bound is the connect bound for each
    hop it made, not a count written down here."""
    world = World(tmp_path, monkeypatch).make(None, {"fleet-burst-1": IDLE}, [server("101", "burst-1")])
    bin_dir, _, record = _alias(tmp_path, "fleet-burst-1", _dark_body("never answers", silent_host))
    # The child's own home: nothing it writes or reads lands in the real one.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))

    done = _run(_python(_KILL, "burst-1"), bin_dir, alias="fleet-burst-1")

    assert done.returncode is not None, _hung(done, "`cassini fleet kill` of a server that never answers")
    hops = _assert_every_hop_bounded(record)
    _within(done, len(hops) * SSH_CONNECT_TIMEOUT_S + KILL_OVERHEAD_S, f"the kill's {len(hops)} hops")
    assert done.returncode != 0, f"the kill exited 0 with its copy failed:\n{done.output}"
    assert "not deleted" in done.output and "burst-1 is kept" in done.output, done.output
    assert "fleet-burst-1" in done.output, f"the report does not name the host:\n{done.output}"
    assert world.deleted() == [], "the server was deleted without its copy"


@pytest.mark.parametrize("direction", ["pull", "push"])
def test_a_runs_copy_from_a_box_dark_since_its_handshake_ends_within_the_bound(tmp_path, silent_host, direction):  # noqa: F811
    """_transport()'s hop, which a run's push and pull share: the handshake
    refuses a box that never answers before any copy starts, so this is the
    box that stopped answering after it, within one process."""
    bin_dir, _, record = _alias(tmp_path, ALIAS, _dark_body("never answers", silent_host))
    tree = tmp_path / "tree"
    tree.mkdir()
    (tree / "f.txt").write_text("x\n")
    local = tmp_path / "results" if direction == "pull" else tree

    done = _run(_python(_TRANSPORT, direction, str(local)), bin_dir)

    _within(done, HOP_BOUND_S, f"a run's {direction} from a box that never answers")
    if direction == "pull":
        assert done.returncode == 0, done.output
        assert done.output.strip().splitlines()[-1] == "arrived: False", done.output
    else:
        assert done.returncode != 0, f"the push exited 0 with nothing copied:\n{done.output}"
        assert f"{ALIAS}:/srv/sa-tests/sa-x/" in done.output, f"the failure does not name the host:\n{done.output}"
    _assert_every_hop_bounded(record)


def test_an_archive_copy_that_runs_past_the_connect_bound_still_lands(short_dir):  # noqa: F811
    """Negative: the connect bound ends a host that does not answer, never a
    copy that is working. The sshd starts each session's command only after
    longer than ConnectTimeout, so the copy runs past it, through the bounded
    hop, and lands."""
    seconds = SSH_CONNECT_TIMEOUT_S + 2
    sshd, server_process = _start_sshd(short_dir, force_command=f'sleep {seconds}; eval "$SSH_ORIGINAL_COMMAND"')
    source = short_dir / "srv" / "sa-runs"
    (source / "sa-x").mkdir(parents=True)
    (source / "sa-x" / "manifest.json").write_text("{}\n")
    copy = short_dir / "copy"
    try:
        bin_dir, _, record = _alias(short_dir, ALIAS, _key_alias_body(sshd, sshd.client_key, "  ControlMaster no\n"))

        done = _run(_python(_TREE_COPY, ALIAS, str(source), str(copy)), bin_dir)
    finally:
        _stop(server_process)

    assert done.returncode == 0, done.output
    assert done.output.strip().splitlines()[-1:] == ["None"], f"the copy did not complete:\n{done.output}"
    assert (copy / "sa-x" / "manifest.json").read_text() == "{}\n"
    assert done.elapsed >= seconds, f"the copy ended after {done.elapsed:.1f}s, before its session's {seconds}s"
    _assert_every_hop_bounded(record)
