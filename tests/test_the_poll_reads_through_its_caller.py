"""cassini-ry7g.6: the poll is a question an `Observer` answers, asked by whoever holds one.

The poll was a docker script, `state.POLL_CMD`, that `state.py` sent over
`runtime.run_remote()` itself, so any module could poll the box without being
handed anything, and the linter could not see the docker text at all
(docs/architecture/daemon-boundary.md). Now the script lives in `daemon.py`
behind `Observer.poll()`, and `state.list_runs()`, `is_live()`,
`run_work_still_live()` and `poll_with()` take the observer their caller was
handed.

Two kinds of test, per docs/architecture/test-strategy.md: the state functions
over an observer that replays a reply a real daemon sent
(tests/data/qay1_raw_poll.txt, recorded by tests/capture.py), and
`Observer.poll()` itself over the local-shell transport the scenario tests use,
aimed at an address nothing listens on, so no docker output is invented.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

from cassini import daemon, labels, runtime, state
from tests import capabilities

RECORDED = (Path(__file__).parent / "data" / "qay1_raw_poll.txt").read_text()

# Nothing listens here: the real docker CLI fails to connect, and the poll's
# own shell still prints its section markers (tests/test_one_status_derivation.py).
DEAD_DAEMON = "tcp://127.0.0.1:1"


class _Replaying(daemon.Observer):
    """An observer whose poll answers with bytes a real daemon sent, and which
    records every poll it was asked for. The prefix half is the caller's own
    shell output, not docker's, so it is answered with what was asked."""

    def __init__(self, reply: str) -> None:
        self.reply = reply
        self.asked: list[bool] = []

    def poll(self, *, include_host: bool = False, include_disk: bool = False) -> str:
        self.asked.append(include_host)
        if not include_host:
            return self.reply
        return f"host facts\n{daemon.POLL_SPLIT}\n{self.reply}"


@pytest.fixture
def no_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    """`state.py` may not reach the box itself: only the observer it holds may."""

    def refuse(*_a, **_k):  # noqa: ANN002, ANN003, ANN202
        raise AssertionError("state.py reached runtime.run_remote() itself instead of asking its observer")

    monkeypatch.setattr(runtime, "_run_remote", refuse)


class TestTheStatePollReadsThroughTheObserverItIsHanded:
    def test_list_runs_reads_the_poll_its_observer_answers(self, no_transport):
        observer = _Replaying(RECORDED)

        status = state.list_runs(observer)

        assert observer.asked == [False], "list_runs did not ask its observer for exactly one poll"
        expected = state.runs_from(RECORDED)
        assert status.container_census == expected.container_census
        assert sorted(status.runs) == sorted(expected.runs)
        assert status.reachable == expected.reachable

    def test_is_live_and_run_work_still_live_ask_the_observer_they_are_handed(self, no_transport):
        observer = _Replaying(RECORDED)

        state.is_live(observer, "sa-nothing-here")
        state.is_live(observer, "sa-nothing-here", kind=labels.Kind.RUN)
        state.run_work_still_live(observer, "sa-nothing-here")

        assert observer.asked == [False, False, False], (
            "a liveness question polled through something other than its observer"
        )

    def test_poll_with_returns_the_prefix_output_and_the_runs_from_one_answer(self, no_transport):
        observer = _Replaying(RECORDED)

        head, status = state.poll_with(observer)

        assert observer.asked == [True], "poll_with did not ask for one combined poll"
        assert head.strip() == "host facts"
        assert sorted(status.runs) == sorted(state.runs_from(RECORDED).runs)

    @pytest.mark.parametrize(
        "call",
        [
            lambda: state.list_runs(),  # type: ignore[call-arg]
            lambda: state.is_live("sa-abc"),  # type: ignore[call-arg]
            lambda: state.run_work_still_live("sa-abc"),  # type: ignore[call-arg]
            lambda: state.poll_with(),  # type: ignore[call-arg]
        ],
        ids=["list_runs", "is_live", "run_work_still_live", "poll_with"],
    )
    def test_without_an_observer_there_is_no_poll(self, no_transport, call):
        """No default observer: a caller that was handed nothing cannot poll."""
        with pytest.raises(TypeError):
            call()


@pytest.fixture
def local_shell(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.CompletedProcess]:
    """`runtime.run_remote`, the ssh hop, played by a local shell aimed at a
    dead daemon. Every call is kept, so a test can count round trips and read
    the command that was sent."""
    sent: list[subprocess.CompletedProcess] = []

    def local_run_remote(cmd, *, stream=False, check=True, text=True, input=None, **_kw):  # noqa: A002, ANN001, ANN003, ANN202
        assert check is False, "the poll must not raise on a box that answers badly; it reads the reply"
        env = dict(os.environ)
        env.pop("DOCKER_CONTEXT", None)
        env["DOCKER_HOST"] = DEAD_DAEMON
        done = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env, check=False)
        sent.append(done)
        return done

    monkeypatch.setattr(runtime, "_run_remote", local_run_remote)
    return sent


class TestObserverPollIsOneRoundTrip:
    def test_the_poll_is_one_command_and_its_reply_is_returned_verbatim(self, local_shell):
        reply = capabilities.observer().poll()

        assert len(local_shell) == 1, f"one poll took {len(local_shell)} round trips"
        assert reply == local_shell[0].stdout
        assert reply.startswith("count="), "the box no longer opens its reply with its container count"

    def test_a_prefix_rides_the_same_round_trip_ahead_of_the_poll(self, local_shell):
        plain = capabilities.observer().poll()
        combined = capabilities.observer().poll(include_host=True)

        assert len(local_shell) == 2, "the prefixed poll took more than one round trip"
        head, marker, rest = combined.partition(daemon.POLL_SPLIT)
        assert marker, "the combined reply carries no split marker"
        assert "cpus=" in head
        assert "---UNMANAGED---" in head
        assert rest.removeprefix("\n") == plain, "the poll half of a prefixed reply differs from a plain poll"
        sent_plain, sent_combined = (done.args[2] for done in local_shell)
        assert sent_combined.endswith(sent_plain), "the prefixed command does not end with the same poll script"
