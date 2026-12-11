"""ONE poll, ONE derivation, and three renderers that cannot disagree (cassini-n782).

The epic's own sentence is the whole specification: *nothing in this pipeline
distinguishes "I don't know" from "I checked and it's fine"*. Five reported
defects are the same undone decision seen from five directions, so five separate
patches would leave the decision undone. What is pinned here is the decision.

## The four clauses, and where each is proved below

    C1 NO FABRICATION       an unreachable daemon must not read as an idle box
    C2 NO LOSS IN TRANSIT   a fact one renderer shows, every renderer of its
                            class shows -- status, top --once, stats --once
    C3 NO LOSS AT CAPTURE   POLL_CMD may not silently drop what it is reading,
                            neither log lines (d7z) nor whole containers (63e)
    C4 NO FABRICATED IDENTITY  grouping may not invent a run nor guess an owner,
                            and ambiguity, once declared, is visible everywhere

## The contract these tests define

TDD red: none of this exists yet. The names below are the contract the
implementation is being asked for, chosen from cassini-n782's own design text.

    state.runs_from(payload)           ->  PollStatus
    state.poll_with(observer, include_disk=...) -> (head, PollStatus)
    state.list_runs(observer)          ->  PollStatus

    PollStatus.reachable       tri-state, str value in {yes, no, unknown}
    PollStatus.poll_complete   tri-state, same domain -- NOT a bool, because a
                               reply carrying no `count=` header at all is
                               I-DON'T-KNOW and a bool renders that as "fine",
                               which is the founding sin one field over
    PollStatus.container_census int, the box's own census (-1 when absent)
    PollStatus.runs            dict[str, RunState] -- the ONLY door to the runs

    top.as_json(host, status)["reachable"] / ["poll_complete"]
    stats.as_json(box)["reachable"] / ["poll_complete"]
    <either payload>["runs"][i]["unhealthy_required"]
        -> [{"service": str, "since_s": int|None, "exact": bool}, ...]

`error` in both payloads is left ALONE and keeps meaning BOX/ssh reachability
(top.py's cores == 0 sentinel). Daemon reachability is a different fact -- ssh
up with dockerd down is a real state -- so it gets its own key rather than
overloading one that already means something else.

## Why this is not tests/test_poll_census.py

test_poll_census.py runs the REAL POLL_CMD string through a real shell and is
the right harness for everything about the census. It is structurally BLIND to
`--format`, though: its fake docker (tests/test_poll_census.py:56) discards
every argument that looks like a template

    case "$a" in inspect|--format|*"{{"*) continue;; esac

so a template that errors on a real daemon is a green test there. That blindness
is not hypothetical -- it is precisely how cassini-63e dropped 17 of 33
containers to stderr while every surviving row looked perfectly correct, and how
this plan's own first draft proposed two `--format` fields that error on docker
29.4.0 (`reflect: slice index out of range`, `map has no entry`). So every
assertion here that can be affected by the template runs against a REAL dind
daemon, and the poll fixture itself refuses a reply whose stderr mentions a
template error or whose header disagrees with its body.

## Why a second dind daemon rather than tests/worlds.py's

worlds.py's daemon is SESSION-scoped and shared, and
tests/test_scenario_top.py:363 asserts the exact set of worktrees the whole
daemon holds. Adding worlds to it would turn "this file is red" into "the
scenario suite is red for an unrelated reason". This one is module-scoped,
built out of the same primitives (capture._isolated_daemon, capture.build_world,
capture._run_ours), and its first act is to poll itself while it is still EMPTY
-- which is the only honest way to get an idle box to compare an unreachable one
against.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from cassini import labels as lbl
from cassini import main, model, runtime, state, stats, top
from tests import capture, worlds

# capture AND dind (cassini-i9ec), not a rename: every test here is
# @requires_daemon and reaches probe_daemon (a real dind daemon built via
# tests/capture.py primitives) -- see this module's own docstring for why a
# fake docker cannot substitute (it is structurally blind to `--format`
# template errors a real daemon actually raises). `dind` names that cost
# honestly; `capture` stays too so every tests/conftest.py autouse fixture
# keyed on it (the network guard, and the docker-socket/active_wids/
# compose_image_refs/verified_daemon defaults) continues to exempt this file
# exactly as before -- adding a second marker here changes NO conftest.py
# behavior, unlike test_poll_census.py's marker (a genuine replacement,
# because THAT file must leave the capture-excluded bucket to run fast).
pytestmark = [pytest.mark.capture, pytest.mark.dind]

# ABSENCE of a daemon skips; the WRONG daemon fails. Same asymmetry as
# tests/test_scenario_top.py:52 -- a machine with no Docker legitimately cannot
# run this, while a machine that would answer from the production box must never
# quietly proceed.
requires_daemon = pytest.mark.skipif(not capture.daemon_name(), reason="no local Docker daemon")

# The whole tri-state domain, spelled once. "unknown" is a real answer and is
# never collapsed into "no": a recorded capture replayed through runs_from()
# genuinely does not know whether the daemon was up when it was taken.
TRI = ("yes", "no", "unknown")

# A duration as top.format_elapsed writes one. The assertion is that a duration
# is THERE at all -- the number itself moves with wall time.
DURATION = re.compile(r"\d+h\d{2}m|\d+m\d{2}s")

# Nothing listens here. `docker` fails to connect, POLL_CMD's own shell still
# echoes `count=` and the three section markers, and the reply is therefore NOT
# empty -- which is exactly why state._poll's empty-stdout guard never fires on
# the local transport and why cassini-ahb reads as an idle box.
DEAD_DAEMON = "tcp://127.0.0.1:1"

# The two banner shapes model._SUITE_RE knows. The second is the one v1 of the
# plan would have missed: a slice runs pytest directly, prints no tox banner,
# and says so itself at lifecycle.py:455 -- "the only one that is a statement
# rather than an inference", in _SUITE_RE's own words.
TOX_BANNER = "bdd_inprocess: commands[0]> pytest -q"
SLICE_BANNER = "[cassini] suite=integration"

# More than POLL_CMD's `--tail 40`, so the banner is provably outside the window
# the poll looks at. A real pytest file prints exactly this: dots and x's with
# no path and no name in them (13 straight dot-only lines were observed live
# behind one bdd file; state.py's own comment records it).
CHATTY_LINES = 60


@dataclass(frozen=True)
class Reply:
    """One raw POLL_CMD reply, INCLUDING its stderr.

    worlds.py's `poll` fixture returns stdout alone, which is sufficient for
    every question it asks. It is not sufficient here: a `--format` field that
    errors makes `docker inspect` print the offending containers to STDERR and
    carry on, so the half of the reading that vanished is visible in exactly one
    place and stdout looks perfect.
    """

    stdout: str
    stderr: str
    rc: int


def _poll_against(host: str) -> Reply:
    """The production command, byte for byte, through a plain shell."""
    env = dict(os.environ)
    env.pop("DOCKER_CONTEXT", None)
    env["DOCKER_HOST"] = host
    done = capture.poll(env)
    return Reply(stdout=done.stdout, stderr=done.stderr, rc=done.returncode)


def _claimed(out: str) -> int:
    """The box's own census, read off the raw reply.

    Deliberately not via state._parse: _parse's return SHAPE is one of the
    things under change here, and a fixture guard that breaks when the thing it
    guards is edited is not a guard.
    """
    head = out.lstrip().partition("\n")[0]
    if not head.startswith("count="):
        return -1
    try:
        return int(head[len("count=") :].strip())
    except ValueError:
        return -1


def _row_count(out: str) -> int:
    """How many inspect rows the reply actually carries."""
    body = out.lstrip()
    if body.startswith("count="):
        body = body.partition("\n")[2]
    _when, _, rest = body.partition("---")
    rest, _, _stats = rest.partition("---STATS---")
    return sum(1 for line in rest.splitlines() if len(line.split("\t")) >= 5)


def _runs(status):
    """The run map, from whichever door the derivation currently returns.

    Only the two tests that pin the PollStatus contract itself assert on the
    return type; the attribution and capture tests are about grouping and about
    logs, and each should fail for its OWN reason rather than all of them
    failing on the same migration.
    """
    return status.runs if hasattr(status, "runs") else status


def _tri(value, *, field: str) -> str:
    """A tri-state's string value, refusing anything outside the domain."""
    got = getattr(value, "value", value)
    assert isinstance(got, str) and got in TRI, (
        f"{field} answered {value!r}, which is not one of {TRI}. A boolean here renders "
        f"'I never found out' as 'I checked and it's fine' -- the founding defect, one field over."
    )
    return got


def _poll_fact(status, name: str, *, whose: str = "PollStatus") -> str:
    """One tri-state fact off the derivation, refusing its absence with a SENTENCE.

    An AttributeError here would be a true statement badly told. The reader of a
    red suite needs to know that the fact has nowhere to travel, not that a dict
    has no such attribute.
    """
    assert hasattr(status, name), (
        f"{whose} carries no `{name}` -- state.runs_from returned a bare {type(status).__name__}. "
        f"The poll's own facts (was the daemon reachable, did the reply describe the whole box) have "
        f"nowhere to travel, so every renderer re-derives its own answer from whatever it happens to "
        f"hold: top from host.cores == 0, stats from a caught exception, status from neither."
    )
    return _tri(getattr(status, name), field=f"{whose}.{name}")


def _unhealthy_required(run) -> list[tuple[str, bool]]:
    """(service, exact) per failing DECLARED service, from the model.

    Tolerant of the member's own shape (a bare name today, a record carrying its
    streak start after this lands) so the assertion is about the FACT reaching
    the reader, not about which attribute holds it.
    """
    out = []
    for item in run.unhealthy_required:
        service = getattr(item, "service", item)
        out.append((str(service), bool(getattr(item, "exact", False))))
    return out


def _json_unhealthy_required(entry: dict) -> list[dict]:
    assert "unhealthy_required" in entry, (
        "the --once payload carries `unhealthy` (every container docker is unhappy with) and NOT "
        "`unhealthy_required` (the services the REPO said its runs depend on). Every text renderer "
        "shows the second; both machine-readable payloads show only the first, so an agent piping "
        "--once through jq sees a different answer from the operator reading the same run. "
        f"keys present: {sorted(entry)}"
    )
    return entry["unhealthy_required"]


# --------------------------------------------------------------------------
# The daemon, and the worlds inside it.
# --------------------------------------------------------------------------


@pytest.fixture(scope="module")
def probe_daemon() -> Iterator[worlds.Daemon]:
    """An empty daemon of our own, torn down twice over.

    Module-scoped rather than session-scoped precisely so it can be polled while
    EMPTY before anything is built -- see `idle_poll`.
    """
    capture.require_local_daemon()
    session = uuid.uuid4().hex[:8]
    host, cid = capture._isolated_daemon(session)
    try:
        yield worlds.Daemon(host=host, cid=cid, session=session)
    finally:
        capture.teardown_world(host, session)
        capture._docker("rm", "-f", "-v", cid, check=False)


@pytest.fixture(scope="module")
def idle_poll(probe_daemon: worlds.Daemon) -> Reply:
    """A REACHABLE box with nothing on it.

    The other half of cassini-ahb. An unreachable daemon and this are the two
    readings that must never be confusable, and the only way to have a genuinely
    idle box to compare against is to take the photograph before the worlds are
    built. Every other fixture in this module depends on this one, so the
    ordering is a data dependency rather than a convention someone has to keep.
    """
    return _poll_against(probe_daemon.host)


@pytest.fixture(scope="module")
def unreachable_poll(idle_poll: Reply) -> Reply:
    """The reply cassini-ahb was reported against, reproduced verbatim.

    Captured live on an unreachable local daemon:

        'count=0\\n\\n---\\n---STATS---\\n---LOGS---\\n'

    Non-empty, so `state._poll`'s emptiness guard cannot fire; zero ids, so the
    census guard cannot fire either (`grep -c .` of nothing is 0, and 0 == 0
    rows). One bit survives: `docker info --format {{.SystemTime}}` printed
    nothing, and model.DaemonTime already raises on that.
    """
    return _poll_against(DEAD_DAEMON)


# The world the three-way agreement is proved over: a run that is HAPPENING,
# with one DECLARED service failing its probe. Everything in the triple is
# non-trivial here -- reachable yes, poll complete, health loud.
UNHEALTHY_REQUIRED_RUN = capture.Spec(
    name="unhealthy-required-run",
    prefix="agree",
    required=("adcp-server",),
    resources=(
        capture.Res("supervisor", "ours", "supervisor-1", role=lbl.Role.SUPERVISOR, label_kind=lbl.Kind.RUN),
        # No healthcheck at all. This is ALSO the container C3's fixture guard
        # needs present: `.Config.Healthcheck` on it is a map with no entry, and
        # the dotted form of that dereference does not evaluate to false -- it
        # ERRORS, and docker then drops the container to stderr.
        capture.Res("work", "work", "tests-1", service="tests"),
        # The declared service, failing. Its FailingStreak is driven past
        # docker's five-entry Health.Log cap by `_settle_unhealthy`, so the
        # streak start is genuinely unknowable and the honest answer is a LOWER
        # BOUND -- "at least Nm", never a precise figure cassini cannot know.
        capture.Res("server", "work", "adcp-server-1", service="adcp-server", healthy=False),
    ),
)

# cassini-1fv, the shape traced against a real `docker compose run -d --rm`:
# the supervisor is created WITHOUT --rm, so every previous run of the worktree
# leaves an EXITED supervisor that is its own run key in `docker ps -aq`.
STALE_SIBLING = capture.Spec(
    name="stale-sibling",
    prefix="stale",
    runs=2,
    resources=(
        capture.Res(
            "supervisor-old",
            "ours",
            "supervisor-old",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.RUN,
            running=False,
            run=0,
            says="run complete",
        ),
        capture.Res(
            "supervisor-live", "ours", "supervisor-live", role=lbl.Role.SUPERVISOR, label_kind=lbl.Kind.RUN, run=1
        ),
        # The name compose gives a one-off: `<project>-<service>-run-<hash>`.
        # It carries com.docker.compose.service=tests and a working_dir under
        # the run root, so is_work is TRUE and it DOES reach the poll -- both of
        # cassini-1fv's own hypotheses about why it did not are disproven.
        capture.Res("work", "work", "tests-run-9f2c1ab3d4e5", service="tests"),
    ),
)

# cassini-loj, the case that must KEEP producing an orphan row. Both supervisors
# have exited, so nothing in this poll can claim the work container: grafting it
# onto "the most recent" is a guess, and the guess produced a row whose elapsed
# exceeded its own age.
UNOWNED_WORK = capture.Spec(
    name="unowned-work",
    prefix="unown",
    runs=2,
    resources=(
        capture.Res(
            "supervisor-a",
            "ours",
            "supervisor-a",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.RUN,
            running=False,
            run=0,
            says="run complete",
        ),
        capture.Res(
            "supervisor-b",
            "ours",
            "supervisor-b",
            role=lbl.Role.SUPERVISOR,
            label_kind=lbl.Kind.RUN,
            running=False,
            run=1,
            says="run complete",
        ),
        capture.Res("work", "work", "tests-1", service="tests"),
    ),
)

# Two runs of one worktree live AT THE SAME TIME, with work nothing can
# attribute. Genuinely ambiguous: narrowing the arbitration must not resolve
# this one, and having declared the ambiguity, every surface must show it.
AMBIGUOUS_OWNER = capture.Spec(
    name="ambiguous-owner",
    prefix="ambig",
    runs=2,
    resources=(
        capture.Res("supervisor-a", "ours", "supervisor-a", role=lbl.Role.SUPERVISOR, label_kind=lbl.Kind.RUN, run=0),
        capture.Res("supervisor-b", "ours", "supervisor-b", role=lbl.Role.SUPERVISOR, label_kind=lbl.Kind.RUN, run=1),
        capture.Res("work", "work", "tests-run-77aa11bb22cc", service="tests"),
    ),
)

PROBE_SPECS = (UNHEALTHY_REQUIRED_RUN, STALE_SIBLING, UNOWNED_WORK, AMBIGUOUS_OWNER)


def _chatty(banner: str) -> str:
    """A supervisor that announces its suite and then buries the announcement.

    cassini-d7z exactly: `--tail 40` is a window, and a chatty suite scrolls the
    only line that names it out of that window. The dot lines match neither
    _SUITE_RE nor _SUITE_DONE_RE, so the tail the poll sees carries no suite
    information whatsoever -- which is the state the display renders as
    "(suite unknown)" while the run knows perfectly well what it is running.
    """
    return (
        f"echo {shlex.quote(banner)}; "
        f"i=0; while [ $i -lt {CHATTY_LINES} ]; do echo '....................'; i=$((i+1)); done; "
        "sleep 600"
    )


@pytest.fixture(scope="module")
def probe_worlds(probe_daemon: worlds.Daemon, idle_poll: Reply) -> dict[str, capture.World]:
    """Every world this module needs, built sequentially in the one daemon.

    `idle_poll` is a parameter for its ORDERING, not its value: the empty
    photograph has to be taken before anything exists to photograph.
    """
    capture.require_isolated_daemon(probe_daemon.host, probe_daemon.cid)
    built = {spec.name: capture.build_world(probe_daemon.host, probe_daemon.session, spec) for spec in PROBE_SPECS}

    # The two chatty supervisors. Built through capture._run_ours rather than a
    # Spec because a Res says what a container IS, not what it PRINTS -- `says`
    # is one echo, and the whole point here is sixty lines after it.
    for name, banner in (("chatty-tox", TOX_BANNER), ("chatty-slice", SLICE_BANNER)):
        wid = f"sa-{name.replace('-', '')[:8]}{probe_daemon.session}"
        cid = capture._run_ours(
            probe_daemon.host,
            probe_daemon.session,
            f"{wid}-supervisor-1",
            lbl.Role.SUPERVISOR,
            wid,
            _chatty(banner),
            kind=lbl.Kind.RUN,
            workdir=f"{model.RUN_ROOT}/{wid}",
        )
        built[name] = capture.World(
            name=name,
            wid=wid,
            worktree=wid,
            branch=None,
            kind=lbl.Kind.RUN,
            containers={"supervisor": f"{wid}-supervisor-1"},
            ids={"supervisor": cid},
        )

    # The STARTING window: a healthcheck declared whose first probe has not run,
    # so `.State.Health.Log` is the EMPTY LIST. `index .Log 0` on it is
    # "reflect: slice index out of range" -- verified on docker 29.4.0 -- and
    # docker answers that by dropping the container to stderr, which is why the
    # poll fixture below refuses a reply whose body is short of its own header.
    capture._docker(
        "run",
        "-d",
        "--name",
        f"cassini-starting-{probe_daemon.session}",
        "--label",
        f"{capture.CAPTURE_LABEL}={probe_daemon.session}",
        "--health-cmd",
        "exit 0",
        "--health-interval",
        "3600s",
        "--health-start-period",
        "3600s",
        "--health-retries",
        "3",
        "alpine",
        "sh",
        "-c",
        "sleep 600",
        host=probe_daemon.host,
    )

    _settle_unhealthy(probe_daemon.host, built["unhealthy-required-run"].containers["server"], streak=6)
    # Logs are read by the poll for the QUIET column and the suite name; give
    # the last write a moment to land, exactly as worlds._settle does.
    time.sleep(1)
    return built


# The VERIFIED-GOOD dereference shape (docker 29.4.0): `index` on a missing map
# key returns the zero value, where the dotted form ERRORS and makes docker drop
# the container to stderr. Spelled here only to ASK the daemon what it settled
# into -- POLL_CMD owns the production copy, and a second copy inside a string
# piped to the box is state.py:10-13's founding bug.
_HEALTH_PROBE = (
    '{{with index .State "Health"}}{{index . "Status"}}|{{index . "FailingStreak"}}|{{len (index . "Log")}}{{end}}'
)


def _settle_unhealthy(host: str, container: str, *, streak: int, timeout: float = 40.0) -> None:
    """Wait until docker has judged `container` unhealthy AT LEAST `streak` times.

    Not a sleep. The verdict lands about three seconds after start and "about"
    is the whole problem; and the streak has to exceed docker's five-entry
    Health.Log cap for the LOWER-BOUND case to be the one under test. A world
    that quietly settled into the exact case would make the "at least" assertion
    vacuous, so this FAILS rather than proceeding.
    """
    deadline = time.time() + timeout
    seen = ""
    while time.time() < deadline:
        seen = capture._docker(
            "inspect",
            "--format",
            _HEALTH_PROBE,
            container,
            host=host,
            check=False,
        ).strip()
        status, _, rest = seen.partition("|")
        failing, _, logged = rest.partition("|")
        if status == "unhealthy" and failing.isdigit() and int(failing) >= streak:
            assert int(logged) < int(failing), (
                f"{container} reports FailingStreak {failing} with {logged} log entries -- docker's five-entry "
                f"cap did not apply, so the LOWER-BOUND case this world exists for is not the case under test"
            )
            return
        time.sleep(0.5)
    raise AssertionError(
        f"{container} never reached a failing streak of {streak} within {timeout:.0f}s (last read: {seen!r}). "
        f"Every assertion about how long a required service has been unhealthy would be green over nothing."
    )


@pytest.fixture(scope="module")
def world_poll(probe_daemon: worlds.Daemon, probe_worlds: dict[str, capture.World]) -> Reply:
    """ONE photograph of the whole daemon -- and the C3 guard on it.

    Both assertions below are the fixture's own, so every test in this module
    inherits them. They are the two halves of the cassini-63e class:

    * a `--format` field that ERRORS does not fail the poll. docker prints the
      containers it could not render to stderr and exits 0, so the reply is
      quietly half a box while every row in it is perfectly correct.
    * the box's own `count=` census is the only thing that can see that from the
      outside, and it only means anything if something checks it.

    The world deliberately contains the two shapes that make templates error:
    a container with NO healthcheck (a map with no entry) and one inside its
    STARTING window (an empty Health.Log). A guard asserted over a world of
    plain healthy containers would pass through both defects.
    """
    reply = _poll_against(probe_daemon.host)
    assert reply.stdout.strip(), f"the poll returned nothing at all; stderr was:\n{reply.stderr}"
    for phrase in ("template parsing error", "reflect: slice index out of range", "map has no entry"):
        assert phrase not in reply.stderr, (
            f"POLL_CMD's --format errored ({phrase!r}). docker answers that by dropping the offending "
            f"containers to stderr and carrying on, so the rows that survive look perfect while the "
            f"reading is missing whole runs. Full stderr:\n{reply.stderr}"
        )
    claimed, rows = _claimed(reply.stdout), _row_count(reply.stdout)
    assert claimed == rows, (
        f"the box claimed {claimed} containers and the reply carries {rows} rows. This is the cassini-63e "
        f"shape (17 of 33 dropped) and it is invisible in stdout. stderr:\n{reply.stderr}"
    )
    return reply


@pytest.fixture
def probe_transport(probe_daemon: worlds.Daemon, monkeypatch: pytest.MonkeyPatch):
    """`state`'s ssh hop, replaced with a local shell aimed at the probe daemon.

    The substitution is at the TRANSPORT and nowhere else -- POLL_CMD, _parse,
    _group, RunState and every derivation on top of them run unmodified, and the
    replacement physically cannot reach the box because it never builds an ssh
    argv. Exactly worlds.use_scenario_daemon_for_state's contract, aimed at this
    module's own daemon.
    """
    worlds.use_scenario_daemon_for_state(monkeypatch, probe_daemon)
    return probe_daemon


@pytest.fixture
def dead_transport(monkeypatch: pytest.MonkeyPatch):
    """The same seam, aimed at an address nothing is listening on.

    A real `docker` binary, really failing to connect -- not a raised exception
    standing in for one. The distinction matters: the reported defect is that
    the failure produces a perfectly ordinary-looking reply.
    """
    monkeypatch.delenv("CASSINI_LOCAL", raising=False)
    monkeypatch.delenv("DOCKER_CONTEXT", raising=False)

    def local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002, ANN001, ANN202
        env = dict(os.environ)
        env.pop("DOCKER_CONTEXT", None)
        env["DOCKER_HOST"] = DEAD_DAEMON
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env, check=False)

    monkeypatch.setattr(runtime, "_run_remote", local_run_remote)


def _status_text(monkeypatch: pytest.MonkeyPatch, capsys, wid: str) -> str:
    """What `cassini status <wid>` PRINTS, driven through the command itself.

    Only two things are stubbed, and neither is under test: the rsync-side read
    of the run manifest (a file on the box, which no local world can produce)
    and the box's name in the header. Everything that decides what is printed --
    latest_run, latest_of, reconcile and the whole derivation under them -- runs
    for real against whichever daemon the caller's transport fixture aimed at
    (`state.is_live()` chief among them -- its Observer polls the REAL probe
    daemon through the transport installed by `probe_transport`).

    Stub only `sync.read_remote` for the manifest. Replacing
    `runtime._run_remote` here would overwrite that real daemon route and
    make an otherwise reachable poll empty. The old `main.run_remote` cap
    writer stub is obsolete: cap now has a named operation and is unrelated
    to this status path, so no replacement transport stub belongs here.
    """
    from cassini import sync

    monkeypatch.setattr(sync, "read_remote", lambda path: b"")
    monkeypatch.setattr(main, "host", lambda: "probe-box")
    capsys.readouterr()
    main.status(wid)
    return capsys.readouterr().err


def _fake_docker_dropping_one_row(tmp_path) -> dict[str, str]:
    """A `docker` whose `inspect` silently loses one container.

    The cassini-63e failure mode, made deterministic: `docker ps -aq` lists
    every id, `docker inspect` renders all but one and mentions the loss on
    STDERR only, exactly as a real daemon does for a container whose `--format`
    dereference errored. Modelled on tests/test_poll_census.py's fake, which is
    this repo's exemplar for running the REAL POLL_CMD string through a real
    shell -- nothing about the template is under test here, so its blindness to
    templates costs this case nothing.
    """
    ids = [f"c{i:011d}" for i in range(6)]
    bin_dir = tmp_path / "fakebin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(
        "#!/bin/bash\n"
        'if [ "$1" = "ps" ] && [ "$2" = "-aq" ]; then printf "%s\\n" '
        + " ".join(f'"{i}"' for i in ids)
        + "; exit 0; fi\n"
        'if [ "$1" = "info" ]; then echo "2026-08-19T09:00:00.000000000Z"; exit 0; fi\n'
        'if [ "$1" = "inspect" ]; then\n'
        '  for a in "$@"; do\n'
        '    case "$a" in inspect|--format|*"{{"*) continue;; esac\n'
        f'    if [ "$a" = "{ids[-1]}" ]; then echo "Template parsing error: bad field" >&2; continue; fi\n'
        '    printf "%s\\ttrue\\t2026-08-19T08:00:00Z\\t0\\t{}\\t\\t0001-01-01T00:00:00Z\\n" "$a"\n'
        "  done\n"
        "  exit 0\n"
        "fi\n"
        "exit 0\n"
    )
    fake.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{bin_dir}:{env['PATH']}"
    return env


@pytest.fixture
def incomplete_poll(tmp_path) -> Reply:
    """A reply that KNOWS it is short: count=6, five rows."""
    env = _fake_docker_dropping_one_row(tmp_path)
    done = capture.poll(env)
    reply = Reply(stdout=done.stdout, stderr=done.stderr, rc=done.returncode)
    assert _claimed(reply.stdout) == 6 and _row_count(reply.stdout) == 5, (
        f"the fixture did not produce an incomplete reply: claimed {_claimed(reply.stdout)}, "
        f"{_row_count(reply.stdout)} rows"
    )
    return reply


HOST = top.HostStats(cores=1, load1=0.0, load5=0.0, mem_total_gb=1.0, mem_used_gb=0.0, psi_cpu=None)


def _top_payload(status) -> dict:
    return json.loads(top.as_json(HOST, status))


def _stats_payload(status) -> dict:
    """`cassini stats --once`, over the same already-derived status.

    BoxStats is production's own value object and stats.as_json is a plain
    function over it -- constructing one here carries no fabricated FACTS, only
    the host half, which this module says nothing about.
    """
    return json.loads(stats.as_json(stats.BoxStats(host=HOST, disk=None, cache=(), runs=status.runs, status=status)))


def _run_of(status, wid: str) -> dict:
    mine = {k: r for k, r in _runs(status).items() if r.wid == wid}
    assert mine, f"no run for {wid} in {sorted(_runs(status))}"
    return mine


# --------------------------------------------------------------------------
# C2 -- the central proof. One payload, three renderers, one answer.
# --------------------------------------------------------------------------


@requires_daemon
def test_status_top_and_stats_report_the_same_reachability_completeness_and_health(
    world_poll, probe_worlds, probe_transport, monkeypatch, capsys
) -> None:
    """The invariant made structural: ONE poll, and no renderer knows a fact
    another one doesn't.

    Today they cannot agree, because two of the three facts are not carried
    anywhere a renderer can read them:

    * reachability is DISCARDED at state._parse -- `when` is the empty string on
      an unreachable daemon and a real RFC3339 stamp on a reachable one, and
      nothing reads it. top infers its own answer from host.cores == 0 (a /proc
      metric standing in for a docker fact) and stats from a caught exception.
    * completeness is computed at state.py:356 and PRINTED TO STDERR, reaching
      zero renderers, dropped by `--once | jq`, painted over by both TUIs.
    * the health duration reaches no payload at all, and `unhealthy_required` --
      the roster-filtered set every TEXT renderer shows -- appears in neither
      machine-readable payload, which carry the unfiltered `unhealthy` instead.

    So this is not three small omissions. It is the same omission three times,
    which is why it is proved once, here, over ONE payload.
    """
    status = state.runs_from(world_poll.stdout)
    assert hasattr(status, "runs"), (
        "state.runs_from returned the run map alone. The poll's own facts -- was the daemon reachable, "
        "did the reply describe the whole box -- have nowhere to travel, and a caller that wanted them "
        "would have to re-derive them from something else, which is how every renderer ended up with "
        "its own reachability convention. Expected a PollStatus owning `runs`."
    )
    reachable = _poll_fact(status, "reachable")
    complete = _poll_fact(status, "poll_complete")
    assert reachable == "yes", "the probe daemon answered this very poll"
    assert complete == "yes", f"the poll agreed with its own census (container_census {status.container_census})"

    world = probe_worlds["unhealthy-required-run"]
    mine = _run_of(status, world.wid)
    run = next(iter(mine.values()))
    health = _unhealthy_required(run)
    assert [s for s, _exact in health] == ["adcp-server"], (
        f"the DECLARED service failing its probe is the run's state; got {health}"
    )

    # 1. top --once
    top_payload = _top_payload(status)
    assert _tri(top_payload["reachable"], field="top --once reachable") == reachable
    assert _tri(top_payload["poll_complete"], field="top --once poll_complete") == complete
    top_entry = next(r for r in top_payload["runs"] if r["worktree"] == world.wid)
    assert [u["service"] for u in _json_unhealthy_required(top_entry)] == ["adcp-server"]

    # 2. stats --once, which lifts its run shape straight out of top's
    stats_payload = _stats_payload(status)
    assert _tri(stats_payload["reachable"], field="stats --once reachable") == reachable
    assert _tri(stats_payload["poll_complete"], field="stats --once poll_complete") == complete
    stats_entry = next(r for r in stats_payload["runs"] if r["worktree"] == world.wid)
    assert _json_unhealthy_required(stats_entry) == _json_unhealthy_required(top_entry), (
        "the two --once payloads describe the same run differently"
    )

    # 3. the rich table, which is the same data seam the stats TUI renders from
    shown, _hidden = top.rows(mine)
    assert len(shown) == 1, f"one live run is one row, got {shown}"
    assert "adcp-server" in shown[0]["STATE"].plain, shown[0]["STATE"].plain

    # 4. cassini status, whose every fact must be one of the three above
    printed = _status_text(monkeypatch, capsys, world.wid)
    assert "could not reach the daemon" not in printed, printed
    assert not re.search(r"poll\s+:\s*incomplete", printed), printed
    health_line = next((ln for ln in printed.splitlines() if "health :" in ln), None)
    assert health_line is not None, f"`cassini status` said nothing about the failing declared service:\n{printed}"
    assert "adcp-server" in health_line, health_line


@requires_daemon
def test_the_health_duration_reaches_every_renderer_and_is_never_overstated(
    world_poll, probe_worlds, probe_transport, monkeypatch, capsys
) -> None:
    """cassini-34z4's outstanding half, and the honesty rule it comes with.

    `health :` already names the failing declared service (cassini-qay.16 landed
    that after the bug was filed). What is still missing is HOW LONG -- the
    difference between a probe that flapped once and a server that has been dead
    since its first second, which is the 54-minute reading the bug is about.

    Docker caps `.State.Health.Log` at five entries, so any streak older than
    five probes has no knowable start. The answer then is a LOWER BOUND and must
    be rendered as one: presenting an estimate as a fact would re-commit this
    epic's founding sin one field over. This world's streak is driven past the
    cap on purpose, so "at least" is the required word and not an optional one.
    """
    status = state.runs_from(world_poll.stdout)
    world = probe_worlds["unhealthy-required-run"]
    mine = _run_of(status, world.wid)
    run = next(iter(mine.values()))

    health = _unhealthy_required(run)
    assert health == [("adcp-server", False)], (
        f"the model must carry the streak start AND whether it is exact; got {health}. "
        f"This world's FailingStreak is past docker's five-entry Health.Log cap, so exact=False "
        f"(a lower bound) is the only honest answer."
    )

    text = top.unhealthy_required_text(run)
    assert text is not None and "adcp-server" in text, text
    assert DURATION.search(text), f"the one shared formatter still says nothing about duration: {text!r}"
    assert "at least" in text.lower(), (
        f"a duration cassini cannot know exactly was rendered as though it could: {text!r}"
    )

    payload_entry = next(r for r in _top_payload(status)["runs"] if r["worktree"] == world.wid)
    entry = _json_unhealthy_required(payload_entry)[0]
    assert isinstance(entry.get("since_s"), int) and entry["since_s"] > 0, entry
    assert entry.get("exact") is False, entry

    printed = _status_text(monkeypatch, capsys, world.wid)
    health_line = next((ln for ln in printed.splitlines() if "health :" in ln), "")
    assert DURATION.search(health_line), f"`cassini status` names the service and not the duration: {health_line!r}"


def _real_docker_binary() -> str:
    """The actual `docker` executable, resolved BEFORE any PATH shim exists."""
    resolved = shutil.which("docker")
    assert resolved, "no `docker` on PATH -- requires_daemon should have skipped this test"
    return resolved


def _poll_against_with_delayed_inspect(host: str, *, delay: float) -> Reply:
    """POLL_CMD, byte for byte, but with `docker inspect` made artificially slow.

    cassini-uew6: POLL_CMD reads `docker info`'s SystemTime (observed_at) in ONE
    docker invocation and a container's `Health.Log` in a LATER, separate one.
    Both run inside the same remote shell script, so there is a real wall-clock
    gap between them -- and under real concurrent daemon load, `docker inspect`
    (which the script runs over EVERY container the box has, via `xargs`) is
    exactly the slower of the two. This shim reproduces that gap deterministically:
    `docker info` answers at ordinary speed, `docker inspect` is deliberately
    delayed, exactly mirroring what contention does to the SAME two calls.
    """
    real_docker = _real_docker_binary()
    with tempfile.TemporaryDirectory() as shim_dir:
        shim = Path(shim_dir) / "docker"
        shim.write_text(
            f'#!/bin/bash\nif [ "$1" = "inspect" ]; then sleep {delay}; fi\nexec {shlex.quote(real_docker)} "$@"\n'
        )
        shim.chmod(0o755)
        env = dict(os.environ)
        env.pop("DOCKER_CONTEXT", None)
        env["DOCKER_HOST"] = host
        env["PATH"] = f"{shim_dir}:{env['PATH']}"
        done = capture.poll(env)
        return Reply(stdout=done.stdout, stderr=done.stderr, rc=done.returncode)


@requires_daemon
def test_the_health_duration_survives_a_daemon_slower_to_answer_inspect_than_info(
    probe_daemon: worlds.Daemon, probe_worlds: dict[str, capture.World]
) -> None:
    """cassini-uew6: `observed_at` must never predate the health data it anchors.

    POLL_CMD's `docker info` (observed_at) and `docker inspect` (Health.Log) are
    two SEPARATE docker invocations, in that order, inside one script. Reproduced
    directly outside any test harness: a real 6s gap between those two calls
    alone flips a genuinely-past-the-cap FailingStreak's `since_s` negative,
    which model.py's clock-skew tolerance then clamps to 0 -- exactly the
    `since_s > 0` failure this bug reports, seen 6/6 times under real concurrent
    daemon load. Real load is ambient and not reliably reproducible on demand, so
    this test manufactures the SAME gap deterministically: `docker inspect`
    (and only `docker inspect`) is made to answer 6s late, mirroring exactly what
    a contended daemon does to that call and not the other one.

    `probe_worlds` has already driven `unhealthy-required-run`'s `adcp-server`
    past docker's five-entry `Health.Log` cap (via `_settle_unhealthy`), so the
    LOWER-BOUND case -- the one this bug is about -- is guaranteed to be in play.
    """
    world = probe_worlds["unhealthy-required-run"]
    reply = _poll_against_with_delayed_inspect(probe_daemon.host, delay=6.0)
    status = state.runs_from(reply.stdout)
    mine = _run_of(status, world.wid)
    run = next(iter(mine.values()))

    health = _unhealthy_required(run)
    assert health and health[0][0] == "adcp-server", (
        f"the declared service failing its probe must still be found under a slow inspect; got {health}"
    )

    payload_entry = next(r for r in _top_payload(status)["runs"] if r["worktree"] == world.wid)
    entry = _json_unhealthy_required(payload_entry)[0]
    assert isinstance(entry.get("since_s"), int) and entry["since_s"] > 0, (
        f"a daemon slow to answer `docker inspect` made observed_at predate the health log it reads, "
        f"understating a REAL, already-confirmed streak as though it never happened: {entry}"
    )
    assert entry.get("exact") is False, entry


# --------------------------------------------------------------------------
# C1 -- the three cases that must be distinguishable, in the object every
# renderer consumes.
# --------------------------------------------------------------------------


@requires_daemon
def test_an_unreachable_daemon_is_not_an_idle_box(idle_poll, unreachable_poll) -> None:
    """cassini-ahb. The two readings that are byte-identical today.

    Both replies parse to zero runs. On one of them that is the truth; on the
    other, nothing was ever observed. `docker info --format {{.SystemTime}}`
    already tells them apart -- empty against a real RFC3339 stamp -- and
    model.DaemonTime.value already RAISES on the empty one. The fact is known one
    layer down and swallowed, because zero runs means nothing ever evaluates it.

    Note what this does NOT do: it does not test `when != ""`. A `when` of
    "Cannot connect to the Docker daemon..." is non-empty and would answer
    reachable=YES exactly where DaemonTime raises. Reachability is asserted as
    an ANSWER, so any implementation that gets the answer right passes.
    """
    idle = state.runs_from(idle_poll.stdout)
    dead = state.runs_from(unreachable_poll.stdout)

    assert _runs(idle) == {} and _runs(dead) == {}, (
        "both readings must still hold zero runs -- if they did not, this test would be passing "
        "for a reason that has nothing to do with the defect"
    )
    assert _poll_fact(idle, "reachable", whose="the idle box's PollStatus") == "yes"
    assert _poll_fact(dead, "reachable", whose="the unreachable daemon's PollStatus") == "no"

    def scrub(payload: dict) -> dict:
        return {k: v for k, v in payload.items() if k != "ts"}

    assert scrub(_top_payload(idle)) != scrub(_top_payload(dead)), (
        "`cassini top --once` produced the SAME bytes for a box that answered and a box that did not"
    )
    assert scrub(_stats_payload(idle)) != scrub(_stats_payload(dead)), (
        "`cassini stats --once` produced the SAME bytes for a box that answered and a box that did not"
    )


@requires_daemon
def test_an_incomplete_poll_says_so_to_its_caller_and_not_only_to_stderr(incomplete_poll, world_poll) -> None:
    """cassini-9kw. The fact is computed and then thrown at a channel nobody reads.

    state._parse already knows the reply is short and already prints
    "poll parsed N of M containers" to stderr. That line is kept verbatim (two
    existing tests read its phrasing) -- what changes is that the same fact also
    reaches the caller, because stderr is dropped by `--once | jq` and painted
    over by both TUIs.

    Tri-state, not a bool. A reply with no `count=` header at all -- a truncated
    or garbled one, or a recorded capture from before the census existed -- is
    I-DON'T-KNOW, and a bool renders that as "fine".
    """
    short = state.runs_from(incomplete_poll.stdout)
    whole = state.runs_from(world_poll.stdout)

    assert _poll_fact(short, "poll_complete", whose="the short reply's PollStatus") == "no"
    assert _poll_fact(whole, "poll_complete", whose="the complete reply's PollStatus") == "yes"
    assert getattr(short, "container_census", None) == 6, (
        "the census the box printed about itself did not reach the caller either; a renderer cannot "
        f"say `poll: incomplete (5 of 6)` without both numbers. "
        f"container_census={getattr(short, 'container_census', None)!r}"
    )

    headerless = state.runs_from(incomplete_poll.stdout.partition("\n")[2])
    assert _poll_fact(headerless, "poll_complete", whose="the census-less reply's PollStatus") == "unknown", (
        "a reply carrying no census at all was reported as a poll that agreed with itself"
    )

    assert _poll_fact(short, "reachable", whose="the short reply's PollStatus") == "yes", (
        "a short reply is not an unreachable one -- the three cases must stay independent"
    )


@requires_daemon
def test_the_three_cases_are_pairwise_distinguishable_in_the_object_renderers_consume(
    idle_poll, unreachable_poll, incomplete_poll, world_poll
) -> None:
    """n782.3's own acceptance, stated as one claim.

    (a) unreachable daemon, (b) a required service unhealthy past a threshold,
    (c) an incomplete poll. Three different things went wrong, and today all
    three arrive at every renderer as some flavour of "nothing to report".
    """
    cases = {
        "unreachable": state.runs_from(unreachable_poll.stdout),
        "idle": state.runs_from(idle_poll.stdout),
        "incomplete": state.runs_from(incomplete_poll.stdout),
        "unhealthy": state.runs_from(world_poll.stdout),
    }
    fingerprints = {
        name: (
            _poll_fact(st, "reachable", whose=f"the {name} reading"),
            _poll_fact(st, "poll_complete", whose=f"the {name} reading"),
            tuple(sorted(s for r in _runs(st).values() for s, _e in _unhealthy_required(r))),
        )
        for name, st in cases.items()
    }
    assert len(set(fingerprints.values())) == len(fingerprints), (
        f"two of the four readings are indistinguishable in the object every renderer consumes: {fingerprints}"
    )


# --------------------------------------------------------------------------
# C3 -- what the poll may not silently drop.
# --------------------------------------------------------------------------


@requires_daemon
def test_a_chatty_suite_keeps_its_suite_name_through_the_tox_banner(world_poll, probe_worlds) -> None:
    """cassini-d7z, the tox path. The banner is real, and outside the window.

    `--tail 40` is a window and a window is not a guarantee. A single busy
    pytest file prints many lines of pure dots with no path and no name in them,
    so the forty lines the poll captured can carry no suite information at all
    while the run knows exactly which suite it is in. The negative control is
    the point: the assertion is only worth anything if the banner really has
    scrolled out.
    """
    runs = _runs(state.runs_from(world_poll.stdout))
    world = probe_worlds["chatty-tox"]
    run = next(r for r in runs.values() if r.wid == world.wid)

    tail = [line for c in run.containers for line in c.log_tail]
    assert len(tail) >= 40, f"the world is not chatty enough to be the case under test: {len(tail)} lines"
    assert not any("commands[0]" in line for line in tail), (
        "the banner is still inside the tail window, so this world does not reproduce cassini-d7z"
    )
    assert run.suite == "bdd_inprocess", (
        f"the poll read forty lines of dots and concluded it does not know which suite is running "
        f"(suite={run.suite!r}). The run said so once, above the window; the capture threw it away."
    )


@requires_daemon
def test_a_chatty_slice_keeps_its_suite_name_through_the_cassini_banner(world_poll, probe_worlds) -> None:
    """cassini-d7z, the SLICE path -- the half a hand-written grep loses.

    model._SUITE_RE has three alternatives and calls the first one "the only one
    that is a statement rather than an inference": a slice runs pytest directly,
    there is no tox banner to read, and lifecycle.py:455 prints
    `[cassini] suite=<name>` precisely so the poll has something to find. A
    banner capture derived from anything other than that one regex covers the
    tox path and leaves this one exactly as broken as it was -- with its own
    test passing.
    """
    runs = _runs(state.runs_from(world_poll.stdout))
    world = probe_worlds["chatty-slice"]
    run = next(r for r in runs.values() if r.wid == world.wid)

    tail = [line for c in run.containers for line in c.log_tail]
    assert not any("[cassini] suite=" in line for line in tail), (
        "the banner is still inside the tail window, so this world does not reproduce cassini-d7z"
    )
    assert run.suite == "integration", (
        f"suite={run.suite!r}. The slice STATED which suite it is running and the poll captured "
        f"forty lines of dots instead."
    )


@requires_daemon
def test_a_recovered_banner_never_moves_the_quiet_clock(world_poll, probe_worlds) -> None:
    """The constraint the fix must not break while fixing d7z.

    model.Observation.last_output_at reads the LAST line of `log_tail`, so a
    banner appended there would make an OLD line "when the run last printed" and
    quiet_for would silently regress -- the exact defect cassini-1g7 and the
    negative-QUIET comment already warn about. The banner belongs on its own
    channel; log_tail stays the tail.
    """
    runs = _runs(state.runs_from(world_poll.stdout))
    world = probe_worlds["chatty-tox"]
    run = next(r for r in runs.values() if r.wid == world.wid)

    assert all("commands[0]" not in line for c in run.containers for line in c.log_tail), (
        "a banner line was appended to log_tail; last_output_at reads its last line and quiet_for "
        "would take an old banner's timestamp as 'when the run last printed'"
    )
    quiet = run.quiet_for
    assert quiet is not None and quiet.total_seconds() >= 0, f"quiet_for went backwards: {quiet}"


# --------------------------------------------------------------------------
# C4 -- grouping may not invent an owner, and may not hide the cases where it
# genuinely has none.
# --------------------------------------------------------------------------


@requires_daemon
def test_a_stale_exited_supervisor_does_not_orphan_the_live_runs_work(world_poll, probe_worlds) -> None:
    """cassini-1fv, traced to state._group's orphan arbitration.

    `mine` at state.py:192 counts EVERY run key of the worktree present in the
    poll, and the poll is `docker ps -aq` -- all of them. A supervisor is created
    without `--rm`, so every previous run of the worktree is still its own run
    key. One exited sibling is therefore enough to make len(mine) > 1, which
    splits the live run's work container into `wid:orphan-<cid>`; main.latest_of
    skips that row (it filters `supervisor is not None`) and `cassini status`
    reads PROVISIONING for the life of the run. Observed live at 39 minutes.

    Nothing about this is a phase problem, so the fix is not a phase-specific
    patch: with exactly ONE live candidate owner there is no guess to make.
    """
    runs = _runs(state.runs_from(world_poll.stdout))
    world = probe_worlds["stale-sibling"]
    mine = {k: r for k, r in runs.items() if r.wid == world.wid}

    orphans = [k for k in mine if ":orphan-" in k]
    assert not orphans, (
        f"the live run's own work container was split into {orphans}. One live supervisor is the only "
        f"candidate owner in this poll; the other run key is an EXITED sibling from an earlier run."
    )

    latest = main.latest_of(mine, world.wid)
    assert latest is not None
    assert latest.phase is model.Phase.TESTING, (
        f"`cassini status` reports {latest.phase} while the tests container is running"
    )

    shown, _hidden = top.rows(mine)
    assert len(shown) == 1, f"one worktree with one live run is one row, got {[r['RUN'] for r in shown]}"
    assert (shown[0]["SUP"].plain, shown[0]["SUP"].style) == ("up", "green"), shown[0]["SUP"]
    assert "NO SUPERVISOR" not in shown[0]["STATE"].plain, shown[0]["STATE"].plain


@requires_daemon
def test_genuinely_unowned_work_still_gets_a_row_of_its_own(world_poll, probe_worlds) -> None:
    """cassini-loj, the control that must STAY green.

    Both supervisors have exited, so nothing in this poll claims the work
    container. Grafting it onto "the most recent" produced a row whose elapsed
    (the orphan's own long clock) exceeded its age (a stranger's much younger
    supervisor clock) -- an impossible combination that is really two runs'
    identities blended into one. Narrowing the arbitration must not reach this
    case; tests/test_state.py:296 pins the same shape over a hand-built poll and
    must stay green beside this one.
    """
    runs = _runs(state.runs_from(world_poll.stdout))
    world = probe_worlds["unowned-work"]
    mine = {k: r for k, r in runs.items() if r.wid == world.wid}

    orphans = [k for k in mine if ":orphan-" in k]
    assert len(orphans) == 1, f"expected exactly one orphan row, got keys {sorted(mine)}"
    for key, run in mine.items():
        if run.elapsed is not None and run.age is not None:
            assert run.elapsed <= run.age, f"{key}: elapsed {run.elapsed} exceeded age {run.age}"


@requires_daemon
def test_two_live_supervisors_stay_ambiguous_and_status_says_so(
    world_poll, probe_worlds, probe_transport, monkeypatch, capsys
) -> None:
    """C4's second half, which is where narrowing the arbitration alone would
    INTRODUCE a C2 violation.

    Two runs of one worktree are live at once and a work container carries no
    run id: that is genuinely ambiguous and must stay so -- declaring an owner
    here would be the fabrication C4 forbids. But main.latest_of (main.py:696)
    filters `r.supervisor is not None`, so the row that carries the ambiguity is
    invisible to `cassini status` while top.py:383 admits it. Honest in one
    renderer and silently absent from the other is the same defect this epic is
    about, one surface over.
    """
    runs = _runs(state.runs_from(world_poll.stdout))
    world = probe_worlds["ambiguous-owner"]
    mine = {k: r for k, r in runs.items() if r.wid == world.wid}

    orphans = [k for k in mine if ":orphan-" in k]
    assert len(orphans) == 1, (
        f"two live supervisors and unlabelled work is a genuine ambiguity; it was resolved by guessing. "
        f"keys: {sorted(mine)}"
    )

    everything, _hidden = top.rows(mine, show_all=True)
    assert any("ORPHAN" in r["SUP"].plain or "NO SUPERVISOR" in r["STATE"].plain for r in everything), (
        "the dashboard did not show the unattributed work either"
    )

    printed = _status_text(monkeypatch, capsys, world.wid)
    assert "work is running with no supervisor owning it" in printed, (
        f"`cassini top` declares the ambiguity and `cassini status` does not mention it at all:\n{printed}"
    )
