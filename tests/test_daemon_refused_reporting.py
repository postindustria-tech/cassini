"""cassini-mni9: `cassini logs`/`cassini containers`/`cassini follow` reach
`docker_cli()`/`find_supervisor()`/`resolve_supervisor()` with no exception
handling of their own around `DaemonRefused` -- flagged by cassini-4ly5's own
executor and deliberately left out of that task's scope (its named minimum
was status/stats/top/TUI).

Before `runtime.verified_daemon()`'s blanket precondition (identity roadmap
step 3a, cassini-ockg/cassini-4ly5), these three commands were already
tolerant of ssh-level unreachability -- ssh returns a plain nonzero exit
rather than raising, and `docker_cli()`/`run_remote()` are `check=False`, so a
merely-unreachable box degraded silently. A genuine handshake REFUSAL is
different: `verified_daemon()` now raises `DaemonRefused` before docker/ssh
ever runs at all, which none of these three commands' own exception handling
was written to expect -- surfacing as an uncaught traceback instead of the
honest "could not reach the daemon" degrade every other read-side command
already gives (`stats.box_stats()`, `top.snapshot()`,
`main._remote_recorded_cap()`).

## Why this raises at the layer just below the command, not through a real
## fake `docker` binary

tests/conftest.py's own `_default_verified_daemon` (autouse) stubs
`runtime.verified_daemon()`/`lifecycle.verified_daemon()` to a fixed SUCCESS
for every test file except tests/test_verified_daemon.py by name -- exactly
so the rest of the suite is never accidentally at the mercy of a real daemon.
Forcing a genuinely unstubbed handshake failure would mean opting THIS file
out the same way, which would make every other daemon-touching call in these
same commands (state.list_runs() inside resolve_target(), docker_env(), the
topology dump a refusal message assembles) hit a REAL docker/ssh process
too -- the opposite of deterministic.

So this raises the real `lifecycle.DaemonRefused` class -- the actual
production exception, not a stand-in -- directly from the ONE call each fix
guards, one layer below the command under test. Same seam
tests/test_stats.py's own `TestBoxStatsNeverRaises` already uses for
`box_stats()` (monkeypatching `state.poll_with` to raise, one layer below
`box_stats()` itself) and tests/test_logs_command.py already uses for
`resolve_supervisor()` elsewhere in this same file's sibling scenarios.
"""

from __future__ import annotations

import subprocess

from typer.testing import CliRunner

from cassini import follow, lifecycle, main, manifest, model, profile, runtime, state
from cassini import sync as sync_mod
from cassini.labels import NS
from tests import capabilities
from tests.test_model import daemon_at

WID = "sa-mni9001"


def _invoke(*argv: str) -> tuple[str, int]:
    result = CliRunner().invoke(main.app, list(argv))
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        # An uncaught DaemonRefused (or any other bug) surfaces here as a
        # real traceback -- exactly what this file exists to prove no longer
        # happens for these three commands.
        raise result.exception
    return result.output, result.exit_code


class TestContainersDegradesCleanlyOnARefusal:
    def test_a_genuine_handshake_refusal_is_reported_not_raised(self, monkeypatch):
        """containers_for() reaches the daemon through find_supervisor() ->
        docker_cli() -- the ONE call site `cassini containers` itself
        touches."""

        def boom(*a, **k):
            raise lifecycle.DaemonRefused("no daemon answered `docker info` on either transport")

        monkeypatch.setattr(state, "containers_for", boom)

        out, code = _invoke("containers", WID)

        assert code == 2, out
        assert "could not reach the daemon" in out.lower()


class TestFollowDegradesCleanlyOnARefusal:
    def test_a_genuine_handshake_refusal_is_reported_not_raised(self, monkeypatch):
        """follow_supervisor() reaches the daemon through resolve_supervisor()
        -> find_supervisor() -> docker_cli() when no container is already
        named (resolve_target()'s own state.list_runs() call fails first,
        silently -- it already has its own blanket try/except -- leaving
        `container` unset and follow_supervisor() as the next, unguarded,
        daemon touch)."""

        def boom(*a, **k):
            raise lifecycle.DaemonRefused("no daemon answered `docker info` on either transport")

        monkeypatch.setattr(follow, "follow_supervisor", boom)

        out, code = _invoke("follow", WID)

        assert code == 4, out
        assert "could not reach the daemon" in out.lower()


class TestLogsDegradesCleanlyOnARefusal:
    """`cassini logs` touches the daemon at up to three separate points --
    each proven independently, narrowing every other daemon-reaching call to
    a monkeypatch that bypasses it entirely so exactly ONE refusal is forced
    per test."""

    def test_the_resolve_supervisor_call_is_reported_not_raised(self, monkeypatch):
        def boom(*a, **k):
            raise lifecycle.DaemonRefused("no daemon answered `docker info` on either transport")

        monkeypatch.setattr(state, "resolve_supervisor", boom)

        out, code = _invoke("logs", WID)

        assert code == 2, out
        assert "could not reach the daemon" in out.lower()

    def test_the_dump_supervisor_logs_call_is_reported_not_raised(self, monkeypatch):
        """resolve_supervisor() succeeds (a plain, non-daemon stub) so the
        ONE refusal forced in this test is state.dump_supervisor_logs()'s own
        Observer call -- the second of logs()'s three daemon-touching
        sites, proven independently of the first."""
        monkeypatch.setattr(
            state, "resolve_supervisor", lambda observer, wid, **kw: state.SupervisorMatch(ids=("cid-abc123",))
        )

        def boom(*a, **k):
            raise lifecycle.DaemonRefused("no daemon answered `docker info` on either transport")

        monkeypatch.setattr(state, "dump_supervisor_logs", boom)

        out, code = _invoke("logs", WID)

        assert code == 2, out
        assert "could not reach the daemon" in out.lower()

    def test_the_persisted_log_fallback_is_reported_not_raised(self, monkeypatch, tmp_path):
        """resolve_supervisor() returns NONE (a plain, non-daemon stub) so
        the ONE refusal forced in this test is the persisted-copy fallback's
        own sync_mod.read_remote() call -- through run_remote()'s identical
        verified_daemon() precondition (confirmed by reading
        runtime.py's run_remote()/read_remote(), the same primitive
        main._remote_recorded_cap()'s own docstring names for this exact
        reason)."""
        monkeypatch.setattr(state, "resolve_supervisor", lambda observer, wid, **kw: state.SupervisorMatch(ids=()))
        monkeypatch.setattr(main, "run_base", lambda: str(tmp_path))

        def boom(*a, **k):
            raise lifecycle.DaemonRefused("no daemon answered `docker info` on either transport")

        monkeypatch.setattr(sync_mod, "read_remote", boom)

        out, code = _invoke("logs", WID)

        assert code == 2, out
        assert "could not reach the daemon" in out.lower()


def _finished_run(*, run_id: str, wid: str) -> model.RunState:
    """A supervisor that has already exited -- is_running is False purely
    from its own container state, no docker call involved. Copied from
    tests/test_a_failed_pull_does_not_report_stale_local_totals.py's own
    helper of the same shape -- reconcile()'s courtesy pull (the ONE call
    this class exercises) is only reached on a not-live run."""
    obs = model.Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-08-17T10:00:00.000000000Z",
                "ExitCode": 0,
                "FinishedAt": "2026-08-17T10:05:00.000000000Z",
            },
            "Config": {
                "Labels": {
                    f"{NS}.owner": "cassini",
                    f"{NS}.role": "supervisor",
                    f"{NS}.wid": wid,
                    f"{NS}.run-id": run_id,
                }
            },
        }
    )
    return model.RunState(observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"), containers=(obs,))


class TestReconcileDegradesCleanlyOnAPullRefusal:
    """cassini-yzhf, the direct follow-on to this file's own scope: the
    user's original crash traceback was main.status() -> reconcile() ->
    results.pull_reports() -> sync.rsync_pull() -> sync._transport() ->
    runtime.verified_host() (now removed) raising HostRefused, UNCAUGHT.
    cassini-5e24's correct fix (ab249fb) makes sync._transport()'s remote
    branch call runtime.verified_daemon() before every rsync -- right, but it
    means pull_reports() (reconcile()'s ONE courtesy pull; main.py's own
    comment above that call site: "must never fail a run") can now
    legitimately raise DaemonRefused any time the real daemon genuinely
    refuses (a transient outage, a real misconfiguration) during a plain
    READ-ONLY `cassini status`/`cassini fetch`. Same crash shape as the
    original incident, a different trigger.

    Same seam as this file's other classes: the real production
    `lifecycle.DaemonRefused`, raised directly from the ONE call reconcile()
    makes that can raise it (`results.pull_reports()`), one layer below
    reconcile() itself -- never a fake `docker` binary (see this file's own
    module docstring for why).

    Unlike containers()/follow()/logs() above, reconcile()'s own docstring is
    explicit the pull "must never fail a run" -- so the fix under test is NOT
    a typer.Exit like its siblings; it is a degrade to the exact same
    'nothing was pulled' `PullResult` reconcile() already builds and handles
    for an ordinary rsync failure (see
    tests/test_a_failed_pull_does_not_report_stale_local_totals.py), plus an
    honest note about the refusal.
    """

    @staticmethod
    def _local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
        """Runs the manifest read `reconcile()` performs BEFORE the courtesy
        pull against a real local path instead of ssh, so the ONE refusal
        this class forces is `results.pull_reports()`'s, not an incidental
        one from `remote_manifest_verified()`'s own daemon touch. Identical
        to test_a_failed_pull_does_not_report_stale_local_totals.py's own
        `local_transport` fixture, inlined here as a staticmethod so this
        class stays self-contained."""
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)

    def test_a_genuine_refusal_during_the_courtesy_pull_is_reported_not_raised(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(runtime, "_run_remote", self._local_run_remote)

        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        manifest.write(str(dest), manifest.Manifest(run_id="run-X", wid="sa-yzhf", suites=("unit",), exit_code=0))

        def boom(*a, **k):
            raise lifecycle.DaemonRefused("no daemon answered `docker info` on either transport")

        monkeypatch.setattr(main.results, "pull_reports", boom)

        run = _finished_run(run_id="run-X", wid="sa-yzhf")
        report = main.reconcile(capabilities.observer(), "sa-yzhf", str(dest), started=None, run=run)

        err = capsys.readouterr().err
        assert "could not reach the daemon" in err.lower(), (
            f"a genuine handshake refusal during the courtesy pull must be reported honestly, not silently "
            f"swallowed or left to crash:\n{err}"
        )
        assert "reports: nothing was pulled" in err, (
            f"a refused pull must degrade to the SAME 'nothing was pulled' diagnosis an ordinary rsync "
            f"failure already gets (results.PullResult(reports=False, manifest=False)), not a new third "
            f"state:\n{err}"
        )
        assert report is not None, "reconcile() must still return a report -- the pull is a courtesy, not a gate"


class TestTestSliceFollowDegradesCleanlyOnARefusal:
    """cassini-4b97: `cassini test`'s own follow-supervisor path, flagged by
    cassini-yzhf's own trace-similar atom and deliberately left out of that
    ticket's scope (different contract -- a slice/run's own exit code IS the
    report, not a courtesy pull). Unlike reconcile(), this site's fix is the
    SAME shape as containers()/logs()/follow() above: `test()` already wraps
    `lifecycle.follow_supervisor()` in a try/except for `lifecycle.Unobserved`
    (a run whose result could not be observed) -- `DaemonRefused` (the daemon
    refusing the handshake outright, one layer earlier) was never added
    alongside it, so a genuine refusal here surfaced as an uncaught traceback
    instead of the same honest report every sibling command gives.

    `lifecycle.launch()` is stubbed to return a name without reaching a real
    daemon at all -- this class isolates the ONE call `test()` makes AFTER
    that launch succeeds, same narrowing principle as this file's other
    classes."""

    @staticmethod
    def _fake_profile(root: str) -> profile.Profile | None:
        return profile.Profile(compose_file="docker-compose.yml", service="tests", suites={"unit": "unit"})

    def test_a_genuine_handshake_refusal_after_launch_is_reported_not_raised(self, monkeypatch, tmp_path):
        root = str(tmp_path)
        # Stand in the tree, as a real invocation does: repo.repo_root()
        # answers about the process's own cwd, and a launch whose git root is
        # not the directory it is standing in now refuses (cassini-dche).
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(main.repo, "repo_root", lambda: root)
        monkeypatch.setattr(main.profile, "load", self._fake_profile)
        monkeypatch.setattr(main, "on_workload_host", lambda: True)
        monkeypatch.setattr(
            main.launch_mod, "launch", lambda *_caps, **kw: lifecycle.Launched(name="sup-abc123", run_id="run-4b97")
        )

        def boom(*a, **k):
            raise lifecycle.DaemonRefused("no daemon answered `docker info` on either transport")

        monkeypatch.setattr(main.follow_mod, "follow_supervisor", boom)

        out, code = _invoke("test", "unit")

        assert code == 2, out
        assert "could not reach the daemon" in out.lower()


class TestRunResolveSupervisorDegradesCleanlyOnARefusal:
    """cassini-4b97, `cassini run`'s ATTACH decision: `lifecycle.resolve_supervisor()`
    (cassini-0xop's resolver, deciding whether a live match is exactly one
    before ATTACHing to it) had no exception handling of its own around a
    genuine handshake refusal either, same gap as this file's
    TestRunFollowDegradesCleanlyOnARefusal below and containers()/logs()
    above."""

    @staticmethod
    def _fake_profile(root: str) -> profile.Profile | None:
        return profile.Profile(compose_file="docker-compose.yml", service="tests", run_command=("true",))

    def test_a_genuine_handshake_refusal_while_resolving_the_attach_target_is_reported_not_raised(
        self, monkeypatch, tmp_path
    ):
        root = str(tmp_path)
        # Stand in the tree, as a real invocation does: repo.repo_root()
        # answers about the process's own cwd, and a launch whose git root is
        # not the directory it is standing in now refuses (cassini-dche).
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(main.repo, "repo_root", lambda: root)
        monkeypatch.setattr(main.profile, "load", self._fake_profile)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)

        def boom(*a, **k):
            raise lifecycle.DaemonRefused("no daemon answered `docker info` on either transport")

        monkeypatch.setattr(main.state, "resolve_supervisor", boom)

        result = CliRunner().invoke(main.app, ["run", "--detach"])
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception

        assert result.exit_code == 2, result.output
        assert "could not reach the daemon" in result.output.lower()


class TestRunFollowDegradesCleanlyOnARefusal:
    """cassini-4b97, the non-detached tail of `cassini run`:
    `lifecycle.follow_supervisor()` on the freshly-launched supervisor had the
    same gap `test()`'s own follow call did (this file's
    TestTestSliceFollowDegradesCleanlyOnARefusal), an existing `except
    follow.Unobserved`/`except follow.ProvisioningStuck` pair with no
    `DaemonRefused` beside them. Exercised on the LAUNCH branch (no run
    already live), so `lifecycle.launch()` is the only other daemon-shaped
    call reached, and it is stubbed the same way
    tests/test_run_attach_fail_if_running.py's own launch tests stub it."""

    @staticmethod
    def _fake_profile(root: str) -> profile.Profile | None:
        return profile.Profile(compose_file="docker-compose.yml", service="tests", run_command=("true",))

    def test_a_genuine_handshake_refusal_while_following_a_fresh_launch_is_reported_not_raised(
        self, monkeypatch, tmp_path
    ):
        root = str(tmp_path)
        # Stand in the tree, as a real invocation does: repo.repo_root()
        # answers about the process's own cwd, and a launch whose git root is
        # not the directory it is standing in now refuses (cassini-dche).
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(main.repo, "repo_root", lambda: root)
        monkeypatch.setattr(main.profile, "load", self._fake_profile)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        monkeypatch.setattr(sync_mod, "sync_tree", lambda *a, **k: None)
        monkeypatch.setattr(
            main.launch_mod, "launch", lambda *_caps, **kw: lifecycle.Launched(name="sup-abc123", run_id="run-4b97")
        )
        # `cassini run` reads the unplaced host's memory before it launches
        # (cassini-9rx5.19); a 196 GB box, where its defaults are the box defaults.
        monkeypatch.setattr(
            lifecycle.top,
            "host_stats",
            lambda: lifecycle.top.HostStats(
                cores=40, load1=1.0, load5=1.0, mem_total_gb=196.0, mem_used_gb=49.0, psi_cpu=None
            ),
        )

        def boom(*a, **k):
            raise lifecycle.DaemonRefused("no daemon answered `docker info` on either transport")

        monkeypatch.setattr(main.follow_mod, "follow_supervisor", boom)

        result = CliRunner().invoke(main.app, ["run", "--nodetach"])
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception

        assert result.exit_code == 2, result.output
        assert "could not reach the daemon" in result.output.lower()


class TestTheLaunchAndSyncCallSitesDegradeCleanlyOnARefusal:
    """cassini-yzr3: the SIX remaining unwrapped call sites, flagged as
    out-of-scope by cassini-4b97's own executor.

    `lifecycle.launch()` (three callers) and `sync_mod.sync_tree()` (three --
    the bead counted two, and the scan found the standalone `cassini sync`
    command as a third) both reach the daemon through
    `runtime.verified_daemon()`, the blanket precondition that raises
    `DaemonRefused` on a genuine handshake refusal. Neither had any exception
    handling at any call site, so a refusal there crashed the whole invocation
    with a traceback while every sibling command already degraded to the honest
    note()+typer.Exit(2) above.

    ## The exit code, and why it is 2 at every one of these sites

    The open design question this bead deferred: does a launch/sync refusal
    deserve the SAME exit=2 as a follow/attach refusal, or does `sync_tree()` --
    a write-side precondition, and the one operation that is one line away from
    an `rsync --delete` -- deserve a louder signal of its own?

    Settled here as the SAME exit=2, for three reasons.

    cassini-i480's precedent is already written down at `run()`'s own follow
    handler, and it is not about severity: "could not reach the daemon" must stay
    distinguishable from every OTHER outcome across every command. It is why
    `run()` gives up its own documented 75 (EX_TEMPFAIL) for this one case. A
    separate code for `sync_tree()` would make one condition -- the handshake
    failed -- map to two different exit codes depending on which of cassini's
    internal calls happened to run first, which is precisely the ambiguity the
    reserved code exists to remove, re-created one layer down. A caller cannot
    know cassini's call order and must not have to.

    The severity premise is also backwards on inspection. `sync_tree()` runs
    BEFORE `launch()`, so a refusal there means nothing was started at all: the
    box's tree is untouched and no run exists. The follow refusal is the one that
    happens AFTER a successful launch, where a run IS in flight and the caller
    has just lost sight of it.

    And an exit code encodes what HAPPENED, which is identical at all six sites:
    no verdict exists, because nothing ran. The genuinely different thing to say
    -- which step did not happen -- is information, and it goes in the message.
    """

    @staticmethod
    def _slice_profile(root: str) -> profile.Profile | None:
        return profile.Profile(compose_file="docker-compose.yml", service="tests", suites={"unit": "unit"})

    @staticmethod
    def _run_profile(root: str) -> profile.Profile | None:
        return profile.Profile(compose_file="docker-compose.yml", service="tests", run_command=("true",))

    @staticmethod
    def _boom(*a, **k):
        raise lifecycle.DaemonRefused("no daemon answered `docker info` on either transport")

    def _stand_in(self, monkeypatch, tmp_path):
        """Stand in the tree, as a real invocation does -- repo.repo_root()
        answers about the process's own cwd, and a launch whose git root is not
        the directory it is standing in refuses (cassini-dche)."""
        root = str(tmp_path)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(main.repo, "repo_root", lambda: root)
        # `cassini run` reads the unplaced host's memory before it launches
        # (cassini-9rx5.19); a 196 GB box, where its defaults are the box defaults.
        monkeypatch.setattr(
            lifecycle.top,
            "host_stats",
            lambda: lifecycle.top.HostStats(
                cores=40, load1=1.0, load5=1.0, mem_total_gb=196.0, mem_used_gb=49.0, psi_cpu=None
            ),
        )
        return root

    # -- cassini test -------------------------------------------------------

    def test_the_slice_sync_call_is_reported_not_raised(self, monkeypatch, tmp_path):
        """`cassini test` off the workload host syncs the tree before launching.
        This is the write-side site the design question was about."""
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._slice_profile)
        monkeypatch.setattr(main, "on_workload_host", lambda: False)
        monkeypatch.setattr(sync_mod, "sync_tree", self._boom)

        out, code = _invoke("test", "unit")

        assert code == 2, out
        assert "could not reach the daemon" in out.lower()

    def test_the_slice_launch_call_is_reported_not_raised(self, monkeypatch, tmp_path):
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._slice_profile)
        monkeypatch.setattr(main, "on_workload_host", lambda: True)
        monkeypatch.setattr(main.launch_mod, "launch", self._boom)

        out, code = _invoke("test", "unit")

        assert code == 2, out
        assert "could not reach the daemon" in out.lower()

    # -- cassini run --------------------------------------------------------

    def test_the_full_run_sync_call_is_reported_not_raised(self, monkeypatch, tmp_path):
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._run_profile)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        monkeypatch.setattr(sync_mod, "sync_tree", self._boom)

        out, code = _invoke("run", "--detach")

        assert code == 2, out
        assert "could not reach the daemon" in out.lower()

    def test_the_full_run_launch_call_is_reported_not_raised(self, monkeypatch, tmp_path):
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._run_profile)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        monkeypatch.setattr(sync_mod, "sync_tree", lambda *a, **k: None)
        monkeypatch.setattr(main.launch_mod, "launch", self._boom)

        out, code = _invoke("run", "--detach")

        assert code == 2, out
        assert "could not reach the daemon" in out.lower()

    # -- cassini sync -------------------------------------------------------

    def test_the_standalone_sync_command_is_reported_not_raised(self, monkeypatch, tmp_path):
        """The third sync_tree() caller. The bead counted two; the codebase scan
        found this one, and an unwrapped call here would fail the widened
        structural guard with no allowlist reason that could be justified."""
        root = self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._run_profile)
        monkeypatch.setattr(sync_mod, "sync_tree", self._boom)

        out, code = _invoke("sync", "--root", root)

        assert code == 2, out
        assert "could not reach the daemon" in out.lower()

    # -- cassini start-run --------------------------------------------------

    def test_the_start_run_launch_call_is_reported_not_raised(self, monkeypatch, tmp_path):
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._run_profile)
        monkeypatch.setattr(main.launch_mod, "launch", self._boom)

        out, code = _invoke("start-run")

        assert code == 2, out
        assert "could not reach the daemon" in out.lower()

    def test_start_run_prints_nothing_to_stdout_on_a_refusal(self, monkeypatch, tmp_path):
        """`start-run`'s whole contract is that stdout carries the supervisor's
        container NAME -- bin/salesagent-remote-run reads it. A handler that
        reported through print() instead of note() would hand the wrapper an
        error message to use as a container name, which is worse than the
        traceback it replaced. So this asserts the CHANNEL, not only the code."""
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._run_profile)
        monkeypatch.setattr(main.launch_mod, "launch", self._boom)

        out, code = _invoke("start-run")

        assert code == 2, out
        # `note()` tags every line it writes with the `[sa]` prefix; a bare line
        # is something that went to stdout as data, which on this command means
        # "a container name". There must be none.
        bare = [ln for ln in out.splitlines() if ln.strip() and "[sa]" not in ln]
        assert bare == [], f"start-run wrote a non-note line to stdout on a refusal: {bare!r}"
