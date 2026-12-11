"""cassini-ca8: top.provisioning_containers_text() must GROUP replicas of the
same compose service, not repeat the service's name once per container.

## The bug this pins

Live-discovered on salesagent-sbsweep's run sa-67ae7993 (worker-a-vm): that
repo scales the 'adcp-server' compose service across 8 replicas
(server-gw0..gw7 plus adcp-server-1, all sharing
com.docker.compose.service=adcp-server, confirmed via `docker ps --format
{{.Label ...}}` — cassini-2g5's own salesagent-1210 exemplar happened to use
distinctly-NAMED services instead, which is why this shipped without being
caught). `cassini status` printed:

    provisioning: adcp-server up; adcp-server up; adcp-server up; adcp-server
    up; adcp-server up; adcp-server up; adcp-server up; adcp-server up;
    proxy up; ...

-- the same label 9 times, with no way to tell the 9 adcp-server containers
apart or know how many are up vs down at a glance. Every rendered fact is
individually true (each really is observed, none is fabricated), but the
aggregate reading is useless -- exactly the "technically accurate, actually
unusable" shape the original cassini-v1l architect review warned display
code toward.
"""

from __future__ import annotations

import json

from cassini import model, stats, top
from tests.test_model import daemon_at


def _observation(*, compose_service: str, running: bool = True, exit_code: int | None = None) -> model.Observation:
    state: dict = {"Running": running, "StartedAt": "2026-08-17T10:00:00.000000000Z"}
    if not running:
        state["ExitCode"] = 0 if exit_code is None else exit_code
        state["FinishedAt"] = "2026-08-17T10:04:00.000000000Z"
    return model.Observation(
        {
            "State": state,
            "Config": {"Labels": {"com.docker.compose.service": compose_service}},
        }
    )


def _run(*containers: model.Observation) -> model.RunState:
    return model.RunState(observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"), containers=containers)


class TestProvisioningContainersTextGroupsScaledReplicas:
    def test_eight_replicas_of_one_service_are_counted_not_repeated(self) -> None:
        """The exact shape from the live sbsweep bug: 8 adcp-server replicas,
        all up, plus one distinctly-named service. Must NOT print
        'adcp-server up' eight times."""
        run = _run(
            *[_observation(compose_service="adcp-server") for _ in range(8)],
            _observation(compose_service="proxy"),
        )

        out = top.provisioning_containers_text(run)

        assert out is not None
        assert out.count("adcp-server") == 1, (
            f"a scaled service's name must appear ONCE, grouped with a count -- not once per replica: {out!r}"
        )
        assert "8" in out, f"the replica count must be visible somewhere in the grouped output: {out!r}"

    def test_mixed_up_and_down_replicas_are_broken_out_by_state(self) -> None:
        """Not just a count -- an unhealthy/exited replica among healthy ones
        must remain distinguishable, or 'N up' would silently hide a real
        failure sitting among healthy siblings."""
        run = _run(
            *[_observation(compose_service="adcp-server") for _ in range(7)],
            _observation(compose_service="adcp-server", running=False, exit_code=1),
        )

        out = top.provisioning_containers_text(run)

        assert out is not None
        assert out.count("adcp-server") == 1, f"still one grouped entry, not one per replica: {out!r}"
        assert "7" in out and "up" in out, f"the up count must be visible: {out!r}"
        assert "exited" in out or "down" in out, (
            f"the one failing replica must remain visible, not averaged away: {out!r}"
        )

    def test_distinctly_named_services_are_unaffected(self) -> None:
        """cassini-2g5's own original exemplar (server-gw0/server-gw1, each
        its OWN compose_service) must keep working exactly as before --
        grouping by service name is a no-op when every container already has
        a distinct one."""
        run = _run(
            _observation(compose_service="server-gw0"),
            _observation(compose_service="server-gw1", running=False, exit_code=1),
        )

        out = top.provisioning_containers_text(run)

        assert out is not None
        assert "server-gw0 up" in out
        assert "server-gw1" in out and "exited(1)" in out

    def test_every_replica_of_a_service_down_still_names_the_service_honestly(self) -> None:
        """0 up is an honest, expected reading -- not an edge case to hide."""
        run = _run(
            *[_observation(compose_service="adcp-server", running=False, exit_code=1) for _ in range(3)],
        )

        out = top.provisioning_containers_text(run)

        assert out is not None
        assert out.count("adcp-server") == 1, f"still one grouped entry: {out!r}"
        assert "0 up" in out, f"zero up is the honest reading, must be stated plainly: {out!r}"
        assert "3 exited(1)" in out, f"all 3 failures must be visible: {out!r}"


class TestProvisioningReachesBothOnceJsonPayloads:
    """cassini-coju: `cassini status` has shown provisioning-container detail
    since cassini-2g5, via `provisioning_containers_text()` -- but neither
    `cassini top --once` nor `cassini stats --once`'s JSON carried it, a Core
    Invariant violation in the direction n782's own disease scan flagged and
    deferred (status has a fact the two JSON payloads lack).

    Deliberately NOT touching `_phase_cell`/the rendered STATE cell: its exact
    "provisioning…" text is a pinned contract other repos' fixtures match on
    (see `provisioning_containers_text`'s own docstring). This proves the NEW
    `provisioning` key instead, additive alongside STATE rather than a
    replacement for it -- and proves it is the *same* derivation `status`
    already uses, not a second hand-rolled copy of it.
    """

    def _host(self) -> top.HostStats:
        return top.HostStats(cores=8, load1=0.5, load5=0.4, mem_total_gb=32.0, mem_used_gb=4.0, psi_cpu=0.0)

    def test_top_once_carries_the_same_text_status_already_shows(self) -> None:
        run = _run(
            *[_observation(compose_service="adcp-server") for _ in range(7)],
            _observation(compose_service="adcp-server", running=False, exit_code=1),
            _observation(compose_service="proxy"),
        )
        # The one derivation `cassini status` (main.py) already calls -- proof
        # this test's expectation is not a second hand-rolled copy of it.
        expected = top.provisioning_containers_text(run)
        assert expected is not None, "the fixture must actually exercise a provisioning run"

        status = model.PollStatus(
            reachable=model.Reading.YES,
            poll_complete=model.Reading.YES,
            container_census=1,
            observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"),
            runs={"w:run-1": run},
        )
        payload = json.loads(top.as_json(self._host(), status))

        assert len(payload["runs"]) == 1
        assert payload["runs"][0]["provisioning"] == expected

    def test_top_once_is_none_when_nothing_is_provisioning(self) -> None:
        run = _run(_observation(compose_service="unrelated-thing"))
        assert top.provisioning_containers_text(run) is None, "fixture must exercise the None case"

        status = model.PollStatus(
            reachable=model.Reading.YES,
            poll_complete=model.Reading.YES,
            container_census=1,
            observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"),
            runs={"w:run-1": run},
        )
        payload = json.loads(top.as_json(self._host(), status))

        assert payload["runs"][0]["provisioning"] is None

    def test_stats_once_carries_the_identical_value_for_the_same_poll(self) -> None:
        """`stats --once` must not disagree with `top --once` about the same
        poll -- proven here by lifting `stats.as_json`'s own payload rather
        than re-deriving the text a second time, the same guard
        cassini-w0va put on `slots`."""
        run = _run(
            *[_observation(compose_service="adcp-server") for _ in range(3)],
            _observation(compose_service="adcp-server", running=False, exit_code=1),
        )
        status = model.PollStatus(
            reachable=model.Reading.YES,
            poll_complete=model.Reading.YES,
            container_census=1,
            observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"),
            runs={"w:run-1": run},
        )
        host = self._host()
        box_stats = stats.BoxStats(host=host, disk=None, cache=(), runs=status.runs, status=status)

        top_payload = json.loads(top.as_json(host, status))
        stats_payload = json.loads(stats.as_json(box_stats))

        assert stats_payload["runs"][0]["provisioning"] == top_payload["runs"][0]["provisioning"]
        assert stats_payload["runs"][0]["provisioning"] is not None


class TestASupersededCorpseDoesNotWearAnotherRunsSignals:
    """cassini-98i4 AC1 at the JSON surface. `superseded_by` is what the poll
    itself can prove -- another run of this worktree took this one's place
    while both are still visible -- and it changes what the rest of the row
    may claim: a displaced corpse's container-derived signals are not its own
    to report.

    `phase` deliberately stays FAILED with the corpse's own exit code. That
    code was read off its own container and is genuinely its; inventing a
    "displaced" phase would state more than this poll proves, and the durable
    displaced answer belongs to `cassini status` (backed by the preserved
    manifest), not to a docker poll that can only see the displacer until it
    is reaped.
    """

    def _host(self) -> top.HostStats:
        return top.HostStats(cores=8, load1=1.0, load5=1.0, mem_total_gb=32.0, mem_used_gb=8.0, psi_cpu=None)

    def _status(self, run: model.RunState) -> model.PollStatus:
        return model.PollStatus(
            reachable=model.Reading.YES,
            poll_complete=model.Reading.YES,
            container_census=1,
            observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"),
            runs={"w:run-1": run},
        )

    def _corpse(self, *, superseded_by: str | None) -> model.RunState:
        return model.RunState(
            observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"),
            containers=(
                _observation(compose_service="postgres", running=False, exit_code=255),
                _observation(compose_service="adcp-server", running=False, exit_code=255),
            ),
            superseded_by=superseded_by,
        )

    def test_the_field_is_additive_and_carries_the_displacer(self) -> None:
        payload = json.loads(top.as_json(self._host(), self._status(self._corpse(superseded_by="run-NEW"))))
        row = payload["runs"][0]

        assert row["superseded_by"] == "run-NEW"
        # Every key a consumer written before this one keyed on is still here.
        for key in ("id", "phase", "run_id", "orphaned", "provisioning", "unhealthy", "reached_work"):
            assert key in row, f"{key} disappeared from the run payload -- this change must be additive"

    def test_an_ordinary_run_says_nothing_about_being_superseded(self) -> None:
        payload = json.loads(top.as_json(self._host(), self._status(self._corpse(superseded_by=None))))
        assert payload["runs"][0]["superseded_by"] is None

    def test_a_superseded_corpse_makes_no_claim_about_containers_that_are_not_its_own(self) -> None:
        """The reported symptom: `provisioning: postgres exited(255); ...` on a
        run whose services those were not. A row that names its displacer must
        not also report that stack as its own diagnosis."""
        superseded = json.loads(top.as_json(self._host(), self._status(self._corpse(superseded_by="run-NEW"))))
        ordinary = json.loads(top.as_json(self._host(), self._status(self._corpse(superseded_by=None))))

        assert ordinary["runs"][0]["provisioning"] is not None, (
            "fixture must exercise a row that WOULD have carried a provisioning string"
        )
        assert superseded["runs"][0]["provisioning"] is None
        # Each field withheld in its OWN existing vocabulary -- the lists stay
        # lists, so a consumer iterating them keeps working and no pinned type
        # contract changes (tests/test_scenario_top.py asserts `unhealthy` is a
        # list over a real poll, and a superseded row is one of the rows it
        # reads).
        assert superseded["runs"][0]["unhealthy"] == []
        assert superseded["runs"][0]["unhealthy_required"] == []

    def test_the_corpses_own_phase_and_exit_are_untouched(self) -> None:
        """Only the container-derived claims are withdrawn. The supervisor's
        own exit code is its own fact and stays reported -- no fabricated
        phase, no invented state."""
        payload = json.loads(top.as_json(self._host(), self._status(self._corpse(superseded_by="run-NEW"))))
        assert payload["runs"][0]["phase"] == self._corpse(superseded_by="run-NEW").phase.value

    def test_stats_once_carries_the_same_field_for_the_same_poll(self) -> None:
        run = self._corpse(superseded_by="run-NEW")
        status = self._status(run)
        host = self._host()
        box_stats = stats.BoxStats(host=host, disk=None, cache=(), runs=status.runs, status=status)

        top_payload = json.loads(top.as_json(host, status))
        stats_payload = json.loads(stats.as_json(box_stats))

        assert stats_payload["runs"][0]["superseded_by"] == top_payload["runs"][0]["superseded_by"] == "run-NEW"
