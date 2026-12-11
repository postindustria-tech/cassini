"""Backup failures must never leave the guest frozen without its watchdog."""

import runpy
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).parents[1] / "scripts/controller-vm"


class Watchdog:
    def __init__(self):
        self.terminated = False
        self.waited = False

    def terminate(self):
        self.terminated = True

    def wait(self):
        self.waited = True


class Domain:
    def __init__(self, *, failure=None, completion=3):
        self.calls = []
        self.failure = failure
        self.completion = completion
        self.completed_queries = 0

    def fsFreeze(self):
        self.calls.append("freeze")
        if self.failure == "freeze":
            raise RuntimeError("freeze response failed")

    def backupBegin(self, xml, checkpoint, flags):
        self.calls.append("begin")
        if self.failure == "begin":
            raise RuntimeError("backup did not start")

    def fsThaw(self):
        self.calls.append("thaw")
        if self.failure == "thaw":
            raise RuntimeError("thaw response failed")

    def jobStats(self, flags=0):
        if flags:
            self.completed_queries += 1
            return {"type": self.completion if self.completed_queries > 1 else 0}
        return {"type": 0}


@pytest.fixture
def backup(monkeypatch):
    libvirt = SimpleNamespace(
        libvirtError=RuntimeError, VIR_DOMAIN_JOB_NONE=0, VIR_DOMAIN_JOB_COMPLETED=3, VIR_DOMAIN_JOB_STATS_COMPLETED=1
    )
    monkeypatch.setitem(sys.modules, "libvirt", libvirt)
    return runpy.run_path(str(SCRIPTS / "backup.py"))


def test_snapshot_is_started_while_frozen_and_thawed_before_waiting(backup):
    domain, watchdog = Domain(), Watchdog()
    backup["begin_live_backup"](domain, "<domainbackup/>", 30, watchdog_factory=lambda *a, **k: watchdog)
    assert domain.calls == ["freeze", "begin", "thaw"]
    assert watchdog.terminated and watchdog.waited


def test_failed_backup_start_still_thaws_guest(backup):
    domain, watchdog = Domain(failure="begin"), Watchdog()
    with pytest.raises(RuntimeError, match="did not start"):
        backup["begin_live_backup"](domain, "<domainbackup/>", 30, watchdog_factory=lambda *a, **k: watchdog)
    assert domain.calls == ["freeze", "begin", "thaw"]
    assert watchdog.terminated


@pytest.mark.parametrize("failure", ["freeze", "thaw"])
def test_uncertain_freeze_state_leaves_external_thaw_watchdog_running(backup, failure):
    domain, watchdog = Domain(failure=failure), Watchdog()
    with pytest.raises(RuntimeError, match="response failed"):
        backup["begin_live_backup"](domain, "<domainbackup/>", 30, watchdog_factory=lambda *a, **k: watchdog)
    assert not watchdog.terminated and not watchdog.waited


def test_a_failed_completed_job_never_reports_a_successful_backup(backup):
    domain, watchdog = Domain(completion=4), Watchdog()
    with pytest.raises(RuntimeError, match="did not complete successfully"):
        backup["begin_live_backup"](domain, "<domainbackup/>", 30, watchdog_factory=lambda *a, **k: watchdog)
    assert domain.calls[-1] == "thaw" and watchdog.terminated


def test_hook_install_is_idempotent_and_preserves_existing_backup_settings(tmp_path):
    install = runpy.run_path(str(SCRIPTS / "install-backup-hook.py"))["install"]
    original = '#!/bin/bash\nBACKUP_PATHS=("/etc/caddy/Caddyfile")\nEXCLUDES=(\n)\nKEEP_DAILY=7\n'
    prehook = '#!/bin/bash\necho "existing database dump"\necho "[pre-hook] Done."\n'
    (tmp_path / "backup.sh").write_text(original)
    (tmp_path / "pre-backup.sh").write_text(prehook)
    source = tmp_path / "source.py"
    source.write_text("print('backup')\n")
    install(tmp_path, source, apply=False)
    assert (tmp_path / "pre-backup.sh").read_text() == prehook
    install(tmp_path, source, apply=True)
    first = (tmp_path / "pre-backup.sh").read_text()
    install(tmp_path, source, apply=True)
    assert (tmp_path / "pre-backup.sh").read_text() == first
    assert first.count("# BEGIN CASSINI CONTROLLER VM BACKUP") == 1
    assert "existing database dump" in first
    assert (tmp_path / "backup.sh.pre-cassini-controller").read_text() == original
    changed = (tmp_path / "backup.sh").read_text()
    assert 'BACKUP_PATHS=("/etc/caddy/Caddyfile")' in changed and "KEEP_DAILY=7" in changed
    assert "*.incomplete" in changed
