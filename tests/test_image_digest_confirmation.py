"""Close the artifact loop: build -> digest -> confirm on the same daemon -> run.

cassini-unhj, identity roadmap step 4 (Incident C, docs/architecture/topology.md).
Three changes, tested here at the unit level (see that ticket's own completion
notes for the live-acceptance experiments this codebase's own convention --
real subprocess/Docker calls, not mocks -- also demands):

1. `images.ensure_image_current()`/`images.confirm_image_digest()` end by asking the
   VERIFIED daemon what the image they just decided about actually resolves
   to, and refuse (naming both facts) when it does not.
2. `ensure_image()`/`_assert_image_matches_source()` return that DIGEST, not
   the mutable tag -- `run_slice_supervised()`/`start_run()` launch by it.
3. `compose_image_refs()`/`images_missing_from_daemon()`/`image_events_window()`
   are the full-run/salesagent path's own verify-before-up and post-failure
   forensic tools, for the compose files cassini does not own.
"""

from __future__ import annotations

import json

import pytest

from cassini import daemon, images, runtime, state
from tests import capabilities
from tests import engine_replay as er

# Captured at import time, before tests/conftest.py's own autouse
# `_default_compose_image_refs` fixture monkeypatches `state.
# compose_image_refs` to a `()`-returning stub for every OTHER test in the
# suite (a real subprocess call it does not want reached by tests that are
# not about this function at all -- see that fixture's own docstring). This
# file's whole job IS testing the real function, so it calls this captured
# reference rather than the (per-test, monkeypatched-over) module attribute.
_real_compose_image_refs = state.compose_image_refs


def _cli(rc_and_stdout_by_verb: dict[str, tuple[int, str]], calls: list | None = None):
    """A `docker_cli` fake keyed on the FIRST argv element ("image", "build",
    "compose", "events", ...), returning (returncode, stdout) for it."""

    def fake(args, **kw):
        if calls is not None:
            calls.append(args)
        rc, out = rc_and_stdout_by_verb.get(args[0], (0, ""))

        class R:
            returncode = rc
            stdout = out
            stderr = ""

        return R()

    return fake


class TestConfirmImageDigest:
    """`images.confirm_image_digest()`: the shared confirm-what-landed step."""

    def test_a_resolving_image_returns_its_id(self, monkeypatch):
        digest = "sha256:" + "a" * 64
        _fake_cli = _cli({"image": (0, json.dumps([{"Id": digest}]))})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert images.confirm_image_digest(capabilities.observer(), "some-image", stamped="", rebuilt=True) == digest

    def test_a_nonzero_inspect_refuses_naming_both_facts(self, monkeypatch):
        _fake_cli = _cli({"image": (1, "")})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        with pytest.raises(RuntimeError) as excinfo:
            images.confirm_image_digest(capabilities.observer(), "ghost-image", stamped="", rebuilt=True)
        message = str(excinfo.value)
        assert "ghost-image" in message
        assert "BuildKit exited 0" in message, "must name what was reported"
        assert "does not actually have" in message, "must name what the daemon actually has"

    def test_a_matched_stamp_names_the_no_rebuild_reason_on_refusal(self, monkeypatch):
        """rebuilt=False: the message must say the fast path skipped
        rebuilding, not falsely claim BuildKit just ran."""
        _fake_cli = _cli({"image": (1, "")})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        with pytest.raises(RuntimeError, match="already stamped"):
            images.confirm_image_digest(capabilities.observer(), "stale-image", stamped="abc123", rebuilt=False)

    def test_malformed_json_is_treated_as_no_answer_not_a_crash(self, monkeypatch):
        _fake_cli = _cli({"image": (0, "not json")})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        with pytest.raises(RuntimeError, match="does not actually have"):
            images.confirm_image_digest(capabilities.observer(), "weird-image", stamped="", rebuilt=True)

    def test_an_empty_id_field_is_treated_as_no_answer(self, monkeypatch):
        _fake_cli = _cli({"image": (0, json.dumps([{"Id": ""}]))})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        with pytest.raises(RuntimeError, match="does not actually have"):
            images.confirm_image_digest(capabilities.observer(), "no-id-image", stamped="", rebuilt=True)

    def test_no_format_flag_is_issued(self, monkeypatch):
        """This call must stay a PLAIN `image inspect <name>` (JSON-parsed in
        Python), matching `lifecycle.stamped_fingerprint()`'s own shape -- a new
        `--format` literal here would need a real capture recording this
        executor's own worktree isolation cannot produce (cassini-88w); see
        tests/test_captured_command_ratchet.py's own module docstring."""
        calls: list = []
        _fake_cli = _cli({"image": (0, json.dumps([{"Id": "sha256:" + "b" * 64}]))}, calls)
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        images.confirm_image_digest(capabilities.observer(), "plain-image", stamped="", rebuilt=True)
        assert calls == [["image", "inspect", "plain-image"]]


class TestEnsureImageCurrentReturnsTheDigest:
    def test_the_already_current_fast_path_still_confirms_and_returns_a_digest(self, monkeypatch):
        """No rebuild needed -- stamped == current -- but the confirm step
        must still run: a fast path that skipped rebuilding is exactly as
        capable of pointing at a daemon missing the image as a rebuild is."""
        digest = "sha256:" + "c" * 64
        calls: list = []
        _fake_cli = _cli({"image": (0, json.dumps([{"Id": digest}]))}, calls)
        monkeypatch.setattr(daemon, "_cli", _fake_cli)

        def build():
            pytest.fail("must not rebuild when stamped == current")

        got = images.ensure_image_current(capabilities.observer(), "img", stamped="same", current="same", build=build)
        assert got == digest
        assert calls, "the confirm step must run even on the fast path"

    def test_a_rebuild_that_succeeds_and_resolves_returns_its_digest(self, monkeypatch):
        digest = "sha256:" + "d" * 64
        _fake_cli = _cli({"image": (0, json.dumps([{"Id": digest}]))})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)

        class R:
            returncode = 0
            stdout = "built ok"
            stderr = ""

        assert (
            images.ensure_image_current(capabilities.observer(), "img", stamped="old", current="new", build=lambda: R())
            == digest
        )


def test_a_rebuild_that_succeeds_but_does_not_resolve_refuses_at_the_confirm_site(monkeypatch):
    """BuildKit reporting success (rc=0) is not the same fact as the image
    resolving on the daemon -- the core invariant this ticket exists to
    enforce."""
    _fake_cli = _cli({"image": (1, "")})
    monkeypatch.setattr(daemon, "_cli", _fake_cli)

    class R:
        returncode = 0
        stdout = "built ok"
        stderr = ""

    with pytest.raises(RuntimeError, match="does not actually have"):
        images.ensure_image_current(capabilities.observer(), "img", stamped="old", current="new", build=lambda: R())


class TestComposeImageRefs:
    """Change 3: the client-side read of a compose file's own images, for
    the full-run/salesagent path cassini does not own."""

    def test_parses_one_image_per_line(self, monkeypatch, tmp_path):
        (tmp_path / "docker-compose.e2e.yml").write_text("services: {}\n")
        _fake_cli = _cli({"compose": (0, "repo/app:latest\nrepo/worker:latest\n")})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        got = _real_compose_image_refs(
            capabilities.observer(), workdir=str(tmp_path), compose_file="docker-compose.e2e.yml"
        )
        assert got == ("repo/app:latest", "repo/worker:latest")

    def test_a_failed_config_read_degrades_to_empty_not_a_raise(self, monkeypatch, tmp_path):
        _fake_cli = _cli({"compose": (1, "")})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert (
            _real_compose_image_refs(capabilities.observer(), workdir=str(tmp_path), compose_file="missing.yml") == ()
        )

    def test_blank_lines_are_dropped(self, monkeypatch, tmp_path):
        _fake_cli = _cli({"compose": (0, "repo/app:latest\n\n\n")})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert _real_compose_image_refs(capabilities.observer(), workdir=str(tmp_path), compose_file="c.yml") == (
            "repo/app:latest",
        )

    def test_an_env_overlay_is_visible_to_the_call_and_restored_after(self, monkeypatch, tmp_path):
        import os

        seen = {}

        def fake(args, **kw):
            seen["COMPOSE_PROJECT_NAME"] = os.environ.get("COMPOSE_PROJECT_NAME")

            class R:
                returncode = 0
                stdout = ""
                stderr = ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
        _real_compose_image_refs(
            capabilities.observer(), workdir=str(tmp_path), compose_file="c.yml", env={"COMPOSE_PROJECT_NAME": "sa-x"}
        )
        assert seen["COMPOSE_PROJECT_NAME"] == "sa-x"
        assert "COMPOSE_PROJECT_NAME" not in os.environ, "the overlay must not leak past the one call"


class TestImagesMissingFromDaemon:
    def test_empty_input_makes_no_daemon_call(self, monkeypatch, tmp_path):
        with er.nothing_asked(monkeypatch, config_dir=str(tmp_path)):
            assert state.images_missing_from_daemon(capabilities.observer(), ()) == ()

    def test_a_present_image_is_not_reported_missing(self, monkeypatch):
        _fake_cli = _cli({"image": (0, "[{}]")})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert state.images_missing_from_daemon(capabilities.observer(), ("repo/app:latest",)) == ()

    def test_an_absent_image_is_reported_missing(self, monkeypatch):
        _fake_cli = _cli({"image": (1, "")})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert state.images_missing_from_daemon(capabilities.observer(), ("repo/app:latest",)) == ("repo/app:latest",)

    def test_a_mix_reports_only_the_absent_ones(self, monkeypatch):
        def fake(args, **kw):
            image = args[2]

            class R:
                returncode = 0 if image == "present" else 1
                stdout = ""
                stderr = ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake)
        assert state.images_missing_from_daemon(capabilities.observer(), ("present", "absent")) == ("absent",)


class TestImageEventsWindow:
    def test_the_window_is_returned_verbatim_on_success(self, monkeypatch):
        raw = "2026-08-24T12:00:00.000000000Z image tag sha256:abc (name=x:latest)\n"
        calls: list = []
        _fake_cli = _cli({"events": (0, raw)}, calls)
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        got = state.image_events_window(
            capabilities.observer(), since="2026-08-24T12:00:00Z", until="2026-08-24T12:00:05Z"
        )
        assert got == raw
        assert calls == [
            ["events", "--since", "2026-08-24T12:00:00Z", "--until", "2026-08-24T12:00:05Z", "--filter", "type=image"]
        ]

    def test_a_failed_events_call_degrades_to_empty_string(self, monkeypatch):
        _fake_cli = _cli({"events": (1, "")})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        assert state.image_events_window(capabilities.observer(), since="x", until="y") == ""


class TestEnsureImageReturnsDigestNotTag:
    """Change 2, the SLICE path: `run_slice_supervised()`'s own `docker run`
    argv launches by whatever `ensure_image()` returns -- it must be the
    digest, never the mutable `<project>-<service>` tag."""

    def test_the_tag_never_leaves_ensure_image(self, monkeypatch):
        digest = "sha256:" + "e" * 64
        box = lambda *a, **k: type("R", (), {"returncode": 0, "stdout": "content\n", "stderr": ""})()  # noqa: E731
        # The source listing rides lifecycle's run_remote; the rebuild rides
        # Mutator.build_on_box()'s (cassini-ry7g.6).
        monkeypatch.setattr(runtime, "_run_remote", box)
        _fake_cli = _cli({"image": (0, json.dumps([{"Id": digest}]))})
        monkeypatch.setattr(daemon, "_cli", _fake_cli)
        got = images.ensure_image(capabilities.observer(), capabilities.mutator(), "sa-abc", "/tmp/some-dest")
        assert got == digest
        assert got != "sa-abc-tests", "the mutable tag must not be what callers launch by"


class TestAssertImageMatchesSourceReturnsDigestAndStillConfirmsOnTheFastPath:
    """cassini-unhj removed this function's own early `if stamped == current:
    return` -- it used to skip BOTH the Dockerfile-missing refusal check and
    `images.ensure_image_current()` entirely, so the confirm step never ran on the
    (common) already-current path. Both properties are tested directly:
    the refusal still only fires on a genuine mismatch, and the confirm step
    now runs -- and returns a digest -- every time."""

    def test_a_matching_stamp_with_no_dockerfile_present_does_not_refuse_but_still_confirms(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setattr(images, "supervisor_image_fingerprint", lambda root=None: "same-fp")
        digest = "sha256:" + "f" * 64
        stamp_calls: list = []

        def fake(args, **kw):
            stamp_calls.append(args)
            if "--format" in args:

                class R:
                    returncode = 0
                    stdout = "same-fp"
                    stderr = ""

                return R()

            class R2:
                returncode = 0
                stdout = json.dumps([{"Id": digest}])
                stderr = ""

            return R2()

        monkeypatch.setattr(daemon, "_cli", fake)
        # tmp_path carries no Dockerfile.supervisor at all -- the "cannot
        # self-heal" shape -- and this must NOT raise, because the stamp
        # already matches.
        got = images.assert_image_matches_source(
            capabilities.observer(), capabilities.mutator(), repo_root=str(tmp_path)
        )
        assert got == digest
        assert not any(c[0] == "build" for c in stamp_calls), "a matching stamp must never trigger a rebuild"

    def test_a_genuine_mismatch_with_no_dockerfile_still_refuses(self, monkeypatch, tmp_path, no_daemon):
        """The refusal this restructuring must NOT lose: a mismatched image
        with nothing here to rebuild from cannot self-heal.

        `no_daemon`: the stamp is read through the docker CLI, which reached
        worker-vm over ssh from here (cassini-2i57.33). No daemon gives no
        stamp, and no stamp does not match the source either."""
        monkeypatch.setattr(images, "supervisor_image_fingerprint", lambda root=None: "current-fp")
        with pytest.raises(RuntimeError, match="cannot self-heal"):
            images.assert_image_matches_source(capabilities.observer(), capabilities.mutator(), repo_root=str(tmp_path))
