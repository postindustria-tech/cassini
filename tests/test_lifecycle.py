"""lifecycle.py is the only thing that creates or destroys on the box.

Two properties are worth a gate here, and neither is about flag transcription:

1. **The sidecar and its network are created as one unit.** They were created
   by adjacent lines and destroyed by different code, so `<wid>-net` outlived
   `<wid>-pg`, Docker's bridge address pool (~31 networks) filled up, and every
   worktree on the box broke at once. One function creating both is what lets
   P2 label them as a pair and P4 reap them as a pair.

2. **Callers pass domain values, not docker flags.** If main.py can hand over a
   pre-built `["--network", net, ...]` fragment, argv construction is still
   spread across the codebase and "one owner" is a comment, not a property.

Offline throughout: a fake `docker` on PATH records the argv that would have
reached the daemon. That is the real observable — it is what the daemon would
receive — rather than a mock asserting its own configuration back.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from cassini import (
    daemon,
    follow,
    images,
    kill,
    labels,
    lifecycle,
    model,
    reap,
    runtime,
    sidecar,
    slices,
    slots,
    state,
    top,
)
from cassini import launch as launch_mod
from tests import capabilities, conftest
from tests import engine_replay as er
from tests import engine_scenarios as sc

# cassini-98u1: _assert_image_matches_source()'s repo_root default now
# resolves via srccache (a real git fetch) rather than __file__ -- docker_argv
# below stubs that resolution to this real, local checkout instead.
_REPO_ROOT = Path(__file__).resolve().parent.parent

# cassini-txgi.1: ensure_sidecar()/run_slice_supervised() no longer default a
# missing `db` to salesagent's own hardcoded facts -- a caller here that wants
# a sidecar to actually start (rather than testing the refusal itself) must
# say what database, same as any real profile-driven caller would. The values
# match cassini/profiles/salesagent.toml's [tool.cassini.db], but that is
# incidental to these tests -- none of them assert on the credentials
# themselves, only that a database exists.
TEST_DB = lifecycle.DbFacts(
    image="postgres:17-alpine", user="adcp_user", password="secure_password_change_me", db="adcp", tmpfs_size="10g"
)


def _stub_roomy_box(monkeypatch):
    """cassini-78ep: a Kind.RUN launch now reads the box's own /proc memory
    figures before admitting itself, via `top.host_stats()` -- a REAL
    `run_remote()` round trip, over the same transport push_box_copy() and
    remote_preflight() reach and stubbed here for the same reason (see
    `docker_argv`'s own cassini-0t68 note): it is not what any test in this
    file is about, and under CASSINI_LOCAL=1 it would otherwise read the
    /proc of whatever machine happens to be running the suite -- refusing
    every launch here the day that machine is busy. Answers with a box that
    has room, so admission is a no-op. The check itself is covered by
    tests/test_admission_refuses_when_memory_short.py.
    """
    roomy = top.HostStats(cores=16, load1=1.0, load5=1.0, mem_total_gb=86.0, mem_used_gb=6.0, psi_cpu=None)
    monkeypatch.setattr(lifecycle.top, "host_stats", lambda: roomy)


def _stub_box_lock_round_trip(cmd, **kw):
    """cassini-m2js: `lifecycle._box_run_launch_lock()`'s acquire/release
    round trips both go through `runtime.run_remote()` now -- a REAL network
    or local-subprocess reach that tests NOT about locking itself (argv
    shape, stdout channel, env forwarding...) have no reason to take, the
    same way they already stub `docker_cli`. Always reports "acquired"
    (exit 0) and ignores the release call's own return value.
    """

    class R:
        returncode = 0
        stdout = "0\n"
        stderr = ""

    return R()


@pytest.fixture
def docker_argv(tmp_path, monkeypatch):
    """Put a fake `docker` on PATH; return a reader for the argv it saw.

    Same trick as tests/test_runtime_transport.py's `box` fixture: a real
    executable, real subprocess, real argv. Nothing is monkeypatched inside
    lifecycle itself, so the flags asserted are the ones that would genuinely
    have been sent.
    """
    log = tmp_path / "docker-argv.log"
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    fake = fake_bin / "docker"
    fake.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$CASSINI_TEST_DOCKER_LOG"\n'
        "# `network inspect` must fail so the create path is taken; `ps -q`\n"
        "# must return empty so the sidecar is considered absent.\n"
        "#\n"
        "# `image inspect` (cassini-unhj) now means TWO different queries that\n"
        "# share the same `$1 $2`: the ORIGINAL stamp read (`--format ...`,\n"
        "# expects PLAIN rendered text -- empty here, unchanged, so the image\n"
        "# still reads as unstamped) and images.confirm_image_digest()'s new\n"
        "# confirm-what-landed read (no --format, expects a JSON array with\n"
        "# .Id or it refuses outright). The flag's presence is what tells\n"
        "# them apart, the same way cassini's own code tells them apart.\n"
        'case "$1 $2" in\n'
        '  "network inspect") exit 1 ;;\n'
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
    monkeypatch.setenv("CASSINI_LOCAL", "1")  # local exec: no ssh hop in the way
    monkeypatch.setenv("CASSINI_TEST_DOCKER_LOG", str(log))
    monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")
    # cassini-0t68: under CASSINI_LOCAL=1, lifecycle.start_run() (reached by
    # any test here that goes through lifecycle.launch()/start_run(), not
    # just ensure_sidecar()) calls sync_mod.push_box_copy() for real -- a REAL
    # local `rsync -az --delete <worktree>/ ~/cassini/` on a fingerprint
    # mismatch, and a REAL `uv tool install --reinstall --editable ~/cassini`
    # against the machine-wide install on a deps-fingerprint mismatch. Neither
    # is "ssh" in argv, so tests/conftest.py's network guard (deliberately
    # scoped to the real network hop only) does not catch it. This fixture's
    # own fake `docker` never covered it -- push_box_copy() never shells out
    # to `docker` -- so stub it here the same way test_write_side_queries.py
    # already does for the identical reach.
    monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
    monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
    _stub_roomy_box(monkeypatch)
    # cassini-98u1: _assert_image_matches_source() (called even earlier in
    # start_run(), before push_box_copy() above) resolves its own root via
    # srccache.resolved_source_root() by default -- a real `git fetch`
    # against GitHub, same class of unstubbed-network-reach gap as
    # push_box_copy's own, and caught the same way: point it at this real,
    # local checkout instead (it genuinely has Dockerfile.supervisor, so the
    # function's own build/refuse logic runs unchanged for tests that never
    # override this). Tests that specifically exercise rebuild/refuse/match
    # behavior stub `_assert_image_matches_source` wholesale instead, which
    # simply makes this line moot for them.
    monkeypatch.setattr(images.srccache, "resolved_source_root", lambda **kw: str(_REPO_ROOT))

    def calls() -> list[str]:
        return log.read_text().splitlines() if log.exists() else []

    return calls


class TestADatabaseCallWithNoFactsIsRefusedNotSubstituted:
    """cassini-txgi.1's own acceptance: a change to the database image or
    credentials in the repo under test cannot leave cassini describing the old
    one. Before this, `db=None` silently built salesagent's exact postgres
    (adcp_user/secure_password_change_me/postgres:17-alpine) — a repo whose
    profile never declared `[tool.cassini.db]`, or declared `needs_db`
    without it, got a REAL database, just someone else's. Proven against the
    real function, no daemon reached: the refusal happens before the first
    `docker_cli()` call this module would otherwise make.
    """

    def test_ensure_sidecar_refuses_with_no_db_facts(self, docker_argv, tmp_path):
        with pytest.raises(ValueError, match="ensure_sidecar"):
            sidecar.ensure_sidecar(
                capabilities.observer(),
                capabilities.mutator(),
                "sa-deadbeef",
                worktree="salesagent-1210",
                base=str(tmp_path),
            )
        # And nothing reached the daemon on the way to the refusal — the
        # failure is REFUSAL, not a docker call that then failed some other
        # way.
        assert docker_argv() == []

    def test_run_slice_supervised_refuses_with_no_db_facts_when_a_suite_needs_one(self, docker_argv, tmp_path):
        with pytest.raises(ValueError, match="ensure_sidecar"):
            slices.run_slice_supervised(
                capabilities.observer(),
                capabilities.mutator(),
                wid="sa-deadbeef",
                worktree="salesagent-1210",
                branch="main",
                run_id="abc123def456",
                suite="integration",
                workdir=str(tmp_path),
                command=["pytest"],
                needs_db=True,
                db=None,
            )

    def test_a_suite_declaring_no_need_for_a_database_never_hits_the_refusal(self, docker_argv, tmp_path):
        """`needs_db=False` must stay exactly as fast as it always was — no
        sidecar, no network, and therefore no facts to demand either."""
        slices.run_slice_supervised(
            capabilities.observer(),
            capabilities.mutator(),
            wid="sa-deadbeef",
            worktree="salesagent-1210",
            branch="main",
            run_id="abc123def456",
            suite="unit",
            workdir=str(tmp_path),
            command=["pytest"],
            needs_db=False,
            db=None,
        )
        assert not any(c.startswith("network create") for c in docker_argv())

    def test_the_hardcoded_salesagent_fallback_constants_are_gone(self):
        """The regression this whole class exists to hold closed: these four
        names used to be the silent fallback's own source. Their absence is
        the property, not an implementation detail — a future re-add of any
        one of them recreates the exact bug this ticket closed."""
        for name in ("PG_USER", "PG_PASS", "PG_IMAGE", "PG_TMPFS_SIZE"):
            assert not hasattr(lifecycle, name), f"lifecycle.{name} is back — that is the old silent fallback"


class TestASliceOwnsTheRemovalOfItsOwnTestsContainer:
    """cassini-s9p9: `--rm` raced cassini out of ever reading the one field that
    answers "did the ceiling do it".

    A `cassini test bdd` slice was SIGKILLed at ~91% of an 8554-item suite on a
    box with 59 GB free -- which rules out a host-wide OOM-killer and leaves the
    container's OWN cgroup ceiling (`--memory TEST_MEMORY`) as the candidate.
    Nobody could tell: by the time the investigation started, dmesg had rotated
    and the container was gone. Docker knows definitively -- `.State.OOMKilled`
    on that container -- and cassini never asked, because `--rm` hands the
    removal to the daemon, which performs it the moment the container exits.

    So the removal moves to this function: inspect the container it owns, then
    remove it by name in a `finally`. Asserted as SEQUENCE and as VALUE, because
    either half alone is worthless -- an inspect after a removal reads nothing,
    and a removal that only happens on the happy path is a leak.

    cassini-5zqh: every Docker reply here is one a real daemon gave, recorded
    as scenario slice-exits (`python tests/capture.py --scenario slice-exits`)
    and replayed to the real docker CLI. Each kill is a real one: a cgroup OOM
    kill at a lowered ceiling, a SIGKILL from outside, and an `rm -f` from
    another process while the slice runs. The assertions read what reached the
    daemon -- the create's own config, and the order its questions arrived in.
    """

    CONTAINER = sc.SLICE_CONTAINER

    def _drive(self, monkeypatch, tmp_path, case, *, refuse_at=None, allow_unused=False):
        """The real `run_slice_supervised()` against a replay of `case`.

        `refuse_at=n` makes cassini's own precondition refuse the n-th daemon
        round trip -- `verified_daemon()` raising `DaemonRefused`, which is
        the one way a call on this path raises rather than returning the
        daemon's error (every call passes check=False). That is cassini's own
        exception, not an invented reply: the daemon's answers to every call
        that IS made stay recorded ones.
        """
        config = tmp_path / "docker-config"
        config.mkdir(exist_ok=True)
        replay_cm = er.replayed(
            monkeypatch,
            "slice-exits",
            case,
            subst={"<tmp>": str(tmp_path)},
            config_dir=str(config),
            allow_unused=allow_unused or refuse_at is not None,
        )
        with replay_cm as replay, sc.slice_stand_ins(case):
            if refuse_at is not None:
                monkeypatch.setattr(runtime, "verified_daemon", _refusing_at(refuse_at))
            self.replay = replay
            got = slices.run_slice_supervised(
                capabilities.observer(), capabilities.mutator(), **sc.slice_kwargs(case, str(tmp_path))
            )
        return got, replay

    @staticmethod
    def _order(replay) -> list[str]:
        """What reached the daemon about this slice's container, in order."""
        out = []
        for x in replay.served:
            if x.method == "POST" and x.path.endswith("/containers/create"):
                out.append("create")
            elif x.method == "GET" and x.path.endswith(f"/containers/{sc.SLICE_CONTAINER}/json"):
                out.append("inspect")
            elif x.method == "DELETE" and x.path.endswith(f"/containers/{sc.SLICE_CONTAINER}"):
                out.append("rm")
        return out

    def test_the_launch_no_longer_asks_the_daemon_to_remove_the_container(self, monkeypatch, tmp_path):
        """THE change. `--rm` is not a cleanup strategy this path can keep: it
        removes the container at exit, which is the only moment its own kill
        verdict can still be read."""
        _got, replay = self._drive(monkeypatch, tmp_path, "exit-0")

        create = next(x for x in replay.served if x.path.endswith("/containers/create"))
        assert create.json_body()["HostConfig"]["AutoRemove"] is False, (
            f"the slice container is still auto-removed by the daemon, so the inspect below can only "
            f"ever lose the race: {create.json_body()['HostConfig']}"
        )
        assert create.target.endswith(f"?name={self.CONTAINER}"), create.target

    def test_the_kill_verdict_is_read_before_the_container_is_removed(self, monkeypatch, tmp_path):
        """The sequence, on the container this function actually started. An
        inspect issued after the removal reads nothing at all, which is exactly
        the state `--rm` left this path in.

        Every inspect sits between the create and the removal: the slice's
        own read of its start while it runs (cassini-rmo4.2, as many as the
        recorded answers took to report a real start), then the kill verdict.
        """
        _got, replay = self._drive(monkeypatch, tmp_path, "exit-0")

        order = self._order(replay)
        assert order[0] == "create" and order[-1] == "rm" and set(order[1:-1]) == {"inspect"}, (
            f"the slice's exit is not read between the run and the removal: {[x.target for x in replay.served]}"
        )
        assert len(order) >= 4, f"the slice's start and its kill verdict were not both read: {order}"
        removed = next(x for x in replay.served if x.method == "DELETE")
        assert "force=1" in removed.target, f"the container this function now owns is not force-removed: {removed}"

    def test_a_container_docker_says_hit_its_ceiling_says_so(self, monkeypatch, tmp_path):
        """The inspect's `{{.State.OOMKilled}}` template runs in the real CLI
        against the daemon's own document for a container its cgroup killed."""
        got, _replay = self._drive(monkeypatch, tmp_path, "oom")

        assert got.oom_killed is True, f"docker said OOMKilled=true and the slice's own record does not: {got!r}"
        assert got.returncode == 137, f"the exit code stopped being the RUN's own: {got!r}"

    def test_a_container_docker_says_was_not_oom_killed_records_that_observation(self, monkeypatch, tmp_path):
        """False is a real answer, not a default: it is what rules the ceiling
        OUT and sends the next investigation somewhere else. Recorded from a
        SIGKILL sent from outside the container."""
        got, _replay = self._drive(monkeypatch, tmp_path, "killed")

        assert got.returncode == 137, got
        assert got.oom_killed is False, f"docker's explicit 'no' was lost: {got!r}"

    def test_an_inspect_that_cannot_answer_claims_nothing(self, monkeypatch, tmp_path):
        """The tri-state's own third leg. A failed inspect (daemon gone,
        container already reaped) prints nothing, and reading that as False
        would state an observation nobody made -- the same rule
        `lifecycle._run_for_supervisor`'s exit-code read follows for the same
        reason. Recorded from a slice another process removed mid-run."""
        got, _replay = self._drive(monkeypatch, tmp_path, "reaped")

        assert got.oom_killed is None, f"an unanswered inspect was rendered as an answer: {got!r}"

    @staticmethod
    def _start_reads(case: str) -> int:
        """How many times the recorded slice read its own start while it ran
        (cassini-rmo4.2): every recorded inspect of its container but the
        last, which is the kill verdict. Each is one cassini round trip."""
        recorded = er.Scenario.load("slice-exits").cases[case].exchanges
        path = f"/containers/{sc.SLICE_CONTAINER}/json"
        return sum(1 for x in recorded if x.method == "GET" and x.path.endswith(path)) - 1

    def test_the_container_is_removed_even_when_reading_its_verdict_fails(self, monkeypatch, tmp_path):
        """Why the removal is in a `finally` and not merely after the inspect.
        Dropping `--rm` moves a promise the daemon used to keep into this
        function, and a cleanup that only runs on the happy path is how a box
        fills up with exited containers. The verdict's inspect is the round
        trip after the run and the slice's own start reads."""
        with pytest.raises(runtime.DaemonRefused):
            self._drive(monkeypatch, tmp_path, "exit-0", refuse_at=2 + self._start_reads("exit-0"))

    def test_the_removal_is_reached_by_the_failure_path_too(self, monkeypatch, tmp_path):
        """The same property, asserted on what reached the daemon rather than
        on the raise -- a `finally` that runs and sends nothing would satisfy
        the test above."""
        reads = self._start_reads("exit-0")
        with contextlib.suppress(runtime.DaemonRefused):
            self._drive(monkeypatch, tmp_path, "exit-0", refuse_at=2 + reads)

        assert self._order(self.replay) == ["create", *["inspect"] * reads, "rm"], (
            f"the slice's container survives a failure between its exit and its removal: "
            f"{[x.target for x in self.replay.served]}"
        )

    def test_a_removal_that_itself_fails_does_not_replace_the_runs_own_result(self, monkeypatch, tmp_path):
        """Cleanup is a courtesy. A box that cannot remove the container must
        still report what the suite did -- turning a real test result into a
        tidy-up error is the "a courtesy that fails the run" shape this codebase
        refuses everywhere else (and the reaper is the backstop that stops it
        leaking). The removal is the round trip after the verdict's."""
        got, _replay = self._drive(monkeypatch, tmp_path, "exit-1", refuse_at=3 + self._start_reads("exit-1"))

        assert got == lifecycle.SliceExit(returncode=1, oom_killed=False), (
            f"a failed removal was reported instead of the suite's own result: {got!r}"
        )


def _refusing_at(n: int):
    """A `verified_daemon()` that refuses its n-th call, the way a handshake
    that fails mid-slice does, and verifies every other one."""
    calls = {"n": 0}

    def verified() -> runtime.VerifiedDaemon:
        calls["n"] += 1
        if calls["n"] == n:
            raise runtime.DaemonRefused(f"refused round trip {n} (the daemon could not be verified)")
        return runtime.VerifiedDaemon(name=conftest.REPLAY_STUB_DAEMON_NAME, rootless=True, endpoint="stub")

    return verified


class TestTheSidecarAndItsNetworkAreOneUnit:
    def test_creating_a_sidecar_also_creates_its_network(self, docker_argv, tmp_path):
        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
        )
        calls = docker_argv()

        # Membership, not position: labels now sit between the verb and the
        # name, and an assertion coupled to argv ORDER would fail on every
        # future flag addition without anything actually being wrong.
        assert any(c.startswith("network create") and "sa-deadbeef-net" in c for c in calls), (
            f"no network was created alongside the sidecar: {calls}"
        )
        assert any("run -d" in c and "--name sa-deadbeef-pg" in c for c in calls), f"no sidecar was created: {calls}"

    def test_the_network_is_created_before_the_container_that_joins_it(self, docker_argv, tmp_path):
        """Ordering is not cosmetic — `docker run --network X` fails if X is absent."""
        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
        )
        calls = docker_argv()

        net_at = next(i for i, c in enumerate(calls) if c.startswith("network create"))
        run_at = next(i for i, c in enumerate(calls) if c.startswith("run -d"))
        assert net_at < run_at, f"container created before its network: {calls}"

    def test_the_sidecar_joins_the_network_named_for_the_same_worktree(self, docker_argv, tmp_path):
        """The pairing is by worktree id. A mismatch here is how one leaks."""
        net = sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
        )
        run = next(c for c in docker_argv() if c.startswith("run -d"))

        assert net == "sa-deadbeef-net"
        assert "--network sa-deadbeef-net" in run
        assert "--network-alias postgres" in run, "the app resolves the DB by the alias `postgres`"


class TestASidecarCanBePublishedForAFullRun:
    """cassini-j4a4: a full run's exec'd command shares nothing with the
    sidecar but the host network namespace (it execs directly inside the
    host-networked supervisor, never joining the sidecar's own bridge
    network the way a slice's per-command container does) -- so it can only
    reach the sidecar via a published loopback port, not the bridge alias
    `postgres`. `publish=True` is how a caller asks for that port; see
    tests/test_full_run_sidecar_reachability.py for the real-daemon proof
    that the resulting DSN is actually reachable, not just shaped right.
    """

    def test_publish_adds_the_loopback_port_flag_on_cold_create(self, docker_argv, tmp_path):
        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
            publish=True,
        )
        run = next(c for c in docker_argv() if c.startswith("run -d"))

        assert "-p 127.0.0.1::5432" in run, f"publish=True never asked docker to bind a loopback port: {run}"

    def test_publish_false_never_adds_the_port_flag(self, docker_argv, tmp_path):
        """The default. Salesagent's own sidecar (always warmed by a SLICE,
        never a full run) must see byte-identical create argv to before this
        ticket -- this is the no-regression half of that claim."""
        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
        )
        run = next(c for c in docker_argv() if c.startswith("run -d"))

        assert "-p " not in run and "--publish" not in run, f"publish=False leaked a port flag anyway: {run}"

    def _fake_warm_sidecar(self, tmp_path, monkeypatch, *, published: bool):
        """A `<wid>-pg` that is already RUNNING (`ps -q` returns an id) and
        whose network is already labelled ours (`network inspect` succeeds
        with the owner label) -- the warm-reuse case `publish=True` has to
        decide about. `docker port` answers empty (unpublished) or a real
        address, depending on `published`."""
        log = tmp_path / "argv.log"
        fake_bin = tmp_path / "fakebin"
        fake_bin.mkdir()
        fake = fake_bin / "docker"
        port_reply = "127.0.0.1:55123" if published else ""
        fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$CASSINI_TEST_DOCKER_LOG"\n'
            'case "$1 $2" in\n'
            '  "ps -q") printf "abc123\\n"; exit 0 ;;\n'
            '  "network inspect") printf "cassini\\n"; exit 0 ;;\n'
            "esac\n"
            'case "$1" in\n'
            f"  \"port\") printf '{port_reply}\\n'; exit 0 ;;\n"
            "esac\n"
            "exit 0\n"
        )
        fake.chmod(0o755)
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.setenv("CASSINI_TEST_DOCKER_LOG", str(log))
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")

        def calls() -> list[str]:
            return log.read_text().splitlines() if log.exists() else []

        return calls

    def test_a_warm_unpublished_sidecar_is_recreated_when_publish_is_requested(self, tmp_path, monkeypatch):
        """Reuse cannot retrofit a port onto a container docker already
        built -- a full run asking for one from a sidecar a SLICE warmed
        first must get a recreated, published container, not a silently
        unreachable warm one."""
        calls = self._fake_warm_sidecar(tmp_path, monkeypatch, published=False)

        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
            publish=True,
        )

        argv = calls()
        assert any(c.startswith("rm -f sa-deadbeef-pg") for c in argv), (
            f"a warm-but-unpublished sidecar was reused as-is instead of recreated: {argv}"
        )
        assert any("run -d" in c and "-p 127.0.0.1::5432" in c for c in argv), (
            f"the recreated sidecar was not created published: {argv}"
        )

    def test_a_warm_published_sidecar_is_reused_without_recreating(self, tmp_path, monkeypatch):
        """The inverse, so the recreate branch cannot pass by recreating
        unconditionally: a sidecar already published (an earlier full run
        warmed it) must be left running, not churned on every call."""
        calls = self._fake_warm_sidecar(tmp_path, monkeypatch, published=True)

        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
            publish=True,
        )

        argv = calls()
        assert not any(c.startswith("rm -f sa-deadbeef-pg") for c in argv), (
            f"an already-published warm sidecar was recreated anyway: {argv}"
        )
        assert not any(c.startswith("run -d") for c in argv), f"a warm sidecar was recreated anyway: {argv}"


class TestSidecarPublishedPort:
    """`sidecar_published_port()` is queried fresh from the daemon rather
    than threaded through `ensure_sidecar()`'s own return value -- see that
    function's docstring for why. Covered here in isolation: it is called
    from a DIFFERENT process than the one that may have created the sidecar
    (supervisor.py's full-run branch), so its own parsing has no other test
    that would catch a regression."""

    def _fake_docker_port(self, tmp_path, monkeypatch, *, reply: str) -> None:
        fake_bin = tmp_path / "fakebin"
        fake_bin.mkdir()
        fake = fake_bin / "docker"
        fake.write_text(f"#!/bin/sh\ncase \"$1\" in port) printf '{reply}'; exit 0 ;; esac\nexit 0\n")
        fake.chmod(0o755)
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")

    def test_a_published_port_is_parsed_from_the_daemons_reply(self, tmp_path, monkeypatch):
        self._fake_docker_port(tmp_path, monkeypatch, reply="127.0.0.1:55123\n")
        assert state.sidecar_published_port(capabilities.observer(), "sa-deadbeef") == 55123

    def test_an_unpublished_sidecar_reports_no_port(self, tmp_path, monkeypatch):
        self._fake_docker_port(tmp_path, monkeypatch, reply="")
        assert state.sidecar_published_port(capabilities.observer(), "sa-deadbeef") is None


class TestThereIsOneWayToKill:
    """The pgrep fallback is gone, because it could never fire.

    `find_run_pid` pgrepped for `.sa-run.sh`, an artefact deleted with the
    payload — nothing writes it, so the branch was unreachable. Third instance
    of the same shape after the ATTACH heuristic and the follow fallback: a
    fallback kept because removing it felt riskier than leaving it, long after
    it stopped being able to match.

    One way to launch, one way to kill.
    """

    def test_the_pgrep_locator_is_gone(self):
        assert not hasattr(lifecycle, "find_run_pid")

    def test_the_pgrep_killer_is_gone(self):
        assert not hasattr(lifecycle, "kill")

    def test_killing_is_by_label_not_by_name(self):
        """Located through find_supervisor, which filters on owner+role+wid. A
        NAME filter (`sa-<wid>`) would also match the sidecar and the slices, so
        killing a run would take the warm database out from under a sibling.

        The terms are built in `state.supervisor_refs()`, which
        `find_supervisor()` and the kill's own lookup share (cassini-ry7g.1: the
        kill removes the references the daemon listed, so it asks for them, not
        for strings; cassini-ry7g.2: the lookup is a read, so state.py owns it)."""
        import inspect

        src = inspect.getsource(state.supervisor_refs)
        assert "labels.ROLE" in src and "labels.WID" in src, "kill stopped being label-scoped"
        # No "pgrep not in kill_supervisor" assertion: its docstring NAMES pgrep
        # while explaining why the old locator is gone, and that prose should
        # survive. The absence that matters is the FUNCTION, asserted above.


class TestEveryCreatedResourceIsLabelled:
    """P2's whole point: the reaper can only scope itself to what saci owns if
    saci says so at creation. `docker network prune -f` having no concept of
    ownership is what gave the old cleanup blast radius over every tenant.
    """

    def test_the_sidecar_and_its_network_are_both_labelled(self, docker_argv, tmp_path):
        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
        )
        calls = docker_argv()

        net = next(c for c in calls if c.startswith("network create"))
        pg = next(c for c in calls if c.startswith("run -d"))
        for argv, what in ((net, "network"), (pg, "sidecar")):
            assert "cassini.owner=cassini" in argv, f"{what} is unlabelled — the reaper cannot tell it is ours"
            assert "cassini.wid=sa-deadbeef" in argv
            assert "cassini.worktree=salesagent-1210" in argv, (
                f"{what} carries no worktree; wid is a one-way sha1, so a monitor would print the hash"
            )

    def test_the_pair_agrees_on_which_worktree_it_serves(self, docker_argv, tmp_path):
        """A mismatch here is how a network outlives the container it belongs to:
        the reaper matches them by wid, so differing wids orphan one of them."""
        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
        )
        calls = docker_argv()
        net = next(c for c in calls if c.startswith("network create"))
        pg = next(c for c in calls if c.startswith("run -d"))

        def wid_of(argv):
            return next(t for t in argv.split() if t.startswith("cassini.wid="))

        assert wid_of(net) == wid_of(pg)

    def test_the_sidecar_carries_no_run_scoped_labels(self, docker_argv, tmp_path):
        """It is reused across runs, and labels are immutable — a run-id here
        would freeze and go stale exactly like sa-run.meta."""
        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
        )
        pg = next(c for c in docker_argv() if c.startswith("run -d"))

        assert "cassini.run-id" not in pg
        assert "cassini.branch" not in pg

    def test_a_supervised_slice_carries_its_kind(self, docker_argv):
        """A slice is a supervisor with a different COMMAND, so it is labelled
        by the same code path as a run. The bare-container implementation that
        used to build these flags itself is deleted, not deprecated - a second
        way to create a container is the leak surface, whether or not anything
        currently calls it."""
        launch_mod.launch(
            capabilities.observer(),
            capabilities.mutator(),
            kind=labels.Kind.TEST,
            wid="sa-aaa",
            worktree="w",
            branch="main",
            base="/srv/sa-runs",
            workdir="/srv/sa-runs/sa-aaa",
            suites=("unit",),
            command=["./run_all_tests.sh", "ci", "unit"],
        )
        flat = " ".join(docker_argv())
        assert f"{labels.KIND}={labels.Kind.TEST.value}" in flat
        assert f"{labels.ROLE}={labels.Role.SUPERVISOR.value}" in flat

    def test_an_unlabelled_network_in_use_is_left_alone(self, tmp_path, monkeypatch):
        """Relabelling must never take a network out from under running work.

        Slices attach to it too, not just the paired sidecar. The first version
        of this migration assumed otherwise and failed a real test run on
        worker-vm: `network rm` reported active endpoints, and because the
        follow-up `create` was checked, the whole slice died.
        """
        log = tmp_path / "argv.log"
        fake_bin = tmp_path / "fakebin"
        fake_bin.mkdir()
        fake = fake_bin / "docker"
        fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$CASSINI_TEST_DOCKER_LOG"\n'
            'case "$1 $2" in\n'
            '  "network inspect") printf "\\n"; exit 0 ;;\n'
            '  "ps -aq") printf "abc123\\n"; exit 0 ;;\n'  # something IS attached
            "esac\n"
            "exit 0\n"
        )
        fake.chmod(0o755)
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.setenv("CASSINI_TEST_DOCKER_LOG", str(log))
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")

        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
        )
        calls = log.read_text().splitlines()

        assert not any(c.startswith("network rm") for c in calls), (
            f"removed a network that still has endpoints: {calls}"
        )

    def test_an_unlabelled_idle_network_is_replaced(self, tmp_path, monkeypatch):
        """A network that predates the label migration is reused forever.

        `ensure_sidecar` used to check only that the network EXISTED, so an old
        one survived unlabelled while its sidecar came back labelled — leaving
        the reaper able to find one half of a pair it must reap as a unit.
        Confirmed live on worker-vm before this fix.
        """
        log = tmp_path / "argv.log"
        fake_bin = tmp_path / "fakebin"
        fake_bin.mkdir()
        fake = fake_bin / "docker"
        # `network inspect` SUCCEEDS (the network exists) but prints no owner.
        fake.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$*" >> "$CASSINI_TEST_DOCKER_LOG"\n'
            "# network exists but prints no owner; nothing is attached to it.\n"
            'case "$1 $2" in "network inspect") printf "\\n"; exit 0 ;; esac\n'
            "exit 0\n"
        )
        fake.chmod(0o755)
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.setenv("CASSINI_TEST_DOCKER_LOG", str(log))
        monkeypatch.setenv("PATH", f"{fake_bin}:{os.environ['PATH']}")

        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            "sa-deadbeef",
            worktree="salesagent-1210",
            base=str(tmp_path),
            db=TEST_DB,
        )
        calls = log.read_text().splitlines()

        assert any(c.startswith("network rm") for c in calls), (
            f"unlabelled network left in place — it can never be reaped: {calls}"
        )
        created = next(c for c in calls if c.startswith("network create"))
        assert "cassini.owner=cassini" in created


class TestTheAppsComposeStackIsCleanable:
    """The containers cassini creates are the cheap ones.

    Measured on the box: 21 running containers, 0 carrying cassini.owner. Every
    cleanup path filters on our namespace, and the five-to-seven containers per
    run that actually hold postgres, the proxy and the node servers are created
    by `docker compose` INSIDE the run, through the mounted socket. They are
    compose's containers, not ours, so nothing we had could see them — three
    orphaned stacks were live at the time of measurement, two of them from a
    single worktree inside one hour.

    The fix needs no label of ours. Compose stamps
    com.docker.compose.project.working_dir on everything it creates, and that is
    /srv/sa-runs/<wid> — deterministic ownership, written by someone else.
    """

    def _cli(self, calls, *, containers=(), networks=(), volumes=(), projects=()):
        def fake(args, **kw):
            calls.append(args)

            class R:
                returncode = 0
                stdout = ""

            if args[:2] == ["ps", "-aq"]:
                R.stdout = "\n".join(containers)
            elif args[0] == "ps":
                R.stdout = "\n".join(projects)
            elif args[0] == "network":
                R.stdout = "\n".join(networks)
            elif args[0] == "volume":
                R.stdout = "\n".join(volumes)
            return R()

        return fake

    def test_it_finds_the_stack_by_run_directory(self, monkeypatch):
        calls = []
        _fake_cli = self._cli(calls, projects=["adcp-test-50"])
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        state.compose_projects_for(capabilities.observer(), "/srv/sa-runs/sa-ccd9dee7")
        flat = " ".join(" ".join(c) for c in calls)
        assert "com.docker.compose.project.working_dir=/srv/sa-runs/sa-ccd9dee7" in flat

    def _replayed_removal(self, monkeypatch, tmp_path, case: str):
        """`remove_compose_stack()` against a replay of compose-stack/<case>,
        recorded against a real daemon (`python tests/capture.py --scenario
        compose-stack`): real containers, network and volume carrying only
        compose's labels. Returns what it reported and the requests, in order."""
        config = tmp_path / "docker-config"
        config.mkdir(exist_ok=True)
        with er.replayed(monkeypatch, "compose-stack", case, config_dir=str(config)) as replay:
            gone = launch_mod.remove_compose_stack(capabilities.observer(), capabilities.mutator(), sc.STACK_WORKDIR)
        return gone, replay.served

    def test_it_removes_containers_before_the_network(self, monkeypatch, tmp_path):
        """A network cannot be removed while a container is still attached —
        the same ordering the sidecar already depends on."""
        _gone, served = self._replayed_removal(monkeypatch, tmp_path, "with-network")
        kinds = [
            "rm" if x.method == "DELETE" and "/containers/" in x.path else "network"
            for x in served
            if (x.method == "DELETE" and "/containers/" in x.path) or "/networks" in x.path
        ]
        assert "rm" in kinds, f"never removed containers: {[f'{x.method} {x.path}' for x in served]}"
        assert "network" in kinds, f"never reached the stack's network: {[f'{x.method} {x.path}' for x in served]}"
        assert kinds.index("network") > max(i for i, k in enumerate(kinds) if k == "rm"), (
            f"removed the network too early: {kinds}"
        )

    def test_it_removes_the_projects_volumes_too(self, monkeypatch, tmp_path):
        """A leaked test database is unbounded disk. This is what `compose
        down -v` does, and these volumes are recreated on every run."""
        gone, served = self._replayed_removal(monkeypatch, tmp_path, "with-volume")
        removed_volumes = [x.path for x in served if x.method == "DELETE" and "/volumes/" in x.path]
        assert removed_volumes, f"left volumes behind: {[f'{x.method} {x.path}' for x in served]}"
        assert f"{sc.STACK_PROJECT}: volume {sc.STACK_PROJECT}_creative_pg_data" in gone, gone

    def test_another_worktrees_stack_is_never_touched(self, monkeypatch):
        """The blast radius that matters. Keying on the run DIRECTORY rather
        than the project name is what makes this safe: the box also runs
        agent-stark-fdbf3c0d and sa-0a76f566, which have no /srv/sa-runs
        working_dir at all."""
        calls = []
        _fake_cli = self._cli(calls, projects=[])
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        launch_mod.remove_compose_stack(capabilities.observer(), capabilities.mutator(), "/srv/sa-runs/sa-ccd9dee7")
        removals = [c for c in calls if "rm" in c or "-f" in c]
        assert removals == [], f"removed something with no stack present: {removals}"

    def test_nothing_happens_when_the_run_has_no_stack(self, monkeypatch):
        calls = []
        _fake_cli = self._cli(calls, projects=[])
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert (
            launch_mod.remove_compose_stack(capabilities.observer(), capabilities.mutator(), "/srv/sa-runs/sa-none")
            == []
        )


def _replayed_kill(monkeypatch, tmp_path, case: str):
    """Run `kill_supervisor()` against a replay of kill/<case>. Returns the
    `Killed` record, the ids the recorded world gave each container, and the
    requests that reached the daemon."""
    config = tmp_path / "docker-config"
    config.mkdir(exist_ok=True)
    with er.replayed(monkeypatch, "kill", case, config_dir=str(config)) as replay:
        killed = kill.kill_supervisor(capabilities.observer(), capabilities.mutator(), **sc.kill_kwargs(case))
    ids = er.Scenario.load("kill").cases[case].facts["ids"]
    return killed, ids, replay.served


def _removed_ids(served) -> list[str]:
    """The containers a kill force-removed, in the order it asked."""
    return [x.path.rsplit("/", 1)[-1] for x in served if x.method == "DELETE" and "/containers/" in x.path]


class TestKillReapsTheComposeStackSafely:
    """cassini-2g5 item 1, then cassini-fudf: kill_supervisor must leave no
    container it created still running, without expanding its blast radius
    beyond what the caller asked to kill.

    Before cassini-2g5, kill_supervisor removed only the supervisor by label and
    never touched the app's compose stack (postgres/proxy/server-gw*), which
    carries com.docker.compose.* labels and none of ours.

    cassini-fudf then found the deeper fault: the stack was reachable ONLY
    through a LIVE, correctly-labelled supervisor, because kill_supervisor
    entered via find_supervisor() with running_only=True defaulted. So an EXITED
    supervisor (cassini-fmm) or one carrying no cassini.workdir (cassini-8uii)
    made the whole stack unreachable, and kill reported success having removed
    nothing. Those two are one bug, and the cases are pinned below.

    The stack may still only be reaped once no RUNNING sibling supervisor owns
    that workdir -- a worktree carries concurrent runs sharing one workdir, and
    reaping unconditionally would destroy a sibling's live postgres, the exact
    cross-run blast radius run_id scoping (cassini-u39) exists to prevent. That
    guard is no longer an invisible inline `if`: it is reported as `conflicts`.

    cassini-5zqh: the daemon is a replay of scenario kill, recorded against a
    real one (`python tests/capture.py --scenario kill`): real supervisors
    carrying the labels `labels.build()` gives them, and real containers
    carrying only compose's two labels. The ids below are the ones that daemon
    gave them, named by the recording's own facts.
    """

    def test_the_sole_supervisor_for_a_workdir_has_its_compose_stack_reaped(self, monkeypatch, tmp_path):
        killed, ids, served = _replayed_kill(monkeypatch, tmp_path, "sole")

        assert list(killed) == [ids["sup1"]]
        assert ids["sup1"] in _removed_ids(served), f"the supervisor was never removed: {_removed_ids(served)}"
        assert {ids["web"], ids["db"]} <= set(killed.removed), (
            f"the sole supervisor's own compose stack was left running after kill: {killed}"
        )

    def test_a_sibling_supervisor_still_running_for_the_same_workdir_blocks_the_reap(self, monkeypatch, tmp_path):
        killed, ids, _served = _replayed_kill(monkeypatch, tmp_path, "sibling")

        assert list(killed) == [ids["sup1"]]
        assert ids["db"] not in killed.removed, (
            f"a sibling supervisor (sup2) still owns this workdir, but its compose stack was "
            f"reaped anyway -- blast radius beyond what the caller asked to kill: {killed}"
        )
        assert ids["db"] in killed.spared
        assert [c.id for c in killed.conflicts] == [ids["sup2"]], (
            "the sibling that blocked the reap must be REPORTED, not silently obeyed -- "
            "an invisible guard is what made cassini-fmm unreadable from the CLI"
        )

    def test_an_exited_supervisors_stack_is_still_reachable(self, monkeypatch, tmp_path):
        """cassini-fmm. The reported state: `sa-...-supervisor-... Exited (1) 2
        hours ago` beside `sa-...-tls-gw3 Up 53 minutes (unhealthy)`.

        The chain used to be entered via find_supervisor(running_only=True), so
        an exited supervisor yielded no workdir and the stack was never reached
        -- kill reported success and removed nothing.
        """
        killed, ids, _served = _replayed_kill(monkeypatch, tmp_path, "exited")

        assert ids["tls-gw3"] in killed.removed, (
            f"an EXITED supervisor's compose stack was unreachable, so kill left it running: {killed}"
        )

    def test_a_supervisor_with_no_workdir_label_still_has_its_stack_reaped(self, monkeypatch, tmp_path):
        """cassini-8uii. A supervisor carrying no cassini.workdir (pre-cassini-
        03k.37 containers, or the old bash payload) was skipped entirely, so the
        eight compose services it created outlived a kill that reported success.

        The workdir is now resolvable from the WID itself, under either root, so
        no label is required to reach the stack.
        """
        killed, ids, _served = _replayed_kill(monkeypatch, tmp_path, "no-workdir-label")

        assert ids["db"] in killed.removed, (
            f"a supervisor with no workdir label left its whole compose stack running: {killed}"
        )

    def test_a_slice_stack_under_the_other_mirror_root_is_reachable(self, monkeypatch, tmp_path):
        """The slice half of the population. A reader that knew only
        /srv/sa-runs could not see this stack at all."""
        killed, ids, _served = _replayed_kill(monkeypatch, tmp_path, "slice-root")

        assert ids["db"] in killed.removed, f"a slice's compose stack was unreachable: {killed}"


class TestAnEmptyKillIsNotAssumedQuiet:
    """cassini-21hq. `Killed.__bool__` is `bool(supervisors)`, so a kill that
    found no supervisor of its OWN scope used to be indistinguishable from a
    genuinely quiet worktree -- reported live: `cassini kill` printed only
    "no compose stack of its own to remove" with no "killed supervisor ..."
    line at all, exit 0, while `cassini run --detach` two commands later
    attached to the run that never actually stopped.

    `still_live` closes the gap by asking the ONE question that already
    answers it correctly elsewhere (`model.PollStatus.is_live`, polled by
    `state.is_live`), but only when
    `supervisors` came back empty -- a normal kill that found and removed its
    own supervisor never pays for the extra round trip.

    The daemon is a replay of scenario kill, as above.
    """

    def test_a_stale_run_id_scope_that_misses_a_live_sibling_is_flagged(self, monkeypatch, tmp_path):
        """The confirmed shape: `cassini kill`'s own `run_id` narrowing (from
        `latest_of`) picked a DIFFERENT run than the one genuinely alive. The
        scoped supervisor query finds nothing of its own, and the attribution
        surfaces the live sibling as a `conflict`. `still_live` is the poll's
        answer (cassini-ry7g.2: one liveness predicate, not the sibling list
        OR-ed with it), and in this world the poll sees sup-live running, which
        is what the stand-in answers."""
        monkeypatch.setattr(state, "is_live", lambda *a, **k: True)
        killed, ids, _served = _replayed_kill(monkeypatch, tmp_path, "stale-scope")
        assert killed.supervisors == ()
        assert [c.id for c in killed.conflicts] == [ids["sup-live"]]
        assert killed.still_live is True

    def test_an_orphaned_run_with_no_supervisor_at_all_is_flagged(self, monkeypatch, tmp_path):
        """cassini-fmm's shape one step further: not even an EXITED supervisor
        remains (already reaped, or never labelled), so `containers_for` finds
        no `conflicts` either -- that field is only ever populated for a
        SCOPED query. `state.is_live()` is the fallback that still catches a
        genuinely running stack in this case."""
        monkeypatch.setattr(state, "is_live", lambda *a, **k: True)
        killed, _ids, _served = _replayed_kill(monkeypatch, tmp_path, "empty")
        assert killed.supervisors == ()
        assert killed.conflicts == ()
        assert killed.still_live is True

    def test_genuinely_nothing_here_stays_quiet(self, monkeypatch, tmp_path):
        """The ordinary no-op this fix must not make noisy: a wid with no run
        at all still answers `still_live=False`, unchanged."""
        monkeypatch.setattr(state, "is_live", lambda *a, **k: False)
        killed, _ids, _served = _replayed_kill(monkeypatch, tmp_path, "empty")
        assert killed.supervisors == ()
        assert killed.still_live is False

    def test_a_successful_kill_never_pays_for_the_liveness_round_trip(self, monkeypatch, tmp_path):
        """`still_live` only matters when there is nothing else to report --
        a kill that DID find its own supervisor must not call state.is_live()
        at all."""

        def _boom(*a, **k):
            raise AssertionError("state.is_live() called despite a supervisor already being found")

        monkeypatch.setattr(state, "is_live", _boom)
        killed, ids, _served = _replayed_kill(monkeypatch, tmp_path, "supervisor-only")
        assert killed.supervisors == (ids["sup1"],)
        assert killed.still_live is False


class TestStartRunsLaunchLockIsGenuinelyLocalNotTheBoxPath:
    """cassini-djs9/cassini-m2js, at the REAL call site rather than the
    primitive alone. `slots.wid_lock` is not stubbed anywhere in this class
    — only `docker_cli`/`push_box_copy`/`_assert_image_matches_source`/
    `ensure_image` (this run's box-side side effects) are, exactly as the
    module's OTHER `start_run()` tests already do. `base` is the real
    production default (`/srv/sa-runs`), unwritable on this machine — if
    `start_run()` ever again locked on `base` directly instead of `slots.
    orchestrator_lock_base()`, this would reproduce the exact crash
    (`OSError [Errno 30] Read-only file system: '/srv'`) rather than merely
    asserting a mock was called with the right arguments, which is precisely
    the gap the djs9 postmortem named: every test stubbed `base` as a
    writable `tmp_path`, so the REAL primitive was never combined with the
    REAL production argument.
    """

    def _launch(self, monkeypatch, tmp_path, *, kind=labels.Kind.RUN):
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg-cache"))
        # cassini-unhj: the real function now returns the CONFIRMED DIGEST
        # (identity roadmap step 4), threaded straight into the launch argv
        # below -- a stub returning None would poison that argv with a
        # non-string element (`" ".join()` calls in this file's own argv
        # assertions would crash on it), so the stub matches the real
        # contract's shape with a stand-in value instead.
        monkeypatch.setattr(images, "assert_image_matches_source", lambda *a, **k: "sha256:" + "a" * 64)
        monkeypatch.setattr(launch_mod, "remove_compose_stack", lambda o, m, w: [])
        monkeypatch.setattr(images, "ensure_image", lambda *a, **k: None)
        monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
        monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
        _stub_roomy_box(monkeypatch)
        # This class is about the ORCHESTRATOR-local lock specifically (see
        # class docstring) -- the box-side lock (cassini-u666's own "two
        # DIFFERENT machines" scenario) is covered separately, in
        # TestBoxRunLaunchLockClosesTheCrossMachineRace below.
        monkeypatch.setattr(runtime, "_run_remote", _stub_box_lock_round_trip)

        def fake(args, **kw):
            class R:
                returncode = 0
                stdout = ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        return launch_mod.start_run(
            capabilities.observer(),
            capabilities.mutator(),
            wid="sa-realcrash",
            worktree="w",
            branch=None,
            run_id="r" * 32,
            base="/srv/sa-runs",  # the REAL, unwritable-here production default
            workdir="/srv/sa-runs/sa-realcrash",
            suites=(),
            command=["true"],
            kind=kind,
        )

    def test_a_run_launch_does_not_crash_locking_on_the_unwritable_box_path(self, monkeypatch, tmp_path):
        assert not os.access("/srv", os.W_OK), (
            "this test's whole point requires /srv to be unwritable here -- if this fails, the "
            "test environment itself can write to /srv/sa-runs, which would hide the regression"
        )
        # Must not raise. Before cassini-m2js's fix, this OSError'd exactly like
        # the real remote-orchestrated crash the djs9 postmortem describes.
        self._launch(monkeypatch, tmp_path)

    def test_the_real_call_site_actually_used_the_resolved_local_base(self, monkeypatch, tmp_path):
        """Not a fixture-stubbed passthrough: a REAL lock directory must exist
        under the REAL (redirected) orchestrator_lock_base() afterward, which
        only happens if start_run() genuinely called `slots.wid_lock()` with
        that value rather than silently no-op'ing or swallowing an error."""
        self._launch(monkeypatch, tmp_path)
        lock_dir = tmp_path / "xdg-cache" / "cassini" / "orchestrator-locks" / slots.LOCKS_DIR
        assert lock_dir.is_dir(), f"start_run() did not create a lock under orchestrator_lock_base(): {lock_dir}"
        assert list(lock_dir.glob("sa-realcrash-run-launch.lock")), (
            f"no lock file for this wid+kind under {lock_dir} -- start_run() may not have used the right key"
        )

    def test_a_test_kind_slice_takes_no_launch_lock_at_all(self, monkeypatch, tmp_path):
        """Scoped to Kind.RUN only (see start_run()'s own comment): several
        slices of one worktree legitimately run at once, up to the slot cap,
        and locking every kind here would serialize them instead of the one
        race this closes."""
        self._launch(monkeypatch, tmp_path, kind=labels.Kind.TEST)
        lock_dir = tmp_path / "xdg-cache" / "cassini" / "orchestrator-locks" / slots.LOCKS_DIR
        assert not lock_dir.exists() or not list(lock_dir.glob("*-run-launch.lock")), (
            "a Kind.TEST launch took the RUN-launch lock -- it should never be scoped to kind=TEST"
        )


class TestBoxRunLaunchLockClosesTheCrossMachineRace:
    """cassini-u666's own independent diagnosis of this same bug named the
    gap directly: a client-LOCAL mutex (`slots.wid_lock(orchestrator_lock_
    base(), ...)`, covered above) restores a single machine's own launches
    to sanity, but does NOT close cassini-djs9's real scenario -- TWO
    DIFFERENT orchestrating machines (two Macs, or a Mac and `example`)
    pointed at the SAME box for the SAME worktree at once, neither of which
    can see the other's client-local lock. `lifecycle._box_run_launch_lock`
    closes that by making the BOX itself the arbiter, reached through
    `runtime.run_remote()` -- real `mkdir`/`rm` against a real (tmp_path-
    redirected, standing in for the box) directory in every test below,
    never a mock asserting its own configuration back.
    """

    def test_two_concurrent_launches_of_one_wid_do_not_both_hold_the_lock(self, monkeypatch, tmp_path):
        import threading

        monkeypatch.setenv("CASSINI_LOCAL", "1")  # run_remote() collapses to a REAL local bash -c
        base = str(tmp_path)
        inside = 0
        max_seen = 0
        guard = threading.Lock()

        def worker():
            nonlocal inside, max_seen
            with lifecycle._box_run_launch_lock(base, "sa-cross"):
                with guard:
                    inside += 1
                    max_seen = max(max_seen, inside)
                time.sleep(0.1)
                with guard:
                    inside -= 1

        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        assert max_seen == 1, f"two 'machines' held the box-side launch lock at once: max_seen={max_seen}"

    def test_the_lock_directory_is_removed_on_release(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        base = str(tmp_path)
        with lifecycle._box_run_launch_lock(base, "sa-rel"):
            lock_dir = Path(base) / slots.LOCKS_DIR / "sa-rel-run-launch.d"
            assert lock_dir.is_dir(), "the lock was never actually created on the box"
        assert not lock_dir.exists(), "the box-side lock directory was not cleaned up on release"

    def test_the_lock_is_released_even_when_the_body_raises(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        base = str(tmp_path)
        with pytest.raises(ValueError):
            with lifecycle._box_run_launch_lock(base, "sa-boom"):
                raise ValueError("boom")
        with lifecycle._box_run_launch_lock(base, "sa-boom"):
            pass  # would hang (and the test would time out) if the first lock leaked

    def test_a_stale_lock_left_by_a_crashed_holder_is_reclaimed(self, monkeypatch, tmp_path):
        """The `mkdir` mutex gets no kernel crash-recovery the way `flock`
        does -- a holder that dies leaves a real, inert lock directory
        behind. Simulated here by pre-creating one with an ancient
        timestamp, exactly what a holder that died _RUN_LAUNCH_LOCK_STALE_S+
        ago would have left."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        base = str(tmp_path)
        stale_dir = Path(base) / slots.LOCKS_DIR / "sa-stale-run-launch.d"
        stale_dir.mkdir(parents=True)
        (stale_dir / "owner").write_text(str(time.time() - lifecycle._RUN_LAUNCH_LOCK_STALE_S - 60))

        # Must NOT wait out the full timeout -- reclaimed almost immediately.
        started = time.monotonic()
        with lifecycle._box_run_launch_lock(base, "sa-stale"):
            pass
        assert time.monotonic() - started < 15.0, "a stale lock was not reclaimed promptly"

    def test_start_run_actually_takes_the_box_side_lock_not_a_fixture_stub(self, monkeypatch, tmp_path):
        """Not a fixture-stubbed passthrough: drives the REAL `start_run()`
        with a REAL, writable `base` (standing in for the box) and confirms
        the box-side lock directory existed and was cleaned up -- proof the
        real call site used `_box_run_launch_lock`, not a no-op."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        base = str(tmp_path)
        # cassini-unhj: the real function now returns the CONFIRMED DIGEST
        # (identity roadmap step 4), threaded straight into the launch argv
        # below -- a stub returning None would poison that argv with a
        # non-string element (`" ".join()` calls in this file's own argv
        # assertions would crash on it), so the stub matches the real
        # contract's shape with a stand-in value instead.
        monkeypatch.setattr(images, "assert_image_matches_source", lambda *a, **k: "sha256:" + "a" * 64)
        monkeypatch.setattr(launch_mod, "remove_compose_stack", lambda o, m, w: [])
        monkeypatch.setattr(images, "ensure_image", lambda *a, **k: None)
        monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
        monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
        _stub_roomy_box(monkeypatch)

        seen_lock_dir_during: list[bool] = []
        real_lock = lifecycle._box_run_launch_lock

        @contextlib.contextmanager
        def spying_lock(b, wid):
            with real_lock(b, wid):
                seen_lock_dir_during.append((Path(b) / slots.LOCKS_DIR / f"{wid}-run-launch.d").is_dir())
                yield

        monkeypatch.setattr(lifecycle, "_box_run_launch_lock", spying_lock)

        def fake(args, **kw):
            class R:
                returncode = 0
                stdout = ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        launch_mod.start_run(
            capabilities.observer(),
            capabilities.mutator(),
            wid="sa-wired",
            worktree="w",
            branch=None,
            run_id="r" * 32,
            base=base,
            workdir=f"{base}/sa-wired",
            suites=(),
            command=["true"],
        )
        assert seen_lock_dir_during == [True], "start_run() did not actually hold the box-side lock during launch"
        assert not (Path(base) / slots.LOCKS_DIR / "sa-wired-run-launch.d").exists(), (
            "the box-side lock was not released after the launch completed"
        )


class TestStartRunsStdoutIsADataChannel:
    """`sup=$(cassini start-run ...)` — stdout IS the container name.

    A diagnostic printed to stdout is captured as the name. Observed for real:
    the wrapper's banner rendered

        docker logs -f [cassini] removed leftover adcp-test-53: 3 container(s)

    which is a command nobody can run, produced by a cleanup message that was
    doing its job correctly and announcing it in the wrong place.
    """

    def test_cleanup_notices_go_to_stderr(self, capsys, monkeypatch):
        # cassini-unhj: the real function now returns the CONFIRMED DIGEST
        # (identity roadmap step 4), threaded straight into the launch argv
        # below -- a stub returning None would poison that argv with a
        # non-string element (`" ".join()` calls in this file's own argv
        # assertions would crash on it), so the stub matches the real
        # contract's shape with a stand-in value instead.
        monkeypatch.setattr(images, "assert_image_matches_source", lambda *a, **k: "sha256:" + "a" * 64)
        monkeypatch.setattr(launch_mod, "remove_compose_stack", lambda o, m, w: ["p: 3 container(s)"])
        monkeypatch.setattr(images, "ensure_image", lambda *a, **k: None)
        # cassini-0t68: reaches start_run() -> push_box_copy() same as every
        # other direct start_run() caller in this file; stubbed defensively
        # even though CASSINI_LOCAL is unset here (see docker_argv's own note).
        monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
        monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
        _stub_roomy_box(monkeypatch)
        # cassini-m2js: the box-side run-launch lock reaches run_remote() for
        # real too now -- not what this test is about (see _stub's own docstring).
        monkeypatch.setattr(runtime, "_run_remote", _stub_box_lock_round_trip)

        def fake(args, **kw):
            class R:
                returncode = 0
                stdout = ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        launch_mod.start_run(
            capabilities.observer(),
            capabilities.mutator(),
            wid="sa-aaa",
            worktree="w",
            branch=None,
            run_id="r" * 32,
            base="/srv/sa-runs",
            workdir="/srv/sa-runs/sa-aaa",
            suites=(),
            command=["true"],
        )
        captured = capsys.readouterr()
        assert "removed leftover" in captured.err, "the notice vanished entirely"
        assert "removed leftover" not in captured.out, "a diagnostic landed in the name channel"


class TestTheSupervisorKnowsItIsOnTheWorkloadHost:
    """cassini-0mz: on_workload_host() inferred this from socket.gethostname()
    matching a single hardcoded guest name, which broke the moment a second
    box (a different hostname) existed -- ensure_image's build command took
    the ssh branch from inside a supervisor that unambiguously IS local (the
    bind-mounted daemon socket only works when it is), and failed on a
    missing ssh client. Stating the fact directly in the launch argv, the way
    docker_env() already names "the supervisor's own launch" as one of the
    two ways CASSINI_LOCAL=1 was meant to arrive, removes the hostname guess
    for good rather than teaching it a second box.
    """

    def test_the_launch_argv_sets_cassini_local(self, monkeypatch):
        # cassini-unhj: the real function now returns the CONFIRMED DIGEST
        # (identity roadmap step 4), threaded straight into the launch argv
        # below -- a stub returning None would poison that argv with a
        # non-string element (`" ".join()` calls in this file's own argv
        # assertions would crash on it), so the stub matches the real
        # contract's shape with a stand-in value instead.
        monkeypatch.setattr(images, "assert_image_matches_source", lambda *a, **k: "sha256:" + "a" * 64)
        monkeypatch.setattr(launch_mod, "remove_compose_stack", lambda o, m, w: [])
        monkeypatch.setattr(images, "ensure_image", lambda *a, **k: None)
        # cassini-0t68: same push_box_copy() reach as every other direct
        # start_run() caller in this file (see docker_argv's own note).
        monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
        monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
        _stub_roomy_box(monkeypatch)
        # cassini-m2js: the box-side run-launch lock reaches run_remote() for
        # real too now -- not what this test is about (see _stub's own docstring).
        monkeypatch.setattr(runtime, "_run_remote", _stub_box_lock_round_trip)

        calls = []

        def fake(args, **kw):
            calls.append(args)

            class R:
                returncode = 0
                stdout = ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        launch_mod.start_run(
            capabilities.observer(),
            capabilities.mutator(),
            wid="sa-aaa",
            worktree="w",
            branch=None,
            run_id="r" * 32,
            base="/srv/sa-runs",
            workdir="/srv/sa-runs/sa-aaa",
            suites=(),
            command=["true"],
        )
        run_argv = next(c for c in calls if c[0] == "run")
        assert "CASSINI_LOCAL=1" in run_argv, (
            f"the supervisor was launched without CASSINI_LOCAL=1 -- it will infer "
            f"on_workload_host() from hostname matching alone, which breaks on any "
            f"box other than the one hardcoded guest: {run_argv}"
        )


class TestTheReaperActuallyRuns:
    """A reaper nothing calls reaps nothing.

    reaper.plan() was written, tested and left unwired, waiting on a cron
    install on the box (cassini-03k.4.3) that is a human-owned host deploy. So
    the TTL this epic designed — expiry stamped at launch, measured from when
    the RUN starts — has never once been enforced on the box, and the leak it
    exists to stop (cassini-03k.14: slices that keep running after the local
    process dies, holding their network open) has no mechanism at all.

    Running it at run-start is the same discipline the rest of this module uses:
    an exit hook cannot fire on SIGKILL, so leftovers are removed by the NEXT
    run. It makes cron an optimisation rather than a prerequisite — if nobody
    runs anything, nothing is reaped, and nothing is under pressure either.
    """

    def test_expired_resources_are_removed_at_run_start(self, monkeypatch, tmp_path):
        """cassini-5zqh: the daemon is a replay of scenario reap, recorded
        against a real one (`python tests/capture.py --scenario reap`). The
        slice is a real container whose own labels, written by
        `labels.build()`, say who made it; it is reaped at the instant saved
        with the recording, past its own State.StartedAt plus its TTL
        (cassini-rmo4.2). The listing, the plan and the removal are all the
        real ones."""
        config = tmp_path / "docker-config"
        config.mkdir()
        with er.replayed(monkeypatch, "reap", "expired-slice", config_dir=str(config)) as replay:
            gone = reap.reap_expired(capabilities.observer(), capabilities.mutator(), now=sc.reap_now("expired-slice"))
        removed = [x.path.rsplit("/", 1)[-1] for x in replay.served if x.method == "DELETE"]
        assert "sa-old-slice" in removed, "an expired slice survived a run start"
        assert gone == ["sa-old-slice"], gone

    def test_a_live_unexpired_run_is_left_alone(self, monkeypatch):
        """The refusal that matters: reaping a live run mid-suite is what the
        box's previous age-based reaper did."""
        removed = []

        def fake(args, **kw):
            if args[0] == "rm":
                removed.extend(args)

            class R:
                returncode = 0
                stdout = ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        monkeypatch.setattr(
            state,
            "reap_candidates",
            lambda **_: [
                lifecycle.reaper.Candidate(
                    name="sa-live-slice",
                    labels={
                        "cassini.owner": "cassini",
                        "cassini.role": "slice",
                        "cassini.expires-at": "2099-01-01T00:00:00+00:00",
                    },
                    running=True,
                )
            ],
        )
        reap.reap_expired(capabilities.observer(), capabilities.mutator())
        assert removed == [], f"reaped a live, unexpired run: {removed}"

    def test_a_broken_reap_never_blocks_the_run(self, monkeypatch, no_daemon):
        """Cleanup is a courtesy. Failing to reap must not stop someone's tests.

        `no_daemon`: the compose-stack listing runs before the stubbed one,
        through the docker CLI, which reached worker-vm over ssh from here
        (cassini-2i57.33)."""

        def boom(*_a, **_):
            raise OSError("daemon unreachable")

        monkeypatch.setattr(state, "reap_candidates", boom)
        reap.reap_expired(capabilities.observer(), capabilities.mutator())  # must not raise


class TestASwallowedReapFailureIsNamedNotSilent:
    """cassini-qay.9: `except Exception: return []` and a genuinely empty reap
    used to produce the identical [], nothing on stderr. A dead reaper and a
    tidy box read the same. Never raises is still the contract — but the
    failure must reach SOMEWHERE a caller can see it."""

    def test_a_broken_listing_reaches_the_default_error_sink(self, monkeypatch, capsys, no_daemon):
        """`no_daemon`: the compose-stack listing before the stubbed one goes
        through the docker CLI, which reached worker-vm over ssh from here
        (cassini-2i57.33)."""

        def boom(*_a, **_):
            raise RuntimeError("daemon unreachable")

        monkeypatch.setattr(state, "reap_candidates", boom)
        gone = reap.reap_expired(capabilities.observer(), capabilities.mutator())
        assert gone == [], "the never-raises contract must still hold"
        err = capsys.readouterr().err
        assert "daemon unreachable" in err, f"the failure reached nobody: {err!r}"

    def test_a_caller_can_tell_failure_from_an_empty_reap(self, monkeypatch, no_daemon):
        """The acceptance criterion in the bug's own words: the caller can
        distinguish 'reaped nothing' from 'could not reap'. (`no_daemon`: as
        the test above, cassini-2i57.33.)"""

        def boom(*_a, **_):
            raise RuntimeError("daemon unreachable")

        monkeypatch.setattr(state, "reap_candidates", boom)
        seen = []
        gone = reap.reap_expired(
            capabilities.observer(), capabilities.mutator(), on_error=lambda what, exc: seen.append((what, exc))
        )
        assert gone == []
        assert seen, "reap_expired() failed with nothing telling the caller why"
        assert "daemon unreachable" in str(seen[0][1])

    def test_an_orphaned_stack_sweep_failure_is_also_named(self, monkeypatch):
        """The second silent branch the bug names: the orphaned-stacks sweep
        had its own bare `contextlib.suppress(Exception)`."""
        monkeypatch.setattr(state, "reap_candidates", lambda *_a, **_: [])

        def boom(*_a, **_):
            raise RuntimeError("compose ls unreachable")

        monkeypatch.setattr(state, "compose_candidates", boom)
        seen = []
        gone = reap.reap_expired(
            capabilities.observer(), capabilities.mutator(), on_error=lambda what, exc: seen.append((what, exc))
        )
        assert gone == []
        assert seen, "the orphaned-stack sweep failure vanished silently"
        assert "compose ls unreachable" in str(seen[0][1])

    def test_a_real_empty_reap_still_reports_no_failure(self, monkeypatch):
        """The other half: a genuinely empty reap must NOT be reported as a
        failure — only an actual exception counts."""
        monkeypatch.setattr(state, "reap_candidates", lambda *_a, **_: [])
        monkeypatch.setattr(state, "compose_candidates", lambda *_a, **_: ([], []))
        seen = []
        gone = reap.reap_expired(
            capabilities.observer(), capabilities.mutator(), on_error=lambda what, exc: seen.append((what, exc))
        )
        assert gone == []
        assert seen == [], f"a clean, empty reap was reported as a failure: {seen}"

    def test_a_failed_ps_listing_is_not_read_as_an_empty_reap(self, monkeypatch):
        """cassini-s3nc: `docker ps -a` with check=False returns exit-code
        nonzero and EMPTY stdout on failure — the identical shape as "nothing
        to reap". Reading `.stdout` without checking `.returncode` made a dead
        daemon and a tidy box produce the same []. This drives the REAL
        `_reap_candidates` (not a monkeypatched stand-in) through the real
        `reap_expired`, over a fake `docker_cli` that fails the way the real
        one does on a daemon it cannot reach."""

        def fake(args, **kw):
            if args[:2] == ["ps", "-a"]:
                return type("R", (), {"returncode": 1, "stdout": "", "stderr": "Cannot connect to the Docker daemon"})()
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr(daemon, "_cli", fake)
        monkeypatch.setattr(state, "compose_candidates", lambda *_a, **_: ([], set()))
        seen = []
        gone = reap.reap_expired(
            capabilities.observer(), capabilities.mutator(), on_error=lambda what, exc: seen.append((what, exc))
        )
        assert gone == []
        assert seen, "a failed `docker ps -a` listing was read as a genuinely empty reap"
        assert "Cannot connect to the Docker daemon" in str(seen[0][1])

    def test_a_failed_network_listing_is_not_read_as_an_empty_reap(self, monkeypatch):
        """The second listing inside `_reap_candidates` — `docker network ls`
        — had the identical discarded-returncode shape as the `ps -a` one."""

        def fake(args, **kw):
            if args[:2] == ["network", "ls"]:
                return type("R", (), {"returncode": 1, "stdout": "", "stderr": "Cannot connect to the Docker daemon"})()
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr(daemon, "_cli", fake)
        monkeypatch.setattr(state, "compose_candidates", lambda *_a, **_: ([], set()))
        seen = []
        gone = reap.reap_expired(
            capabilities.observer(), capabilities.mutator(), on_error=lambda what, exc: seen.append((what, exc))
        )
        assert gone == []
        assert seen, "a failed `docker network ls` listing was read as a genuinely empty reap"
        assert "Cannot connect to the Docker daemon" in str(seen[0][1])


class TestReapExpiredPreviewsWhatLaunchWouldClean:
    """cassini-hi9b: `cassini reap` said "nothing expired" while an exited
    supervisor sat on the box that the very next launch of its own worktree
    removed immediately, silently, as a side effect of starting. `plan()`'s
    TTL rule and `previous_runs()`'s identity rule are genuinely different
    questions (reaper.launch_time_leftovers's own docstring), so the fix here
    is not to make reap remove more -- it is to make reap SAY so.
    """

    def _fresh_supervisor_labels(self, *, wid, run_id, running):
        from datetime import timedelta

        from cassini import labels as lbl

        built = lbl.build(
            role=lbl.Role.SUPERVISOR,
            wid=wid,
            worktree="salesagent-1210",
            branch="main",
            run_id=run_id,
            kind=labels.Kind.RUN,
            ttl=timedelta(hours=6),
        )
        return lifecycle.reaper.Candidate(name=f"{wid}-supervisor-{run_id}", labels=built, running=running)

    def test_a_fresh_corpse_is_reported_but_not_removed(self, monkeypatch, capsys, tmp_path):
        dead = self._fresh_supervisor_labels(wid="sa-aaa", run_id="deadrun1", running=False)

        monkeypatch.setattr(state, "reap_candidates", lambda *_a, **_: [dead])
        monkeypatch.setattr(state, "compose_candidates", lambda *_a, **_: ([], set()))
        # The preview must never remove anything itself: the daemon is asked
        # nothing at all, a removal included.
        with er.nothing_asked(monkeypatch, config_dir=str(tmp_path)):
            gone = reap.reap_expired(capabilities.observer(), capabilities.mutator())
        assert gone == [], "plan()'s own TTL rule must not have condemned a minutes-old corpse"
        err = capsys.readouterr().err
        assert "sa-aaa-supervisor-deadrun1" in err
        assert "next launch" in err

    def test_a_genuinely_expired_corpse_is_not_reported_twice(self, monkeypatch, capsys, tmp_path):
        """Once plan() has already condemned and removed something, the preview
        must not ALSO print it as merely-pending — that would understate what
        just happened.

        cassini-5zqh: the corpse is a real exited supervisor in a replay of
        scenario reap (`python tests/capture.py --scenario reap`), reaped at
        the instant saved with the recording, past its own State.FinishedAt
        plus CORPSE_TTL (cassini-rmo4.2)."""
        config = tmp_path / "docker-config"
        config.mkdir()
        with er.replayed(monkeypatch, "reap", "expired-corpse", config_dir=str(config)):
            gone = reap.reap_expired(capabilities.observer(), capabilities.mutator(), now=sc.reap_now("expired-corpse"))
        assert gone == ["sa-aaa-supervisor-oldrun1"], "plan() should have condemned this by its own derived expiry"
        err = capsys.readouterr().err
        assert "next launch" not in err, f"an already-reaped container was also previewed as merely-pending: {err!r}"

    def test_a_preview_failure_is_named_not_silent(self, monkeypatch, tmp_path):
        """Symmetric with the sibling listing failures this module already
        distinguishes from a genuinely empty reap (cassini-qay.9's shape)."""

        def boom(*a, **kw):
            raise RuntimeError("launch preview blew up")

        monkeypatch.setattr(state, "reap_candidates", lambda *_a, **_: [])
        monkeypatch.setattr(state, "compose_candidates", lambda *_a, **_: ([], set()))
        monkeypatch.setattr(lifecycle.reaper, "launch_time_leftovers", boom)
        seen = []
        with er.nothing_asked(monkeypatch, config_dir=str(tmp_path)):
            gone = reap.reap_expired(
                capabilities.observer(), capabilities.mutator(), on_error=lambda what, exc: seen.append((what, exc))
            )
        assert gone == [], "the never-raises contract must still hold"
        assert seen, "a broken launch-time-leftover preview vanished silently"
        assert "launch preview blew up" in str(seen[0][1])


# Exercises the real purge; tests/conftest.py stubs the purge for every other
# fast-batch test (cassini-59al).
@pytest.mark.real_purge
class TestASwallowedPurgeFailureIsNamedNotSilent:
    """cassini-qay.26: purge_stale_data() had the identical shape as
    reap_expired() before cassini-qay.9 — a bare `except Exception: return []`
    around the whole body, so a total failure and a genuinely clean box both
    produced [] with nothing on stderr.

    cassini-5zqh: the failure is a real one. The real docker CLI is aimed at a
    daemon address nothing can answer, and what reaches the sink is what the
    CLI said, rather than a made-up exception raised from a stand-in for
    docker_cli.

    cassini-1686: what is asserted is the purge NAMING the failure and carrying
    the CLI's own report, never the CLI's phrasing of the transport error. The
    address used to be a bound port that was not listening. macOS drops a SYN
    to such a port rather than refusing it, so each connect waited 7.8s for the
    kernel to give up, racing the docker client's own 10s dial deadline: kernel
    first gave "Cannot connect to the Docker daemon at ...", deadline first
    gave "dial tcp ...: i/o timeout", and these tests asserted the first. Each
    docker call took 25.5s, and which wording came out was a matter of timing,
    not of anything the purge did.
    """

    # Port 0 can never be listened on, so connect() fails in the kernel at once
    # (EADDRNOTAVAIL on macOS, ECONNREFUSED on Linux): no timer runs, nothing
    # races, and there is no port to hold.
    NO_DAEMON = "127.0.0.1:0"

    @pytest.fixture
    def no_daemon(self, monkeypatch, tmp_path):
        """DOCKER_HOST at an address whose every connection fails at once."""
        config = tmp_path / "docker-config"
        config.mkdir()
        monkeypatch.setenv("DOCKER_HOST", f"tcp://{self.NO_DAEMON}")
        monkeypatch.setenv("DOCKER_CONFIG", str(config))
        monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
        # active_wids() runs (and reaches the real box via run_remote) before
        # the listing -- stub it so this test's failure is the one it names,
        # not an unrelated unmocked listing call (cassini-ufr).
        monkeypatch.setattr(lifecycle, "active_wids", lambda: set())

    def test_a_broken_listing_reaches_the_default_error_sink(self, no_daemon, capsys):
        gone = reap.purge_stale_data(capabilities.observer(), capabilities.mutator())
        assert gone == [], "the never-raises contract must still hold"
        err = capsys.readouterr().err
        assert "purge FAILED" in err and "docker images failed" in err, f"the failure reached nobody: {err!r}"
        assert self.NO_DAEMON in err, f"the sink got the failure without docker's own report of it: {err!r}"

    def test_a_caller_can_tell_failure_from_an_empty_purge(self, no_daemon):
        seen = []
        gone = reap.purge_stale_data(
            capabilities.observer(), capabilities.mutator(), on_error=lambda what, exc: seen.append((what, exc))
        )
        assert gone == []
        assert seen, "purge_stale_data() failed with nothing telling the caller why"
        assert self.NO_DAEMON in str(seen[0][1]), f"the caller was told without docker's own report: {seen}"

    def test_a_real_empty_purge_still_reports_no_failure(self, monkeypatch):
        # NOT migrated (cassini-5zqh): a clean purge ends in `docker builder
        # prune`, which the CLI runs through buildx as BuildKit gRPC over a
        # hijacked `POST /grpc` (h2c). That conversation is two-way and does
        # not replay from recorded bytes (measured: the replay's second
        # /grpc misses). It belongs in a real-daemon test; until then this
        # one keeps its stand-in.
        monkeypatch.setattr(lifecycle, "active_wids", lambda: set())

        class R:
            returncode = 0
            stdout = ""

        def _fake_cli(*a, **kw):
            return R()

        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        seen = []
        gone = reap.purge_stale_data(
            capabilities.observer(), capabilities.mutator(), on_error=lambda what, exc: seen.append((what, exc))
        )
        assert gone == []
        assert seen == [], f"a clean, empty purge was reported as a failure: {seen}"

    def test_a_failed_images_listing_is_not_read_as_no_stale_images(self, no_daemon):
        """cassini-s3nc: `docker images` with check=False returns exit-code
        nonzero and EMPTY stdout on failure — the identical shape as "nothing
        is stale". Reading `.stdout` without checking `.returncode` made a
        FAILED listing read as "no stale images", so housekeeping silently did
        nothing and reported success."""
        seen = []
        gone = reap.purge_stale_data(
            capabilities.observer(), capabilities.mutator(), on_error=lambda what, exc: seen.append((what, exc))
        )
        assert gone == []
        assert seen, "a failed `docker images` listing was read as a clean, stale-free box"
        assert "docker images failed" in str(seen[0][1]), seen
        assert self.NO_DAEMON in str(seen[0][1]), seen


# Captured at import time, before any per-test fixture can rebind the
# `lifecycle.active_wids` module attribute -- `_default_active_wids`
# (tests/conftest.py) is autouse and stubs that attribute to `lambda: set()`
# for every non-capture/tui/network test, including these, so a test that
# wants the REAL function must hold a direct reference to the function
# object rather than going through `lifecycle.active_wids()` by name.
_REAL_ACTIVE_WIDS = lifecycle.active_wids


def _gnu_find_available() -> bool:
    """active_wids()'s probe is written in GNU findutils syntax (`-printf`,
    the `-mtime N` semantics it pairs it with) -- correct for the box it
    actually runs against (Linux), but not guaranteed on whatever machine
    happens to run this suite. BSD find (macOS's own `/usr/bin/find`, and
    this repo ships no GNU find of its own) rejects `-printf` outright.
    Probed once, for real, at collection time -- not assumed -- exactly like
    the `requires_daemon`/`requires_tmux` markers elsewhere in this suite
    that skip rather than fake an optional real dependency."""
    try:
        probe = subprocess.run(["find", ".", "-maxdepth", "0", "-printf", "%f\n"], capture_output=True, text=True)
    except FileNotFoundError:
        return False
    return probe.returncode == 0


requires_gnu_find = pytest.mark.skipif(
    not _gnu_find_available(),
    reason="local `find` has no GNU -printf support (BSD find) -- active_wids()'s probe needs GNU findutils, "
    "present on the box (Linux) but not every dev machine this suite runs on",
)


def _mkdir_with_mtime(path: Path, *, days_old: float) -> None:
    path.mkdir(parents=True)
    stamp = time.time() - days_old * 86400
    os.utime(path, (stamp, stamp))


@requires_gnu_find
class TestActiveWidsRealFindRoundTrip:
    """cassini-5b1z: active_wids() calls run_remote() directly for a `find`
    listing on the box, and every fixture in this suite -- including
    tests/capture.py, built specifically to exercise real subprocess/daemon
    behavior -- stubs it away rather than run it, one of them naming it
    'ssh-bound (out of scope...)'. Grepping the whole suite for the real call
    (not the patch target) returned zero hits before this class existed.

    `CASSINI_LOCAL=1` makes `runtime.on_workload_host()` true, so
    `run_remote()` shells out to a REAL local `find` via `bash -c` instead of
    `ssh` (the same fork `tests/test_srccache.py::...box_copy` and
    `..._matches_source` use for the identical reason, cassini-98u1) -- and
    `model.cassini_roots()` is monkeypatched to real tmp_path directories a
    real `find` can actually walk. No part of `run_remote()` or `find`'s own
    argv is stubbed here; only WHERE the roots live is redirected.
    """

    def test_a_recently_touched_worktree_directory_is_reported_active(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        root = tmp_path / "runs"
        _mkdir_with_mtime(root / "sa-aaaa1111", days_old=0)
        monkeypatch.setattr(model, "cassini_roots", lambda: (str(root),))
        assert _REAL_ACTIVE_WIDS() == {"sa-aaaa1111"}

    def test_a_directory_untouched_past_stale_after_days_is_excluded(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        root = tmp_path / "runs"
        _mkdir_with_mtime(root / "sa-aaaa1111", days_old=lifecycle.STALE_AFTER_DAYS + 5)
        monkeypatch.setattr(model, "cassini_roots", lambda: (str(root),))
        assert _REAL_ACTIVE_WIDS() == set()

    def test_both_mirror_roots_are_walked_and_merged(self, tmp_path, monkeypatch):
        """`cassini_roots()` names TWO roots (full runs, slices) -- a
        worktree active under either must show up, which requires the `find`
        argv to actually list both paths, not just the first."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        runs_root = tmp_path / "runs"
        slice_root = tmp_path / "slices"
        _mkdir_with_mtime(runs_root / "sa-aaaa1111", days_old=0)
        _mkdir_with_mtime(slice_root / "sa-bbbb2222", days_old=0)
        monkeypatch.setattr(model, "cassini_roots", lambda: (str(runs_root), str(slice_root)))
        assert _REAL_ACTIVE_WIDS() == {"sa-aaaa1111", "sa-bbbb2222"}

    def test_nested_and_non_directory_entries_are_ignored(self, tmp_path, monkeypatch):
        """-maxdepth 1 -mindepth 1 -type d: a nested directory is not a
        worktree of its own, and a stray file is not a directory at all."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        root = tmp_path / "runs"
        _mkdir_with_mtime(root / "sa-aaaa1111", days_old=0)
        _mkdir_with_mtime(root / "sa-aaaa1111" / "nested", days_old=0)
        (root / "stray-file.txt").write_text("not a worktree")
        monkeypatch.setattr(model, "cassini_roots", lambda: (str(root),))
        assert _REAL_ACTIVE_WIDS() == {"sa-aaaa1111"}

    def test_a_confirmed_empty_box_is_an_empty_set_not_none(self, tmp_path, monkeypatch):
        """cassini-5b1z: `found or None` used to fold this real, CONFIRMED
        answer -- the probe ran, and genuinely found nothing recent -- into
        None, the exact value `reaper.stale_images()` reads as "the probe
        FAILED, purge nothing" (reaper.py). A genuinely idle box could
        therefore never be purged, which is the opposite of conservative: it
        is refusing to act on the one reading that was actually trustworthy.
        """
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        root = tmp_path / "runs"
        root.mkdir()
        result = None
        monkeypatch.setattr(model, "cassini_roots", lambda: (str(root),))
        result = _REAL_ACTIVE_WIDS()
        assert result == set(), f"a real, empty listing must not fold into None: {result!r}"
        assert result is not None, "None means 'could not be asked', which is false here -- the probe succeeded"

    def test_a_missing_root_is_a_partial_success_not_a_failed_probe(self, tmp_path, monkeypatch):
        """cassini-ds89: `find`'s own exit code is nonzero whenever ANY named
        path is missing, even though it still lists every path that DOES
        exist -- verified directly against the real binary, not assumed. A
        box that has simply never run a slice yet (one of the two
        `cassini_roots()` kinds genuinely absent) must still report the
        directories the OTHER, present root does have, not discard them as a
        total probe failure -- that is exactly what `active_wids()`'s own
        docstring promises ("missing directories are tolerated") and what
        this test used to document as broken.

        `active_wids()` now filters a missing root out of `find`'s argv
        before it runs, so `find` is only ever handed paths that exist and
        its exit code goes back to meaning "something real went wrong" for
        every caller in this module.
        """
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        present = tmp_path / "runs"
        _mkdir_with_mtime(present / "sa-aaaa1111", days_old=0)
        missing = tmp_path / "does-not-exist"
        monkeypatch.setattr(model, "cassini_roots", lambda: (str(present), str(missing)))
        assert _REAL_ACTIVE_WIDS() == {"sa-aaaa1111"}

    def test_every_root_missing_is_a_confirmed_empty_set_not_a_failed_probe(self, tmp_path, monkeypatch):
        """The other end of the same fix: a box that has never run EITHER
        kind (`cassini_roots()` fully absent) still means "nothing active",
        not "could not be asked" -- `find` is never invoked at all when no
        root survives the existence filter, so the shell script's own exit
        status is a plain success with empty output.
        """
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        missing_a = tmp_path / "does-not-exist-a"
        missing_b = tmp_path / "does-not-exist-b"
        monkeypatch.setattr(model, "cassini_roots", lambda: (str(missing_a), str(missing_b)))
        assert _REAL_ACTIVE_WIDS() == set()


class TestReapCandidatesIsItselfExercised:
    """The previous class monkeypatched _reap_candidates, so nothing ran it.

    It referenced an `_owned_filter_args` helper that DID NOT EXIST, and
    reap_expired()'s catch-all would have swallowed the NameError and returned
    [] — a green suite over a feature that silently did nothing. These tests
    drive the real function.
    """

    # cassini-qay.3, and this is the deletion the whole task was named for.
    #
    # `test_it_parses_names_state_and_labels` fed this function a THREE-field row
    # ("sa-a-slice\trunning\t<labels>") while production asks for four
    # ({{.Names}}\t{{.State}}\t{{.Labels}}\t{{.Status}}). _reap_candidates handles
    # the short row gracefully — `status = parts[3] if len(parts) > 3 else ""` —
    # so every Candidate in the entire suite carried exited_minutes == 0, and
    # reaper.plan()'s corpse branch could not fire in any test that existed. The
    # test passed by asserting the author's own fabrication back at him.
    #
    # Both migrated to tests/test_scenario_reap.py, over a real daemon:
    #   the four fields and a real Status -> test_the_reap_listing_really_carries_four_fields_and_a_real_status
    #   the owner scoping                 -> test_a_foreign_tenant_is_never_even_a_candidate
    # Verified red by shortening the format string back to three fields and by
    # dropping the owner filter.
    #
    # The malformed-line test stays: a real daemon never emits garbage, so that
    # branch has no other cover.
    def test_malformed_lines_are_skipped_not_fatal(self, monkeypatch):
        """Both listings, because both parse. A network line has three fields
        since cassini-rmo4.2 (its name, its `.CreatedAt`, its labels) and a
        container line has three, so a parser that skipped either kind wholesale
        would silently drop it."""

        def fake(args, **kw):
            if args[:2] == ["network", "ls"]:
                line = "sa-net\t2026-11-22 14:29:19.631821515 +0000 UTC\tcassini.owner=cassini"
                return type("R", (), {"returncode": 0, "stdout": f"junk\n{line}\n"})()

            class R:
                returncode = 0
                stdout = "garbage\nsa-ok\trunning\tcassini.owner=cassini\n"

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        assert [c.name for c in state.reap_candidates(capabilities.observer())] == ["sa-ok", "sa-net"]

    def test_a_failed_ps_listing_raises_rather_than_reading_as_empty(self, monkeypatch):
        """cassini-s3nc. Direct unit-level check of the raise itself, distinct
        from TestASwallowedReapFailureIsNamedNotSilent's end-to-end check that
        it also reaches reap_expired's on_error."""

        def fake(args, **kw):
            if args[:2] == ["ps", "-a"]:
                return type("R", (), {"returncode": 1, "stdout": "", "stderr": "boom"})()
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr(daemon, "_cli", fake)
        with pytest.raises(RuntimeError, match="boom"):
            state.reap_candidates(capabilities.observer())

    def test_a_failed_network_listing_raises_rather_than_reading_as_empty(self, monkeypatch):
        def fake(args, **kw):
            if args[:2] == ["network", "ls"]:
                return type("R", (), {"returncode": 1, "stdout": "", "stderr": "boom"})()
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr(daemon, "_cli", fake)
        with pytest.raises(RuntimeError, match="boom"):
            state.reap_candidates(capabilities.observer())

    def test_the_reap_listing_no_longer_reimplements_dockers_duration_parser(self, monkeypatch):
        """cassini-8mau. `docker ps` already stamps a machine-readable moment for
        every field this module needs -- so age has no business being recovered
        by parsing the English prose docker ALSO renders from that same moment.
        `_minutes_from_since` reimplemented go-units' HumanDuration ladder purely
        to reverse that rendering, and `_age_or_spare` existed only to carry its
        unparseable-shape escape hatch. Both are gone once the listing asks for a
        timestamp instead of prose it would otherwise have to re-parse.
        """
        assert not hasattr(lifecycle, "_minutes_from_since"), (
            "_minutes_from_since still reimplements docker's own duration-formatting ladder"
        )
        assert not hasattr(lifecycle, "_age_or_spare"), (
            "_age_or_spare still exists to rescue the unparseable half of that reimplementation"
        )

        calls = []

        def fake(args, **kw):
            calls.append(args)
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr(daemon, "_cli", fake)
        state.reap_candidates(capabilities.observer())

        ps_call = next(a for a in calls if a[:2] == ["ps", "-a"])
        fmt = ps_call[ps_call.index("--format") + 1]
        assert "{{.Status}}" not in fmt, (
            f"the reap listing still asks docker to render prose it then re-parses: {fmt!r}"
        )


class TestComposeCandidatesSharesTheInjectedClock:
    """cassini-u4ku: `_compose_candidates()` computed its own unconditional
    `now = datetime.now(timezone.utc)` for `ComposeContainer.running_minutes`
    (which feeds `reaper.orphaned_stacks()`'s ORPHAN_GRACE_MINUTES check),
    deaf to whatever `now` a caller had already frozen for the label-expiry
    and corpse-TTL checks in the same `reap_expired()` pass -- the identical
    disease shape cassini-ay66 fixed in `_reap_candidates()`. Found by that
    same bead's own codebase-scan atom and deliberately deferred at the time
    ("no recorded fixture currently exercises this branch under wall-clock
    decay"); fixed here rather than staying deferred.

    Proven the same way cassini-ay66 proved it for `_reap_candidates()`:
    `now=` is pinned to the SAME instant on two calls while the module's OWN
    `datetime` (what a second, un-injected clock read would see) is swapped
    for one a full day in the future between them. If `running_minutes` is
    genuinely derived from the injected `now=` alone, it cannot differ
    between the two calls. Before `_compose_candidates()` accepted a `now=`
    parameter at all, this failed with a bare `TypeError` -- the injection
    point did not exist, so no caller could pin this clock no matter what it
    froze elsewhere.
    """

    def test_running_minutes_tracks_the_injected_now_not_real_time(self, monkeypatch):
        root = "/tmp/cassini-u4ku-root"
        monkeypatch.setattr(model, "cassini_roots", lambda: (root,))

        def fake(args, **kw):
            if "--filter" in args:
                # The live-supervisor probe -- irrelevant to running_minutes,
                # answered empty so it never affects the candidate below.
                return type("R", (), {"returncode": 0, "stdout": ""})()
            return type(
                "R",
                (),
                {
                    "returncode": 0,
                    "stdout": f"sa-abc123-supervisor-1\t{root}/abc123\t2026-08-24 12:00:00 +0000 UTC\n",
                },
            )()

        real_datetime = lifecycle.datetime

        def _frozen_clock(at):
            class _Frozen(real_datetime):
                @classmethod
                def now(cls, tz=None):
                    return at

            return _Frozen

        def _running_minutes_at(pinned_now, real_clock_reads_as):
            monkeypatch.setattr(daemon, "_cli", fake)
            # Stands in for "whatever real wall-clock time it happens to be"
            # -- a second, un-injected clock read would see THIS, not
            # `pinned_now`.
            monkeypatch.setattr(lifecycle, "datetime", _frozen_clock(real_clock_reads_as))
            found, _live = state.compose_candidates(capabilities.observer(), now=pinned_now)
            (candidate,) = found
            return candidate.running_minutes

        pinned = datetime(2026, 8, 24, 14, 0, 0, tzinfo=timezone.utc)
        far_future_real_clock = pinned + timedelta(days=1)

        first = _running_minutes_at(pinned, pinned)
        second = _running_minutes_at(pinned, far_future_real_clock)

        assert first == second, (
            f"running_minutes changed ({first} -> {second}) even though the injected now= was pinned "
            "to the same instant both times -- _compose_candidates() is still reading a real clock of "
            "its own, independent of the now= a caller injects. This is the third clock (beside "
            "_reap_candidates()'s exited_minutes and reaper.plan()'s label-expiry check) that could "
            "silently drift the ORPHAN_GRACE_MINUTES decision away from the rest of the same reap "
            "pass (cassini-ay66, cassini-u4ku)."
        )

    def test_now_rides_from_reap_expired_through_to_compose_candidates(self, monkeypatch):
        """The wiring, not just the parameter: `reap.reap_expired()` must
        actually pass its own `now` through to `state.compose_candidates()`,
        not merely accept a `now=` that goes nowhere."""
        seen = []

        def fake_compose_candidates(observer, *, now=None, unaged=None):
            seen.append(now)
            return [], set()

        monkeypatch.setattr(state, "compose_candidates", fake_compose_candidates)
        monkeypatch.setattr(state, "reap_candidates", lambda *_a, **_: [])

        pinned = datetime(2026, 8, 24, 14, 0, 0, tzinfo=timezone.utc)
        reap.reap_expired(capabilities.observer(), capabilities.mutator(), now=pinned)

        assert seen == [pinned], (
            f"reap_expired(now=...) did not pass its own now through to _compose_candidates(): {seen}"
        )


class TestFollowingASupervisorRun:
    """ATTACH could see supervisor runs it could not follow (cassini-03k.22).

    The wrapper tailed `.sa-run.log` and polled `.sa-run.exit` — artefacts only
    the OLD payload writes. Once the ATTACH decision became cross-path, it
    started attaching to supervisor runs and then showed nothing, forever.
    """

    def _cli(self, calls, *, ids="abc123", exit_code="0"):
        def fake(args, **kw):
            calls.append(args)

            class R:
                returncode = 0
                stdout = ids if args[0] == "ps" else (exit_code if args[0] == "inspect" else "")

            return R()

        return fake

    def test_it_streams_the_container_not_a_file(self, monkeypatch):
        calls = []
        _fake_cli = self._cli(calls)
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        follow.follow_supervisor(capabilities.observer(), "sa-aaa")
        assert any(c[0] == "logs" and "-f" in c for c in calls), f"never streamed the container: {calls}"
        assert not any(".sa-run" in " ".join(c) for c in calls), "still reaching for old-path files"

    def test_it_returns_the_containers_exit_code(self, monkeypatch):
        _fake_cli = self._cli([], exit_code="137")
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert follow.follow_supervisor(capabilities.observer(), "sa-aaa") == 137

    def test_an_absent_supervisor_is_not_a_hang(self, monkeypatch):
        """127, not a poll that says RUNNING forever."""
        _fake_cli = self._cli([], ids="")
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert follow.follow_supervisor(capabilities.observer(), "sa-aaa") == 127

    def test_it_refuses_to_replay_a_finished_run(self, monkeypatch):
        """cassini-03k.16 reappearing inside its own fix.

        Following an EXITED supervisor replays that run's output and returns its
        exit code, presenting old results as this invocation's. Reproduced on the
        box: a container that had exited 17 streamed
        "OLD-RUN-OUTPUT-FROM-YESTERDAY" and returned 17.

        So the lookup is running-only, and 127 when nothing is in flight — the
        wrapper then falls back to the file path rather than inventing a result.
        """
        calls = []
        _fake_cli = self._cli(calls)
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        follow.follow_supervisor(capabilities.observer(), "sa-aaa")
        ps = next(c for c in calls if c[0] == "ps")
        assert "-a" not in ps, "would attach to a run that has already finished"

    def test_it_locates_by_label_not_name(self, monkeypatch):
        """A name filter also matches the sidecar and slices."""
        calls = []
        _fake_cli = self._cli(calls)
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        follow.follow_supervisor(capabilities.observer(), "sa-aaa")
        ps = " ".join(next(c for c in calls if c[0] == "ps"))
        assert "cassini.role=supervisor" in ps and "cassini.wid=sa-aaa" in ps


class TestRunForSupervisorChecksEveryOwnedSupervisor:
    """cassini-phdh: `_run_for_supervisor` used to read `RunState.supervisor`
    -- the FIRST is_supervisor=True container in a run's own snapshot -- so a
    run whose first supervisor was not the container being looked up read as
    owning nothing, even though the run's OWN containers did include it. The
    same ids[0]-shaped disease `find_supervisor()` had before cassini-0xop,
    just reached through a different lookup (an already-fetched RunState
    rather than a fresh wid-filtered docker query).

    Deliberately builds a run with its SECOND supervisor EXITED, not merely a
    second RUNNING one: `RunState.supervisors` (the plural property) is
    RUNNING-only (`model.live_supervisors`), so a naive fix that checked
    membership via `run.supervisors` instead of `run.supervisor` would still
    have missed an exited second supervisor -- silently narrowing this
    function's contract from "matches regardless of running state" to
    "running only". This is the case that pins BOTH halves of the fix.

    Built through the real `state.runs_from` parser (same reasoning as
    `_run_with_unhealthy_proxy` above): a hand-built RunState/Observation
    would test the type, not the parse-to-lookup path `_run_for_supervisor`
    actually runs.
    """

    def _poll_two_supervisors_one_run(self):
        from cassini import state

        observed_at_iso = "2026-08-19T19:30:00Z"
        running_sup = labels.build(role=labels.Role.SUPERVISOR, wid="sa-aaa", worktree="sa-aaa", run_id="r1")
        exited_sup = labels.build(role=labels.Role.SUPERVISOR, wid="sa-aaa", worktree="sa-aaa", run_id="r1")
        rows = [
            # FIRST supervisor in row order -- still running, and deliberately
            # NOT the one `_run_for_supervisor` is asked to find.
            f"{'a' * 12}\ttrue\t2026-08-19T19:00:00Z\t0\t{json.dumps(running_sup)}\t\t0001-01-01T00:00:00Z",
            # SECOND supervisor, same run id -- EXITED, and the one being
            # looked up. `RunState.supervisor` (first match) never reaches it.
            f"{'b' * 12}\tfalse\t2026-08-19T19:00:00Z\t7\t{json.dumps(exited_sup)}\t\t2026-08-19T19:20:00Z",
        ]
        payload = f"{observed_at_iso}\n---\n" + "\n".join(rows) + "\n---STATS---\n\n---LOGS---\n"
        return state.runs_from(payload)

    def test_finds_the_run_via_its_second_exited_supervisor(self, monkeypatch):
        from cassini import state

        poll = self._poll_two_supervisors_one_run()
        # Fixture sanity: this run really does carry two supervisor containers,
        # and RunState.supervisors (running-only) sees only one of them -- the
        # exact gap a run.supervisors-based fix would fall into.
        (run_fixture,) = poll.runs.values()
        assert len(run_fixture.supervisors) == 1, "fixture sanity: only the running one is live"
        assert sum(1 for c in run_fixture.containers if c.is_supervisor) == 2, "fixture sanity: two supervisors total"

        monkeypatch.setattr(state, "list_runs", lambda *a, **k: poll)

        run = follow._run_for_supervisor(capabilities.observer(), "sa-aaa", "b" * 12)

        assert run is not None, "the run owning the SECOND (exited) supervisor must still be found"
        assert run.wid == "sa-aaa"


class TestFollowSupervisorAmbiguity:
    """cassini-0xop: the wid-only ATTACH fallback used to take `ids[0]` of a
    docker query that can return more than one live supervisor -- a full run
    and a test slice from one worktree carry the SAME cassini.wid. main.py's
    own follow() docstring names this shape 'the disease this module keeps
    finding'. Silently picking one is wrong; this must surface the ambiguity
    instead of guessing.
    """

    def _cli(self, calls, ids="abc123 def456"):
        def fake(args, **kw):
            calls.append(args)

            class R:
                returncode = 0
                stdout = ids if args[0] == "ps" else "0"

            return R()

        return fake

    def test_two_live_supervisors_sharing_a_wid_raise_instead_of_guessing(self, monkeypatch):
        calls: list[list[str]] = []
        _fake_cli = self._cli(calls)
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        with pytest.raises(follow.AmbiguousSupervisor):
            follow.follow_supervisor(capabilities.observer(), "sa-aaa")

    def test_ambiguous_supervisor_is_a_kind_of_unobserved(self):
        """So the existing `except follow.Unobserved` handlers in main.py's
        follow() and run() already catch it with no new exit code -- and
        bin/salesagent-remote-run's own `case "$_supervisor_rc"` (which treats
        any code it does not recognise as the suite's real result, cassini-
        wxzn) needs no change either."""
        assert issubclass(follow.AmbiguousSupervisor, follow.Unobserved)

    def test_a_single_supervisor_is_unaffected(self, monkeypatch):
        calls: list[list[str]] = []
        _fake_cli = self._cli(calls, ids="abc123")
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert follow.follow_supervisor(capabilities.observer(), "sa-aaa") == 0

    def test_a_kind_scoped_call_is_not_confused_by_a_different_kind_sharing_the_wid(self, monkeypatch):
        """A live TEST slice and a live RUN sharing one wid must not force a
        kind=RUN follow into an ambiguous refusal -- only two supervisors of
        the SAME kind are a real conflict."""
        calls: list[list[str]] = []

        def fake(args, **kw):
            calls.append(args)

            class R:
                returncode = 0
                stdout = ""

            r = R()
            if args[0] == "ps":
                if f"label={labels.KIND}={labels.Kind.RUN.value}" in args:
                    r.stdout = "abc123"  # only ONE matches the RUN kind
                elif f"label={labels.KIND}={labels.Kind.TEST.value}" in args:
                    r.stdout = "def456"
                else:
                    r.stdout = "abc123 def456"  # unscoped: both
            elif args[0] == "inspect":
                r.stdout = "0"
            return r

        monkeypatch.setattr(daemon, "_cli", fake)
        # Must not raise -- exactly one RUN-kind supervisor exists.
        assert follow.follow_supervisor(capabilities.observer(), "sa-aaa", kind=labels.Kind.RUN) == 0


class TestKilledTruthReflectsRealCleanup:
    """cassini-myky/cassini-0xop: `Killed.__bool__` was `bool(supervisors)`
    alone, so a kill that found no supervisor of its own scope but DID remove
    real leftover compose-stack containers/resources read as if nothing had
    happened at all.
    """

    def test_a_kill_that_only_removed_leftovers_is_still_truthy(self):
        killed = kill.Killed(supervisors=(), removed=("net1",))
        assert killed, "a real cleanup (removed non-empty) must not read as falsy"

    def test_a_genuinely_empty_kill_stays_falsy(self):
        assert not kill.Killed()

    def test_a_kill_with_only_a_supervisor_stays_truthy(self):
        assert kill.Killed(supervisors=("sup1",))


def _run_with_unhealthy_proxy(*, unhealthy_for_s: int | None = 900, testing: bool = False) -> object:
    """A run with its one declared service (tls-proxy) unhealthy for
    `unhealthy_for_s` seconds -- cassini-fmm's tls-gw3/proxy.adcp.test shape,
    where the container it health-checks is gone and it cannot recover on its
    own. `unhealthy_for_s=None` means healthy (no failing streak at all).

    `testing=True` adds a running WORK container ("tests"), which makes
    `RunState.phase` read TESTING regardless of the proxy's health -- work
    beats provisioning by construction (RunState._principal) -- for pinning
    that a RUNNING run is never gated by this check.

    Built through the real `state.runs_from` parser (not a hand-built
    RunState/Observation) so `phase`/`unhealthy_required` are the SAME
    derivation `cassini status` and the dashboard use -- not a second one.
    """
    from cassini import state

    observed_at_iso = "2026-08-19T19:30:00Z"
    sup = labels.build(
        role=labels.Role.SUPERVISOR,
        wid="sa-aaa",
        worktree="sa-aaa",
        run_id="r1",
        required_services=("tls-proxy",),
        provisioning_services=("tls-proxy",),
    )
    rows = [f"{'s' * 12}\ttrue\t2026-08-19T19:00:00Z\t0\t{json.dumps(sup)}\t\t0001-01-01T00:00:00Z"]
    stack_lbl = {
        "com.docker.compose.project.working_dir": "/srv/sa-runs/sa-aaa",
        "com.docker.compose.service": "tls-proxy",
    }
    if unhealthy_for_s is None:
        health = "healthy"
    else:
        # health column: STATUS\x1fFAILING_STREAK\x1fSTART1,START2,... -- one
        # entry, streak 1, so unhealthy_since is EXACT (inside docker's
        # 5-entry Health.Log cap) rather than "at least".
        observed = model.parse_docker_time(observed_at_iso)
        started = observed - timedelta(seconds=unhealthy_for_s)
        health = f"unhealthy\x1f1\x1f{started.strftime('%Y-%m-%dT%H:%M:%SZ')}"
    rows.append(f"{'t' * 12}\ttrue\t2026-08-19T19:00:00Z\t0\t{json.dumps(stack_lbl)}\t{health}")
    if testing:
        work_lbl = {
            "com.docker.compose.project.working_dir": "/srv/sa-runs/sa-aaa",
            "com.docker.compose.service": "tests",
        }
        rows.append(f"{'w' * 12}\ttrue\t2026-08-19T19:20:00Z\t0\t{json.dumps(work_lbl)}\t")
    payload = f"{observed_at_iso}\n---\n" + "\n".join(rows) + "\n---STATS---\n\n---LOGS---\n"
    return next(r for r in state.runs_from(payload).runs.values() if r.wid == "sa-aaa")


class TestFollowGivesUpOnAStructurallyStuckProvision:
    """cassini-afyh (split from cassini-fmm's second acceptance clause).

    `cassini follow` is the ONLY place in cassini that genuinely BLOCKS waiting
    on a run -- `docker logs -f <supervisor>` returns only when the container
    itself exits, unbounded. `cassini status`/`fetch` already NAME an unhealthy
    required service (cassini-2g5) but never ACT on it; nothing interrupted the
    wait. Reported: two `cassini run` invocations hung in provisioning for 30+
    and 19+ minutes on a replica that could never recover -- its own
    dependency's container was already gone.

    Scoped to PROVISIONING only, per the Core Invariant main.py already states:
    health never gates whether a RUNNING run may continue. A run that has
    started testing is never subject to this check again (provisioning_timeout_
    message answers None once Phase leaves PROVISIONING) -- see
    TestRunningPhaseIsNeverGated below for the pin.
    """

    def test_a_structurally_unhealthy_provisioning_wait_fails_fast(self, monkeypatch):
        calls = []

        def fake(args, **kw):
            calls.append(args)
            if args[0] == "logs":
                # What an unbounded `docker logs -f` looks like from here, one
                # bounded slice at a time: the container is still running when
                # this slice's timeout elapses.
                raise subprocess.TimeoutExpired(cmd=args, timeout=kw.get("timeout"))

            class R:
                returncode = 0
                stdout = "sssssssssss1" if args[0] == "ps" else ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        stuck = _run_with_unhealthy_proxy(unhealthy_for_s=900)

        with pytest.raises(follow.ProvisioningStuck, match="tls-proxy"):
            follow.follow_supervisor(capabilities.observer(), "sa-aaa", check_provisioning=lambda: stuck)

        assert any(c[0] == "logs" and "-f" in c for c in calls), f"never attempted to stream: {calls}"


class TestProvisioningStuckFiresOnTheLaunchPathToo:
    """cassini-gfwe: `follow_supervisor(wid, container=name)` -- what every
    LAUNCH-path caller passes (`cassini run`/`cassini test`, main.py, right
    after `lifecycle.launch()`) -- used to set `cid = container` and feed
    that STRAIGHT to the default poll, `_run_for_supervisor(cid)`, which
    matched `sup.short_id == cid`: the daemon's own 12-char hex id
    (model.py). `container` there is never that id -- it is `launch()`'s own
    return value, the container's NAME (`<wid>-supervisor-<run_id[:8]>`,
    exactly what `note(f"supervisor {name}")` prints). A name can never equal
    a hex id, so the poll always answered None and `ProvisioningStuck`
    (cassini-afyh's own 10-minute give-up, TestFollowGivesUpOnAStructurally
    StuckProvision above) could never fire for a run THIS invocation itself
    launched -- only for the wid-only ATTACH fallback, which resolves a real
    id via `docker ps -q`.

    Unlike the test above (which bypasses the real poll with an explicit
    `check_provisioning=`), this one goes through the REAL default poll --
    `state.list_runs()` stubbed at its own boundary, not `_run_for_supervisor`
    itself -- so it exercises exactly the `cid` construction this ticket is
    about, the one part `check_provisioning=` overrides could never reach.
    """

    def test_a_stuck_provision_is_caught_when_followed_by_a_container_name(self, monkeypatch):
        from cassini import state

        run_id = "deadbeefaaaaaaaaaaaaaaaaaaaaaaaa"
        # Exactly launch()'s own naming shape -- never an id.
        name = f"sa-aaa-supervisor-{run_id[:8]}"
        sup_short_id = "s" * 12

        sup_labels = labels.build(
            role=labels.Role.SUPERVISOR,
            wid="sa-aaa",
            worktree="sa-aaa",
            run_id=run_id,
            required_services=("tls-proxy",),
            provisioning_services=("tls-proxy",),
        )
        stack_labels = {
            "com.docker.compose.project.working_dir": "/srv/sa-runs/sa-aaa",
            "com.docker.compose.service": "tls-proxy",
        }
        observed_at_iso = "2026-08-19T19:30:00Z"
        observed = model.parse_docker_time(observed_at_iso)
        started = observed - timedelta(seconds=900)
        health = f"unhealthy\x1f1\x1f{started.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        rows = [
            f"{sup_short_id}\ttrue\t2026-08-19T19:00:00Z\t0\t{json.dumps(sup_labels)}\t\t0001-01-01T00:00:00Z",
            f"{'t' * 12}\ttrue\t2026-08-19T19:00:00Z\t0\t{json.dumps(stack_labels)}\t{health}",
        ]
        payload = f"{observed_at_iso}\n---\n" + "\n".join(rows) + "\n---STATS---\n\n---LOGS---\n"
        # The one boundary this test stubs: the daemon-facing poll itself.
        # `_run_for_supervisor`'s own matching logic (already fixed once by
        # cassini-phdh, for a different reason) runs for real here.
        monkeypatch.setattr(state, "list_runs", lambda *a, **k: state.runs_from(payload))

        calls: list[list[str]] = []
        attempts = {"n": 0}

        def fake(args, **kw):
            calls.append(args)
            if args[0] == "logs":
                attempts["n"] += 1
                # Bounded stand-in for the real hang's unbounded wait: capped
                # at 3 slices so a still-broken `cid` (never matching) makes
                # this test FAIL on an assertion rather than hang the suite --
                # the real bug never gives up at all. A correctly-matching
                # `cid` must catch the stuck provision on the very first
                # slice, long before this cap is ever reached.
                if attempts["n"] <= 3:
                    raise subprocess.TimeoutExpired(cmd=args, timeout=kw.get("timeout"))
                return  # only reached if the poll never caught the stuck provision

            class R:
                returncode = 0
                stdout = "0" if args[0] == "inspect" else ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)

        with pytest.raises(follow.ProvisioningStuck, match="tls-proxy"):
            follow.follow_supervisor(capabilities.observer(), "sa-aaa", container=name)

        assert any(c[0] == "logs" and "-f" in c for c in calls), f"never attempted to stream: {calls}"
        assert attempts["n"] == 1, (
            f"must give up on the FIRST provisioning check once `cid` matches correctly, got {attempts['n']}"
        )


class TestRunningPhaseIsNeverGated:
    """The Core Invariant main.py already states elsewhere: health never gates
    whether a RUNNING run may continue -- only PROVISIONING is fair game here.
    A run whose proxy has been unhealthy for the SAME 900s used above must be
    left alone once work has actually started, however unhealthy the proxy
    still reads.
    """

    def test_provisioning_timeout_message_answers_none_once_testing(self):
        testing = _run_with_unhealthy_proxy(unhealthy_for_s=900, testing=True)
        assert testing.phase is model.Phase.TESTING, "fixture sanity: work must outrank provisioning"
        assert follow.provisioning_timeout_message(testing) is None

    def test_follow_supervisor_never_raises_for_a_testing_run(self, monkeypatch):
        """End to end: even if `check_provisioning` reports a run whose proxy
        has been unhealthy for ages, a stream that finishes on its own (the
        container exited) must return normally -- ProvisioningStuck is never
        raised for a phase this check does not gate."""
        testing = _run_with_unhealthy_proxy(unhealthy_for_s=900, testing=True)

        def fake(args, **kw):
            class R:
                returncode = 0
                stdout = "sssssssssss1" if args[0] == "ps" else ("7" if args[0] == "inspect" else "")

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        rc = follow.follow_supervisor(capabilities.observer(), "sa-aaa", check_provisioning=lambda: testing)
        assert rc == 7


class TestProvisioningThatIsMerelySlowIsNotStuck:
    """A run still PROVISIONING is not automatically stuck -- only a DECLARED
    required service unhealthy past the threshold is. Ordinary image pulls/
    builds, and a proxy unhealthy for a moment during startup, must not be
    mistaken for cassini-fmm's structurally-dead shape.
    """

    def test_a_healthy_provisioning_run_is_not_stuck(self):
        run = _run_with_unhealthy_proxy(unhealthy_for_s=None)
        assert run.phase is model.Phase.PROVISIONING, "fixture sanity"
        assert follow.provisioning_timeout_message(run) is None

    def test_unhealthy_for_less_than_the_threshold_is_not_stuck(self):
        run = _run_with_unhealthy_proxy(unhealthy_for_s=30)
        assert follow.provisioning_timeout_message(run) is None

    def test_follow_supervisor_keeps_streaming_a_merely_slow_provision(self, monkeypatch):
        """One TimeoutExpired slice while genuinely still coming up (not yet
        past the threshold), then the container exits normally -- follow must
        loop and return the real exit code, not give up early."""
        not_yet_stuck = _run_with_unhealthy_proxy(unhealthy_for_s=30)
        calls = []
        attempts = {"n": 0}

        def fake(args, **kw):
            calls.append(args)
            if args[0] == "logs":
                attempts["n"] += 1
                if attempts["n"] == 1:
                    raise subprocess.TimeoutExpired(cmd=args, timeout=kw.get("timeout"))
                return  # second slice: the stream ends because the container exited

            class R:
                returncode = 0
                stdout = "sssssssssss1" if args[0] == "ps" else ("0" if args[0] == "inspect" else "")

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        rc = follow.follow_supervisor(capabilities.observer(), "sa-aaa", check_provisioning=lambda: not_yet_stuck)
        assert rc == 0
        assert attempts["n"] == 2, "must have re-issued the stream after the first bounded slice"
        second_logs_call = [c for c in calls if c[0] == "logs"][1]
        assert "--since" in second_logs_call, "the retry must not replay output already shown"


class TestTuningVarsReachTheSuite:
    """BDD_XDIST_N=8 must still mean something.

    The old payload carried these to the box base64-packed in its argv, because
    ssh re-splits on spaces. When the payload was deleted the pack was still
    BUILT and nothing consumed it — so for one commit, every tuning variable was
    silently inert: no error, no warning, just worker counts quietly ignored.

    Nothing crosses an ssh argv boundary now; they ride on the container,
    each a bare `-e NAME` whose value docker's CLI takes from its own
    environment (`_cli(extra_env=)`), so no value is on the argv
    (cassini-ud13).
    """

    def _launch(self, monkeypatch, forward) -> tuple[str, dict[str, str]]:
        seen = {}

        def fake(args, **kw):
            if args[0] == "run":
                seen["args"] = args
                seen["env"] = dict(kw.get("extra_env") or {})

            class R:
                returncode = 0
                stdout = ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        # cassini-unhj: the real function now returns the CONFIRMED DIGEST
        # (identity roadmap step 4), threaded straight into the launch argv
        # below -- a stub returning None would poison that argv with a
        # non-string element (`" ".join()` calls in this file's own argv
        # assertions would crash on it), so the stub matches the real
        # contract's shape with a stand-in value instead.
        monkeypatch.setattr(images, "assert_image_matches_source", lambda *a, **k: "sha256:" + "a" * 64)
        monkeypatch.setattr(state, "observe_reap", lambda *a, **k: state.ReapObservation(now=None))
        monkeypatch.setattr(launch_mod, "remove_compose_stack", lambda o, m, w: [])
        monkeypatch.setattr(images, "ensure_image", lambda *a, **k: None)
        # cassini-0t68: same push_box_copy() reach as every other direct
        # start_run() caller in this file (see docker_argv's own note).
        monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
        monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
        _stub_roomy_box(monkeypatch)
        # cassini-m2js: the box-side run-launch lock (Kind.RUN's default)
        # reaches run_remote() for real -- stub it too, the same reasoning as
        # docker_cli above: this class is about the forwarded env vars, not
        # locking, and `base="/srv/sa-runs"` is not a real, reachable box here.
        monkeypatch.setattr(runtime, "_run_remote", _stub_box_lock_round_trip)
        launch_mod.start_run(
            capabilities.observer(),
            capabilities.mutator(),
            wid="sa-aaa",
            worktree="w",
            branch=None,
            run_id="r" * 32,
            base="/srv/sa-runs",
            workdir="/srv/sa-runs/sa-aaa",
            suites=(),
            command=["true"],
            forward=forward,
        )
        return " ".join(seen["args"]), seen["env"]

    def test_a_tuning_var_lands_on_the_container(self, monkeypatch):
        flat, env = self._launch(monkeypatch, {"BDD_XDIST_N": "8"})
        assert "-e BDD_XDIST_N " in flat and env["BDD_XDIST_N"] == "8"
        assert "BDD_XDIST_N=8" not in flat, "a forwarded value is on the argv"

    def test_several_are_all_forwarded(self, monkeypatch):
        flat, env = self._launch(monkeypatch, {"UNIT_XDIST_N": "4", "PGDATA_TMPFS_SIZE": "2g"})
        assert "-e UNIT_XDIST_N " in flat and "-e PGDATA_TMPFS_SIZE " in flat
        assert env == {"UNIT_XDIST_N": "4", "PGDATA_TMPFS_SIZE": "2g"}

    def test_none_forwarded_is_not_an_error(self, monkeypatch):
        assert "-e" in self._launch(monkeypatch, {})[0]

    def test_they_do_not_clobber_the_runs_own_env(self, monkeypatch):
        """HOME/UV_CACHE_DIR are set by start_run for the container's identity;
        a forwarded var must not displace them, and one of the same name is
        not forwarded at all (lifecycle.SUPERVISOR_OWN_ENV)."""
        flat, env = self._launch(monkeypatch, {"BDD_DIST": "loadfile", "HOME": "/elsewhere"})
        assert "HOME=" in flat and "UV_CACHE_DIR=" in flat and env == {"BDD_DIST": "loadfile"}
        assert "/elsewhere" not in flat and "-e HOME " not in flat


class TestFollowingThisRunVersusAnyRun:
    """Two different questions that looked like one.

    Following THIS run (we just launched it, we know its container) is safe even
    after it exits — the name embeds the run-id. Making follow running-only to
    stop it replaying old runs (cassini-03k.24) broke that: a suite finishing
    between launch and follow reported "NOT FINISHED", exit 75, on a run that had
    completed perfectly. Seen end-to-end with a fast fake suite.

    Following ANY run for a worktree (ATTACH) must stay running-only, or an
    exited supervisor from a previous invocation gets replayed as the current
    one — which is cassini-03k.16.
    """

    def _cli(self, calls, *, ids="", exit_code="0"):
        def fake(args, **kw):
            calls.append(args)

            class R:
                returncode = 0
                stdout = ids if args[0] == "ps" else (exit_code if args[0] == "inspect" else "")

            return R()

        return fake

    def test_a_named_container_is_followed_even_if_it_exited(self, monkeypatch):
        calls = []
        _fake_cli = self._cli(calls, ids="", exit_code="0")
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        rc = follow.follow_supervisor(capabilities.observer(), "sa-aaa", container="sa-aaa-supervisor-abc")
        assert rc == 0, "a finished run we launched ourselves reported as missing"
        assert any(c[0] == "logs" for c in calls)

    def test_a_named_container_never_searches_by_worktree(self, monkeypatch):
        """No ps lookup at all — the caller already knows which container."""
        calls = []
        _fake_cli = self._cli(calls)
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        follow.follow_supervisor(capabilities.observer(), "sa-aaa", container="sa-aaa-supervisor-abc")
        assert not any(c[0] == "ps" for c in calls), "searched when it was told exactly what to follow"

    def test_without_a_container_an_exited_run_is_still_refused(self, monkeypatch):
        """cassini-03k.24 preserved: ATTACH must not replay a previous run."""
        calls = []
        _fake_cli = self._cli(calls, ids="")
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert follow.follow_supervisor(capabilities.observer(), "sa-aaa") == 127
        ps = next(c for c in calls if c[0] == "ps")
        assert "-a" not in ps, "would attach to a finished run"


class TestTheWorkdirIsActuallyMounted:
    """`cassini test` ran against an EMPTY directory.

    Found by a research subagent, not by me, and not by the suite: launch was
    called with base=/srv/sa-runs (where the slot semaphore lives) and
    workdir=/srv/sa-tests/<wid> (where the mirror lives), and start_run mounted
    only base. The supervisor's -w pointed at a path that existed in the
    container and contained nothing.

    Nothing covered main.test's launch argv, which is how a command could ship
    broken while 366 tests passed.
    """

    def _argv(self, monkeypatch, *, base, workdir):
        seen = {}

        def fake(args, **kw):
            if args[0] == "run":
                seen["args"] = args

            class R:
                returncode = 0
                stdout = ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        monkeypatch.setattr(images, "assert_image_matches_source", lambda *a, **k: "sha256:" + "a" * 64)
        monkeypatch.setattr(state, "observe_reap", lambda *a, **k: state.ReapObservation(now=None))
        monkeypatch.setattr(launch_mod, "remove_compose_stack", lambda o, m, w: [])
        # cassini-0t68: same push_box_copy() reach as every other direct
        # start_run() caller in this file (see docker_argv's own note).
        monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
        monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
        _stub_roomy_box(monkeypatch)
        # cassini-m2js: the box-side run-launch lock reaches run_remote() for
        # real too now -- not what this test is about (see _stub's own docstring).
        monkeypatch.setattr(runtime, "_run_remote", _stub_box_lock_round_trip)
        launch_mod.start_run(
            capabilities.observer(),
            capabilities.mutator(),
            wid="sa-aaa",
            worktree="w",
            branch=None,
            run_id="r" * 32,
            base=base,
            workdir=workdir,
            suites=(),
            command=["true"],
        )
        return " ".join(seen["args"])

    def test_a_workdir_outside_base_is_mounted_too(self):
        import pytest as _p

        monkeypatch = _p.MonkeyPatch()
        try:
            flat = self._argv(monkeypatch, base="/srv/sa-runs", workdir="/srv/sa-tests/sa-aaa")
        finally:
            monkeypatch.undo()
        assert "/srv/sa-tests:/srv/sa-tests" in flat, f"the suite would run against an empty dir:\n{flat}"
        assert "/srv/sa-runs:/srv/sa-runs" in flat, "the slot root stopped being mounted"

    def test_a_workdir_inside_base_is_not_mounted_twice(self):
        import pytest as _p

        monkeypatch = _p.MonkeyPatch()
        try:
            flat = self._argv(monkeypatch, base="/srv/sa-runs", workdir="/srv/sa-runs/sa-aaa")
        finally:
            monkeypatch.undo()
        assert flat.count("/srv/sa-runs:/srv/sa-runs") == 1, "mounted the same root twice"


class TestAUnitSliceNeedsNoStack:
    """RED: the fast path cassini-llw must restore.

    `cassini test unit` previously reused a prebuilt image and needed NO sidecar
    and NO network — pytest against the image's baked venv. My unification
    (cassini-zp4) replaced it with `./run_all_tests.sh ci unit`, which brings the
    whole compose stack up for a suite that touches no database. Seconds became
    a full bring-up plus a queue wait.

    The reviewer rejected restoring it via a second executor: docker run without
    -d does not die with its client, so a dropped ssh frees the slot while pytest
    keeps running, and slots.acquire is flock on a path that exists only on the
    box. The accepted shape is that the SUPERVISOR does what the old fast path
    did — one executor, slot held by the thing doing the work.

    These fail until that lands. They are written first this time.
    """

    def test_a_unit_slice_does_not_ask_for_the_full_suite_script(self):
        """The regression, stated as behaviour: launching a unit slice must not
        route through the app's whole-stack entry point."""
        import inspect

        src = inspect.getsource(lifecycle.slice_command)
        assert "run_all_tests.sh" not in src, "a unit slice still brings the stack up"

    def test_a_unit_slice_runs_pytest_directly(self):
        """Directly, not via tox: a tox env rebuilds a per-env venv AND appends
        posargs to its hardcoded tests/<suite>/ path instead of replacing it, so
        -k or a path would not actually narrow. Direct pytest is what makes a
        slice a slice."""
        cmd = lifecycle.slice_command(suite="unit", pytest_args=["-k", "foo"])
        assert cmd[0] == "pytest" or "pytest" in cmd[0], cmd
        assert "tox" not in " ".join(cmd)
        assert "-k" in cmd and "foo" in cmd

    def test_a_unit_slice_needs_no_sidecar(self):
        """`if suite != "unit"` in the old path — the commonest command touched
        no database at all."""
        assert lifecycle.slice_needs_sidecar("unit") is False

    def test_an_integration_slice_does_need_one(self):
        """The inverse, so the assertion above cannot pass by always saying no."""
        assert lifecycle.slice_needs_sidecar("integration") is True


class TestASliceRunsOnlyItsOwnSuite:
    """Found by RUNNING it: `cassini test unit -k some_name` collected 8940
    tests from the whole tree and then died on an unrelated collection error in
    tests/bdd — a slice that was not a slice.

    The rule was "if any argument does not start with a dash, the user named a
    target". `-k`'s VALUE does not start with a dash. So every `-k`, `-m`, `-n`
    and `--deselect` silently dropped the suite path, which is the one thing a
    slice is for.

    A target is a PATH — it contains a separator, a node-id marker, or ends in
    .py. Nothing else a pytest command line carries looks like that, and it does
    not require this module to track which pytest options take values.
    """

    def _cmd(self, *args):
        from cassini.lifecycle import slice_command

        return slice_command(suite="unit", pytest_args=list(args))

    def test_a_dash_k_value_is_not_a_target(self):
        assert self._cmd("-k", "test_nothing_matches") == ["pytest", "tests/unit", "-k", "test_nothing_matches"]

    def test_a_dash_n_value_is_not_a_target(self):
        assert self._cmd("-n", "8") == ["pytest", "tests/unit", "-n", "8"]

    def test_a_marker_expression_is_not_a_target(self):
        assert self._cmd("-m", "not slow") == ["pytest", "tests/unit", "-m", "not slow"]

    def test_an_explicit_path_still_replaces_the_suite(self):
        assert self._cmd("tests/unit/test_a.py") == ["pytest", "tests/unit/test_a.py"]

    def test_a_node_id_still_replaces_the_suite(self):
        assert self._cmd("tests/unit/test_a.py::test_b") == ["pytest", "tests/unit/test_a.py::test_b"]

    def test_a_bare_file_name_still_replaces_the_suite(self):
        assert self._cmd("test_a.py") == ["pytest", "test_a.py"]

    def test_no_arguments_runs_the_whole_suite(self):
        assert self._cmd() == ["pytest", "tests/unit"]

    def test_a_path_beside_a_filter_still_wins(self):
        assert self._cmd("-k", "fast", "tests/unit/test_a.py") == ["pytest", "tests/unit/test_a.py", "-k", "fast"]


class TestASliceChoosesNoParallelismForYou:
    """cassini-qay.22. main.py carried DEFAULT_XDIST_N = "16" with ZERO readers,
    under a comment stating that slices are capped at 16 xdist workers "after
    OOM'ing a shared runner container at higher parallelism". No -n reaches a
    slice from anywhere — the app's pytest.ini addopts carry none either — so
    the comment described a safety measure that was not happening.

    Measured on the box before deciding, because the fossil admits two opposite
    repairs (wire it, or delete it) and the ticket forbids picking by taste:

        cassini test unit                (6004 collected)   184.5s -> 55.0s   -n 16 wins
        cassini test unit <one file>     (41 tests)           5.7s -> 15.6s   serial wins
        cassini test unit -k test_brand  (79 of 6004)        16.5s -> 29.1s   serial wins

    xdist's fixed cost — worker spin-up plus one full re-collection per worker —
    is ~10-13s here, which a narrowed slice cannot amortise. Narrowing is what a
    slice IS, so the default stays serial and the caller says when their slice is
    big enough to pay. These two tests pin both halves of that: no -n appears on
    its own, and an explicit one is carried through untouched.
    """

    def _cmd(self, *args):
        from cassini.lifecycle import slice_command

        return slice_command(suite="unit", pytest_args=list(args))

    def test_a_slice_gets_no_xdist_flag_it_did_not_ask_for(self):
        for args in ([], ["-k", "fast"], ["tests/unit/test_a.py"], ["-x", "--tb=long"]):
            cmd = self._cmd(*args)
            assert not [a for a in cmd if a == "-n" or a.startswith("-n") or a.startswith("--numprocesses")], (
                f"slice_command invented parallelism for {args}: {cmd}"
            )

    def test_an_explicit_worker_count_reaches_pytest_unchanged(self):
        """The escape hatch the deletion relies on, so it cannot rot silently."""
        assert self._cmd("-n", "16") == ["pytest", "tests/unit", "-n", "16"]
        assert self._cmd("-n", "16", "tests/unit/test_a.py") == ["pytest", "tests/unit/test_a.py", "-n", "16"]


class TestAnUnreadableExitCodeIsNotAPass:
    """cassini-03k.39, filed by another session working in this repo.

    follow_supervisor ended:

        rc = docker_cli(["inspect", cid, "--format", "..."], check=False).stdout.strip()
        try:
            return int(rc)
        except ValueError:
            return 0

    check=False means a failed inspect — daemon unreachable, container already
    gone — returns empty stdout, int("") raises, and the except turns it into
    exit 0. Both callers do `typer.Exit(rc)` immediately, so a docker failure
    reported as a PASSING test run.

    Third call site of one disease: a NON-OBSERVATION read as a result.
    cassini-03k.16 was an old run's exit code presented as this one's, and
    cassini-03k.32 was ten containers up with nothing under test alive. The
    earlier fixes did not reach here.

    127 stays what it is — "nothing is running" is a real observation, and the
    wrapper depends on it. What must not survive is inventing a zero.
    """

    def _follow(self, monkeypatch, inspect_stdout, returncode=0):

        def fake(args, **kw):
            if args[:1] == ["inspect"]:
                return type("R", (), {"returncode": returncode, "stdout": inspect_stdout, "stderr": ""})()
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr(daemon, "_cli", fake)
        return follow.follow_supervisor(capabilities.observer(), "sa-a1", container="sa-a1-supervisor-abc")

    def test_a_real_exit_code_is_returned(self, monkeypatch):
        assert self._follow(monkeypatch, "17\n") == 17

    def test_a_real_zero_is_still_a_pass(self, monkeypatch):
        assert self._follow(monkeypatch, "0\n") == 0

    def test_an_empty_answer_raises_instead_of_passing(self, monkeypatch):

        with pytest.raises(follow.Unobserved):
            self._follow(monkeypatch, "", returncode=1)

    def test_garbage_raises_too(self, monkeypatch):

        with pytest.raises(follow.Unobserved):
            self._follow(monkeypatch, "Error: No such object: sa-a1\n")

    def test_the_message_says_what_was_not_observed(self, monkeypatch):
        """A failure a person has to debug should name the container, because
        the next question is always which one."""

        with pytest.raises(follow.Unobserved, match="sa-a1-supervisor-abc"):
            self._follow(monkeypatch, "")


class TestARelabelNeedsAnAnswerNotASilence:
    """The pre-migration-network replacement decided on a NON-OBSERVATION.

        attached = docker_cli(["ps", "-aq", "--filter", f"network={net}"],
                              check=False).stdout.strip()
        if not attached:
            docker_cli(["network", "rm", net], ...)

    A failed probe — daemon hiccup, transport error — returns empty stdout, so
    "could not tell" and "nothing is attached" are the same value, and the
    branch that removes runs on both.

    Nothing bad had happened, because `docker network rm` refuses a network with
    active endpoints. That is the actual problem: the safety was docker's, it
    was undocumented, and the comment right above this code says the probe
    exists BECAUSE a blind remove once failed a real test run with "network has
    active endpoints". The probe was added to stop relying on that refusal and
    then relied on it anyway whenever it failed.

    The comment already states the correct fallback in the other direction —
    "if the window is not open now, the network stays unlabelled and the next
    cold start takes it" — so silence should mean skip, not proceed.
    """

    def _run(self, monkeypatch, ps_returncode, ps_stdout=""):

        calls = []

        def fake(args, **kw):
            calls.append(args)
            if args[:2] == ["network", "inspect"]:
                return type("R", (), {"returncode": 0, "stdout": "someone-else\n", "stderr": ""})()
            if args[:2] == ["ps", "-aq"]:
                return type("R", (), {"returncode": ps_returncode, "stdout": ps_stdout, "stderr": ""})()
            return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

        monkeypatch.setattr(daemon, "_cli", fake)
        sidecar.ensure_sidecar(
            capabilities.observer(), capabilities.mutator(), "sa-a1", worktree="salesagent-a1", base="sa-a1", db=TEST_DB
        )
        return calls

    def test_a_clear_answer_of_none_still_relabels(self, monkeypatch):
        calls = self._run(monkeypatch, ps_returncode=0, ps_stdout="")
        assert ["network", "rm", "sa-a1-net"] in calls, calls

    def test_a_clear_answer_of_some_does_not(self, monkeypatch):
        calls = self._run(monkeypatch, ps_returncode=0, ps_stdout="abc123\n")
        assert ["network", "rm", "sa-a1-net"] not in calls, calls

    def test_a_failed_probe_does_not_either(self, monkeypatch):
        """The case that was indistinguishable from 'none'."""
        calls = self._run(monkeypatch, ps_returncode=1, ps_stdout="")
        assert ["network", "rm", "sa-a1-net"] not in calls, calls


class TestTheBoxCopyIsKeptCurrentLikeTheImage:
    """cassini-03k.36 was closed by running an rsync. It reopened within the
    hour — measured: tree 4fae41265c2320de, box reaper 4fbea771a29ec1b6, eight
    commits later.

    That is a symptom being closed. The drift is not an event, it recurs on
    every commit, and a ticket saying "the copy is stale, sync it" becomes false
    again the moment the next change lands.

    The supervisor IMAGE already solves this exact problem the right way: stamp
    the source fingerprint on it, compare at launch, rebuild when it differs —
    "the image always matches the source that launched it", absolute rather than
    remembered. The box's ~/cassini copy has the same invariant and no
    enforcement, and its only consumer is the */15 reaper cron, which is
    precisely the component that DESTROYS things.

    So launching anything keeps the copy current, for the same reason launching
    anything rebuilds a stale image.
    """

    def _argv(self, monkeypatch, tmp_path):
        """Driven through sync, which OWNS rsync argv.

        The first version of this lived in lifecycle and two structural guards
        refused it — test_file_consumers says rsync belongs to sync.py, and
        test_import_boundaries refuses subprocess in lifecycle. Both were right;
        the ratchets built earlier today caught their own author within the
        hour, which is the entire argument for building them.
        """
        from cassini import sync as sync_mod

        # cassini-98u1: push_box_copy() resolves `root` via
        # srccache.resolved_source_root() now, a real `git fetch` by default.
        # Pointed at this real, local checkout instead -- it genuinely has
        # pyproject.toml, so _assert_source_root() downstream is unaffected,
        # and this helper's own focus (the rsync argv) needs any valid root,
        # not a specific one.
        monkeypatch.setattr(sync_mod.srccache, "resolved_source_root", lambda **kw: str(_REPO_ROOT))
        # The stamp goes to a tmp path. Without this these read the REAL
        # ~/.cache stamp left by a live run, saw the sync skip, and failed —
        # tests that depend on the machine they run on, which is the thing
        # tests/test_state.py's autouse fixture exists to prevent elsewhere.
        seen = []
        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        monkeypatch.setattr(sync_mod.subprocess, "run", lambda a, **k: seen.append(a) or _ok())
        # A successful (mocked) rsync above makes push_box_copy() go on to
        # reinstall the box's venv via a REAL runtime.run_remote() call
        # (cassini-ufr) -- this helper's own focus is the rsync argv, not that
        # follow-up step, so stub it the same way the rsync call is stubbed.
        monkeypatch.setattr(sync_mod.runtime, "_run_remote", lambda *a, **k: _ok())
        sync_mod.push_box_copy()
        return seen[0] if seen else []

    def test_it_rsyncs_the_tree_to_the_box(self, monkeypatch, tmp_path):
        from cassini import runtime

        argv = self._argv(monkeypatch, tmp_path)
        assert argv[0] == "rsync", argv
        assert any(f"{runtime.host()}:" in a for a in argv), argv

    def test_it_excludes_what_must_not_travel(self, monkeypatch, tmp_path):
        """.git is huge and pointless on the box; .venv is platform-specific and
        would break the box's own interpreter; .beads is the issue database and
        is not the box's business."""
        argv = self._argv(monkeypatch, tmp_path)
        flat = " ".join(argv)
        for skip in (".git", ".venv", "__pycache__", ".beads"):
            assert f"--exclude {skip}" in flat, f"{skip} would be copied to the box"

    def test_it_deletes_so_a_removed_file_actually_goes(self, monkeypatch, tmp_path):
        """Without --delete a file deleted here lives on forever there, which is
        how a box ends up running code that no longer exists anywhere."""
        assert "--delete" in self._argv(monkeypatch, tmp_path)

    def test_launching_a_run_keeps_the_copy_current(self):
        """Wired where the image check already is, so one launch enforces both
        halves of the same invariant."""
        import inspect

        from cassini import lifecycle

        src = inspect.getsource(lifecycle.prepare_launch)
        assert "push_box_copy()" in src, "a run no longer keeps the box's copy current"


def _ok():
    return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()


class TestForeignComposeProjectsAreFoundNotTouched:
    """cassini-qay.19. A stack started outside cassini entirely carries no
    working_dir under a cassini root, so it is invisible to the reap paths
    above — but a recognizable NAME still makes it worth reporting."""

    def _cli(self, rows):
        def fake(args, **kw):
            class R:
                returncode = 0
                stdout = "\n".join(rows)

            return R()

        return fake

    def test_an_unowned_recognizable_project_is_found(self, monkeypatch):
        _fake_cli = self._cli(["adcp-innet-12345\t"])
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert state.foreign_compose_projects(capabilities.observer()) == ["adcp-innet-12345"]

    def test_a_cassini_launched_project_is_not_reported_about_itself(self, monkeypatch):
        _fake_cli = self._cli(["adcp-x\t/srv/sa-runs/sa-ccd9dee7"])
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert state.foreign_compose_projects(capabilities.observer()) == []

    def test_an_unrelated_tenants_stack_is_left_alone(self, monkeypatch):
        _fake_cli = self._cli(["vikunja-stack\t"])
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert state.foreign_compose_projects(capabilities.observer()) == []


class TestAMissingDockerfileRefusalNamesTheRemedy:
    """cassini-iux8: the refusal itself is correct and untouched (an install
    with no Dockerfile.supervisor genuinely cannot self-heal) -- only the
    message changes. It used to name only what was absent, which cost a live
    reporter three launches and two bug reports treating a deterministic
    install defect as an environmental race. It must now tell a caller what
    to actually DO."""

    def test_the_refusal_names_a_concrete_remedy_not_just_the_gap(self, tmp_path, monkeypatch, no_daemon):
        # stamped != current forces past the "already matches" fast return,
        # into the missing-Dockerfile branch -- same technique as
        # tests/test_write_side_queries.py's `_assert_image_matches_source`
        # driver. `no_daemon`: the stamp is read through the docker CLI, which
        # reached worker-vm over ssh from here (cassini-2i57.33); with no
        # daemon there is no stamp, which does not match either.
        monkeypatch.setattr(images, "supervisor_image_fingerprint", lambda root=None: "current-src-fingerprint")

        # tmp_path has no Dockerfile.supervisor -- the exact "wheel install"
        # shape this refusal exists for.
        with pytest.raises(RuntimeError) as excinfo:
            images.assert_image_matches_source(capabilities.observer(), capabilities.mutator(), repo_root=str(tmp_path))

        message = str(excinfo.value)
        assert "not available" in message, "still needs to say what's missing"
        assert "uv tool install" in message, "must name the reinstall remedy, not just the gap"
        assert "docker build" in message, "must name the out-of-band rebuild remedy, not just the gap"
        assert lifecycle.SUPERVISOR_IMAGE in message, "the rebuild remedy must name the actual image tag"
