"""A wheel-installed cassini must still be able to self-heal a stale
supervisor image.

`lifecycle.py`'s `_assert_image_matches_source()` rebuilds the supervisor
image from `Dockerfile.supervisor` whenever this process' own source has
drifted from the image that is running -- and REFUSES, permanently, if that
file is not available at the install root. `[tool.hatch.build.targets.wheel]`
declared `packages = ["cassini"]` and nothing else, so a real `uv build`
(the same mechanism behind `uv tool install`, cassini-4ykl's settled,
non-editable install method) produced a wheel with the `cassini/` package and
NOTHING else -- no `Dockerfile.supervisor` anywhere in it. Any wheel install
was permanently bricked the moment its own source ever drifted from its
image: not a race, not an environmental flake, a deterministic packaging
defect (cassini-iux8).

This is an external-state claim (a file present, or not, inside a built
artifact) so it needs an external-state proof: a REAL `uv build` inspected
after the fact, not a read of the pyproject.toml config that merely declares
an intent.
"""

from __future__ import annotations

import subprocess
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _build_wheel(tmp_path: Path) -> Path:
    """Build a real wheel from this repo the way `uv tool install` does, and
    return its path.

    `uv build` (not `pip wheel`/`python -m build`) because that is the exact
    mechanism `uv tool install --force <repo>` -- cassini-4ykl's settled,
    non-editable install method -- uses under the hood.
    """
    out_dir = tmp_path / "dist"
    result = subprocess.run(
        ["uv", "build", "--wheel", str(ROOT), "-o", str(out_dir)],
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"uv build failed:\nstdout={result.stdout}\nstderr={result.stderr}"
    wheels = list(out_dir.glob("*.whl"))
    assert len(wheels) == 1, f"expected exactly one wheel, got {wheels}"
    return wheels[0]


def test_a_real_built_wheel_carries_dockerfile_supervisor(tmp_path: Path) -> None:
    """The exact reproduction: build a real wheel and inspect its contents.

    Not a read of pyproject.toml -- hatchling's `force-include`/`packages`
    config only DECLARES intent; only the built artifact proves the file
    actually landed where a wheel install's `_assert_image_matches_source()`
    looks for it.
    """
    wheel_path = _build_wheel(tmp_path)
    with zipfile.ZipFile(wheel_path) as zf:
        names = zf.namelist()
    assert "Dockerfile.supervisor" in names, (
        f"Dockerfile.supervisor is missing from the built wheel ({wheel_path.name}); "
        f"a wheel install can never rebuild a stale supervisor image. Wheel contents: {names}"
    )


def test_the_built_wheel_installs_dockerfile_supervisor_where_lifecycle_looks_for_it(tmp_path: Path) -> None:
    """`_assert_image_matches_source()` looks for `Dockerfile.supervisor` at
    `Path(lifecycle.py).resolve().parent.parent` -- one directory above the
    installed `cassini` package, i.e. directly inside site-packages for a
    real install. Force-including it at the wheel's OWN root (rather than
    inside `cassini/`) is what makes that existing lookup path work
    unmodified; this proves the two agree by actually unzipping the wheel
    into a scratch prefix and checking the installed layout, not just the
    wheel's internal listing.
    """
    wheel_path = _build_wheel(tmp_path)
    install_root = tmp_path / "scratch-site-packages"
    install_root.mkdir()
    with zipfile.ZipFile(wheel_path) as zf:
        zf.extractall(install_root)

    lifecycle_py = install_root / "cassini" / "lifecycle.py"
    assert lifecycle_py.exists(), "cassini/lifecycle.py missing from the built wheel"

    # Mirror lifecycle.py's own root computation exactly.
    inferred_root = lifecycle_py.resolve().parent.parent
    assert inferred_root == install_root.resolve()
    assert (inferred_root / "Dockerfile.supervisor").exists(), (
        f"Dockerfile.supervisor did not land at {inferred_root}, which is where "
        "_assert_image_matches_source() looks for it in a real (non-editable) install"
    )


def test_uv_build_is_the_real_binary_on_path() -> None:
    """Guards the test's own precondition -- if `uv` is not resolvable the
    build tests above would report a misleading failure about a missing
    Dockerfile rather than a missing tool.
    """
    result = subprocess.run(["uv", "--version"], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, f"`uv` is not usable on {sys.platform}: {result.stderr}"


def test_built_wheel_distributes_apache_license_and_notice(tmp_path: Path) -> None:
    from email.parser import BytesParser

    wheel = _build_wheel(tmp_path)
    with zipfile.ZipFile(wheel) as archive:
        metadata_path = next(n for n in archive.namelist() if n.endswith(".dist-info/METADATA"))
        metadata = BytesParser().parsebytes(archive.read(metadata_path))
        assert metadata["License-Expression"] == "Apache-2.0"
        prefix = metadata_path.rsplit("/", 1)[0] + "/licenses/"
        for name in ("LICENSE", "NOTICE"):
            assert archive.read(prefix + name) == (ROOT / name).read_bytes()
