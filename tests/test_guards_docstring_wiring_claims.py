"""STRUCTURAL GUARD for cassini-ccxq's disease: a docstring or comment claims a
named function is "report-only", "surfaced to a human", "never removed by
this module", "wired into", "called by", or "invoked by" something -- i.e.
claims the function actually runs -- while the function has zero callers
anywhere in `cassini/`.

`reaper.host_stats_monitors()` shipped exactly this way: the module docstring
said it was "report-only -- surfaced to a human, never removed by this
module", right beside `foreign_but_recognizable()` which genuinely is wired
(via `state.foreign_compose_projects()` -> `main.reap()`). Nothing before
this test ever cross-checked the claim against a real call site, so the false
claim and the 81 lines of unwired code it described both shipped and stayed.

The pairing of "claim phrase" with "backtick-quoted function name" is prose,
but whether that function is ever actually CALLED is code with a parse tree,
so this guard is a hybrid: regex to find the claim (prose has no parse tree,
same reasoning as test_guards_stale_bead_pinned_docstrings.py), then an AST
walk over every module to check for a real `ast.Call` naming that function
anywhere outside its own `def` line.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

from tests.package_scan import PKG, modules, plant, rel

# The exact phrasing family this codebase uses for "this is actually wired up
# and something consumes its return value" -- matched literally, the same
# deliberately-narrow choice test_guards_stale_bead_pinned_docstrings.py makes
# for its own claim phrases, rather than a semantic "sounds wired" detector
# that would never go green.
_CLAIM_PHRASES = (
    "report-only",
    "surfaced to a human",
    "never removed by this module",
    "is wired into",
    "is called by",
    "is invoked by",
)
_BACKTICK_FUNC = re.compile(r"`(_?[A-Za-z][A-Za-z0-9_]*)\(\)`")
_PAIRING_WINDOW = 200  # chars either side -- same sentence/clause, not the whole docstring


@dataclass(frozen=True)
class Claim:
    relpath: str
    lineno: int
    func: str
    phrase: str


def _lineno(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _claims_in_text(relpath: str, text: str) -> list[Claim]:
    out: list[Claim] = []
    for m in _BACKTICK_FUNC.finditer(text):
        func = m.group(1)
        window = text[max(0, m.start() - _PAIRING_WINDOW) : m.end() + _PAIRING_WINDOW]
        for phrase in _CLAIM_PHRASES:
            if phrase in window:
                out.append(Claim(relpath, _lineno(text, m.start()), func, phrase))
                break
    return out


def _all_claims(root: Path = PKG) -> list[Claim]:
    claims: list[Claim] = []
    for path in modules(root):
        claims.extend(_claims_in_text(rel(path, root), path.read_text()))
    return claims


def _called_names(text: str) -> set[str]:
    """Every name that appears as the callee of a real `ast.Call` in `text` --
    parsed from actual code, so a mention inside a docstring or comment (a
    string literal, not a Call node) can never satisfy this by accident."""
    tree = ast.parse(text)
    names: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            names.add(func.id)
        elif isinstance(func, ast.Attribute):
            names.add(func.attr)
    return names


def _codebase_called_names(root: Path = PKG) -> set[str]:
    names: set[str] = set()
    for path in modules(root):
        names |= _called_names(path.read_text())
    return names


def _offenders(claims: list[Claim], called: set[str], allowlist: dict[tuple[str, int, str], str]) -> list[Claim]:
    """The actual decision, isolated from file globbing so the meta-tests
    below can drive it directly with synthetic claims and a synthetic
    called-name set."""
    return [c for c in claims if (c.relpath, c.lineno, c.func) not in allowlist and c.func not in called]


# (filename, lineno, func name) -> reason. Empty: every claim currently in the
# codebase (post cassini-ccxq) names a function that is genuinely called.
# Shrink-only ratchet enforced by test_the_allowlist_only_shrinks, same shape
# every other structural guard's ALLOWLIST uses.
ALLOWLIST: dict[tuple[str, int, str], str] = {}


def test_no_docstring_claims_a_function_is_surfaced_when_it_has_no_caller():
    offenders = _offenders(_all_claims(), _codebase_called_names(), ALLOWLIST)
    assert offenders == [], (
        "the following docstrings/comments claim a function is surfaced/wired/report-only, "
        "but the function has zero callers anywhere in cassini/:\n"
        + "\n".join(f"  {c.relpath}:{c.lineno} (`{c.func}()`, claim: {c.phrase!r})" for c in offenders)
        + "\nEither wire the function to a real caller, or delete the dead code and its "
        "docstring claim -- do not leave the claim describing a mitigation that does not run."
    )


def test_the_allowlist_only_shrinks():
    found = {(c.relpath, c.lineno, c.func) for c in _all_claims()}
    for entry in ALLOWLIST:
        assert entry in found, (
            f"{entry} is allowlisted here but no longer matches -- the docstring moved, "
            "changed, or was fixed. Remove the stale entry."
        )


class TestTheGuardWouldCatchANewUnwiredClaim:
    """Meta-tests, positive and negative -- this guard's own equivalent of
    test_guards_bounded_docker_wait.py's TestTheGuardWouldCatchANewUnboundedCall."""

    def test_positive_a_report_only_claim_over_an_uncalled_function_is_caught(self):
        text = '"""`some_probe_fn()` is report-only -- surfaced to a human."""\n'
        claims = _claims_in_text("probe.py", text)
        assert claims == [Claim("probe.py", 1, "some_probe_fn", "report-only")]
        offenders = _offenders(claims, called=set(), allowlist={})
        assert offenders == claims

    def test_positive_an_is_wired_into_claim_is_also_caught(self):
        """A regex-slip case: the underscore-leading and camel-shaped name
        variants must both still be matched by the backtick pattern, the same
        way a leading-underscore key must not slip a guard's own regex (the
        concrete failure mode this repo's guard-authoring convention calls
        out)."""
        text = '"""`_HostHelper_fn()` is wired into the dispatcher."""\n'
        claims = _claims_in_text("probe.py", text)
        assert claims == [Claim("probe.py", 1, "_HostHelper_fn", "is wired into")]

    def test_positive_an_unwired_claim_in_the_fleet_is_caught(self, tmp_path):
        """Both scans read subpackages (cassini-2i57.2): a claim in a fleet
        module is found and named by its path inside the package, and a call
        made only in a fleet module counts as a caller."""
        root = plant(
            tmp_path,
            {
                "fleet/probe.py": '"""`some_probe_fn()` is report-only -- surfaced to a human."""\n',
                "fleet/sweep.py": '"""`swept_fn()` is called by the sweep."""\n',
                "fleet/reconcile.py": "def tick():\n    swept_fn()\n",
            },
        )

        offenders = _offenders(_all_claims(root), _codebase_called_names(root), allowlist={})

        assert offenders == [Claim("fleet/probe.py", 1, "some_probe_fn", "report-only")]

    def test_negative_a_claim_over_a_genuinely_called_function_is_not_an_offender(self):
        claim = Claim("probe.py", 1, "real_fn", "report-only")
        offenders = _offenders([claim], called={"real_fn"}, allowlist={})
        assert offenders == []

    def test_negative_an_allowlisted_claim_is_never_an_offender(self):
        claim = Claim("probe.py", 1, "some_probe_fn", "report-only")
        offenders = _offenders(
            [claim], called=set(), allowlist={("probe.py", 1, "some_probe_fn"): "reviewed, genuinely deferred"}
        )
        assert offenders == []

    def test_negative_a_backtick_function_mention_with_no_claim_phrase_nearby_is_not_caught(self):
        text = '"""See `some_probe_fn()` for details on the algorithm."""\n'
        assert _claims_in_text("probe.py", text) == []

    def test_a_real_ast_call_is_what_satisfies_called_names_not_a_docstring_mention(self):
        """The safety property that makes this guard trustworthy: a function
        merely NAMED in a docstring/comment elsewhere must not count as
        'called' -- only a genuine ast.Call site does."""
        text_with_only_a_mention = '"""`decoy_fn()` sounds active but nothing calls it."""\n'
        text_with_a_real_call = "def caller():\n    real_target_fn()\n"
        assert "decoy_fn" not in _called_names(text_with_only_a_mention)
        assert "real_target_fn" in _called_names(text_with_a_real_call)
