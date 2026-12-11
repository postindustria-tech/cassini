"""cassini-c7vj: a run's `wid:run_id` identity is spelled in one place, `model.RunKey`.

The defect this pins: `top` rendered `f"{run.wid}:{run.run_id[:8]}"`, history
rendered `(run.run_id or "-")[:8]`, and `status`/`kill`/`containers` split the
pasted string with `id_.split(":", 1)` and compared the halves with `==`
against full ids. Each site was reasonable on its own; together they made the
string a screen told the caller to paste resolve to nothing. The fix gave the
identity one owner type, which renders the shown form (`RunKey.shown`), reads it
back (`RunKey.parse`) and resolves it by prefix (`RunKey.resolve`).

The behaviour is proven in tests/test_a_shown_run_id_resolves.py. What a
behavioural test cannot see is the NEXT site that spells the key by hand, so
this guard forbids the three spellings anywhere in cassini/ outside model.py:

1. TRUNCATE: slicing a run id (`run_id[:8]`, `(run.run_id or "-")[:8]`).
2. ASSEMBLE: joining a value and a run id with ":" (`f"{wid}:{rid}"`,
   `wid + ":" + run_id`).
3. SPLIT: splitting or partitioning a caller's id on ":" (`id_.split(":", 1)`).

AST-based, so a comment or a docstring that names a form is not a hit. The
allowlist is keyed by (file, function), not by line, so it does not drift, and
it only shrinks: an entry that no longer matches fails the ratchet below.
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

OWNER = "model.py"

# Empty since cassini-qgcg: lifecycle.py's two container names build through
# model.RunKey.container_name(). An entry added here is a decision, not a fix.
ALLOWED: dict[tuple[str, str], str] = {}

_SPLITTERS = frozenset({"split", "rsplit", "partition", "rpartition"})


def _is_run_id(node: ast.AST) -> bool:
    """A run id by name: `run_id`, `rid`, `x.run_id`, `own_run_id`, or one of
    them behind a default (`run.run_id or "-"`), which is the shape history
    shipped."""
    if isinstance(node, ast.BoolOp):
        return any(_is_run_id(v) for v in node.values)
    if isinstance(node, ast.Name):
        return node.id == "rid" or node.id.endswith("run_id")
    if isinstance(node, ast.Attribute):
        return node.attr.endswith("run_id")
    if isinstance(node, ast.Subscript):
        return _is_run_id(node.value)
    return False


def _is_caller_id(node: ast.AST) -> bool:
    return isinstance(node, ast.Name) and (node.id in {"id_", "wid", "key"} or node.id.endswith("_id"))


def _colon(node: ast.AST) -> bool:
    return isinstance(node, ast.Constant) and node.value == ":"


def _concat_parts(node: ast.AST) -> list[ast.AST]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return [*_concat_parts(node.left), *_concat_parts(node.right)]
    return [node]


def _spelling(node: ast.AST) -> str | None:
    """What `node` ITSELF spells, or None. Children are visited on their own."""
    if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice) and _is_run_id(node.value):
        return "truncates a run id"
    if isinstance(node, ast.JoinedStr):
        parts = node.values
        for before, sep, after in zip(parts, parts[1:], parts[2:], strict=False):
            if (
                isinstance(before, ast.FormattedValue)
                and _colon(sep)
                and isinstance(after, ast.FormattedValue)
                and _is_run_id(after.value)
            ):
                return "assembles wid:run_id"
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = _concat_parts(node)
        if any(_colon(a) and _is_run_id(b) for a, b in zip(parts, parts[1:], strict=False)):
            return "assembles wid:run_id"
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _SPLITTERS
        and _is_caller_id(node.func.value)
        and node.args
        and _colon(node.args[0])
    ):
        return "splits a run key"
    return None


def violations(source: str, filename: str) -> list[tuple[str, str, int, str]]:
    """(file, function, line, what) for every hand-spelled run key.

    Attributed to the INNERMOST function, so an allowlisted function does not
    shelter a nested one; module-level code is attributed to "<module>". A
    `+` chain is judged once, at its root, so one spelling is one hit.
    """
    tree = ast.parse(source)
    owner: dict[int, str] = {}
    # ast.walk is breadth-first, so an inner function is reached after its
    # outer one and its own name overwrites the outer name on its subtree.
    for fn in ast.walk(tree):
        if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for sub in ast.walk(fn):
                owner[id(sub)] = fn.name
    inner_adds = {
        id(child)
        for node in ast.walk(tree)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add)
        for child in (node.left, node.right)
        if isinstance(child, ast.BinOp) and isinstance(child.op, ast.Add)
    }
    found: list[tuple[str, str, int, str]] = []
    for node in ast.walk(tree):
        what = None if id(node) in inner_adds else _spelling(node)
        if what is not None:
            found.append((filename, owner.get(id(node), "<module>"), getattr(node, "lineno", 0), what))
    return found


def package_violations(root: Path = PKG) -> list[tuple[str, str, int, str]]:
    found: list[tuple[str, str, int, str]] = []
    for path in modules(root):
        if rel(path, root) == OWNER:
            continue
        found.extend(violations(path.read_text(), rel(path, root)))
    return found


def test_the_package_spells_the_run_key_only_through_model_run_key() -> None:
    offenders = [v for v in package_violations() if (v[0], v[1]) not in ALLOWED]

    assert offenders == [], (
        "a run's wid:run_id identity is spelled by hand outside model.RunKey "
        f"(cassini-c7vj): {offenders}. Render RunKey(wid, run_id).shown, read a caller's id with "
        "RunKey.parse, and resolve it with RunKey.resolve/completed: a truncated or hand-split id "
        "is a string the commands cannot resolve back to the run it names."
    )


def test_the_allowlist_only_shrinks() -> None:
    """An entry whose function no longer spells the key is stale: remove it."""
    live = {(v[0], v[1]) for v in package_violations()}
    stale = sorted(set(ALLOWED) - live)

    assert stale == [], f"allowlisted but no longer spelling a run key by hand, so remove them: {stale}"


def _whats(source: str) -> list[str]:
    return [v[3] for v in violations(textwrap.dedent(source), "x.py")]


class TestTheGuardCatchesWhatItClaimsTo:
    def test_the_shipped_live_cell_is_caught(self) -> None:
        """The pre-fix top.rows() RUN cell: both a truncation and an assembly."""
        whats = _whats("""
            def rows(run):
                return {"RUN": f"{run.wid}:{run.run_id[:8]}"}
        """)

        assert sorted(whats) == ["assembles wid:run_id", "truncates a run id"]

    def test_a_spelling_in_the_fleet_is_caught(self, tmp_path) -> None:
        """The scan reads subpackages (cassini-2i57.2). Only the package's own
        model.py is the owner, not a fleet module of the same name."""
        source = 'def rows(run):\n    return {"RUN": f"{run.wid}:{run.run_id}"}\n'
        root = plant(tmp_path, {"model.py": source, "fleet/model.py": source})

        assert package_violations(root) == [("fleet/model.py", "rows", 2, "assembles wid:run_id")]

    def test_the_shipped_history_cell_behind_a_default_is_caught(self) -> None:
        """Would-be-missed: the slice sits on `(run.run_id or "-")`, a BoolOp,
        not on the attribute, so a matcher that looks only for `x.run_id[...]`
        walks past the exact form that shipped."""
        assert _whats("""
            def history(run):
                return (run.run_id or "-")[:8]
        """) == ["truncates a run id"]

    def test_the_shipped_hand_split_is_caught(self) -> None:
        assert _whats("""
            def kill(id_):
                run_id = id_.split(":", 1)[1] if id_ and ":" in id_ else None
        """) == ["splits a run key"]

    def test_an_assembly_by_concatenation_is_caught(self) -> None:
        """Would-be-missed: no f-string at all, so an f-string-only matcher
        never sees it. One chain is one hit, not one per `+`."""
        assert _whats("""
            def key(wid, rid):
                return wid + ":" + rid
        """) == ["assembles wid:run_id"]

    def test_the_fixed_forms_are_not_caught(self) -> None:
        """The guard must not fire on the cure, or it gets deleted."""
        assert (
            _whats("""
            def rows(run):
                return model.RunKey(run.wid, run.run_id).shown

            def kill(id_):
                return model.RunKey.parse(id_).run_id

            def note(run):
                return f"run    : {run.run_id}"

            def port(out):
                return int(out.splitlines()[0].rsplit(":", 1)[-1])
        """)
            == []
        )

    def test_a_hit_is_attributed_to_its_innermost_function(self) -> None:
        """An allowlisted outer function must not shelter a new nested one."""
        found = violations(
            textwrap.dedent("""
            def start_run(wid, run_id):
                def helper():
                    return f"{wid}:{run_id}"
                return helper
        """),
            "lifecycle.py",
        )

        assert [(v[1], v[3]) for v in found] == [("helper", "assembles wid:run_id")]
