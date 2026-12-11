"""The fleet commands' one contract: one JSON shape per key, an outcome per mutation, one exit table.

cassini-2i57.13.

Before it, each command built its own `--json` document in fleet/cli.py or
fleet/bake.py, which is how one key came to have two shapes (the review's
CON-02, AR-05): `pool` was a pool's settings in `fleet status` and a pool's
name in `reconcile` and `up`; `pools` a list of objects in one and of names
in the other; a server's id `server.id` in one row and `id` in the next; and
the stale builders said `deleted` and `error` where every other mutation said
`outcome` (CON-03). A refusal exited 1 under `cassini fleet` and 2 under
`cassini run` (CON-11). The owner decided one shape per key now, before
anything outside the repo reads the JSON (the remediation plan's dispute 4).

Every test here drives the real CLI against one fake world
(tests/fleet_world.py), as an agent would: it reads what the commands print
and what they exit with, never a module's internals.

The questions, and the tests that answer them:

    status, reconcile, up, kill and bake --json on one world:
      does a key mean one type wherever it appears?      yes, in every document
      is `pool` a name, and `pools` named records?        in every command
      where is a server's id?                             `server_id`, on every row
      does every mutation say what came of it?            an `outcome` on every row
    which rule removed an archive entry?                  archive-retention, not snapshot-retention
    what does each command exit with?                     the one table: 2 refused or not configured,
                                                          1 a mutation it applied failed, 75 retry
    which wins, refused or failed?                        failed (1)
    does `cassini fleet --help` say so?                   the table and the --apply rule
    do `cassini run` and `fleet up` name a created
    server the same way?                                  the same `created ...` line
    how do messages name a pool?                          `pool <name>`, and `[[pool]]`
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from cassini import main
from cassini.fleet import fake
from cassini.fleet.ports import ProviderError
from tests.fleet_world import IDLE, WITNESS, WITNESS_READS, World, paid_hour_ending, stamp
from tests.test_fleet_archive_results import _copy_at, _server_disk, boxes  # noqa: F401 -- the rsync archive fixture
from tests.test_fleet_burst import (  # noqa: F401 -- the run that grows the fleet
    EXAMPLE,
    FULL,
    _plain,
    _spot_pool,
    burst,
)

HOUR = timedelta(hours=1)
DAY = timedelta(days=1)

# A builder that boots, runs its cloud-init and powers itself off.
BOOTS_AND_POWERS_OFF = ["initializing", "running", "running", "off"]

# Every code an outcome can carry (fleet/outcome.py's Code).
CODES = {"done", "kept", "refused", "blocked", "snapshotting", "snapshot-retried", "deleted-unpreserved", "failed"}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _server(id_: str, name: str, created: datetime, busy: datetime) -> dict:
    return {
        "id": id_,
        "name": name,
        "server_type": "cpx62",
        "location": "hel1",
        "status": "running",
        "created_at": created.isoformat(),
        "labels": {"cassini.fleet": "ephemeral", "cassini.pool": "burst", "cassini.busy-at": stamp(busy)},
    }


def _image(id_: str, created: datetime, fleet: str, **labels: str) -> dict:
    return {
        "id": id_,
        "description": "cassini-box",
        "created_at": created.isoformat(),
        "labels": {"cassini.fleet": fleet, "cassini.pool": "burst", **labels},
        "ready": True,
    }


def _builder(id_: str, name: str, created: datetime) -> dict:
    return {
        "id": id_,
        "name": name,
        "server_type": "cpx62",
        "location": "hel1",
        "status": "running",
        "created_at": created.isoformat(),
        "labels": {"cassini.fleet": "builder", "cassini.pool": "burst"},
    }


def _one_world(world: World, disks: Path, tmp_path: Path) -> dict[str, dict]:
    """The world every command reads, and each command's --json document,
    in the order an operator would run them: burst-1 idle past its timeout
    (reconcile deletes it), burst-2 idle but young (kill deletes it), a
    builder a killed bake left (reconcile sweeps it), a disk snapshot and an
    archive entry past the pool's 3-day retention (reconcile removes both),
    and the pool's ready image (up creates from it, bake keeps it)."""
    now = _now()
    root = tmp_path / "archive"
    _copy_at(root, disks, "burst-7", "107", now - 4 * DAY)
    for alias in ("fleet-burst-1", "fleet-burst-2"):
        _server_disk(disks, alias)
    world.make(
        WITNESS + world.pool(archive=str(root), snapshot_retention_days=3),
        {**WITNESS_READS, "fleet-burst-1": IDLE, "fleet-burst-2": IDLE},
        [
            _server("101", "burst-1", now - 5 * HOUR, now - 5 * HOUR),
            _server("102", "burst-2", now - 5 * HOUR, now - 1 * HOUR),
            _builder("201", "bake-burst-1", now - 11 * HOUR),
        ],
        images=[
            _image("9001", now - 3 * HOUR, "image"),
            _image("9002", now - 4 * DAY, "snapshot", **{"cassini.server": "burst-0", "cassini.server-id": "100"}),
        ],
    )
    docs: dict[str, dict] = {}
    for key, argv, code in (
        ("status", ("status",), 0),
        ("plan", ("reconcile",), 0),
        ("reconcile", ("reconcile", "--apply"), 0),
        ("up", ("up", "--count", "1", "--apply"), 0),
        ("kill", ("kill", "burst-2"), 0),
        ("bake", ("bake", "--apply"), 0),
    ):
        if key == "bake":
            world.salesagent()
            world.update(boot_statuses=BOOTS_AND_POWERS_OFF)
        result = world.cli(*argv, "--json")
        assert result.exit_code == code, (argv, result.output)
        docs[key] = json.loads(result.stdout)
    return docs


@pytest.fixture
def docs(world, boxes, tmp_path) -> dict[str, dict]:  # noqa: F811 -- boxes: the rsync archive's fixture
    return _one_world(world, boxes, tmp_path)


# --- one shape per key -------------------------------------------------------

# Keys whose value is a map of data (a label name, a pool name, an archive
# root to a value), not a document's own fields: their keys are not walked.
_MAPS = {"labels", "image_labels"}


def _kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "list"
    return "object"


def _walk(value: Any, where: str, seen: dict[str, dict[str, str]]) -> None:
    """Record, for every key in `value`, each JSON type it holds and one
    place it held it."""
    if isinstance(value, list):
        for item in value:
            _walk(item, f"{where}[]", seen)
        return
    if not isinstance(value, dict):
        return
    for key, item in value.items():
        if item is not None:
            seen.setdefault(key, {}).setdefault(_kind(item), f"{where}.{key}")
        if key in _MAPS or key.endswith("_errors"):
            continue
        _walk(item, f"{where}.{key}", seen)


def _all(docs: dict[str, dict], key: str) -> list[Any]:
    """Every value `key` holds anywhere in the documents."""
    found: list[Any] = []

    def walk(value: Any) -> None:
        if isinstance(value, list):
            for item in value:
                walk(item)
        elif isinstance(value, dict):
            for k, item in value.items():
                if k == key:
                    found.append(item)
                if k not in _MAPS and not k.endswith("_errors"):
                    walk(item)

    for doc in docs.values():
        walk(doc)
    return found


class TestOneShapePerKeyAcrossTheCommands:
    def test_every_key_the_commands_print_holds_one_json_type(self, docs):
        seen: dict[str, dict[str, str]] = {}
        for name, doc in docs.items():
            _walk(doc, name, seen)
        forked = {key: places for key, places in seen.items() if len(places) > 1}
        assert not forked, f"keys with more than one type, and one place each holds each: {forked}"

    def test_pool_is_a_pool_name_and_pools_a_list_of_named_records_in_every_command(self, docs):
        for name, doc in docs.items():
            pools = doc.get("pools")
            assert isinstance(pools, list) and pools, f"{name} has no `pools` list: {doc.keys()}"
            assert [p["name"] for p in pools] == ["burst"], (name, pools)
            assert all("error" in p and p["error"] is None for p in pools), (name, pools)
        assert {p for p in _all(docs, "pool") if p is not None} == {"burst"}, _all(docs, "pool")
        assert "pool_errors" not in {k for doc in docs.values() for k in doc}, "a pool's error is pools[].error"

    def test_a_server_id_is_server_id_on_every_row(self, world, docs):
        rows = {m["name"]: m["server_id"] for m in docs["status"]["machines"]}
        assert rows == {"worker-a-vm": None, "burst-1": "101", "burst-2": "102"}, rows
        assert {d["name"]: d["server_id"] for d in docs["reconcile"]["decisions"]} == rows
        [created] = world.created()[:1]
        assert [(s["name"], s["server_id"]) for s in docs["up"]["servers"]] == [(created["name"], created["id"])]
        assert docs["kill"]["machine"]["server_id"] == "102"
        assert [b["server_id"] for b in docs["reconcile"]["stale_builders"]] == ["201"]
        [snapshot] = docs["status"]["snapshots"]
        assert (snapshot["id"], snapshot["server_name"], snapshot["server_id"]) == ("9002", "burst-0", "100")
        assert all(isinstance(v, str) for v in _all(docs, "server_id") if v is not None)
        assert not [row for row in docs["up"]["servers"] if "id" in row], "a server's id is server_id"

    def test_a_servers_open_intent_is_its_name_and_operation_and_null_without_one(self, world):
        """The intent is read from cassini.intent (`<intent>.<op id>`,
        cassini-2i57.23), so its one shape is what is read: `{name, op}`,
        and null for no intent, or for a value this version cannot read
        (the anomaly unreadable-record reports that one)."""
        now = _now()
        op = "0123456789ab"
        draining = _server("101", "burst-1", now - 5 * HOUR, now - 1 * HOUR)
        draining["labels"]["cassini.intent"] = f"draining.{op}"
        unreadable = _server("103", "burst-3", now - 5 * HOUR, now - 1 * HOUR)
        unreadable["labels"]["cassini.intent"] = "shrinking.now"
        world.make(
            WITNESS + world.pool(),
            {**WITNESS_READS, "fleet-burst-1": IDLE, "fleet-burst-2": IDLE, "fleet-burst-3": IDLE},
            [draining, _server("102", "burst-2", now - 5 * HOUR, now - 1 * HOUR), unreadable],
        )
        machines = {m["name"]: m["intent"] for m in world.json("status")["machines"]}
        assert machines == {
            "worker-a-vm": None,
            "burst-1": {"name": "draining", "op": op},
            "burst-2": None,
            "burst-3": None,
        }, machines


# --- an outcome on every mutation --------------------------------------------


def _rows(docs: dict[str, dict]) -> dict[str, list[dict]]:
    """Every mutation row of the applied commands, by where it sits."""
    reconcile, bake = docs["reconcile"], docs["bake"]
    return {
        "reconcile.decisions": reconcile["decisions"],
        "reconcile.snapshots": reconcile["snapshots"],
        "reconcile.images": reconcile["images"],
        "reconcile.stale_builders": reconcile["stale_builders"],
        "reconcile.archive": reconcile["archive"],
        "up.servers": docs["up"]["servers"],
        "kill.machine": [docs["kill"]["machine"]],
        "bake.builder": [bake["builder"]],
        "bake.stale_builders": bake["stale_builders"],
        "bake.pruned": bake["pruned"],
    }


class TestEveryMutationRowHasAnOutcome:
    def test_every_row_a_command_could_act_on_carries_outcome(self, docs):
        missing = {where: [r for r in rows if "outcome" not in r] for where, rows in _rows(docs).items()}
        assert not any(missing.values()), {k: v for k, v in missing.items() if v}
        for outcome in _all(docs, "outcome"):
            assert outcome is None or (isinstance(outcome, dict) and outcome["code"] in CODES), outcome

    def test_what_each_applied_command_did_reads_done_and_a_dry_run_did_nothing(self, docs):

        def code(row: dict) -> str | None:
            return row["outcome"]["code"] if row["outcome"] is not None else None

        decisions = {d["name"]: d for d in docs["reconcile"]["decisions"]}
        assert code(decisions["burst-1"]) == "done", decisions["burst-1"]
        assert {s["id"]: code(s) for s in docs["reconcile"]["snapshots"]} == {"9002": "done"}
        assert [code(b) for b in docs["reconcile"]["stale_builders"]] == ["done"]
        assert {a["entry"]: code(a) for a in docs["reconcile"]["archive"]} == {"burst-7-107": "done"}
        assert [code(s) for s in docs["up"]["servers"]] == ["done"]
        assert code(docs["kill"]["machine"]) == "done"
        assert code(docs["bake"]["builder"]) == "done", docs["bake"]["builder"]
        planned = docs["plan"]
        for rows in (planned["decisions"], planned["snapshots"], planned["stale_builders"], planned["archive"]):
            assert all(r["outcome"] is None for r in rows), rows

    def test_an_archive_entry_is_removed_by_the_archive_retention_and_a_snapshot_by_its_own(self, docs):
        [entry] = docs["reconcile"]["archive"]
        [snapshot] = docs["reconcile"]["snapshots"]
        assert (entry["verdict"]["rule"], snapshot["verdict"]["rule"]) == ("archive-retention", "snapshot-retention")


# --- one exit table ----------------------------------------------------------

REFUSED, FAILED = 2, 1


def _idle_young(world: World, **extra: Any) -> None:
    """burst-1, read idle, past its idle timeout, inside the last minutes of
    its paid hour; the witness reads idle."""
    now = _now()
    idle_since = paid_hour_ending(now)
    world.make(
        WITNESS + world.pool(),
        {**WITNESS_READS, "fleet-burst-1": IDLE},
        [_server("101", "burst-1", idle_since, idle_since)],
        **extra,
    )


def _suspect(world: World, **extra: Any) -> None:
    """Every machine reads incomplete, so the controller itself is suspect
    and reconcile deletes nothing on an incomplete reading (cassini-2i57.9)."""
    now = _now()
    unreachable = {"unreachable": "ssh: connect timed out"}
    world.make(
        WITNESS + world.pool(),
        {"worker-a-vm": unreachable, "fleet-burst-1": unreachable},
        [_server("101", "burst-1", now - 5 * HOUR, now - 5 * HOUR)],
        **extra,
    )


def _failing_delete(monkeypatch: pytest.MonkeyPatch) -> None:
    def delete_server(self, condemned):
        raise ProviderError("HTTP 500 from the API")

    monkeypatch.setattr(fake.FakeProvider, "delete_server", delete_server)


# A profile that declares everything a run needs and no [tool.cassini.bake].
_NO_BAKE = '[tool.cassini]\nname = "other"\ncompose_file = "compose.yml"\nservice = "tests"\n'

EXITS = [
    # (what, world setup, argv, exit)
    ("kill of a permanent machine", _idle_young, ("kill", "worker-a-vm"), REFUSED),
    ("kill of a server no pool lists", _idle_young, ("kill", "burst-9"), REFUSED),
    ("reconcile on a suspect controller", _suspect, ("reconcile", "--apply"), REFUSED),
    (
        "bake whose profile declares no bake",
        lambda w: (w.salesagent(), w.use_profile(_NO_BAKE), _idle_young(w)),
        ("bake", "--apply"),
        REFUSED,
    ),
    ("bake whose salesagent cannot be read", _idle_young, ("bake", "--apply"), FAILED),
    ("up with no pool", lambda w: w.make(WITNESS, WITNESS_READS, []), ("up", "--apply"), REFUSED),
    (
        "a create the provider refuses",
        lambda w: _idle_young(w, create_errors={"burst": "server limit reached"}),
        ("up", "--count", "1", "--apply"),
        FAILED,
    ),
    (
        "a suspect controller whose snapshots could not be listed",
        lambda w: _suspect(w, image_list_errors={"burst": "HTTP 503"}),
        ("reconcile", "--apply"),
        FAILED,
    ),
]


class TestOneExitTable:
    @pytest.mark.parametrize("what, setup, argv, code", EXITS, ids=[e[0] for e in EXITS])
    def test_each_command_exits_by_the_table(self, world, what, setup, argv, code):
        setup(world)
        result = world.cli(*argv)
        assert result.exit_code == code, (what, result.output)

    def test_a_kill_refused_on_a_busy_server_exits_2(self, world):
        now = _now()
        world.make(
            WITNESS + world.pool(),
            {**WITNESS_READS, "fleet-burst-1": {"top_once": IDLE["top_once"] | {"runs": [_live_run()]}}},
            [_server("101", "burst-1", now - 5 * HOUR, now - 5 * HOUR)],
        )
        result = world.cli("kill", "burst-1")
        assert result.exit_code == REFUSED, result.output
        assert world.deleted() == []

    @pytest.mark.parametrize("command", ["status", "reconcile", "up", "kill", "bake"])
    def test_a_missing_configuration_exits_2_from_every_command(self, world, command, tmp_path, monkeypatch):
        monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(tmp_path / "absent.toml"))
        argv = {"kill": ("kill", "burst-1")}.get(command, (command,))
        result = world.cli(*argv)
        assert result.exit_code == REFUSED, result.output

    def test_a_provider_error_during_an_applied_kill_exits_1(self, world, monkeypatch):
        _idle_young(world)
        _failing_delete(monkeypatch)
        result = world.cli("kill", "burst-1", "--force", "--no-archive")
        assert result.exit_code == FAILED, result.output
        assert "HTTP 500" in result.output

    def test_a_provider_error_during_reconciles_applied_delete_exits_1(self, world, monkeypatch):
        _idle_young(world)
        _failing_delete(monkeypatch)
        result = world.cli("reconcile", "--apply", "--json")
        assert result.exit_code == FAILED, result.output
        [decision] = [d for d in json.loads(result.stdout)["decisions"] if d["name"] == "burst-1"]
        assert decision["outcome"]["code"] == "failed" and "HTTP 500" in decision["outcome"]["why"], decision

    def test_a_fleet_wait_that_ran_out_exits_2(self, burst):  # noqa: F811 -- the burst fixture
        burst.write(EXAMPLE, FULL)
        result = burst.run("--fleet-wait", "0")
        assert result.exit_code == REFUSED, result.output

    def test_the_fleet_help_states_the_table_and_the_apply_rule(self):
        result = CliRunner().invoke(main.app, ["fleet", "--help"], terminal_width=200)
        assert result.exit_code == 0, result.output
        said = " ".join(_plain(result.output).split())
        for code, word in (("0", "done"), ("1", "failed"), ("2", "refused"), ("75", "again")):
            assert re.search(rf"\b{code}\b[^.;]*\b{word}", said), (code, word, said)
        assert "--apply" in said and "kill" in said, said


def _live_run() -> dict:
    return {"id": "sa-live0001", "kind": "run", "phase": "testing", "age_s": 60}


# --- one created line --------------------------------------------------------


def _created_line(record: dict, pool: str, provider: str) -> str:
    """How a created server is named, by `cassini run` and `fleet up` alike."""
    return (
        f"created {record['name']} in pool {pool} ({provider}): {record['server_type']} in "
        f"{record['location']} (server {record['id']})"
    )


class TestOneCreatedLine:
    def test_fleet_up_names_the_server_it_created(self, world):
        world.make()
        result = world.cli("up", "--count", "1", "--apply")
        assert result.exit_code == 0, result.output
        [record] = world.servers().values()
        assert _created_line(record, "burst", "hetzner") in _plain(result.stdout), result.stdout

    def test_cassini_run_names_the_server_it_created_with_the_same_line(self, burst):  # noqa: F811 -- the burst fixture
        burst.write(EXAMPLE + _spot_pool(), FULL)
        burst.boots()
        result = burst.run()
        assert result.exit_code == 0, result.output
        made = burst.only_created()
        [record] = [s for s in burst.world()["servers"] if s["name"] == made]
        assert _created_line(record, "spot", "aws spot") in _plain(result.output), result.output

    def test_fleet_up_in_an_aws_pool_says_the_market_as_cassini_run_does(self, burst):  # noqa: F811 -- the burst fixture
        burst.write(EXAMPLE + _spot_pool(), FULL)
        result = CliRunner().invoke(main.app, ["fleet", "up", "--count", "1", "--apply"])
        assert result.exit_code == 0, result.output
        made = burst.only_created()
        [record] = [s for s in burst.world()["servers"] if s["name"] == made]
        assert _created_line(record, "spot", "aws spot") in _plain(result.stdout), result.stdout


# --- how messages name a pool ------------------------------------------------


class TestMessagesNameAPoolOneWay:
    def test_up_with_no_pool_names_the_list_table(self, world):
        world.make(WITNESS, WITNESS_READS, [])
        result = world.cli("up", "--apply")
        said = result.output
        assert "[[pool]]" in said and "[pool]" not in said.replace("[[pool]]", ""), said

    def test_bake_with_no_pool_names_the_list_table(self, world):
        world.make(WITNESS, WITNESS_READS, [])
        result = world.cli("bake")
        said = result.output
        assert result.exit_code == REFUSED, said
        assert "[[pool]]" in said and "[pool]" not in said.replace("[[pool]]", ""), said

    def test_bake_of_a_pool_not_configured_names_it_plainly(self, world):
        world.make()
        result = world.cli("bake", "--pool", "nope")
        assert result.exit_code == REFUSED, result.output
        flat = " ".join(result.output.split())
        assert "pool nope" in flat and "'nope'" not in flat, flat
