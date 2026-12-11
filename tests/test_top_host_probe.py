"""cassini-7at: an unreachable box must not look like an idle one.

Reported live: `cassini top --once` right after the box's NIC started
hanging (kernel "Detected Hardware Unit Hang") returned
`{"host": {"cores": 1, "load1": 0.0, ...}, "runs": []}` -- a plausible,
boring idle-box reading, with no indication the probe never actually
returned real data. `state.poll_with`'s own `run_remote` call is
check=False, so a transport-level failure (unreachable host) comes back
as a plain empty string, not an exception -- top.parse_host("") then
floors cores to 1 and reports a fabricated-looking healthy host.

cassini/stats.py's box_stats() got the equivalent fix already
(cassini-qay.33's companion fix): treat an entirely empty probe reply as
a distinguishable failure rather than silently parsing it into plausible
zeros. This is the same fix for top.py's own snapshot()/host_stats().
"""

from __future__ import annotations

import json

from cassini import model, runtime, top
from tests import capabilities


def _status_for(runs, *, reachable=None, complete=None, container_census=-1, when="2026-08-13T10:55:00.000000000Z"):
    """A PollStatus around an already-built run map, for tests that care about
    the RUNS and not about the poll's own verdict.

    `as_json` now takes the poll's verdict rather than a bare run map, because a
    payload that cannot say whether the daemon answered is the defect
    cassini-n782 closes. Tests that predate that still want to hand it runs, so
    they wrap them here rather than each inventing a different default.
    """
    return model.PollStatus(
        reachable=reachable or model.Reading.YES,
        poll_complete=complete or model.Reading.YES,
        container_census=container_census if container_census >= 0 else len(runs),
        observed_at=model.DaemonTime(info={"SystemTime": when}),
        runs=runs,
    )


class TestAnEmptyProbeReplyIsNotAPlausibleIdleHost:
    def test_snapshot_marks_an_empty_probe_reply_as_unreachable_not_idle(self, monkeypatch):
        monkeypatch.setattr(top.state, "poll_with", lambda observer, **kwargs: ("", {}))
        host, runs = top.snapshot(capabilities.observer())
        assert host.cores == 0, (
            "an entirely empty probe reply (transport failure) must not parse into a "
            "plausible-looking 1-core idle host -- cores=0 is the documented sentinel "
            "for 'could not poll', distinguishable from a real reading"
        )
        assert runs == {}

    def test_host_stats_marks_an_empty_probe_reply_as_unreachable_not_idle(self, monkeypatch):
        import subprocess

        monkeypatch.setattr(
            runtime,
            "_run_remote",
            lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 255, stdout="", stderr="ssh: unreachable"),
        )
        assert top.host_stats().cores == 0

    def test_a_real_probe_reply_is_unaffected(self, monkeypatch):
        """The other half: a genuine reply, even from a quiet 1-core box,
        must not be mistaken for the failure sentinel."""
        real_reply = "cpus=1\n---\n0.10 0.05\n---\nMemTotal: 2048000 kB\nMemAvailable: 1024000 kB\n---\n"
        monkeypatch.setattr(top.state, "poll_with", lambda observer, **kwargs: (real_reply, {}))
        host, _ = top.snapshot(capabilities.observer())
        assert host.cores == 1
        assert host.mem_total_gb > 0


class TestTheUnreachableSentinelIsSaidOutLoud:
    """as_json() -- --once's renderer -- must not let the sentinel pass
    through silently. This is what turns the producer-side fix into
    something a reader actually sees.

    build_table() used to be the other renderer this class pinned (the live
    loop's caption). Deleted by cassini-d7tx as dead-by-routing code: main.py
    reaches top.main() only via --once/--history, neither of which ever
    called it, and its own Rich Live loop went with it.
    """

    def test_the_json_form_carries_an_explicit_error_field(self):
        payload = json.loads(top.as_json(top._UNREACHABLE_HOST, _status_for({})))
        assert payload["error"] is not None

    def test_the_json_form_carries_no_error_on_a_real_reading(self):
        host = top.HostStats(cores=4, load1=0.5, load5=0.3, mem_total_gb=16.0, mem_used_gb=4.0, psi_cpu=1.0)
        payload = json.loads(top.as_json(host, _status_for({})))
        assert payload["error"] is None


class TestThePayloadNamesTheBoxItIsReportingOn:
    """cassini-ns3d: `cassini top --once` reported cores, load, memory and
    every run on the box without ever saying WHICH box.

    That is cassini-dche's false-evidence shape exactly, one command over: an
    unset REMOTE_TEST_HOST and an honoured one produce byte-identical output,
    so an agent whose override never reached the process reads a completely
    ordinary report about another machine and has no way to tell. dche fixed
    it for run/status/logs/sync via host_source(); this payload is one of the
    surfaces that still could not say.

    Machine-readable, so this carries the FACTS (`name`, `source`) rather than
    the rendered prose phrase -- a `--once | jq` consumer must not have to
    parse English to learn which box it is reading about. Nested inside the
    existing `host` dict, beside the readings they describe, and additive: no
    existing key changes name, type or position.
    """

    def _host(self) -> top.HostStats:
        return top.HostStats(cores=4, load1=0.5, load5=0.3, mem_total_gb=16.0, mem_used_gb=4.0, psi_cpu=1.0)

    def test_help_advertises_the_override_that_reaches_host_provenance(self, monkeypatch):
        import re

        from typer.testing import CliRunner

        from cassini import main

        help_result = CliRunner().invoke(main.app, ["top", "--help"])
        assert help_result.exit_code == 0
        selector = re.search(r"([A-Z_]+)=box2 cassini top", help_result.stdout)
        assert selector is not None
        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
        monkeypatch.setenv(selector.group(1), "documented-worker.invalid")
        payload = json.loads(top.as_json(self._host(), _status_for({})))
        assert payload["host"]["name"] == "documented-worker.invalid"
        assert payload["host"]["source"] == selector.group(1)

    def test_an_explicit_override_is_named_as_explicit(self, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        payload = json.loads(top.as_json(self._host(), _status_for({})))
        assert payload["host"]["name"] == "worker-a-vm"
        assert payload["host"]["source"] == "REMOTE_TEST_HOST", (
            "an honoured override must be distinguishable from a default that happens "
            f"to resolve to the same box: {payload['host']!r}"
        )

    def test_an_unset_override_is_named_as_a_default(self, monkeypatch):
        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
        payload = json.loads(top.as_json(self._host(), _status_for({})))
        assert payload["host"]["name"] == top.runtime.host()
        assert payload["host"]["source"] == "default", (
            "a defaulted host must say so -- that it resolved to the usual box is "
            f"exactly what makes it indistinguishable otherwise: {payload['host']!r}"
        )

    def test_the_provenance_is_the_same_fact_the_rest_of_cassini_reports(self, monkeypatch):
        """Not merely 'a host appears somewhere': it must be the SAME answer
        runtime.host_source() gives every other surface, or this payload
        becomes a second opinion about which box is being used."""
        monkeypatch.setenv("REMOTE_TEST_HOST", "other-box")
        payload = json.loads(top.as_json(self._host(), _status_for({})))
        assert payload["host"]["name"] == top.runtime.host()
        assert payload["host"]["source"] == top.runtime.host_source()

    def test_the_readings_beside_it_are_untouched(self):
        """Additive: the six figures keep their names, types and values."""
        payload = json.loads(top.as_json(self._host(), _status_for({})))
        assert payload["host"]["cores"] == 4
        assert payload["host"]["load1"] == 0.5
        assert payload["host"]["load5"] == 0.3
        assert payload["host"]["mem_total_gb"] == 16.0
        assert payload["host"]["mem_used_gb"] == 4.0
        assert payload["host"]["psi_cpu"] == 1.0
