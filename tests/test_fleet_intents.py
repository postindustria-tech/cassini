"""The intent recorded before every mutating call, and the look that confirms it (cassini-2i57.23).

docs/architecture/fleet-state.md, "The fields of a server", "Server" (the
intents and open-intent), "Delete gate" steps 1 and 2, and invariants 6 and
12: a recorded intent precedes every mutating call, and a later look
confirms the call, never its return value.

- A create writes `requested.<op>` in its request's labels and journals an
  intent line before the call and a result line after it. The first look
  that lists the server clears it, and its step names the op. A create no
  look ever listed, whose call never answered, is never-arrived past the
  provision timeout, journalled once; a refused one never is.
- The delete gate writes `draining.<op>` after its fence and before any
  copy, and journals it. A delete journals its result, and the next look
  reads the server's going as asked for, not as one made outside the fleet.
  Every keep withdraws its own intent; a deletion waiting for a disk
  snapshot keeps it, and is not open-intent while it waits.
- A draining intent no operation of this command runs is open-intent past
  its deadline (the lead's decisions of 2026-11-24): the controller's own
  at its next look, another writer's the unreachable timeout after its
  journal line, or after the `seen` line the first look journals when this
  journal holds none. The gate then decides again: it finishes the delete,
  or the keep reverts the intent. Before that deadline the gate writes over
  another operation's intent only once it has taken the fence itself, and
  keeps a server it cannot fence.

Every test drives the real CLI against the shared fake world
(tests/fleet_world.py); the journal is the file `CASSINI_FLEET_JOURNAL`
names, in the test's own directory.

The questions, and the tests that answer them:

    what does a create record first?                 requested in its labels, intent and result lines
    the first look that lists it?                    the step names its op, and requested is cleared
    a create no look ever listed?                    never-arrived, once; a refused create never
    what does a delete record first?                 draining, then its result; the next look: expected
    a kill?                                          the same intent: its server's going is expected
    a keep?                                          its own intent withdrawn
    a deletion that waits for a snapshot?            its intent stays, and is not open-intent
    a controller stopped between intent and call?    open-intent; the next look finishes or reverts
    another writer's intent this journal never saw?  seen, then open-intent past the unreachable timeout
    another writer's live intent, no fence?          the server kept, and why
    the idle guard's deletion a look saw coming?     expected: the seen line records its intent
    the guard's intent cleared, then written again?  the seen line ends; the new one's deadline is its own
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from tests.fleet_world import IDLE, WITNESS, WITNESS_READS, World, busy, code, paid_hour_ending, pool, server, stamp

MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
FULL_EXAMPLE = {"worker-a-vm": busy(3)}
UNREACHABLE = {"unreachable": "ssh: connect to host fleet-burst-1 port 22: timed out"}
COPY_FAILED = "rsync exited 255: ssh: connect to host fleet-burst-1 port 22: timed out"
# The journal's writer of a line the controller's reconcile wrote on this
# machine, and of a kill run on it (fleet/journal.py prefixes the host).
CONTROLLER = "example cassini fleet reconcile"
KILL = "example cassini fleet kill"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _at(when: datetime) -> str:
    return when.isoformat(timespec="seconds")


def _make(world: World, servers: list[dict], machines: dict, **extra) -> World:
    return world.make(WITNESS + world.pool(runs_per_server=2), {**WITNESS_READS, **machines}, servers, **extra)


def _anomalies(payload: dict) -> dict[str, str]:
    return {a["name"]: a["anomaly"] for a in payload["anomalies"]}


def _decision(payload: dict, name: str = "burst-1") -> dict:
    return {d["name"]: d for d in payload["decisions"]}[name]


def _op_lines(world: World, verb: str) -> list[tuple[str, str | None, str | None]]:
    """(event, intent, outcome) of each line an operation of `verb` journalled."""
    return [
        (line["event"], line.get("intent"), line.get("outcome")) for line in world.journal() if line.get("verb") == verb
    ]


def _unreachable(world: World, labels: dict | None = None, **extra) -> World:
    """burst-1, last read completely 61 minutes ago, past the pool's
    60-minute unreachable timeout; its copy fails, so the gate snapshots its
    disk, as tests/test_fleet_snapshot.py's world does."""
    now = _now()
    return world.make(
        WITNESS + pool(),
        {**WITNESS_READS, "fleet-burst-1": UNREACHABLE},
        [
            server(
                "101",
                "burst-1",
                created=now - 5 * HOUR,
                busy_at=now - 2 * HOUR,
                seen_at=now - 61 * MINUTE,
                **{"cassini.phase": "active", "cassini.phase-since": stamp(now - 3 * HOUR), **(labels or {})},
            )
        ],
        archive={"fail": {"burst-1": COPY_FAILED}},
        **extra,
    )


# --- requested -----------------------------------------------------------------


def test_a_create_records_requested_and_the_first_look_that_lists_it_confirms_and_clears_it(world):
    _make(world, [], FULL_EXAMPLE)

    world.ok("up", "--apply", "--count", "1")

    [created] = world.created()
    intent = created["labels"]["cassini.intent"]
    word, _, op = intent.partition(".")
    assert word == "requested" and len(op) == 12, intent
    asked, answered = [line for line in world.journal() if line.get("entity") == "server"]
    assert (asked["event"], asked["verb"], asked["intent"], asked["op"], asked["server"], asked["server_id"]) == (
        "intent",
        "create",
        "requested",
        op,
        created["name"],
        None,
    )
    assert (answered["event"], answered["op"], answered["outcome"], answered["server_id"]) == (
        "result",
        op,
        "done",
        created["id"],
    )

    world.update(machines={**FULL_EXAMPLE, **WITNESS_READS, f"fleet-{created['name']}": IDLE})
    world.ok("reconcile", "--apply")

    step = [line for line in world.journal() if line.get("entity") == "server"][2]
    assert (step["event"], step["from"], step["to"], step["class"]) == ("transition", None, "active", "skipped")
    assert step["intent"] == "requested" and step["reading"]["intent_op"] == op, step
    labels = world.servers()[created["name"]]["labels"]
    assert "cassini.intent" not in labels and labels["cassini.phase"] == "active", labels


def test_a_create_no_look_ever_listed_is_never_arrived_once_and_a_refused_one_never(world):
    long_ago = _at(_now() - HOUR)
    asked = {
        "at": long_ago,
        "event": "intent",
        "entity": "server",
        "verb": "create",
        "intent": "requested",
        "pool": "burst",
        "provider": "hetzner",
        "server_id": None,
        "writer": "laptop cassini run",
    }
    world.seed_journal(
        {**asked, "op": "0123456789ab", "server": "burst-7"},
        {**asked, "op": "ba9876543210", "server": "burst-8"},
        {
            **asked,
            "op": "ba9876543210",
            "server": "burst-8",
            "event": "result",
            "outcome": "failed",
            "reading": {"error": "out of capacity: no stock"},
        },
    )
    _make(world, [], {})

    payload = world.json("reconcile", "--apply")
    assert _anomalies(payload) == {"burst-7": "never-arrived"}, payload["anomalies"]
    shown = " ".join(world.ok("status").stdout.split())
    assert "burst-7 in pool burst: never-arrived:" not in shown, "a look after the one that journalled it reported it"

    again = world.json("reconcile", "--apply")
    assert again["anomalies"] == [], again["anomalies"]
    lines = world.journal()[3:]
    assert [(line["anomaly"], line["op"], line["server"]) for line in lines] == [
        ("never-arrived", "0123456789ab", "burst-7")
    ]
    assert world.deleted() == [] and world.created() == []


# --- draining ------------------------------------------------------------------


def test_a_delete_records_draining_first_and_the_next_look_reads_it_as_asked(world):
    """Hetzner removes a deleted server at once: the next look reads it by
    id and Hetzner answers 404. With the draining intent journalled, the
    step from active to gone is expected, where before it read as deleted
    behind the fleet's back."""
    idle_since = paid_hour_ending(_now(), hours=3)
    _make(world, [server("101", "burst-1", created=idle_since, busy_at=idle_since)], {"fleet-burst-1": IDLE})

    world.ok("reconcile", "--apply")

    assert world.deleted() == ["101"]
    assert world.read()["events"] == ["archive 101", "delete 101"]
    assert _op_lines(world, "delete") == [("intent", "draining", None), ("result", "draining", "done")]
    intent = next(line for line in world.journal() if line["event"] == "intent")
    assert (intent["server_id"], intent["rule"], intent["reading"]) == ("101", "idle", {"fenced": True, "over": None})

    payload = world.json("reconcile", "--apply")

    assert payload["anomalies"] == [], payload["anomalies"]
    gone = [line for line in world.journal() if line.get("entity") == "server"][-1]
    assert (gone["from"], gone["to"], gone["class"], gone["intent"]) == ("active", "gone", "expected", "draining")
    assert intent["op"] != gone["op"]


def test_a_kill_records_its_intent_and_the_next_look_reads_its_server_going_as_asked(world):
    _make(
        world, [server("101", "burst-1", created=_now() - HOUR, busy_at=_now() - 30 * MINUTE)], {"fleet-burst-1": IDLE}
    )
    world.ok("reconcile", "--apply")
    assert world.deleted() == []

    world.ok("kill", "burst-1")

    assert world.deleted() == ["101"]
    kill = [line for line in world.journal() if line.get("verb") == "delete"]
    assert [(line["event"], line["writer"].split(" ", 1)[1], line["rule"]) for line in kill] == [
        ("intent", "cassini fleet kill", "kill"),
        ("result", "cassini fleet kill", "kill"),
    ]
    payload = world.json("reconcile", "--apply")
    assert payload["anomalies"] == [], payload["anomalies"]
    assert (
        [line for line in world.journal() if line.get("entity") == "server"][-1]["to"],
        [line for line in world.journal() if line.get("entity") == "server"][-1]["class"],
    ) == ("gone", "expected")


def test_archive_failure_withdraws_its_own_draining_intent(world):
    idle_since = paid_hour_ending(_now(), hours=3)
    _make(
        world,
        [server("101", "burst-1", created=idle_since, busy_at=idle_since)],
        {"fleet-burst-1": IDLE},
        archive={"fail": {"burst-1": "rsync exited 23: some files vanished"}},
    )

    world.cli("reconcile", "--apply")

    assert world.deleted() == []
    assert "cassini.intent" not in world.servers()["burst-1"]["labels"]
    assert _op_lines(world, "delete") == [("intent", "draining", None), ("result", None, "failed")]
    payload = world.json("reconcile")
    assert payload["anomalies"] == [], payload["anomalies"]


def test_an_intent_label_this_version_cannot_read_is_never_written_over_and_the_deletion_rules_still_apply(world):
    """The page's unreadable-record: write nothing over it, and the
    deletion rules, which never read it, still apply. The gate's intent is
    then on record in its journal line alone."""
    idle_since = paid_hour_ending(_now(), hours=3)
    odd = {"cassini.intent": "drained-by-a-later-version"}
    for copy_fails in (True, False):
        extra = {"archive": {"fail": {"burst-1": "rsync exited 23: some files vanished"}}} if copy_fails else {}
        _make(
            world,
            [server("101", "burst-1", created=idle_since, busy_at=idle_since, **odd)],
            {"fleet-burst-1": IDLE},
            **extra,
        )

        payload = world.json("reconcile", "--apply")

        assert _anomalies(payload) == {"burst-1": "unreadable-record"}, payload["anomalies"]
        [intent] = [line for line in world.journal() if line["event"] == "intent"]
        assert "not written over 'drained-by-a-later-version'" in intent["reading"]["label"], intent["reading"]
        if copy_fails:
            assert world.deleted() == []
            assert world.servers()["burst-1"]["labels"]["cassini.intent"] == odd["cassini.intent"]
        else:
            assert world.deleted() == ["101"]
        world.journal_file.unlink()


def test_a_deletion_that_waits_for_its_snapshot_keeps_its_intent_and_is_not_open(world):
    _unreachable(world, snapshot_ready=False)

    first = world.json("reconcile", "--apply")

    assert code(_decision(first)) == "snapshotting", _decision(first)
    [intent] = [line for line in world.journal() if line["event"] == "intent"]
    assert intent["reading"] == {"fenced": False, "over": None}, "an unreachable machine was fenced"
    assert world.servers()["burst-1"]["labels"]["cassini.intent"] == f"draining.{intent['op']}"
    assert _op_lines(world, "delete") == [("intent", "draining", None), ("result", "draining", "snapshotting")]

    waiting = world.json("reconcile", "--apply")
    assert waiting["anomalies"] == [], waiting["anomalies"]
    assert world.servers()["burst-1"]["labels"]["cassini.intent"] == f"draining.{intent['op']}"

    world.update(images=[{**image, "ready": True} for image in world.read()["images"]])
    world.ok("reconcile", "--apply")

    assert world.deleted() == ["101"]
    ops = [line["op"] for line in world.journal() if line["event"] == "intent"]
    assert len(ops) == 2 and ops[0] == intent["op"] != ops[1], "the delete did not write over the waiting intent"


# --- open-intent ---------------------------------------------------------------


def test_a_controller_stopped_between_the_intent_and_the_call_finishes_or_reverts_on_its_next_look(world):
    """The intent is on the server and in this controller's journal, written
    by its reconcile, and no operation runs it: open-intent at the next
    look. That look decides again from its fresh reading: still idle past
    its timeout, the gate writes over the stale intent and deletes it; busy
    again, the intent is withdrawn and the server kept."""
    op = "fedcba987654"
    idle_since = paid_hour_ending(_now(), hours=3)
    stale = {"cassini.intent": f"draining.{op}", "cassini.phase": "active", "cassini.phase-since": stamp(idle_since)}
    line = {
        "at": _at(_now() - 10 * MINUTE),
        "writer": CONTROLLER,
        "op": op,
        "event": "intent",
        "entity": "server",
        "verb": "delete",
        "intent": "draining",
        "server": "burst-1",
        "server_id": "101",
        "pool": "burst",
        "provider": "hetzner",
        "from": "active",
    }
    for machine, finished in ((IDLE, True), (busy(1), False)):
        world.seed_journal(line)
        _make(
            world,
            [server("101", "burst-1", created=idle_since, busy_at=idle_since, **stale)],
            {"fleet-burst-1": machine},
        )

        payload = world.json("reconcile", "--apply")

        assert _anomalies(payload) == {"burst-1": "open-intent"}, payload["anomalies"]
        if finished:
            assert world.deleted() == ["101"]
            assert _op_lines(world, "delete")[1:] == [("intent", "draining", None), ("result", "draining", "done")]
        else:
            assert world.deleted() == []
            assert "cassini.intent" not in world.servers()["burst-1"]["labels"]
            reverted = [line for line in world.journal() if line.get("entity") == "server"][-1]
            assert (reverted["event"], reverted["op"], reverted["outcome"], reverted["intent"]) == (
                "result",
                op,
                "reverted",
                None,
            )
            after = world.json("reconcile", "--apply")
            assert after["anomalies"] == [], after["anomalies"]
        world.journal_file.unlink()


def test_another_writers_intent_this_journal_never_saw_is_seen_then_open_past_the_unreachable_timeout(world):
    """A kill run from a laptop journals its intent there: this journal
    holds no line of it. The first look to see it journals one, and its
    deadline counts from that line, so a stale foreign intent is reported,
    bounded, and never silently forever."""
    op = "0a1b2c3d4e5f"
    _make(
        world,
        [server("101", "burst-1", created=_now() - HOUR, busy_at=_now(), **{"cassini.intent": f"draining.{op}"})],
        {"fleet-burst-1": busy(1)},
    )

    world.ok("status")
    assert world.journal() == [], "fleet status journalled a line"
    first = world.json("reconcile", "--apply")
    assert first["anomalies"] == [], first["anomalies"]
    [seen] = [line for line in world.journal() if line["event"] == "seen"]
    assert (seen["op"], seen["server_id"], seen["intent"]) == (op, "101", "draining")
    world.ok("reconcile", "--apply")
    assert [line["event"] for line in world.journal()].count("seen") == 1
    assert world.servers()["burst-1"]["labels"]["cassini.intent"] == f"draining.{op}", "a live intent was reverted"

    lines = world.journal()
    world.journal_file.unlink()
    world.seed_journal(*[{**line, "at": _at(_now() - 2 * HOUR)} if line["event"] == "seen" else line for line in lines])
    payload = world.json("reconcile", "--apply")

    assert _anomalies(payload) == {"burst-1": "open-intent"}, payload["anomalies"]
    assert "another writer's" in payload["anomalies"][0]["why"], payload["anomalies"][0]["why"]
    assert "cassini.intent" not in world.servers()["burst-1"]["labels"], "the busy server's stale intent stayed"


def test_another_writers_live_intent_keeps_a_server_the_gate_cannot_fence(world):
    """A kill on this machine journalled its intent a minute ago and still
    runs. reconcile's unreachable rule would delete the server, which it
    cannot fence: it writes nothing over the kill's intent and keeps the
    server. Past the unreachable timeout after that line the intent is
    open, and the gate decides again: it snapshots the disk and deletes."""
    op = "abcdefabcdef"
    _unreachable(world, {"cassini.intent": f"draining.{op}"})
    kill = {
        "at": _at(_now() - MINUTE),
        "writer": KILL,
        "op": op,
        "event": "intent",
        "entity": "server",
        "verb": "delete",
        "intent": "draining",
        "server": "burst-1",
        "server_id": "101",
        "pool": "burst",
        "provider": "hetzner",
        "rule": "kill --force",
    }
    world.seed_journal(kill)

    payload = world.json("reconcile", "--apply")

    decision = _decision(payload)
    assert code(decision) == "kept", decision
    assert "another operation's draining intent" in decision["recheck"], decision["recheck"]
    assert world.deleted() == [] and world.read().get("events", []) == []
    assert world.servers()["burst-1"]["labels"]["cassini.intent"] == f"draining.{op}"
    assert payload["anomalies"] == [], payload["anomalies"]

    world.journal_file.unlink()
    world.seed_journal({**kill, "at": _at(_now() - 2 * HOUR)})
    later = world.json("reconcile", "--apply")

    assert _anomalies(later) == {"burst-1": "open-intent"}, later["anomalies"]
    assert world.read()["events"] == ["snapshot 101", "delete 101"]
    assert json.dumps(world.journal()).count('"event": "intent"') == 2


def test_kill_force_writes_over_another_operations_intent_on_a_machine_it_cannot_fence_and_says_so(world):
    """A dead server carrying another operation's draining intent, however
    old (the thin review of eda7dcb). Kill reads no journal, so it cannot
    tell whether that operation still runs: --force writes over it unfenced,
    warns with the intent it wrote over, and the deletion goes on under the
    --force rules, the copy too unless --no-archive (the lead, 2026-11-24)."""
    op = "0a0b0c0d0e0f"
    _unreachable(world, {"cassini.intent": f"draining.{op}"})

    result = world.cli("kill", "burst-1", "--force", "--no-archive")

    assert result.exit_code == 0, result.output
    assert world.deleted() == ["101"]
    warned = " ".join(result.stderr.split())
    assert f"wrote over another operation's draining intent, draining.{op}" in warned, result.stderr
    [intent] = [line for line in world.journal() if line["event"] == "intent"]
    assert (intent["rule"], intent["reading"]["over"]) == ("kill --force", f"draining.{op}"), intent


# --- the idle guard's intent (cassini-2i57.60) -----------------------------------


GUARD = "guard"


def _guarded(world: World, *, intent: bool = True) -> World:
    """burst-1, idle and busy a moment ago, so no rule of the controller's
    deletes it, carrying the idle guard's draining intent as the guard
    writes it."""
    labels = {"cassini.intent": f"draining.{GUARD}"} if intent else {}
    return _make(
        world,
        [server("101", "burst-1", created=_now() - HOUR, busy_at=_now(), **labels)],
        {"fleet-burst-1": IDLE},
    )


def _guard_labelled(world: World) -> dict:
    """burst-1 as the provider lists it now, with the guard's intent added
    to its labels, the guard's own write (the guard keeps every label)."""
    [listed] = world.read()["servers"]
    return {**listed, "labels": {**listed["labels"], "cassini.intent": f"draining.{GUARD}"}}


def test_the_idle_guards_deletion_a_look_saw_coming_reads_as_expected(world):
    """The guard writes draining.guard just before it deletes its server,
    and Hetzner removes a deleted server and its labels at once. A look that
    saw the intent journals a seen line, which records the intent the server
    carried; the next look reads the server by id, gone, and the step from
    active to gone is the guard's deletion, not one made outside the fleet.
    A look that never saw the intent cannot read it: the gap row in
    docs/architecture/fleet-state.md says so."""
    _guarded(world, intent=False)
    world.ok("reconcile", "--apply")
    # The guard, much later: its intent on the server, whose phase the
    # journal recorded long ago, so this look journals no step, only the
    # seen line.
    world.update(servers=[_guard_labelled(world)])
    first = world.json("reconcile", "--apply")
    assert first["anomalies"] == [], first["anomalies"]
    [seen] = [line for line in world.journal() if line["event"] == "seen"]
    assert (seen["op"], seen["intent"]) == (GUARD, "draining")
    assert [line for line in world.journal() if line.get("entity") == "server"][-1] == seen, (
        "the look journalled a step: the server's phase was not on record"
    )

    world.update(servers=[])
    payload = world.json("reconcile", "--apply")

    assert payload["anomalies"] == [], payload["anomalies"]
    gone = [line for line in world.journal() if line.get("entity") == "server"][-1]
    assert (gone["from"], gone["to"], gone["class"], gone["intent"]) == ("active", "gone", "expected", "draining")


def test_a_guard_intent_cleared_and_written_again_times_its_deadline_from_its_own_seen_line(world):
    """The guard's operation id never changes, and it clears its own intent
    on every keep, so one server can carry draining.guard many times. A
    look that finds it gone journals the seen line's end; the next intent
    is seen afresh, and its deadline counts from its own line, never from
    one hours older (the gap row on transitions._open_intent)."""
    _guarded(world, intent=False)
    world.ok("reconcile", "--apply")
    world.update(servers=[_guard_labelled(world)])
    world.ok("reconcile", "--apply")
    [listed] = world.read()["servers"]
    cleared = {key: value for key, value in listed["labels"].items() if key != "cassini.intent"}
    world.update(servers=[{**listed, "labels": cleared}])
    world.ok("reconcile", "--apply")
    ends = [line for line in world.journal() if line["event"] == "seen"]
    assert [(line["op"], line["outcome"]) for line in ends] == [(GUARD, None), (GUARD, "ended")]
    assert ends[-1]["intent"] is None

    world.update(servers=[_guard_labelled(world)])
    world.ok("reconcile", "--apply")
    lines = world.journal()
    assert [line["outcome"] for line in lines if line["event"] == "seen"] == [None, "ended", None]
    # The first seen line hours old: only the newest may time the intent.
    first = next(i for i, line in enumerate(lines) if line["event"] == "seen")
    lines[first] = {**lines[first], "at": _at(_now() - 2 * HOUR)}
    world.journal_file.unlink()
    world.seed_journal(*lines)
    payload = world.json("reconcile", "--apply")

    assert payload["anomalies"] == [], payload["anomalies"]
    assert world.servers()["burst-1"]["labels"]["cassini.intent"] == f"draining.{GUARD}", "a live intent was reverted"
