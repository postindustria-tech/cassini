"""cassini-7d5r.1: the subscriber writes the format the report reads, and keeps running.

The subscriber runs on a box for days beside normal operation, so what it must
prove here is that its log is the one the report scores (one owner of the
format), that its poll side is cassini's own poll and not a copy of it, that it
stays inside a size bound, that it refuses to compare one box's events with
another box's poll, and that a daemon that is not there ends neither the
subscriber nor its retries.

No test reaches a box. The poll side replays tests/data/qay1_raw_poll.txt, a
reply a real daemon sent (recorded by tests/capture.py), through the observer
`state.list_runs()` is handed, as tests/test_the_poll_reads_through_its_caller.py
does. The events side runs the real docker CLI aimed at an address nothing
listens on, so no docker output is invented; the one stand-in process is a
`sleep` that prints nothing, which plays a stream that stays connected and then
ends.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import threading
import time
from pathlib import Path

from cassini import daemon, state
from scripts.events_spike import report, subscriber

DATA = Path(__file__).parent / "data"
RECORDED = (DATA / "qay1_raw_poll.txt").read_text()
RECORDED_IDS = json.loads((DATA / "qay1_raw_poll.ids.json").read_text())
UNIT = Path(subscriber.__file__).with_name("cassini-events-spike.service")
DEAD_DAEMON = "tcp://127.0.0.1:0"


class _Replaying(daemon.Observer):
    """An observer whose poll answers with bytes a real daemon sent."""

    def __init__(self, reply: str) -> None:
        self.reply = reply

    def poll(self, prefix: str = "") -> str:
        return self.reply


def _records(base: Path) -> list[dict]:
    return report.read(subscriber.log_files(base)).records


class TestThePollSideIsCassinisOwnPoll:
    def test_a_poll_record_is_what_list_runs_saw_and_the_report_reads_it_back(self, tmp_path: Path):
        base = tmp_path / "spike.jsonl"
        writer = subscriber.LogWriter(base, max_bytes=10**6, keep=2)

        writer.write(subscriber.POLL, **subscriber.poll_once(_Replaying(RECORDED)))
        writer.close()

        polls = report.analyse(report.read(subscriber.log_files(base))).polls
        assert len(polls) == 1
        poll = polls[0]
        assert poll.status == "complete"
        expected = state.runs_from(RECORDED)
        assert poll.census == expected.container_census == 5
        seen = {o.short_id for run in expected.runs.values() for o in run.containers}
        assert set(poll.rows) == seen == {RECORDED_IDS["built"], RECORDED_IDS["not_built"]}
        assert all(r.running for r in poll.rows.values())
        assert all(r.started_ns is not None for r in poll.rows.values())

    def test_the_reports_view_of_a_container_is_the_polls_view(self):
        """The report scopes events by cassini's attribution rule; on the real
        recording it must keep exactly the containers state._group kept: the
        two supervisors in, the three compose decoys under /tmp out."""
        everything = state._parse(RECORDED).observations
        kept = {o.short_id for run in state.runs_from(RECORDED).runs.values() for o in run.containers}

        verdicts = {o.short_id: report.in_cassini_view(dict(o.attrs["Config"]["Labels"])) for o in everything}

        assert {cid for cid, inside in verdicts.items() if inside} == kept
        assert {cid for cid, inside in verdicts.items() if not inside} == set(RECORDED_IDS["decoys"].split(","))

    def test_a_poll_that_got_no_reply_is_a_failure_not_an_empty_box(self, tmp_path: Path):
        base = tmp_path / "spike.jsonl"
        writer = subscriber.LogWriter(base, max_bytes=10**6, keep=2)

        writer.write(subscriber.POLL, **subscriber.poll_once(_Replaying("")))
        writer.close()

        [record] = _records(base)
        assert "box unreachable" in record["error"]
        [poll] = report.analyse(report.read(subscriber.log_files(base))).polls
        assert poll.status == "failed"
        assert poll.rows == {}

    def test_a_poll_that_does_not_return_is_recorded_and_the_next_tick_skips(self, tmp_path: Path):
        release = threading.Event()

        class _Hanging(daemon.Observer):
            def poll(self, prefix: str = "") -> str:
                release.wait(10)
                return RECORDED

        base = tmp_path / "spike.jsonl"
        writer = subscriber.LogWriter(base, max_bytes=10**6, keep=2)
        poller = subscriber.Poller(_Hanging(), writer, interval=60, timeout=0.2, stop=threading.Event())

        poller.tick()
        poller.tick()
        release.set()
        deadline = time.monotonic() + 10
        while len(_records(base)) < 3 and time.monotonic() < deadline:
            time.sleep(0.05)
        writer.close()

        kinds = [
            (r.get("timed_out", False), r.get("skipped", False), r.get("abandoned", False)) for r in _records(base)
        ]
        assert kinds == [(True, False, False), (False, True, False), (False, False, True)]
        analysis = report.analyse(report.read(subscriber.log_files(base)))
        assert [p.status for p in analysis.polls] == ["timed_out"]


class TestTheLogIsBounded:
    def test_rotation_keeps_at_most_keep_plus_one_files_each_within_the_bound(self, tmp_path: Path):
        base = tmp_path / "spike.jsonl"
        writer = subscriber.LogWriter(base, max_bytes=2_000, keep=2)

        for n in range(300):
            writer.write(subscriber.EVENT, at_ns=n, seq=n, event={"pad": "x" * 40})
        writer.close()

        files = subscriber.log_files(base)
        assert [f.name for f in files] == ["spike.jsonl.2", "spike.jsonl.1", "spike.jsonl"]
        assert all(f.stat().st_size <= 2_000 for f in files)
        seqs = [r["seq"] for r in _records(base)]
        assert seqs == sorted(seqs) and seqs[-1] == 299, "the newest records are kept, oldest first"
        assert seqs[0] > 0, "the oldest records rotated away"

    def test_a_restarted_writer_starts_a_new_line_after_a_torn_one(self, tmp_path: Path):
        base = tmp_path / "spike.jsonl"
        base.write_text('{"t": "poll", "at_')

        writer = subscriber.LogWriter(base, max_bytes=10**6, keep=2)
        writer.write(subscriber.HELLO, at_ns=1, format=subscriber.FORMAT)
        writer.close()

        log = report.read(subscriber.log_files(base))
        assert log.torn_lines == 1
        assert [r["t"] for r in log.records] == [subscriber.HELLO]


class TestEventsAreKeptVerbatim:
    def test_a_docker_line_is_stored_whole_and_a_replay_is_marked(self):
        payload = {
            "Type": "container",
            "Action": "die",
            "Actor": {"ID": "a" * 64, "Attributes": {"cassini.role": "supervisor", "exitCode": "1"}},
            "scope": "local",
            "time": 1_796_000_100,
            "timeNano": 1_796_000_100_000_000_123,
        }
        line = json.dumps(payload) + "\n"

        live = subscriber.event_record(line, spawned_ns=1_796_000_000_000_000_000)
        replayed = subscriber.event_record(line, spawned_ns=1_796_000_200_000_000_000)

        assert live == (subscriber.EVENT, {"event": payload, "replayed": False})
        assert replayed == (subscriber.EVENT, {"event": payload, "replayed": True})

    def test_a_line_that_is_not_json_is_kept_as_unparsed(self):
        kind, fields = subscriber.event_record("unexpected EOF\n", spawned_ns=0)

        assert kind == subscriber.UNPARSED
        assert fields == {"raw": "unexpected EOF"}

    def test_the_filter_asks_for_every_container_and_network_not_a_label(self):
        argv = subscriber.events_argv(1_796_000_000_000_000_001)

        assert argv[:4] == ["docker", "events", "--since", "1796000000.000000001"]
        filters = [argv[i + 1] for i, a in enumerate(argv) if a == "--filter"]
        assert "type=container" in filters and "type=network" in filters
        assert {f"event={a}" for a in ("start", "die", "destroy", "create", "connect", "disconnect")} <= set(filters)
        assert not [f for f in filters if f.startswith("label=")], (
            "a label filter drops compose containers and networks"
        )
        assert argv[argv.index("--format") + 1] == "{{json .}}"

    def test_a_restarted_subscriber_resumes_from_the_last_event_it_wrote(self, tmp_path: Path):
        base = tmp_path / "spike.jsonl"
        writer = subscriber.LogWriter(base, max_bytes=10**6, keep=2)
        writer.write(subscriber.EVENT, at_ns=10, event={"timeNano": 1_796_000_000_000_000_007}, replayed=False)
        writer.write(subscriber.POLL, at_ns=20, t_start_ns=11, t_end_ns=20, error="x")
        writer.close()

        assert subscriber.last_event_ns(base) == 1_796_000_000_000_000_007
        assert subscriber.last_event_ns(tmp_path / "nothing.jsonl") is None


class TestTheStreamSurvivesTheDaemon:
    def test_a_daemon_that_is_not_there_is_written_once_and_retried(self, tmp_path: Path, no_daemon):
        base = tmp_path / "spike.jsonl"
        writer = subscriber.LogWriter(base, max_bytes=10**6, keep=2)
        stop = threading.Event()
        env = {**os.environ, "DOCKER_HOST": DEAD_DAEMON}
        env.pop("DOCKER_CONTEXT", None)
        # The confirmation window is far longer than a refused connect can take,
        # so a loaded machine cannot read a CLI slow to fail as a stream that connected.
        stream = subscriber.EventStream(
            writer,
            since_ns=time.time_ns(),
            stop=stop,
            env=lambda: env,
            confirm_after=60,
            retry_delay=lambda failures: 0.02,
        )

        runner = threading.Thread(target=stream.run)
        runner.start()
        deadline = time.monotonic() + 20
        while stream.attempts < 3 and time.monotonic() < deadline:
            time.sleep(0.02)
        stop.set()
        runner.join(10)
        writer.close()

        assert not runner.is_alive(), "the stream did not stop when asked"
        assert stream.attempts >= 3, "the stream gave up instead of retrying"
        records = _records(base)
        assert [r["t"] for r in records] == [subscriber.STREAM_CLOSED], records
        assert records[0]["connected"] is False
        assert records[0]["rc"] != 0
        assert "127.0.0.1:0" in records[0]["stderr"]

    def test_a_stream_that_ends_after_connecting_is_reopened_and_its_gap_is_a_stream_drop(self, tmp_path: Path):
        base = tmp_path / "spike.jsonl"
        writer = subscriber.LogWriter(base, max_bytes=10**6, keep=2)
        stop = threading.Event()
        identity = {"pid": 4242, "start_ns": 1}
        stream = subscriber.EventStream(
            writer,
            since_ns=time.time_ns(),
            stop=stop,
            argv_for=lambda since: [sys.executable, "-c", "import time; time.sleep(0.4)"],
            env=lambda: dict(os.environ),
            confirm_after=0.1,
            retry_delay=lambda failures: 0.02,
            identity=lambda: identity,
        )

        assert stream.attempt() is True
        assert stream.attempt() is True
        writer.close()

        kinds = [r["t"] for r in _records(base)]
        assert kinds == [
            subscriber.STREAM_OPEN,
            subscriber.STREAM_CLOSED,
            subscriber.STREAM_OPEN,
            subscriber.STREAM_CLOSED,
        ]
        analysis = report.analyse(report.read(subscriber.log_files(base))).as_dict()
        assert analysis["gaps"]["count"] == 1
        assert analysis["gaps"]["stream_drop"]["count"] == 1


class TestTheDaemonsIdentity:
    def test_the_rootless_dockerd_is_found_by_its_owner_and_name(self, tmp_path: Path):
        proc = tmp_path / "proc"
        (proc / "stat").parent.mkdir(parents=True)
        (proc / "stat").write_text("cpu 1 2 3\nbtime 1796000000\n")
        for pid, comm in ((10, "rootlesskit"), (11, "dockerd"), (12, "containerd")):
            d = proc / str(pid)
            d.mkdir()
            (d / "comm").write_text(f"{comm}\n")
            fields = ["S"] + ["0"] * 18 + ["500"]  # field 22 (starttime) is the 20th after "(comm)"
            (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")

        found = subscriber.dockerd_identity(proc, uid=os.getuid())

        assert found["pid"] == 11
        assert found["start_ns"] == (1_796_000_000 * 10**9) + 500 * 10**9 // os.sysconf("SC_CLK_TCK")

    def test_no_proc_says_unknown_rather_than_guessing(self, tmp_path: Path):
        assert subscriber.dockerd_identity(tmp_path / "absent") == {"pid": None, "start_ns": None}


class TestItRunsOnlyWhereItCanCompare:
    def test_it_refuses_to_start_off_the_box(self, tmp_path: Path, monkeypatch, capsys):
        monkeypatch.setenv("CASSINI_LOCAL", "0")

        code = subscriber.main(["--log", str(tmp_path / "spike.jsonl")])

        assert code == subscriber.REFUSED
        assert "CASSINI_LOCAL=1" in capsys.readouterr().err
        assert not (tmp_path / "spike.jsonl").exists(), "a refused start wrote a log"

    def test_the_unit_runs_it_on_the_box_and_does_not_restart_a_refusal(self):
        unit = UNIT.read_text()
        settings = [line.split("=", 1) for line in unit.splitlines() if "=" in line and not line.startswith("#")]
        env = dict(v.split("=", 1) for k, v in settings if k == "Environment")
        [exec_start] = [v for k, v in settings if k == "ExecStart"]

        assert env["CASSINI_LOCAL"] == "1"
        assert env["DOCKER_HOST"].startswith("unix://")
        assert ("RestartPreventExitStatus", str(subscriber.REFUSED)) in [tuple(s) for s in settings]
        argv = shlex.split(exec_start)
        script = next(i for i, a in enumerate(argv) if a.endswith("subscriber.py"))
        subscriber.parse_args(argv[script + 1 :])
