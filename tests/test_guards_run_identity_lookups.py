"""cassini-zn0: nothing in main.py may ask "which run?" by wid alone again.

`cassini wid` is a pure function of the worktree PATH, so a `cassini test`
slice and a `cassini run` launched from one worktree carry the SAME
cassini.wid while writing under different roots on the box. Every lookup that
stops at the wid therefore answers about an arbitrary one of them: a
subagent's slice displaced a full run that had been in flight for 23 minutes,
and the baseline's exit code and suite totals were never reported at all.

`main.latest_of` is now the ONE place that decides which of a worktree's runs
is "this worktree's run", and `status`, `fetch` and `follow` all ask it.

The behaviour is covered where behaviour lives -- tests/test_scenario_status.py
drives real containers on an isolated daemon through the unmodified poll. What
that CANNOT cover is a future command wired straight to the wid-filtered docker
query, bypassing the decider: `lifecycle.follow_supervisor(wid)` with no
container= takes `ids[0]` of that query, which is an arbitrary choice between
two live supervisors and looks perfectly reasonable at the call site. That is a
WIRING fact, and this file pins it structurally, in the same spirit as
tests/test_one_way_in.py.

Every guard here is meta-tested: a positive case (the shipped source passes), a
negative case (a bypass is caught), and a would-be-missed case (a bypass that a
naive matcher would let through).
"""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

MAIN = Path(__file__).resolve().parent.parent / "cassini" / "main.py"

# The lookup that decides for itself. Matched on the FUNCTION name rather than
# on `lifecycle.follow_supervisor`, so an import alias (`import cassini.lifecycle
# as lc`) or a direct `from ... import follow_supervisor` cannot walk past it --
# that is precisely the variant the would-be-missed meta-test feeds.
UNSCOPED = "follow_supervisor"

# What makes a call to it scoped: it names WHICH container to follow, rather
# than letting the wid pick. The name embeds the run-id (lifecycle.py's
# start_run), so a container= call is invocation-scoped by construction.
SCOPE_KEYWORD = "container"


def _called_name(node: ast.Call) -> str:
    """The bare function name of a call, however it is addressed."""
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def unscoped_lookups(source: str) -> list[int]:
    """Line numbers of calls to the wid-only lookup that name no container."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call) or _called_name(node) != UNSCOPED:
            continue
        named = {kw.arg for kw in node.keywords}
        # `**kwargs` (arg is None) is NOT a scope: it is a promise the guard
        # cannot check, and an unverifiable promise is how a bypass ships.
        if SCOPE_KEYWORD not in named:
            found.append(node.lineno)
    return found


def _function_source(source: str, name: str, *, of: str | None = None) -> str:
    """One top-level function's own body, or with `of` one method of that
    top-level class, so a guard can be scoped to it."""
    tree = ast.parse(source)
    body = tree.body
    if of is not None:
        owner = next((n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == of), None)
        if owner is None:
            raise AssertionError(f"class {of} is gone from the source under test")
        body = owner.body
    for node in body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(f"{of + '.' if of else ''}{name}() is gone from the source under test")


class TestEveryRunLookupIsInvocationScoped:
    def test_the_shipped_main_asks_the_decider_and_never_the_wid_alone(self):
        """The positive case: cassini/main.py as it stands today.

        HONEST LIMIT: this one would NOT have caught the shipped defect. The
        pre-fix `follow` did pass `container=container` -- the CLI option,
        defaulting to None -- so the call was scoped in shape and unscoped in
        fact. What caught that is the sibling test below, which requires
        `follow` to actually consult the decider.

        This guards the NEXT call site: a new command wired straight to
        `follow_supervisor(wid)`, which is the form that reads as reasonable
        and picks arbitrarily between two live supervisors. A guard that only
        re-detects the bug already fixed is worth less than one that blocks its
        successor, and this file carries both."""
        offenders = unscoped_lookups(MAIN.read_text())

        assert offenders == [], (
            f"cassini/main.py:{offenders} calls {UNSCOPED}() without naming a container, so it "
            f"takes ids[0] of a wid-filtered docker query. A slice and a full run from one "
            f"worktree share a wid, so that choice is arbitrary between two live supervisors "
            f"(cassini-zn0). Ask latest_run(wid) and follow THAT run's supervisor."
        )

    def test_follow_routes_through_the_one_decider(self):
        """`--container` aside, `cassini follow` must get its answer from the
        same function `status` and `fetch` do. Three commands answering "this
        worktree's run" from two definitions is the disease, not the wid."""
        src = MAIN.read_text()
        body = _function_source(src, "follow")

        # Two sanctioned spellings, not one, because `latest_run_or_unknown` IS
        # `latest_run` plus an honest answer for a box that could not be polled
        # (cassini-n782): swallowing that failure into None told four callers
        # "this worktree has no run", indistinguishable from a poll that
        # succeeded and found nothing.
        #
        # This is NOT a widened allowlist. The alternative is only accepted
        # while it PROVABLY delegates — the assertion below re-derives that from
        # the source on every run, so a future function that merely borrows the
        # name while rolling its own lookup fails here exactly as a hand-rolled
        # query does today. The set of *definitions* is still one.
        delegate = _function_source(src, "latest_run_or_unknown")
        assert "latest_run(" in delegate, (
            "latest_run_or_unknown() no longer delegates to latest_run(), so accepting it below "
            "would let cassini follow answer 'this worktree's run' from a second definition"
        )

        # THIRD sanctioned spelling, on the same terms as the second. `follow`
        # now asks resolve_target(), which is what `status` and `fetch` ask --
        # so this guard's own sentence ("the same function status and fetch do")
        # is MORE true than before, not less. Accepted only while resolve_target
        # provably delegates to the one decider, re-derived from source below,
        # so a future function that borrows the name while rolling its own
        # lookup still fails here (cassini-dc24).
        # latest_of() is the one decider, and naming it here is more exact than
        # naming its wrappers: latest_run() is latest_of() over a fresh poll, and
        # latest_run_or_unknown() is latest_run() plus an honest answer for an
        # unreachable box. resolve_target() reaches latest_of() directly because
        # it already holds the poll -- polling a second time to get there is the
        # chattiness cassini-dc24 removed from this very path.
        decider = _function_source(src, "resolve_target")
        assert "latest_of(" in decider, (
            "resolve_target() no longer delegates to latest_of(), so accepting it below would let "
            "cassini follow answer 'this worktree's run' from a second definition"
        )

        # FOURTH, on the same terms (cassini-2i57.6): every command that takes a
        # run id now asks for its run through the one preamble's
        # `PerRun.target()`, which `status` and `fetch` ask too. Accepted only
        # while that method provably calls resolve_target(), re-derived below.
        through_preamble = _function_source(src, "target", of="PerRun")
        assert "resolve_target(" in through_preamble, (
            "PerRun.target() no longer delegates to resolve_target(), so accepting it below would let "
            "cassini follow answer 'this worktree's run' from a second definition"
        )

        assert any(
            spelling in body
            for spelling in ("latest_run(", "latest_run_or_unknown(", "resolve_target(", "per_run.target(")
        ), (
            "cassini follow no longer asks latest_run(), so it can attach to a slice while "
            "cassini status describes the full run beside it (cassini-zn0)"
        )

    def test_a_slice_launch_still_names_an_in_flight_full_run(self):
        """The reported incident's worst property was silence: the collision
        produced no output when it happened and surfaced half an hour later as
        an unreadable status. A warning nothing calls is the same silence."""
        body = _function_source(MAIN.read_text(), "test")

        assert "warn_if_a_full_run_is_in_flight(" in body, (
            "cassini test no longer warns when a full run for this worktree is in flight; "
            "the helper is orphaned and the collision is silent again (cassini-zn0)"
        )


class TestTheGuardItselfCatchesWhatItClaimsTo:
    """A guard nobody has seen fail is a guard nobody has seen."""

    def test_a_bare_wid_lookup_is_caught(self):
        """The negative case: the exact bypass that shipped."""
        bypass = textwrap.dedent("""
            def follow(id_=None):
                wid = resolve_wid(id_) or worktree_id(repo.repo_root())
                raise typer.Exit(lifecycle.follow_supervisor(wid))
        """)

        assert unscoped_lookups(bypass) == [4]

    def test_a_scoped_lookup_is_not_caught(self):
        """The guard must not fire on the correct form, or it gets deleted."""
        scoped = textwrap.dedent("""
            def follow(id_=None):
                run = latest_run(wid)
                raise typer.Exit(lifecycle.follow_supervisor(wid, container=run.supervisor.short_id))
        """)

        assert unscoped_lookups(scoped) == []

    def test_a_bypass_behind_an_import_alias_is_still_caught(self):
        """Would-be-missed case. A matcher anchored on the literal text
        `lifecycle.follow_supervisor` -- the obvious way to write this -- walks
        straight past an aliased module or a direct import, and the bypass then
        reads as ordinary local code. Matching the bare function name is what
        closes both."""
        aliased = textwrap.dedent("""
            import cassini.lifecycle as lc
            from cassini.lifecycle import follow_supervisor

            def follow_one(wid):
                return lc.follow_supervisor(wid)

            def follow_two(wid):
                return follow_supervisor(wid)
        """)

        assert unscoped_lookups(aliased) == [6, 9]

    def test_a_starred_kwargs_call_is_not_accepted_as_scoped(self):
        """`**kw` might carry a container and might not. A guard that accepted
        it would accept the one call shape it cannot verify, which is where a
        bypass would go next."""
        starred = textwrap.dedent("""
            def follow(wid, **kw):
                return lifecycle.follow_supervisor(wid, **kw)
        """)

        assert unscoped_lookups(starred) == [3]
