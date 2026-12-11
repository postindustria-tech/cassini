"""Raw shell execution belongs only to daemon and transport internals."""

import pytest

from cassini import daemon, runtime
from cassini.fleet import controller
from tests.test_guards_raw_daemon_entry_point import _refusals


@pytest.mark.parametrize("name", ["run_remote", "ssh"])
@pytest.mark.parametrize("module", [runtime, daemon])
def test_transport_has_no_public_shell_entrypoint(module, name):
    assert not hasattr(module, name)


@pytest.mark.parametrize("name", ["run_remote", "ssh", "_run_remote"])
@pytest.mark.parametrize("path", ["cassini/lifecycle.py", "tests/test_new_consumer.py"])
def test_lint_refuses_raw_transport_from_consumers(name, path):
    assert "TID251" in _refusals(f"import cassini.runtime as transport\ntransport.{name}('docker ps')\n", as_path=path)


@pytest.fixture
def local_box(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CASSINI_LOCAL", "1")
    monkeypatch.setattr(runtime, "verified_daemon", lambda: "isolated-local-test")


def test_file_operations_treat_shell_syntax_as_literal_data(local_box, tmp_path):
    victim = tmp_path / "executed"
    path = tmp_path / ("$(touch " + str(victim).replace("/", "_") + "); docker ps")
    content = "$(touch injected)\n\x00binary"
    runtime.scp_bytes(content.encode(), str(path))
    assert runtime.read_remote(str(path)) == content.encode()
    runtime.write_box_file(str(path), "literal $(touch injected)", expand_tilde=False)
    assert runtime.read_box_file(str(path), expand_tilde=False) == "literal $(touch injected)"
    assert not victim.exists()
    assert sorted(p.name for p in tmp_path.iterdir()) == [path.name]


def test_tilde_expansion_quotes_the_remainder(local_box, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    name = "$(touch injected); docker ps"
    runtime.write_box_file("~/" + name, "literal", expand_tilde=True)
    assert (tmp_path / name).read_text() == "literal"
    assert runtime.read_box_file("~/" + name, expand_tilde=True) == "literal"
    assert sorted(p.name for p in tmp_path.iterdir()) == [name]


def test_slot_operation_runs_its_fixed_source_with_literal_arguments(local_box, tmp_path):
    from cassini import boxslots, slots

    base = tmp_path / "slots; $(touch injected)"
    slots.provision(str(base), count=1)
    host = runtime.callers_host()
    run_id = "run-$(touch injected)"
    reservation = boxslots.reserve(str(base), run_id, host=host, limit=1, count=1)
    assert reservation.run_id == run_id
    result = boxslots.listing(str(base), host=host)
    assert result.reserved == (reservation,)
    assert result.held == () and result.unusable == ()
    boxslots.release(str(base), run_id, host=host)
    assert boxslots.listing(str(base), host=host).reserved == ()
    assert not (tmp_path / "injected").exists()


def test_poll_rejects_shell_prefix_before_transport():
    from tests import capabilities

    with pytest.raises(TypeError):
        capabilities.observer().poll("docker ps")
    with pytest.raises(TypeError):
        capabilities.observer().poll(prefix="docker ps")


@pytest.mark.parametrize("host", ["-oProxyCommand=docker ps", "-F/dev/null"])
def test_named_operations_do_not_accept_executable_ssh_options_as_hosts(host, monkeypatch):
    monkeypatch.setattr(runtime.subprocess, "run", lambda *a, **k: pytest.fail("SSH option reached execution"))
    with pytest.raises(ValueError, match="SSH option"):
        runtime.ensure_box_directory("/tmp/probe", host=host)


def test_controller_has_no_generic_command_entrypoint():
    assert not hasattr(controller, "run")
    assert "TID251" in _refusals(
        'from cassini.fleet import controller\ncontroller.run("host", ["docker", "ps"])\n',
        as_path="cassini/fleet/new.py",
    )
