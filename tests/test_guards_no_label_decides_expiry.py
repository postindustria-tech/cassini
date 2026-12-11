"""STRUCTURAL GUARD for the disease cassini-rmo4.2 removed: a decision that
reads the stamped `cassini.expires-at` label instead of the expiry derived
from Docker's own clock (`reaper.expiry()`).

The label is frozen at creation, so a resource whose Docker state moved on
(a restarted sidecar) carried a deadline computed from facts that were no
longer true, and the supervisor's reaped-at-TTL verdict could read a
different clock from the reaper's (cassini-fcfa). Since cassini-rmo4.2 every
reap decision and that verdict read Docker's timestamps, and the label is
still stamped only until cassini-02cw deletes it. So the label is written in
exactly one place, `labels.build()`, and read back in none:

  - the key: `EXPIRES`, by name or as `lbl.EXPIRES`, and its spelling
    `"...expires-at"` in a string;
  - an `expires_at` field, on whatever object, whether by attribute
    (`p.expires_at`, through any receiver or alias) or by name
    (`getattr(x, "expires_at")`, `"expires_at"` as a key). `labels.Parsed`
    no longer has one, so any read of one is the label coming back.

`labels.py` is held to it too, and is not exempt: only the line that defines
`EXPIRES` and the body of `build()`, which stamps it, may name it. A helper
there that handed the deadline to a caller would be the disease with an extra
step. A docstring or comment that names the label is prose, not a read, and is
not flagged.

AST, not regex, for the reason test_guards_one_expiry_predicate.py gives: the
disease is an attribute, a name, a call or a literal, each with a parse tree.
Non-regex, so positive and negative meta-tests suffice.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# The module that owns the label. Not an exemption: it is the one module with
# a definition and a stamp to allow, and nothing else in it is allowed.
HOME = "labels.py"
KEY = "EXPIRES"
FIELD = "expires_at"
SPELLING = "expires-at"


def _prose(tree: ast.Module) -> set[int]:
    """Ids of the string constants that are statements on their own: docstrings."""
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    }


def _allowed_in_home(tree: ast.Module) -> set[int]:
    """Ids of every node in `EXPIRES = ...` and in `def build(...)`."""
    allowed: set[int] = set()
    for node in tree.body:
        defines = isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == KEY for t in node.targets)
        stamps = isinstance(node, ast.FunctionDef) and node.name == "build"
        if defines or stamps:
            allowed |= {id(n) for n in ast.walk(node)}
    return allowed


def _reads(node: ast.AST) -> bool:
    if isinstance(node, ast.Attribute):
        return node.attr in (KEY, FIELD)
    if isinstance(node, ast.Name):
        return node.id == KEY
    if isinstance(node, ast.alias):
        return node.name == KEY
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return SPELLING in node.value or node.value == FIELD
    return False


def label_reads(source: str, *, home: bool = False) -> list[int]:
    """Line numbers of every read of the stamped expiry label in `source`.
    `home=True` reads it as labels.py, where its definition and build() are
    the only places the label may appear."""
    tree = ast.parse(source)
    prose = _prose(tree)
    allowed = _allowed_in_home(tree) if home else set()
    lines = {
        node.lineno
        for node in ast.walk(tree)
        if _reads(node) and id(node) not in prose and id(node) not in allowed and hasattr(node, "lineno")
    }
    return sorted(lines)


def package_offenders(root: Path = PKG) -> dict[str, list[int]]:
    hits = {rel(p, root): label_reads(p.read_text(), home=rel(p, root) == HOME) for p in modules(root)}
    return {k: v for k, v in hits.items() if v}


def test_nothing_reads_the_stamped_expiry_back():
    offenders = package_offenders()
    assert offenders == {}, (
        f"{offenders} read the stamped `cassini.expires-at` label back, or hand it out. Since cassini-rmo4.2 "
        "an expiry is derived from Docker's own timestamps (reaper.expiry(), lifecycle.slice_expiry()); a "
        "decision that reads the label again can disagree with the reaper about the same resource. Only "
        "labels.build() may write it."
    )


def test_the_label_still_exists_for_this_guard_to_keep_unread():
    """Non-vacuity: while build() stamps the label, a reader of it can come
    back, and the allowance for build() must be allowing something. When
    cassini-02cw deletes the label, this fails, and the guard goes with it."""
    from cassini import labels

    assert hasattr(labels, KEY), "the stamped expiry label is gone (cassini-02cw); delete this guard with it"
    stamped = labels.build(role=labels.Role.NET, wid="sa-x", worktree="sa-x")
    assert labels.EXPIRES in stamped, "build() no longer stamps the label; delete this guard with it"
    home = (PKG / HOME).read_text()
    assert label_reads(home) and not label_reads(home, home=True), (
        f"{HOME} names the label nowhere the allowance covers, so the allowance proves nothing"
    )


class TestTheGuardWouldCatchALabelRead:
    def test_positive_a_parsed_candidate_label_is_caught(self):
        assert label_reads("def f(c, now):\n    return now > c.parsed.expires_at\n") == [2]

    def test_positive_a_receiver_not_named_parsed_is_caught(self):
        source = "def f(lbl, c, now):\n    p = lbl.parse(c.labels)\n    return now >= p.expires_at\n"
        assert label_reads(source) == [3]

    def test_positive_getattr_by_name_is_caught(self):
        assert label_reads("def f(x):\n    return getattr(x, 'expires_at', None)\n") == [2]

    def test_positive_the_field_name_as_a_key_is_caught(self):
        assert label_reads("def f(d):\n    return d['expires_at']\n") == [2]

    def test_positive_the_key_by_attribute_is_caught(self):
        assert label_reads("def f(lbl, labels):\n    return labels[lbl.EXPIRES]\n") == [2]

    def test_positive_the_key_imported_by_name_is_caught(self):
        source = "from cassini.labels import EXPIRES\ndef f(labels):\n    return labels[EXPIRES]\n"
        assert label_reads(source) == [1, 3]

    def test_positive_the_labels_spelling_in_a_string_is_caught(self):
        assert label_reads("def f(labels):\n    return labels.get('cassini.expires-at')\n") == [2]

    def test_positive_a_helper_in_labels_that_hands_the_deadline_out_is_caught(self):
        source = (
            "EXPIRES = 'cassini.expires-at'\n"
            "def build(now):\n    return {EXPIRES: now}\n"
            "def deadline(raw):\n    return raw[EXPIRES]\n"
            "def stamped(raw):\n    return parse(raw).expires_at\n"
        )
        assert label_reads(source, home=True) == [5, 7]

    def test_positive_a_read_in_the_fleet_is_caught(self, tmp_path):
        """The scan reads subpackages (cassini-2i57.2), and the allowance is
        for the package's own labels.py alone."""
        source = "def f(c):\n    return c.parsed.expires_at\n"
        root = plant(tmp_path, {"labels.py": "EXPIRES = 'x.expires-at'\n", "fleet/labels.py": source})
        assert package_offenders(root) == {"fleet/labels.py": [2]}

    def test_negative_build_and_the_definition_may_name_it(self):
        source = "EXPIRES = f'{NS}.expires-at'\ndef build(now):\n    return {EXPIRES: now}\n"
        assert label_reads(source, home=True) == []

    def test_negative_a_docstring_that_names_it_is_prose(self):
        assert label_reads('def f():\n    """Reads no cassini.expires-at; no expires_at."""\n') == []

    def test_negative_a_derived_expiry_field_is_not_the_label(self):
        assert label_reads("def f(slice_exit):\n    return slice_exit.expiry\n") == []

    def test_negative_a_local_name_is_not_the_label(self):
        assert label_reads("def f(expires_at, now):\n    return now >= expires_at\n") == []

    def test_negative_a_longer_name_that_contains_it_is_not_the_label(self):
        assert label_reads("def f(m):\n    return getattr(m, 'slice_expires_at', None)\n") == []
