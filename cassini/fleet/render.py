"""The words the fleet says, each written once (cassini-2i57.13).

`cassini fleet` (fleet/cli.py) and `cassini run`'s placement (main.py) say
the same things about one fleet: a created server, a pool, an outcome, a
configuration that is missing or invalid. Each phrase was written in two
places, and `fleet up` copied `cassini run`'s created line character for
character (the review's DRY-06, DRY-08, CON-07, CON-08), so a wording change
in one made the two name one server differently. Each phrase is here once,
and so is each command's text: a function returns the lines (and the rich
tables) a command prints, and the transport prints them.

This module builds text and prints nothing, so it imports no Typer (only
fleet/cli.py does, tests/test_import_boundaries.py). A pool is named by
`Pool.named` (`pool spot (aws spot)`), and the configuration's list of
pools `[[pool]]` (the review's CON-13).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from decimal import Decimal

from rich.console import RenderableType
from rich.table import Table

from cassini.fleet import bake, policy, reaping, reconcile
from cassini.fleet.domain import (
    POOL_LABEL,
    SERVER_ID_LABEL,
    SERVER_LABEL,
    CloudServer,
    FleetValue,
    Pool,
    Selector,
    SlotPhase,
)
from cassini.fleet.inventory import FleetStatus
from cassini.fleet.outcome import DONE, Code, Outcome, Reason, describe
from cassini.fleet.ports import CloudImage
from cassini.fleet.transitions import Look as Comparison
from cassini.fleet.wire import image_state


def costs(report) -> Said:
    from cassini.fleet import wire

    table = Table("Category", report.by.title(), "Elapsed (s)", "Allocated machine (s)", "Cost", "Status")
    for row in wire.costs(report)["groups"]:
        amounts = [f"{Decimal(amount):.2f} {currency}" for currency, amount in row["amounts"].items()]
        if "unpriced" in row["statuses"] or "awaiting-close" in row["statuses"]:
            amounts.append("unpriced")
        amount = "; ".join(amounts) or (
            "time only"
            if "time-only" in row["statuses"]
            else "no allocated charges"
            if "no-allocated-charges" in row["statuses"]
            else "unpriced"
        )
        status = ", ".join(row["statuses"])
        if row["time_status"] != "known":
            status += f"; timing {row['time_status']}"
        unknown = "n/a" if row["time_status"] == "not-applicable" else "unknown"
        table.add_row(
            row["category"],
            str(row["key"] or "(unattributed)"),
            row["elapsed_seconds"] if row["elapsed_seconds"] is not None else unknown,
            row["allocated_machine_seconds"] if row["allocated_machine_seconds"] is not None else unknown,
            amount,
            status,
        )
    total = (
        "; ".join(f"{amount:.2f} {currency}" for currency, amount in sorted(report.totals.items()))
        or "no priced charges"
    )
    return Said(
        (
            table,
            f"Known totals: {total}. Net catalogue calculation; not an invoice.",
            "Accounting complete." if report.complete else "Accounting incomplete; unknown amounts are not zero.",
        ),
        report.issues,
    )


__all__ = [
    "Said",
    "baked",
    "created_line",
    "created_phrase",
    "describe",
    "invalid_configuration",
    "ingested",
    "killed",
    "not_configured",
    "outcome_text",
    "pool_phrase",
    "reconciled",
    "refused_create",
    "scaled",
    "status",
]


@dataclass(frozen=True)
class Said:
    """What a command prints: `out` on stdout (lines and tables, in order),
    `err` on stderr."""

    out: tuple[RenderableType, ...] = ()
    err: tuple[str, ...] = ()


# --- phrases -----------------------------------------------------------------


def pool_phrase(pool: Pool | None) -> str:
    """Which pool a server belongs to, as every fleet line says it:
    ` in pool spot (aws spot)`; empty for no pool."""
    return f" in {pool.named}" if pool is not None else ""


def created_phrase(name: str, pool: Pool | None, server: CloudServer) -> str:
    """One created server: its name, pool, type, location, and the
    provider's id."""
    return f"{name}{pool_phrase(pool)}: {server.server_type} in {server.location} (server {server.id})"


def created_line(name: str, pool: Pool | None, server: CloudServer) -> str:
    """The line `cassini fleet up` and `cassini run` both say of a server
    they created."""
    return f"created {created_phrase(name, pool, server)}"


def refused_create(c: reconcile.Creation) -> str:
    """A create a pool refused, after `not created`, as `cassini fleet up`
    and `cassini run` both say it: the server's name, its pool, and why; a
    stock-out as itself, any other failure as one."""
    o = c.outcome
    if o is None:
        why = "not asked"
    elif o.reason == Reason.OUT_OF_CAPACITY:
        why = o.why or "out of capacity"
    else:
        why = outcome_text(o, applied=True)
    return f"{c.name}{pool_phrase(c.pool)}: {why}"


def not_configured(exc: Exception) -> str:
    """No fleet configuration where the command looked."""
    return f"{exc}. Create it, or set CASSINI_FLEET_CONFIG; see docs/architecture/fleet.md."


def invalid_configuration(error: Exception | str) -> str:
    return f"invalid fleet configuration: {error}"


def outcome_text(outcome: Outcome | None, *, applied: bool) -> str:
    """One mutation's outcome as a line says it: `planned` on a dry run,
    `-` when an applied run had nothing to do, else its code and, when there
    is one, why."""
    if outcome is None:
        return "-" if applied else "planned"
    if outcome.why is None or outcome.code is Code.DONE:
        return outcome.code.value
    return f"{outcome.code.value}: {outcome.why}"


def _cell(outcome: Outcome | None, *, applied: bool) -> str:
    """An outcome in a table's column: its code alone, so the column stays
    narrow; the line below the table says why."""
    if outcome is None:
        return "-" if applied else "planned"
    return outcome.code.value


DRY_RUN = "dry run: nothing changed; pass --apply to act"

# What kill and reconcile say of a copy (cassini-9rx5.44): the results of
# every run on the server, less the files a run's client already pulled and
# recorded on the server (cassini-9rx5.45).
_ARCHIVED = "results of every run archived to"
_LESS_PULLED = "less what each run's client already pulled"


def _fence_left(name: str, why: str) -> str:
    """What kill and reconcile say of a fence the delete gate could not
    remove from the box (cassini-2i57.9)."""
    return f"{name}'s deletion fence was not removed from its box: {why}; it admits no run until the fence expires"


def _expired_fence(name: str, why: str) -> str:
    """What kill says when --force deleted past the delete gate's own fence
    expired by its last reading (the thin review of cassini-2i57.9)."""
    return (
        f"{name}'s deletion fence had expired by its last reading ({why}), and --force deleted it all the same: "
        "admission on its box reopened during the copy, so the results of a run admitted in that gap may be "
        "missing from the copy"
    )


def _snapshot_named(image: CloudImage) -> str:
    """A disk snapshot as every line names it: whose disk, in which pool."""
    labels = image.labels
    return (
        f"snapshot {image.id} of {labels.get(SERVER_LABEL)} "
        f"(server {labels.get(SERVER_ID_LABEL)}) in pool {labels.get(POOL_LABEL)}"
    )


def _stuck_snapshot(image: CloudImage) -> str:
    """What a look says of a snapshot stuck in writing (cassini-2i57.27)."""
    stuck_at = reconcile.snapshot_stuck_at(image)
    since = f" since {policy.at(stuck_at)}" if stuck_at is not None else ""
    return (
        f"stuck{since}: still being written more than {policy.span(policy.SNAPSHOT_WRITE_S)} after it was "
        "taken; a server waiting for it is kept until it is ready"
    )


# --- the look's steps and anomalies, and what blocks a deletion --------------


def _look(look: Comparison | None, journal_error: str | None) -> list[str]:
    """One line per anomaly, and per server or journal that could not be read."""
    lines = [
        # A create that never arrived has no server id yet.
        f"{f'{s.name} (server {s.server_id})' if s.server_id else s.name}"
        f"{f' in pool {s.pool}' if s.pool is not None else ''}: {anomaly.value}: {why}"
        for s, anomaly, why in (look.anomalies if look is not None else ())
    ]
    if look is not None:
        lines += [f"pool {pool}: orphan scan failed: {error}" for pool, error in look.orphan_listing_errors.items()]
    lines += [*(look.errors if look is not None else ()), *([journal_error] if journal_error else [])]
    return lines


def _blocked(decisions: Iterable[reconcile.Decision]) -> list[str]:
    """One line per server whose deletion a missing or failed copy holds up,
    that waits for its snapshot, whose snapshot failed, that was deleted
    without its results, or whose deletion failed, outside the table so the
    reason is never cut to a column."""
    lines = []
    for d in decisions:
        name = d.view.machine.name
        server = d.view.machine.server
        if server is not None and server.provider_read_error:
            lines.append(f"{name}: provider metadata unreadable: {server.provider_read_error}")
        failed = ", ".join(image.id for image in d.failed_snapshots)
        if d.fence_left:
            lines.append(f"{name}: {_fence_left(name, d.fence_left)}")
        if d.fence_unconfirmed:
            lines.append(f"{name}: {d.fence_unconfirmed}")
        if d.labels_error:
            lines.append(f"{name}: {d.labels_error}")
        if d.unpreserved:
            lines.append(f"{name}: DELETED, {d.unpreserved}")
        elif d.recheck:
            lines.append(f"{name}: not deleted: {d.recheck}")
        elif d.blocked:
            lines.append(f"{name}: deletion blocked: {d.blocked}")
        elif d.outcome is not None and d.outcome.code is Code.FAILED:
            lines.append(f"{name}: {outcome_text(d.outcome, applied=True)}")
        elif d.outcome is None and d.snapshot_step is policy.SnapshotStep.GIVE_UP:
            lines.append(
                f"{name}: snapshots {failed} of its disk failed, the first and its one retry; unless its copy "
                "completes it is deleted without its results, which are then not preserved"
            )
        elif d.outcome is None and d.snapshot_step is policy.SnapshotStep.RETRY:
            lines.append(
                f"{name}: snapshot {failed} of its disk failed; unless its copy completes, one fresh snapshot is "
                "taken, its only retry"
            )
        elif d.snapshot is not None and not d.snapshot.ready and not d.snapshot.failed:
            retried = f"snapshot {failed} of its disk failed; " if failed else ""
            lines.append(f"{name}: {retried}deleted once snapshot {d.snapshot.id} of its disk is ready")
    return lines


# The idle rule's keeps: a server that goes at its idle timeout, or at the
# end of its paid hour past it (cassini-2i57.62).
_IDLE_KEEPS = frozenset({policy.Rule.IDLE, policy.Rule.PAID_HOUR})


def _going(decisions: Iterable[reconcile.Decision]) -> list[str]:
    """One line per idle server the idle rule keeps for now: when it goes,
    and why then, outside the table so the time is never cut to a column
    (cassini-2i57.62)."""
    return [
        f"{d.view.machine.name}: {d.verdict.reason}"
        for d in decisions
        if d.verdict.action is policy.Action.KEEP and d.verdict.rule in _IDLE_KEEPS
    ]


def _snapshot_errors(errors: Mapping[str, str]) -> list[str]:
    return [f"pool {name}: snapshots not listed: {error}" for name, error in errors.items()]


# --- cassini fleet status ------------------------------------------------------

# What a held slot's recorded kind is called (cassini.labels.Kind's values).
_KIND_WORDS = {"run": "full run", "test": "slice"}

# A snapshot's state, as a line says it (wire.image_state).
_SNAPSHOT_WORDS = {
    "ready": "ready",
    "creating": "still being written",
    "failed": "failed: the provider gave up writing it",
    "unknown": "kept: the provider calls it neither ready, being written, nor failed",
}


def _slots(fleet: FleetStatus) -> list[str]:
    """One line per run slot a machine's box reported not free, and the run
    that takes it or what is wrong with it (cassini-2i57.25), outside the
    table so a run id is never cut to a column."""
    lines = []
    for view in fleet.machines:
        for s in view.observation.slots:
            if s.phase is SlotPhase.RESERVED:
                said = f"reserved for run {s.run_id}, which has not started"
            elif s.phase is SlotPhase.UNUSABLE:
                said = f"unusable: {s.why}; counted neither free nor taken"
            elif s.run_id is None:
                said = "held by a run its supervisor does not name"
            else:
                said = f"held by run {s.run_id} ({_KIND_WORDS.get(s.kind or '', s.kind)})"
            lines.append(f"{view.machine.name}: slot {s.slot} {said}")
    return lines


def _snapshots(fleet: FleetStatus, snapshots: reconcile.Snapshots) -> list[str]:
    """One line per disk snapshot: whose disk, whether ready, being written,
    stuck in writing (cassini-2i57.27), or failed, and when retention
    deletes it."""
    lines = []
    for judged in reconcile.snapshot_decisions(fleet, snapshots):
        image = judged.image
        state = _stuck_snapshot(image) if judged.stuck else _SNAPSHOT_WORDS[image_state(image)]
        due = judged.verdict.due_at
        lines.append(
            f"{_snapshot_named(image)}: taken {policy.at(image.created_at)}, "
            f"{state}" + (f"; deleted at {policy.at(due)}" if due is not None else "")
        )
    return lines + _snapshot_errors(snapshots.errors)


def status(fleet: FleetStatus, snapshots: reconcile.Snapshots, compared: Comparison, journal_error: str | None) -> Said:
    """`cassini fleet status`: the machines' table, then what the table
    cuts short."""
    table = Table(box=None, pad_edge=False)
    decided, history_error = reconcile.status_decisions(fleet, snapshots)
    blocked = {item.view.machine.name: item.blocked for item in decided if item.blocked}
    # Identity and the numbers an agent acts on never wrap; the note column
    # absorbs a narrow terminal instead.
    for column in ("machine", "kind", "pool", "state", "runs", "free", "load", "mem avail"):
        table.add_column(column, no_wrap=True)
    table.add_column("note", overflow="fold")
    for view in fleet.machines:
        obs = view.observation
        slices = sum(1 for r in view.live_runs if not r.full_run)
        runs = f"{view.full_runs}/{view.machine.max_runs}" + (f" +{slices} slice" if slices else "")
        load = f"{obs.load1:.0f}/{obs.cores}" if obs.cores else "-"
        mem = f"{obs.mem_available_gb:.0f}/{obs.mem_total_gb:.0f} GB" if obs.mem_available_gb is not None else "-"
        table.add_row(
            view.machine.name,
            view.machine.kind.value,
            view.machine.pool or "-",
            view.state.value,
            runs,
            str(view.free_slots),
            load,
            mem,
            obs.error or blocked.get(view.machine.name) or "",
        )
    out: list[RenderableType] = [f"fleet configuration: {fleet.config_path}", table, *_slots(fleet)]
    # A full run whose slot is reserved counts before it is live (cassini-2i57.25).
    out.append(f"free run slots: {fleet.free_slots}   full runs, live or starting: {fleet.full_runs}")
    out += _going(decided)
    out += _blocked(decided)
    out += _snapshots(fleet, snapshots)
    out += _look(compared, journal_error)
    out += [f"pool {name}: not listed: {error}" for name, error in fleet.pool_errors.items()]
    if history_error is not None:
        out.append(history_error)
    return Said(tuple(out))


# --- cassini fleet reconcile ---------------------------------------------------


def ingested(done: reconcile.Ingested) -> Said:
    if done.outcome.code is not Code.DONE:
        return Said(err=(f"{done.machine}: completed-run ingestion: {outcome_text(done.outcome, applied=True)}",))
    return Said(out=(f"{done.machine}: authoritative results confirmed; {len(done.run_ids)} newly ingested runs",))


def reaped(done: reaping.Reaped) -> Said:
    table = Table(box=None, pad_edge=False)
    for column in ("machine", "pool", "action", "outcome"):
        table.add_column(column, no_wrap=True)
    table.add_column("why", overflow="fold")
    for d in done.decisions:
        table.add_row(
            d.server.name,
            d.pool.name,
            d.verdict.action.value,
            _cell(d.outcome, applied=done.applied),
            d.outcome.why if d.outcome and d.outcome.why else d.verdict.reason,
        )
    errors = [f"{name}: expiry read failed: {why}" for name, why in done.errors.items()]
    warnings = [f"{d.server.name}: {d.preservation}" for d in done.decisions if d.preservation]
    return Said(
        out=(table,), err=tuple([*errors, *done.journal_errors, *warnings, *([done.refusal] if done.refusal else [])])
    )


def reconciled(done: reconcile.Reconciled) -> Said:
    """`cassini fleet reconcile`: each machine's decision in a table, then
    each deletion's copy, what blocked one, and every snapshot, image,
    builder and archive entry it acted on or would."""
    applied = done.applied
    table = Table(box=None, pad_edge=False)
    for column in ("machine", "state", "action", "outcome"):
        table.add_column(column, no_wrap=True)
    table.add_column("why", overflow="fold")
    for d in done.decisions:
        keep = d.verdict.action is policy.Action.KEEP
        table.add_row(
            d.view.machine.name,
            d.view.state.value,
            d.verdict.action.value,
            _cell(d.outcome, applied=applied or keep),
            d.verdict.reason,
        )
    out: list[RenderableType] = [table]
    out += [f"{d.view.machine.name}: {_ARCHIVED} {d.archived}, {_LESS_PULLED}" for d in done.decisions if d.archived]
    out += _blocked(done.decisions)
    for a in done.archive:
        if a.verdict.action is policy.Action.DELETE:
            out.append(f"archive {a.entry.path}: remove {outcome_text(a.outcome, applied=applied)}: {a.verdict.reason}")
    for a in done.archive:
        if a.stranded:
            out.append(f"archive {a.entry.path}: incomplete copy: {a.verdict.reason}")
        elif a.incomplete:
            started = a.entry.copied_at.isoformat(timespec="seconds")
            out.append(
                f"archive {a.entry.path}: incomplete copy, started {started}: kept while its "
                "server is listed; the server's next copy copies it again in full"
            )
    out += [f"archive {root}: not listed: {why}" for root, why in done.archive_errors.items()]
    if done.run_retention is not None:
        kept = done.run_retention
        out.append(f"run archives: {len(kept.kept)} retained, {len(kept.removed)} expired")
        if kept.deferred:
            out.append(f"run archive retention deferred: {kept.deferred}")
    for s in done.snapshots:
        if s.verdict.action is policy.Action.DELETE:
            out.append(f"snapshot {s.image.id}: delete {outcome_text(s.outcome, applied=applied)}: {s.verdict.reason}")
        if s.stuck:
            out.append(f"{_snapshot_named(s.image)}: {_stuck_snapshot(s.image)}")
    out += _snapshot_errors(done.snapshot_errors)
    for i in done.images:
        named = f"image {i.image.id} in pool {i.pool.name}"
        if i.stuck:
            out.append(f"{named}: delete {outcome_text(i.outcome, applied=applied)}: {i.verdict.reason}")
        elif i.outcome is not None and i.outcome.code is Code.KEPT:
            out.append(f"{named}: not deleted: read again before the delete: {i.verdict.reason}")
        elif image_state(i.image) == "unknown":
            out.append(f"{named}: {i.verdict.reason}")
    out += [f"pool {name}: images not listed: {why}" for name, why in done.image_errors.items()]
    for b in done.builders.builders:
        out.append(
            f"builder {b.server.name} ({b.server.id}) in pool {b.pool}, created {policy.at(b.server.created_at)}, "
            f"outlived any bake: delete {outcome_text(b.outcome, applied=False)}"
        )
    out += [f"pool {name}: builders not listed: {why}" for name, why in done.builders.errors.items()]
    if done.error:
        out.append(done.error)
    out += _look(done.look, done.journal_error)
    out += [f"billing incomplete: {error}" for error in done.pricing_errors]
    out += [f"{name}: ingested completed runs: {', '.join(ids)}" for name, ids in done.ingested.items() if ids]
    out += [f"{name}: completed-run ingestion failed: {why}" for name, why in done.ingestion_errors.items()]
    out += [
        f"{name}: controller deadline renewal failed: {why}" for name, why in done.controller_observation_errors.items()
    ]
    if done.ingestion_recovery is not None:
        recovery = done.ingestion_recovery
        out += [f"ingestion recovered completed staging: {name}" for name in recovery.published]
        out += [f"ingestion discarded accounted incomplete staging: {name}" for name in recovery.discarded]
        if recovery.pending:
            out.append(f"ingestion staging: {recovery.pending} pending, {len(recovery.busy)} copies active")
    if done.suspect:
        out.append(done.suspect)
    if not applied:
        out.append(DRY_RUN)
    return Said(tuple(out))


# --- cassini fleet up ----------------------------------------------------------


def scaled(done: reconcile.ScaledUp) -> Said:
    """`cassini fleet up`: why it creates what it does, then each server it
    created, would create, or a pool refused."""
    journal = (f"warning: {done.journal_error}",) if done.journal_error is not None else ()
    if done.error:
        return Said(err=(f"no server created: {done.error}", *journal))
    out = [done.reason]
    for c in done.servers:
        if c.server is not None:
            out.append(created_line(c.name, c.pool, c.server))
        elif c.outcome is None:
            out.append(f"would create {c.name}{pool_phrase(c.pool)}")
        else:
            out.append(f"not created {refused_create(c)}")
    if not done.applied and done.servers:
        out.append(DRY_RUN)
    return Said(tuple(out), journal)


# --- cassini fleet kill --------------------------------------------------------


def not_deleted(outcome: Outcome) -> str:
    """Why kill did not delete the server it was asked to: the refusal or the
    kept copy as it says itself, a provider's failure as one."""
    if outcome.code is Code.FAILED:
        return f"not deleted: {outcome_text(outcome, applied=True)}"
    return f"not deleted: {outcome.why}"


def killed(done: reconcile.ServerKill) -> Said:
    """`cassini fleet kill`: what the operator is warned of, whatever the
    outcome, then the deletion and where its results went, or why it was not
    deleted."""
    name = done.name
    err = []
    # Said whatever the outcome (cassini-2i57.9): a forced kill on a suspect
    # controller, and a fence the gate could not remove from the box.
    if done.warning is not None:
        err.append(f"warning: {done.warning}")
    if done.expired_fence is not None:
        err.append(f"warning: {_expired_fence(name, done.expired_fence)}")
    if done.fence_left is not None:
        err.append(f"warning: {_fence_left(name, done.fence_left)}")
    if done.fence_unconfirmed is not None:
        err.append(f"note: {name}: {done.fence_unconfirmed}")
    if done.journal_error is not None:
        err.append(f"warning: {done.journal_error}")
    if done.overwrote_intent is not None:
        err.append(
            f"warning: {name}: this kill wrote over another operation's draining intent, {done.overwrote_intent}; "
            "a kill reads no journal, so that operation may still be running"
        )
    if not done.deleted:
        # A kill kept after its copy completed says where the copy went
        # (cassini-2i57.50), as reconcile does.
        copy = (f"{name}: {_ARCHIVED} {done.archived}, {_LESS_PULLED}",) if done.archived else ()
        return Said(err=(*err, not_deleted(done.outcome), *copy))
    server = done.view.machine.server if done.view is not None else None
    copied = (
        f"; {_ARCHIVED} {done.archived}, {_LESS_PULLED}"
        if done.archived
        else "; results not archived (--no-archive): deleted without a copy"
    )
    line = f"deleted {name}" + (f" (server {server.id})" if server is not None else "") + copied
    return Said((line,), tuple(err))


# --- cassini fleet bake --------------------------------------------------------


def baked(done: bake.Baked) -> Said:
    """`cassini fleet bake`: the plan, then the image it baked, the old ones
    it pruned, and what went wrong or is left billing."""
    plan = done.plan
    out: list[RenderableType] = []
    if plan is not None:
        request = plan.builder
        out.append(f"{plan.pool.named}: bake a snapshot described {plan.description!r}")
        out.append(
            f"builder {request.name}: {request.image} on {', '.join(request.server_types)} "
            f"in {', '.join(request.locations)}, labelled {Selector.of(FleetValue.BUILDER)}"
        )
        out.append("pre-pull: " + (", ".join(plan.pool.prepull_images) or "nothing"))
        if plan.source is not None:
            recipe = plan.source.recipe
            out.append(
                f"pre-build: {plan.source.profile} {plan.source.commit}, the head of {recipe.branch} of {recipe.repo} "
                f"(build inputs {plan.source.inputs}), by its profile's build steps: " + "; ".join(recipe.build)
            )
        out.append(
            f"keep the newest {plan.keep} ready images; "
            + ("prune " + ", ".join(i.id for i in plan.would_prune) if plan.would_prune else "nothing to prune")
        )
        if plan.stale_builders:
            out.append("stale builders to delete: " + ", ".join(f"{s.name} ({s.id})" for s in plan.stale_builders))
    if done.skipped is bake.Skip.UP_TO_DATE and plan is not None and plan.newest is not None:
        out.append(
            f"up to date: image {plan.newest.id}, the pool's newest ready one, was baked from the same "
            "build inputs; nothing to bake (--if-changed)"
        )
        return Said(tuple(out), _unrecorded(done))
    held = plan.failed_attempt if plan is not None else None
    if done.skipped is bake.Skip.FAILED_ATTEMPT and plan is not None and plan.source is not None and held:
        out.append(
            f"{plan.pool.named}: a bake of these build inputs ({plan.source.inputs}) failed at "
            f"{policy.at(held)}; not retried by --if-changed until they change, or a bake "
            "without it (the weekly rebake) tries them again"
        )
        return Said(tuple(out))
    if done.image is not None:
        out.append(f"baked image {done.image.id} ({done.image.description}); builder deleted")
    pruned = [p.image.id for p in done.pruned if p.outcome == DONE]
    if pruned:
        out.append("pruned images: " + ", ".join(pruned))
    err = []
    if done.error is not None:
        # An image baked before a signal stopped the bake in its clean-up.
        err.append(done.error if done.image is not None else f"no image baked: {done.error}")
    err += list(done.leftovers)
    err += _unrecorded(done)
    if not done.applied and done.error is None:
        out.append(DRY_RUN)
    return Said(tuple(out), tuple(err))


def _unrecorded(done: bake.Baked) -> tuple[str, ...]:
    """The bake's record of failed attempts, when it could not be kept."""
    return (done.unrecorded,) if done.unrecorded is not None else ()
