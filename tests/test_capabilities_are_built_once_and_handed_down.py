"""cassini-ry7g.3: a capability arrives as an argument or not at all.

`daemon.observer()` and `daemon.mutator()` are factories, so "was this module
handed the ability to reach the daemon?" is answerable from its call graph
(docs/architecture/daemon-boundary.md, design step 5). That holds only if an
entry point builds each capability once per invocation and passes it down,
and no module builds one for itself when it is imported.
"""

from __future__ import annotations

import importlib

import pytest
from typer.testing import CliRunner

from cassini import daemon, kill, main, model, stats_app
from tests import capabilities
from tests.package_scan import dotted, modules


def _held_at_import() -> dict[str, list[str]]:
    """Import name -> the capabilities it holds, over every module in the
    package, subpackages included (`cassini.fleet.probe`)."""
    held: dict[str, list[str]] = {}
    for path in modules():
        name = dotted(path)
        module = importlib.import_module(name)
        names = [n for n, v in vars(module).items() if isinstance(v, (daemon.Observer, daemon.Mutator))]
        if names:
            held[name] = names
    return held


def test_no_module_builds_a_capability_when_it_is_imported():
    held = _held_at_import()
    assert not held, (
        f"{held} hold a daemon capability built at import. Take it as a parameter from the entry "
        "point that builds it once per invocation (main.py, stats_app's __main__, the supervisor)."
    )


def test_a_capability_held_by_a_fleet_module_is_found(monkeypatch):
    """The scan imports subpackages (cassini-2i57.2), and names a fleet
    module by its fleet-qualified import name."""
    from cassini.fleet import probe

    monkeypatch.setattr(probe, "_OBSERVER", capabilities.observer(), raising=False)

    assert _held_at_import()["cassini.fleet.probe"] == ["_OBSERVER"]


@pytest.fixture
def built(monkeypatch):
    """Every capability this invocation builds, in order."""
    made: list[object] = []
    real_observer, real_mutator = capabilities.observer, capabilities.mutator

    def observer() -> daemon.Observer:
        made.append(real_observer())
        return made[-1]  # type: ignore[return-value]

    def mutator() -> daemon.Mutator:
        made.append(real_mutator())
        return made[-1]  # type: ignore[return-value]

    monkeypatch.setattr(daemon, "observer", observer)
    monkeypatch.setattr(daemon, "mutator", mutator)
    return made


def _no_runs() -> model.PollStatus:
    return model.PollStatus(
        reachable=model.Reading.YES,
        poll_complete=model.Reading.YES,
        container_census=0,
        observed_at=model.DaemonTime(info={"SystemTime": "2026-11-23T09:00:00.000000000Z"}),
        runs={},
    )


def test_cassini_kill_builds_each_capability_once_and_hands_it_down(monkeypatch, built):
    handed: list[tuple[object, object]] = []

    def kill_run(observer, mutator, wid, **_kw):
        handed.append((observer, mutator))
        return kill.Killed(wid=wid, supervisors=("abc123",))

    monkeypatch.setattr(main.state, "list_runs", lambda *a, **k: _no_runs())
    monkeypatch.setattr(kill, "kill_run", kill_run)

    result = CliRunner().invoke(main.app, ["kill", "sa-abc"])

    assert result.exit_code == 0, result.output
    assert [type(c) for c in built] == [daemon.Observer, daemon.Mutator], built
    assert handed == [(built[0], built[1])], "kill_run was not handed the capabilities this invocation built"


@pytest.mark.parametrize("command", ["stats", "top"])
def test_cassini_stats_hands_its_one_observer_to_the_box_reading(monkeypatch, built, command):
    """`cassini stats --once` (and `top`, which forwards to it) reads the box's
    cache through `state.system_df(observer)`; the observer is the one this
    invocation built, not one a module made for itself at import."""
    read_with: list[object] = []

    def box_stats(observer):
        read_with.append(observer)
        return "the box"

    monkeypatch.setattr(stats_app, "box_stats", box_stats)
    monkeypatch.setattr(stats_app, "as_json", lambda stats: "{}")

    result = CliRunner().invoke(main.app, [command, "--once"] if command == "stats" else [command])

    assert result.exit_code == 0, result.output
    observers = [c for c in built if isinstance(c, daemon.Observer)]
    assert len(observers) == 1, f"one invocation built {len(observers)} observers"
    assert read_with == observers, "the box reading did not use the observer this invocation built"


def test_cassini_is_live_hands_its_one_observer_to_the_poll(monkeypatch, built):
    """The poll is an `Observer` question (cassini-ry7g.6): `cassini is-live`
    builds one observer and the liveness poll reads through it."""
    asked_with: list[object] = []

    def is_live(observer, wid, *, kind=None):
        asked_with.append(observer)
        return False

    monkeypatch.setattr(main.state, "is_live", is_live)

    result = CliRunner().invoke(main.app, ["is-live", "sa-abc"])

    assert result.exit_code == 1, result.output
    observers = [c for c in built if isinstance(c, daemon.Observer)]
    assert len(observers) == 1, f"one invocation built {len(observers)} observers"
    assert asked_with == observers, "the poll did not read through the observer this invocation built"


def test_cassini_top_once_hands_its_one_observer_to_the_poll(monkeypatch, built):
    """`cassini top --once` polls through `state.poll_with(observer, ...)` with
    the observer the command built, not one a module made for itself."""
    asked_with: list[object] = []

    def poll_with(observer, *, include_disk=False):
        asked_with.append(observer)
        return "", _no_runs()

    monkeypatch.setattr(main.state, "poll_with", poll_with)

    result = CliRunner().invoke(main.app, ["top", "--once"])

    assert result.exit_code == 0, result.output
    observers = [c for c in built if isinstance(c, daemon.Observer)]
    assert len(observers) == 1, f"one invocation built {len(observers)} observers"
    assert asked_with == observers, "the poll did not read through the observer this invocation built"


def test_the_supervisor_builds_its_observer_once_at_start_and_hands_it_to_the_run(monkeypatch, built):
    """The supervisor is an entry point of its own: a process on the box that no
    main.py command hands anything to. It builds its capability once, in
    `main()`, and the run it starts reads the box through that object."""
    from cassini import supervisor

    handed: list[object] = []

    def run(*, observer, **_kw):
        handed.append(observer)
        return 0

    monkeypatch.setattr(supervisor, "run", run)
    monkeypatch.setattr(
        "sys.argv",
        ["cassini-supervisor", "--run-id", "r1", "--wid", "sa-abc", "--base", "/b", "--workdir", "/w", "--", "true"],
    )

    with pytest.raises(SystemExit) as exited:
        supervisor.main()

    assert exited.value.code == 0
    observers = [c for c in built if isinstance(c, daemon.Observer)]
    assert len(observers) == 1, f"one supervisor start built {len(observers)} observers"
    assert handed == observers, "the run was not handed the observer its supervisor built"


def test_cassini_reap_builds_each_capability_once_and_hands_it_to_every_step(monkeypatch, built):
    """`cassini reap` reaps, purges and reports foreign stacks. Each step is
    handed the observer and mutator this invocation built, the same objects."""
    from cassini import reap

    handed: list[tuple[str, tuple[object, ...]]] = []

    def reap_expired(observer, mutator, **_kw):
        handed.append(("reap", (observer, mutator)))
        return []

    def purge_stale_data(observer, mutator, **_kw):
        handed.append(("purge", (observer, mutator)))
        return []

    def foreign_compose_projects(observer):
        handed.append(("foreign", (observer,)))
        return []

    monkeypatch.setattr(reap, "reap_expired", reap_expired)
    monkeypatch.setattr(reap, "purge_stale_data", purge_stale_data)
    monkeypatch.setattr(main.state, "foreign_compose_projects", foreign_compose_projects)

    result = CliRunner().invoke(main.app, ["reap"])

    assert result.exit_code == 0, result.output
    assert [type(c) for c in built] == [daemon.Observer, daemon.Mutator], built
    observer, mutator = built
    assert handed == [
        ("reap", (observer, mutator)),
        ("purge", (observer, mutator)),
        ("foreign", (observer,)),
    ], handed
