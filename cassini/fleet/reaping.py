"""Provider-only enforcement of controller observation deadlines.

This use case receives no probe, SSH, archive, or snapshot capability. The
normal reconciliation may be blocked in any of them; resource expiry still
uses the pure lifetime policy and the sole provider deletion gate.
"""

from __future__ import annotations

import secrets
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone

from cassini.fleet import context as context_mod
from cassini.fleet import gate, outcome, phases, policy, transitions
from cassini.fleet.config import FleetConfig
from cassini.fleet.domain import CloudServer, FleetValue, Pool, Selector, labelled
from cassini.fleet.outcome import Outcome, describe


@dataclass(frozen=True)
class Expiry:
    server: CloudServer
    pool: Pool
    verdict: policy.Verdict
    outcome: Outcome | None = None
    preservation: str | None = None


@dataclass(frozen=True)
class Reaped:
    config: FleetConfig
    observed_at: datetime
    applied: bool
    decisions: tuple[Expiry, ...]
    errors: Mapping[str, str] = field(default_factory=dict)
    journal_errors: tuple[str, ...] = ()
    refusal: str | None = None

    @property
    def outcomes(self) -> tuple[Outcome, ...]:
        return tuple(v.outcome for v in self.decisions if v.outcome is not None)

    @property
    def failed(self) -> bool:
        return bool(self.errors or self.journal_errors) or any(v.failed for v in self.outcomes)


def reap(
    *, apply: bool = False, context: context_mod.ProviderContext | None = None, now: datetime | None = None
) -> Reaped:
    ctx = context if context is not None else context_mod.build(provider_only=True)
    at = now if now is not None else datetime.now(timezone.utc)
    clock = (lambda: at) if now is not None else (lambda: datetime.now(timezone.utc))
    if ctx.remote_controller:
        return Reaped(
            ctx.config,
            at,
            apply,
            (),
            refusal="fleet reap must run on the controller; this configuration points at a remote controller",
        )
    permanent = frozenset(m.name for m in ctx.config.machines)
    decisions = []
    errors = {}
    journal_errors = []
    for pool in ctx.config.pools:
        try:
            provider = ctx.providers(pool)
            listed = provider.list_servers(Selector.of(FleetValue.EPHEMERAL, pool.name))
        except Exception as exc:  # noqa: BLE001 -- one failed provider never hides another pool
            errors[pool.name] = describe(exc)
            continue
        for server in listed:
            if server.gone:
                continue
            try:
                observed = ctx.control_observations.read(pool, server)
            except OSError as exc:
                errors[server.name] = f"controller observation could not be read: {describe(exc)}"
                continue
            facts = policy.ControlFacts(
                owned=labelled(server.labels, FleetValue.EPHEMERAL, pool.name),
                permanent=server.name in permanent,
                created_at=server.created_at,
                observed_at_stamp=observed,
            )
            verdict = policy.control_expiry(facts, pool.timeouts, at)
            said = None
            preservation = None
            if apply and verdict.action is policy.Action.DELETE:
                op = secrets.token_hex(6)
                ids = transitions.server_ids(server.name, server.id, pool)
                intent = transitions.line(
                    op,
                    "cassini fleet reap",
                    transitions.INTENT,
                    transitions.SERVER,
                    ids,
                    verb=transitions.DELETE,
                    rule=verdict.rule.value,
                    reading={"deadline": verdict.due_at.isoformat() if verdict.due_at else None},
                )
                try:
                    ctx.journal.append([intent])
                except OSError as exc:
                    journal_errors.append(f"expiry intent could not be recorded: {describe(exc)}")
                result = gate.control_expiry(
                    server,
                    pool,
                    provider,
                    clock,
                    control_observations=ctx.control_observations,
                    permanent_names=permanent,
                )
                if isinstance(result, gate.Deleted):
                    preservation = "final results unverified at deadline expiry; existing central archive retained"
                    said = Outcome(outcome.Code.DONE, preservation)
                    status = phases.Outcome.DONE
                elif isinstance(result, gate.Kept):
                    said = outcome.kept(result.why, result.reason)
                    status = phases.Outcome.KEPT
                else:
                    said = outcome.failed(result.why)
                    status = phases.Outcome.FAILED
                line = transitions.line(
                    op,
                    "cassini fleet reap",
                    transitions.RESULT,
                    transitions.SERVER,
                    ids,
                    verb=transitions.DELETE,
                    rule=verdict.rule.value,
                    outcome=status.value,
                    reading={"why": said.why, "preservation": preservation},
                )
                try:
                    ctx.journal.append([line])
                except OSError as exc:
                    journal_errors.append(f"expiry result could not be recorded: {describe(exc)}")
            decisions.append(Expiry(server, pool, verdict, said, preservation))
    return Reaped(ctx.config, at, apply, tuple(decisions), errors, tuple(journal_errors))
