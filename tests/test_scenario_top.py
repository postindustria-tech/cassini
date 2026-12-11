"""What `cassini top` SHOWS for a world of real containers. Outcomes, not text.

cassini-qay.2, step 5. Every assertion here is over `top.rows()` — the data seam
(cassini/top.py:337) that returns the row dicts plus the hidden count — computed
from `state.runs_from().runs` over a real `POLL_CMD` reply from a real daemon holding
containers a real `labels.build()` labelled.

## Why not the rendered table

The tests these replace ask "is `sa-a1` somewhere in the output". That passes
while the table shows nine rows for one worktree, calls a passing run UNHEALTHY,
or shreds the branch column — all three shipped green on 2026-08-13. A substring
cannot see WHICH row a value landed in, and the row is the whole question.

## Which columns are asserted exactly, and which by shape

Four of the nine LIVE_COLUMNS are not deterministic: CPU and MEM come from
`docker stats` (load-dependent), ELAPSED from wall time, QUIET from log recency.
Pinning a number there buys a flake, not coverage. So:

    exact      RUN, WORKTREE, BRANCH, STATE, SUP   (Text cells as plain + style)
    shape      CPU, MEM, ELAPSED, QUIET

The missing-stats case is asserted as WHICH SENTINEL appears — "-" and never
"0%", because a zero reads as measured and is not.

rich's `Text.__eq__` compares plain text and spans and NOT the style attribute,
so `Text("up", style="green") == Text("up")` is True. Every cell comparison here
is therefore `(cell.plain, cell.style)`, or the assertion would be blind to a
colour change — the difference between "ORPHAN in red" and "ORPHAN in green" is
the entire content of that column.
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from dataclasses import replace

import pytest

from cassini import model, state, top
from tests import capabilities, capture, worlds


def _status_for(runs, *, reachable=None, complete=None, container_census=-1, when="2026-08-13T10:55:00.000000000Z"):
    """A PollStatus around an already-built run map, for tests that care about
    the RUNS and not about the poll's own verdict.

    `as_json` now takes the poll's verdict rather than a bare run map, because a
    payload that cannot say whether the daemon answered is the defect
    cassini-n782 closes. Tests that predate that still want to hand it runs, so
    they wrap them here rather than each inventing a different default.
    """
    return model.PollStatus(
        reachable=reachable or model.Reading.YES,
        poll_complete=complete or model.Reading.YES,
        container_census=container_census if container_census >= 0 else len(runs),
        observed_at=model.DaemonTime(info={"SystemTime": when}),
        runs=runs,
    )


pytestmark = pytest.mark.capture

# ABSENCE of a daemon skips; the WRONG daemon fails (capture.DaemonRefused,
# raised inside the fixture). The asymmetry is deliberate and matches
# tests/test_capture_freshness.py:65 — a machine with no Docker legitimately
# cannot run this, while a machine that would answer from the production box
# must never quietly proceed.
requires_daemon = pytest.mark.skipif(not capture.daemon_name(), reason="no local Docker daemon")

PERCENT = re.compile(r"^\d+(\.\d+)?%$")
BYTES = re.compile(r"^\d+(\.\d+)?(MiB|GiB)$")
DURATION = re.compile(r"^(\d+h\d{2}m|\d+m\d{2}s)$")


def _mine(runs: dict, wid: str) -> dict:
    """One world's runs out of the whole-daemon poll.

    Eight worlds share one daemon (one dind start is ~17s; eight would be two
    minutes), and `state._group` keys on `wid:run-id`, so per-world exactness is
    preserved by slicing before `rows()` rather than by isolating the daemon.
    """
    return {k: r for k, r in runs.items() if r.wid == wid}


@requires_daemon
def test_the_live_run_says_which_run_in_which_worktree_on_which_branch(built_worlds, runs) -> None:
    """One row, and every identifying cell is exactly right.

    The reported defect: a table where the value was present and the row it was
    in was wrong. RUN is the run id rather than the worktree because restarting
    in a worktree makes a NEW run (cassini-a5z), and BRANCH is untruncated
    because the 28-char cut removed the character distinguishing fix/ from feat/.
    """
    w = built_worlds["live-run"]
    rows, hidden = top.rows(_mine(runs, w.wid))

    assert len(rows) == 1, f"one live run must be exactly one row, got {rows}"
    row = rows[0]
    assert row["RUN"] == f"{w.wid}:{w.run_ids[0][:8]}", (
        "RUN is wid:run_id (cassini-qf6) -- status/kill/fetch need the wid"
    )
    assert row["WORKTREE"] == w.worktree
    assert row["BRANCH"] == w.branch
    # This world's container prints no suite-identifying output, so `suite`
    # is genuinely None — the display must say so plainly rather than
    # printing the phase word "testing" as if it were a suite name
    # (cassini-e4q: that exact fallback was the reported bug).
    assert (row["STATE"].plain, row["STATE"].style) == ("FULL (suite unknown)", "green")
    assert (row["SUP"].plain, row["SUP"].style) == ("up", "green")
    assert hidden == 0, "nothing about a single live run is hidden"


@requires_daemon
def test_work_with_no_supervisor_is_loud_in_both_cells(built_worlds, runs) -> None:
    """An orphaned stack says so in STATE *and* in SUP.

    One column alone lets a reader miss it: STATE is where the eye goes and SUP
    is the column that says whether anyone owns the run. The observed leak ran
    3h43m at 11.1% CPU with `cassini top` showing it and nothing acting.

    Hidden by DEFAULT while it is fresh, and that is not a bug being pinned by
    accident: `_worth_a_row` treats work without a supervisor as residue until
    the reaper's own grace period has passed, so that a run whose supervisor has
    just exited does not become a standing alarm. The refusal itself was untested.
    """
    w = built_worlds["orphaned-stack"]
    mine = _mine(runs, w.wid)

    shown, hidden = top.rows(mine)
    assert shown == [], "a stack orphaned seconds ago is residue, not an alarm"
    assert hidden == 1

    rows, _ = top.rows(mine, show_all=True)
    assert len(rows) == 1
    assert rows[0]["STATE"].plain.endswith("⚠ NO SUPERVISOR"), rows[0]["STATE"].plain
    assert rows[0]["STATE"].style == "bold red"
    assert (rows[0]["SUP"].plain, rows[0]["SUP"].style) == ("ORPHAN", "bold red")


@requires_daemon
def test_a_finished_run_is_counted_not_shown_and_shown_under_all(built_worlds, runs) -> None:
    """Five finished worktrees collapse to nothing, and are COUNTED.

    The 3770252 defect: a run that passed was displayed as
    `⚠ UNHEALTHY adcp-server +2`, because its supervisor had exited 0 after
    "7 passed in 5.15s" and what remained was the compose stack winding down —
    whose containers report unhealthy WHILE THEY STOP. Every successful run
    became a standing alarm the moment it succeeded.

    So the primary world here is exactly that shape (exited supervisor, work
    still running and failing its healthcheck) and it must be HIDDEN; the four
    residue worlds are the ordinary end of a run and must be hidden too. Nothing
    is deleted — the caption count is the contract, and --all shows them.
    """
    family = {name: w for name, w in built_worlds.items() if name.startswith("finished-run")}
    assert len(family) == 5, "the residue multiplier must build five finished worktrees"
    wids = {w.wid for w in family.values()}
    mine = {k: r for k, r in runs.items() if r.wid in wids}

    shown, hidden = top.rows(mine)
    assert shown == [], "a finished run is not an alarm"
    assert hidden == 5, "every finished worktree must be counted, never silently dropped"

    rows, _ = top.rows(mine, show_all=True)
    by_worktree = {r["WORKTREE"]: r for r in rows}
    assert set(by_worktree) == wids

    winding_down = by_worktree[built_worlds["finished-run"].wid]
    assert winding_down["STATE"].plain.startswith("⚠ UNHEALTHY"), winding_down["STATE"].plain

    residue = by_worktree[built_worlds["finished-run-2"].wid]
    assert (residue["STATE"].plain, residue["STATE"].style) == ("finished (residue)", "dim")
    assert (residue["SUP"].plain, residue["SUP"].style) == ("exited", "yellow")


@requires_daemon
def test_an_unhealthy_stack_names_one_service_and_counts_the_rest(built_worlds, runs) -> None:
    """The STATE cell must not starve BRANCH (test_model.py:1940's behaviour).

    Three services failing at once is the real shape — a server that dies at
    import takes its proxies with it. Listing all three made the cell 41
    characters wide and BRANCH is the only column that can shrink, so the roster
    is what wrapped the branch even on a 140-column terminal. One name and a
    count; `--once` carries the full list.
    """
    w = built_worlds["unhealthy-but-working"]
    rows, _hidden = top.rows(_mine(runs, w.wid))

    assert len(rows) == 1
    state = rows[0]["STATE"]
    # The DURATION is new (cassini-34z4) and is the point: a bare health bit
    # read identically at 30 seconds (startup noise) and at 58 minutes (a dead
    # run grading thousands of tests against nothing). The service name, the
    # "+N" count and the style are unchanged, so what this test pinned about
    # WHICH service speaks for the run still holds exactly.
    #
    # Not pinned literally, because the number is a real elapsed time against a
    # freshly-built world and would make this test a clock race. "at least"
    # appears when the failing streak has outrun docker's five-entry Health.Log
    # cap, which is honest rather than a number cassini cannot justify.
    assert state.style == "bold red"
    assert state.plain.startswith("⚠ UNHEALTHY adcp-server"), state.plain
    assert state.plain.endswith("+2"), state.plain
    assert re.search(r"for (at least )?\d+[hm]\d{2}[ms]", state.plain), state.plain
    # A failing healthcheck is not a dead run: the supervisor is still up, and
    # the reported case had the display saying `provisioning…` about a stack
    # whose server was already gone.
    assert (rows[0]["SUP"].plain, rows[0]["SUP"].style) == ("up", "green")


@requires_daemon
def test_an_unhealthy_stack_says_how_long_it_has_been_unhealthy(built_worlds, runs) -> None:
    """cassini-34z4's outstanding half, beside the test that names the service.

    Naming the service landed under cassini-qay.16; the DURATION did not, and
    the duration is the whole difference between a probe that flapped once and a
    server that has been dead since the run's first second. The reported reading
    said plain RUNNING for 54 minutes over exactly that. `unhealthy_required` is
    computed correctly and carries bare names, so nothing downstream can say
    how long -- which is why this belongs beside the roster assertion above
    rather than in a test of its own module: they are one cell.

    The number itself moves with wall time, so what is pinned is that a duration
    is THERE, in the shape top.format_elapsed writes.
    """
    w = built_worlds["unhealthy-but-working"]
    run = next(iter(_mine(runs, w.wid).values()))

    text = top.unhealthy_required_text(run)
    assert text is not None and "adcp-server" in text, text
    assert re.search(r"\d+h\d{2}m|\d+m\d{2}s", text), (
        f"the one shared formatter -- which `cassini status` and the dashboard both read -- still says "
        f"nothing about how long the declared service has been failing: {text!r}"
    )


@requires_daemon
def test_an_ancillary_container_failing_its_probe_is_not_the_runs_state(built_worlds, runs) -> None:
    """cassini-qay.6. A busy sidecar's healthcheck must not speak for the run.

    Owner, verbatim: "unhealthy SCP server or something, it actually means that
    it is actively consuming the resources and maybe the health check of the
    container is a little bit too aggressive. but it says nothing about what
    state is the run in... it just pollutes the view with useless information."
    Twice in one day a PASSING run was displayed as `⚠ UNHEALTHY …`, and the
    second time the owner had already told an agent to use it again. An alarm
    that fires on healthy work trains the reader to ignore alarms.

    The distinction is not "stop reporting health" — the run above this one, a
    stack whose declared services are down, must stay loud, and does. It is
    that the REPO says which services carry its runs, that statement rides the
    supervisor's own labels, and a container outside it can no longer conjure
    the STATE cell. Here every declared service is passing and `creative-agent`
    is not one of them, so STATE says what the run is DOING.

    The demotion is a DISPLAY decision, so `--once` still reports the service:
    removing it from the view is not the same as not knowing it.
    """
    w = built_worlds["unhealthy-sidecar"]
    mine = _mine(runs, w.wid)
    shown, _hidden = top.rows(mine)

    assert len(shown) == 1, f"a working run is one row, got {shown}"
    # Same fallback as the other scenario test above — this world's
    # container prints no suite-identifying output either.
    assert (shown[0]["STATE"].plain, shown[0]["STATE"].style) == ("SLICE (suite unknown)", "green")
    assert (shown[0]["SUP"].plain, shown[0]["SUP"].style) == ("up", "green")

    # NOWHERE in the table, not merely absent from STATE. The cell is the site
    # of the defect, but the claim being made is about the whole row the
    # operator reads.
    printed = " ".join(str(cell.plain if hasattr(cell, "plain") else cell) for row in shown for cell in row.values())
    assert "UNHEALTHY" not in printed, printed
    assert "creative-agent" not in printed, printed

    # …and the fact itself is not lost. `unhealthy` is the DATA and keeps every
    # failing service, ancillary ones included, for the scripts and agents that
    # consume this.
    host = top.HostStats(cores=1, load1=0.0, load5=0.0, mem_total_gb=1.0, mem_used_gb=0.0, psi_cpu=None)
    payload = json.loads(top.as_json(host, _status_for(mine)))
    assert [r["unhealthy"] for r in payload["runs"]] == [["creative-agent"]], payload["runs"]


@requires_daemon
def test_a_second_repos_finished_stack_is_not_resurrected_as_provisioning(built_worlds, runs) -> None:
    """A declared custom roster survives its supervisor, not its run lifetime."""
    w = built_worlds["second-repo-stack"]
    mine = _mine(runs, w.wid)

    rows, _ = top.rows(mine, show_all=True)
    assert len(rows) == 1, f"one second-repo run is one row, got {rows}"
    assert (rows[0]["STATE"].plain, rows[0]["STATE"].style) == ("idle (sidecar)", "dim")
    assert (rows[0]["SUP"].plain, rows[0]["SUP"].style) == ("exited", "yellow")
    assert rows[0]["ELAPSED"] == "-"

    # The declaration reached the run off its own labels, rather than the phase
    # being right by accident.
    run = next(iter(mine.values()))
    assert run.provisioning_services == ("api", "redis", "worker")
    assert run.phase is model.Phase.IDLE


@requires_daemon
def test_a_second_repos_live_stack_is_provisioning_with_its_own_clock(monkeypatch) -> None:
    """Custom service declarations still identify actual live preparation."""
    # Keep the shared finished world above intact. A private daemon proves
    # the live case without adding containers to another scenario's census.
    private_daemon = contextmanager(worlds.scenario_daemon.__wrapped__)
    with private_daemon() as isolated:
        original = worlds.A_SECOND_REPOS_STACK
        resources = tuple(replace(r, running=True) if r.key == "supervisor" else r for r in original.resources)
        active = capture.build_world(isolated.host, isolated.session, replace(original, resources=resources))
        worlds.use_scenario_daemon_for_state(monkeypatch, isolated)
        polled = state.list_runs(capabilities.observer())
        mine = _mine(polled.runs, active.wid)
        rows, _ = top.rows(mine)
        assert len(rows) == 1
        assert (rows[0]["STATE"].plain, rows[0]["STATE"].style) == ("provisioning…", "dim")
        assert (rows[0]["SUP"].plain, rows[0]["SUP"].style) == ("up", "green")
        assert DURATION.match(rows[0]["ELAPSED"])
        run = next(iter(mine.values()))
        assert run.provisioning_services == ("api", "redis", "worker")
        assert run.phase is model.Phase.PROVISIONING


@requires_daemon
def test_two_runs_in_one_worktree_show_the_live_one_and_count_the_other(built_worlds, runs) -> None:
    """One row per worktree, and it is the run that is HAPPENING.

    Nine exited supervisors for one worktree buried the one actually running
    (cassini-03k.31). Identity stays per-run — the row carries the live run's own
    id, not the older one's — and the older run is counted, not merged: merging
    is what made a stale entry's numbers readable as the live run's.
    """
    w = built_worlds["two-runs-one-worktree"]
    rows, hidden = top.rows(_mine(runs, w.wid))

    assert len(rows) == 1
    assert rows[0]["RUN"] == f"{w.wid}:{w.run_ids[1][:8]}", "the LIVE run must own the row"
    assert rows[0]["RUN"] != f"{w.wid}:{w.run_ids[0][:8]}"
    assert (rows[0]["SUP"].plain, rows[0]["SUP"].style) == ("up", "green")
    assert hidden == 1


@requires_daemon
def test_two_simultaneously_live_runs_still_collapse_to_one_row(built_worlds, runs) -> None:
    """cassini-qay.28: unlike two-runs-one-worktree, BOTH supervisors here are
    live, so both pass _worth_a_row and reach _visible's per-worktree
    competition together — the collapse this world exists to exercise. No
    other world puts two HAPPENING runs in front of _rank at once.
    """
    w = built_worlds["two-simultaneously-live-runs"]
    rows, hidden = top.rows(_mine(runs, w.wid))

    assert len(rows) == 1, f"two simultaneously-live runs for one worktree produced {len(rows)} rows"
    assert rows[0]["RUN"] in (f"{w.wid}:{w.run_ids[0][:8]}", f"{w.wid}:{w.run_ids[1][:8]}")
    assert (rows[0]["SUP"].plain, rows[0]["SUP"].style) == ("up", "green")
    assert hidden == 1


@requires_daemon
def test_an_idle_worktree_says_which_idle_it_is(built_worlds, runs) -> None:
    """A warm sidecar with nothing using it is `idle (sidecar)`, and SUP is "-".

    The display printed "idle (sidecar)" for every IDLE phase while
    `docker ps --filter label=cassini.role=sidecar` returned nothing at all — a
    confident claim about a warm database that did not exist. Here the sidecar
    genuinely exists, so the claim is true, and the run has nothing to own: "-",
    not ORPHAN and not "n/a".
    """
    w = built_worlds["warm-sidecar"]
    rows, _ = top.rows(_mine(runs, w.wid))

    assert len(rows) == 1
    assert (rows[0]["STATE"].plain, rows[0]["STATE"].style) == ("idle (sidecar)", "dim")
    assert (rows[0]["SUP"].plain, rows[0]["SUP"].style) == ("-", "dim")
    assert rows[0]["RUN"] == "-", "an idle worktree is not a run and has no run id"


@requires_daemon
def test_the_measured_columns_have_the_right_type_and_shape(built_worlds, runs) -> None:
    """CPU/MEM/ELAPSED/QUIET by SHAPE, because their values are load-dependent.

    Shape is not nothing here: CPU read "-" permanently from the monitor rewrite
    until the stats/inspect id join was fixed, and a column that never has a
    value trains the reader to ignore the table. This fails if that join breaks
    again.
    """
    w = built_worlds["live-run"]
    rows, _ = top.rows(_mine(runs, w.wid))
    row = rows[0]

    assert PERCENT.match(row["CPU"]), f"CPU is not a percentage: {row['CPU']!r}"
    assert BYTES.match(row["MEM"]), f"MEM is not a byte total: {row['MEM']!r}"
    assert DURATION.match(row["ELAPSED"]), f"ELAPSED is not a duration: {row['ELAPSED']!r}"
    assert DURATION.match(row["QUIET"].plain), f"QUIET is not a duration: {row['QUIET'].plain!r}"


@requires_daemon
def test_a_run_with_no_stats_says_not_measured_and_not_zero(built_worlds, runs) -> None:
    """WHICH SENTINEL, not "a falsy value".

    `docker stats` reports nothing for an exited container. "0%" would read as
    measured-and-idle; "-" reads as not measured. The distinction is the whole
    reason `model._bytes` returns None rather than 0 for something it cannot
    parse.
    """
    w = built_worlds["finished-run-2"]
    rows, _ = top.rows(_mine(runs, w.wid), show_all=True)

    assert len(rows) == 1
    assert rows[0]["CPU"] == "-"
    assert rows[0]["MEM"] == "-"
    assert rows[0]["ELAPSED"] == "-", "an idle workspace has no clock, and 0m00s would be a lie"


@requires_daemon
def test_the_union_of_rows_is_exactly_the_worlds_built_and_the_tenant_is_absent(built_worlds, runs) -> None:
    """The whole-daemon assertion: nothing extra, and nothing of anyone else's.

    This is the one that cannot be made per-world. `hidden` is a property of the
    whole runs dict, and "another tenant's containers are ABSENT" is only
    meaningful over everything the daemon holds. The tenant carries compose
    labels and no cassini labels — the shape verified against a real stack — and
    one of its two containers has `cassini` INSIDE its working_dir path but is
    not under a run root: a substring match would claim it (found live on this
    machine's own scratchpad path).
    """
    live = {name: w for name, w in built_worlds.items() if name != "foreign-tenant"}
    shown, hidden = top.rows(runs)

    # Shown by default: exactly the worlds that are HAPPENING.
    assert {r["WORKTREE"] for r in shown} == {
        built_worlds["live-run"].wid,
        built_worlds["warm-sidecar"].wid,
        built_worlds["two-runs-one-worktree"].wid,
        # Both supervisors are live, so this world is HAPPENING too — the
        # collapse to one row is exactly what it exists to prove (cassini-qay.28).
        built_worlds["two-simultaneously-live-runs"].wid,
        built_worlds["unhealthy-but-working"].wid,
        # A working run whose ancillary container fails its probe is HAPPENING
        # and shows — quietly. What changed for it is the STATE cell, not
        # whether it earns a row (cassini-qay.6).
        built_worlds["unhealthy-sidecar"].wid,
        # cassini-zn0's two worlds. Both carry a LIVE supervisor, so both are
        # HAPPENING and earn a row; each collapses to ONE row because a slice
        # and a full run from one worktree share a wid, which is the collision
        # those worlds exist to express.
        built_worlds["slice-beside-a-full-run"].wid,
        built_worlds["slice-beside-a-finished-run"].wid,
    }
    assert hidden == len(runs) - len(shown)

    everything, _ = top.rows(runs, show_all=True)
    assert {r["WORKTREE"] for r in everything} == {w.wid for w in live.values()}

    tenant = built_worlds["foreign-tenant"]
    printed = " ".join(
        str(cell.plain if hasattr(cell, "plain") else cell) for row in everything for cell in row.values()
    )
    for name in tenant.containers.values():
        assert name not in printed, f"another tenant's container {name} reached the display"
    assert tenant.wid not in printed


@requires_daemon
def test_the_machine_readable_form_is_a_contract(runs) -> None:
    """`--once` keys and TYPES, over the same real poll.

    Scripts and agents consume this. Every key below was added because something
    could only be seen in the rich table, and an agent asked "is anything wedged"
    could not answer from json.

    The host half is out of scope: it comes from a /proc probe on the box, not
    from the daemon, so it is passed as a stand-in and nothing here asserts on it.
    """
    host = top.HostStats(cores=1, load1=0.0, load5=0.0, mem_total_gb=1.0, mem_used_gb=0.0, psi_cpu=None)
    payload = json.loads(top.as_json(host, _status_for(runs)))

    assert payload["runs"], "the machine-readable form reported no runs at all"
    for run in payload["runs"]:
        assert isinstance(run["id"], str)
        assert run["worktree"] is None or isinstance(run["worktree"], str)
        # "failed" added cassini-kloa: a supervisor whose exit code this poll
        # read as a known nonzero value, with nothing left running -- the
        # honest terminal state a dead run used to fall through to "idle"
        # for, which had no way to distinguish it from a workspace nothing
        # ever ran in. two-runs-one-worktree's own OLDER supervisor (exit 7)
        # is exactly this shape, in the very fixture this test reads.
        assert run["phase"] in {"building", "provisioning", "testing", "idle", "failed"}
        assert run["supervisor"] in {None, "running", "exited"}
        assert isinstance(run["orphaned"], bool)
        assert isinstance(run["unhealthy"], list)
        assert run["elapsed_s"] is None or isinstance(run["elapsed_s"], int)
        assert run["age_s"] is None or isinstance(run["age_s"], int)
        assert run["quiet_s"] is None or isinstance(run["quiet_s"], int)
        assert isinstance(run["cpu"], str) and isinstance(run["mem"], str)
        # Tri-state (cassini-rm9s), like `reachable`/`poll_complete` on the
        # payload above: serialised as the Reading enum's own `.value`.
        assert run["reached_work"] in {"yes", "no", "unknown"}
        # cassini-i8uj: how a finished run ended, from its own record. Null
        # while nothing has finished; "unknown" for every exited supervisor in
        # these worlds, whose workdirs hold no record on this machine.
        assert run["ended"] in {None, "tests_ran", "broke", "unknown"}
        assert (run["ended"] is None) == (run["supervisor"] != "exited"), run
        assert run["executed"] is None or isinstance(run["executed"], int)
        assert run["provisioning_error"] is None or isinstance(run["provisioning_error"], str)
        # cassini-2i57.62: what the fleet's controller times an idle machine
        # by. RFC 3339 once the supervisor exited; the profile's minutes, or
        # null where it set none, as every run in these worlds.
        assert run["finished_at"] is None or isinstance(run["finished_at"], str)
        assert run["idle_timeout_minutes"] is None or isinstance(run["idle_timeout_minutes"], int)
    # "busy" means genuinely ACTIVE, not merely "not idle" -- cassini-kloa's
    # own Phase.FAILED is proof a run can be neither: dead, nothing running,
    # and definitely not idle in the sense IDLE's docstring means. `!= "idle"`
    # was the same naive default this whole ticket exists to close, one field
    # over, and two-runs-one-worktree's failed older supervisor is enough to
    # make the two formulas disagree if this one is not fixed too.
    assert payload["slots"]["busy"] == sum(
        1 for r in payload["runs"] if r["phase"] in {"building", "provisioning", "testing"}
    )
