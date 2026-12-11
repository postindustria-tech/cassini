"""cassini-ry7g.2: a slice's verdicts are read by the sequence that ran it.

A slice creates its tests container, then asks docker whether the memory
ceiling killed it and what pytest said, then removes it: a read that has to
come after a write. `lifecycle.py` holds a mutator and no observer
(docs/architecture/daemon-boundary.md, design step 4), so the sequence lives
in `cassini/slices.py`, which is handed both capabilities by the supervisor
that built them; lifecycle plans the container, removes it and grades what
came back, from values.

Logic tests pass values; the slice itself replays scenario slice-exits
(tests/engine_scenarios.py), recorded against a real daemon.
"""

from __future__ import annotations

import pathlib
import tempfile
from datetime import datetime, timedelta, timezone

import pytest

from cassini import daemon, lifecycle, slices, supervisor
from cassini import labels as lbl
from tests import capabilities
from tests import engine_replay as er
from tests import engine_scenarios as sc


def _config(tmp_path):
    config = tmp_path / "docker-config"
    config.mkdir(exist_ok=True)
    return str(config)


class TestTheSliceIsPlannedAndGradedFromValues:
    def test_planning_a_slice_asks_the_daemon_nothing(self, monkeypatch, tmp_path):
        with er.nothing_asked(monkeypatch, config_dir=_config(tmp_path)):
            planned = lifecycle.plan_slice(
                wid="sa-abc",
                worktree="w",
                branch="main",
                run_id="r1",
                workdir="/srv/sa-tests/sa-abc",
                command=["pytest"],
                image="sha256:" + "a" * 64,
                network=None,
                db=None,
                env=None,
            )
        assert planned.spec.name.startswith("sa-abc-slice-"), planned.spec.name
        assert planned.labels == planned.spec.labels

    def test_a_kill_past_its_derived_expiry_with_no_container_left_reads_as_the_reaper(self):
        """cassini-rmo4.2: the verdict asks the reaper's own derivation of the
        slice's own start, so the reaper and the record cannot disagree."""
        started = datetime(2999, 1, 1, tzinfo=timezone.utc)
        ttl = lbl.TTL_BY_ROLE[lbl.Role.SLICE]
        gone = daemon.OomReading(said="")
        got = lifecycle.slice_exit(137, said=gone, started_at=started, died_at=started + ttl, logged=(None, None))
        assert got.reaped_at_ttl is True
        assert got.expiry == (started + ttl).isoformat()

    def test_a_kill_a_second_inside_its_derived_expiry_is_not_the_reaper(self):
        started = datetime(2999, 1, 1, tzinfo=timezone.utc)
        ttl = lbl.TTL_BY_ROLE[lbl.Role.SLICE]
        got = lifecycle.slice_exit(
            137,
            said=daemon.OomReading(said=""),
            started_at=started,
            died_at=started + ttl - timedelta(seconds=1),
            logged=(None, None),
        )
        assert got.reaped_at_ttl is False
        assert got.expiry == (started + ttl).isoformat()

    def test_a_kill_whose_start_was_never_read_claims_nothing(self):
        """No start, no expiry: the reaper never condemns what it cannot
        time, and the record does not guess that it did, whatever the label
        stamped at launch says."""
        got = lifecycle.slice_exit(
            137,
            said=daemon.OomReading(said=""),
            started_at=None,
            died_at=datetime(2999, 1, 1, tzinfo=timezone.utc),
            logged=(None, None),
        )
        assert got.reaped_at_ttl is None
        assert got.expiry is None


class TestTheSliceLeavesNoScratchBehind:
    def test_a_plan_that_refuses_removes_the_cidfiles_directory(self, monkeypatch, tmp_path):
        """cassini-rmo4.2: the slice makes a private directory for the docker
        CLI's cidfile before it plans the container. A plan that refuses (a
        network but no database facts to build its DSN from) must not leave
        that directory in the box's temporary space, one per refused slice."""
        scratch_root = tmp_path / "tmp"
        scratch_root.mkdir()
        monkeypatch.setattr(tempfile, "tempdir", str(scratch_root))
        kwargs = sc.slice_kwargs("networked", str(tmp_path)) | {"db": None}
        with (
            er.nothing_asked(monkeypatch, config_dir=_config(tmp_path)),
            sc.slice_stand_ins("networked"),
            pytest.raises(ValueError, match="run_slice_supervised"),
        ):
            slices.run_slice_supervised(capabilities.observer(), capabilities.mutator(), **kwargs)
        assert list(scratch_root.iterdir()) == [], (
            f"a refused slice left its scratch behind: {list(scratch_root.iterdir())}"
        )


class TestTheStartReadStopsOnceTheRunHasReturned:
    def test_a_container_created_but_never_started_is_asked_a_few_times_not_for_ten_seconds(self, tmp_path):
        """cassini-rmo4.2. The slice's own read of its start asks until Docker
        reports one, but a container `docker run` created and then failed to
        start never will: once the run has returned, the read stops after a
        few more answers instead of asking out its ten seconds, and the
        `finally` that asks for its answer again does not wait twice.

        The capabilities are stand-ins handed in, not a replaced transport:
        the run writes its cidfile as the docker CLI does after a create, then
        fails the way a refused start does, and the daemon keeps answering
        Go's zero time for the start."""
        asked: list[str] = []

        class CreatedNeverStarted:
            def start_time(self, name: str) -> str:
                asked.append(name)
                return "0001-01-01T00:00:00Z"

        class CreatesThenFailsToStart:
            def run_slice(self, spec):
                pathlib.Path(spec.cidfile).write_text("0123456789ab")
                raise RuntimeError("docker: Error response from daemon: failed to start the container")

            def remove_leftover_container(self, name: str, *, because: str) -> bool:
                return True

        with sc.slice_stand_ins("exit-0"), pytest.raises(RuntimeError, match="failed to start"):
            slices.run_slice_supervised(
                CreatedNeverStarted(), CreatesThenFailsToStart(), **sc.slice_kwargs("exit-0", str(tmp_path))
            )
        assert 1 <= len(asked) <= slices.READS_AFTER_RETURN + 1, (
            f"a container that will never start was asked about {len(asked)} times after its run returned"
        )


class TestTheSliceRunsThroughTheCapabilitiesItIsHanded:
    def test_a_slice_replays_strictly_through_the_handed_capabilities(self, monkeypatch, tmp_path):
        """Every recorded question asked, none invented, through the observer
        and mutator passed in."""
        with (
            er.replayed(
                monkeypatch, "slice-exits", "exit-1", subst={"<tmp>": str(tmp_path)}, config_dir=_config(tmp_path)
            ),
            sc.slice_stand_ins("exit-1"),
        ):
            got = slices.run_slice_supervised(
                capabilities.observer(), capabilities.mutator(), **sc.slice_kwargs("exit-1", str(tmp_path))
            )
        assert got.returncode == 1, got

    def test_the_supervisor_hands_the_slice_the_capabilities_it_was_handed(self, monkeypatch, tmp_path):
        observer, mutator = capabilities.observer(), capabilities.mutator()
        handed: list[tuple[object, object]] = []

        def run_slice_supervised(obs, mut, **_kw):
            handed.append((obs, mut))
            return lifecycle.SliceExit(returncode=0, oom_killed=None)

        monkeypatch.setattr(slices, "run_slice_supervised", run_slice_supervised)
        supervisor.run(
            observer=observer,
            mutator=mutator,
            run_id="r1",
            wid="sa-abc",
            base=str(tmp_path / "base"),
            workdir=str(tmp_path / "work"),
            suites=("unit",),
            command=["pytest"],
            slice_suite="unit",
            needs_db=False,
        )
        assert handed == [(observer, mutator)], handed
