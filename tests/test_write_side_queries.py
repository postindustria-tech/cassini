"""The queries cassini ISSUES, not just the replies it parses.

cassini-qay.8, and it exists because of one measurement. cassini-qay.4 reintroduced
six known defects into HEAD and ran the whole suite against each. Five went red.
This one did not:

    lifecycle.find_supervisor's  --filter label=cassini.role=supervisor
    corrupted so it matches nothing        ->  650 tests, all green

The reaper then finds no live supervisor, every stack looks orphaned, and nothing
anywhere says so. The reason nothing catches it is structural: every test in this
suite feeds a fixture to a PARSER. The argv that produced the fixture is never
issued, so its correctness is never observed. A parser test cannot fail on a
query it does not send.

## How this file closes it — replay, not re-derivation

tests/data/qay8_write_side.json holds real (argv, rc, stdout) triples recorded
inside an isolated dind daemon by tests/capture.py. This file REPLAYS them: it
substitutes a docker_cli that hands each call its RECORDED stdout back, and
asserts the argv cassini issues today is byte-identical to the argv it issued
when the fixture was made.

Feeding the recorded output back matters. A stub returning "" would let a second
query be computed from empty input, so any argv derived from a first reply would
silently agree with anything. Replaying real output means every derived argv is
computed from the same data the recording saw — the only way the comparison
means what it appears to mean.

No daemon is needed, so this runs in the ordinary offline suite. That is the
point: the guard has to be somewhere it will actually run, not behind a marker
that CI skips.

## What it deliberately does NOT cover

Only the docker_cli channel. ensure_image reaches docker as a SHELL STRING over
ssh via run_remote, and active_wids asks the filesystem the same way — neither
passes through this seam, and no assertion here pretends otherwise. Named in
tests/capture.py's docstring and repeated here so a reader of either file learns
it without having to read both.
"""

from __future__ import annotations

import json
import pathlib
import re
import shutil
import subprocess
import tempfile
import threading
from datetime import datetime, timedelta

import pytest

from cassini import (
    daemon,
    fingerprint,
    follow,
    images,
    kill,
    lifecycle,
    reap,
    reaper,
    runtime,
    sidecar,
    slices,
    state,
    top,
)
from cassini import labels as lbl
from cassini import launch as launch_mod
from tests import capabilities, capture

FIXTURE = pathlib.Path(__file__).parent / "data" / "qay8_write_side.json"

# cassini-78ep: what the box's /proc probe answers for the start_run driver
# below -- a box with room, so the admission check admits and the recorded
# argv sequence is the one under test. The probe itself is covered by
# tests/test_admission_refuses_when_memory_short.py; here it is a stand-in for
# a transport this replay does not record.
_ROOMY_BOX = top.HostStats(cores=16, load1=1.0, load5=1.0, mem_total_gb=86.0, mem_used_gb=6.0, psi_cpu=None)

# cassini-txgi.1: ensure_sidecar()/run_slice_supervised() no longer default a
# missing `db` to salesagent's own hardcoded facts, so every driver that
# actually starts a sidecar must say what database now. The recorded fixture
# was captured back when the deleted fallback supplied these exact values, so
# using them here (rather than anything else) is what keeps the replay
# byte-identical to what tests/capture.py recorded.
_RECORDED_DB = lifecycle.DbFacts(
    image="postgres:17-alpine", user="adcp_user", password="secure_password_change_me", db="adcp", tmpfs_size="10g"
)


def _recording() -> dict:
    if not FIXTURE.exists():  # pragma: no cover - the fixture is committed
        pytest.fail(f"{FIXTURE.name} is missing; regenerate with `python tests/capture.py --write-side`")
    return json.loads(FIXTURE.read_text())


class ReplayViolation(BaseException):
    """Raised when the replay runs out of recorded calls.

    Derived from BaseException, not Exception, and that is load-bearing.
    reap_expired() wraps its work in `except Exception: return []` and
    `contextlib.suppress(Exception)`, because cleanup is a courtesy that must not
    fail someone's run. Correct in production, and it would silently swallow a
    replay failure here — the guard would go green by being caught.
    """


def _check_supervisor_build(args: list[str], source: pathlib.Path) -> None:
    """Validate the live private context before normalising historical values."""
    context = pathlib.Path(args[-1])
    dockerfiles = [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "-f"]
    stamps = [
        arg.removeprefix("CASSINI_SRC_FINGERPRINT=") for arg in args if arg.startswith("CASSINI_SRC_FINGERPRINT=")
    ]
    if len(dockerfiles) != 1 or len(stamps) != 1:
        raise ReplayViolation("the supervisor build lost its Dockerfile or fingerprint argument")
    if not context.is_dir() or context.resolve() == source.resolve():
        raise ReplayViolation("the supervisor build must consume a private copied context")
    dockerfile = pathlib.Path(dockerfiles[0])
    if not dockerfile.is_file() or dockerfile.resolve() != (context / "Dockerfile.supervisor").resolve():
        raise ReplayViolation("the supervisor Dockerfile must belong to its actual build context")
    copied = fingerprint.image_fingerprint(root=str(context))
    if copied != fingerprint.image_fingerprint(root=str(source)) or copied != stamps[0]:
        raise ReplayViolation("the source, copied build context and fingerprint argument must agree")


def _replayer(calls: list[dict], issued: list[list[str]], *, supervisor_source: pathlib.Path | None = None):
    """A docker_cli that returns each call's RECORDED stdout, in order.

    It also does the one thing the docker CLI does besides answer: a `run`
    given `--cidfile` writes the container's id there once it has created
    the container (cassini-rmo4.2). A slice's own read of its start waits on
    that file, so a replay that skipped it would never ask what the recording
    holds. The name stands in for the id, which the recording does not keep;
    the read only waits for the file to be written.

    The read runs on a second thread, after the file exists, so the lock is
    for the pop, not for an order: the order comes from the file.
    """
    pending = list(calls)
    lock = threading.Lock()

    def fake(args, *, stream: bool = False, check: bool = True, timeout: float | None = None, extra_env=None):
        with lock:
            issued.append(list(args))
            if not pending:
                raise ReplayViolation(
                    f"cassini issued MORE docker queries than the recording holds; the extra one is {args}. "
                    "Either a new query was added (re-record) or a loop is issuing them unbounded."
                )
            call = pending.pop(0)
        if args[:1] == ["build"] and supervisor_source is not None:
            _check_supervisor_build(args, supervisor_source)
        if args[:1] == ["run"] and "--cidfile" in args:
            pathlib.Path(args[args.index("--cidfile") + 1]).write_text(args[args.index("--name") + 1])
        return subprocess.CompletedProcess(
            args=["docker", *args], returncode=call["rc"], stdout=call["stdout"], stderr=call["stderr"]
        )

    return fake, pending


# The drivers, in the order capture.py records them. Names come from the fixture
# so the two files cannot drift about which function produced which call.
DRIVERS = {
    "_reap_candidates": lambda: state.reap_candidates(capabilities.observer()),
    "_compose_candidates": lambda: state.compose_candidates(capabilities.observer()),
    "find_supervisor": lambda: state.find_supervisor(capabilities.observer(), "REPLACED"),
    "find_supervisor(running_only=False)": lambda: state.find_supervisor(
        capabilities.observer(), "REPLACED", running_only=False
    ),
    "compose_projects_for": lambda: state.compose_projects_for(capabilities.observer(), "REPLACED"),
    # THE canonical ownership lookup (cassini-fudf). Two drivers because the
    # run-id-scoped call takes a different path: it computes `conflicts`, which
    # is the "owned it alone" guard promoted from an invisible inline `if` to a
    # value the caller must look at.
    #
    # "_inspect_labels" and "_state_of" keep the names they were recorded under;
    # since cassini-ry7g.2 the lookup asks Observer.container_labels() and
    # Observer.running_by_id() directly, from state.py.
    "_inspect_labels": lambda: capabilities.observer().container_labels(["REPLACED"]),
    "_state_of": lambda: capabilities.observer().running_by_id(["REPLACED"]),
    "containers_for": lambda: state.containers_for(capabilities.observer(), "REPLACED"),
    "containers_for(run_id=)": lambda: state.containers_for(
        capabilities.observer(), "REPLACED", run_id="deadbeefdeadbeef"
    ),
    "foreign_compose_projects": lambda: state.foreign_compose_projects(capabilities.observer()),
    # The reaper's own verbs, replayed rather than read out of the fixture.
    #
    # An earlier version of this file asserted the verbs by INSPECTING the
    # recording, and that version passed while the verb rule was mutated away —
    # it was testing the fixture, which is historical and cannot disagree with
    # itself. Replaying reap_expired() over the recorded listings makes the argv
    # it issues TODAY the thing under test.
    #
    # now=_frozen_now() reaps at the instant the recording was reaped at
    # (cassini-rmo4.2): the one clock reap_expired() compares every derived
    # expiry with, through the production injection point — no
    # monkeypatching of any module's `datetime` needed.
    "reap_expired": lambda: reap.reap_expired(capabilities.observer(), capabilities.mutator(), now=_frozen_now()),
    # The CREATION argv. A wrong label here is the most expensive kind of wrong
    # in this codebase: the reaper's owner filter never matches the resource, so
    # it is not merely un-reaped but unreapable, and nothing lists what nobody
    # owns. The wid is substituted from the recording below.
    "ensure_sidecar": lambda: sidecar.ensure_sidecar(
        capabilities.observer(),
        capabilities.mutator(),
        "REPLACED",
        worktree="REPLACED",
        base="REPLACED",
        db=_RECORDED_DB,
    ),
    # The SAME function against a world it has never been recorded against: a
    # worktree network that already exists under labels that are not cassini's
    # (cassini-qay.32). Cold, `network inspect` fails and the create branch runs;
    # only here does the relabel branch — and with it `ps -aq --filter
    # network=<net>`, the probe that decides whether the network is safe to
    # replace — actually get issued. A separate driver NAME because each name is
    # replayed by exactly ONE call below, and the parenthesised form because
    # test_captured_command_ratchet.py reads the function out of it as
    # driver.split("(")[0].
    "ensure_sidecar(relabel)": lambda: sidecar.ensure_sidecar(
        capabilities.observer(),
        capabilities.mutator(),
        "REPLACED",
        worktree="REPLACED",
        base="REPLACED",
        db=_RECORDED_DB,
    ),
    # cassini-qay.8.1 — the remaining 15 sites: the destructive and streaming
    # callers. Every lambda below is a placeholder overridden with the
    # recording's own ids in test_the_query_cassini_issues_is_the_query_it_was_recorded_issuing;
    # written out here (rather than omitted) so DRIVERS stays the single list
    # of what this file claims to cover.
    "_assert_image_matches_source": lambda: images.assert_image_matches_source(
        capabilities.observer(), capabilities.mutator()
    ),
    "ensure_image": lambda: images.ensure_image(
        capabilities.observer(), capabilities.mutator(), "REPLACED", "/tmp/capture-unused"
    ),
    "follow_supervisor": lambda: follow.follow_supervisor(capabilities.observer(), "REPLACED", container="REPLACED"),
    "run_slice_supervised": lambda: slices.run_slice_supervised(
        capabilities.observer(),
        capabilities.mutator(),
        wid="REPLACED",
        worktree="REPLACED",
        branch="feat/capture",
        run_id="REPLACED",
        suite="unit",
        workdir="/tmp/capture-unused",
        command=["true"],
        needs_db=False,
    ),
    "remove_compose_stack": lambda: launch_mod.remove_compose_stack(
        capabilities.observer(), capabilities.mutator(), "REPLACED"
    ),
    "kill_supervisor": lambda: kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), "REPLACED"),
    "purge_stale_data": lambda: reap.purge_stale_data(capabilities.observer(), capabilities.mutator()),
    # now=_frozen_now() pins start_run()'s own reap_expired() call the SAME
    # way the "reap_expired" driver above does, directly through start_run()'s
    # own now= injection point (cassini-5ffi) -- no monkeypatching of
    # reaper.datetime needed here either.
    "start_run": lambda: launch_mod.start_run(
        capabilities.observer(),
        capabilities.mutator(),
        wid="REPLACED",
        worktree="REPLACED",
        branch="feat/capture",
        run_id="REPLACED",
        base="/tmp/capture-unused-base",
        workdir="/tmp/capture-unused-workdir",
        suites=("unit",),
        command=["true"],
        now=_frozen_now(),
    ),
}


def _driver_calls(driver: str) -> list[dict]:
    return [c for c in _recording()["calls"] if c["driver"] == driver]


def _all_candidates() -> list[reaper.Candidate]:
    """Every candidate in the recorded world, parsed by the REAL production parser."""
    recorded = _driver_calls("_reap_candidates")
    issued: list[list[str]] = []
    fake, _ = _replayer(recorded, issued)
    real = daemon._cli
    daemon._cli = fake  # type: ignore[assignment]
    try:
        return state.reap_candidates(capabilities.observer())
    finally:
        daemon._cli = real  # type: ignore[assignment]


def _corpse_candidates() -> list[reaper.Candidate]:
    """The recorded world's corpse specifically.

    Excludes NET (cassini-qay.27): a network's `running` is always False by
    construction, not an observation, so `not c.running` alone also swept in
    the corpse wid's network — which cannot BE a corpse, and carries no exit
    time for the corpse rule to read (cassini-rmo4.2).
    """
    fresh_wid = _recording()["ids"]["corpse_wid"]
    return [
        c
        for c in _all_candidates()
        if not c.running and c.labels.get(lbl.WID) == fresh_wid and c.parsed.role is not lbl.Role.NET
    ]


def _frozen_now() -> datetime:
    """The instant the recorded world was reaped at: `ids["reap_now"]`.

    cassini-rmo4.2: every expiry is a Docker timestamp of the recording plus a
    TTL, so the world reads as it did when recorded only at an instant fixed
    relative to those timestamps. The recorder built the idle pair first and
    saved the instant the pair's own expiry passes; at it the pair is past its
    TTL and everything built after it is not. The real clock, which keeps
    moving past the recording, would condemn all of it.

    The stamped `cassini.expires-at` labels used to be that anchor
    (cassini-qay.8.2). They decide nothing now.
    """
    raw = _recording()["ids"].get("reap_now")
    assert raw, "the recording saved no reap instant; re-record with `python tests/capture.py --write-side`"
    return datetime.fromisoformat(raw)


def _frozen_clock(at: datetime) -> type[datetime]:
    """A `datetime` subclass whose `.now()` always returns `at`.

    `start_run()` and `reap_expired()` take a `now=` parameter (cassini-ay66,
    extended to `start_run()` itself by cassini-5ffi) that rides straight
    through to `reaper.plan()` — a caller with access to that parameter
    should pass `now=_frozen_now()` directly rather than reach for this
    helper (see the "reap_expired"/"start_run" drivers in DRIVERS below).

    This exists instead for the tests that need to stand in for "whatever the
    REAL, un-injected clock would read", to prove it is not what governs the
    expiry decision (see the clock tests below).
    """

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return at

    return _Frozen


# An ISO-8601 instant appearing as a label VALUE. cassini.expires-at is computed
# at call time, so a creation argv can never be byte-identical to a recording of
# it — the comparison has to be about the keys and the shape, not the clock.
_INSTANT = re.compile(r"(?<==)\d{4}-\d{2}-\d{2}T[\d:.]+(?:[+-]\d{2}:\d{2}|Z)")

# cassini-ockg / cassini-r58o: CASSINI_EXPECTED_DAEMON carries verified_daemon()'s
# NAME, which -- for the isolated dind daemon tests/capture.py records against --
# is that daemon's own container id, chosen fresh by the kernel on every capture
# session (no `--hostname` is set, so it defaults to the container's own id).
# There is no way to record a stable value here: two live re-recordings a minute
# apart produce two different, both entirely correct, ids. During REPLAY,
# conftest.py's `_default_verified_daemon` autouse fixture stubs verified_daemon()
# to the fixed name "cassini-test-daemon" for every non-capture/tui/network test
# in the suite (this file included, since start_run's own driver never overrides
# it) -- so the two sides can never agree on the literal value, only on the shape:
# the label is present and carries SOME name. Blanking it here is the same
# reasoning as blanking cassini.expires-at above, not a new exemption -- a
# previous attempt at this (0379d80) hand-typed a fabricated
# "CASSINI_EXPECTED_DAEMON=cassini-test-daemon" directly into the committed
# fixture instead, which is exactly the construction this fixture's own
# module docstring forbids: a value no daemon ever answered, guessed to match
# the replay stub rather than recorded from the isolated daemon that built the
# rest of this file's world.
_EXPECTED_DAEMON = re.compile(r"(?<=CASSINI_EXPECTED_DAEMON=).+")


def _normalised(argv: list[str]) -> list[str]:
    """argv with nondeterministic values blanked, preserving keys and flags.

    Supervisor build context/Dockerfile paths and the source fingerprint VALUE
    also vary per invocation. The replayer checks their real relationship while
    the private context exists before these values can be normalised.

    Only the value after `=` is replaced in the first two cases. The KEY
    survives, so dropping `cassini.expires-at` or `CASSINI_EXPECTED_DAEMON`
    entirely still fails the comparison — a supervisor launched without an
    expected daemon is one that cannot verify itself. The cidfile's flag
    survives the same way: it is a temporary directory of whichever process
    ran the slice (cassini-rmo4.2), different on every run, and dropping the
    flag still fails here.
    """
    out: list[str] = []
    supervisor_build = (
        argv[:1] == ["build"]
        and "-t" in argv
        and argv[argv.index("-t") + 1 : argv.index("-t") + 2] == [lifecycle.SUPERVISOR_IMAGE]
    )
    for i, a in enumerate(argv):
        if supervisor_build:
            if i == len(argv) - 1:
                out.append("<SUPERVISOR_CONTEXT>")
                continue
            if i and argv[i - 1] == "-f":
                out.append("<SUPERVISOR_DOCKERFILE>")
                continue
            if a.startswith("CASSINI_SRC_FINGERPRINT="):
                out.append("CASSINI_SRC_FINGERPRINT=<FINGERPRINT>")
                continue
        if i and argv[i - 1] == "--cidfile":
            out.append("<CIDFILE>")
            continue
        out.append(_EXPECTED_DAEMON.sub("<DAEMON>", _INSTANT.sub("<INSTANT>", a)))
    return out


# The purge_stale_data driver replays the real purge against recorded
# answers (daemon._cli is the replayer), so it opts out of
# tests/conftest.py's default purge stub (cassini-59al).
@pytest.mark.real_purge
@pytest.mark.parametrize("driver", sorted(DRIVERS))
def test_the_query_cassini_issues_is_the_query_it_was_recorded_issuing(driver: str, monkeypatch, tmp_path) -> None:
    """THE GUARD. Corrupt any --filter or --format and this fails by name.

    This is the assertion cassini-qay.4 measured as missing. It fails on the
    mutation that six hundred and fifty other tests slept through.
    """
    recorded = _driver_calls(driver)
    assert recorded, f"no recorded calls for {driver}; re-record the fixture"

    ids = _recording()["ids"]
    wid = ids["corpse_wid"].removesuffix("c")  # the world's own wid, as recorded

    build_root = tmp_path / "capture-build"
    issued: list[list[str]] = []
    fake, pending = _replayer(
        recorded, issued, supervisor_source=build_root if driver == "_assert_image_matches_source" else None
    )
    monkeypatch.setattr(daemon, "_cli", fake)

    # The arguments the recording used, so a derived argv matches byte for byte.
    drivers = dict(DRIVERS)
    session = ids["corpse_wid"].removeprefix("sa-cap").removesuffix("c")
    drivers["find_supervisor"] = lambda: state.find_supervisor(capabilities.observer(), wid)
    drivers["find_supervisor(running_only=False)"] = lambda: state.find_supervisor(
        capabilities.observer(), wid, running_only=False
    )
    drivers["compose_projects_for"] = lambda: state.compose_projects_for(
        capabilities.observer(), f"/tmp/capture-decoy/{session}/0"
    )
    drivers["_inspect_labels"] = lambda: capabilities.observer().container_labels(
        state.find_supervisor(capabilities.observer(), wid, running_only=False)
    )
    drivers["_state_of"] = lambda: capabilities.observer().running_by_id(
        state.find_supervisor(capabilities.observer(), wid, running_only=False)
    )
    drivers["containers_for"] = lambda: state.containers_for(capabilities.observer(), wid)
    drivers["containers_for(run_id=)"] = lambda: state.containers_for(
        capabilities.observer(), wid, run_id="deadbeefdeadbeef"
    )
    sidecar_wid = ids["sidecar_wid"]
    drivers["ensure_sidecar"] = lambda: sidecar.ensure_sidecar(
        capabilities.observer(),
        capabilities.mutator(),
        sidecar_wid,
        worktree=sidecar_wid,
        base=sidecar_wid,
        db=_RECORDED_DB,
    )
    relabel_wid = ids["relabel_wid"]
    drivers["ensure_sidecar(relabel)"] = lambda: sidecar.ensure_sidecar(
        capabilities.observer(),
        capabilities.mutator(),
        relabel_wid,
        worktree=relabel_wid,
        base=relabel_wid,
        db=_RECORDED_DB,
    )
    drivers["ensure_image"] = lambda: images.ensure_image(
        capabilities.observer(), capabilities.mutator(), wid, "/tmp/capture-unused"
    )
    drivers["follow_supervisor"] = lambda: follow.follow_supervisor(
        capabilities.observer(), wid, container=ids["followed"]
    )
    drivers["_assert_image_matches_source"] = lambda: images.assert_image_matches_source(
        capabilities.observer(), capabilities.mutator(), repo_root=str(build_root)
    )
    drivers["run_slice_supervised"] = lambda: slices.run_slice_supervised(
        capabilities.observer(),
        capabilities.mutator(),
        wid=wid,
        worktree=wid,
        branch="feat/capture",
        run_id=ids["slice_run_id"],
        suite="unit",
        workdir="/tmp/capture-unused",
        command=["true"],
        needs_db=False,
    )
    drivers["remove_compose_stack"] = lambda: launch_mod.remove_compose_stack(
        capabilities.observer(), capabilities.mutator(), ids["compose_workdir"]
    )
    drivers["kill_supervisor"] = lambda: kill.kill_supervisor(
        capabilities.observer(), capabilities.mutator(), ids["killed_wid"]
    )
    # Older recordings used no profile facts. New recordings retain the tiny
    # workload's explicit facts, so replay drives the same public launch API.
    box_data = _recording().get("inputs", {}).get("start_run", {}).get("box")
    drivers["start_run"] = lambda: launch_mod.start_run(
        capabilities.observer(),
        capabilities.mutator(),
        wid=ids["started_wid"],
        worktree=ids["started_wid"],
        branch="feat/capture",
        run_id=ids["started_run_id"],
        base="/tmp/capture-unused-base",
        workdir="/tmp/capture-unused-workdir",
        suites=("unit",),
        command=["true"],
        now=_frozen_now(),
        box=lifecycle.BoxFacts(**box_data) if box_data is not None else None,
    )

    if driver in ("_assert_image_matches_source", "start_run"):
        # The fingerprint baked into the recorded `build` argv is a property of
        # the source tree AT CAPTURE TIME, not of whatever tree replays it —
        # The matching-image start_run replay still uses the historical stamp.
        # The build-driving replay hashes real source and validates its staged
        # copy instead; changing that hash to historical data would defeat the
        # production snapshot verification before a build can be issued.
        if driver == "start_run":
            monkeypatch.setattr(images, "supervisor_image_fingerprint", lambda root=None: ids["src_fingerprint"])
        monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
        monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
        monkeypatch.setattr(lifecycle, "runtime_docker_socket", lambda: "/var/run/docker.sock")
        # cassini-unhj (identity roadmap step 4): images.ensure_image_current() now
        # ends with a `docker image inspect` confirm query (_confirm_image_
        # digest()). cassini-r58o: this used to be stubbed here because the
        # committed fixture predated the query. tests/capture.py's own
        # recorder never stubbed it (it is a real docker_cli call the
        # passthrough sees like any other), so a live re-recording on an
        # isolated daemon (cassini-r58o) captured it for real -- along with
        # the real DIGEST this call resolves, which downstream `run` argv
        # now launches BY, not the mutable tag. No stub needed any more: the
        # real function replays against the real recorded reply, the same as
        # every other call in this sequence.
    if driver == "start_run":
        # The recorded operator is fixture data; replay cannot depend on the
        # account running the public test suite.
        recorded_actor = next(
            arg.removeprefix(f"{lbl.BY}=") for call in recorded for arg in call["argv"] if arg.startswith(f"{lbl.BY}=")
        )
        monkeypatch.setattr(lifecycle.getpass, "getuser", lambda: recorded_actor)
        # cassini-m2js: Kind.RUN's box-side launch lock reaches run_remote()
        # for real now, not just docker_cli -- this replay's `fake` driver
        # (above) only stands in for the daemon, not this transport, and the
        # recorded world names no such call for it to replay.
        monkeypatch.setattr(
            runtime,
            "_run_remote",
            lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": "0\n", "stderr": ""})(),
        )
        # cassini-98u1: _assert_image_matches_source()'s repo_root default now
        # resolves via srccache.resolved_source_root() -- a real `git fetch`.
        # The "start_run" driver never passes repo_root itself (start_run()
        # doesn't take one), so it would reach this by default; stubbed the
        # same way the other capture-session-scoped state above is. The
        # "_assert_image_matches_source" driver passes its own explicit
        # repo_root below and never reaches this stub, but setting it here
        # too is harmless and keeps both branches consistent.
        monkeypatch.setattr(images.srccache, "resolved_source_root", lambda **kw: f"/tmp/capture-build-{session}")
        # cassini-78ep: a Kind.RUN launch now reads the box's own memory before
        # admitting itself, and that probe goes over run_remote() (top.py's
        # _HOST_PROBE), not docker_cli -- another transport this replay's
        # `fake` driver does not stand in for, and one the recorded world
        # names no call for. Answered with a roomy box so the admission check
        # passes and the argv sequence under test is the one that was
        # recorded.
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: _ROOMY_BOX)
    if driver in ("ensure_image", "run_slice_supervised"):
        # cassini-ld28: ensure_image() now asks the box for a real content
        # fingerprint of `dest` before trusting an existing image -- a query
        # this fixture never captured (only the docker_cli channel is
        # recorded here; see this file's own module docstring). Stubbed to
        # "" so it matches what this recording's own image reads as: a bare
        # `docker tag alpine <image>` carries no cassini.src-fingerprint
        # label, so `lifecycle.stamped_fingerprint()` reads its recorded reply as ""
        # too -- keeping the recorded "already current, no rebuild" call
        # sequence valid without a live re-recording for a change that adds
        # no new docker_cli argv to replay.
        monkeypatch.setattr(lifecycle, "remote_source_fingerprint", lambda dest: "")
        # cassini-unhj: same confirm-digest query as the
        # _assert_image_matches_source branch above, no longer stubbed here
        # either -- see that branch's comment (cassini-r58o) for why.
    if driver == "purge_stale_data":
        monkeypatch.setattr(lifecycle, "active_wids", lambda: set())
    if driver == "_assert_image_matches_source":
        # The capture-time tree is gone. Materialise real source and let the
        # production code hash, copy and rehash it without any fingerprint or
        # copy stub. Only the daemon is replayed; it checks the private context
        # while it exists, before historical argv values are normalised.
        build_root.mkdir()
        (build_root / "Dockerfile.supervisor").write_text("FROM scratch\n")
        drivers[driver]()
    else:
        drivers[driver]()

    assert not pending, (
        f"{driver} issued only {len(issued)} of the {len(recorded)} queries it was recorded issuing — "
        f"a query was DROPPED, which is how the reaper went blind to networks: "
        f"missing {[c['argv'] for c in pending]}"
    )
    for got, want in zip(issued, [c["argv"] for c in recorded], strict=True):
        assert _normalised(got) == _normalised(want), (
            f"{driver} no longer issues the query it was recorded issuing.\n"
            f"  recorded: {want}\n"
            f"  now:      {got}\n"
            "If this change is intentional, re-record with `python tests/capture.py --write-side`. "
            "If it is not, a filter or format string has drifted and the daemon is answering a "
            "different question than the parser expects."
        )


def test_the_owner_filter_is_actually_present_in_what_reaches_the_daemon(monkeypatch) -> None:
    """The specific corruption qay.4 proved invisible, asserted on directly.

    The parametrized test above would catch it too. This one exists because a
    guard whose failure message says "argv differs" teaches less than one that
    says "the reaper just asked for EVERY container on the box".
    """
    recorded = _driver_calls("_reap_candidates")
    issued: list[list[str]] = []
    fake, _ = _replayer(recorded, issued)
    monkeypatch.setattr(daemon, "_cli", fake)
    state.reap_candidates(capabilities.observer())

    ps = issued[0]
    assert "--filter" in ps, "the reap listing carries no --filter at all; it enumerates the whole daemon"
    terms = [ps[i + 1] for i, a in enumerate(ps) if a == "--filter"]
    assert f"label={lbl.OWNER}={lbl.OWNER_VALUE}" in terms, (
        f"the reap listing no longer restricts to cassini's own resources: {terms}. "
        "Every container on the box becomes a reap candidate."
    )


def test_the_reap_listing_asks_for_the_field_a_corpse_is_judged_on(monkeypatch) -> None:
    """cassini-8mau: a corpse is judged on a real EXIT timestamp, not prose,
    and a network on its own creation (cassini-rmo4.2).

    `{{.Status}}` used to be the fourth field of the `ps -a` listing, and
    production re-parsed its English prose to recover a number. Now the
    listing carries no age field at all -- a corpse's exit comes from a
    SEPARATE, batched `docker inspect --format ... {{.State.FinishedAt}}` call
    covering every name the listing found, in the SAME `_reap_candidates()`
    call. Losing either half silences the corpse rule: no inspect call at all
    means no corpse has an exit time to be judged on; asking `ps -a` for
    `{{.Status}}` again would resurrect the reimplemented prose parser this
    bug removed.
    """
    recorded = _driver_calls("_reap_candidates")
    issued: list[list[str]] = []
    fake, _ = _replayer(recorded, issued)
    monkeypatch.setattr(daemon, "_cli", fake)
    candidates = state.reap_candidates(capabilities.observer())

    ps_a = issued[0]
    fmt = ps_a[ps_a.index("--format") + 1]
    assert "{{.Status}}" not in fmt, (
        f"the reap listing asks docker to render prose it would have to re-parse again: {fmt!r}"
    )

    inspect_calls = [c for c in issued if c[:1] == ["inspect"]]
    assert inspect_calls, (
        "no `docker inspect` call followed the reap listing; a corpse has no source left to read its real "
        "exit time from, so no corpse is ever reaped."
    )
    inspect_fmt = inspect_calls[0][inspect_calls[0].index("--format") + 1]
    assert "{{.State.FinishedAt}}" in inspect_fmt, (
        f"the inspect call does not ask for the container's real exit moment: {inspect_fmt!r}"
    )
    assert all(c.finished_at is not None for c in _corpse_candidates()), (
        f"the recorded corpse reached its candidate without its exit time: {candidates!r}"
    )

    # cassini-18ht by construction (cassini-rmo4.2): the network listing asks
    # for `.CreatedAt`, and a network's candidate carries that and no exit
    # time, so the corpse rule has nothing to read for it at any CORPSE_TTL.
    listing = next(c for c in issued if c[:2] == ["network", "ls"])
    assert "{{.CreatedAt}}" in listing[listing.index("--format") + 1], listing
    networks = [c for c in candidates if c.parsed.role is lbl.Role.NET]
    assert networks, "the recorded world holds no cassini network; the network half proves nothing"
    for net in networks:
        assert net.started_at is None and net.finished_at is None, net
        assert net.created_at is not None, f"{net.name}'s own .CreatedAt never reached its candidate: {net!r}"


def test_reap_candidates_reads_no_clock_of_its_own(monkeypatch) -> None:
    """cassini-ay66, finished by cassini-rmo4.2: the second clock is gone
    because nothing is left to read it. `_reap_candidates()` used to compute a
    corpse's `exited_minutes` from its OWN `datetime.now(timezone.utc)`, and
    then from a `now=` threaded in to agree with reaper.plan()'s, a second
    clock that could be made to agree but did not have to. It now hands each
    resource over with Docker's own timestamps and takes no `now` at all.

    Proven without waiting on the real clock: the same recorded listing, read
    while the modules' own `datetime` (what an un-injected clock read would
    see) reads as today and as a day later, gives the same candidates.
    """
    recorded = _driver_calls("_reap_candidates")

    def _read(real_clock_reads_as: datetime) -> list[reaper.Candidate]:
        issued: list[list[str]] = []
        fake, _ = _replayer(recorded, issued)
        monkeypatch.setattr(daemon, "_cli", fake)
        for module in (lifecycle, state, reaper):
            monkeypatch.setattr(module, "datetime", _frozen_clock(real_clock_reads_as))
        return state.reap_candidates(capabilities.observer())

    pinned = _frozen_now()
    first = _read(pinned)
    second = _read(pinned + timedelta(days=1))

    assert first == second, (
        "reap_candidates() handed over different candidates when only the real clock moved -- it is reading a "
        "clock of its own again, the second clock cassini-ay66 and cassini-rmo4.2 removed."
    )


def test_start_run_reap_expired_call_tracks_the_injected_now_not_real_time(monkeypatch) -> None:
    """cassini-5ffi: start_run() had no now= seam of its own at all, so its
    internal `reap_expired()` call (line ~2025) always read the REAL clock
    regardless of what now= a caller pinned anywhere else in the call graph --
    the exact gap that kept letting tests/data/qay8_write_side.json decay
    under real wall-clock time even after cassini-ay66 collapsed
    reap_expired()'s own two internal clocks into one.

    Proven the same way cassini-ay66 proved it for _reap_candidates(): call
    start_run() twice with now= pinned to the SAME instant, while the module's
    own `datetime` (what an un-injected, real-clock read would see) is swapped
    a full day forward between the two calls. If start_run()'s internal
    reap_expired() call is genuinely driven by the now= a caller passes IN,
    not by the real clock, the argv it issues cannot differ between the two
    calls. Before start_run() took a now= parameter at all, this failed with a
    bare TypeError -- the injection point did not exist, so a caller had no
    way to pin it in the first place.
    """
    recorded = _driver_calls("start_run")
    assert recorded, "no recorded calls for start_run; re-record the fixture"
    ids = _recording()["ids"]
    session = ids["corpse_wid"].removeprefix("sa-cap").removesuffix("c")

    # Same non-clock stand-ins the parametrized guard above uses for this
    # driver (image fingerprint, box push, transport, source root) -- none of
    # them are what this test is about, so they are pinned rather than
    # exercised.
    monkeypatch.setattr(images, "supervisor_image_fingerprint", lambda root=None: ids["src_fingerprint"])
    monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
    monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
    monkeypatch.setattr(lifecycle, "runtime_docker_socket", lambda: "/var/run/docker.sock")
    monkeypatch.setattr(
        runtime,
        "_run_remote",
        lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": "0\n", "stderr": ""})(),
    )
    monkeypatch.setattr(images.srccache, "resolved_source_root", lambda **kw: f"/tmp/capture-build-{session}")
    monkeypatch.setattr(lifecycle.top, "host_stats", lambda: _ROOMY_BOX)

    def _issue(real_clock_reads_as: datetime, pinned_now: datetime) -> list[list[str]]:
        issued: list[list[str]] = []
        fake, _ = _replayer(recorded, issued)
        monkeypatch.setattr(daemon, "_cli", fake)
        # Stands in for "whatever real wall-clock time it happens to be" --
        # a second, un-injected clock read inside start_run()'s call graph
        # would see THIS, not `pinned_now`.
        monkeypatch.setattr(lifecycle, "datetime", _frozen_clock(real_clock_reads_as))
        launch_mod.start_run(
            capabilities.observer(),
            capabilities.mutator(),
            wid=ids["started_wid"],
            worktree=ids["started_wid"],
            branch="feat/capture",
            run_id=ids["started_run_id"],
            base="/tmp/capture-unused-base",
            workdir="/tmp/capture-unused-workdir",
            suites=("unit",),
            command=["true"],
            now=pinned_now,
        )
        return issued

    pinned = _frozen_now()
    far_future_real_clock = pinned + timedelta(days=1)

    first = [_normalised(a) for a in _issue(pinned, pinned)]
    second = [_normalised(a) for a in _issue(far_future_real_clock, pinned)]

    assert first == second, (
        "start_run() issued a different query sequence when only the real clock moved, with the now= "
        "it was given pinned to the same instant both times -- its internal reap_expired() call is "
        "still reading real wall-clock time somewhere instead of the now= its caller injected "
        "(cassini-5ffi)."
    )


class TestTheCorpseBranchCanActuallyFire:
    """cassini-qay.8's other half: prove the branch is reachable at all.

    Reachability is not a detail here. A branch no test can enter is
    indistinguishable from a branch that works, which is how CORPSE_TTL sat at
    six times the living TTL — every test of the reaper's DECISIONS passed.

    Since cassini-rmo4.2 the corpse rule is the stopped-container case of the
    one expiry rule, `reaper.expiry()`: the recorded State.FinishedAt plus
    CORPSE_TTL. No candidate is rebuilt by hand any more: the recorded corpse
    itself is judged at instants relative to its own recorded exit.
    """

    def _corpses(self) -> list[reaper.Candidate]:
        """The recorded world's corpse, parsed by the real production parser.

        Keyed on the recorded wid rather than on any expiry, so the selection
        cannot drift with whatever plan() decides. Delegates to the
        module-level _corpse_candidates(): one parse of the recorded world,
        not two that could drift apart.
        """
        return _corpse_candidates()

    def test_the_recording_contains_an_exited_container_with_a_readable_age(self) -> None:
        """The fixture must carry a corpse, or the tests below prove nothing."""
        dead = self._corpses()
        assert dead, (
            "the recorded world has no exited container, so the corpse rule cannot be exercised from it; "
            "re-record with `python tests/capture.py --write-side`"
        )
        assert all(c.finished_at is not None for c in dead), f"the recorded corpse carries no exit time: {dead!r}"

    def test_an_old_corpse_is_planned_for_removal(self) -> None:
        """The rule fires — on the candidate the REAL parser built from the
        recorded listing, judged one CORPSE_TTL after its own recorded exit.
        Nothing is synthesised but the instant it is judged at."""
        for c in self._corpses():
            assert c.finished_at is not None
            planned = {x.name for x in reaper.plan([c], now=c.finished_at + reaper.CORPSE_TTL)}
            assert planned == {c.name}, (
                f"a container one CORPSE_TTL ({reaper.CORPSE_TTL}) past its exit was not planned for removal"
            )

    def test_a_fresh_corpse_is_spared(self) -> None:
        """The refusal, which is the half worth more. A reaper that removes
        everything passes the test above. At the instant the recording was
        reaped at, the corpse is a few seconds dead, and its label, stamped
        two hours in the past, condemns nothing."""
        dead = self._corpses()
        planned = [c.name for c in reaper.plan(dead, now=_frozen_now())]
        assert not planned, f"a container that exited moments ago was planned for removal: {planned}"
        # Read off the raw label: nothing in cassini/ reads it back since
        # cassini-rmo4.2, so only a test proving it decides nothing does.
        stamps = [datetime.fromisoformat(c.labels[lbl.EXPIRES]) for c in dead]
        assert all(s < _frozen_now() for s in stamps), (
            f"the recorded corpse's label is not stale, so sparing it proves nothing about the label: {stamps}"
        )

    def test_a_corpse_does_not_outlive_a_living_container(self) -> None:
        """The defect itself, as an invariant rather than a value.

        Asserted as a relation so it survives someone tuning either constant.
        """
        assert reaper.CORPSE_TTL <= lbl.DEFAULT_TTL, (
            f"CORPSE_TTL ({reaper.CORPSE_TTL}) exceeds the living TTL ({lbl.DEFAULT_TTL}); a dead "
            "container would outlive a running one"
        )


class TestTheReaperUsedTheRightVerbOnARealDaemon:
    """What reap_expired ISSUED, observed against a live daemon for the first time.

    lifecycle.py's own comment states the trap and, until this recording, nothing
    tested it:

        The verb follows the KIND. `docker rm -f <network>` fails, and with
        check=False that failure is indistinguishable from a reaper that decided
        not to act — which is precisely how a listing that returned no networks
        went unnoticed.

    A wrong verb here is silent by construction. No exception, no non-zero exit
    the caller looks at, no log line: the resource simply stays, and the reaper
    reports it as removed. Recording the reaper against a disposable world is the
    only way to see the difference, because the distinguishing evidence is the
    daemon's response, which nothing in-process ever examines.
    """

    def _reaper_calls(self) -> list[dict]:
        calls = _driver_calls("reap_expired")
        assert calls, "reap_expired was not recorded; re-record with `python tests/capture.py --write-side`"
        return calls

    def _issued_today(self) -> list[list[str]]:
        """What reap_expired issues NOW, replayed over the recorded listings.

        The distinction between this and _reaper_calls() is the difference
        between a guard and a museum. _reaper_calls() reports what the reaper did
        the day the fixture was made; this reports what it would do today, given
        the same replies. Only the second can fail when someone changes the code.
        """
        issued: list[list[str]] = []
        fake, _ = _replayer(self._reaper_calls(), issued)
        real_cli = daemon._cli
        daemon._cli = fake  # type: ignore[assignment]
        try:
            # now=_frozen_now() reaps at the instant the recording was reaped
            # at (cassini-rmo4.2), the one clock reaper.plan() compares every
            # derived expiry with — see _frozen_now()'s docstring. No
            # monkeypatching of any module's `datetime` needed.
            reap.reap_expired(capabilities.observer(), capabilities.mutator(), now=_frozen_now())
        finally:
            daemon._cli = real_cli  # type: ignore[assignment]
        return issued

    def test_the_reaper_actually_removed_something(self) -> None:
        """Otherwise every assertion below is vacuous.

        The first recording of this phase reaped NOTHING and looked fine: the
        world had been stamped ninety seconds earlier with a one-hour TTL, so
        plan() correctly returned an empty list and only the listings were
        captured. An empty reap is indistinguishable from a working one —
        cassini-qay.9, arriving in the recorder itself.
        """
        reaped = _recording()["ids"].get("reaped", "")
        assert reaped, (
            "the recording captured a reap that removed nothing, so the verbs below were never "
            "issued and testing them proves nothing. The recorded world must contain a resource built "
            "first and reaped at the instant its own expiry passes (ids['reap_now'])."
        )

    def test_a_network_is_removed_with_network_rm_and_never_with_rm_f(self) -> None:
        expired_net = _recording()["ids"]["expired_network"]
        verbs = [a for a in self._issued_today() if expired_net in a]
        assert verbs, f"the expired network {expired_net} was never acted on"
        for argv in verbs:
            assert argv[:2] == ["network", "rm"], (
                f"a network was removed with {argv[:2]} instead of ['network', 'rm']. "
                "docker fails that request, check=False swallows it, and the network survives while "
                "the reaper reports it gone — until the bridge address pool runs out."
            )

    def test_a_container_is_removed_with_rm_f_and_never_with_network_rm(self) -> None:
        """cassini-rmo4.1: `_reap_candidates`'s batched inspect call now covers
        EVERY name it lists (State.StartedAt is read for a running candidate
        too, not just the ones a corpse's FinishedAt used to be read for
        alone) -- so this expired container's name legitimately appears in
        that non-removal argv as well, and a bare `f"{expired}-pg" in a`
        would catch it too. Narrowed to argv actually shaped like a removal
        ('rm' or 'network'), the same distinction
        test_a_network_is_removed_with_network_rm_and_never_with_rm_f draws
        implicitly by there being no other verb a network name can appear in.
        """
        expired = _recording()["ids"]["expired_wid"]
        argvs = [a for a in self._issued_today() if f"{expired}-pg" in a and a[:1] in (["rm"], ["network"])]
        assert argvs, f"the expired container {expired}-pg was never acted on"
        for argv in argvs:
            assert argv[:2] == ["rm", "-f"], f"a container was removed with {argv[:2]} instead of ['rm', '-f']"

    def test_every_removal_the_daemon_was_asked_for_actually_succeeded(self) -> None:
        """rc=0 on the REAL daemon — the evidence check=False throws away.

        This is the assertion that could not exist before the recording. In
        production these calls pass check=False, deliberately: cleanup is a
        courtesy and must not fail someone's run. That choice is right and it
        also means nothing in production ever looks at the return code, so a
        systematically wrong verb would never surface. The recording is where
        that evidence gets kept.
        """
        failed = [(c["argv"], c["rc"], c["stderr"].strip()) for c in self._reaper_calls() if c["rc"] != 0]
        assert not failed, f"the daemon refused these removals and production would never have noticed: {failed}"


def test_the_recorded_world_is_one_the_recorder_built(monkeypatch) -> None:
    """The fixture must be leak-free — a committed capture of someone's laptop is a leak.

    An earlier fixture in this epic carried fifteen private paths from unrelated
    projects. It was caught before commit; this asserts the property instead of
    relying on the next reader to look.
    """
    ids = _recording()["ids"]
    session = ids["corpse_wid"].removeprefix("sa-cap").removesuffix("c")

    # ABSOLUTE PATHS only. The first version matched the substring "working_dir"
    # and flagged the --format TEMPLATE that asks for it — a query string, not a
    # path, and a false positive that would have taught the next reader to
    # loosen the assertion rather than trust it.
    # HOST paths only. /var/lib/postgresql/data is the tmpfs target INSIDE the
    # sidecar — a container-internal path that leaks nothing about this machine,
    # and the second false positive this assertion has produced. Both came from
    # reaching for "looks like a path" instead of "is a path on someone's disk".
    paths = re.findall(r"/(?:Users|home|srv)/[^\"\\\s,]*", FIXTURE.read_text())
    foreign = sorted({p for p in paths if "/tmp/capture-decoy/" not in p and session not in p})
    assert not foreign, (
        f"the recording carries paths the recorder did not create: {foreign[:5]}. "
        "A committed capture must contain only the world this recorder built."
    )


def test_every_recorded_call_carries_real_output() -> None:
    """A capture of empty replies would let every replay above pass vacuously.

    The freshness question in its cheapest form: a fixture recorded against a
    daemon that answered nothing looks identical to a healthy one, and every
    assertion built on it is green for the wrong reason.

    ANSWERED, not SUCCEEDED, and the distinction was learned from a real capture.
    The first version demanded rc == 0 everywhere and flagged ensure_sidecar's
    `network inspect`, which returns rc=1 with "No such network" on a cold start —
    the probe WORKING, and the branch that then creates the network. Demanding
    success would have forced a fixture in which the interesting path never runs.
    So the requirement is evidence of a real answer on either stream.
    """
    # NOT a per-call assertion, and the attempt to make it one is why. Two
    # recorded calls answer with silence and the silence IS the answer:
    # `ps -q -f name=^<pg>$` returns nothing when the sidecar is not running,
    # which is exactly the branch that then creates it; and the pg_isready wait
    # loop prints nothing when postgres comes up. Demanding output per call would
    # force a fixture in which neither path is exercised.
    #
    # The vacuity that actually matters is a recording where nothing answered at
    # all, and that is a per-DRIVER question.
    by_driver: dict[str, bool] = {}
    for c in _recording()["calls"]:
        by_driver[c["driver"]] = by_driver.get(c["driver"], False) or bool((c["stdout"] or "").strip())
    silent = sorted(d for d, spoke in by_driver.items() if not spoke)
    assert not silent, f"these drivers were recorded against a daemon that told them nothing: {silent}"


# Functions whose docker_cli calls this recording drives. Every OTHER call site
# in lifecycle.py (and, since cassini-ry7g.2, in the state.py and kill.py
# functions its reads moved to) is unguarded — a query nothing observes, which is the condition
# this whole file exists to reduce.
CAPTURED_FUNCTIONS = frozenset(
    {
        "reap_candidates",
        "compose_candidates",
        "find_supervisor",
        "compose_projects_for",
        "containers_for",
        "foreign_compose_projects",
        "ensure_sidecar",
        "remove_expired",
        # cassini-qay.8.1 — the remaining 15: the destructive and streaming callers.
        # The image checks' recorded drivers keep their names
        # ("_assert_image_matches_source", "ensure_image"); the reads moved to
        # images.py and the builds to the lifecycle functions below them
        # (cassini-ry7g.2).
        "assert_image_matches_source",
        "ensure_image",
        "confirm_image_digest",
        "worktree_image_build",
        "supervisor_image_build",
        "follow_supervisor",
        "run_slice_supervised",
        "remove_compose_stack",
        "kill_supervisor",
        "remove_stale_images",
        "start_run",
        # cassini-ry7g.2: the kill's reads moved to state.py and its removals
        # into these, driven by the same recorded "containers_for" and
        # "kill_supervisor" sequences.
        "supervisor_refs",
        "attributed",
        "compose_networks",
        "compose_volumes",
        "remove_for_kill",
        "remove_networks",
        "remove_volumes",
        # The reap's and the purge's sequences, driven by the recorded
        # "reap_expired" and "purge_stale_data" drivers: reap.py reads and
        # lifecycle.py removes.
        "reap_expired",
        "purge_stale_data",
        "observe_reap",
        # The slice's sequence (slices.py) and the removal it hands lifecycle,
        # driven by the recorded "run_slice_supervised" sequence.
        "_slice_output",
        "remove_slice",
        # The sidecar's sequence (sidecar.py, still "ensure_sidecar") and the
        # writes it hands lifecycle, driven by the two recorded sidecar drivers.
        "retire_unpublished_sidecar",
        "clear_sidecar_name",
        "create_sidecar_network",
        "replace_pre_migration_network",
        "start_sidecar",
        "sidecar_published_port",
        # The launch's sequence (launch.py: "start_run", "remove_compose_stack")
        # and the writes it hands lifecycle.
        "remove_previous_runs",
        "remove_project_containers",
    }
)

# Where the captured functions live. The reads lifecycle.py used to make
# itself moved to state.py, the kill's sequence to kill.py, the follow's to
# follow.py, the reap's and purge's to reap.py, the slice's to slices.py, the
# sidecar's to sidecar.py, the launch's to launch.py and the image checks' to
# images.py (cassini-ry7g.2); a query that moved module is still a query this
# recording must watch.
_SCANNED = (lifecycle, state, kill, follow, reap, slices, sidecar, launch_mod, images)

# Measured, not estimated: all 38 of the docker_cli call sites in lifecycle.py
# sit inside the functions above (cassini-qay.8.1 closed 15; cassini-qay.19
# added one new site, foreign_compose_projects, and captured it immediately
# rather than let a fresh function go unguarded on day one; cassini-fudf added
# five — containers_for's workdir-bounded project expansion plus the batched
# _inspect_labels/_state_of reads — and captured them in the same commit,
# because THE canonical ownership lookup shipping unobserved would be the
# sharpest possible version of the gap this file exists to close).
#
# A RATCHET rather than a target. It may only go UP, because the failure it
# prevents is someone adding a query nobody watches — the exact way this gap
# opened. Stated as a number the suite checks rather than only in a ticket,
# because a coverage claim that lives in a bead is one nobody re-checks.
CAPTURED_SITES_FLOOR = 38


def _docker_cli_sites() -> dict[str, int]:
    """Every daemon QUERY lifecycle.py issues, by enclosing function.

    Counts the raw `docker_cli(` sites AND the `_OBSERVER.`/`_MUTATOR.` calls
    that replace them under cassini-ry7g.1. Following the capability rather
    than the function name is what keeps this ratchet meaning the same thing
    across that migration: a query moved behind a typed method is still a
    query this function issues, and it must stay as visible to this count as
    it was as raw argv. Scanning only for `docker_cli(` would have let the
    floor fall by eleven while nothing actually became less observed.
    """
    counts: dict[str, int] = {}
    for module in _SCANNED:
        fn = "<module>"
        for line in pathlib.Path(module.__file__).read_text().splitlines():
            if line.startswith("def "):
                fn = line.split("(")[0][4:]
            if re.search(r"(?<![.\w])docker_cli\(", line) or re.search(
                r"(?<![.\w])(?:_OBSERVER|_MUTATOR|observer|mutator)\.\w+\(", line
            ):
                counts[fn] = counts.get(fn, 0) + 1
    return counts


def test_the_share_of_queries_under_guard_never_shrinks() -> None:
    """A ratchet on coverage, and a standing report of what is still unwatched.

    The point is not the number. It is that adding a docker query to an unguarded
    function is currently free and silent, and this makes it cost a deliberate
    decision — either drive the new function from tests/capture.py, or lower a
    floor in a diff someone has to read.
    """
    sites = _docker_cli_sites()
    guarded = sum(n for fn, n in sites.items() if fn in CAPTURED_FUNCTIONS)
    assert guarded >= CAPTURED_SITES_FLOOR, (
        f"only {guarded} of {sum(sites.values())} docker_cli sites are under guard, down from "
        f"{CAPTURED_SITES_FLOOR}. A query that nothing observes is how the --filter defect survived "
        f"650 tests. Unguarded: {sorted(fn for fn in sites if fn not in CAPTURED_FUNCTIONS)}"
    )


def test_every_captured_function_still_exists() -> None:
    """The other direction, so the ratchet cannot be satisfied by a stale name.

    A one-way guard rots: rename a function and it silently drops out of the
    numerator while the floor keeps passing on whatever is left.
    """
    missing = sorted(fn for fn in CAPTURED_FUNCTIONS if not any(hasattr(m, fn) for m in _SCANNED))
    assert not missing, f"the coverage list names functions no scanned module has any more: {missing}"


def _live_build_argv(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "Dockerfile.supervisor").write_text("FROM scratch\n")
    context = tmp_path / "private-context"
    shutil.copytree(source, context)
    argv = list(
        next(call["argv"] for call in _driver_calls("_assert_image_matches_source") if call["argv"][0] == "build")
    )
    argv[argv.index("-f") + 1] = str(context / "Dockerfile.supervisor")
    argv[argv.index("--build-arg") + 1] = "CASSINI_SRC_FINGERPRINT=" + fingerprint.image_fingerprint(root=str(context))
    argv[-1] = str(context)
    return source, context, argv


def test_a_valid_private_build_replays_historical_values_without_stubbing_hashes(tmp_path):
    source, _, argv = _live_build_argv(tmp_path)
    recorded = next(call for call in _driver_calls("_assert_image_matches_source") if call["argv"][0] == "build")
    issued = []
    replay, pending = _replayer([recorded], issued, supervisor_source=source)
    replay(argv)
    assert not pending
    assert _normalised(issued[0]) == _normalised(recorded["argv"])


@pytest.mark.parametrize("corruption", ["source-context", "wrong-dockerfile", "wrong-fingerprint", "changed-copy"])
def test_replay_checks_real_build_relationship_before_normalising(tmp_path, corruption):
    source, context, argv = _live_build_argv(tmp_path)
    if corruption == "source-context":
        argv[-1] = str(source)
        argv[argv.index("-f") + 1] = str(source / "Dockerfile.supervisor")
    elif corruption == "wrong-dockerfile":
        argv[argv.index("-f") + 1] = str(source / "Dockerfile.supervisor")
    elif corruption == "wrong-fingerprint":
        argv[argv.index("--build-arg") + 1] = "CASSINI_SRC_FINGERPRINT=0000000000000000"
    else:
        (context / "Dockerfile.supervisor").write_text("FROM changed\n")
    recorded = next(call for call in _driver_calls("_assert_image_matches_source") if call["argv"][0] == "build")
    replay, _ = _replayer([recorded], [], supervisor_source=source)
    with pytest.raises(ReplayViolation):
        replay(argv)


@pytest.mark.parametrize("flag", ["-f", "--build-arg", "-t"])
def test_build_value_normalisation_preserves_required_flags(tmp_path, flag):
    _, _, argv = _live_build_argv(tmp_path)
    corrupted = list(argv)
    at = corrupted.index(flag)
    del corrupted[at : at + 2]
    assert _normalised(corrupted) != _normalised(argv)


def test_build_value_normalisation_preserves_fingerprint_key(tmp_path):
    _, _, argv = _live_build_argv(tmp_path)
    corrupted = list(argv)
    at = corrupted.index("--build-arg") + 1
    corrupted[at] = corrupted[at].replace("CASSINI_SRC_FINGERPRINT=", "WRONG_FINGERPRINT=")
    assert _normalised(corrupted) != _normalised(argv)


def test_capture_snapshot_prefix_keeps_session_ownership_and_restores_real_staging(tmp_path, monkeypatch):
    from cassini import fsutil

    private_temp = tmp_path / "Users" / "recorder" / "tmp"
    private_temp.mkdir(parents=True)
    monkeypatch.setattr(tempfile, "tempdir", str(private_temp))
    real_staging = fsutil.staging_dir
    session = "test-capture-session"
    with pytest.raises(RuntimeError, match="test unwind"):
        with capture._session_supervisor_staging(session):
            with fsutil.staging_dir("supervisor-source") as staged:
                assert staged.parent == private_temp
                assert session in staged.name
                assert staged.is_dir()
                (staged / "proof").write_text("real filesystem staging\n")
            assert not staged.exists()
            raise RuntimeError("test unwind")
    assert fsutil.staging_dir is real_staging


def test_build_value_normalisation_preserves_supervisor_tag_and_other_builds(tmp_path):
    _, _, argv = _live_build_argv(tmp_path)
    different = list(argv)
    different[different.index("-t") + 1] = "an-unrelated-image"
    normalised = _normalised(different)
    assert normalised == different
    assert normalised != _normalised(argv)
