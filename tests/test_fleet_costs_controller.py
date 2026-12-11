"""The real fixed SSH reader and CLI consume a temporary authoritative history."""

import json
import os
import shlex
import subprocess
import sys

import pytest
from typer.testing import CliRunner

from cassini import runtime
from cassini.fleet import cli, context, journal_history, transitions
from cassini.fleet.journal import JsonlJournal
from tests.test_fleet_costs import START, charge, resource, use


@pytest.fixture
def source(tmp_path, monkeypatch):
    configured = tmp_path / "fleet.toml"
    configured.write_text('controller_host = "cassini-controller"\n[[machine]]\nname = "example"\nmax_runs = 1\n')
    monkeypatch.setenv("CASSINI_FLEET_CONFIG", str(configured))
    path = tmp_path / "controller" / "fleet-journal.jsonl"
    path.parent.mkdir()
    monkeypatch.setenv("CASSINI_FLEET_JOURNAL", str(path))
    calls = []

    def transport(command, **kwargs):
        calls.append((command, kwargs))
        assert kwargs["host"] == "cassini-controller"
        assert kwargs["pin_docker"] is False
        argv = shlex.split(command)
        assert argv[:2] == ["python3", "-c"]
        return subprocess.run(
            [sys.executable, *argv[1:]],
            input=kwargs["input"],
            capture_output=True,
            text=True,
            timeout=kwargs["timeout"],
            env=dict(os.environ),
        )

    monkeypatch.setattr(runtime, "_run_remote", transport)
    monkeypatch.setattr(context, "_provider", lambda *_: pytest.fail("cost reports must not ask a provider"))
    r = resource()
    records = [
        transitions.billing_resource_line(r),
        transitions.billing_usage_line(use(r, "alice", 0, 120)),
        transitions.billing_charge_line(charge(r)),
    ]
    path.write_text("\n".join(json.dumps(row) for row in records) + "\n")
    return path, calls


@pytest.mark.parametrize("group", ["run", "project", "day", "server"])
def test_actual_cli_remote_reader_outputs_exact_json_and_grouping(source, group):
    path, calls = source
    result = CliRunner().invoke(cli.app, ["costs", "--by", group, "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["totals"] == {"USD": "7.20"}
    assert data["complete"] is True
    assert len(calls) == 1
    assert json.loads(calls[0][1]["input"]) == {"operation": "costs-history", "version": 1}
    expected = {"run": "alice", "project": "alpha", "day": START.date().isoformat(), "server": "pool-1"}[group]
    assert data["groups"][0]["key"] == expected


def test_malformed_record_is_not_a_fake_complete_bill(source):
    path, calls = source
    with path.open("a") as handle:
        handle.write("{torn\n")
    result = CliRunner().invoke(cli.app, ["costs", "--json"])
    assert result.exit_code == 1
    data = json.loads(result.stdout)
    assert data["totals"] == {"USD": "7.20"}
    assert not data["complete"]
    assert "1 malformed" in data["issues"][0]


def test_symlink_canonical_legacy_and_numeric_rotation_order(tmp_path):
    target = tmp_path / "target" / "fleet-journal.jsonl"
    target.parent.mkdir()
    alias = tmp_path / "alias.jsonl"
    alias.symlink_to(target)
    (tmp_path / "alias.20261125T000000Z.jsonl").write_text('{"number":1}\n')
    (target.parent / "fleet-journal.20261125T000000Z-10.jsonl").write_text('{"number":10}\n')
    (target.parent / "fleet-journal.20261125T000000Z-2.jsonl").write_text('{"number":2}\n')
    target.write_text('{"number":99}\n')
    assert [row["number"] for row in JsonlJournal(alias).history()] == [1, 2, 10, 99]


def test_history_bound_and_unstable_snapshot_fail_explicitly(source, monkeypatch):
    path, _ = source
    monkeypatch.setattr(journal_history, "MAX_BYTES", 1)
    with pytest.raises(OSError, match="bound"):
        JsonlJournal(path).history()


@pytest.mark.parametrize("arguments", [["--by", "owner"], ["--since", "2026-99-45"], ["--since", "2026-1-2"]])
def test_bad_options_are_refused_before_any_reader(source, arguments):
    _, calls = source
    result = CliRunner().invoke(cli.app, ["costs", *arguments, "--json"])
    assert result.exit_code == 2
    assert calls == []


def test_fixed_reader_refuses_extra_paths_or_code(source):
    _, _ = source
    script = journal_history.__file__
    done = subprocess.run(
        [sys.executable, script],
        input=json.dumps({"operation": "costs-history", "version": 1, "path": "/etc/passwd"}),
        text=True,
        capture_output=True,
    )
    assert done.returncode != 0
    assert not done.stdout
