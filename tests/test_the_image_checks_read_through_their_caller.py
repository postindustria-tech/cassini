"""cassini-ry7g.2: an image check's reads are made by the sequence that builds.

Making an image current reads the image's source stamp, rebuilds when it is
stale, and then asks the daemon what the image resolves to: a read that has to
come after a write. `lifecycle.py` holds a mutator and no observer
(docs/architecture/daemon-boundary.md, design step 4), so the sequence lives
in `cassini/images.py`, handed both capabilities by its callers (a slice, from
the supervisor; a launch, from the command); lifecycle decides whether to
rebuild, builds, parses the stamp and refuses an image that does not resolve,
from the values it is handed.

The image checks' own daemon traffic replays from the write-side recording
(tests/test_write_side_queries.py, drivers `ensure_image` and
`_assert_image_matches_source`); the tests here pass values and check what
each caller hands down.
"""

from __future__ import annotations

from unittest import mock

import pytest

from cassini import daemon, images, launch, lifecycle
from cassini import labels as lbl
from tests import capabilities
from tests import engine_replay as er
from tests import engine_scenarios as sc

DIGEST = "sha256:" + "d" * 64


def _config(tmp_path):
    config = tmp_path / "docker-config"
    config.mkdir(exist_ok=True)
    return str(config)


class _Stop(Exception):
    """Ends a launch once the steps under test have run."""


class TestTheImageChecksDecideFromValues:
    def test_a_resolving_image_is_confirmed_by_its_id(self):
        inspected = daemon.ImageInspect(document={"Id": DIGEST}, detail="")
        assert lifecycle.confirmed_digest(inspected, image="img", stamped="", rebuilt=True) == DIGEST

    def test_an_image_the_daemon_does_not_have_is_refused_naming_both_facts(self):
        inspected = daemon.ImageInspect(document=None, detail="Error: No such image: ghost")
        with pytest.raises(RuntimeError) as refused:
            lifecycle.confirmed_digest(inspected, image="ghost", stamped="abc123", rebuilt=False)
        said = str(refused.value)
        assert "already stamped 'abc123'" in said, said
        assert "No such image: ghost" in said, said

    def test_the_stamp_is_read_off_the_inspected_document(self):
        inspected = daemon.ImageInspect(document={"Config": {"Labels": {lbl.SRC_FINGERPRINT: "fp1"}}}, detail="")
        assert lifecycle.stamped_fingerprint(inspected) == "fp1"

    def test_an_image_the_daemon_could_not_inspect_reads_as_unstamped(self):
        assert lifecycle.stamped_fingerprint(daemon.ImageInspect(document=None, detail="refused")) == ""

    def test_a_current_image_is_not_rebuilt_and_the_daemon_is_asked_nothing(self, monkeypatch, tmp_path):
        def build():
            raise AssertionError("a current image was rebuilt")

        with er.nothing_asked(monkeypatch, config_dir=_config(tmp_path)):
            rebuilt = lifecycle.rebuild_if_stale("img", stamped="same", current="same", build=build)
        assert rebuilt is False

    def test_a_supervisor_image_that_cannot_be_rebuilt_is_refused_before_the_daemon_is_asked(
        self, monkeypatch, tmp_path
    ):
        with er.nothing_asked(monkeypatch, config_dir=_config(tmp_path)), pytest.raises(RuntimeError) as refused:
            lifecycle.supervisor_image_build(capabilities.mutator(), root=str(tmp_path), stamped="old", current="new")
        assert "Dockerfile.supervisor is not available" in str(refused.value)

    def test_a_current_supervisor_image_needs_no_build_context(self, monkeypatch, tmp_path):
        with er.nothing_asked(monkeypatch, config_dir=_config(tmp_path)):
            build = lifecycle.supervisor_image_build(
                capabilities.mutator(), root=str(tmp_path), stamped="same", current="same"
            )
        assert callable(build)


class TestTheImageChecksAreHandedTheirCapabilities:
    def test_a_slice_hands_its_image_check_the_capabilities_it_was_handed(self, monkeypatch, tmp_path):
        observer, mutator = capabilities.observer(), capabilities.mutator()
        handed: list[tuple[object, object]] = []

        def ensure_image(obs, mut, wid, dest, **_kw):
            handed.append((obs, mut))
            return f"{wid}-tests"

        with (
            er.replayed(
                monkeypatch, "slice-exits", "exit-1", subst={"<tmp>": str(tmp_path)}, config_dir=_config(tmp_path)
            ),
            sc.slice_stand_ins("exit-1"),
            mock.patch.object(images, "ensure_image", ensure_image),
        ):
            from cassini import slices

            slices.run_slice_supervised(observer, mutator, **sc.slice_kwargs("exit-1", str(tmp_path)))
        assert handed == [(observer, mutator)], handed

    def test_a_launch_verifies_then_checks_its_image_with_the_capabilities_it_was_handed(self, monkeypatch):
        """The order a launch has always kept: the daemon's identity, then the
        supervisor image, then the box's own copy and its preflight."""
        observer, mutator = capabilities.observer(), capabilities.mutator()
        steps: list[str] = []
        handed: list[tuple[object, object]] = []
        verified = lifecycle.verified_daemon

        def verify():
            steps.append("verify")
            return verified()

        def assert_image_matches_source(obs, mut, **_kw):
            steps.append("image")
            handed.append((obs, mut))
            return DIGEST

        def remote_preflight(base):
            steps.append("preflight")
            raise _Stop

        monkeypatch.setattr(lifecycle, "verified_daemon", verify)
        monkeypatch.setattr(images, "assert_image_matches_source", assert_image_matches_source)
        monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: steps.append("box copy"))
        monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", remote_preflight)
        with pytest.raises(_Stop):
            launch.start_run(
                observer,
                mutator,
                wid="sa-abc",
                worktree="w",
                branch=None,
                run_id="r" * 32,
                base="/b",
                workdir="/w",
                suites=("unit",),
                command=["true"],
                kind=lbl.Kind.TEST,
            )
        assert steps == ["verify", "image", "box copy", "preflight"], steps
        assert handed == [(observer, mutator)], handed
