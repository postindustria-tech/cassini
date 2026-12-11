"""The poll's own container count must describe the rows the poll returned.

cassini-ou2. POLL_CMD opens with `count=$(docker ps -aq | wc -l)` so that a
reader can tell "the box was quiet" from "half the box was dropped by a
template error" -- the failure mode cassini already shipped once, where a bad
`--format` field silently lost 17 of 33 containers while every surviving row
looked correct.

That guard only works if the count and the rows describe THE SAME set. They do
not: POLL_CMD runs `docker ps -aq` twice, once for the count and once to feed
`docker inspect`, so any container created or removed between the two makes the
header disagree with the body -- on a shared box carrying other tenants, which
is exactly what worker-a-vm and worker-vm are in normal use.

The race is made deterministic here by a fake `docker` on PATH that answers the
two enumerations differently, and by running the REAL POLL_CMD string through a
shell rather than a paraphrase of it. A test that tried to win the race by
creating containers concurrently would be the same coin flip it is meant to
catch.
"""

from __future__ import annotations

import os

import pytest

from cassini import state
from tests import capture

# fakedocker, not capture (cassini-i9ec): every test below either calls
# state._parse() directly or shells out to a FAKE `docker` this file writes
# to tmp_path and puts first on PATH -- see _fake_docker below and the module
# docstring above. No real/shared daemon is ever reached, so `capture`
# excluding this file from the fast batch was a marker-association mistake,
# not a genuine cost -- and the exact mistake that let the mutation this
# guard exists to catch (cassini-ou2/cassini-zn0's "MORE rows than claimed"
# direction) pass `make quality-fast` silently.
pytestmark = pytest.mark.fakedocker


def _fake_docker(tmp_path, first: list[str], later: list[str]) -> dict[str, str]:
    """A `docker` whose container set CHANGES between the poll's two listings.

    Everything else it answers is deliberately boring: the point under test is
    the census, so inspect returns well-formed rows for whatever ids it is
    handed and every other subcommand is silent.
    """
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "ps" ] && [ "$2" = "-aq" ]; then\n'
        '  n=$(cat "$CENSUS_CALLS" 2>/dev/null || echo 0); echo $((n+1)) > "$CENSUS_CALLS"\n'
        '  if [ "$n" = "0" ]; then printf "%s\\n" ' + " ".join(f'"{i}"' for i in first) + "\n"
        '  else printf "%s\\n" ' + " ".join(f'"{i}"' for i in later) + "\n"
        "  fi\n"
        "  exit 0\n"
        "fi\n"
        'if [ "$1" = "info" ]; then echo "2026-08-19T09:00:00.000000000Z"; exit 0; fi\n'
        'if [ "$1" = "inspect" ]; then\n'
        '  for a in "$@"; do\n'
        '    case "$a" in inspect|--format|*"{{"*) continue;; esac\n'
        '    printf "%s\\ttrue\\t2026-08-19T08:00:00Z\\t0\\t{}\\t\\t0001-01-01T00:00:00Z\\n" "$a"\n'
        "  done\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n"
    )
    fake.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    env["CENSUS_CALLS"] = str(tmp_path / "calls")
    return env


def _run_poll(env) -> str:
    done = capture.poll(env)
    return done.stdout


def _claimed(out: str) -> int:
    head = out.lstrip().partition("\n")[0]
    assert head.startswith("count="), f"the poll did not lead with its own census: {head!r}"
    return int(head[len("count=") :].strip())


class TestTheHeaderCountDescribesTheRowsReturned:
    def test_a_container_appearing_mid_poll_does_not_inflate_the_row_count(self, tmp_path):
        """The observed failure, made repeatable.

        cassini-zn0 recorded `count=19 vs 20 rows parsed` on a box carrying
        other sessions' leftovers. One extra container between the two listings
        is all it takes, and the reading is then internally inconsistent while
        every row in it is perfectly correct.
        """
        ids = [f"c{i:011d}" for i in range(19)]
        env = _fake_docker(tmp_path, ids, [*ids, "cNEWCOMER01"])
        out = _run_poll(env)
        reading = state._parse(out)
        obs = reading.observations
        assert _claimed(out) == len(obs), (
            f"the poll claimed {_claimed(out)} containers and returned {len(obs)} rows -- the "
            "header and the body enumerated the box separately"
        )

    def test_a_container_vanishing_mid_poll_does_not_deflate_the_row_count(self, tmp_path):
        """The same race the other way, and the more dangerous direction.

        Under-reporting trips POLL_CMD's own "the rest were dropped" warning,
        so a perfectly healthy poll accuses the daemon of losing containers --
        training the reader to ignore the one alarm that exists for a real
        half-a-box reply.
        """
        ids = [f"c{i:011d}" for i in range(19)]
        env = _fake_docker(tmp_path, ids, ids[:-1])
        out = _run_poll(env)
        reading = state._parse(out)
        obs = reading.observations
        assert _claimed(out) == len(obs), f"the poll claimed {_claimed(out)} containers and returned {len(obs)} rows"

    def test_a_steady_box_still_agrees_with_itself(self, tmp_path):
        """The negative case: without it, a fix that always reported zero rows
        and zero claimed would pass both tests above."""
        ids = [f"c{i:011d}" for i in range(19)]
        env = _fake_docker(tmp_path, ids, ids)
        out = _run_poll(env)
        reading = state._parse(out)
        obs = reading.observations
        assert _claimed(out) == 19
        assert len(obs) == 19, f"a steady box lost rows: {len(obs)}"


class TestTheCountIsCorrectAtTheEdges:
    def test_an_empty_box_claims_zero_not_one(self, tmp_path):
        """The trap the review caught before it shipped.

        An empty container set is the EMPTY STRING, and `echo "" | wc -l`
        answers 1 -- so the obvious spelling of "count the ids I captured" makes
        a quiet machine claim one phantom container and fire the drop warning
        forever. `grep -c .` counts non-empty lines and answers 0.
        """
        env = _fake_docker(tmp_path, [], [])
        out = _run_poll(env)
        reading = state._parse(out)
        obs = reading.observations
        assert _claimed(out) == 0, "an empty box claimed a container it does not have"
        assert len(obs) == 0

    def test_a_single_container_box_claims_one(self, tmp_path):
        """Guards the guard above: a fix that always answered 0 would pass it."""
        env = _fake_docker(tmp_path, ["c00000000001"], ["c00000000001"])
        out = _run_poll(env)
        reading = state._parse(out)
        obs = reading.observations
        assert _claimed(out) == 1
        assert len(obs) == 1


class TestTheMismatchWarningSpeaksInBothDirections:
    def test_it_warns_when_rows_are_missing(self, capsys):
        state._parse("count=3\n2026-08-19T09:00:00Z\n---\nc1\ttrue\t\t0\t{}\n")
        assert "1 of 3 containers" in capsys.readouterr().err

    def test_it_warns_when_there_are_MORE_rows_than_claimed(self, capsys):
        """The direction that was silent.

        cassini-zn0 observed exactly this shape live (count=19, 20 rows) and the
        old guard's `len(obs) < claimed` said nothing about it. After the
        single-enumeration fix an inflation cannot come from a race, so if it
        ever appears it means a row was built out of something that is not a
        container -- which is the last thing that should be silent.
        """
        rows = "".join(f"c{i}\ttrue\t\t0\t{{}}\n" for i in range(3))
        state._parse(f"count=2\n2026-08-19T09:00:00Z\n---\n{rows}")
        err = capsys.readouterr().err
        assert "MORE rows than the box claimed" in err, f"an inflated count passed in silence: {err!r}"

    def test_it_stays_quiet_when_the_poll_agrees_with_itself(self, capsys):
        rows = "".join(f"c{i}\ttrue\t\t0\t{{}}\n" for i in range(2))
        state._parse(f"count=2\n2026-08-19T09:00:00Z\n---\n{rows}")
        assert capsys.readouterr().err == "", "a self-consistent poll produced a warning"
