"""Local git queries, and the decoder for their output. This machine, never the box.

The functions below run `git` against the worktree in front of you: they
answer what the repo IS, not what the box is doing. That is why they are not
runtime.py's — runtime.py owns transport TO the box.

They lived in main.py only because that is where everything lived. Splitting
them out drops the last `subprocess` import from main.py, which lets the
import-boundary lint's allowlist fall to empty: every remaining process
execution in the package now belongs to a module that owns process execution.

`sync_mirror()` (cassini-98u1) is a different shape of "local git": it does
not read the worktree in front of you, it maintains a SEPARATE plain clone —
srccache.py's cache — for exactly the case where the process in front of you
canNOT be trusted as a real checkout (a wheel install's own `__file__`
resolves into site-packages, which proves nothing about the repo). It is the
one function here that reaches a network remote, so "nothing here crosses a
network" is no longer true of this module as a whole; it still never touches
the BOX, which is the invariant this module actually exists to keep.

`fetch_trees()` and `object_ids()` (cassini-2i57.17) are the second such
mirror: the trees of the branch `cassini fleet bake` pre-builds, kept by the
fleet's source adapter (fleet/source.py), so the bake reads the commit and
its build inputs' object ids without a checkout. Like sync_mirror(), they
own the git mechanics only.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import shutil
import stat
import subprocess
import time
from collections.abc import Iterator


def billing_identity() -> str | None:
    """The caller's configured Git identity, without inventing a Unix user."""
    try:
        done = subprocess.run(["git", "config", "user.email"], capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout.strip() or None if done.returncode == 0 else None


def repo_root() -> str:
    r = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True)
    return r.stdout.strip() if r.returncode == 0 else os.getcwd()


# What `os.getcwd()` is reported as when the directory the process is in has
# been removed out from under it — an agent's worktree pruned mid-session is
# the real way this happens. Named rather than inlined so the refusal message
# and the test that pins it read the same literal.
CWD_GONE = "<this process's working directory no longer exists>"


def cwd_outside(root: str) -> tuple[str, str] | None:
    """`(cwd, root)` when this process is NOT standing in `root` or under it.
    `None` when they agree, which is the ordinary case.

    `repo_root()` above runs `git rev-parse --show-toplevel` in whatever
    directory the process happens to be in — and git does NOT always answer
    about that directory. `GIT_DIR` + `GIT_WORK_TREE` retarget it at another
    tree entirely; measured, not assumed:

        cd /tmp/a && GIT_DIR=/tmp/b/.git GIT_WORK_TREE=/tmp/b \\
            git rev-parse --show-toplevel   ->   /private/tmp/b

    That is not a hypothetical here. `.githooks/pre-commit`'s SECOND HAZARD
    exists because git exports those variables into every pre-commit hook
    child, and a linked worktree's hook leaked them into nested git calls
    that then targeted the REAL repo instead of the worktree
    (cassini-84/cassini-ux57, confirmed live 2026-08-19). A launch resolving
    its root that way syncs, runs and REPORTS ON somebody else's tree, with
    every number plausible — cassini-dche.

    What this canNOT catch, and no check inside a process can: a cwd that
    genuinely IS the other worktree. Nothing here is wrong in that case; the
    launch banner naming the worktree is the only defense, and it is what let
    the reporter notice at all.

    Both sides are realpath'd before comparing: git answers with symlinks
    resolved (`/private/tmp/...` on macOS) where `os.getcwd()` may not, and a
    guard that fired on that difference would refuse every launch on this
    machine.
    """
    try:
        here = os.path.realpath(os.getcwd())
    except OSError:
        # Not "no divergence": this process cannot say where it is, which is
        # strictly less trustworthy than knowing it is somewhere else.
        return (CWD_GONE, os.path.realpath(root))
    there = os.path.realpath(root)
    if here == there or here.startswith(there + os.sep):
        return None
    return (here, there)


def _unstaged_deletions(root: str) -> set[bytes]:
    """Tracked paths gone from the working tree whose deletion was never staged.

    `git status --porcelain -z`'s SECOND status column is the worktree state,
    independent of the index — it reads `D` exactly when a path git knows about
    is missing on disk, whether or not that deletion has been `git add`/`git
    rm`-ed. That is the one git query `--cached` alone cannot answer (cassini-2kt).
    A path already staged for deletion is harmless here: `--cached` has already
    stopped listing it, so re-excluding it below is a no-op.
    """
    r = subprocess.run(
        ["git", "-C", root, "status", "--porcelain", "-z"],
        capture_output=True,
        check=True,
    )
    deleted = set()
    for entry in r.stdout.split(b"\0"):
        if len(entry) >= 3 and entry[1:2] == b"D":
            deleted.add(entry[3:])
    return deleted


def git_manifest(root: str, include: tuple[str, ...] = ()) -> bytes:
    """The exact file set to mirror: NUL-separated `git ls-files` output (tracked + new).

    Feeds rsync's `--files-from` verbatim (sync.py's sync_tree()) — rsync stat()s every
    entry before transferring, so one path git still names but the working tree no
    longer has aborts the WHOLE transfer with exit 23/24. Filtering out unstaged
    working-tree deletions here is what keeps that list honest.

    `include` (cassini-g3sf) is the ADDITIVE counterpart to the `:(exclude)` list
    below: a profile's `[tool.cassini.sync] include` globs name paths this
    worktree's own `.gitignore` would otherwise hide from every pass above, for
    the case where a suite genuinely depends on a deliberately-gitignored
    artifact a CI prepare step fetches before the container runs (a pinned
    release bundle, a fetched fixture corpus) — without it the artifact is
    simply absent on the box and the suite silently degrades to a skip that
    exits 0. Implemented as a SECOND, separate `ls-files --others --ignored
    --exclude-standard` pass restricted to just those globs, then unioned in:
    the main call above must stay untouched so a profile naming no includes
    (the default) produces byte-identical output to before this parameter
    existed. A trailing `/` is stripped from each glob — `git ls-files`
    matches FILES, not directories, so `adcp-*/` (a natural way to name "this
    whole directory") would otherwise match nothing; `adcp-*` matches every
    file under it via the same prefix logic `:(exclude)` already relies on.
    """
    git = subprocess.run(
        [
            "git",
            "-C",
            root,
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
            "--",
            ".",
            ":(exclude).claude/worktrees",
            ":(exclude).claude/agent-memory",
            ":(exclude).claude/research",
            ":(exclude).beads",
            # Ephemeral runtime lock that scheduled-tasks churn creates/deletes; it's
            # tracked so ls-files lists it, but it can vanish between the snapshot and
            # rsync's stat → openrsync aborts the whole transfer. Irrelevant to tests.
            ":(exclude).claude/scheduled_tasks.lock",
            # Docker CLI runtime state, not worktree content. lifecycle.py sets
            # `HOME={workdir}` for every container it launches (cassini-hnco,
            # cassini-0cz0), so any `docker`/`buildx` invocation against that HOME
            # writes its own local state straight into the worktree root:
            # `.docker/.token_seed[.lock]` is the CLI's own anonymous-telemetry seed
            # (auto-created on first invocation, no explicit user action), and
            # `.docker/buildx/**` is buildx's builder-instance bookkeeping (refs,
            # lock, current, node ID). `--others --exclude-standard` picks both up
            # the moment they land untracked in a target repo whose own .gitignore
            # has no reason to anticipate its root doubling as a container's HOME —
            # that is cassini's side effect, not the target repo's to guard against.
            # Scoped to these specific subpaths (not all of `.docker/`) so a repo
            # that legitimately tracks Docker config under `.docker/` still mirrors
            # it (cassini-llb1).
            ":(exclude).docker/buildx",
            ":(exclude).docker/.token_seed*",
            # Same shape for a stray `.gitconfig`: whatever git identity that same
            # HOME resolves to, never repo content. Neither belongs on a SHARED,
            # multi-writer box regardless of which repo cassini is pointed at.
            ":(exclude).gitconfig",
        ],
        capture_output=True,
        check=True,
    )
    deleted = _unstaged_deletions(root)
    paths = [p for p in git.stdout.split(b"\0") if p and p not in deleted]

    if include:
        # `.strip("/")`: `git ls-files` matches FILES, so a directory-shaped
        # glob (`adcp-*/`) is normalised to `adcp-*` here, per this function's
        # own docstring above.
        globs = [g.strip("/") for g in include if g.strip("/")]
        if globs:
            ignored = subprocess.run(
                [
                    "git",
                    "-C",
                    root,
                    "ls-files",
                    "--others",
                    "--ignored",
                    "--exclude-standard",
                    "-z",
                    "--",
                    *globs,
                ],
                capture_output=True,
                check=True,
            )
            already = set(paths)
            for p in ignored.stdout.split(b"\0"):
                if p and p not in already:
                    paths.append(p)
                    already.add(p)

    return b"".join(p + b"\0" for p in paths)


def split0(blob: bytes) -> list[str]:
    return [p.decode("utf-8", "surrogateescape") for p in blob.split(b"\0") if p]


def gitignored(root: str, paths: list[str]) -> set[str]:
    """Subset of `paths` the worktree's ignore rules would exclude."""
    if not paths:
        return set()
    payload = b"".join(p.encode("utf-8", "surrogateescape") + b"\0" for p in paths)
    r = subprocess.run(
        ["git", "-C", root, "check-ignore", "-z", "--stdin"],
        input=payload,
        capture_output=True,
        check=False,
    )
    return set(split0(r.stdout))


def current_branch(root: str) -> str | None:
    """The checked-out branch, or None when detached.

    `git rev-parse --abbrev-ref HEAD` returns the literal string "HEAD" in a
    detached checkout. That is not a branch name — recording it as one makes
    every detached run look like the same branch — so it is normalised away
    here rather than at each call site.
    """
    r = subprocess.run(
        ["git", "-C", root, "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    name = r.stdout.strip()
    if r.returncode != 0 or not name or name == "HEAD":
        return None
    return name


# Bound both a stalled Git command and contention for this one cache. Fleet
# launches remain independent; only writers of the same checkout serialize.
_SOURCE_LOCK_TIMEOUT_S = 600
_SOURCE_GIT_TIMEOUT_S = 600


class SourceMirrorFailed(RuntimeError):
    """Credential-safe facts about a source-cache operation, never Git output."""

    def __init__(self, operation: str, category: str, returncode: int | None = None):
        self.operation = operation
        self.category = category
        self.returncode = returncode
        status = f", exit={returncode}" if returncode is not None else ""
        super().__init__(f"operation={operation}, category={category}{status}")


def _source_os_failure(operation: str, exc: OSError) -> SourceMirrorFailed:
    category = "permission-denied" if isinstance(exc, PermissionError) else "io-error"
    return SourceMirrorFailed(operation, category)


@contextlib.contextmanager
def _source_cache_lock(path: str) -> Iterator[None]:
    # Outside the checkout: clean -fdx must never unlink a held lock. Resolve
    # aliases before deriving the name, so two spellings cannot split the lock.
    lock_path = os.path.realpath(path) + ".lock"
    fd = None
    try:
        os.makedirs(os.path.dirname(lock_path), exist_ok=True)
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise SourceMirrorFailed("lock", "unsafe-lock-file")
        deadline = time.monotonic() + _SOURCE_LOCK_TIMEOUT_S
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise SourceMirrorFailed("lock", "lock-timeout") from None
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        yield
    except OSError as exc:
        raise _source_os_failure("lock", exc) from None
    finally:
        if fd is not None:
            os.close(fd)


def _source_git(operation: str, *args: str) -> None:
    # A launch can inherit Git's hook/worktree environment. It must not retarget
    # reset/clean at the user's checkout instead of this disposable cache.
    location_env = {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_PREFIX",
        "GIT_COMMON_DIR",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_CONFIG_PARAMETERS",
    }
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in location_env
        and key != "GIT_CONFIG_COUNT"
        and not key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))
    }
    env["GIT_TERMINAL_PROMPT"] = "0"
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes -o ConnectTimeout=15")
    try:
        subprocess.run(
            ["git", *args],
            capture_output=True,
            text=True,
            check=True,
            timeout=_SOURCE_GIT_TIMEOUT_S,
            env=env,
        )
    except subprocess.CalledProcessError as exc:
        raise SourceMirrorFailed(operation, "git-exit", exc.returncode) from None
    except subprocess.TimeoutExpired:
        raise SourceMirrorFailed(operation, "timeout") from None
    except FileNotFoundError:
        raise SourceMirrorFailed(operation, "git-unavailable") from None
    except OSError as exc:
        raise _source_os_failure(operation, exc) from None


def sync_mirror(path: str, remote_url: str, branch: str = "main") -> None:
    """Refresh one disposable source checkout under its own bounded writer lock.

    Clone shallowly on first use; otherwise fetch, reset and clean as one
    transaction. Failures carry only a fixed operation/category and exit code;
    URLs, argv and raw Git output can contain credentials and never escape.
    This serializes writers, not consumers of the returned mutable checkout.
    Image builds must copy aside and rehash before consuming their context.
    """
    with _source_cache_lock(path):
        if not os.path.isdir(os.path.join(path, ".git")):
            _source_git("clone", "clone", "--quiet", "--depth", "1", "--branch", branch, remote_url, path)
            return
        _source_git("fetch", "-C", path, "fetch", "--quiet", "origin", branch)
        _source_git("reset", "-C", path, "reset", "--hard", f"origin/{branch}")
        # Clean ignored and untracked files too: this cache is a build context,
        # never a workspace. The adjacent lock survives this cleanup.
        _source_git("clean", "-C", path, "clean", "--quiet", "-fdx")


# How long one fetch of a mirror below may take. A fetch that hangs would
# otherwise hold the rebake's cron lock, and every later tick would skip.
_FETCH_TIMEOUT_S = 600


class MirrorUnreadable(RuntimeError):
    """A git command on the trees-only mirror below failed, timed out, or
    could not be run; the message says which, with git's last line."""


def _mirror_git(*args: str) -> str:
    """git, for the trees-only mirror below: never a prompt for a
    credential (a public repository needs none, and cron has no terminal),
    a pathspec read as a path, and bounded. Raises MirrorUnreadable."""
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LITERAL_PATHSPECS": "1"}
    # The subcommand, past `-C <dir>`: what a message names.
    verb = next((a for i, a in enumerate(args) if not a.startswith("-") and (i == 0 or args[i - 1] != "-C")), "")
    try:
        done = subprocess.run(
            ["git", *args], capture_output=True, text=True, check=True, env=env, timeout=_FETCH_TIMEOUT_S
        )
    except subprocess.CalledProcessError as exc:
        said = (exc.stderr or "").strip().splitlines()
        raise MirrorUnreadable(said[-1] if said else f"git {verb} exited {exc.returncode}") from None
    except subprocess.TimeoutExpired:
        raise MirrorUnreadable(f"git {verb} did not finish within {_FETCH_TIMEOUT_S}s") from None
    except OSError as exc:
        raise MirrorUnreadable(f"git could not be run: {exc}") from None
    return done.stdout


def fetch_trees(mirror: str, remote_url: str, branch: str) -> str:
    """Make `mirror` a bare copy of `branch` of `remote_url` as it is now,
    trees only, and return the commit id at its head (cassini-2i57.17).

    sync_mirror()'s sibling for `cassini fleet bake`, which needs only the
    object id of a few paths at the branch's head, never their content: a
    depth-1 clone with `--filter=blob:none`, fetched again on every call.
    A mirror holds one remote: the caller keys `mirror` by `remote_url`, so
    a profile that moved its repository gets a mirror of its own. A
    `mirror` that is not a git directory (one a killed clone left) is cloned
    over. Raises MirrorUnreadable.
    """
    if not os.path.isfile(os.path.join(mirror, "HEAD")):
        if os.path.isdir(mirror):
            shutil.rmtree(mirror)
        os.makedirs(os.path.dirname(mirror) or ".", exist_ok=True)
        _mirror_git(
            "clone", "--quiet", "--bare", "--depth", "1", "--single-branch", "--branch", branch,
            "--filter=blob:none", remote_url, mirror,
        )  # fmt: skip
    else:
        _mirror_git(
            "-C", mirror, "fetch", "--quiet", "--depth", "1", "--filter=blob:none", "origin",
            f"+refs/heads/{branch}:refs/heads/{branch}",
        )  # fmt: skip
    return _mirror_git("-C", mirror, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").strip()


def object_ids(mirror: str, commit: str, paths: tuple[str, ...]) -> dict[str, str]:
    """The object id at `commit` of each of `paths` that names an entry of
    its tree, as `git rev-parse <commit>:<path>` gives it: a blob's for a
    file. A path that names nothing is left out. `git ls-tree` reads trees
    only, so fetch_trees()'s mirror answers without fetching a blob.
    Raises MirrorUnreadable."""
    listed = _mirror_git("-C", mirror, "ls-tree", "-z", "--full-tree", commit, "--", *paths)
    found: dict[str, str] = {}
    for entry in listed.split("\0"):
        if entry:
            meta, _, path = entry.partition("\t")
            found[path] = meta.split()[2]
    return found


def worktree_name(root: str) -> str:
    """The human-readable worktree identity, e.g. `salesagent-1210`.

    Paired with `worktree_id()`'s sha1 everywhere labels are built: the hash is
    what stays stable and collision-free, this is what a person can read. A
    monitor with only the hash prints `sa-0c74d963`.
    """
    return os.path.basename(root.rstrip("/"))
