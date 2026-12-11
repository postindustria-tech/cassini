"""cassini-7d5r.1: the report turns the spike's log into the verdict's numbers.

The bead asks four questions, and the report answers each with a count:

  Q1  start/die/destroy transitions events saw that the next poll did not
      report, or reported late;
  Q2  polls that came back incomplete while events had the full picture;
  Q3  supervisor exits that went unwitnessed until the next status call;
  Q4  the lag between a die event and the poll that noticed it.

docs/architecture/runtime-state.md adds the rest: the count separates gaps a
daemon restart caused (cassini-tjzo), which neither side can see.

These are logic tests (docs/architecture/test-strategy.md): the report takes a
log and returns numbers, with no daemon. The log below is written by the
subscriber's own `LogWriter` and `event_record`, so it is the format the
subscriber writes. Its event payloads follow moby's `events.Message` at
docker-v29.7.2 (commit 6a43e3d5afddf4111da0f864bbc7cae5d7e95001), the boxes'
daemon version, `api/types/events/events.go`:

    type Message struct {
        Type   Type
        Action Action
        Actor  Actor
        Scope string `json:"scope,omitempty"`
        Time     int64 `json:"time,omitempty"`
        TimeNano int64 `json:"timeNano,omitempty"`
    }

and container events carry the container's labels as `Actor.Attributes`
(`daemon/events.go`: `maps.Copy(attributes, container.Config.Labels)`). No
recorded docker events exist in this repository yet, so the shape is the one
claim these tests take from the source rather than from a recording; the
report counts every event record that lacks it, so a real log that differs
says so on the report's first line.

## The world, in seconds after T0, and what each line must produce

Subscriber 1 (dockerd pid 1111), stream open at 1:

    5    sup1 start                    -> Q1 next poll (P10)
    10   P10 complete: sup1, pg1, wk1  (pg1 and wk1 predate the subscriber)
    11-16 sl1 create/start/die/destroy, between two polls
                                       -> start never, die never, destroy next (P70)
    12,16 a network connect/disconnect -> recorded, not scored
    13   docker printed a line that is not JSON      -> unparsed 1
    14   an event with no timeNano                    -> malformed 1
    20   tst1 (compose, /srv/sa-runs) start           -> next (P70)
    30,35 foreign (compose, /tmp) start, die          -> outside cassini's view
    70   P70 complete, daemon clock 0.25 s ahead of the wall clock
    125  sup1 die                      -> next (P130), Q3 and Q4 lag 7 s
    130  P130 complete
    140  sl2 start                     -> never: P190 failed, the destroy came first
    190  P190 failed                   -> Q2, stream unbroken, events held 5 (sl2 too)
    200  tst1 die                      -> P250 lacks it, P310 shows it: late, lag 112 s
    210  sl2 die                       -> never
    220  sl2 destroy                   -> P250 is incomplete, so its missing row is not
                                          a witness; P310 is: late
    250  P250 incomplete: sup1 only    -> Q2, stream unbroken, events held 3
    310  P310 complete
    370  P370 complete: gone1 appears with no event -> reverse, unbroken
    400  tst1 destroy                  -> next (P430)
    430  P430 complete
    460-470 the stream drops and reconnects -> gap: stream drop, 10 s
    490  P490: gone1 gone, no destroy -> reverse, stream drop
         pg1 restarted at 480, no start event -> reverse, stream drop
    550  P550: wk1 exited, no die event -> reverse, unbroken
    600-640 the stream drops, reconnecting fails 5 times, dockerd pid 2222
                                       -> gap: daemon restart, 40 s
    610  P610 failed                   -> Q2, stream broken
    670  P670: pg1 and wk1 gone, no destroy -> reverse, daemon restart x2
    730  P730 complete; then the process dies mid-write -> torn 1

Subscriber 2 (same dockerd), hello at 800, stream open at 801
                                       -> gap: subscriber down, 732-801, 69 s
    801  the replay re-sends tst1's destroy -> duplicate 1
    850  P850: sup2 appears with no event -> reverse, subscriber down
    900  sup2 die                      -> next (P910), Q3 and Q4 lag 12 s
    920-930 sup3 start/die/destroy     -> start never, die never (Q3 never)
    970  P970 times out at 990         -> Q2, stream unbroken, events held 2;
                                          destroy of sup3 is late (P1090), 162 s
    1000 sup4 start                    -> next (P1090)
    1010 rs1 (compose, restarts) start -> next (P1090 shows a start since)
    1020 rs1 die                       -> never: its restart came before any poll
    1025 rs1 start                     -> next
    1030 the next tick is skipped (P970 still running): not a poll
    1040 P970's abandoned answer arrives: ignored
    1040 rs1 die                       -> next (P1090), Q4 lag 52 s
    1090 P1090 complete
    1100 sup5 start                    -> no usable poll after it: not yet scorable
    1110 the stream drops; reconnecting fails, and the log ends at 1152
                                       -> gap: daemon restart, 42 s
    1150 P1150 failed                  -> Q2, stream broken

The log is split over three rotated files: P250 ends the oldest, P910 the
middle one.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from scripts.events_spike import report, subscriber

T0 = 1_796_000_000


def ns(s: float) -> int:
    return T0 * 10**9 + round(s * 10**9)


def stamp(s: float) -> str:
    """The way the subscriber writes a container's time: `datetime.isoformat()`."""
    return datetime.fromtimestamp(T0 + s, tz=timezone.utc).isoformat()


def daemon_time(s: float) -> str:
    """The way `docker info` writes SystemTime."""
    return datetime.fromtimestamp(T0 + s, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f000Z")


def cid(name: str) -> str:
    return hashlib.sha256(name.encode()).hexdigest()


def supervisor(run_id: str) -> dict[str, str]:
    return {
        "cassini.owner": "cassini",
        "cassini.role": "supervisor",
        "cassini.wid": "sa-aaa",
        "cassini.kind": "run",
        "cassini.run-id": run_id,
    }


def compose(workdir: str, service: str) -> dict[str, str]:
    return {
        "com.docker.compose.project": "p",
        "com.docker.compose.project.working_dir": workdir,
        "com.docker.compose.service": service,
    }


LABELS = {
    "sup1": supervisor("r1"),
    "sup2": supervisor("r2"),
    "sup3": supervisor("r3"),
    "sup4": supervisor("r4"),
    "sup5": supervisor("r5"),
    "sl1": {"cassini.owner": "cassini", "cassini.role": "slice", "cassini.wid": "sa-aaa", "cassini.run-id": "s1"},
    "sl2": {"cassini.owner": "cassini", "cassini.role": "slice", "cassini.wid": "sa-aaa", "cassini.run-id": "s2"},
    "tst1": compose("/srv/sa-runs/sa-aaa", "tests"),
    "rs1": compose("/srv/sa-runs/sa-aaa", "proxy"),
    "foreign": compose("/tmp/other", "web"),
}


class World:
    """Writes the scenario through the subscriber's own writer and event path."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.writer = subscriber.LogWriter(base, max_bytes=10**9, keep=5)
        self.spawned = 0

    def hello(self, s: float, pid: int) -> None:
        self.writer.write(subscriber.HELLO, at_ns=ns(s), format=subscriber.FORMAT, pid=pid)

    def opened(self, s: float, *, dockerd: int, failed: int = 0, failing_since: float | None = None) -> None:
        self.spawned = ns(s)
        self.writer.write(
            subscriber.STREAM_OPEN,
            at_ns=ns(s),
            spawned_ns=ns(s),
            since_ns=ns(min(s, 400)),
            pid=4000 + int(s),
            dockerd={"pid": dockerd, "start_ns": ns(-5000 if dockerd == 1111 else 630)},
            failed_attempts=failed,
            failing_since_ns=None if failing_since is None else ns(failing_since),
        )

    def closed(self, s: float, *, connected: bool = True) -> None:
        self.writer.write(subscriber.STREAM_CLOSED, at_ns=ns(s), rc=1, stderr="", events=0, connected=connected)

    def line(self, s: float, text: str) -> None:
        kind, fields = subscriber.event_record(text, spawned_ns=self.spawned)
        self.writer.write(kind, at_ns=ns(s), recv_ns=ns(s), **fields)

    def event(self, s: float, name: str, action: str, *, at: float | None = None) -> None:
        attrs = {**LABELS[name], "name": name, "image": "img"}
        payload = {
            "Type": "container",
            "Action": action,
            "Actor": {"ID": cid(name), "Attributes": attrs},
            "scope": "local",
            "time": T0 + int(s),
            "timeNano": ns(s),
        }
        self.line(s if at is None else at, json.dumps(payload))

    def network(self, s: float, action: str, container: str) -> None:
        payload = {
            "Type": "network",
            "Action": action,
            "Actor": {"ID": cid("sa-aaa-net"), "Attributes": {"container": cid(container), "name": "sa-aaa-net"}},
            "scope": "local",
            "time": T0 + int(s),
            "timeNano": ns(s),
        }
        self.line(s, json.dumps(payload))

    def poll(self, s: float, rows: list[dict], *, complete: str = "yes", census: int | None = None, skew: float = 0):
        self.writer.write(
            subscriber.POLL,
            at_ns=ns(s + 2),
            t_start_ns=ns(s),
            t_end_ns=ns(s + 2),
            observed_at=daemon_time(s + 2 + skew),
            reachable="yes",
            complete=complete,
            census=len(rows) if census is None else census,
            containers=rows,
        )

    def failed_poll(self, s: float, error: str) -> None:
        self.writer.write(subscriber.POLL, at_ns=ns(s + 2), t_start_ns=ns(s), t_end_ns=ns(s + 2), error=error)

    def write(self, kind: str, s: float, **fields) -> None:
        self.writer.write(kind, at_ns=ns(s), **fields)


def row(name: str, *, started: float, finished: float | None = None, code: int | None = None) -> dict:
    labels = LABELS.get(name, {})
    return {
        "id": cid(name)[:12],
        "run": f"sa-aaa:{labels.get('cassini.run-id', 'x')}",
        "running": finished is None,
        "started_at": stamp(started),
        "finished_at": None if finished is None else stamp(finished),
        "exit_code": code,
        "role": labels.get("cassini.role"),
        "wid": "sa-aaa",
        "run_id": labels.get("cassini.run-id"),
        "kind": None,
        "service": labels.get("com.docker.compose.service"),
    }


def build(base: Path) -> None:
    w = World(base)
    sup1 = row("sup1", started=5)
    sup1_done = row("sup1", started=5, finished=125, code=0)
    pg1 = row("pg1", started=-100)
    wk1 = row("wk1", started=-90)

    w.hello(0, pid=501)
    w.opened(1, dockerd=1111)
    w.event(5, "sup1", "start")
    w.poll(10, [sup1, pg1, wk1])
    w.event(11, "sl1", "create")
    w.event(12, "sl1", "start")
    w.network(12, "connect", "sl1")
    w.line(13, "unexpected EOF")
    w.line(14, json.dumps({"Type": "container", "Action": "start", "Actor": {"ID": cid("x"), "Attributes": {}}}))
    w.event(15, "sl1", "die")
    w.network(16, "disconnect", "sl1")
    w.event(16, "sl1", "destroy")
    w.event(20, "tst1", "start")
    w.event(30, "foreign", "start")
    w.event(35, "foreign", "die")
    w.poll(70, [sup1, pg1, wk1, row("tst1", started=20)], skew=0.25)
    w.event(125, "sup1", "die")
    w.poll(130, [sup1_done, pg1, wk1, row("tst1", started=20)])
    w.event(140, "sl2", "start")
    w.failed_poll(190, "RuntimeError: empty probe reply — box unreachable or daemon down")
    w.event(200, "tst1", "die")
    w.event(210, "sl2", "die")
    w.event(220, "sl2", "destroy")
    w.poll(250, [sup1_done], complete="no", census=4)
    w.writer.rotate()

    tst1_done = row("tst1", started=20, finished=200, code=1)
    w.poll(310, [sup1_done, pg1, wk1, tst1_done])
    w.poll(370, [sup1_done, pg1, wk1, tst1_done, row("gone1", started=340)])
    w.event(400, "tst1", "destroy")
    w.poll(430, [sup1_done, pg1, wk1, row("gone1", started=340)])
    w.closed(460)
    w.opened(470, dockerd=1111)
    pg1_again = row("pg1", started=480)
    w.poll(490, [sup1_done, pg1_again, wk1])
    w.poll(550, [sup1_done, pg1_again, row("wk1", started=-90, finished=530, code=137)])
    w.closed(600)
    w.closed(602, connected=False)
    w.failed_poll(610, "DaemonRefused: no answer arrived")
    w.opened(640, dockerd=2222, failed=5, failing_since=602)
    w.poll(670, [sup1_done])
    w.poll(730, [sup1_done])
    w.writer.close()
    with base.open("a") as torn:
        torn.write('{"t": "poll", "at_')

    w.writer = subscriber.LogWriter(base, max_bytes=10**9, keep=5)
    w.hello(800, pid=777)
    w.opened(801, dockerd=2222)
    w.event(400, "tst1", "destroy", at=801)
    w.poll(850, [sup1_done, row("sup2", started=770)])
    w.event(900, "sup2", "die")
    sup2_done = row("sup2", started=770, finished=900, code=0)
    w.poll(910, [sup1_done, sup2_done])
    w.writer.rotate()

    w.event(920, "sup3", "start")
    w.event(925, "sup3", "die")
    w.event(930, "sup3", "destroy")
    w.write(subscriber.POLL, 990, t_start_ns=ns(970), t_end_ns=ns(990), timed_out=True, error="no answer within 20s")
    w.event(1000, "sup4", "start")
    w.event(1010, "rs1", "start")
    w.event(1020, "rs1", "die")
    w.event(1025, "rs1", "start")
    w.write(subscriber.POLL, 1030, t_start_ns=ns(1030), t_end_ns=ns(1030), skipped=True, error="skipped")
    w.write(
        subscriber.POLL,
        1040,
        t_start_ns=ns(970),
        t_end_ns=ns(1040),
        abandoned=True,
        observed_at=daemon_time(1040),
        reachable="yes",
        complete="yes",
        census=1,
        containers=[sup1_done],
    )
    w.event(1040, "rs1", "die")
    w.poll(1090, [sup1_done, sup2_done, row("sup4", started=1000), row("rs1", started=1025, finished=1040, code=0)])
    w.event(1100, "sup5", "start")
    w.closed(1110)
    w.closed(1112, connected=False)
    w.failed_poll(1150, "DaemonRefused: no answer arrived")
    w.writer.close()


@pytest.fixture
def world(tmp_path: Path) -> Path:
    base = tmp_path / "events-spike.jsonl"
    build(base)
    return base


@pytest.fixture
def result(world: Path) -> dict:
    return report.analyse(report.read(subscriber.log_files(world))).as_dict()


def test_the_scenario_spans_three_rotated_files_read_oldest_first(world: Path):
    files = subscriber.log_files(world)

    assert [f.name for f in files] == [f"{world.name}.2", f"{world.name}.1", world.name]


def test_the_report_opens_with_what_it_could_not_read(result: dict):
    assert result["input"] == {
        "torn_lines": 1,
        "unparsed_lines": 1,
        "malformed_events": 1,
        "duplicate_events": 1,
        "replayed_events": 0,
    }


def test_it_names_the_window_and_the_subscriber_restarts(result: dict):
    assert result["window"]["seconds"] == pytest.approx(1151)
    assert result["subscriber_starts"] == 2


def test_events_outside_cassinis_view_are_counted_and_not_scored(result: dict):
    events = result["events"]

    assert events["container_in_view"] == 22
    assert events["container_outside_view"] == 2
    assert events["network"] == {"connect": 1, "disconnect": 1}


def test_each_gap_in_the_stream_is_named_by_its_cause(result: dict):
    gaps = result["gaps"]

    assert gaps["count"] == 4
    assert gaps["stream_drop"] == {"count": 1, "seconds": pytest.approx(10)}
    assert gaps["daemon_restart"] == {"count": 2, "seconds": pytest.approx(82)}
    assert gaps["subscriber_down"] == {"count": 1, "seconds": pytest.approx(69)}


def test_polls_are_counted_by_how_they_came_back(result: dict):
    polls = result["polls"]

    assert polls["taken"] == 18
    assert polls["complete"] == 13
    assert polls["incomplete"] == 1
    assert polls["unknown"] == 0
    assert polls["unreachable"] == 0
    assert polls["failed"] == 3
    assert polls["timed_out"] == 1
    assert polls["skipped"] == 1
    assert polls["spacing_s"]["median"] == pytest.approx(60)
    assert polls["spacing_s"]["max"] == pytest.approx(120)
    assert polls["clock_skew_s"] == pytest.approx(0.25)


def test_q1_transitions_events_saw_against_the_next_poll(result: dict):
    q1 = result["q1"]

    assert (q1["total"], q1["next_poll"], q1["later_poll"], q1["never"], q1["unscored"]) == (21, 10, 3, 7, 1)
    assert q1["by_action"] == {
        "start": {"next_poll": 5, "later_poll": 0, "never": 3, "unscored": 1},
        "die": {"next_poll": 3, "later_poll": 1, "never": 4, "unscored": 0},
        "destroy": {"next_poll": 2, "later_poll": 2, "never": 0, "unscored": 0},
    }


def test_q2_incomplete_polls_while_the_event_stream_was_unbroken(result: dict):
    q2 = result["q2"]

    assert q2["not_complete"] == 5
    assert q2["by_status"] == {"failed": 3, "incomplete": 1, "timed_out": 1}
    assert q2["stream_unbroken"] == 3
    assert q2["containers_events_held"] == 10


def test_q3_supervisor_exits_and_how_long_each_went_unwitnessed(result: dict):
    q3 = result["q3"]

    assert (q3["exits"], q3["next_poll"], q3["later_poll"], q3["never"], q3["unscored"]) == (3, 2, 0, 1, 0)
    assert q3["unwitnessed_s"] == {"n": 2, "min": 7, "median": 7, "p90": 12, "max": 12}
    assert q3["poll_spacing_s"] == pytest.approx(60)


def test_q4_lag_from_a_die_event_to_the_poll_that_noticed(result: dict):
    q4 = result["q4"]

    assert (q4["dies"], q4["noticed"], q4["never"], q4["unscored"]) == (8, 4, 4, 0)
    assert q4["lag_s"] == {"n": 4, "min": 7, "median": 12, "p90": 112, "max": 112}


def test_changes_the_poll_saw_with_no_event_are_split_by_gap_cause(result: dict):
    assert result["reverse"] == {
        "appeared_without_create": {"unbroken": 1, "stream_drop": 0, "daemon_restart": 0, "subscriber_down": 1},
        "vanished_without_destroy": {"unbroken": 0, "stream_drop": 1, "daemon_restart": 2, "subscriber_down": 0},
        "stopped_without_die": {"unbroken": 1, "stream_drop": 0, "daemon_restart": 0, "subscriber_down": 0},
        "started_without_start": {"unbroken": 0, "stream_drop": 1, "daemon_restart": 0, "subscriber_down": 0},
    }


def test_two_boxes_add_up_without_merging_their_timelines(world: Path):
    one = report.analyse(report.read(subscriber.log_files(world)))

    both = report.combine([one, one]).as_dict()

    assert both["q1"]["total"] == 42
    assert both["q2"]["containers_events_held"] == 20
    assert both["q4"]["lag_s"]["n"] == 8
    assert both["gaps"]["daemon_restart"]["count"] == 4


def test_the_command_prints_one_numbered_answer_per_question(world: Path, capsys: pytest.CaptureFixture[str]):
    assert report.main([str(world)]) == 0
    text = capsys.readouterr().out

    for label in ("Q1", "Q2", "Q3", "Q4"):
        assert any(line.startswith(label) for line in text.splitlines()), f"no {label} line in:\n{text}"

    assert report.main([str(world), "--json"]) == 0
    parsed = json.loads(capsys.readouterr().out)
    assert parsed["logs"][str(world)]["q1"]["total"] == 21
