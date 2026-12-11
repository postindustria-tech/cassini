"""cassini-j4a4: a full run's exec'd command can actually reach its sidecar.

cassini-ufe3 made `DATABASE_URL` reach a full run's own process environment,
but never proved the DSN it wrote was reachable FROM there. It is not: the
supervisor that execs a full run's own command always launches with
`--network host` (`lifecycle.py`'s `start_run()`, for salesagent's OWN
unrelated reason — its compose stack's own service probing via
`localhost`), while `ensure_sidecar()`'s postgres container joins a private
bridge network under the DNS alias `postgres` and (until this ticket)
published no port at all. A process in the host network namespace cannot
resolve that alias — proven live below, not just reasoned about — so
cassini-ufe3's DSN was syntactically correct and practically unreachable.

The fix: `ensure_sidecar(publish=True)` additionally binds the sidecar's 5432
to a kernel-assigned loopback port, and the full-run branch of
`supervisor.run()` builds its DSN against `localhost:<that port>` instead of
the bridge alias. This module proves BOTH halves against a real daemon — not
a mock, not argv shape: an actual TCP connection and an actual `select 1`
succeeding (or failing, for the reproduced regression) from a process that
shares nothing with the sidecar but the host network namespace, exactly as a
full run's own exec'd command does today.

## Every probe addresses the same isolated daemon

`live_wid` points Cassini at the session's own dind daemon with
`worlds.aim_cassini_at()`, which checks the daemon's actual identity before
any creation or cleanup. No developer SSH alias or shared worker is needed.
`_target_env()` resolves the same explicit TCP endpoint for the PostgreSQL
probe containers, so both sides of each connection use that daemon. The
host-network and bridge-network queries below still execute for real.

Deliberately `pytest.mark.capture`, not part of `make quality-fast`'s own
batch — see Makefile's own `-m "not capture and not dind and not tui"`. This
touches the one real Docker daemon a worktree does not get its own copy of.
"""

from __future__ import annotations

import os
import subprocess
import uuid

import pytest

from cassini import lifecycle, runtime, sidecar, state
from tests import capabilities, worlds

pytestmark = pytest.mark.capture


# cassini-txgi.1: ensure_sidecar() refuses a database call with no facts,
# so these reachability probes supply real ones. They are about the network
# path, not about what happens when a repo declares no db.
TEST_DB = lifecycle.DbFacts(image="postgres:17-alpine", user="u", password="p", db="d", tmpfs_size="1g")


def _target_env() -> dict[str, str]:
    """The exact env `runtime.docker_cli()` resolves for THIS process right
    now — see this module's own docstring for why every probe below must
    reuse it rather than inheriting the ambient shell's own docker target."""
    env = dict(os.environ)
    env.pop("DOCKER_CONTEXT", None)
    resolved = runtime.docker_env().get("DOCKER_HOST")
    if resolved:
        env["DOCKER_HOST"] = resolved
    else:
        env.pop("DOCKER_HOST", None)
    return env


def _target_docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    """One `docker` invocation against the sidecar's own daemon.

    Named distinctly from `tests/capture.py`'s own `_docker` on purpose:
    `tests/test_guards_capture_daemon_ownership.py` pattern-matches calls to
    a function literally named `_docker` as capture-harness dind/host-daemon
    creations that must carry `CAPTURE_PID_LABEL` to stay sweepable. This
    helper is unrelated to that machinery (no dind, no sweep, and the one
    container it launches is always `--rm` foreground, never detached) --
    reusing that name would make the guard flag it as the wrong kind of
    site.
    """
    done = subprocess.run(["docker", *args], capture_output=True, text=True, env=_target_env(), check=False)
    if check and done.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args)} failed rc={done.returncode}: {done.stderr.strip()}")
    return done


def _cleanup(wid: str) -> None:
    _target_docker("rm", "-f", "-v", f"{wid}-pg", check=False)
    _target_docker("network", "rm", f"{wid}-net", check=False)


@pytest.fixture
def live_wid(scenario_daemon, monkeypatch):
    worlds.aim_cassini_at(monkeypatch, scenario_daemon)
    wid = f"cap-j4a4-{uuid.uuid4().hex[:8]}"
    _cleanup(wid)  # in case a previous interrupted run left one behind
    try:
        yield wid
    finally:
        _cleanup(wid)


def _run_host_network_psql(dsn: str) -> subprocess.CompletedProcess[str]:
    """A real `psql`, in its OWN `--network host` container — sharing
    nothing with the sidecar but the host network namespace, exactly what
    `supervisor.py`'s full-run branch shares with it when it execs a repo's
    own command directly inside the host-networked supervisor. Launched
    against the SAME daemon `ensure_sidecar()` used (see module docstring).
    """
    return subprocess.run(
        ["docker", "run", "--rm", "--network", "host", TEST_DB.image, "psql", dsn, "-c", "select 1"],
        capture_output=True,
        text=True,
        env=_target_env(),
        check=False,
    )


class TestAFullRunsSidecarIsReachableFromItsOwnExecContext:
    def test_the_bridge_alias_does_not_resolve_from_host_network(self, live_wid):
        """The regression this ticket exists to fix, reproduced live: this is
        exactly the DSN cassini-ufe3 built, and exactly the exec context a
        full run's own command runs in — `postgres:5432` cannot resolve."""
        net = sidecar.ensure_sidecar(
            capabilities.observer(), capabilities.mutator(), live_wid, worktree=live_wid, base=live_wid, db=TEST_DB
        )
        assert net == f"{live_wid}-net"

        dsn = f"postgresql://{TEST_DB.user}:{TEST_DB.password}@postgres:5432/{TEST_DB.db}?sslmode=disable"
        proc = _run_host_network_psql(dsn)

        assert proc.returncode != 0, "the bridge alias resolved from host network -- the bug did not reproduce"
        assert "postgres" in proc.stderr and ("not resolve" in proc.stderr or "not translate" in proc.stderr), (
            f"expected a DNS-resolution failure for the bridge alias from host network, got: {proc.stderr!r}"
        )

    def test_the_published_loopback_port_gives_real_connectivity(self, live_wid):
        """The fix, proven the same way: a REAL query succeeding from a
        process sharing nothing with the sidecar but the host network
        namespace -- exactly supervisor.py's full-run exec context."""
        net = sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            live_wid,
            worktree=live_wid,
            base=live_wid,
            db=TEST_DB,
            publish=True,
        )
        assert net == f"{live_wid}-net"

        port = state.sidecar_published_port(capabilities.observer(), live_wid)
        assert port is not None, "ensure_sidecar(publish=True) created no discoverable published port"

        dsn = f"postgresql://{TEST_DB.user}:{TEST_DB.password}@localhost:{port}/{TEST_DB.db}?sslmode=disable"
        proc = _run_host_network_psql(dsn)

        assert proc.returncode == 0, f"a real query against the published sidecar failed: {proc.stderr}"
        assert "1" in proc.stdout, f"select 1 returned no row: {proc.stdout!r}"

    def test_a_slices_own_bridge_network_path_is_unaffected_by_publish(self, live_wid):
        """No regression: a slice's own per-command container still joins
        the bridge network and resolves the alias, whether or not the same
        sidecar has ALSO been published for a full run's sake."""
        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            live_wid,
            worktree=live_wid,
            base=live_wid,
            db=TEST_DB,
            publish=True,
        )

        dsn = f"postgresql://{TEST_DB.user}:{TEST_DB.password}@postgres:5432/{TEST_DB.db}?sslmode=disable"
        proc = _target_docker(
            "run",
            "--rm",
            "--network",
            f"{live_wid}-net",
            "--dns-option",
            "single-request-reopen",
            TEST_DB.image,
            "psql",
            dsn,
            "-c",
            "select 1",
        )
        assert "1" in proc.stdout, "a slice's own bridge-network query failed even though the sidecar is up"

    def test_a_warm_unpublished_sidecar_is_recreated_published_on_demand(self, live_wid):
        """cassini-j4a4's own reuse-vs-correctness fork: a sidecar warmed
        earlier by a SLICE (unpublished) must not silently stay unreachable
        once a full run asks for it -- ensure_sidecar(publish=True) recreates
        it rather than handing back a warm container nothing can reach."""
        sidecar.ensure_sidecar(
            capabilities.observer(), capabilities.mutator(), live_wid, worktree=live_wid, base=live_wid, db=TEST_DB
        )  # cold, unpublished
        assert state.sidecar_published_port(capabilities.observer(), live_wid) is None, (
            "the cold sidecar is already published"
        )

        sidecar.ensure_sidecar(
            capabilities.observer(),
            capabilities.mutator(),
            live_wid,
            worktree=live_wid,
            base=live_wid,
            db=TEST_DB,
            publish=True,
        )
        port = state.sidecar_published_port(capabilities.observer(), live_wid)
        assert port is not None, "a warm-but-unpublished sidecar was reused as-is instead of recreated"

        dsn = f"postgresql://{TEST_DB.user}:{TEST_DB.password}@localhost:{port}/{TEST_DB.db}?sslmode=disable"
        proc = _run_host_network_psql(dsn)
        assert proc.returncode == 0, f"the recreated, published sidecar is still unreachable: {proc.stderr}"
