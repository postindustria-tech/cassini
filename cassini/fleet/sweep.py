"""Find the builders a killed bake left behind (cassini-9rx5.23).

`cassini fleet bake` deletes its builder on every exit path but SIGKILL, and
the next bake sweeps one left that way (bake.plan). Bakes are rare, so such
a builder could bill for days before the next one. Reconcile runs every two
minutes from cron, and calls sweep() to find them sooner.

A builder is stale by the one rule bake.plan() asks too
(domain.stale_builder over policy.stale_builder, cassini-2i57.4): labelled
cassini.fleet=builder for its pool, and past the deadline its bake labelled
it with (cassini.deadline: created plus policy.builder_budget of that bake's
--timeout-minutes, cassini-9rx5.39), or, without a deadline label that reads
as one, created longer ago than the longest budget any bake can have
(policy.LONGEST_BAKE, 610 minutes, cassini-2i57.27). Nothing else is
swept. A server without those labels is never touched, whoever created it.

This module only lists, through the ports.CloudReader it is handed, which
has no delete to call (cassini-2i57.9). It returns the stale builders, and
reconcile deletes each one through the delete gate (gate.delete_builder),
which lists the pool's builders again at its own clock first: one a bake
owns again by then is kept. Reconcile is its only caller, and deletes only
with --apply.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime

from cassini.fleet import domain, policy
from cassini.fleet.domain import CloudServer, FleetValue, Pool, Selector
from cassini.fleet.outcome import Outcome, describe
from cassini.fleet.ports import CloudReader


@dataclass(frozen=True)
class StaleBuilder:
    pool: str
    server: CloudServer
    # None until its deletion is asked (a dry run, or a sweep that only
    # lists); DONE; kept, why the gate kept it after all: read again before
    # its delete, it was no stale builder any more (cassini-2i57.9); or
    # failed: the provider refused the deletion, or the builder could not be
    # read again before it.
    outcome: Outcome | None = None


@dataclass(frozen=True)
class Swept:
    """What one sweep found, and what was done with it."""

    builders: tuple[StaleBuilder, ...] = ()
    # Why a pool's builders could not be listed, by pool name.
    errors: Mapping[str, str] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return bool(self.errors) or any(b.outcome is not None and b.outcome.failed for b in self.builders)


def sweep(
    pools: Sequence[Pool],
    readers: Callable[[Pool], CloudReader],
    now: datetime,
    *,
    skip: Collection[str] = (),
) -> Swept:
    """List each pool's builders through its own provider, and return the
    ones stale at `now`, oldest first, none of them deleted.

    A pool named in `skip` (one whose servers could not be listed) is not
    swept: its provider is already failing, and the caller reports that. A
    listing that fails does not raise; `errors` says why.
    """
    found: list[StaleBuilder] = []
    errors: dict[str, str] = {}
    for pool in pools:
        if pool.name in skip:
            continue
        try:
            servers = readers(pool).list_servers(Selector.of(FleetValue.BUILDER, pool.name))
        except Exception as exc:  # noqa: BLE001 -- reported per pool, never swallowed
            errors[pool.name] = describe(exc)
            continue
        found += [
            StaleBuilder(pool.name, server)
            for server in sorted(servers, key=lambda s: policy.newest_key(s.created_at, s.id))
            if domain.stale_builder(server, pool.name, now)
        ]
    return Swept(tuple(found), errors)
