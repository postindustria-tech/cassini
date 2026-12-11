"""A finished run's artifacts — files answering about the PAST.

The second of §2's two legitimate file consumers. Docker answers every question
about NOW; files answer only the PAST and the INPUT. A completed run's
test-results/ is the PAST: it outlives the containers that produced it, so a
file is the only thing left to read.

What is deliberately NOT here: `sa-run.meta`, `.sa-run.exit`, `.sa-run.sh`.
Those are file reads too, and they sit next to this code, but they answer "what
is happening right now" — `reconcile()` reads run_meta unconditionally, before
it branches on state, so on a live run it reports a running run's identity from
a file that can be arbitrarily stale. Housing them here would give that
staleness a respectable address inside the module meant to be the honest one.
They stay in main.py, visibly awkward, until state.py answers them from Docker
(cassini-03k.3.1).

`_latest_stamp_dir_unchecked`'s own DAY-major ordering bug (comparing the
regex groups of `innet_DDMMYY_HHMM` as captured, rather than reordered into
YY-MM-DD) was fixed on its own ticket, cassini-03k.9, with its own regression
tests covering the month and year boundaries -- see that function's docstring.
That fix is orthogonal to cassini-a0ah below: cassini-03k.9 was about getting
"the newest of these directories" right when ordering IS the question being
asked; cassini-a0ah is about `executed_total()` having asked that question
(of a SHARED, multi-writer directory) at all, when the only question it may
ever ask is "what did THIS run's own before/after diff name as its own" --
`_latest_stamp_dir_unchecked` itself stays exactly as it was, still private,
still exercised directly by its own tests; only `executed_total()`'s
relationship to it (and to its now-removed wrapper `_suite_totals_unchecked`)
changed.

Checked against Allure and CTRF (both proposed as replacements by an external
audit): both are pytest plugins that write their OWN schema at test-execution
time, not post-hoc readers of a results directory pulled back over rsync — and
neither has any notion of manifest-relative staleness, `.tox`'s persistent
bind mount serving up a stale report, or `failed` vs `error` (pytest-json-report
omits zero-count keys, so an all-error suite carries no `failed` key at all —
the actual cause of a 2086-error run once reading clean). Adopting either would
add a dependency and leave every line of this module's actual logic exactly as
hand-rolled as it is today.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import NamedTuple

from cassini import manifest, runtime, sync
from cassini.ui import WARN, note


class PullResult(NamedTuple):
    """What a report pull actually brought back, split by KIND.

    A single "did anything arrive" boolean cannot serve both callers of this
    function, and cassini-fiut is what that costs. The warning wants "did
    anything at all come back", for which a manifest arriving is YES: a run that
    provisioned badly writes its record and no reports, and telling the reader
    nothing came back would be false. The suite table wants "are the local
    test-results THIS run's", for which a manifest arriving is NO.

    Those are opposite answers to the same bit, so the bit was wrong. Splitting
    them is the same move cassini-n782 made for the poll: a value type that
    carries each fact separately, so a caller cannot silently get the other
    one's answer.

    NOT a bool, deliberately. This is always truthy, so any surviving
    `if pull_reports(...)` reads as "something arrived" unconditionally --
    which is why every call site is updated in the same change rather than
    left to fail quietly later.
    """

    reports: bool
    """test-results/, coverage.json or htmlcov/ landed, by sync.rsync_pull()'s
    own rc/itemize/exists signal. DIAGNOSTIC WORDING ONLY, as of cassini-8aob
    (attribute()/attributed_results() are what decide whether the suite table
    prints, from the manifest's own results_dirs, never from this bit) --
    kept for the "reports: nothing was pulled..." warning's phrasing, since a
    caller still benefits from knowing whether rsync itself reported moving
    bytes, distinct from whether what it moved can be PROVEN to be this run's
    own."""

    manifest: bool
    """The run's own record landed. It carries the exit code and the executed
    count, so a provisioning failure is diagnosable from it with no reports at
    all -- which is exactly why its arrival must not be read as reports. Also
    diagnostic wording only, same as `reports` above -- attribute() re-reads
    and re-verifies the local manifest copy itself rather than trusting this
    bit."""

    slice_report: str | None = None
    """Where on the CLIENT this run's junit report landed, or None -- the file
    a `cassini test` slice grades itself through (cassini-c5h1).

    A PATH and not a bool, because the caller's whole reason for wanting it is
    to tell a human where their artifact is. Deliberately NOT folded into
    `reports` above: that bit means the full-run family (test-results/,
    coverage.json, htmlcov/) arrived, and a slice writes none of those by
    construction -- OR-ing this in would silence reconcile()'s own `reports:
    none expected -- this record is a test slice` line (cassini-ihks) for
    exactly the records it was written for.

    Defaulted, so every existing PullResult(...) call site keeps working
    unchanged -- the same additive discipline manifest.py's own fields follow."""

    test_results: bool = False
    """The test-results/ leg on its own: True only when that one rsync exited
    0, which, since sync.rsync_pull() publishes a transfer only on a zero
    exit, means the whole box-side test-results/ arrived in THIS pull
    (cassini-9rx5.45). `reports` above ORs it with coverage and htmlcov, so it
    cannot say this. Whether the run's own result directories are local
    proves nothing by itself: an earlier status of the live run can have
    landed part of one."""


def pull_reports(
    dest: str,
    root: str,
    *,
    slice_report: str | None = None,
    wid: str | None = None,
    local_source: bool = False,
    manifest_name: str = manifest.MANIFEST_NAME,
) -> PullResult:
    """Pull test-results/coverage/htmlcov from the box — idempotent, safe to
    call any number of times (plain incremental rsync, nothing stateful).
    Mirrors sync_tree's local/remote rsync branch.

    `slice_report` is the BASENAME of one extra file to fetch beside them --
    `lifecycle.slice_report_name(run_id)`, the junit XML a `cassini test` slice
    writes into its workdir and is graded by. It is passed in rather than
    derived here so this module keeps no dependency on lifecycle (results.py is
    below it in the import graph, and reconcile() is the caller that already
    holds both the run identity and the record saying this is a slice at all).
    None -- a full run -- reaches for nothing extra.

    `local_source` reads a completed fleet archive on this filesystem,
    without asking the historical run host or its daemon. `manifest_name`
    may name a displaced run's record; it still lands as manifest.json so
    the usual exact-run attribution verifies it.

    `wid` names the worktree this pull is for, and is used for ONE thing: the
    vanish-witness ledger (cassini-4mjo) kept outside the worktree, which
    records what was under the local `test-results/` either side of this pull
    and says so loudly when something it saw last time is gone. Optional, and
    a no-op without it, because it is a diagnostic rather than part of this
    function's contract -- no leg of the pull below behaves differently
    either way.

    Guards against dest == root: the box-side run dir is itself a real git
    repo (the full-run payload does `git init` there for structural guards),
    so `repo_root()` resolves to THE SAME PATH as `dest` if `status`/`fetch`
    is ever invoked with cwd already inside it (e.g. root/Hermes poking at
    the run dir directly). Without this guard, a self-referential local
    rsync silently re-touches test-results/ under whatever identity ran the
    fetch — confirmed live (salesagent, Aug 2026): a root-run `cassini status`
    from inside the run dir re-created test-results/ as root:root, which
    then blocked the run's OWN identity (sacirunner) from writing into it
    on the NEXT `cassini run` ("mkdir: Permission denied"), while the stale
    .sa-run.exit/test-results from the run before THAT kept getting
    re-served as if it were the new run's result -- a false-green vector.

    A copy into itself needs `dest` on this machine: `runtime.on_host(host())`,
    the question the pull's own rsync asks (cassini-2i57.48). On the workload
    host, a run placed on another machine has `dest` there, so the same path
    here is a different directory, and the pull copies from that machine.
    """
    if (local_source or runtime.on_host(runtime.host())) and os.path.realpath(dest) == os.path.realpath(root):
        note(f"skipping report pull: cwd is already the run dir ({dest}) — nothing to copy into itself", WARN)
        # Both true: the reports are already where the caller wants them, which
        # is the opposite of "nothing arrived" and must not be reported as it.
        return PullResult(reports=True, manifest=True)
    # BEFORE the pull: what is there now, against what was there last time
    # this worktree was fetched. Anything witnessed then and absent now went
    # in between, and this is the only moment either fact is still available
    # (cassini-4mjo).
    witness_local_results(root, wid)

    # An archive is on this machine, irrespective of the recorded run host.
    # Keep ordinary pulls' call shape for callers supplying a transport seam.
    def pull(source: str, target: str) -> bool:
        if local_source:
            return sync.rsync_pull(source, target, local_source=True)
        return sync.rsync_pull(source, target)

    reports = False
    test_results = False
    for rel in ("test-results/", "coverage.json", "htmlcov/"):
        arrived = pull(f"{dest}/{rel}", os.path.join(root, rel))
        reports |= arrived
        if rel == "test-results/":
            test_results = arrived
    # manifest.json rides here too, and used to land at `root` itself — a
    # sibling of test-results/, mirroring exactly where supervisor.py's
    # manifest.write(workdir, ...) puts it on the BOX side. On the box side
    # that `root`/`workdir` is a scratch run directory nobody's git status
    # ever sees. LOCALLY it is `repo.repo_root()` — the actual worktree
    # being measured — so that same sibling-of-test-results placement landed
    # an untracked manifest.json in the root every `git status` of every
    # worktree shows after every run (cassini-qnur). Pulled into
    # `test-results/` instead: the one local destination this function
    # already writes into that a target repo's OWN .gitignore is likely to
    # already exclude by name, unlike a cassini-invented top-level filename
    # no such .gitignore anticipates. `_manifest_dir()` below is the read
    # side's other half of this move.
    os.makedirs(_manifest_dir(root), exist_ok=True)
    # Reported SEPARATELY, not OR-ed into the reports flag. Folding it in is
    # what let cassini-fiut survive its own fix: a provisioning failure lands a
    # manifest and no reports, the combined flag read "something arrived", and
    # the caller went on to read the worktree's stale local test-results/ as if
    # they were this run's.
    landed = pull(f"{dest}/{manifest_name}", manifest.path_for(_manifest_dir(root)))
    # cassini-c5h1. Into `test-results/` beside the pulled manifest, for
    # cassini-qnur's reason (an invented top-level filename lands in every
    # `git status` of every worktree; `test-results/` is the one local
    # directory a target repo's own .gitignore is likely to already exclude by
    # name) -- and keeping the box-side basename, which is already keyed on
    # run_id (cassini-ksd2), so sequential slices of one worktree cannot
    # overwrite each other's copies here any more than they can there.
    landed_slice_report: str | None = None
    if slice_report:
        local_slice_report = os.path.join(_manifest_dir(root), slice_report)
        if pull(f"{dest}/{slice_report}", local_slice_report):
            landed_slice_report = local_slice_report
    # AFTER the pull: whatever arrived is part of the new baseline, so the
    # next fetch's diff is against what this one actually left behind.
    witness_local_results(root, wid)
    return PullResult(reports=reports, manifest=landed, slice_report=landed_slice_report, test_results=test_results)


def _manifest_dir(root: str) -> str:
    """Where a LOCAL, pulled copy of manifest.json lives — inside
    test-results/, not at `root` itself (cassini-qnur). This is deliberately
    NOT the same directory manifest.write() uses on the box side
    (supervisor.py writes to `workdir`, sibling of `workdir/test-results/`):
    that directory is a disposable run dir nothing tracks, while `root` here
    is the actual worktree being measured. attribute() is the only production
    caller of manifest.read_verified() (main.py:reconcile() is its only
    caller in turn, always with `root = repo.repo_root()`), so nothing else
    needs to agree with this location.
    """
    return os.path.join(root, "test-results")


# The "innet_" prefix is OPTIONAL (cassini-da5): run_all_tests.sh (the full
# in-network runner) builds `test-results/innet_DDMMYY_HHMM/`, but
# run_all_tests_host.sh's `quick` mode builds the SAME DDMMYY_HHMM stamp with
# no prefix at all — a genuinely different script, not a typo to normalise
# away. Before this, quick mode's own results directory was invisible to
# latest_stamp_dir() entirely, and status silently fell back to whatever
# OLDER innet_-prefixed directory happened to exist, reporting real, current
# totals as a stale report from an unrelated earlier run.
#
# fullmatch, not search/match (both callers below use it): run_all_tests.sh's
# own dirname IS exactly this stamp, nothing appended — a loose search could
# match a longer, unrelated name that merely CONTAINS a 6_4-digit substring.
STAMP_RE = re.compile(r"(?:innet_)?(\d{2})(\d{2})(\d{2})_(\d{2})(\d{2})")


def stamp_time(path: str) -> datetime | None:
    """When a `test-results/(innet_)DDMMYY_HHMM/` directory was created, from
    its NAME. None when the name does not carry one.

    The name, not mtime, for the reason latest_stamp_dir gives at length: mtime
    lies here, and it has been observed picking a stale empty directory over the
    real results beside it.

    DAY FIRST — run_all_tests.sh builds `date +%d%m%y_%H%M` because that reads
    well in a listing. Reading it as YYMMDD is how a year-old result set once
    got served as the newest (cassini-03k.9), so the order is spelled out here
    rather than left to whoever next writes a comparison.
    """
    m = STAMP_RE.fullmatch(os.path.basename(path))
    if not m:
        return None
    dd, mm, yy, hh, mi = (int(g) for g in m.groups())
    try:
        return datetime(2000 + yy, mm, dd, hh, mi, tzinfo=timezone.utc)
    except ValueError:
        return None


def ledger_dir() -> str:
    """`$XDG_CACHE_HOME/cassini/results-ledger`, or `~/.cache/cassini/...` —
    the same convention `srccache._default_cache_dir()`, `sync._box_stamp_
    path()`, `slots.orchestrator_lock_base()` and `launchstamp.stamp_dir()`
    already spell out for a fact that belongs to THIS machine rather than to
    the box.

    Deliberately NOT inside the worktree being witnessed. A cassini-owned
    bookkeeping file in a target repo's own root shows up as an untracked
    entry in every `git status` that repo's owner ever runs, forever
    (cassini-qnur, which moved the pulled manifest into `test-results/` for
    exactly this reason) — and a witness to `test-results/` disappearing
    cannot live inside `test-results/` either, since it would disappear with
    the thing it is meant to outlive.
    """
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "cassini", "results-ledger")


def _ledger_path(wid: str) -> str:
    # `os.path.basename`, like launchstamp._path(): every read-side command
    # takes an id from the CALLER, and a cache write is not the place to rely
    # on it being the `prefix + 8 hex chars` shape main.worktree_id() mints.
    return os.path.join(ledger_dir(), f"{os.path.basename(wid)}.json")


# How many tombstoned disappearances one wid's ledger keeps. A bound, not a
# policy: the ledger's job is to catch the NEXT vanish, and an unbounded list
# of every one that ever happened would eventually be the only thing in it.
_LEDGER_TOMBSTONE_LIMIT = 100


def witnessed_results_dirs(wid: str) -> set[str]:
    """The stamp-directory names this machine last saw under `wid`'s own local
    `test-results/`, per the ledger. Empty when there is no ledger yet, or
    none that can be read — the read side of `witness_local_results()` below.
    """
    return set(_seen_names(_read_ledger(_ledger_path(wid))))


def _read_ledger(path: str) -> dict:
    try:
        with open(path) as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _seen_names(ledger: dict) -> dict[str, str]:
    """`name -> when it was last witnessed present`, defensively coerced. A
    ledger that does not parse into that shape reads as "nothing witnessed",
    never as "everything vanished": this file is written by a best-effort
    diagnostic, and a garbled one must not manufacture an incident."""
    seen = ledger.get("seen")
    if not isinstance(seen, dict):
        return {}
    return {str(k): str(v) for k, v in seen.items()}


def _write_ledger(path: str, payload: dict) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # Written aside and renamed, so a concurrent reader sees the previous
    # witness or this one, never half of either. PID in the temp name because
    # a slice and a full run of one worktree share a wid (cassini-zn0) and can
    # therefore be fetched at the same time.
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w") as fh:
        json.dump(payload, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


def _stamp_dirs_present(tr: str) -> set[str]:
    """The result-directory names actually on disk under `tr` right now.

    Scoped to `STAMP_RE` rather than "every subdirectory": those are the
    entries this ledger is a witness to, and a cassini temp directory caught
    mid-pull is not a run's results going missing.

    A MISSING `tr` is a real observation of nothing — it is precisely the
    shape the reported incident left behind (the whole `test-results/` node
    removed, recreated by the next pull's own rename-land) and must be seen
    as such. Any other OSError is NOT: it propagates to the best-effort
    boundary in `witness_local_results()`, which leaves the ledger untouched,
    because a directory this process could not read must never be reported as
    a directory whose contents are gone.
    """
    try:
        names = os.listdir(tr)
    except FileNotFoundError:
        return set()
    return {n for n in names if STAMP_RE.fullmatch(n) and os.path.isdir(os.path.join(tr, n))}


def witness_local_results(root: str, wid: str | None) -> None:
    """Compare `root/test-results/` against what was last seen there for
    `wid`, say so loudly if anything previously witnessed is now gone, and
    record the current state as the new baseline (cassini-4mjo).

    The incident this exists for: 41 `innet_*` directories under one
    worktree's `test-results/`, then exactly one — the freshly pulled one —
    half an hour and two fetches later, the baseline a whole epic's membership
    diff had been measured against among the casualties. Filesystem birth
    times on two machines later showed the entire `test-results/` node had
    been removed and recreated by something outside cassini's own code. Every
    fact needed to bound that — what was there, when it was last seen, when it
    stopped being there — existed only in the past by the time anyone looked.
    This writes them down as they pass.

    A NO-OP without a `wid`: the ledger is keyed per worktree, and a caller
    that does not identify one has nothing to file its observation under.

    BEST-EFFORT throughout, and in the direction that matters: this is a
    diagnostic bolted to the side of the pull, and a diagnostic that can fail
    a real fetch would be a worse defect than the one it was added to catch.
    Every failure is reported and swallowed, the same contract
    `manifest._preserve_displaced()` makes.
    """
    if not wid:
        return
    try:
        _witness_local_results(root, wid)
    except Exception as exc:  # noqa: BLE001 -- see this function's own contract
        note(f"could not update the local test-results witness ledger for {wid}: {exc}", WARN)


def _witness_local_results(root: str, wid: str) -> None:
    path = _ledger_path(wid)
    tr = _manifest_dir(root)
    present = _stamp_dirs_present(tr)
    ledger = _read_ledger(path)
    now = datetime.now(timezone.utc).isoformat()
    # Scoped to the SAME worktree the ledger was written for. A wid pointed at
    # a different checkout is a new baseline, not 41 disappearances: the names
    # under some other root were never a claim about this one.
    here = os.path.realpath(root)
    seen = _seen_names(ledger) if ledger.get("root") == here else {}
    gone = {name: when for name, when in seen.items() if name not in present}
    if gone:
        detail = ", ".join(f"{name} (last seen {when})" for name, when in sorted(gone.items()))
        note(
            f"{len(gone)} test-results/ director{'y' if len(gone) == 1 else 'ies'} previously "
            f"witnessed under {tr} {'has' if len(gone) == 1 else 'have'} VANISHED: {detail}; it is "
            f"now {now}. A pull only ever adds, and cassini's own cleanup is scoped to the "
            f"directories a run's manifest names — so these went in that window to something else. "
            f"Witness ledger: {path}",
            WARN,
        )
    tombstones = [t for t in ledger.get("vanished", []) if isinstance(t, dict)]
    tombstones.extend({"name": n, "last_seen_at": w, "noticed_at": now} for n, w in sorted(gone.items()))
    _write_ledger(
        path,
        {
            "wid": wid,
            "root": here,
            "witnessed_at": now,
            # LAST-witnessed, refreshed on every pass: it is what makes the
            # window reported above the tight one ("between the previous pull
            # and this one") rather than "some time since this directory first
            # appeared".
            "seen": {name: now for name in sorted(present)},
            # Tombstoned, so one loss is reported once. The next pull's diff
            # runs against `seen` above, which no longer names them.
            "vanished": tombstones[-_LEDGER_TOMBSTONE_LIMIT:],
        },
    )


def executed_total(root: str, own_dirs: Sequence[str]) -> int | None:
    """How many tests a run actually executed, or None when that is unknown.

    Tri-state on purpose, and the None is the load-bearing half. "This run
    executed nothing" and "I cannot read what this run executed" both arrive as
    no numbers, and only the first says anything about the run. Returning 0 for
    both would mark every run whose reports went missing as having executed
    nothing, which is the same absence-read-as-evidence defect cassini-n782
    closed at the poll boundary.

    `own_dirs` MUST be this run's own before/after snapshot diff of
    `root`'s test-results/ -- the same tuple supervisor.run() already
    computes and records as manifest.results_dirs (cassini-8aob) -- never a
    guess at "whichever directory in the shared root sorts newest". `root`
    is the box-side scratch directory reused by every run of one worktree
    (worktree_id() is deterministic, so a slot's workdir persists across
    runs), which is exactly why this function's own PREVIOUS implementation
    -- reading "the latest stamp directory" with no notion of which run
    produced it -- could, and did, read a PRIOR run's leftover directory and
    report ITS total as this run's own when this run's own command wrote
    nothing new (cassini-a0ah). Reads ONLY the directories `own_dirs`
    names, mirroring attributed_results()'s contract exactly, so there is no
    reader left in this module that infers attribution from "whichever
    directory sorts last" -- the caller must already know, from its own
    before/after diff, which directories are its.

    An empty `own_dirs` -- a slice (which never writes a stamp directory of
    its own), or a genuine provisioning failure that produced no directory
    at all -- returns None: there is nothing of THIS run's own to total,
    which is a different, honest answer from zero.
    """
    if not own_dirs:
        return None
    tr = os.path.join(root, "test-results")
    totals: dict[str, dict[str, int]] = {}
    any_existed = False
    for name in own_dirs:
        path = os.path.join(tr, name)
        if not os.path.isdir(path):
            continue
        any_existed = True
        dir_totals, unreadable, _loaded = _read_suite_reports(path)
        if unreadable:
            note(
                f"{len(unreadable)} report(s) unreadable in {path} ({_unreadable_detail(unreadable)}) -- "
                "the totals above EXCLUDE them, this is not a complete count",
                WARN,
            )
        totals.update(dir_totals)
    if not any_existed or not totals:
        return None
    return sum(int(t.get("total", 0) or 0) for t in totals.values())


def _latest_stamp_dir_unchecked(root: str) -> str | None:
    """Most recent test-results/innet_DDMMYY_HHMM/ dir -- by the timestamp
    ENCODED IN THE NAME, not filesystem mtime. mtime lies here: an empty dir
    from a run that died in the first second (e.g. mkdir succeeded, nothing
    else did) can easily have a newer mtime than a real, fully-populated dir
    from a run that actually finished minutes later but whose last write
    landed earlier in wall-clock terms relative to when the directory entry
    itself was touched -- confirmed live (Aug 2026): mtime-based selection
    picked a stale empty directory over the real results sitting right next
    to it. The name's own DDMMYY_HHMM is the actual creation order, always.

    PRIVATE (cassini-8aob), and stays that way: "the most recent thing sitting
    in a shared directory" is exactly the INFERENCE this ticket exists to
    replace with a manifest's own statement of what it produced. It now has NO
    production caller at all inside this module -- executed_total() stopped
    being one (cassini-a0ah: that was itself an instance of the same
    unattributed-guess disease, alive at manifest-write time even though
    `root` there is a directory reused across every run of one worktree, not
    a single run's own). Kept, still private, for its OWN independently
    correct and independently tested behaviour (chronological stamp
    ordering, bare-vs-prefixed stamp recognition) in case a FUTURE caller
    that already holds real ownership information (e.g. choosing the
    freshest among a set of directories it already knows are all its own)
    needs it -- never as a way to answer "whose is this" on its own. Anything
    reading a shared worktree root must go through attributed_results(),
    which requires an already-identity-verified Manifest object and reads
    ONLY the directories it names, never "whichever one sorts last".
    """
    tr = os.path.join(root, "test-results")
    if not os.path.isdir(tr):
        return None
    subs = [d for d in os.listdir(tr) if os.path.isdir(os.path.join(tr, d))]
    if not subs:
        return None
    named = [(d, m.groups()) for d in subs if (m := STAMP_RE.fullmatch(d))]
    if named:
        # Reorder DD,MM,YY,HH,MM into chronological YY,MM,DD,HH,MM before
        # comparing. The regex captures the groups in the order they appear in
        # the NAME, which run_all_tests.sh:111 builds as `date +%d%m%y_%H%M` --
        # day first, because that is what reads well in a directory listing.
        # Comparing the tuple as captured therefore sorts by day, so a run from
        # the 31st of any month outranks one from the 1st of the next, and a
        # year-old result set can be served as the newest (cassini-03k.9).
        # Within a single month the two orders agree, which is why this survived.
        best = max(named, key=lambda t: (t[1][2], t[1][1], t[1][0], t[1][3], t[1][4]))[0]
        return os.path.join(tr, best)
    # Fallback for anything that doesn't match the naming convention.
    return max((os.path.join(tr, d) for d in subs), key=os.path.getmtime)


def _unreadable_detail(entries: Sequence[tuple[str, str]]) -> str:
    """`suite (reason)` for every unreadable report, for the WARN lines.

    One formatter, not three: executed_total(), attributed_results() and
    summarize() all report the same fact, and three separately-worded
    renderings of it are three chances for a reader to think they are looking
    at three different problems.
    """
    return "; ".join(f"{suite} ({reason})" for suite, reason in entries)


def _unreadable_reason(path: str, exc: BaseException) -> str:
    """Why one report could not be parsed, said in terms a reader can act on.

    cassini-y3dv: the reason is what separates "this suite produced garbage"
    from "this suite RAN, for ~28 minutes, and its results were destroyed
    while being written". `json.JSONDecodeError` carries the byte offset the
    decoder gave up at; when that offset has reached the end of the file, the
    decoder did not find bad syntax -- it ran out of file mid-token, which is
    a write that was cut short. Measured on run sa-8b2a9481's own
    `integration.json`: `Expecting ',' delimiter: line 163036 column 4192
    (char 7630884)` against a file of exactly 7,630,884 bytes.

    `Unterminated string starting at` is the same fact reported from the
    other end -- the scanner can only fail that way by reaching end of
    buffer -- but its `pos` points at where the string STARTED, so the
    offset test alone would miss it.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return str(exc)
    if isinstance(exc, json.JSONDecodeError):
        if size == 0:
            return "the file is empty (0 bytes) — nothing was ever written into it"
        if exc.pos >= size or exc.msg.startswith("Unterminated string"):
            return (
                f"truncated — the file ends mid-token at byte {exc.pos} of {size} "
                "(the suite ran; its results were lost at write time)"
            )
    return str(exc)


def _read_suite_reports(
    stamp: str,
) -> tuple[dict[str, dict[str, int]], list[tuple[str, str]], list[tuple[str, dict]]]:
    """Per-suite counts as DATA, the unreadable reports NAMED, and the raw
    parsed (suite, data) pairs, for every `*.json` directly under `stamp`.

    Reads `error` as well as `failed`, and they are NOT the same thing -- an
    error is the harness breaking, a failure is the code being wrong.
    pytest-json-report also OMITS zero-count keys, so both must be
    `.get(k, 0)`. Measured on run sa-602eec0b's own reports:

        bdd.json  {'passed': 1781, 'error': 2086, 'xfailed': 6021, 'skipped': 4}

    There is no `failed` key at all there; every one of its 2086 bad outcomes
    is an `error`. Reading only `failed` -- which is what the display does --
    makes that suite look clean (cassini-qay.23).

    ONE loop over the directory, not two: an earlier version of this refactor
    had attributed_results() re-list the same directory a second time to
    build its own `loaded` list, with its own `except Exception: continue` --
    a second, technically-harmless but SHAPE-identical instance of exactly
    the silent-drop disease tests/test_guards_silent_report_drop.py exists to
    ban (its own unreadable count lived one call away, not beside the
    `continue`, which is precisely the thing that guard cannot see). Folded
    into one read here instead, so both per-directory callers
    (executed_total() and attributed_results()) get totals AND raw data from
    one pass, and there is only ever one place a parse failure is counted.
    """
    out: dict[str, dict[str, int]] = {}
    loaded: list[tuple[str, dict]] = []
    # cassini-a7tb (cassini-n782 dedup row 34): a report that failed to parse
    # used to just `continue`, vanishing from `out` with nothing to show for
    # it -- an incomplete result set then rendered identically to a complete
    # one, the same "absence of evidence read as evidence of absence" disease
    # as the live-poll judgements this scan was written for, on post-run JSON
    # instead of a docker poll. Counted and reported below instead of dropped.
    #
    # cassini-y3dv: counting was not enough. A bare int said "one report
    # somewhere could not be read" while reconcile_gate(), which knows only
    # `totals`, reported the very same suite MISSING -- "no report for it
    # landed" -- and nothing connected the two lines, so a 7.6 MB report that
    # DID land read as a suite that never produced anything. The entries are
    # (suite, reason) pairs now, keyed by the same `fn[:-5]` the success path
    # uses, which is what lets that reconciliation name them.
    unreadable: list[tuple[str, str]] = []
    for fn in sorted(os.listdir(stamp)):
        if not fn.endswith(".json"):
            continue
        path = os.path.join(stamp, fn)
        try:
            data = json.load(open(path))
        except Exception as exc:
            unreadable.append((fn[:-5], _unreadable_reason(path, exc)))
            continue
        # Run provenance lives beside suite reports (for example SalesAgent's
        # meta.json). Identify its data shape, rather than reserving a suite
        # name: a real pytest report named meta must still be counted, and an
        # unreadable report must still be reported above.
        if (
            isinstance(data, dict)
            and {"schema", "run", "started_utc", "source"} <= data.keys()
            and "summary" not in data
            and "tests" not in data
        ):
            continue
        suite = fn[:-5]
        loaded.append((suite, data))
        s = data.get("summary", {}) or {}
        out[suite] = {
            "total": int(s.get("total", 0) or 0),
            "passed": int(s.get("passed", 0) or 0),
            "failed": int(s.get("failed", 0) or 0),
            "error": int(s.get("error", 0) or 0),
            "skipped": int(s.get("skipped", 0) or 0),
            # summarize()'s counts line reads this (cassini-qay.25) -- carried
            # here so that line has one source of these numbers, not two.
            "xfailed": int(s.get("xfailed", 0) or 0),
        }
    return out, unreadable, loaded


class Unattributable(NamedTuple):
    """Why a run's manifest cannot be used to attribute anything in `root`'s
    local test-results/ to it. Never a bare None or an empty dict: a caller
    (main.reconcile()) needs the REASON to print an honest message, not just
    a falsy value indistinguishable from "attribution succeeded, there was
    simply nothing there"."""

    reason: str


class AttributedResults(NamedTuple):
    """One identity-verified read of a run's own suite reports -- the ONLY
    value attributed_results() (below) can return besides Unattributable, and
    the ONLY value stack_unreachable_verdict()/summarize() accept as their
    source of suite data. There is no path from a bare path string to this
    type: obtaining one requires an already-identity-verified Manifest
    object, and everything inside it was read ONLY from the directories that
    Manifest itself named as its own (cassini-8aob)."""

    dirs: tuple[str, ...]
    """The manifest's own results_dirs, filtered to the ones that actually
    exist locally right now -- for `results -> ...` display and for
    stale_report_note()'s advisory timestamp check, never for re-deriving
    which directories belong to this run (that question is already answered:
    these are it)."""

    totals: dict[str, dict[str, int]]

    unreadable: tuple[tuple[str, str], ...]
    """(suite_name, reason) for every report that landed and could not be
    parsed -- NAMED, not counted (cassini-y3dv). The name is what
    reconcile_gate() below reconciles against the runner's own declaration to
    tell "a report landed unparseable" apart from "nothing landed at all";
    an anonymous count could not, so a truncated 7.6 MB report was reported
    as a suite that produced nothing. The reason distinguishes a truncated
    write (the suite RAN and its results were destroyed) from any other parse
    failure."""

    loaded: tuple[tuple[str, dict], ...]
    """(suite_name, parsed_json) for every readable report across every
    directory in `dirs` -- the raw data stack_unreachable_verdict()'s
    failure-message scan and summarize()'s failed-test list both need, read
    ONCE here rather than each re-opening the same files a second and third
    time (cassini-qay.25's lesson, generalised)."""


def attributed_results(m: manifest.Manifest, root: str) -> AttributedResults | Unattributable:
    """The ONE way to read a run's own suite reports out of `root`'s local
    test-results/ -- this is the structural fix cassini-8aob exists for, not
    a guard bolted beside the old readers. `m` must already be a Manifest
    whose identity a caller has PROVEN belongs to the run being reported on
    (manifest.read_verified()'s return value, never manifest.read_unchecked()'s)
    -- the signature takes a Manifest object, not a path, specifically so
    there is no way to call this function at all without first holding one.

    Reads ONLY the directories `m.results_dirs` names, by name, under
    `root/test-results/` -- never "whichever directory sorts newest" (the
    disease this closes: cassini-fiut/2y18/wico/bni4 each let a DIFFERENT
    proxy for that same guess through). A directory that exists locally but
    was never in `m.results_dirs` -- a concurrent local pytest run's own
    output (cassini-bni4), or an earlier run's leftover data (cassini-fiut)
    -- is invisible to this function by construction, not by a check that
    could be forgotten in some OTHER reader: there is no code left that
    walks `root/test-results/`'s own listing at all.

    Returns Unattributable, naming why, rather than an empty result, in three
    cases: `m.results_dirs` is empty (a manifest written before this field
    existed, a slice -- which never writes a stamp directory -- or a genuine
    provisioning failure that produced no directory at all; all three are
    real "nothing of mine to attribute" answers, not a defect in THIS read),
    none of the named directories exist locally (the manifest states what
    the run produced on the box, but nothing of that arrived here at all --
    the actual arrival question cassini-8aob's design makes this function
    answer directly, rather than by trusting sync.rsync_pull()'s own rc/
    itemize/exists signals, which are diagnostics only from here on), or
    every named directory that DOES exist locally holds zero suite reports
    (cassini-7hx4).

    That third case is a distinct disease from the second: a directory can be
    genuinely, verifiably this run's own -- supervisor.run()'s before/after
    snapshot diff named it, so it is not a guess -- and still hold nothing,
    because run_all_tests.sh creates the stamp directory before the first
    suite writes into it, and a run killed (or that died) in that window
    leaves a real, empty directory behind. rsync's own archive mode mirrors
    that empty directory exactly as faithfully as a full one, so pulling it
    is not a defect either -- but treating an empty directory as attributed
    is: it would sail through as a real `AttributedResults` with empty
    totals, get displayed via `results -> ` alongside a "no suite reports
    were pulled" cause line that contradicts it, and -- because its stamp
    name sorts newest -- shadow a real, populated results directory one run
    back for any reader (human or automated, per this repo's own convention
    of reviewing the newest test-results/ instead of re-running) who resolves
    "the latest results directory" without going through this function.
    Filtered out here instead, and removed from disk rather than left behind
    as a hollow, falsely-newest artifact: an empty directory serves no reader
    of `root/test-results/`, cassini's own or any other tool's.
    """
    if not m.results_dirs:
        return Unattributable(
            "the run's manifest does not name any result directories of its own "
            "(no test-results/ directory this run produced -- a provisioning "
            "failure before any suite wrote a report, a slice, or a manifest "
            "written before this field existed) -- local test-results/ cannot be "
            "attributed to this run"
        )
    tr = os.path.join(root, "test-results")
    candidates = [(name, os.path.join(tr, name)) for name in m.results_dirs]
    existing = [(name, path) for name, path in candidates if os.path.isdir(path)]
    if not existing:
        named = ", ".join(m.results_dirs)
        return Unattributable(
            f"the run's manifest names its own result director{'y' if len(candidates) == 1 else 'ies'} "
            f"({named}) but none of {'it' if len(candidates) == 1 else 'them'} exist locally -- nothing "
            "arrived here to attribute to this run"
        )

    # Zero `.json` files -- readable or not -- is the "genuinely produced
    # nothing" predicate. Checked before `_read_suite_reports()` below, which
    # would otherwise fold a truly-empty directory's silence into the SAME
    # `totals`/`loaded` a directory holding real (if corrupt) reports
    # contributes to, losing the distinction between "nothing landed" and
    # "something landed but failed to parse" that the `unreadable` counter
    # exists to preserve.
    reporting = [(name, path) for name, path in existing if any(fn.endswith(".json") for fn in os.listdir(path))]
    empty = [(name, path) for name, path in existing if (name, path) not in reporting]
    # TWO judgements, and cassini-4mjo C1 is what conflating them cost. "Holds
    # no suite report" (the top-level `*.json` question just above) decides
    # ATTRIBUTION, and is right to: a reader of this function wants numbers,
    # and there are none. "Holds nothing at all" decides DELETION, and it is a
    # question about the WHOLE subtree: a directory whose reports are nested
    # (a `payloads/` folder, a junit tree) or in some other format holds real
    # data that a top-level `*.json` scan sees none of, and `rmtree` on that
    # predicate destroys exactly the artifacts the run was launched to
    # produce. Deletion here is housekeeping -- worth doing for a genuinely
    # hollow directory that would otherwise shadow a real one by sorting
    # newest, not worth one file of anybody's data.
    removed: list[str] = []
    kept: list[tuple[str, str]] = []
    for name, path in empty:
        holds = _first_content_under(path)
        if holds is None:
            shutil.rmtree(path, ignore_errors=True)
            removed.append(name)
        else:
            kept.append((name, holds))
    if removed:
        note(
            f"{len(removed)} of this run's own result director{'y' if len(existing) == 1 else 'ies'} "
            f"({', '.join(removed)}) arrived locally but held no suite reports at all -- "
            "removed rather than left behind as an empty, falsely-newest test-results/ entry",
            WARN,
        )
    if kept:
        # Named, not silently skipped: a directory this function declines to
        # attribute AND declines to remove is a third outcome, and a reader
        # who sees neither numbers nor a removal is owed the reason.
        note(
            f"{len(kept)} of this run's own result director{'y' if len(existing) == 1 else 'ies'} "
            f"({', '.join(f'{n} holds {what}' for n, what in kept)}) carry no top-level suite report, "
            "so nothing here can be attributed to this run -- but they are NOT empty and have been "
            "left exactly as they are",
            WARN,
        )
    if not reporting:
        named = ", ".join(name for name, _ in existing)
        return Unattributable(
            f"the run's own result director{'y' if len(existing) == 1 else 'ies'} ({named}) arrived "
            "locally but held no suite reports -- nothing here to attribute to this run"
        )
    existing = reporting

    totals: dict[str, dict[str, int]] = {}
    loaded: list[tuple[str, dict]] = []
    unreadable: list[tuple[str, str]] = []
    for _name, path in existing:
        dir_totals, dir_unreadable, dir_loaded = _read_suite_reports(path)
        unreadable.extend(dir_unreadable)
        totals.update(dir_totals)
        loaded.extend(dir_loaded)
    if unreadable:
        note(
            f"{len(unreadable)} report(s) unreadable across {', '.join(n for n, _ in existing)}: "
            f"{_unreadable_detail(unreadable)} -- the totals above EXCLUDE them, this is not a complete count",
            WARN,
        )
    return AttributedResults(
        dirs=tuple(path for _name, path in existing),
        totals=totals,
        unreadable=tuple(unreadable),
        loaded=tuple(loaded),
    )


def _first_content_under(path: str) -> str | None:
    """The first thing found ANYWHERE under `path`, named relative to it, or
    None when the whole subtree genuinely holds no file at all (cassini-4mjo
    C1).

    The one question `attributed_results()` above is allowed to answer before
    calling `rmtree`. A top-level `*.json` scan is the wrong instrument for it:
    it is blind to a nested report tree, to a non-JSON format, and to anything
    else a run may legitimately leave behind, and every one of those reads back
    as "empty" from a scan that never descended.

    Returns a NAME, not a bool, so the caller can say what it found instead of
    declining silently -- a refusal nobody can see is a refusal nobody can
    check.

    `os.walk`'s own `onerror` is wired, which it is not by default: a subtree
    this identity cannot list yields NOTHING from a plain walk, and a
    "nothing was found" that means "nothing could be looked at" is precisely
    the shape supervisor._test_results_snapshot() is being fixed for in the
    same change. An unreadable subtree therefore reports itself as content --
    the safe direction, since the question being answered is whether it is
    safe to delete this tree.
    """
    unreadable: list[str] = []

    def _blocked(err: OSError) -> None:
        unreadable.append(str(getattr(err, "filename", "") or err))

    for dirpath, _dirnames, filenames in os.walk(path, onerror=_blocked):
        for name in sorted(filenames):
            return os.path.relpath(os.path.join(dirpath, name), path)
    if unreadable:
        return f"a subtree that could not be read ({unreadable[0]})"
    return None


# cassini-qay.18. Run sa-602eec0b: 2086 failures, 100% one identical message
# ("BDD_E2E_ENABLED=true but the live E2E stack is unreachable
# (http://proxy:8000/health failed)"), reported as per-suite pass/fail
# numbers — which read as a mass application regression and cost the owner
# ~50 minutes reconstructing the real cause from container logs. The run WAS
# progressing (2086 failures produced briskly) and no container was
# unhealthy by docker's own healthcheck, by owner direction — "docker-compose
# is too aggressive... let them run, as long as the test is progressing" — so
# neither quiet_for nor a health gate would have caught this. The signal is
# UNIFORMITY: a great many failures sharing one message that names the
# harness, not the code under test.
#
# Deliberately narrow and named, not a "was the server up" predicate: the
# owner's direction explicitly ruled out inventing a health/readiness gate.
# This matches known infrastructure-shaped phrases only.
_STACK_UNREACHABLE = re.compile(
    r"stack is unreachable|is unreachable|not ready|connection refused|\b50[234]\b", re.IGNORECASE
)

# Both bounds matter. A single flaky test producing a coincidentally-matching
# message must not read as a mass outage — hence the floor. And a run with a
# genuine mix of real failures plus a handful of infra noise must still show
# its real per-suite numbers — hence a share short of 100%, but high enough
# that "overwhelmingly one message" (the bead's own words) is not a stretch:
# sa-602eec0b's own incident was 100% uniform across three separate suites.
_STACK_UNREACHABLE_MIN_COUNT = 10
_STACK_UNREACHABLE_MIN_SHARE = 0.9


def _failure_message(test: dict) -> str | None:
    """The one line worth grouping failures by, from whatever phase failed.

    pytest-json-report's `crash.message` is the concise form when present
    (a single line); `longrepr`'s last line is the fallback for reports
    built without traceback-shortening, which still ends in the exception's
    own str() in the overwhelming majority of pytest tracebacks.
    """
    for phase in ("call", "setup", "teardown"):
        p = test.get(phase)
        if not isinstance(p, dict):
            continue
        crash = p.get("crash")
        if isinstance(crash, dict) and crash.get("message"):
            return str(crash["message"]).strip()
        longrepr = p.get("longrepr")
        if isinstance(longrepr, str) and longrepr.strip():
            return longrepr.strip().splitlines()[-1].strip()
    return None


def stack_unreachable_verdict(m: manifest.Manifest, attributed: AttributedResults) -> str | None:
    """A run-level cause, when the stack -- not the code under test -- is why
    this run failed, or None, meaning summarize() should print its ordinary
    per-suite numbers.

    Takes an already-ATTRIBUTED result (attributed_results()'s own return, not
    Unattributable -- a caller decides whether there is anything to judge
    before reaching this function) and the SAME verified Manifest that
    produced it, rather than reading `root` and re-deriving both itself: the
    days this read its own `stamp`/`manifest.read_verified()` independently of
    summarize()'s equivalent reads are the days cassini-8aob exists to end.

    Two independent oracles for this ONE fact used to live here, disjoint
    from each other and from `model.RunState.unhealthy_required` (the live
    poll's own verdict, read while a run is still in flight): this function
    inferring it from failure-message uniformity, after the fact, with no
    way to know what docker's own healthcheck had already said (cassini-zho8).
    That gap was real, not theoretical -- a required service could be flagged
    unhealthy live and its post-run artefact NOT get flagged unreachable
    (too few matching failures, or messages that vary in wording), with
    nothing here able to see the live poll's answer at all.

    So the manifest's own `unhealthy_required` -- the SAME live-poll fact,
    captured at write-time (supervisor._captured_unhealthy_required) -- is
    consulted FIRST, when there is at least one failure to explain: docker's
    own healthcheck naming a DECLARED required service unhealthy is ground
    truth, and re-deriving the same verdict from failure text would just be a
    second guess at a fact already answered. This bypasses the
    count/share/message bar below entirely -- that bar exists only to guard
    the TEXT heuristic against noise, and a recorded, roster-filtered docker
    fact carries none.

    The text-uniformity heuristic remains, unchanged, as the fallback for
    when the manifest carries no such fact -- a manifest older than this
    field, or a manifest whose captured signal was empty. That is not a
    smaller case than it sounds: the ORIGINAL incident this heuristic was
    built for (run sa-602eec0b, cassini-qay.18) is exactly this shape -- 2086
    failures sharing one infrastructure message, and "no container was
    unhealthy by docker's own healthcheck" the whole time. The live fact
    would have been empty then too, so it must never be the ONLY detector.
    """
    messages: list[str] = []
    for _suite, data in attributed.loaded:
        for t in data.get("tests", []):
            if t.get("outcome") not in ("failed", "error"):
                continue
            msg = _failure_message(t)
            if msg:
                messages.append(msg)

    if messages and m.unhealthy_required:
        names = sorted({str(u.get("service")) for u in m.unhealthy_required if u.get("service")})
        if names:
            return (
                f"RUN-LEVEL FAILURE: {', '.join(names)} recorded UNHEALTHY by docker's own healthcheck "
                f"when this run finished — the stack, not the code under test — {len(messages)} "
                "failure(s) in this report are not this run's real result"
            )

    if len(messages) < _STACK_UNREACHABLE_MIN_COUNT:
        return None
    counts: dict[str, int] = {}
    for m2 in messages:
        counts[m2] = counts.get(m2, 0) + 1
    top_message, top_count = max(counts.items(), key=lambda kv: kv[1])
    if top_count / len(messages) < _STACK_UNREACHABLE_MIN_SHARE:
        return None
    if not _STACK_UNREACHABLE.search(top_message):
        return None
    return (
        f"RUN-LEVEL FAILURE: {top_count}/{len(messages)} failures share one infrastructure message — "
        f"the stack, not the code under test: {top_message!r}"
    )


def runner_declared_suites(dirs: Sequence[str]) -> frozenset[str] | None:
    """The suite set the REPO'S OWN RUNNER declared for this invocation, read
    from the `.suites` file it leaves beside its reports -- or None when it
    left none.

    None is a real answer and the most important one in this module. It means
    "the runner did not say", and every caller must then report a limit rather
    than invent an expectation: a bare `salesagent` checkout's own
    `run_all_tests.sh` writes no `.suites` at all, while the worktrees that do
    write one do it at `run_all_tests.sh:559`. Both are live shapes today.

    FIRST directory that has one wins, and the scan stops there -- the exact
    behaviour `summarize()`'s STALE cross-check has always had, factored out
    here so the two readers of this one file cannot drift into two answers
    about which suites the runner named (cassini-5lzl). Comma- or
    whitespace-separated, because the runner writes `$SUITES` verbatim and
    that is comma-separated.

    Names are the RESOLVED ones, not the ones a caller typed:
    `run_all_tests.sh` swaps `bdd` for `bdd_inprocess,bdd_e2e` whenever
    E2E_WORKERS>0, so no static list anywhere -- in cassini or in a profile --
    can ever be this set. Only the runner knows, which is why it is asked.
    """
    for d in dirs:
        try:
            with open(os.path.join(d, ".suites")) as fh:
                raw = fh.read()
        except OSError:
            continue
        names = {s for s in raw.replace(",", " ").split() if s}
        if names:
            return frozenset(names)
    return None


class GateReconciliation(NamedTuple):
    """What the run was EXPECTED to contain, against what actually landed.

    The fact cassini never had. `reconcile()`/`summarize()` reported only what
    LANDED -- `attributed.totals` is built by globbing `*.json` -- so a suite
    that never ran left no report and therefore no line: no OK, no FAIL, no
    warning. Silence, over a green result. That is cassini-5lzl.
    """

    expected: tuple[str, ...]
    """The runner's own resolved suite set, or empty when it declared none."""

    missing: tuple[str, ...]
    """Declared by the runner, and NOTHING landed for it at all -- no file of
    its own in the results directory. Never populated from a profile: see
    `unverifiable`."""

    corrupt: tuple[str, ...]
    """Declared by the runner, a report for it DID land, and it cannot be
    parsed (cassini-y3dv).

    A separate field from `missing` because the two facts call for different
    next actions, and folding them together published a false one. MISSING is
    consistent with a suite that died before it cost anything -- an import
    error, a container that never came up. CORRUPT means the opposite: the
    suite ran to completion and its results were destroyed on the way to
    disk, so the wall-clock is already spent and re-running is the ONLY way
    to grade it. Run sa-8b2a9481 lost 1081 results and ~28 minutes this way
    and was reported with the MISSING wording, "no report for it landed",
    against a 7,630,884-byte file that had landed intact enough to measure."""

    undeclared: tuple[str, ...]
    """Ran, but the PROFILE's `[tool.cassini.suites]` does not name it -- so
    `cassini test <that suite>` will refuse until it is added. Staleness of
    the profile, not of the repo, hence advisory: it never changes an
    outcome."""

    unverifiable: bool
    """The runner left no `.suites`, so cassini cannot know this run's roster
    and says so instead of guessing one."""


def reconcile_gate(
    attributed: AttributedResults, *, runner_declared: frozenset[str] | None, profile_declared: Sequence[str]
) -> GateReconciliation:
    """Expected-vs-landed, and the one place that decides what cassini is
    entitled to call missing.

    ## Why `missing` comes from the RUNNER alone

    The tempting shortcut -- fall back to the profile's own
    `[tool.cassini.suites]` keys when there is no `.suites` -- is wrong twice
    over, and it would ship a false RED on a healthy run:

      * A bare full run records `m.suites` EMPTY on purpose (cassini-vss: "an
        empty statement is silence, not a claim"), so there is nothing to
        narrow the profile's list by, and all of it would become "expected".
      * The runner splits `bdd` into `bdd_inprocess`/`bdd_e2e` under the
        fast-bdd path, so the profile's `bdd` has no report of its own on a
        perfectly good run. It would be reported MISSING every time.

    And it is wrong in principle, which is the part that decides it: the
    profile's suite list is CASSINI's vocabulary for slicing, not the repo's
    statement of its gate. Deriving a verdict from it is this tool deciding
    for itself what the gate contains -- the exact disease cassini-5lzl
    exists to end. With no runner declaration the honest answer is
    `unverifiable`, said out loud on every run, and no verdict at all.

    ## Why `undeclared` suppresses prefix matches

    `bdd_inprocess`/`bdd_e2e` are the runner's own split of the DECLARED
    `bdd`, not suites a profile forgot. Warning about them on every healthy
    fast-bdd run is the alarm-that-fires-on-healthy-work disease this repo
    already names (cassini-qay.6: twice in one day a PASSING run displayed as
    an alarm). Prefix matching is this codebase's existing convention for
    exactly this shape -- `required_services`, `provisioning_services` and
    `model._PROVISIONING_PREFIXES` all match that way, and for the same
    reason: a runner names a child after its parent.

    ## Why `corrupt` is split out of `missing`

    `missing` is a set difference against `attributed.totals`, and a report
    that failed to parse contributes nothing to `totals` -- so before
    cassini-y3dv a suite whose report landed TRUNCATED fell into `missing`
    and was reported "no report for it landed", which was false: 7,630,884
    bytes of it had landed. `attributed.unreadable` now NAMES the suites
    whose reports landed unparseable, which is exactly the fact needed to
    split that difference in two here. Nothing else changes: a suite in
    `corrupt` is still ungraded, and still demotes a PASSED run.
    """
    landed = set(attributed.totals)
    declared = tuple(profile_declared)
    unreadable_suites = {suite for suite, _reason in attributed.unreadable}

    if runner_declared is None:
        expected: tuple[str, ...] = ()
        missing: tuple[str, ...] = ()
        corrupt: tuple[str, ...] = ()
        unverifiable = True
    else:
        expected = tuple(sorted(runner_declared))
        ungraded = tuple(s for s in expected if s not in landed)
        corrupt = tuple(s for s in ungraded if s in unreadable_suites)
        missing = tuple(s for s in ungraded if s not in unreadable_suites)
        unverifiable = False

    # Empty `declared` means "I have not said" -- a repo with no profile, or
    # one that never listed its suites. It cannot be stale relative to its own
    # silence, so the tripwire stays quiet rather than warning about every
    # suite that exists (cassini-qay.6's rule, applied to this new line).
    undeclared: tuple[str, ...] = ()
    if declared:
        seen = landed | set(runner_declared or ())
        undeclared = tuple(sorted(s for s in seen if not _is_declared(s, declared)))

    return GateReconciliation(
        expected=expected, missing=missing, corrupt=corrupt, undeclared=undeclared, unverifiable=unverifiable
    )


def _is_declared(suite: str, declared: Sequence[str]) -> bool:
    """Whether `suite` is one the profile named, or the runner's own split of
    one -- `bdd_inprocess` for a declared `bdd`.

    An underscore boundary is required, not a bare `startswith`: `unittest`
    must not count as the runner's split of `unit`.
    """
    return any(suite == d or suite.startswith(f"{d}_") for d in declared)


def format_gate_steps(recorded: Sequence[dict]) -> list[str]:
    """One line per NON-SUITE gate step the run recorded a verdict for -- on
    every run, whatever the verdict.

    Rendered from the MANIFEST's own statements, never re-derived here: the
    evidence a step was graded from (this run's tee'd log, its results
    directory) lives on the box and dies with the container, which is
    `main.reconcile()`'s own recorded lesson about log-pointer advice. The
    supervisor graded it while both existed; this only prints what it said.

    A declared SKIP gets a line too, and that is the point -- an omission
    nobody mentions is exactly the failure this ticket is about, and a skip
    that stops being reported becomes one.
    """
    lines: list[str] = []
    for step in recorded:
        name = str(step.get("name") or "?")
        verdict = str(step.get("verdict") or "")
        detail = str(step.get("detail") or "")
        if verdict == "passed":
            lines.append(f"  gate: {name:<14} OK")
        elif verdict == "failed":
            lines.append(f"  gate: {name:<14} FAILED — this is a gate step, not a test suite{_tail(detail)}")
        elif verdict == "skipped":
            lines.append(f"  gate: {name:<14} SKIPPED (declared){_tail(detail)}")
        else:
            lines.append(
                f"  gate: {name:<14} ⚠ NOT OBSERVED — declared by this repo's profile, and nothing in "
                f"this run's own evidence says it ran either way{_tail(detail)}"
            )
    return lines


def _tail(detail: str) -> str:
    return f" — {detail}" if detail else ""


def gate_steps_are_clean(recorded: Sequence[dict]) -> bool:
    """Whether every recorded step is one a caller may read as fine.

    PASSED and SKIPPED both count: a declared skip is a stated choice, not a
    failure. FAILED and ABSENT do not, and ABSENT is the one that matters --
    "declared, and nothing says it ran" must never be folded into a clean
    result, because that folding IS the reported bug.
    """
    return all(str(s.get("verdict")) in ("passed", "skipped") for s in recorded)


def summarize(
    m: manifest.Manifest, attributed: AttributedResults, root: str, *, declared: Sequence[str] = ()
) -> list[str]:
    """Per-suite pass/fail counts + a short failed-test list, from an
    already-ATTRIBUTED result (attributed_results()'s own return) -- never a
    bare `root`. This function no longer reads test-results/ itself at all:
    every number it prints came from `attributed`, which a caller can only
    have obtained by already holding a Manifest proven to belong to the run
    being reported on (cassini-8aob). A caller with an Unattributable instead
    has nothing to pass here and must not call this function at all.

    Refuses to print per-suite numbers at all when stack_unreachable_verdict
    fires (cassini-qay.18) — a run whose failures are overwhelmingly one
    infrastructure message never had a server, and per-suite counts gathered
    against it are not a test result.

    `declared` (cassini-5lzl) is the PROFILE's own `[tool.cassini.suites]`
    keys, keyword-only and defaulting to empty so every existing caller keeps
    working unchanged. It is used for ONE thing — the profile-staleness
    tripwire — and never to decide what this run was expected to contain;
    that comes from the runner alone (see reconcile_gate()).

    Known limit, recorded rather than solved: where a repo's runner copies
    reports by WILDCARD (`cp .tox/*.json`), a stale report for a suite that
    died still lands and reads as present, so no MISSING line fires for it.
    `.suites` cannot see that — both the declaration and the file agree the
    suite ran. It is this module's own long-documented false-green (see
    manifest.py's header) and out of cassini-5lzl's reach; the STALE marker
    above covers the inverse case only.
    """
    verdict = stack_unreachable_verdict(m, attributed)
    if verdict is not None:
        return [f"  {verdict}"]

    lines: list[str] = []
    failures: list[str] = []

    # `m.suites` is the run's own STATEMENT of what it invoked -- but a
    # STATEMENT is a declaration, not a complete inventory of everything that
    # actually executed (cassini-j7ts): run_all_tests.sh can run MORE than
    # `--suite` declared (e.g. a bare `ci`/`quick` invocation that fans out
    # wider than the single name passed on argv), and every one of those
    # genuinely-executed-but-undeclared suites used to fail `suite not in
    # ran` and get falsely marked STALE, even though its report landed inside
    # the run window and its numbers were real. `.suites` -- the evidence
    # run_all_tests.sh itself leaves in the attributed directory, naming what
    # it ACTUALLY ran -- is consulted unconditionally now, not only when
    # `m.suites` is empty, and UNIONED with the declaration rather than
    # replacing it: either source affirming a suite ran is enough to clear
    # it, and `stale` only fires when NEITHER does. `m.suites` empty (a bare
    # full run launched before the box knew the suite list -- an empty
    # statement is silence, not a claim, cassini-vss) still falls through to
    # `.suites` alone, exactly as before. Report timestamps still never
    # substitute for either (a genuine report can lag the newest by longer
    # than a stale one does: measured, real unit 16 min behind, stale
    # storyboard 28 min).
    #
    # cassini-5lzl: the `.suites` read itself now lives in
    # runner_declared_suites() above, because it has a SECOND reader -- the
    # expected-vs-landed reconciliation below. Two independent opens of one
    # file are two chances to disagree about which suites the runner named,
    # which is this codebase's most-repeated bug shape.
    runner_declared = runner_declared_suites(attributed.dirs)
    ran: set[str] | None = set(m.suites) if m.suites else None
    if runner_declared is not None:
        ran = (ran or set()) | set(runner_declared)

    # One reader of these numbers, not two (cassini-qay.25): attributed_results()
    # already parsed every report exactly once; this loop only formats what it
    # returned, rather than re-reading files a second time and risking drift.
    totals = attributed.totals
    for suite, data in attributed.loaded:
        t = totals.get(suite, {})
        # pytest-json-report reports these separately and omits zero-count
        # keys — a suite whose bad outcomes are all errors carries no `failed`
        # key at all. A separate marker, not folded into F: an error is the
        # harness breaking, a failure is the code being wrong, and collapsing
        # them loses exactly the distinction that would have named run
        # sa-602eec0b's actual cause instead of 50 minutes reconstructing it
        # from container logs (cassini-qay.23).
        bits = [f"{t.get('passed', 0)}p"]
        if t.get("failed"):
            bits.append(f"{t['failed']}F")
        if t.get("error"):
            bits.append(f"{t['error']}E")
        if t.get("xfailed"):
            bits.append(f"{t['xfailed']}xf")
        if t.get("skipped"):
            bits.append(f"{t['skipped']}s")
        stale = ran is not None and suite not in ran
        marker = "  ⚠ STALE — this suite did NOT run in this invocation" if stale else ""
        lines.append(f"  {suite:<14} {' '.join(bits)}  ({t.get('total', 0)} total){marker}")

        # A stale suite's failures belong to a previous run; listing them here
        # would attribute someone else's reds to this one.
        if stale:
            continue
        for t in data.get("tests", []):
            if t.get("outcome") in ("failed", "error"):
                failures.append(t.get("nodeid", "?"))

    # cassini-5lzl. Everything above this point reports what LANDED, which is
    # why an omission used to be silence: a suite that never ran leaves no
    # report, so the loop has nothing to print about it. These lines are the
    # other half -- what the run was EXPECTED to contain, and what of it is
    # not here.
    gate = reconcile_gate(attributed, runner_declared=runner_declared, profile_declared=declared)
    for suite in gate.missing:
        lines.append(
            f"  {suite:<14} ⚠ MISSING — the runner declared this suite for this invocation and no "
            "report for it landed; this run did NOT grade it"
        )
    # cassini-y3dv. The other half of "declared but ungraded", and it reads
    # nothing like the first: the report is right there on disk and unusable.
    # Saying "no report for it landed" here sent a reader looking for a suite
    # that never started, when what actually happened is that it finished and
    # the write did not.
    reasons = dict(attributed.unreadable)
    for suite in gate.corrupt:
        lines.append(
            f"  {suite:<14} ⚠ CORRUPT — a report for this suite landed but cannot be parsed "
            f"({reasons.get(suite, 'reason unrecorded')}); this run did NOT grade it, its results are "
            "lost, and only a re-run can recover them"
        )
    if gate.unverifiable:
        lines.append(
            f"  ⚠ this run's roster could not be verified — the runner left no `.suites` beside its "
            f"reports, so cassini cannot tell whether these {len(attributed.totals)} suite(s) are all "
            "of them; a suite that never ran would look exactly like this"
        )
    for suite in gate.undeclared:
        lines.append(
            f"  ⚠ suite '{suite}' ran but [tool.cassini.suites] does not declare it — "
            f"`cassini test {suite}` will refuse until it is added"
        )

    # Everything the CORRUPT lines above did not already account for: a
    # report the runner never declared a suite for (so `reconcile_gate()` has
    # no expectation to reconcile it against), or an unverifiable roster. It
    # still must not vanish -- that is cassini-a7tb's own rule -- but a suite
    # already given a CORRUPT line of its own is NOT repeated here, because
    # one fact reported twice in two shapes reads as two problems.
    leftover = tuple((suite, reason) for suite, reason in attributed.unreadable if suite not in set(gate.corrupt))
    if leftover:
        lines.append(
            f"  ⚠ {len(leftover)} report(s) unreadable ({_unreadable_detail(leftover)}) — excluded from "
            "the totals above, not a complete count"
        )
    if failures:
        shown = failures[:8]
        lines.append(f"  FAILED ({len(failures)}):")
        for f in shown:
            lines.append(f"    {f}")
        if len(failures) > len(shown):
            lines.append(f"    … +{len(failures) - len(shown)} more")
    lines.append(f"  results → {', '.join(os.path.relpath(d, root) for d in attributed.dirs)}/")
    return lines


class Attribution(NamedTuple):
    """Everything reconcile() needs once a pull has happened: the verified
    LOCAL manifest copy (for its own `.suites`/`.unhealthy_required`), and
    what could be attributed to it from local test-results/ -- or
    Unattributable, naming why not. `manifest` is None exactly when `results`
    is Unattributable; a caller checks one by checking the other."""

    manifest: manifest.Manifest | None
    results: AttributedResults | Unattributable


def attribute(root: str, expected_run_id: str | None) -> Attribution:
    """The one call reconcile() needs to go from "a pull just happened" to
    "here is what THIS run produced" -- reads the LOCAL pulled manifest copy
    at `root` (pull_reports()'s own write target), proves it belongs to
    `expected_run_id`, and hands the proven Manifest to attributed_results()
    in one step, so main.py never holds a raw path with an opportunity to
    skip the check in between.

    expected_run_id is Optional here (unlike manifest.read_verified()'s own
    required parameter) because THIS is the one place cassini-8aob's design
    must decide what happens when there is no run identity at all to verify
    against -- a caller resolving a name whose containers have already been
    reaped can fall through with nothing (main.py's resolve_target()/
    latest_of(), cassini-8aob's own flagged gap). The answer is Unattributable,
    not a silent fall-back to an unchecked read: with nothing to prove
    identity against, there is nothing this function may hand
    attributed_results(), by construction -- the gap closes itself rather
    than needing its own separate check.
    """
    if not expected_run_id:
        return Attribution(
            None,
            Unattributable(
                "no confirmed run identity to attribute local test-results/ to — the box could not "
                "resolve which run this is, so nothing here can be proven to be its own"
            ),
        )
    try:
        verified = manifest.read_verified(_manifest_dir(root), expected_run_id=expected_run_id)
    except manifest.ManifestMissing:
        return Attribution(
            None, Unattributable("no local manifest copy was pulled — nothing here can be proven to be this run's own")
        )
    except manifest.ManifestRunMismatch as exc:
        return Attribution(
            None,
            Unattributable(
                f"the local manifest copy belongs to a different run ({exc.found_run_id}), not "
                f"{exc.expected_run_id} — refusing to attribute local test-results/ to this run"
            ),
        )
    return Attribution(verified, attributed_results(verified, root))


# cassini-9rx5.45. A client's word, left on the box, that it brought a run's
# results home: one file per run, named by run id, in the run ROOT beside the
# run directory (`dest` is `<root>/<wid>`, so the marker is
# `<root>/.cassini-pulled-<run_id>.json`). Not inside the run directory: the
# next launch's --clean sweep removes every cassini-invented name there that
# sync.clean_sweep_protects() does not list, and nothing sweeps the root. A
# fleet archive (cassini/fleet/archive.py) reads these before it copies a
# temporary server's results, and leaves out what each marked run's client
# already has, once the run's own record proves the marker
# (read_pull_marker, cassini-2i57.12).
PULL_MARKER_PREFIX = ".cassini-pulled-"
PULL_MARKER_SUFFIX = ".json"

# What a marker may name: one path segment that no rsync pattern reads as a
# wildcard, and no dot entry (`.`, `..`, a root's own caches).
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]*")


def plain_name(name: object) -> bool:
    """Whether `name` is one path segment a marker may carry: no `/`, no
    rsync wildcard (`*`, `?`, `[`), and no leading dot."""
    return isinstance(name, str) and _PLAIN_NAME.fullmatch(name) is not None


def pull_marker_name(run_id: str) -> str:
    """The marker's file name for `run_id`, in the run root."""
    return f"{PULL_MARKER_PREFIX}{run_id}{PULL_MARKER_SUFFIX}"


@dataclass(frozen=True)
class PullMarker:
    """One run's pull marker: what its client brought home (cassini-9rx5.45).

    The record on both sides of the box: `pulled_record()` builds it from a
    pull that landed, `mark_pulled()` writes it, and `read_pull_marker()`
    reads it back for the fleet archive. Its on-disk keys are spelled in
    `to_json()` and `read_pull_marker()` and nowhere else
    (tests/test_guards_pull_marker_keys.py), so a key cannot change on one
    side alone (the review's PP-03, cassini-2i57.12).
    """

    run_id: str
    # The run directory, one name in the run root: `<wid>`. The marker sits
    # beside it, in the root.
    run_dir: str
    # The run's own result directories under `<run_dir>/test-results/`, as
    # its manifest names them (manifest.Manifest.results_dirs).
    results_dirs: tuple[str, ...]
    # A slice's report, `lifecycle.slice_report_name(run_id)`; None for a
    # full run.
    slice_report: str | None
    # When the pull landed, in ISO 8601 UTC. No rule reads it.
    pulled_at: str | None = None

    def to_json(self) -> str:
        """The marker's file contents."""
        return json.dumps(
            {
                "run_id": self.run_id,
                "dir": self.run_dir,
                "results_dirs": list(self.results_dirs),
                "slice_report": self.slice_report,
                "pulled_at": self.pulled_at,
            }
        )


def read_pull_marker(path: str | os.PathLike[str]) -> PullMarker | None:
    """The pull marker at `path`, once the run it names proves it; None
    otherwise, so a fleet archive copies that run whole (cassini-2i57.12).

    `path` is a marker in a run root, on the box or in an archive entry's
    copy of one, with the run directory it names beside it. Proven means:

    - Its form. It parses; its run id and run directory are plain names
      (`plain_name()`); its file name is `pull_marker_name(run_id)`; it
      lists its result directories as plain names; and a slice report, if
      any, is the one named by its run id.
    - Its owner. The record the run itself wrote in that run directory, its
      manifest or the copy kept aside when a later run displaced it, with
      the marker's run id (`manifest.read_own()`), names every result
      directory the marker names.

    The marker is a client's word that it brought those files home; only
    the run's own record says the files are that run's. A plain-named stamp
    proves nothing about its owner: runs of one worktree share one run
    directory, and the review's probe found a well-formed marker of one run
    leaving a sibling run's unpulled results out of an archive (TQ-02). So
    a marker naming a directory its run never claimed, a run with no record
    of its own there, a record that names no run, and a record written
    before manifests named their result directories (cassini-8aob) all read
    as no marker. Never raises.
    """
    # lifecycle owns the slice report's name; imported here, where the
    # name is checked, so this module's import set stays the same.
    from cassini import lifecycle

    where = os.fspath(path)
    try:
        with open(where) as fh:
            raw = json.load(fh)
        run_id, run_dir = raw["run_id"], raw["dir"]
        dirs, report = raw["results_dirs"], raw["slice_report"]
        pulled_at = raw.get("pulled_at")
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None
    if not (
        plain_name(run_id)
        and os.path.basename(where) == pull_marker_name(run_id)
        and plain_name(run_dir)
        and isinstance(dirs, list)
        and all(plain_name(name) for name in dirs)
        and report in (None, lifecycle.slice_report_name(run_id))
    ):
        return None
    own = manifest.read_own(os.path.join(os.path.dirname(where), run_dir), run_id)
    if own is None or not set(dirs) <= set(own.results_dirs):
        return None
    return PullMarker(run_id, run_dir, tuple(dirs), report, pulled_at if isinstance(pulled_at, str) else None)


def pulled_record(
    dest: str, root: str, attribution: Attribution, pulled: PullResult, *, slice_report: str | None
) -> PullMarker | None:
    """What a pull that landed completely brought home of its run, as the
    marker records it; None when the pull did not land completely or
    brought nothing that is the run's own.

    Landed completely means, all in THIS pull: the local manifest copy is
    proven to be the run's (`attribution.manifest`) and its leg arrived; for
    a full run, the test-results/ leg exited 0 (`pulled.test_results`) and
    every result directory the manifest names is local; for a slice, its
    run-id-named report arrived (`pulled.slice_report`). Only those are the
    run's own files a client keeps: manifest.json is one local slot the next
    pull overwrites, coverage.json and htmlcov/ belong to no one run, and the
    supervisor and image-events logs are never pulled, so all of those stay
    in any archive.
    """
    own = attribution.manifest
    if own is None or not pulled.manifest or not plain_name(own.run_id):
        return None
    run_dir = os.path.basename(dest.rstrip("/"))
    dirs = tuple(own.results_dirs)
    if not plain_name(run_dir) or not all(plain_name(name) for name in dirs):
        return None
    if slice_report is not None and pulled.slice_report is None:
        return None
    if dirs and not (
        pulled.test_results and all(os.path.isdir(os.path.join(root, "test-results", name)) for name in dirs)
    ):
        return None
    if not dirs and slice_report is None:
        return None
    return PullMarker(
        run_id=own.run_id,
        run_dir=run_dir,
        results_dirs=dirs,
        slice_report=slice_report,
        pulled_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
    )


def mark_pulled(
    dest: str, root: str, attribution: Attribution, pulled: PullResult, *, slice_report: str | None
) -> str | None:
    """Write the run's pull marker on the box once its pull landed
    completely (`pulled_record`), and return where; None when no marker is
    due or it could not be written.

    Never raises: the pull is a courtesy that must not fail a run, and a
    missing marker only makes an archive copy that run too. Writes nothing
    when this process is on the machine that holds the run,
    `runtime.on_host(host())`, where the client's copy shares the box's
    disk. On the workload host, a run placed on another machine is not
    there, so its marker is written on that machine (cassini-2i57.48).
    """
    if runtime.on_host(runtime.host()):
        return None
    marker = pulled_record(dest, root, attribution, pulled, slice_report=slice_report)
    if marker is None:
        return None
    path = f"{os.path.dirname(dest.rstrip('/'))}/{pull_marker_name(marker.run_id)}"
    try:
        sync.scp_bytes(marker.to_json().encode(), path)
    except Exception as exc:  # noqa: BLE001 -- see this function's own contract
        note(
            f"pull record: could not write {path} on the box ({exc}); a fleet archive of this server "
            "will copy this run's results too",
            WARN,
        )
        return None
    return path
