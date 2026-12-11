"""Reconnect the real log transport, including output written while it is closed."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from datetime import timedelta
from types import SimpleNamespace

import pytest

from cassini import daemon, follow
from tests import capabilities, worlds

STAMP = b"2026-12-02T13:00:00.123456789Z "
NEXT = b"2026-12-02T13:00:00.123456790Z "
HEADERS = b"HTTP/1.0 200 OK\r\nContent-Type: application/vnd.docker.raw-stream\r\n\r\n"


def _frame(record, stream=1):
    return bytes([stream, 0, 0, 0]) + len(record).to_bytes(4, "big") + record


def _connection(cursor, *records):
    output = daemon._LogOutput(cursor)
    output.feed(HEADERS + b"".join(_frame(record) for record in records))
    return output


def test_nanoseconds_and_equal_timestamp_occurrences_survive_reconnects(capsysbinary):
    cursor = daemon.LogCursor()
    _connection(cursor, STAMP + b"same\n", STAMP + b"same\n")
    assert cursor.since == STAMP[:-1].decode()
    daemon._LogOutput(cursor)  # a silent slice must not move the cursor
    _connection(cursor, STAMP + b"same\n", STAMP + b"same\n", STAMP + b"same\n", NEXT + b"new\n")
    assert cursor.since == NEXT[:-1].decode()
    _connection(cursor, NEXT + b"new\n", NEXT + b"same-nanosecond-but-new\n")
    assert capsysbinary.readouterr().out == b"same\nsame\nsame\nnew\nsame-nanosecond-but-new\n"


def test_partial_line_is_live_and_replayed_records_are_not_printed_twice(capsysbinary):
    cursor = daemon.LogCursor()
    first = daemon._LogOutput(cursor)
    record = _frame(STAMP + b"progress\r\xff")
    first.feed(HEADERS + record[:10])
    assert capsysbinary.readouterr().out == b""
    first.feed(record[10:])
    assert capsysbinary.readouterr().out == b"progress\r\xff"
    second = daemon._LogOutput(cursor)
    second.feed(HEADERS + record[:35])
    assert capsysbinary.readouterr().out == b""
    second.feed(record[35:] + _frame(STAMP + b" done\n") + _frame(NEXT + b"final\n"))
    assert capsysbinary.readouterr().out == b" done\nfinal\n"


def test_new_record_after_a_partial_boundary_does_not_get_its_prefix_removed(capsysbinary):
    cursor = daemon.LogCursor()
    _connection(cursor, STAMP + b"partial")
    _connection(cursor, NEXT + b"partial is a new record\n")
    assert capsysbinary.readouterr().out == b"partialpartial is a new record\n"


def test_silent_cursor_and_failed_response_do_not_invent_a_timestamp(capsysbinary):
    cursor = daemon.LogCursor()
    assert cursor.since == "0"
    with pytest.raises(daemon.DaemonRefused, match="503"):
        daemon._LogOutput(cursor).feed(b"HTTP/1.0 503 Unavailable\r\n\r\nno logs")
    assert cursor.since == "0"
    assert capsysbinary.readouterr().out == b""


def test_pending_partial_timestamp_survives_newer_stderr_and_later_stdout_suffix(capsysbinary):
    cursor = daemon.LogCursor()
    first = _connection(cursor, STAMP + b"partial")
    first.feed(_frame(NEXT + b"error\n", 2))
    assert cursor.since == STAMP[:-1].decode()
    second = _connection(cursor, STAMP + b"partial")
    second.feed(_frame(NEXT + b"error\n", 2) + _frame(STAMP + b"suffix\n"))
    captured = capsysbinary.readouterr()
    assert captured.out == b"partialsuffix\n"
    assert captured.err == b"error\n"
    assert cursor.since == NEXT[:-1].decode()


def test_request_keeps_nanoseconds_and_encodes_container_name(capsysbinary):
    cursor = daemon.LogCursor()
    _connection(cursor, STAMP + b"test\n")
    request = daemon._log_request("a/b ?", cursor)
    assert request.startswith(b"GET /containers/a%2Fb%20%3F/logs?")
    assert b"since=1796216400.123456789" in request
    assert b"stdout=1&stderr=1&follow=1&timestamps=1" in request
    assert request.endswith(b"HTTP/1.0\r\nHost: docker\r\n\r\n")


def test_truncated_frame_never_advances_cursor_or_loses_its_replay(capsysbinary):
    cursor = daemon.LogCursor()
    first = daemon._LogOutput(cursor)
    record = _frame(STAMP + b"one complete record\n")
    first.feed(HEADERS + record[:-2])
    assert cursor.since == "0"
    assert capsysbinary.readouterr().out == b""
    with pytest.raises(daemon.DaemonRefused, match="complete record"):
        first.finish()
    _connection(cursor, STAMP + b"one complete record\n")
    assert capsysbinary.readouterr().out == b"one complete record\n"


def test_fragmented_headers_and_frames_preserve_timestamp_text_inside_user_output(capsysbinary):
    cursor = daemon.LogCursor()
    output = daemon._LogOutput(cursor)
    payload = b"literal timestamp: " + STAMP + b"is user output\n"
    for byte in HEADERS + _frame(STAMP + payload):
        output.feed(bytes([byte]))
    output.finish()
    assert capsysbinary.readouterr().out == payload


def test_real_process_preserves_container_stdout_and_stderr(capsysbinary):
    cursor = daemon.LogCursor()
    response = HEADERS + _frame(STAMP + b"out\n") + _frame(NEXT + b"err\n", 2)
    program = f"import os; os.write(1, {response!r})"
    result = daemon._stream_logs([sys.executable, "-c", program], os.environ, cursor, 5)
    assert result.returncode == 0
    captured = capsysbinary.readouterr()
    assert captured.out == b"out\n"
    assert captured.err == b"err\n"
    assert cursor.since == NEXT[:-1].decode()


def test_timeout_kills_descendants_even_after_the_direct_child_exits(tmp_path):
    pid_file = tmp_path / "child.pid"
    program = (
        "import os, pathlib, time; "
        "pid = os.fork(); "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())) if pid == 0 else None; "
        "time.sleep(60) if pid == 0 else None"
    )
    started = time.monotonic()
    with pytest.raises(daemon.TimeoutExpired):
        daemon._stream_logs([sys.executable, "-c", program], os.environ, daemon.LogCursor(), 1)
    assert time.monotonic() - started < 5
    child_pid = pid_file.read_text()
    # A killed orphan can briefly be a zombie until init reaps it; neither a
    # running nor sleeping child may survive our process-group cleanup.
    result = subprocess.run(["ps", "-o", "stat=", "-p", child_pid], capture_output=True, text=True, check=False)
    assert not result.stdout.strip() or result.stdout.strip().startswith("Z")


def test_keyboard_interrupt_reaps_the_log_process(monkeypatch, tmp_path):
    pid_file = tmp_path / "log-reader.pid"
    program = (
        "import os, pathlib, time; "
        f"pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid())); "
        f"os.write(1, {STAMP!r}); time.sleep(60)"
    )

    def interrupt(self, data):
        raise KeyboardInterrupt

    monkeypatch.setattr(daemon._LogOutput, "feed", interrupt)
    with pytest.raises(KeyboardInterrupt):
        daemon._stream_logs([sys.executable, "-c", program], os.environ, daemon.LogCursor(), 5)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)


@pytest.mark.dind
@pytest.mark.parametrize("skew", [66, -66])
def test_reconnect_keeps_gap_output_once_despite_client_clock_skew(scenario_daemon, monkeypatch, capfd, skew):
    worlds.aim_cassini_at(monkeypatch, scenario_daemon)

    def docker(*args):
        return subprocess.run(
            ["docker", "--host", scenario_daemon.host, *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=20,
        ).stdout.strip()

    cid = docker(
        "run",
        "-d",
        "alpine:3.20",
        "sh",
        "-c",
        "printf 'before\\n'; "
        "while [ ! -f /release ]; do sleep 0.01; done; "
        "printf 'during-reconnect\\n' >&2; touch /printed; "
        "while [ ! -f /finish ]; do sleep 0.01; done; "
        "printf 'after\\n'; exit 17",
    )
    polls = 0
    client_now = time.time() + skew
    monkeypatch.setattr(follow, "time", SimpleNamespace(time=lambda: client_now), raising=False)

    def poll():
        nonlocal polls
        polls += 1
        if polls == 1:
            # The first stream has been stopped; prove this line exists BEFORE
            # reconnecting, so an ahead-of-daemon cursor really can drop it.
            docker("exec", cid, "sh", "-c", "touch /release; while [ ! -f /printed ]; do sleep 0.01; done")
        elif polls == 2:
            docker("exec", cid, "touch", "/finish")
        return None

    try:
        result = follow.follow_supervisor(
            capabilities.observer(),
            "unused",
            container=cid,
            check_provisioning=poll,
            check_interval=timedelta(seconds=1),
        )
        out, err = capfd.readouterr()
        assert result == 17
        assert polls >= 2, "the proof must cross more than one reconnect"
        assert out.splitlines() == ["before", "after"]
        assert err.splitlines() == ["during-reconnect"]
    finally:
        docker("rm", "-f", cid)


@pytest.mark.dind
@pytest.mark.parametrize("size", [6, 32768])
def test_real_partial_stdout_and_stderr_records_are_not_confused(scenario_daemon, monkeypatch, capfd, size):
    worlds.aim_cassini_at(monkeypatch, scenario_daemon)

    def docker(*args):
        return (
            subprocess.run(
                ["docker", "--host", scenario_daemon.host, *args],
                capture_output=True,
                check=True,
                timeout=20,
            )
            .stdout.strip()
            .decode()
        )

    cid = docker(
        "run",
        "-d",
        "alpine:3.20",
        "sh",
        "-c",
        f"head -c {size} /dev/zero | tr '\\0' x; "
        "while [ ! -f /release ]; do sleep 0.01; done; "
        "printf 'error\\n' >&2; touch /printed; "
        "while [ ! -f /finish ]; do sleep 0.01; done; "
        "printf 'suffix\\n'",
    )
    polls = 0

    def poll():
        nonlocal polls
        polls += 1
        if polls == 1:
            docker("exec", cid, "sh", "-c", "touch /release; while [ ! -f /printed ]; do sleep 0.01; done")
        elif polls == 2:
            docker("exec", cid, "touch", "/finish")

    try:
        assert (
            follow.follow_supervisor(
                capabilities.observer(),
                "unused",
                container=cid,
                check_provisioning=poll,
                check_interval=timedelta(seconds=1),
            )
            == 0
        )
        out, err = capfd.readouterr()
        assert polls >= 2
        assert (out + err).count("error\n") == 1
        assert (out + err).replace("error\n", "") == "x" * size + "suffix\n"
    finally:
        docker("rm", "-f", cid)
