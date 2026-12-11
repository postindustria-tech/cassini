"""The recorded scenarios: a world built in a fresh dind daemon, and the real
cassini code that ran against it, one case at a time.

cassini-5zqh. Each scenario owns one file under tests/data/engine/ and one
recorder here. `python tests/capture.py --scenario <name>` rebuilds the
scenario's whole world in a new isolated daemon and rewrites its file, so the
ids inside one recording come from one daemon. `--check` records into a
temporary directory instead and prints the normalised difference from the
committed file: no difference means the recording is still what the daemon
says.

A case drives one production call through `engine_replay.Recorder` and keeps
every exchange it caused. The test that replays it makes the same call with
the same arguments, which is why each case's arguments live here, in one
place, and the tests import them.

What a recorder may stand in for is the same short list tests/capture.py's
write-side recorder already stands in for, and for the same reason: it is not
the daemon. `verified_daemon()` answers with the isolated daemon's own name
(its ssh half would reach the real box); `ensure_image()` answers with the
image the world pre-tagged (its build is a shell string over ssh). The same
reason covers the few others a scenario names in its own stand-ins: a kill's
`state.is_live()` asks the poll over `run_remote`, and a launch's image check,
box copy, preflight and box-side lock each reach the box over ssh or rsync.
A value that lands in a request body and would differ between the machine
that recorded and the one replaying (the launching user, the verified
daemon's name, the socket path) is pinned in both. Every Docker reply is the
daemon's.
"""

from __future__ import annotations

import contextlib
import difflib
import os
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cassini import launch as launch_mod
from tests import capabilities, capture
from tests import engine_replay as er


@contextlib.contextmanager
def _patched(obj: object, attr: str, value: object) -> Iterator[None]:
    """setattr for the duration of a block, restored on every path."""
    was = getattr(obj, attr)
    setattr(obj, attr, value)
    try:
        yield
    finally:
        setattr(obj, attr, was)


@contextlib.contextmanager
def _env(**values: str | None) -> Iterator[None]:
    before = {k: os.environ.get(k) for k in values}
    for k, v in values.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    try:
        yield
    finally:
        for k, was in before.items():
            if was is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = was


# ------------------------------------------------------------- slice-exits


@dataclass(frozen=True)
class SliceCall:
    """The arguments one recorded `run_slice_supervised()` call was made with.

    `workdir` is relative to the run's tmp directory, which the recording and
    every replay substitute as `<tmp>`.
    """

    command: tuple[str, ...]
    suite: str = "unit"
    needs_db: bool = False
    memory: str | None = None  # a lowered --memory ceiling, as policy
    env: dict[str, str] = field(default_factory=dict)
    # What ANOTHER process tells the daemon to do to the slice while it runs,
    # straight to the daemon: its traffic is not the slice's, so it is not
    # recorded. `kill` is the host's own OOM-killer or an operator; `rm -f` is
    # the reaper at a slice's TTL.
    interrupt: tuple[str, ...] = ()


SLICE_WID = "sa-oom"
SLICE_WORKTREE = "salesagent-oom"
SLICE_BRANCH = "main"
SLICE_RUN_ID = "deadbeefcafe1234"
SLICE_CONTAINER = f"{SLICE_WID}-slice-{SLICE_RUN_ID[:8]}"
SLICE_IMAGE = f"{SLICE_WID}-tests"
SLICE_NETWORK = f"{SLICE_WID}-net"
# The ceiling the oom case lowers --memory to. Policy, the way the TTL tests
# move labels.TTL_BY_ROLE: no dind daemon on a laptop can fill lifecycle's real
# 32g, and a cgroup kill is the only thing that makes docker say OOMKilled=true.
SLICE_OOM_MEMORY = "16m"

SLICE_CASES: dict[str, SliceCall] = {
    # `true` ignores the --junitxml word run_slice_supervised() appends.
    "exit-0": SliceCall(command=("true",)),
    "exit-1": SliceCall(command=("sh", "-c", "exit 1")),
    # A SIGKILL from outside that leaves the container in place: docker can
    # still describe it, and says its memory ceiling did not do it. (Not
    # `kill -9 $$` from inside: the shell is PID 1 there, and the kernel
    # ignores the signal -- recorded once by mistake as exit 0.)
    "killed": SliceCall(command=("sh", "-c", "sleep 60"), interrupt=("kill",)),
    # A SIGKILL from the container's own cgroup: tail buffers /dev/zero, which
    # has no newline, until the ceiling stops it.
    "oom": SliceCall(command=("sh", "-c", "tail /dev/zero"), memory=SLICE_OOM_MEMORY),
    # A slice another process removes while it runs -- what the reaper's
    # `rm -f` at a slice's TTL does (cassini-fcfa). The container is gone
    # before anything can inspect it.
    "reaped": SliceCall(command=("sh", "-c", "sleep 60"), interrupt=("rm", "-f")),
    # A slice with a database: it joins the worktree's network.
    "networked": SliceCall(command=("true",), suite="integration", needs_db=True),
}

SLICE_DB_FACTS = dict(image="postgres:17-alpine", user="u", password="p", db="d", tmpfs_size="1g")


def slice_kwargs(case: str, tmp: str) -> dict[str, object]:
    """`run_slice_supervised()`'s keyword arguments for `case`, under `tmp`."""
    from cassini import lifecycle

    call = SLICE_CASES[case]
    return dict(
        wid=SLICE_WID,
        worktree=SLICE_WORKTREE,
        branch=SLICE_BRANCH,
        run_id=SLICE_RUN_ID,
        suite=call.suite,
        workdir=f"{tmp}/{SLICE_WID}",
        command=list(call.command),
        needs_db=call.needs_db,
        db=lifecycle.DbFacts(**SLICE_DB_FACTS) if call.needs_db else None,
        env=dict(call.env) or None,
    )


@contextlib.contextmanager
def slice_stand_ins(case: str) -> Iterator[None]:
    """What a slice case replaces that is not the daemon, in record and replay alike.

    `ensure_image()` answers with the `<wid>-tests` image the world pre-tagged,
    and `ensure_sidecar()` with the `<wid>-net` network the world pre-created:
    both are other scenarios' subjects, and the image build is a shell string
    over ssh that this channel cannot see.
    """
    from cassini import images, lifecycle, sidecar

    call = SLICE_CASES[case]
    with contextlib.ExitStack() as stack:
        stack.enter_context(_patched(images, "ensure_image", lambda observer, mutator, wid, dest, **kw: f"{wid}-tests"))
        stack.enter_context(_patched(sidecar, "ensure_sidecar", lambda observer, mutator, wid, **kw: f"{wid}-net"))
        if call.memory is not None:
            stack.enter_context(_patched(lifecycle, "TEST_MEMORY", call.memory))
        yield


def _verified(host: str):
    from cassini import runtime

    name = capture.daemon_name(host=host)
    return lambda: runtime.VerifiedDaemon(name=name, rootless=True, endpoint=host)


def _wait_running(host: str, container: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        out = capture._docker("inspect", "--format", "{{.State.Running}}", container, host=host, check=False)
        if out.strip() == "true":
            return
        time.sleep(0.2)
    raise RuntimeError(f"{container} never started running on {host}")


def _start_read(rec: er.Recorder, container: str) -> Callable[[], bool]:
    """Whether the slice's own read of its State.StartedAt has been answered.

    cassini-rmo4.2: `slices.run_slice_supervised()` reads the slice's start
    from Docker while it runs, so its supervisor can tell a reap at the TTL
    after the container is gone. An interrupt sent before that read was
    answered would record a death nobody could time, which is not the case
    the recording is named for.
    """
    return lambda: inspected_start(rec.so_far(), container) is not None


def inspected_start(exchanges: list[er.Exchange], container: str) -> datetime | None:
    """The first real State.StartedAt the daemon answered for `container`, in
    request order: the start the slice's own read saw (cassini-rmo4.2)."""
    from cassini import state

    path = f"/containers/{container}/json"
    for x in exchanges:
        if x.method != "GET" or not x.path.endswith(path) or x.status != 200:
            continue
        reply = x.json_reply()
        raw = reply.get("State", {}).get("StartedAt", "") if isinstance(reply, dict) else ""
        when = state.parse_state_time(raw)
        if when is not None:
            return when
    return None


def supervised_start(case: str) -> datetime:
    """The slice's real start in recorded case `case` of slice-supervised."""
    found = inspected_start(er.Scenario.load("slice-supervised").cases[case].exchanges, SUPERVISED_CONTAINER)
    assert found is not None, (
        f"slice-supervised/{case} holds no answered start; {er.RERECORD.format(name='slice-supervised')}"
    )
    return found


def _interrupted(
    drive: Callable[[], object],
    host: str,
    interrupt: tuple[str, ...],
    container: str,
    ready: Callable[[], bool] | None = None,
    timeout: float = 30.0,
) -> object:
    """`drive()`, with `docker <interrupt> <container>` sent once it runs
    and, when `ready` is given, once `ready()` says so."""
    if not interrupt:
        return drive()
    done: list[object] = []
    worker = threading.Thread(target=lambda: done.append(drive()), daemon=True)
    worker.start()
    _wait_running(host, container)
    deadline = time.monotonic() + timeout
    while ready is not None and not ready():
        if time.monotonic() > deadline:
            raise RuntimeError(f"the slice's own read of {container}'s start never came back within {timeout:.0f}s")
        time.sleep(0.1)
    capture._docker(*interrupt, container, host=host, check=False)
    worker.join(timeout=60)
    assert done, f"the slice never returned after `docker {' '.join(interrupt)}`"
    return done[0]


def _record_slice_exits(host: str) -> er.Scenario:
    from cassini import lifecycle, runtime, slices, supervisor

    capture._ensure_alpine(host)
    capture._docker("tag", "alpine", SLICE_IMAGE, host=host)
    capture._docker("network", "create", SLICE_NETWORK, host=host)
    verified = _verified(host)
    cases: dict[str, er.Case] = {}
    with contextlib.ExitStack() as stack:
        for mod in (runtime, lifecycle, supervisor):
            stack.enter_context(_patched(mod, "verified_daemon", verified))
        for name in SLICE_CASES:
            tmp = tempfile.mkdtemp(prefix="cassini-scenario-")
            config = tempfile.mkdtemp(prefix="cassini-docker-config-")
            with (
                er.recording(host) as rec,
                _env(DOCKER_HOST=rec.host, DOCKER_CONFIG=config, DOCKER_CONTEXT=None),
                slice_stand_ins(name),
            ):
                kwargs = slice_kwargs(name, tmp)
                exit_ = _interrupted(
                    lambda kw=kwargs: slices.run_slice_supervised(
                        capabilities.observer(), capabilities.mutator(), **kw
                    ),
                    host,
                    SLICE_CASES[name].interrupt,
                    SLICE_CONTAINER,
                    ready=_start_read(rec, SLICE_CONTAINER),
                )
                cases[name] = er.Case(
                    scenario="slice-exits",
                    name=name,
                    exchanges=rec.take(),
                    subst={"<tmp>": tmp},
                    facts={"slice_exit": repr(exit_)},
                )
            # Leave the next case a daemon without this one's container.
            capture._docker("rm", "-f", "-v", SLICE_CONTAINER, host=host, check=False)
    return er.Scenario(name="slice-exits", cases=cases)


# -------------------------------------------------------- slice-supervised
#
# The same slice deaths, driven one level up: through `supervisor.run()`,
# which holds the slot, runs the slice, and writes the manifest that
# `cassini status` reads (cassini-fcfa). Its own arguments put different
# labels on the slice (no worktree but the wid, no branch), so its creates are
# different questions and it is a scenario of its own.

SUPERVISED_WID = "sa-fcfa"
SUPERVISED_RUN_ID = "fcfa0000deadbeef"
SUPERVISED_CONTAINER = f"{SUPERVISED_WID}-slice-{SUPERVISED_RUN_ID[:8]}"
SUPERVISED_CASES = ("reaped", "oom", "killed", "exit-1")


def supervised_kwargs(case: str, tmp: str) -> dict[str, object]:
    """`supervisor.run()`'s keyword arguments for `case`, with `tmp` as the
    run's base and workdir (its parent becomes the slice's mount root, so
    replays substitute both `<tmp>` and `<tmp-parent>`)."""
    return dict(
        run_id=SUPERVISED_RUN_ID,
        wid=SUPERVISED_WID,
        base=tmp,
        workdir=tmp,
        suites=("bdd",),
        command=list(SLICE_CASES[case].command),
        slice_suite="bdd",
        needs_db=False,
    )


def tmp_subst(tmp: str) -> dict[str, str]:
    """The placeholders for a run under `tmp`: the directory and its parent."""
    return {"<tmp>": tmp, "<tmp-parent>": str(Path(tmp).parent)}


def _record_slice_supervised(host: str) -> er.Scenario:
    from cassini import lifecycle, runtime, supervisor

    capture._ensure_alpine(host)
    capture._docker("tag", "alpine", f"{SUPERVISED_WID}-tests", host=host)
    verified = _verified(host)
    cases: dict[str, er.Case] = {}
    with contextlib.ExitStack() as stack:
        for mod in (runtime, lifecycle, supervisor):
            stack.enter_context(_patched(mod, "verified_daemon", verified))
        for name in SUPERVISED_CASES:
            tmp = tempfile.mkdtemp(prefix="cassini-scenario-")
            config = tempfile.mkdtemp(prefix="cassini-docker-config-")
            with (
                er.recording(host) as rec,
                _env(DOCKER_HOST=rec.host, DOCKER_CONFIG=config, DOCKER_CONTEXT=None),
                slice_stand_ins(name),
            ):
                kwargs = supervised_kwargs(name, tmp)
                code = _interrupted(
                    lambda kw=kwargs: supervisor.run(
                        observer=capabilities.observer(), mutator=capabilities.mutator(), **kw
                    ),
                    host,
                    SLICE_CASES[name].interrupt,
                    SUPERVISED_CONTAINER,
                    ready=_start_read(rec, SUPERVISED_CONTAINER),
                )
                cases[name] = er.Case(
                    scenario="slice-supervised",
                    name=name,
                    exchanges=rec.take(),
                    subst=tmp_subst(tmp),
                    facts={"exit_code": code},
                )
            capture._docker("rm", "-f", "-v", SUPERVISED_CONTAINER, host=host, check=False)
    return er.Scenario(name="slice-supervised", cases=cases)


# ------------------------------------------------------------------- kill
#
# `kill.kill_supervisor()` against one worktree's supervisors and the
# compose stack its run made (cassini-2g5, cassini-fudf, cassini-fmm,
# cassini-8uii, cassini-21hq). Each case is its own world, because the kill
# removes it. The supervisors carry the labels `labels.build()` gives them;
# the stack containers carry only compose's two labels, the way `docker
# compose` inside a run makes them.

KILL_WID = "sa-abc"
KILL_RUNS_DIR = f"/srv/sa-runs/{KILL_WID}"
KILL_TESTS_DIR = f"/srv/sa-tests/{KILL_WID}"


@dataclass(frozen=True)
class KillWorld:
    """One kill case's world, and the call made against it.

    `supervisors` maps a logical key to (run id, workdir label or "" for none,
    running). `stack` maps a key to (compose project, compose working_dir).
    The recording's facts map every key to the container's 12-character id,
    so a test names what it built without guessing.
    """

    supervisors: dict[str, tuple[str, str, bool]] = field(default_factory=dict)
    stack: dict[str, tuple[str, str]] = field(default_factory=dict)
    run_id: str | None = None


KILL_CASES: dict[str, KillWorld] = {
    "sole": KillWorld(
        supervisors={"sup1": ("r1", KILL_RUNS_DIR, True)},
        stack={"web": ("proj1", KILL_RUNS_DIR), "db": ("proj1", KILL_RUNS_DIR)},
    ),
    "sibling": KillWorld(
        supervisors={"sup1": ("r1", KILL_RUNS_DIR, True), "sup2": ("r2", KILL_RUNS_DIR, True)},
        stack={"db": ("proj1", KILL_RUNS_DIR)},
        run_id="r1",
    ),
    "exited": KillWorld(
        supervisors={"sup1": ("r1", KILL_RUNS_DIR, False)},
        stack={"tls-gw3": ("proj1", KILL_RUNS_DIR)},
    ),
    "no-workdir-label": KillWorld(
        supervisors={"sup1": ("r1", "", True)},
        stack={"db": ("proj1", KILL_RUNS_DIR)},
    ),
    "slice-root": KillWorld(
        supervisors={"sup1": ("r1", KILL_TESTS_DIR, True)},
        stack={"db": ("projslice", KILL_TESTS_DIR)},
    ),
    "stale-scope": KillWorld(supervisors={"sup-live": ("r-live", KILL_RUNS_DIR, True)}, run_id="r-stale"),
    "supervisor-only": KillWorld(supervisors={"sup1": ("r1", KILL_RUNS_DIR, True)}),
    "empty": KillWorld(),
}


def kill_kwargs(case: str) -> dict[str, object]:
    """`kill_supervisor()`'s arguments for `case`."""
    world = KILL_CASES[case]
    return {"wid": KILL_WID, **({"run_id": world.run_id} if world.run_id is not None else {})}


@contextlib.contextmanager
def kill_stand_ins(*, still_live: bool = False) -> Iterator[None]:
    """What a kill case replaces that is not the daemon.

    `state.is_live()` is the poll's question, asked over its own channel (the
    POLL_CMD script through `run_remote`), which this one does not carry. A
    kill asks it only when it found no supervisor of its own scope.
    """
    from cassini import state

    with _patched(state, "is_live", lambda *a, **k: still_live):
        yield


def _build_kill_world(host: str, world: KillWorld) -> dict[str, str]:
    from cassini import labels as lbl
    from cassini import lifecycle

    ids: dict[str, str] = {}
    for key, (run_id, workdir, running) in world.supervisors.items():
        made = lbl.build(
            role=lbl.Role.SUPERVISOR,
            wid=KILL_WID,
            worktree=KILL_WID,
            run_id=run_id,
            kind=lbl.Kind.RUN,
            workdir=workdir or None,
        )
        args = [a for k, v in made.items() for a in ("--label", f"{k}={v}")]
        ids[key] = capture._docker(
            "run",
            "-d",
            "--name",
            f"{KILL_WID}-supervisor-{key}",
            *args,
            "alpine",
            "sh",
            "-c",
            "sleep 600" if running else "exit 1",
            host=host,
        ).strip()[:12]
        if not running:
            capture._docker("wait", ids[key], host=host, check=False)
    for key, (project, workdir) in world.stack.items():
        ids[key] = capture._docker(
            "run",
            "-d",
            "--name",
            f"{project}-{key}",
            "--label",
            f"{lifecycle.COMPOSE_PROJECT}={project}",
            "--label",
            f"{lifecycle.COMPOSE_WORKDIR}={workdir}",
            "alpine",
            "sleep",
            "600",
            host=host,
        ).strip()[:12]
    return ids


def _record_kill(host: str) -> er.Scenario:
    from cassini import kill, lifecycle, runtime, supervisor

    capture._ensure_alpine(host)
    verified = _verified(host)
    cases: dict[str, er.Case] = {}
    with contextlib.ExitStack() as stack:
        for mod in (runtime, lifecycle, supervisor):
            stack.enter_context(_patched(mod, "verified_daemon", verified))
        for name, world in KILL_CASES.items():
            ids = _build_kill_world(host, world)
            config = tempfile.mkdtemp(prefix="cassini-docker-config-")
            with (
                er.recording(host) as rec,
                _env(DOCKER_HOST=rec.host, DOCKER_CONFIG=config, DOCKER_CONTEXT=None),
                kill_stand_ins(),
            ):
                kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), **kill_kwargs(name))
                cases[name] = er.Case(scenario="kill", name=name, exchanges=rec.take(), facts={"ids": ids})
            _clear(host)
    return er.Scenario(name="kill", cases=cases)


def _clear(host: str) -> None:
    """Leave the next case an empty daemon: no container, no network, no volume of this one's."""
    left = capture._docker("ps", "-aq", host=host, check=False).split()
    if left:
        capture._docker("rm", "-f", "-v", *left, host=host, check=False)
    capture._docker("network", "prune", "-f", host=host, check=False)
    capture._docker("volume", "prune", "-af", host=host, check=False)


# ---------------------------------------------------------- compose-stack
#
# `lifecycle.remove_compose_stack()` against a run directory's compose stack:
# its containers, the network they are attached to, and its volumes. The
# stack carries compose's labels and none of ours, as `docker compose` inside
# a run makes it.

STACK_WORKDIR = "/srv/sa-runs/sa-ccd9dee7"
STACK_PROJECT = "p"


@dataclass(frozen=True)
class StackWorld:
    containers: tuple[str, ...]
    networks: tuple[str, ...] = ()
    volumes: tuple[str, ...] = ()


STACK_CASES: dict[str, StackWorld] = {
    "with-network": StackWorld(containers=("c1", "c2"), networks=(f"{STACK_PROJECT}_default",)),
    "with-volume": StackWorld(containers=("c1",), volumes=(f"{STACK_PROJECT}_creative_pg_data",)),
}


def _build_stack_world(host: str, world: StackWorld) -> dict[str, str]:
    from cassini import lifecycle

    project = f"{lifecycle.COMPOSE_PROJECT}={STACK_PROJECT}"
    for net in world.networks:
        capture._docker("network", "create", "--label", project, net, host=host)
    for vol in world.volumes:
        capture._docker("volume", "create", "--label", project, vol, host=host)
    ids: dict[str, str] = {}
    for key in world.containers:
        joined = ["--network", world.networks[0]] if world.networks else []
        mounted = ["-v", f"{world.volumes[0]}:/data"] if world.volumes else []
        ids[key] = capture._docker(
            "run",
            "-d",
            "--name",
            f"{STACK_PROJECT}-{key}",
            *joined,
            *mounted,
            "--label",
            project,
            "--label",
            f"{lifecycle.COMPOSE_WORKDIR}={STACK_WORKDIR}",
            "alpine",
            "sleep",
            "600",
            host=host,
        ).strip()[:12]
    return ids


def _record_compose_stack(host: str) -> er.Scenario:
    from cassini import lifecycle, runtime, supervisor

    capture._ensure_alpine(host)
    verified = _verified(host)
    cases: dict[str, er.Case] = {}
    with contextlib.ExitStack() as stack:
        for mod in (runtime, lifecycle, supervisor):
            stack.enter_context(_patched(mod, "verified_daemon", verified))
        for name, world in STACK_CASES.items():
            ids = _build_stack_world(host, world)
            config = tempfile.mkdtemp(prefix="cassini-docker-config-")
            with er.recording(host) as rec, _env(DOCKER_HOST=rec.host, DOCKER_CONFIG=config, DOCKER_CONTEXT=None):
                gone = launch_mod.remove_compose_stack(capabilities.observer(), capabilities.mutator(), STACK_WORKDIR)
                cases[name] = er.Case(
                    scenario="compose-stack", name=name, exchanges=rec.take(), facts={"ids": ids, "removed": gone}
                )
            _clear(host)
    return er.Scenario(name="compose-stack", cases=cases)


# ------------------------------------------------------------------ reap
#
# `reap.reap_expired()` over what cassini made and the reaper condemns
# by the resource's own expiry (cassini-03k.4.3, cassini-hi9b): the whole
# listing, the plan and the removal, with no candidate built by hand.
#
# cassini-rmo4.2: the expiry is Docker's own clock (StartedAt for a living
# container, FinishedAt for a stopped one, .Created for a network) plus a
# policy TTL, so a world built seconds ago is not expired by any label it
# carries. Each case is reaped at an instant after its world was built
# (`ReapWorld.reap_after`, two hours unless it says otherwise), and that
# instant is saved with the case (`facts["now"]`) for the replay to reap at
# too. Two cases carry labels that disagree with Docker's clock, so a reap
# that read the label would answer them the other way round: the expired
# slice's promises days more, and the fresh slice's expired days ago.

REAP_WID = "sa-aaa"
REAP_NETWORK = f"{REAP_WID}-net"
# How long after its world was built each case is reaped, unless it says
# otherwise: past the hour a slice, a corpse and a network each get, and
# inside a supervisor's six.
REAP_AFTER = timedelta(hours=2)


@dataclass(frozen=True)
class ReapWorld:
    """One resource cassini made, reaped at an instant after it was built.

    `role` and `running` say what it is; the name is the one cassini gives
    a resource of that role. Its labels are `labels.build()`'s, stamped when
    the world is built with `label_ttl` from `label_stamped_ago` before then:
    they decide nothing (cassini-rmo4.2), which is what the two cases that
    move them prove.
    """

    name: str
    role: str
    running: bool
    run_id: str | None
    reap_after: timedelta = REAP_AFTER
    label_ttl: timedelta = timedelta(hours=1)
    label_stamped_ago: timedelta = timedelta(0)


REAP_CASES: dict[str, ReapWorld] = {
    # Started two hours before the reap, so past its hour by Docker's clock,
    # while its label promises three days: removed on the derived expiry.
    "expired-slice": ReapWorld(
        name="sa-old-slice", role="slice", running=True, run_id="oldslice1", label_ttl=timedelta(days=3)
    ),
    "expired-corpse": ReapWorld(
        name=f"{REAP_WID}-supervisor-oldrun1", role="supervisor", running=False, run_id="oldrun1"
    ),
    # A worktree's network with nothing joined to it (cassini-rmo4.2): judged
    # on its own .Created, the one clock a network has.
    "idle-network": ReapWorld(name=REAP_NETWORK, role="net", running=False, run_id=None),
    # Started seconds before the reap, while its label says it expired two
    # days ago: a reap that read the label would remove it, and the derived
    # expiry keeps it. Reaped at the moment the world was built.
    "fresh-slice-stale-label": ReapWorld(
        name="sa-new-slice",
        role="slice",
        running=True,
        run_id="newslice1",
        reap_after=timedelta(0),
        label_stamped_ago=timedelta(days=2),
    ),
}


def reap_now(case: str) -> datetime:
    """The instant recorded case `case` of scenario reap was reaped at."""
    facts = er.Scenario.load("reap").cases[case].facts
    assert "now" in facts, f"reap/{case} saved no instant; {er.RERECORD.format(name='reap')}"
    return datetime.fromisoformat(str(facts["now"]))


def _build_reap_world(host: str, world: ReapWorld) -> None:
    from cassini import labels as lbl

    role = lbl.Role(world.role)
    stamped = {"ttl": world.label_ttl, "now": datetime.now(timezone.utc) - world.label_stamped_ago}
    if role is lbl.Role.NET:
        made = lbl.build(role=role, wid=REAP_WID, worktree="salesagent-1210", **stamped)
        args = [a for k, v in made.items() for a in ("--label", f"{k}={v}")]
        capture._docker("network", "create", *args, world.name, host=host)
        return
    made = lbl.build(
        role=role,
        wid=REAP_WID,
        worktree="salesagent-1210",
        branch="main",
        run_id=world.run_id,
        kind=lbl.Kind.TEST if world.role == "slice" else lbl.Kind.RUN,
        **stamped,
    )
    args = [a for k, v in made.items() for a in ("--label", f"{k}={v}")]
    script = "sleep 600" if world.running else "exit 0"
    capture._docker("run", "-d", "--name", world.name, *args, "alpine", "sh", "-c", script, host=host)
    if not world.running:
        capture._docker("wait", world.name, host=host, check=False)


def _record_reap(host: str) -> er.Scenario:
    from cassini import lifecycle, reap, runtime, supervisor

    capture._ensure_alpine(host)
    verified = _verified(host)
    cases: dict[str, er.Case] = {}
    with contextlib.ExitStack() as stack:
        for mod in (runtime, lifecycle, supervisor):
            stack.enter_context(_patched(mod, "verified_daemon", verified))
        for name, world in REAP_CASES.items():
            _build_reap_world(host, world)
            now = datetime.now(timezone.utc) + world.reap_after
            config = tempfile.mkdtemp(prefix="cassini-docker-config-")
            with er.recording(host) as rec, _env(DOCKER_HOST=rec.host, DOCKER_CONFIG=config, DOCKER_CONTEXT=None):
                gone = reap.reap_expired(capabilities.observer(), capabilities.mutator(), now=now)
                cases[name] = er.Case(
                    scenario="reap",
                    name=name,
                    exchanges=rec.take(),
                    facts={"gone": gone, "now": now.isoformat()},
                )
            _clear(host)
    return er.Scenario(name="reap", cases=cases)


# -------------------------------------------------------------- start-run
#
# `lifecycle.start_run()` admitting a launch onto a box with no run of its
# worktree: the ownership lookup, the clean-at-start reap, and the
# supervisor's own `docker run -d` (cassini-78ep). The world is empty but
# for the supervisor image; what is recorded is every question the launch
# asks and the create it sends.

START_WID = "sa-aaa"
START_RUN_ID = "r" * 32
START_BASE = "/srv/sa-runs"
# The image the supervisor runs. A tag committed inside the world, whose
# entrypoint takes any arguments and exits: the launch is the subject, not
# what the supervisor then does.
START_IMAGE = "cassini-scenario-supervisor"
# Names that would otherwise differ between the machine that recorded and the
# one replaying: who launched, which daemon the client verified, and where
# its socket is. Each reaches the create's body.
START_USER = "scenario"
START_DAEMON = "sa-scenario-daemon"
START_SOCKET = "/run/user/1000/docker.sock"


def start_run_kwargs(case: str) -> dict[str, object]:
    """`start_run()`'s keyword arguments for `case`."""
    from cassini import labels as lbl
    from cassini import lifecycle

    kwargs: dict[str, object] = dict(
        wid=START_WID,
        worktree="w",
        branch=None,
        run_id=START_RUN_ID,
        base=START_BASE,
        workdir=f"{START_BASE}/{START_WID}",
        suites=(),
        command=["true"],
    )
    if case == "slice":
        kwargs["kind"] = lbl.Kind.TEST
    if case == "declared":
        kwargs["box"] = lifecycle.BoxFacts(
            compose_file="docker-compose.yml", service="tests", db=None, needs_db=False, env={}, mem_gb=4.0
        )
    return kwargs


START_CASES = ("run", "slice", "declared")


@contextlib.contextmanager
def start_run_stand_ins() -> Iterator[None]:
    """What a launch replaces that is not the daemon, in record and replay alike.

    The image check, the box copy and its preflight, the compose-stack sweep
    and the box-side launch lock each reach the box over `run_remote` or
    rsync, a channel this one does not carry. The verified daemon's name, the
    launching user and the socket path are pinned because each lands in the
    supervisor's create.
    """
    from cassini import images, lifecycle, runtime

    class _Done:
        returncode = 0
        stdout = "0\n"
        stderr = ""

    verified = runtime.VerifiedDaemon(name=START_DAEMON, rootless=True, endpoint="scenario")
    with contextlib.ExitStack() as stack:
        stack.enter_context(_patched(lifecycle, "verified_daemon", lambda: verified))
        stack.enter_context(_patched(images, "assert_image_matches_source", lambda observer, mutator: START_IMAGE))
        stack.enter_context(_patched(launch_mod, "remove_compose_stack", lambda observer, mutator, workdir: []))
        stack.enter_context(_patched(lifecycle.sync_mod, "push_box_copy", lambda: None))
        stack.enter_context(_patched(lifecycle.sync_mod, "remote_preflight", lambda base: None))
        # These are the filesystem operations formerly covered by the
        # lifecycle-only raw transport alias. Leave host measurement real.
        for operation in ("try_make_launch_lock", "remove_box_tree", "source_hashes", "recent_worktrees"):
            stack.enter_context(_patched(lifecycle, operation, lambda *args, **kw: _Done()))
        stack.enter_context(_patched(lifecycle.getpass, "getuser", lambda: START_USER))
        stack.enter_context(_patched(lifecycle, "runtime_docker_socket", lambda: START_SOCKET))
        yield


def _record_start_run(host: str) -> er.Scenario:
    from cassini import lifecycle, runtime, supervisor, top

    capture._ensure_alpine(host)
    made = capture._docker("create", "alpine", host=host).strip()
    capture._docker("commit", "--change", 'ENTRYPOINT ["true"]', made, START_IMAGE, host=host)
    capture._docker("rm", "-f", "-v", made, host=host)
    roomy = top.HostStats(cores=16, load1=1.2, load5=1.0, mem_total_gb=86.0, mem_used_gb=6.0, psi_cpu=None)
    verified = _verified(host)
    cases: dict[str, er.Case] = {}
    with contextlib.ExitStack() as stack:
        for mod in (runtime, supervisor):
            stack.enter_context(_patched(mod, "verified_daemon", verified))
        stack.enter_context(_patched(lifecycle.top, "host_stats", lambda: roomy))
        for name in START_CASES:
            config = tempfile.mkdtemp(prefix="cassini-docker-config-")
            with (
                er.recording(host) as rec,
                _env(DOCKER_HOST=rec.host, DOCKER_CONFIG=config, DOCKER_CONTEXT=None),
                start_run_stand_ins(),
            ):
                launched = launch_mod.start_run(
                    capabilities.observer(), capabilities.mutator(), **start_run_kwargs(name)
                )
                cases[name] = er.Case(
                    scenario="start-run", name=name, exchanges=rec.take(), facts={"launched": launched}
                )
            _clear(host)
    return er.Scenario(name="start-run", cases=cases)


# ---------------------------------------------------------------- registry


RECORDERS: dict[str, Callable[[str], er.Scenario]] = {
    "slice-exits": _record_slice_exits,
    "slice-supervised": _record_slice_supervised,
    "kill": _record_kill,
    "compose-stack": _record_compose_stack,
    "reap": _record_reap,
    "start-run": _record_start_run,
}


def _facts(host: str) -> dict[str, object]:
    def ask(*args: str, target: str | None = None) -> str:
        return capture._docker(*args, host=target, check=False).strip()

    return {
        "dind_image": capture.DIND_IMAGE,
        "daemon": ask("version", "--format", "{{.Server.Version}} (API {{.Server.APIVersion}})", target=host),
        "cli": ask("version", "--format", "{{.Client.Version}} (API {{.Client.APIVersion}})", target=host),
    }


def record(name: str, out: Path = er.SCENARIOS) -> Path:
    """Rebuild scenario `name`'s world in a fresh isolated daemon and rewrite its file."""
    if name not in RECORDERS:
        raise SystemExit(f"unknown scenario {name!r}; known: {sorted(RECORDERS)}")
    session = uuid.uuid4().hex[:8]
    host, cid = capture._isolated_daemon(session)
    try:
        scenario = RECORDERS[name](host)
        scenario.facts = _facts(host)
        return scenario.save(out)
    finally:
        subprocess.run(["docker", "rm", "-f", "-v", cid], capture_output=True, check=False)


def drift(name: str) -> list[str]:
    """Re-record `name` into a temporary directory; the normalised difference
    from the committed recording, case by case. Empty means no drift."""
    committed = er.Scenario.load(name)
    with tempfile.TemporaryDirectory() as fresh_dir:
        fresh = er.Scenario.load(record(name, Path(fresh_dir)).stem, Path(fresh_dir))
    out: list[str] = []
    for case in sorted(set(committed.cases) | set(fresh.cases)):
        old = er.comparable(committed.cases[case]) if case in committed.cases else []
        new = er.comparable(fresh.cases[case]) if case in fresh.cases else []
        out += difflib.unified_diff(old, new, f"committed/{name}/{case}", f"fresh/{name}/{case}", lineterm="")
    return out
