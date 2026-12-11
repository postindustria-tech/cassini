"""Re-run the real command against the real daemon, and fail when reality moves.

This is the half of cassini-qay.1 that no committed file can do. The captured
fixture makes offline tests fast and honest; this makes them STAY honest. A
capture recorded in August is a photograph — it cannot notice that Docker changed
in October, that a `--format` field started erroring, or that a `--filter`
stopped matching. Only re-issuing the command can.

## Why this asserts SHAPE and not bytes

Measured for cassini-qay.1: two recordings of the SAME world one second apart
differ in 35 of 134 lines. `docker info {{.SystemTime}}` moves, and every
`---STATS---` CPU/MEM value moves; the inspect rows are byte-identical. A
byte-diff against a committed file is therefore impossible, and normalising the
committed file to make one possible would be CONSTRUCTION — the one thing this
task's invariant forbids. So nothing here is normalised and nothing is written:
these are assertions about a live reply.

## Against the REAL daemon, over a world it guarantees

Runs against this machine's own daemon — not the isolated one the fixture is
recorded in — because the question is whether THIS docker still behaves, and a
pinned dind image could only ever report on itself.

But it does not trust the machine to be interesting. Measured against a genuinely
empty daemon, `POLL_CMD` returns `count=0` and no rows, which made the first
version of this file fail on any clean CI machine, and made two other assertions
pass VACUOUSLY — green over nothing at all, which is the disease this epic is
named for.

Worse, the flagship defect only errors for containers WITHOUT a healthcheck. On a
machine where everything happened to have one, the mutation would sail through.
Whether this file catches its own motivating bug would have been decided by
whatever the developer left running.

So it builds two containers of its own — one with a healthcheck and one without —
asserts over a world it knows the shape of, and removes them in a finally. Two
containers, well under a second, and the assertions stop depending on luck.
"""

from __future__ import annotations

import json
import os
import re
import uuid
from collections.abc import Iterator

import pytest

from cassini import labels as lbl
from cassini import state
from tests import capture

pytestmark = pytest.mark.capture

RFC3339 = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z?$")
SHORT_ID = re.compile(r"^[0-9a-f]{12}$")


def _daemon_available() -> bool:
    return bool(capture.daemon_name())


requires_daemon = pytest.mark.skipif(not _daemon_available(), reason="no local Docker daemon")


@pytest.fixture(scope="module")
def live() -> Iterator[tuple[str, str, set[str]]]:
    """POLL_CMD against this machine's daemon, over a world we guarantee.

    Returns (stdout, stderr, the ids we built).

    ABSENCE of a daemon skips; the WRONG daemon fails. That asymmetry is
    deliberate — a machine with no Docker legitimately cannot run this, but a
    machine that would answer from the production box must never be allowed to
    quietly proceed. `require_local_daemon` runs BEFORE anything is created and
    again before teardown.

    The pair is not decorative. `{{if .State.Health}}` errors ONLY for a
    container that declares no healthcheck, so the no-healthcheck one is what
    makes this file able to fail on its own motivating defect; the healthcheck
    one keeps the health column from being uniformly empty, which is how a
    closed-domain check earns its keep.
    """
    capture.require_local_daemon()
    session = uuid.uuid4().hex[:8]
    names = [f"cassini-fresh-{session}-plain", f"cassini-fresh-{session}-hc"]
    env = dict(os.environ)
    env.pop("DOCKER_CONTEXT", None)
    env.pop("DOCKER_HOST", None)
    built: set[str] = set()
    try:
        built.add(
            capture._docker(
                "run",
                "-d",
                "--name",
                names[0],
                "--label",
                f"{capture.CAPTURE_LABEL}={session}",
                # WHO made it, so a killed run's residue is provably abandoned
                # rather than merely old (cassini-0sy). These live on the REAL
                # local daemon with only a test-local `finally` to remove them,
                # and this file's own census test is what counts whatever is
                # left behind.
                "--label",
                f"{capture.CAPTURE_PID_LABEL}={os.getpid()}",
                "alpine",
                "sleep",
                "120",
            ).strip()[:12]
        )
        built.add(
            capture._docker(
                "run",
                "-d",
                "--name",
                names[1],
                "--label",
                f"{capture.CAPTURE_LABEL}={session}",
                # WHO made it, so a killed run's residue is provably abandoned
                # rather than merely old (cassini-0sy). These live on the REAL
                # local daemon with only a test-local `finally` to remove them,
                # and this file's own census test is what counts whatever is
                # left behind.
                "--label",
                f"{capture.CAPTURE_PID_LABEL}={os.getpid()}",
                "--health-cmd",
                "true",
                "--health-interval=1s",
                "--health-retries=1",
                "alpine",
                "sleep",
                "120",
            ).strip()[:12]
        )
        done = capture.poll(env)
        yield done.stdout, done.stderr, built
    finally:
        # Guarded again: teardown is the half that destroys, and a `docker rm`
        # aimed at the box is the case worth being paranoid about. `docker rm`
        # takes no --filter, so the ids are removed by name.
        capture.require_local_daemon()
        capture._docker("rm", "-f", "-v", *names, check=False)


def _rows(payload: str) -> list[list[str]]:
    body = payload.partition("---\n")[2].partition("---STATS---")[0]
    return [line.split("\t") for line in body.splitlines() if line.strip()]


@requires_daemon
def test_the_poll_command_still_runs_clean(live: tuple[str, str, set[str]]) -> None:
    """No stderr at all.

    THE regression this file exists for. `{{if .State.Health}}` errored for every
    container without a healthcheck, docker printed those to stderr and carried
    on, and the reply was quietly half a box while every row in it looked
    perfectly correct. Reintroducing that defect leaves all 574 offline tests
    green — verified by mutation — and fails this one line.
    """
    _, err, _built = live
    assert err.strip() == "", f"docker wrote to stderr; the poll is silently partial:\n{err}"


@requires_daemon
def test_every_container_the_daemon_claims_is_actually_parsed(live: tuple[str, str, set[str]]) -> None:
    """`count=` comes from the source, not from the rows we received.

    Completeness cannot be judged from the rows you got. The count is taken
    before anything can drop one, which is the only way a partial reply is
    detectable at all.
    """
    out, _, built = live
    claimed = int(out.splitlines()[0].removeprefix("count="))
    assert len(_rows(out)) == claimed, "the poll lost containers between the daemon and the parser"


@requires_daemon
def test_every_row_has_the_shape_the_parser_expects(live: tuple[str, str, set[str]]) -> None:
    """Ten fields, and each one parses as its type.

    A field that moves, is dropped, or changes format breaks this. The suite's
    own fixtures disagree about this number — 2, 3, 4, 5, 6 and 7-field rows all
    appear for commands that emit 7 — which is exactly why the real command has
    to be the arbiter.

    The last three (cassini-i8uj) are the role, run id and workdir labels the
    poll's RECORDS section selects exited supervisors by. Each is the label's
    own value or empty, never docker's `<no value>` for a missing key, and they
    must agree with the Labels JSON in field five.
    """
    out, _, built = live
    rows = _rows(out)
    ours = [row for row in rows if row and row[0] in built]
    assert len(ours) == len(built), (
        f"the poll did not return the {len(built)} containers this test built; "
        f"it cannot judge shape over a world it cannot see"
    )
    for row in rows:
        assert len(row) == 10, f"expected 10 fields, got {len(row)}: {row}"
        cid, running, started, code, blob, _health, finished, role, run_id, workdir = row
        assert SHORT_ID.match(cid), f"id is not 12 hex chars: {cid!r}"
        assert running in {"true", "false"}, f"running is not a bool: {running!r}"
        assert RFC3339.match(started), f"StartedAt is not RFC3339: {started!r}"
        assert code.lstrip("-").isdigit(), f"ExitCode is not an int: {code!r}"
        lbls = json.loads(blob)
        assert isinstance(lbls, dict), "Labels is not a JSON object"
        assert RFC3339.match(finished), f"FinishedAt is not RFC3339: {finished!r}"
        for key, value in ((lbl.ROLE, role), (lbl.RUN_ID, run_id), (lbl.WORKDIR, workdir)):
            assert value == (lbls.get(key) or ""), f"the {key} column reads {value!r}, its label {lbls.get(key)!r}"


@requires_daemon
def test_health_is_still_a_closed_domain(live: tuple[str, str, set[str]]) -> None:
    """An unknown member FAILS rather than being ignored (review finding M3).

    Shape assertions are blind to a value whose meaning moved while its shape
    held. cassini-qay.7 is the live instance of that class elsewhere in the
    codebase.
    """
    out, _, built = live
    rows = _rows(out)
    # Column 5 packs three sub-fields now (status, FailingStreak, probe
    # starts), \x1f-separated -- the duration cassini-34z4 needs, read from the
    # daemon's own Health.Log rather than measured. The DOMAIN this guard
    # exists to watch is still docker's status vocabulary, so it reads the
    # status sub-field: checking the packed string would make the guard fire on
    # every new probe stamp and stop meaning "Docker moved".
    capture.check_closed_domain("health", (row[5].split("\x1f")[0] for row in rows), capture.HEALTH_DOMAIN)

    # NOT vacuous: the world deliberately contains one container with a
    # healthcheck and one without, so both an empty and a non-empty member of
    # the domain are actually observed.
    observed = {row[5] for row in rows if row[0] in built}
    assert observed - {""}, f"no container reported a health status; the check proved nothing: {observed}"


@requires_daemon
def test_stats_ids_still_join_to_inspect_ids(live: tuple[str, str, set[str]]) -> None:
    """The two commands must still agree about identity.

    `docker stats --format {{.Container}}` emits the FULL 64-char id while
    inspect is asked for a 12-char slice. A fixture that invented matching ids
    passed happily; the real box joined nothing and CPU/MEM read "-" for days.
    Asserting the JOIN — not the format — is what survives docker changing either
    width.
    """
    out, _, built = live
    stats = state._parse_stats(out.partition("---STATS---")[2].partition("---LOGS---")[0])
    assert stats, "docker stats returned nothing at all, though this test built running containers"
    assert set(stats) & built, (
        f"the containers this test built did not join between stats and inspect. "
        f"built={sorted(built)}, stats keys={sorted(stats)[:3]}"
    )
    inspected = {row[0] for row in _rows(out)}
    assert set(stats) & inspected, (
        f"no stats id joined any inspect id — the CPU/MEM column would read '-'. "
        f"stats keys look like {sorted(stats)[:2]}, inspect ids like {sorted(inspected)[:2]}"
    )


@requires_daemon
def test_the_committed_capture_still_parses_under_todays_parser() -> None:
    """The photograph must still be readable by the code that reads reality.

    Guards the other direction: if the parser gains a requirement the committed
    fixture cannot satisfy, the fixture is stale and must be re-recorded.
    """
    raw = (capture.DATA / "qay1_raw_poll.txt").read_text()
    runs = state.runs_from(raw).runs
    assert runs, "the committed capture no longer yields any runs"
