"""Each keep of the delete gate says its own reason (cassini-2i57.50).

docs/architecture/fleet-state.md, "Delete gate" and "What a command
reports, and its exit status". The gate keeps a server for six causes: a
fresh reading that no longer deletes it, a server no longer listed as the
fleet's, a fence it could not take, a draining intent it could not record,
a fence no longer its own at the last step, and its own fence expired
before that step. Each outcome's `reason` names the cause, so an agent
switching on it can tell an intent conflict from a re-judgement: only a
fresh reading's verdict says `read-again`, or, under `cassini fleet kill`,
the kill policy's own code. Before this every keep said `read-again`, and
kill's text said the server was read again when it was not.

Every keep keeps its code and its exit: `kept` under reconcile, which
exits 0 (the next look judges afresh), and `refused` under kill, which
exits 2 (the operator named the server). A kill the gate keeps after the
copy completed says where the copy went.

A kill whose journal cannot be written still exits by its outcome, as
`fleet up` does, while reconcile exits 1: the controller's journal is the
record its next look compares against, and a kill's intent is on the
server's label, which that look reads (the page's exit table).

Every test drives the real CLI against the fake world, as
tests/test_fleet_one_contract.py and tests/test_fleet_fence.py do: the
fenced cases on machines with boxes (tests/fleet_box.py), the rest on the
plain world (tests/fleet_world.py). Each reads the JSON `outcome` and the
words the command prints.

    the server no longer listed after the copy?        not-listed; kill says where the copy went
    another operation's live fence?                    not-fenced; kill says nothing of a reading
    another operation's live draining intent?          intent-open
    a kill whose intent write the provider refuses?    provider-error, the write's own cause
    the fence replaced by another during the copy?     fence-lost
    its own fence expired by the last step?            fence-expired
    a kill whose fresh reading its policy refuses?     the policy's code, and where the copy went
    a run that starts during reconcile's copy?         read-again: the one a fresh verdict gives
    a stale builder no longer listed as the pool's?    not-listed; one a bake owns again, read-again
    a bake's own builder no longer listed?             not-listed
    an image gone before reconcile deletes it?         not-listed
    a kill whose journal cannot be written?            exits 0 and warns; reconcile exits 1
"""

from __future__ import annotations

import json

from cassini import slots
from cassini.fleet import fake
from cassini.fleet.ports import ProviderError
from tests import test_fleet_burst
from tests.fleet_world import BUSY, IDLE, code, pool
from tests.test_fleet_bake import BOOTS_AND_POWERS_OFF, LONGEST_BAKE, _image
from tests.test_fleet_deletion_safety import _during_the_copy as _while_the_world_copies
from tests.test_fleet_deletion_safety import _idle_past_its_timeout
from tests.test_fleet_fence import HOUR_S, _during_the_copy, _fence, _past_the_fence_during_the_copy
from tests.test_fleet_intents import KILL, MINUTE, _at, _now, _unreachable
from tests.test_fleet_look_reads_slots import _fleet, _one_idle_server
from tests.test_fleet_reconcile import HOUR, PERMANENT
from tests.test_fleet_slot_reservations import SPOT_1
from tests.test_fleet_sweep import _builder, _builder_listings_then, _servers, _with_deadline

# The fleet whose machines have boxes, as tests/test_fleet_fence.py takes it.
burst = test_fleet_burst.burst


def _said(result) -> str:
    """What a command printed on stderr, its line breaks undone."""
    return " ".join(result.stderr.split())


def _decision(result, name: str) -> dict:
    assert result.exit_code == 0, result.output
    [found] = [d for d in json.loads(result.stdout)["decisions"] if d["name"] == name]
    return found


def _killed(result) -> dict:
    """kill --json's machine row: the server it was asked to delete."""
    row = json.loads(result.stdout)["machine"]
    assert row is not None, result.output
    return row


def _reason(row: dict) -> tuple[str | None, str | None]:
    return code(row), row["outcome"]["reason"]


# --- a server no longer listed (gate step 6's reading) ------------------------------


def _relabelled_during_the_copy(world, monkeypatch) -> None:
    """burst-1 is idle past its timeout; while its copy runs, an operator
    takes it out of the fleet by hand: the gate's reading after the copy
    no longer lists it as the fleet's."""
    _idle_past_its_timeout(world, _now())

    def relabel(state: dict) -> None:
        [raw] = [s for s in state["servers"] if s["name"] == "burst-1"]
        raw["labels"]["cassini.fleet"] = "kept-by-hand"

    _while_the_world_copies(monkeypatch, relabel)


def test_reconcile_keeps_a_server_no_longer_listed_after_its_copy_as_not_listed(world, monkeypatch):
    _relabelled_during_the_copy(world, monkeypatch)

    decision = _decision(world.cli("reconcile", "--apply", "--json"), "burst-1")

    assert _reason(decision) == ("kept", "not-listed"), decision
    assert "no longer listed" in decision["recheck"], decision
    assert world.deleted() == []


def test_kill_refuses_a_server_no_longer_listed_after_its_copy_as_not_listed_and_says_where_the_copy_went(
    world, monkeypatch
):
    _relabelled_during_the_copy(world, monkeypatch)

    result = world.cli("kill", "burst-1", "--json")

    assert result.exit_code == 2, result.output
    row = _killed(result)
    assert _reason(row) == ("refused", "not-listed"), row
    assert world.deleted() == []
    said = _said(result)
    assert "no longer listed" in said, said
    [copied] = world.read()["archived"]
    assert row["archived"] == copied["dest"], row
    assert f"archived to {copied['dest']}" in said, said


# --- a fence the gate could not take (step 1) ---------------------------------------


def test_reconcile_keeps_a_server_another_operation_fenced_as_not_fenced(burst):
    _one_idle_server(burst)
    _fence(SPOT_1, "someone-else")

    decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

    assert _reason(decision) == ("kept", "not-fenced"), decision
    assert "someone-else" in decision["recheck"], decision


def test_kill_refuses_a_server_another_operation_fenced_as_not_fenced_and_says_no_reading(burst):
    _one_idle_server(burst)
    _fence(SPOT_1, "someone-else")

    result = _fleet("kill", "spot-1", "--json")

    assert result.exit_code == 2, result.output
    assert _reason(_killed(result)) == ("refused", "not-fenced"), result.stdout
    said = _said(result)
    assert "not fenced" in said and "someone-else" in said, said
    assert "read again" not in said, said
    assert burst.world().get("events", []) == []


# --- a draining intent the gate could not record (step 2) ---------------------------


def test_reconcile_keeps_a_server_another_writers_live_intent_holds_as_intent_open(world):
    """A kill on this machine journalled its draining intent a minute ago
    and still runs; reconcile's gate cannot fence the unreachable server,
    so it writes nothing over that intent."""
    op = "abcdefabcdef"
    _unreachable(world, {"cassini.intent": f"draining.{op}"})
    world.seed_journal(
        {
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
    )

    decision = _decision(world.cli("reconcile", "--apply", "--json"), "burst-1")

    assert _reason(decision) == ("kept", "intent-open"), decision
    assert "another operation's draining intent" in decision["recheck"], decision
    assert world.deleted() == []


def test_kill_refuses_a_server_whose_intent_the_provider_would_not_write_with_that_writes_cause(world, monkeypatch):
    _idle_past_its_timeout(world, _now())

    def refuse(self, server_id, labels):
        raise ProviderError("HTTP 503: label writes are throttled")

    monkeypatch.setattr(fake.FakeProvider, "set_labels", refuse)

    result = world.cli("kill", "burst-1", "--json")

    assert result.exit_code == 2, result.output
    assert _reason(_killed(result)) == ("refused", "provider-error"), result.stdout
    said = _said(result)
    assert "draining intent was not recorded" in said and "HTTP 503" in said, said
    assert "read again" not in said, said
    assert world.deleted() == [] and world.read().get("events", []) == []


# --- a fence no longer the deletion's own at the last step (step 6) -----------------


def _replaced_during_the_copy(burst) -> None:
    """The copy outlasts spot-1's fence, and another operation fences the
    box in the gap."""
    _one_idle_server(burst)

    def replaced() -> None:
        mine = burst.boxes.fence(SPOT_1)
        assert mine is not None, "no fence was taken before the copy"
        slots.fence(burst.boxes.dir(SPOT_1), "someone-else", ttl_s=HOUR_S, now=mine.until + 1)

    _during_the_copy(burst, replaced)


def test_reconcile_keeps_a_server_whose_fence_another_operation_took_during_the_copy_as_fence_lost(burst):
    _replaced_during_the_copy(burst)

    decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

    assert _reason(decision) == ("kept", "fence-lost"), decision
    assert "someone-else" in decision["recheck"], decision


def test_kill_refuses_a_server_whose_fence_another_operation_took_during_the_copy_as_fence_lost(burst):
    _replaced_during_the_copy(burst)

    result = _fleet("kill", "spot-1", "--json")

    assert result.exit_code == 2, result.output
    row = _killed(result)
    assert _reason(row) == ("refused", "fence-lost"), row
    said = _said(result)
    assert "no longer this deletion's" in said and "someone-else" in said, said
    assert "read again" not in said, said
    assert row["archived"] is not None and f"archived to {row['archived']}" in said, said


# --- the deletion's own fence expired before the last step (step 6) -----------------


def test_reconcile_keeps_a_server_whose_own_fence_expired_during_the_copy_as_fence_expired(burst):
    _one_idle_server(burst)
    _past_the_fence_during_the_copy(burst)

    decision = _decision(_fleet("reconcile", "--apply", "--json"), "spot-1")

    assert _reason(decision) == ("kept", "fence-expired"), decision
    assert "expired" in decision["recheck"], decision


def test_kill_refuses_a_server_whose_own_fence_expired_during_the_copy_as_fence_expired(burst):
    _one_idle_server(burst)
    _past_the_fence_during_the_copy(burst)

    result = _fleet("kill", "spot-1", "--json")

    assert result.exit_code == 2, result.output
    row = _killed(result)
    assert _reason(row) == ("refused", "fence-expired"), row
    said = _said(result)
    assert "expired before its last reading" in said, said
    assert "read again" not in said, said
    assert row["archived"] is not None and f"archived to {row['archived']}" in said, said


# --- a fresh reading's verdict (steps 3 and 6) --------------------------------------


def test_kill_refused_by_its_policy_on_the_reading_after_the_copy_says_the_policys_code_and_where_the_copy_went(
    world, monkeypatch
):
    """A run goes live while the kill copies: the reading after the copy
    is refused by the kill's own policy, whose code is `occupied`."""
    _idle_past_its_timeout(world, _now())
    _while_the_world_copies(monkeypatch, lambda w: w["machines"].update({"fleet-burst-1": BUSY}))

    result = world.cli("kill", "burst-1", "--json")

    assert result.exit_code == 2, result.output
    row = _killed(result)
    assert _reason(row) == ("refused", "occupied"), row
    said = _said(result)
    assert "read again after the copy" in said and "live run" in said, said
    [copied] = world.read()["archived"]
    assert row["archived"] == copied["dest"] and f"archived to {copied['dest']}" in said, said
    assert world.deleted() == []


def test_reconcile_keeps_a_server_a_run_started_on_during_the_copy_as_read_again(world, monkeypatch):
    """The one keep a fresh verdict makes under reconcile: it no longer
    deletes the server by the rule it was asked about."""
    _idle_past_its_timeout(world, _now())
    _while_the_world_copies(monkeypatch, lambda w: w["machines"].update({"fleet-burst-1": BUSY}))

    decision = _decision(world.cli("reconcile", "--apply", "--json"), "burst-1")

    assert _reason(decision) == ("kept", "read-again"), decision
    assert decision["recheck"].startswith("read again before the delete"), decision


# --- a builder, and an image, read again before the delete ------------------------


def _relabel_builder(state: dict, server_id: str) -> None:
    [raw] = [s for s in state["servers"] if s["id"] == server_id]
    raw["labels"]["cassini.fleet"] = "kept-by-hand"


def test_reconcile_keeps_a_stale_builder_no_longer_listed_as_the_pools_as_not_listed(world, monkeypatch):
    """Between the sweep's listing and its delete, an operator takes the
    stale builder out of the fleet: the gate's listing of the pool's
    builders no longer holds it."""
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE, "fleet-burst-1": IDLE}, _servers(_now()))
    _builder_listings_then(world, monkeypatch, lambda state: _relabel_builder(state, "201"))

    result = world.cli("reconcile", "--apply", "--json")

    assert result.exit_code == 0, result.output
    [builder] = json.loads(result.stdout)["stale_builders"]
    assert (builder["server_id"], *_reason(builder)) == ("201", "kept", "not-listed"), builder
    assert "no longer listed" in builder["outcome"]["why"], builder
    assert world.deleted() == []


def test_reconcile_keeps_a_stale_builder_a_bake_owns_again_as_read_again(world, monkeypatch):
    """The other keep of a builder: listed again, its deadline says a bake
    owns it until an hour from now."""
    now = _now()
    servers = _servers(now)
    # Younger than the longest bake, which caps any deadline it carries.
    servers[0] = _with_deadline(_builder("201", "bake-burst-1", now - 5 * HOUR), now - MINUTE)
    world.make(PERMANENT + pool(), {"worker-a-vm": IDLE, "fleet-burst-1": IDLE}, servers)

    def owned_again(state: dict) -> None:
        [raw] = [s for s in state["servers"] if s["id"] == "201"]
        _with_deadline(raw, now + 60 * MINUTE)

    _builder_listings_then(world, monkeypatch, owned_again)

    payload = json.loads(world.cli("reconcile", "--apply", "--json").stdout)

    [builder] = payload["stale_builders"]
    assert (builder["server_id"], *_reason(builder)) == ("201", "kept", "read-again"), builder


def test_a_bake_keeps_its_own_builder_no_longer_listed_as_the_pools_as_not_listed(world, monkeypatch):
    """The bake has its snapshot; before it deletes its builder, an
    operator takes the builder out of the fleet."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    # The repository the bake reads its source from (cassini-2i57.17).
    world.salesagent()
    listed = fake.FakeProvider.list_servers

    def list_servers(self, label_selector):
        state = world.read()
        snapshotted = {e.split()[1] for e in state.get("events", []) if e.startswith("snapshot ")}
        if "cassini.fleet=builder" in label_selector and snapshotted:
            for sid in snapshotted:
                if any(s["id"] == sid for s in state["servers"]):
                    _relabel_builder(state, sid)
            world.path.write_text(json.dumps(state))
        return listed(self, label_selector)

    monkeypatch.setattr(fake.FakeProvider, "list_servers", list_servers)

    result = world.cli("bake", "--apply", "--json")

    # A builder left behind bills until it is deleted: a leftover, exit 1.
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert _reason(payload["builder"]) == ("kept", "not-listed"), payload["builder"]
    [left] = payload["leftovers"]
    assert "NOT deleted" in left and "no longer listed" in left, left
    assert world.deleted() == []


def test_reconcile_keeps_an_image_gone_before_its_delete_as_not_listed(world, monkeypatch):
    """An image stuck in writing past the longest bake; the provider
    removes it after the listing reconcile judged it on, and before the
    listing just before its delete."""
    world.make(images=[_image("902", _now() - LONGEST_BAKE - MINUTE, ready=False)])
    listed = fake.FakeProvider.list_images
    judged: list[bool] = []

    def list_images(self, label_selector):
        images = listed(self, label_selector)
        if "cassini.fleet=image" in label_selector and not judged:
            judged.append(True)
            state = world.read()
            state["images"] = [i for i in state["images"] if i["id"] != "902"]
            world.path.write_text(json.dumps(state))
        return images

    monkeypatch.setattr(fake.FakeProvider, "list_images", list_images)

    result = world.cli("reconcile", "--apply", "--json")

    assert result.exit_code == 0, result.output
    [image] = json.loads(result.stdout)["images"]
    assert (image["id"], *_reason(image)) == ("902", "kept", "not-listed"), image
    assert world.read().get("events", []) == []


# --- a journal that cannot be written -------------------------------------------------


def _unwritable_journal(world, monkeypatch) -> None:
    """The journal's directory is a file: every append raises OSError, and
    so does every read."""
    blocker = world.tmp / "not-a-directory"
    blocker.write_text("")
    monkeypatch.setenv("CASSINI_FLEET_JOURNAL", str(blocker / "fleet-journal.jsonl"))


def test_a_kill_whose_journal_cannot_be_written_deletes_exits_0_and_says_so(world, monkeypatch):
    """The kill's intent is on the server's label, which every look reads;
    the operation the operator asked for is done."""
    _idle_past_its_timeout(world, _now())
    _unwritable_journal(world, monkeypatch)

    result = world.cli("kill", "burst-1", "--json")

    assert result.exit_code == 0, result.output
    assert world.deleted() == ["101"]
    [error] = json.loads(result.stdout)["journal_errors"]
    assert "journal could not be written" in error, error
    assert f"warning: {error}" in result.stderr, result.stderr


def test_a_reconcile_whose_journal_cannot_be_written_exits_1(world, monkeypatch):
    """The controller's journal is the record its next look compares
    against: a look that cannot keep it failed at its own work."""
    _idle_past_its_timeout(world, _now())
    _unwritable_journal(world, monkeypatch)

    result = world.cli("reconcile", "--apply", "--json")

    assert result.exit_code == 1, result.output
    assert json.loads(result.stdout)["journal_errors"], result.stdout
