"""cassini-98u1: srccache.resolved_source_root() is the ONE place
push_box_copy() (sync.py) and _assert_image_matches_source() (lifecycle.py)
ask for a real, git-verified cassini source root — neither trusts `__file__`
anymore, which is exactly what breaks under a non-editable (wheel)
`uv tool install`: `__file__` resolves into site-packages, which has none of
pyproject.toml/uv.lock/Dockerfile.supervisor/README.md a real checkout has.

## Why every test here avoids stubbing the primitive itself

cassini-djs9's fix was reverted because its own test suite stubbed the exact
primitive whose real-world behavior was the bug, so no test ever combined
"the real primitive" with "the real production call site's real argument
value." This file's own tests are built specifically to not repeat that:

  1. `TestResolvedSourceRootAgainstARealOrigin` drives the REAL git
     mechanics — a real `git clone`/`fetch`/`reset --hard` against a real
     (local, bare) repo standing in for origin, never the actual GitHub
     remote.
  2. `TestProductionCallSitesUseTheRealResolvedRoot` drives
     `push_box_copy()`/`_assert_image_matches_source()` with
     `resolved_source_root()` completely UNSTUBBED — redirected only via the
     same knobs a real invocation would use (`srccache.REMOTE_URL`,
     `XDG_CACHE_HOME`), never a swapped-out function. A wiring mistake (the
     call site computing `root` and then not actually using it) would show
     up here even though every other test in this file's sibling test files
     legitimately stubs `resolved_source_root()` for their own, unrelated
     purposes.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from cassini import daemon, srccache
from tests import capabilities, conftest


def _ok(stdout: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], 0, stdout, "")


def _write_files(root: Path, files: dict[str, str]) -> None:
    for rel, content in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)


def _bare_origin(tmp_path: Path, name: str = "origin", *, files: dict[str, str]) -> tuple[Path, Path]:
    """A real bare git repo (the "origin" stand-in) plus the throwaway working
    copy used to push commits into it. Never the real GitHub remote — this
    ticket's own testing requirement.
    """
    bare = tmp_path / f"{name}.git"
    bare.mkdir(parents=True)
    work = tmp_path / f"{name}-work"
    work.mkdir(parents=True)
    git_env = conftest.scrubbed_git_env()
    subprocess.run(["git", "init", "-q", "--bare"], cwd=bare, check=True, env=git_env)
    subprocess.run(["git", "init", "-q"], cwd=work, check=True, env=git_env)
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=work, check=True, env=git_env)
    subprocess.run(["git", "remote", "add", "origin", str(bare)], cwd=work, check=True, env=git_env)
    _write_files(work, files)
    subprocess.run(["git", "add", "-A"], cwd=work, check=True, env=git_env)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=work,
        check=True,
        env=git_env,
    )
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=work, check=True, env=git_env)
    return bare, work


def _push_update(work: Path, files: dict[str, str], message: str = "update") -> None:
    git_env = conftest.scrubbed_git_env()
    _write_files(work, files)
    subprocess.run(["git", "add", "-A"], cwd=work, check=True, env=git_env)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", message],
        cwd=work,
        check=True,
        env=git_env,
    )
    subprocess.run(["git", "push", "-q", "origin", "main"], cwd=work, check=True, env=git_env)


class TestResolvedSourceRootAgainstARealOrigin:
    """The real git primitive, end to end — a real clone/fetch/reset against a
    real (local, bare) repo, never a mock of `git` itself."""

    def test_a_fresh_cache_dir_clones_the_real_content(self, tmp_path):
        bare, _work = _bare_origin(tmp_path, files={"pyproject.toml": "[project]\nname = 'x'\n", "marker.txt": "v1\n"})
        cache_dir = tmp_path / "cache"

        root = srccache.resolved_source_root(cache_dir=str(cache_dir), remote_url=str(bare))

        assert root == str(cache_dir)
        assert (cache_dir / "pyproject.toml").exists(), "the clone did not land the committed content"
        assert (cache_dir / "marker.txt").read_text() == "v1\n"

    def test_a_second_call_picks_up_a_new_commit(self, tmp_path):
        bare, work = _bare_origin(tmp_path, files={"marker.txt": "v1\n"})
        cache_dir = tmp_path / "cache"
        srccache.resolved_source_root(cache_dir=str(cache_dir), remote_url=str(bare))
        assert (cache_dir / "marker.txt").read_text() == "v1\n"

        _push_update(work, {"marker.txt": "v2\n"})

        srccache.resolved_source_root(cache_dir=str(cache_dir), remote_url=str(bare))
        assert (cache_dir / "marker.txt").read_text() == "v2\n", "a second call did not fetch the new commit"

    def test_the_initial_clone_is_shallow(self, tmp_path):
        """The real cassini remote's own `.git` is measured at 662MB
        (cassini-98u1's own architect-review finding) -- a full clone on a
        machine's first-ever `cassini run` would download all of that for a
        cache that only ever needs the current tree. `--depth 1` must
        actually reach the clone argv, not just be documented as intent.

        `remote_url` is given as a `file://` URI here, deliberately, not a
        bare path: git silently IGNORES `--depth` for a plain local-path
        clone ("--depth is ignored in local clones; use file:// instead",
        git's own warning), which is a local-transport optimization that
        does not apply to the real, SSH-addressed GitHub remote production
        actually uses. `file://` forces git through the same non-local-
        optimized path a real network clone takes, so this test's `--depth 1`
        assertion means what it claims to mean.
        """
        bare, work = _bare_origin(tmp_path, files={"marker.txt": "v1\n"})
        # A second, real commit BEFORE the clone -- a shallow clone must still
        # land only the current tip, not silently fetch full history anyway.
        _push_update(work, {"marker.txt": "v2\n"})
        cache_dir = tmp_path / "cache"

        srccache.resolved_source_root(cache_dir=str(cache_dir), remote_url=f"file://{bare}")

        shallow_marker = cache_dir / ".git" / "shallow"
        assert shallow_marker.exists(), "the clone was not shallow -- --depth 1 did not reach git"
        log = subprocess.run(
            ["git", "-C", str(cache_dir), "log", "--oneline"], capture_output=True, text=True, check=True
        )
        assert len(log.stdout.strip().splitlines()) == 1, (
            f"a shallow clone should carry exactly one commit's history: {log.stdout!r}"
        )

    def test_local_mutations_in_the_cache_are_hard_reset_away(self, tmp_path):
        """The cache is a mirror, not a workspace — a stray local edit (or an
        untracked file some other process left behind) must not survive the
        next resolve, the same 'never trust a note beside it, verify every
        call' rule push_box_copy's own box-fingerprint check already follows.
        """
        bare, _work = _bare_origin(tmp_path, files={"marker.txt": "v1\n"})
        cache_dir = tmp_path / "cache"
        srccache.resolved_source_root(cache_dir=str(cache_dir), remote_url=str(bare))

        (cache_dir / "marker.txt").write_text("tampered\n")
        (cache_dir / "untracked.txt").write_text("should not survive\n")

        srccache.resolved_source_root(cache_dir=str(cache_dir), remote_url=str(bare))

        assert (cache_dir / "marker.txt").read_text() == "v1\n", "a local mutation survived the reset"
        assert not (cache_dir / "untracked.txt").exists(), "an untracked file survived the reset"

    def test_a_refresh_failure_with_an_existing_cache_falls_back_to_it(self, tmp_path, capsys):
        """A transient failure must not fail the caller's whole operation —
        the same 'housekeeping must not fail a run' rule push_box_copy()
        itself follows for its own network hiccups."""
        bare, _work = _bare_origin(tmp_path, files={"marker.txt": "v1\n"})
        cache_dir = tmp_path / "cache"
        srccache.resolved_source_root(cache_dir=str(cache_dir), remote_url=str(bare))

        # The "remote" vanishes -- the next fetch cannot possibly succeed.
        shutil.rmtree(bare)

        root = srccache.resolved_source_root(cache_dir=str(cache_dir), remote_url=str(bare))

        assert root == str(cache_dir)
        assert (cache_dir / "marker.txt").read_text() == "v1\n", "the stale cache was not left usable"
        captured = capsys.readouterr()
        assert "refresh failed" in captured.err and "stale" in captured.err
        assert captured.out == "", "source-cache diagnostics must leave stdout available for data"

    def test_no_cache_and_a_failed_clone_raises(self, tmp_path):
        cache_dir = tmp_path / "cache"
        missing_remote = tmp_path / "does-not-exist.git"

        with pytest.raises(srccache.SourceCacheUnavailable):
            srccache.resolved_source_root(cache_dir=str(cache_dir), remote_url=str(missing_remote))

    def test_a_successful_fetch_with_a_failed_reset_is_not_fresh_source(self, tmp_path):
        bare, work = _bare_origin(tmp_path, files={"marker.txt": "v1\n"})
        cache = tmp_path / "cache"
        srccache.resolved_source_root(cache_dir=str(cache), remote_url=str(bare))
        _push_update(work, {"marker.txt": "v2\n"})
        # A real Git reset refusal after fetch succeeds, without mocking git.
        (cache / ".git" / "index.lock").write_text("another git process owns this index\n")

        with pytest.raises(srccache.SourceCacheRefreshFailed) as excinfo:
            srccache.resolved_source_root(cache_dir=str(cache), remote_url=str(bare), allow_stale=False)

        assert excinfo.value.root == str(cache)
        assert (cache / "marker.txt").read_text() == "v1\n"


class TestFailedRefreshCannotReplaceTheSupervisor:
    """Real clone/fetch failures, with daemon state supplied at its ports.

    The remote advances beyond the cache before it vanishes. No git operation
    or source resolver is replaced, and no Docker daemon is needed.
    """

    @pytest.fixture
    def offline_cache(self, tmp_path, monkeypatch):
        from cassini.fingerprint import image_fingerprint

        bare, work = _bare_origin(
            tmp_path,
            files={"pyproject.toml": "[project]\nname = 'old'\n", "Dockerfile.supervisor": "FROM scratch\n"},
        )
        monkeypatch.setattr(srccache, "REMOTE_URL", str(bare))
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "xdg"))
        root = srccache.resolved_source_root()
        cached = image_fingerprint(root=root)
        _push_update(work, {"pyproject.toml": "[project]\nname = 'new'\n"})
        newer = image_fingerprint(root=str(work))
        assert newer != cached
        shutil.rmtree(bare)
        return root, cached, newer

    @pytest.mark.parametrize("image_state", ["newer", "unstamped", "absent"])
    def test_a_failed_refresh_never_builds_over_an_unmatched_image(self, offline_cache, image_state, capsys):
        from cassini import images

        _root, _cached, newer = offline_cache
        stamp = newer if image_state == "newer" else ""
        observer = _SupervisorImage(stamp, present=image_state != "absent")
        with pytest.raises(RuntimeError, match="refresh failed") as excinfo:
            images.assert_image_matches_source(observer, _NoSupervisorBuild())
        message = str(excinfo.value)
        assert "refusing to rebuild" in message and "repository access" in message
        assert observer.confirmations == 0
        assert "refresh failed" in capsys.readouterr().err

    def test_an_exact_match_remains_usable_offline_and_confirms_its_digest(self, offline_cache, capsys):
        from cassini import images

        _root, cached, _newer = offline_cache
        observer = _SupervisorImage(cached)
        assert images.assert_image_matches_source(observer, _NoSupervisorBuild()) == observer.digest
        assert observer.confirmations == 1
        assert "refresh failed" in capsys.readouterr().err

    def test_a_matching_stamp_without_a_resolving_image_still_refuses(self, offline_cache):
        from cassini import images

        _root, cached, _newer = offline_cache
        observer = _SupervisorImage(cached, present=False)
        with pytest.raises(RuntimeError, match="does not actually have"):
            images.assert_image_matches_source(observer, _NoSupervisorBuild())
        assert observer.confirmations == 1

    def test_a_bake_refuses_stale_source_even_when_a_cache_exists(self, offline_cache):
        from cassini.fleet.source import CassiniSource, SourceUnreadable

        with pytest.raises(SourceUnreadable, match="refresh failed"):
            CassiniSource().read()


class _SupervisorImage:
    digest = "sha256:" + "a" * 64

    def __init__(self, stamp, *, present=True):
        self.stamp = stamp
        self.present = present
        self.confirmations = 0

    def image_label(self, image, label):
        return self.stamp

    def inspect_image(self, image):
        self.confirmations += 1
        return daemon.ImageInspect({"Id": self.digest} if self.present else None, "image unavailable")


class _NoSupervisorBuild:
    def build_image(self, **kw):
        pytest.fail("a failed source refresh must never rebuild the supervisor")


class TestSourceCacheDiagnosticsDoNotExposeRepositoryCredentials:
    @pytest.mark.parametrize("existing_cache", [False, True])
    def test_a_failed_clone_or_refresh_omits_the_remote_and_git_error(
        self, tmp_path, monkeypatch, capsys, existing_cache
    ):
        cache = tmp_path / "cache"
        if existing_cache:
            (cache / ".git").mkdir(parents=True)
        secret = "repository-password-must-not-be-printed"
        url = f"https://user:{secret}@example.invalid/repo.git"

        def fail(*args):
            raise RuntimeError(f"git failed accessing {url}")

        monkeypatch.setattr(srccache.repo, "sync_mirror", fail)
        if existing_cache:
            srccache.resolved_source_root(cache_dir=str(cache), remote_url=url)
            with pytest.raises(srccache.SourceCacheRefreshFailed) as excinfo:
                srccache.resolved_source_root(cache_dir=str(cache), remote_url=url, allow_stale=False)
            assert excinfo.value.root == str(cache)
            assert secret not in str(excinfo.value)
            assert excinfo.value.__suppress_context__
        else:
            with pytest.raises(srccache.SourceCacheUnavailable) as excinfo:
                srccache.resolved_source_root(cache_dir=str(cache), remote_url=url)
            assert secret not in str(excinfo.value)
            assert excinfo.value.__suppress_context__
        assert secret not in capsys.readouterr().err


class TestSrccacheDefaultsPointAtTheRealRepo:
    def test_the_default_remote_matches_this_checkouts_own_origin(self):
        """Confirmed against `git remote -v` at the time this was written
        (cassini-98u1) -- pinned here so a future remote change is a
        deliberate edit to this constant, not silent drift. A local `git
        remote get-url` reads only `.git/config`; it never reaches the
        network."""
        result = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            cwd=Path(__file__).resolve().parent.parent,
            capture_output=True,
            text=True,
            check=True,
        )
        # HTTPS and SSH clones address the same public repository. Keep the
        # repository identity pinned without requiring a developer's transport.
        origin = result.stdout.strip()
        for prefix in ("https://github.com/", "ssh://git@github.com/", "git@github.com:"):
            origin = origin.removeprefix(prefix)
        assert origin.removesuffix(".git") == "postindustria-tech/cassini"
        assert srccache.REMOTE_URL == "https://github.com/postindustria-tech/cassini.git"

    def test_the_default_cache_dir_follows_the_xdg_convention(self, monkeypatch, tmp_path):
        """Same `$XDG_CACHE_HOME/cassini/...` convention sync.py's own
        `_box_stamp_path()` already uses."""
        monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
        assert srccache._default_cache_dir() == str(tmp_path / "cassini" / "src")

    def test_the_default_cache_dir_falls_back_to_home_cache_without_xdg(self, monkeypatch):
        import os

        monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
        expected = os.path.join(os.path.expanduser("~"), ".cache", "cassini", "src")
        assert srccache._default_cache_dir() == expected


class TestProductionCallSitesUseTheRealResolvedRoot:
    """Neither test below stubs `resolved_source_root()` itself -- only its
    inputs (`REMOTE_URL`, the cache dir via `XDG_CACHE_HOME`), the same knobs
    a real invocation would use. This is the direct answer to cassini-djs9's
    own regression: a fixture that stubs the primitive proves the stub works,
    not that the call site reaches it -- these prove the real call site
    reaches the real primitive and rsyncs/builds from ITS return value.
    """

    def test_push_box_copy_rsyncs_from_the_real_resolved_clone(self, tmp_path, monkeypatch):
        from cassini import sync as sync_mod

        bare, _work = _bare_origin(tmp_path, files={"pyproject.toml": "[project]\nname = 'x'\n"})
        xdg = tmp_path / "xdg"
        expected_root = xdg / "cassini" / "src"

        monkeypatch.setattr(sync_mod.srccache, "REMOTE_URL", str(bare))
        monkeypatch.setenv("XDG_CACHE_HOME", str(xdg))
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.setattr(sync_mod, "_box_stamp_path", lambda: str(tmp_path / "stamp"))
        # The box's own state, real or otherwise, is not this test's subject
        # (TestTheBoxSyncSkipsWorkItAlreadyDid in test_file_consumers.py owns
        # that) -- an always-empty read means the fingerprint comparison
        # never matches, so the rsync this test asserts on always runs.
        monkeypatch.setattr(sync_mod.runtime, "_run_remote", lambda *a, **k: _ok())

        # `sync_mod.subprocess` IS the global `subprocess` module (one
        # singleton, every `import subprocess` names it) -- patching `.run`
        # here would also intercept repo.py's OWN `subprocess.run(["git",
        # ...])` calls inside resolved_source_root(), silently skipping the
        # real clone this test exists to prove happened. Only `rsync` argv is
        # faked; a `git` argv is let through to the real subprocess.run, so
        # resolved_source_root()'s real mechanics still execute for real.
        real_run = sync_mod.subprocess.run
        rsync_calls: list[list[str]] = []

        def selective_run(argv, **kw):
            if argv and argv[0] == "git":
                return real_run(argv, **kw)
            rsync_calls.append(argv)
            return _ok()

        monkeypatch.setattr(sync_mod.subprocess, "run", selective_run)

        sync_mod.push_box_copy()

        rsynced = [c for c in rsync_calls if c[0] == "rsync"]
        assert rsynced, "push_box_copy() never reached rsync"
        argv = rsynced[0]
        assert any(f"{expected_root}/" in a for a in argv), (
            f"rsync's source did not come from the real resolved clone at {expected_root}: {argv}"
        )
        assert (expected_root / "pyproject.toml").exists(), "resolved_source_root() did not actually clone"

    def test_assert_image_matches_source_rebuilds_from_the_real_resolved_clone(self, tmp_path, monkeypatch):
        from cassini import images

        bare, _work = _bare_origin(
            tmp_path,
            files={"pyproject.toml": "[project]\nname = 'x'\n", "Dockerfile.supervisor": "FROM scratch\n"},
        )
        xdg = tmp_path / "xdg"
        expected_root = xdg / "cassini" / "src"

        monkeypatch.setattr(images.srccache, "REMOTE_URL", str(bare))
        monkeypatch.setenv("XDG_CACHE_HOME", str(xdg))

        calls: list[list[str]] = []

        def fake_docker_cli(args, **kw):
            calls.append(args)
            if args[0] == "build":
                staged = Path(args[-1])
                assert staged != expected_root
                for name in ("pyproject.toml", "Dockerfile.supervisor"):
                    assert (staged / name).read_bytes() == (expected_root / name).read_bytes()
                assert str(staged / "Dockerfile.supervisor") in args
                assert not (staged / ".git").exists()

            class R:
                returncode = 0
                # unstamped -> forces the rebuild path, EXCEPT for
                # cassini-unhj's own confirm-what-landed read (a plain
                # `image inspect` with no `--format`, which needs a real
                # JSON `.Id` or `_assert_image_matches_source()` now refuses
                # outright rather than returning quietly).
                stdout = '[{"Id":"sha256:' + "a" * 64 + '"}]' if args[0] == "image" and "--format" not in args else ""

            return R()

        monkeypatch.setattr(daemon, "_cli", fake_docker_cli)

        images.assert_image_matches_source(capabilities.observer(), capabilities.mutator())

        build = next(c for c in calls if c[0] == "build")
        assert not Path(build[-1]).exists(), "the private build context was not cleaned up"
        assert (expected_root / "Dockerfile.supervisor").exists(), "resolved_source_root() did not actually clone"
