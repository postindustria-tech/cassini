"""The known worlds, built out of real containers on an isolated daemon.

cassini-qay.2, steps 3 and 4. Each world below is drawn from a defect reported on
2026-08-13, names the decider it exercises, and is built only from
`labels.build()` output and compose's own label names — so a world cassini could
never produce is a world this file cannot express.

## One daemon, every world

A dind daemon costs ~17s to become ready and starts with an empty image store
(one `docker pull alpine` per daemon, ~6s); the worlds themselves are ~0.1s per
container. So the daemon is the entire cost and it is paid ONCE, session-scoped,
with every world inside it. That is not only a saving:

  * `state.POLL_CMD` is whole-daemon and cannot be scoped. Against a developer's
    box (68 ambient containers measured) its `count=` header — which
    `state.runs_from` reads — becomes meaningless, and the poll slow and
    nondeterministic.
  * Two assertions are genuinely global: the UNION of rows, and "another tenant
    is ABSENT". So is the hidden count, which is a property of the whole runs
    dict.
  * The reap scenarios need the live run, the in-use sidecar and the tenant
    present in the SAME daemon, because what they assert is what is LEFT ALONE.

Per-world exactness survives because `state._group` keys on `wid:run-id` and
every world gets its own wid: a test slices
`{k: r for k, r in runs.items() if r.wid == world.wid}` before deciding anything.

## The two guards are NOT interchangeable

    require_local_daemon    -> SKIP   no Docker is a legitimate machine state
    require_isolated_daemon -> FAIL   a wrong daemon is a safety breach

Matching tests/test_capture_freshness.py exactly. "Fail, never skip" for both
would turn "this machine has no Docker" into a red suite for every developer and
for any CI runner without a privileged daemon.

## Addressing, and why it is proven rather than declared

`aim_cassini_at()` is the only place that says how cassini's own runtime is
pointed at a scenario daemon, and it does not assert on the environment it just
set. It asks the daemon its own name THROUGH `runtime.docker_env()` and refuses
unless the answer is the dind container this fixture started. Reading the env
dict would only prove what the setter meant — and the setter was wrong once
already: `CASSINI_LOCAL=1` makes `runtime.on_workload_host()` true, and
`docker_env()` then POPS DOCKER_HOST, so `reaper.plan()` — the function that
decides what gets DESTROYED — would have computed its verdict over the
developer's own 68 containers.
"""

from __future__ import annotations

import os
import subprocess
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass

import pytest

from cassini import labels as lbl
from cassini import model, runtime, state
from tests import capture
from tests.capture import Res, Spec

# How many finished worktrees the residue multiplier builds beside the live run.
# Five, because the reported table had five of them crowding the one live row off
# a real terminal — one is not the behaviour under test (top._visible, and
# test_model.py:1845).
RESIDUE = 4

LIVE_RUN = Spec(
    name="live-run",
    prefix="live",
    resources=(
        # A run that is HAPPENING: supervisor up, work running, warm database
        # beside it. Deciders: top._worth_a_row (a live supervisor means
        # happening), RunState.phase, top.rows.
        Res("supervisor", "ours", "supervisor-1", role=lbl.Role.SUPERVISOR, label_kind=lbl.Kind.RUN),
        Res("work", "work", "tests-1"),
        # A warm sidecar is reused across runs, so it is usually past its
        # expiry — and what spares it is `protected_wids`, not freshness. Since
        # cassini-rmo4.2 that expiry is its own start (or, for the network, its
        # creation) plus the TTL, so the reap scenario judges these at an
        # instant past it, read from Docker (test_scenario_reap.py). Their
        # labels are stamped in the past too: a stale label, which decides
        # nothing.
        Res("sidecar", "ours", "pg", role=lbl.Role.SIDECAR, stale_label=True),
        Res("net", "net", "net", role=lbl.Role.NET, stale_label=True),
    ),
)

FINISHED_RUN = Spec(
    name="finished-run",
    prefix="fin",
    resources=(
        # The 3770252 defect exactly: the supervisor exited 0 after "7 passed in
        # 5.15s" and the compose stack is still winding down — and containers
        # report unhealthy WHILE THEY STOP. This run passed. It must not be an
        # alarm. Deciders: top._worth_a_row (residue until the reaper's grace has
        # passed), RunState.unhealthy.
        Res(
            "supervisor",
            "ours",
            "supervisor-1",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.RUN,
            running=False,
            says="7 passed in 5.15s",
        ),
        Res("work", "work", "tests-1", healthy=False),
    ),
)


def _residue(index: int) -> Spec:
    """One ordinary finished worktree: everything exited, nothing wrong.

    The residue every `cassini test` leaves behind. Nine of them for one worktree
    buried the run that was actually running (cassini-03k.31); the display
    answer was to COUNT them rather than delete them, and that count is what
    these make assertable.
    """
    return Spec(
        name=f"finished-run-{index}",
        prefix=f"fin{index}",
        resources=(
            Res(
                "supervisor",
                "ours",
                "supervisor-1",
                role=lbl.Role.SUPERVISOR,
                label_kind=lbl.Kind.RUN,
                running=False,
                says="7 passed in 5.15s",
            ),
            Res("work", "work", "tests-1", running=False),
        ),
    )


ORPHANED_STACK = Spec(
    name="orphaned-stack",
    prefix="orph",
    resources=(
        # Work running under a run root with NO supervisor: nobody holds the
        # slot, nothing enforces the expiry, nobody will record the exit code.
        # Observed live at 3h43m, 11.1% CPU and 1.1GiB, with `cassini top`
        # showing it in red and nothing acting. Deciders:
        # reaper.orphaned_stacks over state.compose_candidates, and
        # top._worth_a_row / _supervisor_cell.
        Res("work", "work", "tests-1"),
    ),
)

EXPIRED_CORPSE = Spec(
    name="expired-corpse",
    prefix="corp",
    resources=(
        # A supervisor that has finished. The name means "a corpse old enough to
        # reap", and that age is what the corpse rule judges: its own
        # State.FinishedAt plus CORPSE_TTL (reaper.expiry()). A world seconds old
        # cannot be that old, so the reap scenario opens the gate by setting
        # CORPSE_TTL to zero.
        Res(
            "supervisor",
            "ours",
            "supervisor-1",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.RUN,
            running=False,
            says="run complete",
        ),
    ),
)

WARM_SIDECAR = Spec(
    name="warm-sidecar",
    prefix="warm",
    resources=(
        # A sidecar and its network with nothing using them: "idle long enough
        # to discard" once their own TTL has passed. Both carry a label stamped
        # two hours in the past, a STALE label: since cassini-rmo4.2 the reaper
        # derives expiry from Docker's own clock, so a real clock seconds after
        # this world was built spares them both, and the reap scenario
        # condemns them at an instant past their real start and creation.
        # Deciders: state._group (a sidecar alone is an idle worktree, its own
        # key), top._phase_cell's "idle (sidecar)" and reaper.plan's
        # worktree-scoped branch.
        Res("sidecar", "ours", "pg", role=lbl.Role.SIDECAR, stale_label=True),
        Res("net", "net", "net", role=lbl.Role.NET, stale_label=True),
    ),
)

TWO_RUNS_ONE_WORKTREE = Spec(
    name="two-runs-one-worktree",
    prefix="two",
    runs=2,
    resources=(
        # Built first, so its StartedAt really is older. It FAILED — exit 7 —
        # which is what makes "status reports THIS run's exit code, not a
        # previous run's" a real question rather than a tautology.
        Res(
            "supervisor-old",
            "ours",
            "supervisor-1",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.RUN,
            running=False,
            exit_code=7,
            run=0,
            says="1 failed in 2.02s",
        ),
        Res(
            "supervisor-new",
            "ours",
            "supervisor-2",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.RUN,
            run=1,
        ),
    ),
)

TWO_SIMULTANEOUSLY_LIVE_RUNS = Spec(
    name="two-simultaneously-live-runs",
    prefix="race",
    runs=2,
    resources=(
        # Both running=True (the default) — unlike two-runs-one-worktree, where
        # the older supervisor has already exited. _worth_a_row keeps BOTH, so
        # both reach _visible's per-worktree competition and _rank must decide
        # between them (cassini-qay.28): no existing world puts two HAPPENING
        # runs in front of that collapse at once.
        Res("supervisor-a", "ours", "supervisor-1", role=lbl.Role.SUPERVISOR, label_kind=lbl.Kind.RUN, run=0),
        Res("supervisor-b", "ours", "supervisor-2", role=lbl.Role.SUPERVISOR, label_kind=lbl.Kind.RUN, run=1),
    ),
)

UNHEALTHY_BUT_WORKING = Spec(
    name="unhealthy-but-working",
    prefix="unh",
    resources=(
        # THREE failing services, not one. A server that dies at import takes its
        # proxies down with it, and the behaviour under test is the roster: one
        # name plus a count, because listing all three made the STATE cell 41
        # characters wide and BRANCH is the only column that can shrink
        # (test_model.py:1940). The supervisor is UP throughout — a failing
        # healthcheck is not a dead run.
        Res("supervisor", "ours", "supervisor-1", role=lbl.Role.SUPERVISOR, label_kind=lbl.Kind.TEST),
        Res("work", "work", "tests-1", service="tests", healthy=False),
        Res("server", "work", "adcp-server-1", service="adcp-server", healthy=False),
        Res("proxy", "work", "proxy-1", service="proxy", healthy=False),
    ),
)

UNHEALTHY_SIDECAR_ON_A_WORKING_RUN = Spec(
    name="unhealthy-sidecar",
    prefix="side",
    # The repo SAID which services carry the run. `creative-agent` is not among
    # them, which is the entire difference between this world and the one above.
    required=("adcp-server", "proxy"),
    resources=(
        # The other half of UNHEALTHY_BUT_WORKING, and the half that had no
        # world: a run that is FINE, whose ancillary container is failing an
        # aggressive probe. Owner, verbatim: "unhealthy SCP server or something,
        # it actually means that it is actively consuming the resources and
        # maybe the health check of the container is a little bit too
        # aggressive... but it says nothing about what state is the run in."
        # Twice in one day a PASSING run was shown as `⚠ UNHEALTHY …`, and the
        # second time the owner had already told an agent to use it again.
        #
        # Deciders: RunState.required_services and RunState.unhealthy_required
        # (model.py), and top._phase_cell — which must name the PHASE here and
        # keep leading with the alarm in UNHEALTHY_BUT_WORKING, where nothing
        # was declared.
        Res("supervisor", "ours", "supervisor-1", role=lbl.Role.SUPERVISOR, label_kind=lbl.Kind.TEST),
        Res("work", "work", "tests-1", service="tests"),
        # Both DECLARED services are up and passing their probes, so the run
        # really is fine — the demotion is not hiding a broken stack.
        Res("server", "work", "adcp-server-1", service="adcp-server"),
        Res("proxy", "work", "proxy-1", service="proxy"),
        # The busy sidecar. Failing its healthcheck, running, and named by
        # nothing the repo declared.
        Res("sidecar", "work", "creative-agent-1", service="creative-agent", healthy=False),
    ),
)

A_SECOND_REPOS_STACK = Spec(
    name="second-repo-stack",
    prefix="boot",
    # A NON-salesagent roster. Not one of these names begins with any entry in
    # model._PROVISIONING_PREFIXES, which is the entire point: that tuple is
    # salesagent's own service list, and cassini reads every other repo's stack
    # through it (cassini-os0).
    provisioning=("api", "redis", "worker"),
    resources=(
        # A finished second-repo run carrying its declared roster while its
        # services remain alive. The roster is still readable, but the exited
        # supervisor must not resurrect preparation (cassini-1sq6.1).
        # Live custom-roster preparation is covered by its own private-daemon
        # scenario, without changing this shared world's finished lifetime.
        Res(
            "supervisor",
            "ours",
            "supervisor-1",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.RUN,
            running=False,
            says="bringing the stack up",
        ),
        # The stack itself: compose's labels and none of ours, exactly as a real
        # one carries them. `api`, `redis` and `worker` are ordinary names in
        # every repo that is not this one.
        Res("api", "work", "api-1", service="api"),
        Res("redis", "work", "redis-1", service="redis"),
        Res("worker", "work", "worker-1", service="worker"),
    ),
)

FOREIGN_TENANT = Spec(
    name="foreign-tenant",
    prefix="tenant",
    resources=(
        # Compose labels and no cassini label at all — the shape verified against
        # a real stack, which carries ten compose labels and not one of ours. So
        # ownership has exactly one signal, com.docker.compose.project.working_dir.
        Res("tenant", "work", "app-1", workdir="/tmp/scenario-tenant/app"),
        # THE TRAP, found live: this developer's own scratchpad path contains the
        # substring `cassini`, so any ownership check that grepped the label blob
        # would claim another tenant's containers. model.wid_from_workdir is
        # safe because it PREFIX-matches `f"{root}/"` — and that guard was
        # untested until this world existed.
        Res("tenant_trap", "work", "trap-1", workdir="/tmp/x-cassini-y/scenario/svc"),
    ),
)

A_SLICE_BESIDE_A_FULL_RUN = Spec(
    name="slice-beside-a-full-run",
    prefix="coll",
    runs=2,
    resources=(
        # cassini-zn0, the state a real box held at 09:08:08Z: a FULL RUN
        # (/srv/sa-runs) in flight since 08:45, and an ad-hoc SLICE
        # (/srv/sa-tests) started 23 minutes later from the same worktree by a
        # subagent. `cassini wid` is a pure function of the worktree path, so
        # both carry the SAME cassini.wid — two concurrent invocations, one
        # identity.
        #
        # Built FIRST, so its StartedAt really is older. This is the run the
        # user is holding as a baseline and the one `cassini status` is asked
        # about; the slice is transient.
        Res(
            "supervisor-run",
            "ours",
            "supervisor-run",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.RUN,
            run=0,
        ),
        # The displacer. Newer clock, same wid, different root on the box.
        # `main.latest_of` orders by the supervisor's clock and filters on the
        # wid ALONE, so this row wins every lookup the full run's own id is
        # used for -- status, follow and kill.
        Res(
            "supervisor-slice",
            "ours",
            "supervisor-slice",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.TEST,
            run=1,
            # "different root on the box" -- said in the prose above since this
            # world was written, and untrue until cassini-fudf gave Res a root.
            # Both supervisors landed under sa-runs with the same compose
            # project, so a proof that "kill/reap/is_live agree" would have
            # passed with the single-root bug fully intact.
            root=model.SLICE_ROOT,
        ),
    ),
)


A_SLICE_BESIDE_A_FINISHED_RUN = Spec(
    name="slice-beside-a-finished-run",
    prefix="fini",
    runs=2,
    resources=(
        # The trap the cassini-zn0 fix must not fall into. Same collision as
        # A_SLICE_BESIDE_A_FULL_RUN, except the full run is OVER: it exited 7
        # some time ago and the slice is what is actually happening now.
        #
        # A rule that simply preferred Kind.RUN would report this run's exit
        # code as the worktree's current state — a finished failure presented
        # as live news, which is cassini-03k.16's shape in a new place. So the
        # preference is only ever among RUNNING full runs.
        Res(
            "supervisor-run",
            "ours",
            "supervisor-run",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.RUN,
            running=False,
            exit_code=7,
            run=0,
            says="1 failed in 2.02s",
        ),
        Res(
            "supervisor-slice",
            "ours",
            "supervisor-slice",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.TEST,
            run=1,
            # "different root on the box" -- said in the prose above since this
            # world was written, and untrue until cassini-fudf gave Res a root.
            # Both supervisors landed under sa-runs with the same compose
            # project, so a proof that "kill/reap/is_live agree" would have
            # passed with the single-root bug fully intact.
            root=model.SLICE_ROOT,
        ),
    ),
)

SPECS: tuple[Spec, ...] = (
    LIVE_RUN,
    FINISHED_RUN,
    *(_residue(i) for i in range(2, 2 + RESIDUE)),
    ORPHANED_STACK,
    EXPIRED_CORPSE,
    WARM_SIDECAR,
    TWO_RUNS_ONE_WORKTREE,
    TWO_SIMULTANEOUSLY_LIVE_RUNS,
    A_SLICE_BESIDE_A_FULL_RUN,
    A_SLICE_BESIDE_A_FINISHED_RUN,
    UNHEALTHY_BUT_WORKING,
    UNHEALTHY_SIDECAR_ON_A_WORKING_RUN,
    A_SECOND_REPOS_STACK,
    FOREIGN_TENANT,
)


@dataclass(frozen=True)
class Daemon:
    """The isolated daemon a scenario is allowed to touch, and its identity."""

    host: str
    cid: str
    session: str


# Variables that would send cassini somewhere other than where this file says.
# CASSINI_LOCAL is the dangerous one and is documented at the top of this module.
CLEARED = ("CASSINI_LOCAL", "DOCKER_CONTEXT")


def cassini_env_for(host: str) -> dict[str, str]:
    """The environment under which cassini's own runtime addresses `host`.

    A `tcp://` address is HONOURED by runtime.docker_env() (cassini/runtime.py:255),
    which overrides only `unix://` and `fd://` — the crash boundary, the one
    address that cannot be what a caller meant. Everything else this needs is a
    DELETION, and deletions do not fit in a mapping of values, so `CLEARED` sits
    beside this rather than inside it.
    """
    return {"DOCKER_HOST": host}


def aim_cassini_at(monkeypatch: pytest.MonkeyPatch, daemon: Daemon) -> None:
    """Point cassini's runtime at `daemon`, then PROVE that is where it lands."""
    for name in CLEARED:
        monkeypatch.delenv(name, raising=False)
    for name, value in cassini_env_for(daemon.host).items():
        monkeypatch.setenv(name, value)

    seen = subprocess.run(
        ["docker", "info", "--format", "{{.Name}}"],
        env=runtime.docker_env(),
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    if not seen or not daemon.cid.startswith(seen):
        raise capture.DaemonRefused(
            f"cassini's own runtime reaches daemon {seen!r}, not the isolated {daemon.cid[:12]!r} "
            f"this fixture started. Refusing to compute a reap verdict over it."
        )


def use_scenario_daemon_for_state(monkeypatch: pytest.MonkeyPatch, daemon: Daemon) -> None:
    """Replace `runtime.run_remote` — the ssh hop — with a local shell.

    `state.is_live` polls THE BOX, so exercising it at all means replacing the
    transport. The substitution is at the transport and nowhere else: POLL_CMD,
    _parse, _group, RunState and is_live's own predicate all run unmodified, and
    the replacement physically cannot reach the box because it never builds an
    ssh argv.
    """
    aim_cassini_at(monkeypatch, daemon)

    def local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002, ANN001, ANN202
        env = dict(os.environ)
        env.pop("DOCKER_CONTEXT", None)
        env["DOCKER_HOST"] = daemon.host
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env, check=False)

    monkeypatch.setattr(runtime, "_run_remote", local_run_remote)


def use_scenario_daemon_for_stats(monkeypatch: pytest.MonkeyPatch, daemon: Daemon) -> None:
    """Like `use_scenario_daemon_for_state`, but for `box_stats()` (cassini-pm7).

    `box_stats()` folds a Linux-only host probe (`/proc/loadavg`,
    `/proc/meminfo`, `nproc`, `df`) into the SAME `run_remote` call as the
    container listing (`state.poll_with`, cassini/stats.py:199), so both
    halves have to answer from the same place. `use_scenario_daemon_for_state`'s
    plain `bash -c` runs that combined script on THIS process's own machine —
    correct for the container half, which is addressed by `DOCKER_HOST`, but
    not for the host half: a developer's own machine need not be Linux, and
    `/proc` and `df` only answer real numbers on one that is (verified live: a
    Mac reading `/proc/meminfo` through this path gets nothing, so
    `HostStats.mem_total_gb` comes back 0.0 — a fabricated-looking real number,
    not a probe failure `box_stats()` would ever report as one).

    The isolated dind container this fixture already started IS Linux and
    already ships `nproc`/`df`/`/proc` (`docker:29-dind`, verified live) — so
    execing the identical combined script INSIDE it, over `docker exec` rather
    than a fresh outbound connection, answers both halves for real without
    reaching for anything this process does not already own. `sh`, not `bash`:
    the dind image does not carry bash, and POLL_CMD and both probes are
    written in POSIX sh already (this is why `runtime.run_remote` itself uses
    plain `bash -c` rather than anything bash-specific).

    `docker exec daemon.cid ...` itself has to reach the OUTER daemon — the
    one that ran the dind container in the first place, not the INNER one
    that container is running. `aim_cassini_at()`, just above, set this
    process's own `DOCKER_HOST` to the inner tcp:// address for the
    docker_cli() half; left ambient, the exec call above would inherit that
    same env var and go looking for `daemon.cid` on the daemon it is a
    container OF — "No such container", verified live. So this clears both
    `DOCKER_HOST` and `DOCKER_CONTEXT` for the exec subprocess specifically,
    same as tests/capture.py's own `_docker()` does for every call this
    module makes against the outer daemon.
    """
    aim_cassini_at(monkeypatch, daemon)

    def exec_in_daemon(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002, ANN001, ANN202
        env = dict(os.environ)
        env.pop("DOCKER_HOST", None)
        env.pop("DOCKER_CONTEXT", None)
        return subprocess.run(
            ["docker", "exec", daemon.cid, "sh", "-c", cmd], capture_output=True, text=True, env=env, check=False
        )

    monkeypatch.setattr(runtime, "_run_remote", exec_in_daemon)


@pytest.fixture(scope="session")
def scenario_daemon() -> Iterator[Daemon]:
    """One empty daemon of our own, for the whole session.

    Torn down twice over: the labelled resources first (so a failure that leaves
    the daemon alive still leaves nothing behind), then the daemon itself, which
    takes everything with it and cannot possibly touch a resource this harness
    did not create.
    """
    capture.require_local_daemon()  # starting the dind container itself must be local
    session = uuid.uuid4().hex[:8]
    host, cid = capture._isolated_daemon(session)
    try:
        yield Daemon(host=host, cid=cid, session=session)
    finally:
        capture.teardown_world(host, session)
        capture._docker("rm", "-f", "-v", cid, check=False)


@pytest.fixture(scope="session")
def built_worlds(scenario_daemon: Daemon) -> dict[str, capture.World]:
    """Every world, built sequentially inside the one daemon.

    Sequential on purpose: concurrency buys ~0.1s per container and would create
    name and label collisions, which is a nondeterministic world — the thing this
    harness exists to stop being.
    """
    capture.require_isolated_daemon(scenario_daemon.host, scenario_daemon.cid)
    worlds = {spec.name: capture.build_world(scenario_daemon.host, scenario_daemon.session, spec) for spec in SPECS}
    _settle(scenario_daemon, worlds)
    return worlds


def _settle(daemon: Daemon, worlds: dict[str, capture.World], timeout: float = 30.0) -> None:
    """Wait until docker has actually JUDGED every healthcheck.

    A fixed sleep here is a flake generator: the verdict lands about three
    seconds after start, and "about" is the whole problem. So this asks the
    daemon, and FAILS if a container that is supposed to be unhealthy never
    becomes so — a world that quietly settled into the wrong state would make
    every assertion over it meaningless.
    """
    wanted = [
        (world.wid, world.containers[res.key])
        for world, spec in ((worlds[s.name], s) for s in SPECS)
        for res in spec.resources
        if res.healthy is False and res.running
    ]
    deadline = time.time() + timeout
    pending = list(wanted)
    while pending and time.time() < deadline:
        still = []
        for wid, name in pending:
            status = capture._docker(
                "inspect",
                "--format",
                '{{with index .State "Health"}}{{.Status}}{{end}}',
                name,
                host=daemon.host,
                check=False,
            ).strip()
            if status != "unhealthy":
                still.append((wid, name))
        pending = still
        if pending:
            time.sleep(0.5)
    if pending:
        raise AssertionError(
            f"these containers never reported unhealthy within {timeout:.0f}s: {[n for _w, n in pending]}. "
            f"The worlds asserting on RunState.unhealthy would be green over nothing."
        )
    # Logs are read by the poll for the QUIET column and the suite name; give the
    # last write a moment to land, exactly as the recorder does.
    time.sleep(1)


@pytest.fixture(scope="module")
def poll(scenario_daemon: Daemon, built_worlds: dict[str, capture.World]) -> str:
    """One raw `state.POLL_CMD` reply, covering every world at once.

    The production command, byte for byte, run against the scenario daemon
    through a plain shell — the same way the box runs it. Module-scoped because
    it is a photograph: two tests asserting over two different polls would
    disagree about elapsed times for no reason.
    """
    env = dict(os.environ)
    env.pop("DOCKER_CONTEXT", None)
    env["DOCKER_HOST"] = scenario_daemon.host
    done = capture.poll(env)
    assert done.stdout.strip(), f"the poll returned nothing at all; stderr was:\n{done.stderr}"
    return done.stdout


@pytest.fixture(scope="module")
def runs(poll: str) -> dict[str, state.RunState]:
    """The run map production would build from that reply. No shortcuts."""
    return state.runs_from(poll).runs
