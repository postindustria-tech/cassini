"""A launch builds the bytes it fingerprinted, even as the shared cache moves."""

import shutil
from pathlib import Path

import pytest

from cassini import lifecycle
from cassini.fingerprint import image_fingerprint
from cassini.runtime import CompletedProcess


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "source"
    (root / "cassini").mkdir(parents=True)
    (root / "cassini" / "snapshot_probe.py").write_text("VERSION = 'original'\n")
    (root / "pyproject.toml").write_text("[project]\nname = 'snapshot-probe'\n")
    (root / "LICENSE").write_text("Apache-2.0 fixture license\n")
    (root / "NOTICE").write_text("Fixture copyright notice\n")
    (root / "Dockerfile.supervisor").write_text("FROM scratch\nCOPY cassini /cassini\n")
    (root / ".git").mkdir()
    (root / ".git" / "config").write_text("private git configuration must stay outside the build\n")
    return root


def _build(root, mutator):
    return lifecycle.supervisor_image_build(
        mutator, root=str(root), stamped="different", current=image_fingerprint(root=root)
    )


def test_source_moving_after_fingerprint_refuses_before_daemon_write(source):
    class NoBuild:
        calls = 0

        def build_image(self, **kwargs):
            self.calls += 1
            return CompletedProcess([], 0, "", "")

    mutator = NoBuild()
    build = _build(source, mutator)
    (source / "cassini" / "snapshot_probe.py").write_text("VERSION = 'later'\n")

    with pytest.raises(RuntimeError, match="source.*(changed|moved)|fingerprint"):
        build()
    assert mutator.calls == 0


@pytest.mark.parametrize("outcome", ["success", "failure", "exception"])
def test_build_context_stays_frozen_during_daemon_consumption_and_is_removed(source, outcome):
    original_fingerprint = image_fingerprint(root=source)
    contexts = []

    class ConsumingDaemon:
        def build_image(self, **kwargs):
            context = Path(kwargs["context"])
            contexts.append(context)
            assert context != source
            assert kwargs["dockerfile"] == str(context / "Dockerfile.supervisor")
            assert kwargs["build_args"] == {"CASSINI_SRC_FINGERPRINT": original_fingerprint}
            assert image_fingerprint(root=context) == original_fingerprint
            assert not (context / ".git").exists()
            assert (context / "LICENSE").read_bytes() == (source / "LICENSE").read_bytes()
            assert (context / "NOTICE").read_bytes() == (source / "NOTICE").read_bytes()
            (source / "cassini" / "snapshot_probe.py").write_text("VERSION = 'concurrent-refresh'\n")
            assert (context / "cassini" / "snapshot_probe.py").read_text() == "VERSION = 'original'\n"
            assert image_fingerprint(root=context) == original_fingerprint
            if outcome == "exception":
                raise OSError("daemon failed while reading context")
            return CompletedProcess([], 0 if outcome == "success" else 1, "", "build failure")

    build = _build(source, ConsumingDaemon())
    if outcome == "exception":
        with pytest.raises(OSError, match="daemon failed"):
            build()
    else:
        assert build().returncode == (0 if outcome == "success" else 1)
    assert len(contexts) == 1
    assert not contexts[0].exists()
    assert (source / ".git" / "config").exists()


def test_copy_failure_refuses_without_daemon_write(source, monkeypatch):
    class NoBuild:
        def build_image(self, **kwargs):
            pytest.fail("a partial snapshot must never reach the daemon")

    build = _build(source, NoBuild())
    original_copy = shutil.copytree
    partial = []

    def fail_copy(src, dst, *args, **kwargs):
        copied = original_copy(src, dst, *args, **kwargs)
        if Path(src) == source:
            partial.append(Path(copied))
            raise OSError("local snapshot read failed")
        return copied

    monkeypatch.setattr(shutil, "copytree", fail_copy)
    with pytest.raises(RuntimeError, match="source could not be staged") as excinfo:
        build()
    assert "snapshot read failed" not in str(excinfo.value)
    assert excinfo.value.__suppress_context__
    assert len(partial) == 1
    assert not partial[0].exists()


def test_source_symlink_refuses_before_daemon_and_omits_external_target(source, tmp_path):
    target = tmp_path / "private-external-source.py"
    secret = "private-external-file-bytes-must-not-be-shipped"
    target.write_text(secret)
    linked = source / "cassini" / "linked_probe.py"
    linked.symlink_to(target)

    class NoBuild:
        def build_image(self, **kwargs):
            pytest.fail("a symlink-bearing source must never reach the daemon")

    build = _build(source, NoBuild())
    with pytest.raises(RuntimeError, match="symlink") as excinfo:
        build()
    assert secret not in str(excinfo.value)
    assert str(target) not in str(excinfo.value)
    assert linked.is_symlink()
    assert target.read_text() == secret
