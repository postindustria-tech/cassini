"""Launching a run: what it reads, what it removes, what it starts (cassini-ry7g.2).

`main.py`'s `run` and `test` call `launch()`, THE way remote work starts. It
verifies the daemon, makes the supervisor image current (`images.py`), reaps,
clears what a previous run of the worktree left, and starts the supervisor.

## Why the launch is not in lifecycle.py

A launch reads after it writes: the reap removes, and only then is the
worktree's ownership looked up, the previous runs' leftovers listed and its
compose stack's projects, containers, networks and volumes read, each before
its own removal. `lifecycle.py` receives a mutator and no observer
(docs/architecture/daemon-boundary.md, design step 4), so a read that has to
come after a removal cannot happen there.

So this module sequences. Every read is `state.py`'s, `images.py`'s or an
`Observer` method's, through the `daemon.Observer` it is handed; every decision
and every write is `lifecycle.py`'s (`prepare_launch`, `launch_locks`,
`running_full_run`, `remove_previous_runs`, `remove_project_containers`,
`remove_networks`, `remove_volumes`, `supervisor_spec`), through the
`daemon.Mutator` it is handed, except the supervisor's own create, which is
the one `Mutator` call that starts work. The same split as `kill.py`.
"""

from __future__ import annotations

import sys
import uuid
from datetime import datetime

from cassini import daemon, images, launchstamp, lifecycle, reap, state
from cassini import labels as lbl
from cassini.runtime import host


def launch(
    observer: daemon.Observer,
    mutator: daemon.Mutator,
    *,
    kind: lbl.Kind,
    wid: str,
    worktree: str,
    branch: str | None,
    base: str,
    workdir: str,
    suites: tuple[str, ...],
    command: list[str],
    max_parallel: int = lifecycle.DEFAULT_MAX_PARALLEL,
    box: lifecycle.BoxFacts | None = None,
    required_services: tuple[str, ...] = (),
    provisioning_services: tuple[str, ...] = (),
    forward: dict[str, str] | None = None,
    run_id: str | None = None,
    machine_max_runs: int | None = None,
    idle_timeout_minutes: int | None = None,
    project: str | None = None,
    billing_identity: str | None = None,
) -> lifecycle.Launched:
    """THE way remote work starts. There is deliberately no other.

    `run` and `test` differ in the COMMAND they pass and nothing else. They used
    to be separate paths — start_run built a supervisor that acquired a slot,
    run_slice built a bare container that did not — and the difference was
    invisible until someone asked why the display treated them differently.

    That was never a display bug. `cassini test` ran regardless of how many full
    runs were in flight, because `slots.acquire` existed only inside the
    supervisor: the box's concurrency policy did not apply to half the ways of
    putting work on it.

    Testing for that is the wrong instrument. Two entry points with different
    guarantees will drift again the moment someone adds a third, and no test
    suite enumerates the paths nobody has written yet. So there is one function,
    and everything it guarantees — a labelled supervisor, a held slot, a stamped
    expiry, a manifest, a recorded exit code — is guaranteed by construction
    rather than by remembering.

    Only `daemon.Mutator` creates containers (ruff refuses `daemon._cli`
    anywhere else), and tests/test_one_way_in.py pins that nothing reaches
    past this function to start one.

    Being the one way in is also why the last-launch-host stamp is taken HERE
    (cassini-dche) rather than at each caller's banner: a fourth entry point
    added tomorrow inherits it, where three hand-copied `launchstamp.record()`
    calls would inherit only the first three. Stamped AFTER `start_run()`
    returns, never before — a launch that failed put work on no box at all,
    and remembering a host for it would make `cassini status` warn about a
    machine nothing ever ran on.

    RETURNS the run id beside the name (cassini-c5h1). Minting it here and
    discarding it left every caller without a name for its own run, so
    `cassini test` had nothing to reconcile against and reached for the
    latest-run poll instead -- see `Launched` for why that is the wrong answer
    whenever a slice and a full run share a worktree.

    `run_id` is the id `cassini run` reserved the run's slot on the box
    under, before it synced (cassini-9rx5.43): the supervisor adopts the
    reservation that names it. Minted here when the caller reserved nothing.

    `machine_max_runs` is how many runs the machine `cassini run` placed this
    one on takes at once (cassini-2i57.22), or the fleet machine its caller
    pinned it to (cassini-2i57.59): its supervisor takes its slot against
    that limit, as its reservation was admitted. None for a run pinned to
    any other host: the box's cap decides.

    `idle_timeout_minutes` is the run's project's idle timeout (profile
    `idle_timeout_minutes`, cassini-2i57.62), stamped on its supervisor for
    the fleet's controller to read. None: the project set none.
    """
    run_id = run_id or uuid.uuid4().hex
    name = start_run(
        observer,
        mutator,
        wid=wid,
        worktree=worktree,
        branch=branch,
        run_id=run_id,
        base=base,
        workdir=workdir,
        suites=suites,
        command=command,
        max_parallel=max_parallel,
        kind=kind,
        box=box,
        required_services=required_services,
        provisioning_services=provisioning_services,
        forward=forward,
        machine_max_runs=machine_max_runs,
        idle_timeout_minutes=idle_timeout_minutes,
        project=project,
        billing_identity=billing_identity,
    )
    launchstamp.record(wid, host(), run_id=run_id, full_run=kind is lbl.Kind.RUN)
    return lifecycle.Launched(name=name, run_id=run_id)


def start_run(
    observer: daemon.Observer,
    mutator: daemon.Mutator,
    *,
    wid: str,
    worktree: str,
    branch: str | None,
    run_id: str,
    base: str,
    workdir: str,
    suites: tuple[str, ...],
    command: list[str],
    max_parallel: int = lifecycle.DEFAULT_MAX_PARALLEL,
    forward: dict[str, str] | None = None,
    kind: lbl.Kind = lbl.Kind.RUN,
    box: lifecycle.BoxFacts | None = None,
    required_services: tuple[str, ...] = (),
    provisioning_services: tuple[str, ...] = (),
    now: datetime | None = None,
    machine_max_runs: int | None = None,
    idle_timeout_minutes: int | None = None,
    project: str | None = None,
    billing_identity: str | None = None,
) -> str:
    """Launch a run as a detached, labelled supervisor container. Returns its name.

    Replaces `setsid bash` on the box. The difference is not tidiness: a
    process tree is invisible to anything but `pgrep` on that machine, which is
    why liveness needed four hand-synchronised definitions. A container is
    visible to the daemon, so the monitor, the ATTACH check and the reaper all
    read the same fact.

    The supervisor's expiry is deliberately longer than the work it launches.
    It waits for a slot and may build an image before any work starts, and that
    dead time is exactly what the reaper's clock must exclude — measuring from
    container start is what made the old '>1h = orphan' rule reap live runs
    mid-suite.

    cassini-ockg: THE write-side entry point (per this function's own "there
    is deliberately no other" invariant), so the handshake happens FIRST,
    before anything below touches the box — `images.assert_image_matches_source()`,
    `push_box_copy()`'s rsync --delete, and every reap/removal this function
    performs at clean-at-start all inherit one verified identity rather than
    each independently trusting the address it was handed. The verified
    daemon's own NAME is threaded into the supervisor's environment below
    (`CASSINI_EXPECTED_DAEMON`) so the container this launches verifies
    against the SAME identity at its own first daemon-touching call, instead
    of forming a fresh, independently-agreeing-with-itself opinion from
    inside the box (cassini-qay.24.3's shape, one hop further down).

    `now` rides straight to the reap's observation below
    (None -> real wall-clock time, unchanged production behavior) — the SAME
    shape `state.observe_reap()`/`state.reap_candidates()`/`reaper.plan()` use
    (cassini-ay66). Before this parameter existed, this function had no seam
    to receive one at all, so any caller of `start_run()` — including a
    replay test — got the real clock unconditionally for the expiry check
    the reap performs below, with no way to freeze it to a fixture's
    own captured moment (cassini-5ffi).

    `machine_max_runs` (cassini-2i57.22) reaches the supervisor as
    `lifecycle.MACHINE_MAX_RUNS_ENV` in its container's environment, which
    `lifecycle.supervisor_spec()` alone sets: a value of that name in the
    caller's `forward` is dropped. `idle_timeout_minutes` (cassini-2i57.62)
    rides the supervisor's labels, as `launch()` says.
    """
    daemon_name = lifecycle.verified_daemon().name
    # cassini-unhj (identity roadmap step 4): the CONFIRMED DIGEST, not the
    # mutable SUPERVISOR_IMAGE tag, so a concurrent rebuild destroying that
    # tag cannot yank the image out from under this launch.
    image = images.assert_image_matches_source(observer, mutator)
    lifecycle.prepare_launch(base=base, kind=kind, box=box)

    # Clean-at-start, extended to the stack cassini does NOT create. A previous
    # run in this directory can have left five to seven compose containers
    # holding postgres and node servers; they carry no label of ours, so every
    # other cleanup path is blind to them. Doing it HERE rather than on exit is
    # the same reasoning as everything else in this module: an exit hook cannot
    # fire on SIGKILL, and the supervisor exiting cleanly already proved
    # insufficient — its stack outlived it.
    # Tuning variables the caller wants the suite to see (worker counts,
    # transport gating, tmpfs size). The old payload carried these to the box
    # base64-packed in its argv; when the payload went, the pack was still built
    # and nothing consumed it, so `BDD_XDIST_N=8` became silently inert. They
    # ride on the container now, which is where the suite reads them.
    for name in reap.reap_expired(observer, mutator, now=now):
        print(f"[cassini] reaped expired {name}", file=sys.stderr)

    with lifecycle.launch_locks(kind=kind, base=base, wid=wid):
        mine = state.containers_for(observer, wid)
        existing = lifecycle.running_full_run(mine, kind)
        if existing is not None:
            return existing
        lifecycle.remove_previous_runs(mutator, state.reap_candidates(observer), mine, wid=wid, run_id=run_id)
        for gone in remove_compose_stack(observer, mutator, workdir):
            # STDERR, not stdout. This function's stdout is a DATA channel — the
            # wrapper does `sup=$(cassini start-run ...)` and uses the result as a
            # container name. Diagnostics printed there get captured as the name,
            # which is exactly what happened: the banner showed
            # "docker logs -f [cassini] removed leftover adcp-test-53: 3 container(s)".
            print(f"[cassini] removed leftover {gone}", file=sys.stderr)
        spec = lifecycle.supervisor_spec(
            wid=wid,
            worktree=worktree,
            branch=branch,
            run_id=run_id,
            base=base,
            workdir=workdir,
            suites=suites,
            command=command,
            max_parallel=max_parallel,
            forward=forward or {},
            kind=kind,
            box=box,
            required_services=required_services,
            provisioning_services=provisioning_services,
            daemon_name=daemon_name,
            image=image,
            machine_max_runs=machine_max_runs,
            idle_timeout_minutes=idle_timeout_minutes,
            project=project,
            billing_identity=billing_identity,
        )
        mutator.run_supervisor(spec)
        return spec.name


def remove_compose_stack(observer: daemon.Observer, mutator: daemon.Mutator, workdir: str) -> list[str]:
    """Remove the app's compose stack for a run directory. Returns what went.

    The containers cassini creates are the cheap ones. The expensive ones —
    postgres, the proxy, the node servers, five to seven per run — are created
    by `docker compose` inside the run, so they carry compose's labels and none
    of ours. Measured on the box: 21 running containers, 0 with cassini.owner.
    Every cleanup path we had was blind to all of them.

    This is clean-at-start discipline, reading a label someone else writes. It
    is deliberately NOT a trap on exit: the supervisor exiting cleanly still
    left its five containers up, and `trap cleanup EXIT` cannot fire on SIGKILL
    anyway — the reason this system cleans at start in the first place.
    """
    removed: list[str] = []
    for project in state.compose_projects_for(observer, workdir):
        # Containers FIRST: the network cannot be removed while one is attached,
        # the same ordering the sidecar already depends on. BOTH terms: the
        # project name only FINDS candidates; the working_dir is what authorises
        # removing them. scripts/test-stack.sh exports
        # COMPOSE_PROJECT_NAME="adcp-test-$$", a PID from the supervisor
        # container's own namespace, so two of the box's concurrent runs can
        # both be adcp-test-30. Docker label filters are AND-ed and exact-match,
        # so this costs no extra round trip (cassini-fudf).
        ids = observer.every_labelled_id(
            [f"{lifecycle.COMPOSE_PROJECT}={project}", f"{lifecycle.COMPOSE_WORKDIR}={workdir}"]
        )
        if not ids:
            # Nothing of this project resolved inside the directory we were
            # asked about, so nothing here is ours to remove -- and in
            # particular its network and volume are not either.
            continue
        removed.append(lifecycle.remove_project_containers(mutator, ids, project=project, workdir=workdir))
        # Named individually rather than pruned: a prune is a blast radius
        # nobody can predict, and a leaked test database is exactly the kind
        # of thing worth naming as it goes.
        label = f"{lifecycle.COMPOSE_PROJECT}={project}"
        removed += [
            f"{project}: network {n}" for n in lifecycle.remove_networks(mutator, observer.labelled_networks(label))
        ]
        removed += [
            f"{project}: volume {v}" for v in lifecycle.remove_volumes(mutator, observer.labelled_volumes(label))
        ]
    return removed
