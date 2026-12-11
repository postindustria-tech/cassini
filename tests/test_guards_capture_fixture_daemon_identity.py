"""cassini-r58o: tests/data/qay8_write_side.json may hold ONLY real daemon
replies -- the module docstring at the top of tests/capture.py is explicit
that a hand-written fixture "can never disagree with its author," and the
whole point of recording (never typing) it is that its author cannot lie to
it, even by accident.

Git history shows that rule was broken once. Commit 0379d80 (cassini-ockg)
added CASSINI_EXPECTED_DAEMON=<verified_daemon().name> to start_run()'s
supervisor-launch argv, and the fixture was updated with a 2-line hand-edit --
not a re-recording -- inserting the LITERAL value
"cassini-test-daemon" (tests/conftest.py's REPLAY_STUB_DAEMON_NAME, what every
non-capture/tui/network test's verified_daemon() stub answers). That is not a
value any real dind daemon would organically produce for its own `docker info
--format {{.Name}}` (the isolated daemon's default hostname is the kernel's
own choice, a 12-character hex container id; a real production box's name is
whatever an operator called it, but landing on the exact string this repo's
OWN test stub uses is not a plausible coincidence). It happened because
writing the two lines by hand was faster than starting a dind session, and it
went unnoticed because the replay test at the time did not compare that field
at all.

cassini-r58o closed the actual gap (tests/test_write_side_queries.py now
normalises CASSINI_EXPECTED_DAEMON the same way it already normalised
cassini.expires-at, and the fixture was genuinely re-recorded). This guard
pins the fixture itself against the specific disease that produced the need
for that fix: if REPLAY_STUB_DAEMON_NAME ever appears again as a
CASSINI_EXPECTED_DAEMON value in the committed fixture, that is the same
tell -- someone copied the replay stub's answer into a file that is supposed
to hold nothing but what a real daemon said.

## Why this is not a regex guard

The check below is an exact-value comparison against one well-known constant,
over a well-defined `KEY=VALUE` argv token -- not a pattern matched against
free text, so there is no "narrower than intended" regex to slip past the way
`tests/test_guards_capture_daemon_ownership.py`'s label matching can. The
boundary case that matters here is the opposite direction: a value that merely
CONTAINS the stub name as a substring (e.g. a real daemon an operator
genuinely named "my-cassini-test-daemon-2") must NOT be flagged, or the guard
would reject legitimate recordings. `test_a_value_containing_but_not_equal_to_
the_stub_name_is_not_flagged` is that boundary meta-test.
"""

from __future__ import annotations

import json
from pathlib import Path

from tests.conftest import REPLAY_STUB_DAEMON_NAME

FIXTURE = Path(__file__).resolve().parent / "data" / "qay8_write_side.json"
_PREFIX = "CASSINI_EXPECTED_DAEMON="


def fabricated_daemon_identities(recording: dict) -> list[tuple[str, str]]:
    """(driver, argv) pairs whose CASSINI_EXPECTED_DAEMON value IS the replay
    stub's own literal -- the specific, checkable symptom of a hand-typed
    fixture value rather than a recorded one.

    Exact equality only: a value that merely contains the stub name as a
    substring is a real (if confusingly named) daemon identity, not evidence
    of the disease -- see the module docstring's boundary case.
    """
    hits: list[tuple[str, str]] = []
    for call in recording.get("calls", []):
        for arg in call.get("argv", []):
            if isinstance(arg, str) and arg.startswith(_PREFIX):
                value = arg[len(_PREFIX) :]
                if value == REPLAY_STUB_DAEMON_NAME:
                    hits.append((call.get("driver", "?"), arg))
    return hits


def test_the_shipped_fixture_carries_no_fabricated_daemon_identity() -> None:
    """THE GUARD. The committed recording must hold real daemon replies only."""
    recording = json.loads(FIXTURE.read_text())
    hits = fabricated_daemon_identities(recording)
    assert not hits, (
        f"tests/data/qay8_write_side.json carries CASSINI_EXPECTED_DAEMON="
        f"{REPLAY_STUB_DAEMON_NAME!r} (found via: {hits}) -- this is the exact "
        "value tests/conftest.py's own replay stub answers, not something a real "
        "daemon would organically produce. This is the cassini-r58o disease: a "
        "hand-typed value in a file that must hold nothing but real daemon "
        "replies. Fix it with a genuine `python tests/capture.py --write-side` "
        "re-recording, never a hand-edit."
    )


def test_a_fabricated_value_is_caught() -> None:
    """Negative meta-test: a hand-typed literal, in an otherwise-shaped recording."""
    poisoned = {
        "calls": [
            {
                "driver": "start_run",
                "argv": ["run", "-d", "-e", f"{_PREFIX}{REPLAY_STUB_DAEMON_NAME}", "cassini-supervisor"],
            }
        ]
    }
    hits = fabricated_daemon_identities(poisoned)
    assert hits == [("start_run", f"{_PREFIX}{REPLAY_STUB_DAEMON_NAME}")]


def test_a_real_recorded_value_is_not_flagged() -> None:
    """Positive meta-test: a real isolated-daemon container id passes clean."""
    real = {
        "calls": [
            {
                "driver": "start_run",
                "argv": ["run", "-d", "-e", f"{_PREFIX}670f6bdb20ad", "sha256:deadbeef"],
            }
        ]
    }
    assert fabricated_daemon_identities(real) == []


def test_a_value_containing_but_not_equal_to_the_stub_name_is_not_flagged() -> None:
    """Boundary meta-test: substring containment is not equality.

    A real daemon an operator genuinely named "my-cassini-test-daemon-2" must
    not be mistaken for the fabricated literal -- only an EXACT match is the
    disease's own tell. Guards against a tighter-than-intended future edit
    (e.g. swapping `==` for `in`) silently rejecting legitimate recordings.
    """
    almost = {
        "calls": [
            {
                "driver": "start_run",
                "argv": ["run", "-d", "-e", f"{_PREFIX}my-{REPLAY_STUB_DAEMON_NAME}-2", "sha256:deadbeef"],
            }
        ]
    }
    assert fabricated_daemon_identities(almost) == []
