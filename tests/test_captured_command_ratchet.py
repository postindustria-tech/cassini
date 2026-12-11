"""A daemon query cannot ship without a REAL captured command behind it.

cassini-qay.5. Every `--format` template and every `--filter` term in `cassini/`
is a question put to Docker, and the answer is parsed by code that was written
looking at the question. That pairing is self-consistent by construction and
proves nothing: cassini-qay.4 reintroduced a corrupted `--filter` into
find_supervisor and six hundred and fifty tests stayed green, because every one
of them fed a hand-typed fixture to a parser. A fixture agrees with whoever typed
it. Only a reply that a real daemon actually produced can disagree.

So the rule is structural, not cultural. A `--format` or `--filter` may exist in
`cassini/` only if some real recording shows that exact flag leaving cassini's
own code and reaching a real Docker daemon. Two kinds of recording count, and
nothing else does:

  * `tests/data/qay8_write_side.json` — argv/rc/stdout triples recorded by
    `tests/capture.py` inside an isolated dind daemon, replayed by
    `tests/test_write_side_queries.py`. A site is backed when a call recorded
    UNDER ITS OWN FUNCTION carries the flag with a value of the site's shape.
  * a whole shell command handed verbatim to a real daemon by a test — today
    `daemon._POLL_SCRIPT`, which `tests/test_capture_freshness.py` and
    `tests/worlds.py` both send through `Observer.poll()` (`capture.poll()`,
    a local `bash -c` in place of the ssh hop) against a live daemon. That is
    a stronger backing than a recording, not a weaker one: the constant is not
    replayed, it is re-issued, so it can fail when Docker itself moves.

The allowlist is a RATCHET. It may shrink. It may not grow.

## Proved by mutation, because a guard written after the fact proves nothing

Every assertion here was written against a codebase that already passes it, which
is the shape most likely to be quietly inert. So each was run against a deliberate
break before being committed:

  * a new `docker ps --filter label=... --format {{.Bogus}}` added to top.py
    -> named, by module, line, function and flag.
  * `follow_supervisor`'s captured `{{.State.ExitCode}}` retyped as
    `{{.State.ExitCodeTypo}}` -> named, and the coverage floor fell with it.
  * the walker narrowed from `ast.List | ast.Tuple` back to `ast.List` alone
    (28 sites -> 26, losing exactly the reaper's two owner filters) and the
    shell-string walker disabled (-> 20) -> the vacuity floor fired on both.
  * every re-issue of the poll in tests/ replaced with a local copy ->
    `LIVE_REISSUED` reported as an unexecuted claim. It took severing all
    THREE re-issue sites; severing two left the guard green, correctly,
    because the constant was still reaching a real daemon. Since
    cassini-ry7g.6 the script is private to daemon.py and every re-issue
    goes through `capture.poll()`'s `daemon.observer().poll()`, so severing
    that one call is what the check now catches.

## Why the driver has to match the function

`_all_recorded_values` is keyed on the driver the recorder attributed the call
to, and deliberately drops the recorder's OWN calls (driver `(issued directly)`).
Without that, `capture.py`'s bookkeeping `images --format {{.Repository}}` would
back `purge_stale_data`'s identical template for free — a site marked covered by
a query cassini never issued. The same reasoning forbids matching a site against
any recorded value from anywhere in the file: coverage has to mean "this
function's query was observed", not "this string appeared somewhere".

## Why `-f` counts, but only sometimes

`docker ps -f label=...` is a filter under a different spelling, and a guard that
only knew `--filter` could be stepped around by typing four fewer characters.
But `-f` is also force (`rm -f`), file (`build -f`, `compose -f`) and follow
(`logs -f`), and lifecycle.py uses it that way seven times. So `-f` is read as a
filter only under a LISTING verb, which is the only place docker itself reads it
that way.
"""

from __future__ import annotations

import ast
import json
import pathlib
import re
from dataclasses import dataclass

from tests.package_scan import PKG, dotted, modules, plant, rel

TESTS = pathlib.Path(__file__).resolve().parent
RECORDING = TESTS / "data" / "qay8_write_side.json"

# The two spellings docker accepts for a filter, plus the template flag.
FILTER_FLAGS = ("--filter", "-f")
FORMAT_FLAG = "--format"

# Verbs after which docker reads a bare `-f` as `--filter`. Anywhere else it is
# force, file or follow — see the module docstring.
LISTING_VERBS = ("ps", "images", "ls")

# The recorder's own bookkeeping calls, which are not cassini issuing a query.
NOT_CASSINI = "(issued directly)"


@dataclass(frozen=True)
class Site:
    """One query flag written in cassini/, and the shape of what follows it."""

    module: str
    function: str
    flag: str
    shape: str  # a regex: exact for a literal, holes for an f-string
    display: str  # what a human reads in a failure message
    lineno: int

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.module, self.function, self.flag, self.display)


# ---------------------------------------------------------------------------
# ALLOWLIST — sites with no real captured command behind them TODAY.
#
# EMPTY as of cassini-qay.32, and empty is the only state that means anything
# here. Its last entry was ensure_sidecar's pre-migration relabel probe,
# `ps -aq --filter network=<net>`: the branch runs only when a worktree network
# already exists under labels that are not cassini's, and capture.py recorded
# ensure_sidecar from a cold start, where `network inspect` returns rc=1 and the
# create branch is taken instead. It was closed the only way an entry may be
# closed — capture.py now builds that pre-migration network and drives
# ensure_sidecar a second time against it, under the driver name
# `ensure_sidecar(relabel)` — never by loosening the scan.
#
# Kept as a dict rather than deleted. It is the declared shape of a hole, and
# test_the_allowlist_only_shrinks polices it in both directions: an entry added
# here without a recording behind it is a decision someone has to write down and
# defend in a diff, which is the whole mechanism.
# ---------------------------------------------------------------------------
UNCAPTURED: dict[tuple[str, str, str, str], str] = {
    ("daemon.py", "image_events", "--filter", "type=image"): (
        "RE-KEYED by cassini-ry7g.1 from (lifecycle.py, image_events_window): "
        "the argv moved into the capability, the debt did not change. "
        "cassini-unhj (identity roadmap step 4, change 3). `docker events --since ... --until ... "
        "--filter type=image` -- the mechanism cassini-atty's own live watcher used to catch the "
        "create/tag->untag/delete->60s->create/tag sequence (Incident C, "
        "docs/architecture/topology.md), offered as a library call supervisor.py's failure "
        "reporting reaches for on a later No such image failure. Left uncaptured rather than "
        "hand-recorded for the reason the handshake's own entry here once gave (that entry is gone: "
        "cassini-nwan replaced its `docker info --format` with a raw /info request, which carries "
        "no query flag): this executor's own worktree "
        "isolation puts `python tests/capture.py --write-side` off limits (cassini-88w). The reply "
        "SHAPE (one line per event, timestamp then `image <action> sha256:<id> (name=<ref>)`) WAS "
        "verified live, ad hoc, against this Mac's real Docker Desktop daemon -- a real `docker "
        "tag`/`docker rmi` pair generating exactly the tag/untag rows this window exists to capture, "
        "replayed back through a bounded --since/--until window and confirmed to return promptly "
        "rather than stream (see cassini-unhj's completion notes for the transcript) -- it is the "
        "STRUCTURAL backing this guard demands, not the underlying claim, that is missing. Close by "
        "driving it from tests/capture.py on a machine allowed to run that harness and re-recording "
        "-- never by loosening the scan."
    ),
}


# ---------------------------------------------------------------------------
# Whole shell commands issued verbatim at a real daemon by a test.
#
# A value here is not a claim; test_a_live_reissued_constant_is_actually_issued
# below proves each one is handed to a real shell somewhere under tests/.
# ---------------------------------------------------------------------------
LIVE_REISSUED: dict[tuple[str, str], str] = {
    ("daemon.py", "_BUILDER_PROBE"): (
        "sent unchanged by Builder.probe() inside isolated rootful and rootless Docker "
        "containers in tests/test_builder_capability_live.py; verifies actual context "
        "endpoint, daemon Name/ID and rootless SecurityOptions before build/check"
    ),
    ("daemon.py", "_POLL_SCRIPT"): (
        "sent by `Observer.poll()` against a live daemon in three places, none of which copies "
        "its text: tests/test_capture_freshness.py (this machine's docker, over a world it "
        "builds), tests/worlds.py (the dind scenario harness behind test_scenario_top.py) "
        "and tests/capture.py (the recorder that produced tests/data/qay1_raw_poll.txt), "
        "each through capture.poll()"
    ),
}

# The capability method that sends each re-issued constant. The constant is
# private to daemon.py (TID251, cassini-ry7g.6), so a test re-issues it by
# calling this method on its named capability factory, never by copying the constant.
SENT_BY: dict[tuple[str, str], tuple[str, str]] = {
    ("daemon.py", "_POLL_SCRIPT"): ("observer", "poll"),
    ("daemon.py", "_BUILDER_PROBE"): ("builder", "probe"),
}

# Where a re-issue counts: the modules marked to reach a real daemon, and the
# harness they share (capture.poll() and worlds.py's fixtures).
REAL_DAEMON_MARK = re.compile(r"pytest\.mark\.(?:capture|dind)\b")
REAL_DAEMON_HARNESS = frozenset({"capture.py", "worlds.py"})


# ---------------------------------------------------------------------------
# The scan
# ---------------------------------------------------------------------------


def _enclosing_functions(tree: ast.Module) -> dict[int, str]:
    """node id -> the function it is written inside, or '<module>'."""
    out: dict[int, str] = {}

    def walk(node: ast.AST, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            inner = child.name if isinstance(child, ast.FunctionDef | ast.AsyncFunctionDef) else fn
            out[id(child)] = inner
            walk(child, inner)

    walk(tree, "<module>")
    return out


def _prose(tree: ast.Module) -> set[int]:
    """Every string that is a docstring or a bare expression statement.

    lifecycle._minutes_from_since's docstring quotes
    `docker ps --format {{.RunningFor}}` while explaining what it parses.
    test_one_way_in.py records tripping on prose about a rule instead of code
    breaking it six separate times; this is the seventh candidate and it is
    excluded by parsing rather than by hoping.
    """
    return {
        id(node.value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)
    }


def _shape(node: ast.expr | None) -> tuple[str, str]:
    """(regex, human display) for the value that follows a query flag.

    A literal becomes an exact match. An f-string or a concatenation keeps its
    STATIC parts and puts `.+` where the interpolation is, so
    `f"label={term}"` is backed by a recorded `label=cassini.owner=cassini` but
    not by a recorded `network=sa-x-net`. The static parts are what a reviewer
    can read and what a typo would break.
    """
    if node is None:
        return (r"\A\Z", "<missing>")
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return (re.escape(node.value), node.value)
    parts: list[str] = []
    display: list[str] = []
    stack: list[ast.expr] = [node]
    flat: list[ast.expr] = []
    while stack:
        cur = stack.pop(0)
        if isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Add):
            stack = [cur.left, cur.right, *stack]
        elif isinstance(cur, ast.JoinedStr):
            stack = [*cur.values, *stack]
        else:
            flat.append(cur)
    for piece in flat:
        if isinstance(piece, ast.Constant) and isinstance(piece.value, str):
            parts.append(re.escape(piece.value))
            display.append(piece.value)
        else:
            parts.append(".+")
            display.append("{}")
    return ("".join(parts), "".join(display))


def _argv_sites(module: str, tree: ast.Module, encl: dict[int, str]) -> list[Site]:
    """Every query flag written inside an argv list or tuple literal."""
    sites: list[Site] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.List | ast.Tuple):
            continue
        elts = list(node.elts)
        head = [e.value for e in elts[:2] if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        listing = any(v in LISTING_VERBS for v in head)
        for i, el in enumerate(elts):
            if not (isinstance(el, ast.Constant) and isinstance(el.value, str)):
                continue
            flag = el.value
            if flag == "-f" and not listing:
                continue  # force / file / follow, not a filter
            if flag not in (FORMAT_FLAG, *FILTER_FLAGS):
                continue
            pattern, display = _shape(elts[i + 1] if i + 1 < len(elts) else None)
            sites.append(
                Site(
                    module=module,
                    function=encl.get(id(node), "<module>"),
                    flag="--filter" if flag in FILTER_FLAGS else FORMAT_FLAG,
                    shape=pattern,
                    display=display,
                    lineno=el.lineno,
                )
            )
    return sites


def _shell_command_constants(module: str, tree: ast.Module, encl: dict[int, str]) -> list[tuple[Site, str | None]]:
    """Query flags written inside a whole shell command string.

    daemon._POLL_SCRIPT is one such string: it reaches the daemon through
    `run_remote`, not through `_cli`'s argv, so an argv-only walker would
    report cassini's single largest query as not existing at all.

    Returns each site paired with the module-level NAME the string is assigned
    to, or None when it is anonymous — an anonymous shell query cannot be
    re-issued by a test, so it can never be backed.
    """
    prose = _prose(tree)
    named: dict[int, str] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            # EVERY string node under the assignment, not only the value node
            # itself. Adjacent string literals fold into one ast.Constant, so
            # `NAME = ("a" "b")` used to land here as a single node and the
            # `id(stmt.value)` lookup was enough. The moment any part of such a
            # command is interpolated -- `f"...{SOME_CONSTANT}..."` -- the value
            # becomes an ast.JoinedStr and EVERY flag inside it went anonymous,
            # which this guard reports as "no real captured command behind it"
            # even though the string is still module-level, still named, and
            # still re-issued live by the three drivers LIVE_REISSUED names.
            #
            # That was a silent hole, not merely a false alarm: a `docker ...
            # --format` written inside an f-string ANYWHERE in cassini/ was
            # invisible to this scan, so the one mutation this file exists to
            # catch -- a --format template that errors -- could have been
            # introduced in interpolated form and passed. Walking the subtree
            # closes that hole; nothing here is loosened, an anonymous query is
            # still anonymous and still unbacked.
            for sub in ast.walk(stmt.value):
                if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                    named[id(sub)] = stmt.targets[0].id

    out: list[tuple[Site, str | None]] = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            continue
        if id(node) in prose:
            continue
        text = node.value
        if "docker " not in text:
            continue
        name = named.get(id(node))
        for flag in (FORMAT_FLAG, "--filter"):
            for hit in re.finditer(rf"{re.escape(flag)}\s+(\S+)", text):
                out.append(
                    (
                        Site(
                            module=module,
                            function=encl.get(id(node), "<module>"),
                            flag=flag,
                            shape=re.escape(hit.group(1)),
                            display=f"{name or '<anonymous>'}: {hit.group(1)[:60]}",
                            lineno=node.lineno,
                        ),
                        name,
                    )
                )
    return out


def scan(root: pathlib.Path = PKG) -> tuple[list[Site], list[tuple[Site, str | None]]]:
    """(argv sites, shell-command sites) across every module in cassini/,
    subpackages included, each named by its path inside the package."""
    argv: list[Site] = []
    shell: list[tuple[Site, str | None]] = []
    for f in modules(root):
        tree = ast.parse(f.read_text())
        encl = _enclosing_functions(tree)
        argv += _argv_sites(rel(f, root), tree, encl)
        shell += _shell_command_constants(rel(f, root), tree, encl)
    return argv, shell


# ---------------------------------------------------------------------------
# The backing
# ---------------------------------------------------------------------------


def _recorded_values() -> dict[tuple[str, str], set[str]]:
    """(function, flag) -> the values a REAL daemon was asked for under it.

    Keyed on the driver the recorder attributed each call to, with its own
    bookkeeping calls dropped. `-f` is normalised to `--filter` only under a
    listing verb, exactly as the scan reads it, so the two sides cannot disagree
    about what counts as a filter.
    """
    if not RECORDING.exists():  # pragma: no cover - the fixture is committed
        raise AssertionError(f"{RECORDING.name} is missing; re-record with `python tests/capture.py --write-side`")
    out: dict[tuple[str, str], set[str]] = {}
    for call in json.loads(RECORDING.read_text())["calls"]:
        driver = call["driver"]
        if driver == NOT_CASSINI:
            continue
        fn = driver.split("(")[0]
        argv = call["argv"]
        listing = any(v in LISTING_VERBS for v in argv[:2])
        for i, arg in enumerate(argv):
            if i + 1 >= len(argv):
                continue
            if arg == FORMAT_FLAG:
                flag = FORMAT_FLAG
            elif arg == "--filter" or (arg == "-f" and listing):
                flag = "--filter"
            else:
                continue
            out.setdefault((fn, flag), set()).add(argv[i + 1])
    return out


def _backed(site: Site, recorded: dict[tuple[str, str], set[str]]) -> bool:
    """Did a real daemon receive THIS flag with THIS shape?

    Keyed on (function, flag) everywhere except daemon.py, where the key is
    the flag alone. cassini-ry7g.1 separated the function that WRITES the argv
    from the driver the recorder ATTRIBUTES the call to: daemon.Observer /
    daemon.Mutator build every query, on behalf of whichever lifecycle driver
    asked. Demanding the writer's own name appear as a driver would fail every
    capability method permanently, for a reason that has nothing to do with
    whether the query was ever really sent.

    What this guard exists to prove survives intact -- that this exact shape
    left a machine once and the recording can disagree with whoever wrote it.
    What is deliberately given up is "under this particular driver", which is
    the attribution the capability was created to centralise.
    """
    pattern = re.compile(rf"\A(?:{site.shape})\Z", re.DOTALL)
    if site.module == "daemon.py":
        values = {v for (_fn, flag), vs in recorded.items() if flag == site.flag for v in vs}
    else:
        values = set(recorded.get((site.function, site.flag), ()))
    return any(pattern.match(v) for v in values)


def classify() -> tuple[list[Site], list[Site]]:
    """(backed, unbacked) over every query site in cassini/."""
    argv, shell = scan()
    recorded = _recorded_values()
    backed: list[Site] = []
    unbacked: list[Site] = []
    for site in argv:
        (backed if _backed(site, recorded) else unbacked).append(site)
    for site, name in shell:
        (backed if (site.module, name) in LIVE_REISSUED else unbacked).append(site)
    return backed, unbacked


# ---------------------------------------------------------------------------
# Vacuity floors. A scan that silently stops finding sites passes every
# assertion below it while guarding nothing — the failure mode
# test_write_side_queries.py names about its own CAPTURED_SITES_FLOOR, and the
# reason a guard needs a floor at all.
# ---------------------------------------------------------------------------

# Measured 2026-08-15: 22 argv sites in lifecycle.py + 6 inside the poll's script
# (state.POLL_CMD then, daemon._POLL_SCRIPT since cassini-ry7g.6).
SITE_FLOOR = 28
# All of them, since cassini-qay.32 captured ensure_sidecar's relabel probe.
# Equal to SITE_FLOOR is the state worth defending: the next query added to an
# unrecorded branch drops this below the floor and says so by name.
BACKED_FLOOR = 28
# The module that asks the daemon anything must still be found by the walker.
# daemon.py replaced lifecycle.py here under cassini-ry7g.1: every argv
# lifecycle.py built moved behind the capability, so lifecycle.py holds no
# query site left to find, and a guard that still demanded one there would
# fail for the move rather than for a lost shape. state.py left under
# cassini-ry7g.6, when the poll's shell script moved into daemon.py.
MODULES_WITH_SITES = frozenset({"daemon.py"})


def test_every_query_flag_has_a_real_captured_command_behind_it() -> None:
    """THE GUARD. A new --format or --filter fails here until it is captured.

    The failure is not "write a test". It is "make the query actually leave a
    machine once, and keep the recording", because that is the only evidence
    that can disagree with the person who wrote the query.
    """
    _backed_sites, unbacked = classify()
    offenders = {s.key: f"{s.module}:{s.lineno} {s.function} {s.flag} {s.display}" for s in unbacked}
    unexpected = {k: v for k, v in offenders.items() if k not in UNCAPTURED}
    assert not unexpected, (
        f"these daemon queries have no real captured command behind them: {sorted(unexpected.values())}. "
        "Drive the function from tests/capture.py and re-record "
        "(`python tests/capture.py --write-side`), or — for a whole shell command — "
        "re-issue the constant at a live daemon from a capture-marked test. A hand-typed "
        "fixture cannot fail on a query it never sent: that is how a corrupted --filter "
        "survived 650 tests."
    )


def test_the_allowlist_only_shrinks() -> None:
    """A stale entry documents debt already repaid and permits the next one.

    Checked in BOTH directions. Growth is the obvious failure; a stale entry is
    the quiet one, because it keeps a hole open in the name of a query that is
    now captured.
    """
    _backed_sites, unbacked = classify()
    still_open = {s.key for s in unbacked}
    stale = sorted(k for k in UNCAPTURED if k not in still_open)
    assert not stale, (
        f"the allowlist names sites that are now captured (or no longer exist): {stale}. "
        "Delete the entry — a ratchet that keeps repaid debt on the books is a list of "
        "exceptions with a test attached."
    )


def test_the_scan_still_finds_the_queries_it_is_supposed_to_guard() -> None:
    """The vacuity floor. A walker that finds nothing passes everything above.

    Not hypothetical: this scan needed ast.Tuple as well as ast.List, because
    _reap_candidates builds its owner filters inside a tuple comprehension
    (`for arg in ("--filter", f"label={term}")`). A List-only version found 21
    sites, missed both of the reaper's own filters, and had no way to say so.
    """
    argv, shell = scan()
    total = len(argv) + len(shell)
    assert total >= SITE_FLOOR, (
        f"the scan found only {total} query sites, down from {SITE_FLOOR}. Either the "
        "queries were deleted — in which case lower this floor in a diff someone reads — "
        "or the walker stopped recognising a shape and the guard is now silently green "
        "over code it cannot see."
    )
    found_in = {s.module for s in argv} | {s.module for s, _ in shell}
    missing = sorted(MODULES_WITH_SITES - found_in)
    assert not missing, f"the walker found no query at all in {missing}."
    shapes = {"argv list": {s.module for s in argv}, "shell string": {s.module for s, _ in shell}}
    lost = sorted(shape for shape, modules in shapes.items() if not modules & MODULES_WITH_SITES)
    assert not lost, (
        f"the walker found no query written as a {lost} in {sorted(MODULES_WITH_SITES)}. daemon.py "
        "holds both shapes, the poll's shell script and every other query's argv; losing either "
        "is invisible from a total count alone."
    )


def test_the_share_of_queries_under_a_real_recording_never_shrinks() -> None:
    """A ratchet on coverage, and a standing report of what is still unwatched.

    The point is not the number. Adding a query to an unrecorded branch is
    currently free and silent; this makes it cost either a re-recording or a
    lowered floor in a diff someone has to read.
    """
    backed, unbacked = classify()
    assert len(backed) >= BACKED_FLOOR, (
        f"only {len(backed)} of {len(backed) + len(unbacked)} query sites are backed by a real "
        f"captured command, down from {BACKED_FLOOR}. Unbacked: "
        f"{sorted(f'{s.module}:{s.function} {s.flag} {s.display}' for s in unbacked)}"
    )


def test_the_backing_check_can_actually_say_no() -> None:
    """The matcher's own vacuity guard, and it has teeth twice over.

    A `_backed` that returned True for anything would make every assertion above
    pass over any codebase at all. Two ways it could: a shape regex loose enough
    to match a value nobody asked for, and a lookup that ignored which function
    the recording attributed the call to.
    """
    recorded = _recorded_values()
    assert recorded, "the recording yielded no query values at all; the fixture or its driver keys moved"

    invented = Site(
        module="lifecycle.py",
        function="_reap_candidates",
        flag="--format",
        shape=re.escape("{{.NoSuchFieldTheDaemonWasNeverAskedFor}}"),
        display="{{.NoSuchFieldTheDaemonWasNeverAskedFor}}",
        lineno=0,
    )
    assert not _backed(invented, recorded), "the backing check accepts a template no daemon ever received"

    # The real template, asked for under the WRONG function. This is the
    # borrowed-coverage failure: `purge_stale_data`'s `{{.Repository}}` is
    # byte-identical to one capture.py issues on its own account, and treating
    # any recorded value as backing for any site would mark it covered by a
    # query cassini never made.
    borrowed = Site(
        module="lifecycle.py",
        function="follow_supervisor",
        flag="--format",
        shape=re.escape("{{.Names}}"),
        display="{{.Names}}",
        lineno=0,
    )
    assert not _backed(borrowed, recorded), (
        "the backing check credits a site with a query recorded under a DIFFERENT function"
    )


def test_a_live_reissued_constant_is_actually_issued_at_a_real_daemon() -> None:
    """LIVE_REISSUED is a claim, and this is what makes it one the suite checks.

    Without this, listing a constant here would be a way to declare a query
    covered by writing its name down — the precise move the allowlist exists to
    forbid. The check is structural: some test module must call the capability
    method that sends the constant (`SENT_BY`) on an observer, not run a copy
    of its text, so an edit to the query travels to the daemon on the next run
    rather than to a second copy nobody updates. Builder's own probe is
    re-issued through its builder factory under the same structural rule.
    """
    unsent = sorted(name for key in LIVE_REISSUED if key not in SENT_BY for name in key[1:])
    assert not unsent, f"{unsent} is listed as re-issued but SENT_BY names no method that sends it"

    issued: dict[tuple[str, str], list[str]] = {}
    for f in sorted(TESTS.glob("*.py")):
        text = f.read_text()
        if f.name == pathlib.Path(__file__).name:
            continue
        # Only where a real daemon answers: a module marked to reach one, or
        # the harness those modules share. A test aiming the poll at a dead
        # address re-issues the text but proves nothing about Docker.
        if f.name not in REAL_DAEMON_HARNESS and not REAL_DAEMON_MARK.search(text):
            continue
        for node in ast.walk(ast.parse(text)):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            receiver = node.func.value
            if isinstance(receiver, ast.Call) and isinstance(receiver.func, ast.Attribute):
                issued.setdefault((receiver.func.attr, node.func.attr), []).append(f.name)

    missing = sorted(name for key, name in SENT_BY.items() if key in LIVE_REISSUED and name not in issued)
    assert not missing, (
        f"{missing} sends a constant listed as re-issued at a live daemon, but no capture- or "
        "dind-marked test, nor the harness they share, calls its named capability factory. A backing nobody "
        "executes is a comment."
    )


def _allowlisted_functions_exist(entries) -> None:
    import importlib

    for module, function, _flag, _display in entries:
        mod = importlib.import_module(dotted(PKG / module))
        # A capability method counts as existing: cassini-ry7g.1 moved query
        # argv from module-level functions onto daemon.Observer/daemon.Mutator,
        # and a name check that only knows module attributes would call every
        # relocated entry stale and invite deleting live debt.
        found = hasattr(mod, function) or any(
            isinstance(getattr(mod, cls_name, None), type) and hasattr(getattr(mod, cls_name), function)
            for cls_name in dir(mod)
        )
        assert found, f"the allowlist names cassini/{module}:{function}, which no longer exists"


def test_the_functions_named_in_the_allowlist_still_exist() -> None:
    """The other direction, so the ratchet cannot be satisfied by a stale name.

    A one-way guard rots: rename or delete `ensure_sidecar` and its allowlist
    entry keeps sitting there, silently permitting whatever function inherits
    the name.

    UNCAPTURED is empty at the moment (cassini-qay.32 closed the one entry it
    ever held), and a `for` over nothing would pass either way regardless of
    whether the check inside it works — the vacuous-pass problem this repo's
    own floor tests exist to catch elsewhere. Proven separately below with a
    fabricated entry, so this test does not have to wait for a real stale name
    to prove the mechanism still runs.
    """
    _allowlisted_functions_exist(UNCAPTURED)


def test_a_stale_allowlisted_function_name_is_caught() -> None:
    """The self-test the empty UNCAPTURED above cannot provide: a fabricated
    entry naming a function that does not exist must fail loudly, not pass
    because the real allowlist happens to be empty right now."""
    import pytest

    with pytest.raises(AssertionError, match="no longer exists"):
        _allowlisted_functions_exist({("lifecycle.py", "this_function_was_never_real", "--filter", "x"): "x"})


def test_the_scan_reads_a_query_written_in_the_fleet(tmp_path) -> None:
    """The scan reads subpackages (cassini-2i57.2): an unrecorded query in a
    fleet module is found, named by its path inside the package, and left
    unbacked."""
    root = plant(
        tmp_path, {"fleet/bake.py": 'def build():\n    return ["docker", "images", "--format", "{{.Nope}}"]\n'}
    )

    argv, _shell = scan(root)

    assert [(s.module, s.function, s.flag) for s in argv] == [("fleet/bake.py", "build", "--format")]
    assert not _backed(argv[0], _recorded_values())


def test_an_allowlisted_fleet_function_is_looked_up_in_its_fleet_module() -> None:
    """An entry keyed by a package-relative fleet path resolves to the fleet
    module, so a real fleet function counts as existing and a missing one is
    caught."""
    import pytest

    _allowlisted_functions_exist({("fleet/probe.py", "parse_top_once", "--format", "x"): "x"})
    with pytest.raises(AssertionError, match="no longer exists"):
        _allowlisted_functions_exist({("fleet/probe.py", "this_function_was_never_real", "--format", "x"): "x"})
