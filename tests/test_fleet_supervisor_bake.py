"""The supervisor image baked into the fleet snapshot (cassini-2i57.19).

Every fresh fleet server builds cassini's own supervisor image at its first
run: 78-96 s on a Hetzner ccx63 (the investigation of 2026-11-23,
.claude/code-review/fleet-231123/hetzner-investigation.md), which the AWS
cold runs paid too. A launch builds it from the client's checkout of
cassini's main -- the clone `srccache.py` keeps, fingerprinted by
`cassini/fingerprint.py` and stamped on the image as
`cassini.src-fingerprint` (images.assert_image_matches_source) -- so the
bake now builds that image once on the builder, from the same main and
stamped with the same fingerprint, and a first run whose client holds that
main finds the image current and builds nothing.

The repository is private, so the builder's guest fetches nothing: the bake
itself ships the controller's checkout of the source to the builder over
ssh and runs the launch's own build on the builder's rootless daemon
(fleet/source.py's SshSupervisorBuild, through ports.SupervisorBuild),
while the builder's own step waits for the image and refuses one whose
stamp is not the fingerprint the bake resolved -- no credential ever enters
the guest, as nowhere else in the fleet.

The questions, and the tests that answer them:

    which cassini?              the checkout of the main the launch's own source cache
                                holds, read through the bake's port, with that tree's
                                image fingerprint
    cassini cannot be read?     nothing baked, exit 1, as for the profile's repository
    what reaches the builder?   the tree itself, rsynced from the controller's checkout
                                to ~/cassini-fleet-bake-supervisor and built there by
                                the launch's own build argv on the rootless daemon;
                                the tree is taken off the box again once the image is
                                built and stamped
    the source moved?           nothing ships: the fingerprint is re-read first, so a
                                stamp can never name a tree the content is not
    a daemon that never answers? the build gives up within its own bound, shipping
                                nothing
    an image wrongly stamped?   the build refuses it and takes its tree off the box;
                                the builder's step refuses it too: the seal's marker
                                is never reached, and nothing is imaged
    an image that never came?   the builder's step fails on its own bound: the builder
                                never powers off, and nothing is imaged
    a build that failed?        the bake fails with the build's own evidence, the
                                builder is deleted, nothing is imaged
    the first run after the bake?  no supervisor build when the client's main is the
                                baked one; a client on another main still builds it --
                                the reuse must never serve a supervisor from the wrong
                                source
"""

from __future__ import annotations

import pathlib
import shlex
import shutil
import subprocess
from collections.abc import Mapping
from typing import Any

import pytest

from cassini import daemon, lifecycle, srccache
from cassini.fingerprint import image_fingerprint
from cassini.fleet import bake, domain
from cassini.fleet import context as context_mod
from tests.fleet_cassini import FINGERPRINT
from tests.fleet_cassini import source as supervisor_source
from tests.fleet_world import World

# The statuses a newly created builder reports on successive listings: it
# boots, runs its cloud-init, and powers itself off.
BOOTS_AND_POWERS_OFF = ["initializing", "running", "running", "off"]
# The image a run's supervisor runs: lifecycle's own name for it.
SUPERVISOR = lifecycle.SUPERVISOR_IMAGE
# The ask SshSupervisorBuild makes of the builder's rootless daemon while
# it waits for the daemon cloud-init brings up.
# Source-flow tests inject replies at the transport; the separate shell-level
# builder boundary tests exercise this script itself with an executable Docker.
DAEMON_ASK = daemon._BUILDER_PROBE  # noqa: SLF001
BUILDER_ENDPOINT = "unix:///run/user/1000/docker.sock"
BUILDER_IDENTITY = BUILDER_ENDPOINT + '\nbuilder-one|daemon-one|["name=rootless"]\n'
BUILDER_ENV = "unset DOCKER_HOST DOCKER_CONTEXT DOCKER_TLS_VERIFY DOCKER_CERT_PATH BUILDX_BUILDER BUILDKIT_HOST; "
# Where the shipped tree lands on the builder, and what leaves it: the
# build's context, gone again once the image is built and stamped.
BUILDER_DIR = "~/cassini-fleet-bake-supervisor"
BUILDER_SHELL_PATH = '"$HOME"/cassini-fleet-bake-supervisor'


@pytest.fixture(autouse=True)
def salesagent(world) -> None:
    """The repository every CLI bake here resolves its salesagent source
    from, as tests/test_fleet_bake.py's own fixture does; the supervisor's
    stand-in the World itself makes."""
    return world.salesagent()


def _supervisor(world: World) -> bake.SupervisorSource:
    """The supervisor source the command resolves now: what a bake here
    pre-builds the supervisor image from, and what a launch's fingerprint
    check reads the same main through."""
    return bake.resolve_supervisor(context_mod.build())


def _guest(tmp_path: pathlib.Path, world: World, **kw):
    """The builder as the pre-build sees it (tests/test_fleet_bake.py's
    Guest), its docker fake answering the supervisor image's inspect with
    the stamp a test names: the guest fetches nothing of cassini's, so the
    stand-in serves only the controller side."""
    from tests.test_fleet_bake import Guest

    return Guest(tmp_path, world.salesagent(), **kw)


def _prebuild(world: World, supervisor: bake.SupervisorSource) -> str:
    """The pre-build script of a bake of this world's salesagent head and
    `supervisor`, as the builder's step writes it."""
    from tests.fleet_salesagent import FIXED_TREE_INPUTS
    from tests.fleet_salesagent import source as salesagent_source
    from tests.test_fleet_bake import _pool_obj, _prebuild_script

    head = world.salesagent().head
    text = bake.builder_user_data(
        _pool_obj(world), "bake-burst-1", salesagent_source(head, FIXED_TREE_INPUTS), supervisor
    )
    return _prebuild_script(text)


# --- which cassini ------------------------------------------------------------------------


def test_the_bakes_supervisor_source_is_the_cassini_main_the_launch_reads(world):
    """The checkout is the one the launch's own source cache holds
    (srccache.py, the clone its fingerprint check hashes), and the
    fingerprint is that tree's image fingerprint: read through the bake's
    port, the same resolution a launch's check makes, so an image
    pre-built from them is current exactly for the clients whose cache
    holds the same main."""
    world.make()
    resolved = _supervisor(world)

    assert resolved.root == srccache.resolved_source_root()
    assert resolved.fingerprint == image_fingerprint(root=srccache.resolved_source_root())


def test_a_cassini_the_bakes_cache_cannot_read_bakes_nothing_and_exits_1(world, monkeypatch):
    """No clone and a remote that cannot be cloned: the bake fails as it
    does for the profile's repository, exit 1, with nothing created."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    before = world.read()
    monkeypatch.setattr(srccache, "REMOTE_URL", str(world.tmp / "nowhere"))

    result = world.cli("bake", "--apply")

    assert result.exit_code == 1, result.output
    assert "no image baked" in result.output and "cassini" in result.output
    assert world.read() == before


# --- the build the bake itself drives, on the builder over ssh ---------------------------


class _Transport:
    """runtime.run_remote and sync.rsync_push_tree as recording fakes: the
    commands the build runs on the builder and the tree it ships, each
    command answered by the script a test hands it (rc, stdout, stderr),
    so a test drives the builder's daemon, build and inspect by name. The
    host every command ran on is kept with it, as the fence's transport
    keeps the machine it addressed (cassini-9rx5.5); the files a push
    carried are read at push time, so a test can prove exactly what left
    this machine, whatever the tree it was copied from does next; and
    `on_command` runs before each command is answered, so a test can move
    the world while the build waits."""

    def __init__(
        self,
        answers: Mapping[str, tuple[int, str, str]] | None = None,
        *,
        push_failure: str | None = None,
        on_command: Any = None,
    ) -> None:
        self.commands: list[tuple[str, str]] = []
        self.pushes: list[tuple[str, str, str]] = []
        self.pushed_files: dict[str, dict[str, str]] = {}
        self.answers = dict(answers or {})
        self.push_failure = push_failure
        self.on_command = on_command

    def run_remote(self, cmd: str, *, host: str | None = None, **_: Any) -> subprocess.CompletedProcess:
        self.commands.append((host or "", cmd))
        if self.on_command is not None:
            self.on_command(cmd)
        rc, out, err = self.answers.get(cmd, (0, BUILDER_IDENTITY if cmd == DAEMON_ASK else "", ""))
        return subprocess.CompletedProcess(cmd, rc, out, err)

    def rsync_push_tree(self, host: str, local_dir: str, remote_dir: str) -> str | None:
        self.pushes.append((host, local_dir, remote_dir))
        self.pushed_files[local_dir] = {
            str(p.relative_to(local_dir)): p.read_text() for p in pathlib.Path(local_dir).rglob("*") if p.is_file()
        }
        return self.push_failure


class _Clock:
    """time as the build's wait sees it, spent as the wait itself spends
    it: every monotonic reading moves `step` (the wait's own bookkeeping
    around each ask and each sleep), and `sleep` moves by what it slept,
    so a wait whose ask keeps failing walks to its deadline through its
    real schedule of asks and sleeps instead of jumping past it -- and the
    clock it stops on says whether the wait kept its bound."""

    def __init__(self, step: float) -> None:
        self.now = 0.0
        self.step = step
        self.slept: list[float] = []

    def monotonic(self) -> float:
        self.now += self.step
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds


def _build(monkeypatch, transport: _Transport, *, fingerprint: str | None = None, clock: _Clock | None = None):
    """SshSupervisorBuild over the `transport` fakes: `fingerprint` stands
    in for what the copy of the source now hashes (the build fingerprints
    its own staged copy before it ships, so a test can move the source
    under the bake), `clock` for the wait's time."""
    from cassini import runtime, sync
    from cassini.fleet import source as source_mod
    from tests import capabilities

    monkeypatch.setattr(runtime, "_run_remote", transport.run_remote)
    monkeypatch.setattr(sync, "rsync_push_tree", transport.rsync_push_tree)
    if fingerprint is not None:
        monkeypatch.setattr(source_mod, "image_fingerprint", lambda root: fingerprint)
    if clock is not None:
        monkeypatch.setattr(source_mod, "time", clock)
    return source_mod.SshSupervisorBuild(capabilities.builder())


def _checkout(tmp_path: pathlib.Path) -> pathlib.Path:
    """A checkout of cassini's main as the source cache leaves it: the
    files a supervisor image builds from."""
    tree = tmp_path / "cassini-main"
    tree.mkdir()
    (tree / "Dockerfile.supervisor").write_text("FROM python:3.12-slim\n")
    (tree / "pyproject.toml").write_text('[project]\nname = "cassini"\n')
    (tree / "cassini").mkdir()
    (tree / "cassini" / "supervisor.py").write_text("# the supervisor the image runs\n")
    return tree


def test_the_bake_ships_the_tree_and_runs_the_launchs_own_build_on_the_builder(monkeypatch, tmp_path):
    """The tree the fingerprint was computed over is copied aside, shipped
    to the builder by rsync (sync.py, the one owner of the transport) and
    built there by the launch's own build on the rootless daemon -- the
    same Dockerfile, the same stamping argument, the same tag a first
    run's launch passes (lifecycle.supervisor_image_build) -- then the
    image is checked for the stamp the launch's check reads, and the tree
    is taken off the box again. What ships is the frozen copy, not the
    live checkout: the staging directory is gone once the build returns."""
    transport = _Transport()
    build = _build(monkeypatch, transport, fingerprint=FINGERPRINT)
    source = supervisor_source(root=str(_checkout(tmp_path)))

    why = build.build("fleet-builder-1", source, timeout_s=300.0)

    assert why is None, why
    [(host, staged, remote)] = transport.pushes
    assert (host, remote) == ("fleet-builder-1", BUILDER_DIR)
    assert staged != source.root, "the live checkout shipped, not the frozen copy"
    assert not pathlib.Path(staged).exists(), "the staging directory outlived the build"
    assert transport.pushed_files[staged]["Dockerfile.supervisor"] == "FROM python:3.12-slim\n"
    assert {host for host, _ in transport.commands} == {"fleet-builder-1"}
    the_build = (
        f"cd {BUILDER_SHELL_PATH} || exit $?; {BUILDER_ENV}"
        f"docker --host {BUILDER_ENDPOINT} build -q -f Dockerfile.supervisor"
        f" --build-arg CASSINI_SRC_FINGERPRINT={FINGERPRINT} -t cassini-supervisor ."
    )
    inspect = (
        BUILDER_ENV
        + f"docker --host {BUILDER_ENDPOINT} image inspect cassini-supervisor | grep -q "
        + shlex.quote(f'"cassini.src-fingerprint": "{FINGERPRINT}"')
    )
    assert [cmd for _, cmd in transport.commands] == [
        DAEMON_ASK,
        f"mkdir -p {BUILDER_SHELL_PATH}",
        DAEMON_ASK,
        the_build,
        DAEMON_ASK,
        inspect,
        f"rm -rf {BUILDER_SHELL_PATH}",
    ]


def test_the_shipped_tree_is_the_frozen_copy_not_the_live_checkout(monkeypatch, tmp_path):
    """The stamp names the content, and the source cache resets itself
    under its readers (srccache.py refreshes the checkout on every read,
    hard): a main that moves while the build waits for the builder's
    daemon -- exactly when a concurrent run's refresh would strike --
    reaches nothing that ships, and the shipped tree still holds the
    resolved main's files. Shipping the checkout directly would stamp one
    main's fingerprint onto another's content: the wrong supervisor,
    wearing the right label."""
    tree = _checkout(tmp_path)

    # The cache's reader resets the checkout to a newer main while the
    # build waits for the builder's daemon.
    def reset_under_it(cmd: str) -> None:
        if cmd == DAEMON_ASK:
            (tree / "Dockerfile.supervisor").write_text("FROM python:3.13-slim\n")

    transport = _Transport(on_command=reset_under_it)
    build = _build(monkeypatch, transport, fingerprint=FINGERPRINT)

    why = build.build("fleet-builder-1", supervisor_source(root=str(tree)), timeout_s=300.0)

    assert why is None, why
    [(_, staged, _)] = transport.pushes
    assert staged != str(tree), "the live checkout shipped, not the frozen copy"
    assert transport.pushed_files[staged]["Dockerfile.supervisor"] == "FROM python:3.12-slim\n"
    assert (tree / "Dockerfile.supervisor").read_text() == "FROM python:3.13-slim\n", "the reset never happened"


def test_a_source_that_moved_since_the_bake_resolved_it_is_not_shipped(monkeypatch, tmp_path):
    """The source cache is refreshed by every reader, so a main that moved
    since the bake resolved it (before this build even copied it aside)
    would stamp a fingerprint the content does not have -- the wrong
    supervisor, wearing the right label. Nothing is shipped and nothing
    runs on the builder."""
    transport = _Transport()
    build = _build(monkeypatch, transport, fingerprint="f" * 16)

    why = build.build("fleet-builder-1", supervisor_source(root=str(_checkout(tmp_path))), timeout_s=300.0)

    assert why is not None and "moved since the bake resolved it" in why, why
    assert transport.pushes == []
    assert transport.commands == []


def test_a_daemon_that_never_answers_fails_the_build_within_its_bound(monkeypatch, tmp_path):
    """The builder's cloud-init brings its rootless daemon up while the
    build waits; one that never answers fails the build within the bake's
    own timeout -- every ask is bounded by the time the wait has left, and
    so is every sleep between asks, so the clock the wait stops on never
    passes its deadline by more than its own bookkeeping -- with nothing
    shipped to it, and the last ask's own refusal named in the why: a
    daemon that never came up and a builder that never answered must not
    read as the same thing."""
    transport = _Transport({DAEMON_ASK: (1, "", "docker: no such context: rootless")})
    clock = _Clock(2.0)
    build = _build(monkeypatch, transport, fingerprint=FINGERPRINT, clock=clock)

    why = build.build("fleet-builder-1", supervisor_source(root=str(_checkout(tmp_path))), timeout_s=120.0)

    assert why is not None, why
    assert "did not answer within 2 minutes" in why, why
    assert "the last ask said: docker: no such context: rootless" in why, why
    assert transport.pushes == []
    asks = [cmd for _, cmd in transport.commands if cmd == DAEMON_ASK]
    assert len(asks) > 1, "the wait never re-asked"
    # The bound: the deadline is the wait's first reading plus its
    # timeout, and the clock it stopped on passed that by at most the one
    # reading it takes to notice.
    deadline = clock.step + 120.0
    assert clock.now <= deadline + clock.step, (clock.now, deadline)
    assert all(s <= 15.0 for s in clock.slept)


def test_daemon_readiness_aborts_when_the_provider_reports_builder_failure(monkeypatch, tmp_path):
    transport = _Transport({DAEMON_ASK: (255, "", "ssh: Connection refused")})
    clock = _Clock(2.0)
    build = _build(monkeypatch, transport, fingerprint=FINGERPRINT, clock=clock)

    def check_builder():
        raise RuntimeError("provider reports builder failed")

    with pytest.raises(RuntimeError, match="provider reports builder failed"):
        build.build(
            "fleet-builder-1",
            supervisor_source(root=str(_checkout(tmp_path))),
            timeout_s=120.0,
            check_builder=check_builder,
        )

    assert clock.now < 30 and transport.commands and not transport.pushes


def test_a_source_that_could_not_reach_the_builder_leaves_no_tree_on_it(monkeypatch, tmp_path):
    """The copy failed on the way to the builder: the flow's why names
    rsync's own evidence, and the private source still leaves the builder
    -- the clean-up runs on every path once the directory was made, not
    only the successful one."""
    transport = _Transport(push_failure="rsync to fleet-builder-1 exited 23: connection closed")
    build = _build(monkeypatch, transport, fingerprint=FINGERPRINT)

    why = build.build("fleet-builder-1", supervisor_source(root=str(_checkout(tmp_path))), timeout_s=300.0)

    assert why is not None and "could not reach the builder" in why, why
    assert "connection closed" in why, why
    assert [cmd for _, cmd in transport.commands][-1] == f"rm -rf {BUILDER_SHELL_PATH}"


def test_a_build_that_fails_on_the_builder_is_refused_with_its_evidence_and_leaves_no_tree(monkeypatch, tmp_path):
    """The image did not build: the build's own last line is the why, so
    the bake's clean-up (which deletes the builder) can be read against
    what docker actually said; and the shipped source still leaves the
    builder, whatever the build did with it."""
    the_build = (
        f"cd {BUILDER_SHELL_PATH} || exit $?; {BUILDER_ENV}"
        f"docker --host {BUILDER_ENDPOINT} build -q -f Dockerfile.supervisor"
        f" --build-arg CASSINI_SRC_FINGERPRINT={FINGERPRINT} -t cassini-supervisor ."
    )
    transport = _Transport({the_build: (1, "", "ERROR: failed to solve: no Dockerfile.supervisor")})
    build = _build(monkeypatch, transport, fingerprint=FINGERPRINT)

    why = build.build("fleet-builder-1", supervisor_source(root=str(_checkout(tmp_path))), timeout_s=300.0)

    assert why is not None, why
    assert "was not built on the builder" in why and "no Dockerfile.supervisor" in why, why
    assert [cmd for _, cmd in transport.commands][-1] == f"rm -rf {BUILDER_SHELL_PATH}"


def test_an_image_without_the_named_stamp_is_refused_and_the_tree_still_goes(monkeypatch, tmp_path):
    """An image that built but carries no matching stamp would leave every
    first run rebuilding the supervisor -- the bake would have bought
    nothing: the build refuses it, and the tree it shipped is taken off the
    box either way."""
    inspect = (
        BUILDER_ENV
        + f"docker --host {BUILDER_ENDPOINT} image inspect cassini-supervisor | grep -q "
        + shlex.quote(f'"cassini.src-fingerprint": "{FINGERPRINT}"')
    )
    transport = _Transport({inspect: (1, "", "")})
    build = _build(monkeypatch, transport, fingerprint=FINGERPRINT)

    why = build.build("fleet-builder-1", supervisor_source(root=str(_checkout(tmp_path))), timeout_s=300.0)

    assert why is not None and "does not carry the named fingerprint" in why, why
    assert [cmd for _, cmd in transport.commands][-1] == f"rm -rf {BUILDER_SHELL_PATH}"


# --- a build that failed: the bake's own clean-up ----------------------------------------


def test_a_supervisor_build_that_failed_fails_the_bake_and_deletes_the_builder(world):
    """The build the bake drove over ssh failed -- the tree could not
    reach the builder, the daemon never answered, the image did not build:
    the bake fails with its why, the builder is deleted by the clean-up
    every exit path takes, and nothing is imaged."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF, supervisor_build_error="the source could not reach the builder")

    result = world.cli("bake", "--apply")

    assert result.exit_code == 1, result.output
    assert "the source could not reach the builder" in result.output
    state = world.read()
    assert state["images"] == [] and state["servers"] == []
    assert world.deleted()
    from cassini.fleet import sshconfig

    assert "Host fleet-bake-" not in sshconfig.default_path().read_text()


# --- the builder's step, as the runner runs it -------------------------------------------


def test_the_builders_step_waits_for_the_image_and_checks_its_stamp(world, tmp_path):
    """The step builds nothing itself (the bake ships the tree and runs
    the build over ssh): it waits for the image to appear on the rootless
    daemon -- the bake's own build puts it there while the step's other
    work runs -- then checks the image carries the stamp the launch's
    check reads, so a snapshot of this builder can serve no supervisor
    from the wrong source."""
    guest = _guest(tmp_path, world, stamp=FINGERPRINT)

    done = guest.run(_prebuild(world, supervisor_source()))

    assert done.returncode == 0, done.stderr
    calls = guest.calls()
    assert "image inspect cassini-supervisor" in " ".join(calls)
    assert not [c for c in calls if " build " in f" {c} " and SUPERVISOR in c], calls


def test_an_image_whose_stamp_is_not_the_named_fingerprint_fails_the_step(world, tmp_path):
    """The launch's check reads the label, not the tag: an image that
    arrived without the named fingerprint -- a Dockerfile that dropped its
    LABEL, say -- would leave every first run rebuilding the supervisor,
    so the step refuses and the builder is never imaged."""
    guest = _guest(tmp_path, world, stamp="deadbeefdeadbeef")

    done = guest.run(_prebuild(world, supervisor_source()))

    assert done.returncode != 0, done.stderr
    assert "image inspect cassini-supervisor" in " ".join(guest.calls()), "it never looked at the image"


def test_an_image_that_never_arrives_fails_the_step_on_its_own_bound(world, tmp_path):
    """The bake's build died before the image existed: the step waits for
    its own bound (720 asks of the daemon, five seconds apart -- an hour),
    then fails, so the builder never powers off and the bake's timeout
    deletes it. Here the wait's every ask is a fork of the fake docker,
    with sleep a shim, so the bound is reached at once."""
    guest = _guest(tmp_path, world)

    done = guest.run(_prebuild(world, supervisor_source()))

    assert done.returncode != 0, done.stderr
    asks = [c for c in guest.calls() if "image inspect cassini-supervisor" in c]
    assert len(asks) == 720, len(asks)


# --- the acceptance: the bake's script and the launch path -------------------------------


def test_a_server_from_a_fresh_bakes_image_launches_its_first_run_without_building_the_supervisor(world, tmp_path):
    """cassini-2i57.19's acceptance, over the bake's script and the launch
    path: the bake builds the supervisor image on the builder over ssh,
    stamped with the fingerprint of the cassini main it resolved, and the
    builder's step checks that stamp onto the image; the launch's own
    check -- the one decision every launch makes
    (lifecycle.rebuild_if_stale, through
    images.assert_image_matches_source), fed the stamp the bake's step
    checked and the fingerprint of the client's own source -- builds
    nothing. A client whose cassini source holds another main still builds
    it: the reuse must never serve a supervisor from the wrong source.

    The launch's check is driven with the two facts this chain produced
    rather than a daemon of its own: the stamp is the bake's, proven on
    the image by the step's own grep, and the current fingerprint is
    computed over the client's clone exactly as the launch computes it
    (images.assert_image_matches_source, supervisor_image_fingerprint)."""
    world.make(boot_statuses=BOOTS_AND_POWERS_OFF)
    supervisor = _supervisor(world)

    # The bake: the world records the ask it made of the builder -- the
    # alias of the builder it created, and the fingerprint of the main it
    # resolved, the same source a launch's own check reads.
    payload = world.json("bake", "--apply")
    assert payload["error"] is None, payload
    [created] = world.read()["created"]
    [asked] = [e for e in world.read()["events"] if e.startswith("supervisor-build ")]
    assert asked == f"supervisor-build {domain.alias_for(created['name'])} {supervisor.fingerprint}"

    # The builder's step, running the script the bake wrote: it waits for
    # the image the bake says it built and checks the stamp it carries.
    guest = _guest(tmp_path, world, stamp=supervisor.fingerprint)
    done = guest.run(_prebuild(world, supervisor))
    assert done.returncode == 0, done.stderr

    # The first run's launch: no build while the stamp the image carries is
    # the fingerprint of the client's own main.
    builds: list[object] = []

    def build() -> object:
        builds.append(object())
        return subprocess.CompletedProcess([], 0, "", "")

    current = image_fingerprint(root=srccache.resolved_source_root())
    assert current == supervisor.fingerprint, "the launch's fingerprint of the same main differs from the bake's"
    assert not lifecycle.rebuild_if_stale(SUPERVISOR, stamped=supervisor.fingerprint, current=current, build=build)
    assert builds == [], "a matching client source rebuilt the supervisor"

    # A client whose cassini source holds another main.
    other = tmp_path / "another-main"
    shutil.copytree(srccache.resolved_source_root(), other, symlinks=True)
    (other / "cassini" / "another_main.py").write_text("# another main\n")
    assert lifecycle.rebuild_if_stale(
        SUPERVISOR, stamped=supervisor.fingerprint, current=image_fingerprint(root=str(other)), build=build
    )
    assert len(builds) == 1, "a client on another main did not rebuild the supervisor"


@pytest.mark.parametrize(
    "error",
    [
        "ssh: Could not resolve hostname fleet-builder-1: Name or service not known",
        "Host key verification failed.",
    ],
)
def test_permanent_builder_connection_errors_fail_without_spending_bake_budget(monkeypatch, tmp_path, error):
    transport = _Transport({DAEMON_ASK: (255, "", error)})
    clock = _Clock(2.0)
    build = _build(monkeypatch, transport, fingerprint=FINGERPRINT, clock=clock)
    why = build.build("fleet-builder-1", supervisor_source(root=str(_checkout(tmp_path))), timeout_s=4500.0)
    assert why is not None and error in why
    assert len([cmd for _, cmd in transport.commands if cmd == DAEMON_ASK]) == 1
    assert clock.slept == []
    assert not transport.pushes


@pytest.mark.parametrize(
    "error", ["ssh: connect to host worker port 22: Connection refused", "Permission denied (publickey)."]
)
def test_builder_readiness_has_its_own_short_budget(monkeypatch, tmp_path, error):
    transport = _Transport({DAEMON_ASK: (255, "", error)})
    clock = _Clock(2.0)
    build = _build(monkeypatch, transport, fingerprint=FINGERPRINT, clock=clock)
    why = build.build("fleet-builder-1", supervisor_source(root=str(_checkout(tmp_path))), timeout_s=4500.0)
    assert why is not None and "within 5 minutes" in why
    assert clock.now <= 304
    assert len([cmd for _, cmd in transport.commands if cmd == DAEMON_ASK]) > 1
    assert not transport.pushes


@pytest.mark.parametrize(
    "error",
    [
        "ssh: Could not resolve hostname bake-builder.tail123.ts.net: Temporary failure in name resolution",
        "Permission denied (publickey).",
    ],
)
def test_a_joining_builders_dns_and_login_can_recover(monkeypatch, tmp_path, error):
    transport = _Transport()
    count = 0

    def reply(cmd):
        nonlocal count
        if cmd == DAEMON_ASK:
            count += 1
            if count <= 2:
                transport.answers[cmd] = (
                    255,
                    "",
                    error,
                )
            else:
                transport.answers.pop(cmd, None)

    transport.on_command = reply
    clock = _Clock(2.0)
    build = _build(monkeypatch, transport, fingerprint=FINGERPRINT, clock=clock)
    assert build.build("fleet-builder-1", supervisor_source(root=str(_checkout(tmp_path))), timeout_s=4500.0) is None
    assert len(clock.slept) == 2
    assert transport.pushes


def test_refused_rootless_identity_does_not_spend_the_readiness_budget(monkeypatch, tmp_path):
    transport = _Transport({DAEMON_ASK: (0, BUILDER_ENDPOINT + "\nbuilder-one|daemon-one|[]\n", "")})
    clock = _Clock(2.0)
    build = _build(monkeypatch, transport, fingerprint=FINGERPRINT, clock=clock)
    why = build.build("fleet-builder-1", supervisor_source(root=str(_checkout(tmp_path))), timeout_s=4500.0)
    assert why is not None and "not rootless" in why
    assert len([cmd for _, cmd in transport.commands if cmd == DAEMON_ASK]) == 1
    assert not clock.slept and not transport.pushes
