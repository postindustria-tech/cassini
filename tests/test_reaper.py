"""The reaper's safety property is what it REFUSES to touch.

The operation it replaces was `docker network prune -f`, which has no concept
of ownership: it removes any network whose containers are merely stopped,
including a sibling tenant's. A band-aid for one leak was handed blast radius
over every project on the box.

So the tests that matter here are the negative ones. A reaper that removes
nothing is merely useless; a reaper that removes someone else's postgres is the
reason this epic exists.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from cassini import labels
from cassini.reaper import Candidate, plan
from tests import capabilities
from tests import engine_replay as er
from tests import engine_scenarios as sc


def now() -> datetime:
    return datetime(2026, 8, 13, 12, 0, 0, tzinfo=timezone.utc)


def _built(role, wid):
    """Real labels from `labels.build()`, for a role of either scope."""
    if role in labels.WORKTREE_SCOPED:
        return labels.build(role=role, wid=wid, worktree="salesagent-1210")
    return labels.build(
        role=role, wid=wid, worktree="salesagent-1210", branch="main", run_id="r1", kind=labels.Kind.TEST
    )


def container(
    *,
    name,
    role,
    started_ago=None,
    finished_ago=None,
    running=True,
    wid="sa-dead",
    attached=0,
    label_expires_delta=None,
):
    """A fake docker object exposing only what the reaper is allowed to read.

    `started_ago`/`finished_ago` are how long before `now()` Docker's own
    State.StartedAt/FinishedAt lie (cassini-rmo4.2); None is a timestamp
    Docker gave none of. `label_expires_delta` rewrites the stamped
    `cassini.expires-at` relative to `now()`: a label that decides nothing
    any more, set only by the tests that prove so.
    """
    built = _built(role, wid)
    if label_expires_delta is not None:
        built[labels.EXPIRES] = (now() + label_expires_delta).isoformat()
    return Candidate(
        name=name,
        labels=built,
        running=running,
        attachments=attached,
        started_at=None if started_ago is None else now() - started_ago,
        finished_at=None if finished_ago is None else now() - finished_ago,
    )


def network(*, name="sa-dead-net", wid="sa-dead", created_ago=None, attached=0, label_expires_delta=None):
    """A network as the listing hands it over: its own `.Created` and nothing
    else. A network has no start and no finish (cassini-18ht)."""
    built = labels.build(role=labels.Role.NET, wid=wid, worktree="salesagent-1210")
    if label_expires_delta is not None:
        built[labels.EXPIRES] = (now() + label_expires_delta).isoformat()
    return Candidate(
        name=name,
        labels=built,
        attachments=attached,
        created_at=None if created_ago is None else now() - created_ago,
    )


def foreign(name, *, running=False, extra=None):
    """Something cassini did not create. A sibling tenant's stack."""
    return Candidate(name=name, labels=extra or {"com.docker.compose.project": "argilla"}, running=running)


class TestItNeverTouchesWhatItDoesNotOwn:
    """The property that makes this safe to run on a shared box."""

    @pytest.mark.parametrize(
        "victim",
        [
            foreign("tools-postgres-1"),
            foreign("agent-stark-neo4j", running=False),
            foreign("vikunja", running=True),
            foreign("unlabelled-legacy", extra={}),
        ],
    )
    def test_a_foreign_resource_is_never_planned_for_removal(self, victim):
        """`docker network prune -f` would have taken these. It has no concept
        of ownership, and a stopped sibling container is indistinguishable to it
        from abandoned junk."""
        assert plan([victim], now=now()) == []

    def test_a_pre_migration_cassini_resource_is_left_alone(self):
        """Containers created before labelling carry no owner label. They are
        genuinely ours, but we cannot PROVE it from Docker — and acting on a
        name heuristic is what the label schema exists to replace."""
        legacy = Candidate(name="sa-858f3b3a-pg", labels={}, running=True, started_at=now() - timedelta(days=3))
        assert plan([legacy], now=now()) == []

    @pytest.mark.parametrize("running", [True, False])
    def test_a_foreign_resource_is_never_condemned_whatever_its_labels_claim(self, running):
        """cassini-rmo4.2. Every label cassini writes except the owner, a stamp
        a month past, and Docker times far older than any TTL: still not ours,
        so still nothing the reaper may decide about. Ownership is settled
        before any clock is read."""
        claims = _built(labels.Role.SLICE, "sa-dead")
        del claims[labels.OWNER]
        claims[labels.EXPIRES] = (now() - timedelta(days=30)).isoformat()
        victim = Candidate(
            name="sa-dead-slice-r1",
            labels=claims,
            running=running,
            started_at=now() - timedelta(days=30),
            finished_at=None if running else now() - timedelta(days=29),
        )
        assert plan([victim], now=now()) == []


class TestRunScopedResourcesGoByAgeAlone:
    def test_an_expired_slice_is_reaped(self):
        """Its clock is Docker's own State.StartedAt, and the slot-wait and the
        image build both happen before the container starts, so a slice past
        its hour really has been running longer than any healthy run takes."""
        c = container(name="sa-dead-tests-run-1", role=labels.Role.SLICE, started_ago=timedelta(minutes=65))
        assert [x.name for x in plan([c], now=now())] == ["sa-dead-tests-run-1"]

    def test_a_slice_still_within_its_ttl_is_left_running(self):
        c = container(name="sa-dead-tests-run-1", role=labels.Role.SLICE, started_ago=timedelta(minutes=30))
        assert plan([c], now=now()) == []

    def test_a_stamped_label_does_not_decide_a_slices_expiry(self):
        """cassini-rmo4.2: the slice's own start decides, not what was written
        on it. A label still promising five hours does not keep a slice that
        started 65 minutes ago; one that expired two hours ago does not
        condemn a slice that started ten minutes ago."""
        overdue = container(
            name="sa-dead-slice-old",
            role=labels.Role.SLICE,
            started_ago=timedelta(minutes=65),
            label_expires_delta=timedelta(hours=5),
        )
        fresh = container(
            name="sa-dead-slice-new",
            role=labels.Role.SLICE,
            started_ago=timedelta(minutes=10),
            label_expires_delta=timedelta(hours=-2),
        )
        assert [x.name for x in plan([overdue, fresh], now=now())] == ["sa-dead-slice-old"]

    def test_the_living_boundary_is_reached_at_the_ttl_and_not_before(self):
        """One rule, one operator: `>=`, the one the corpse boundary has always
        used. A slice exactly one TTL old is condemned; a second younger is not."""
        ttl = labels.TTL_BY_ROLE[labels.Role.SLICE]
        at = container(name="sa-dead-slice-at", role=labels.Role.SLICE, started_ago=ttl)
        before = container(name="sa-dead-slice-before", role=labels.Role.SLICE, started_ago=ttl - timedelta(seconds=1))
        assert [x.name for x in plan([at, before], now=now())] == ["sa-dead-slice-at"]


class TestADerivedExpiryOverridesTheLabel:
    """cassini-rmo4.2: the Done-when lines of
    docs/architecture/derived-expiry-and-run-scoped-sidecars.md that a pure
    decision can prove. The label is still stamped (cassini-02cw deletes it),
    and it decides nothing."""

    @pytest.mark.parametrize("role", [labels.Role.SLICE, labels.Role.SUPERVISOR, labels.Role.SIDECAR])
    def test_an_expired_label_does_not_condemn_a_resource_whose_derived_expiry_is_in_the_future(self, role):
        c = container(
            name=f"sa-dead-{role.value}",
            role=role,
            started_ago=timedelta(minutes=5),
            label_expires_delta=timedelta(days=-1),
        )
        assert plan([c], now=now()) == []

    @pytest.mark.parametrize("role", [labels.Role.SLICE, labels.Role.SUPERVISOR, labels.Role.SIDECAR])
    def test_an_unexpired_label_does_not_spare_a_resource_whose_derived_expiry_has_passed(self, role):
        c = container(
            name=f"sa-dead-{role.value}",
            role=role,
            started_ago=labels.TTL_BY_ROLE[role] + timedelta(minutes=1),
            label_expires_delta=timedelta(days=1),
        )
        assert [x.name for x in plan([c], now=now())] == [f"sa-dead-{role.value}"]

    def test_a_missing_start_time_is_never_treated_as_expired(self):
        """A reaper that removes what it cannot read is worse than one that
        skips it. No StartedAt and no FinishedAt is nothing to derive from."""
        c = container(name="sa-dead-tests-run-1", role=labels.Role.SLICE)
        assert plan([c], now=now()) == []

    def test_a_missing_start_time_is_never_treated_as_expired_even_with_a_stale_label(self):
        c = container(name="sa-dead-tests-run-1", role=labels.Role.SLICE, label_expires_delta=timedelta(days=-3))
        assert plan([c], now=now()) == []

    def test_an_unreadable_label_changes_nothing(self):
        """The label used to be the input. A garbled one is now not even read."""
        c = container(
            name="sa-dead-tests-run-1",
            role=labels.Role.SLICE,
            started_ago=timedelta(minutes=65),
        )
        garbled = Candidate(
            name=c.name,
            labels={**c.labels, labels.EXPIRES: "not-a-timestamp"},
            running=True,
            started_at=c.started_at,
        )
        assert [x.name for x in plan([garbled], now=now())] == ["sa-dead-tests-run-1"]

    def test_an_unknown_role_is_left_alone(self):
        """Forward compatibility: a future role this version does not know must
        not be reaped by a stale reaper still running on the box, however old
        Docker says it is."""
        c = Candidate(
            name="sa-dead-something",
            labels={
                labels.OWNER: labels.OWNER_VALUE,
                labels.ROLE: "supervisor-v2",
                labels.EXPIRES: (now() - timedelta(hours=3)).isoformat(),
            },
            running=True,
            started_at=now() - timedelta(days=2),
        )
        assert plan([c], now=now()) == []

    def test_expired_is_the_one_comparison_and_an_absent_expiry_is_never_expired(self):
        """`reaper.expired()` is what plan() and the supervisor's reaped-at-TTL
        verdict both ask (cassini-fcfa), so its boundary is the boundary."""
        from cassini import reaper

        assert reaper.expired(now(), now()) is True
        assert reaper.expired(now() + timedelta(microseconds=1), now()) is False
        assert reaper.expired(None, now()) is False


class TestARecordedReapDecidesOnDockersClockNotTheLabel:
    """cassini-rmo4.2 over a real daemon's answers: scenario reap
    (`python tests/capture.py --scenario reap`) holds two slices whose labels
    disagree with Docker's clock, so a reap that read the label would answer
    each the other way round. Replayed at the instant each was recorded at."""

    def _reap(self, monkeypatch, tmp_path, case):
        from cassini import reap

        config = tmp_path / "docker-config"
        config.mkdir(exist_ok=True)
        with er.replayed(monkeypatch, "reap", case, config_dir=str(config)) as replay:
            gone = reap.reap_expired(capabilities.observer(), capabilities.mutator(), now=sc.reap_now(case))
        return gone, [x for x in replay.served if x.method == "DELETE"]

    @staticmethod
    def _recorded_label(case: str, name: str) -> datetime:
        """The expires-at the recorded container carried, off the daemon's own
        listing reply: the non-vacuity half, read where the reaper reads it."""
        for x in er.Scenario.load("reap").cases[case].exchanges:
            if x.method == "GET" and x.path.endswith("/containers/json"):
                for row in x.json_reply() or []:
                    if f"/{name}" in row.get("Names", []):
                        return datetime.fromisoformat(row["Labels"][labels.EXPIRES])
        raise AssertionError(f"reap/{case} lists no {name}; re-record with `python tests/capture.py --scenario reap`")

    def test_a_fresh_slice_whose_label_expired_days_ago_is_not_removed(self, monkeypatch, tmp_path):
        case = "fresh-slice-stale-label"
        assert self._recorded_label(case, "sa-new-slice") < sc.reap_now(case) - timedelta(days=1), (
            "the recorded slice's label is not stale, so keeping it proves nothing about the label"
        )
        gone, removals = self._reap(monkeypatch, tmp_path, case)
        assert gone == [] and removals == [], f"a slice that started seconds ago was removed by its label: {gone}"

    def test_an_overdue_slice_whose_label_promises_days_is_removed(self, monkeypatch, tmp_path):
        case = "expired-slice"
        assert self._recorded_label(case, "sa-old-slice") > sc.reap_now(case) + timedelta(days=1), (
            "the recorded slice's label does not promise more time, so removing it proves nothing about the label"
        )
        gone, removals = self._reap(monkeypatch, tmp_path, case)
        assert gone == ["sa-old-slice"], f"a slice past its hour since it started was kept by its label: {gone}"
        assert [x.path.rsplit("/", 1)[-1] for x in removals] == ["sa-old-slice"], removals


class TestWorktreeScopedResourcesNeedMoreThanAge:
    """A sidecar is reused indefinitely, so its expiry means 'idle long enough
    to discard', not 'overdue'."""

    def test_an_expired_but_IN_USE_sidecar_survives(self):
        """The failure this prevents: removing a postgres out from under a
        running slice. Age alone would have done exactly that."""
        pg = container(name="sa-dead-pg", role=labels.Role.SIDECAR, started_ago=timedelta(hours=3), attached=1)
        assert plan([pg], now=now()) == [], "reaped a sidecar that something is still using"

    # cassini-qay.3. Two of the three migrated to tests/test_scenario_reap.py,
    # where a real sidecar and its real network sit on the daemon:
    #   an idle network goes          -> test_the_shipped_thresholds_condemn_the_idle_network_and_spare_…
    #   a live run protects its own   -> test_the_in_use_sidecar_is_spared_because_it_is_used…
    # Verified red by disabling the expiry check and by ignoring
    # `protected_wids`. The scenario version is the stronger one: it PROVES
    # the spared sidecar is past its derived expiry, so it cannot pass while
    # the protection is broken.
    #
    # The ATTACHMENTS branch stays, and it is a different mechanism from the one
    # that migrated: plan() only consults `c.attachments` for a worktree whose
    # wid is NOT protected, and no world can produce that — a world with an
    # attached sidecar has a live run holding it, which takes the protected
    # path first.


class TestThePairIsReapedAsAUnit:
    def test_an_idle_expired_pair_goes_together(self):
        """<wid>-net outliving <wid>-pg is the leak that filled Docker's bridge
        address pool and broke every worktree on the box at once."""
        pg = container(name="sa-dead-pg", role=labels.Role.SIDECAR, started_ago=timedelta(hours=2))
        net = network(name="sa-dead-net", created_ago=timedelta(hours=2))
        names = {x.name for x in plan([pg, net], now=now())}
        assert names == {"sa-dead-pg", "sa-dead-net"}

    def test_a_network_with_attachments_is_never_removed(self):
        net = network(name="sa-dead-net", created_ago=timedelta(hours=2), attached=2)
        assert plan([net], now=now()) == []


class TestTheReaperCanSeeNetworks:
    """The reaper enumerated `docker ps -a` — containers only — so a network was
    never a candidate, and cassini creates one per worktree.

    Found live: `sa-abd78d70-net`, expires-at 16:33, still on the box hours
    later. ensure_sidecar's own comment says why this matters and states the
    intent that was never wired:

        the reaper removed <wid>-pg and left <wid>-net behind, which exhausted
        Docker's bridge address pool (~31 networks) and broke every worktree on
        the box at once. Creating them in one function is what lets P2 label
        them as one unit and P4 REAP THEM AS ONE UNIT.

    Candidate already carries `attachments`, and plan() already refuses to
    remove a network something is joined to — the POLICY was written for this.
    Only the enumeration and the removal verb were missing, which is why nothing
    looked wrong: every test of the reaper's decisions passed, because the
    decisions were right about candidates it was never given.

    cassini-rmo4.2: replayed from scenario reap's `idle-network` case
    (`python tests/capture.py --scenario reap`), a real cassini-owned network
    reaped at an instant past its own `.Created` plus its TTL, the instant
    saved with the recording. These used to hand-type the listing.
    """

    CASE = "idle-network"

    def _reaped(self, monkeypatch, tmp_path):
        from cassini import reap

        config = tmp_path / "docker-config"
        config.mkdir(exist_ok=True)
        with er.replayed(monkeypatch, "reap", self.CASE, config_dir=str(config)) as replay:
            gone = reap.reap_expired(capabilities.observer(), capabilities.mutator(), now=sc.reap_now(self.CASE))
        return gone, replay.served

    def test_it_is_removed_with_the_network_verb(self, monkeypatch, tmp_path):
        """`docker rm -f <network>` fails silently — check=False — so a wrong
        verb here looks exactly like a reaper that decided not to act."""
        gone, served = self._reaped(monkeypatch, tmp_path)
        removals = [x.path for x in served if x.method == "DELETE"]
        assert gone == [sc.REAP_NETWORK], gone
        assert [p.rsplit("/", 2)[-2:] for p in removals] == [["networks", sc.REAP_NETWORK]], removals

    def test_the_listing_is_scoped_to_what_cassini_owns(self, monkeypatch, tmp_path):
        """Other tenants' networks live on this box too."""
        _, served = self._reaped(monkeypatch, tmp_path)
        listings = [x.target for x in served if x.method == "GET" and x.path.endswith("/networks")]
        assert listings, [x.target for x in served]
        assert all("cassini.owner%3Dcassini" in t or "cassini.owner=cassini" in t for t in listings), listings

    def test_a_networks_start_and_finish_stay_absent_and_its_own_creation_is_read(self, monkeypatch, tmp_path):
        """cassini-18ht, made unrepresentable (cassini-rmo4.2): a resource that
        cannot exit is never judged on an exit time. The listing hands a
        network over with no start and no finish at all, not a zero that reads
        as "exited just now", and with the one clock it does have."""
        from cassini import state

        config = tmp_path / "docker-config"
        config.mkdir(exist_ok=True)
        with er.replayed(monkeypatch, "reap", self.CASE, config_dir=str(config), allow_unused=True):
            candidates = state.reap_candidates(capabilities.observer())
        net = next(c for c in candidates if c.name == sc.REAP_NETWORK)
        assert net.started_at is None, net
        assert net.finished_at is None, net
        assert net.created_at is not None, f"the network's own .Created never reached its candidate: {net!r}"


class TestStaleDataIsPurgedToo:
    """cassini-03k.42: the box sat at 81% with ~245GB reclaimable.

    The reaper removed CONTAINERS and (since the last fix) networks, and nothing
    ever removed the per-worktree image cassini causes to be built — 18 of them,
    ~1.5GB each, one more per worktree that ever runs, against a design with
    110+ worktrees. Measured: 183.4GB of images, 133.5GB reclaimable, plus
    152.3GB of build cache with 111.4GB reclaimable, against 56GB free.

    An image is a CACHE, which is what makes this different from a network:
    removing one costs the next slice in that worktree a full rebuild, and that
    rebuild is most of what the fast path exists to avoid. So the rule is about
    DORMANCE, not age — a worktree nobody has synced for weeks is not paying for
    its cache, and a busy one keeps it however old it is.

    The decision is a pure function over facts the box already has, so the
    policy can be interrogated without a daemon and without risk — the same
    stance plan() takes for containers.
    """

    def _images(self):
        return [("sa-aaaa1111-tests", 1_500), ("sa-bbbb2222-tests", 1_500), ("other-thing", 900)]

    def test_an_image_for_a_dormant_worktree_goes(self):
        from cassini import reaper

        doomed = reaper.stale_images(self._images(), active_wids={"sa-bbbb2222"})
        assert doomed == ["sa-aaaa1111-tests"], doomed

    def test_an_image_for_an_active_worktree_stays(self):
        from cassini import reaper

        doomed = reaper.stale_images(self._images(), active_wids={"sa-aaaa1111", "sa-bbbb2222"})
        assert doomed == [], doomed

    def test_another_tenants_image_is_never_touched(self):
        """`other-thing` matches no worktree id. The box is not exclusively
        cassini's, and an unrecognised name is not an invitation."""
        from cassini import reaper

        doomed = reaper.stale_images(self._images(), active_wids=set())
        assert "other-thing" not in doomed, doomed

    def test_nothing_is_removed_when_activity_is_unknown(self):
        """active_wids=None means the probe that lists them FAILED. Purging on a
        non-observation is the disease this epic is named after — and here it
        would delete every cache on the box."""
        from cassini import reaper

        assert reaper.stale_images(self._images(), active_wids=None) == []


class TestAnOrphanedStackIsReapedToo:
    """A run's own containers are invisible to the reaper, and one burned CPU
    for 3h43m because of it.

    Observed live: sa-0a76f566-proxy-1, -adcp-server-1 and friends, `Up 4 hours
    (unhealthy)`, 11.1% CPU and 1.1GiB, with no supervisor alive for that
    worktree. `docker inspect` shows they carry NO cassini label — they are made
    by `docker compose` inside the run, so they wear compose's labels and
    nothing of ours, while _reap_candidates filters on cassini.owner. The reaper
    could see 29 containers and not one of these.

    Nothing else covers them either. remove_compose_stack runs at the START of a
    new run in the SAME worktree, so a stack nobody ever revisits lives forever.
    That is the leak the supervisor's own docstring says the reaper exists for.

    The model already knows this state — RunState.orphaned is "work running and
    no live supervisor", and `cassini top` was already SHOWING it in red. The
    reaper simply never asked.

    A GRACE PERIOD, because the stack comes up alongside its supervisor and a
    launch must not race the sweep. Well beyond any launch window, well inside
    the hours these have been observed idling.
    """

    def _stack(self, *, wid="sa-a1", minutes=90):
        from cassini import reaper

        return [
            reaper.ComposeContainer(name=f"{wid}-adcp-server-1", wid=wid, running_minutes=minutes),
            reaper.ComposeContainer(name=f"{wid}-proxy-1", wid=wid, running_minutes=minutes),
        ]

    # cassini-qay.3. Three of the five migrated to tests/test_scenario_reap.py,
    # where worlds.ORPHANED_STACK is a real compose-labelled container running
    # under a real run root with no supervisor:
    #   an unowned stack is condemned -> test_it_condemns_exactly_the_corpse_and_the_orphan_when_the_age_gates_open
    #   a live run's stack is spared  -> the same test (`live.containers["work"] not in orphans`)
    #   a young stack is spared       -> test_nothing_seconds_old_is_condemned_by_the_shipped_thresholds
    # Verified red by dropping the live-supervisor check and the grace period.
    #
    # A fourth migrated too, differently: `test_an_exited_container_is_not_the_target`
    # asserted a branch on `ComposeContainer.running` that no real caller could
    # ever set False (state.compose_candidates lists via `docker ps`, which
    # only returns running containers, and hardcoded running=True on every
    # instance it built). cassini-qay.29 removed the dead field and its check
    # rather than leave a fabricated ComposeContainer as the only thing able to
    # hold the impossible state — deleted, not migrated, because there is no
    # behaviour left to pin. The `None` probe-failed branch below is real and
    # stays: the scenario asserts the probe SUCCEEDED, because a scenario over a
    # failed probe proves nothing.
    def test_nothing_is_condemned_when_supervisors_are_unknown(self):
        """None means the probe FAILED. Reaping every run's stack on a reading
        that did not happen is the disease this epic is named after, with the
        worst possible blast radius."""
        from cassini import reaper

        assert reaper.orphaned_stacks(self._stack(), live_supervisor_wids=None) == []


# DELETED by cassini-qay.3: TestACorpseNeverOutlivesTheLiving.
#
# It handed plan() a Candidate with `exited_minutes` typed in by hand, which is
# the one number the whole corpse branch turns on and the one number no test in
# the suite had ever obtained from Docker — the 3-field listing stub in
# tests/test_lifecycle.py made it 0 everywhere. All three cases now run the real
# chain (real container -> real `docker inspect` FinishedAt -> reaper.plan) in
# tests/test_scenario_reap.py:
#   a corpse past the TTL goes  -> test_it_condemns_exactly_the_corpse_and_the_orphan_when_the_age_gates_open
#   a fresh corpse stays        -> test_nothing_seconds_old_is_condemned_by_the_shipped_thresholds
#   a living supervisor stays   -> the same two, on worlds.LIVE_RUN's supervisor
# Verified red by removing the corpse branch, by zeroing CORPSE_TTL, and by
# making the branch ignore `running`. (`exited_minutes` itself is gone since
# cassini-rmo4.2: a corpse carries Docker's FinishedAt.)
class TestANetworkIsNeverJudgedAsACorpse:
    """cassini-qay.27, cassini-18ht, and cassini-rmo4.2's acceptance: a
    resource that cannot exit is never judged on an exit time.

    A network used to carry the container-shaped `exited_minutes`, and a
    default of 0 read as "exited 0 minutes ago"; only an arithmetic accident in
    the shipped CORPSE_TTL (0 * 60 >= 3600 is False) kept the corpse branch off
    a live run's own network. Now a network is handed over with its own
    `.Created` and no start or finish at all, so the corpse rule has nothing to
    read for it at any CORPSE_TTL, and its expiry is its creation plus its
    role's TTL (docs/architecture/derived-expiry-and-run-scoped-sidecars.md).
    """

    def _live_supervisor(self, *, wid):
        built = labels.build(role=labels.Role.SUPERVISOR, wid=wid, worktree=wid, run_id="r1")
        return Candidate(name=f"{wid}-supervisor-1", labels=built, running=True, started_at=now())

    def test_a_live_runs_network_survives_even_at_a_zeroed_corpse_ttl(self, monkeypatch):
        from cassini import reaper

        monkeypatch.setattr(reaper, "CORPSE_TTL", timedelta(0))
        net = network(name="sa-x-net", wid="sa-x", created_ago=timedelta(minutes=5))
        sup = self._live_supervisor(wid="sa-x")
        assert plan([sup, net], now=now()) == [], "a live run's own network was condemned by the corpse branch"

    def test_a_networks_expiry_is_its_own_creation_plus_its_ttl_whatever_corpse_ttl_says(self, monkeypatch):
        """Judged by its own `.Created` clock, not by CORPSE_TTL: a network one
        TTL old goes even with CORPSE_TTL stretched to a day, and one a minute
        younger stays even with CORPSE_TTL at zero."""
        from cassini import reaper

        ttl = labels.TTL_BY_ROLE[labels.Role.NET]
        old = network(name="sa-old-net", wid="sa-old", created_ago=ttl)
        young = network(name="sa-young-net", wid="sa-young", created_ago=ttl - timedelta(minutes=1))
        for corpse_ttl in (timedelta(0), timedelta(days=1)):
            monkeypatch.setattr(reaper, "CORPSE_TTL", corpse_ttl)
            assert [x.name for x in plan([old, young], now=now())] == ["sa-old-net"], corpse_ttl

    def test_a_network_with_no_readable_creation_is_never_condemned(self):
        """Absent data is never "expired", whatever the label says."""
        net = network(name="sa-x-net", wid="sa-x", label_expires_delta=timedelta(days=-2))
        assert plan([net], now=now()) == []


class TestForeignButRecognizableIsReportedNotReaped:
    """cassini-qay.19. adcp-innet-<pid> and its kin — real containers 19 of
    them reached four weeks unnoticed, because they carry no cassini label
    (invisible to _reap_candidates) and no working_dir under a cassini root
    (invisible to _compose_candidates). This does not reap them — nothing may,
    per this module's own refusal of a blanket prune — it only names them.
    """

    def test_a_recognizable_unowned_project_is_reported(self):
        from cassini import reaper

        found = reaper.foreign_but_recognizable([("adcp-innet-12345", False)])
        assert found == ["adcp-innet-12345"]

    def test_a_cassini_owned_project_is_never_reported_even_if_name_matches(self):
        """The name alone is not what makes something foreign — a real
        cassini-launched adcp-* stack must not be reported about itself."""
        from cassini import reaper

        found = reaper.foreign_but_recognizable([("adcp-innet-12345", True)])
        assert found == []

    def test_an_unrecognized_name_is_left_alone(self):
        """The whole point of the narrow prefix: a same-shaped stack another
        tenant on the shared box legitimately owns (argilla, vikunja) is not
        this tool's business, named or not."""
        from cassini import reaper

        found = reaper.foreign_but_recognizable([("vikunja-stack-1", False)])
        assert found == []


class TestTheThresholdsThemselvesAreTheOnesShipped:
    """The two numbers every age decision is measured against, pinned as VALUES.

    Everything else in this file asserts a decision RELATIVE to a threshold, so
    it stays green if the threshold itself moves: a corpse 61 minutes dead is
    condemned and one 5 minutes dead is spared for a CORPSE_TTL of one hour, of
    thirty minutes, or of six. The scenario harness (tests/test_scenario_reap.py)
    makes that gap visible rather than theoretical — it reaches the corpse and
    orphan branches by monkeypatching these two constants to zero, which is only
    safe as a testing device while something independent says what they are in
    production.

    Both are POLICY, arrived at from observation: an hour because no healthy run
    exceeds it (an owner-confirmed fact about this box) and because a stack comes
    up alongside its supervisor, so a shorter grace would sweep runs as they
    start. Changing either is a decision, and a decision no test notices is how a
    reaper acquires a blast radius nobody chose.
    """

    def test_a_corpse_is_judged_against_the_same_hour_as_the_living(self):
        from cassini import reaper

        assert reaper.CORPSE_TTL == labels.DEFAULT_TTL
        assert reaper.CORPSE_TTL == timedelta(hours=1)

    def test_a_stack_gets_a_full_hour_before_it_is_called_abandoned(self):
        from cassini import reaper

        assert reaper.ORPHAN_GRACE_MINUTES == 60

    def test_the_boundary_is_reached_at_the_threshold_and_not_before(self):
        """`>=`, at exactly the threshold. A second either side of an
        off-by-one here is a corpse that lingers past its hour or one swept
        early. The supervisor started hours ago, well inside its own six-hour
        TTL, so only its FinishedAt can decide."""
        from cassini import reaper

        def corpse(dead_for):
            return container(
                name="sa-a1-supervisor-abc",
                role=labels.Role.SUPERVISOR,
                wid="sa-a1",
                running=False,
                started_ago=timedelta(hours=2),
                finished_ago=dead_for,
            )

        assert plan([corpse(reaper.CORPSE_TTL)], now=now()) != []
        assert plan([corpse(reaper.CORPSE_TTL - timedelta(seconds=1))], now=now()) == []

        def stack(minutes):
            return [reaper.ComposeContainer(name="sa-a1-tests-1", wid="sa-a1", running_minutes=minutes)]

        assert reaper.orphaned_stacks(stack(60), live_supervisor_wids=set()) != []
        assert reaper.orphaned_stacks(stack(59), live_supervisor_wids=set()) == []

    def test_a_corpse_is_judged_from_when_it_finished_not_when_it_started(self):
        """The reason CORPSE_TTL exists: a supervisor that ran for thirteen
        seconds must not sit on the box for its living six hours. Started five
        hours ago and finished two hours ago: past its corpse hour, inside its
        living six."""
        c = container(
            name="sa-a1-supervisor-abc",
            role=labels.Role.SUPERVISOR,
            wid="sa-a1",
            running=False,
            started_ago=timedelta(hours=5),
            finished_ago=timedelta(hours=2),
        )
        assert [x.name for x in plan([c], now=now())] == ["sa-a1-supervisor-abc"]

    def test_a_paused_container_is_not_judged_on_the_exit_of_an_earlier_run(self):
        """A container stopped once and started again keeps its old FinishedAt.
        Paused now, it is not "running", yet it is not done: its last start is
        newer than that finish, so it is judged as living, from that start,
        and keeps the protections a living resource gets. Started ten minutes
        ago, an old exit of three hours ago condemns nothing."""
        paused = container(
            name="sa-a1-slice-paused",
            role=labels.Role.SLICE,
            wid="sa-a1",
            running=False,
            started_ago=timedelta(minutes=10),
            finished_ago=timedelta(hours=3),
        )
        assert plan([paused], now=now()) == []

    def test_a_paused_sidecar_of_a_busy_worktree_keeps_its_protection(self):
        """The same shape on a sidecar past its living TTL: judged as living,
        so the running slice of its worktree still protects it, where the old
        exit read as a corpse would have skipped every protection."""
        paused = container(
            name="sa-a1-pg",
            role=labels.Role.SIDECAR,
            wid="sa-a1",
            running=False,
            started_ago=timedelta(hours=2),
            finished_ago=timedelta(hours=5),
        )
        busy = container(name="sa-a1-slice-r1", role=labels.Role.SLICE, wid="sa-a1", started_ago=timedelta(minutes=5))
        assert plan([paused, busy], now=now()) == []

    def test_a_stopped_container_whose_finish_is_unreadable_is_judged_on_its_start(self):
        """No FinishedAt (an inspect that raced the container's exit, say) is not
        "finished just now": the start is still Docker's, and the role's own TTL
        from it decides, as it would have for the label stamped at its start."""
        young = container(
            name="sa-a1-slice-young",
            role=labels.Role.SLICE,
            wid="sa-a1",
            running=False,
            started_ago=timedelta(minutes=10),
        )
        old = container(
            name="sa-a1-slice-old",
            role=labels.Role.SLICE,
            wid="sa-a1",
            running=False,
            started_ago=timedelta(minutes=90),
        )
        assert [x.name for x in plan([young, old], now=now())] == ["sa-a1-slice-old"]


class TestNoDeadCodeIsClaimedAsAShippedMitigation:
    """cassini-ccxq. The module docstring claimed `host_stats_monitors()` is
    'report-only — surfaced to a human, never removed by this module'. Surfaced
    to nobody: `main.reap()` never calls it, and grep across cassini/ finds only
    its own def and the docstring's claim. That is a structural disease, not a
    behavioral one — there is no `ps`-derived data flowing through it live for a
    behavioral repro to exercise, so the failing artifact is a guard against the
    disease itself: dead code and a false claim that it runs.
    """

    def test_no_hand_started_monitor_reporting_survives_undelivered(self):
        """cassini-bvc's mitigation (eight abandoned `cassini stats` processes
        drove load average from ~1 to 18.81) was written and never wired up.
        Resolution: remove the unwired code rather than keep documenting a
        mitigation that does not run — so the symbol must be gone, not merely
        unclaimed."""
        from cassini import reaper

        assert not hasattr(reaper, "host_stats_monitors")
        assert not hasattr(reaper, "HostProcess")
        assert not hasattr(reaper, "_STATS_INVOCATION")

    def test_the_module_docstring_no_longer_claims_the_removed_mitigation(self):
        from cassini import reaper

        assert "host_stats_monitors" not in (reaper.__doc__ or "")
