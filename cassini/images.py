"""Making an image current with its source, and naming it by digest (cassini-ry7g.2).

A slice runs on its worktree's test image (`ensure_image()`, called by
`slices.py` inside the supervisor) and a launch starts the supervisor from
cassini's own image (`assert_image_matches_source()`, called by `launch.py`).
Each reads the image's source stamp, rebuilds the image when the stamp does
not match its source, then asks the daemon what the image resolves to and
returns that digest, which the caller launches by.

## Why the image checks are not in lifecycle.py

The digest is read AFTER the rebuild: a build that BuildKit reported as a
success, or a stamp that already matched, is only trusted once the daemon
that will run the image says it has it (cassini-unhj). `lifecycle.py`
receives a mutator and no observer (docs/architecture/daemon-boundary.md,
design step 4), so a read that has to come after a build cannot happen there.

So this module sequences. Every read is an `Observer` method, through the
`daemon.Observer` it is handed; every decision and every build is
`lifecycle.py`'s (`rebuild_if_stale`, `confirmed_digest`,
`stamped_fingerprint`, `worktree_image_build`, `supervisor_image_build`),
through the `daemon.Mutator` it is handed. The same split as `kill.py`.
"""

from __future__ import annotations

from collections.abc import Callable

from cassini import daemon, lifecycle, srccache
from cassini import labels as lbl
from cassini.fingerprint import image_fingerprint as supervisor_image_fingerprint
from cassini.runtime import CompletedProcess


def ensure_image(
    observer: daemon.Observer,
    mutator: daemon.Mutator,
    wid: str,
    dest: str,
    *,
    compose_file: str = "docker-compose.e2e.yml",
    service: str = "tests",
) -> str:
    """Build the per-worktree test image if it does not match its source, and
    return the DIGEST the verified daemon confirmed for it.

    The compose file and the SERVICE come from the repo's profile: agent-stark
    builds `.devcontainer/docker-compose.yml`'s `app`, and `<wid>-tests` names a
    service it does not have (cassini-5r7). Defaults reproduce salesagent's
    values so a caller that has no profile behaves exactly as before.

    The tag is derived from the run's IDENTITY, not from the wid alone
    (cassini-b90). `<wid>-<service>` is not cassini's convention — it is what
    compose itself produces from `COMPOSE_PROJECT_NAME={project}`, and this
    literal only PREDICTS that name for the stamp read below. A slice and a
    full run of the same worktree build from two DIFFERENT mirror roots and both
    exported the wid, so each silently resolved the other's image: whichever ran
    first won, and the second graded code it never built. Deriving the project
    from the root makes the two un-collidable.

    Slice-path only, deliberately. `supervisor.run_environment` documents that
    the full-run export is load-bearing for the tested repo's own
    `run_all_tests.sh dc() -p "$COMPOSE_PROJECT_NAME"`, and that repo is not
    this one; a slice never invokes it. Note this does NOT make the two roots'
    app STACKS distinguishable by name — `scripts/test-stack.sh cmd_up()`
    exports `adcp-test-$$` unconditionally, so the stack's project is not
    cassini's to choose. That is exactly why removal is bounded by WORKDIR
    rather than by project name (see `state.containers_for`).

    cassini-ld28: used to treat an image that merely EXISTS under this name as
    current, forever — a target repo's Dockerfile/dependency change after a
    worktree's first slice was never rebuilt for the rest of that worktree's
    life. Now goes through `lifecycle.rebuild_if_stale()`, the same
    fingerprint-stamp/compare/rebuild decision the supervisor image uses.

    cassini-ockg: a WRITE-side operation (this builds), so it refuses on a
    failed handshake rather than guessing which daemon it just handed a build
    to. When called from inside the supervisor (a slice's own fast path),
    this is the container's own FIRST daemon-touching call — it verifies
    against `CASSINI_EXPECTED_DAEMON`, the identity the client already
    confirmed at launch, not a fresh opinion this process forms on its own.
    Cached per process, so a client-side call immediately after a launch's
    own handshake costs nothing extra.

    cassini-unhj (identity roadmap step 4): returns the digest (`sha256:<id>`),
    not the mutable `{project}-{service}` tag this function builds under.
    `slices.run_slice_supervised()`'s own `docker run` launches BY THAT
    DIGEST, so a concurrent rebuild of this same tag (cassini-atty's observed
    create/tag->untag/delete->60s-with-no-such-tag->create/tag sequence)
    cannot yank the image out from under a slice that already resolved it
    here — the daemon holds a digest-referenced image as long as a container
    references it, tag or no tag.
    """
    lifecycle.verified_daemon()
    project = lifecycle.compose_project(wid, dest)
    image = f"{project}-{service}"
    stamped = lifecycle.stamped_fingerprint(observer.inspect_image(image))
    current = lifecycle.remote_source_fingerprint(dest)
    build = lifecycle.worktree_image_build(
        mutator,
        image=image,
        dest=dest,
        project=project,
        compose_file=compose_file,
        service=service,
        fingerprint=current,
    )
    return ensure_image_current(observer, image, stamped=stamped, current=current, build=build)


def assert_image_matches_source(
    observer: daemon.Observer, mutator: daemon.Mutator, *, repo_root: str | None = None
) -> str:
    """Make the supervisor image match this source, rebuilding it if it does
    not, and return the DIGEST the verified daemon confirmed for it
    (cassini-unhj, identity roadmap step 4) -- not the mutable
    `lifecycle.SUPERVISOR_IMAGE` tag. `launch.start_run()` starts the
    supervisor container BY THAT DIGEST, so a concurrent rebuild destroying
    the tag (cassini-atty's own live-watched create/tag->untag/delete->60s-
    with-no-such-tag->create/tag sequence) cannot yank the image out from
    under a launch that already resolved it here.

    Why it rebuilds rather than refuses, and when it still refuses, is
    `lifecycle.supervisor_image_build()`'s to say. The digest confirmation
    runs on every call, not only after a rebuild.
    """
    stamped = observer.image_label(lifecycle.SUPERVISOR_IMAGE, lbl.SRC_FINGERPRINT)
    # cassini-98u1: resolved via srccache, never `__file__` — a wheel install's
    # own `__file__` resolves into site-packages, which never has this repo's
    # pyproject.toml/README.md that Dockerfile.supervisor's own COPY needs, so
    # a rebuild's docker build context used to fail outright. `repo_root`
    # stays as an explicit override (tests, and any future caller that
    # already has a build context on hand) — only the *default* changes.
    refresh_failed = False
    try:
        root = repo_root or srccache.resolved_source_root(allow_stale=False)
    except srccache.SourceCacheRefreshFailed as exc:
        root = exc.root
        refresh_failed = True
    # The IMAGE hash, not the union: Dockerfile.supervisor and bin/* reach the
    # box but are not inside the image, so a change to them must trigger a PUSH
    # and must never block a run behind a full rebuild.
    #
    # cassini-98u1: fingerprinted from the SAME resolved `root` the rebuild
    # actually builds from — computing it from this process's own (possibly
    # wheel-narrowed) source instead would bake a fingerprint into the image
    # that never changes when origin does, since a local wheel install's own
    # content is frozen until reinstalled. That would make the "already
    # matches" fast path true forever after the first real rebuild, silently
    # skipping every later rebuild a genuine origin change should have
    # triggered.
    current = supervisor_image_fingerprint(root=root)
    build = lifecycle.supervisor_image_build(
        mutator, root=root, stamped=stamped, current=current, source_refresh_failed=refresh_failed
    )
    return ensure_image_current(observer, lifecycle.SUPERVISOR_IMAGE, stamped=stamped, current=current, build=build)


def ensure_image_current(
    observer: daemon.Observer,
    image: str,
    *,
    stamped: str,
    current: str,
    build: Callable[[], CompletedProcess],
) -> str:
    """Rebuild `image` when its stamp does not match its source
    (`lifecycle.rebuild_if_stale()`), then confirm what it resolves to on the
    verified daemon, whether or not a rebuild ran. Returns the digest."""
    rebuilt = lifecycle.rebuild_if_stale(image, stamped=stamped, current=current, build=build)
    return confirm_image_digest(observer, image, stamped=stamped, rebuilt=rebuilt)


def confirm_image_digest(observer: daemon.Observer, image: str, *, stamped: str, rebuilt: bool) -> str:
    """Ask the VERIFIED daemon (`daemon.Observer`, which enforces
    `verified_daemon()` per step 3a/cassini-4ly5, never a raw subprocess
    call) what `image` resolves to RIGHT NOW, and return its `.Id`, or refuse
    naming both facts (`lifecycle.confirmed_digest()`).

    Its own step, so a test drives the confirmation without a build in front
    of it.
    """
    return lifecycle.confirmed_digest(observer.inspect_image(image), image=image, stamped=stamped, rebuilt=rebuilt)
