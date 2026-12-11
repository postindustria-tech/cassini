"""A client recovers an exact reclaim witness from the controller after deletion."""

from __future__ import annotations

import json
import os
import subprocess
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from cassini import launchstamp, main
from cassini.fleet import controller, journal, service, transitions
from tests.test_fleet_routing import _placed_on_a_spot_server
from tests.test_fleet_routing import world as world

HOST = "root@controller.example"


def _witness(wid, run_id, *, sid="i-gone"):
    ids = {"server": "spot-1", "server_id": sid, "pool": "spot", "provider": "aws"}
    return [
        {
            **ids,
            "event": "transition",
            "entity": "server",
            "to": "gone",
            "reading": {"path": ["active", "reclaimed", "gone"]},
        },
        {**ids, "event": "transition", "entity": "run", "wid": wid, "run_id": run_id, "to": "reclaimed"},
    ]


def _run_script(monkeypatch, root, *, journal_path=None):
    """The real remote stdlib reader, run locally against an isolated controller home."""
    calls = []

    from cassini import runtime

    monkeypatch.setattr(runtime, "on_host", lambda alias: True)
    monkeypatch.setenv("CASSINI_FLEET_JOURNAL", str(journal_path or root / "fleet-journal.jsonl"))

    spawn = runtime.subprocess.run

    def run(host, query, **kwargs):
        calls.append((host, query))

        def reader_process(argv, *args, **kw):
            # Fleet worlds replace os.environ with a plain dict. Pass it
            # explicitly across the OS boundary; env=None inherits the real
            # process environment rather than that world dictionary.
            kw["env"] = {**os.environ, "CASSINI_FLEET_JOURNAL": str(journal_path or root / "fleet-journal.jsonl")}
            return spawn(argv, *args, **kw)

        with monkeypatch.context() as transport:
            transport.setattr(runtime.subprocess, "run", reader_process)
            return runtime.read_controller_journal(host, query, timeout=60)

    monkeypatch.setattr(controller, "read_journal", run)
    return calls


def _write(path, lines):
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))


@pytest.mark.parametrize("rotated", [False, True])
def test_journal_reader_recovers_current_or_rotated_exact_run_evidence(tmp_path, monkeypatch, rotated):
    lines = _witness("sa-own", "own-id")
    current = tmp_path / "fleet-journal.jsonl"
    _write(tmp_path / "fleet-journal.20261127T150000Z.jsonl" if rotated else current, lines)
    if rotated:
        _write(current, [{"event": "carried", "entity": "server", "server": "unrelated"}])
    # Unrelated runs and malformed/truncated JSON never become evidence.
    with current.open("a") as out:
        out.write('{"cut":\n')
        out.write(json.dumps({**lines[-1], "run_id": "other-id"}) + "\n")
    calls = _run_script(monkeypatch, tmp_path)
    found = journal.controller_lines(HOST, server="spot-1", pool="spot", wid="sa-own", run_id="own-id")
    assert transitions.reclaimed_run(found, server="spot-1", pool="spot", wid="sa-own", run_id="own-id") == "i-gone"
    assert calls == [(HOST, {"server": "spot-1", "pool": "spot", "wid": "sa-own", "run_id": "own-id"})]
    assert all(line.get("run_id") != "other-id" for line in found)


def test_same_second_rotations_are_read_in_numeric_order_with_current_last(tmp_path, monkeypatch):
    base = _witness("sa-own", "id")
    _write(tmp_path / "fleet-journal.20261127T150000Z.jsonl", base)
    _write(tmp_path / "fleet-journal.20261127T150000Z-2.jsonl", [{**base[-1], "to": "live"}])
    _write(tmp_path / "fleet-journal.20261127T150000Z-10.jsonl", [{**base[-1], "to": "ended"}])
    _write(tmp_path / "fleet-journal.jsonl", [])
    _run_script(monkeypatch, tmp_path)
    found = journal.controller_lines(HOST, server="spot-1", pool="spot", wid="sa-own", run_id="id")
    assert [line["to"] for line in found] == ["gone", "reclaimed", "live", "ended"]
    assert transitions.reclaimed_run(found, server="spot-1", pool="spot", wid="sa-own", run_id="id") is None


def _rotated_symlink_journal(tmp_path):
    alias = tmp_path / "configured"
    store = tmp_path / "storage"
    alias.mkdir()
    store.mkdir()
    target = store / "controller-history.jsonl"
    current = alias / "fleet-journal.jsonl"
    current.symlink_to(target)
    now = datetime(2026, 12, 2, 12, tzinfo=timezone.utc)
    # Completed reclaims are not carried into the next journal. Recovery
    # must find their actual rotated files, including the alias namespace
    # used by journals written before canonical apply locking.
    canonical = [
        {**line, "at": (now - timedelta(days=40)).isoformat(), "proof": "canonical"}
        for line in _witness("sa-own", "canonical-id")
    ]
    _write(target, canonical)
    legacy = [{**line, "proof": "legacy"} for line in _witness("sa-own", "legacy-id")]
    _write(alias / "fleet-journal.20261127T150000Z.jsonl", legacy)
    before = target.stat().st_ino
    adapter = journal.JsonlJournal(current)
    with adapter.reconciling():
        assert adapter.rotate(lambda lines: (), now=now) is None
        assert target.stat().st_ino != before
        assert current.is_symlink()
        assert adapter.lines() == ()
    [rotated] = store.glob("controller-history.*.jsonl")
    return alias, target, rotated


@pytest.mark.parametrize("run_id", ["canonical-id", "legacy-id"])
@pytest.mark.parametrize("missing_current", [False, True])
def test_symlink_rotation_preserves_canonical_and_legacy_controller_reclaim_evidence(
    tmp_path, monkeypatch, run_id, missing_current
):
    alias, target, _ = _rotated_symlink_journal(tmp_path)
    if missing_current:
        target.unlink()
    calls = _run_script(monkeypatch, alias)
    found = journal.controller_lines(HOST, server="spot-1", pool="spot", wid="sa-own", run_id=run_id)
    assert transitions.reclaimed_run(found, server="spot-1", pool="spot", wid="sa-own", run_id=run_id) == "i-gone"
    assert calls == [(HOST, {"server": "spot-1", "pool": "spot", "wid": "sa-own", "run_id": run_id})]
    assert next(line for line in found if line.get("run_id") == run_id)["proof"] == run_id.removesuffix("-id")
    if run_id == "canonical-id":
        _run_script(monkeypatch, alias, journal_path=target)
        direct = journal.controller_lines(HOST, server="spot-1", pool="spot", wid="sa-own", run_id=run_id)
        assert direct == tuple(line for line in found if line.get("proof") == "canonical")
        assert transitions.reclaimed_run(direct, server="spot-1", pool="spot", wid="sa-own", run_id=run_id) == "i-gone"


def test_controller_history_reads_a_physical_rotation_only_once_across_aliases(tmp_path, monkeypatch):
    alias, _, rotated = _rotated_symlink_journal(tmp_path)
    os.link(rotated, alias / "fleet-journal.20261202T120000Z.jsonl")
    _run_script(monkeypatch, alias)
    found = journal.controller_lines(HOST, server="spot-1", pool="spot", wid="sa-own", run_id="canonical-id")
    assert len([line for line in found if line.get("proof") == "canonical"]) == 2
    assert (
        transitions.reclaimed_run(found, server="spot-1", pool="spot", wid="sa-own", run_id="canonical-id") == "i-gone"
    )


@pytest.mark.parametrize("legacy_stamp", ["20261127T150000Z", "20261128T150000Z"])
def test_controller_history_merges_namespaces_in_chronological_order(tmp_path, monkeypatch, legacy_stamp):
    alias, target, rotated = _rotated_symlink_journal(tmp_path)
    rotated.unlink()
    # At equal timestamps, the old alias namespace predates canonical
    # rotation, even when its same-second suffix is numerically larger.
    _write(alias / f"fleet-journal.{legacy_stamp}-10.jsonl", _witness("sa-own", "id"))
    _write(
        target.with_name("controller-history.20261127T150000Z-2.jsonl"),
        [{**_witness("sa-own", "id")[-1], "to": "ended"}],
    )
    _run_script(monkeypatch, alias)
    found = journal.controller_lines(HOST, server="spot-1", pool="spot", wid="sa-own", run_id="id")
    states = [line["to"] for line in found if line.get("run_id") == "id"]
    assert states == (["reclaimed", "ended"] if legacy_stamp == "20261127T150000Z" else ["ended", "reclaimed"])
    expected = None if legacy_stamp == "20261127T150000Z" else "i-gone"
    assert transitions.reclaimed_run(found, server="spot-1", pool="spot", wid="sa-own", run_id="id") == expected


@pytest.mark.parametrize("wrong", ["server_id", "server", "pool", "wid", "run_id", "to"])
def test_another_runs_or_servers_event_is_not_a_reclaim_witness(wrong):
    lines = _witness("sa-own", "id")
    lines[-1][wrong] = "different"
    assert transitions.reclaimed_run(lines, server="spot-1", pool="spot", wid="sa-own", run_id="id") is None


def test_a_run_line_alone_does_not_invent_a_provider_reclaim():
    lines = _witness("sa-own", "id")
    assert transitions.reclaimed_run(lines[-1:], server="spot-1", pool="spot", wid="sa-own", run_id="id") is None


def test_deleted_server_status_reads_controller_rotations_without_polling_the_dead_host(world, tmp_path, monkeypatch):
    config, spot = _placed_on_a_spot_server(world)
    [record] = launchstamp.full_runs(world.wid)
    world.write(config, {}, [])
    monkeypatch.setenv(controller.HOST_ENV, HOST)
    remote = tmp_path / "controller"
    remote.mkdir()
    _write(remote / "fleet-journal.20261127T150000Z.jsonl", _witness(world.wid, record.run_id, sid=spot["id"]))
    _write(remote / "fleet-journal.jsonl", [])
    calls = _run_script(monkeypatch, remote)
    monkeypatch.setattr(main, "_archived_run", lambda *a, **k: nullcontext(None))
    result = world.invoke("status", "--json", record.run_id[:8])
    payload = json.loads(result.stdout)
    assert payload["state"] == "reclaimed", result.output
    assert payload["run_id"] == record.run_id
    assert HOST in payload["cause"]
    assert world.reads == [], "the deleted run's host must not be read"
    assert len(calls) == 1


def test_live_server_status_does_not_add_controller_ssh(world, monkeypatch):
    _placed_on_a_spot_server(world)
    [record] = launchstamp.full_runs(world.wid)
    monkeypatch.setenv(controller.HOST_ENV, HOST)
    monkeypatch.setattr(journal, "controller_lines", lambda *a, **k: pytest.fail("live status queried controller"))
    assert service.reclaimed("fleet-spot-1", wid=world.wid, run_id=record.run_id) is None


def test_no_configured_controller_keeps_the_legacy_path(world, monkeypatch):
    config, _ = _placed_on_a_spot_server(world)
    [record] = launchstamp.full_runs(world.wid)
    world.write(config, {}, [])
    monkeypatch.delenv(controller.HOST_ENV, raising=False)
    monkeypatch.setattr(journal, "controller_lines", lambda *a, **k: pytest.fail("unconfigured controller queried"))
    assert service.reclaimed("fleet-spot-1", wid=world.wid, run_id=record.run_id) is None


def test_transport_failure_is_unknown_with_warning_and_named_identity(world, monkeypatch):
    config, _ = _placed_on_a_spot_server(world)
    [record] = launchstamp.full_runs(world.wid)
    world.write(config, {}, [])
    monkeypatch.setenv(controller.HOST_ENV, HOST)

    def fail(*args, **kwargs):
        raise controller.ControllerError("SSH refused")

    monkeypatch.setattr(journal, "controller_lines", fail)
    # The archive has its own controller recovery; isolate journal failure here.
    monkeypatch.setattr(main, "_archived_run", lambda *a, **k: nullcontext(None))
    result = world.invoke("status", "--json", record.run_id)
    payload = json.loads(result.stdout)
    assert payload["state"] == "unknown", result.output
    assert payload["run_id"] == record.run_id
    assert "could not read controller reclaim evidence" in result.output
    assert "SSH refused" in result.output


@pytest.mark.parametrize("stdout,code", [("not json", 0), ("[]", 0), ('{"lines": [1]}', 0), ("", 1)])
def test_bad_reader_response_never_supplies_evidence(monkeypatch, stdout, code):
    monkeypatch.setattr(
        controller, "read_journal", lambda *a, **k: subprocess.CompletedProcess([], code, stdout, "unreadable")
    )
    with pytest.raises(controller.ControllerError):
        journal.controller_lines(HOST, server="spot-1", pool="spot", wid="sa-own", run_id="id")


def _server_only_witness(launched):
    line = _witness("sa-own", "id")[0]
    line["at"] = datetime.fromtimestamp(launched + 60, timezone.utc).isoformat()
    line["reading"]["created_at"] = datetime.fromtimestamp(launched - 60, timezone.utc).isoformat()
    return line


def test_legacy_server_witness_recovers_a_launch_without_inventing_run_liveness(world, tmp_path, monkeypatch):
    config, spot = _placed_on_a_spot_server(world)
    [record] = launchstamp.full_runs(world.wid)
    world.write(config, {}, [])
    monkeypatch.setenv(controller.HOST_ENV, HOST)
    remote = tmp_path / "controller"
    remote.mkdir()
    line = _server_only_witness(record.launched_at)
    line["server_id"] = spot["id"]
    _write(remote / "fleet-journal.jsonl", [line])
    _run_script(monkeypatch, remote)
    monkeypatch.setattr(main, "_archived_run", lambda *a, **k: nullcontext(None))
    answer = world.invoke("status", "--json", record.run_id)
    payload = json.loads(answer.stdout)
    assert payload["state"] == "reclaimed", answer.output
    assert payload["run_id"] == record.run_id and payload["outcome"] is None
    assert "completion before reclaim was not recorded" in payload["cause"]
    assert world.reads == []


@pytest.mark.parametrize(
    "problem", ["older-reclaim", "new-instance", "no-created", "no-timezone", "ambiguous", "ended", "linked-elsewhere"]
)
def test_temporal_server_witness_refuses_unproven_instance_or_run_timing(problem):
    launched = 1_800_000_000.0
    witness = _server_only_witness(launched)
    lines = [witness]
    if problem == "older-reclaim":
        witness["at"] = datetime.fromtimestamp(launched - 1, timezone.utc).isoformat()
    elif problem == "new-instance":
        witness["reading"]["created_at"] = datetime.fromtimestamp(launched + 1, timezone.utc).isoformat()
    elif problem == "no-created":
        witness["reading"].pop("created_at")
    elif problem == "no-timezone":
        witness["at"] = "2027-01-15T08:01:00"
    elif problem == "ambiguous":
        lines.append({**deepcopy(witness), "server_id": "another-instance"})
    elif problem == "linked-elsewhere":
        lines.append({**_witness("sa-own", "id")[-1], "to": "live", "server_id": "another-instance"})
    else:
        lines.append({**_witness("sa-own", "id")[-1], "to": "ended"})
    assert (
        transitions.reclaimed_after_launch(
            lines, server="spot-1", pool="spot", wid="sa-own", run_id="id", launched_at=launched
        )
        is None
    )
