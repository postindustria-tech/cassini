"""cassini stats — box health, not per-run monitoring (cassini-03k.41's scope
note: disk free space and Docker build-cache size, so a human can SEE
whether the reaper's sweep is actually working rather than reading its log).

Pure parser tests only. box_stats() itself (the real state.poll_with/
docker_cli calls) is covered live in tests/test_stats_live.py.
"""

from __future__ import annotations

from cassini import model, runtime
from cassini import stats as stats_module
from cassini.stats import BoxStats, CacheRow, as_json, box_stats, parse_disk, parse_system_df
from cassini.top import HostStats
from tests import capabilities


def _empty_status():
    """The poll's verdict for a stub reply that carries no runs.

    `state.poll_with` returns the poll's own verdict now, not a bare run map:
    `{"error": null, "runs": []}` used to be byte-identical between an
    unreachable daemon and an idle box (cassini-ahb). These stubs model a
    REACHABLE box with nothing on it, so they say so explicitly rather than
    leaving it to be inferred from emptiness -- which is the whole defect.
    """
    return model.PollStatus(
        reachable=model.Reading.YES,
        poll_complete=model.Reading.YES,
        container_census=0,
        observed_at=model.DaemonTime(info={"SystemTime": "2026-08-13T10:55:00.000000000Z"}),
        runs={},
    )


class TestParsingDiskFreeSpace:
    def test_a_real_df_line_is_read(self):
        out = "/dev/sda1        50G   30G   18G  63% /srv\n"
        stats = parse_disk(out)
        assert stats is not None
        assert stats.avail == "18G"
        assert stats.use_percent == "63%"

    def test_a_short_or_empty_probe_reply_is_none_not_a_guess(self):
        """A box with no /srv (this Mac, a fresh dev machine) is a fact, not
        an error to paper over with a fabricated zero."""
        assert parse_disk("") is None
        assert parse_disk("df: /srv: No such file or directory\n") is None


class TestParsingDockerSystemDf:
    _TABLE = (
        "TYPE            TOTAL     ACTIVE    SIZE      RECLAIMABLE\n"
        "Images          10        2         3.2GB     1.1GB (34%)\n"
        "Containers      3         1         45MB      30MB (66%)\n"
        "Local Volumes   2         2         120MB     0B (0%)\n"
        "Build Cache     50        0         5.5GB     5.5GB (100%)\n"
    )

    def test_all_four_rows_are_read_including_the_multi_word_ones(self):
        """Local Volumes and Build Cache each contain a space — a naive
        whitespace split shifts every column after them."""
        rows = parse_system_df(self._TABLE)
        kinds = {r.kind for r in rows}
        assert kinds == {"Images", "Containers", "Local Volumes", "Build Cache"}

    def test_the_reclaimable_figure_survives_intact(self):
        rows = {r.kind: r for r in parse_system_df(self._TABLE)}
        assert rows["Build Cache"].reclaimable == "5.5GB (100%)"
        assert rows["Build Cache"].size == "5.5GB"

    def test_the_header_row_is_not_mistaken_for_data(self):
        rows = parse_system_df(self._TABLE)
        assert not any(r.kind == "TYPE" for r in rows)

    def test_an_unknown_row_kind_is_skipped_not_fatal(self):
        """Forward-compatible with a docker version that adds a fifth kind —
        one unrecognised row must not cost the other four."""
        out = self._TABLE + "Cache Mounts    1         0         10MB      10MB (100%)\n"
        rows = parse_system_df(out)
        assert len(rows) == 4
        assert not any(r.kind == "Cache Mounts" for r in rows)

    def test_empty_output_is_an_empty_table_not_a_crash(self):
        assert parse_system_df("") == ()


class TestTheJsonSnapshotIsAContract:
    def _stats(self) -> BoxStats:
        return BoxStats(
            host=HostStats(cores=8, load1=1.5, load5=1.2, mem_total_gb=32.0, mem_used_gb=10.0, psi_cpu=2.3),
            disk=parse_disk("/dev/sda1  50G  30G  18G  63% /srv\n"),
            cache=(CacheRow(kind="Build Cache", total="50", active="0", size="5.5GB", reclaimable="5.5GB (100%)"),),
            runs={},
        )

    def test_every_top_level_key_survives_a_round_trip(self):
        import json

        payload = json.loads(as_json(self._stats()))
        # reachable/poll_complete/claimed added cassini-n782: additive, and the
        # same three keys with the same names as `top --once`, so two sibling
        # payloads cannot disagree about how to say "I could not reach it".
        # slots added cassini-w0va: `top --once` had it and `stats --once`
        # did not, for the same underlying poll -- a consumer had to
        # special-case which payload it was reading before it could trust
        # the key was there at all.
        # capacity_error added cassini-vzdq: the same gap as slots above, for
        # the claimed>cores sanity warning cassini-kloa added to `top --once`.
        # cassini-ao30: "claimed" renamed to "container_census", matching
        # top.as_json()'s own rename -- see that module's comment.
        # unmanaged_containers added cassini-tjzo, lifted from `top --once`
        # like capacity_error: the box-level verdict on memory held by
        # containers no daemon manages.
        assert set(payload) == {
            "ts",
            "error",
            "host",
            "disk",
            "cache",
            "runs",
            "reachable",
            "poll_complete",
            "container_census",
            "capacity_error",
            "unmanaged_containers",
            "slots",
        }
        assert payload["error"] is None
        assert payload["host"]["cores"] == 8
        assert payload["disk"] == {"avail": "18G", "use_percent": "63%"}
        assert payload["cache"] == [
            {"kind": "Build Cache", "total": "50", "active": "0", "size": "5.5GB", "reclaimable": "5.5GB (100%)"}
        ]
        assert payload["runs"] == []
        assert payload["capacity_error"] is None
        assert payload["slots"] == {"busy": 0}

    def test_slots_is_the_same_value_top_as_json_already_computed_not_a_second_copy(self, monkeypatch):
        """cassini-w0va: `stats.as_json` used to drop `top.as_json`'s own
        `slots` key on the floor while lifting `runs` from the exact same
        payload. Proven here by swapping in a `top.as_json` that reports a
        distinctive busy count and checking that exact value -- not a
        re-derived one -- reaches `stats.as_json`'s own payload, the same
        way `runs` already does.
        """
        import json

        fake_top_payload = {
            "ts": 0,
            "error": None,
            "reachable": "yes",
            "poll_complete": "yes",
            "container_census": 3,
            # A DISTINCTIVE stand-in, not top.py's real wording: this test
            # proves stats.as_json LIFTS whatever top.as_json produced rather
            # than re-deriving it, so the value must be one top.py would never
            # generate. It used to embed top's actual sentence, which meant
            # cassini-akxs's rewording left a false claim sitting in a fixture
            # for the next reader to copy.
            "capacity_error": "SENTINEL-A: whatever top.as_json said about capacity",
            # The same kind of stand-in, for cassini-tjzo's key.
            "unmanaged_containers": [{"id": "SENTINEL-A", "scope": "whatever top.as_json named"}],
            "host": {},
            "runs": [{"id": "one"}],
            "slots": {"busy": 3},
        }
        monkeypatch.setattr(stats_module.top, "as_json", lambda host, status: json.dumps(fake_top_payload))

        payload = json.loads(as_json(self._stats()))
        assert payload["slots"] == fake_top_payload["slots"]
        assert payload["runs"] == fake_top_payload["runs"]
        assert payload["capacity_error"] == fake_top_payload["capacity_error"]
        assert payload["unmanaged_containers"] == fake_top_payload["unmanaged_containers"]

    def test_capacity_error_is_the_same_value_top_as_json_already_computed_not_a_second_copy(self, monkeypatch):
        """cassini-vzdq: `stats.as_json` lifted `runs`/`slots` from
        `top.as_json`'s payload but dropped its `capacity_error` key on the
        floor -- the exact same gap cassini-w0va already closed for `slots`.
        Proven here the same way: swap in a `top.as_json` that reports a
        distinctive capacity_error string and check that exact value -- not
        None, not a re-derived one -- reaches `stats.as_json`'s own payload.
        """
        import json

        fake_top_payload = {
            "ts": 0,
            "error": None,
            "reachable": "yes",
            "poll_complete": "yes",
            "container_census": 9,
            # Distinctive by construction, and deliberately NOT top.py's own
            # wording -- see the sibling test above for why.
            "capacity_error": "SENTINEL-B: whatever top.as_json said about capacity",
            "unmanaged_containers": None,
            "host": {},
            "runs": [],
            "slots": {"busy": 0},
        }
        monkeypatch.setattr(stats_module.top, "as_json", lambda host, status: json.dumps(fake_top_payload))

        payload = json.loads(as_json(self._stats()))
        assert payload["capacity_error"] == fake_top_payload["capacity_error"]

    def test_a_missing_disk_reads_as_null_not_a_missing_key(self):
        """A consumer scripting against this must be able to tell "no /srv
        on this box" from "the field was never written"."""
        import json

        stats = BoxStats(
            host=HostStats(cores=1, load1=0.0, load5=0.0, mem_total_gb=1.0, mem_used_gb=0.0, psi_cpu=None),
            disk=None,
            cache=(),
            runs={},
        )
        payload = json.loads(as_json(stats))
        assert payload["disk"] is None
        assert payload["cache"] == []

    def test_an_error_snapshot_names_the_failure(self):
        """cassini-qay.33's local defence: the error reaches the same
        contract a scripted consumer already reads, rather than a
        different shape or a raised exception at print() time."""
        import json

        stats = BoxStats(
            host=HostStats(0, 0.0, 0.0, 0.0, 0.0, None), disk=None, cache=(), runs={}, error="daemon unreachable"
        )
        payload = json.loads(as_json(stats))
        assert payload["error"] == "daemon unreachable"


# A realistic combined poll_with() reply: top._HOST_PROBE's own four
# "---"-separated sections, cassini-mkz's _DISK_MARKER, then a real `df -h`
# line — exactly the shape state.poll_with(_HOST_DISK_PROBE) returns as its
# `head`. Built once so every test below exercises the SAME parsing path
# box_stats() actually uses, not a fixture that happens to look plausible.
_REALISTIC_HEAD = (
    "cpus=8\n---\n1.50 1.20 1.00 2/300 1234\n---\n"
    "MemTotal:       33554432 kB\nMemAvailable:   23000000 kB\n---\n"
    "some avg10=2.30 avg60=1.10 avg300=0.50 total=123456\n"
    "---DISK---\n/dev/sda1  50G  30G  18G  63% /srv\n"
)


class TestBoxStatsNeverRaises:
    """cassini-qay.33's local defence: box_stats() is the one caller of
    identity.docker_socket() (via state.system_df -> docker_cli ->
    docker_env) that cannot afford to wait for the root
    cause fix, because a monitor that crashes on the FIRST daemon hiccup
    stops watching at exactly the moment something worth watching
    happened. Reproduced live via tmux against an actually-unreachable
    REMOTE_TEST_HOST (tests/test_stats_tui_e2e.py) before this was
    written; these pin the same contract without a daemon."""

    def test_a_failure_anywhere_in_the_three_calls_is_caught(self, monkeypatch):
        def boom(*a, **k):
            raise RuntimeError("ssh: Could not resolve hostname nonexistent.invalid.test.host")

        monkeypatch.setattr(stats_module.state, "poll_with", boom)
        stats = box_stats(capabilities.observer())
        assert stats.error is not None
        assert "nonexistent.invalid.test.host" in stats.error

    def test_the_error_snapshot_carries_the_documented_zero_shape(self, monkeypatch):
        """Never a partial mix of real and placeholder fields — cores=0 is
        never a genuine reading (top.parse_host()'s own host floor is 1),
        which is what makes 'could not poll' distinguishable from 'polled
        an oddly-idle box'."""
        monkeypatch.setattr(
            stats_module.state, "poll_with", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
        )
        stats = box_stats(capabilities.observer())
        assert stats.host.cores == 0
        assert stats.disk is None
        assert stats.cache == ()
        assert stats.runs == {}

    def test_a_real_poll_carries_no_error(self, monkeypatch):
        """The other half: nothing about this defence should make a
        successful poll look like a failure."""
        monkeypatch.setattr(
            stats_module.state, "poll_with", lambda observer, **kwargs: (_REALISTIC_HEAD, _empty_status())
        )
        monkeypatch.setattr(stats_module.state, "system_df", lambda observer: "")
        stats = box_stats(capabilities.observer())
        assert stats.error is None

    def test_an_empty_poll_reply_is_an_error_not_a_plausible_zero_snapshot(self, monkeypatch):
        """cassini-qay.33: state.poll_with's own run_remote call is
        check=False, so a transport-level failure (unreachable host, ssh
        never even connects) comes back as a plain empty string, not an
        exception — this used to be masked entirely by
        identity.docker_socket() crashing first on the same unreachable
        box, before poll_with ever got a chance to return its own empty
        reply. Fixing that crash (this ticket) would otherwise have turned
        an honest crash into a SILENT fake-plausible zero snapshot — the
        exact disease cassini-7at names for top, now confirmed reachable
        through stats.py's own poll path too."""
        monkeypatch.setattr(stats_module.state, "poll_with", lambda observer, **kwargs: ("", _empty_status()))
        stats = box_stats(capabilities.observer())
        assert stats.error is not None
        assert stats.host.cores == 0


class TestBoxStatsDoesNotPayForRoundTripsItDoesNotNeed:
    """cassini-mkz: box_stats() measured live at 3.50s (2.14s + 0.47s + 0.89s)
    across THREE separate ssh round trips, and end-to-end launch-to-first-
    content at 4.659s — reported live as "it takes full 6+ seconds to load
    cassini stats. WTF?" on a busy box.

    system_df()'s stays separate for a real, documented safety reason
    (box_stats()'s own docstring: avoiding a bare docker binary trusting
    ambient context, cassini-dh6's class of bug) — that call is not the
    target here. The disk probe is the one with no such reason to be its
    own round trip: plain shell `df`, no docker, the same category
    top.py's own /proc probe already lives in.
    """

    def test_the_disk_probe_does_not_cost_its_own_round_trip(self, monkeypatch):
        calls = {"poll_with": 0}

        def counting_poll_with(observer, *, include_disk=False):
            calls["poll_with"] += 1
            return _REALISTIC_HEAD, _empty_status()

        monkeypatch.setattr(stats_module.state, "poll_with", counting_poll_with)
        monkeypatch.setattr(stats_module.state, "system_df", lambda observer: "")

        box_stats(capabilities.observer())

        assert calls["poll_with"] == 1, (
            f"expected exactly one combined round trip for host+runs+disk, got {calls['poll_with']}"
        )

    def test_the_disk_probe_actually_rides_along_in_the_combined_prefix(self, monkeypatch):
        """The round-trip COUNT alone would pass even if the disk probe got
        silently dropped rather than merged — assert the actual prefix
        state.poll_with() is called with really contains both probes."""
        captured = {}

        def capturing_poll_with(observer, *, include_disk=False):
            captured["prefix"] = runtime._host_probe(include_disk=include_disk)
            return _REALISTIC_HEAD, _empty_status()

        monkeypatch.setattr(stats_module.state, "poll_with", capturing_poll_with)
        monkeypatch.setattr(stats_module.state, "system_df", lambda observer: "")

        box_stats(capabilities.observer())

        assert "nproc" in captured["prefix"], "the host /proc probe is missing from the combined prefix"
        assert "df -h /srv" in captured["prefix"], "the disk probe is missing from the combined prefix"

    def test_disk_data_survives_the_merge_correctly_parsed(self, monkeypatch):
        """cassini-mkz's architect review: the call-count test alone does not
        prove the merged disk data is still correctly parsed — assert the
        real DiskStats values come through, not just that a round trip was
        saved."""
        monkeypatch.setattr(
            stats_module.state, "poll_with", lambda observer, **kwargs: (_REALISTIC_HEAD, _empty_status())
        )
        monkeypatch.setattr(stats_module.state, "system_df", lambda observer: "")

        stats = box_stats(capabilities.observer())

        assert stats.disk is not None
        assert stats.disk.avail == "18G"
        assert stats.disk.use_percent == "63%"
        # And the host half of the SAME combined reply is unaffected by the
        # disk marker/content appended after it.
        assert stats.host.cores == 8
        assert stats.host.load1 == 1.50


class TestTheSnapshotNamesTheBoxItIsReportingOn:
    """cassini-ns3d, the `cassini stats --once` half.

    Same defect and same cure as `top --once` (see
    tests/test_top_host_probe.py::TestThePayloadNamesTheBoxItIsReportingOn):
    a payload of cores/load/mem/disk that never says which machine produced
    them reads identically whether REMOTE_TEST_HOST was honoured or silently
    lost. The two sibling payloads must not disagree about how they answer
    "which box" any more than they may about how they say "unreachable"
    (cassini-n782's own reasoning, applied to this fact).

    Derived by calling runtime.host()/runtime.host_source() directly rather
    than lifting from top.as_json()'s payload: the lift exists to stop a
    second copy of top.py's own LOGIC (the busy-count rule, the census
    heuristic), and these two have no logic to copy -- they are the shared
    primitive itself, which is what makes calling it here reuse rather than
    duplication.
    """

    def _stats(self) -> BoxStats:
        return BoxStats(
            host=HostStats(cores=8, load1=1.5, load5=1.2, mem_total_gb=32.0, mem_used_gb=10.0, psi_cpu=2.3),
            disk=parse_disk("/dev/sda1  50G  30G  18G  63% /srv\n"),
            cache=(),
            runs={},
        )

    def test_an_explicit_override_is_named_as_explicit(self, monkeypatch):
        import json

        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        payload = json.loads(as_json(self._stats()))
        assert payload["host"]["name"] == "worker-a-vm"
        assert payload["host"]["source"] == "REMOTE_TEST_HOST"

    def test_an_unset_override_is_named_as_a_default(self, monkeypatch):
        import json

        from cassini import runtime

        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
        payload = json.loads(as_json(self._stats()))
        assert payload["host"]["name"] == runtime.host()
        assert payload["host"]["source"] == "default"

    def test_both_once_payloads_answer_which_box_identically(self, monkeypatch):
        """The sibling-payload invariant: `stats --once` and `top --once`
        describe the same poll of the same machine, so a consumer must not
        have to know which one it is holding to learn where it came from."""
        import json

        from cassini import top as top_module

        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        stats_payload = json.loads(as_json(self._stats()))
        top_payload = json.loads(
            top_module.as_json(
                self._stats().host,
                model.PollStatus(
                    reachable=model.Reading.YES,
                    poll_complete=model.Reading.YES,
                    container_census=0,
                    observed_at=model.DaemonTime(info={"SystemTime": "2026-08-13T10:55:00.000000000Z"}),
                    runs={},
                ),
            )
        )
        assert stats_payload["host"]["name"] == top_payload["host"]["name"]
        assert stats_payload["host"]["source"] == top_payload["host"]["source"]

    def test_the_readings_beside_it_are_untouched(self):
        """Additive: the six figures keep their names, types and values."""
        import json

        payload = json.loads(as_json(self._stats()))
        assert payload["host"]["cores"] == 8
        assert payload["host"]["load1"] == 1.5
        assert payload["host"]["load5"] == 1.2
        assert payload["host"]["mem_total_gb"] == 32.0
        assert payload["host"]["mem_used_gb"] == 10.0
        assert payload["host"]["psi_cpu"] == 2.3
