"""cassini-ry7g.2: the reap and the purge decide from what they were handed.

`lifecycle.py` used to list what it was about to remove itself: the reap read
the compose stacks, the live supervisors, the owned containers and networks,
and the purge read the image list, each through lifecycle's own observer
(docs/architecture/daemon-boundary.md, design step 4). Now `state.py` makes
those reads, `cassini/reap.py` sequences them, and lifecycle's removals are
handed the result as a value: a failed listing is part of that value, so the
removal still names it instead of reading it as an empty box.

Logic tests pass values; the end-to-end case replays scenario `reap`
(tests/engine_scenarios.py), recorded against a real daemon.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from cassini import daemon, lifecycle, reap, reaper, state
from cassini import labels as lbl
from tests import capabilities
from tests import engine_replay as er
from tests import engine_scenarios as sc


def _config(tmp_path):
    config = tmp_path / "docker-config"
    config.mkdir(exist_ok=True)
    return str(config)


def _asked(served) -> list[str]:
    """What reached the daemon, without the CLI's own version handshake."""
    return [f"{x.method} {x.path}" for x in served if not x.path.endswith("/_ping")]


class TestTheReapIsHandedItsObservation:
    def test_the_removal_asks_the_daemon_nothing_but_to_remove(self, monkeypatch, tmp_path):
        """Reads first, by `state.py`; then the removal, which only removes."""
        with er.replayed(monkeypatch, "reap", "expired-slice", config_dir=_config(tmp_path)) as replay:
            observed = state.observe_reap(capabilities.observer(), now=sc.reap_now("expired-slice"))
            read = len(replay.served)
            gone = lifecycle.remove_expired(capabilities.mutator(), observed)
            removals = _asked(replay.served[read:])
        assert gone == ["sa-old-slice"], gone
        assert removals, "the removal sent nothing to the daemon"
        assert all(line.startswith("DELETE ") for line in removals), (
            f"the removal read the daemon itself instead of deciding from what it was handed: {removals}"
        )

    def test_the_sequence_reads_then_removes_in_the_recorded_order(self, monkeypatch, tmp_path):
        """`reap.reap_expired` is the reap every caller runs, over the whole
        recording, strictly: every recorded question asked, none invented."""
        with er.replayed(monkeypatch, "reap", "expired-corpse", config_dir=_config(tmp_path)):
            gone = reap.reap_expired(capabilities.observer(), capabilities.mutator(), now=sc.reap_now("expired-corpse"))
        assert gone == ["sa-aaa-supervisor-oldrun1"], gone

    def test_a_failed_listing_is_named_from_the_value_and_nothing_is_asked(self, monkeypatch, tmp_path):
        """The listing's failure travels in the observation, so the removal
        names it with the sentence the reap always used, and removes nothing."""
        observed = state.ReapObservation(now=None, candidates_error=RuntimeError("daemon unreachable"))
        seen: list[tuple[str, BaseException]] = []
        with er.nothing_asked(monkeypatch, config_dir=_config(tmp_path)):
            gone = lifecycle.remove_expired(capabilities.mutator(), observed, on_error=lambda w, e: seen.append((w, e)))
        assert gone == []
        assert [(w, str(e)) for w, e in seen] == [("listing expired resources", "daemon unreachable")]

    def test_one_now_governs_every_check_because_the_observation_carries_it(self, monkeypatch, tmp_path):
        """The plan's clock is the observation's: a slice that started two
        hours before the observation's `now` is condemned, though the real
        clock would put that start a century in the future, and though its
        label promises another hour (cassini-rmo4.2: the label decides
        nothing)."""
        observed_at = datetime(2126, 1, 1, tzinfo=timezone.utc)
        labels = lbl.build(
            role=lbl.Role.SLICE,
            wid="sa-aaa",
            worktree="w",
            branch="main",
            run_id="r1",
            kind=lbl.Kind.TEST,
            ttl=timedelta(hours=3),
            now=observed_at - timedelta(hours=2),
        )
        started = observed_at - timedelta(hours=2)
        stale = reaper.Candidate(name="sa-aaa-slice-r1", labels=labels, running=True, started_at=started)
        observed = state.ReapObservation(now=observed_at, stacks=[], live=set(), candidates=[stale])
        doomed = lifecycle.expired_by(observed)
        assert [c.name for c in doomed] == ["sa-aaa-slice-r1"]


class TestThePurgeIsHandedItsListing:
    def test_a_failed_image_listing_is_refused_by_name_and_nothing_is_asked(self, monkeypatch, tmp_path):
        listed = daemon.ImageListing(refs=None, detail="Cannot connect to the Docker daemon")
        with er.nothing_asked(monkeypatch, config_dir=_config(tmp_path)):
            try:
                lifecycle.remove_stale_images(capabilities.mutator(), listed, active_wids=set())
            except RuntimeError as exc:
                refused = str(exc)
            else:  # pragma: no cover - the assertion below says why
                refused = ""
        assert "Cannot connect to the Docker daemon" in refused, refused
