"""STRUCTURAL GUARDS for cassini-n782's disease, scanning the whole tree.

The epic's finding was one sentence long: nothing in cassini's polling pipeline
distinguished "I don't know" from "I checked and it's fine". Five separately
filed bugs turned out to be five faces of it.

The reason it survived so long is visible in the codebase's own history. Liveness
got a PROHIBITION -- tests/test_ownership_has_one_derivation.py's
TestNoSecondDefinitionOfLiveness enumerates the sanctioned answers and fails on a
sixth -- and reachability got PROSE. Today cassini has exactly one definition of
liveness and, before this epic, had five conventions for reachability. A fix
confined to the sites a review happened to cite would leave the shape alive
everywhere else, and PollStatus would become a sixth convention beside the five
survivors rather than a replacement for them.

So these guard the SHAPE, not the sites, including in files that do not exist
yet. Four classes, one per clause of the Core Invariant:

    C1 NO FABRICATION      a displayed fact may not originate in a default,
                           a sentinel, a caught exception, or an absent value
    C2 NO LOSS IN TRANSIT   a fact the poll observed reaches every renderer of
                           its class
    C3 NO LOSS AT CAPTURE   the poll may not silently discard data it is reading
                           in order to decide something
    C4 NO FABRICATED IDENTITY  grouping may not invent a run nor attribute a
                           container to a run that did not own it

Allowlists here may only SHRINK. If one of these fires on new code, the answer is
to route that code through the one derivation -- state's PollStatus,
model.parse_docker_time, model.live_supervisors -- not to add a name to a set.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from tests import capture
from tests.package_scan import PKG, modules, rel

PY_FILES = modules()


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text())


# ---------------------------------------------------------------------------
# C1 -- NO FABRICATION
# ---------------------------------------------------------------------------


def _cores_reachability_verdicts(src: str) -> list[int]:
    """Comparisons of a core count that decide whether something was reached.

    `cores == 0` is the /proc probe's own sentinel for "the BOX did not answer".
    Reused as a DAEMON verdict it is a guess: ssh can answer while dockerd does
    not, and that is exactly the state cassini-ahb is about.
    """
    out = []
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, ast.Compare):
            continue
        text = ast.unparse(node)
        if re.search(r"\bcores\b\s*(==|!=|<=|<)\s*0", text):
            out.append(node.lineno)
    return out


class TestC1NoFabrication:
    """A displayed fact may not be manufactured from an absence."""

    # Only state.py may decide what an unusable daemon clock means, via
    # model.parse_docker_time. Anything else is a second parse with a second
    # meaning -- and the two DISAGREE: a `when` of "Cannot connect to the Docker
    # daemon" is a non-empty string but not a time.
    #
    # cassini-lzgr/AR-05 narrowed this from a module-scope allowlist (any
    # count in state.py/model.py/stats.py) to a per-call-site budget, the
    # same pattern test_no_core_count_decides_reachability already uses
    # fifty lines below. stats.py used its membership to fabricate
    # `DaemonTime(info={"SystemTime": ""})` at TWO call sites -- a payload
    # wearing the daemon-payload type whose own `.value` raises later on
    # whoever reads it. Both are now `model.UNKNOWN_DAEMON_TIME`, the one
    # named sentinel model.py constructs, so stats.py's budget drops to
    # zero along with everyone else's; state.py keeps unlimited real
    # constructions, since it is this codebase's one sanctioned parser.
    def test_only_state_constructs_a_daemon_clock(self):
        offenders = {}
        for path in PY_FILES:
            if rel(path) == "state.py":
                continue
            hits = [
                node.lineno
                for node in ast.walk(_tree(path))
                if isinstance(node, ast.Call) and ast.unparse(node.func).endswith("DaemonTime")
            ]
            budget = 1 if rel(path) == "model.py" else 0
            if len(hits) > budget:
                offenders[rel(path)] = hits
        assert offenders == {}, (
            f"{offenders} construct a DaemonTime outside the sanctioned budget (state.py "
            "unrestricted, model.py exactly 1 -- the UNKNOWN_DAEMON_TIME sentinel -- everyone "
            "else 0). Reachability is decided once, in state.py, from model.parse_docker_time; a "
            "caller with no real reading uses model.UNKNOWN_DAEMON_TIME rather than fabricating "
            "a second construction."
        )

    def test_no_core_count_decides_reachability(self):
        offenders = {}
        for path in PY_FILES:
            hits = _cores_reachability_verdicts(path.read_text())
            # top.py keeps ONE (as_json's): it is the BOX/ssh sentinel, a
            # different fact from daemon reachability, and it is named as such
            # at its site. It may not multiply. Was budget=2 -- build_table's
            # own copy of the same sentinel, deleted as dead-by-routing code
            # (cassini-d7tx; main.py routes every invocation that is not
            # --once/--history to stats_app.main(), never reaching it) -- so
            # the ratchet tightens along with the deletion.
            budget = 1 if rel(path) == "top.py" else 0
            if len(hits) > budget:
                offenders[rel(path)] = hits
        assert offenders == {}, (
            f"{offenders} derive a reachability verdict from a core count. `cores == 0` is the "
            "BOX probe's sentinel; DAEMON reachability is PollStatus.reachable, a fact the poll "
            "establishes rather than one a renderer infers."
        )

    def test_the_guard_would_catch_a_new_core_inference(self):
        """Meta-test (positive): the scan actually fires on the shape."""
        assert _cores_reachability_verdicts("unreachable = host.cores == 0\n")

    def test_the_guard_ignores_an_unrelated_core_comparison(self):
        """Meta-test (negative): a core count used as a NUMBER is not a verdict."""
        assert _cores_reachability_verdicts("workers = min(host.cores, 8)\n") == []

    def test_the_guard_is_not_vacuous(self):
        """Meta-test: the scan still finds files to read."""
        assert len(PY_FILES) >= 15, f"only {len(PY_FILES)} modules scanned -- the walker lost the tree"


# ---------------------------------------------------------------------------
# C2 -- NO LOSS IN TRANSIT
# ---------------------------------------------------------------------------


def _stderr_reports(src: str) -> list[int]:
    """`print(..., file=sys.stderr)` -- a fact leaving by a channel no consumer reads.

    state._parse computed the poll's census disagreement on every poll and
    reported it ONLY here. `--once | jq` discards stderr; both TUIs paint over
    it. The fact existed and reached nobody (cassini-9kw).
    """
    out = []
    for node in ast.walk(ast.parse(src)):
        if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "print"):
            continue
        for kw in node.keywords:
            if kw.arg == "file" and "stderr" in ast.unparse(kw.value):
                out.append(node.lineno)
    return out


class TestC2NoLossInTransit:
    """A fact the poll observed reaches every renderer of its class."""

    def test_state_reports_no_poll_level_fact_only_to_stderr(self):
        state_py = PKG / "state.py"
        hits = _stderr_reports(state_py.read_text())
        # ONE survives by design: the census warning's exact wording is pinned by
        # two tests over real recorded data, and a human at a terminal is a real
        # consumer. It is no longer the ONLY channel -- PollStatus.poll_complete
        # carries the same fact to every caller -- so this is a courtesy, not the
        # signal. It may not multiply.
        assert len(hits) <= 1, (
            f"state.py reports {len(hits)} facts to stderr (lines {hits}). A poll-level fact "
            "belongs on PollStatus, where every renderer can see it; stderr is discarded by "
            "`--once | jq` and painted over by both TUIs (cassini-9kw)."
        )

    def test_both_once_payloads_carry_the_same_run_keys(self):
        """stats --once lifts its run shape from top --once, so the two cannot drift."""
        stats_src = (PKG / "stats.py").read_text()
        assert "top.as_json(" in stats_src, (
            "stats.as_json stopped lifting its run shape from top.as_json, so the two --once "
            "payloads can now describe the same run differently (the drift cassini-n782 found: "
            "`unhealthy` in both, `unhealthy_required` in neither)."
        )

    def test_the_guard_would_catch_a_new_stderr_report(self):
        """Meta-test (positive)."""
        assert _stderr_reports("import sys\nprint('partial', file=sys.stderr)\n")

    def test_the_guard_ignores_an_ordinary_print(self):
        """Meta-test (negative)."""
        assert _stderr_reports("print('hello')\n") == []


# ---------------------------------------------------------------------------
# C3 -- NO LOSS AT CAPTURE
# ---------------------------------------------------------------------------

# Every dereference inside a Go template must be index-form or with-guarded.
# `index` on a missing MAP key returns the zero value; the DOTTED form ERRORS,
# and `docker inspect` answers an erroring --format by dropping that container
# to stderr and carrying on -- so the reply is quietly half a box while every
# row in it looks correct. Measured twice in this repo: 17 of 33 containers
# (cassini-63e), and again in this epic's own first draft.
_DOTTED_STATE_DEREF = re.compile(r"\{\{[^}]*?\.(?:State|Config)\.[A-Za-z]+\.[A-Za-z]+")
_INDEX_ON_SLICE = re.compile(r"index\s+\.?[A-Za-z]*\s+0\b")


def _unguarded_template_derefs(src: str) -> list[str]:
    return _DOTTED_STATE_DEREF.findall(src) + _INDEX_ON_SLICE.findall(src)


# `docker info` (the observed_at anchor every duration in this codebase is
# measured against, model._since) must never run BEFORE the container reads
# it is meant to anchor. Sampling it early means anything gathered afterward --
# a health streak that kept advancing, a StartedAt read moments later -- can
# outrun a stale "now" by however long docker took to answer under load, and
# the duration model._since computes from that silently understates to zero
# or None (cassini-uew6; reproduced directly with a 6s real gap between the
# two calls alone). Substring position, not regex: POLL_CMD is a single
# concatenated literal with no comment text mixed into its runtime value, so
# there is no "mid-template" shape a regex could slip past here the way
# _DOTTED_STATE_DEREF above has to guard against.
def _daemon_time_sampled_before_inspect(poll_cmd: str) -> bool:
    info_idx = poll_cmd.find("docker info --format")
    inspect_idx = poll_cmd.find("docker inspect")
    if info_idx == -1 or inspect_idx == -1:
        return False
    return info_idx < inspect_idx


class TestC3NoLossAtCapture:
    """The poll may not silently discard data it is reading."""

    def test_poll_cmd_dereferences_nothing_dottedly(self):
        offenders = _unguarded_template_derefs(capture.poll_script())
        assert offenders == [], (
            f"the poll's script contains {offenders}. A --format field that errors makes `docker inspect` "
            "print that container to STDERR and carry on, so the poll is quietly partial while "
            "every row it returned looks correct (cassini-63e: 17 of 33 dropped, supervisors "
            'included). Use index-form: {{with index .State "Health"}}{{index . "Status"}}{{end}}.'
        )

    def test_poll_cmd_samples_daemon_time_no_earlier_than_it_reads_containers(self):
        assert not _daemon_time_sampled_before_inspect(capture.poll_script()), (
            "the poll's `docker info` (observed_at) runs BEFORE `docker inspect`. Under real "
            "concurrent daemon load, a health streak or StartedAt read moments later can outrun "
            "a stale anchor, silently understating a real duration to zero or None (cassini-uew6)."
        )

    def test_the_guard_would_catch_a_reintroduced_early_daemon_time(self):
        """Meta-test (positive): the exact pre-fix shape this guard exists to catch."""
        bad = (
            "docker info --format '{{.SystemTime}}'; echo '---'; "
            "printf '%s\\n' \"$ids\" | xargs -r docker inspect --format '...'"
        )
        assert _daemon_time_sampled_before_inspect(bad)

    def test_the_guard_ignores_the_fixed_ordering(self):
        """Meta-test (negative): the current, correct shape -- inspect captured first."""
        good = (
            "rows=$(printf '%s\\n' \"$ids\" | xargs -r docker inspect --format '...'); "
            "docker info --format '{{.SystemTime}}'"
        )
        assert not _daemon_time_sampled_before_inspect(good)

    def test_the_suite_vocabulary_has_one_definition(self):
        """POLL_CMD's banner grep is DERIVED from model, never hand-copied.

        state.py's own docstring opens by naming hand-synchronised copies of a
        rule -- "two of them live inside strings piped into `ssh host python3 -`"
        -- as this epic's founding bug. A hand-written copy is not hypothetical:
        the first draft of the d7z fix covered the tox banner and omitted
        `[cassini] suite=`, so a chatty SLICE kept losing its suite while the
        tox-path test went green.
        """
        from cassini import model

        assert model.SUITE_BANNER_ERE in capture.poll_script(), (
            "the poll no longer interpolates model.SUITE_BANNER_ERE, so the shell's idea of a "
            "suite announcement and _SUITE_RE's can drift -- which is the founding bug."
        )

    def test_the_banner_channel_never_contaminates_the_log_tail(self):
        """`last_output_at` reads log_tail's LAST line to measure silence.

        Folding banners in would date the run's last output to whenever its suite
        began and `quiet_for` would silently regress -- fixing one signal by
        corrupting another.
        """
        assert "---BANNERS---" in capture.poll_script()
        model_src = (PKG / "model.py").read_text()
        assert 'attrs.get("cassini.banner")' in model_src, "banner_tail stopped reading its own channel"
        log_tail_body = model_src.split("def log_tail")[1].split("def ")[0]
        assert "cassini.banner" not in log_tail_body, (
            "log_tail now includes banner lines, so Observation.last_output_at will read a banner's "
            "timestamp as the run's last output and quiet_for regresses (cassini-d7z's constraint)."
        )

    @pytest.mark.parametrize(
        "bad",
        [
            "{{.Config.Healthcheck.Interval}}",
            '{{with index .State "Health"}}{{(index .Log 0).Start}}{{end}}',
        ],
    )
    def test_the_guard_would_catch_the_lethal_templates(self, bad):
        """Meta-test (positive): BOTH forms measured to drop containers.

        The second is the one the first review's proposed FIX still got wrong --
        `{{with .Config.Healthcheck}}` does not rescue it, because the dotted
        access on the Config map errors before `with` ever evaluates.
        """
        assert _unguarded_template_derefs(bad), f"the guard would not catch {bad!r}"

    def test_the_guard_ignores_the_verified_good_template(self):
        """Meta-test (negative): the form measured rc=0 on all three shapes."""
        good = (
            '{{with index .State "Health"}}{{index . "Status"}}'
            '{{range index . "Log"}}{{index . "Start"}},{{end}}{{end}}'
        )
        assert _unguarded_template_derefs(good) == []

    def test_the_guard_would_be_missed_case(self):
        """Meta-test (regex-slip): a dotted deref nested inside a `with` block.

        The obvious regex anchors on `{{.State` at the start of an action. This
        one appears mid-template, after a guard that does NOT protect it -- the
        exact shape that shipped in the reviewed plan.
        """
        slipped = '{{slice .Id 0 12}}\t{{with index .State "Health"}}{{.Status}}{{end}}\t{{.Config.Healthcheck.Test}}'
        assert _unguarded_template_derefs(slipped), "a mid-template dotted deref slipped the guard"


# ---------------------------------------------------------------------------
# C4 -- NO FABRICATED IDENTITY
# ---------------------------------------------------------------------------


def _hand_rolled_live_supervisor(src: str) -> list[int]:
    """Re-derivations of "this run has a live supervisor", spelled by hand.

    A scan for this epic found FIVE in the rendering module alone, and two were
    WRONG rather than merely duplicated: they reached for RunState.supervisor,
    which returns the FIRST supervisor regardless of state, so a run whose first
    supervisor had exited beside a second running one read as having none and
    vanished from the dashboard.
    """
    out = []
    for node in ast.walk(ast.parse(src)):
        if not isinstance(node, (ast.GeneratorExp, ast.ListComp, ast.SetComp)):
            continue
        text = ast.unparse(node)
        if "is_supervisor" in text and re.search(r"\.running\b", text):
            out.append(node.lineno)
    return out


class TestC4NoFabricatedIdentity:
    """Grouping may not invent a run, nor attribute a container to a run that
    did not own it."""

    def test_nothing_re_derives_a_live_supervisor(self):
        offenders = {}
        for path in PY_FILES:
            hits = _hand_rolled_live_supervisor(path.read_text())
            # model.py holds the ONE definition (live_supervisors).
            budget = 1 if rel(path) == "model.py" else 0
            if len(hits) > budget:
                offenders[rel(path)] = hits
        assert offenders == {}, (
            f"{offenders} spell 'this run has a live supervisor' by hand. Route through "
            "model.live_supervisors / RunState.supervisors -- five hand-rolled copies existed "
            "before this epic and two of them were wrong, hiding running runs from the dashboard."
        )

    def test_declared_ambiguity_reaches_status_and_not_only_top(self):
        """An orphan row is state._group declining to guess. Both surfaces show it.

        `main.latest_of` filtered `supervisor is not None`, so the row the
        grouping was careful to flag as unowned was invisible to `cassini status`
        while `cassini top` displayed it -- one surface holding a fact another
        lacks, which is C2 inside C4.
        """
        main_src = (PKG / "main.py").read_text()
        assert "r.orphaned" in main_src, (
            "cassini/main.py no longer looks at RunState.orphaned, so declared ambiguity is "
            "filtered out of `cassini status` while `cassini top` still shows it."
        )

    def test_the_guard_would_catch_a_new_hand_rolled_predicate(self):
        """Meta-test (positive)."""
        assert _hand_rolled_live_supervisor("live = [c for c in cs if c.is_supervisor and c.running]\n")

    def test_the_guard_ignores_the_canonical_helper(self):
        """Meta-test (negative): calling the one definition is not re-deriving it."""
        assert _hand_rolled_live_supervisor("live = model.live_supervisors(cs)\n") == []
