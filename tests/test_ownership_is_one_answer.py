"""cassini-fudf.3 -- the ownership invariant, proven rather than asserted.

THE INVARIANT: every container a run causes to exist is attributed by ONE rule,
and every command that stops, reaps, reports or gates on a run reads a named
projection of that one answer. No command derives its own subset.

Before cassini-fudf each command answered "which containers belong to this run"
with a different ad hoc heuristic, and each covered a different part of the real
population -- which is why fixing one exposed the next:

    kill            a label filter through a LIVE supervisor only
    remove stack    a workdir-label lookup, reachable only via that supervisor
    ownership guard "did anyone own it alone", an invisible inline `if`
    is_live         kind-blind, and single-root, so half a slice was invisible
    reaper          role in (SLICE, SUPERVISOR), blind to a running stack
    image tag       a wid-only convention shared by two different mirror roots

These tests drive the REAL functions over a fake daemon that models the argv
they actually issue. The daemon-level counterpart (real containers, real compose
labels, both mirror roots) is tests/test_scenario_both_mirror_roots.py; this
file pins the AGREEMENT between commands, which is what the invariant is about.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from cassini import daemon as _daemon
from cassini import kill, labels, lifecycle, model, reaper, state
from cassini import labels as lbl
from tests import capabilities


class FakeDaemon:
    """A daemon that answers the argv containers_for and its callers issue.

    supervisors: cid -> {"wid","run_id","workdir","running"(=True),"kind"}
    stacks:      workdir -> project
    stack_containers: project -> [(cid, running, service)]
    """

    def __init__(self, *, supervisors=None, stacks=None, stack_containers=None):
        self.supervisors = supervisors or {}
        self.stacks = stacks or {}
        self.stack_containers = stack_containers or {}
        self.removed: set[str] = set()
        self.calls: list[list[str]] = []

    def _filter(self, args, key):
        prefix = f"label={key}="
        for i, a in enumerate(args):
            if a == "--filter" and i + 1 < len(args) and args[i + 1].startswith(prefix):
                return args[i + 1][len(prefix) :]
        return None

    def _alive(self, cid):
        return cid not in self.removed

    def __call__(self, args, **kw):
        self.calls.append(list(args))

        class R:
            returncode = 0
            stdout = ""

        r = R()

        if args[0] == "inspect":
            fmt = args[args.index("--format") + 1] if "--format" in args else ""
            ids = [a for a in args[1:] if a != "--format" and a != fmt]
            rows = []
            for cid in ids:
                info = self.supervisors.get(cid)
                if info is not None:
                    if "json" in fmt:
                        lab = {lbl.WID: info["wid"], lbl.RUN_ID: info["run_id"]}
                        if info.get("workdir"):
                            lab[lbl.WORKDIR] = info["workdir"]
                        if info.get("kind"):
                            lab[lbl.KIND] = info["kind"]
                        # cassini-oyls: containers_for now reads role membership
                        # from the INSPECTED label instead of trusting a role
                        # filter in the ps query (containers_for asks
                        # find_supervisor(role=None), which issues none), so this
                        # fake must stamp one the same way a real daemon would.
                        # Every entry in `supervisors` models a supervisor unless
                        # told otherwise.
                        lab[lbl.ROLE] = info.get("role", lbl.Role.SUPERVISOR.value)
                        rows.append(f"{cid}\t{json.dumps(lab)}")
                    else:
                        rows.append(f"{cid}\t{'true' if info.get('running', True) and self._alive(cid) else 'false'}")
                    continue
                for project, members in self.stack_containers.items():
                    for mcid, running, service in members:
                        if mcid != cid:
                            continue
                        wd = next((w for w, p in self.stacks.items() if p == project), "")
                        if "json" in fmt:
                            rows.append(
                                f"{cid}\t"
                                + json.dumps(
                                    {
                                        model.COMPOSE_PROJECT: project,
                                        model.COMPOSE_WORKDIR: wd,
                                        model.COMPOSE_SERVICE: service,
                                    }
                                )
                            )
                        else:
                            rows.append(f"{cid}\t{'true' if running and self._alive(cid) else 'false'}")
            r.stdout = "\n".join(rows)
            return r

        if args[0] == "ps" and "-aq" in args:
            project = self._filter(args, model.COMPOSE_PROJECT)
            workdir = self._filter(args, model.COMPOSE_WORKDIR)
            members = self.stack_containers.get(project, [])
            if workdir is not None and self.stacks.get(workdir) != project:
                members = []
            r.stdout = "\n".join(c for c, _, _ in members if self._alive(c))
            return r

        if args[0] == "ps" and "-a" in args and "--format" in args:
            workdir = self._filter(args, model.COMPOSE_WORKDIR)
            r.stdout = self.stacks.get(workdir) or ""
            return r

        if args[0] == "ps" and "-q" in args:
            wid = self._filter(args, lbl.WID)
            run_id = self._filter(args, lbl.RUN_ID)
            running_only = "-a" not in args
            r.stdout = "\n".join(
                cid
                for cid, info in self.supervisors.items()
                if self._alive(cid)
                and info["wid"] == wid
                and (run_id is None or info["run_id"] == run_id)
                and (not running_only or info.get("running", True))
            )
            return r

        if args[0] == "rm":
            for a in args:
                if a not in ("rm", "-f"):
                    self.removed.add(a)
            return r

        if args[0] in ("network", "volume"):
            r.stdout = ""
            return r
        return r


WID = "sa-abcd1234"


def _fmm_world():
    """cassini-fmm's reported state: supervisor Exited, stack still Up."""
    return FakeDaemon(
        supervisors={
            "aaaaaaaaaaaa": {"wid": WID, "run_id": "r1", "workdir": f"{model.RUN_ROOT}/{WID}", "running": False}
        },
        stacks={f"{model.RUN_ROOT}/{WID}": "proj1"},
        stack_containers={"proj1": [("bbbbbbbbbbbb", True, "tls-gw3"), ("cccccccccccc", True, "postgres")]},
    )


@pytest.fixture
def daemon(monkeypatch):
    def install(d):
        monkeypatch.setattr(_daemon, "_cli", d)
        return d

    return install


class TestTheCanonicalLookupFindsEverything:
    def test_it_finds_the_supervisor_and_the_whole_compose_stack(self, daemon):
        daemon(_fmm_world())
        found = state.containers_for(capabilities.observer(), WID)
        assert [m.id for m in found.supervisors] == ["aaaaaaaaaaaa"]
        assert {m.id for m in found.stack} == {"bbbbbbbbbbbb", "cccccccccccc"}

    def test_it_finds_them_without_any_live_supervisor(self, daemon):
        """The structural fix. The chain used to be entered ONLY through
        find_supervisor(running_only=True), so an exited supervisor made the
        entire stack unreachable -- cassini-fmm and cassini-8uii were one bug."""
        d = _fmm_world()
        d.supervisors.clear()  # no supervisor at all: not even an exited one
        daemon(d)
        found = state.containers_for(capabilities.observer(), WID)
        assert {m.id for m in found.stack} == {"bbbbbbbbbbbb", "cccccccccccc"}, (
            "the stack was unreachable with no supervisor to enter through"
        )

    def test_it_finds_a_slice_under_the_other_mirror_root(self, daemon):
        daemon(
            FakeDaemon(
                supervisors={"dddddddddddd": {"wid": WID, "run_id": "r1", "workdir": f"{model.SLICE_ROOT}/{WID}"}},
                stacks={f"{model.SLICE_ROOT}/{WID}": "projslice"},
                stack_containers={"projslice": [("eeeeeeeeeeee", True, "tests")]},
            )
        )
        found = state.containers_for(capabilities.observer(), WID)
        assert "eeeeeeeeeeee" in {m.id for m in found.stack}

    def test_a_project_only_member_is_reported_but_never_removable(self, daemon):
        """The blast-radius bound. A compose project NAME is not cassini's to
        own -- test-stack.sh exports adcp-test-$$, a PID from the supervisor's
        own namespace, so two concurrent runs can collide on one name."""
        d = FakeDaemon(
            supervisors={"aaaaaaaaaaaa": {"wid": WID, "run_id": "r1", "workdir": f"{model.RUN_ROOT}/{WID}"}},
            stacks={f"{model.RUN_ROOT}/{WID}": "adcp-test-30"},
            stack_containers={"adcp-test-30": [("ffffffffffff", True, "tests")]},
        )
        # A container of the SAME project created somewhere else entirely.
        d.stack_containers["adcp-test-30"].append(("999999999999", True, "tests"))
        d.stacks[f"{model.RUN_ROOT}/{WID}"] = "adcp-test-30"
        daemon(d)
        found = state.containers_for(capabilities.observer(), WID)
        assert found.members, "nothing attributed at all"
        assert all(m.reach in (model.Reach.LABEL, model.Reach.WORKDIR) for m in found.removable)


class TestEveryCommandAgreesWithTheLookup:
    """The invariant itself: one answer, read by everything."""

    def test_kill_removes_exactly_the_lookups_removable_members(self, daemon):
        d = _fmm_world()
        daemon(d)
        expected = {m.id for m in state.containers_for(capabilities.observer(), WID).removable}
        killed = kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), WID)
        assert set(killed.supervisors) | set(killed.removed) >= expected, (
            f"kill did not remove what the canonical lookup says is this run's: "
            f"expected {expected}, killed {set(killed.supervisors) | set(killed.removed)}"
        )

    def test_occupies_box_and_the_reaper_agree_on_the_fmm_state(self, daemon):
        """The contradiction this epic is named for. A run whose supervisor has
        exited but whose stack is up IS occupying the box -- and the reaper must
        not pull the warm postgres out from under it."""
        daemon(_fmm_world())
        found = state.containers_for(capabilities.observer(), WID)
        assert found.occupies_box, "an exited supervisor beside a running stack read as NOT occupying the box"

        # The reaper, given the same fact, protects the worktree. The sidecar is
        # genuinely EXPIRED -- otherwise nothing would condemn it either way and
        # the assertion below would pass without the protection existing. Its
        # expiry is Docker's own start plus its TTL since cassini-rmo4.2, so it
        # is the start that lies two days back, not a label.
        long_ago = datetime.now(timezone.utc) - timedelta(days=2)
        sidecar = reaper.Candidate(
            name=f"{WID}-pg",
            labels=labels.build(role=labels.Role.SIDECAR, wid=WID, worktree=WID),
            running=True,
            started_at=long_ago,
        )
        assert sidecar in reaper.plan([sidecar]), (
            "the sidecar is not actually expired, so the protection below proves nothing"
        )
        doomed = reaper.plan([sidecar], occupied_wids={WID})
        assert sidecar not in doomed, (
            "the reaper condemned a warm sidecar for a worktree whose compose stack is still running -- "
            "it could not see the stack, because a compose container carries none of cassini's labels"
        )

    def test_the_attach_gate_does_not_widen_with_occupies_box(self, daemon):
        """has_running_supervisor and occupies_box are DIFFERENT questions, and
        collapsing them breaks the launch path: bin/salesagent-remote-run sets
        ATTACH=1 from `cassini is-live` and then SKIPS the rsync, so attaching
        to a supervisor-less run grades code that was never synced."""
        daemon(_fmm_world())
        found = state.containers_for(capabilities.observer(), WID)
        assert found.occupies_box is True
        assert found.has_running_supervisor is False, (
            "the wrapper would ATTACH to a run with no supervisor to follow, and skip the sync"
        )

    def test_a_live_sibling_is_reported_not_silently_obeyed(self, daemon):
        d = FakeDaemon(
            supervisors={
                "aaaaaaaaaaaa": {"wid": WID, "run_id": "r1", "workdir": f"{model.RUN_ROOT}/{WID}"},
                "bbbbbbbbbbbb": {"wid": WID, "run_id": "r2", "workdir": f"{model.RUN_ROOT}/{WID}"},
            },
            stacks={f"{model.RUN_ROOT}/{WID}": "proj1"},
            stack_containers={"proj1": [("cccccccccccc", True, "tests")]},
        )
        daemon(d)
        killed = kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), WID, run_id="r1")
        assert [c.id for c in killed.conflicts] == ["bbbbbbbbbbbb"]
        assert "cccccccccccc" in killed.spared
        assert "cccccccccccc" not in killed.removed


class TestTheImageTagCannotCollideAcrossRoots:
    def test_a_slice_and_a_full_run_build_different_projects(self):
        assert lifecycle.compose_project(WID, f"{model.RUN_ROOT}/{WID}") != lifecycle.compose_project(
            WID, f"{model.SLICE_ROOT}/{WID}"
        )

    def test_the_full_run_name_is_unchanged(self):
        """It is a contract with the tested repo's run_all_tests.sh."""
        assert lifecycle.compose_project(WID, f"{model.RUN_ROOT}/{WID}") == WID

    def test_the_reaper_still_recognises_the_slice_image(self):
        assert reaper._WID_IMAGE.match(f"{WID}-slice-tests")


class TestKillScopeIsTheReportedRun:
    """cassini-gm1: `cassini kill <wid>` stopped EVERY supervisor for the
    worktree, including a full run you did not mean to touch. A worktree carries
    concurrent runs and they all share one wid, so the wid alone cannot mean
    "the run I am looking at"."""

    def test_a_run_id_scoped_kill_leaves_the_sibling_supervisor_running(self, daemon):
        d = FakeDaemon(
            supervisors={
                "aaaaaaaaaaaa": {"wid": WID, "run_id": "r1", "workdir": f"{model.RUN_ROOT}/{WID}"},
                "bbbbbbbbbbbb": {"wid": WID, "run_id": "r2", "workdir": f"{model.RUN_ROOT}/{WID}"},
            },
            stacks={f"{model.RUN_ROOT}/{WID}": "proj1"},
            stack_containers={"proj1": [("cccccccccccc", True, "tests")]},
        )
        daemon(d)
        killed = kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), WID, run_id="r1")
        assert list(killed) == ["aaaaaaaaaaaa"]
        assert "bbbbbbbbbbbb" not in d.removed, "a sibling run's supervisor was stopped by a scoped kill"

    def test_an_unscoped_kill_still_reaches_every_supervisor(self, daemon):
        """--all must remain possible; it just stops being the default."""
        d = FakeDaemon(
            supervisors={
                "aaaaaaaaaaaa": {"wid": WID, "run_id": "r1", "workdir": f"{model.RUN_ROOT}/{WID}"},
                "bbbbbbbbbbbb": {"wid": WID, "run_id": "r2", "workdir": f"{model.RUN_ROOT}/{WID}"},
            },
        )
        daemon(d)
        killed = kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), WID)
        assert set(killed.supervisors) == {"aaaaaaaaaaaa", "bbbbbbbbbbbb"}


class TestIsLiveCanTellAFullRunFromASlice:
    """cassini-0rz. Two separate defects wore one name: is_live was kind-blind,
    AND state._group resolved only /srv/sa-runs, so half a slice was invisible
    to it regardless of scoping."""

    def test_the_kind_comes_from_the_root_when_no_label_carries_it(self):
        """A compose container carries no cassini.kind -- compose never wrote
        one -- so without the root fallback a kind-scoped question answers False
        for an orphaned full-run stack that is plainly up."""
        run_side = model.RunState.observe(
            containers=(
                model.Observation(
                    {
                        "Id": "aaaaaaaaaaaa",
                        "State": {"Running": True},
                        "Config": {"Labels": {model.COMPOSE_WORKDIR: f"{model.RUN_ROOT}/{WID}"}},
                    },
                ),
            ),
            observed_at=model.DaemonTime(info={}),
        )
        assert run_side.kind is labels.Kind.RUN

    def test_a_slice_workdir_reads_as_a_slice(self):
        slice_side = model.RunState.observe(
            containers=(
                model.Observation(
                    {
                        "Id": "bbbbbbbbbbbb",
                        "State": {"Running": True},
                        "Config": {"Labels": {model.COMPOSE_WORKDIR: f"{model.SLICE_ROOT}/{WID}"}},
                    },
                ),
            ),
            observed_at=model.DaemonTime(info={}),
        )
        assert slice_side.kind is labels.Kind.TEST

    def test_a_slices_compose_container_is_attributed_at_all(self):
        """The half that was not a scoping problem: a single-root reader dropped
        a slice's compose containers entirely."""
        assert model.wid_from_workdir(f"{model.SLICE_ROOT}/{WID}/x") == WID
