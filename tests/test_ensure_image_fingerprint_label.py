"""cassini-gl8s: `ensure_image()` no longer stamps `cassini.src-fingerprint`
with a bare-`FROM` retag -- it hands `docker compose build` a SECOND `-f`
file whose `services.<service>.build.labels` sets the label directly.

`tests/test_guards_attested_compose_build.py` and `tests/
test_ensure_image_attested_build.py` (both deleted by this same ticket)
guarded the OLD mechanism: a regex over the argv shape, and a fake `docker`
modelling the exact daemon-dependent failure (an OCI attestation index a
bare `FROM` cannot resolve locally) that mechanism was fragile to. Neither
premise exists anymore -- there is no retag argv shape to scan for, and no
bare `FROM` left to fail against an attested build. What replaces them is
this: does the label ACTUALLY land on a REAL image built by a REAL daemon,
the same kind of live proof cassini-2b6c and cassini-hq3s both did for this
exact code path.

Deliberately `pytest.mark.capture`, not part of `make quality-fast`'s own
batch (Makefile's `-m "not capture and not dind and not tui"`) -- this
touches the one real Docker daemon a worktree does not get its own copy of.

## Why this drives `daemon.Mutator.build_on_box()`, not `images.ensure_image()`

`ensure_image()` opens with `verified_daemon()`, which refuses any daemon
that does not report `rootless` in `SecurityOptions` (cassini-ogvi) -- true
of `host()`'s own real box, not necessarily of whatever answers `docker` on
a contributor's machine (a plain rootful Docker Desktop, measured on this
one). That precondition is a SEPARATE, already-covered concern (cassini-
ockg/cassini-4ly5/cassini-atty); dragging it into this file would make a
test about "does the override file label the image" also a test about "is
this laptop's daemon rootless", failing for a reason that has nothing to do
with what this file is about.

So this drives `Mutator.build_on_box()` -- the capability `ensure_image()`'s
own `build()` closure calls, which holds the script since cassini-ry7g.6 --
with `run_remote()` standing in as it behaves once `on_workload_host()` is
true: `["bash", "-c", cmd]` on this machine. `tests/test_per_repo_facts.py`
treats that same equivalence as load-bearing for its own goldens (see its
`_local_run_remote()`).
"""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path

import pytest

from cassini import labels as lbl
from cassini import runtime
from tests import capabilities, capture

pytestmark = pytest.mark.capture

_DOCKERFILE = 'FROM alpine:3.20\nCMD ["true"]\n'
_COMPOSE = """\
services:
  tests:
    build:
      context: .
      dockerfile: Dockerfile.test
"""


def _labels(tag: str) -> dict[str, str]:
    out = subprocess.run(
        ["docker", "image", "inspect", tag, "--format", "{{json .Config.Labels}}"],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(out.stdout) or {}


def _build(monkeypatch, dest: Path, project: str, fingerprint: str) -> subprocess.CompletedProcess:
    """`Mutator.build_on_box()` for `dest`, run on this machine. Records that
    the build asked for the transport it always used: streamed, and raising
    on failure."""
    asked: list[tuple[bool, bool]] = []

    def run_remote(cmd: str, *, stream: bool = False, check: bool = True, **_kw) -> subprocess.CompletedProcess:
        asked.append((stream, check))
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=False)

    monkeypatch.setattr(runtime, "_run_remote", run_remote)
    result = capabilities.mutator().build_on_box(
        dest=str(dest),
        project=project,
        compose_file="docker-compose.e2e.yml",
        service="tests",
        fingerprint_label=lbl.SRC_FINGERPRINT,
        fingerprint=fingerprint,
    )
    assert asked == [(True, True)], f"the build asked for a different transport: {asked}"
    return result


@pytest.fixture
def scratch_repo(tmp_path: Path) -> Path:
    """A real, minimal build context -- just enough for `docker compose
    build` to produce an image, nothing this file's own assertions need to
    look past."""
    dest = tmp_path / "repo"
    dest.mkdir()
    (dest / "Dockerfile.test").write_text(_DOCKERFILE)
    (dest / "docker-compose.e2e.yml").write_text(_COMPOSE)
    return dest


@pytest.fixture
def project(scratch_repo: Path) -> str:
    """Unique per test run, so concurrent sessions on this same machine
    (cassini-88w's own lesson: this box's one real daemon is shared) never
    collide over an image tag or a leftover override file."""
    capture.require_local_daemon()
    name = f"cap-gl8s-{uuid.uuid4().hex[:8]}"
    yield name
    subprocess.run(["docker", "image", "rm", "-f", f"{name}-tests"], capture_output=True, check=False)


class TestTheFingerprintLabelReachesARealBuiltImage:
    def test_the_label_lands_with_the_given_value(self, monkeypatch, scratch_repo: Path, project: str) -> None:
        """The regression this file exists to guard: a real `docker compose
        build`, driven by the exact command `ensure_image()`'s own `build()`
        closure calls, must produce an image carrying `cassini.src-
        fingerprint` set to the value it was asked to stamp -- not merely
        exit 0."""
        result = _build(monkeypatch, scratch_repo, project, "abc123fingerprint")

        assert result.returncode == 0, f"build failed:\nstdout={result.stdout}\nstderr={result.stderr}"
        labels = _labels(f"{project}-tests")
        assert labels.get(lbl.SRC_FINGERPRINT) == "abc123fingerprint", (
            f"the fingerprint label did not reach the built image: {labels}"
        )

    def test_a_different_value_reaches_the_image_too(self, monkeypatch, scratch_repo: Path, project: str) -> None:
        """Not vacuous: proves the label reflects whatever value THIS call
        was given, rather than some constant baked into the override script
        that the first test above would pass against by coincidence."""
        result = _build(monkeypatch, scratch_repo, project, "zzz999differentvalue")

        assert result.returncode == 0, f"build failed:\nstdout={result.stdout}\nstderr={result.stderr}"
        labels = _labels(f"{project}-tests")
        assert labels.get(lbl.SRC_FINGERPRINT) == "zzz999differentvalue"

    def test_the_override_file_never_lands_inside_the_build_context(
        self, monkeypatch, scratch_repo: Path, project: str
    ) -> None:
        """The override lives at `{dest}.cassini-build-override.yml` -- a
        SIBLING of `dest`, not a file inside it -- specifically so a
        `COPY . .`-style Dockerfile can never pick it up. Proven here by
        listing `dest` itself after a real build: still exactly the two
        files this fixture wrote, nothing more, and the sibling path is
        gone (the script's own `trap ... EXIT` cleaned it up)."""
        before = sorted(p.name for p in scratch_repo.iterdir())

        result = _build(monkeypatch, scratch_repo, project, "doesnotmatterhere")
        assert result.returncode == 0, f"build failed:\nstdout={result.stdout}\nstderr={result.stderr}"

        assert sorted(p.name for p in scratch_repo.iterdir()) == before, (
            "the override file leaked into the build context directory"
        )
        sibling = scratch_repo.parent / f"{scratch_repo.name}.cassini-build-override.yml"
        assert not sibling.exists(), "the override file was not cleaned up after the build"
