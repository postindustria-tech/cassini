"""cassini-iux8: a repo-root file a hard-refusal check requires must actually
ship in the wheel, or that refusal is permanent for every wheel install.

`lifecycle.py`'s `_assert_image_matches_source()` raises when
`Dockerfile.supervisor` is missing at the install root -- correctly, for the
case that genuinely cannot self-heal. But `pyproject.toml`'s
`[tool.hatch.build.targets.wheel]` used to declare `packages = ["cassini"]`
and nothing else, so a real `uv build` produced a wheel that could never
satisfy that check: the refusal fired on EVERY launch once source drifted,
forever (cassini-iux8's exact live symptom).

This guard bans that gap from reappearing: it finds every "raise if this
repo-root-relative file is missing" pattern in `lifecycle.py` and cross-checks
each filename against `pyproject.toml`'s wheel `force-include` sources. A
future refusal added for some OTHER repo-root file (bin/*, a new asset, etc)
that forgets the matching force-include line fails this guard immediately,
rather than waiting for a live wheel install to hit it three launches deep.

AST-based, not regex: matches code SHAPE (an `if not <Path-or-slash-join>
(<root>, "<name>").exists(): raise ...`), so it is immune to formatting
variants and does not need a regex-slip meta-test (dev-practices `execute`
skill's own sweep-verify atom: "a non-regex guard has no regex-slip case;
positive + negative suffice").
"""

from __future__ import annotations

import ast
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parent.parent
LIFECYCLE_PY = ROOT / "cassini" / "lifecycle.py"
PYPROJECT_TOML = ROOT / "pyproject.toml"


def _hard_refusal_root_relative_files(source: str) -> list[str]:
    """Repo-root-relative filenames guarded by `if not ...exists(): raise`.

    Matches two equivalent spellings of "does this file exist at the root":
    `Path(root, "name").exists()` and `(root / "name").exists()`. Only
    filenames inside an `if not <that>:` whose body actually raises count --
    a mere existence CHECK that does not gate a hard failure is not this
    disease (e.g. an optional file probed for logging).
    """
    tree = ast.parse(source)
    found: list[str] = []

    def filename_of(exists_call: ast.expr) -> str | None:
        if not (isinstance(exists_call, ast.Call) and isinstance(exists_call.func, ast.Attribute)):
            return None
        if exists_call.func.attr != "exists":
            return None
        target = exists_call.func.value
        # Path(root, "name")
        if isinstance(target, ast.Call) and isinstance(target.func, ast.Name) and target.func.id == "Path":
            for arg in target.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    return arg.value
        # root / "name"
        if isinstance(target, ast.BinOp) and isinstance(target.op, ast.Div):
            if isinstance(target.right, ast.Constant) and isinstance(target.right.value, str):
                return target.right.value
        return None

    class Visitor(ast.NodeVisitor):
        def visit_If(self, node: ast.If) -> None:
            test = node.test
            if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
                name = filename_of(test.operand)
                if name and any(isinstance(stmt, ast.Raise) for stmt in node.body):
                    found.append(name)
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def _wheel_force_include_sources() -> set[str]:
    data = tomllib.loads(PYPROJECT_TOML.read_text())
    wheel_cfg = data["tool"]["hatch"]["build"]["targets"]["wheel"]
    return set(wheel_cfg.get("force-include", {}).keys())


class TestEveryHardRefusalRootFileIsForceIncludedInTheWheel:
    def test_every_file_a_hard_refusal_needs_is_force_included(self) -> None:
        needed = _hard_refusal_root_relative_files(LIFECYCLE_PY.read_text())
        shipped = _wheel_force_include_sources()
        missing = sorted(set(needed) - shipped)
        assert not missing, (
            f"lifecycle.py hard-refuses when {missing} is missing at the install root, but "
            f"pyproject.toml's [tool.hatch.build.targets.wheel.force-include] does not ship "
            f"it -- a wheel install can never self-heal (cassini-iux8's exact disease). "
            f"force-include entries: {sorted(shipped)}"
        )

    def test_positive_the_scanner_detects_the_known_dockerfile_instance(self) -> None:
        """Proves the guard above isn't passing vacuously: the scanner DOES
        find the real Dockerfile.supervisor refusal in lifecycle.py."""
        found = _hard_refusal_root_relative_files(LIFECYCLE_PY.read_text())
        assert "Dockerfile.supervisor" in found, (
            "scanner failed to detect the known hard-refusal instance in "
            "_assert_image_matches_source -- the guard above would pass vacuously"
        )

    def test_negative_a_new_unshipped_hard_refusal_is_caught(self) -> None:
        """A synthetic disease instance -- exactly the shape a future refusal
        for some OTHER repo-root file would take if its author forgot the
        matching force-include line -- must be flagged by the scanner."""
        synthetic = (
            "def _assert_some_new_asset_matches_source(*, repo_root=None):\n"
            "    root = repo_root or str(Path(__file__).resolve().parent.parent)\n"
            "    if not Path(root, 'some-new-asset.yaml').exists():\n"
            "        raise RuntimeError('missing')\n"
        )
        found = _hard_refusal_root_relative_files(synthetic)
        assert "some-new-asset.yaml" in found, (
            "scanner failed to catch a new hard-refusal on an unshipped repo-root file"
        )
        # And the actual guard logic would reject it, since nothing ships it:
        assert "some-new-asset.yaml" not in _wheel_force_include_sources()

    def test_negative_the_slash_join_spelling_is_also_caught(self) -> None:
        """The `root / "name"` spelling (pathlib's other idiom for the same
        check) must be detected too, not just the `Path(root, "name")` form
        lifecycle.py happens to use today."""
        synthetic = (
            "def _assert_other_matches_source(*, repo_root=None):\n"
            "    root = Path(repo_root or str(Path(__file__).resolve().parent.parent))\n"
            "    if not (root / 'other-asset.bin').exists():\n"
            "        raise RuntimeError('missing')\n"
        )
        found = _hard_refusal_root_relative_files(synthetic)
        assert "other-asset.bin" in found, "scanner failed to catch the `root / name` spelling"
