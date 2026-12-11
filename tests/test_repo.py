"""git_manifest() feeds rsync's --files-from verbatim (sync.py:sync_tree), so a
path it lists that does not exist on disk is not a cosmetic mismatch -- rsync
stat()s every entry and a single miss aborts the WHOLE transfer with exit 23,
surfacing as a raw CalledProcessError traceback (cassini-2kt, reported from
salesagent-a2-fetch: a test file deleted from the working tree but never
`git add`-ed or `git rm`-ed).

`git ls-files --cached` answers "what does the INDEX say is tracked", which
still includes a file removed from the working tree until the deletion is
staged. That gap is real -- `git status --porcelain` is the only git query
that names an unstaged deletion -- so this is exactly the risk shape the
existing `.claude/scheduled_tasks.lock` exclusion in repo.py already handles
for ONE file: something git_manifest() lists that will not be there when
rsync goes to read it.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from cassini import repo
from tests import conftest


def make_repo(root: Path, *, files: tuple[str, ...] = ()) -> Path:
    """A real git repo with `files` committed. Real `git`, because git_manifest()
    shells out to it and a stubbed repo would prove nothing about its output."""
    root.mkdir(parents=True, exist_ok=True)
    for rel in files:
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("content\n")
    # env=conftest.scrubbed_git_env() -- defense-in-depth (cassini-ux57) against
    # the GIT_DIR-leak class of bug: an inherited GIT_DIR/GIT_INDEX_FILE would
    # make this `git init` reinitialise the REAL repo instead of `root`
    # (cassini-84, ad6a895 fixed the hook-level cause; this is the test-side
    # follow-up so these calls stay safe regardless of what invoked them).
    git_env = conftest.scrubbed_git_env()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=git_env)
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=root, check=True, env=git_env)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=git_env)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=root,
        check=True,
        env=git_env,
    )
    return root


class TestGitManifestExcludesUnstagedDeletions:
    """A file deleted from the working tree, but not `git add`/`git rm`-ed, must
    not appear in git_manifest()'s output -- it will not survive rsync's stat()."""

    def test_a_deleted_but_unstaged_tracked_file_is_not_listed(self, tmp_path):
        root = make_repo(tmp_path / "repo", files=("tests/keep.py", "tests/gone.py"))
        (root / "tests" / "gone.py").unlink()  # working-tree delete, never staged

        manifest = repo.split0(repo.git_manifest(str(root)))

        assert "tests/keep.py" in manifest, manifest
        assert "tests/gone.py" not in manifest, (
            "git_manifest() listed a path deleted from the working tree but never "
            f"staged -- rsync's --files-from would stat() it and abort the whole "
            f"transfer with exit 23: {manifest}"
        )

    def test_every_listed_path_actually_exists_on_disk(self, tmp_path):
        """The property rsync itself needs: nothing in the manifest may be a
        path that has vanished from the working tree, tracked-deleted or not."""
        root = make_repo(tmp_path / "repo", files=("a.py", "b.py", "c.py"))
        (root / "b.py").unlink()

        manifest = repo.split0(repo.git_manifest(str(root)))

        missing = [p for p in manifest if not (root / p).exists()]
        assert not missing, f"git_manifest() listed paths absent from disk: {missing}"

    def test_an_untracked_new_file_is_still_listed(self, tmp_path):
        """Guards against an overbroad fix: excluding vanished paths must not
        also drop legitimate new (untracked) files git_manifest() is meant to
        pick up via --others."""
        root = make_repo(tmp_path / "repo", files=("a.py",))
        (root / "new.py").write_text("new\n")

        manifest = repo.split0(repo.git_manifest(str(root)))

        assert "new.py" in manifest, manifest

    def test_a_staged_deletion_is_also_not_listed(self, tmp_path):
        """The staged case already worked (git rm updates the index, so --cached
        stops listing it) -- pinned here so a fix for the unstaged case cannot
        regress it."""
        root = make_repo(tmp_path / "repo", files=("a.py", "b.py"))
        subprocess.run(["git", "rm", "-q", "b.py"], cwd=root, check=True, env=conftest.scrubbed_git_env())

        manifest = repo.split0(repo.git_manifest(str(root)))

        assert "b.py" not in manifest, manifest


class TestGitManifestExcludesDockerRuntimeState:
    """lifecycle.py sets `HOME={workdir}` for every container cassini launches, so a
    `docker`/`buildx` invocation against that HOME writes its own runtime state
    straight into the worktree root -- untracked, and with no reason for a target
    repo's own .gitignore to anticipate it (cassini-llb1). git_manifest() must not
    mirror that state to the shared box regardless of which repo it is pointed at."""

    def test_docker_token_seed_and_buildx_state_are_not_listed(self, tmp_path):
        root = make_repo(tmp_path / "repo", files=("a.py",))
        (root / ".docker" / "buildx" / "refs" / "default" / "default").mkdir(parents=True)
        (root / ".docker" / ".token_seed").write_text("seed\n")
        (root / ".docker" / ".token_seed.lock").write_text("lock\n")
        (root / ".docker" / "buildx" / ".buildNodeID").write_text("id\n")
        (root / ".docker" / "buildx" / "current").write_text("current\n")
        (root / ".docker" / "buildx" / ".lock").write_text("lock\n")
        (root / ".docker" / "buildx" / "refs" / "default" / "default" / "ref").write_text("ref\n")

        manifest = repo.split0(repo.git_manifest(str(root)))

        assert not [p for p in manifest if p.startswith(".docker/")], manifest

    def test_a_stray_gitconfig_is_not_listed(self, tmp_path):
        root = make_repo(tmp_path / "repo", files=("a.py",))
        (root / ".gitconfig").write_text("[user]\n\tname = t\n")

        manifest = repo.split0(repo.git_manifest(str(root)))

        assert ".gitconfig" not in manifest, manifest

    def test_a_tracked_docker_config_directory_still_mirrors(self, tmp_path):
        """Guards against an overbroad fix: a repo that legitimately tracks its
        own Docker config under `.docker/` (e.g. compose files) must still have
        it mirrored -- only the specific runtime-state subpaths are excluded."""
        root = make_repo(tmp_path / "repo", files=("a.py", ".docker/compose/docker-compose.yml"))

        manifest = repo.split0(repo.git_manifest(str(root)))

        assert ".docker/compose/docker-compose.yml" in manifest, manifest


def _make_repo_with_gitignore(root: Path, *, files: tuple[str, ...], gitignore: str) -> Path:
    """Same as `make_repo()`, plus an UNTRACKED, uncommitted `.gitignore` and a
    matching set of paths that exist on disk but are never `git add`-ed --
    exactly the shape of a CI prepare step writing a deliberately-gitignored
    artifact (a pinned release bundle, a fetched fixture corpus) into a
    checkout before the container runs (cassini-g3sf). `.gitignore` itself is
    left uncommitted/untracked so this fixture proves the mechanism without
    depending on git's own handling of a tracked `.gitignore` file."""
    root.mkdir(parents=True, exist_ok=True)
    (root / ".gitignore").write_text(gitignore)
    for rel in files:
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("content\n")
    git_env = conftest.scrubbed_git_env()
    subprocess.run(["git", "init", "-q"], cwd=root, check=True, env=git_env)
    subprocess.run(["git", "symbolic-ref", "HEAD", "refs/heads/main"], cwd=root, check=True, env=git_env)
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, env=git_env)
    subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-qm", "init"],
        cwd=root,
        check=True,
        env=git_env,
    )
    return root


class TestGitManifestIncludeIsBackwardCompatibleByDefault:
    """cassini-g3sf's critical bar: a profile that names NO includes (the
    default -- no `include=` argument at all) must produce a mirrored set
    byte-identical to what `git_manifest()` produced before this parameter
    existed."""

    def test_no_include_argument_matches_the_pre_change_call(self, tmp_path):
        root = _make_repo_with_gitignore(
            tmp_path / "repo",
            files=("a.py", "tests/storyboard/runner/adcp-v1/bundle.txt"),
            gitignore="tests/storyboard/runner/adcp-*/\n",
        )

        without_param = repo.split0(repo.git_manifest(str(root)))
        with_empty_include = repo.split0(repo.git_manifest(str(root), include=()))

        assert without_param == with_empty_include
        assert "tests/storyboard/runner/adcp-v1/bundle.txt" not in without_param, (
            "the gitignored artifact must stay excluded when no include is declared"
        )


class TestGitManifestInclude:
    """The additive counterpart to the `:(exclude)` list already in
    `git_manifest()`: a profile's `[tool.cassini.sync] include` globs name
    gitignored paths that must still reach the box, while every OTHER
    gitignored path stays excluded exactly as before (cassini-g3sf)."""

    def _repo(self, tmp_path: Path) -> Path:
        return _make_repo_with_gitignore(
            tmp_path / "repo",
            files=(
                "a.py",
                "tests/storyboard/runner/adcp-v1/bundle.txt",
                "tests/storyboard/runner/other-ignored/file.txt",
            ),
            gitignore=("tests/storyboard/runner/adcp-*/\ntests/storyboard/runner/other-ignored/\n"),
        )

    def test_a_matching_gitignored_path_is_mirrored(self, tmp_path):
        root = self._repo(tmp_path)

        manifest = repo.split0(repo.git_manifest(str(root), include=("tests/storyboard/runner/adcp-*/",)))

        assert "tests/storyboard/runner/adcp-v1/bundle.txt" in manifest, manifest

    def test_a_non_matching_gitignored_path_still_is_not(self, tmp_path):
        root = self._repo(tmp_path)

        manifest = repo.split0(repo.git_manifest(str(root), include=("tests/storyboard/runner/adcp-*/",)))

        assert "tests/storyboard/runner/other-ignored/file.txt" not in manifest, manifest

    def test_ordinary_tracked_and_untracked_files_are_unaffected(self, tmp_path):
        root = self._repo(tmp_path)

        manifest = repo.split0(repo.git_manifest(str(root), include=("tests/storyboard/runner/adcp-*/",)))

        assert "a.py" in manifest, manifest
