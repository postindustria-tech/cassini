"""Structural guard from cassini-2kt: any function that shells out to
`git ls-files --cached` to build a file list must cross-check it against
unstaged working-tree deletions before returning it. rsync's --files-from
stat()s every entry it is handed, so a path git's INDEX still names but the
working tree no longer has aborts the WHOLE transfer with exit 23/24 --
`--cached` alone cannot tell an unstaged deletion apart from a file that is
still there (see cassini/repo.py:_unstaged_deletions).

## The bug this pins

git_manifest() (cassini/repo.py) fed rsync's --files-from directly from
`git ls-files --cached --others`, which lists the index's view of tracked
files -- unaffected by a `rm` that was never `git add`-ed or `git rm`-ed.
Reported from salesagent-a2-fetch: a deleted-but-unstaged test file surfaced
as a raw CalledProcessError traceback instead of a clean sync. Fixed by
cross-checking the listing against `_unstaged_deletions()` (which reads
`git status --porcelain`'s worktree-status column) before returning.

## Why AST rather than a text scan

A plain grep for "ls-files" and "--cached" would also flag this guard's own
docstring, repo.py's comments, and _unstaged_deletions() itself (which
mentions both words in its docstring, not its argv). The actual disease is a
*function* whose body builds an argv containing both literal tokens AND has
no reference to `_unstaged_deletions` anywhere in the same function -- a
shape, not a string. Non-regex guard: no regex-slip case applies, positive
and negative meta-tests suffice.
"""

from __future__ import annotations

import ast
import pathlib

from tests.package_scan import PKG, modules, plant, rel

CROSSCHECK_NAME = "_unstaged_deletions"


def uncrosschecked_cached_listings(source: str, *, exempt: str = CROSSCHECK_NAME) -> list[str]:
    """Every function whose body builds an argv containing both "ls-files" and
    "--cached" as string constants, with no reference to `exempt` anywhere in
    the same function. Returns function names. An empty result means every
    `ls-files --cached` listing in the file is cross-checked against unstaged
    working-tree deletions before it is used."""
    tree = ast.parse(source)
    offenders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        func_src = ast.unparse(node)
        literals = {n.value for n in ast.walk(node) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        if "ls-files" in literals and "--cached" in literals and exempt not in func_src:
            offenders.append(node.name)
    return offenders


class TestTheGuardCatchesTheOriginalBug:
    def test_a_bare_ls_files_cached_call_with_no_cross_check_is_caught(self) -> None:
        source = """
def git_manifest(root):
    git = subprocess.run(["git", "-C", root, "ls-files", "--cached", "--others"], capture_output=True, check=True)
    return git.stdout
"""
        assert uncrosschecked_cached_listings(source) == ["git_manifest"]

    def test_a_call_that_cross_checks_unstaged_deletions_is_not_flagged(self) -> None:
        source = """
def git_manifest(root):
    git = subprocess.run(["git", "-C", root, "ls-files", "--cached", "--others"], capture_output=True, check=True)
    deleted = _unstaged_deletions(root)
    return git.stdout
"""
        assert uncrosschecked_cached_listings(source) == []

    def test_a_function_using_ls_files_without_cached_is_not_flagged(self) -> None:
        """--others alone (untracked files) carries no index/working-tree gap --
        a listed path always exists, since --others only names files present on
        disk in the first place."""
        source = """
def untracked_only(root):
    git = subprocess.run(["git", "-C", root, "ls-files", "--others"], capture_output=True, check=True)
    return git.stdout
"""
        assert uncrosschecked_cached_listings(source) == []

    def test_a_listing_in_the_fleet_is_caught(self, tmp_path) -> None:
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        source = "def manifest(root):\n    return run(['git', '-C', root, 'ls-files', '--cached'])\n"

        assert package_offenders(plant(tmp_path, {"fleet/bake.py": source})) == {"fleet/bake.py": ["manifest"]}

    def test_a_non_ls_files_function_is_not_flagged(self) -> None:
        source = """
def unrelated(root):
    subprocess.run(["git", "-C", root, "status", "--cached"], capture_output=True, check=True)
"""
        assert uncrosschecked_cached_listings(source) == []


def package_offenders(root: pathlib.Path = PKG) -> dict[str, list[str]]:
    offenders: dict[str, list[str]] = {}
    for path in modules(root):
        found = uncrosschecked_cached_listings(path.read_text())
        if found:
            offenders[rel(path, root)] = found
    return offenders


def test_no_uncrosschecked_cached_listing_in_cassini_source() -> None:
    """The ratchet for cassini-2kt, over the real source."""
    offenders = package_offenders()
    assert not offenders, (
        "these functions shell out to `git ls-files --cached` to build a file list with no reference to "
        "_unstaged_deletions() anywhere in the same function -- `--cached` reflects the INDEX, not the "
        "working tree, so a path removed on disk but never staged stays listed and reaches rsync's "
        "--files-from, which stat()s every entry and aborts the WHOLE transfer with exit 23/24 "
        "(cassini-2kt):\n  " + "\n  ".join(f"{f}: {names}" for f, names in offenders.items())
    )
