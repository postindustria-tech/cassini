"""cassini-ry7g.2: a launch's reads are made by the sequence that writes.

A launch reaps, then looks up the worktree's ownership, lists what previous
runs left, and reads its compose stack's projects, containers, networks and
volumes, each before its own removal, and only then starts the supervisor.
`lifecycle.py` holds a mutator and no observer
(docs/architecture/daemon-boundary.md, design step 4), so the sequence lives
in `cassini/launch.py`, handed both capabilities by the command that built
them; lifecycle decides and writes from the values it is handed.
"""

from __future__ import annotations

from cassini import labels as lbl
from cassini import launch, lifecycle, model
from tests import capabilities
from tests import engine_replay as er


def _config(tmp_path):
    config = tmp_path / "docker-config"
    config.mkdir(exist_ok=True)
    return str(config)


class TestTheLaunchDecidesFromValues:
    def test_the_supervisor_spec_asks_the_daemon_nothing(self, monkeypatch, tmp_path):
        monkeypatch.setattr(lifecycle, "runtime_docker_socket", lambda: "/var/run/docker.sock")
        with er.nothing_asked(monkeypatch, config_dir=_config(tmp_path)):
            spec = lifecycle.supervisor_spec(
                wid="sa-abc",
                worktree="w",
                branch="main",
                run_id="r" * 32,
                base="/srv/sa-runs",
                workdir="/srv/sa-runs/sa-abc",
                suites=("unit",),
                command=["true"],
                max_parallel=5,
                forward={},
                kind=lbl.Kind.RUN,
                box=None,
                required_services=(),
                provisioning_services=(),
                daemon_name="the-verified-daemon",
                image="sha256:" + "a" * 64,
                machine_max_runs=None,
                idle_timeout_minutes=None,
            )
        assert spec.expected_daemon == "the-verified-daemon"
        assert spec.image == "sha256:" + "a" * 64
        assert spec.labels[lbl.WID] == "sa-abc"

    def test_no_supervisor_of_its_own_means_no_running_full_run(self):
        assert lifecycle.running_full_run(model.Attribution(wid="sa-abc"), lbl.Kind.RUN) is None

    def test_a_slice_never_attaches_to_a_running_full_run(self):
        assert lifecycle.running_full_run(model.Attribution(wid="sa-abc"), lbl.Kind.TEST) is None


class TestTheLaunchIsHandedItsCapabilities:
    def test_launch_hands_start_run_the_capabilities_it_was_handed(self, monkeypatch):
        observer, mutator = capabilities.observer(), capabilities.mutator()
        handed: list[tuple[object, object]] = []

        def start_run(obs, mut, **kw):
            handed.append((obs, mut))
            return f"{kw['wid']}-supervisor-x"

        monkeypatch.setattr(launch, "start_run", start_run)
        monkeypatch.setattr(launch.launchstamp, "record", lambda *a, **k: None)
        # The box copy and preflight are never reached with start_run stood in
        # for; stubbed anyway, as every launching test file must
        # (tests/test_guards_push_box_copy_stub_required.py).
        monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
        monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
        launched = launch.launch(
            observer,
            mutator,
            kind=lbl.Kind.TEST,
            wid="sa-abc",
            worktree="w",
            branch=None,
            base="/b",
            workdir="/w",
            suites=("unit",),
            command=["true"],
        )
        assert handed == [(observer, mutator)]
        assert launched.name == "sa-abc-supervisor-x"
        assert len(launched.run_id) == 32
