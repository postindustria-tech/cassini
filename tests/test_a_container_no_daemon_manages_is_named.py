"""A container no Docker daemon manages is named, never left to hold memory unseen (cassini-tjzo).

Rootless dockerd's unit holds dockerd, containerd and one containerd shim per
container; each container's processes sit beside it, in a transient unit of
the identity's user manager, docker-<id>.scope. When the daemon dies, systemd
kills its unit and every shim with it, and the scopes keep running: on
worker-a-vm one such death left 117 processes in 25 of them holding 42.6 GB.
Docker's record of such a container says it is not running, or there is none
at all, so neither `docker ps` nor `ps -u sacirunner` (they run as the
identity's subordinate uids) shows what holds the memory. The hand cleanup
that day killed what `docker ps -a` did not list, and so left 13 scopes whose
records said "not running": three days later they still held 19.4 GB.

The provisioning drop-in (tests/test_a_dead_daemons_containers_die_with_it.py)
stops them with their daemon. This is what cassini can see without it. The
host probe reads the identity's container cgroups that hold processes and the
shims running for containers, and a cgroup that holds processes while no shim
runs for it is one no daemon manages: `top --once` and `stats --once` name it
by its unit, and a full-run launch warns before it admits anything. cassini
never stops one: it removes only what it can prove it owns
(docs/architecture/topology.md).

The probe here is the real text, run by a real shell. Only the cgroup root
is moved under tmp_path, and `pgrep` and `docker` are stand-ins that answer
as Linux's procps and an empty daemon would.

The questions, and the tests that answer them:

    a cgroup with processes and no shim?             named: its unit, processes, memory
    its processes in cgroups levels down?            counted, every level of the subtree
    a container whose shim runs?                     not named
    a shim that starts or exits while the probe runs? not named
    a scope with no process left in it?              not named
    a box whose cgroup tree cannot be read?          null, never an empty list
    a pgrep that fails, or lists shims with no id?   null: an unread shim listing is not an empty one
    stats --once?                                    the same list
    a full-run launch on such a box?                 warned by name, before admission decides
"""

from __future__ import annotations

import dataclasses
import json
import os
import uuid
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import lifecycle, main, top
from tests.test_admission_refuses_when_memory_short import STARVED, _start, launched  # noqa: F401 -- a fixture

pytestmark = pytest.mark.fakedocker

UID = str(os.getuid())


def _container_id() -> str:
    """A 64-hex container id, unique to the test that asks, so nothing another
    test or another worktree's run leaves behind can answer for it."""
    return (uuid.uuid4().hex + uuid.uuid4().hex)[:64]


def _shim(container_id: str) -> str:
    """One line of `pgrep -a`, as procps prints a rootless containerd shim."""
    return (
        f"4242 /home/sacirunner/bin/containerd-shim-runc-v2 -namespace moby -id {container_id} "
        "-address /run/user/1003/docker/containerd/containerd.sock"
    )


class Box:
    """The identity's cgroup tree and its containerd shims, and, for a poll,
    an empty daemon."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, empty_daemon: bool) -> None:
        self.root = tmp_path / "cgroup"
        self.slice = self.root / "user.slice" / f"user-{UID}.slice" / f"user@{UID}.service" / "user.slice"
        self._bin = tmp_path / "bin"
        self._bin.mkdir()
        self._shims = tmp_path / "shims"
        self._calls = tmp_path / "pgrep-calls"
        # `pgrep -a -u <uid> containerd-shim`, and nothing else: Linux procps
        # prints "<pid> <command line>" for every match and exits 1 when
        # there is none, and 2 for flags it does not take. `shims.<n>` answers
        # the n-th call, `shims` the rest.
        self._fake(
            "pgrep",
            f'[ "$*" = "-a -u {UID} containerd-shim" ] || exit 2\n'
            f'n=$(cat "{self._calls}" 2>/dev/null || echo 0); echo $((n + 1)) > "{self._calls}"\n'
            f'f="{self._shims}.$n"; [ -f "$f" ] || f="{self._shims}"\n'
            '[ -s "$f" ] || exit 1\ncat "$f"\n',
        )
        # A daemon with no containers, for the poll beside the probe: the
        # shims and cgroups are the facts under test, and whether Docker lists
        # a container is beside them. A launch talks to its own recorded
        # daemon instead.
        if empty_daemon:
            self._fake("docker", 'case "$1" in info) echo "2026-11-22T16:05:00.000000000Z" ;; esac\nexit 0\n')
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.setenv("PATH", f"{self._bin}:{os.environ['PATH']}")
        # The one change to the probe: its cgroup root, moved under tmp_path.
        # A probe that stopped naming it would read the real /sys/fs/cgroup,
        # which this Mac has none of, and say null: the null test below
        # proves the probe looks here.
        from cassini import runtime

        monkeypatch.setattr(
            runtime, "_HOST_PROBE", runtime._HOST_PROBE.replace("__CASSINI_CGROUP_ROOT__", str(self.root))
        )

    def _fake(self, name: str, body: str) -> None:
        path = self._bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)

    def container(
        self, container_id: str, *, processes: int, mem_bytes: int, nested: dict[str, int] | None = None
    ) -> None:
        """A container's scope: `processes` pids in its own cgroup, `nested`
        more in the child cgroups it names (a path under the scope, and its
        count), and its memory as the kernel counts it, for the whole
        subtree."""
        scope = self.slice / f"docker-{container_id}.scope"
        scope.mkdir(parents=True)
        (scope / "cgroup.procs").write_text("".join(f"{1000 + i}\n" for i in range(processes)))
        (scope / "memory.current").write_text(f"{mem_bytes}\n")
        for below, count in (nested or {}).items():
            (scope / below).mkdir(parents=True)
            (scope / below / "cgroup.procs").write_text("".join(f"{2000 + i}\n" for i in range(count)))

    def shims(self, *container_ids: str, call: int | None = None) -> None:
        """The shims `pgrep` lists, on every call or on the `call`-th only."""
        target = self._shims if call is None else Path(f"{self._shims}.{call}")
        target.write_text("".join(_shim(c) + "\n" for c in container_ids))

    def pgrep_fails(self, how: str) -> None:
        """A `pgrep` that cannot list the shims: one that is not installed
        (the shell's 127), one that refuses the probe's flags (procps' 2), or
        one that answers in a form with no `-id` in it."""
        bodies = {
            "missing": "exit 127\n",
            "refuses-its-flags": "echo \"pgrep: invalid option -- 'a'\" >&2; exit 2\n",
            "lists-no-ids": 'echo "4242 containerd-shim-runc-v2"; exit 0\n',
        }
        self._fake("pgrep", bodies[how])


@pytest.fixture
def box(tmp_path, monkeypatch) -> Box:
    return Box(tmp_path, monkeypatch, empty_daemon=True)


@pytest.fixture
def launch_box(tmp_path, monkeypatch) -> Box:
    return Box(tmp_path, monkeypatch, empty_daemon=False)


def _once(command: str) -> dict:
    result = CliRunner().invoke(main.app, [command, "--once"])
    assert result.exit_code == 0, result.output
    return json.loads(result.stdout)


GB = 2**30


def test_a_cgroup_with_processes_and_no_shim_is_named_by_its_unit(box):
    """The incident's own shape: a dead daemon's postgres, its scope still
    full, no shim. Its processes are counted in child cgroups too, and its
    memory is the kernel's figure for the whole scope."""
    dead = _container_id()
    box.container(dead, processes=2, nested={"init": 1}, mem_bytes=2 * GB)
    box.shims()

    payload = _once("top")

    assert payload["unmanaged_containers"] == [
        {"id": dead[:12], "scope": f"docker-{dead}.scope", "processes": 3, "mem_gb": 2.0}
    ]


def test_processes_levels_down_in_the_scope_are_counted(box):
    """A container that runs its own init or dockerd keeps its processes in
    cgroups of its own under the scope, and none in the scope's own: dead,
    it still holds them, at whatever depth."""
    dead = _container_id()
    box.container(
        dead, processes=0, nested={"init.scope": 1, "system.slice/docker.service": 4, "a/b/c/d": 2}, mem_bytes=GB
    )
    box.shims()

    assert [(c["id"], c["processes"]) for c in _once("top")["unmanaged_containers"]] == [(dead[:12], 7)]


def test_a_container_whose_shim_runs_is_never_named(box):
    """Every running container has a shim. One whose daemon is alive is
    managed, however much it holds."""
    live, dead = _container_id(), _container_id()
    box.container(live, processes=40, mem_bytes=30 * GB)
    box.container(dead, processes=5, mem_bytes=GB)
    box.shims(live)

    named = [c["id"] for c in _once("top")["unmanaged_containers"]]

    assert named == [dead[:12]]


@pytest.mark.parametrize("seen_by", [0, 1], ids=["exits-during-the-probe", "starts-during-the-probe"])
def test_a_shim_seen_on_either_side_of_the_cgroup_read_is_never_named(box, seen_by):
    """The shims are listed before the cgroups and again after them. A
    container that stops while the probe runs had its shim at the first
    listing; one that starts had it by the second, since a shim exists
    before runc makes the scope. Either listing is enough."""
    churn = _container_id()
    box.container(churn, processes=1, mem_bytes=GB)
    box.shims()
    box.shims(churn, call=seen_by)

    assert _once("top")["unmanaged_containers"] == []


def test_a_scope_with_no_process_left_in_it_is_not_named(box):
    """An emptied scope holds nothing, and systemd removes it."""
    box.container(_container_id(), processes=0, mem_bytes=0)
    box.shims()

    assert _once("top")["unmanaged_containers"] == []


def test_a_box_whose_cgroup_tree_cannot_be_read_says_null_never_none_found(box):
    """No user manager tree for this identity (no cgroup v2, another layout,
    a Mac): the probe could not look, which is not the same as finding
    nothing."""
    box.shims()

    assert _once("top")["unmanaged_containers"] is None
    box.slice.mkdir(parents=True)
    assert _once("top")["unmanaged_containers"] == [], "the probe never looked where the tree is"


@pytest.mark.parametrize("how", ["missing", "refuses-its-flags", "lists-no-ids"])
def test_a_shim_listing_that_could_not_be_read_says_null_never_every_container(box, how):
    """Read as an empty listing, a pgrep that failed would name every live
    container on a healthy box, and every launch there would warn. The probe
    could not tell which containers have shims, so it says nothing about
    any of them."""
    live = _container_id()
    box.container(live, processes=40, mem_bytes=30 * GB)
    box.shims(live)
    box.pgrep_fails(how)

    assert _once("top")["unmanaged_containers"] is None


def test_stats_once_names_the_same_containers(box):
    """`cassini stats` is the command that answers "is the box itself okay",
    and its --once payload lifts box-level verdicts from top's, so the two
    cannot disagree."""
    dead = _container_id()
    box.container(dead, processes=6, mem_bytes=GB // 2)
    box.shims()

    assert _once("stats")["unmanaged_containers"] == _once("top")["unmanaged_containers"]
    assert [c["scope"] for c in _once("stats")["unmanaged_containers"]] == [f"docker-{dead}.scope"]


class TestAFullRunLaunchWarns:
    """A launch is when memory is about to be spent, and the moment the
    owner of a box out of room needs to know where it went. The warning
    comes before admission decides, so a refusal for memory follows it."""

    def test_the_launch_names_every_unmanaged_container_and_what_it_holds(self, launch_box, launched, capsys):  # noqa: F811 -- the admission tests' fixture
        box = launch_box
        first, second = _container_id(), _container_id()
        box.container(first, processes=3, mem_bytes=2 * GB)
        box.container(second, processes=2, mem_bytes=GB)
        box.shims()

        with launched("run"):
            _start()

        err = capsys.readouterr().err
        assert first[:12] in err and second[:12] in err, err
        assert "5 processes" in err and "3.0 GB" in err, err

    def test_a_box_where_every_container_has_its_shim_launches_without_a_word(self, launch_box, launched, capsys):  # noqa: F811 -- the admission tests' fixture
        box = launch_box
        live = _container_id()
        box.container(live, processes=3, mem_bytes=GB)
        box.shims(live)

        with launched("run"):
            _start()

        assert live[:12] not in capsys.readouterr().err

    def test_a_refusal_for_memory_names_them_first(self, launched, monkeypatch, capsys):  # noqa: F811 -- the admission tests' fixture
        """The incident's box: out of memory because a dead daemon's
        containers hold it. The refusal says to free memory, and the warning
        before it says where the memory is."""
        dead = top.UnmanagedContainer(id=_container_id(), processes=117, mem_bytes=int(42.6 * GB))
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: dataclasses.replace(STARVED, unmanaged=(dead,)))

        with launched(refused=True), pytest.raises(lifecycle.InsufficientBoxMemory):
            _start()

        err = capsys.readouterr().err
        assert dead.id[:12] in err and "42.6 GB" in err and "117 processes" in err, err

    def test_a_shim_listing_that_could_not_be_read_warns_no_launch(self, launch_box, launched, capsys):  # noqa: F811 -- the admission tests' fixture
        """The harm the null above prevents: a healthy box warning at every
        launch because its pgrep does not take the probe's flags."""
        box = launch_box
        live = _container_id()
        box.container(live, processes=3, mem_bytes=GB)
        box.shims(live)
        box.pgrep_fails("refuses-its-flags")

        with launched("run"):
            _start()

        assert live[:12] not in capsys.readouterr().err
