"""cassini-g3sf: `sync_tree(include=...)` is the ADDITIVE counterpart to the
`:(exclude)` pathspec list `repo.git_manifest()` already applies subtractively.
`--exclude-standard` in that call's main pass is right for build residue, but a
suite can legitimately depend on a deliberately-gitignored artifact a CI
prepare step fetches before the container runs (a pinned release bundle, a
fetched fixture corpus) -- absent that artifact on the box, the suite silently
degrades to a skip that exits 0 (salesagent's storyboard suite, the bead's own
measured instance).

Real rsync, same pattern as tests/test_sync_tree_full_sweep_default.py:
`CASSINI_LOCAL=1` collapses every "remote" hop `sync_tree()` makes to real
local subprocess calls, so this exercises the actual rsync/git pipeline
`cassini test`/`cassini run` use in production against real files on disk
standing in for "the box".
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from cassini import runtime, sync
from tests import conftest


def _make_repo_with_gitignore(root: Path, *, files: tuple[str, ...], gitignore: str) -> Path:
    """A real git repo with an untracked `.gitignore` and matching gitignored
    files sitting on disk but never `git add`-ed -- the shape a CI prepare step
    leaves behind."""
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


class TestSyncTreeIncludeIsBackwardCompatibleByDefault:
    """The critical bar: a `sync_tree()` call with no `include=` (every caller
    before this field existed, and every profile that still declares none)
    must mirror exactly what it always mirrored -- the gitignored artifact
    stays off the box."""

    def test_no_include_leaves_the_gitignored_artifact_off_the_box(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        assert runtime.on_workload_host() is True, "test setup: CASSINI_LOCAL=1 must force the local branch"

        root = _make_repo_with_gitignore(
            tmp_path / "repo",
            files=("a.py", "tests/storyboard/runner/adcp-v1/bundle.txt"),
            gitignore="tests/storyboard/runner/adcp-*/\n",
        )
        base = tmp_path / "box"
        wid = "sa-g3sftest-default"
        dest = base / wid

        sync.sync_tree(str(root), str(base), wid)

        assert (dest / "a.py").exists(), "the real rsync push did not land the tracked file"
        assert not (dest / "tests" / "storyboard" / "runner" / "adcp-v1" / "bundle.txt").exists(), (
            "sync_tree() with no include= mirrored a gitignored path -- this must stay "
            "byte-identical to behaviour before the include parameter existed"
        )


class TestSyncTreeInclude:
    """With an include declared, a matching gitignored path is mirrored; a
    gitignored path that does NOT match stays excluded exactly as before."""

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

    def test_a_matching_gitignored_path_is_mirrored(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "1")

        root = self._repo(tmp_path)
        base = tmp_path / "box"
        wid = "sa-g3sftest-include"
        dest = base / wid

        sync.sync_tree(str(root), str(base), wid, include=("tests/storyboard/runner/adcp-*/",))

        assert (dest / "tests" / "storyboard" / "runner" / "adcp-v1" / "bundle.txt").exists(), (
            "an include-declared gitignored path was not mirrored to the box"
        )
        assert (dest / "a.py").exists(), "an ordinary tracked file must still be mirrored alongside an include"

    def test_a_non_matching_gitignored_path_stays_excluded(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "1")

        root = self._repo(tmp_path)
        base = tmp_path / "box"
        wid = "sa-g3sftest-noninclude"
        dest = base / wid

        sync.sync_tree(str(root), str(base), wid, include=("tests/storyboard/runner/adcp-*/",))

        assert not (dest / "tests" / "storyboard" / "runner" / "other-ignored" / "file.txt").exists(), (
            "a gitignored path that does not match the declared include glob reached the box"
        )
