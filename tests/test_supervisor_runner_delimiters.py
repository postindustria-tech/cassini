"""The supervisor owns one leading option separator, never runner separators."""

from __future__ import annotations

import sys

import pytest

from cassini import supervisor


@pytest.mark.parametrize(
    "command",
    [
        ["runner", "bdd_e2e", "--", "-k", "two words"],
        ["runner", "--", "bdd_e2e", "--", "--help", "--", "--run-id", "runner-owned"],
        ["runner", "--", "--"],
        ["runner", "plain"],
    ],
)
def test_supervisor_entrypoint_removes_only_its_own_separator(monkeypatch, tmp_path, command):
    seen = []
    monkeypatch.setattr(supervisor, "run", lambda **request: seen.append(request["command"]) or 0)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "cassini-supervisor",
            "--run-id",
            "request-id",
            "--wid",
            "wid",
            "--base",
            str(tmp_path),
            "--workdir",
            str(tmp_path),
            "--",
            *command,
        ],
    )
    with pytest.raises(SystemExit) as result:
        supervisor.main()
    assert result.value.code == 0
    assert seen == [command]
