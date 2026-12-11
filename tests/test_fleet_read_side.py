"""One machine's bad reading never costs the fleet its reading (cassini-2i57.5).

`ports.MachineProbe.observe` promises never to raise: a machine it cannot
read is an incomplete reading, which the domain never places a run on and
never calls idle. The fleet reads every machine in parallel, so a probe that
broke the promise used to throw away every other machine's reading too:
`cassini fleet status`, `cassini run`'s placement and the cron reconcile all
failed for that pass because of one machine (the review's PP-02). The
configuration file has the same promise to keep: one that cannot be read is
an invalid configuration, said in one line, never a traceback (PP-04).

The CLI tests drive the real commands against a `CASSINI_FLEET_FAKE` world
whose machine says `raises`: its probe raises OSError, as a fork that fails
with EAGAIN does. The probe tests run the real `CassiniProbe` with a
stand-in for the Python it starts, a shell script that prints what a broken
child prints.

The questions, and the tests that answer them:

    one machine's probe raises?                fleet status exits 0, that machine incomplete naming it
    and cassini run?                           placed on another machine
    the child cannot start, prints `[]`,
    prints bytes that are not UTF-8, or a
    memory figure that is not a number?        an incomplete reading, never a raise
    fleet.toml cannot be read?                 exit 2, "cannot be read", no traceback
"""

from __future__ import annotations

import json
import os
import stat
import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from cassini import main
from cassini.fleet import inventory
from cassini.fleet.domain import Kind, Machine
from cassini.fleet.probe import CassiniProbe
from tests.fleet_world import IDLE, busy, top_once
from tests.test_fleet_placement import PERMANENT, TWO_MORE, cassini_run  # noqa: F401

# What the fake world's probe raises for a machine that says `raises`.
FORK_FAILED = "[Errno 35] Resource temporarily unavailable: fork"


def _status(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config: str, machines: dict):
    cfg = tmp_path / "fleet.toml"
    cfg.write_text(config)
    world = tmp_path / "world.json"
    world.write_text(json.dumps({"machines": machines}))
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    monkeypatch.setenv("CASSINI_FLEET_FAKE", str(world))
    return CliRunner().invoke(main.app, ["fleet", "status", "--json"])


# --- a probe that raises ---------------------------------------------------------


def test_a_probe_that_raises_reads_that_machine_incomplete_and_every_other_machine_as_it_is(tmp_path, monkeypatch):
    result = _status(
        tmp_path,
        monkeypatch,
        PERMANENT + TWO_MORE,
        {
            "worker-a-vm": {"raises": FORK_FAILED},
            "worker-vm": busy(1),
            "example-c-vm": IDLE,
            "example-d-vm": IDLE,
        },
    )

    assert result.exit_code == 0, result.output
    machines = {m["name"]: m for m in json.loads(result.stdout)["machines"]}
    broken = machines["worker-a-vm"]
    assert broken["state"] == "unreachable" and broken["free_slots"] == 0, broken
    assert "OSError" in broken["error"] and FORK_FAILED in broken["error"], broken
    assert {name: m["state"] for name, m in machines.items() if name != "worker-a-vm"} == {
        "worker-vm": "full",
        "example-c-vm": "idle",
        "example-d-vm": "idle",
    }


def test_a_run_is_placed_on_another_machine_when_one_machines_probe_raises(cassini_run):  # noqa: F811
    """worker-a-vm has the most slots and would be chosen on a reading;
    its probe raises instead, so the run goes to the next machine with room."""
    invoke, seen = cassini_run
    result = invoke(
        PERMANENT + TWO_MORE,
        {
            "worker-a-vm": {"raises": FORK_FAILED},
            "worker-vm": busy(1),
            "example-c-vm": IDLE,
            "example-d-vm": busy(2),
        },
    )

    assert result.exit_code == 0, result.output
    assert seen["is_live"] == seen["sync"] == seen["launch"] == "example-c-vm", seen


def test_a_probe_that_returns_something_other_than_a_reading_reads_that_machine_incomplete():
    """The port promises an Observation; a probe that breaks the promise
    by returning None reads its machine incomplete, never crashes the look
    on `observation.complete`."""

    class _ReturnsNone:
        def observe(self, machine):
            return None

    reading = inventory.observe(_ReturnsNone(), _MACHINE)

    assert not reading.complete
    assert reading.error is not None and "NoneType" in reading.error, reading


# --- the real probe never raises -------------------------------------------------

_MACHINE = Machine(name="worker-a-vm", kind=Kind.PERMANENT, ssh_alias="worker-a-vm", max_runs=3)


def _child_printing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload: bytes) -> None:
    """Make the Python the probe starts a script that prints `payload` and
    exits 0, whatever arguments it is given."""
    out = tmp_path / "payload"
    out.write_bytes(payload)
    script = tmp_path / "python"
    script.write_text(f"#!/bin/sh\ncat '{out}'\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(sys, "executable", str(script))


def test_a_child_that_cannot_start_is_an_incomplete_reading(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "executable", str(tmp_path / "no-such-python"))

    reading = CassiniProbe(timeout_s=30).observe(_MACHINE)

    assert not reading.complete
    assert reading.error is not None and "FileNotFoundError" in reading.error, reading


@pytest.mark.parametrize(
    "payload, said",
    [
        (b"[]", "not a JSON object"),
        (b"\xff\xfe not text \x80", "not UTF-8"),
        (json.dumps(top_once(total="n/a")).encode(), "mem_total_gb"),  # type: ignore[arg-type]
        (json.dumps({**top_once(), "host": ["not", "an", "object"]}).encode(), "host"),
        # cassini-2i57.62: a number of more digits than Python's int() takes
        # (4300 by default) is a ValueError from the JSON parser, not a
        # JSONDecodeError, and it must read the machine incomplete too.
        (
            json.dumps({**top_once(("run", "idle")), "ts": "HUGE"}).replace('"HUGE"', "9" * 5000).encode(),
            "unparseable reading",
        ),
    ],
    ids=["a-list", "not-utf-8", "memory-not-a-number", "host-not-an-object", "a-number-too-long-to-parse"],
)
def test_a_reading_the_parser_cannot_use_is_incomplete_never_a_raise(tmp_path, monkeypatch, payload, said):
    _child_printing(tmp_path, monkeypatch, payload)

    reading = CassiniProbe(timeout_s=30).observe(_MACHINE)

    assert not reading.complete
    assert reading.error is not None and said in reading.error, reading
    assert not reading.runs


def test_the_stand_in_child_is_read_like_the_real_one(tmp_path, monkeypatch):
    """Negative: the same stand-in printing a whole reading is a complete
    one, so the cases above are refused for their payload alone.

    cassini-2i57.25: a whole reading includes the machine's run slots, which
    the probe lists on its box through cassini/slots.py piped to `python3
    -`, so the machine is this one (CASSINI_LOCAL=1) and its run root a
    directory of the test's; a listing that fails is an incomplete reading."""
    monkeypatch.setenv("CASSINI_LOCAL", "1")
    monkeypatch.setenv("REMOTE_TEST_HOST", _MACHINE.ssh_alias)
    monkeypatch.setenv("REMOTE_TEST_BASE", str(tmp_path / "box"))
    _child_printing(tmp_path, monkeypatch, json.dumps(top_once(("run", "testing", "sa-1"))).encode())

    reading = CassiniProbe(timeout_s=30).observe(_MACHINE)

    assert reading.complete, reading
    assert [run.id for run in reading.runs] == ["sa-1"] and reading.mem_total_gb == 196.0


# --- a configuration that cannot be read ----------------------------------------


def _unreadable(tmp_path: Path, how: str, restore) -> Path:
    """A fleet.toml that cannot be read, `how`: mode 000, not UTF-8, or in a
    directory that cannot be searched (Path.is_file() answers False for it
    on Python 3.14, which read as "no fleet configured")."""
    folder = tmp_path / "locked" if how == "directory-000" else tmp_path
    folder.mkdir(exist_ok=True)
    cfg = folder / "fleet.toml"
    cfg.write_text(PERMANENT)
    if how == "mode-000":
        restore(cfg)
        cfg.chmod(0)
    elif how == "directory-000":
        restore(folder)
        folder.chmod(0)
    else:
        cfg.write_bytes(b'[[machine]]\nname = "example-\xff-vm"\nmax_runs = 1\n')
    return cfg


@pytest.fixture
def restore_mode():
    paths: list[Path] = []
    yield paths.append
    for path in paths:
        path.chmod(0o700 if path.is_dir() else 0o600)


_UNREADABLE = ["mode-000", "not-utf-8", "directory-000"]


@pytest.mark.parametrize("how", _UNREADABLE)
def test_fleet_status_on_a_configuration_that_cannot_be_read_exits_2_naming_it(
    tmp_path, monkeypatch, how, restore_mode
):
    if how.endswith("000") and os.geteuid() == 0:
        pytest.fail("mode 000 does not stop root from reading: run the suite as a normal user")
    cfg = _unreadable(tmp_path, how, restore_mode)
    world = tmp_path / "world.json"
    world.write_text('{"machines": {}}')
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))
    monkeypatch.setenv("CASSINI_FLEET_FAKE", str(world))

    result = CliRunner().invoke(main.app, ["fleet", "status"])

    assert result.exit_code == 2, result.output
    assert isinstance(result.exception, SystemExit), result.exception
    assert "cannot be read" in result.output and str(cfg) in result.output, result.output
    assert "Traceback" not in result.output


@pytest.mark.parametrize("how", _UNREADABLE)
def test_cassini_run_on_a_configuration_that_cannot_be_read_exits_2_and_launches_nothing(
    cassini_run,  # noqa: F811
    tmp_path,
    monkeypatch,
    how,
    restore_mode,
):
    invoke, seen = cassini_run
    cfg = _unreadable(tmp_path, how, restore_mode)
    # The fixture names tmp_path/fleet.toml; the locked directory's file is elsewhere.
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(cfg))

    result = invoke(None, {"worker-a-vm": IDLE, "worker-vm": IDLE})

    assert result.exit_code == 2, result.output
    assert "invalid fleet configuration" in result.output and "cannot be read" in result.output, result.output
    assert "Traceback" not in result.output
    assert "launch" not in seen and "sync" not in seen, seen
