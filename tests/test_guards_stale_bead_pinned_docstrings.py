"""STRUCTURAL GUARD for AR-08 (cassini-31g8): a docstring or comment that pins
a TEMPORARY claim to a specific bead -- "this is missing until BEAD lands",
"this gap is deferred to BEAD" -- goes stale the moment BEAD closes, and
nothing before this test ever re-checked it. Four real instances shipped
exactly this way (lifecycle.py, model.py x2, runtime.py) and were only found
by a human re-reading every module docstring against .beads/issues.jsonl by
hand.

Text/regex over the source, not AST. Every other structural guard in this
suite (test_import_boundaries.py, test_guards_bounded_docker_wait.py) grades
CODE -- a call site, an import -- which has a parse tree an AST visitor can
walk. What this guard grades is a claim written in PROSE: "not implemented
yet", pinned to a bead id. Prose has no parse tree; there is no node type for
"a temporary excuse". A regex over the raw text is not a weaker substitute
for AST here, it is the only instrument that applies at all.

The four trigger shapes, each naming or pairing with a bead id:
  1. "until <BEAD>"
  2. "deferred to <BEAD>"
  3. a NOT-YET-DONE framing (the exact all-caps idiom this codebase already
     uses for it), paired with a nearby bead id
  4. a "planned as followup work" framing naming a priority label, paired
     with a nearby bead id

A hit is only an offender if the paired bead's own `.beads/issues.jsonl`
status is `closed` -- an OPEN bead genuinely is still "not here yet", and
that is not stale.

Not every match is an offender, though. This codebase also narrates PAST
tense history this way on purpose -- "X used to be true, until BEAD fixed
it" -- which stays true forever once BEAD is closed; it is not a temporary
excuse, it is a completed one. Those are real matches (the bead they name is
genuinely closed) but not real staleness, so they get an ALLOWLIST entry
with a reason, the same shape test_guards_bounded_docker_wait.py's ALLOWLIST
uses -- checked here by a shrink-only staleness test, so an entry cannot
quietly stop meaning anything.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.package_scan import PKG, modules, plant, rel

ROOT = PKG.parent
TESTS = ROOT / "tests"
ISSUES_JSONL = ROOT / ".beads" / "issues.jsonl"

BEAD_ID = r"cassini-[A-Za-z0-9]+(?:\.[A-Za-z0-9]+)*"

_FORM_UNTIL = re.compile(rf"\buntil ({BEAD_ID})", re.IGNORECASE)
_FORM_DEFERRED = re.compile(rf"\bdeferred to ({BEAD_ID})", re.IGNORECASE)
# The exact idioms this codebase's own now-fixed instances used -- a heading
# calling something out as absent by design, and a priority label attached to
# doing it later. Matched literally (not paraphrased) on purpose: this is a
# grep for a specific recurring phrasing, not a semantic "sounds unfinished"
# detector, which would be far too broad to ever go green.
_FORM_NOT_YET = re.compile(r"NOT here yet")
_FORM_PRIORITY_DEFERRAL = re.compile(r"as P1 work")
_NEARBY_BEAD = re.compile(BEAD_ID)
_PAIRING_WINDOW = 400  # chars either side -- same paragraph/sentence, not the whole file


@dataclass(frozen=True)
class Hit:
    relpath: str
    lineno: int
    form: str
    bead: str


def _lineno(text: str, pos: int) -> int:
    return text.count("\n", 0, pos) + 1


def _nearby_bead(text: str, pos: int) -> str | None:
    window = text[max(0, pos - _PAIRING_WINDOW) : pos + _PAIRING_WINDOW]
    m = _NEARBY_BEAD.search(window)
    return m.group(0) if m else None


def _hits_in(path: Path, name: str | None = None) -> list[Hit]:
    """Every hit in `path`, reported under `name` (its file name when absent)."""
    text = path.read_text()
    name = name or path.name
    out: list[Hit] = []
    for m in _FORM_UNTIL.finditer(text):
        out.append(Hit(name, _lineno(text, m.start()), "until", m.group(1)))
    for m in _FORM_DEFERRED.finditer(text):
        out.append(Hit(name, _lineno(text, m.start()), "deferred to", m.group(1)))
    for m in _FORM_NOT_YET.finditer(text):
        bead = _nearby_bead(text, m.start())
        if bead:
            out.append(Hit(name, _lineno(text, m.start()), "NOT here yet", bead))
    for m in _FORM_PRIORITY_DEFERRAL.finditer(text):
        bead = _nearby_bead(text, m.start())
        if bead:
            out.append(Hit(name, _lineno(text, m.start()), "as P1 work", bead))
    return out


def _package_hits(root: Path = PKG) -> list[Hit]:
    """Every hit in the package, subpackages included, each named by its path
    inside the package."""
    return [hit for path in modules(root) for hit in _hits_in(path, rel(path, root))]


def _all_hits() -> list[Hit]:
    hits = _package_hits()
    for path in sorted(TESTS.glob("*.py")):
        hits.extend(_hits_in(path))
    return hits


def _bead_statuses() -> dict[str, str]:
    """`.beads/issues.jsonl` is bd's own live export of the Dolt server this
    machine happens to be running -- present when a real `bd` setup has
    touched this checkout, absent on a fresh clone (it is gitignored, not
    committed: it named local worktree paths this repo does not want to
    carry in history). Callers must treat "absent" as "cannot verify", never
    silently as "nothing is stale" -- see test_no_bead_pinned_docstring_....
    """
    statuses: dict[str, str] = {}
    with ISSUES_JSONL.open() as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if rec.get("_type") == "issue" and "id" in rec:
                statuses[rec["id"]] = rec.get("status", "")
    return statuses


def _offenders(hits: list[Hit], statuses: dict[str, str], allowlist: dict[tuple[str, int, str], str]) -> list[Hit]:
    """The actual decision, isolated from file globbing and the real
    `.beads/issues.jsonl` so the meta-tests below can drive it directly with
    synthetic hits and a synthetic status map."""
    return [
        hit
        for hit in hits
        if (hit.relpath, hit.lineno, hit.bead) not in allowlist and statuses.get(hit.bead) == "closed"
    ]


# (filename, lineno, bead id) -> reason. Every entry here IS a real match
# (the bead really is closed) reviewed and found to be honest history, not a
# stale excuse, OR a separate already-known instance out of this guard's own
# landing scope. A stale entry -- one that no longer matches -- is caught by
# test_the_allowlist_only_shrinks below, the same ratchet
# test_guards_bounded_docker_wait.py's ALLOWLIST uses.
#
# NOTE for reasons below: deliberately NOT quoting the source line's exact
# wording adjacent to its bead id -- doing so would reproduce the very
# trigger phrase this file's own regexes match, and a guard that flags
# its own explanatory comments is the bug test_import_boundaries.py's own
# docstring warns against repeating.
ALLOWLIST: dict[tuple[str, int, str], str] = {
    ("lifecycle.py", 1219, "cassini-5b1z"): (
        "Past tense -- narrates a bug this bead already fixed (a function "
        "folded 'probe found nothing' and 'probe never ran' into the same "
        "None), not a gap still open. True forever, not temporary. Line "
        "number shifted from 1239 by cassini-v662's addition of one import "
        "line (read_box_file) above it, then to 1338 by cassini-unhj's own "
        "additions above it in the file, then to 1352 by cassini-8mau's "
        "own additions above it, then to 1349 by cassini-mbsr's removal of "
        "the 3-line _IMAGE_FINGERPRINT_LABEL definition above it (moved "
        "into labels.py), then to 1360 by cassini-ay66's own additions "
        "above it, then to 1379 by cassini-ay66's own follow-up additions "
        "(threading now through _reap_candidates too) above it, then to "
        "1399 by cassini-2b6c's own docstring addition above it in "
        "ensure_image()'s build() closure, then to 1462 by cassini-j4a4's "
        "own ensure_sidecar()/sidecar_published_port() additions above it, "
        "then to 1505 by cassini-gl8s's replacement of that same build() "
        "closure's bare-FROM retag with a compose build.labels override, then "
        "to 1516 by cassini-dche's launchstamp.record() call and its docstring "
        "in launch() above it, then to 1526 by cassini-5lzl's `gate_steps` "
        "field and its comment on BoxFacts above it, then to 1543 by "
        "cassini-u4ku's own additions (threading now through "
        "_compose_candidates too) above it, then to 1546 by cassini-ksd2's "
        "comment on the run-scoped --junitxml name in "
        "run_slice_supervised()'s argv above it, then to 1581 by "
        "cassini-c5h1's `Launched` NamedTuple and its docstring in front of "
        "launch() above it, then to 1730 by cassini-78ep's "
        "DEFAULT_STACK_MEM_GB constant, InsufficientBoxMemory exception, "
        "measured_available_gb helper and the BoxFacts.mem_gb field above "
        "it, then to 1787 by cassini-s9p9's SliceExit NamedTuple and its "
        "docstring above it, then to 1843 by cassini-fcfa's SliceExit TTL "
        "fields, reaped_at_ttl() helper and run_slice_supervised() changes "
        "above it, then to 1910 by cassini-unok's SliceExit stdout/stderr "
        "fields, pytest_stopped_before_grading(), slice_logs_args(), the "
        "logs read in run_slice_supervised() and _slice_output() above it, "
        "then to 1840 by cassini-ry7g.1 moving the image, sidecar and "
        "reaper-listing argv above it into cassini/daemon.py, then to 1816 "
        "by cassini-ry7g.1 moving the slice's own argv and slice_logs_args() "
        "above it into cassini/daemon.py, then to 1829 by cassini-ry7g.1's "
        "named leftover removals and SliceRun handling above it, then to "
        "1817 by cassini-ry7g.1 dropping the raw docker_cli import and the "
        "uncalled _label_args() helper above it, then to 1790 by "
        "cassini-ry7g.2 moving foreign_compose_projects() above it into "
        "state.py, then to 1723 by cassini-ry7g.6 moving the box-side build "
        "script above it into cassini/daemon.py, then to 1721 by "
        "cassini-ry7g.2 dropping the follow's imports, then to 1723 by "
        "cassini-ry7g.6's launch() docstring naming the daemon boundary as "
        "what refuses a second container creator "
        ", and on feature/fleet to 1792 by cassini-9rx5.43's run_id "
        "parameter of launch() above it, and to 1728 by the merge of main "
        "into feature/fleet, then to 1744 by cassini-2i57.22's "
        "machine_max_runs parameter of launch() and MACHINE_MAX_RUNS_ENV "
        "above it; on main to 1476 by "
        "cassini-ry7g.2 moving the reap's listings above it into state.py, "
        "then to 1416 by cassini-ry7g.2 moving the slice's sequence above it "
        "into slices.py, then to 1321 by cassini-ry7g.2 moving the sidecar's "
        "sequence above it into sidecar.py, then to 1245 by cassini-ry7g.2 "
        "moving launch() above it into launch.py, then to 1174 by "
        "cassini-ry7g.2 moving the image checks' reads above it into "
        "images.py, and to 1183 by the second merge of main into "
        "feature/fleet, which keeps the fleet's slot reservation helpers "
        "above it, then to 4722 by the run help and the primer describing "
        "fleet placement above it, then to 1185 by cassini-rmo4.2's "
        "slice_expiry() helper and reaped_at_ttl() reading the slice's own "
        "start above it, then to 1187 by SliceExit.expires_at becoming "
        "SliceExit.expiry above it, then to 1220 by cassini-ud13's "
        "FORWARDED_ENV/SUPERVISOR_OWN_ENV and plan_slice()'s `forwarded` "
        "above it -- same hit, not a new one."
    ),
    ("main.py", 5523, "cassini-fudf"): (
        "Past tense -- narrates a fixed bug (kill used to be unreachable "
        "once the supervisor had exited), the same shape as the entry above. "
        "The identical source hit moved 5475 to 5488 with cassini-0gwu's signal outcome branch. "
        "Line number shifted from 2472 by cassini-1u9o's relocation of "
        "PRUNE_SH/sync_tree()/etc. out of main.py into sync.py, then from "
        "2274 by cassini-i388's set_socket_resolver docstring update near "
        "the top of the file, then from 2278 by cassini-mni9's DaemonRefused "
        "handling added to containers() above it, then from 2289 by "
        "cassini-zyus's PRIMER fix adding two lines above it, then from 2291 "
        "by cassini-ngwr's status/fetch consolidation removing fetch's "
        "duplicate body above it, then from 2271 by cassini-yzhf's own "
        "DaemonRefused handling added to reconcile()'s courtesy pull above "
        "it, then from 2290 by cassini-4b97's own DaemonRefused handling "
        "added to test()'s and run()'s follow-supervisor paths above it, "
        "then to 2370 by cassini-ufe3's own box_facts_for_run() addition "
        "above it, then to 2377 by cassini-evp3's own FORWARD_ENV comment "
        "addition above it, then to 2403 by cassini-cay1's own _run_suites() "
        "vocabulary rewrite above it, then to 2446 by cassini-armt's own "
        "exit_code_for_report()/reconcile() additions above it, then to 2524 "
        "by cassini-souh's own debris-vs-in-flight branch in run() and the "
        "_run_work_still_live() helper above it, then to 2534 by cassini-g3sf's "
        "own `[tool.cassini.sync] include` threading in test()'s profile-load "
        "reordering above it, then to 2661 by cassini-ihks's own "
        "record_kind_of()/slice-lens additions to reconcile() and the "
        "exit_code_for_report() remap added to status(), then to 2768 by "
        "cassini-dche's host_phrase()/refuse_if_cwd_is_not_this_repo() helpers "
        "and the host-provenance lines added to test()/run()/sync()/reconcile() "
        "above it, then to 2927 by cassini-5lzl's own Outcome.INCOMPLETE, "
        "gate-step rendering and suite-reconciliation additions to "
        "exit_code_for_report()/reconcile() above it, then BACK to 2905 by "
        "cassini-5kxe's move of the _run_work_still_live() helper above it out "
        "of main.py into state.py (where stats_app.py's TUI kill can reach the "
        "same predicate), then to 2909 by cassini-ns3d's own docstring rewrite "
        "of host_phrase() above it, when its RENDERING moved to runtime.py so "
        "cassini stats/top could reach the same phrase, then to 2995 by "
        "cassini-7950's own entry_label()/kind_from_workdir_label()/"
        "_kill_snapshot() helpers and the KIND columns added to containers() "
        "above it, then to 3052 by cassini-yzr3's own DaemonRefused handling "
        "added to test()'s and run()'s sync_tree()/launch() calls and to the "
        "standalone sync() command above it, then to 3097 by cassini-sh0c's own "
        "base_phrase() helper and the REMOTE_TEST_BASE provenance lines added to "
        "reconcile()/the run banner above it, then to 3170 by cassini-8h1q's own "
        "_note_source_disagreement() helper above it, then to 3183 by cassini-qwv9's "
        "own RemoteNotReady handling added to test()'s and run()'s launch() calls "
        "above it, then to 3309 by cassini-c5h1's own _root_holding() probe in "
        "resolve_target(), the shared reconcile_and_grade() tail and the "
        "slice-report pull leg wired into reconcile() above it, then to 3325 by "
        "cassini-y3dv's own corrupt-vs-missing cause wording in reconcile() "
        "above it, then to 3345 by cassini-evjt's own PRIMER and status() "
        "docstring documentation of the `--json` poll idiom above it, then to "
        "3575 by cassini-98i4/cassini-3jj6's own remote_displaced_manifest()/"
        "_mismatch_account() helpers and the provisional-record caveat added "
        "to reconcile() above it, then to 3598 by cassini-78ep's own "
        "signal-death cause refinements in reconcile() and the mem_gb field "
        "threaded through box_facts_for_run() above it, then to 3621 by "
        "cassini-4mjo's own vanished-results-directory line added to "
        "reconcile() above it, then to 3691 by cassini-s9p9's own "
        "report-absent branch (the OOMKilled/signal_death cause wording) "
        "added to reconcile()'s slice case above it, then to 3722 by "
        "cassini-u1yn's own _targeted_run() helper, RUN_HELP targeted-run "
        "paragraph and run() banner line above it, then to 3730 by "
        "cassini-fcfa's own reaped-at-TTL cause sentence in reconcile()'s "
        "slice case above it, then to 3846 by cassini-cuhw's own "
        "remote_run_started() reader, _root_holding() marker match and "
        "_unrecorded_start_account() branch in reconcile() above it, then to "
        "3852 by cassini-unok's own pytest-output sentence in reconcile()'s "
        "slice case above it, then to 3898 by cassini-h5tj's own "
        "unsplit_test_paths() helper and launch warning in test() above it, "
        "then to 3988 by cassini-c7vj's own RunKey resolution (_root_holding() "
        "prefix match, Target, _refused(), _completed_run_id()) and the "
        "completed-id threading in status() above it, then BACK to 3925 by "
        "cassini-zz1l's move of entry_label()/kind_from_workdir_label() into "
        "top.py and deletion of _kill_snapshot() above it, then to 3922 by "
        "cassini-ry7g.2's daemon and kill module imports above it, then to "
        "3925 by cassini-ry7g.2's follow module import and test()'s one "
        "observer above it, then to 3945 by cassini-ry7g.6 handing that "
        "observer to the poll's helpers and building one in run() and "
        "status() above it, and on feature/fleet "
        "it moved again: to 3905 by "
        "cassini-9rx5.12's own _pin_host()/_route_to_launched_host() helpers "
        "and the unreadable-machine refusal in _place_on_fleet() above it, "
        "then to 3946 by cassini-9rx5.13's own _run_env_defaults() and the "
        "machine env note in _place_on_fleet() above it, then to 3988 by "
        "cassini-9rx5.19's own _BOX_DEFAULTS_FLOOR_GB gate in _run_env_defaults() "
        "and the _unplaced_mem_total_gb() reading above it, then to 4104 by "
        "cassini-9rx5.22's own _note_growth()/_reclaimed()/_exit_if_reclaimed() "
        "helpers, ReconcileState.RECLAIMED and the scale-up wait in "
        "_place_on_fleet() above it, then to 4179 by cassini-9rx5.25's own "
        "_FleetSsh writer and the undersized-server notes in _note_growth() and "
        "_place_on_fleet() above it, then to 4221 by cassini-9rx5.35's own "
        "per-run routing in _route_to_launched_host() and the named-run HOST "
        "CHANGED comparison above it, then to 4259 by cassini-9rx5.32's "
        "_machine_type_env() and the per-type layer in _run_env_defaults() "
        "above it, then to 4357 by cassini-9rx5.37/.34/.40's placement "
        "stamping and claim messages above it, then to 4446 by "
        "cassini-9rx5.43's slot reservation in _place_on_fleet() and run() "
        "and the reservation reap above it, then to 4461 by its review's "
        "hand-back on every exit short of a launch, then to 4465 by "
        "cassini-9rx5.45's pull marker written from reconcile() above it, "
        "and to 4713 by the merge of main into feature/fleet, then to 4811 by "
        "cassini-2i57.6's one host resolver (RunHost, resolve_run_host()) and "
        "the per-run preamble (PerRun, _per_run()) above it, then to 4812 by "
        "cassini-2i57.3's reservation in _place_on_fleet() catching the box's "
        "refusal and the script's failure as exceptions, then to 4820 by "
        "cassini-2i57.22's machine limit handed to run()'s launch and the "
        "unreserved warning naming it above it; on main to 3946 by "
        "cassini-ry7g.2 importing reap.py above it, then to 3953 by "
        "cassini-ry7g.2 handing run and test a mutator for launch.py above "
        "it; and to 4828 by the second merge of main into feature/fleet, "
        "then back to 4777 by cassini-2i57.10 moving the run-variable "
        "precedence into runenv.py and deleting _asking above it, "
        "then back to 4605 by cassini-2i57.11 moving placement's wait, "
        "stamping thread, ssh writer and slot hand-backs into "
        "fleet/placement.py above it, then to 4627 by cassini-2i57.35's "
        "_exported() banner row and runtime.chosen_host() reuse above it, "
        "then to 4631 by cassini-2i57.13's two-line created note above it, "
        "then to 4696 by cassini-2i57.30's reclaim-record reader, its exit "
        "mapping and test()'s two reclaim checks above it, then to 4713 by "
        "the reader's boot id check (the review of e5d68ae), "
        "then to 4722 by the run help and the primer describing fleet "
        "placement above it, then to 4806 by cassini-2i57.59's pinned "
        "run's limit (_pinned_on_fleet, _reserve_pinned, _refuse_pinned), "
        "its run help and primer lines and run()'s reservation above it, "
        "then to 4807 by cassini-2i57.62 handing run()'s launch its "
        "profile's idle timeout above it, then to 4872 by cassini-ud13's "
        "_forwarded()/_note_forwarded() secrets-file readers, the run help and "
        "primer lines naming the file, and test()'s and run()'s reads of it "
        "above it, then to 4896 by its review's no-locals traceback setting, "
        "the not-forwarded and ignored-lines notes in _forwarded() and run()'s "
        "read moved onto the launch path above it, then to 5104 by "
        "cassini-vqdy's `cassini env` command, its reference text and the "
        "shared forwarded-name helpers above it, then to 5122 by "
        "cassini-2i57.58's own wall-clock stamp and probe lines for the fleet's "
        "waiting rendering above it, then to 5129 by that bead's fix commit "
        "naming the probed servers in the same rendering, above it by its own "
        "line-length split of the line below it, then to 5135 by "
        "cassini-2i57.67's own run-help line naming the probing cadence and "
        "the backoff wording of the wait's rendering above it -- same hit, "
        "not a new one."
    ),
    ("state.py", 288, "cassini-fudf"): (
        "Past tense -- describes what this read used to do before this same "
        "bead's fix (drop a slice's compose containers), not a current gap. "
        "Line number shifted from 286 by cassini-d7tx's deletion of the "
        "_Client Protocol (zero references anywhere) above it, then to 283 "
        "by cassini-mbsr's addition of the labels-sourced role-filter "
        "constants above it, then back to 286 by cassini-5lzl's own "
        "BANNER_TAIL_LINES comment rewrite above it, then to 340 by "
        "cassini-12bx's (wid, kind) pool re-key and its _kinds_agree helper "
        "above it, then to 451 by cassini-98i4's own _supervisor_finish/"
        "_could_own/_superseded_by helpers above it, then to 455 by "
        "cassini-ry7g.1's _OBSERVER construction above it, then to 507 by "
        "cassini-ry7g.3 removing it, then to 510 by cassini-ry7g.2's imports "
        "for the reads that left lifecycle.py, then to 511 by its enum import "
        "for SupervisorCount, then BACK to 288 by cassini-ry7g.6 moving the "
        "poll's script above it into cassini/daemon.py -- same hit, not a new "
        "one."
    ),
    ("state.py", 498, "cassini-ou2"): (
        "Past tense -- describes the pipeline's shape before this bead's "
        "landed refactor moved a listing into a variable, not a current gap. "
        "Line number shifted from 422 by cassini-d7tx's deletion of the "
        "_Client Protocol above it, then to 419 by cassini-mbsr's addition "
        "of the labels-sourced role-filter constants above it, then back to "
        "422 by cassini-5lzl's own BANNER_TAIL_LINES comment rewrite above "
        "it, then to 505 by cassini-12bx's (wid, kind) pool re-key and its "
        "_kinds_agree helper above it, then to 660 by cassini-98i4's own "
        "lifetime-overlap helpers above it, then to 664 by cassini-ry7g.1's "
        "_OBSERVER construction above it, then to 716 by cassini-ry7g.3 "
        "removing it, then to 719 by cassini-ry7g.2's imports for the reads "
        "that left lifecycle.py, then to 720 by its enum import for "
        "SupervisorCount, then BACK to 498 by cassini-ry7g.6 moving the "
        "poll's script above it into cassini/daemon.py -- same hit, not a new "
        "one."
    ),
    ("capture.py", 823, "cassini-0sy"): (
        "Past tense -- describes this fixture's shape before this bead's "
        "landed fix gave the daemon container a real label. Line number "
        "shifted from 817 by cassini-ry7g.6's functools import, then to 819 "
        "by cassini-ry7g.2's launch.py import, then to 823 by cassini-rmo4.2's "
        "comment on Res.stale_label above it -- same hit, not a new one."
    ),
    ("test_guards_silent_report_drop.py", 29, "cassini-zho8"): (
        "Past tense -- the very next clause in the same comment says the "
        "bead already landed and the exception handler it named is gone."
    ),
    ("test_import_boundaries.py", 112, "cassini-03k.1.9"): (
        "Past tense -- describes this ALLOWLIST entry's own history (three "
        "local git calls this bead moved out of main.py), not a live "
        "exemption still being waited on. Line number shifted from 53 by "
        "cassini-ry7g.4 moving the docker-py boundary out of that file and "
        "into ruff, from 76 by cassini-2i57.16 adding the fcntl and tempfile "
        "boundaries to the map below it, and from 101 by cassini-2i57.18 "
        "shrinking tempfile's set when fsutil.write_atomically became the "
        "one atomic write -- same hit, not a new one."
    ),
    ("worlds.py", 374, "cassini-fudf"): (
        "Past tense -- describes a fixed fixture bug, same bead as main.py's entry above. Line number "
        "shifted from 380 by cassini-rmo4.2's comments on the worlds' stale labels above it."
    ),
    ("worlds.py", 416, "cassini-fudf"): (
        "Past tense, identical shape to the entry immediately above (same fixed fixture bug, second "
        "occurrence). Line number shifted from 422 by the same cassini-rmo4.2 comments."
    ),
    ("test_workload_target.py", 268, "cassini-03k.3.7"): (
        "A genuinely confusing pre-existing docstring (claims a bash script "
        "will eventually be able to import a Python module once two beads "
        "land, which structurally can never happen) -- a real instance of "
        "this guard's own disease, but a SEPARATE one from the four "
        "cassini-31g8 landed fixing (lifecycle.py/model.py/runtime.py/"
        "main.py). Left for a follow-up rather than fixed here, out of this "
        "task's scope. Line number shifted from 246 by cassini-i388's "
        "addition of test_the_address_follows_remote_test_host above it in "
        "the same class, then from 267 by cassini-2i57.2's package_scan "
        "import at the top of the file -- same hit, not a new one."
    ),
    ("top.py", 200, "cassini-d7tx"): (
        "Past tense -- the docstring narrates a completed deletion (this "
        "bead removed build_table's own copy of the host.cores==0 sentinel "
        "comparison as dead-by-routing code), not a gap still open. True "
        "forever, not temporary. Line number shifted from 110 to 148 by "
        "cassini-akxs's own MAX_CONTAINERS_PER_CORE block and the rewritten "
        "capacity_error() docstring above it, then to 225 by cassini-tjzo's "
        "own module-docstring paragraph, _UNMANAGED_PROBE and "
        "UnmanagedContainer above it -- same hit, not a new one."
    ),
    ("test_fleet_secrets_on_first_use.py", 21, "cassini-2i57.34"): (
        "Past tense -- an SSM outage used to stop fleet status, kill and "
        "the cron reconcile at the identity key; the held-key fallback this "
        "bead landed replaced that, and the sentence's next clause "
        "describes the current behaviour. Landed at this line."
    ),
    ("test_guards_fleet_identity_held_key.py", 3, "cassini-2i57.34"): (
        "Past tense -- the module docstring narrates the same pre-fix "
        "exits as test_fleet_secrets_on_first_use's entry above (ssm: key "
        "unreadable, exit 2, the RAM key unused); the held-key read this "
        "bead landed is what the docstring then describes as current. "
        "Landed at this line."
    ),
    ("test_guards_fleet_secret_first_use.py", 3, "cassini-2i57.31"): (
        "Past tense -- fleet/context.py's build() used to read every ssm: "
        "secret of every pool at command start; the first-use reads this "
        "bead landed replaced that, and the docstring's next sentences "
        "describe the current behaviour. Landed at this line."
    ),
    ("test_guards_locality_is_asked_of_on_host.py", 102, "cassini-2i57.43"): (
        "Past tense -- run_remote was a function that asked no host "
        "question until this bead made it ask on_host() of every machine; "
        "the sentence after the colon states the current behaviour, and "
        "cassini-2i57.48 moved this line down when the results.py rows "
        "left the list below it. Landed at this line."
    ),
    ("test_guards_no_zero_fallback_for_unparseable_field.py", 28, "cassini-2i57.4"): (
        "Past tense -- the fleet's int-or-0 image-id sorts were the "
        "zero-fallback shape this guard exists to end until this bead gave "
        "the order one owner, policy.newest_key, which the sentence names "
        "as what replaced them. Landed at this line."
    ),
    ("test_guards_one_package_scan.py", 6, "cassini-2i57.17"): (
        "Past tense -- the box-mirror deletion scan stayed green over the "
        "builder rm -f lines until this bead moved them into a packaged "
        "resource and switched the scan, which is what the rest of the "
        "docstring describes. Landed at this line."
    ),
}


def test_no_bead_pinned_docstring_names_a_closed_bead_as_still_temporary():
    if not ISSUES_JSONL.exists():
        pytest.skip(
            f"{ISSUES_JSONL} does not exist -- this guard needs a live bd export to check "
            "bead status against, which a fresh clone or CI checkout will not have. Run any "
            "`bd` command in this checkout first (it self-heals the export), or skip "
            "knowingly: this check did NOT run, it did not silently pass."
        )
    offenders = _offenders(_all_hits(), _bead_statuses(), ALLOWLIST)
    assert offenders == [], (
        "the following docstrings/comments pin a temporary claim to a bead that has "
        "since closed, and were not in ALLOWLIST as reviewed history:\n"
        + "\n".join(f"  {h.relpath}:{h.lineno} ({h.form!r} -> {h.bead}, closed)" for h in offenders)
        + "\nEither rewrite the prose to describe the current code, or add a reviewed "
        "ALLOWLIST entry here if this is honest past-tense history."
    )


def test_the_allowlist_only_shrinks():
    """A stale entry -- one naming a (file, line, bead) this scan no longer
    finds -- means the prose moved or changed; the entry must be removed
    rather than silently kept around meaning nothing, the same ratchet
    test_guards_bounded_docker_wait.py's own allowlist test enforces."""
    found = {(h.relpath, h.lineno, h.bead) for h in _all_hits()}
    for entry in ALLOWLIST:
        assert entry in found, (
            f"{entry} is allowlisted here but no longer matches -- the docstring moved, "
            "changed, or was fixed. Remove the stale entry."
        )


class TestTheGuardWouldCatchANewStaleInstance:
    """Meta-tests, positive and negative -- this guard's own equivalent of
    test_guards_bounded_docker_wait.py's TestTheGuardWouldCatchANewUnboundedCall."""

    def test_positive_until_form_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text('"""unguarded here until cassini-doesnotexist999, so beware."""\n')
        hits = _hits_in(probe)
        assert hits == [Hit("probe.py", 1, "until", "cassini-doesnotexist999")]

    def test_positive_deferred_to_form_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text('"""this gap is deferred to cassini-doesnotexist999 for now."""\n')
        hits = _hits_in(probe)
        assert hits == [Hit("probe.py", 1, "deferred to", "cassini-doesnotexist999")]

    def test_positive_not_yet_form_paired_with_a_bead_is_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text('"""What is deliberately NOT here yet: see cassini-doesnotexist999."""\n')
        hits = _hits_in(probe)
        assert hits == [Hit("probe.py", 1, "NOT here yet", "cassini-doesnotexist999")]

    def test_positive_a_hit_in_the_fleet_is_caught(self, tmp_path):
        """The package scan reads subpackages (cassini-2i57.2), and names a
        fleet module by its path inside the package."""
        root = plant(tmp_path, {"fleet/probe.py": '"""unguarded here until cassini-doesnotexist999."""\n'})

        assert _package_hits(root) == [Hit("fleet/probe.py", 1, "until", "cassini-doesnotexist999")]

    def test_negative_not_yet_form_with_no_nearby_bead_is_not_caught(self, tmp_path):
        probe = tmp_path / "probe.py"
        probe.write_text('"""What is deliberately NOT here yet: plain prose, no ticket."""\n')
        assert _hits_in(probe) == []

    def test_positive_a_hit_naming_a_closed_bead_is_an_offender(self):
        hit = Hit("probe.py", 1, "until", "cassini-fake-closed")
        offenders = _offenders([hit], {"cassini-fake-closed": "closed"}, allowlist={})
        assert offenders == [hit]

    def test_negative_a_hit_naming_an_open_bead_is_never_an_offender(self):
        hit = Hit("probe.py", 1, "until", "cassini-fake-open")
        offenders = _offenders([hit], {"cassini-fake-open": "open"}, allowlist={})
        assert offenders == []

    def test_negative_an_allowlisted_hit_is_never_an_offender(self):
        hit = Hit("probe.py", 1, "until", "cassini-fake-closed")
        offenders = _offenders(
            [hit],
            {"cassini-fake-closed": "closed"},
            allowlist={("probe.py", 1, "cassini-fake-closed"): "reviewed history"},
        )
        assert offenders == []
