"""The fleet's --json documents: each record type serialized once (cassini-2i57.13).

Each command once built its own document (fleet/cli.py's `_as_json`,
`_reconciled_json`, `_scaled_json`, fleet/bake.py's `as_json`), which is how
one key came to hold two shapes (the review's CON-02, the remediation plan's
dispute 5). Here a record type has one serializer, and a command's document
is built from them, so a key has one type and one meaning in every command:

- `pools` is a list of pool records in every command: every setting as the
  configuration gave it, and `error`, why the pool's servers could not be
  listed, or null. `pool` is always a pool's name.
- `server_id` is the provider's id of the server a row is about or refers
  to, at the top of the row. The provider's record of a server is flattened
  into its row (`server_type`, `location`, `provider_status`, `created_at`,
  `ipv4`, `hourly_price_eur`, `labels`); a row naming another resource's
  server by name says `server_name`.
- `verdict` is a decision's verdict, an object, wherever one is given.
- `outcome` is what came of a mutation, `{code, reason, why}`, or null
  when nothing was done; every row a command could act on carries it.

Keys are added and never repurposed from here on: the one-shape change was
made before anything outside the repository read the JSON (owner, plan
dispute 4). tests/test_guards_fleet_one_wire.py holds a document's
serialization to this module.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal
from typing import Any

from cassini.fleet import bake, domain, policy, reaping, reconcile
from cassini.fleet.domain import (
    BUSY_AT_LABEL,
    POOL_LABEL,
    SEEN_AT_LABEL,
    SERVER_ID_LABEL,
    SERVER_LABEL,
    CloudServer,
    MachineView,
    Pool,
)
from cassini.fleet.inventory import FleetStatus
from cassini.fleet.outcome import Outcome
from cassini.fleet.ports import CloudImage
from cassini.fleet.sweep import StaleBuilder
from cassini.fleet.transitions import Look as Comparison
from cassini.fleet.transitions import Seen

Json = dict[str, Any]


def costs(report) -> Json:
    """Exact currency strings, independently summed, with honest coverage."""
    from cassini.fleet.billing import combined_time_status, known_seconds_sum

    groups: dict[tuple, dict[str, Any]] = {}

    def group_for(row):
        name = {"run": row.run_id, "project": row.project, "day": row.day, "server": row.server}[report.by]
        return groups.setdefault(
            (name, row.category),
            {
                "key": name,
                "category": row.category,
                "amounts": {},
                "statuses": [],
                "elapsed_seconds": None,
                "allocated_machine_seconds": None,
                "time_status": "unknown",
            },
        )

    for row in report.rows:
        group = group_for(row)
        if row.category == "bake-storage":
            group["time_status"] = "not-applicable"
        if row.status not in group["statuses"]:
            group["statuses"].append(row.status)
        if row.amount is not None:
            group["amounts"][row.currency] = group["amounts"].get(row.currency, Decimal(0)) + row.amount
    for timing in report.times:
        group = group_for(timing)
        first = group["time_status"] == "unknown"
        for field, value in (
            ("elapsed_seconds", timing.elapsed_seconds),
            ("allocated_machine_seconds", timing.allocated_machine_seconds),
        ):
            group[field] = value if first else known_seconds_sum(group[field], value)
        group["time_status"] = (
            timing.time_status if first else combined_time_status(group["time_status"], timing.time_status)
        )
        if not group["statuses"]:
            group["statuses"].append(
                "time-only"
                if timing.resource_key.startswith("permanent:")
                else "no-allocated-charges"
                if timing.elapsed_seconds == 0 and timing.allocated_machine_seconds == 0
                else "unpriced"
            )

    def time_value(value):
        return format(value.normalize(), "f") if value is not None else None

    return {
        "complete": report.complete,
        "by": report.by,
        "totals": {currency: str(amount) for currency, amount in sorted(report.totals.items())},
        "groups": [
            {
                **group,
                "elapsed_seconds": time_value(group["elapsed_seconds"]),
                "allocated_machine_seconds": time_value(group["allocated_machine_seconds"]),
                "amounts": {currency: str(amount) for currency, amount in sorted(group["amounts"].items())},
            }
            for group in groups.values()
        ],
        "time_rows": [
            {
                **asdict(row),
                "elapsed_seconds": time_value(row.elapsed_seconds),
                "allocated_machine_seconds": time_value(row.allocated_machine_seconds),
            }
            for row in report.times
        ],
        "rows": [
            {
                **{key: value for key, value in asdict(row).items() if key != "seconds"},
                "amount": str(row.amount) if row.amount is not None else None,
            }
            for row in report.rows
        ],
        "time_semantics": {
            "elapsed_seconds": "sum of each run's recorded start-to-finish interval; idle/bake resource interval",
            "allocated_machine_seconds": "equal share of overlapping run intervals; idle/bake separate",
            "scope": "clipped to UTC day and --since; counted once regardless of currency, rate or storage component",
            "unknown": (
                "null, never zero; pending ends are not imputed from the server end; storage timing is not-applicable"
            ),
        },
        "issues": list(report.issues),
        "bill_reconciled": False,
        "journal_backup_configured": report.backup_configured,
        "journal_backup_verified": False,
        "charges": [
            {
                "resource_key": charge.resource_key,
                "component": charge.component,
                "started_at": charge.started_at.isoformat(),
                "ended_at": charge.ended_at.isoformat(),
                "amount": str(charge.amount) if charge.amount is not None else None,
                "currency": charge.currency,
                "rule": charge.rule,
                "rates": [list(rate) for rate in charge.rates],
                "provenance": charge.provenance,
                "quoted_at": charge.quoted_at.isoformat() if charge.quoted_at else None,
                "status": charge.status if charge.amount is not None else "unpriced",
                "error": charge.error,
            }
            for charge in report.charges
        ],
        "basis": "net provider catalogue; terminal observation; not an invoice",
        "allocation": (
            "equal share of overlapping run intervals; idle separate; 12 decimal HALF_EVEN with conserved residual"
        ),
    }


def dumps(document: Mapping[str, Any]) -> str:
    """A command's document as it prints it: one JSON object, indented."""
    return json.dumps(document, indent=2)


def iso(when: datetime | None) -> str | None:
    """A time as every document gives it: ISO 8601 to the second, or null."""
    return when.isoformat(timespec="seconds") if when is not None else None


def pool(pool: Pool, error: str | None = None) -> Json:
    """One pool's settings, as the configuration gave them, and why its
    servers could not be listed (null when they were, or when the command
    lists none). Credentials appear as the configuration names them, a file
    path or a profile name, never their contents."""
    options = pool.aws
    return {
        "name": pool.name,
        "provider": pool.provider.value,
        "market": options.market.value if options else None,
        "region": options.region if options else None,
        "profile": options.profile if options else None,
        "max_servers": pool.max_servers,
        "runs_per_server": pool.runs_per_server,
        "server_types": list(pool.server_types),
        "locations": list(pool.locations),
        "image": pool.image,
        "idle_timeout_s": pool.idle_timeout_s,
        "unreachable_timeout_s": pool.unreachable_timeout_s,
        "provision_timeout_s": pool.provision_timeout_s,
        "archive_root": pool.archive_root,
        "snapshot_retention_s": pool.snapshot_retention_s,
        "token_file": pool.token_file,
        "error": error,
    }


def pools(configured: tuple[Pool, ...], errors: Mapping[str, str] | None = None) -> list[Json]:
    """Every pool, in the configuration's order, with its listing's error."""
    return [pool(p, (errors or {}).get(p.name)) for p in configured]


def server_fields(server: CloudServer | None) -> Json:
    """The provider's record of a server, as the keys of the row about it;
    every key null for a machine the provider holds no record of (a
    permanent one)."""
    if server is None:
        return {
            "server_id": None,
            "server_type": None,
            "location": None,
            "provider_status": None,
            "created_at": None,
            "ipv4": None,
            "hourly_price_eur": None,
            "labels": None,
            "provider_read_error": None,
        }
    return {
        "server_id": server.id,
        "server_type": server.server_type,
        "location": server.location,
        # The provider's own word, passed through; `state` and `phase` are
        # the fleet's.
        "provider_status": server.status,
        "created_at": iso(server.created_at),
        "ipv4": server.ipv4,
        "hourly_price_eur": server.hourly_price_eur,
        "labels": dict(server.labels),
        "provider_read_error": server.provider_read_error,
    }


def image_state(image: CloudImage) -> str:
    """`ready`, `failed` (cassini-9rx5.20), `creating`: still being
    written, or `unknown`: the provider calls it none of the three, and it
    is kept (cassini-2i57.27)."""
    if image.failed:
        return "failed"
    if image.ready:
        return "ready"
    return "creating" if image.writing else "unknown"


def image(image: CloudImage, pool: str | None, *, stuck_at: datetime | None, stuck: bool | None) -> Json:
    """One image or disk snapshot: whose pool, whose disk (for a snapshot,
    from its labels; null for a pool's image), its state, and when it is
    stuck if it is still being written (cassini-2i57.27), and whether it is
    now (null where the command does not judge it: a bake's images)."""
    labels = image.labels
    return {
        "id": image.id,
        "pool": pool,
        "description": image.description,
        "created_at": iso(image.created_at),
        "state": image_state(image),
        "ready": image.ready,
        "failed": image.failed,
        "stuck_at": iso(stuck_at),
        "stuck": stuck,
        "server_name": labels.get(SERVER_LABEL),
        "server_id": labels.get(SERVER_ID_LABEL),
        "labels": dict(labels),
    }


def verdict(verdict: policy.Verdict) -> Json:
    """A decision's verdict: what the policy does to the resource, by which
    rule, why, and when its clock runs out."""
    return {
        "action": verdict.action.value,
        "rule": verdict.rule.value,
        "reason": verdict.reason,
        "due_at": iso(verdict.due_at),
        "mark_seen": verdict.mark_seen,
        # A deletion that copies the results to the archive first.
        "archive_first": verdict.archive,
        "snapshot_fallback": verdict.snapshot,
        # The copy may be skipped when the gate reads the box empty: the
        # provisioning rule's no-copy case (cassini-2i57.9).
        "no_copy_if_empty": verdict.shortcut,
    }


def outcome(outcome: Outcome | None) -> Json | None:
    """What came of a mutation, or null when nothing was done."""
    if outcome is None:
        return None
    # A reason is a str enum member (outcome.Reason, or a policy code):
    # its value, the code an agent switches on.
    reason = getattr(outcome.reason, "value", outcome.reason)
    return {"code": outcome.code.value, "reason": reason, "why": outcome.why}


def intent(server: CloudServer | None) -> Json | None:
    """The mutating operation open on a server, as its cassini.intent label
    records it (domain.recorded, cassini-2i57.23): `{name, op}`, the intent
    (`requested`, `draining`) and the operation's id; null when there is
    none, or none this version can read (the anomaly unreadable-record
    reports that)."""
    if server is None:
        return None
    recorded = domain.recorded(server.labels)
    if recorded.intent is None:
        return None
    return {"name": recorded.intent.value, "op": recorded.op}


def last_transition(seen: Seen | None) -> Json | None:
    """A server's last change of phase (transitions.Seen.last_transition):
    `{from, to, class, event, at}`, `at` null for this look's own step."""
    return seen.last_transition if seen is not None else None


def machine(view: MachineView, seen: Seen | None = None) -> Json:
    """One machine as one look read it: who it is, its state and phase,
    capacity and open intent, what runs on it and what its box holds, how
    the reading went, its clocks, and the provider's record of it."""
    obs = view.observation
    server = view.machine.server
    labels = server.labels if server is not None else {}
    return {
        "name": view.machine.name,
        "kind": view.machine.kind.value,
        "pool": view.machine.pool,
        "ssh_alias": view.machine.ssh_alias,
        "state": view.state.value,
        # The phase the look observed (null for a permanent machine, which
        # has none), and what it can take (`unknown` unless a complete
        # reading of an active server gave it), cassini-2i57.23.
        "phase": view.phase.value if view.phase is not None else None,
        "capacity": view.capacity.value,
        "intent": intent(server),
        "last_transition": last_transition(seen),
        # The first anomaly that holds on it, or null; the document's
        # `anomalies` lists every one, with why.
        "anomaly": seen.anomalies[0][0].value if seen is not None and seen.anomalies else None,
        "max_runs": view.machine.max_runs,
        "full_runs": view.full_runs,
        "free_slots": view.free_slots,
        "live_runs": [{"id": r.id, "kind": r.kind, "phase": r.phase, "age_s": r.age_s} for r in view.live_runs],
        # Every run slot the machine's box reported not free (cassini-2i57.25):
        # reserved for a full run still starting, held by a supervisor (run_id
        # and kind null for a holder that recorded neither), or unusable,
        # with why.
        "slots": [
            {"slot": s.slot, "phase": s.phase.value, "run_id": s.run_id, "kind": s.kind, "why": s.why}
            for s in obs.slots
        ],
        "cores": obs.cores,
        "load1": obs.load1,
        "mem_total_gb": obs.mem_total_gb,
        "mem_available_gb": obs.mem_available_gb,
        "error": obs.error,
        # Where an incomplete reading failed: "controller", "transport" (ssh),
        # or "machine"; null for a complete one (cassini-2i57.9).
        "failed_at": obs.failed_at.value if obs.failed_at is not None else None,
        "busy_at": iso(policy.parse_stamp(labels.get(BUSY_AT_LABEL))),
        "seen_at": iso(policy.parse_stamp(labels.get(SEEN_AT_LABEL))),
        **server_fields(server),
    }


def snapshot_image(fleet: FleetStatus, image_: CloudImage | None) -> Json | None:
    """A disk snapshot reconcile took of a server it could not copy, as a
    machine's row names it."""
    if image_ is None:
        return None
    stuck_at = reconcile.snapshot_stuck_at(image_)
    return image(
        image_, image_.labels.get(POOL_LABEL), stuck_at=stuck_at, stuck=reconcile.stuck(stuck_at, fleet.observed_at)
    )


def decision(fleet: FleetStatus, d: reconcile.Decision, look: Comparison | None) -> Json:
    """A machine and reconcile's decision on it: the verdict, and with
    --apply what came of it."""
    server = d.view.machine.server
    return {
        **machine(d.view, look.of(server.id if server is not None else None) if look is not None else None),
        "verdict": verdict(d.verdict),
        "outcome": outcome(d.outcome),
        # Why a deletion that copies first did not go ahead, or on a plan is
        # known not to.
        "blocked": d.blocked,
        "archived": d.archived,
        "snapshot": snapshot_image(fleet, d.snapshot),
        # The server's snapshots the provider failed since its last complete
        # reading (cassini-9rx5.20): one leaves the retry, two used it.
        "failed_snapshots": [snapshot_image(fleet, i) for i in d.failed_snapshots],
        "unpreserved": d.unpreserved,
        # Why the second reading before the delete kept the server
        # (outcome kept, cassini-9rx5.28).
        "recheck": d.recheck,
        # Why the clocks or the phase a kept or blocked deletion writes were
        # not written.
        "labels_error": d.labels_error,
        # Why the delete gate could not remove its own fence from the box
        # (cassini-2i57.9); null when it did, or took none.
        "fence_left": d.fence_left,
        # Why the fence's state could not be confirmed: its take most likely
        # made none, and the removal failed too.
        "fence_unconfirmed": d.fence_unconfirmed,
    }


def judged_snapshot(fleet: FleetStatus, j: reconcile.SnapshotDecision) -> Json:
    """A disk snapshot with its retention verdict, and what came of it."""
    stuck_at = reconcile.snapshot_stuck_at(j.image)
    return {
        **image(j.image, j.pool.name, stuck_at=stuck_at, stuck=j.stuck),
        "verdict": verdict(j.verdict),
        "outcome": outcome(j.outcome),
    }


def judged_image(j: reconcile.SnapshotDecision) -> Json:
    """One of a pool's images with reconcile's verdict on it: one stuck in
    writing is deleted (cassini-2i57.27)."""
    return {
        **image(j.image, j.pool.name, stuck_at=reconcile.image_stuck_at(j.image), stuck=j.stuck),
        "verdict": verdict(j.verdict),
        "outcome": outcome(j.outcome),
    }


def stale_builder(b: StaleBuilder) -> Json:
    """A builder a killed bake left behind (cassini-9rx5.23), and what came
    of its deletion."""
    return {"name": b.server.name, "pool": b.pool, **server_fields(b.server), "outcome": outcome(b.outcome)}


def archive_entry(a: reconcile.ArchiveDecision) -> Json:
    """One archive entry's retention verdict (cassini-9rx5.44). `pool` is
    the pool the entry names, null for one written before entries named
    theirs; `retention_pool` is whose retention keeps it."""
    return {
        "entry": a.entry.name,
        "path": a.entry.path,
        "pool": a.entry.pool,
        "marked": a.entry.pool is not None,
        "retention_pool": a.pool.name,
        "copied_at": iso(a.entry.copied_at),
        # How the entry's last copy ended (ports.CopyState).
        "copy": a.entry.copy.value,
        # Whether this look lists its server; an incomplete entry whose
        # server it does not list exits 1.
        "server_listed": a.listed,
        "verdict": verdict(a.verdict),
        "outcome": outcome(a.outcome),
    }


def look(compared: Comparison | None, journal_error: str | None) -> Json:
    """This look's steps and anomalies, every server it named included, a
    server no listing returned above all (cassini-2i57.23), and why a
    server or the journal could not be read."""
    errors = [journal_error] if journal_error else []
    if compared is None:
        return {"transitions": [], "anomalies": [], "journal_errors": errors, "orphan_listing_errors": {}}
    return {
        "transitions": [
            {
                "name": s.name,
                "server_id": s.server_id,
                "pool": s.pool,
                "from": s.step.recorded.value if s.step.recorded is not None else None,
                "to": s.step.observed.value,
                "class": s.step.klass.value if s.step.klass is not None else None,
                "event": s.step.event,
                # The phases the step passes through, the observed one last
                # (`path` is an archive entry's place on disk).
                "phases": [p.value for p in s.step.path],
                "recorded": s.records.value if s.records is not None else None,
            }
            for s in compared.seen
            if s.step is not None
        ],
        "anomalies": [
            {
                "name": s.name,
                "server_id": s.server_id,
                "pool": s.pool,
                "provider": s.provider or None,
                "anomaly": anomaly.value,
                "why": why,
                "listed": s.listed,
                "lost_runs": list(s.ended_runs),
            }
            for s, anomaly, why in compared.anomalies
        ],
        "journal_errors": [*compared.errors, *errors],
        "orphan_listing_errors": dict(compared.orphan_listing_errors),
    }


# --- each command's document -------------------------------------------------


def status(fleet: FleetStatus, snapshots: reconcile.Snapshots, compared: Comparison, journal_error: str | None) -> Json:
    """`cassini fleet status --json`: every machine with reconcile's verdict
    on it, every disk snapshot with its retention verdict, and this look's
    steps and anomalies."""
    decided, history_error = reconcile.status_decisions(fleet, snapshots)
    return {
        "config": str(fleet.config_path),
        "observed_at": iso(fleet.observed_at),
        "free_slots": fleet.free_slots,
        "full_runs": fleet.full_runs,
        "pools": pools(fleet.pools, fleet.pool_errors),
        "machines": [decision(fleet, d, compared) for d in decided],
        "deletion_history_error": history_error,
        "snapshots": [judged_snapshot(fleet, j) for j in reconcile.snapshot_decisions(fleet, snapshots)],
        "snapshot_errors": dict(snapshots.errors),
        **look(compared, journal_error),
    }


def reaped(done: reaping.Reaped) -> Json:
    """The independent lifetime sweep; provider records only."""
    return {
        "config": str(done.config.path),
        "observed_at": iso(done.observed_at),
        "applied": done.applied,
        "pools": pools(done.config.pools, done.errors),
        "errors": dict(done.errors),
        "journal_errors": list(done.journal_errors),
        "refusal": done.refusal,
        "decisions": [
            {
                "name": d.server.name,
                "pool": d.pool.name,
                **server_fields(d.server),
                "verdict": verdict(d.verdict),
                "outcome": outcome(d.outcome),
                "preservation": d.preservation,
            }
            for d in done.decisions
        ],
    }


def reconciled(done: reconcile.Reconciled) -> Json:
    """`cassini fleet reconcile --json`: every verdict, and with --apply
    what came of it."""
    fleet = done.fleet
    return {
        "observed_at": iso(fleet.observed_at),
        "applied": done.applied,
        "pools": pools(fleet.pools, fleet.pool_errors),
        # Which pools nothing was decided for, and why.
        "error": done.error,
        # Why the controller itself is suspect: every machine read
        # incomplete, so nothing was deleted on an incomplete reading
        # (cassini-2i57.9); null otherwise. The command exits 2.
        "controller_suspect": done.suspect,
        "decisions": [decision(fleet, d, done.look) for d in done.decisions],
        "snapshots": [judged_snapshot(fleet, s) for s in done.snapshots],
        "snapshot_errors": dict(done.snapshot_errors),
        "images": [judged_image(i) for i in done.images],
        "image_errors": dict(done.image_errors),
        "stale_builders": [stale_builder(b) for b in done.builders.builders],
        "builder_errors": dict(done.builders.errors),
        "archive": [archive_entry(a) for a in done.archive],
        "archive_errors": dict(done.archive_errors),
        "pricing_errors": list(done.pricing_errors),
        "run_retention": (
            {
                "kept": list(done.run_retention.kept),
                "removed": list(done.run_retention.removed),
                "deferred": done.run_retention.deferred,
            }
            if done.run_retention is not None
            else None
        ),
        "ingested_runs": {name: list(ids) for name, ids in done.ingested.items()},
        "ingestion_errors": dict(done.ingestion_errors),
        "controller_observation_errors": dict(done.controller_observation_errors),
        "ingestion_recovery": (
            {
                "published": list(done.ingestion_recovery.published),
                "discarded": list(done.ingestion_recovery.discarded),
                "busy": list(done.ingestion_recovery.busy),
                "remaining_stages": done.ingestion_recovery.pending,
                "errors": list(done.ingestion_recovery.errors),
            }
            if done.ingestion_recovery is not None
            else None
        ),
        **look(done.look, done.journal_error),
    }


def ingested(done: reconcile.Ingested) -> Json:
    return {
        "machine": done.machine,
        "server_id": done.server_id,
        "run_ids": list(done.run_ids),
        "preserved_at": done.preserved_at,
        "outcome": outcome(done.outcome),
    }


def created(c: reconcile.Creation) -> Json:
    """One server `cassini fleet up` asked for, and what came of it."""
    return {
        "name": c.name,
        "pool": c.pool.name if c.pool is not None else None,
        **server_fields(c.server),
        "outcome": outcome(c.outcome),
    }


def scaled(done: reconcile.ScaledUp) -> Json:
    """`cassini fleet up --json`: every create asked for, in order, refused
    ones included."""
    fleet = done.fleet
    return {
        "observed_at": iso(fleet.observed_at),
        "applied": done.applied,
        "pools": pools(fleet.pools, fleet.pool_errors),
        "requested": done.requested,
        "reason": done.reason,
        "error": done.error,
        "servers": [created(c) for c in done.servers],
        # Why a create's intent or result line could not be journalled
        # (cassini-2i57.23).
        "journal_errors": [done.journal_error] if done.journal_error else [],
    }


def killed(done: reconcile.ServerKill) -> Json:
    """`cassini fleet kill --json`: the server it was asked to delete, as
    the look read it, and what came of it; `error` says why it was not
    deleted."""
    fleet = done.fleet
    row = None
    if done.view is not None:
        row = {
            **machine(done.view),
            "outcome": outcome(done.outcome),
            "archived": done.archived,
            "warning": done.warning,
            "fence_left": done.fence_left,
            "fence_unconfirmed": done.fence_unconfirmed,
            "expired_fence": done.expired_fence,
            # Another operation's draining intent this kill wrote over
            # (cassini-2i57.23), or null.
            "overwrote_intent": done.overwrote_intent,
        }
    return {
        "observed_at": iso(fleet.observed_at) if fleet is not None else None,
        "applied": True,
        "pools": pools(fleet.pools, fleet.pool_errors) if fleet is not None else [],
        "name": done.name,
        "machine": row,
        "error": None if done.deleted else done.outcome.why,
        # Why the kill's intent or result line could not be journalled
        # (cassini-2i57.23).
        "journal_errors": [done.journal_error] if done.journal_error else [],
    }


def baked(done: bake.Baked, configured: tuple[Pool, ...]) -> Json:
    """`cassini fleet bake --json`: the plan, and with --apply what came of
    the builder, the stale builders, the image and the prune."""
    plan = done.plan
    request = plan.builder if plan is not None else None
    return {
        "applied": done.applied,
        "pool": plan.pool.name if plan is not None else None,
        "pools": pools(configured),
        "builder": None
        if request is None
        else {
            "name": request.name,
            "server_id": done.builder.id if done.builder is not None else None,
            "base_image": request.image,
            "server_types": list(request.server_types),
            "locations": list(request.locations),
            "labels": dict(request.labels),
            "outcome": outcome(done.builder_outcome),
        },
        "description": plan.description if plan is not None else None,
        "image_labels": dict(plan.image_labels) if plan is not None else None,
        "prepull_images": list(plan.pool.prepull_images) if plan is not None else None,
        # What it pre-builds (cassini-2i57.17): the commit, its build inputs'
        # digest, and the profile, repository and branch it came from.
        "salesagent": None
        if plan is None or plan.source is None
        else {
            "commit": plan.source.commit,
            "inputs": plan.source.inputs,
            "profile": plan.source.profile,
            "repo": plan.source.recipe.repo,
            "branch": plan.source.recipe.branch,
        },
        # The pool's newest ready image, by id.
        "newest_image": plan.newest.id if plan is not None and plan.newest is not None else None,
        "up_to_date": bool(plan is not None and plan.up_to_date),
        # When a bake of these inputs in the pool failed on this machine, or
        # null; --if-changed holds them while it stands (cassini-2i57.17).
        "failed_attempt": None
        if plan is None or plan.source is None or plan.failed_attempt is None
        else {"inputs": plan.source.inputs, "at": iso(plan.failed_attempt)},
        # Why --if-changed created nothing: "up-to-date", "failed-attempt", or null.
        "skipped": done.skipped.value if done.skipped is not None else None,
        "keep": plan.keep if plan is not None else None,
        # The images an applied bake would prune, by id.
        "would_prune": [i.id for i in plan.would_prune] if plan is not None else [],
        # The builders a killed bake left: on a dry run each to be deleted
        # (outcome null), with --apply what came of it.
        "stale_builders": [stale_builder(b) for b in _stale(done)],
        "baked_image": _pool_image(done.image, plan),
        "pruned": [{**(_pool_image(p.image, plan) or {}), "outcome": outcome(p.outcome)} for p in done.pruned],
        "error": done.error,
        "leftovers": list(done.leftovers),
        # Why the record of failed attempts was not brought up to date, or null.
        "unrecorded": done.unrecorded,
    }


def _stale(done: bake.Baked) -> tuple[StaleBuilder, ...]:
    if done.swept or done.plan is None:
        return done.swept
    return tuple(StaleBuilder(done.plan.pool.name, s) for s in done.plan.stale_builders)


def _pool_image(image_: CloudImage | None, plan: bake.Plan | None) -> Json | None:
    if image_ is None:
        return None
    return image(
        image_,
        plan.pool.name if plan is not None else image_.labels.get(POOL_LABEL),
        stuck_at=reconcile.image_stuck_at(image_),
        stuck=None,
    )
