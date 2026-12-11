"""The label schema, and the mistakes it must make unrepresentable.

Labels are how Docker becomes the source of truth, so the thing worth guarding
is not that `build()` returns a dict — it is that the dict cannot carry a lie.

Docker labels are IMMUTABLE (`docker container update` has no `--label`), and
`ensure_sidecar()` reuses a running `<wid>-pg` across many runs. So a `run-id`
or `branch` stamped on a sidecar at first create would freeze while reality
moved on — sa-run.meta's exact failure, relocated into the mechanism built to
replace it, where it would be harder to doubt because a label looks
authoritative.

Hence the rule these tests enforce: **a resource carries only facts that are
true for its whole lifetime.** `worktree` and `wid` are both pure functions of
the same immutable root path, so both are lifetime-stable. `branch` and
`run-id` are not — they change under a warm sidecar.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from cassini import labels


class TestTheSchemaIsNamespacedAndComplete:
    def test_every_key_is_namespaced(self):
        built = labels.build(
            role=labels.Role.SLICE,
            wid="sa-deadbeef",
            worktree="salesagent-1210",
            branch="main",
            run_id="abc123",
            kind=labels.Kind.TEST,
        )
        assert built, "build() returned nothing"
        assert all(k.startswith("cassini.") for k in built), f"unnamespaced keys: {sorted(built)}"

    def test_owner_is_always_present(self):
        """The reaper's scope. Anything without it is not ours to touch, and
        `docker network prune -f` having no concept of ownership is what gave
        the old cleanup blast radius over every tenant on the box."""
        for role in labels.Role:
            # Run-scoped roles require a run_id; worktree-scoped roles refuse
            # one. Passing the same args to both would test the refusal, not
            # the owner label.
            extra = (
                {}
                if role in labels.WORKTREE_SCOPED
                else {"branch": "main", "run_id": "abc123", "kind": labels.Kind.TEST}
            )
            built = labels.build(role=role, wid="sa-deadbeef", worktree="salesagent-1210", **extra)
            assert built[labels.OWNER] == labels.OWNER_VALUE, f"role={role.value} has no owner label"

    def test_kind_distinguishes_a_full_run_from_a_test_slice(self):
        """Owner requirement (cassini-03k.2.3): sa-top cannot today tell a full
        run from an ad-hoc slice except by inference, and works around it with an
        `ad_hoc` heuristic — the two-sources-of-truth pattern this epic exists to
        kill. A first-class label lets any observer read it off Docker."""
        run = labels.build(
            role=labels.Role.SLICE, wid="sa-deadbeef", worktree="wt", branch="main", run_id="r1", kind=labels.Kind.RUN
        )
        test = labels.build(
            role=labels.Role.SLICE, wid="sa-deadbeef", worktree="wt", branch="main", run_id="r1", kind=labels.Kind.TEST
        )
        assert run[labels.KIND] == "run"
        assert test[labels.KIND] == "test"


class TestLifetimeStableFactsOnly:
    """The decision this schema turns on."""

    @pytest.mark.parametrize("role", [labels.Role.SIDECAR, labels.Role.NET])
    def test_a_worktree_scoped_resource_refuses_run_scoped_facts(self, role):
        """Not 'ignores' — REFUSES. A silently dropped run_id would let a caller
        believe it had recorded something."""
        with pytest.raises(ValueError, match="run-id|run_id"):
            labels.build(role=role, wid="sa-deadbeef", worktree="salesagent-1210", run_id="abc123")

    @pytest.mark.parametrize("role", [labels.Role.SIDECAR, labels.Role.NET])
    def test_a_worktree_scoped_resource_refuses_a_branch(self, role):
        """A warm sidecar outlives the branch that first created it."""
        with pytest.raises(ValueError, match="branch"):
            labels.build(role=role, wid="sa-deadbeef", worktree="salesagent-1210", branch="main")

    @pytest.mark.parametrize("role", [labels.Role.SIDECAR, labels.Role.NET])
    def test_a_worktree_scoped_resource_still_carries_its_worktree(self, role):
        """worktree and wid are both pure functions of the same immutable root,
        so worktree is exactly as stable as wid. Dropping it would leave every
        idle row printing a sha1 — wid is one-way."""
        built = labels.build(role=role, wid="sa-deadbeef", worktree="salesagent-1210")
        assert built[labels.WORKTREE] == "salesagent-1210"
        assert built[labels.WID] == "sa-deadbeef"

    def test_a_run_scoped_resource_requires_a_run_id(self):
        with pytest.raises(ValueError):
            labels.build(role=labels.Role.SLICE, wid="sa-deadbeef", worktree="wt", kind=labels.Kind.TEST)


class TestValuesSurviveDockerAndPython:
    def test_enum_values_are_plain_strings_never_repr(self):
        """(str, Enum) f-string drift: on 3.11+ f"{Role.SLICE}" is "Role.SLICE",
        on 3.10 it is "slice". pyproject declares >=3.10, so an f-string-built
        value would differ BY PYTHON VERSION between the Mac and the box, and the
        filter would silently match nothing."""
        built = labels.build(
            role=labels.Role.SLICE, wid="w", worktree="wt", branch="b", run_id="r", kind=labels.Kind.TEST
        )
        assert built[labels.ROLE] == "slice"
        assert "Role." not in built[labels.ROLE]
        assert "Kind." not in built[labels.KIND]

    def test_a_branch_with_slashes_survives(self):
        """feature/spec-gaps-1210 is a real branch name here."""
        built = labels.build(
            role=labels.Role.SLICE,
            wid="w",
            worktree="wt",
            branch="feature/spec-gaps-1210",
            run_id="r",
            kind=labels.Kind.TEST,
        )
        assert built[labels.BRANCH] == "feature/spec-gaps-1210"

    def test_detached_head_is_not_recorded_as_a_branch_named_HEAD(self):
        """`git rev-parse --abbrev-ref HEAD` returns the literal "HEAD" when
        detached, and today's bash records `branch=HEAD`. That is not a branch;
        storing it as one makes every detached run look like the same branch."""
        built = labels.build(
            role=labels.Role.SLICE, wid="w", worktree="wt", branch="HEAD", run_id="r", kind=labels.Kind.TEST
        )
        assert built[labels.BRANCH] != "HEAD"


class TestRoundTrip:
    def test_parse_inverts_build(self):
        built = labels.build(
            role=labels.Role.SLICE,
            wid="sa-deadbeef",
            worktree="salesagent-1210",
            branch="main",
            run_id="abc123",
            kind=labels.Kind.TEST,
        )
        back = labels.parse(built)
        assert back.wid == "sa-deadbeef"
        assert back.worktree == "salesagent-1210"
        assert back.branch == "main"
        assert back.run_id == "abc123"
        assert back.role is labels.Role.SLICE
        assert back.kind is labels.Kind.TEST

    def test_parse_tolerates_a_resource_with_no_cassini_labels(self):
        """Every container created before this migration. P3's readers will meet
        them, and a reader that raises on them is a reader that cannot ship."""
        got = labels.parse({"com.docker.compose.project": "whatever"})
        assert got is None or got.owner is None

    def test_parse_tolerates_an_empty_label_map(self):
        got = labels.parse({})
        assert got is None or got.owner is None


class TestFilters:
    def test_filter_uses_the_list_form_docker_py_actually_honours(self):
        """docker-py's filters={"label": {...}} DICT form silently returns [] —
        no error, just nothing, which reads as 'no resources' rather than 'you
        used the wrong shape'."""
        f = labels.owned_filter()
        assert isinstance(f["label"], list), f"dict form silently matches nothing: {f}"
        assert f["label"] == [f"{labels.OWNER}={labels.OWNER_VALUE}"]

    def test_filter_can_narrow_to_one_worktree(self):
        f = labels.owned_filter(wid="sa-deadbeef")
        assert f"{labels.WID}=sa-deadbeef" in f["label"]
        assert f"{labels.OWNER}={labels.OWNER_VALUE}" in f["label"]


class TestARunRecordsWhoLaunchedIt:
    """cassini-fy6: "who, what, when, how long" — `who` was the missing one.

    What/when/how long are already on the supervisor container. The identity
    that launched a run was not recorded anywhere, and on a box several people
    and several agents share, "whose run is this" is the first question asked
    about a row nobody recognises.
    """

    def test_a_run_scoped_resource_carries_the_launching_identity(self):
        b = labels.build(
            role=labels.Role.SUPERVISOR,
            wid="sa-a1",
            worktree="salesagent-a1",
            branch="main",
            run_id="r1",
            kind=labels.Kind.RUN,
            by="maintainer",
        )
        assert b[labels.BY] == "maintainer"
        assert labels.parse(b).by == "maintainer"

    def test_a_worktree_scoped_resource_refuses_it(self):
        """Same reason it refuses a run id: a sidecar outlives the run, and so
        outlives the identity that happened to create it. A frozen `by` on a
        long-lived container is a stale fact wearing a confident label."""
        with pytest.raises(ValueError, match="outlives"):
            labels.build(role=labels.Role.SIDECAR, wid="sa-a1", worktree="salesagent-a1", by="maintainer")

    def test_it_is_optional(self):
        """Absent rather than guessed. `parse` reads containers this version did
        not create, and inventing an identity for them would put a wrong name
        next to someone else's run."""
        b = labels.build(role=labels.Role.SLICE, wid="sa-a1", worktree="salesagent-a1", run_id="r1")
        assert labels.BY not in b
        assert labels.parse(b).by is None


class TestARunSaysWhereItRan:
    """cassini-03k.37: `cassini status` after `cassini test` reported a
    DIFFERENT run's result, with nothing saying so.

    Two roots exist — /srv/sa-tests for slices, /srv/sa-runs for full runs — and
    the supervisor writes its manifest into its own workdir while status looked
    only in the run root. So a slice's exit code went somewhere nothing reads,
    and the answer status gave instead came from a stale artefact at the path
    someone guessed.

    The container already knows where it ran. Putting that on the label means
    the reader asks the run rather than reconstructing the path from a kind —
    which would be a third place deriving the same fact.
    """

    def test_a_run_scoped_resource_records_its_workdir(self):
        b = labels.build(
            role=labels.Role.SUPERVISOR,
            wid="sa-a1",
            worktree="salesagent-a1",
            run_id="r1",
            workdir="/srv/sa-tests/sa-a1",
        )
        assert b[labels.WORKDIR] == "/srv/sa-tests/sa-a1"
        assert labels.parse(b).workdir == "/srv/sa-tests/sa-a1"

    def test_a_worktree_scoped_resource_refuses_it(self):
        """A sidecar serves whatever run is using it now; freezing one run's
        directory onto it is the same staleness as freezing a run id."""
        with pytest.raises(ValueError, match="outlives"):
            labels.build(role=labels.Role.SIDECAR, wid="sa-a1", worktree="salesagent-a1", workdir="/srv/sa-tests/sa-a1")

    def test_it_is_optional(self):
        b = labels.build(role=labels.Role.SLICE, wid="sa-a1", worktree="salesagent-a1", run_id="r1")
        assert labels.WORKDIR not in b
        assert labels.parse(b).workdir is None


class TestExpiryIsDerivableFromStartedAt:
    """cassini-rmo4.1. `build()` still STAMPS `expires-at` -- this is additive,
    not yet a replacement -- but the same value must be recoverable from a fact
    Docker already keeps (`State.StartedAt`) and a policy constant, so nothing
    about a run's expiry depends on the label surviving.
    """

    def test_it_is_started_at_plus_the_roles_ttl(self):
        started = datetime(2026, 8, 24, 12, 0, 0, tzinfo=timezone.utc)
        assert labels.derive_expiry(role=labels.Role.SLICE, started_at=started) == started + labels.DEFAULT_TTL

    def test_a_supervisors_ttl_is_the_looser_one(self):
        """The supervisor's own backstop is deliberately looser than the work it
        launches -- it covers queue wait and image build, not just the run."""
        started = datetime(2026, 8, 24, 12, 0, 0, tzinfo=timezone.utc)
        derived = labels.derive_expiry(role=labels.Role.SUPERVISOR, started_at=started)
        assert derived == started + timedelta(hours=labels.SUPERVISOR_TTL_HOURS)
        assert derived != started + labels.DEFAULT_TTL

    def test_every_role_has_a_declared_ttl(self):
        """A role reaper.py can see and derive() cannot price is a silent gap --
        every member of the enum must resolve to a real policy, not a guess."""
        for role in labels.Role:
            assert role in labels.TTL_BY_ROLE, f"{role} has no declared TTL"

    def test_no_started_at_means_no_derived_expiry(self):
        """Absent DATA, not a fabricated deadline -- a network structurally has
        no State.StartedAt, and this must read as 'nothing to derive', not as
        already-expired or never-expiring."""
        assert labels.derive_expiry(role=labels.Role.SLICE, started_at=None) is None

    def test_no_role_means_no_derived_expiry(self):
        """A resource this version cannot even identify gets no opinion about
        when it expires -- the same fail-safe stance parse() already takes."""
        started = datetime(2026, 8, 24, 12, 0, 0, tzinfo=timezone.utc)
        assert labels.derive_expiry(role=None, started_at=started) is None

    def test_it_agrees_with_a_freshly_built_label_when_the_clocks_match(self):
        """The whole point: derived from StartedAt, it must land on the SAME
        instant build() stamped when both were computed from the same 'now'."""
        now = datetime(2026, 8, 24, 12, 0, 0, tzinfo=timezone.utc)
        built = labels.build(role=labels.Role.SLICE, wid="sa-a1", worktree="salesagent-a1", run_id="r1", now=now)
        # Read off the raw label: parse() no longer hands the stamp to anyone
        # (cassini-rmo4.2), and the stamp only lives until cassini-02cw.
        stamped = datetime.fromisoformat(built[labels.EXPIRES])
        assert labels.derive_expiry(role=labels.Role.SLICE, started_at=now) == stamped
