"""cassini-98u1: no function may derive the cassini REPO ROOT (a directory
that must contain pyproject.toml/uv.lock/Dockerfile.supervisor/README.md --
files OUTSIDE the `cassini/` package itself) from `__file__`.

`Path(__file__).resolve().parent.parent` (and its `os.path.dirname(os.path.
dirname(...))` spelling) is only ever correct for an EDITABLE install, where
`__file__` resolves inside the real checkout. A plain `uv tool install` (no
`--editable`) resolves it into site-packages instead, which never has any of
those files -- confirmed live, twice in one day, as `push_box_copy()` raising
`NotASourceCheckout` and `_assert_image_matches_source()`'s rebuild failing
its own docker build context. The fix (`srccache.resolved_source_root()`)
always hands back a real, git-verified checkout instead; this guard is what
stops a future call site from reaching for the broken shape again, in a NEW
file the two motivating fixes' own (necessarily file-scoped) changes cannot
see.

## Why AST, not regex

Matches code SHAPE -- a `Path(X).resolve().parent.parent` or `os.path.
dirname(os.path.dirname(X))` expression where `X` involves `__file__` --
so it is immune to formatting variants and does not confuse the pattern
DISCUSSED in a docstring/comment (this project's own module docstrings
name `__file__` extensively while explaining why it is no longer trusted)
with the pattern actually being CODE.

## Why the ALLOWLIST has exactly one entry, and why it may not grow

`profile.py`'s `PROFILE_DIR = Path(__file__).resolve().parent / "profiles"`
looks related but is a DIFFERENT shape entirely, not merely an allowlisted
instance of this one: it has ONE `.parent` (a resource inside the installed
package, which a wheel ships), not the two `.parent.parent` a repo-root
derivation needs (a directory OUTSIDE the package). The scanner below
already distinguishes the two by shape --
`test_a_module_internal_resource_lookup_is_a_different_shape_entirely`
pins that it does -- so `profile.py` never needs an entry here.

`fingerprint.py`'s `_root()` DOES match the shape and IS a real, considered
exception (cassini-98u1's own disease-scan disposition table): its two
fingerprint functions default to it only for main.py's `cassini reap`
about-line, which answers "what code is installed HERE" (correct for an
editable box install) -- not "what does origin say", which would be a
network fetch on every */15 cron tick for a wrong-question answer. The two
callers that DO need resolved-root semantics pass `root=` explicitly instead
of relying on this default.

Each entry must explain itself and name this bead, the same ratchet shape
tests/test_import_boundaries.py's own ALLOWLIST uses.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# module -> (reason, symbol the exception applies to). Ratchet: may shrink,
# may not grow without a genuinely new, reviewed exception.
ALLOWLIST: dict[str, tuple[str, str]] = {
    "fingerprint.py": (
        "cassini-98u1: _root()'s __file__-derived default is main.py's `cassini reap` "
        "about-line's correct answer to 'what is installed HERE', not 'what does origin "
        "say' -- migrating it would add a network fetch to every */15 cron tick.",
        "_root",
    ),
}


def _mentions_dunder_file(node: ast.expr) -> bool:
    return any(isinstance(n, ast.Name) and n.id == "__file__" for n in ast.walk(node))


def _root_derivations(source: str) -> list[tuple[int, str]]:
    """`(lineno, matched-symbol)` for every real CODE expression shaped like
    a repo-root derivation from `__file__` -- never a docstring/comment/
    string-literal mention of the same text."""
    tree = ast.parse(source)
    docstrings = {
        id(n.value)
        for n in ast.walk(tree)
        if isinstance(n, ast.Expr) and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
    }
    found: list[tuple[int, str]] = []

    class Visitor(ast.NodeVisitor):
        def visit_Attribute(self, node: ast.Attribute) -> None:
            # Path(X).resolve().parent.parent
            if (
                node.attr == "parent"
                and isinstance(node.value, ast.Attribute)
                and node.value.attr == "parent"
                and _mentions_dunder_file(node)
                and id(node) not in docstrings
            ):
                found.append((node.lineno, "Path(...).resolve().parent.parent"))
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            # os.path.dirname(os.path.dirname(X)) where X mentions __file__
            if (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "dirname"
                and len(node.args) == 1
                and isinstance(node.args[0], ast.Call)
                and isinstance(node.args[0].func, ast.Attribute)
                and node.args[0].func.attr == "dirname"
                and _mentions_dunder_file(node.args[0])
            ):
                found.append((node.lineno, "os.path.dirname(os.path.dirname(...))"))
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def _modules(root: Path = PKG) -> list[Path]:
    return [p for p in modules(root) if p.name != "__init__.py"]


def _offenders(root: Path = PKG) -> list[str]:
    offenders: list[str] = []
    for mod in _modules(root):
        found = _root_derivations(mod.read_text())
        if not found:
            continue
        if rel(mod, root) in ALLOWLIST:
            continue
        offenders.append(f"{rel(mod, root)}: " + ", ".join(f"line {ln} ({shape})" for ln, shape in found))
    return offenders


class TestTheGuardCatchesTheKnownShapes:
    """Meta-tests: prove the scanner distinguishes real code from prose/an
    already-fixed file before trusting it against the real tree."""

    def test_the_path_spelling_is_caught(self) -> None:
        source = "import pathlib\n\ndef _root():\n    return pathlib.Path(__file__).resolve().parent.parent\n"
        found = _root_derivations(source)
        assert found and found[0][1] == "Path(...).resolve().parent.parent"

    def test_the_os_path_dirname_spelling_is_caught(self) -> None:
        source = "import os\n\ndef f():\n    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n"
        found = _root_derivations(source)
        assert found and found[0][1] == "os.path.dirname(os.path.dirname(...))"

    def test_a_derivation_in_the_fleet_is_caught(self, tmp_path) -> None:
        """The scan reads subpackages (cassini-2i57.2). The allowlist names a
        module by its path inside the package, so fingerprint.py's entry does
        not cover a fleet module of the same name."""
        source = "import pathlib\n\ndef _root():\n    return pathlib.Path(__file__).resolve().parent.parent\n"
        root = plant(tmp_path, {"fingerprint.py": source, "fleet/fingerprint.py": source})

        assert _offenders(root) == ["fleet/fingerprint.py: line 4 (Path(...).resolve().parent.parent)"]

    def test_a_docstring_mentioning_the_pattern_is_not_flagged(self) -> None:
        source = (
            '"""Once used `Path(__file__).resolve().parent.parent` -- no longer.\n'
            "See `os.path.dirname(os.path.dirname(os.path.abspath(__file__)))` for the old shape.\n"
            '"""\n'
            "import pathlib\n"
        )
        assert _root_derivations(source) == []

    def test_a_module_internal_resource_lookup_is_a_different_shape_entirely(self) -> None:
        """`Path(__file__).resolve().parent / "subdir"` (profile.py's own
        PROFILE_DIR shape) has only ONE `.parent`, not two -- structurally
        distinct from a repo-root derivation, not merely allowlisted."""
        source = 'from pathlib import Path\n\nPROFILE_DIR = Path(__file__).resolve().parent / "profiles"\n'
        assert _root_derivations(source) == []


class TestNoNewSourceRootDerivationExists:
    """The ratchet over the real source tree."""

    def test_no_unallowlisted_module_derives_the_repo_root_from_dunder_file(self) -> None:
        offenders = _offenders()
        assert not offenders, (
            "these derive the cassini repo root from __file__ -- broken for any non-editable "
            "install (cassini-98u1); use `from cassini import srccache; "
            "srccache.resolved_source_root()` instead:\n  " + "\n  ".join(offenders)
        )

    def test_the_allowlist_only_shrinks(self) -> None:
        """A stale entry is worse than no entry: it documents debt already
        repaid, and the next reader trusts it."""
        stale = [mod for mod, (_reason, _symbol) in ALLOWLIST.items() if not _root_derivations((PKG / mod).read_text())]
        assert not stale, f"ALLOWLIST entries no longer needed -- delete them: {stale}"

    def test_every_allowlist_entry_explains_itself_and_names_this_bead(self) -> None:
        for mod, (reason, _symbol) in ALLOWLIST.items():
            assert len(reason) > 60, f"{mod} has no real justification"
            assert "cassini-98u1" in reason, f"{mod} does not name the bead that decided this exception"
