"""The supervisor image must carry the tools a real run invokes.

Every entry here was a live failure, not a hypothetical:

- no `uv`          -> "Import validation failed!" before a single container started
- no `docker`      -> reached "Starting Docker test stack..." and died with 127,
                      because on trixie `docker.io` only RECOMMENDS the CLI
- old `docker-compose` -> Debian trixie's own package trails Docker's releases
                      badly (2.26.1 measured against the box host's 2.40.3) and
                      predates --provenance/--sbom, which lifecycle.py's compose
                      build always carries -- the outage tracked as cassini-1ufy
                      / cassini-hq3s. Docker's own pinned docker-compose-plugin
                      replaces it.
- no `docker buildx`  -> a heredoc COPY in Dockerfile.test fails silently under
                      the legacy builder
- no `git`         -> run_all_tests.sh reconstructs the tree's git state
- no `curl`        -> every run died with "Timeout waiting for services" after
                      360s, while the stack was healthy and the port answered
                      200 — the health probe is `curl -sf .../health`

This is a Dockerfile contract test: it reads the recipe rather than running the
image, so it costs nothing in CI and still fails the moment someone drops a
package. Whether the built image ACTUALLY works is proven separately, by
running it (recorded on cassini-03k.5.11) -- a source scan cannot establish
that, and pretending otherwise would be exactly the "green gate over nothing"
this suite is meant to prevent.
"""

from __future__ import annotations

from pathlib import Path

import pytest

DOCKERFILE = Path(__file__).resolve().parent.parent / "Dockerfile.supervisor"


@pytest.fixture(scope="module")
def recipe() -> str:
    return DOCKERFILE.read_text()


@pytest.fixture(scope="module")
def directives(recipe: str) -> str:
    """The recipe with comments stripped.

    The comments deliberately NAME the wrong packages while explaining why they
    are wrong, so a scan of the raw text finds `docker.io` in the very prose
    warning against it. Asserting on directives keeps the documentation free to
    discuss the trap.
    """
    return "\n".join(ln for ln in recipe.splitlines() if not ln.strip().startswith("#"))


@pytest.mark.parametrize(
    "package",
    [
        "docker-ce-cli",
        "docker-compose-plugin",
        "docker-buildx-plugin",
        "git",
        "ca-certificates",
        "curl",
    ],
)
def test_the_image_installs_the_tools_a_run_invokes(directives: str, package: str) -> None:
    assert package in directives, f"{package} dropped from the supervisor image; a real run needs it"


def test_docker_toolchain_versions_are_pinned_not_floating(directives: str) -> None:
    """cassini-1ufy: a floating/Debian-packaged compose silently drifted three
    major versions behind the box host it runs work on, and the gap broke
    every slice rebuild the moment lifecycle.py started relying on a flag the
    stale compose did not know. Each of the three packages must carry an
    explicit `=<version>` pin so that gap cannot reopen unnoticed."""
    for package in ("docker-ce-cli", "docker-compose-plugin", "docker-buildx-plugin"):
        assert f"{package}=" in directives, f"{package} is not pinned to a specific version"


def test_docker_io_is_not_used_as_a_shortcut(directives: str) -> None:
    """`docker.io` looks like it provides the CLI and does not. Naming the
    packages beats relying on a recommends graph that changes between releases."""
    assert "docker.io" not in directives


def test_uv_is_present_but_the_apps_dependencies_are_not(recipe: str, directives: str) -> None:
    """The distinction that keeps this image honest: uv RESOLVES the app's
    environment from the mounted tree's own lockfile at run time, so there is
    exactly one definition of what the tests need -- the app repo's. Baking the
    app's requirements here would create a second one that can disagree."""
    assert "uv" in directives
    assert "requirements.txt" not in directives, "the app's dependencies must not be baked into this image"


def test_no_user_is_baked_in(recipe: str) -> None:
    """Identity is supplied at run time from whichever machine docker runs on.
    A baked uid is right on one machine and wrong on another."""
    lines = [ln.strip() for ln in recipe.splitlines() if ln.strip().startswith("USER ")]
    assert lines == [], f"a USER directive was baked in: {lines}"


def test_the_image_is_stamped_with_its_source(directives: str) -> None:
    """Without this label a drifted image runs old code silently
    (cassini-03k.5.12)."""
    assert "CASSINI_SRC_FINGERPRINT" in directives
    assert "cassini.src-fingerprint" in directives
