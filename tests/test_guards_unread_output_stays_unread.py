"""STRUCTURAL GUARD for cassini-n1g1's disease: recording a container's polled
OUTPUT as an empty value when the poll never read it.

`state._parse` used to build every observation with
`"cassini.log": logs.get(cid, ())` and `"cassini.banner": banners.get(cid, ())`.
POLL_CMD's output loops visit RUNNING containers only, so an exited supervisor
arrived with no output section at all -- and the `()` default made "nobody
read it" identical to "it printed nothing". `RunState.reached_work` then
answered a confident NO for a run that had finished 6513 tests, and the
display rendered it "never provisioned".

The fix is None for unread (`Observation.output_read` reads it). This guard
pins the shape that undid it: an entry for one of the two output keys whose
value supplies an EMPTY fallback -- a `.get(key, <default>)` with a default, an
`x or ()`, or a literal empty container. SYNTACTIC (two exact keys, three
value shapes), so an AST match is the right tool, not a semantic scan.

Scoped to cassini/ (production). Tests build observations by hand and are
free to say "read, and empty" with `()`: that is a real fact for a fixture
to state, and the fixtures that state it are exactly the ones that need to.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

OUTPUT_KEYS = frozenset({"cassini.log", "cassini.banner"})


def _empty_fallback(value: ast.expr) -> bool:
    """Whether `value` manufactures an empty output when there was none."""
    if isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) and value.func.attr == "get":
        return len(value.args) >= 2 or any(k.arg == "default" for k in value.keywords)
    if isinstance(value, ast.BoolOp) and isinstance(value.op, ast.Or):
        return True
    if isinstance(value, (ast.Tuple, ast.List)) and not value.elts:
        return True
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id in {"tuple", "list"}
        and not value.args
    )


def _offenders(path: Path) -> list[int]:
    """Line numbers where an output key is given an empty fallback value,
    either as a dict-literal entry or as a subscript assignment."""
    out: list[int] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if isinstance(key, ast.Constant) and key.value in OUTPUT_KEYS and _empty_fallback(value):
                    out.append(value.lineno)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if (
                    isinstance(target, ast.Subscript)
                    and isinstance(target.slice, ast.Constant)
                    and target.slice.value in OUTPUT_KEYS
                    and _empty_fallback(node.value)
                ):
                    out.append(node.lineno)
    return out


def package_offenders(root: Path = PKG) -> dict[str, list[int]]:
    return {rel(p, root): lines for p in modules(root) if (lines := _offenders(p))}


def test_no_production_code_records_unread_output_as_empty():
    offenders = package_offenders()
    assert offenders == {}, (
        f"{offenders} give a container's polled output an EMPTY fallback -- cassini-n1g1's disease: "
        "'the poll never read this container' becomes indistinguishable from 'it printed nothing', "
        "and RunState.reached_work turns that into a false NO. Leave unread output as None."
    )


def test_the_fix_site_is_still_where_the_guard_looks():
    """Guards the guard against going vacuous: the observation builder in
    state.py must still carry both output keys, or the scan above proves
    nothing about it."""
    tree = ast.parse((PKG / "state.py").read_text())
    keys = {
        k.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Dict)
        for k in node.keys
        if isinstance(k, ast.Constant) and isinstance(k.value, str)
    }
    assert OUTPUT_KEYS <= keys, f"state.py no longer builds {OUTPUT_KEYS - keys}; re-point this guard"


class TestTheGuardWouldCatchANewOffender:
    """Meta-tests, positive and negative. AST-based, not regex, so there is
    no regex-slip case to pin."""

    def test_positive_the_original_get_with_an_empty_default_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text('attrs = {"cassini.log": logs.get(cid, ()), "cassini.banner": banners.get(cid, ())}\n')
        assert _offenders(probe) == [1, 1]

    def test_positive_a_fallback_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2), and names a fleet
        module by its path inside the package."""
        root = plant(tmp_path, {"fleet/probe.py": 'attrs = {"cassini.log": logs.get(cid, ())}\n'})

        assert package_offenders(root) == {"fleet/probe.py": [1]}

    def test_positive_an_or_fallback_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text('attrs = {"cassini.banner": banners.get(cid) or ()}\n')
        assert _offenders(probe) == [1]

    def test_positive_a_subscript_assignment_of_an_empty_tuple_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text('attrs["cassini.log"] = tuple()\n')
        assert _offenders(probe) == [1]

    def test_negative_the_fix_shape_is_not_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text('attrs = {"cassini.log": logs.get(cid), "cassini.banner": banners.get(cid)}\n')
        assert _offenders(probe) == []

    def test_negative_other_keys_with_empty_defaults_are_not_caught(self, tmp_path):
        """`cassini.stats` with `{}` is a best-effort display value, not an
        absence anything reads as evidence -- not this disease."""
        probe = tmp_path / "probe.py"
        probe.write_text('attrs = {"cassini.stats": stats.get(cid, {})}\n')
        assert _offenders(probe) == []
