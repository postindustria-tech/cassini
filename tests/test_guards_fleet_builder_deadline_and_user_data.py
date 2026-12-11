"""A builder's age is judged in one place, and EC2 user data is sent one way (cassini-9rx5.39).

Two facts the bake rework settled, each held to the one site that owns it:

- A bake labels its builder with its own deadline (`cassini.deadline`), and
  `policy.stale_builder` is the one judge of whether a builder is stale:
  the next bake and reconcile's sweep both ask it, through
  domain.stale_builder (cassini-2i57.4; `bake.past_deadline` until then,
  which the bake asked without the pool's term). Before cassini-9rx5.39
  each compared the builder's age with a fixed budget, the bake with its
  own timeout and the sweep with the default one. A new `now - created_at`
  in the fleet, a record's attribute or a bare name, is either another such
  judge or something else; the allowlist below says which each existing one
  is. The provisioning window and a claim's window are policy's too, and
  add to a creation time rather than subtract it (policy.provisioning_ends).
- EC2 caps user data at 16 KB as received, and aws.py sends it
  gzip-compressed (`_compressed`), which cloud-init decompresses. Every
  base64 encoding in aws.py encodes compressed bytes, so no launch path
  sends the raw text.

The behaviour is pinned through the CLI by tests/test_fleet_sweep.py,
tests/test_fleet_bake.py, and tests/test_fleet_bake_aws.py (whose FakeAWS
fails any launch whose user data is not gzip). This guard keeps a new site
from re-creating either.

AST, not text: a docstring may say `created_at` or `b64encode` freely.
"""

from __future__ import annotations

import ast

from tests.package_scan import PKG, modules, rel

# (module, enclosing function) -> why it computes an age from created_at.
AGE_ALLOWLIST = {
    ("fleet/policy.py", "stale_builder"): (
        "the one judge of a builder's staleness: its fallback for a builder with no deadline"
    ),
    ("fleet/fake.py", "read_server"): (
        "no builder's staleness: the fake world's EC2 read by id holds to aws.read_server's rule, NotFound a "
        "witness only for an instance over an hour old (the thin review of cassini-2i57.23)"
    ),
    ("fleet/aws.py", "read_server"): (
        "no builder's staleness: EC2's NotFound by id witnesses `gone` only for an instance created over an "
        "hour ago, the page's bound on eventual consistency for a new id (cassini-2i57.9; moved from "
        "_confirm_gone, which now reads by id through read_server, cassini-2i57.23)"
    ),
    ("fleet/policy.py", "paid_hour_ends"): (
        "no builder's staleness: how far an idle server is into the hour its provider bills from its "
        "creation, so the idle rule deletes it before the next paid hour starts (cassini-2i57.62); a "
        "builder is never judged idle"
    ),
}


def _ages(source: str) -> list[tuple[str | None, int]]:
    """(enclosing function, line) of every `<expr> - <expr>.created_at` and
    `<expr> - created_at`."""
    found: list[tuple[str | None, int]] = []

    def visit(node: ast.AST, function: str | None) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if (
                isinstance(child, ast.BinOp)
                and isinstance(child.op, ast.Sub)
                and (
                    (isinstance(child.right, ast.Attribute) and child.right.attr == "created_at")
                    or (isinstance(child.right, ast.Name) and child.right.id == "created_at")
                )
            ):
                found.append((function, child.lineno))
            visit(child, function)

    visit(ast.parse(source), None)
    return found


def _age_sites() -> dict[tuple[str, str | None], list[int]]:
    sites: dict[tuple[str, str | None], list[int]] = {}
    for path in modules(PKG / "fleet"):
        for function, line in _ages(path.read_text()):
            sites.setdefault((rel(path), function), []).append(line)
    return sites


def _raw_encodings(source: str) -> list[int]:
    """Lines of every `b64encode(...)` whose argument is not `_compressed(...)`."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
        if name != "b64encode":
            continue
        arg = node.args[0] if node.args else None
        compressed = isinstance(arg, ast.Call) and isinstance(arg.func, ast.Name) and arg.func.id == "_compressed"
        if not compressed:
            found.append(node.lineno)
    return found


def test_a_builders_age_is_judged_only_by_stale_builder():
    offenders = {site: lines for site, lines in _age_sites().items() if site not in AGE_ALLOWLIST}
    assert not offenders, (
        "an age computed from created_at outside the allowlist; if it judges a builder stale, call "
        "domain.stale_builder, which reads the builder's own deadline label and pool, else allowlist it "
        "with why:\n  "
        + "\n  ".join(f"{module}:{lines} in {function}()" for (module, function), lines in offenders.items())
    )


def test_the_age_allowlist_only_names_sites_that_still_exist():
    stale = set(AGE_ALLOWLIST) - set(_age_sites())
    assert not stale, f"no longer an age computed from created_at; drop from AGE_ALLOWLIST: {sorted(stale)}"


def test_every_user_data_aws_py_encodes_is_compressed_first():
    raw = _raw_encodings((PKG / "fleet" / "aws.py").read_text())
    assert not raw, f"fleet/aws.py base64-encodes something not gzip-compressed at lines {raw}; use _compressed()"


def test_the_age_scan_catches_a_budget_comparison():
    """Positive: the shape sweep.stale had before cassini-9rx5.39."""
    before = "def stale(server, now, older_than):\n    return now - server.created_at > older_than\n"
    assert _ages(before) == [("stale", 2)]


def test_the_age_scan_passes_a_deadline_read():
    """Negative: a deadline read from the label computes no age."""
    after = "def stale(server, now, older_than):\n    return domain.stale_builder(server, pool, now, older_than)\n"
    assert _ages(after) == []


def test_the_age_scan_catches_an_age_of_a_bare_creation_time():
    """Would-be-missed: the judge's own shape, a creation time handed in as
    a name rather than read off a record."""
    assert _ages("def judge(created_at, now):\n    return now - created_at > budget\n") == [("judge", 2)]


def test_the_age_scan_catches_an_age_inside_a_call():
    """Would-be-missed: `(now - s.created_at).total_seconds()` nests the
    subtraction inside an attribute call."""
    assert _ages("x = (now - s.created_at).total_seconds() > 60\n") == [(None, 1)]


def test_the_encoding_scan_catches_raw_user_data():
    """Positive: the shape aws.py had before cassini-9rx5.39."""
    assert _raw_encodings("v = base64.b64encode(request.user_data.encode()).decode()\n") == [1]


def test_the_encoding_scan_passes_compressed_user_data():
    """Negative: the shape it has now."""
    assert _raw_encodings("v = base64.b64encode(_compressed(request.user_data)).decode()\n") == []


def test_the_encoding_scan_catches_a_bare_name_import():
    """Would-be-missed: `from base64 import b64encode` makes it a Name call."""
    assert _raw_encodings("v = b64encode(data)\n") == [1]
