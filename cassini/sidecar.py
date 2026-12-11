"""A worktree's postgres sidecar and its network, made as one unit (cassini-ry7g.2).

A slice that needs a database (`slices.py`) and a full run that needs one
(`supervisor.run()`) call `ensure_sidecar()`. It reads the sidecar's and the
network's state, removes what has to go, and creates what is missing.

## Why this is not in lifecycle.py

The reads come between the writes, in an order learned the hard way: removing
a cold sidecar is what frees the network's last endpoint, so the network is
probed AFTER that removal, and whether anything is still attached to a
pre-migration network is asked only once its label says it is not ours.
`lifecycle.py` receives a mutator and no observer
(docs/architecture/daemon-boundary.md, design step 4), so a read that has to
come after a removal cannot happen there.

So this module sequences: every read through the `daemon.Observer` it is
handed (or `state.py`), and every decision and every write in `lifecycle.py`,
through the `daemon.Mutator` it is handed. The same split as `kill.py`.
"""

from __future__ import annotations

from cassini import daemon, lifecycle, runtime, slots, state
from cassini import labels as lbl


def ensure_sidecar(
    observer: daemon.Observer,
    mutator: daemon.Mutator,
    wid: str,
    *,
    worktree: str,
    base: str,
    db: lifecycle.DbFacts | None = None,
    publish: bool = False,
) -> str:
    """Create the postgres sidecar AND its network as ONE unit. Returns the net.

    `publish`, when True, additionally binds the sidecar's 5432 to a
    kernel-assigned loopback port (`-p 127.0.0.1::5432`) so a caller running
    OUTSIDE the bridge network — a full run's command, exec'd directly inside
    the host-networked supervisor (cassini-j4a4) — can still reach it via
    `localhost:<port>`, discovered afterward with
    `state.sidecar_published_port()`. Loopback-only and kernel-assigned on
    purpose: never reachable off-box, and two concurrent full runs for two
    worktrees on one box can never collide over a fixed port.

    False by default, and slices never pass it: publishing is new surface
    that nothing about a slice's own sidecar asked for. A sidecar already warm
    and reused may predate a publish request — created by an earlier SLICE,
    unpublished — so `publish=True` checks for that and recreates the
    container published rather than handing back an unreachable warm one;
    `publish=False` never forces a recreate.

    The pairing is load-bearing, not tidiness: the reaper once removed
    `<wid>-pg` and left `<wid>-net` behind, which exhausted Docker's bridge
    address pool (~31 networks) and broke every worktree on the box at once.
    The sidecar is worktree-scoped, not process- or run-scoped: it must survive
    its creating supervisor's exit to be found and reused warm by every later
    supervisor and slice against the same worktree.

    EXECUTION CONTEXT IS EXPLICIT (cassini-m2js). `base` exists so this can
    hold `slots.wid_lock(base, f"{wid}-sidecar")` for its whole sequence
    (cassini-uhyn): concurrent db-needing slices of ONE worktree run this in
    SEPARATE supervisor containers, so only a path bind-mounted identically
    into every one of them — the box-shared root every supervisor already has —
    can coordinate them. A caller not running on the box `base` names (a
    capture session driving this against a remote daemon) locks under
    `slots.orchestrator_lock_base()` instead, a path this process can open.
    """
    lock_base = base if runtime.on_workload_host() else slots.orchestrator_lock_base()
    with slots.wid_lock(lock_base, f"{wid}-sidecar"):
        # Refuses a caller with no database facts before anything reaches the
        # daemon (cassini-txgi.1).
        pair = lifecycle.plan_sidecar(wid, worktree=worktree, db=db, publish=publish)

        # Order matters, and it was learned the hard way. The sidecar is checked
        # FIRST because removing a cold one is what frees the network's last
        # endpoint — and an unattached network is the only safe moment to
        # replace a pre-migration one. Probing the network first means the
        # sidecar is always still attached, so a legacy network is never
        # relabelled and the pair stays half-owned forever.
        running = observer.running_container(pair.pg)
        if running is not None and publish and state.sidecar_published_port(observer, wid) is None:
            # A full run needs localhost reachability (cassini-j4a4), but the
            # warm container was started with no published port, and docker has
            # no "publish this later" verb: correctness wins over warm reuse.
            lifecycle.retire_unpublished_sidecar(mutator, running)
            running = None
        if running is None:
            lifecycle.clear_sidecar_name(mutator, pair)

        # None means the PROBE failed; a value of "" means the network exists
        # carrying no owner label. Different answers (cassini-ry7g.1 keeps that
        # in the return type), and the relabel branch must not run on the first.
        owner_label = observer.network_label(pair.net, lbl.OWNER)
        if owner_label is None:
            lifecycle.create_sidecar_network(mutator, pair)
        elif lifecycle.network_is_pre_migration(owner_label):
            # Replaced only when nothing is attached: slices join it too, not
            # just the paired sidecar, so a blind remove takes it out from under
            # running work. CAPTURED (cassini-qay.32): tests/capture.py builds a
            # pre-migration network and replays this probe under
            # `ensure_sidecar(relabel)`.
            attached = observer.attached_container_ids(owner_label.network)
            lifecycle.replace_pre_migration_network(mutator, pair, owner_label, attached)

        if running is None:
            lifecycle.start_sidecar(mutator, pair)
        return pair.net
