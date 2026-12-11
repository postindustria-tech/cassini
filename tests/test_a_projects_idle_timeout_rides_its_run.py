"""A project's idle timeout is its profile's, and its full run carries it to the machine (cassini-2i57.62).

The owner's decision of 2026-11-25: how long a fleet machine may stay idle
after a project's run is the project's call, in its cassini profile
(`idle_timeout_minutes` in `[tool.cassini]`, of `.cassini.toml`,
`pyproject.toml`, or a profile cassini ships), not only the fleet pool's.
The fleet's controller has no profile, so the value travels with the run:
`cassini run` stamps it on the run's supervisor, and the controller reads it
there in its own look of the machine (tests/test_fleet_idle_paid_hour.py
takes it from there). A project that sets none leaves its pool's timeout.

    a profile that sets it?                          read, in whole minutes
    one that sets something else?                    refused, naming the key
    one longer than the supervisor that carries it?  refused: it is reaped after 60 minutes
    one that says nothing?                           None: the pool decides
    salesagent's shipped profile?                    30
    `cassini run`?                                   launches with the profile's value
    the supervisor it launches?                      labelled with it, and its poll reads it back
    a label past that cap, or of thousands of digits? says nothing; no reader breaks on it
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from cassini import labels, lifecycle, main, model, profile, reaper
from cassini import launch as launch_mod
from cassini.fleet import policy
from tests.fleet_world import IDLE, busy, server

# `world` is test_fleet_routing's fixture: a real `cassini run` against a
# fleet world, its box seams faked.
from tests.test_fleet_routing import PERMANENT, SPOT_POOL, world  # noqa: F401

_BASE = '[tool.cassini]\ncompose_file = "docker-compose.yml"\nservice = "tests"\n'


def _profile_of(tmp_path, monkeypatch, extra: str) -> profile.Profile | None:
    """The profile `.cassini.toml` holding `extra` gives the repo at `tmp_path`."""
    monkeypatch.delenv(profile.ENV_VAR, raising=False)
    (tmp_path / profile.LOCAL_NAME).write_text(_BASE + extra)
    return profile.load(str(tmp_path))


def test_a_profile_sets_its_projects_idle_timeout_in_whole_minutes(tmp_path, monkeypatch):
    found = _profile_of(tmp_path, monkeypatch, "idle_timeout_minutes = 45\n")
    assert found is not None and found.idle_timeout_minutes == 45


def test_a_profile_that_says_nothing_leaves_it_to_the_pool(tmp_path, monkeypatch):
    found = _profile_of(tmp_path, monkeypatch, "")
    assert found is not None and found.idle_timeout_minutes is None


@pytest.mark.parametrize("value", ["0", "-5", "30.5", '"30"', "true"])
def test_a_profile_that_sets_anything_but_a_positive_whole_number_is_refused(tmp_path, monkeypatch, value):
    with pytest.raises(profile.ProfileError, match=r"idle_timeout_minutes=.*positive whole number of minutes"):
        _profile_of(tmp_path, monkeypatch, f"idle_timeout_minutes = {value}\n")


def test_a_profile_may_set_up_to_the_hour_its_supervisor_is_kept(tmp_path, monkeypatch):
    found = _profile_of(tmp_path, monkeypatch, "idle_timeout_minutes = 60\n")
    assert found is not None and found.idle_timeout_minutes == 60


@pytest.mark.parametrize("value", ["61", "1000000000000000000000"])
def test_a_profile_longer_than_its_supervisor_is_kept_is_refused_saying_why(tmp_path, monkeypatch, value):
    """The run's supervisor carries the timeout to the fleet, and the reaper
    removes it an hour after the run ends: a longer timeout could not hold."""
    with pytest.raises(profile.ProfileError) as refused:
        _profile_of(tmp_path, monkeypatch, f"idle_timeout_minutes = {value}\n")
    said = str(refused.value)
    assert f"idle_timeout_minutes={value}" in said, said
    assert "more than 60" in said and "reaped" in said and "cassini-2i57.66" in said, said


def test_the_cap_is_the_reapers_hour_wherever_it_is_read():
    """The profile reads reaper.CORPSE_TTL; labels.py and the fleet's policy
    cannot import the reaper, so each holds the cap, and this holds all three
    to it."""
    assert reaper.CORPSE_TTL == timedelta(minutes=labels.IDLE_TIMEOUT_MAX_MINUTES)
    assert reaper.CORPSE_TTL == timedelta(seconds=policy.CARRIED_IDLE_TIMEOUT_MAX_S)


def test_salesagents_shipped_profile_sets_30_minutes():
    (salesagent,) = [p for p in profile.shipped() if p.name == "salesagent"]
    assert salesagent.idle_timeout_minutes == 30


def test_cassini_run_launches_with_its_profiles_idle_timeout(world):  # noqa: F811
    launched: list[int | None] = []

    def start_run(*a, **k):
        launched.append(k["idle_timeout_minutes"])
        return "sa-sup"

    world.monkeypatch.setattr(launch_mod, "start_run", start_run)
    world.monkeypatch.setattr(
        main.profile,
        "load",
        lambda root: profile.Profile(
            compose_file="docker-compose.yml",
            service="tests",
            run_command=("true",),
            mem_gb=65.0,
            idle_timeout_minutes=45,
        ),
    )
    spot = server("i-0abc0001", "spot-1", pool="spot", provider="aws")
    world.placed_run(
        PERMANENT + SPOT_POOL, {"worker-a-vm": busy(3), "worker-vm": busy(1), "fleet-spot-1": IDLE}, [spot]
    )
    assert launched == [45]


def test_the_supervisor_carries_it_and_its_poll_reads_it_back(monkeypatch):
    monkeypatch.setattr(lifecycle, "runtime_docker_socket", lambda: "/var/run/docker.sock")
    spec = lifecycle.supervisor_spec(
        wid="sa-abc",
        worktree="salesagent-1210",
        branch="main",
        run_id="r" * 32,
        base=model.RUN_ROOT,
        workdir=f"{model.RUN_ROOT}/sa-abc",
        suites=(),
        command=["./run_all_tests.sh"],
        max_parallel=1,
        forward={},
        kind=labels.Kind.RUN,
        box=None,
        required_services=(),
        provisioning_services=(),
        daemon_name="the-verified-daemon",
        image="sha256:" + "a" * 64,
        machine_max_runs=1,
        idle_timeout_minutes=45,
    )
    assert spec.labels[labels.IDLE_TIMEOUT] == "45"
    assert labels.parse(spec.labels).idle_timeout_minutes == 45


@pytest.mark.parametrize(
    "raw", ["", "0", "-1", "45m", "4.5", "٤٥", "61", "0045", pytest.param("9" * 5000, id="5000-digits")]
)
def test_a_label_that_is_not_a_whole_number_of_minutes_up_to_the_hour_says_nothing(raw):
    """Past the cap, or longer than its digits, a label says nothing, and
    none of its thousands of digits reaches int(): top, status and the
    reaper all parse it."""
    assert labels.parse({labels.IDLE_TIMEOUT: raw}).idle_timeout_minutes is None


def test_nothing_stamps_a_label_past_the_cap():
    with pytest.raises(ValueError, match="positive whole number of minutes up to 60"):
        labels.build(role=labels.Role.SUPERVISOR, wid="sa-abc", worktree="w", run_id="r" * 32, idle_timeout_minutes=61)


def test_a_resource_that_outlives_its_run_never_carries_it():
    with pytest.raises(ValueError, match="outlives any single run"):
        labels.build(role=labels.Role.SIDECAR, wid="sa-abc", worktree="w", idle_timeout_minutes=45)
