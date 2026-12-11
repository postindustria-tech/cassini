"""A fleet test fails when its box is sent anything but the whole slot script (cassini-2i57.8).

It fails even where the code under test catches the refusal.

tests/fleet_box.py's FakeBoxes stands in for the transport `cassini run`
reserves its run slot over (cassini/boxslots.py), and raises on anything
but cassini/slots.py piped in whole. boxslots catches every exception its
transport raises, as it must for a real ssh failure, and `cassini run`
goes ahead unreserved, so a broken pipe of the slot script passed every
placement, routing and deletion-safety test (the review's TQ-05). Each
refusal is now recorded as well, and tests/conftest.py's
`_fake_boxes_keep_their_contract` fails the test at teardown.

Each test below runs a small pytest session in a child process with that
fixture, as tests/test_guards_fleet_tests_never_read_home_credentials.py
does for the home-read guard: one test per thing the box may and may not be
sent, each catching the refusal the way the code under test does.

    the whole script?                           the test passes
    the script short of its last line?          the run goes ahead unreserved, and the test fails
    a command that is not the script?           the test fails, naming the command
    the script with no machine named?           the test fails, naming the pinned host it would reach

The last row is cassini-2i57.10's: a script sent with no machine named runs
on whatever REMOTE_TEST_HOST says at that moment, which is how a reservation
reached the chosen box while main's `_asking` rewrote the process's host
around the call.
"""

from __future__ import annotations

from pathlib import Path

from tests.test_guards_fleet_tests_never_read_home_credentials import _session

_CONFTEST = """\
from tests.conftest import _fake_boxes_keep_their_contract  # noqa: F401
"""

_SENT = """\
import pytest

from cassini import boxslots, model, runtime, slots
from tests.fleet_box import SLOTS_SOURCE, FakeBoxes


@pytest.fixture
def boxes(tmp_path, monkeypatch):
    monkeypatch.setenv(runtime.HOST_ENV, "fleet-probe-1")
    made = FakeBoxes(tmp_path)
    monkeypatch.setattr(runtime, "run_slot_script", made.run_slot_script)
    return made


def _reserve():
    # What `cassini run` does with the box's answer: a script that did not
    # answer as slots.py does lets the run go ahead unreserved.
    try:
        return boxslots.reserve(model.run_root(), "run-1", host="fleet-probe-1", limit=1, count=5)
    except boxslots.SlotScriptFailed:
        return None


def test_the_whole_script(boxes):
    assert _reserve() is not None
    assert boxes.reservations("fleet-probe-1") == {0: "run-1"}


def test_the_script_short_of_its_last_line(boxes, tmp_path, monkeypatch):
    cut = tmp_path / "slots.py"
    cut.write_text(SLOTS_SOURCE.rstrip("\\n").rsplit("\\n", 1)[0] + "\\n")
    monkeypatch.setattr(slots, "__file__", str(cut))
    assert _reserve() is None


def test_a_command_that_is_not_the_script(boxes):
    try:
        boxes.run_remote("docker ps", check=False)
    except AssertionError:
        pass


def test_the_script_with_no_machine_named(boxes):
    # What a transport that read the pinned host would send.
    try:
        boxes.run_remote("python3 - list " + model.run_root(), input=SLOTS_SOURCE, check=False, pin_docker=False)
    except AssertionError:
        pass
"""


def test_only_the_whole_slot_script_lets_a_fleet_test_pass(tmp_path: Path):
    outcomes = _session(tmp_path, _SENT, conftest=_CONFTEST)

    assert set(outcomes) == {
        "test_the_whole_script",
        "test_the_script_short_of_its_last_line",
        "test_a_command_that_is_not_the_script",
        "test_the_script_with_no_machine_named",
    }, outcomes
    assert outcomes["test_the_whole_script"] == "passed"
    short = outcomes["test_the_script_short_of_its_last_line"]
    assert short != "passed", "a script piped short passed its test"
    assert "piped in whole" in short, short
    other = outcomes["test_a_command_that_is_not_the_script"]
    assert other != "passed", "a command other than the script reached the box and its test passed"
    assert "only the slot script" in other and "docker ps" in other, other
    unnamed = outcomes["test_the_script_with_no_machine_named"]
    assert unnamed != "passed", "a slot script with no machine named reached the box and its test passed"
    assert "names its machine" in unnamed and "fleet-probe-1" in unnamed, unnamed
