"""Detached preparation crosses real process and inherited-flock boundaries."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from cassini import main
from cassini.fleet import launching
from tests.fleet_world import busy, pool

_CUSTOMIZE = """
import json,os,time
from pathlib import Path
from types import SimpleNamespace
from cassini import main,boxslots,launchstamp,runtime,slots
from cassini.fleet import fake
from tests.fleet_world import IDLE

root=Path(os.environ['PREPARATION_TEST_ROOT'])
if os.environ.get(runtime.PREPARATION_ID_ENV):
    fd=int(os.environ[runtime.PREPARATION_FD_ENV])
    held=os.fstat(fd)
    (root/'worker-process.json').write_text(json.dumps({
        'wid':os.environ[runtime.PREPARATION_WID_ENV],
        'run_id':os.environ[runtime.PREPARATION_ID_ENV],
        'pid':os.getpid(), 'session':os.getsid(0),
        'lock_dev':held.st_dev, 'lock_ino':held.st_ino,
        'cwd':os.getcwd(), 'literal_env':os.environ.get('PREPARATION_LITERAL_DATA'),
    }))
original=fake.FakeProvider.create_server
def create(self,request):
    server=original(self,request)
    (root/'provider-entered').write_text(server.name)
    until=time.monotonic()+15
    while not (root/'provider-release').exists() and os.environ.get('PREPARATION_TEST_MODE')!='cancel':
        if time.monotonic()>until:
            raise RuntimeError('test provider barrier was not released')
        time.sleep(.01)
    path=Path(os.environ['CASSINI_FLEET_FAKE'])
    world=json.loads(path.read_text())
    world['machines']['fleet-'+server.name]=IDLE
    path.write_text(json.dumps(world))
    return server
fake.FakeProvider.create_server=create
event_note=main._note_placement
def note_event(event,*args):
    event_note(event,*args)
    if os.environ.get('PREPARATION_TEST_MODE')=='cancel' and isinstance(event,main.fleet_placement.Waiting):
        (root/'probe-entered').touch()
        until=time.monotonic()+15
        while not (root/'provider-release').exists():
            if time.monotonic()>until:
                raise RuntimeError('test provisioning barrier was not released')
            time.sleep(.01)
main._note_placement=note_event
boxslots.reserve=lambda base,run_id,**kw: slots.Reservation(0,run_id,time.time())
boxslots.release=lambda *args,**kw: None
main.state.is_live=lambda *args,**kw: False
if os.environ.get('PREPARATION_TEST_MODE')=='attach':
    main.state.is_live=lambda *args,**kw: True
    main.state.resolve_supervisor=lambda *args,**kw: main.state.SupervisorMatch(ids=('live-supervisor',))
main.sync_mod.sync_tree=lambda *args,**kw: None
def launch(*args,**kw):
    if os.environ.get('PREPARATION_TEST_MODE')=='fail':
        raise RuntimeError('forced preparation failure')
    (root/'launched-command.json').write_text(json.dumps(kw['command']))
    if os.environ.get('PREPARATION_TEST_MODE')=='execute-runner':
        import sys
        from cassini import lifecycle,supervisor
        lifecycle.runtime_docker_socket=lambda: '/tmp/test-owned-docker.sock'
        spec=lifecycle.supervisor_spec(
            wid=kw['wid'],worktree=kw['worktree'],branch=kw.get('branch'),run_id=kw['run_id'],
            base=kw['base'],workdir=kw['workdir'],suites=kw['suites'],command=kw['command'],
            max_parallel=1,forward={},kind=kw['kind'],box=kw.get('box'),required_services=(),
            provisioning_services=(),daemon_name='isolated-runner-proof',image='sha256:test-owned',
            machine_max_runs=1,idle_timeout_minutes=None)
        (root/'supervisor-spec-command.json').write_text(json.dumps(spec.command))
        def execute(**request):
            (root/'supervisor-executed-command.json').write_text(json.dumps(request['command']))
            env=dict(os.environ)
            for key in (runtime.PREPARATION_FD_ENV,runtime.PREPARATION_WID_ENV,runtime.PREPARATION_ID_ENV,'PYTHONPATH'):
                env.pop(key,None)
            code,_=supervisor._tee_command(request['command'],cwd=str(root),env=env,
                log_path=str(root/'runner.log'),banner='isolated real runner execution')
            return code
        supervisor.run=execute
        sys.argv=['cassini-supervisor',*spec.command]
        try:
            supervisor.main()
        except SystemExit as exited:
            (root/'runner-exit.json').write_text(json.dumps(exited.code))
            if exited.code:
                raise RuntimeError('runner rejected request with exit '+str(exited.code))
    launchstamp.record(kw['wid'],runtime.host(),run_id=kw['run_id'],full_run=True)
    (root/'supervisor-started').write_text(kw['run_id'])
    return SimpleNamespace(name='sa-supervisor',run_id=kw['run_id'])
main.launch_mod.launch=launch
main.follow_mod.follow_supervisor=lambda *args,**kw: 0
main.reconcile_and_grade=lambda *args,**kw: 0
if os.environ.get('PREPARATION_TEST_MODE')=='spawnfail':
    def cannot_spawn(*args,**kw):
        raise OSError('forced process creation refusal')
    runtime.start_preparation=cannot_spawn
"""


def _wait_for(check, *, timeout=10):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        result = check()
        if result:
            return result
        time.sleep(0.01)
    pytest.fail("preparation process did not reach its expected boundary")


@pytest.fixture
def background_world(world, tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / ".cassini.toml").write_text(
        'compose_file="docker-compose.yml"\nservice="tests"\nrun_command=["true"]\nmem_gb=65.0\n'
    )
    world.make('[[machine]]\nname="permanent"\nmax_runs=1\n' + pool(), {"permanent": busy(1)}, [])
    custom = tmp_path / "custom"
    custom.mkdir()
    (custom / "sitecustomize.py").write_text(_CUSTOMIZE)
    monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
    monkeypatch.delenv("CASSINI_PROFILE", raising=False)
    monkeypatch.setenv("PREPARATION_TEST_ROOT", str(root))
    package_root = Path(main.__file__).resolve().parent.parent
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((str(custom), str(package_root))))
    env = dict(os.environ)
    command = [sys.executable, "-c", "from cassini.main import app; app()"]
    try:
        yield root, env, command, world
    finally:
        (root / "provider-release").touch()


def _invoke(background_world, *args):
    root, env, command, _ = background_world
    return subprocess.run([*command, *args], cwd=root, env=env, capture_output=True, text=True, timeout=10)


def _run_id(answer):
    assert answer.returncode == 0, (answer.stdout, answer.stderr)
    found = re.findall(r"run ([0-9a-f]{32})", answer.stderr)
    assert found, answer.stderr
    assert len(set(found)) == 1, answer.stderr
    return found[0]


def test_detached_parent_returns_before_provider_and_relaunch_keeps_same_id(background_world):
    root, _, _, world = background_world
    run_id = _run_id(_invoke(background_world, "run"))
    _wait_for(lambda: (root / "provider-entered").exists())
    assert not (root / "provider-release").exists()
    assert not (root / "supervisor-started").exists()
    assert _run_id(_invoke(background_world, "run")) == run_id
    assert len(world.read()["created"]) == 1
    state = _invoke(background_world, "status", "--json", run_id)
    assert state.returncode == 0, state.stderr
    assert json.loads(state.stdout)["state"] == "running"
    assert "supervisor has not started" in state.stderr
    (root / "provider-release").touch()
    result = _wait_for(lambda: launching.result(run_id))
    assert result.phase == "handed_off" and result.actual_run_id == run_id
    assert (root / "supervisor-started").read_text() == run_id


def test_worker_failure_is_durable_and_log_names_the_cause(background_world):
    root, env, _, _ = background_world
    env["PREPARATION_TEST_MODE"] = "fail"
    run_id = _run_id(_invoke(background_world, "run"))
    _wait_for(lambda: (root / "provider-entered").exists())
    (root / "provider-release").touch()
    result = _wait_for(lambda: launching.result(run_id))
    assert result.phase == "failed" and result.exit_code == 2
    assert "forced preparation failure" in result.cause
    assert "forced preparation failure" in Path(result.log_path).read_text()
    state = _invoke(background_world, "status", "--json", run_id)
    record = json.loads(state.stdout)
    assert record["state"] == "finished" and record["outcome"] == "provisioning_failed"
    assert record["run_id"] == run_id and record["exit_code"] == 2


def test_nodetach_still_waits_for_preparation_and_supervisor(background_world):
    root, env, command, _ = background_world
    with subprocess.Popen(
        [*command, "run", "--nodetach"],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            _wait_for(lambda: (root / "provider-entered").exists())
            assert process.poll() is None
        finally:
            (root / "provider-release").touch()
            stdout, stderr = process.communicate(timeout=10)
    assert process.returncode == 0, (stdout, stderr)
    assert (root / "supervisor-started").exists()


def test_background_attach_records_exact_remote_run_without_minting_a_fake_launch(background_world):
    root, env, command, world = background_world
    env["PREPARATION_TEST_MODE"] = "attach"
    wid = main.worktree_id(str(root))
    actual = "c" * 32
    data = world.read()
    data["machines"]["permanent"]["top_once"]["runs"] = [
        {"id": wid, "run_id": actual, "kind": "run", "phase": "testing", "age_s": 60}
    ]
    world.path.write_text(json.dumps(data))
    request_id = _run_id(_invoke(background_world, "run"))
    result = _wait_for(lambda: launching.result(request_id))
    assert result.phase == "attached"
    assert result.actual_run_id == actual and result.host == "permanent"
    assert world.read().get("created", []) == []
    assert not (root / "supervisor-started").exists()
    resolve = subprocess.run(
        [
            *command[:1],
            "-c",
            "import json,sys; from cassini import main; r=main._per_run(sys.argv[1]); "
            "print(json.dumps({'wid':r.wid,'run_id':r.run_id,'host':r.host.alias}))",
            request_id,
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert resolve.returncode == 0, resolve.stderr
    assert json.loads(resolve.stdout) == {"wid": wid, "run_id": actual, "host": "permanent"}


def test_process_creation_failure_is_exit_two_and_releases_preparation_lock(background_world):
    root, env, _, world = background_world
    env["PREPARATION_TEST_MODE"] = "spawnfail"
    answer = _invoke(background_world, "run")
    assert answer.returncode == 2, answer.stderr
    assert "forced process creation refusal" in answer.stderr
    assert "Traceback" not in answer.stderr
    assert launching.find(wid=main.worktree_id(str(root))) is None
    assert world.read().get("created", []) == []


@pytest.mark.parametrize("mode,barrier", [("cancel-before-return", "provider-entered"), ("cancel", "probe-entered")])
def test_kill_cancels_the_exact_preparation_without_replacement_server(background_world, mode, barrier):
    root, env, _, world = background_world
    env["PREPARATION_TEST_MODE"] = mode
    run_id = _run_id(_invoke(background_world, "run"))
    _wait_for(lambda: (root / barrier).exists())
    killed = _invoke(background_world, "kill", run_id)
    assert killed.returncode == 0, (killed.stdout, killed.stderr)
    assert "local worker has stopped" in killed.stderr
    if mode == "cancel":
        assert "server cleanup: cassini fleet kill" in killed.stderr
    else:
        assert "inspect cassini fleet status" in killed.stderr
    result = _wait_for(lambda: launching.result(run_id))
    assert result.phase == "failed" and "canceled by cassini kill" in result.cause
    assert len(world.read()["created"]) == 1
    assert not (root / "supervisor-started").exists()
    state = _invoke(background_world, "status", "--json", run_id)
    report = json.loads(state.stdout)
    assert state.returncode == 2
    assert report["state"] == "finished" and report["outcome"] == "provisioning_failed"


def test_fixed_worker_preserves_literal_request_environment_and_kernel_ownership(background_world):
    root, env, _, _ = background_world
    literal = "$(touch injected); docker ps"
    env["PREPARATION_LITERAL_DATA"] = literal
    run_id = _run_id(_invoke(background_world, "run", "--fleet-wait", "7", "-k", literal))
    _wait_for(lambda: (root / "provider-entered").exists())
    worker = json.loads((root / "worker-process.json").read_text())
    wid = main.worktree_id(str(root))
    assert (worker["wid"], worker["run_id"]) == (wid, run_id)
    assert worker["pid"] != os.getpid() and worker["session"] == worker["pid"]
    assert worker["cwd"] == str(root)
    assert worker["literal_env"] == literal
    lock = (launching._directory() / (wid + ".lock")).stat()
    assert (worker["lock_dev"], worker["lock_ino"]) == (lock.st_dev, lock.st_ino)
    assert launching.find(run_id, wid=wid) is not None
    with launching.hold(wid, "contender") as other:
        assert not other.owned and other.run_id == run_id
    (root / "provider-release").touch()
    result = _wait_for(lambda: launching.result(run_id))
    assert result.phase == "handed_off" and result.actual_run_id == run_id
    assert json.loads((root / "launched-command.json").read_text()) == ["true", "-k", literal]
    assert stat.S_IMODE(Path(result.log_path).stat().st_mode) == 0o600
    assert not (root / "injected").exists()


def test_exact_filtered_request_keeps_runner_delimiter_through_detached_launch(background_world):
    root, _, _, _ = background_world
    expression = "e2e_rest and a_later_package_budget_refusal_restores_the_earlier_accepted_budget"
    run_id = _run_id(_invoke(background_world, "run", "bdd_e2e", "--", "-k", expression))
    _wait_for(lambda: (root / "provider-entered").exists())
    (root / "provider-release").touch()
    result = _wait_for(lambda: launching.result(run_id))
    assert result.phase == "handed_off", result.cause
    assert json.loads((root / "launched-command.json").read_text()) == ["true", "bdd_e2e", "--", "-k", expression]


@pytest.fixture
def runner_world(background_world):
    root, env, _, _ = background_world
    env["PREPARATION_TEST_MODE"] = "execute-runner"
    wrapper = root / "run_all_tests.py"
    wrapper.write_text(
        "import json,os,subprocess,sys\n"
        "from pathlib import Path\n"
        "Path('wrapper-argv.json').write_text(json.dumps(sys.argv[1:]))\n"
        "args=sys.argv[1:]\n"
        "extra=args[2:] if len(args)>1 and args[1]=='--' else ['-k','e2e_rest or e2e_mcp or e2e_a2a or e2e_admin']\n"
        "env=dict(os.environ,PYTEST_DISABLE_PLUGIN_AUTOLOAD='1')\n"
        "code=subprocess.run([sys.executable,'-m','pytest','-q','--junitxml=runner.xml','test_runner.py',*extra],env=env).returncode\n"
        "sys.exit(code)\n"
    )
    names = [
        "e2e_rest_a_later_package_budget_refusal_restores_the_earlier_accepted_budget",
        "e2e_rest_another_case",
        "e2e_mcp_another_case",
        "unit_another_case",
    ]
    (root / "test_runner.py").write_text(
        "from pathlib import Path\n"
        + "\n".join(
            f"def test_{name}():\n    with Path('executed.txt').open('a') as output: output.write('{name}\\n')\n"
            for name in names
        )
    )
    (root / ".cassini.toml").write_text(
        'compose_file="docker-compose.yml"\nservice="tests"\nmem_gb=65.0\nrun_command='
        + json.dumps([sys.executable, str(wrapper)])
        + "\n"
    )
    return background_world


def test_exact_filter_executes_one_real_pytest_case_through_supervisor_main(runner_world):
    root, _, _, _ = runner_world
    expression = "e2e_rest and a_later_package_budget_refusal_restores_the_earlier_accepted_budget"
    run_id = _run_id(_invoke(runner_world, "run", "bdd_e2e", "--", "-k", expression))
    _wait_for(lambda: (root / "provider-entered").exists())
    (root / "provider-release").touch()
    result = _wait_for(lambda: launching.result(run_id))
    assert result.phase == "handed_off", result.cause
    assert json.loads((root / "wrapper-argv.json").read_text()) == ["bdd_e2e", "--", "-k", expression]
    assert (root / "executed.txt").read_text().splitlines() == [
        "e2e_rest_a_later_package_budget_refusal_restores_the_earlier_accepted_budget"
    ]
    assert json.loads((root / "runner-exit.json").read_text()) == 0


@pytest.mark.parametrize(
    "arguments",
    [
        ["--", "bdd_e2e", "--", "-k", "two words", "--"],
        [
            "bdd_e2e",
            "--",
            "--help",
            "--nodetach",
            "--attach-if-running",
            "--fail-if-running",
            "--fleet-wait",
            "not seconds",
        ],
        ["bdd_e2e", "-k", "legacy words"],
    ],
)
def test_detached_request_preserves_leading_nested_and_runner_owned_tokens(background_world, arguments):
    root, _, _, _ = background_world
    run_id = _run_id(_invoke(background_world, "run", *arguments))
    _wait_for(lambda: (root / "provider-entered").exists())
    (root / "provider-release").touch()
    result = _wait_for(lambda: launching.result(run_id))
    assert result.phase == "handed_off", result.cause
    assert json.loads((root / "launched-command.json").read_text()) == ["true", *arguments]


def test_cassini_controls_before_runner_delimiter_still_apply(background_world):
    root, _, _, _ = background_world
    (root / "provider-release").touch()
    answer = _invoke(background_world, "run", "--nodetach", "--fleet-wait=7", "bdd_e2e", "--", "--detach")
    assert answer.returncode == 0, (answer.stdout, answer.stderr)
    assert "DETACHED — preparation accepted" not in answer.stderr
    assert json.loads((root / "launched-command.json").read_text()) == ["true", "bdd_e2e", "--", "--detach"]


def test_cassini_help_before_runner_delimiter_starts_nothing(background_world):
    root, _, _, world = background_world
    answer = _invoke(background_world, "run", "--help", "bdd_e2e", "--", "--nodetach")
    assert answer.returncode == 0
    assert "full-suite offload" in answer.stdout
    assert not (root / "provider-entered").exists()
    assert not (root / "launched-command.json").exists()
    assert not world.read().get("created", [])


@pytest.mark.parametrize(
    "arguments,exit_code",
    [
        (["--not-a-pytest-filter"], 4),
        (["-k", "e2e_rest and ("], 4),
        (["-k"], 4),
        (["-k", "no_node_has_this_name"], 5),
    ],
)
def test_runner_rejects_bad_or_empty_filters_without_executing_a_wider_suite(runner_world, arguments, exit_code):
    root, _, _, _ = runner_world
    run_id = _run_id(_invoke(runner_world, "run", "bdd_e2e", "--", *arguments))
    _wait_for(lambda: (root / "provider-entered").exists())
    (root / "provider-release").touch()
    result = _wait_for(lambda: launching.result(run_id))
    assert result.phase == "failed", result
    assert json.loads((root / "wrapper-argv.json").read_text()) == ["bdd_e2e", "--", *arguments]
    assert json.loads((root / "runner-exit.json").read_text()) == exit_code
    assert not (root / "executed.txt").exists()
    assert "runner rejected request" in result.cause


def test_runner_help_after_delimiter_reaches_the_actual_runner(runner_world):
    root, _, _, _ = runner_world
    run_id = _run_id(_invoke(runner_world, "run", "bdd_e2e", "--", "--help"))
    _wait_for(lambda: (root / "provider-entered").exists())
    (root / "provider-release").touch()
    result = _wait_for(lambda: launching.result(run_id))
    assert result.phase == "handed_off", result.cause
    assert json.loads((root / "wrapper-argv.json").read_text()) == ["bdd_e2e", "--", "--help"]
    assert "usage: python -m pytest" in (root / "runner.log").read_text()
    assert not (root / "executed.txt").exists()
