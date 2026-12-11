"""A run is a labelled container, not a process tree.

`setsid bash` on the box is invisible to everything but `pgrep` on that
machine, which is why "is this run live?" acquired four hand-synchronised
definitions in places that could not import each other. A container is visible
to the daemon, so the monitor, the ATTACH check and the reaper read one fact.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from cassini import daemon, fingerprint, images, kill, labels, lifecycle, runtime, sidecar, slices, state, supervisor
from cassini import launch as launch_mod
from tests import capabilities, conftest

# cassini-98u1: _assert_image_matches_source()'s `repo_root` default now
# resolves via srccache (a real git fetch) rather than `__file__` -- tests
# below pass this explicit, real checkout path instead, to stay offline and
# deterministic while still exercising the same rebuild/match/refuse logic.
_REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _scrub_git_env(monkeypatch):
    """supervisor.prepare_run_dir() shells out to a real `git init`/`git add`
    (cwd=workdir) without passing its own env= -- it inherits whatever this
    process's environment holds, so this test file cannot hand it a scrubbed
    env= the way the other three git-invoking test files do for their own
    direct subprocess.run(['git', ...]) calls. Scrubbing the actual inherited
    environment here is the equivalent defense-in-depth (cassini-ux57): a
    GIT_DIR a hook exported into a linked-worktree commit would otherwise make
    that `git init`/`git add` retarget the REAL repo instead of tmp_path
    (cassini-84, ad6a895 fixed the hook-level cause). Autouse and harmless for
    tests in this file that never touch git -- there is nothing to unset."""
    for var in conftest.GIT_ENV_LEAK_VARS:
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def docker_argv(tmp_path, monkeypatch):
    log = tmp_path / "argv.log"
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    fake = fake_bin / "docker"
    # cassini-unhj (identity roadmap step 4): `_assert_image_matches_source()`
    # now ends with a REAL `docker image inspect <image>` round trip through
    # this same fake binary (`images.confirm_image_digest()`), asking what the
    # daemon actually has -- a blanket "log and exit 0 with empty stdout"
    # reply is indistinguishable from a JSON parse failure to that code, so
    # every test in this file that reaches it via `launch()` would raise.
    # `image inspect` now means TWO different queries sharing `$1 $2`: the
    # ORIGINAL stamp read (`--format ...`, expects PLAIN rendered text --
    # left as empty output, unchanged, so the image still reads as
    # unstamped) and the new confirm-what-landed read (no --format, expects
    # a JSON array with `.Id`) -- the flag's presence tells them apart, the
    # same way cassini's own code does.
    fake.write_text(
        '#!/bin/sh\nprintf "%s\\n" "$*" >> "$CASSINI_TEST_DOCKER_LOG"\n'
        'case "$1 $2" in\n'
        '  "image inspect")\n'
        '    case "$*" in\n'
        "      *--format*) : ;;\n"
        f'      *) printf \'[{{"Id":"sha256:{"a" * 64}"}}]\' ;;\n'
        "    esac\n"
        "    ;;\n"
        "esac\n"
        "exit 0\n"
    )
    fake.chmod(0o755)
    monkeypatch.setenv("CASSINI_LOCAL", "1")
    monkeypatch.setenv("CASSINI_TEST_DOCKER_LOG", str(log))
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
    # cassini-0t68: this file's `launch()` helper goes through
    # lifecycle.start_run(), which calls sync_mod.push_box_copy() for real
    # under CASSINI_LOCAL=1 -- a REAL local rsync/uv-tool-install against
    # this machine's shared ~/cassini mirror and install pointer, unblocked
    # by tests/conftest.py's network guard (it only blocks an ssh-bound
    # argv). Stubbed the same way tests/test_lifecycle.py's own docker_argv
    # fixture and tests/test_write_side_queries.py already do.
    monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
    monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
    # cassini-98u1: _assert_image_matches_source() (called even earlier in
    # start_run(), before push_box_copy() above) resolves its own root via
    # srccache.resolved_source_root() by default -- a real `git fetch`
    # against GitHub, same unstubbed-network-reach gap as push_box_copy's
    # own. Pointed at this real, local checkout instead (it genuinely has
    # Dockerfile.supervisor, so the function's own build/refuse logic runs
    # unchanged for tests that never override this).
    monkeypatch.setattr(images.srccache, "resolved_source_root", lambda **kw: str(_REPO_ROOT))
    # cassini-m2js: Kind.RUN's box-side launch lock reaches run_remote() for
    # real too now. Under CASSINI_LOCAL=1 that collapses to a REAL local
    # `bash -c`, and `base="/srv/sa-runs"` (this file's own default) is not
    # actually writable here -- unstubbed, every `launch()` call below would
    # retry for up to _RUN_LAUNCH_LOCK_TIMEOUT_S before giving up. Not what
    # any test in this file is about (see TestRunLaunchLockCloses... in
    # test_lifecycle.py for the dedicated coverage).
    monkeypatch.setattr(
        runtime,
        "_run_remote",
        lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": "0\n", "stderr": ""})(),
    )
    return lambda: log.read_text().splitlines() if log.exists() else []


# cassini-armt: what an ordinary, working full run minimally looks like from
# supervisor.run()'s point of view -- it produces a test-results directory of
# its own. That became load-bearing when supervisor.run() gained a full-run
# equivalent of the slice gate: a full run that produced NO results directory
# graded nothing, so it is now refused rather than reported as a success.
#
# Every test below that says `command=["true"]` and then asserts `code == 0`
# was, before that gate existed, quietly asserting the false green this bead
# closes. The ones whose subject is something else entirely (slot ordering,
# env plumbing, sidecar calls, log capture) use THIS instead, so their fixture
# means what they always intended it to mean -- an ordinary full run -- rather
# than accidentally exercising armt's own failure path. The stamp name is
# arbitrary; only its existence is read.
ORDINARY_FULL_RUN = ["bash", "-c", "mkdir -p test-results/innet_200826_1200"]


def launch(**kw):
    defaults = dict(
        wid="sa-aaa",
        worktree="salesagent-1210",
        branch="main",
        run_id="abcdef1234",
        base="/srv/sa-runs",
        workdir="/srv/sa-runs/sa-aaa",
        suites=("bdd",),
        command=["./run_all_tests.sh", "ci", "bdd"],
    )
    defaults.update(kw)
    return launch_mod.start_run(capabilities.observer(), capabilities.mutator(), **defaults)


class TestTheRunIsObservable:
    def test_the_supervisor_is_labelled_as_a_run(self, docker_argv):
        """kind=run is what lets a monitor tell a full run from an ad-hoc
        slice without inferring it from a stale-prone meta file."""
        launch()
        argv = next(c for c in docker_argv() if c.startswith("run -d"))
        assert f"{labels.OWNER}={labels.OWNER_VALUE}" in argv
        assert f"{labels.ROLE}=supervisor" in argv
        assert f"{labels.KIND}=run" in argv
        assert f"{labels.RUN_ID}=abcdef1234" in argv

    def test_it_is_detached(self, docker_argv):
        """A dead ssh connection, a closed lid or a killed agent harness must
        not take the run with it."""
        launch()
        assert any(c.startswith("run -d") for c in docker_argv())

    def test_its_name_identifies_the_worktree_and_run(self, docker_argv):
        name = launch()
        assert name == "sa-aaa-supervisor-abcdef12"


class TestItsClockIsLooserThanTheWorkItLaunches:
    def test_the_supervisor_expiry_exceeds_the_default_work_ttl(self, docker_argv):
        """The supervisor waits for a slot and may build an image before any
        work starts. Measuring that dead time as if it were work is what made
        the old '>1h = orphan' rule reap live runs mid-suite."""
        launch()
        argv = next(c for c in docker_argv() if c.startswith("run -d"))
        stamp = next(t for t in argv.split() if t.startswith(f"{labels.EXPIRES}="))
        from datetime import datetime, timedelta, timezone

        expires = datetime.fromisoformat(stamp.split("=", 1)[1])
        assert expires - datetime.now(timezone.utc) > labels.DEFAULT_TTL
        assert labels.SUPERVISOR_TTL_HOURS >= 2
        assert labels.DEFAULT_TTL == timedelta(hours=1)


class TestItCanCreateTheRunsOwnContainers:
    def test_the_daemon_socket_is_mounted(self, docker_argv):
        launch()
        argv = next(c for c in docker_argv() if c.startswith("run -d"))
        assert "/var/run/docker.sock:/var/run/docker.sock" in argv

    def test_the_run_directory_is_mounted(self, docker_argv):
        launch()
        argv = next(c for c in docker_argv() if c.startswith("run -d"))
        assert "/srv/sa-runs:/srv/sa-runs" in argv

    def test_it_passes_no_user_at_all(self, docker_argv):
        """Under rootless, container root IS the invoking user on the host.

        This test previously asserted the opposite — that `--user uid:gid` is
        always passed and is never 0:0 — because under a ROOT daemon a container
        running as root writes root-owned files into a shared tree. Rootless
        inverts it: uid 0 in the container maps to sacirunner outside, so passing
        a uid pair is at best redundant and at worst reintroduces the mismatch
        that made audit.log unwritable.

        Measured on the box before this changed:
            container uid 0  ->  host file uid=1003 gid=1003 (sacirunner)
        """
        launch()
        argv = next(c for c in docker_argv() if c.startswith("run -d"))
        assert "--user " not in argv, "a uid:gid pair is being manufactured again"
        assert "--group-add" not in argv, "the socket is user-owned; there is no group to join"


class TestThePayloadOrdersItsWorkCorrectly:
    def test_the_slot_is_released_before_the_manifest_is_written(self, tmp_path, monkeypatch):
        """Holding a scarce slot while writing a file holds it for no reason.
        The manifest is a statement about a run that has already finished.

        TWO writes since cassini-3jj6 -- the provisional record written the
        moment the exit code is known, and the final graded one -- and the
        claim this test makes covers both: the slot is released before ANY of
        them, so the ordering is asserted as "release first, writes after"
        rather than as one hardcoded pair that a second legitimate write turns
        red without saying anything about slot-holding."""
        order = []
        real_acquire = supervisor.slots.acquire

        import contextlib

        @contextlib.contextmanager
        def spy_acquire(*a, **kw):
            with real_acquire(*a, **kw) as slot:
                yield slot
            order.append("slot-released")

        monkeypatch.setattr(supervisor.slots, "acquire", spy_acquire)
        real_write = supervisor.manifest.write

        def spy_write(*a, **kw):
            order.append("manifest-written")
            return real_write(*a, **kw)

        monkeypatch.setattr(supervisor.manifest, "write", spy_write)

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=ORDINARY_FULL_RUN,
        )
        assert code == 0
        assert order[0] == "slot-released", f"a manifest was written while the slot was still held: {order}"
        assert set(order[1:]) == {"manifest-written"}, order
        assert order.count("manifest-written") == 2, (
            f"expected the provisional and the final write (cassini-3jj6), got {order}"
        )

    def test_the_suites_exit_code_is_recorded_not_swallowed(self, tmp_path):
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["false"],
        )
        assert code != 0
        assert supervisor.manifest.read_unchecked(str(tmp_path)).exit_code == code


class TestAProvisioningFailureStillWritesAManifest:
    """cassini-q1tg: run() (supervisor.py:191-343) had NO try/except at all
    between slot acquisition and its own manifest.write() -- every call in
    that section runs with check=True by default (runtime.docker_cli /
    run_remote), so ANY transient failure there -- a flaky build, a sidecar
    that never comes up, disk pressure -- raised an unhandled exception
    straight out of run(), leaving NO manifest, NO results_dirs, NO
    machine-readable cause whatsoever. That is indistinguishable from every
    OTHER cause of 'nothing arrived' (cassini-i480's own residual 'could not
    determine' branch), which is why a retry 'just working' read as
    unexplainable rather than as a transient that got recorded.

    These tests construct REAL failure points from this module's own
    fallible calls -- not a synthetic injection -- and prove the boundary:
    the manifest is still written, naming the failure, and the process's own
    exit code still reflects that something failed."""

    def _fake_docker_cli_pg_isready_never_comes_up(self, args, *, stream=False, check=True, timeout=None):
        """Models ensure_sidecar()'s own real shape: the network/container
        creation calls succeed (as they ordinarily do), but the exec'd
        pg_isready retry loop -- the ONE call in ensure_sidecar that is a
        realistic, observed-in-production failure (lifecycle.py:329-337,
        `check=True` by default) -- exits nonzero because postgres never
        became ready, exactly as a genuinely overloaded or misconfigured box
        would produce. docker_cli()'s own `capture_output=True` default (used
        by every one of these calls, unlike ensure_image's `stream=True`
        build) means the raised CalledProcessError carries real .stderr."""

        class R:
            def __init__(self, returncode=0, stdout="", stderr=""):
                self.returncode = returncode
                self.stdout = stdout
                self.stderr = stderr

        if args[0] == "image":
            # cassini-ld28: ensure_image() now reads a fingerprint LABEL off
            # this reply rather than just its returncode -- this JSON carries
            # no Config.Labels, so it reads as stamped="". Paired with the
            # `remote_source_fingerprint` stub below (also "") this still
            # short-circuits without ever reaching ensure_image()'s own
            # run_remote(check=True) build, which is the OTHER realistic
            # failure point this fix covers but is not what this specific
            # test is isolating.
            #
            # cassini-unhj: MUST be real JSON with a real .Id now, or
            # ensure_image()'s own new confirm-what-landed step
            # (images.confirm_image_digest()) refuses right here -- correctly, but
            # pre-empting the sidecar-readiness failure this test exists to
            # isolate, one call earlier.
            return R(returncode=0, stdout=json.dumps([{"Id": f"sha256:{'a' * 64}"}]))
        if args[:2] == ["network", "inspect"]:
            return R(returncode=1)  # cold start: no pre-existing network
        if args[0] == "exec":
            raise subprocess.CalledProcessError(
                1, args, output="", stderr="pg_isready: could not connect to server: Connection refused\n"
            )
        return R(returncode=0)

    def test_a_sidecar_that_never_becomes_ready_still_writes_a_manifest(self, tmp_path, monkeypatch):
        monkeypatch.setattr(daemon, "_cli", self._fake_docker_cli_pg_isready_never_comes_up)
        # cassini-ld28: ensure_image() now asks the box for a real content
        # fingerprint of its build context before trusting an existing image
        # -- a real `run_remote()` round trip this test isolates away from,
        # same as the fake docker_cli above isolates the daemon. "" matches
        # the fake's own unstamped reply, so ensure_image() still reads the
        # image as current and never reaches its own build.
        monkeypatch.setattr(lifecycle, "remote_source_fingerprint", lambda dest: "")

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-perr",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("integration",),
            command=["pytest", "tests/integration"],
            slice_suite="integration",
            worktree="perr-1",
            branch="main",
            # cassini-txgi.1: ensure_sidecar() now refuses outright with no
            # `db` -- this test is about the pg_isready FAILURE further
            # inside it, so real facts have to arrive first for that failure
            # to be the one actually reached.
            db=lifecycle.DbFacts(image="postgres:17-alpine", user="u", password="p", db="d", tmpfs_size="1g"),
        )

        assert code != 0, "a run pre-empted by an unhandled exception must not report success"
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None, (
            "the ONE durable record any reader trusts (cassini-8aob) was not written at all -- "
            "exactly the undiagnosable-dead-run shape this fix exists to close"
        )
        assert got.provisioning_error is not None, "a manifest was written but named no cause"
        assert "pg_isready" in got.provisioning_error and "Connection refused" in got.provisioning_error, (
            f"the daemon's own specific error text did not reach the recorded cause: {got.provisioning_error!r}"
        )
        assert got.exit_code == code

    def test_a_missing_command_binary_still_writes_a_manifest(self, tmp_path):
        """The non-slice path's own fallible call -- `subprocess.run(command,
        cwd=workdir, env=env)` at supervisor.py:265 -- raises FileNotFoundError
        (not a CalledProcessError) when the launcher's own command line names
        a binary absent from this box. A realistic 'bad host' failure, and a
        different exception TYPE than the sidecar scenario above -- proving
        the boundary is not narrowly typed to subprocess.CalledProcessError."""
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-perr2",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["cassini-q1tg-binary-that-does-not-exist-on-this-box"],
        )

        assert code != 0
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.provisioning_error is not None
        assert "cassini-q1tg-binary-that-does-not-exist-on-this-box" in got.provisioning_error


class TestAPermissionDeniedSlotFailsLoudlyNotAsOrdinaryBusy:
    """cassini-ecoa: slots.acquire()'s old `except OSError: continue` treated
    a permanent EACCES exactly like a slot someone else merely holds right
    now -- both just meant 'try the next one, then wait'. Under run()'s own
    wait=True default that meant queuing forever, narrating a wait that could
    never end. slots.SlotsPermissionDenied is a REAL permission failure here
    (chmod 0, not a synthetic exception raised by a stub), proving the
    boundary run() now has for it specifically -- not just that SOME
    exception eventually gets recorded."""

    def test_a_permission_denied_slot_fails_the_run_without_hanging(self, tmp_path, monkeypatch, capsys):
        supervisor.slots.provision(str(tmp_path), count=1)
        for path in supervisor.slots.slot_paths(str(tmp_path), 1):
            os.chmod(path, 0o000)
        # run() re-provisions on every call, which would silently restore
        # 0o644 (provision()'s own os.fchmod) and hide the very failure this
        # test exists to prove -- stubbed to a no-op so the chmod above is
        # what acquire() actually sees.
        monkeypatch.setattr(supervisor.slots, "provision", lambda *a, **k: None)
        try:
            code = supervisor.run(
                observer=capabilities.observer(),
                mutator=capabilities.mutator(),
                run_id="r1",
                wid="sa-eacces",
                base=str(tmp_path),
                workdir=str(tmp_path),
                suites=("unit",),
                command=["true"],
                max_parallel=1,
            )
        finally:
            for path in supervisor.slots.slot_paths(str(tmp_path), 1):
                os.chmod(path, 0o644)

        assert code != 0, "a permission failure must not report success"
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.provisioning_error is not None
        assert "permission" in got.provisioning_error.lower()

        # The specific branch, not the generic catch-all: a reader must see
        # this was a permanent failure that was not retried, not a bare
        # traceback indistinguishable from a transient one.
        printed = capsys.readouterr().out
        assert "not retrying" in printed, f"no distinct permission-denied message: {printed!r}"


class TestResultsDirsAreEnumeratedFromABeforeAfterSnapshot:
    """cassini-8aob: the manifest's own statement of which of its workdir's
    test-results/ directories are ITS -- a before/after snapshot-diff taken
    around the run's own command, not a guess made later by some OTHER
    reader from outside. This is the fact that lets a client-side reader
    (results.attributed_results()) stop inferring attribution from a shared,
    multi-writer directory entirely."""

    def test_a_directory_the_run_creates_is_recorded(self, tmp_path):
        """The ordinary case: the run's own command writes a fresh stamp
        directory under test-results/, and the manifest states its name."""
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "mkdir -p test-results/innet_200826_1200 && echo ok"],
        )
        assert code == 0
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.results_dirs == ("innet_200826_1200",)

    def test_a_pre_existing_directory_is_excluded_even_though_it_still_exists_after(self, tmp_path):
        """A slot's workdir can be reused across runs on the box -- a
        directory already sitting under test-results/ BEFORE this run's own
        command executed must never be attributed to it, even though it is
        still there afterward. Only the DIFFERENCE is this run's own."""
        (tmp_path / "test-results" / "innet_190826_0800").mkdir(parents=True)

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "mkdir -p test-results/innet_200826_1200 && echo ok"],
        )
        assert code == 0
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.results_dirs == ("innet_200826_1200",), (
            f"a leftover directory that pre-dated this run leaked into its own results_dirs: {got.results_dirs}"
        )

    def test_a_run_that_writes_no_test_results_directory_records_none_of_its_own(self, tmp_path):
        """A slice, or a genuine provisioning failure -- either way, a
        command that never writes into test-results/ at all must record an
        empty results_dirs, not raise and not guess.

        cassini-armt: this test's OWN scenario turned out to be the bug. It
        asserted `code == 0` for a full run that produced nothing -- which is
        exactly the false green the reporter hit (a full suite "finishing" in
        90 seconds with exit=0 and no reports at all). The claim this test
        exists to make is the results_dirs one, and that is unchanged; the
        exit-code half now asserts the refusal instead of the false green.
        The dedicated coverage lives in
        tests/test_zero_report_full_run_is_never_green.py."""
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["true"],
        )
        assert code != 0, "a full run that produced no results directory of its own must not report success"
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.results_dirs == ()


class TestExecutedIsScopedToThisRunsOwnResultsDirs:
    """cassini-a0ah: a full run's `executed` count must come from the SAME
    before/after `results_dirs` diff that already gates attribution
    elsewhere (cassini-8aob) -- never from `results.executed_total()`
    scanning test-results/ for whichever stamp directory sorts newest.
    workdir is a slot shared across every run of one worktree, so a run
    that writes no new stamp directory of its own must never inherit a
    LEFTOVER run's total just because that leftover happens to be the most
    recent thing sitting in the shared directory."""

    def test_a_run_that_writes_nothing_new_does_not_inherit_a_leftover_total(self, tmp_path):
        stale = tmp_path / "test-results" / "innet_190826_0800"
        stale.mkdir(parents=True)
        (stale / "unit.json").write_text(json.dumps({"summary": {"total": 50, "passed": 50}}))

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["true"],
        )
        # cassini-armt: a full run that wrote nothing new produced no results
        # directory of its own, so it is now refused rather than reported as a
        # pass. Asserted, not dropped -- the point of this test is what such a
        # run RECORDS, and recording a leftover run's total would be just as
        # wrong under a nonzero exit code as under a zero one.
        assert code != 0
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.results_dirs == (), "this run wrote nothing new -- its own diff must be empty"
        assert got.executed is None, (
            f"a run that wrote no results directory of its own reported executed={got.executed}, "
            "inherited from the stale leftover directory sitting in the shared workdir"
        )

    def test_a_run_that_writes_its_own_directory_is_counted_from_it_not_the_leftover(self, tmp_path):
        stale = tmp_path / "test-results" / "innet_190826_0800"
        stale.mkdir(parents=True)
        (stale / "unit.json").write_text(json.dumps({"summary": {"total": 50, "passed": 50}}))

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=[
                "bash",
                "-c",
                "mkdir -p test-results/innet_200826_1200 && "
                'echo \'{"summary": {"total": 7, "passed": 7}}\' > test-results/innet_200826_1200/unit.json',
            ],
        )
        assert code == 0
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.results_dirs == ("innet_200826_1200",)
        assert got.executed == 7, (
            f"executed={got.executed} -- must come from this run's OWN directory (7), not the "
            "stale leftover's total (50)"
        )


class TestTheManifestCapturesTheLivePollsOwnVerdict:
    """cassini-zho8: `results.stack_unreachable_verdict()` used to be a
    SECOND, independent oracle for "a required service was unreachable",
    disjoint from `model.RunState.unhealthy_required` -- the fact the live
    poll already computes from docker's own healthcheck. This is the
    write-time half of the fix: one more poll, right before the manifest is
    written, so the post-run artefact can state that SAME fact instead of a
    later reader re-guessing it from failure-message text.
    """

    def _fake_poll(self, *, wid, run_id, services):
        """A stand-in for model.PollStatus carrying just the surface
        `_captured_unhealthy_required` reads (`.runs[key].unhealthy_required`)
        -- a real RunState computes that property from live `Observation`s,
        which is model.py's own territory and already covered by
        tests/test_model.py; this test is about the WIRING from a poll's
        answer into the manifest, not about re-proving that derivation."""
        import types

        from cassini import model

        run = types.SimpleNamespace(unhealthy_required=tuple(model.UnhealthyService(service=s) for s in services))
        return types.SimpleNamespace(runs={str(model.RunKey(wid, run_id)): run})

    def test_a_live_unhealthy_service_is_captured_into_the_manifest(self, tmp_path, monkeypatch):
        polled_with: list[object] = []

        def list_runs(observer):
            polled_with.append(observer)
            return self._fake_poll(wid="sa-aaa", run_id="r1", services=["adcp-server"])

        monkeypatch.setattr(supervisor.state, "list_runs", list_runs)
        observer = capabilities.observer()
        code = supervisor.run(
            observer=observer,
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=ORDINARY_FULL_RUN,
        )
        assert code == 0
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert [u["service"] for u in got.unhealthy_required] == ["adcp-server"]
        assert polled_with == [observer], "the closing poll did not read through the run's own observer"

    def test_nothing_unhealthy_captures_an_empty_tuple(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            supervisor.state, "list_runs", lambda observer: self._fake_poll(wid="sa-aaa", run_id="r1", services=[])
        )
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["true"],
        )
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.unhealthy_required == ()

    def test_a_poll_failure_does_not_fail_the_manifest_write(self, tmp_path, monkeypatch):
        """The manifest is the run's own final statement -- a docker socket
        blip at this exact instant must not cost the run its own record."""

        def _boom(observer):
            raise RuntimeError("daemon unreachable")

        monkeypatch.setattr(supervisor.state, "list_runs", _boom)
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=ORDINARY_FULL_RUN,
        )
        assert code == 0
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None, "the manifest write itself must survive a poll failure"
        assert got.unhealthy_required == ()

    def test_a_run_the_poll_does_not_know_about_captures_an_empty_tuple(self, tmp_path, monkeypatch):
        """The poll succeeded but returned no row for this wid:run_id -- the
        run's own containers were already gone by the time the slot was
        released. Absence, not a crash."""
        monkeypatch.setattr(
            supervisor.state, "list_runs", lambda observer: self._fake_poll(wid="sa-other", run_id="r9", services=["x"])
        )
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["true"],
        )
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.unhealthy_required == ()


class TestTheFullRunKeepsItsOutputUnbuffered:
    """A full (non-slice) run's command is `tox -p -o ... > >(tee ...)` on the
    box — a bash process-substitution PIPE, not a tty. CPython block-buffers
    stdout by default when it is not attached to a tty, so without
    PYTHONUNBUFFERED=1 in the child's environment, several suites' output can
    sit fully buffered for the run's ENTIRE duration and arrive all at once at
    exit. That starved cassini's log_tail of any "new" line to observe, which
    is exactly the false 'quiet' cassini-v1l's live worker-a-vm repro caught:
    quiet_for climbed for 18 straight minutes while docker top independently
    confirmed real, growing CPU work the whole time. The fix is unbuffering the
    child's own stdout, not touching quiet_for's computation.
    """

    def test_the_full_run_env_sets_pythonunbuffered(self, tmp_path, monkeypatch):
        captured = {}
        real_run = supervisor.subprocess.run

        def spy(args, **kw):
            if args == ORDINARY_FULL_RUN:
                captured["env"] = kw.get("env")
            return real_run(args, **kw)

        monkeypatch.setattr(supervisor.subprocess, "run", spy)

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=ORDINARY_FULL_RUN,
        )

        assert code == 0
        assert captured.get("env") is not None, "the full run path never invoked subprocess.run(command, ...)"
        assert captured["env"].get("PYTHONUNBUFFERED") == "1", (
            "full runs pipe a Python tool's stdout through a non-tty; without "
            "PYTHONUNBUFFERED=1 the child block-buffers and cassini's log tail "
            "goes silent for the whole run"
        )


class TestAFullRunGetsItsOwnProfileFacts:
    """cassini-ufe3: `supervisor.run()` already accepts `db`/`needs_db`/
    `repo_env` on its argv (lifecycle.start_run() already threads them
    through whenever the CLIENT passes `box=`), but until this ticket the
    full-run (non-slice) branch below silently dropped all three on the
    floor -- only the `if slice_suite:` branch (run_slice_supervised()) ever
    read them. A profile's own declared `[tool.cassini.env]`/`needs_db`
    reached a slice and never reached a full run, even once the client-side
    half of the wiring existed.

    This is the box-side half of the fix: proven against the REAL
    `supervisor.run()`/`_tee_command()` call chain (a real `subprocess.run`
    spy, a real `ensure_sidecar` call captured), not a client-side argv
    golden -- the client-side half is covered separately in
    tests/test_per_repo_facts.py.
    """

    def test_a_full_run_that_needs_a_database_gets_its_own_sidecar(self, tmp_path, monkeypatch):
        """The repo's own `needs_db` reaching a full run means the SAME
        `ensure_sidecar()` primitive a slice already uses gets called for a
        full run too -- not a second, hand-rolled way to start a database.

        cassini-j4a4: called with `publish=True`, and the DSN built against
        the published loopback port `sidecar_published_port()` reports --
        never the bridge alias, which THIS command (exec'd directly inside
        the host-networked supervisor) cannot resolve."""
        calls = {"sidecar": 0, "publish": None}

        def fake_sidecar(observer, mutator, wid, *, worktree, base, db=None, publish=False):
            calls["sidecar"] += 1
            calls["db"] = db
            calls["publish"] = publish
            return f"{wid}-net"

        monkeypatch.setattr(sidecar, "ensure_sidecar", fake_sidecar)
        monkeypatch.setattr(state, "sidecar_published_port", lambda observer, wid: 55123)

        captured = {}
        real_run = supervisor.subprocess.run

        def spy(args, **kw):
            if args == ORDINARY_FULL_RUN:
                captured["env"] = kw.get("env")
            return real_run(args, **kw)

        monkeypatch.setattr(supervisor.subprocess, "run", spy)

        db = lifecycle.DbFacts(
            image="pgvector/pgvector:pg16", user="stark", password="starkdev", db="stark", tmpfs_size="10g"
        )
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="as-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("all",),
            command=ORDINARY_FULL_RUN,
            db=db,
            needs_db=True,
            repo_env={"STARK_POSTGRES_DSN": "postgresql://stark:starkdev@postgres:5432/stark"},
        )

        assert code == 0
        assert calls["sidecar"] == 1, "a full run declaring needs_db never started its own sidecar"
        assert calls["db"] == db, "the sidecar was started with the wrong (or no) DbFacts"
        assert calls["publish"] is True, (
            "a full run's command execs inside the host-networked supervisor and cannot resolve the "
            "sidecar's bridge alias -- it must ask ensure_sidecar() to publish a loopback port"
        )
        assert captured.get("env") is not None, "the full run path never invoked subprocess.run(command, ...)"
        assert captured["env"].get("STARK_POSTGRES_DSN") == "postgresql://stark:starkdev@postgres:5432/stark", (
            "the profile's own [tool.cassini.env] value never reached the full run's own process environment"
        )
        assert (
            captured["env"].get("DATABASE_URL") == "postgresql://stark:starkdev@localhost:55123/stark?sslmode=disable"
        ), (
            "DATABASE_URL must point at the published loopback port -- the bridge alias is unreachable "
            "from this exec context (cassini-j4a4)"
        )

    def test_a_full_run_with_no_discoverable_published_port_fails_loudly(self, tmp_path, monkeypatch):
        """cassini-j4a4's own defensive boundary: `ensure_sidecar(publish=True)`
        is supposed to make a published port exist unconditionally. If
        `sidecar_published_port()` ever comes back None anyway (the two
        functions drifted apart), silently falling back to the unreachable
        bridge alias would just reintroduce this exact ticket with no
        signal -- this must fail loudly and land in the manifest instead,
        same as any other provisioning failure (cassini-q1tg)."""
        monkeypatch.setattr(sidecar, "ensure_sidecar", lambda observer, mutator, wid, **kw: f"{wid}-net")
        monkeypatch.setattr(state, "sidecar_published_port", lambda observer, wid: None)

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="as-perr3",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("all",),
            command=["true"],
            # cassini-txgi.1: this test is about the PORT, so it has to get past the
            # db refusal first -- same facts its sibling above already passes.
            db=lifecycle.DbFacts(
                image="pgvector/pgvector:pg16", user="stark", password="starkdev", db="stark", tmpfs_size="10g"
            ),
            needs_db=True,
        )

        assert code != 0, "a full run whose sidecar has no published port must not report success"
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None, "the ONE durable record any reader trusts (cassini-8aob) was not written"
        assert got.provisioning_error is not None
        assert "published port" in got.provisioning_error

    def test_a_full_run_that_declares_no_database_need_touches_no_sidecar(self, tmp_path, monkeypatch):
        """The inverse, so this cannot pass by starting a sidecar
        unconditionally: a repo (or suite) that needs none must get none,
        same as a slice (`cassini test unit` touches no sidecar either)."""
        calls = {"sidecar": 0}
        monkeypatch.setattr(
            sidecar, "ensure_sidecar", lambda *a, **k: calls.__setitem__("sidecar", calls["sidecar"] + 1)
        )

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=ORDINARY_FULL_RUN,
            needs_db=False,
        )

        assert code == 0
        assert calls["sidecar"] == 0, "a full run that declared no database need still started a sidecar"

    def test_a_full_runs_repo_env_reaches_the_command_even_with_no_database(self, tmp_path, monkeypatch):
        """The env half is independent of the db half -- a repo can declare
        [tool.cassini.env] with no needs_db at all, and that value must
        still reach the process (mirrors run_slice_supervised(), where `env`
        is never conditioned on `needs_db`)."""
        captured = {}
        real_run = supervisor.subprocess.run

        def spy(args, **kw):
            if args == ORDINARY_FULL_RUN:
                captured["env"] = kw.get("env")
            return real_run(args, **kw)

        monkeypatch.setattr(supervisor.subprocess, "run", spy)

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=ORDINARY_FULL_RUN,
            needs_db=False,
            repo_env={"ENCRYPTION_KEY": "x"},
        )

        assert code == 0
        assert captured["env"].get("ENCRYPTION_KEY") == "x"


class TestThereIsOnlyOnePath:
    """The payload and its escape hatch are GONE (cassini-03k.7.1).

    This class has now asserted three different things in one day: that the
    supervisor path was opt-in, that it was the default with a way back, and now
    that there is no way back because there is nothing to go back to. Each
    rewrite is the record of a deliberate step.

    A second way to run something is a second thing to keep correct, and every
    liveness bug this epic fixed came from two mechanisms answering one
    question.
    """

    def _wrapper(self):
        from pathlib import Path

        return (Path(__file__).resolve().parent.parent / "bin" / "salesagent-remote-run").read_text()

    def test_the_payload_is_gone(self):
        src = self._wrapper()
        assert "PAYLOAD" not in src, "the box-side bash payload is still here"
        assert "rpush" not in src, "the helper that shipped it survives"

    def test_nothing_writes_run_state_files(self):
        """The whole point of P7: liveness stops being a question about disk."""
        src = self._wrapper()
        for artefact in ("sa-run.meta", ".sa-run.sh", ".sa-run.exit"):
            assert f"> '$dir/{artefact}'" not in src, f"still writes {artefact}"
            assert f'"$dir/{artefact}"' not in src, f"still writes {artefact}"


class TestTheBannerCannotClaimALaunchItDidNotDo:
    """cassini-03k.16: a non-run read as a pass.

    `saci run --detach` printed "DETACHED — launched, not waiting" after
    ATTACHING to an existing run, returned the WORKTREE id, and `saci status`
    then reported that worktree's previous green results. Nothing in the output
    contradicted the wrong conclusion — a human noticing "I don't see a signing
    run on the box" was the only thing that caught it.
    """

    def _wrapper(self):
        from pathlib import Path

        return (Path(__file__).resolve().parent.parent / "bin" / "salesagent-remote-run").read_text()

    def test_attaching_says_attached_not_launched(self):
        src = self._wrapper()
        assert "ATTACHED to a run ALREADY IN FLIGHT" in src
        assert "nothing new was launched" in src

    def test_it_warns_that_results_may_predate_the_change(self):
        """The specific false conclusion: edit code, run, see green, believe the
        edit is verified. Those results predate the edit."""
        src = self._wrapper()
        assert "PREDATE" in src

    def test_it_says_the_id_is_a_worktree_id(self):
        """'a fresh run never got a fresh id' — because it never was a run id."""
        src = self._wrapper()
        assert "WORKTREE's id, not a fresh run id" in src

    def test_no_launch_banner_is_printed_unconditionally(self):
        """Asserted structurally, not positionally.

        This used to compare the byte offset of the ATTACH guard against the
        first "DETACHED (--detach)" occurrence. That broke the moment a SECOND
        detach message was added earlier in the file — a correct change failing a
        test that was measuring layout rather than behaviour.

        The property is: no launch claim at top level. A `log " ▸  DETACHED` at
        column zero would run on every path, including after attaching. The
        behavioural check that attaching says ATTACHED and never claims a launch
        lives in tests/test_wrapper_behaviour.py, where it is driven rather than
        read.
        """
        for line in self._wrapper().splitlines():
            if "DETACHED (--detach)" in line:
                assert line.startswith((" ", "\t")), f"launch claim at top level: {line!r}"


class TestTheWrapperStatesWhichSuiteRan:
    """A manifest saying `"suites": []` cannot answer the question it exists for.

    Observed on the VM: the first real supervisor run wrote a correct run_id and
    exit_code but an empty suite list, because the wrapper never passed --suite.
    The manifest's purpose is stating what ran — a report left in .tox by an
    EARLIER run is otherwise collected and published as this one's.
    """

    def _wrapper(self):
        from pathlib import Path

        return (Path(__file__).resolve().parent.parent / "bin" / "salesagent-remote-run").read_text()

    def test_the_suite_is_passed_to_start_run(self):
        src = self._wrapper()
        assert "--suite" in src, "the manifest cannot state which suite ran"

    def test_ci_takes_its_suite_from_the_second_argument(self):
        """`ci unit` puts the suite in $2; a bare `ci` has none."""
        src = self._wrapper()
        assert 'ci|quick) [ -n "${2:-}" ] && sup_suites=(--suite "$2")' in src


class TestItSharesTheHostsNetworkNamespace:
    def test_the_supervisor_runs_with_host_networking(self, docker_argv):
        """It orchestrates containers it does not contain.

        The suite's stack publishes ports on the box, and its readiness probe is
        `curl http://localhost:$MCP_PORT/health`. In its own namespace the
        supervisor sees nothing listening, so a stack that came up perfectly
        reports "Timeout waiting for services" — observed on the VM after every
        other barrier was cleared. The box-side payload ran natively, where
        localhost WAS the box; this restores that meaning.
        """
        launch()
        argv = next(c for c in docker_argv() if c.startswith("run -d"))
        assert "--network host" in argv


class TestTheOldReaperWentWithThePayload:
    """The wrapper's inline zombie-reaper existed to clean up after the bash
    payload, and had to be taught to skip cassini-owned containers so it would
    not sweep supervisor runs. Both are gone: there is no payload to clean up
    after, and the label-scoped reaper (cassini-03k.4) is the only one left.
    """

    def _wrapper(self):
        from pathlib import Path

        return (Path(__file__).resolve().parent.parent / "bin" / "salesagent-remote-run").read_text()

    def test_no_inline_reaper_remains(self):
        src = self._wrapper()
        assert "zombie" not in src.lower(), "the payload's reaper survived it"


class TestASupervisorRunCanBeKilled:
    """`cassini kill` looked for `.sa-run.sh` via pgrep — an artefact the
    supervisor path never creates. So on the new path it reported "no in-flight
    run found", exited 1, and the run carried on: unstoppable from the CLI.

    During side-by-side BOTH paths must be killable, because which path a run
    took is not something the person killing it should have to know.
    """

    def test_a_supervisor_is_found_by_label_not_by_a_file(self, docker_argv):
        kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), "sa-deadbeef")
        calls = docker_argv()
        assert any("ps" in c and f"{labels.WID}=sa-deadbeef" in c for c in calls), (
            f"the supervisor was not located by label: {calls}"
        )

    def test_it_scopes_the_query_to_cassini_and_to_supervisors(self, docker_argv):
        """A name filter would match another worktree's containers, and an
        owner-only filter would match this worktree's sidecar.

        cassini-oyls: this entry query itself is no longer role-filtered —
        `containers_for` calls `state.supervisor_refs(..., role=None)`,
        which fetches every owner+wid candidate, and decides ROLE membership
        afterwards from each candidate's inspected label, so a role landing in
        `labels.RUN_SCOPED` (supervisor AND slice today) is not silently
        excluded the way a slice used to be by a query asking for
        `role=supervisor` alone.
        """
        kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), "sa-deadbeef")
        query = next(c for c in docker_argv() if c.startswith("ps"))
        assert f"{labels.OWNER}={labels.OWNER_VALUE}" in query
        assert f"{labels.WID}=sa-deadbeef" in query
        assert f"{labels.ROLE}=supervisor" not in query, (
            "the entry query filtering by role=supervisor again would silently "
            "exclude any other RUN_SCOPED role the same way it once excluded slices"
        )

    def test_killing_removes_the_container(self, tmp_path, monkeypatch):
        seen = []

        def fake(args, **kw):
            seen.append(" ".join(args))

            class R:
                returncode = 0
                if args[0] == "ps":
                    stdout = "abc123\n"
                elif args[0] == "inspect" and "--format" in args and "json" in args[args.index("--format") + 1]:
                    # cassini-oyls: containers_for now decides role membership
                    # from the INSPECTED label rather than trusting a role
                    # filter in the ps query, so this fake must stamp one the
                    # way a real supervisor container would carry it.
                    stdout = f'abc123\t{{"{labels.ROLE}": "supervisor"}}\n'
                else:
                    stdout = ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        killed = kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), "sa-deadbeef")
        # kill_supervisor returns a Killed report rather than a bare id list
        # since cassini-fudf -- it has to say what it SPARED and why, because
        # main.py was printing the outcome of an ownership guard it was never
        # told the result of. It still iterates as the id list it was.
        assert list(killed) == ["abc123"]
        assert any(c.startswith("rm -f") for c in seen), f"found it but never removed it: {seen}"

    def test_no_supervisor_is_not_an_error(self, tmp_path, monkeypatch):
        """The old path is still the default, so 'no supervisor' is the normal
        case and must fall through to the wrapper's pgrep rather than failing."""

        def fake(args, **kw):
            class R:
                stdout = ""
                returncode = 0

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        # An empty supervisors list makes kill_supervisor ask state.is_live()
        # (cassini-21hq) rather than take an empty `containers_for` result at
        # face value -- genuinely nothing here, so it answers False, same as
        # this test's own docker_cli fake already implies.
        monkeypatch.setattr(state, "is_live", lambda *a, **k: False)
        killed = kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), "sa-deadbeef")
        assert list(killed) == []
        assert killed.still_live is False


def _stamp_reading_docker_cli(stamp: str, calls: list):
    """A `docker_cli` fake for `_assert_image_matches_source()`'s TWO
    DIFFERENT `image inspect` shapes (cassini-unhj): the label-formatted
    STAMP read (`--format` present, returns plain text) and the confirm-
    digest read `images.ensure_image_current()` now always issues afterward
    (`--format` absent, expects a JSON array with `.Id` or raises). Both
    read `SUPERVISOR_IMAGE`, so the flag's presence is the only thing that
    tells them apart. Anything else (the rebuild's own `docker build`)
    reports success with empty output.
    """

    def fake(args, **kw):
        calls.append(args)
        if args[0] == "image" and "--format" not in args:
            out = '[{"Id":"sha256:' + "a" * 64 + '"}]'
        elif args[0] == "image":
            out = stamp
        else:
            out = ""

        class R:
            returncode = 0
            stdout = out

        return R()

    return fake


class TestAStaleImageIsRebuiltNotTolerated:
    """A supervisor image built from different source runs OLD code silently.

    Observed: a container died with "unrecognized arguments: --max-parallel"
    because the image predated the flag. The dangerous version is the one that
    does NOT die — it comes up, behaves subtly differently, and produces a
    confident wrong answer.

    This REFUSED on mismatch at first. Right about the danger, wrong about the
    remedy: it stopped the run and made a person paste a docker build command,
    and it fired three times in one evening on edits to files the image never
    executes. Rebuilding keeps the invariant absolute — the image always matches
    the source that launched it — while removing the friction. The alternative
    was narrowing what the fingerprint covers, which trades a real guarantee for
    convenience; this trades only time, and only when something changed.
    """

    def test_the_fingerprint_covers_the_package_source(self, tmp_path, monkeypatch):
        """Probes fingerprinting by mutating files — but never the real repo.

        `fingerprint._root()` is hardcoded to the real repository root (it has
        no way to accept an arbitrary path), so this test builds its own copy
        of every file `covered_paths()` finds and points `_root()` at that
        copy via monkeypatch. Every write below lands in `tmp_path`, which
        this test owns exclusively — never in the real, shipped
        `cassini/profiles/salesagent.toml` (or any other real source file)
        that other tests, other xdist workers, and actual runtime code also
        read. A prior version wrote+restored the real file in place, which
        could leave it modified on disk if interrupted or racing another
        worker (cassini-fg8z).
        """
        real_root = fingerprint._root()
        for rel in fingerprint.covered_paths():
            src = real_root / rel
            dst = tmp_path / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_bytes(src.read_bytes())
        monkeypatch.setattr(fingerprint, "_root", lambda: tmp_path)

        first = fingerprint.source_fingerprint()
        assert first == fingerprint.source_fingerprint(), "not deterministic"

        pkg = tmp_path / "cassini"
        scratch = pkg / "_fingerprint_probe.py"
        scratch.write_text("# transient\n")
        try:
            assert fingerprint.source_fingerprint() != first, "a source change did not move the fingerprint"
        finally:
            scratch.unlink()
        assert fingerprint.source_fingerprint() == first, "not restored after removing the file"

        # And a SHIPPED NON-.py file, because this test used to probe only a .py
        # inside the package — the one file type the hash already covered. It
        # passed while a change to profiles/salesagent.toml, Dockerfile.supervisor
        # or bin/* moved nothing at all, so its assertion message claimed a
        # guarantee far broader than what it checked. Anyone auditing "is
        # fingerprint drift tested?" found this and stopped looking (cassini-qay.10).
        shipped = pkg / "profiles" / "salesagent.toml"
        if shipped.exists():
            original = shipped.read_bytes()
            try:
                shipped.write_bytes(original + b"\n# transient\n")
                assert fingerprint.source_fingerprint() != first, (
                    "a change to a shipped non-.py file did not move the fingerprint"
                )
            finally:
                shipped.write_bytes(original)
            assert fingerprint.source_fingerprint() == first, "not restored after the non-.py probe"

    def test_a_drifted_image_is_rebuilt(self, monkeypatch):
        calls = []
        _fake_cli = _stamp_reading_docker_cli("deadbeefdeadbeef\n", calls)
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        images.assert_image_matches_source(capabilities.observer(), capabilities.mutator(), repo_root=str(_REPO_ROOT))
        assert any(c[0] == "build" for c in calls), f"drift did not trigger a rebuild: {calls}"

    def test_the_rebuild_is_stamped_with_the_current_source(self, monkeypatch):
        """An unstamped rebuild would drift again immediately, silently.

        The IMAGE hash, not the union. This assertion is what used to pin both
        deploy gates to one value, and that coupling was the reason widening the
        fingerprint to cover bin/ would have blocked every run behind a full
        image rebuild for a shell-script edit.
        """
        from cassini.fingerprint import image_fingerprint as source_fingerprint

        calls = []
        _fake_cli = _stamp_reading_docker_cli("deadbeefdeadbeef\n", calls)
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        images.assert_image_matches_source(capabilities.observer(), capabilities.mutator(), repo_root=str(_REPO_ROOT))
        build = next(c for c in calls if c[0] == "build")
        assert f"CASSINI_SRC_FINGERPRINT={source_fingerprint()}" in build

    def test_a_failed_rebuild_still_refuses_to_launch(self, monkeypatch):
        """Launching after a failed build runs whatever stale image is lying
        around — the original danger wearing a helpful face."""

        def fake(args, **kw):
            class R:
                returncode = 0 if args[0] == "image" else 1
                stdout = "deadbeefdeadbeef\n" if args[0] == "image" else ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        with pytest.raises(RuntimeError, match="Refusing to launch"):
            images.assert_image_matches_source(
                capabilities.observer(), capabilities.mutator(), repo_root=str(_REPO_ROOT)
            )

    def test_a_matching_image_is_left_alone(self, monkeypatch):
        """A file that is not IN the image cannot make the image stale."""
        from cassini.fingerprint import image_fingerprint as source_fingerprint

        calls = []
        _fake_cli = _stamp_reading_docker_cli(source_fingerprint(), calls)
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        images.assert_image_matches_source(capabilities.observer(), capabilities.mutator(), repo_root=str(_REPO_ROOT))
        assert not any(c[0] == "build" for c in calls), "rebuilt an image that already matched"


class TestTheRunDirectoryContract:
    """The payload was replaced as a unit, but it was TWO things.

    bin/salesagent-remote-run:352-366 ran the suite AND established an
    environment contract around it. The supervisor reproduced the first and
    silently dropped the second, which surfaced only as an app-level import
    error two suites later:

        PermissionError: [Errno 13] Permission denied: '/app/logs/audit.log'

    Measured on the box, the same directory under each path:

        supervisor path:  .../sa-ad2adaae/logs   drwxr-sr-x   (group NOT writable)
        old path:         .../sa-0c74d963/logs   drwxrwsr-x   (group writable)

    Each line here keeps the old path's own comment, because that comment is the
    only reason this was diagnosable at all.
    """

    def test_the_tree_is_made_group_writable(self, tmp_path):
        """`chmod -R a+rwX .` — "let uid-1001 app container write /app/logs".
        The app opens that FileHandler at MODULE level, so without this the
        imports die, not the tests."""
        (tmp_path / "logs").mkdir()
        (tmp_path / "logs").chmod(0o755)
        supervisor.prepare_run_dir(str(tmp_path))
        assert os.stat(tmp_path / "logs").st_mode & stat.S_IWGRP, "the app container still cannot write its logs"

    def test_dot_git_is_not_left_world_writable(self, tmp_path):
        """`chmod -R go-w .git` — the a+rwX above is deliberately broad, and
        this is the exception carved out of it."""
        git = tmp_path / ".git"
        git.mkdir()
        (git / "config").write_text("")
        supervisor.prepare_run_dir(str(tmp_path))
        mode = os.stat(git / "config").st_mode
        assert not (mode & stat.S_IWOTH), ".git left world-writable"

    def test_a_tree_without_git_is_initialised(self, tmp_path):
        """run_all_tests.sh reconstructs git state and the structural guards
        read `git ls-files`; the run directory is an rsync mirror, not a clone."""
        supervisor.prepare_run_dir(str(tmp_path))
        assert (tmp_path / ".git").is_dir(), "no git repository for the structural guards to read"

    def test_the_compose_project_is_the_worktree_id(self):
        """ "unique stack per worktree (isolated net + volumes)". Without it
        compose derives a name from elsewhere — the observed stacks were
        adcp-test-25/50/53, so two worktrees could collide on one project."""
        env = supervisor.run_environment(wid="sa-ad2adaae")
        assert env["COMPOSE_PROJECT_NAME"] == "sa-ad2adaae"

    def test_a_full_runs_own_build_does_not_export_an_unresolvable_manifest_list(self):
        """cassini-uchu: a full run's test image is built entirely by the
        target repo's own script (ensure_image()'s cassini-2b6c/gl8s fixes
        are slice-path only and never run here), so a daemon whose builder
        defaults to provenance/SBOM attestations makes that build export a
        multi-platform MANIFEST LIST under the image's tag. The classic image
        store cannot resolve a manifest list BY TAG -- and a full run's own
        scripts always reference their image by tag (a slice sidesteps this
        entirely by launching from the per-platform digest instead). Live
        reproduction on worker-vm: `docker compose build` reported success,
        `docker run` on that same tag then failed with "No such image", and
        this one environment variable made the export plain and the tag
        immediately resolvable again."""
        env = supervisor.run_environment(wid="sa-ad2adaae")
        assert env["BUILDX_NO_DEFAULT_ATTESTATIONS"] == "1"

    def test_the_box_guard_is_short_circuited(self):
        """ "short-circuits the guard on the box (no recursion)" — without it a
        run on the box can re-enter the remote wrapper."""
        assert supervisor.run_environment(wid="sa-x")["REMOTE_TEST_ACTIVE"] == "1"

    def test_a_launched_suite_sees_utc_regardless_of_the_hosts_own_tz(self, monkeypatch):
        """cassini-6f3k (GH #8): run_all_tests.sh mints its results-directory
        name from a bare `date`, no -u of its own, so the name it picks
        depends on whatever TZ the process running it happens to see. cassini
        must not be a vector for that: the environment it hands the suite has
        to be UTC-consistent regardless of the box's own ambient clock or the
        target repo's own script hygiene.

        Real regression, not a text-scan for the string "UTC": build the exact
        env dict run()'s own full-run branch builds --
        `{**os.environ, **run_environment(wid=wid)}` -- against an ambient TZ
        two hours away from UTC, hand it to a REAL child process, and let that
        child report its own offset. If run_environment() ever stopped setting
        TZ, this drifts back to +0200 and fails.
        """
        monkeypatch.setenv("TZ", "Etc/GMT-2")  # ambient host clock, +2h from UTC
        env = {**os.environ, **supervisor.run_environment(wid="sa-tzcheck")}
        result = subprocess.run(
            [sys.executable, "-c", "import time; time.tzset(); print(time.strftime('%z'))"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        offset = result.stdout.strip()
        assert offset == "+0000", (
            f"a suite process launched with run_environment()'s env observed offset {offset!r} despite "
            "an ambient TZ two hours away from UTC -- run_environment() must still pin TZ=UTC"
        )


class TestPrepareRunDirProceedsAtAnyUid:
    """Rootless deleted the uid-0 refusal: the premise that produced it (a root
    daemon where uid 0 in a container is a lost identity) no longer holds. Under
    rootless the supervisor runs as uid 0 by design, and that root maps to the
    invoking host user — root-owned-on-the-host is not reachable. What survives
    is the ordinary case: prepare_run_dir does its job regardless of uid.
    """

    def test_it_proceeds_at_uid_0(self, tmp_path, monkeypatch):
        monkeypatch.setattr(supervisor.os, "geteuid", lambda: 0)
        supervisor.prepare_run_dir(str(tmp_path))
        assert (tmp_path / ".git").is_dir()

    def test_it_proceeds_at_a_normal_uid(self, tmp_path, monkeypatch):
        monkeypatch.setattr(supervisor.os, "geteuid", lambda: 1003)
        supervisor.prepare_run_dir(str(tmp_path))
        assert (tmp_path / ".git").is_dir()


class TestChmodFailuresAreSummarisedNotSpammed:
    """269 error lines per run, versus the old path's total silence.

    The app's containers write .pyc as uid 1001 while the supervisor runs as
    1003, and only an owner may chmod — so these failures are expected and
    permanent. The old payload wrote `2>/dev/null || true`; copying that would
    also hide a chmod failing on something that matters. One summary line is the
    middle that keeps `docker logs` readable AND keeps a real failure visible.
    """

    def test_many_failures_produce_one_line(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(supervisor.os, "geteuid", lambda: 1003)
        real = subprocess.run

        def fake(args, **kw):
            if args[:2] == ["chmod", "-R"] and kw.get("capture_output"):
                return subprocess.CompletedProcess(
                    args,
                    1,
                    "",
                    "\n".join(
                        f"chmod: changing permissions of './f{i}.pyc': Operation not permitted" for i in range(269)
                    ),
                )
            return real(args, **kw)

        monkeypatch.setattr(supervisor.subprocess, "run", fake)
        supervisor.prepare_run_dir(str(tmp_path))
        out = capsys.readouterr().out
        assert out.count("chmod could not change") == 1, f"expected one summary line, got:\n{out}"
        assert "269" in out, "the count is the useful part"

    def test_silence_when_nothing_failed(self, tmp_path, capsys, monkeypatch):
        monkeypatch.setattr(supervisor.os, "geteuid", lambda: 1003)
        supervisor.prepare_run_dir(str(tmp_path))
        assert "chmod could not change" not in capsys.readouterr().out


class TestTheFastSlicePathRunsInsideTheSlot:
    """cassini-llw: the fast path, restored as a PARAMETER of the one entry point.

    `cassini test` existed as something distinct from `cassini run` because it
    built the app image once, reused a warm sidecar and ran pytest directly:
    seconds, not a full stack bring-up. Unifying the entry point correctly
    removed the second EXECUTOR — that one acquired no slot — but took the speed
    with it, and I then filed the two functions it orphaned as dead code. The
    user corrected that: "no they were being used actively".

    So the slice runs in the app's image, and the supervisor still owns
    everything a run must have: the slot, held for the whole duration; the
    expiry; the manifest; the exit code.
    """

    # The run id every `_drive` below launches under. Named because it now
    # decides the report's FILENAME as well as the labels (cassini-ksd2): a test
    # that pre-places a report has to put it where THIS run's pytest was pointed,
    # and a second literal copy of the id would drift the moment one changed.
    RUN_ID = "abc123def456"

    def _drive(self, monkeypatch, *, suite, tmp_path):
        """Run supervisor.run() with the daemon and the semaphore faked.

        Everything faked here is an EXTERNAL: the docker socket, the flock, the
        run directory. The ordering under test — labels built after the slot is
        acquired — is real.
        """
        import contextlib
        import time
        from datetime import datetime, timezone

        from cassini import lifecycle, supervisor

        seen: dict = {"argv": None, "sidecar": 0, "acquired_at": None, "calls": []}

        @contextlib.contextmanager
        def fake_acquire(base, **kw):
            # A queue wait, compressed. Without one, "built before" and "built
            # after" are indistinguishable to within the clock's resolution —
            # and the whole bug is that a slice waiting twenty minutes for a
            # slot was born twenty minutes into its hour.
            time.sleep(0.05)
            seen["acquired_at"] = datetime.now(timezone.utc)
            yield 0

        def fake_cli(args, **kw):
            # cassini-s9p9: the LAUNCH argv specifically, which is what every
            # assertion in this class is about. run_slice_supervised() issues two
            # further calls after it now -- the `.State.OOMKilled` inspect and
            # the explicit `rm -f` that replaced `--rm` -- and last-call-wins
            # would hand these tests the teardown argv instead.
            if args and args[0] == "run":
                seen["argv"] = args
            seen["calls"].append(list(args))
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        def fake_sidecar(observer, mutator, wid, *, worktree, base, db=None):
            seen["sidecar"] += 1
            return f"{wid}-net"

        monkeypatch.setattr(supervisor.slots, "provision", lambda *a, **k: None)
        monkeypatch.setattr(supervisor.slots, "acquire", fake_acquire)
        monkeypatch.setattr(supervisor, "prepare_run_dir", lambda *a, **k: None)
        monkeypatch.setattr(supervisor.manifest, "write", lambda *a, **k: None)
        monkeypatch.setattr(
            images, "ensure_image", lambda observer, mutator, wid, dest, **kw: f"{wid}-{kw.get('service', 'tests')}"
        )
        monkeypatch.setattr(sidecar, "ensure_sidecar", fake_sidecar)
        monkeypatch.setattr(daemon, "_cli", fake_cli)

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id=self.RUN_ID,
            wid="sa-a1",
            base=str(tmp_path),
            workdir=str(tmp_path / "sa-a1"),
            suites=(suite,),
            command=["pytest", f"tests/{suite}"],
            slice_suite=suite,
            worktree="salesagent-a1",
            branch="feat/x",
            # cassini-txgi.1: ensure_sidecar() is faked above, but
            # run_slice_supervised()'s own DATABASE_URL construction still
            # demands real facts whenever a sidecar exists (i.e. suite != unit).
            db=lifecycle.DbFacts(image="postgres:17-alpine", user="u", password="p", db="d", tmpfs_size="1g"),
        )
        return code, seen

    def _label(self, argv, key):
        for i, a in enumerate(argv):
            if a == "--label" and argv[i + 1].startswith(f"{key}="):
                return argv[i + 1].split("=", 1)[1]
        return None

    def test_the_expiry_is_stamped_after_the_slot_is_acquired(self, monkeypatch, tmp_path):
        """THE constraint. The command used to be assembled on the Mac and
        executed inside the slot, so an argv baked before a twenty-minute queue
        wait carried an expires-at twenty minutes stale — the reaper's own rule
        ("the timer counts from when the RUN starts, not the build or wait")
        broken through the label instead of the clock.

        Asserted on the LABEL, not on the call order, because the call order is
        exactly what a refactor moves.
        """
        from datetime import datetime

        from cassini import labels as lbl

        _, seen = self._drive(monkeypatch, suite="unit", tmp_path=tmp_path)
        expires = datetime.fromisoformat(self._label(seen["argv"], lbl.EXPIRES))
        basis = expires - lbl.DEFAULT_TTL
        assert basis >= seen["acquired_at"], f"expiry counted from {basis}, before the slot at {seen['acquired_at']}"

    def test_a_unit_slice_touches_no_database(self, monkeypatch, tmp_path):
        """Most of why the fast path was fast. A sidecar and a network for a
        suite that needs neither is a stack bring-up charged to every run."""
        _, seen = self._drive(monkeypatch, suite="unit", tmp_path=tmp_path)
        assert seen["sidecar"] == 0
        assert "--network" not in seen["argv"]

    def test_an_integration_slice_gets_the_warm_sidecar(self, monkeypatch, tmp_path):
        _, seen = self._drive(monkeypatch, suite="integration", tmp_path=tmp_path)
        assert seen["sidecar"] == 1
        assert "sa-a1-net" in seen["argv"]

    def test_it_runs_in_the_apps_image_not_the_supervisors(self, monkeypatch, tmp_path):
        """The point of the fast path: the warm per-worktree test image, with
        the app's dependencies already baked."""
        _, seen = self._drive(monkeypatch, suite="unit", tmp_path=tmp_path)
        assert "sa-a1-tests" in seen["argv"]
        # The command, plus the report the slice's own result is judged from.
        # Injected here rather than on the Mac's argv so a future executor
        # calling run_slice_supervised cannot lose it — which is exactly how the
        # env dict went missing (cassini-qay.11).
        assert seen["argv"][-3:-1] == ["pytest", "tests/unit"]
        assert seen["argv"][-1].startswith("--junitxml=")
        assert seen["argv"][-1].endswith(lifecycle.slice_report_name(self.RUN_ID))

    def test_the_slice_is_labelled_as_a_run_of_this_worktree(self, monkeypatch, tmp_path):
        """It must be visible to the monitor and reapable by the same rules as
        anything else — an unlabelled container is exactly the leak the label
        scheme exists to close."""
        from cassini import labels as lbl

        _, seen = self._drive(monkeypatch, suite="unit", tmp_path=tmp_path)
        assert self._label(seen["argv"], lbl.RUN_ID) == self.RUN_ID
        assert self._label(seen["argv"], lbl.WID) == "sa-a1"
        assert self._label(seen["argv"], lbl.KIND) == "test"

    def test_the_exit_code_is_the_suites_WHEN_THE_SLICE_ACTUALLY_RAN(self, monkeypatch, tmp_path):
        """Pass-through, but only for a slice that executed something.

        This test asserted `code == 0` unconditionally. That is now only half
        true, and the missing half is the bug: a slice that skipped every test
        also exits 0, which is how "24 skipped in 0.09s" was reported as success.
        So the report has to exist and show work for the suite's code to be
        believed (cassini-qay.11).
        """
        wd = tmp_path / "sa-a1"
        wd.mkdir(parents=True, exist_ok=True)
        (wd / lifecycle.slice_report_name(self.RUN_ID)).write_text('<testsuite tests="7" skipped="0"/>')
        code, _ = self._drive(monkeypatch, suite="unit", tmp_path=tmp_path)
        assert code == 0

    def test_a_slice_that_executed_nothing_is_not_reported_as_a_pass(self, monkeypatch, tmp_path, capsys):
        """The defect, as the decision it corrupts.

        24 collected and 0 executed exits 0 from pytest. The supervisor must not
        pass that on — and must SAY why, because the cause (an absent
        DATABASE_URL making conftest_db skip everything) is invisible from the
        exit code alone.
        """
        wd = tmp_path / "sa-a1"
        wd.mkdir(parents=True, exist_ok=True)
        (wd / lifecycle.slice_report_name(self.RUN_ID)).write_text('<testsuite tests="24" skipped="24"/>')
        code, _ = self._drive(monkeypatch, suite="unit", tmp_path=tmp_path)
        assert code != 0, "a slice that executed nothing was reported as a pass"
        assert "executed 0" in capsys.readouterr().out

    def test_an_absent_report_fails_closed(self, monkeypatch, tmp_path):
        """No report at all is NOT consent.

        The staleness detector in results.py reads a manifest from a directory
        nothing writes it to, so its input is permanently absent and it has never
        fired (cassini-qay.21). A check whose input can vanish must treat the
        vanishing as failure.
        """
        code, _ = self._drive(monkeypatch, suite="unit", tmp_path=tmp_path)
        assert code != 0, "a missing report was read as success"


class TestTheRestoredFastPathKeptItsGuarantees:
    """cassini-llw restored `cassini test`'s speed and dropped two things the
    version it replaced had. Found by diffing against the deleted implementation
    rather than by any test — the tests were written from the new code.

    1. `--dns-option single-request-reopen`, a documented fix for the Docker
       embedded-DNS race under concurrent lookups (moby#22142). compose's own
       `tests` service carries it; the raw `docker run` did not, and broad
       slices at -n 16+ hit flaky EAI_NONAME resolving `postgres`. That is a
       failure that reads as a test bug, at a rate that depends on load.

    2. `--memory`, the ceiling that bounds a runaway. Its own comment calls
       these "safety ceilings, not throttles"; a slice without one can take the
       box down for every other worktree.

    Restoring a path is not restoring what the path guaranteed. This is the
    third time in this epic that a rewrite kept the behaviour and lost a
    property nobody was asserting.
    """

    def _create(self, monkeypatch, *, case, tmp_path) -> dict:
        """The container config the real `run_slice_supervised()` sent the
        daemon, through the real docker CLI, for a replay of `case` from
        scenario slice-exits (cassini-5zqh): what Docker was asked for, not
        the argv words cassini meant it to be asked for."""
        from tests import engine_replay as er
        from tests import engine_scenarios as sc

        config = tmp_path / "docker-config"
        config.mkdir(exist_ok=True)
        with (
            er.replayed(
                monkeypatch, "slice-exits", case, subst={"<tmp>": str(tmp_path)}, config_dir=str(config)
            ) as replay,
            sc.slice_stand_ins(case),
        ):
            slices.run_slice_supervised(
                capabilities.observer(), capabilities.mutator(), **sc.slice_kwargs(case, str(tmp_path))
            )
        (create,) = replay.served_creates()
        return create

    def test_a_networked_slice_carries_the_dns_race_fix(self, monkeypatch, tmp_path):
        host = self._create(monkeypatch, case="networked", tmp_path=tmp_path)["HostConfig"]
        assert host["NetworkMode"].endswith("-net"), host
        assert host["DnsOptions"] == ["single-request-reopen"], host

    def test_a_slice_with_no_network_does_not(self, monkeypatch, tmp_path):
        """The option is about resolving a sidecar's name. Passing it with no
        network attached would be cargo — it fixes nothing and implies a
        dependency that is not there."""
        host = self._create(monkeypatch, case="exit-0", tmp_path=tmp_path)["HostConfig"]
        assert not host.get("DnsOptions"), host

    def test_every_slice_has_a_memory_ceiling(self, monkeypatch, tmp_path):
        from cassini import lifecycle

        host = self._create(monkeypatch, case="exit-0", tmp_path=tmp_path)["HostConfig"]
        assert host["Memory"] == _bytes(lifecycle.TEST_MEMORY), (
            f"the daemon was not asked for the {lifecycle.TEST_MEMORY} ceiling: Memory={host.get('Memory')}"
        )


def _bytes(size: str) -> int:
    """docker's own reading of a `--memory` value: a number and a binary unit."""
    units = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}
    return int(size[:-1]) * units[size[-1].lower()] if size[-1].isalpha() else int(size)


class TestAFullRunPersistsItsOwnStdoutStderr:
    """cassini-sk6l: before this, a full run's suite output existed ONLY on
    the supervisor container's own retained log -- gone the moment that
    container was reaped, leaving nothing beyond the manifest's one-line
    cause. Live corroboration (three independent reports the same session):
    a genuinely healthy run diagnosable only by bypassing cassini for a raw
    `docker logs` on the box, and a separate finished run with an empty
    results dir and NOTHING else retrievable through any cassini subcommand.
    """

    def test_the_full_runs_own_output_lands_in_the_persisted_log(self, tmp_path):
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            # cassini-armt: the mkdir keeps this an ORDINARY full run (one that
            # produced a results directory of its own), so the assertion below
            # stays about log capture rather than about the zero-report gate.
            command=["bash", "-c", "mkdir -p test-results/innet_200826_1200; echo out-line; echo err-line >&2"],
        )
        assert code == 0
        log_path = tmp_path / supervisor.SUPERVISOR_LOG_NAME
        assert log_path.exists(), "no durable copy of the run's own output was written"
        contents = log_path.read_text()
        assert "out-line" in contents
        assert "err-line" in contents, "stderr must be captured too, not only stdout"

    def test_the_manifest_names_the_persisted_logs_relative_path(self, tmp_path):
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["true"],
        )
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        # cassini-x5ap: run-id-scoped, not the shared fixed name -- the
        # manifest states THIS run's own file, immune to a later run's own
        # symlink re-aim.
        assert got.log_path == supervisor.supervisor_log_name("r1")
        assert (tmp_path / got.log_path).exists()

    def test_the_fixed_name_still_resolves_via_a_symlink(self, tmp_path):
        """Every existing reader of the fixed SUPERVISOR_LOG_NAME path (main.py's
        `cassini logs` fallback, muscle memory, docs) must keep working
        unchanged -- it now follows a symlink to this run's own file instead
        of being the file `tee` opened directly (cassini-x5ap)."""
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "echo hello-via-symlink"],
        )
        fixed = tmp_path / supervisor.SUPERVISOR_LOG_NAME
        assert fixed.is_symlink(), "the fixed name must be a pointer, not a file tee opens directly"
        assert "hello-via-symlink" in fixed.read_text()

    def test_a_second_runs_own_log_does_not_truncate_the_first_runs(self, tmp_path):
        """cassini-x5ap: `tee` opened the fixed SUPERVISOR_LOG_NAME path with
        no `-a`, so a SECOND sequential run of the SAME worktree silently
        TRUNCATED the first run's entire persisted log -- the one artefact
        test-results/'s own timestamped, retained directories never lose.
        Drives supervisor.run() TWICE against the identical workdir/wid --
        proving the FIRST run's own content survives the SECOND run's own
        write, not merely that a file exists afterward."""
        common = dict(wid="sa-aaa", base=str(tmp_path), workdir=str(tmp_path), suites=("unit",))

        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            command=["bash", "-c", "echo first-run-output"],
            **common,
        )
        first_manifest = supervisor.manifest.read_unchecked(str(tmp_path))
        assert first_manifest is not None and first_manifest.log_path is not None
        first_log_path = tmp_path / first_manifest.log_path
        assert "first-run-output" in first_log_path.read_text()

        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r2",
            command=["bash", "-c", "echo second-run-output"],
            **common,
        )

        # The FIRST run's own file, addressed by the name ITS OWN manifest
        # recorded, must still hold ITS OWN content -- untouched by the
        # second run's own write.
        assert "first-run-output" in first_log_path.read_text(), (
            "the second run's own tee destroyed the first run's persisted log"
        )

        # The SECOND run wrote its own, separately-named file.
        second_manifest = supervisor.manifest.read_unchecked(str(tmp_path))
        assert second_manifest is not None and second_manifest.log_path is not None
        second_log_path = tmp_path / second_manifest.log_path
        assert second_log_path != first_log_path
        assert "second-run-output" in second_log_path.read_text()

        # The fixed, well-known name still resolves -- now to the LATEST
        # run's own log, never a blend of both.
        latest = (tmp_path / supervisor.SUPERVISOR_LOG_NAME).read_text()
        assert "second-run-output" in latest
        assert "first-run-output" not in latest

    def test_the_exit_code_survives_a_failing_command_unchanged(self, tmp_path):
        """Teeing the output must not itself change what the run reports —
        only add a durable copy beside it."""
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "echo boom >&2; exit 7"],
        )
        assert code == 7
        assert "boom" in (tmp_path / supervisor.SUPERVISOR_LOG_NAME).read_text()

    def test_a_tee_that_cannot_start_still_runs_the_command_and_records_no_log(self, tmp_path, monkeypatch):
        """Best-effort: losing the durable copy must never cost the run
        itself. A missing `tee` binary is the realistic case (a minimal
        PATH) -- the command still runs and reports its own real exit code,
        exactly as it would have before this feature existed."""
        real_popen = supervisor.subprocess.Popen

        def fake_popen(args, *a, **kw):
            if args and args[0] == "tee":
                raise OSError("tee: no such file or directory")
            return real_popen(args, *a, **kw)

        monkeypatch.setattr(supervisor.subprocess, "Popen", fake_popen)

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "exit 3"],
        )
        assert code == 3, "a logging mechanism failing must not change the run's own result"
        assert not (tmp_path / supervisor.SUPERVISOR_LOG_NAME).exists()
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.log_path is None

    def test_a_slice_run_does_not_yet_persist_a_log(self, tmp_path, monkeypatch):
        """Deliberately out of scope for this ticket (see _tee_command's own
        docstring and supervisor.run()'s log_captured comment): a slice's
        own output is not teed anywhere, so its manifest must say so rather
        than implying a file that was never written."""
        monkeypatch.setattr(
            supervisor.slices,
            "run_slice_supervised",
            # cassini-s9p9: a SliceExit, not a bare int -- see lifecycle.SliceExit.
            lambda *_caps, **kw: lifecycle.SliceExit(returncode=0, oom_killed=None),
        )
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="r1",
            wid="sa-perr",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("integration",),
            command=["pytest", "tests/integration"],
            slice_suite="integration",
            worktree="perr-1",
            branch="main",
        )
        del code  # the slice-report trustworthiness check's own verdict, not what this test is about
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.log_path is None
        assert not (tmp_path / supervisor.SUPERVISOR_LOG_NAME).exists()


class TestASecondRunsImageEventsWindowDoesNotTruncateTheFirsts:
    """cassini-x5ap's own codebase-wide disease scan: IMAGE_EVENTS_LOG_NAME
    had the identical truncate-on-fixed-path shape as SUPERVISOR_LOG_NAME
    (`open(dest, "w")` against one literal name, unscoped by run), migrated
    alongside it rather than deferred -- see image_events_log_name()."""

    def _run_with_image_failure(self, tmp_path, monkeypatch, *, run_id: str, marker_line: str, events: str):
        monkeypatch.setattr(supervisor.state, "image_events_window", lambda observer, **kw: events)
        return supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id=run_id,
            wid="sa-aaa",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", f"echo '{marker_line}'; exit 1"],
        )

    def test_the_window_lands_in_a_run_scoped_file(self, tmp_path, monkeypatch):
        self._run_with_image_failure(
            tmp_path, monkeypatch, run_id="r1", marker_line="No such image", events="docker events window r1"
        )
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.image_events_path == supervisor.image_events_log_name("r1")
        assert "docker events window r1" in (tmp_path / got.image_events_path).read_text()

    def test_the_image_events_file_is_world_writable(self, tmp_path, monkeypatch):
        """cassini-mn98: WORLD-writable, not merely group-writable --
        cassini-qwv9 measured that group-writable does not actually cross
        identities under rootless Docker."""
        self._run_with_image_failure(
            tmp_path, monkeypatch, run_id="r1", marker_line="No such image", events="docker events window r1"
        )
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None and got.image_events_path is not None
        mode = os.stat(tmp_path / got.image_events_path).st_mode
        assert mode & stat.S_IWOTH, f"the image-events file is not world-writable: {oct(mode)}"

    def test_a_second_runs_own_window_does_not_truncate_the_first_runs(self, tmp_path, monkeypatch):
        self._run_with_image_failure(
            tmp_path, monkeypatch, run_id="r1", marker_line="No such image", events="docker events window r1"
        )
        first_manifest = supervisor.manifest.read_unchecked(str(tmp_path))
        assert first_manifest is not None and first_manifest.image_events_path is not None
        first_path = tmp_path / first_manifest.image_events_path
        assert "docker events window r1" in first_path.read_text()

        self._run_with_image_failure(
            tmp_path, monkeypatch, run_id="r2", marker_line="pull access denied", events="docker events window r2"
        )

        assert "docker events window r1" in first_path.read_text(), (
            "the second run's own image-events capture destroyed the first run's"
        )
        second_manifest = supervisor.manifest.read_unchecked(str(tmp_path))
        assert second_manifest is not None and second_manifest.image_events_path is not None
        second_path = tmp_path / second_manifest.image_events_path
        assert second_path != first_path
        assert "docker events window r2" in second_path.read_text()


class TestTeeCommandLogIsWorldWritable:
    """cassini-mn98: WORLD-writable, not merely group-writable -- cassini-qwv9
    measured that group-writable does not actually cross identities under
    rootless Docker. `_tee_command` needs no docker daemon -- it runs a real
    subprocess and a real `tee`, so this exercises the actual chmod call."""

    def test_the_persisted_log_is_world_writable(self, tmp_path):
        log_path = str(tmp_path / "run.log")
        exit_code, captured = supervisor._tee_command(
            ["true"], cwd=str(tmp_path), env=dict(os.environ), log_path=log_path, banner="banner"
        )
        assert captured, "tee was not started -- the mode this test checks was never reached"
        mode = os.stat(log_path).st_mode
        assert mode & stat.S_IWOTH, f"the persisted log is not world-writable: {oct(mode)}"


def test_the_log_repair_happens_before_the_kind_branch():
    """cassini-03k.32's sweep: BOTH kinds of run must get the repair.

    The live verification exercised the SLICE path only — the full-run root
    still carries pre-fix modes, because no full run has happened since the fix
    and one takes 50+ minutes. So the claim "same code for both" was reasoned
    rather than observed, and this is what makes the reasoning checkable.

    prepare_run_dir — which calls make_app_writable — must run inside the slot
    and BEFORE the branch that chooses between a slice and a full command. If it
    ever moves into either arm, one kind of run silently stops being repaired,
    and the failure surfaces two suites later as an application bug. That is
    exactly how this was diagnosed the first time.
    """
    import inspect

    from cassini import supervisor

    src = inspect.getsource(supervisor.run)
    assert "prepare_run_dir(workdir)" in src, "the run directory is no longer prepared"
    assert src.index("prepare_run_dir") < src.index("if slice_suite"), (
        "prepare_run_dir moved after the kind branch — one kind of run now goes unrepaired"
    )


class TestARunThatFinishesLeavesItsOwnRecordBeforeItIsGraded:
    """cassini-3jj6 D2: a run's manifest was written in ONE place -- after the
    image-events capture, the failure excerpt and the gate-step grading. A
    host reboot (worker-vm, 2026-09-08 12:33 UTC, a kernel upgrade) killed
    two supervisors inside exactly that window: both had finished their suites
    -- one had ~30 minutes of real bdd results in its own log -- and neither
    left any record of itself at all, so `cassini status` found the slot's
    PREVIOUS run's manifest and correctly refused to attribute it.

    A killed process runs none of its own code, so nothing can be done after
    the fact. The window is shrunk instead: the moment the exit code is known,
    a PROVISIONAL manifest is written with everything already in hand. The
    final write still happens and still overwrites it -- same run id, so the
    preserve-on-displacement rule (cassini-98i4 leg A) never fires between the
    two -- and what survives a kill in between is the run's own suites and its
    own exit code, marked `finalized: false` so no reader mistakes it for a
    graded verdict.
    """

    def _kill_after_the_provisional_write(self, monkeypatch):
        """Stands in for the reboot: the first thing run() does AFTER writing
        its provisional manifest, on a failing full run, is read its own log
        back for the failure excerpt. Nothing catches this -- run()'s own
        failure boundary closed at the exit-code assert -- so the process dies
        with its suites finished and its final write never reached, which is
        the incident exactly."""

        def boom(*a, **k):
            raise RuntimeError("worker-vm rebooted (kernel 6.8.0-138 -> -139)")

        monkeypatch.setattr(supervisor, "_log_mentions_image_failure", boom)

    def test_a_run_killed_after_its_suites_still_names_itself(self, tmp_path, monkeypatch):
        self._kill_after_the_provisional_write(monkeypatch)

        with pytest.raises(RuntimeError):
            supervisor.run(
                observer=capabilities.observer(),
                mutator=capabilities.mutator(),
                run_id="run-3jj6",
                wid="sa-3jj6",
                base=str(tmp_path),
                workdir=str(tmp_path),
                suites=("bdd_inprocess",),
                command=["bash", "-c", "mkdir -p test-results/innet_080926_1154 && exit 1"],
            )

        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None, "a run that finished its suites and was then killed left no record at all"
        assert got.run_id == "run-3jj6", (
            "the slot's manifest still names some other run -- `cassini status` can only answer UNKNOWN"
        )
        assert got.exit_code == 1
        assert got.suites == ("bdd_inprocess",)
        assert got.results_dirs == ("innet_080926_1154",)

    def test_the_surviving_record_says_it_was_never_graded(self, tmp_path, monkeypatch):
        """The other half, and the load-bearing one: gate-step grading can
        only ever WORSEN an exit code, so a record whose grading never ran is
        not a verdict. It has to say so about itself, or a reader hands back
        the false green this package exists to prevent."""
        self._kill_after_the_provisional_write(monkeypatch)

        with pytest.raises(RuntimeError):
            supervisor.run(
                observer=capabilities.observer(),
                mutator=capabilities.mutator(),
                run_id="run-3jj6",
                wid="sa-3jj6",
                base=str(tmp_path),
                workdir=str(tmp_path),
                suites=("bdd_inprocess",),
                command=["bash", "-c", "mkdir -p test-results/innet_080926_1154 && exit 1"],
            )

        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.finalized is False

    def test_an_ordinary_run_ends_with_its_FINAL_record_not_the_provisional_one(self, tmp_path):
        """The provisional write is a floor, never a ceiling: a run that
        reaches its own final write must leave the fully graded record, which
        does not claim to be provisional."""
        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="run-3jj6",
            wid="sa-3jj6",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "mkdir -p test-results/innet_080926_1200 && echo ok"],
        )

        assert code == 0
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None
        assert got.finalized is None, "a fully graded record wrongly reads as provisional"

    def test_the_two_writes_of_one_run_are_not_a_displacement(self, tmp_path):
        """The interlock with cassini-98i4 leg A: that fix preserves a copy
        whenever a write overwrites a DIFFERENT run's record. Both writes here
        carry the same run id, so nothing may be preserved -- otherwise every
        run would file a displaced record about itself."""
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="run-3jj6",
            wid="sa-3jj6",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "mkdir -p test-results/innet_080926_1200 && echo ok"],
        )

        assert not list(tmp_path.glob("manifest-displaced-*.json"))

    def test_a_provisional_write_that_fails_does_not_lose_the_run(self, tmp_path, monkeypatch):
        """Best-effort, in the direction that matters: the provisional write
        exists to save a run that would otherwise be lost, so it must never
        be the thing that loses one."""
        real_write = supervisor.manifest.write
        calls = {"n": 0}

        def flaky(results_dir, manifest_):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("read-only file system")
            real_write(results_dir, manifest_)

        monkeypatch.setattr(supervisor.manifest, "write", flaky)

        code = supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id="run-3jj6",
            wid="sa-3jj6",
            base=str(tmp_path),
            workdir=str(tmp_path),
            suites=("unit",),
            command=["bash", "-c", "mkdir -p test-results/innet_080926_1200 && echo ok"],
        )

        assert code == 0
        assert calls["n"] == 2, "the provisional write never happened, so there was nothing to be tolerant of"
        got = supervisor.manifest.read_unchecked(str(tmp_path))
        assert got is not None and got.run_id == "run-3jj6"
