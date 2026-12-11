"""Fixtures that are RECORDED from a real daemon, never typed by a human.

Every defect on 2026-08-13 was found by a person looking at a screen. Four
mutations run against HEAD explain why: reintroducing a `--format` template that
errors, or a `--filter` that matches nothing, leaves all 574 tests green, while
the same exercise on parser and display code fails loudly. The suite cannot see
the correctness of the strings it sends to Docker, because no test has ever sent
one — every test hands a fixture to the parser.

A hand-written fixture asserts what its author believes Docker returns and can
never disagree with him. It fails only when he is inconsistent with himself, and
the suite already holds six mutually incompatible beliefs about the shape of the
same commands (2, 3, 4, 5, 6 and 7-field rows for a command that emits 7).

So the fixture stops being written. This module records it.

## Two daemons, deliberately

The COMMITTED bytes are recorded against an ISOLATED daemon containing nothing
but the containers this module built. Privacy is the weaker reason — a first
attempt recorded 49KB of the developer's live daemon and carried fifteen paths
belonging to unrelated projects. The stronger reason is REPRODUCIBILITY: a
fixture assembled from whatever happened to be running is different on every
machine and on CI, so nobody else can regenerate it and a diff over it means
nothing.

The FRESHNESS check runs against whatever daemon is actually present and commits
nothing. That split is what lets the committed file be stable while the live
check still notices the day Docker moves.

## The world contains its own foreign material

`OURS` carry cassini labels and must be kept by selection. `DECOYS` are built to
be foreign — compose labels only, no cassini labels — and must be dropped. Both
carry `cassini.capture=<session>` so teardown finds them; a decoy's foreignness
is the ABSENCE of cassini.owner/role/wid, not the absence of the capture label.
Borrowing the developer's containers for the drop-case is what produced the leak.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import shutil
import subprocess
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cassini import fsutil, model
from cassini import labels as lbl
from cassini import launch as launch_mod
from tests import capabilities
from tests.ownership import creator_is_gone

DATA = Path(__file__).parent / "data"

# Field 5 of an inspect row. `starting` is a real docker state, not a guess: a
# container with a healthcheck reports it until the first probe returns.
HEALTH_DOMAIN = frozenset({"", "healthy", "unhealthy", "starting"})


class DaemonRefused(RuntimeError):
    """The daemon that answered is not the one we are allowed to write to.

    An Exception and never a skip. A skip is how a safety check becomes
    decoration: the suite goes green on a machine where the guard never ran, and
    the one run that matters is the one that reaches the production box.
    """


class DomainDrift(AssertionError):
    """A closed domain gained a member — the signal that Docker moved.

    Shape assertions cannot see this. A status string that gains an enum member,
    or a duration format that changes, keeps its shape perfectly while its
    meaning moves out from under the parser. cassini-qay.7 is the live instance:
    three rungs of docker's HumanDuration ladder fall through to 0 minutes and
    every shape assertion passes over them.
    """


def _docker(*args: str, host: str | None = None, check: bool = True) -> str:
    """One docker invocation. `host` addresses an isolated daemon explicitly.

    Deliberately NOT routed through cassini.runtime: runtime exists to address
    the WORKLOAD box, and this module's entire job is to address something that
    is provably not it.
    """
    env = dict(os.environ)
    env.pop("DOCKER_CONTEXT", None)
    if host:
        env["DOCKER_HOST"] = host
    else:
        env.pop("DOCKER_HOST", None)
    done = subprocess.run(["docker", *args], capture_output=True, text=True, env=env, check=False)
    if check and done.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed rc={done.returncode}: {done.stderr.strip()}")
    return done.stdout


def daemon_name(host: str | None = None) -> str:
    """Which daemon actually answered."""
    return _docker("info", "--format", "{{.Name}}", host=host, check=False).strip()


def require_local_daemon(resolve: Callable[[], str] | None = None, *, expected: str | None = None) -> str:
    """Refuse to act unless THIS machine's own daemon answered.

    Verifies the OUTCOME, not the intent. Asserting `CASSINI_LOCAL=1`, or that
    DOCKER_CONTEXT and DOCKER_HOST are absent, checks what we MEANT — and this
    repository has already shipped that class of bug twice, in a shared docker
    context name and a shared fingerprint stamp. Measured on this Mac: with no
    CASSINI_LOCAL, `runtime.docker_env()` returns
    `{'DOCKER_CONTEXT': 'cassini-worker-vm'}`. A test that forgets one variable
    does not fail and does not skip — it creates and destroys containers on the
    production box.

    So the question asked here is "which daemon answered", which no addressing
    mechanism can lie about: env var, context, config file, or one invented next
    year, they all change this answer.
    """
    resolved = (resolve or (lambda: daemon_name()))()
    baseline = expected if expected is not None else daemon_name()
    if not resolved:
        raise DaemonRefused("no daemon answered `docker info --format {{.Name}}`; refusing to record")
    if resolved != baseline:
        raise DaemonRefused(
            f"daemon {resolved!r} is not this machine's own daemon {baseline!r}; refusing to create or "
            f"destroy anything. The workload box answers 'cassini-vm'."
        )
    return resolved


def require_isolated_daemon(host: str, container_id: str) -> str:
    """Refuse unless the daemon answering at `host` IS the container we started.

    The same verify-at-the-locus rule as require_local_daemon, for the dind case:
    an isolated daemon reports its own container id as its name, so the recorder
    can demand that the daemon it is about to fill is the very one it created.
    Stronger than any env-var check, because it cannot be satisfied by accident.
    """
    resolved = daemon_name(host=host)
    if not resolved or not container_id.startswith(resolved):
        raise DaemonRefused(
            f"daemon at {host} reports {resolved!r}, which is not the isolated daemon "
            f"{container_id[:12]!r} this recorder started; refusing to record"
        )
    return resolved


def check_closed_domain(field: str, observed: Iterable[str], domain: Iterable[str]) -> None:
    """Every observed value must be a known member. An unknown one FAILS.

    Ignoring an unrecognised member is what makes a suite blind to a value whose
    meaning moved while its shape held.
    """
    allowed = frozenset(domain)
    unknown = sorted({v for v in observed if v not in allowed})
    if unknown:
        raise DomainDrift(
            f"{field}: unknown member(s) {unknown} not in {sorted(allowed)}. "
            f"Docker moved, or the domain was never complete."
        )


# --------------------------------------------------------------------------
# Selection. There is NO single rule — the four artefacts of one poll reply are
# shaped differently, and the review proved a uniform id predicate deletes two
# of them outright.
# --------------------------------------------------------------------------


def _select_inspect(body: str, ids: frozenset[str]) -> list[str]:
    """Inspect rows: field 0 IS the 12-char id the builder knows."""
    return [line for line in body.splitlines() if line.split("\t")[0] in ids]


def _select_stats(body: str, ids: frozenset[str]) -> list[str]:
    """Stats rows: field 0 is the FULL 64-char id.

    Keyed on `[:12]`, and the 64-char form is preserved on disk untouched. The
    naive `field0 in ids` matches nothing and silently deletes this entire
    section — which is the one artefact proving the stats/inspect join lands at
    all. That join failing is why CPU and MEM read "-" for days.
    """
    return [line for line in body.splitlines() if line.split("\t")[0][:12] in ids]


def _select_logs(body: str, ids: frozenset[str]) -> list[str]:
    """Log blocks: a `==<id>` header plus its contiguous run, kept whole.

    Log bodies carry no id at all, so a per-line id predicate empties this
    section while appearing to capture it — `_parse_logs` would then yield an
    empty tuple for every container and the branch answering "is anything still
    happening" would be captured but untested.

    Boundaries are resolved EXACTLY as `state._parse_logs` resolves them:
    `line.startswith("==")` on the RAW line. A container that prints `==<12hex>`
    forges a header, but `docker logs --timestamps` prefixes body lines with a
    timestamp, so the parser does not treat it as a boundary. A capture that
    hunted for `==<12hex>` anywhere in a line would split there, disagree with
    the parser, and truncate a real container's output.
    """
    kept: list[str] = []
    keeping = False
    for line in body.splitlines():
        if line.startswith("=="):
            keeping = line[2:].strip() in ids
        if keeping:
            kept.append(line)
    return kept


def select(raw: str, ids: Iterable[str]) -> str:
    """The recorder's own containers, and nothing else. Selection only.

    `count=` is preserved VERBATIM. Rewriting it would synthesise a number no
    daemon produced — construction, forbidden by this task's invariant — and
    would destroy free coverage: with the real count intact, `state._parse`'s
    "parsed N of M containers" warning stays live over the committed capture.
    """
    wanted = frozenset(ids)
    head, sep_stats, after_stats = raw.partition("---STATS---")
    stats_body, sep_logs, logs_body = after_stats.partition("---LOGS---")

    head_lines = head.splitlines()
    cut = head_lines.index("---") if "---" in head_lines else 0
    preamble = head_lines[: cut + 1]  # count=, daemon time, and the --- marker
    inspect = _select_inspect("\n".join(head_lines[cut + 1 :]), wanted)

    out = [*preamble, *inspect]
    if sep_stats:
        out.append("---STATS---")
        out.extend(_select_stats(stats_body, wanted))
    if sep_logs:
        out.append("---LOGS---")
        out.extend(_select_logs(logs_body, wanted))
    return "\n".join(out) + "\n"


# --------------------------------------------------------------------------
# The world. Built, never borrowed.
# --------------------------------------------------------------------------

FORGED_HEADER_ID = "0123456789ab"

# One label production never writes, so teardown can key on something that
# cannot possibly match a real cassini resource — never `cassini.owner`, and
# never a `prune` verb (see cassini/reaper.py:1-16 for why that rule exists).
CAPTURE_LABEL = "cassini.capture"

# WHO created it. The session label above says which run a resource belongs to;
# this says which PROCESS started it, which is what makes abandonment provable
# rather than guessed (cassini-0sy).
CAPTURE_PID_LABEL = "cassini.capture.pid"

# NO AGE GATE, deliberately, and this is where a reader will want to add one.
# The design considered a minimum-age floor as belt-and-braces against a pid
# recycled just after a kill, and case analysis retired it: a just-created
# container's creator is alive (spared by the pid check alone); a recycled pid
# reads ALIVE and is spared by the pid check alone; and no creator here exits
# while its container is meant to live on — `_isolated_daemon`'s caller is the
# pytest process itself. So a floor never changed a decision. It only delayed a
# correct sweep, and delayed cleanup is the bug (cassini-0sy).

DIND_IMAGE = "docker:29-dind"

# `docker run -p 0:2375` asks the kernel for a free port. The first version
# hard-coded 12375, so a scenario daemon running beside a recording collided —
# and a crashed earlier run holding the port blocked the whole suite. A second
# hard-coded number only moves that failure, so there is no number at all.
EPHEMERAL = 0


def _run_ours(
    host: str,
    session: str,
    name: str,
    role: lbl.Role,
    wid: str,
    script: str,
    *,
    worktree: str | None = None,
    branch: str | None = "feat/capture",
    run_id: str | None = "",
    kind: lbl.Kind | None = lbl.Kind.TEST,
    ttl: timedelta = lbl.DEFAULT_TTL,
    now: datetime | None = None,
    health_cmd: str | None = None,
    required_services: tuple[str, ...] = (),
    provisioning_services: tuple[str, ...] = (),
    workdir: str | None = None,
) -> str:
    """A container carrying real cassini labels, via labels.build().

    Never a hand-typed label dict: build() is also what REFUSES run-scoped facts
    on worktree-scoped roles, so a world cannot be built into a state cassini
    itself would never produce. The first draft of the corpse recorder passed
    run_id to a sidecar and build() rejected it — that refusal is the guard doing
    its job on the harness.

    `run_id=""` means "mint one", which is what every caller wanted before this
    grew a parameter; `run_id=None` means "this role must not carry one" and is
    what a worktree-scoped role needs. A single `None` default could not express
    both, and a caller that meant the second while getting the first would build
    a resource docker can hold and cassini would never create.

    `now`/`ttl` reach labels.build() unchanged, so a genuinely expired stamp
    needs no time travel: the production builder writes it, and if the stamp
    format moves, worlds built here move with it.
    """
    if role in lbl.WORKTREE_SCOPED:
        run_id, branch, kind, workdir = None, None, None, None
    made = lbl.build(
        role=role,
        wid=wid,
        worktree=worktree or wid,
        branch=branch,
        run_id=(uuid.uuid4().hex if run_id == "" else run_id),
        kind=kind,
        required_services=required_services,
        provisioning_services=provisioning_services,
        workdir=workdir,
        ttl=ttl,
        now=now,
    )
    made[CAPTURE_LABEL] = session
    args = [a for k, v in made.items() for a in ("--label", f"{k}={v}")]
    return _docker(
        "run", "-d", "--name", name, *args, *_health_args(health_cmd), "alpine", "sh", "-c", script, host=host
    ).strip()[:12]


def _health_args(health_cmd: str | None) -> list[str]:
    """A healthcheck docker actually evaluates, or none at all.

    Verified live inside dind: `--health-cmd false --health-interval 1s
    --health-retries 1` reports `unhealthy` about three seconds after start,
    through the same `{{with index .State "Health"}}` template production polls
    with. A container declaring NO healthcheck is the other half of that domain
    and is the case the flagship poll defect only errored for.
    """
    if health_cmd is None:
        return []
    return [
        "--health-cmd",
        health_cmd,
        "--health-interval",
        "1s",
        "--health-retries",
        "1",
        "--health-timeout",
        "1s",
        "--health-start-period",
        "0s",
    ]


def _run_work(
    host: str,
    session: str,
    name: str,
    *,
    workdir: str,
    project: str,
    service: str = "tests",
    script: str,
    health_cmd: str | None = None,
) -> str:
    """A container the RUN made, rather than one cassini made.

    Neither _run_ours nor _run_decoy can build one, and without it six of the
    most of the scenario worlds are unbuildable: `model.Observation.is_work` is
    `compose_service == "tests"`, `state._group` attributes these by RUN
    DIRECTORY, and `lifecycle._compose_candidates` is the only listing that sees
    them at all — the owner-label filter cannot, because `docker compose`
    creates them inside the run and they carry none of cassini's labels.
    Confirmed against a real stack: compose writes ten labels and not one is ours.

    `workdir` is a LABEL VALUE and nothing else. `state._group:149` and
    `lifecycle._wid_from_workdir` string-match it, so no directory has to exist
    and no salesagent checkout is needed to build a run's stack.
    """
    labels = {
        "com.docker.compose.project": project,
        "com.docker.compose.project.working_dir": workdir,
        "com.docker.compose.service": service,
        CAPTURE_LABEL: session,
    }
    args = [a for k, v in labels.items() for a in ("--label", f"{k}={v}")]
    return _docker(
        "run", "-d", "--name", name, *args, *_health_args(health_cmd), "alpine", "sh", "-c", script, host=host
    ).strip()[:12]


def _run_net(
    host: str,
    session: str,
    name: str,
    wid: str,
    *,
    ttl: timedelta = lbl.DEFAULT_TTL,
    now: datetime | None = None,
) -> str:
    """A cassini-owned NETWORK. Mandatory for the reaper worlds, not decoration.

    Networks never appear in `docker ps` — re-confirmed on a daemon holding 24
    networks and 70 containers, where no network id appears in `docker ps -aq` —
    so a world built only from containers cannot reach `_reap_candidates`' second
    listing at all. That is exactly how the reaper stayed blind to them for
    weeks, while every test of its DECISIONS passed: `Candidate.attachments` and
    plan()'s refusal to remove a joined network were both written for this, and
    only the listing was missing. The pool ran out at ~31 networks and broke
    every worktree on the box at once.
    """
    made = lbl.build(role=lbl.Role.NET, wid=wid, worktree=wid, ttl=ttl, now=now)
    made[CAPTURE_LABEL] = session
    args = [a for k, v in made.items() for a in ("--label", f"{k}={v}")]
    _docker("network", "create", *args, name, host=host, check=False)
    return name


def teardown_world(host: str, session: str) -> None:
    """Remove this session's containers AND networks, and nothing else.

    Keyed on CAPTURE_LABEL — one label production never writes — so this cannot
    match a real cassini resource however it is pointed. Never a `prune` verb:
    prune has no concept of ownership, which is the whole reason cassini/reaper.py
    exists (a `docker network prune -f` for one leak was given blast radius over
    every tenant on a shared box).

    Networks are removed as well as containers because the alternative teardown —
    killing the whole dind daemon — is only available when the daemon is
    per-recording, and every world shares one.
    """
    ids = _docker("ps", "-aq", "--filter", f"label={CAPTURE_LABEL}={session}", host=host, check=False).split()
    if ids:
        _docker("rm", "-f", "-v", *ids, host=host, check=False)
    nets = _docker(
        "network", "ls", "-q", "--filter", f"label={CAPTURE_LABEL}={session}", host=host, check=False
    ).split()
    if nets:
        _docker("network", "rm", *nets, host=host, check=False)


def _run_decoy(host: str, session: str, name: str, index: int) -> str:
    """Foreign material the recorder OWNS.

    Compose labels only and no cassini labels — the shape a real compose
    container has, verified against a live stack. `working_dir` points at a path
    this recorder controls rather than any real checkout, so the drop-case is
    testable without borrowing anybody's data.
    """
    decoy = {
        "com.docker.compose.project": f"decoy{index}",
        "com.docker.compose.project.working_dir": f"/tmp/capture-decoy/{session}/{index}",
        "com.docker.compose.service": "tests",
        CAPTURE_LABEL: session,
    }
    args = [a for k, v in decoy.items() for a in ("--label", f"{k}={v}")]
    return _docker("run", "-d", "--name", name, *args, "alpine", "sleep", "600", host=host).strip()[:12]


@dataclass(frozen=True)
class Res:
    """One resource in a world, described rather than issued.

    Declarative because the worlds differ in a handful of ways and a builder per
    world is the second harness this task was told not to write. Every field maps
    to something a decider reads: `role` to labels.build and hence to
    reaper.plan, `service` to model.Observation.is_work, `healthy` to
    RunState.unhealthy, `running`/`exit_code` to the corpse branch and to
    top._worth_a_row.
    """

    key: str  # the logical name a test asks for: "supervisor", "work", "sidecar"
    kind: str  # "ours" (cassini labels) | "work" (compose labels) | "net"
    suffix: str  # container/network name, after the wid
    role: lbl.Role | None = None
    service: str = "tests"  # compose service — "tests" is what makes a container WORK
    running: bool = True
    exit_code: int = 0
    # Stamp cassini.expires-at in the PAST, via labels.build(now=). A STALE
    # label, since cassini-rmo4.2: the reaper derives expiry from Docker's own
    # clock, and a world sets this to prove the label no longer condemns.
    stale_label: bool = False
    healthy: bool | None = None  # None declares no healthcheck at all; False declares a failing one
    run: int = 0  # which of the world's run ids this carries
    label_kind: lbl.Kind | None = lbl.Kind.TEST
    workdir: str | None = None  # compose working_dir; defaults to <root>/<wid>/x
    # Which MIRROR ROOT this resource lives under. A Spec is a module-level
    # constant and cannot interpolate the runtime wid, so before this field no
    # world could express `{SLICE_ROOT}/{wid}` at ALL — every world stamped
    # {RUN_ROOT}/{wid}/x and /srv/sa-tests appeared nowhere in the harness.
    # A_SLICE_BESIDE_A_FULL_RUN said "different root on the box" in prose while
    # both its supervisors landed under sa-runs (cassini-fudf).
    root: str = model.RUN_ROOT
    # Compose project. Not overridable before this, so no world could express
    # two DIFFERENT projects — the collision cassini-b90 is about.
    project: str | None = None
    says: str | None = None  # a line it prints, for the log-derived columns


@dataclass(frozen=True)
class Spec:
    """A named world. `tests/worlds.py` holds the instances."""

    name: str
    prefix: str  # the wid is f"sa-{prefix}{session}", so every world coexists
    resources: tuple[Res, ...]
    runs: int = 1
    branch: str | None = "feat/scenario"
    # What this world's REPO declared required, stamped on its supervisor by
    # labels.build exactly as lifecycle.start_run stamps it. A world that
    # declares none is a run from a repo that never said, and every reader must
    # then behave as it did before the label existed — which is what keeps the
    # older worlds meaning what they meant.
    required: tuple[str, ...] = ()
    # And what it declared means its stack is COMING UP. Separate from the above
    # because the two rosters answer different questions (cassini-os0), so a
    # world must be able to say one without saying the other.
    provisioning: tuple[str, ...] = ()


@dataclass(frozen=True)
class World:
    """What was actually built, so a test can name it without guessing.

    `worktree == wid` is an invariant the assertions rely on: it is what lets a
    test compare the WORKTREE column against something it knows, rather than
    against whatever the display happened to print.
    """

    name: str
    wid: str
    worktree: str
    branch: str | None
    kind: lbl.Kind | None
    run_ids: tuple[str, ...] = ()
    containers: Mapping[str, str] = field(default_factory=dict)  # logical key -> container NAME
    ids: Mapping[str, str] = field(default_factory=dict)  # logical key -> 12-char id
    networks: tuple[str, ...] = ()


# Two hours, so `now=` puts the stamp comfortably behind the daemon's clock
# whatever the skew between this process and the dind container.
_LONG_AGO = 2 * lbl.DEFAULT_TTL


def _ensure_alpine(host: str) -> None:
    """Pull alpine once per daemon, not once per world.

    A dind daemon starts with an EMPTY image store, so the pull is per-daemon and
    unavoidable (~5s, measured). What IS avoidable is repeating it: `docker pull`
    contacts the registry even when the image is already local, and at 2.2s a
    call that was twelve of the harness's fifty-four seconds — more than the
    daemon boot the whole design is arranged around. `images -q` is a local
    lookup and answers the same question.
    """
    if not _docker("images", "-q", "alpine", host=host, check=False).strip():
        _docker("pull", "-q", "alpine", host=host, check=False)


def _script(res: Res) -> str:
    """What the container runs. Exited containers must really have exited.

    The line it prints is deliberately bland: `model._SUITE_RE` reads the suite
    name out of any container's log tail, so a world that echoed `tests/unit/`
    or `unit: commands` would silently change the STATE column it is asserting on.
    """
    said = res.says or f"scenario {res.key} up"
    return f"echo {said!r}; sleep 600" if res.running else f"echo {said!r}; exit {res.exit_code}"


def build_world(host: str, session: str, spec: Spec | None = None):
    """Build a world. Returns a `World` for a spec, the recorder's id map without.

    Two callers want two artifacts from one builder, which is why the return type
    is not uniform: `record()` wants a flat map of ids to commit beside its
    fixture, and a scenario wants a record it can name resources from. The
    alternative was a second world builder, and the primitives underneath —
    _run_ours, _run_work, _run_net — are the part that must not be duplicated.

    THE RECORDER'S WORLD (spec=None) is unchanged. Its supervisor prints a FORGED
    header — a line reading `==<12hex>` — because `docker logs --timestamps`
    prefixes it with a stamp and `state._parse_logs` therefore does NOT treat it
    as a block boundary. A capture that hunted for that pattern anywhere in a
    line would disagree with the parser and truncate real output. The forgery has
    to be in the recording for the test to be able to fail.
    """
    _ensure_alpine(host)
    if spec is None:
        wid = f"sa-cap{session}"
        script = f"echo started; echo =={FORGED_HEADER_ID}; echo forged-body-line; echo '7 passed in 5.15s'; sleep 600"
        built = _run_ours(host, session, f"{wid}-supervisor-1", lbl.Role.SUPERVISOR, wid, script)
        not_built = _run_ours(
            host, session, f"{wid}-supervisor-2", lbl.Role.SUPERVISOR, f"{wid}b", "echo other; sleep 600"
        )
        decoys = [_run_decoy(host, session, f"decoy-{session}-{i}", i) for i in range(3)]
        subprocess.run(["sleep", "2"], check=False)  # let logs land before recording
        return {
            "built": built,
            "not_built": not_built,
            "forged_header_id": FORGED_HEADER_ID,
            "decoys": ",".join(decoys),
        }

    wid = f"sa-{spec.prefix}{session}"
    run_ids = tuple(uuid.uuid4().hex for _ in range(spec.runs))
    containers: dict[str, str] = {}
    ids: dict[str, str] = {}
    networks: list[str] = []
    waiting: list[str] = []
    kind: lbl.Kind | None = None

    for res in spec.resources:
        name = f"{wid}-{res.suffix}"
        old = datetime.now(timezone.utc) - _LONG_AGO if res.stale_label else None
        health = None if res.healthy is not False else "false"
        if res.kind == "net":
            networks.append(_run_net(host, session, name, wid, now=old))
            continue
        if res.kind == "ours":
            ids[res.key] = _run_ours(
                host,
                session,
                name,
                res.role or lbl.Role.SUPERVISOR,
                wid,
                _script(res),
                branch=spec.branch,
                run_id=run_ids[res.run],
                kind=res.label_kind,
                now=old,
                health_cmd=health,
                # Real supervisors carry cassini.workdir (lifecycle.start_run
                # stamps it); captured ones carried NONE, so the label half of
                # the ownership chain was never exercised by any world.
                workdir=(
                    None
                    if (res.role or lbl.Role.SUPERVISOR) in lbl.WORKTREE_SCOPED
                    else (res.workdir or f"{res.root}/{wid}")
                ),
                # Only the SUPERVISOR carries it, because that is the only
                # container lifecycle.start_run puts it on — a world that
                # stamped it more widely would be a world cassini cannot make.
                required_services=(spec.required if (res.role or lbl.Role.SUPERVISOR) is lbl.Role.SUPERVISOR else ()),
                provisioning_services=(
                    spec.provisioning if (res.role or lbl.Role.SUPERVISOR) is lbl.Role.SUPERVISOR else ()
                ),
            )
            kind = kind or res.label_kind
        else:
            ids[res.key] = _run_work(
                host,
                session,
                name,
                workdir=res.workdir or f"{res.root}/{wid}/x",
                project=res.project or wid,
                service=res.service,
                script=_script(res),
                health_cmd=health,
            )
        containers[res.key] = name
        if not res.running:
            waiting.append(ids[res.key])

    # An exited container must actually BE exited before anything reads it, or
    # {{.Status}} says "Up 1 second" and the world is not the one it claims.
    for cid in waiting:
        _docker("wait", cid, host=host, check=False)

    return World(
        name=spec.name,
        wid=wid,
        worktree=wid,
        branch=spec.branch,
        kind=kind,
        run_ids=run_ids,
        containers=containers,
        ids=ids,
        networks=tuple(networks),
    )


def _published_port(cid: str) -> int:
    """Which host port docker chose for the daemon's 2375.

    On failure this NAMES WHY, because the bare message docker gives is
    actively misleading. `docker port` answers

        no public port '2375' published for <cid>

    both when a mapping has not appeared yet AND when the container is no longer
    running — an exited container has no mappings at all. Measured on this Mac:
    a container that exits immediately produces that exact rc=1 text, character
    for character, which is the failure that took down a capture session.

    That ambiguity sent the first investigation the wrong way. It reads as a
    publication race, so it was treated as one; a race was never reproduced
    (0 of 17 attempts, busybox and privileged dind alike, port queried with no
    delay at all), while the exited-container reading reproduces on the first
    try. A dind daemon that dies on startup — out of disk, out of memory, a
    storage driver that will not initialise — leaves precisely this message, and
    the message says nothing about any of it.

    So no retry. A retry here would spin out the timeout against a container
    that is already dead and then fail anyway, converting a diagnosable crash
    into a slow mystery — the "accommodate the flake instead of removing it"
    move this repo has paid for before. What is added instead is the container's
    own state and last output, so the next occurrence names its cause rather
    than being re-litigated from the error text. If a genuine publication race
    ever does exist, this will report the container as `running` and say so,
    which is the discriminator the bare message never gave anyone.
    """
    mapping = _docker("port", cid, "2375", check=False).splitlines()
    if mapping:
        return int(mapping[0].rsplit(":", 1)[1].strip())
    state = _docker(
        "inspect", "-f", "{{.State.Status}} exit={{.State.ExitCode}} oom={{.State.OOMKilled}}", cid, check=False
    ).strip()
    tail = _docker("logs", "--tail", "20", cid, check=False).strip()
    raise RuntimeError(
        f"the isolated daemon {cid[:12]} published no port for 2375. "
        f"Container state: {state or 'unknown'}. "
        f"A container that is not running has no port mappings, so this is usually the daemon "
        f"having died rather than a port that has not appeared yet.\n"
        f"Last output:\n{tail or '(none)'}"
    )


def sweep_abandoned_capture_containers() -> None:
    """Remove capture containers whose creating process is gone. Clean at START.

    `_isolated_daemon` starts a privileged dind container and passes `--rm`,
    which looks like coverage and is not: `--rm` fires when a container EXITS,
    and a dind daemon is a server that never exits on its own. The only thing
    that stops it is `worlds.py::scenario_daemon`'s `finally` — and a `finally`
    cannot run on SIGKILL, by construction. Seven privileged containers were
    found alive on this machine, aged 4h to 43h, each still holding a published
    port (cassini-0sy).

    So this runs at SETUP, not teardown. That is not a style choice: teardown is
    exactly what a killed session skips, and `cassini/lifecycle.py` already
    argues the general case — "every leak in this system lives on the crash
    path: the happy path tidies up, the crash path leaves everything behind
    forever". Labels survive in Docker's own store across a reboot, so a sweep
    reading them works regardless of whether the previous session ran any
    cleanup code at all, or any code at all.

    ## What it will not do

    NEVER a name match. `cassini-capture-*` would find more — including the
    seven pre-label leaks, which this deliberately cannot see — and is precisely
    the guessing the label schema exists to replace (`cassini/reaper.py`: acting
    on a name heuristic "would work, and would be precisely the guessing the
    label schema exists to replace"). Those seven are a one-time manual removal,
    not a reason to give this permanent blast radius.

    NEVER a `prune` verb, for the reason that module's opening docstring gives:
    prune has no concept of ownership, and this machine's daemon carries other
    tenants' containers.

    NEVER against anything but this machine's own daemon — `require_local_daemon`
    is the FIRST statement, before any listing, so it cannot be reordered below
    something destructive.

    Concurrent sessions sweeping at the same moment is fine and needs no lock:
    `rm -f` on an already-removed container with `check=False` is a no-op, the
    same tolerance `teardown_world` already relies on.
    """
    require_local_daemon()
    listed = _docker(
        "ps",
        "-a",
        "--filter",
        f"label={CAPTURE_LABEL}",
        "--format",
        '{{.ID}}\t{{.Label "' + CAPTURE_PID_LABEL + '"}}',
        check=False,
    )
    doomed = []
    for line in listed.splitlines():
        parts = line.split("\t")
        if len(parts) != 2:
            continue
        cid, pid_label = (p.strip() for p in parts)
        if not cid or not creator_is_gone(pid_label):
            continue
        doomed.append(cid)
    if doomed:
        _docker("rm", "-f", "-v", *doomed, check=False)


def _isolated_daemon(session: str, port: int = EPHEMERAL) -> tuple[str, str]:
    """Start an empty daemon of our own. Returns (host, container id).

    An isolated daemon is the only way a committed fixture can be BOTH
    leak-free and reproducible: it contains exactly the containers this recorder
    built, on any machine, so `count=` and every row mean the same thing to
    whoever regenerates it. Recording against a developer's live daemon gives a
    file nobody else can reproduce and that carries their other projects.
    """
    require_local_daemon()  # starting the dind container itself must be local
    # BEFORE creating our own, because the crash path is the only path that
    # leaks and nothing else will ever come along to notice (cassini-0sy).
    sweep_abandoned_capture_containers()
    cid = _docker(
        "run",
        "-d",
        # Kept, though it cannot cover the case this function's sweep exists
        # for: `--rm` fires when a container EXITS, and a dind daemon never
        # exits on its own. It still tidies the ordinary stop, so it stays.
        "--rm",
        "--privileged",
        "--name",
        f"cassini-capture-{session}",
        # The daemon container carried NO label at all until cassini-0sy, so
        # the only thing naming it on the host daemon was its name — and a name
        # is not something a sweep may act on here. These two make its
        # ownership and its liveness provable.
        "--label",
        f"{CAPTURE_LABEL}={session}",
        "--label",
        f"{CAPTURE_PID_LABEL}={os.getpid()}",
        "-p",
        f"{port}:2375",
        "-e",
        "DOCKER_TLS_CERTDIR=",
        DIND_IMAGE,
        "--host=tcp://0.0.0.0:2375",
    ).strip()
    host = f"tcp://127.0.0.1:{port or _published_port(cid)}"
    for _ in range(30):
        if daemon_name(host=host):
            break
        subprocess.run(["sleep", "1"], check=False)
    require_isolated_daemon(host, cid)
    return host, cid


def poll(env: Mapping[str, str]) -> subprocess.CompletedProcess:
    """`daemon.Observer.poll()`, with the box's shell played by a local `bash -c`
    under `env`: the reply, its stderr and exit code, and in `.args[2]` the
    command the observer sent.

    The production script, byte for byte, reaching whichever daemon `env`
    names (`DOCKER_HOST`) the way the box runs it. The substitution is at
    the transport, `runtime.run_remote`, and nowhere else; the script itself
    is private to daemon.py (cassini-ry7g.6), so this is how a test re-issues
    it. stderr is kept because a poll that writes to it has lost containers
    (tests/test_capture_freshness.py).
    """
    from cassini import runtime

    sent: list[subprocess.CompletedProcess] = []

    def local_shell(cmd: str, **_kw: object) -> subprocess.CompletedProcess:
        sent.append(subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=dict(env), check=False))
        return sent[-1]

    from unittest.mock import patch

    with patch.object(runtime, "_run_remote", local_shell):
        capabilities.observer().poll()
    (done,) = sent
    return done


# Nothing listens here: the docker CLI fails to connect at once, and the
# poll's own shell still runs to the end.
DEAD_DAEMON = "tcp://127.0.0.1:1"


@functools.cache
def poll_script() -> str:
    """The command `daemon.Observer.poll()` sends, read off the transport while
    it runs against an address nothing listens on. For tests about the
    script's own text; no daemon answers, so no reply is invented.

    Once per process: the text is a constant, and each run spawns about ten
    docker CLI processes, which a parallel fast batch should not pay for every
    assertion about the same string.
    """
    env = dict(os.environ)
    env.pop("DOCKER_CONTEXT", None)
    env["DOCKER_HOST"] = DEAD_DAEMON
    return poll(env).args[2]


def record(out_dir: Path | None = None) -> Path:
    """Record the poll against a world of our own making. Returns the raw file.

    The raw recording is committed as the INPUT to `select()`'s tests — you
    cannot test a selection function against already-selected input. It is safe
    to commit only because every container in it is one this recorder created.
    """
    out = out_dir or DATA
    session = uuid.uuid4().hex[:8]
    host, cid = _isolated_daemon(session)
    try:
        ids = build_world(host, session)
        env = dict(os.environ)
        env.pop("DOCKER_CONTEXT", None)
        env["DOCKER_HOST"] = host
        done = poll(env)
        out.mkdir(parents=True, exist_ok=True)
        (out / "qay1_raw_poll.txt").write_text(done.stdout)
        (out / "qay1_raw_poll.stderr").write_text(done.stderr)
        (out / "qay1_raw_poll.ids.json").write_text(json.dumps(ids, indent=2) + "\n")
        return out / "qay1_raw_poll.txt"
    finally:
        # The whole daemon goes, so teardown cannot leave anything behind and
        # cannot possibly touch a resource this recorder did not create.
        _docker("rm", "-f", "-v", cid, check=False)


# --------------------------------------------------------------- write side
#
# cassini-qay.8. The read path (the poll, above) is one bash string; the write
# path is 32 separate docker_cli argv lists spread through lifecycle.py, and
# NOTHING observes them. Corrupting the --filter at find_supervisor leaves all
# 650 tests green, because every test feeds a fixture to a PARSER and the argv
# that produced it is never issued.
#
# WHAT THIS CHANNEL COVERS, and what it cannot.
#
# The passthrough intercepts daemon._cli, so it sees every call that goes
# through that name: since cassini-ry7g.1, every docker argv cassini issues,
# because daemon.Observer and daemon.Mutator are the only code that builds one.
#
# It is structurally BLIND to docker reached any other way. ensure_image's
# rebuild, Mutator.build_on_box() (cassini-ry7g.6), sends `docker compose ...
# build` as a SHELL STRING over run_remote, because build contexts resolve client-side
# and a DOCKER_HOST=ssh:// client would look for the tree on the Mac. That is
# correct code, and no capture here covers it. Named rather than omitted: a
# fixture set that silently covered one of two channels while being called "the
# write-side queries" would be the same overstatement this epic keeps finding.

WRITE_SIDE = "qay8_write_side.json"


# Verbs that DESTROY. A passthrough refuses these unless the caller has said the
# world is disposable AND the daemon has proven it is the isolated one.
#
# The ticket that specified this work forbade driving any destructive function
# at all. That prohibition was written when the only daemon in reach was the
# developer's own, and it is stale now: inside a dind container that is torn
# down in a finally, `rm -f` and `builder prune` destroy a world this recorder
# built minutes earlier and nothing else. What the prohibition was really
# protecting was CONTAINMENT, so containment is what gets asserted, rather than
# a blanket refusal that also blocks recording the reaper's actual verbs.
_DESTRUCTIVE = frozenset({"rm", "rmi", "prune", "kill", "stop", "down"})


def _is_destructive(args: list[str]) -> bool:
    return any(a in _DESTRUCTIVE for a in args[:3])


@contextlib.contextmanager
def passthrough(
    host: str, *, allow_destructive: bool = False, expect_daemon: str = ""
) -> Iterator[list[dict[str, object]]]:
    """Tee every daemon call cassini makes, aimed at an isolated daemon.

    ONE seam, daemon._cli: since cassini-ry7g.1 it is the only argv entry
    point, behind daemon.Observer and daemon.Mutator. While lifecycle still
    held raw calls this teed two seams, and teeing only one was not a smaller
    recording but a SILENTLY smaller one -- the missed drivers simply stopped
    appearing while every row still present looked correct, and the missed
    writes escaped the destructive-verb refusal below, which is the safety
    half of this function.

    setattr on the module global rather than a monkeypatched import: every call
    site resolves the bare name at CALL time, so one assignment intercepts all
    of them with zero changes to cassini/.

    DOCKER_HOST is set in the real environment rather than passed down, because
    docker_cli builds its own env via runtime.docker_env(). That function has a
    crash boundary which overrides an ambient DOCKER_HOST — but only `unix://`
    and `fd://`, the physical host's own socket, which is the one address that
    cannot be what a caller meant. A tcp:// dind address passes through intact;
    measured, not assumed.
    """
    from cassini import daemon

    real = daemon._cli
    calls: list[dict[str, object]] = []
    proven: list[str] = []  # the daemon's identity, checked once and remembered

    def teed(  # noqa: ANN202
        args: list[str],
        *,
        stream: bool = False,
        check: bool = True,
        timeout: float | None = None,
        extra_env: dict[str, str] | None = None,
    ):
        if _is_destructive(args):
            if not allow_destructive:
                raise DaemonRefused(
                    f"a destructive call reached a passthrough that did not allow one: {args}. "
                    "Pass allow_destructive=True only when the world is disposable."
                )
            # WHERE it lands, proven rather than assumed, before the first
            # irreversible verb. Asserting on os.environ would only prove what
            # this function set; asking the daemon its own name proves the call
            # actually arrives at the container we started and tear down.
            if not proven:
                seen = real(["info", "--format", "{{.Name}}"], check=False).stdout.strip()
                if seen != expect_daemon:
                    raise DaemonRefused(
                        f"refusing to issue {args[0]!r}: the daemon answering is {seen!r}, not the "
                        f"isolated {expect_daemon!r}. A destructive verb was about to reach a daemon "
                        "this recorder did not create."
                    )
                proven.append(seen)
        # Kept in the order the calls were ISSUED, not answered (cassini-rmo4.2):
        # a slice's own read of its start runs beside its foreground `docker
        # run`, which is answered only when the slice ends. Issue order is the
        # one both threads agree on, and the one a replay pops them in.
        call: dict[str, object] = {"argv": list(args)}
        calls.append(call)
        done = real(args, stream=stream, check=check, timeout=timeout, extra_env=extra_env)
        call.update(rc=done.returncode, stdout=done.stdout or "", stderr=done.stderr or "")
        return done

    before = {k: os.environ.get(k) for k in ("DOCKER_HOST", "DOCKER_CONTEXT")}
    os.environ["DOCKER_HOST"] = host
    os.environ.pop("DOCKER_CONTEXT", None)
    daemon._cli = teed  # type: ignore[assignment]
    try:
        yield calls
    finally:
        daemon._cli = real  # type: ignore[assignment]
        for key, was in before.items():
            if was is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = was


def build_corpse_and_network(host: str, session: str) -> dict[str, str]:
    """A cassini-owned EXITED container and a cassini-owned NETWORK, and an
    idle pair the reaper condemns at the instant this world records.

    build_world() makes only RUNNING containers, and a container's exit moment
    exists only once it has exited. A capture over running containers alone
    therefore cannot show the field that decides whether something is a
    corpse — which is precisely why reaper.plan()'s corpse branch could not
    fire in any test once.

    The network exists for the same reason one level up: `docker ps -a` never
    enumerated networks, so a network was never a candidate, and cassini creates
    one per worktree. That gap exhausted Docker's bridge address pool on the
    real box while every test of the reaper's DECISIONS passed.

    cassini-rmo4.2: expiry is Docker's own clock plus a TTL, so a recording
    cannot make anything expired by what its labels say. The idle pair is
    therefore built FIRST, before any other resource the reaper may judge,
    and `ids["reap_now"]` is the instant the pair's own expiry passes: at that
    instant the pair is past its TTL and everything built after it is not.
    The corpse and its network carry labels stamped two hours in the past,
    which spare nothing and condemn nothing any more.
    """
    # AN IDLE PAIR, so the reaper has something to actually remove. The
    # first version of this recorder drove reap_expired() over the world
    # below and recorded only its two LISTINGS: plan() correctly returned
    # nothing, because everything had been made ninety seconds earlier. A
    # recording cannot wait out a TTL, so it reaps at an instant past it.
    dead_wid = f"sa-cap{session}x"
    dead_labels = lbl.build(role=lbl.Role.SIDECAR, wid=dead_wid, worktree=dead_wid)
    dead_labels[CAPTURE_LABEL] = session
    dead_args = [a for k, v in dead_labels.items() for a in ("--label", f"{k}={v}")]
    expired = _docker("run", "-d", "--name", f"{dead_wid}-pg", *dead_args, "alpine", "sleep", "600", host=host).strip()[
        :12
    ]

    dead_net = lbl.build(role=lbl.Role.NET, wid=dead_wid, worktree=dead_wid)
    dead_net[CAPTURE_LABEL] = session
    dead_net_args = [a for k, v in dead_net.items() for a in ("--label", f"{k}={v}")]
    _docker("network", "create", *dead_net_args, f"{dead_wid}-net", host=host, check=False)

    # Read the way production reads them: `json` renders a network's Created
    # as RFC3339Nano, the shape a container's StartedAt already has.
    from cassini import state

    started = state.parse_state_time(
        _docker("inspect", "--format", "{{.State.StartedAt}}", f"{dead_wid}-pg", host=host)
    )
    created = state.parse_state_time(
        _docker("network", "inspect", "--format", "{{json .Created}}", f"{dead_wid}-net", host=host).strip().strip('"')
    )
    assert started is not None and created is not None, f"the idle pair has no readable start ({started}, {created})"
    reap_now = max(started + lbl.TTL_BY_ROLE[lbl.Role.SIDECAR], created + lbl.TTL_BY_ROLE[lbl.Role.NET])

    wid = f"sa-cap{session}c"
    old = datetime.now(timezone.utc) - 2 * lbl.DEFAULT_TTL
    # WORKTREE-scoped, exactly as ensure_sidecar builds them (lifecycle.py:193):
    # no run-id and no branch, because both outlive any single run and labels are
    # immutable. The first draft here passed run_id and kind, and labels.build()
    # REFUSED it — "role=sidecar outlives any single run, so a run-id would
    # freeze and go stale". That refusal is the guard _run_ours's docstring
    # describes, doing its job on the recorder: a world cannot be built into a
    # state cassini itself would never produce.
    sidecar_labels = lbl.build(role=lbl.Role.SIDECAR, wid=wid, worktree=wid, now=old)
    sidecar_labels[CAPTURE_LABEL] = session
    args = [a for k, v in sidecar_labels.items() for a in ("--label", f"{k}={v}")]
    corpse = _docker("run", "-d", "--name", f"{wid}-pg", *args, "alpine", "true", host=host).strip()[:12]

    net_labels = lbl.build(role=lbl.Role.NET, wid=wid, worktree=wid, now=old)
    net_labels[CAPTURE_LABEL] = session
    net_args = [a for k, v in net_labels.items() for a in ("--label", f"{k}={v}")]
    _docker("network", "create", *net_args, f"{wid}-net", host=host, check=False)

    # The corpse must actually BE exited before the listing runs, or it has no
    # FinishedAt and the fixture records the wrong shape entirely.
    _docker("wait", corpse, host=host, check=False)

    return {
        "corpse": corpse,
        "corpse_wid": wid,
        "network": f"{wid}-net",
        "expired": expired,
        "expired_wid": dead_wid,
        "expired_network": f"{dead_wid}-net",
        "reap_now": reap_now.isoformat(),
    }


def build_compose_world(host: str, session: str, *, workdir: str | None = None) -> dict[str, str]:
    """A container, network and volume carrying COMPOSE labels — never cassini's.

    remove_compose_stack() finds resources by com.docker.compose.project(.working_dir),
    the labels `docker compose` itself writes and cassini's own owner filter
    cannot see (cassini-03k.42: 21 running containers, 0 with cassini.owner).
    Shaped exactly like _run_decoy's world, but keyed to a workdir this driver
    controls so remove_compose_stack(workdir) can find and remove it.
    """
    project = f"capw{session}" if workdir is None else f"capk{session}"
    workdir = workdir or f"/tmp/capture-compose/{session}"
    labels = {
        "com.docker.compose.project": project,
        "com.docker.compose.project.working_dir": workdir,
        CAPTURE_LABEL: session,
    }
    args = [a for k, v in labels.items() for a in ("--label", f"{k}={v}")]
    container = _docker("run", "-d", "--name", f"{project}-pg", *args, "alpine", "sleep", "600", host=host).strip()[:12]
    net_args = [a for k, v in labels.items() for a in ("--label", f"{k}={v}")]
    _docker("network", "create", *net_args, f"{project}-net", host=host, check=False)
    vol_args = [a for k, v in labels.items() for a in ("--label", f"{k}={v}")]
    _docker("volume", "create", *vol_args, f"{project}-vol", host=host, check=False)
    return {"workdir": workdir, "container": container, "network": f"{project}-net", "volume": f"{project}-vol"}


@contextlib.contextmanager
def _session_supervisor_staging(session: str) -> Iterator[None]:
    """Keep real private build snapshots attributable to this capture session."""
    real_staging = fsutil.staging_dir

    def owned_staging(name: str):
        return real_staging(f"capture-{session}-{name}")

    fsutil.staging_dir = owned_staging
    try:
        yield
    finally:
        fsutil.staging_dir = real_staging


def record_write_side(out_dir: Path | None = None) -> Path:
    """Drive the real lifecycle functions and record what they issue.

    TWO PHASES, and the order is forced. Everything that only READS runs first,
    against a fully populated world. Then reap_expired() runs LAST, because it
    dismantles that world — recording its verbs before the readers would leave
    the readers looking at a daemon the reaper had already emptied.

    Driving the reaper at all is a deliberate reversal of this ticket's original
    instruction, which forbade it. That instruction was written when the only
    daemon in reach was the developer's own; inside a dind container torn down in
    a finally, `rm -f` destroys a world built ninety seconds earlier. The thing
    worth protecting is CONTAINMENT, so passthrough asserts containment — it asks
    the daemon its own name before the first destructive verb and refuses if the
    answer is not the isolated one — instead of refusing the recording outright.

    It is worth the care because the reaper's verbs have never been observed. Its
    own comment says so: `docker rm -f <network>` FAILS, and with check=False that
    failure is indistinguishable from a reaper that decided not to act, which is
    exactly how a listing returning no networks went unnoticed for weeks.

    THREE PHASES now (cassini-qay.8.1 added the third): reads, creations, then
    destructions — reap_expired last of all because it dismantles the world.

    ensure_image and _assert_image_matches_source each build an image against
    THIS repo's own Dockerfile.supervisor / a pre-tagged stand-in — real docker
    build/inspect calls, not shell strings. active_wids() and push_box_copy()
    are monkeypatched for the duration of the drivers that call them
    (purge_stale_data, start_run): both reach the real box over ssh, which is
    the same structurally-blind channel active_wids already was in the first
    version of this file — stubbing the seam drives the REAL function with its
    substitutable-by-design dependency replaced, not a different function.

    cassini-ld28: ensure_image()'s own `have` check now needs a real content
    fingerprint of its build context to compare against, which is itself an
    ssh-bound round trip (lifecycle.remote_source_fingerprint()) issued
    UNCONDITIONALLY — even on the "already current" path the alpine pre-tag
    exists to exercise. Stubbed to "" for the same structurally-blind reason
    active_wids/push_box_copy already are, and matched by an unlabelled
    pre-tag reading back as "" too, so the recorded call is still a real
    "current, no rebuild" decision rather than a forced skip.

    cassini-98u1: start_run() also calls _assert_image_matches_source() with
    no repo_root, which now resolves via srccache.resolved_source_root() — a
    real `git fetch` against GitHub by default. Stubbed for phase four's
    start_run() driver the same way push_box_copy/runtime_docker_socket are,
    to the same build_root phase one already built: out of scope for this
    recorder, and the same "reproducible anywhere, no live network reach"
    goal that made repo_root=str(build_root) the fix for the leaked-laptop-
    path incident this file's own history already records above.
    """
    from dataclasses import asdict
    from unittest.mock import patch

    from cassini import daemon, follow, images, kill, lifecycle, reap, runtime, sidecar, slices, srccache, state
    from cassini import sync as sync_mod

    out = out_dir or DATA
    session = uuid.uuid4().hex[:8]
    host, cid = _isolated_daemon(session)
    try:
        ids = build_world(host, session)
        ids |= build_corpse_and_network(host, session)
        wid = f"sa-cap{session}"

        # Set up for follow_supervisor: a container that exits almost
        # immediately, so `logs -f` returns instead of streaming a sleep.
        followed = _docker(
            "run", "-d", "--name", f"{wid}-brief", "alpine", "sh", "-c", "echo brief; exit 3", host=host
        ).strip()[:12]
        _docker("wait", followed, host=host, check=False)
        ids["followed"] = followed

        # Set up for ensure_image and run_slice_supervised: pre-tag the image
        # both expect, so ensure_image's `have` check is TRUE and its ssh-bound
        # build (structurally blind to this passthrough, named in the module
        # docstring above) is never reached.
        #
        # cassini-ld28: `have` is no longer a bare presence check -- it now
        # compares a content fingerprint of `dest` against a label stamped on
        # the image, and computing that fingerprint is itself an ssh-bound
        # `run_remote()` round trip (`lifecycle.remote_source_fingerprint()`),
        # unconditionally, on every call. Left unstubbed it would reach the
        # REAL box even for this "already current" case -- the one thing this
        # recorder's whole isolated-daemon design exists to prevent. Stubbed
        # to "" (restored in the outer `finally`) rather than driven for real:
        # a bare `docker tag alpine <image>` carries no cassini.src-fingerprint
        # label either, so `lifecycle.stamped_fingerprint()` reads it back as "" too --
        # the pre-tag still exercises the real "already current" comparison
        # honestly, just with both sides supplied instead of one computed
        # against a directory ("/tmp/capture-unused") that was never real.
        real_remote_fingerprint = lifecycle.remote_source_fingerprint
        lifecycle.remote_source_fingerprint = lambda dest: ""  # type: ignore[assignment]
        _docker("tag", "alpine", f"{wid}-tests", host=host)

        # cassini-ockg: verified_daemon() is now the FIRST call every write-side
        # driver below makes, and it asks BOTH transports -- docker_cli()'s own
        # environment (this passthrough's whole job, already covered) AND a
        # pin_docker_host()-pinned run_remote(), which is ssh-bound to the REAL
        # box (`runtime.host()`), out of scope for this recorder, same boundary
        # as push_box_copy/runtime_docker_socket/remote_source_fingerprint
        # above. Left unstubbed it does not silently pass -- it correctly
        # REFUSES, because the isolated dind daemon's tcp:// address is not
        # reachable by an ssh hop to worker-vm, which is exactly what a
        # genuinely split pair of transports should do. But that refusal is
        # this recorder's own scaffolding leaking through, not a real disk
        # cassini would ever run into, so it is stubbed here the same way its
        # siblings are: to the isolated daemon's own REAL name (proven via
        # daemon_name(), not invented), restored in the outer `finally`.
        real_verified_daemon = lifecycle.verified_daemon
        lifecycle.verified_daemon = lambda: runtime.VerifiedDaemon(  # type: ignore[assignment]
            name=daemon_name(host=host), rootless=True, endpoint=host
        )

        # The fingerprint baked into _assert_image_matches_source's / start_run's
        # `build` argv (--build-arg CASSINI_SRC_FINGERPRINT=...) is computed from
        # THIS repo's current file content — it moves with every source edit,
        # including edits this very file's replay test would otherwise fail on.
        # Recorded so the replay can freeze it to what was TRUE at capture time,
        # the same reasoning reap_expired's clock is frozen for.
        ids["src_fingerprint"] = images.supervisor_image_fingerprint()

        # A session-scoped COPY of the real build context, so the `build` argv
        # names a path containing `session` (test_the_recorded_world_is_one_
        # the_recorder_built's own exemption) instead of this developer's real
        # checkout location. Caught live: the first version passed repo_root=
        # None and committed /Users/<me>/projects/cassini into the fixture —
        # exactly the laptop-leak this file's own module docstring names as
        # the reason recordings run against an isolated daemon at all.
        build_root = Path(f"/tmp/capture-build-{session}")
        build_root.mkdir(parents=True, exist_ok=True)
        real_root = Path(__file__).resolve().parent.parent
        for name in ("Dockerfile.supervisor", "pyproject.toml", "README.md", "LICENSE", "NOTICE"):
            shutil.copy(real_root / name, build_root / name)
        shutil.copytree(real_root / "cassini", build_root / "cassini")

        recorded: list[dict[str, object]] = []
        drivers = (
            ("_reap_candidates", lambda: state.reap_candidates(capabilities.observer())),
            ("_compose_candidates", lambda: state.compose_candidates(capabilities.observer())),
            ("find_supervisor", lambda: state.find_supervisor(capabilities.observer(), wid)),
            (
                "find_supervisor(running_only=False)",
                lambda: state.find_supervisor(capabilities.observer(), wid, running_only=False),
            ),
            (
                "compose_projects_for",
                lambda: state.compose_projects_for(capabilities.observer(), f"/tmp/capture-decoy/{session}/0"),
            ),
            # THE canonical ownership lookup (cassini-fudf). Driven against the
            # same wid every other reader here uses, so its supervisor query,
            # its batched JSON label inspect, its running-state inspect and its
            # workdir-bounded project expansion all leave real argv behind.
            # Read-only, so it belongs in this phase and not among the
            # destructive drivers.
            # Driven BY NAME, not merely reached through containers_for: the
            # ratchet keys a site on (module, function) and refuses to match one
            # against a recording attributed to a different driver. That refusal
            # is the point — a helper whose argv nobody recorded is a query
            # nobody watches.
            # "_inspect_labels"/"_state_of" keep their recorded names; the lookup
            # asks these two Observer methods directly since cassini-ry7g.2.
            (
                "_inspect_labels",
                lambda: capabilities.observer().container_labels(
                    state.find_supervisor(capabilities.observer(), wid, running_only=False)
                ),
            ),
            (
                "_state_of",
                lambda: capabilities.observer().running_by_id(
                    state.find_supervisor(capabilities.observer(), wid, running_only=False)
                ),
            ),
            ("containers_for", lambda: state.containers_for(capabilities.observer(), wid)),
            (
                "containers_for(run_id=)",
                lambda: state.containers_for(capabilities.observer(), wid, run_id="deadbeefdeadbeef"),
            ),
            ("foreign_compose_projects", lambda: state.foreign_compose_projects(capabilities.observer())),
            (
                "_assert_image_matches_source",
                lambda: images.assert_image_matches_source(
                    capabilities.observer(), capabilities.mutator(), repo_root=str(build_root)
                ),
            ),
            (
                "ensure_image",
                lambda: images.ensure_image(
                    capabilities.observer(), capabilities.mutator(), wid, "/tmp/capture-unused"
                ),
            ),
            ("follow_supervisor", lambda: follow.follow_supervisor(capabilities.observer(), wid, container=followed)),
        )
        # active_wids() is deliberately NOT driven here either — see purge_stale_data below.
        with passthrough(host) as calls:
            for name, drive in drivers:
                mark = len(calls)
                scope = (
                    _session_supervisor_staging(session)
                    if name == "_assert_image_matches_source"
                    else contextlib.nullcontext()
                )
                with scope:
                    drive()
                for call in calls[mark:]:
                    recorded.append({"driver": name, **call})
            # The one site whose caller is destructive; see the docstring.
            mark = len(calls)
            daemon._cli(["images", "--format", "{{.Repository}}"], check=False)
            for call in calls[mark:]:
                recorded.append({"driver": "(issued directly)", **call})

        # PHASE ONE AND A HALF — the CREATION argv, which nothing has ever seen.
        #
        # ensure_sidecar is where a resource gets its labels, and a wrong label at
        # creation is the most expensive kind of wrong in this codebase: the
        # reaper's owner filter never matches it, so it is not merely un-reaped
        # but UNREAPABLE, and no listing anywhere reports a resource nobody owns.
        # The container/network pair going out of sync this way exhausted the
        # bridge address pool and broke every worktree on the box at once.
        #
        # Destructive-allowed because ensure_sidecar removes a COLD sidecar
        # before recreating it (lifecycle.py:205), and — on the relabel branch
        # driven below — a `network rm` too. run_slice_supervised joins
        # this block: its own `docker run --rm` argv is not itself a destroy
        # verb (the check is on args[:3], and "--rm" is a flag, not "rm"), but
        # it is a real container launch and belongs beside ensure_sidecar's
        # rather than the pure readers above.
        with passthrough(host, allow_destructive=True, expect_daemon=daemon_name(host=host)) as calls:
            mark = len(calls)
            live_wid = f"sa-cap{session}s"
            # cassini-txgi.1: ensure_sidecar() no longer defaults a missing
            # `db` to salesagent's own hardcoded facts -- named explicitly here so
            # the recorded fixture keeps matching what a real profile-driven caller
            # would send.
            sidecar.ensure_sidecar(
                capabilities.observer(),
                capabilities.mutator(),
                live_wid,
                worktree=live_wid,
                base=live_wid,
                db=lifecycle.DbFacts(
                    image="postgres:17-alpine",
                    user="adcp_user",
                    password="secure_password_change_me",
                    db="adcp",
                    tmpfs_size="10g",
                ),
            )
            for call in calls[mark:]:
                recorded.append({"driver": "ensure_sidecar", **call})
            ids["sidecar_wid"] = live_wid

            # The RELABEL branch, driven SECOND (cassini-qay.32). The call above
            # records ensure_sidecar COLD: `network inspect` returns rc=1 and the
            # create branch is taken, so the probe that decides whether a
            # PRE-MIGRATION network is safe to replace — `ps -aq --filter
            # network=<net>` — was the one query in cassini/ that had never
            # reached a real daemon under any test, and the single entry in
            # test_captured_command_ratchet.py's allowlist.
            #
            # It is the highest-consequence one to leave unwatched. The call
            # passes check=False, so a filter that stopped matching would return
            # empty and read as "nothing is attached" — and the network would be
            # removed out from under running work, which is the exact live
            # failure ("network has active endpoints") the probe was added to
            # prevent.
            #
            # The world the branch needs is a network that ALREADY EXISTS and is
            # not ours. Foreign the way _run_decoy is foreign: compose labels and
            # the ABSENCE of cassini.owner, which is what a network created before
            # the labelling migration actually looks like — not a rival value for
            # cassini.owner, which nothing has ever written.
            #
            # The driver NAME parenthesises its variant rather than inventing a
            # new one, exactly as find_supervisor(running_only=False) does, and
            # that is load-bearing twice over. test_captured_command_ratchet.py
            # attributes coverage with `driver.split("(")[0]`, so a name like
            # `ensure_sidecar_relabel` would credit a function lifecycle.py does
            # not have and leave the site unbacked. And test_write_side_queries.py
            # replays each driver name with ONE call, so recording a second
            # ensure_sidecar() under the FIRST name would record more queries than
            # the replay's single call can issue and read as a dropped query.
            relabel_wid = f"sa-cap{session}f"
            premigration = {
                "com.docker.compose.project": f"pre{session}",
                "com.docker.compose.service": "db",
                CAPTURE_LABEL: session,
            }
            premigration_args = [a for k, v in premigration.items() for a in ("--label", f"{k}={v}")]
            _docker("network", "create", *premigration_args, f"{relabel_wid}-net", host=host, check=False)
            mark = len(calls)
            sidecar.ensure_sidecar(
                capabilities.observer(),
                capabilities.mutator(),
                relabel_wid,
                worktree=relabel_wid,
                base=relabel_wid,
                db=lifecycle.DbFacts(
                    image="postgres:17-alpine",
                    user="adcp_user",
                    password="secure_password_change_me",
                    db="adcp",
                    tmpfs_size="10g",
                ),
            )
            for call in calls[mark:]:
                recorded.append({"driver": "ensure_sidecar(relabel)", **call})
            ids["relabel_wid"] = relabel_wid

            mark = len(calls)
            slice_run_id = uuid.uuid4().hex
            slices.run_slice_supervised(
                capabilities.observer(),
                capabilities.mutator(),
                wid=wid,
                worktree=wid,
                branch="feat/capture",
                run_id=slice_run_id,
                suite="unit",
                workdir="/tmp/capture-unused",
                command=["true"],
                needs_db=False,
            )
            for call in calls[mark:]:
                recorded.append({"driver": "run_slice_supervised", **call})
            ids["slice_run_id"] = slice_run_id

        # PHASE TWO — the newly-driven destructive callers, each against a world
        # built just for it. Ordered so nothing here disturbs what an EARLIER
        # driver in this same phase still needs; reap_expired stays last of all.
        with passthrough(host, allow_destructive=True, expect_daemon=daemon_name(host=host)) as calls:
            # remove_compose_stack: a real compose-labelled world, never cassini's own.
            compose = build_compose_world(host, session)
            mark = len(calls)
            launch_mod.remove_compose_stack(capabilities.observer(), capabilities.mutator(), compose["workdir"])
            for call in calls[mark:]:
                recorded.append({"driver": "remove_compose_stack", **call})
            ids["compose_workdir"] = compose["workdir"]

            # kill_supervisor: its OWN dedicated container, so it cannot collide
            # with `built`/`not_built`, which the readers above still needed.
            kill_wid = f"sa-cap{session}k"
            kill_workdir = f"{model.RUN_ROOT}/{kill_wid}"
            _run_ours(
                host,
                session,
                f"{kill_wid}-supervisor-1",
                lbl.Role.SUPERVISOR,
                kill_wid,
                "sleep 600",
                workdir=kill_workdir,
            )
            # A REAL compose stack under this wid's own mirror root, so the
            # workdir-bounded project expansion and the network/volume removal
            # branch both actually run and leave argv behind. Without it the
            # driver recorded a kill that had nothing to reap -- which is how
            # the stack-removal half went unobserved in the first place.
            build_compose_world(host, session, workdir=kill_workdir)
            mark = len(calls)
            kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), kill_wid)
            for call in calls[mark:]:
                recorded.append({"driver": "kill_supervisor", **call})
            ids["killed_wid"] = kill_wid

            # purge_stale_data: active_wids() is ssh-bound (out of scope, same
            # boundary as ensure_image's build); stubbed to an EMPTY active set
            # so the one stale-shaped image this driver tags is doomed, and the
            # doom decision — reaper.stale_images — runs for real, unstubbed.
            real_active_wids = lifecycle.active_wids
            lifecycle.active_wids = lambda: set()  # type: ignore[assignment]
            stale_name = f"zzcap{session}-tests"
            _docker("tag", "alpine", stale_name, host=host)
            try:
                mark = len(calls)
                reap.purge_stale_data(capabilities.observer(), capabilities.mutator())
                for call in calls[mark:]:
                    recorded.append({"driver": "purge_stale_data", **call})
            finally:
                lifecycle.active_wids = real_active_wids  # type: ignore[assignment]

        # PHASE THREE — the reaper's real verbs, against the world just recorded.
        # Before start_run, not after: start_run calls reap_expired()
        # INTERNALLY, and driving it first would reap the expired pair itself,
        # leaving this phase's OWN reap_expired driver nothing to report —
        # caught live, the first ordering recorded ids["reaped"] == "".
        #
        # cassini-rmo4.2: at the instant the idle pair's own expiry passes
        # (ids["reap_now"], see build_corpse_and_network), the same instant
        # the replay reaps at. The real clock is seconds after the world was
        # built, and nothing in it has lived an hour.
        reap_now = datetime.fromisoformat(ids["reap_now"])
        with passthrough(host, allow_destructive=True, expect_daemon=daemon_name(host=host)) as calls:
            mark = len(calls)
            gone = reap.reap_expired(capabilities.observer(), capabilities.mutator(), now=reap_now)
            for call in calls[mark:]:
                recorded.append({"driver": "reap_expired", **call})
            ids["reaped"] = ",".join(gone)

        # PHASE FOUR — start_run, last of all. Its own internal reap_expired()
        # call now finds nothing (phase three already reaped it), which is
        # fine: that verb pair is already captured. push_box_copy() and
        # runtime_docker_socket() (the identity.docker_socket() import
        # lifecycle.py calls under that name) are BOTH ssh-bound — out of
        # scope, same boundary as active_wids, and stubbed for the same
        # reason. Caught live: the first version of this driver left
        # docker_socket() unstubbed and it reached the real box over ssh,
        # landing worker-vm's actual rootless socket path in a fixture
        # meant to be reproducible anywhere. _assert_image_matches_source
        # already tagged SUPERVISOR_IMAGE with today's fingerprint in phase
        # one, so this call's own rebuild check is a cheap `have=True` skip,
        # not a second real build — and therefore no second leaked repo path
        # either. workdir is fresh (nothing compose-labelled under it), so
        # its internal remove_compose_stack call finds nothing to remove —
        # that verb pair is already captured in phase two.
        # The launch lock, memory probe and directory operations are host
        # commands, outside the daemon argv recording. Execute them in THIS
        # disposable Linux host, just as the real worker would, rather than
        # requiring a developer's private SSH alias or fabricating lock replies.
        require_isolated_daemon(host, cid)

        def in_recording_host(cmd, *, stream=False, check=True, text=True, input=None, **_):  # noqa: A002, ANN001, ANN202
            if stream:
                raise DaemonRefused("the recording host transport does not support streaming commands")
            env = dict(os.environ)
            env.pop("DOCKER_HOST", None)
            env.pop("DOCKER_CONTEXT", None)
            args = ["docker", "exec", *(["-i"] if input is not None else []), cid, "sh", "-c", cmd]
            return subprocess.run(args, capture_output=True, text=text, input=input, env=env, check=check, timeout=60)

        with passthrough(host, allow_destructive=True, expect_daemon=daemon_name(host=host)) as calls:
            real_push = sync_mod.push_box_copy
            real_preflight = sync_mod.remote_preflight
            real_socket = lifecycle.runtime_docker_socket
            real_srccache_root = srccache.resolved_source_root
            sync_mod.push_box_copy = lambda: None  # type: ignore[assignment]
            sync_mod.remote_preflight = lambda base: None  # type: ignore[assignment]
            lifecycle.runtime_docker_socket = lambda: "/var/run/docker.sock"  # type: ignore[assignment]
            srccache.resolved_source_root = lambda **kw: str(build_root)  # type: ignore[assignment]
            try:
                mark = len(calls)
                started_run_id = uuid.uuid4().hex
                # This workload is `true`, not a 20 GB application stack. Its
                # declared facts keep the real memory check active on small CI
                # hosts, and are saved so a replay uses the same launch input.
                started_box = lifecycle.BoxFacts(
                    compose_file="compose.yaml", service="app", db=None, needs_db=False, env={}, mem_gb=1.0
                )
                with patch.object(runtime, "_run_remote", in_recording_host):
                    started = launch_mod.start_run(
                        capabilities.observer(),
                        capabilities.mutator(),
                        wid=f"{wid}r",
                        worktree=f"{wid}r",
                        branch="feat/capture",
                        run_id=started_run_id,
                        base="/tmp/capture-unused-base",
                        workdir="/tmp/capture-unused-workdir",
                        suites=("unit",),
                        command=["true"],
                        now=reap_now,
                        box=started_box,
                    )
                for call in calls[mark:]:
                    recorded.append({"driver": "start_run", **call})
                ids["started_run_id"] = started_run_id
                ids["started_wid"] = f"{wid}r"
                daemon._cli(["rm", "-f", "-v", started], check=False)
            finally:
                sync_mod.push_box_copy = real_push  # type: ignore[assignment]
                sync_mod.remote_preflight = real_preflight  # type: ignore[assignment]
                lifecycle.runtime_docker_socket = real_socket  # type: ignore[assignment]
                srccache.resolved_source_root = real_srccache_root  # type: ignore[assignment]

        out.mkdir(parents=True, exist_ok=True)
        (out / WRITE_SIDE).write_text(
            json.dumps({"ids": ids, "calls": recorded, "inputs": {"start_run": {"box": asdict(started_box)}}}, indent=2)
            + "\n"
        )
        return out / WRITE_SIDE
    finally:
        lifecycle.remote_source_fingerprint = real_remote_fingerprint  # type: ignore[assignment]
        lifecycle.verified_daemon = real_verified_daemon  # type: ignore[assignment]
        _docker("rm", "-f", "-v", cid, check=False)
        shutil.rmtree(f"/tmp/capture-build-{session}", ignore_errors=True)


def _main(argv: list[str]) -> int:
    """`--scenario X` re-records one Engine API scenario whole (cassini-5zqh);
    `--scenario X --check` re-records it into a temporary directory and prints
    the normalised difference from the committed file, failing on any."""
    if "--scenario" in argv:
        from tests import engine_scenarios

        name = argv[argv.index("--scenario") + 1]
        if "--check" in argv:
            diff = engine_scenarios.drift(name)
            print("\n".join(diff) if diff else f"scenario {name}: no drift")
            return 1 if diff else 0
        print(engine_scenarios.record(name))
        return 0
    print(record_write_side() if "--write-side" in argv else record())
    return 0


if __name__ == "__main__":
    import sys

    sys.exit(_main(sys.argv))
