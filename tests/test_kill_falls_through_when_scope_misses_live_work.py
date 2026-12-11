"""cassini-fca5: `cassini kill`'s `still_live=True` branch used to tell the
operator to "Check `cassini status <wid>` and retry" -- advice that can never
succeed once the supervisor of the kill's OWN scope is genuinely already gone,
because the message's own premise (no supervisor found for that scope) does
not change between attempts.

Reported live: a supervisor exits (or was never created for a plain `docker
run` slice) while the slice's WORK container is still running under a
different (or no) run_id than the one `cassini kill` scoped to -- a stale
`latest_of` pick, or an explicit `wid:run_id` copied from an old `cassini
status`. `containers_for`'s LABEL query is scoped by that run_id, so it finds
nothing; the daemon-level `state.is_live` still says the wid is occupying the
box. The fix: `cassini kill` falls through to one more `kill_supervisor` call
unscoped by run_id -- the exact same removal primitives cassini-oyls already
taught to see a slice's work, just no longer blinkered by a run_id that may be
stale -- rather than reporting "found no supervisor" and stopping.

## Why this world is built from `labels.build`, not a hand-typed dict

Same reasoning as `test_kill_reaches_a_slices_work.py`: a fixture typed by
hand encodes only what its author remembers a slice or a supervisor looks
like, which is how the underlying containers_for bugs got in in the first
place. The fake daemon here answers by matching real labels built through
`labels.build()` -- the SAME call `run_slice_supervised`/`start_run` make in
production -- against docker's own AND-of-filters semantics.
"""

from __future__ import annotations

import json

import pytest
from typer.testing import CliRunner

from cassini import daemon as _daemon
from cassini import labels as lbl
from cassini import main, model

WID = "sa-fca50001"
WORKTREE = "/Users/dev/projects/salesagent"
LIVE_RUN_ID = "run-fca5-live"
STALE_RUN_ID = "run-fca5-stale"


class _FakeDaemon:
    """Same shape as `test_kill_reaches_a_slices_work.py`'s -- answers by
    matching real labels against real `--filter` args, generic over role."""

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


@pytest.fixture
def daemon(monkeypatch):
    def install(d: _FakeDaemon) -> _FakeDaemon:
        monkeypatch.setattr(_daemon, "_cli", d)
        return d

    return install


def _live_run_state():
    """The daemon-level poll the run's slice would produce, built the same
    way `state._group` builds one -- through `model.Observation` over a raw
    inspect-shaped payload carrying the real labels."""
    attrs = {
        "Id": "slicework01",
        "State": {"Running": True, "StartedAt": "2026-08-22T09:00:00.000000000Z"},
        "Config": {
            "Labels": lbl.build(
                role=lbl.Role.SLICE,
                wid=WID,
                worktree=WORKTREE,
                branch="main",
                run_id=LIVE_RUN_ID,
                kind=lbl.Kind.TEST,
            )
        },
    }
    observed = model.DaemonTime(info={"SystemTime": "2026-08-22T09:05:00.000000000Z"})
    return model.RunState.observe(containers=(model.Observation(attrs=attrs),), observed_at=observed)


def _status_with_the_live_slice():
    return model.PollStatus(
        reachable=model.Reading.YES,
        poll_complete=model.Reading.YES,
        container_census=1,
        observed_at=model.DaemonTime(info={"SystemTime": "2026-08-22T09:05:00.000000000Z"}),
        runs={f"{WID}:{LIVE_RUN_ID}": _live_run_state()},
    )


def _status_with_no_runs():
    return model.PollStatus(
        reachable=model.Reading.YES,
        poll_complete=model.Reading.YES,
        container_census=0,
        observed_at=model.DaemonTime(info={"SystemTime": "2026-08-22T09:05:00.000000000Z"}),
        runs={},
    )


class TestKillFallsThroughToAMismatchedRunId:
    """No supervisor at all in this world -- only the slice's own work
    container, alive under a DIFFERENT run_id than the one `cassini kill` was
    scoped to.

    cassini-sxfp: `containers_for`'s `conflicts` USED TO never see this (it
    only ever tracked role=SUPERVISOR), so the scoped attempt's only signal
    that anything was still live at all was `state.is_live`'s unscoped
    answer, with `conflicts` empty -- and the wid-wide unscoped fallback below
    fired on that empty `conflicts`, blindly removing the slice. That was
    unsafe for exactly the reason cassini-sxfp names: docker's own labels
    cannot tell "a stale run_id pick of what is actually the one live
    occupant" apart from "a genuinely different, concurrently live slice" --
    both look identical (a live RUN_SCOPED container under a run_id this
    scope did not ask for). Now that a live SLICE under a mismatched run_id
    is correctly surfaced as a `conflicts` member (same as a mismatched
    SUPERVISOR always was), the wid-wide fallback correctly declines to touch
    it -- this scenario now behaves exactly like
    `TestKillNeverStompsAGenuinelyConflictingSibling` below, not like a
    recoverable stale-scope retry."""

    def _world(self) -> _FakeDaemon:
        d = _FakeDaemon()
        d.add(
            "slicework01",
            lbl.build(
                role=lbl.Role.SLICE,
                wid=WID,
                worktree=WORKTREE,
                branch="main",
                run_id=LIVE_RUN_ID,
                kind=lbl.Kind.TEST,
            ),
            running=True,
        )
        return d

    def test_kill_spares_the_mismatched_slice_instead_of_guessing_it_is_the_same_work(self, monkeypatch):
        d = self._world()
        monkeypatch.setattr(_daemon, "_cli", d)
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _status_with_the_live_slice())

        result = CliRunner().invoke(main.app, ["kill", f"{WID}:{STALE_RUN_ID}"])

        assert result.exit_code != 0
        assert "slicework01" not in d.removed, (
            f"kill removed a live slice under a run_id it was never scoped to, on the unproven guess "
            f"that it must be the same work as a stale scope pick: {result.output!r}"
        )
        out = result.output.lower()
        assert "still" in out and "live" in out

    def test_the_fallback_never_reaches_the_daemon_a_second_time_for_a_genuine_conflict(self, monkeypatch):
        """Same world, one more angle: the wid-wide unscoped fallback must not
        even fire here -- `containers_for` already reported the mismatched
        slice as a `conflicts` member, exactly as it would a mismatched
        supervisor, so nothing is removed by either kill_supervisor call."""
        d = self._world()
        monkeypatch.setattr(_daemon, "_cli", d)
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _status_with_the_live_slice())

        CliRunner().invoke(main.app, ["kill", f"{WID}:{STALE_RUN_ID}"])

        assert d.removed == set()


class TestKillNeverStompsAGenuinelyConflictingSibling:
    """cassini-gm1's own guarantee must survive this fix: when a DIFFERENT
    run's supervisor is genuinely alive (a real `conflicts` member, not a
    mismatched slice), falling through unscoped would kill a run the caller
    never named. The fallback must not fire there."""

    def _world(self) -> _FakeDaemon:
        d = _FakeDaemon()
        d.add(
            "supervisorlive",
            lbl.build(
                role=lbl.Role.SUPERVISOR,
                wid=WID,
                worktree=WORKTREE,
                branch="main",
                run_id=LIVE_RUN_ID,
                kind=lbl.Kind.TEST,
                workdir=f"{model.SLICE_ROOT}/{WID}",
            ),
            running=True,
        )
        return d

    def test_the_sibling_supervisor_is_never_touched(self, monkeypatch):
        d = self._world()
        monkeypatch.setattr(_daemon, "_cli", d)
        # The poll holds the live sibling, as the daemon above does. `cassini
        # kill wid:run_id` now reads the poll once before it kills, to complete
        # the run id prefix the RUN column shows into the full id its label
        # filter matches (cassini-c7vj); STALE_RUN_ID names no run in it, so the
        # kill stays scoped to STALE_RUN_ID exactly as before. This test used to
        # leave the poll unmocked so that a regressed fallback would raise on
        # the real one; the assertion on `d.removed` below is what catches that
        # regression directly.
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _status_with_the_live_slice())
        result = CliRunner().invoke(main.app, ["kill", f"{WID}:{STALE_RUN_ID}"])

        assert result.exit_code != 0
        assert "supervisorlive" not in d.removed, (
            f"a genuinely live sibling run was stopped by a kill scoped to a different run_id: {result.output!r}"
        )
        out = result.output.lower()
        assert "still" in out and "live" in out

    def test_genuinely_nothing_anywhere_keeps_the_still_live_warning_but_drops_the_bogus_retry(self, monkeypatch):
        """The last-resort case: `state.list_runs` (the daemon-level poll)
        insists the wid is live and even hands `cassini kill`'s own
        `latest_of` narrowing a run_id to scope to -- but NO container for it
        exists in the docker-label world at all, scoped OR unscoped. The
        warning must stay loud (cassini-21hq) but must no longer promise a
        bare retry can fix it, since the fallback already tried the widest
        scope there is and still found nothing."""
        d = _FakeDaemon()  # nothing at all in this world
        monkeypatch.setattr(_daemon, "_cli", d)
        monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _status_with_the_live_slice())
        # Bare wid: `latest_of` reads the SAME mocked poll and narrows to
        # LIVE_RUN_ID, so the first kill_supervisor call is scoped -- and the
        # unscoped fallback still finds nothing, because this daemon has no
        # containers at all.
        result = CliRunner().invoke(main.app, ["kill", WID])

        assert result.exit_code != 0
        out = result.output.lower()
        assert "still" in out and "live" in out
        assert "and retry" not in out, (
            f"the fallback already searched unscoped and found nothing -- 'retry' is still a false promise here: "
            f"{result.output!r}"
        )
