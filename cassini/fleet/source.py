"""What `cassini fleet bake` keeps where it bakes: its source's mirror
and its failed attempts (cassini-2i57.17), cassini's own source, and the
supervisor image built from it on the builder (cassini-2i57.19).

Adapters, which fleet/context.py builds once per command, as it builds the
journal: the source is the repository the profile names, read for real in a
fake world or not; the supervisor's is cassini's own, likewise; the record
is a real file; the build is real with a fake world too, and replaced by a
world-driven one there.

`GitSource` is ports.SourceReader over a trees-only git mirror of the
profile's branch, through cassini/repo.py, which owns local git. It lives
under `$XDG_CACHE_HOME/cassini/fleet-bake/`, one per profile and repository
(`<profile>-<hash of the URL>.git`), a cache: removing it costs one clone.
scripts/fleet-cron.sh kept the same mirror under the state directory before
(salesagent.git there is no longer read).

`CassiniSource` is ports.SupervisorReader over srccache's clone of origin/
main — the same cache a launch's own fingerprint check reads
(cassini-98u1) — so the supervisor image a bake pre-builds is stamped with
the fingerprint of the main every client's check hashes.

`SshSupervisorBuild` is ports.SupervisorBuild: the tree CassiniSource read,
copied aside the moment the bake ships it (fsutil.staging_dir, so the
source cache's own readers cannot move it under the copy), shipped to the
builder over rsync (sync.py, the one owner of rsync) and built on the
builder's rootless daemon by the launch's own build, run there over ssh
(runtime._run_remote, the way the deletion fence addresses its machine). The
repository is private, so the builder cannot fetch the commit itself;
nothing it runs needs a credential, and the tree is taken off the builder
again once the image is built and stamped.

`fake.WorldSupervisorBuild` is the same port for a fake world, beside the
world file's other adapters.

`AttemptFiles` is ports.BakeAttempts as files in the state directory
(`$XDG_STATE_HOME/cassini`, or `~/.local/state/cassini`, where the cron's
logs and the fleet's journal go): `rebake-failed-<pool>-<inputs>`, holding
the time the bake failed, the names and the content scripts/fleet-cron.sh
gave the same record, so a failure the cron recorded before this module
still holds its inputs. Clearing a pool removes its own files by exact name,
never a pool whose name only starts with the same letters (the cron's
`rm -f rebake-failed-<pool>-*` took `spot-2`'s with `spot`'s).
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType

from cassini import daemon, fsutil, runtime, srccache, sync
from cassini import repo as repo_mod
from cassini.fingerprint import image_fingerprint
from cassini.fleet.ports import SourceTree, SourceUnreadable, SupervisorSource

_PREFIX = "rebake-failed-"
# The time a failed attempt holds, as `date -u +%Y-%m-%dT%H:%M:%SZ` wrote it.
_STAMP = "%Y-%m-%dT%H:%M:%SZ"
# A pool name (fleet/config.py: a lowercase DNS label) and a git object id.
_RECORD = re.compile(r"rebake-failed-(?P<pool>[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)-(?P<inputs>[0-9a-f]{40})")


def _base(variable: str, *default: str) -> Path:
    given = os.environ.get(variable)
    return Path(given) if given else Path(os.path.expanduser("~"), *default)


def mirror_root() -> Path:
    """`$XDG_CACHE_HOME/cassini/fleet-bake`, or `~/.cache/cassini/fleet-bake`."""
    return _base("XDG_CACHE_HOME", ".cache") / "cassini" / "fleet-bake"


def state_root() -> Path:
    """`$XDG_STATE_HOME/cassini`, or `~/.local/state/cassini`."""
    return _base("XDG_STATE_HOME", ".local", "state") / "cassini"


class GitSource:
    """ports.SourceReader: the profile's branch, fetched into this
    machine's trees-only mirror on every read."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root if root is not None else mirror_root()

    def read(self, name: str, repo: str, branch: str, paths: tuple[str, ...]) -> SourceTree:
        # One mirror per profile and repository: a profile that names
        # another repository reads a mirror of that one.
        keyed = hashlib.sha1(repo.encode(), usedforsecurity=False).hexdigest()[:12]
        mirror = self.root / f"{name}-{keyed}.git"
        try:
            commit = repo_mod.fetch_trees(str(mirror), repo, branch)
            objects = repo_mod.object_ids(str(mirror), commit, paths)
        except (repo_mod.MirrorUnreadable, OSError) as exc:
            raise SourceUnreadable(f"branch {branch} of {repo} could not be read: {exc}") from None
        return SourceTree(commit=commit, objects=MappingProxyType(objects))


class CassiniSource:
    """ports.SupervisorReader: cassini's own source, resolved the way a
    launch's fingerprint check resolves it, read on every use."""

    def read(self) -> SupervisorSource:
        try:
            root = srccache.resolved_source_root(allow_stale=False)
            fingerprint = image_fingerprint(root=root)
        except (srccache.SourceCacheUnavailable, OSError) as exc:
            raise SourceUnreadable(f"cassini's own source could not be read: {exc}") from None
        return SupervisorSource(root=root, fingerprint=fingerprint)


# Where the bake's supervisor source lands on the builder, outside the
# pre-build's own checkout tree (which its script removes): the build's
# context, taken off the box again once the image is built and stamped.
# A literal `~`-spelled path. The runtime operations expand only its leading
# home marker and quote the suffix; rsync expands the same leading marker
# in its remote spec, so both transports address the same tree.
_BUILDER_DIR = "~/cassini-fleet-bake-supervisor"
# How often the build waits for the builder's rootless daemon to answer,
# and how long one ask of it may take: a connect bound plus the check.
_DAEMON_POLL_S = 15.0
_DAEMON_ASK_S = 30.0
_DAEMON_READY_S = 5 * 60.0


class SshSupervisorBuild:
    """ports.SupervisorBuild: the tree shipped to the builder and built
    there by its own rootless daemon, as a run's launch builds the image on
    the box it runs on."""

    def __init__(self, builder: daemon.Builder) -> None:
        self.builder = builder

    def build(
        self,
        host: str,
        source: SupervisorSource,
        *,
        timeout_s: float,
        check_builder: Callable[[], None] | None = None,
    ) -> str | None:
        # The tree the image builds from must be the tree the fingerprint
        # was computed over, and it must still be that tree when rsync reads
        # it: the source cache is refreshed by every reader, so a run that
        # resolved a newer main since the bake did resets it under us, hard,
        # while this very build waits for the builder's daemon. The bake
        # copies the checkout aside and fingerprints the copy, so what ships
        # is frozen and a main that moved is refused before anything reaches
        # the builder -- shipping the cache directly would stamp a
        # fingerprint the content does not have, the wrong supervisor,
        # wearing the right label.
        with fsutil.staging_dir("fleet-supervisor-source") as hold:
            staged = hold / "tree"
            try:
                shutil.copytree(source.root, staged, symlinks=True)
                current = image_fingerprint(root=str(staged))
            except OSError as exc:
                return f"cassini's source could not be read to be shipped: {exc}"
            if current != source.fingerprint:
                return (
                    f"cassini's source now hashes {current}, not {source.fingerprint}: "
                    "it moved since the bake resolved it"
                )
            endpoint = self._await_daemon(host, timeout_s, check_builder)
            if isinstance(endpoint, str):
                return endpoint
            try:
                runtime.ensure_box_directory(_BUILDER_DIR, host=host, expand_tilde=True)
            except Exception as exc:  # noqa: BLE001 -- the transport's own failure, returned as why
                return f"the source could not reach the builder: {type(exc).__name__}: {exc}"
            # The tree is the repository's private source: whatever comes of
            # the shipping, the build and the check below, it leaves the
            # builder again -- the flow's own why first, a clean-up that
            # failed named after it (the bake deletes the builder too, but a
            # deletion that fails must not leave the source on the box
            # unsaid).
            left_behind: str | None = None
            try:
                why = self._ship_and_build(endpoint, staged, source.fingerprint)
            finally:
                left_behind = self._take_tree_off(host)
            if left_behind is not None:
                why = left_behind if why is None else f"{why}; {left_behind}"
            return why

    def _take_tree_off(self, host: str) -> str | None:
        """The staged source off the builder, whatever came of the build
        that used it: why it stayed, or None when it is gone."""
        try:
            gone = runtime.remove_box_tree(_BUILDER_DIR, host=host, expand_tilde=True)
        except Exception as exc:  # noqa: BLE001 -- the clean-up must not mask the flow's own failure
            return f"the shipped source was not removed from the builder: {type(exc).__name__}: {exc}"
        if gone.returncode != 0:
            return f"the shipped source was not removed from the builder: {_tail(gone.stderr or gone.stdout)}"
        return None

    def _ship_and_build(self, endpoint: daemon.BuilderEndpoint, staged: Path, fingerprint: str) -> str | None:
        """The staged tree to the builder, the image built from it on its
        rootless daemon, and the stamp checked: None when the image is built
        and carries the stamp, else why it did not."""
        shipped = sync.rsync_push_tree(endpoint.host, str(staged), _BUILDER_DIR)
        if shipped is not None:
            return f"the source could not reach the builder: {shipped}"
        built = self.builder.build_supervisor(endpoint, _BUILDER_DIR, fingerprint)
        if built.returncode != 0:
            return f"the supervisor image was not built on the builder: {_tail(built.stderr or built.stdout)}"
        # The label the launch's check reads: the build stamps it from the
        # argument above, and an image without it would leave every first
        # run rebuilding the supervisor -- the bake would have bought
        # nothing (the builder's step refuses the same way).
        stamped = self.builder.check_fingerprint(endpoint, fingerprint)
        if stamped.returncode != 0:
            return (
                "the built image does not carry the named fingerprint as its cassini.src-fingerprint label; "
                f"the check said: {_tail(stamped.stderr or stamped.stdout)}"
            )
        return None

    def _await_daemon(
        self, host: str, timeout_s: float, check_builder: Callable[[], None] | None
    ) -> daemon.BuilderEndpoint | str:
        """Until the builder's rootless daemon answers, or why it never
        did. The builder's own cloud-init brings it up while this waits.
        Each ask is bounded by the time the wait has left, and so is every
        sleep between asks, so the wait ends within `timeout_s` whatever
        the daemon does; and the last ask's own failure -- an ssh that
        could not reach the builder, a docker that refused -- is kept and
        named in the why, because a daemon that never came up and a
        builder that never answered must not read as the same thing."""
        timeout_s = min(timeout_s, _DAEMON_READY_S)
        deadline = time.monotonic() + timeout_s
        next_check = time.monotonic() + _DAEMON_POLL_S
        last = "no ask was made"
        while True:
            now = time.monotonic()
            if check_builder is not None and next_check <= now < deadline:
                check_builder()
                now = time.monotonic()
                next_check = now + _DAEMON_POLL_S
            left = deadline - now
            if left <= 0:
                return (
                    f"the builder's rootless daemon did not answer within {timeout_s / 60:.0f} minutes; "
                    f"the last ask said: {last}"
                )
            try:
                asked = self.builder.probe(host, timeout=min(_DAEMON_ASK_S, left))
            except Exception as exc:  # noqa: BLE001 -- a connect that failed, tried again
                last = f"{type(exc).__name__}: {exc}"
            else:
                if isinstance(asked, daemon.BuilderEndpoint):
                    return asked
                last = _tail(asked.stderr or asked.stdout)
                # The alias itself is installed before waiting. A DNS error
                # for its underlying MagicDNS name may be a joining worker;
                # an unresolved literal alias means our local route is gone.
                missing_alias = f"could not resolve hostname {host.lower()}:" in last.lower()
                # Tailscale may answer before cloud-init installs the login
                # user/key, so initial authentication denial is retriable too.
                permanent = any(
                    message in last.lower()
                    for message in (
                        "host key verification failed",
                        "remote host identification has changed",
                    )
                )
                if missing_alias or permanent or asked.returncode == 78:
                    return f"builder readiness refused for {host}: {last}"
            time.sleep(min(_DAEMON_POLL_S, max(0.0, deadline - time.monotonic())))


def _tail(output: str | None) -> str:
    """The last line of a failed command's output, its evidence."""
    lines = (output or "").strip().splitlines()
    return lines[-1] if lines else "no output"


class AttemptFiles:
    """ports.BakeAttempts: one file per pool and inputs that failed."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root if root is not None else state_root()

    def _path(self, pool: str, inputs: str) -> Path:
        return self.root / f"{_PREFIX}{pool}-{inputs}"

    def failed_at(self, pool: str, inputs: str) -> datetime | None:
        try:
            text = self._path(pool, inputs).read_text().strip()
        except FileNotFoundError:
            return None
        try:
            return datetime.strptime(text, _STAMP).replace(tzinfo=timezone.utc)
        except ValueError:
            # The file is the record; a time it does not hold still holds
            # the inputs. Its own age stands in.
            mtime = self._path(pool, inputs).stat().st_mtime
            return datetime.fromtimestamp(int(mtime), timezone.utc)

    def record(self, pool: str, inputs: str, at: datetime) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self._path(pool, inputs).write_text(at.astimezone(timezone.utc).strftime(_STAMP) + "\n")

    def clear(self, pool: str) -> None:
        if not self.root.is_dir():
            return
        for path in self.root.iterdir():
            found = _RECORD.fullmatch(path.name)
            if found is not None and found["pool"] == pool:
                path.unlink(missing_ok=True)
