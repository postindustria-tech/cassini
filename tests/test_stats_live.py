"""box_stats() against a real daemon — the half tests/test_stats.py's pure
parser tests cannot cover: that the actual shell/docker commands still
return something the parsers can read. Marked capture, so it runs by
default (same philosophy as tests/test_capture_freshness.py) rather than
only when someone remembers to ask.

cassini-pm7: this used to poll worker-vm, the box everyone else on this
project also uses, so its verdict tracked that machine's load — the same
defect cassini-1b7 fixed in the two tmux-driven suites, by a different
mechanism. Those suites shell out to a whole new `cassini` process over a
pty, so the fix rode in the command string; box_stats() is called
IN-PROCESS here, so this file opts in through tests/worlds.py's
`use_scenario_daemon_for_state`, which points cassini's own runtime at the
isolated dind daemon the scenario harness already builds for every other
in-process test (tests/test_scenario_status.py, tests/test_scenario_reap.py)
and proves — never just assumes — that the daemon actually reached is the
one this fixture started, not whatever was ambient.
"""

from __future__ import annotations

import pytest

from cassini.stats import as_json, box_stats
from tests import capabilities, capture, worlds

pytestmark = pytest.mark.capture

requires_daemon = pytest.mark.skipif(not capture.daemon_name(), reason="no local Docker daemon")


def test_poll_tolerating_one_blip_no_longer_exists_in_capture():
    """cassini-pm7: cassini-76t's retry-once tolerance existed for exactly
    one failure mode — its own root-cause section names it precisely,
    "heavy concurrent SSH load against" a shared ControlMaster/ControlPersist
    connection to worker-vm. The daemon-touching tests below no longer
    touch that box at all: `live_daemon` routes box_stats() at the isolated
    dind daemon this process started and owns exclusively, over a local
    `bash -c` (no ssh hop) and a loopback docker connection (no other
    tenant's load to contend with). That is the same conclusion
    cassini-1b7's second pass already reached for
    tests/test_stats_sigcont_recovery.py — it moved that file onto the same
    isolated daemon and never carried the retry helper over, and its
    `stats_cmd` fixture says why: "a poll that is slow because a shared box
    is busy" is not a failure mode an isolated, exclusively-owned daemon
    has. Pinned here as a removal, not a mere non-use, so a future edit that
    reaches back for this helper has to explain why the tolerance is needed
    again rather than silently importing a name that used to matter for a
    machine this file no longer touches."""
    assert not hasattr(capture, "poll_tolerating_one_blip")


@pytest.fixture
def live_daemon(scenario_daemon, built_worlds, monkeypatch):
    """cassini's own runtime, aimed at the isolated daemon and PROVEN to be there.

    box_stats(daemon.observer()) reaches the daemon through two calls — state.poll_with()
    (runtime.run_remote(), the /proc+disk probe folded together with the
    container listing) and state.system_df() (runtime.docker_cli(), a
    `docker system df`). worlds.use_scenario_daemon_for_stats() covers both:
    aim_cassini_at() for the docker_cli() half, and — because the /proc+disk
    probe only answers real numbers on Linux, which a developer's own
    machine need not be — `docker exec` into the (Linux) dind container
    itself for run_remote()'s half, in place of both the ssh hop and
    use_scenario_daemon_for_state's plain local shell. Depends on
    `built_worlds` so the daemon already carries real containers (and the
    alpine image that fixture pulls) before any poll below runs — the same
    ordering tests/test_scenario_status.py's own `local_state` fixture uses.
    """
    worlds.use_scenario_daemon_for_stats(monkeypatch, scenario_daemon)
    return scenario_daemon


@requires_daemon
def test_a_real_poll_returns_host_and_cache_facts(live_daemon):
    stats = box_stats(capabilities.observer())
    assert stats.host.cores > 0, f"cpus= was not read from the real /proc probe (error={stats.error!r})"
    assert stats.host.mem_total_gb > 0, f"MemTotal was not read from the real /proc probe (error={stats.error!r})"
    # cache is legitimately empty on a daemon with nothing built yet — not
    # asserted non-empty. What matters is that a real `docker system df`
    # reply parses into the same shape the fixture-based tests assume.
    assert isinstance(stats.cache, tuple)


@requires_daemon
def test_the_real_snapshot_survives_the_json_round_trip(live_daemon):
    """The seam TestTheJsonSnapshotIsAContract exercises with a fabricated
    BoxStats, proven once against what box_stats() actually returns."""
    import json

    payload = json.loads(as_json(box_stats(capabilities.observer())))
    assert set(payload) >= {"ts", "host", "disk", "cache"}


@requires_daemon
@pytest.mark.asyncio
async def test_the_running_app_refreshes_from_the_real_daemon(live_daemon):
    """The one gap the pure-function tests cannot close: that _refresh()
    itself (which test_stats_app.py never calls, driving _render() directly
    instead) actually reaches box_stats() and the widgets it feeds are real
    daemon output, not a fixture standing in for it."""
    from textual.widgets import DataTable

    from cassini.stats_app import StatsApp

    # The default interval, ticking for real. A poll that machine load slows
    # past it used to be cancelled by the next tick, so the worker awaited
    # below never completed (cassini-zih9). An interval of 3600 hid that by
    # keeping the timer from ever firing. Now a tick that lands mid-poll is
    # skipped, so this test runs with the timer the user gets.
    app = StatsApp(observer=capabilities.observer(), mutator=capabilities.mutator())
    async with app.run_test():
        # _refresh() now kicks off a background-thread worker (cassini-qay.34
        # — box_stats() is ~2s of blocking I/O and running it directly on
        # textual's event loop froze the whole app's input handling for
        # that long, every refresh) — await it rather than assume it has
        # already finished by the next line.
        await app._refresh().wait()
        table = app.query_one("#cache", DataTable)
        # Non-vacuous: `docker system df` always reports one row per
        # category (Images, Containers, Local Volumes, Build Cache), zeroed
        # or not, and built_worlds has already pulled alpine and built
        # several containers by the time this runs — an empty table here
        # would mean box_stats() silently returned nothing, not a
        # genuinely clean daemon.
        assert table.row_count > 0, (
            "the live app's cache table has no rows at all — box_stats() may have failed silently"
        )
