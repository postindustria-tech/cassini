"""What the reaper CONDEMNS in a world of real containers, and what it spares.

cassini-qay.2, steps 6 and 7. The chain driven here is the whole real one:

    real container -> real `docker ps` 3-field listing -> real `docker
    inspect` .State.StartedAt/.FinishedAt (and a network's .CreatedAt) ->
    reaper.Candidate -> reaper.plan()

(cassini-8mau replaced the original chain's fourth field, a `.Status` prose
string reversed by a hand-rolled `lifecycle._minutes_from_since`, with a real
timestamp from a separate batched inspect -- both now-deleted names survive
only in this historical note.)

Nothing is constructed. The existing tests of these decisions hand `plan()`
hand-built Candidates, and the existing test of the listing
(tests/test_lifecycle.py:498) feeds it a stub with no age input at all, so
the corpse rule was once unreachable from `_reap_candidates` anywhere.

## Two ways to reach an age a world seconds old does not have

Every decision is gated on an age Docker itself keeps: a living resource on its
State.StartedAt (a network on its .Created) plus its TTL, a corpse on its
State.FinishedAt plus CORPSE_TTL, and an orphaned stack on its CreatedAt plus
ORPHAN_GRACE_MINUTES. A world built seconds ago has none of those ages. Two
substitutions reach them, and neither is a fake input:

- the POLICY THRESHOLD moves (`monkeypatch.setattr` on two module constants),
  for the corpse and orphan gates;
- the INSTANT moves (`plan(now=...)`), set from a timestamp Docker reported for
  the resource itself, for a living resource's TTL (cassini-rmo4.2).

Every INPUT stays real. The alternative — asserting the positive over a
hand-built Candidate — pins the first link and the last two separately and
never the JOIN, which is precisely the shape of the 3-field-stub bug: a fresh
corpse once yielded an age of 0, bit-identical to the regression.

## SAFETY — read before changing anything here

`reaper.plan()` decides what gets DESTROYED. It must never be computed over the
developer's own daemon. The addressing is:

    DOCKER_HOST=tcp://127.0.0.1:<dind-port>   SET
    CASSINI_LOCAL                             NOT SET

`CASSINI_LOCAL=1` makes `runtime.on_workload_host()` true, and
`runtime.docker_env()` (cassini/runtime.py:234) then does
`env.pop("DOCKER_HOST")` — correct for production, lethal here, because the dind
address would be discarded and the verdict computed over the real machine. The
incantation therefore lives in `worlds.aim_cassini_at()`, which does not assert
on the env dict at all: it asks which daemon `runtime.docker_env()` actually
REACHES and refuses unless the answer is the dind container the fixture started.
Verify the outcome, never the intent.

Nothing in this file executes a removal. `reap_expired`, `remove_compose_stack`
and `kill_supervisor` are never called; `capture.passthrough` refuses a
destructive verb by default, which is why the listing is teed through it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from cassini import labels as lbl
from cassini import reaper
from cassini import state as state_mod
from tests import capabilities, capture, worlds

pytestmark = pytest.mark.capture

requires_daemon = pytest.mark.skipif(not capture.daemon_name(), reason="no local Docker daemon")


@pytest.fixture
def reaping(scenario_daemon, built_worlds, monkeypatch):
    """cassini's own runtime, aimed at the scenario daemon and PROVEN to be there.

    Depends on built_worlds so the world exists before any listing runs: a reap
    assertion over an empty daemon is green over nothing at all.
    """
    worlds.aim_cassini_at(monkeypatch, scenario_daemon)
    return scenario_daemon


def _names(candidates) -> set[str]:
    return {c.name for c in candidates}


def _stamped(c) -> datetime:
    """The `cassini.expires-at` a candidate was created with, read off its raw
    label: nothing in cassini/ reads it back since cassini-rmo4.2, so only a
    test proving it decides nothing does."""
    return datetime.fromisoformat(c.labels[lbl.EXPIRES])


@requires_daemon
def test_the_reap_listing_really_carries_three_fields_and_a_real_exit_timestamp(reaping, built_worlds) -> None:
    """The listing production asks for, as the daemon actually answers it.

    cassini-8mau: `{{.Names}}\t{{.State}}\t{{.Labels}}` — three fields, not
    four. The age a corpse is judged on no longer comes from a fourth,
    English-prose field on THIS listing; it comes from a SEPARATE, batched
    `docker inspect --format {{.Name}}\t{{.State.StartedAt}}\t{{.State.FinishedAt}}`
    call. tests/test_lifecycle.py's structural guard
    (test_the_reap_listing_no_longer_reimplements_dockers_duration_parser)
    pins the format string with a faked docker_cli; this is that same
    assertion against what the REAL daemon answers, plus the corpse's real
    exit timestamp the inspect call recovers.

    cassini-rmo4.1: the batched inspect now covers EVERY name the listing
    found, not just the non-running ones — `.State.StartedAt` is what
    `labels.derive_expiry()` derives a resource's expiry from, and that is
    meaningful for a still-running container (the ordinary case `plan()`
    judges), not only a corpse.

    Teed through `capture.passthrough`, which refuses a destructive verb: the
    bytes asserted on are the bytes the real docker returned, not a fixture.
    """
    unaged: list[str] = []
    with capture.passthrough(reaping.host) as calls:
        candidates = state_mod.reap_candidates(capabilities.observer(), unaged=unaged)

    ps = [c for c in calls if c["argv"][:2] == ["ps", "-a"]]
    assert len(ps) == 1, f"expected exactly one `docker ps -a` listing, got {[c['argv'] for c in calls]}"
    lines = [line for line in str(ps[0]["stdout"]).splitlines() if line.strip()]
    assert lines, "the owner-filtered listing returned nothing; this test would prove nothing"

    for line in lines:
        parts = line.split("\t")
        assert len(parts) == 3, f"expected 3 tab-separated fields, got {len(parts)}: {line!r}"

    state = {line.split("\t")[0]: line.split("\t")[1] for line in lines}
    corpse = built_worlds["expired-corpse"].containers["supervisor"]
    assert state[corpse] == "exited", state[corpse]

    live = built_worlds["live-run"].containers["supervisor"]
    assert state[live] == "running", state[live]

    # The exit/start moments come from a SEPARATE, batched inspect — never
    # from this listing — and it now covers every name the listing found,
    # running or not (cassini-rmo4.1).
    inspects = [c for c in calls if c["argv"][:1] == ["inspect"]]
    assert len(inspects) == 1, f"expected exactly one batched `docker inspect`, got {[c['argv'] for c in calls]}"
    assert corpse in inspects[0]["argv"], (
        f"the corpse was never inspected for its real exit time: {inspects[0]['argv']}"
    )
    assert live in inspects[0]["argv"], (
        f"the still-running container was never inspected for its real start time: {inspects[0]['argv']}"
    )
    inspect_lines = [line for line in str(inspects[0]["stdout"]).splitlines() if line.strip()]
    by_name = {parts[0]: parts[1:] for parts in (line.split("\t") for line in inspect_lines)}
    started, finished = {name: v[0] for name, v in by_name.items()}, {name: v[1] for name, v in by_name.items()}
    assert finished[f"/{corpse}"].strip(), (
        f"{{{{.State.FinishedAt}}}} was empty for {corpse!r} — a corpse can never be aged"
    )
    assert not finished[f"/{corpse}"].startswith("0001-01-01"), (
        f"the corpse's FinishedAt is docker's zero value ({finished[f'/{corpse}']!r}) — it was never really "
        "exited by the time this listing ran"
    )
    assert started[f"/{live}"].strip() and not started[f"/{live}"].startswith("0001-01-01"), (
        f"the live container's real StartedAt was not recovered: {started[f'/{live}']!r}"
    )

    # And the Candidate really carries what the row said: the corpse its real
    # exit, the live container its real start and no exit at all, and each
    # network its own creation and nothing else (cassini-18ht, cassini-rmo4.2).
    by_candidate = {c.name: c for c in candidates}
    assert by_candidate[corpse].running is False
    assert by_candidate[live].running is True
    assert by_candidate[live].finished_at is None, "a running container must never carry an exit time"
    assert by_candidate[live].started_at is not None, "a running container's Candidate must carry its real StartedAt"
    assert by_candidate[corpse].started_at is not None, "a corpse's Candidate must carry its real StartedAt too"
    assert by_candidate[corpse].finished_at is not None, "a corpse's Candidate must carry its real FinishedAt"
    for net in (c for c in candidates if c.parsed.role is lbl.Role.NET):
        assert net.started_at is None and net.finished_at is None, f"a network carries a start or exit: {net!r}"
        assert net.created_at is not None, f"a network's own .CreatedAt never reached its candidate: {net!r}"
    assert corpse not in unaged, f"the corpse was reported as having no readable age: {unaged!r}"


@requires_daemon
def test_it_condemns_exactly_the_corpse_and_the_orphan_when_the_age_gates_open(
    reaping, built_worlds, monkeypatch
) -> None:
    """THE test. The whole real chain, with only the two thresholds moved.

    Set to zero, `plan()` must condemn every cassini-owned container that has
    EXITED — the corpse this world is named for, the finished runs' supervisors,
    the older of the two runs in one worktree — and `orphaned_stacks()` must
    condemn the work still running with nobody owning it. Neither may touch the
    live run, the sidecar and network a live run is using, or another tenant.
    A living resource is judged on its own start, which is seconds ago, so the
    idle warm sidecar is not condemned here either: its turn comes in
    test_the_shipped_thresholds_condemn_the_idle_network_and_spare_a_fresh_sidecar_despite_its_stale_label.

    The expected set is enumerated from the worlds rather than filtered out of
    the answer, because a filter derived from the answer cannot disagree with it.

    CONTAINERS only — a network is excluded from `doomed` above rather than
    pinned as condemned-or-spared here, to keep this world-heavy suite's one
    real-daemon test about container age gates, not network protection. That
    a network is never judged as a corpse is pinned through the real listing
    (tests/test_reaper.py::TestTheReaperCanSeeNetworks, over a recording)
    and as a decision (TestANetworkIsNeverJudgedAsACorpse): it carries no exit
    time for the corpse rule to read, at any CORPSE_TTL (cassini-18ht,
    cassini-rmo4.2).
    """
    monkeypatch.setattr(reaper, "ORPHAN_GRACE_MINUTES", 0)
    monkeypatch.setattr(reaper, "CORPSE_TTL", timedelta(0))

    candidates = state_mod.reap_candidates(capabilities.observer())
    doomed = {c.name for c in reaper.plan(candidates) if c.parsed.role is not lbl.Role.NET}

    finished = built_worlds["finished-run"]
    expected = {
        # exited, and cassini's own
        built_worlds["expired-corpse"].containers["supervisor"],
        finished.containers["supervisor"],
        *(built_worlds[f"finished-run-{i}"].containers["supervisor"] for i in range(2, 6)),
        built_worlds["two-runs-one-worktree"].containers["supervisor-old"],
        # The second repo's run (cassini-os0) contributes an exited supervisor
        # too. Enumerated rather than exempted: what the reaper judges is the
        # container's OWN state, and this one is as exited as the rest — that
        # the world exists to say something about the phase display changes
        # nothing here, and an exemption would be the first place a real
        # regression could hide.
        built_worlds["second-repo-stack"].containers["supervisor"],
        # cassini-zn0's finished-run world contributes an exited supervisor on
        # exactly the same terms, and the LIVE slice beside it does not spare
        # it: `protected_wids` guards WORKTREE_SCOPED roles (the warm sidecar
        # and its network), never a corpse. Enumerated rather than exempted,
        # for the reason given just above. Its sibling world
        # (slice-beside-a-full-run) contributes nothing here — both of its
        # supervisors are running.
        built_worlds["slice-beside-a-finished-run"].containers["supervisor-run"],
    }
    assert doomed == expected

    live = built_worlds["live-run"]
    for spared in (
        live.containers["supervisor"],
        live.containers["sidecar"],
        built_worlds["two-runs-one-worktree"].containers["supervisor-new"],
        built_worlds["warm-sidecar"].containers["sidecar"],
    ):
        assert spared not in doomed, f"{spared} is alive and seconds old, and was condemned"

    compose, live_supervisors = state_mod.compose_candidates(capabilities.observer())
    assert live_supervisors is not None, "the live-supervisor probe failed; the policy would condemn nothing"
    orphans = _names(reaper.orphaned_stacks(compose, live_supervisor_wids=live_supervisors))

    assert orphans == {
        built_worlds["orphaned-stack"].containers["work"],
        # Its supervisor exited: the stack is still up with nobody owning it,
        # which is the same finding as a stack that never had one.
        finished.containers["work"],
        # The second repo's stack, for exactly the same reason — and it is the
        # proof that the orphan rule was never salesagent-specific: these three
        # are named `api`, `redis` and `worker` and are found by the run root,
        # not by any name cassini ships. What COULD not see them was the phase
        # display, which is what cassini-os0 fixes.
        *(built_worlds["second-repo-stack"].containers[k] for k in ("api", "redis", "worker")),
    }
    assert live.containers["work"] not in orphans, "a live run's own work container was called an orphan"
    for name in built_worlds["foreign-tenant"].containers.values():
        assert name not in orphans and name not in doomed


@requires_daemon
def test_the_in_use_sidecar_is_spared_because_it_is_used_and_not_because_it_is_fresh(reaping, built_worlds) -> None:
    """Non-vacuity. The live run's sidecar and network really ARE past expiry.

    `plan()` spares them through `protected_wids` — a running supervisor keeps
    its worktree's furniture alive regardless of its own expiry. If they were
    judged at an instant before their expiry instead, this would pass while
    the protection was broken: removing a postgres out from under a running
    test is the failure the whole design exists to avoid, and the network half
    of it once exhausted Docker's bridge pool and broke every worktree on the
    box at once.

    cassini-rmo4.2: the expiry is the pair's own State.StartedAt and .Created
    plus their TTL, read from Docker, and they are judged at the instant the
    later of the two passes. Their labels, stamped in the past, decide
    nothing. The SHIPPED thresholds, deliberately: this is a statement about
    the expiry rule and the protection, and nothing here needs an age gate
    opened.
    """
    live = built_worlds["live-run"]
    candidates = {c.name: c for c in state_mod.reap_candidates(capabilities.observer())}
    pair = [candidates[name] for name in (live.containers["sidecar"], live.networks[0])]
    expiries = [reaper.expiry(c) for c in pair]
    assert all(e is not None for e in expiries), f"the live run's pair carries no derivable expiry: {pair!r}"
    now = max(e for e in expiries if e is not None)

    for c, expires in zip(pair, expiries, strict=True):
        assert c.parsed.role in lbl.WORKTREE_SCOPED
        assert c.parsed.wid == live.wid
        assert reaper.expired(expires, now), f"{c.name} has not expired at {now}; this test would be vacuous"

    doomed = _names(reaper.plan(candidates.values(), now=now))
    assert live.containers["sidecar"] not in doomed
    assert live.networks[0] not in doomed


@requires_daemon
def test_nothing_seconds_old_is_condemned_by_the_shipped_thresholds(reaping, built_worlds) -> None:
    """With the real 60-minute gates and the real clock, a world seconds old
    loses nothing.

    Not the corpse that died seconds ago, not the orphan running for seconds,
    and not the warm sidecar and its network either, whose labels claim they
    expired two hours ago: since cassini-rmo4.2 a label decides nothing, and
    Docker's own clock says they started seconds ago.
    """
    candidates = state_mod.reap_candidates(capabilities.observer())
    warm = built_worlds["warm-sidecar"]
    stale = [c for c in candidates if c.name in (warm.containers["sidecar"], warm.networks[0])]
    assert len(stale) == 2 and all(_stamped(c) < datetime.now(timezone.utc) for c in stale), (
        f"the warm pair's labels are not stale, so sparing it proves nothing about the label: {stale!r}"
    )

    assert _names(reaper.plan(candidates)) == set(), "something seconds old was condemned by the shipped thresholds"

    compose, live_supervisors = state_mod.compose_candidates(capabilities.observer())
    assert live_supervisors is not None
    assert reaper.orphaned_stacks(compose, live_supervisor_wids=live_supervisors) == [], (
        "a stack running for seconds is not abandoned; the shipped grace is an hour"
    )


@requires_daemon
def test_the_shipped_thresholds_condemn_the_idle_network_and_spare_a_fresh_sidecar_despite_its_stale_label(
    reaping, built_worlds
) -> None:
    """The Done-when line of docs/architecture/derived-expiry-and-run-scoped-sidecars.md,
    on a real daemon (cassini-rmo4.2).

    The warm-sidecar world's sidecar and network carry labels stamped two
    hours in the past. At the real clock, seconds after the world was built,
    the sidecar is spared: its own State.StartedAt is fresh, and the stale
    label condemns nothing. At the instant the idle network's own `.Created`
    plus its TTL passes, read from Docker, the network is condemned by the
    shipped policy, with nothing monkeypatched, while the live run's network,
    just as old, is spared because its run is using it.
    """
    warm = built_worlds["warm-sidecar"]
    live = built_worlds["live-run"]
    candidates = {c.name: c for c in state_mod.reap_candidates(capabilities.observer())}
    sidecar, network = candidates[warm.containers["sidecar"]], candidates[warm.networks[0]]

    assert _stamped(sidecar) < datetime.now(timezone.utc), f"the warm sidecar's label is not stale: {sidecar!r}"
    assert sidecar.name not in _names(reaper.plan(candidates.values())), (
        "a sidecar whose real State.StartedAt is seconds old was condemned by its stale label"
    )

    when = reaper.expiry(network)
    assert when is not None and network.created_at is not None, f"the idle network carries no .Created: {network!r}"
    doomed = _names(reaper.plan(candidates.values(), now=when))
    assert network.name in doomed, f"the idle network was not condemned at its own expiry {when}: {doomed}"
    assert live.networks[0] not in doomed, "the live run's own network was condemned while its run was using it"


@requires_daemon
def test_a_foreign_tenant_is_never_even_a_candidate(reaping, built_worlds) -> None:
    """Not spared by a decision — never reachable by one.

    Two containers, both carrying compose labels and no cassini label at all (the
    shape verified against a real stack: compose writes ten labels and none of
    them is ours). One of them has `cassini` INSIDE its working_dir path while
    living outside both run roots — the trap found live on this machine, where a
    scratchpad path containing the substring would be claimed by any ownership
    check that grepped the label blob instead of prefix-matching the root.
    """
    candidates = state_mod.reap_candidates(capabilities.observer())
    compose, _live = state_mod.compose_candidates(capabilities.observer())

    assert candidates, "the owner-filtered listing was empty; absence would prove nothing"
    assert compose, "the compose listing was empty; absence would prove nothing"

    tenant = built_worlds["foreign-tenant"]
    for name in tenant.containers.values():
        assert name not in _names(candidates), f"{name} carries no cassini label and must not be a candidate"
        assert name not in _names(compose), f"{name} is not under a run root and must not be attributed to cassini"
