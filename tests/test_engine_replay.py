"""Replaying the Docker Engine API: the real CLI, recorded bytes, keys by request.

cassini-5zqh. tests/engine_replay.py serves a recording made against a real
dind daemon (tests/data/engine/slice-exits.json, `python tests/capture.py
--scenario slice-exits`) to the real `docker` binary, which cassini's own
`run_slice_supervised()` runs. These tests prove the mechanism holds the
promises the design makes of it: a replayed `docker run` hands back the exit
docker recorded, through the hijacked attach mitmproxy could not carry; a
question the recording does not hold fails by naming the scenario to
re-record; a recorded question the code stopped asking fails as a dropped
query; and a stamp cassini writes at request time does not change the key.
"""

from __future__ import annotations

import pytest

from cassini import slices
from tests import capabilities
from tests import engine_replay as er
from tests import engine_scenarios as sc


def _replay_slice(monkeypatch, tmp_path, case: str, **kw):
    config = tmp_path / "docker-config"
    config.mkdir(exist_ok=True)
    return er.replayed(monkeypatch, "slice-exits", case, subst={"<tmp>": str(tmp_path)}, config_dir=str(config), **kw)


def test_a_replayed_foreground_run_hands_back_the_exit_docker_recorded(monkeypatch, tmp_path):
    """The whole loop, end to end: cassini's argv, the real CLI's create,
    attach, wait and start, and the exit code the daemon reported, replayed."""
    with _replay_slice(monkeypatch, tmp_path, "exit-1") as replay, sc.slice_stand_ins("exit-1"):
        got = slices.run_slice_supervised(
            capabilities.observer(), capabilities.mutator(), **sc.slice_kwargs("exit-1", str(tmp_path))
        )

    assert got.returncode == 1, f"the replayed `docker run` did not carry docker's exit code: {got!r}"
    upgraded = [x for x in replay.served if x.status == 101]
    assert upgraded, "the run's attach was never replayed, so its output and exit were not either"


def test_a_question_the_recording_does_not_hold_names_the_scenario_to_rerecord(monkeypatch, tmp_path):
    """A changed query is not answered with an old reply: the slice asks for a
    container under another run id, and the replay refuses by name."""
    kwargs = sc.slice_kwargs("exit-0", str(tmp_path)) | {"run_id": "0000000000000000"}
    with pytest.raises(AssertionError, match="re-record scenario slice-exits"):
        with _replay_slice(monkeypatch, tmp_path, "exit-0"), sc.slice_stand_ins("exit-0"):
            slices.run_slice_supervised(capabilities.observer(), capabilities.mutator(), **kwargs)


def test_a_cli_that_negotiates_another_api_version_misses_rather_than_matching(monkeypatch, tmp_path):
    """The versioned path is part of the key, so a CLI or daemon upgrade that
    asks on another API version forces a re-record."""
    monkeypatch.setenv("DOCKER_API_VERSION", "1.50")
    with pytest.raises(AssertionError) as raised:
        with _replay_slice(monkeypatch, tmp_path, "exit-0"), sc.slice_stand_ins("exit-0"):
            slices.run_slice_supervised(
                capabilities.observer(), capabilities.mutator(), **sc.slice_kwargs("exit-0", str(tmp_path))
            )
    assert "/v1.50/" in str(raised.value), raised.value


def test_a_recorded_question_the_code_stopped_asking_fails_as_a_dropped_query(tmp_path):
    case = er.Scenario.load("slice-exits").cases["exit-0"]
    with er.replaying(case) as replay:
        pass
    with pytest.raises(AssertionError, match="DROPPED"):
        replay.check()


def test_a_stamp_written_at_request_time_does_not_change_the_key():
    """`cassini.expires-at` is stamped when the request is made, so a create
    can never be byte-identical to its recording. The key normalises the time
    and keeps the label, so dropping the label still misses."""
    then = b'{"Labels":{"cassini.expires-at":"2026-11-23T03:00:00.123456+00:00"}}'
    now = b'{"Labels":{"cassini.expires-at":"2026-11-24T09:41:07.654321+00:00"}}'
    dropped = b'{"Labels":{}}'
    target = "/v1.54/containers/create?name=x"
    assert er.request_key("POST", target, then) == er.request_key("POST", target, now)
    assert er.request_key("POST", target, then) != er.request_key("POST", target, dropped)


def test_the_query_order_does_not_change_the_key_and_the_version_does():
    body = b""
    assert er.request_key("GET", "/v1.54/containers/json?all=1&filters=x", body) == er.request_key(
        "GET", "/v1.54/containers/json?filters=x&all=1", body
    )
    assert er.request_key("GET", "/v1.54/containers/json?all=1", body) != er.request_key(
        "GET", "/v1.55/containers/json?all=1", body
    )


def test_env_order_the_cli_does_not_keep_does_not_change_the_key_but_command_order_does():
    """Found by the first drift check: the CLI sends the same `-e` flags in a
    different order from one `docker run` to the next (it merges them through a
    Go map). Order means nothing in `Env` and everything in `Cmd`."""
    target = "/v1.54/containers/create?name=x"
    one = b'{"Env":["HOME=/w","DATABASE_URL=x"],"Cmd":["sh","-c","exit 1"]}'
    other = b'{"Env":["DATABASE_URL=x","HOME=/w"],"Cmd":["sh","-c","exit 1"]}'
    reordered_cmd = b'{"Env":["HOME=/w","DATABASE_URL=x"],"Cmd":["-c","sh","exit 1"]}'
    assert er.request_key("POST", target, one) == er.request_key("POST", target, other)
    assert er.request_key("POST", target, one) != er.request_key("POST", target, reordered_cmd)


def test_bind_order_the_cli_does_not_keep_does_not_change_the_key():
    """Found recording the start-run scenario: the CLI gathers `-v` mounts
    through a map, so a supervisor's two binds arrive in either order."""
    target = "/v1.54/containers/create?name=x"
    one = b'{"HostConfig":{"Binds":["/s:/s","/srv:/srv"]},"Cmd":["true"]}'
    other = b'{"HostConfig":{"Binds":["/srv:/srv","/s:/s"]},"Cmd":["true"]}'
    assert er.request_key("POST", target, one) == er.request_key("POST", target, other)


def test_only_a_detached_runs_wait_is_optional():
    """A `docker run -d` sends its wait from a goroutine the CLI never joins,
    so a replay may or may not see it (er.detached_ids). An attached run
    reads its exit code from that same wait, so its wait stays demanded: a
    slice whose wait went missing must still fail as a dropped query."""
    detached = er.Scenario.load("start-run").cases["run"]
    assert er.detached_ids(detached.exchanges), "the start-run create was not recognised as detached"

    attached = er.Scenario.load("slice-exits").cases["exit-1"]
    assert er.detached_ids(attached.exchanges) == set(), (
        "an attached run's wait carries its exit code and must not be treated as optional"
    )


def test_a_block_that_should_ask_nothing_fails_when_it_asks(monkeypatch, tmp_path):
    """er.nothing_asked's negative control: one real `docker` call inside it,
    answered with the replay's own refusal, fails the block by naming it."""
    import subprocess

    with pytest.raises(AssertionError, match="should ask none"):
        with er.nothing_asked(monkeypatch, config_dir=str(tmp_path)):
            subprocess.run(["docker", "ps", "-q"], capture_output=True, check=False, timeout=30)
