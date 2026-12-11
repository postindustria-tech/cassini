"""The fleet journal's rotation, and the carried lines that start its next file (cassini-2i57.36).

docs/architecture/fleet-state.md, "Tracing": "A rotation starts the next
file with one `carried` line per resource whose last phase is not terminal,
so a reader needs one file. An `orphaned` server is carried until an
operator closes it." `cassini fleet reconcile --apply` rotates the journal
past its size bound (4 MiB) or its age bound (30 days after its first line):
the old file is kept beside the new one, and the new one starts with a
`carried` line per open server, its live runs, its open episodes and the
open intents on it, and one per create still waiting to be listed.

A rotation is invisible to every look: the look after it compares,
reports, decides and journals exactly what it would have from the whole old
file. The proof is a control. The same world and journal go through the same
two looks twice, once with the journal past its age bound and once not, and
the second look's journal lines and report must match field by field.

Every test but the last drives the real CLI against the shared fake world
(tests/fleet_world.py). The last pins the lock protocol that keeps an
append which waits on the old file's lock (a kill, while reconcile rotates)
out of the replaced file: a race the CLI cannot sequence, so it drives the
journal port the way every command does.

The questions, and the tests that answer them:

    past the age bound?                         a new file of carried lines; the old one kept beside it
    the look after a rotation?                  the lines and report the look without one makes
    a gone server, or an unrecorded one         not carried
      its look did not list?
    a gone server EC2 still lists?              carried as gone: its step is not journalled twice
    an unrecorded server its look listed?       carried: its open episode is not journalled twice
    past the size bound?                        rotated, unless the carried lines would not halve it
    a journal inside both bounds?               left as it is
    an append that waits while it rotates?      lands after the carried lines, never in the old file
"""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from cassini.fleet import inventory
from cassini.fleet import journal as journal_mod
from cassini.fleet.journal import JsonlJournal
from tests.fleet_world import WITNESS, WITNESS_READS, World, busy, server, stamp, top_once

MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
# The journal's writers on the controller (fleet/journal.py prefixes the host).
CONTROLLER = "example cassini fleet reconcile"
UP = "example cassini fleet up"
# Two pools: Hetzner's burst, which removes a deleted server at once, and an
# AWS spot pool, whose NotFound by id witnesses gone only for an instance
# the journal knows is over an hour old.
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
UNLISTED = {"burst": "HTTP 503 from the API", "spot": "RequestExpired"}
# What the step lines, the episodes and the operations' lines say, without
# the look's own id and clock.
_FIELDS = (
    "event",
    "entity",
    "server",
    "server_id",
    "pool",
    "from",
    "to",
    "intent",
    "class",
    "anomaly",
    "verb",
    "outcome",
    "rule",
    "run_id",
    "wid",
    "reading",
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _at(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


def _ids(sid: str, name: str, pool: str = "burst", provider: str = "hetzner") -> dict:
    return {"entity": "server", "server_id": sid, "server": name, "pool": pool, "provider": provider}


def _archives(world: World) -> list[Path]:
    """The old files a rotation kept beside the journal."""
    return sorted(p for p in world.journal_file.parent.glob("fleet-journal.*.jsonl") if p != world.journal_file)


def _said(lines: list[dict]) -> list[tuple]:
    """What each line says, in order: every field but the look's op and clock."""
    return [tuple(json.dumps(line.get(key), sort_keys=True) for key in _FIELDS) for line in lines]


def _reported(payload: dict) -> dict:
    """What a reconcile reports of its look: every anomaly with why and the
    runs it lost, every step, each machine's last transition, and the
    journal errors."""
    return {
        "anomalies": sorted(
            (a["name"], a["anomaly"], a["why"], tuple(a["lost_runs"]), a["listed"]) for a in payload["anomalies"]
        ),
        "transitions": sorted(json.dumps(t, sort_keys=True) for t in payload["transitions"]),
        "last": sorted(json.dumps([d["name"], d.get("last_transition")]) for d in payload["decisions"]),
        "journal_errors": payload["journal_errors"],
    }


# --- the world of the control test --------------------------------------------


def _history(now: datetime) -> list[dict]:
    """A controller's journal of seven open resources and two closed ones,
    every time fixed once so both branches of the control read the same."""
    burst_1, burst_2, burst_3 = _ids("101", "burst-1"), _ids("102", "burst-2"), _ids("103", "burst-3")
    burst_5, burst_6 = _ids("105", "burst-5"), _ids("106", "burst-6")
    spot_1 = _ids("i-0abc0001", "spot-1", "spot", "aws")
    asked = {"entity": "server", "verb": "create", "intent": "requested", "pool": "burst", "provider": "hetzner"}
    asked |= {"server_id": None, "writer": UP}
    two_h, three_h = _at(now - 2 * HOUR), _at(now - 3 * HOUR)
    look = {"writer": CONTROLLER, "op": "1a2b3c4d5e6f"}
    return [
        # burst-1: active and full, two live runs; a deletion of it once kept,
        # its intent withdrawn.
        {**look, "at": two_h, "event": "adopted", **burst_1, "to": "active", "reading": {"created_at": three_h}},
        {**look, "at": two_h, "event": "transition", **burst_1, "entity": "run", "run_id": "run-1", "to": "live"},
        {**look, "at": two_h, "event": "transition", **burst_1, "entity": "run", "run_id": "run-2", "to": "live"},
        {
            "at": _at(now - 90 * MINUTE),
            "writer": CONTROLLER,
            "op": "a1a1a1a1a1a1",
            "event": "intent",
            **burst_1,
            "verb": "delete",
            "intent": "draining",
            "from": "active",
            "rule": "idle",
            "reading": {"fenced": True, "over": None},
        },
        {
            "at": _at(now - 90 * MINUTE),
            "writer": CONTROLLER,
            "op": "a1a1a1a1a1a1",
            "event": "result",
            **burst_1,
            "verb": "delete",
            "intent": None,
            "outcome": "kept",
            "rule": "idle",
            "reading": {"why": "a run went live"},
        },
        # burst-2: booting past its window, its boot-timeout started.
        {**look, "at": _at(now - HOUR), "event": "adopted", **burst_2, "to": "booting"},
        {
            **look,
            "at": _at(now - 40 * MINUTE),
            "event": "anomaly",
            **burst_2,
            "class": "anomaly",
            "anomaly": "boot-timeout",
            "outcome": "started",
        },
        # burst-3: neither listed nor witnessed gone for two hours.
        {**look, "at": three_h, "event": "adopted", **burst_3, "to": "active"},
        {**look, "at": two_h, "event": "transition", **burst_3, "from": "active", "to": "unknown"},
        # spot-1: created three hours ago, a later episode line carrying no
        # reading of its creation.
        {**look, "at": three_h, "event": "adopted", **spot_1, "to": "active", "reading": {"created_at": three_h}},
        {**look, "at": two_h, "event": "anomaly", **spot_1, "class": "anomaly", "anomaly": "stuck"}
        | {"outcome": "started"},
        # burst-5: another writer's draining intent, first seen two hours ago.
        {**look, "at": two_h, "event": "adopted", **burst_5, "to": "active"},
        {**look, "at": two_h, "op": "0a1b2c3d4e5f", "event": "seen", **burst_5, "intent": "draining"},
        # burst-6: this controller's own draining intent, with no result: it
        # stopped between the intent and the call.
        {**look, "at": two_h, "event": "adopted", **burst_6, "to": "active"},
        {
            "at": _at(now - 10 * MINUTE),
            "writer": CONTROLLER,
            "op": "fedcba987654",
            "event": "intent",
            **burst_6,
            "verb": "delete",
            "intent": "draining",
            "from": "active",
            "rule": "idle",
            "reading": {"fenced": True, "over": None},
        },
        # burst-7: a create asked an hour ago, never answered, never listed.
        {**asked, "at": _at(now - HOUR), "op": "0123456789ab", "event": "intent", "server": "burst-7"},
        # burst-8: a create the provider refused: closed.
        {**asked, "at": _at(now - HOUR), "op": "ba9876543210", "event": "intent", "server": "burst-8"},
        {
            **asked,
            "at": _at(now - HOUR),
            "op": "ba9876543210",
            "event": "result",
            "server": "burst-8",
            "outcome": "failed",
            "reading": {"error": "out of capacity"},
        },
    ]


def _ancient(now: datetime) -> list[dict]:
    """A server deleted 31 days ago, as the asked delete it was: gone, so
    closed. Placed first, its lines put the journal past its age bound, and
    change nothing any look reads."""
    gone = _ids("900", "burst-900")
    look = {"writer": CONTROLLER, "op": "900900900900", "at": _at(now - 31 * DAY)}
    return [
        {**look, "event": "adopted", **gone, "to": "active"},
        {**look, "event": "transition", **gone, "from": "active", "to": "gone", "intent": "draining"},
    ]


def _draining(op: str) -> dict[str, str]:
    return {"cassini.intent": f"draining.{op}"}


def _fleet(world: World, now: datetime, **extra) -> None:
    """The listings and readings behind _history(): burst-1 full with its two
    runs, burst-2 booting and unprobed, burst-5 and burst-6 busy with the
    draining intents their lines name; burst-3 and spot-1 unlisted, burst-3's
    read by id failing."""
    full = {"top_once": top_once(("run", "testing", "sa-one"), ("run", "testing", "sa-two"))}
    for run, rid in zip(full["top_once"]["runs"], ("run-1", "run-2"), strict=True):
        run["run_id"] = rid
    active = {"cassini.phase": "active", "cassini.phase-since": stamp(now - 2 * HOUR)}
    servers = [
        server("101", "burst-1", created=now - 3 * HOUR, busy_at=now, **active),
        server(
            "102",
            "burst-2",
            status="initializing",
            created=now - HOUR,
            **{"cassini.phase": "booting", "cassini.phase-since": stamp(now - HOUR)},
        ),
        server("105", "burst-5", created=now - 3 * HOUR, busy_at=now, **active, **_draining("0a1b2c3d4e5f")),
        server("106", "burst-6", created=now - 3 * HOUR, busy_at=now, **active, **_draining("fedcba987654")),
    ]
    machines = {
        **WITNESS_READS,
        "fleet-burst-1": full,
        "fleet-burst-2": {"raises": "[Errno 35] Resource temporarily unavailable"},
        "fleet-burst-5": busy(1),
        "fleet-burst-6": busy(1),
    }
    config = WITNESS + world.pool(runs_per_server=2, max_servers=6, table="[[pool]]") + SPOT
    world.make(config, machines, servers, read_errors={"103": "HTTP 503 from the API"}, **extra)


def _two_looks(world: World, now: datetime, journal: list[dict]) -> tuple[dict, list[dict], list[dict]]:
    """A look while neither pool can be listed, which observes nothing and so
    changes nothing, then, with both listed and burst-1 deleted behind the
    fleet's back, the look under test. Its report, the lines it journalled,
    and the journal file before it."""
    _fleet(world, now, list_errors=UNLISTED)
    world.seed_journal(*journal)
    world.cli("reconcile", "--apply")
    before = world.journal()
    _fleet(world, now)
    world.update(servers=[s for s in world.read()["servers"] if s["name"] != "burst-1"])
    payload = world.json("reconcile", "--apply")
    return payload, world.journal()[len(before) :], before


def test_a_rotation_is_invisible_to_the_look_after_it(world, monkeypatch):
    """The acceptance: past its age bound the journal starts a new file whose
    first lines carry every open server with its phase, its live runs, its
    open episodes and the intents on it, and every create still waiting; the
    old file is kept beside it. The look after it journals and reports what
    the look after no rotation does: burst-1's two runs lost, burst-2's
    boot-timeout reported and not journalled again, burst-3 stuck from its
    unknown line's time, spot-1 witnessed gone by the creation its journal
    recorded, the intents on burst-5 and burst-6 open from their own lines'
    times and kinds, and burst-7 never arrived."""
    now = _now().replace(microsecond=0)

    class ObservationClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    # Both real CLI branches observe the same instant, including the
    # journal's terminal billing witness. Compare every nested reading;
    # crossing a wall-clock second is not a rotation difference.
    monkeypatch.setattr(inventory, "datetime", ObservationClock)
    monkeypatch.setattr(journal_mod, "datetime", ObservationClock)
    history = _history(now)

    control, control_lines, _ = _two_looks(world, now, history)
    assert _archives(world) == [], "a journal inside both bounds was rotated"
    world.journal_file.unlink()

    payload, lines, before = _two_looks(world, now, _ancient(now) + history)

    [kept] = _archives(world)
    assert [json.loads(raw) for raw in kept.read_text().splitlines()] == _ancient(now) + history
    assert {line["event"] for line in before} == {"carried"}, before
    servers = {line["server"]: line.get("to") for line in before if line["entity"] == "server"}
    assert servers == {
        # Gone, and carried as gone: the look listed neither pool, so it
        # cannot tell that no listing returns it any longer.
        "burst-900": "gone",
        "burst-1": "active",
        "burst-2": "booting",
        "burst-3": "active",
        "spot-1": "active",
        "burst-5": "active",
        "burst-6": "active",
        "burst-7": None,
    }, servers
    runs = sorted((line["server"], line["run_id"], line["to"]) for line in before if line["entity"] == "run")
    assert runs == [("burst-1", "run-1", "live"), ("burst-1", "run-2", "live")], runs
    # Each phase with the time the journal recorded it: burst-3's unknown
    # line two hours ago left its phase, recorded three hours ago, as it was.
    since = {line["server"]: (line["reading"] or {}).get("since") for line in before if line["entity"] == "server"}
    assert (since["burst-1"], since["burst-3"]) == (_at(now - 2 * HOUR), _at(now - 3 * HOUR)), since

    assert {a[0]: a[1] for a in _reported(payload)["anomalies"]} == {
        "burst-1": "unrequested-delete",
        "burst-2": "boot-timeout",
        "burst-3": "stuck",
        "spot-1": "unrequested-delete",
        "burst-5": "open-intent",
        "burst-6": "open-intent",
        "burst-7": "never-arrived",
    }, payload["anomalies"]
    assert _reported(payload) == _reported(control)
    assert _said(lines) == _said(control_lines)


def test_a_rotation_carries_no_gone_server_and_no_unrecorded_one_its_look_did_not_list(world):
    """A server whose last phase is gone is closed. One whose phase no look
    ever recorded is never read by id, so once its pool's listing does not
    return it nothing would ever close it: it is not carried. One the look
    listed is, so the episode it is in is not journalled a second time."""
    now = _now()
    look = {"writer": CONTROLLER, "op": "1a2b3c4d5e6f", "at": _at(now - HOUR)}
    episode = {"class": "anomaly", "anomaly": "boot-timeout", "outcome": "started"}
    world.seed_journal(
        *_ancient(now),
        {**look, "event": "anomaly", **_ids("109", "burst-9"), **episode},
    )
    world.make(
        WITNESS + world.pool(runs_per_server=2),
        {**WITNESS_READS, "fleet-burst-1": busy(1), "fleet-burst-4": {"raises": "[Errno 35] unavailable"}},
        [
            server("101", "burst-1", created=now - 3 * HOUR, busy_at=now),
            server("104", "burst-4", created=now - HOUR),
        ],
    )

    world.cli("reconcile", "--apply")

    assert len(_archives(world)) == 1
    carried = {line["server"]: line.get("to") for line in world.journal() if line["entity"] == "server"}
    assert carried == {"burst-1": "active", "burst-4": None}, world.journal()
    payload = world.json("reconcile", "--apply")
    assert {a["name"]: a["anomaly"] for a in payload["anomalies"]} == {"burst-4": "boot-timeout"}, payload["anomalies"]
    started = [line for line in world.journal() if line.get("outcome") == "started"]
    assert started == [], "a boot-timeout the old file holds was journalled again after the rotation"


def _aged(world: World, now: datetime) -> None:
    """Put the journal past its age bound without changing what any look
    reads of it: a closed server's lines of 31 days ago, placed first."""
    lines = world.journal()
    world.journal_file.write_text("".join(json.dumps(line) + "\n" for line in [*_ancient(now), *lines]))


def test_a_gone_server_ec2_still_lists_is_carried_as_gone_until_the_listing_drops_it(world):
    """EC2 lists a terminated instance, its tags with it, for up to an hour.
    The look that sees spot-1 terminated journals its step to gone, and only
    that line keeps a later look from reading the step again off its labels,
    which still say active. A rotation right after it therefore carries the
    server as gone while the listing still returns it, and the look after
    the rotation journals and reports nothing for it. Once the listing
    drops it, the next rotation drops it too."""
    now = _now()
    run = {"id": "sa-one", "run_id": "run-1", "kind": "run", "phase": "testing", "age_s": 60}
    spot = server("i-0abc0001", "spot-1", pool="spot", provider="aws", created=now - 3 * HOUR)
    world.make(WITNESS + SPOT, {**WITNESS_READS, "fleet-spot-1": {"top_once": {**top_once(), "runs": [run]}}}, [spot])
    world.ok("reconcile", "--apply")
    assert world.servers()["spot-1"]["labels"]["cassini.phase"] == "active"
    _aged(world, now)

    world.update(servers=[{**world.servers()["spot-1"], "status": "terminated"}])
    gone = world.json("reconcile", "--apply")

    assert [(a["name"], a["anomaly"], a["lost_runs"]) for a in gone["anomalies"]] == [
        ("spot-1", "unrequested-delete", ["run-1"])
    ]
    assert len(_archives(world)) == 1

    after = world.json("reconcile", "--apply")

    assert after["anomalies"] == [] and after["transitions"] == [], after["anomalies"]
    again = [line for line in world.journal() if line.get("entity") in {"server", "run"} and line["event"] != "carried"]
    assert again == [], f"the look after the rotation journalled spot-1's step again: {again}"
    carried = [
        (line["entity"], line["server"], line.get("to"))
        for line in world.journal()
        if line.get("entity") in {"server", "run"}
    ]
    assert carried == [("server", "spot-1", "gone")], world.journal()

    world.update(servers=[])
    _aged(world, now)
    world.ok("reconcile", "--apply")

    assert len(_archives(world)) == 2
    assert not [line for line in world.journal() if line.get("entity") in {"server", "run"}], (
        "a gone server the listing no longer returns was carried"
    )


def test_a_journal_past_its_size_bound_is_rotated_unless_the_carried_lines_would_not_halve_it(world):
    """4 MiB of a closed server's history rotates the journal, whatever its
    age. A journal that big with open state over half of it is left as it is:
    a rotation would not shrink it, and would start again at every look."""
    now = _now()
    look = {"writer": CONTROLLER, "op": "1a2b3c4d5e6f", "at": _at(now - HOUR)}
    padding = {"witness": "x" * (4 * 1024 * 1024)}
    gone = _ids("900", "burst-900")
    world.seed_journal(
        {**look, "event": "adopted", **gone, "to": "active", "reading": padding},
        {**look, "event": "transition", **gone, "from": "active", "to": "gone", "intent": "draining"},
        {**look, "event": "adopted", **_ids("101", "burst-1"), "to": "active"},
    )
    world.make(
        WITNESS + world.pool(runs_per_server=2),
        {**WITNESS_READS, "fleet-burst-1": busy(1)},
        [server("101", "burst-1", created=now - 3 * HOUR, busy_at=now, **{"cassini.phase": "active"})],
    )

    world.cli("reconcile", "--apply")

    assert len(_archives(world)) == 1
    assert world.journal_file.stat().st_size < 64 * 1024, "the new file holds more than the carried lines"
    assert [(line["event"], line["server"]) for line in world.journal()][:1] == [("carried", "burst-1")]

    world.journal_file.unlink()
    for kept in _archives(world):
        kept.unlink()
    asked = {"entity": "server", "verb": "create", "intent": "requested", "pool": "burst", "provider": "hetzner"}
    world.seed_journal(
        {**asked, "writer": UP, "op": "0123456789ab", "at": _at(now - MINUTE), "event": "intent"}
        | {"server": "burst-7", "server_id": None, "reading": padding},
    )
    size = world.journal_file.stat().st_size

    world.cli("reconcile", "--apply")

    assert _archives(world) == [] and world.journal_file.stat().st_size >= size


def test_an_append_that_waits_on_the_lock_while_the_journal_rotates_lands_in_the_next_file(tmp_path):
    """A kill journals its intent while reconcile rotates: the kill opened
    the old file and waits on its lock. The rotation replaces that file under
    the lock, and the append, once it holds it, must write to the file now at
    the path, after the carried lines, never into the replaced one."""
    path = tmp_path / "fleet-journal.jsonl"
    journal = JsonlJournal(path)
    old = (datetime.now(timezone.utc) - 31 * DAY).isoformat(timespec="seconds")
    path.write_text(json.dumps({"at": old, "event": "adopted", **_ids("900", "burst-900"), "to": "gone"}) + "\n")
    kill = {"writer": "cassini fleet kill", "op": "abcdefabcdef", "event": "intent", **_ids("101", "burst-1")}
    appending = threading.Thread(target=journal.append, args=([kill],))

    def carry(lines):
        # Under the rotation's lock: the kill opens the file and waits.
        appending.start()
        time.sleep(0.3)
        assert appending.is_alive(), "the append did not wait for the rotation's lock"
        return [{"writer": "cassini fleet reconcile", "event": "carried", **_ids("101", "burst-1"), "to": "active"}]

    assert journal.rotate(carry) is None
    appending.join(timeout=5)

    events = [(line["event"], line["writer"].split(" ", 1)[1]) for line in journal.lines()]
    assert events == [("carried", "cassini fleet reconcile"), ("intent", "cassini fleet kill")], events
