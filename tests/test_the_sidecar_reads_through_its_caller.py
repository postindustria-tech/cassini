"""cassini-ry7g.2: the sidecar's reads are made by the sequence that writes it.

Ensuring a worktree's sidecar reads between its writes: the warm container is
looked up, a cold one's name is cleared, and only THEN is the network probed,
because removing the cold sidecar is what frees the network's last endpoint.
`lifecycle.py` holds a mutator and no observer
(docs/architecture/daemon-boundary.md, design step 4), so the sequence lives
in `cassini/sidecar.py`, handed both capabilities; lifecycle plans the pair
and makes each write from the observation it is handed.
"""

from __future__ import annotations

import pytest

from cassini import daemon, lifecycle, sidecar
from tests import capabilities
from tests import engine_replay as er

DB = lifecycle.DbFacts(image="postgres:17-alpine", user="u", password="p", db="d", tmpfs_size="1g")


def _config(tmp_path):
    config = tmp_path / "docker-config"
    config.mkdir(exist_ok=True)
    return str(config)


class TestThePairIsPlannedFromValues:
    def test_planning_asks_the_daemon_nothing(self, monkeypatch, tmp_path):
        with er.nothing_asked(monkeypatch, config_dir=_config(tmp_path)):
            pair = lifecycle.plan_sidecar("sa-abc", worktree="w", db=DB, publish=True)
        assert (pair.net, pair.pg) == ("sa-abc-net", "sa-abc-pg")
        assert pair.spec.publish is True
        assert pair.spec.network == pair.net

    def test_a_caller_with_no_database_facts_is_refused_before_any_question(self, monkeypatch, tmp_path):
        with er.nothing_asked(monkeypatch, config_dir=_config(tmp_path)), pytest.raises(ValueError):
            sidecar.ensure_sidecar(
                capabilities.observer(), capabilities.mutator(), "sa-abc", worktree="w", base=str(tmp_path)
            )

    def test_a_network_is_replaced_only_when_the_probe_saw_nothing_attached(self, monkeypatch, tmp_path):
        """A failed probe (`rows is None`) is not "nothing attached": the
        removal is decided from the value, and a failed one asks nothing."""
        pair = lifecycle.plan_sidecar("sa-abc", worktree="w", db=DB, publish=False)
        with er.nothing_asked(monkeypatch, config_dir=_config(tmp_path)):
            lifecycle.replace_pre_migration_network(
                capabilities.mutator(),
                pair,
                None,  # type: ignore[arg-type] -- never read when the probe failed
                daemon.Listing(rows=None, detail="probe failed"),
            )
