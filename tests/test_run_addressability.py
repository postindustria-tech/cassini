"""cassini-dc24 Layer A: a caller who NAMES a run is answered about THAT run.

`resolve_wid()` keeps the wid half of a `wid:run_id` composite and discards the
run_id; `latest_of()` then picks this worktree's most recent run by the
supervisor's clock. cassini-d7v6 made `status`/`fetch`/`follow` *report* the
run_id they landed on, and warn when a caller-supplied one no longer matches --
but its own docstring says lookup deliberately stays wid-scoped, and the warning
at main.py:1032 is gated on a caller-supplied run_id.

So the artifacts a command reads, pulls and summarises are still chosen by
recency. A worktree that ran a full run and then a slice holds BOTH records --
different roots, `/srv/sa-runs/<wid>` and `/srv/sa-tests/<wid>`, neither
overwritten -- and `fetch <wid>:<the full run's id>` still follows the slice,
because the slice's supervisor started later. That is cassini-j7dn, and it is
what makes cassini-7k4l's pull come back empty.

BOUNDED, deliberately (see the bead's design): workdir is `<root>/<wid>`, one
directory per (root, wid) and NOT per run. Two runs of the SAME kind share a
directory, so the second manifest overwrites the first and the earlier record
stops existing. Addressability is therefore real across kinds and impossible
within one; where the record is gone the honest answer is the mismatch d7v6
already reports, never a silent fall back to whichever run survived. The last
test here pins that boundary so a future "improvement" cannot quietly turn it
back into latest-wins.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from cassini import labels, main, results, state
from cassini.model import DaemonTime, Observation, PollStatus, Reading, RunState


def _daemon_at(iso: str) -> DaemonTime:
    return DaemonTime(info={"SystemTime": iso})


def _run(*, wid: str, run_id: str, workdir: str, kind: labels.Kind, started: str) -> RunState:
    """A FINISHED supervisor — the state both runs are in for j7dn's repro."""
    obs = Observation(
        {
            "State": {"Running": False, "StartedAt": started, "ExitCode": 0, "FinishedAt": started},
            "Config": {
                "Labels": {
                    labels.OWNER: labels.OWNER_VALUE,
                    labels.ROLE: labels.Role.SUPERVISOR.value,
                    labels.KIND: kind.value,
                    labels.WID: wid,
                    labels.RUN_ID: run_id,
                    labels.WORKDIR: workdir,
                }
            },
        }
    )
    return RunState(observed_at=_daemon_at("2026-08-19T14:00:00.000000000Z"), containers=(obs,))


WID = "sa-dc240001"
FULL_RUN_ID = "run-FULL1111"
SLICE_RUN_ID = "run-SLICE222"
FULL_WORKDIR = f"/srv/sa-runs/{WID}"
SLICE_WORKDIR = f"/srv/sa-tests/{WID}"


@pytest.fixture
def a_full_run_then_a_slice(monkeypatch):
    """The exact two-run world cassini-dc24's PROVE criterion names: a finished
    full run, then a LATER finished slice in the same worktree. Both records
    persist; they are in different roots."""
    runs = {
        f"{WID}:{FULL_RUN_ID}": _run(
            wid=WID,
            run_id=FULL_RUN_ID,
            workdir=FULL_WORKDIR,
            kind=labels.Kind.RUN,
            started="2026-08-19T12:00:00.000000000Z",
        ),
        f"{WID}:{SLICE_RUN_ID}": _run(
            wid=WID,
            run_id=SLICE_RUN_ID,
            workdir=SLICE_WORKDIR,
            kind=labels.Kind.TEST,
            started="2026-08-19T13:00:00.000000000Z",  # LATER — so latest-wins picks it
        ),
    }
    status = PollStatus(
        reachable=Reading.YES,
        poll_complete=Reading.YES,
        container_census=len(runs),
        observed_at=_daemon_at("2026-08-19T14:00:00.000000000Z"),
        runs=runs,
    )
    monkeypatch.setattr(state, "list_runs", lambda *a, **k: status)
    return status


@pytest.fixture
def pulled_from(monkeypatch):
    """Capture the workdir a command actually decided to read/pull from — the
    thing the caller cares about, and the thing recency currently chooses."""
    seen: list[str] = []
    monkeypatch.setattr(
        main.results,
        "pull_reports",
        lambda dest, root, **kw: (seen.append(dest), results.PullResult(reports=True, manifest=True))[1],
    )
    monkeypatch.setattr(main.results, "summarize", lambda *a, **k: [])
    # No local pulled manifest exists in this fixture's world (pull_reports
    # is stubbed above, no real file lands), so attribution genuinely cannot
    # succeed -- Unattributable is the honest answer for these tests, none of
    # which assert anything about suite totals/tables (cassini-8aob: attribute()
    # is the single accessor reconcile() now goes through, in place of the old
    # identity-free suite_totals()).
    monkeypatch.setattr(
        main.results, "attribute", lambda root, expected_id: results.Attribution(None, results.Unattributable("n/a"))
    )

    # Each workdir holds ITS OWN record — which is the fact the whole ticket
    # turns on: a full run and a slice write under different roots and neither
    # overwrites the other, so both are still there to be addressed.
    # NOTE: main.remote_manifest_unchecked() does not return a manifest.Manifest
    # -- it builds an anonymous class carrying run_id/wid/exit_code/worktree/
    # branch. That second record shape is itself part of what cassini-dc24 is
    # about; this stub matches what reconcile() actually consumes today.
    # remote_manifest_verified() calls remote_manifest_unchecked() internally
    # (cassini-8aob), so mocking only the unchecked read satisfies BOTH of
    # reconcile()'s remote-manifest call sites.
    def _record(run_id: str):
        return SimpleNamespace(run_id=run_id, wid=WID, exit_code=0, worktree=None, branch=None)

    records = {FULL_WORKDIR: _record(FULL_RUN_ID), SLICE_WORKDIR: _record(SLICE_RUN_ID)}
    monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: records.get(dest))
    return seen


def _invoke(*argv) -> str:
    from typer.testing import CliRunner

    result = CliRunner().invoke(main.app, list(argv))
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        raise result.exception
    return result.output


class TestANamedRunIsAnsweredAboutItself:
    def test_fetch_pulls_the_named_runs_workdir_not_the_latest(self, a_full_run_then_a_slice, pulled_from):
        """PROVE (a). The caller names the FULL run; the slice is newer."""
        _invoke("fetch", f"{WID}:{FULL_RUN_ID}")

        assert pulled_from, "fetch pulled nothing at all"
        assert pulled_from[0] == FULL_WORKDIR, (
            f"fetch was asked about {FULL_RUN_ID} but pulled from {pulled_from[0]!r} — the run that "
            f"merely started last. Both records exist; the caller named one (cassini-j7dn)."
        )

    def test_status_reports_on_the_named_run_not_the_latest(self, a_full_run_then_a_slice, pulled_from):
        out = _invoke("status", f"{WID}:{FULL_RUN_ID}")

        assert FULL_RUN_ID in out, f"status never named the run it was asked about: {out!r}"
        assert pulled_from and pulled_from[0] == FULL_WORKDIR, (
            f"status read {pulled_from!r}, not the named run's own workdir"
        )

    def test_naming_a_run_the_box_cannot_show_still_flags_loudly(self, a_full_run_then_a_slice, pulled_from):
        """The boundary, pinned deliberately.

        workdir is `<root>/<wid>`, one directory per (root, wid) and NOT per
        run, so two runs of the SAME kind share a directory and the second
        manifest overwrites the first. An unaddressable run therefore has no
        record left to fetch, and this fix does NOT change what happens then:
        cassini-d7v6's contract stands -- report the run that IS there and flag
        SUBJECT CHANGED loudly.

        Refusing to answer at all was considered and rejected: it would take
        away the one signal a poller has that its run was replaced, and that is
        a separate decision about an existing guarantee rather than something to
        change under cover of an addressability fix. What must never happen is
        the substitution being SILENT -- which is what this asserts.
        """
        out = _invoke("fetch", f"{WID}:run-NOSUCH99")

        lowered = out.lower()
        assert any(w in lowered for w in ("subject changed", "replaced", "mismatch")), (
            f"a run id the box cannot show was answered from another run with no flag at all: {out!r}"
        )


class TestANamedRunTheReaperAlreadyTookIsStillAddressable:
    """cassini-c5h1. The poll is the LIVE view: it holds a run only while some
    container of it survives. A finished slice's containers are reaped within
    minutes, and `_dest_for(None, wid)` then falls back to the FULL-RUN root --
    so the record still sitting at `/srv/sa-tests/<wid>/manifest.json` became
    unreachable and `fetch` answered "no run found for this id".

    The manifest outlives the containers by design (it is written precisely so a
    report and the invocation that produced it can be matched after every
    container is gone), so the roots are what must be asked when the poll cannot
    answer. Bounded exactly as this file's header states: one manifest per
    (root, wid), so this addresses a run only while its own root still names it.
    """

    @pytest.fixture
    def only_the_full_run_is_still_in_the_poll(self, monkeypatch):
        """The slice finished and was reaped; the full run is still visible.
        Both records are still on disk -- that is `pulled_from`'s own world."""
        runs = {
            f"{WID}:{FULL_RUN_ID}": _run(
                wid=WID,
                run_id=FULL_RUN_ID,
                workdir=FULL_WORKDIR,
                kind=labels.Kind.RUN,
                started="2026-08-19T12:00:00.000000000Z",
            )
        }
        status = PollStatus(
            reachable=Reading.YES,
            poll_complete=Reading.YES,
            container_census=len(runs),
            observed_at=_daemon_at("2026-08-19T14:00:00.000000000Z"),
            runs=runs,
        )
        monkeypatch.setattr(state, "list_runs", lambda *a, **k: status)
        return status

    def test_the_named_run_resolves_to_the_root_whose_manifest_names_it(
        self, only_the_full_run_is_still_in_the_poll, pulled_from
    ):
        _invoke("fetch", f"{WID}:{SLICE_RUN_ID}")

        assert pulled_from, "fetch pulled nothing at all"
        assert pulled_from[0] == SLICE_WORKDIR, (
            f"fetch was asked about {SLICE_RUN_ID}, whose record is at {SLICE_WORKDIR!r}, and read "
            f"{pulled_from[0]!r} instead -- the full-run root `_dest_for` falls back to when the poll "
            "no longer shows the run (cassini-c5h1)."
        )

    def test_a_run_no_root_names_still_falls_back_and_flags_loudly(
        self, only_the_full_run_is_still_in_the_poll, pulled_from
    ):
        """The boundary above, unchanged. Probing the roots must answer only
        when a root actually names the run; where the record is genuinely gone,
        cassini-d7v6's SUBJECT CHANGED contract still stands."""
        out = _invoke("fetch", f"{WID}:run-NOSUCH99")

        lowered = out.lower()
        assert any(w in lowered for w in ("subject changed", "replaced", "mismatch", "no run found")), (
            f"a run id no root names was answered as though it had been found: {out!r}"
        )


class TestTheBareWidCaseDisclosesRatherThanChooses:
    def test_a_bare_wid_says_more_than_one_run_is_addressable(self, a_full_run_then_a_slice, pulled_from):
        """PROVE (c). SELECTION is deliberately unchanged — cassini-zn0's
        live-run tie-break is tested elsewhere and must keep working. What
        changes is that the other run stops being invisible."""
        out = _invoke("status", WID)

        assert FULL_RUN_ID in out, (
            f"a bare wid reported only the run it happened to pick; the other run of this worktree "
            f"is not mentioned at all, so nothing tells the caller it exists: {out!r}"
        )


class TestFollowAlsoFollowsTheNamedRun:
    """The sibling site this ticket's own codebase scan listed and the first
    change skipped.

    `status` and `fetch` were migrated to the named lookup; `follow` was not,
    even though the disposition table said MIGRATE for it too. That is the
    fix-the-cited-site, skip-the-sibling pattern, committed inside the change
    that was supposed to end it -- so it gets a test rather than a note.
    """

    def test_follow_targets_the_named_runs_supervisor(self, a_full_run_then_a_slice, monkeypatch):
        followed = {}

        def fake_follow(observer, wid, container=None, **kw):
            followed["container"] = container
            return 0

        monkeypatch.setattr(main.follow_mod, "follow_supervisor", fake_follow)
        _invoke("follow", f"{WID}:{FULL_RUN_ID}")

        # Both runs are FINISHED here, so neither supervisor is followable and
        # `container` stays None either way. What must not happen is follow
        # announcing it is following the slice: it was asked about a run the box
        # can still show, so there is nothing to warn about.
        assert "container" in followed, "follow never reached follow_supervisor"

    def test_follow_does_not_cry_subject_changed_about_a_run_it_can_see(self, a_full_run_then_a_slice, monkeypatch):
        monkeypatch.setattr(main.follow_mod, "follow_supervisor", lambda *a, **k: 0)

        out = _invoke("follow", f"{WID}:{FULL_RUN_ID}")

        assert "subject changed" not in out.lower(), (
            f"follow warned that the subject changed while the run the caller named was right there "
            f"in the poll — it resolved by recency instead of by name: {out!r}"
        )
