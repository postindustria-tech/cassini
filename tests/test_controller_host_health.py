"""Bounded host-health and cache-prune tests with disposable paths and commands."""

import json
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).parents[1] / "scripts/controller-vm"


@pytest.fixture
def host_health(monkeypatch, tmp_path):
    module = runpy.run_path(str(SCRIPTS / "host-health.py"))
    image = tmp_path / "live-overlay.qcow2"
    image.touch()
    output = {
        "domstate": "running (booted)\n",
        "dumpxml": f"""<domain><devices>
          <disk type="file" device="cdrom"><source file="/unused"/><target dev="sda"/></disk>
          <disk type="file" device="disk">
            <source file="{image}"/><target dev="vda"/>
            <backingStore><source file="/previous-snapshot"/></backingStore>
          </disk>
        </devices></domain>""",
        "domblkerror": "No errors found\n",
    }
    fs = {"f_bavail": 40_000_000, "f_bfree": 60_000_000, "f_frsize": 4096, "f_bsize": 8192}

    def run(argv, **kwargs):
        assert argv[:4] == ["/usr/bin/virsh", "--readonly", "--connect", "qemu:///system"]
        assert argv[5:7] == ["--domain", "fixture-controller"]
        assert kwargs["timeout"] == 5
        assert kwargs["env"]["LC_ALL"] == "C"
        result = output[argv[4]]
        if isinstance(result, Exception):
            raise result
        return subprocess.CompletedProcess(argv, 0, stdout=result)

    def statvfs(path):
        assert path == image
        return SimpleNamespace(**fs)

    monkeypatch.setattr(module["subprocess"], "run", run)
    monkeypatch.setattr(module["os"], "statvfs", statvfs)
    return module, output, fs


@pytest.mark.parametrize(
    ("virsh_state", "disk_errors", "blocks", "state"),
    [
        ("running (booted)", "No errors found", 40_000_000, 0),
        ("running (booted)", "No errors found", 20_000_000, 0),
        ("running (booted)", "No errors found", 0, 0),
        ("paused (user)", "", 40_000_000, 1),
        ("paused (I/O error)", "", 0, 2),
        ("running (unpaused)", "vda: no space", 155_451_392, 0),
        ("shut off (shutdown)", "", 40_000_000, 3),
    ],
)
def test_sample_measures_live_disk_nonroot_available_bytes(
    host_health, tmp_path, monkeypatch, virsh_state, disk_errors, blocks, state
):
    module, virsh, fs = host_health
    virsh["domstate"] = virsh_state
    virsh["domblkerror"] = disk_errors
    fs["f_bavail"] = blocks
    path = tmp_path / "sample"
    path.write_text("previous sample\n")
    monkeypatch.setattr(sys, "argv", ["host-health.py", "fixture-controller", "vda", "--output", str(path)])
    module["main"]()
    read_sample = runpy.run_path(str(SCRIPTS / "cassini-controller.plugin"))["read_sample"]
    assert read_sample(path) == (blocks * fs["f_frsize"], state, 0)


@pytest.mark.parametrize(
    ("command", "result", "expected"),
    [
        ("domstate", subprocess.TimeoutExpired("virsh", 5), (163_840_000_000, -1, 1)),
        ("domstate", "unparseable", (163_840_000_000, -1, 1)),
        ("dumpxml", subprocess.CalledProcessError(1, "virsh"), (-1, 0, 1)),
        ("dumpxml", "<domain", (-1, 0, 1)),
        ("dumpxml", "<domain/>", (-1, 0, 1)),
        (
            "dumpxml",
            '<domain><devices><disk type="file" device="disk"><source file="/nonexistent"/>'
            '<target dev="vda"/></disk></devices></domain>',
            (-1, 0, 1),
        ),
    ],
)
def test_probe_failure_preserves_the_other_reading(host_health, tmp_path, command, result, expected):
    module, virsh, _ = host_health
    virsh[command] = result
    path = tmp_path / "sample"
    module["write_sample"](path, module["collect"]("fixture-controller", "vda"))
    read_sample = runpy.run_path(str(SCRIPTS / "cassini-controller.plugin"))["read_sample"]
    assert read_sample(path) == expected


def test_collector_reports_loss_and_recovery_of_sampler(tmp_path, monkeypatch, capsys):
    plugin = runpy.run_path(str(SCRIPTS / "cassini-controller.plugin"))
    monkeypatch.setattr(plugin["time"], "monotonic", lambda: 10_000)
    path = tmp_path / "sample"
    for payload in (None, "bad json", "[]", json.dumps({"sampled_at": 9880, "vm_state": 0, "available_bytes": 100})):
        if payload is not None:
            path.write_text(payload)
        plugin["emit"](*plugin["read_sample"](path))
        emitted = capsys.readouterr().out
        assert "SET available = -1\n" in emitted
        assert "SET probe_failed = 1\n" in emitted
    path.write_text(json.dumps({"sampled_at": 9999, "vm_state": 0, "available_bytes": 100}))
    plugin["emit"](*plugin["read_sample"](path))
    assert capsys.readouterr().out == (
        "BEGIN cassini_controller.space\nSET available = 100\nEND\n"
        "BEGIN cassini_controller.health\nSET vm_state = 0\nSET probe_failed = 0\nEND\n"
    )


@pytest.fixture
def uv_cache(tmp_path):
    module = runpy.run_path(str(SCRIPTS / "cache-prune.py"))
    home = tmp_path.resolve() / "cache-owner"
    cache = home / ".cache/uv"
    cache.mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_bytes(module["CACHE_TAG"] + b"\n")
    (cache / "archive-v0").mkdir()
    return module, home, cache


@pytest.mark.parametrize("extra", ["environments-v2", "scripts-v0", "workspace", "root.qcow2"])
def test_cache_prune_rejects_an_environment_or_unrelated_content(uv_cache, extra):
    module, home, cache = uv_cache
    entry = cache / extra
    entry.mkdir()
    with pytest.raises(ValueError, match="unexpected cache entry"):
        module["cache_for"](cache.stat().st_uid, home)
    assert entry.is_dir()


def test_cache_prune_rejects_root_at_entry_point(uv_cache, monkeypatch, capsys):
    module, _, _ = uv_cache
    monkeypatch.setattr(sys, "argv", ["cache-prune.py", "/unavailable/uv"])
    monkeypatch.setattr(module["os"], "geteuid", lambda: 0)
    with pytest.raises(SystemExit) as exc:
        module["main"]()
    assert exc.value.code == 1
    assert "run as the nonroot cache owner" in capsys.readouterr().err


def test_cache_prune_rejects_redirected_cache(uv_cache):
    module, home, cache = uv_cache
    cache.rename(cache.with_name("elsewhere"))
    cache.symlink_to(cache.with_name("elsewhere"))
    with pytest.raises(ValueError, match="canonical"):
        module["cache_for"](home.stat().st_uid, home)


def test_prune_passes_only_offline_supported_options(uv_cache, monkeypatch):
    module, home, cache = uv_cache
    assert module["cache_for"](cache.stat().st_uid, home) == cache
    uv = home / "bin/uv"
    monkeypatch.setenv("UV_NO_CACHE", "1")
    monkeypatch.setenv("UV_CONFIG_FILE", "/unexpected")
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(module["subprocess"], "run", run)
    module["prune"](uv, cache, home)
    assert calls == [
        (
            [uv, "--offline", "--no-config", "--cache-dir", cache, "cache", "prune"],
            {"cwd": "/", "check": True, "env": {"HOME": str(home), "PATH": module["os"].defpath}},
        )
    ]
