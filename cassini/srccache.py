"""Resolves a real, git-verified cassini source root — regardless of how
THIS running process itself happens to be installed.

cassini-98u1. `push_box_copy()` (sync.py) and `_assert_image_matches_source()`
(lifecycle.py) both used to derive their own "root" from
`Path(__file__).resolve().parent.parent`, which is only ever correct for an
EDITABLE install. A plain `uv tool install` (no `--editable`) — the install
this project's own user explicitly settled on, with no local source mirror
left behind — resolves `__file__` into site-packages, which never has
pyproject.toml, uv.lock, Dockerfile.supervisor, bin/, or anything else a real
checkout has. Confirmed live, twice in one day: `push_box_copy()` raised
`NotASourceCheckout`, and `_assert_image_matches_source()`'s rebuild failed
because its docker build context was missing files its own Dockerfile COPYs.

Patching that gap file-by-file — force-including one more path into the
wheel every time some new consumer needs one — is an unbounded treadmill.
This module ends the class of bug instead: neither call site asks `__file__`
anything, ever again. They ask THIS module for a root, and this module's only
promise is that whatever it returns is a real git checkout. A failed refresh
is reported, and callers that build images require freshness explicitly.

Maintains ONE local, plain git clone (never a worktree of the process's own
install, never touching it) as a cache, kept current with a cheap fetch +
hard reset on every use — the same "idempotent, cheap when unchanged, verify
every call rather than trust a note beside it" philosophy sync.py's own
push_box_copy() already documents for the box's copy.

Process execution for git lives in repo.py, one of the four modules
tests/test_import_boundaries.py permits to import `subprocess`. This module
stays a policy layer over it (where, when, what to do on failure) rather than
becoming a fifth owner of process execution.
"""

from __future__ import annotations

import os
import sys

from cassini import repo

# The one, real, canonical origin — confirmed against this checkout's own
# `git remote -v` at the time this module was written (cassini-98u1), not
# assumed.
REMOTE_URL = "https://github.com/postindustria-tech/cassini.git"
BRANCH = "main"


class SourceCacheUnavailable(RuntimeError):
    """No source satisfying the caller's freshness requirement is available."""


class SourceCacheRefreshFailed(SourceCacheUnavailable):
    """A cache exists, but refreshing it failed. Only exact image reuse is safe."""

    def __init__(self, root: str, detail: str = "operation=unknown, category=unknown"):
        self.root = root
        self.detail = detail
        super().__init__(
            f"cassini source cache refresh failed at {root!r}; cached source may be stale ({detail}). "
            "Check Git, repository access and local cache permissions, then re-run before building an image."
        )


def _default_cache_dir() -> str:
    """`$XDG_CACHE_HOME/cassini/src`, or `~/.cache/cassini/src` — the same
    convention sync.py's own `_box_stamp_path()` already uses for this
    machine's cassini-related state."""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "cassini", "src")


def resolved_source_root(
    *,
    cache_dir: str | None = None,
    remote_url: str | None = None,
    branch: str = BRANCH,
    allow_stale: bool = True,
) -> str:
    """A real, git-verified cassini checkout's path — always, regardless of
    how this running process itself got onto the machine.

    Refreshes on every call (fetch + hard reset), the same way
    push_box_copy() re-verifies its own box-fingerprint on every call rather
    than trusting a prior answer: this function's cheapness when nothing has
    changed is exactly what makes calling it unconditionally, on every
    launch, acceptable rather than something a caller must throttle or cache
    across calls itself.

    A refresh failure against an EXISTING cache warns on stderr. Housekeeping
    may use that cache as-is; image builders pass `allow_stale=False` and get
    SourceCacheRefreshFailed with the cached root, so a launch can still check
    for an exact match without rebuilding from unrefreshed source. With no
    existing cache, a failed clone always raises SourceCacheUnavailable.

    Diagnostics retain the failing operation, fixed category and Git exit
    code, but omit the remote URL and raw errors: either may contain
    repository credentials. Writers of one cache serialize only their Git
    transaction; consumers that build images stage and verify a private copy.

    `cache_dir`/`remote_url` are overridable for tests, which use a
    `tmp_path`-local bare repo as the "origin" stand-in rather than reaching
    the real GitHub remote (cassini-98u1's own testing requirement) — never
    for production callers, which always take the defaults.
    """
    path = cache_dir or _default_cache_dir()
    url = remote_url or REMOTE_URL
    try:
        repo.sync_mirror(path, url, branch)
    except Exception as exc:
        detail = str(exc) if isinstance(exc, repo.SourceMirrorFailed) else "operation=unknown, category=unknown"
        # Another first-use caller may have completed its clone while this
        # caller waited. Judge cache availability after the transaction.
        if not os.path.isdir(os.path.join(path, ".git")):
            raise SourceCacheUnavailable(
                f"no cached cassini checkout at {path!r} and cloning failed ({detail}). "
                "Check Git, repository access and local cache permissions, then re-run."
            ) from None
        failure = SourceCacheRefreshFailed(path, detail)
        print(f"warning: {failure}", file=sys.stderr)
        if not allow_stale:
            raise failure from None
    return path
