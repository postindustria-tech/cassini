"""An idle server goes 30 minutes after it went idle, a Hetzner one only as its paid hour ends (cassini-2i57.62).

The owner's decisions of 2026-11-25. AWS EC2 bills a Linux instance by the
second with a 60-second minimum, so every idle minute there costs. Hetzner
Cloud bills every started hour of a server, counted from its creation, in
full, so the rest of an idle server's current hour is paid already and a run
may as well use it. So every pool's idle timeout drops from 120 to 30
minutes, an AWS server goes when it passes, and a Hetzner server past it is
kept to the last minutes of its paid hour and deleted inside them, never
after the hour turns. The margin is four of the controller's 2-minute ticks.

A project may set its own timeout in its profile (`idle_timeout_minutes`);
its full run carries it to its machine on the run's supervisor, which the
controller reads in its own look (`cassini top --once`), and the run that
ended last on a machine sets that machine's timeout. One that set none
leaves the pool's.

Every test drives reconcile and status against a configuration file and a
`CASSINI_FLEET_FAKE` world (tests/fleet_world.py), through the CLI or, for a
moment a test names, through `reconcile.reconcile(now=...)`, the clock the
command itself is handed.

    an idle AWS server?                                  deleted 30 minutes after it went idle
    an idle Hetzner server past its 30 minutes?          kept to its paid hour's last 8 minutes, deleted inside them
    its timeout passes inside those minutes?             deleted at once
    a look after the hour turned?                        kept for the next hour, which is paid already
    at any moment of three hours?                        deleted only inside an hour's last 8 minutes
    a run starts in that window?                         kept, and its clock restarts
    kept warm by min_idle_servers?                       until its paid hour's last minutes after the pool cools
    what do status and reconcile say?                    when it goes, and why then
    the run's project set its own timeout?               the run that ended last on the machine sets it
    a reading that carries one past the cap?             says nothing; every machine is still decided
    does the margin still match the cron?                four ticks of scripts/fleet-cron.sh's schedule
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

import pytest

from cassini import labels, lifecycle, model, top
from cassini.fleet import policy, reconcile
from tests.fleet_world import BUSY, IDLE, World, pool, server

SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)

# The owner's default, and the margin before a paid hour ends: four ticks
# of the controller's 2-minute cron.
DEFAULT_IDLE = 30 * MINUTE
MARGIN = 8 * MINUTE

# Every server here was created at 14:00, so its paid hours end on the hour.
CREATED = datetime(2026, 11, 25, 14, 0, tzinfo=timezone.utc)

# An AWS spot pool that sets no idle timeout, so the default applies.
SPOT = """
[pool]
name = "spot"
provider = "aws"
profile = "cassini-fleet"
market = "spot"
max_servers = 2
runs_per_server = 1
server_types = ["m7a.12xlarge"]
locations = ["eu-central-1a"]
image = "cassini-box"
archive_root = "/srv/fleet-archive"
"""

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    return " ".join(_ANSI.sub("", text).split())


class Judged(NamedTuple):
    action: str
    rule: str
    due_at: datetime | None
    reason: str


def _look(now: datetime, *, apply: bool = True, name: str = "burst-1") -> Judged:
    """One reconcile at `now`, applied unless `apply` is False; its verdict on `name`."""
    done = reconcile.reconcile(apply=apply, now=now)
    (verdict,) = [d.verdict for d in done.decisions if d.view.machine.name == name]
    return Judged(verdict.action.value, verdict.rule.value, verdict.due_at, verdict.reason)


def _hetzner(world: World, went_idle: datetime) -> None:
    """burst-1, a Hetzner server created at 14:00, idle since `went_idle`,
    in a pool that sets no idle timeout."""
    world.make(pool(idle=None), {"fleet-burst-1": IDLE}, [server("101", "burst-1", created=CREATED, busy_at=went_idle)])


# --- AWS: by the second ----------------------------------------------------


def test_an_idle_aws_server_is_deleted_30_minutes_after_it_went_idle(world):
    went_idle = CREATED + 10 * MINUTE
    world.make(
        SPOT,
        {"fleet-spot-1": IDLE},
        [server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=CREATED, busy_at=went_idle)],
    )
    before = _look(went_idle + DEFAULT_IDLE - SECOND, name="spot-1")
    assert (before.action, before.rule, before.due_at) == ("keep", "idle", went_idle + DEFAULT_IDLE)
    assert "paid hour" not in before.reason, before.reason
    assert world.deleted() == []

    due = _look(went_idle + DEFAULT_IDLE, name="spot-1")
    assert (due.action, due.rule) == ("delete", "idle"), due
    assert "past the pool's 30m idle timeout" in due.reason, due.reason
    assert world.deleted() == ["i-0abc0001"]


# --- Hetzner: to the end of the paid hour ------------------------------------


def test_an_idle_hetzner_server_is_kept_to_its_paid_hours_last_minutes_and_deleted_inside_them(world):
    went_idle = CREATED + 10 * MINUTE  # its 30 minutes pass at 14:40
    ends = CREATED + HOUR  # its first paid hour ends at 15:00
    goes = ends - MARGIN  # 14:52
    _hetzner(world, went_idle)

    before = _look(went_idle + DEFAULT_IDLE - SECOND)
    assert (before.action, before.rule, before.due_at) == ("keep", "idle", goes), before
    assert "the end of its paid hour" in before.reason, before.reason

    past = _look(went_idle + DEFAULT_IDLE)
    assert (past.action, past.rule, past.due_at) == ("keep", "paid-hour", goes), past
    assert f"kept to the end of its paid hour at {policy.at(ends)}" in past.reason, past.reason
    assert f"deleted at {policy.at(goes)} unless a run starts" in past.reason, past.reason

    assert _look(goes - SECOND).action == "keep"
    assert world.deleted() == []

    inside = _look(goes)
    assert (inside.action, inside.rule) == ("delete", "idle"), inside
    assert world.deleted() == ["101"]


def test_a_timeout_that_passes_inside_the_margin_deletes_the_server_at_once(world):
    went_idle = CREATED + 25 * MINUTE  # its 30 minutes pass at 14:55, inside 14:52-15:00
    _hetzner(world, went_idle)
    before = _look(went_idle + DEFAULT_IDLE - SECOND)
    assert (before.action, before.rule, before.due_at) == ("keep", "idle", went_idle + DEFAULT_IDLE), before

    due = _look(went_idle + DEFAULT_IDLE)
    assert (due.action, due.rule) == ("delete", "idle"), due
    assert world.deleted() == ["101"]
    assert went_idle + DEFAULT_IDLE < CREATED + HOUR, "deleted before the hour turned"


def test_a_look_after_the_hour_turned_keeps_the_server_for_the_next_paid_hour(world):
    """A look that missed the margin, the controller down or the tick lost:
    the next hour started, and it is paid in full, so the server stays for it."""
    _hetzner(world, CREATED + 10 * MINUTE)
    turned = _look(CREATED + HOUR)
    assert (turned.action, turned.rule, turned.due_at) == ("keep", "paid-hour", CREATED + 2 * HOUR - MARGIN), turned
    assert f"kept to the end of its paid hour at {policy.at(CREATED + 2 * HOUR)}" in turned.reason
    assert world.deleted() == []


def test_a_hetzner_server_is_deleted_only_inside_the_last_minutes_of_a_paid_hour(world):
    """Every minute of three hours after it went idle, and each edge of
    each margin to the second, judged without applying: the idle rule
    deletes exactly when its timeout has passed and the look falls inside
    the last 8 minutes of the hour it is in, so never after one turns; and
    a keep names a deletion time inside such a margin."""
    went_idle = CREATED + 10 * MINUTE
    _hetzner(world, went_idle)
    edges = [CREATED + n * HOUR + offset for n in range(1, 4) for offset in (-MARGIN - SECOND, -MARGIN, -SECOND)]
    moments = sorted({went_idle + n * MINUTE for n in range(3 * 60)} | set(edges))
    for now in moments:
        judged = _look(now, apply=False)
        into_hour = (now - CREATED) % HOUR
        due = now >= went_idle + DEFAULT_IDLE and into_hour >= HOUR - MARGIN
        assert (judged.action == "delete") is due, (now, judged)
        if judged.action == "keep":
            assert judged.due_at is not None and judged.due_at > now, (now, judged)
            assert (judged.due_at - CREATED) % HOUR >= HOUR - MARGIN, (now, judged)
    assert world.deleted() == []


def test_a_run_that_starts_in_the_window_keeps_the_server_and_restarts_its_clock(world):
    went_idle = CREATED + 10 * MINUTE
    _hetzner(world, went_idle)
    assert _look(CREATED + 45 * MINUTE).rule == "paid-hour"

    world.update(machines={"fleet-burst-1": BUSY})
    started = CREATED + 53 * MINUTE  # inside 14:52-15:00
    busy = _look(started)
    assert (busy.action, busy.rule) == ("mark-busy", "busy"), busy
    assert world.deleted() == []
    assert int(world.servers()["burst-1"]["labels"]["cassini.busy-at"]) == int(started.timestamp())

    # The run ends at once: its own 30 minutes pass at 15:23, in the next
    # paid hour, which it then has to its last minutes.
    world.update(machines={"fleet-burst-1": IDLE})
    after = _look(CREATED + 54 * MINUTE)
    assert (after.action, after.rule, after.due_at) == ("keep", "idle", CREATED + 2 * HOUR - MARGIN), after
    assert world.deleted() == []


def test_a_server_kept_warm_names_the_end_of_its_paid_hour_as_when_it_goes(world):
    """min_idle_servers keeps burst-1 warm while burst-2 runs; once the
    pool has been idle 30 minutes, at 15:23, it would be kept to 15:52, the
    last minutes of its second paid hour, so that is when it goes."""
    went_idle = CREATED + 10 * MINUTE
    world.make(
        pool(idle=None) + "min_idle_servers = 1\n",
        {"fleet-burst-1": IDLE, "fleet-burst-2": BUSY},
        [
            server("101", "burst-1", created=CREATED, busy_at=went_idle),
            server("102", "burst-2", created=CREATED, busy_at=CREATED + 53 * MINUTE),
        ],
    )
    warm = _look(CREATED + 53 * MINUTE, apply=False)
    assert (warm.action, warm.rule, warm.due_at) == ("keep", "min-idle", CREATED + 2 * HOUR - MARGIN), warm
    assert f"deleted at {policy.at(CREATED + 2 * HOUR - MARGIN)} unless a run starts" in warm.reason, warm.reason


# --- What status and reconcile say -----------------------------------------


def test_status_and_reconcile_say_when_a_kept_hetzner_server_goes_and_why(world):
    now = datetime.now(timezone.utc)
    created = now - 50 * MINUTE  # its paid hour ends in 10 minutes
    went_idle = now - 40 * MINUTE  # its 30 minutes passed 10 minutes ago
    ends, goes = created + HOUR, created + HOUR - MARGIN
    world.make(pool(idle=None), {"fleet-burst-1": IDLE}, [server("101", "burst-1", created=created, busy_at=went_idle)])
    reason = (
        f"no live run since {policy.at(went_idle)}, past the pool's 30m idle timeout; kept to the end of its paid "
        f"hour at {policy.at(ends)}: deleted at {policy.at(goes)} unless a run starts"
    )

    machines = {m["name"]: m for m in world.json("status")["machines"]}
    verdict = machines["burst-1"]["verdict"]
    assert (verdict["action"], verdict["rule"], verdict["reason"]) == ("keep", "paid-hour", reason), verdict
    assert abs(datetime.fromisoformat(verdict["due_at"]) - goes) <= SECOND, verdict
    assert f"burst-1: {reason}" in _plain(world.ok("status").stdout)

    decisions = {d["name"]: d for d in world.json("reconcile")["decisions"]}
    assert decisions["burst-1"]["verdict"]["reason"] == reason
    assert world.deleted() == []


# --- The project's own timeout ---------------------------------------------


class Ended(NamedTuple):
    """One ended run as the machine's poll holds it: its key and its supervisor."""

    key: str
    supervisor: model.Observation


def _ended(run_id: str, finished: datetime, idle_timeout_minutes: int | None, monkeypatch) -> Ended:
    """A full run that ended at `finished` on the machine, its supervisor
    labelled as `cassini run` launches it, with the profile's
    `idle_timeout_minutes`."""
    monkeypatch.setattr(lifecycle, "runtime_docker_socket", lambda: "/var/run/docker.sock")
    wid = f"sa-{run_id[:8]}"
    spec = lifecycle.supervisor_spec(
        wid=wid,
        worktree="salesagent-1210",
        branch="main",
        run_id=run_id,
        base=model.RUN_ROOT,
        workdir=f"{model.RUN_ROOT}/{wid}",
        suites=(),
        command=["./run_all_tests.sh"],
        max_parallel=1,
        forward={},
        kind=labels.Kind.RUN,
        box=None,
        required_services=(),
        provisioning_services=(),
        daemon_name="the-verified-daemon",
        image="sha256:" + "a" * 64,
        machine_max_runs=1,
        idle_timeout_minutes=idle_timeout_minutes,
    )
    supervisor = model.Observation(
        {
            "Id": run_id[:12],
            "State": {
                "Running": False,
                "StartedAt": (finished - 20 * MINUTE).strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
                "FinishedAt": finished.strftime("%Y-%m-%dT%H:%M:%S.000000000Z"),
                "ExitCode": 0,
            },
            "Config": {"Labels": spec.labels},
        }
    )
    return Ended(str(model.RunKey(wid, run_id)), supervisor)


def _reading(*rows: Ended, at: datetime) -> dict:
    """The machine's `cassini top --once` reading of those ended runs, as
    cassini.top.as_json writes it."""
    observed = model.DaemonTime(info={"SystemTime": at.strftime("%Y-%m-%dT%H:%M:%S.000000000Z")})
    status = model.PollStatus(
        reachable=model.Reading.YES,
        poll_complete=model.Reading.YES,
        container_census=len(rows),
        observed_at=observed,
        runs={row.key: model.RunState(observed_at=observed, containers=(row.supervisor,)) for row in rows},
    )
    host = top.HostStats(cores=48, load1=1.0, load5=1.0, mem_total_gb=184.0, mem_used_gb=8.0, psi_cpu=None)
    return json.loads(top.as_json(host, status))


def _spot(world: World, reading: dict, went_idle: datetime) -> None:
    world.make(
        SPOT,
        {"fleet-spot-1": {"top_once": reading}},
        [server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=CREATED, busy_at=went_idle)],
    )


def test_the_run_that_ended_last_on_a_machine_sets_its_idle_timeout(world, monkeypatch):
    first, last = CREATED + 30 * MINUTE, CREATED + 50 * MINUTE
    reading = _reading(
        _ended("1" * 32, first, 55, monkeypatch),
        _ended("2" * 32, last, 45, monkeypatch),
        at=last,
    )
    rows = {r["run_id"]: r for r in reading["runs"]}
    assert (rows["1" * 32]["idle_timeout_minutes"], rows["2" * 32]["idle_timeout_minutes"]) == (55, 45)
    _spot(world, reading, last)

    before = _look(last + 45 * MINUTE - SECOND, name="spot-1")
    assert (before.action, before.due_at) == ("keep", last + 45 * MINUTE), before
    due = _look(last + 45 * MINUTE, name="spot-1")
    assert (due.action, due.rule) == ("delete", "idle"), due
    assert "past its last run's 45m idle timeout" in due.reason, due.reason
    assert world.deleted() == ["i-0abc0001"]


def test_a_machine_whose_last_run_set_no_timeout_takes_its_pools(world, monkeypatch):
    first, last = CREATED + 30 * MINUTE, CREATED + 50 * MINUTE
    reading = _reading(
        _ended("1" * 32, first, 55, monkeypatch),
        _ended("2" * 32, last, None, monkeypatch),
        at=last,
    )
    assert {r["run_id"]: r["idle_timeout_minutes"] for r in reading["runs"]}["2" * 32] is None
    _spot(world, reading, last)
    judged = _look(last + DEFAULT_IDLE, name="spot-1")
    assert (judged.action, judged.rule) == ("delete", "idle"), judged
    assert "past the pool's 30m idle timeout" in judged.reason, judged.reason


def test_a_projects_timeout_on_a_hetzner_server_still_ends_with_its_paid_hour(world, monkeypatch):
    """45 minutes after a run that ended at 14:50 is 15:35, in the second
    paid hour, so the server stays to 15:52."""
    last = CREATED + 50 * MINUTE
    reading = _reading(_ended("2" * 32, last, 45, monkeypatch), at=last)
    world.make(
        pool(idle=None),
        {"fleet-burst-1": {"top_once": reading}},
        [server("101", "burst-1", created=CREATED, busy_at=last)],
    )
    past = _look(last + 45 * MINUTE)
    assert (past.action, past.rule, past.due_at) == ("keep", "paid-hour", CREATED + 2 * HOUR - MARGIN), past
    assert "past its last run's 45m idle timeout" in past.reason, past.reason
    assert _look(CREATED + 2 * HOUR - MARGIN).action == "delete"
    assert world.deleted() == ["101"]


@pytest.mark.parametrize("carried", [10**15, 61], ids=["huge", "past-the-hour"])
def test_a_reading_that_carries_a_timeout_past_the_cap_says_nothing_and_every_machine_is_decided(
    world, monkeypatch, carried
):
    """A reading whose run carries more than the hour its supervisor is kept
    names no timeout: the pool's applies, and reconcile and status decide
    every machine, the others included, rather than fail on its arithmetic."""
    last = CREATED + 50 * MINUTE
    reading = _reading(_ended("2" * 32, last, 45, monkeypatch), at=last)
    (run,) = reading["runs"]
    run["idle_timeout_minutes"] = carried
    world.make(
        SPOT,
        {"fleet-spot-1": {"top_once": reading}, "fleet-spot-2": IDLE},
        [
            server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=CREATED, busy_at=last),
            server("i-0abc0002", "spot-2", pool="spot", provider="aws", created=CREATED, busy_at=last),
        ],
    )
    done = reconcile.reconcile(apply=True, now=last + DEFAULT_IDLE)
    judged = {d.view.machine.name: (d.verdict.action.value, d.verdict.reason) for d in done.decisions}
    assert {name: action for name, (action, _) in judged.items()} == {"spot-1": "delete", "spot-2": "delete"}
    assert "past the pool's 30m idle timeout" in judged["spot-1"][1], judged
    assert sorted(world.deleted()) == ["i-0abc0001", "i-0abc0002"]


def test_a_supervisor_label_of_thousands_of_digits_reads_as_no_timeout_and_status_decides_every_machine(
    world, monkeypatch
):
    last = CREATED + 50 * MINUTE
    row = _ended("2" * 32, last, None, monkeypatch)
    huge = {**row.supervisor.attrs["Config"]["Labels"], labels.IDLE_TIMEOUT: "9" * 5000}
    attrs = {**row.supervisor.attrs, "Config": {"Labels": huge}}
    reading = _reading(Ended(row.key, model.Observation(attrs)), at=last)
    assert reading["runs"][0]["idle_timeout_minutes"] is None
    world.make(
        SPOT,
        {"fleet-spot-1": {"top_once": reading}, "fleet-spot-2": IDLE},
        [
            server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=CREATED, busy_at=last),
            server("i-0abc0002", "spot-2", pool="spot", provider="aws", created=CREATED, busy_at=last),
        ],
    )
    machines = {m["name"]: m["verdict"] for m in world.json("status")["machines"]}
    assert set(machines) == {"spot-1", "spot-2"}, machines
    assert all(v["rule"] == "idle" for v in machines.values()), machines


# --- The margin and the cron it is counted in -------------------------------


def test_the_margin_is_four_ticks_of_the_reconcile_cron():
    """The margin is counted in the controller's ticks (policy.RECONCILE_TICK_S),
    and the tick is the cron schedule scripts/fleet-cron.sh installs."""
    script = (Path(__file__).resolve().parent.parent / "scripts" / "fleet-cron.sh").read_text()
    (schedule,) = re.findall(r'^line="(\*/\d+) \* \* \* \* .*fleet reconcile --apply', script, re.MULTILINE)
    assert int(schedule.removeprefix("*/")) * 60 == policy.RECONCILE_TICK_S
    assert policy.PAID_HOUR_MARGIN_S == 4 * policy.RECONCILE_TICK_S == MARGIN.total_seconds()


@pytest.mark.parametrize("hourly", [True, False], ids=["hetzner", "aws"])
def test_the_default_idle_timeout_is_30_minutes(world, hourly):
    """A pool that sets no idle_timeout_minutes takes 30, on either provider."""
    from cassini.fleet import config

    world.make(pool(idle=None) if hourly else SPOT)
    loaded = config.load(world.config)
    assert loaded is not None
    (only,) = loaded.pools
    assert only.idle_timeout_s == DEFAULT_IDLE.total_seconds()
    assert only.timeouts.hourly is hourly
