"""cassini-oyls: `cassini kill` used to remove only the supervisor and report
success while a slice's own work container kept running on the box.

Root cause, confirmed by reading `lifecycle.containers_for` (labelled "THE
canonical ownership lookup"): it entered from exactly two ends — a
`role=supervisor` label filter, and containers of a compose PROJECT created in
the run's workdir. `run_slice_supervised` creates a slice with plain
`docker run` and `role=slice`; it belongs to no compose project and carries no
supervisor role, so it matched NEITHER end and was invisible to the lookup by
construction. `kill_supervisor` removed the supervisor, found no stack to
remove, and reported success while the slice ran on.

The fix (`labels.RUN_SCOPED`, `lifecycle.find_supervisor(..., role=None)`)
derives ownership from ROLE MEMBERSHIP rather than re-enumerating
`Role.SUPERVISOR` at each entry point, so a role landing in `RUN_SCOPED` is
picked up without anyone having to add a matching `--filter` line for it.

## Why this world is built from `labels.build`, not a hand-typed dict

A fixture typed by hand encodes only what its author remembers a slice looks
like — which is exactly how the bug got IN: every prior "which containers
belong to this run" answer was somebody's private idea of the shape, and each
covered a different part of the real population. Building every container's
labels here through `labels.build(role=..., ...)` — the SAME call
`run_slice_supervised`/`start_run`/`ensure_sidecar` make in production — means
the "slice" and "sidecar" in this world are only as real as the actual label
schema allows, not as real as this file's author imagined them.

The fake daemon behind them models docker's own AND-of-filters semantics
directly (verified against a live daemon: two `--filter label=cassini.role=`
values on ONE query match nothing), rather than special-casing the exact
`--filter` shapes `find_supervisor` happens to issue today — so it does not
encode today's implementation as its own oracle.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from cassini import daemon as _daemon
from cassini import kill, main, model, state
from cassini import labels as lbl
from tests import capabilities

WID = "sa-oyls0001"
WORKTREE = "/Users/dev/projects/salesagent"
RUN_ID = "run-oyls-0001"


class _FakeDaemon:
    """A daemon that answers by matching real labels against real filters —
    generic over role, unlike this file's siblings which hard-code
    role=supervisor into their world-building. Every container here carries
    whatever `labels.build()` produced for it, inspected the same way a real
    `docker inspect --format {{json .Config.Labels}}` would answer.
    """

    def __init__(self) -> None:
        self._containers: dict[str, dict[str, str]] = {}
        self._running: dict[str, bool] = {}
        self.removed: set[str] = set()

    def add(self, cid: str, labels_: dict[str, str], *, running: bool = True) -> None:
        self._containers[cid] = labels_
        self._running[cid] = running

    def _alive(self, cid: str) -> bool:
        return cid not in self.removed

    @staticmethod
    def _label_filters(args: list[str]) -> list[tuple[str, str]]:
        out = []
        for i, a in enumerate(args):
            if a == "--filter" and i + 1 < len(args) and args[i + 1].startswith("label="):
                _, _, rest = args[i + 1].partition("label=")
                k, _, v = rest.partition("=")
                out.append((k, v))
        return out

    def _matching_ids(self, args: list[str]) -> list[str]:
        # Docker's own semantics, verified against a live daemon rather than
        # assumed: repeated filters on the SAME key are exact-match and there
        # can only be one true value per container, so in practice this reads
        # as AND across every (key, value) pair given — which is also exactly
        # what `find_owned`'s role-unfiltered query needs to be trusted.
        wanted = self._label_filters(args)
        running_only = "-a" not in args
        out = []
        for cid, labels_ in self._containers.items():
            if not self._alive(cid):
                continue
            if running_only and not self._running.get(cid, False):
                continue
            if all(labels_.get(k) == v for k, v in wanted):
                out.append(cid)
        return out

    def __call__(self, args: list[str], **_kw: object):
        class R:
            returncode = 0
            stdout = ""

        r = R()

        if args[0] == "ps":
            if "--format" in args:
                # compose_projects_for: no compose containers in this world.
                r.stdout = ""
                return r
            r.stdout = "\n".join(self._matching_ids(args))
            return r

        if args[0] == "inspect":
            fmt = args[args.index("--format") + 1] if "--format" in args else ""
            ids = [a for a in args[1:] if a != "--format" and a != fmt]
            rows = []
            for cid in ids:
                labels_ = self._containers.get(cid)
                if labels_ is None:
                    continue
                if "json" in fmt:
                    rows.append(f"{cid}\t{json.dumps(labels_)}")
                else:
                    running = self._running.get(cid, False) and self._alive(cid)
                    rows.append(f"{cid}\t{'true' if running else 'false'}")
            r.stdout = "\n".join(rows)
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


def _world() -> _FakeDaemon:
    """The exact real-world shape cassini-oyls reported: one supervisor and
    one slice of the SAME run, plus the worktree's shared sidecar — built
    through the real `labels.build()` calls production uses, not by hand.
    """
    d = _FakeDaemon()
    workdir = f"{model.SLICE_ROOT}/{WID}"
    d.add(
        "supervisor01",
        lbl.build(
            role=lbl.Role.SUPERVISOR,
            wid=WID,
            worktree=WORKTREE,
            branch="main",
            run_id=RUN_ID,
            kind=lbl.Kind.TEST,
            workdir=workdir,
        ),
        running=True,
    )
    d.add(
        "sliceworkabc",
        lbl.build(
            role=lbl.Role.SLICE,
            wid=WID,
            worktree=WORKTREE,
            branch="main",
            run_id=RUN_ID,
            kind=lbl.Kind.TEST,
        ),
        running=True,
    )
    d.add(
        "sidecarpgxyz",
        lbl.build(role=lbl.Role.SIDECAR, wid=WID, worktree=WORKTREE),
        running=True,
    )
    return d


@pytest.fixture
def daemon(monkeypatch):
    def install(d: _FakeDaemon) -> _FakeDaemon:
        monkeypatch.setattr(_daemon, "_cli", d)
        return d

    return install


class TestContainersForIncludesTheSlice:
    """The lookup itself. Before this fix, a plain `docker run` slice matched
    neither of containers_for's two entry points and was invisible."""

    def test_the_slice_is_in_the_attribution(self, daemon):
        daemon(_world())
        found = state.containers_for(capabilities.observer(), WID)
        assert "sliceworkabc" in {m.id for m in found.stack}, (
            f"the slice's work container never showed up in containers_for's stack: {found}"
        )

    def test_the_slice_member_is_removable(self, daemon):
        """Reached by LABEL, not by a bare compose project name — Reach.LABEL
        is what makes a member removable at all (see model.Reach)."""
        daemon(_world())
        found = state.containers_for(capabilities.observer(), WID)
        slice_member = next(m for m in found.stack if m.id == "sliceworkabc")
        assert slice_member.reach is model.Reach.LABEL
        assert slice_member.removable

    def test_the_sidecar_never_appears_in_the_attribution(self, daemon):
        """WORKTREE_SCOPED roles carry the same owner+wid labels as everything
        else find_supervisor(role=None) reads, so they must be excluded by
        role membership, not by accident of the query."""
        daemon(_world())
        found = state.containers_for(capabilities.observer(), WID)
        assert "sidecarpgxyz" not in {m.id for m in found.members}, (
            "the sidecar (WORKTREE_SCOPED) became reachable through the same fix "
            "that made the slice reachable -- it must not"
        )


class TestKillActuallyStopsTheSlice:
    """The user-visible half of the bug: `cassini kill` reported success while
    the slice's work container kept running on the box."""

    def test_kill_removes_the_slice_alongside_the_supervisor(self, daemon):
        d = _world()
        daemon(d)
        killed = kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), WID)
        assert killed.supervisors == ("supervisor01",)
        assert "sliceworkabc" in killed.removed, (
            f"kill_supervisor reported success but left the slice's work container running: {killed}"
        )
        assert "sliceworkabc" in d.removed, "the slice was reported removed but no `rm -f` ever reached the daemon"

    def test_kill_never_touches_the_sidecar(self, daemon):
        d = _world()
        daemon(d)
        killed = kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), WID)
        assert "sidecarpgxyz" not in killed.removed
        assert "sidecarpgxyz" not in d.removed, (
            "kill_supervisor removed the worktree's shared sidecar -- sidecars are reused across "
            "runs by design and must survive a kill"
        )
        assert d._running["sidecarpgxyz"] is True


class TestConflictsSurfaceSiblingSlices:
    """cassini-sxfp: `containers_for`'s conflict-detection only ever asked
    `find_supervisor` for its own default (role=SUPERVISOR), so a live
    role=SLICE sibling of the SAME worktree under a DIFFERENT run_id was
    silently invisible to `conflicts` -- exactly as much a genuine conflict as
    a differently-scoped supervisor is. This is purely about the `conflicts`
    field's VISIBILITY; `kill_supervisor`'s own exit bounds are pinned
    unchanged below.
    """

    OTHER_RUN_ID = "run-oyls-0002"

    def _world_with_sibling_slice(self) -> _FakeDaemon:
        d = _world()
        d.add(
            "siblingslic1",
            lbl.build(
                role=lbl.Role.SLICE,
                wid=WID,
                worktree=WORKTREE,
                branch="main",
                run_id=self.OTHER_RUN_ID,
                kind=lbl.Kind.TEST,
            ),
            running=True,
        )
        return d

    def test_a_sibling_slice_under_a_different_run_id_is_a_conflict(self, daemon):
        daemon(self._world_with_sibling_slice())
        found = state.containers_for(capabilities.observer(), WID, run_id=RUN_ID)
        assert "siblingslic1" in {c.id for c in found.conflicts}, (
            f"a live sibling slice under a different run_id never surfaced as a conflict: {found.conflicts}"
        )

    def test_the_conflict_is_reported_as_a_slice_not_a_supervisor(self, daemon):
        daemon(self._world_with_sibling_slice())
        found = state.containers_for(capabilities.observer(), WID, run_id=RUN_ID)
        member = next(c for c in found.conflicts if c.id == "siblingslic1")
        assert member.role is lbl.Role.SLICE, (
            f"a sibling slice conflict was reported under the wrong role: {member.role}"
        )

    def test_this_runs_own_slice_is_not_reported_as_its_own_conflict(self, daemon):
        daemon(self._world_with_sibling_slice())
        found = state.containers_for(capabilities.observer(), WID, run_id=RUN_ID)
        assert "sliceworkabc" not in {c.id for c in found.conflicts}, (
            "the run's own slice (same run_id) was reported as a conflict with itself"
        )

    def test_the_sidecar_is_still_never_a_conflict(self, daemon):
        """WORKTREE_SCOPED roles are reused across runs by design -- widening
        the conflict query to role=None must not sweep the sidecar in too."""
        daemon(self._world_with_sibling_slice())
        found = state.containers_for(capabilities.observer(), WID, run_id=RUN_ID)
        assert "sidecarpgxyz" not in {c.id for c in found.conflicts}

    def test_kill_does_not_widen_its_removal_to_the_conflicting_slice(self, daemon):
        """The core invariant this bead exists to preserve: surfacing the
        conflict in the `conflicts` FIELD must not widen what
        `kill_supervisor` actually REMOVES."""
        d = self._world_with_sibling_slice()
        daemon(d)
        killed = kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), WID, run_id=RUN_ID)
        assert "siblingslic1" not in killed.removed, (
            "kill_supervisor removed a sibling slice belonging to a DIFFERENT run_id -- "
            "conflicts must only be REPORTED, never obeyed"
        )
        assert "siblingslic1" not in d.removed
        assert any(c.id == "siblingslic1" for c in killed.conflicts)


class TestContainersCommandMatchesWhatKillWouldStop:
    """`cassini containers <id>`'s own docstring claims its listing is 'exactly
    what would be stopped' by `cassini kill`. Before this fix that claim was
    false for a slice: `containers` and `kill` read the SAME `containers_for`,
    but that lookup never saw the slice at all."""

    def test_the_cli_listing_includes_the_slice(self, daemon):
        daemon(_world())
        result = CliRunner().invoke(main.app, ["containers", WID])
        assert result.exit_code == 0, result.output
        assert "sliceworkabc" in result.output, (
            f"`cassini containers` did not list the slice kill_supervisor would stop:\n{result.output}"
        )
        assert "sidecarpgxyz" not in result.output, (
            f"`cassini containers` listed the worktree's sidecar as part of the run:\n{result.output}"
        )
