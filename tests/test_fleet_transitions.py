"""A fleet server's recorded phase, the step a look sees from it, and the journal (cassini-2i57.23).

docs/architecture/fleet-state.md, "Server", "Tracing", invariants 9 and 12.
Every `cassini fleet reconcile --apply` compares each server's recorded
phase (its cassini.phase label, or for a server no listing returns, the
journal's last line) with the phase it observes, classifies the step by the
page's table, records the observed phase through the one label writer, and
appends one journal line per change to the controller's journal. A look
that changes nothing appends nothing. `cassini fleet status` and a dry run
report the same steps and anomalies and record nothing.

Every test drives the real CLI against the shared fake world
(tests/fleet_world.py); the journal is the file `CASSINI_FLEET_JOURNAL`
names, which the world points into the test's own directory.

The questions, and the tests that answer them:

    a server deleted behind the fleet's back while full?   unrequested-delete, its runs lost
    a look that changes nothing?                           no journal line
    does status record anything?                           no: it reports, and writes nothing
    a phase the look cannot read on the label?             unreadable-record, never written over
    a phase-since later than the look's?                   kept: no write moves it back
    a server booting again after active?                   regressed
    neither listed nor witnessed gone, for an hour?        unknown, then stuck, exit 1
    deleting past its provision timeout?                   stuck, exit 1
    booting past its window?                               boot-timeout, once in the journal
    reclaimed, failed, off?                                the gate, at the page's deadlines
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from tests.fleet_world import IDLE, WITNESS, WITNESS_READS, World, busy, code, server, stamp

MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _make(world: World, servers: list[dict], machines: dict, **extra) -> World:
    return world.make(WITNESS + world.pool(runs_per_server=2), {**WITNESS_READS, **machines}, servers, **extra)


def _reconcile(world: World, *flags: str) -> dict:
    return world.json("reconcile", *flags)


def _phase_lines(world):
    """The phase contract; billing uses its own journal entities."""
    return [line for line in world.journal() if line.get("entity") in {"server", "run"}]


def _anomalies(payload: dict) -> dict[str, list[str]]:
    return {a["name"]: [a["anomaly"], a["why"]] for a in payload["anomalies"]}


def test_a_server_deleted_behind_the_fleets_back_while_full_is_unrequested_and_its_runs_are_lost(world):
    """The acceptance: the look that recorded it active saw its two runs
    live; the provider then deletes it (Hetzner removes a server at once).
    The next look reads it by id, Hetzner answers 404, and the step from
    active to gone with no draining intent is the anomaly unrequested-delete,
    with both runs reported lost. No provider call is made for it, and a look
    after that changes nothing."""
    full = {"top_once": busy(2)["top_once"]}
    full["top_once"]["runs"] = [
        {"id": "sa-one", "run_id": "run-1", "kind": "run", "phase": "testing", "age_s": 60},
        {"id": "sa-two", "run_id": "run-2", "kind": "run", "phase": "testing", "age_s": 60},
    ]
    _make(world, [server("101", "burst-1", created=_now() - HOUR)], {"fleet-burst-1": full})

    first = _reconcile(world, "--apply")
    [decision] = [d for d in first["decisions"] if d["name"] == "burst-1"]
    assert (decision["phase"], decision["capacity"], decision["state"]) == ("active", "full", "full")
    assert world.servers()["burst-1"]["labels"]["cassini.phase"] == "active"
    adopted = [(line["event"], line["entity"], line.get("to")) for line in _phase_lines(world)]
    assert adopted == [("adopted", "server", "active"), ("transition", "run", "live"), ("transition", "run", "live")]

    world.update(servers=[])
    before_status = world.journal_file.read_bytes()
    shown = " ".join(world.ok("status").stdout.split())
    assert "burst-1 (server 101) in pool burst: unrequested-delete:" in shown, shown
    assert world.journal_file.read_bytes() == before_status, "fleet status journalled a line"
    payload = _reconcile(world, "--apply")

    anomaly, why = _anomalies(payload)["burst-1"]
    assert anomaly == "unrequested-delete", payload["anomalies"]
    assert "run-1" in why and "run-2" in why, why
    lines = _phase_lines(world)[3:]
    steps = [(line["event"], line["entity"], line.get("from"), line.get("to"), line.get("anomaly")) for line in lines]
    assert steps == [
        ("anomaly", "server", "active", "gone", "unrequested-delete"),
        ("transition", "run", "live", "lost", None),
        ("transition", "run", "live", "lost", None),
    ]
    assert (lines[0]["class"], lines[0]["server_id"], lines[0]["pool"]) == ("anomaly", "101", "burst")
    assert "holds no server 101" in lines[0]["reading"]["witness"], lines[0]["reading"]
    assert {line["op"] for line in lines} == {lines[0]["op"]} and len(lines[0]["op"]) == 12
    assert world.deleted() == []

    before = len(_phase_lines(world))
    world.ok("reconcile", "--apply")
    assert len(_phase_lines(world)) == before, "a look that changes nothing journalled a line"


def test_one_line_per_change_and_none_for_a_look_that_changes_nothing(world):
    _make(world, [server("101", "burst-1", created=_now() - HOUR, busy_at=_now())], {"fleet-burst-1": IDLE})

    world.ok("reconcile", "--apply")
    steps = [(line["event"], line["server"], line["to"]) for line in _phase_lines(world)]
    assert steps == [("adopted", "burst-1", "active")]
    world.ok("reconcile", "--apply")
    world.ok("reconcile", "--apply")
    assert len(_phase_lines(world)) == 1

    world.update(machines={**WITNESS_READS, "fleet-burst-1": {"unreachable": "ssh: connect timed out"}})
    world.ok("reconcile", "--apply")
    assert len(_phase_lines(world)) == 1, "an unread server recorded a phase: unread is never recorded"

    servers = world.read()["servers"]
    servers[0]["status"] = "off"
    world.update(servers=servers)
    world.ok("reconcile", "--apply")
    [line] = _phase_lines(world)[1:]
    assert (line["event"], line["from"], line["to"], line["class"]) == ("transition", "active", "off", "expected")
    assert world.servers()["burst-1"]["labels"]["cassini.phase"] == "off"


def test_status_and_a_dry_run_report_a_step_and_record_nothing(world):
    _make(world, [server("101", "burst-1", created=_now() - HOUR, **{"cassini.phase": "active"})], {})
    world.update(servers=[{**world.read()["servers"][0], "status": "starting"}])

    for command in (("status",), ("reconcile",)):
        payload = world.json(*command)
        assert _anomalies(payload)["burst-1"][0] == "regressed", payload["anomalies"]
    assert world.journal() == []
    assert world.servers()["burst-1"]["labels"]["cassini.phase"] == "active"


def test_an_unreadable_record_is_reported_and_never_written_over(world):
    _make(
        world,
        [server("101", "burst-1", created=_now() - HOUR, **{"cassini.phase": "half-deleted"})],
        {"fleet-burst-1": IDLE},
    )

    payload = _reconcile(world, "--apply")

    assert _anomalies(payload)["burst-1"][0] == "unreadable-record"
    assert world.servers()["burst-1"]["labels"]["cassini.phase"] == "half-deleted"


def test_a_phase_recorded_later_than_the_look_stays(world):
    """Invariant 12: no write moves a clock back. Another controller's look,
    a minute ahead, recorded the server off; this look, which reads it
    active, writes its clocks and leaves that record alone."""
    ahead = stamp(_now() + 5 * MINUTE)
    labels = {"cassini.phase": "off", "cassini.phase-since": ahead}
    _make(world, [server("101", "burst-1", created=_now() - HOUR, **labels)], {"fleet-burst-1": IDLE})

    world.ok("reconcile", "--apply")

    written = world.servers()["burst-1"]["labels"]
    assert (written["cassini.phase"], written["cassini.phase-since"]) == ("off", ahead)
    assert "cassini.seen-at" in written


def test_a_server_neither_listed_nor_witnessed_gone_is_unknown_then_stuck(world):
    """A server the journal names that no listing returns, and that its
    provider will not answer for by id, is unknown: one line when the
    episode starts; past the unreachable timeout (60 minutes in this pool)
    it is stuck, which reconcile reports and exits 1 on, as output only."""
    long_ago = (_now() - 2 * HOUR).isoformat(timespec="seconds")
    ids = {"server_id": "101", "server": "burst-1", "pool": "burst", "provider": "hetzner"}
    world.seed_journal({"at": long_ago, "event": "adopted", "entity": "server", **ids, "to": "active"})
    _make(world, [], {}, read_errors={"101": "HTTP 503 from the API"})

    first = world.cli("reconcile", "--apply", "--json")
    assert first.exit_code == 0, first.output
    [line] = world.journal()[1:]
    assert (line["from"], line["to"]) == ("active", "unknown")

    lines = world.journal()
    lines[1]["at"] = long_ago
    world.journal_file.write_text("".join(json.dumps(line) + "\n" for line in lines))
    stuck = world.cli("reconcile", "--apply", "--json")
    assert stuck.exit_code == 1, stuck.output
    assert _anomalies(json.loads(stuck.stdout))["burst-1"][0] == "stuck"
    assert [line.get("anomaly") for line in world.journal()[2:]] == ["stuck"]
    again = world.cli("reconcile", "--apply", "--json")
    assert again.exit_code == 1 and len(world.journal()) == 3, "a repeated report journalled a line"


def test_deleting_past_its_provision_timeout_is_stuck(world):
    labels = {"cassini.phase": "deleting", "cassini.phase-since": stamp(_now() - HOUR)}
    _make(world, [server("101", "burst-1", status="deleting", created=_now() - 2 * HOUR, **labels)], {})

    result = world.cli("reconcile", "--apply", "--json")

    assert result.exit_code == 1, result.output
    assert _anomalies(json.loads(result.stdout))["burst-1"][0] == "stuck"


def test_booting_past_its_window_is_a_boot_timeout_journalled_once(world):
    """Reported on every look, journalled when it starts. Its exit is the
    gate's: here the probe of it fails in the controller, so no rule deletes
    on that reading (cassini-2i57.9) and the server stays for a second look."""
    unprobed = {"raises": "[Errno 35] Resource temporarily unavailable"}
    _make(world, [server("101", "burst-1", status="initializing", created=_now() - HOUR)], {"fleet-burst-1": unprobed})

    for _ in range(2):
        payload = _reconcile(world, "--apply")
        assert _anomalies(payload)["burst-1"][0] == "boot-timeout", payload["anomalies"]
    assert [line.get("anomaly") for line in world.journal() if line["event"] == "anomaly"] == ["boot-timeout"]


# --- recovery: reclaimed and failed at the next look, off after its timeout ---


@pytest.mark.parametrize("status", ["reclaimed", "failed"])
def test_a_reclaimed_or_failed_server_goes_to_the_gate_at_the_next_look(world, status):
    """Before this bead the policy read no status: a reclaimed or failed
    server that was seen waited out the unreachable timeout (60 minutes
    here). It goes to the gate at the next look now, its copy first, and its
    disk snapshotted when the copy cannot reach it."""
    seen = stamp(_now() - 10 * MINUTE)
    _make(
        world,
        [server("101", "burst-1", status=status, created=_now() - HOUR, seen_at=seen, busy_at=seen)],
        {"fleet-burst-1": {"unreachable": "ssh: connect timed out"}},
        archive={"fail": {"burst-1": "rsync exited 255: ssh: connect timed out"}},
    )

    payload = _reconcile(world, "--apply")

    [decision] = [d for d in payload["decisions"] if d["name"] == "burst-1"]
    assert (decision["verdict"]["action"], decision["verdict"]["rule"]) == (
        "delete",
        {"reclaimed": "reclaim"}.get(status, status),
    ), decision
    assert code(decision) == "done", decision
    assert "snapshot 101" in world.read()["events"], world.read()["events"]


def test_a_failed_create_no_look_ever_read_goes_with_no_copy_only_under_case_2(world):
    """The one no-copy route a provider's failure opens (the page's case 2):
    never read completely, no launch record, the box holding nothing, and
    young. A failed server once seen is copied first."""
    _make(
        world,
        [server("101", "burst-1", status="failed", created=_now() - 5 * MINUTE)],
        {"fleet-burst-1": {"unreachable": "ssh: connect timed out"}},
    )

    payload = _reconcile(world, "--apply")

    [decision] = [d for d in payload["decisions"] if d["name"] == "burst-1"]
    assert (decision["verdict"]["rule"], decision["verdict"]["no_copy_if_empty"], code(decision)) == (
        "failed",
        True,
        "done",
    )
    assert world.read().get("archived") is None


def test_an_off_server_is_deleted_the_unreachable_timeout_after_it_went_off_through_its_snapshot(world):
    """Off since phase-since, past the unreachable timeout (60 minutes): the
    gate, its disk preserved. Inside it, kept with its deadline. Before
    this bead a never-seen off server past its provision window went with no
    copy by the provisioning rule."""
    young_off = {"cassini.phase": "off", "cassini.phase-since": stamp(_now() - 10 * MINUTE)}
    old_off = {"cassini.phase": "off", "cassini.phase-since": stamp(_now() - 2 * HOUR)}
    _make(
        world,
        [
            server("101", "burst-1", status="off", created=_now() - 20 * MINUTE, **young_off),
            server("102", "burst-2", status="off", created=_now() - 3 * HOUR, **old_off),
        ],
        {},
        archive={"fail": {"burst-2": "rsync exited 255: ssh: connect timed out"}},
    )

    payload = _reconcile(world, "--apply")

    verdicts = {
        d["name"]: (d["verdict"]["action"], d["verdict"]["rule"], d["verdict"]["no_copy_if_empty"])
        for d in payload["decisions"]
    }
    assert verdicts["burst-1"] == ("keep", "powered-off", False), verdicts
    assert verdicts["burst-2"] == ("delete", "powered-off", False), verdicts
    assert "snapshot 102" in world.read()["events"]
    assert "delete 101" not in world.read().get("events", [])


# --- the thin review of 3fd712f..837d3b3 ---------------------------------------


SPOT = """
[[pool]]
name = "spot"
provider = "aws"
profile = "cassini-fleet"
region = "eu-central-1"
market = "spot"
max_servers = 2
runs_per_server = 1
server_types = ["m7a.12xlarge"]
locations = ["eu-central-1a"]
image = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
archive_root = "/srv/fleet-archive"
"""


def _steps(world: World, name: str) -> list[tuple]:
    """The steps the looks journalled for `name`: not an anomaly's episode,
    nor an operation's own intent and result lines (cassini-2i57.23)."""
    return [
        (line["event"], line.get("from"), line.get("to"))
        for line in world.journal()
        if line.get("entity") == "server" and line.get("server") == name and line["event"] in ("adopted", "transition")
    ]


def test_a_phase_whose_deletion_waits_for_its_snapshot_is_recorded_once(world):
    """A reclaimed server whose copy cannot reach it waits for its disk
    snapshot: the look records reclaimed anyway, so the next look sees no
    step and journals nothing for it, and phase-since anchors."""
    seen = stamp(_now() - 10 * MINUTE)
    _make(
        world,
        [server("101", "burst-1", status="reclaimed", created=_now() - HOUR, seen_at=seen, busy_at=seen)],
        {"fleet-burst-1": {"unreachable": "ssh: connect timed out"}},
        archive={"fail": {"burst-1": "rsync exited 255: ssh: connect timed out"}},
        snapshot_ready=False,
    )

    world.ok("reconcile", "--apply")
    labels = world.servers()["burst-1"]["labels"]
    assert labels.get("cassini.phase") == "reclaimed", labels
    since = labels["cassini.phase-since"]
    world.ok("reconcile", "--apply")

    assert _steps(world, "burst-1") == [("adopted", None, "reclaimed")], world.journal()
    assert world.servers()["burst-1"]["labels"]["cassini.phase-since"] == since


def test_the_runs_of_a_spot_instance_terminated_by_a_reclaim_end_reclaimed(world):
    """EC2 terminated the instance for a spot interruption: the path from
    active to gone passes through reclaimed, so its run ends reclaimed, as
    the page's run link says, not lost."""
    run = {"id": "sa-one", "run_id": "run-1", "kind": "run", "phase": "testing", "age_s": 60}
    reading = {"top_once": {**IDLE["top_once"], "runs": [run]}}
    spot = server("101", "spot-1", pool="spot", provider="aws", created=_now() - HOUR)
    world.make(WITNESS + SPOT, {**WITNESS_READS, "fleet-spot-1": reading}, [spot])
    world.ok("reconcile", "--apply")

    world.update(servers=[{**spot, "status": "terminated", "reason": "Server.SpotInstanceTermination"}])
    world.ok("reconcile", "--apply")

    ends = [line["to"] for line in world.journal() if line.get("entity") == "run" and line.get("from") == "live"]
    assert ends == ["reclaimed"], world.journal()


def test_an_aws_server_the_journal_names_is_witnessed_gone_by_its_creation_whatever_its_last_line(world):
    """EC2's NotFound by id is a witness only for an instance over an hour
    old, so the read needs the creation the journal recorded: a later line
    that carries none, an episode's, must not hide it."""
    long_ago = (_now() - 3 * HOUR).isoformat(timespec="seconds")
    ids = {"server_id": "i-0abc0001", "server": "spot-1", "pool": "spot", "provider": "aws", "entity": "server"}
    world.seed_journal(
        {"at": long_ago, "event": "adopted", **ids, "to": "active", "reading": {"created_at": long_ago}},
        {"at": long_ago, "event": "anomaly", **ids, "class": "anomaly", "anomaly": "stuck", "outcome": "started"},
    )
    world.make(WITNESS + SPOT, WITNESS_READS, [])

    payload = world.json("reconcile", "--apply")

    assert [(a["name"], a["anomaly"]) for a in payload["anomalies"]] == [("spot-1", "unrequested-delete")]
    assert payload["journal_errors"] == []


def test_an_append_after_a_line_cut_short_starts_on_a_line_of_its_own(world):
    """A crash partway through a write leaves a line with no newline: the
    next append must not be glued onto it and lost with it."""
    _make(world, [server("101", "burst-1", created=_now() - HOUR, busy_at=_now())], {"fleet-burst-1": IDLE})
    world.journal_file.write_text('{"at": "2026-11-24T00:00:00+00:00", "event": "adop')

    world.ok("reconcile", "--apply")

    appended = [json.loads(raw) for raw in world.journal_file.read_text().splitlines()[1:]]
    assert [row["event"] for row in appended if row["entity"] == "server"] == ["adopted"]
    assert appended, "no whole line followed the torn tail"
