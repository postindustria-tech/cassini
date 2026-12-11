"""The mirror and its manifest — files answering about the INPUT.

This is one of the two places where reading files is CORRECT under §2's rule.
Docker answers every question about NOW; files answer only the PAST and the
INPUT. The sync manifest is the INPUT: what was mirrored into the box last
time. §2 calls it "already correct", and it is — nothing here asks a file what
is happening right now.

This module also owns rsync's transport, which `runtime.py` deliberately did
NOT claim: its invariant covers daemon access and command EXECUTION, and rsync
is FILE transport. That residue was recorded as an obligation for this module
rather than left to be rediscovered.

Callers pass paths. They do not pass rsync options — a caller that supplies
`-az` means argv construction still lives at the call site, which is exactly
the shape lifecycle.py's docstring exists to reject.

cassini-1u9o: this module is now also the only one that removes anything from
the box mirror -- PRUNE_SH, prune_remote(), remote_tree_files() and sync_tree()
(the deletion half of "sync is the only thing that removes files", main.py's
own top-of-file comment) moved here from main.py, which used to build them
right next to the CLI it is structurally forbidden from being imported by
(tests/test_import_boundaries.py::test_nothing_imports_the_cli_module).
"""

from __future__ import annotations

import contextlib
import glob
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence

from cassini import manifest, repo, runtime, srccache
from cassini.fingerprint import source_fingerprint
from cassini.ui import DIM, WARN, note

# rsync options this module owns, verbatim from the call site they came from.
#
# NOTE: no --delete. It does nothing with --files-from; the caller's prune pass
# is what keeps the mirror honest. Do not "restore" it.
#
PUSH_OPTS = [
    "-az",
    "--no-owner",
    "--no-group",
    "--exclude=.git/",
    "--from0",
]
PULL_OPTS = ["-az"]

# rsync's remote shell, its `-e` value whenever a copy crosses to another
# machine: ssh with the bounds _run_remote() gives every ssh it builds
# (ConnectTimeout and BatchMode=yes, cassini-074f), read from their one
# definition in runtime.py with its measured reasoning. Without them a host
# that never answers held a copy until the OS gave up on the TCP connect (75 s
# on macOS) or, for a host that accepts and never speaks, forever; macOS
# openrsync's --timeout does not end that either, as it reports the stall and
# then waits for its ssh (cassini-u1yd). Only the connect is bounded: a copy
# whose session opened runs for as long as its work takes. One string, as
# `-e` takes one argument, which rsync splits on whitespace.
_RSYNC_SSH = f"ssh {shlex.join(runtime._SSH_BOUNDS)}"  # noqa: SLF001


# What must never travel to the box: history, a platform-specific virtualenv,
# bytecode, and the issue database, which is not the box's business.
_BOX_COPY_EXCLUDES = (".git", ".venv", "__pycache__", ".beads", ".mypy_cache", ".pytest_cache", ".ruff_cache")

# Where push_box_copy's rsync lands the tree, and therefore what an editable
# reinstall must point at (cassini-qay.14). Written with `~` because the
# REMOTE branch travels inside an SSH command string, where the remote user's
# shell expands it. The LOCAL branch (cassini-e5hy) expands it itself before
# use — no shell sits between subprocess and rsync's own argv there.
_BOX_ROOT = "~/cassini"


class NotASourceCheckout(RuntimeError):
    """Raised by push_box_copy() when `__file__` did not resolve into a real
    cassini checkout — cassini-068q.

    `root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))` is
    correct for an EDITABLE install, where `__file__` resolves inside the
    repo. For a WHEEL install (`uv tool install` without `--editable`) it
    resolves inside `site-packages/` instead, so `root` holds only the
    packaged `cassini/` module — no pyproject.toml, uv.lock,
    Dockerfile.supervisor, bin/, tests/, anything else the real repo has.

    push_box_copy()'s rsync runs `--delete`. Handed that incomplete root as
    its source, `--delete` does not just fail to update the box — it REMOVES
    every one of those files from the box's shared `~/cassini`, because they
    are absent from the (broken) source. Confirmed live: a box's own venv
    reinstall failed with "does not appear to be a Python project, as
    neither pyproject.toml nor setup.py are present" after exactly this rsync
    ran. Worse, the fingerprint stamp this function writes afterward is
    keyed on this same broken root's own content, so the poisoned tree then
    reports itself as current and no later call from the SAME broken install
    ever retries.

    This is deliberately a raise, not `contextlib.suppress`'d away like the
    rest of this function's housekeeping: a bad root is not a transient
    failure to shrug off, it is this module about to run `rsync --delete`
    over infrastructure other people's runs depend on. The one call site
    (`lifecycle.start_run()`) has no try/except around `push_box_copy()`, so
    this aborts the run outright — worse than a launch that proceeds, but far
    better than a launch that proceeds onto a box quietly missing its own
    pyproject.toml. A wheel install must switch to `uv tool install
    --editable .` before it can push to the box at all.
    """


def _assert_source_root(root: str) -> None:
    """The one check that makes cassini-068q's whole bug class unreachable.

    Deliberately narrow: it does not try to validate the WHOLE tree, only the
    one file whose absence is exactly what a wheel install's broken `root`
    looks like, and exactly what `--delete` would erase from the box first.
    """
    if not os.path.isfile(os.path.join(root, "pyproject.toml")):
        raise NotASourceCheckout(
            f"push_box_copy: refusing to sync from {root!r} -- no pyproject.toml there, so this is not a "
            "real cassini checkout (this is what a wheel install's __file__ resolves to: site-packages/, "
            "not the repo). Pushing this tree to the box with rsync --delete would erase pyproject.toml/ "
            "uv.lock/Dockerfile.supervisor/etc. from the box's shared copy. Use an editable install "
            "(`uv tool install --editable .`) to push to a box."
        )


def _box_stamp_path() -> str:
    """Where the last successfully pushed fingerprint is remembered LOCALLY.

    Under the user's cache dir, not the repo: it is a fact about THIS machine's
    relationship to the box, and committing it or syncing it to the box would
    make it a claim about somebody else.

    PER HOST. The first version wrote one `box-fingerprint`, so
    `REMOTE_TEST_HOST=other-box` would read a stamp written for the usual box,
    conclude the push was done, and leave the other machine silently without the
    code. That is the same defect fixed hours earlier by making the docker
    context per-host — "one context name that can point at a machine the caller
    did not ask for is the addressing bug this epic exists to end" — reintroduced
    in a cache path minutes later.

    cassini-0cz0: this file is no longer AUTHORITY for whether the box needs a
    push — see push_box_copy()'s own comment for why a per-machine note cannot
    answer a question about a shared, multi-writer destination. It is written
    only as a breadcrumb for a human reading this machine's cache dir; nothing
    reads it back to make a decision.
    """
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "cassini", f"box-fingerprint-{runtime.host()}")


# Names of the two files STAMPED INTO the box's own copy — not this machine's
# cache — the same "write it into the artifact, read it back" pattern
# images.assert_image_matches_source() already uses for the image's
# docker label (cassini-0cz0). Two files, not one, because they answer two
# different questions at two different costs: the fingerprint gates a cheap
# rsync, the deps fingerprint gates an expensive, MACHINE-WIDE reinstall
# (cassini-hnco — see push_box_copy()'s own comment on why that distinction
# is the fix, not a nicety).
_FINGERPRINT_FILE = ".cassini-fingerprint"
_DEPS_FINGERPRINT_FILE = ".cassini-deps-fingerprint"

# cassini-768z: the coordination point for the reinstall itself, not this
# machine's cache and not any one caller's source tree — it has to live
# INSIDE the box's own shared copy so that every actor with a claim on that
# ONE `uv tool install` pointer serializes against the SAME file, regardless
# of which worktree, which host (local vs ssh'd-in), or which process
# fired the reinstall. See _run_reinstall_locked()'s own docstring for what
# this does and, as importantly, does not fix.
_REINSTALL_LOCK_FILE = ".cassini-reinstall.lock"

# How long a caller waits for another session's in-flight reinstall to
# finish before giving up. Bounded, not indefinite: this runs synchronously
# inside lifecycle.start_run(), so an unbounded wait would turn one session's
# slow `uv` resolve into every other session's hung launch. A genuine
# dependency change is rare (this function's own gate on _deps_fingerprint()
# already restricts how often this path fires at all) and a single `uv tool
# install --reinstall --editable` of this one small package has never been
# observed to run anywhere near this long — 180s is headroom, not a tuned
# budget.
_REINSTALL_LOCK_TIMEOUT_S = 180

# uv's own installer drops the binary at $HOME/.local/bin, but that
# directory is not on PATH by default for the shell _run_remote() actually
# invokes -- a plain non-interactive `ssh host "cmd"` (the remote branch) or
# `bash -c "cmd"` (the local branch) neither sources .bashrc nor is a login
# shell, so neither picks up a PATH extension a human's own interactive
# shell would (cassini-qwv9). Confirmed live: identical bare PATH for a
# brand new identity and for sacirunner's own long-standing one, so this
# was always a landmine for BOTH -- just dormant for sacirunner, since
# _run_reinstall_locked() below only fires on a genuine dependency change,
# which is rare once installed. Every uv-invoking remote command in this
# module prepends this rather than assuming the box's shell config does.


def _read_box_file(box_root: str, name: str) -> str | None:
    """Read one small file OUT OF the box's own copy, over one round trip.

    This is the question cassini-0cz0 says a local stamp cannot answer: not
    "what did I last send" but "what does the box actually hold right now".

    A thin wrapper (cassini-v662, AR-02) over `runtime.read_box_file()` — the
    one shared implementation of "read a small file off the box, tolerating
    absence" — kept under this name because callers within this module
    already spell it this way and it costs nothing to keep the box_root/name
    split at this layer's call sites. `expand_tilde=True`: `box_root` on the
    REMOTE branch is the literal, unexpanded `~/cassini` (see `_BOX_ROOT`'s
    own comment), so runtime expands its leading home marker and quotes
    the remaining path as literal data.
    `box_root` is only ever `_BOX_ROOT` itself or its local
    `os.path.expanduser()`, never caller/attacker input.

    Any exception `runtime.read_box_file()` lets through (a transport failure,
    not just a missing file) is folded into `None` here too — an unreadable
    box (no file yet, a transient ssh failure) must fall through to a push,
    the same safe default an unreadable local stamp already had.
    """
    try:
        return runtime.read_box_file(f"{box_root}/{name}", expand_tilde=True)
    except Exception:
        return None


def _write_box_file(box_root: str, name: str, content: str) -> None:
    """Stamp `content` INTO the box's own copy, at `box_root/name`.

    Written AFTER the rsync that lands `box_root`, deliberately: that rsync
    runs with `--delete` and the source tree never carries this file, so
    stamping BEFORE would just have it removed by the very push it describes.

    Best-effort, like the rest of this module's housekeeping — a failed stamp
    here means the next call re-verifies from scratch, which is safe, not a
    failed run. `runtime.write_box_file()` (cassini-v662, AR-02) is the shared
    implementation; the `contextlib.suppress` stays HERE rather than moving
    into that shared function because this call site's best-effort policy is
    not universal — a caller that needs a failed write to surface gets that by
    not wrapping it. `expand_tilde=True` for the same reason `_read_box_file`
    passes it: `box_root` may be the unexpanded `~/cassini`.
    """
    with contextlib.suppress(Exception):
        runtime.write_box_file(f"{box_root}/{name}", content, expand_tilde=True)


def _deps_fingerprint(root: str) -> str:
    """Hash of ONLY the files that define what the box's venv installs.

    Deliberately narrower than `source_fingerprint()`. `uv tool install
    --reinstall` re-resolves dependencies from pyproject.toml/uv.lock alone
    (this module's own cassini-qay.14 history, see push_box_copy()) — every
    OTHER file `source_fingerprint()` covers (cassini/*.py, profiles/*.toml,
    bin/*, Dockerfile.supervisor) changes what the box's cron RUNS, which the
    rsync above already keeps current, without changing what a reinstall
    would produce. Gating the reinstall on the wider hash would fire it on
    every ordinary code edit — which is exactly the machine-wide side effect
    cassini-hnco reports, since that reinstall rewrites THIS machine's shared
    `cassini` install pointer whenever the box is this machine
    (`runtime.on_host(runtime.host())`).
    """
    h = hashlib.sha256()
    for name in ("pyproject.toml", "uv.lock"):
        with contextlib.suppress(OSError), open(os.path.join(root, name), "rb") as fh:
            h.update(name.encode())
            h.update(fh.read())
    return h.hexdigest()[:16]


def _run_reinstall_locked() -> subprocess.CompletedProcess:
    """Run the shared-pointer-repointing reinstall UNDER a lock scoped to the
    box, not to this caller — cassini-768z.

    cassini-hnco (see push_box_copy()'s own comment just above this call)
    restrained the reinstall to fire only on a genuine dependency change,
    which closed the common case: an ordinary code-only push no longer moves
    the box's one shared `uv tool install` pointer at all. What that fix left
    open, and what this one closes, is what happens on the rarer occasions
    the reinstall DOES fire: nothing serialized it against another actor on
    the same box doing the exact same thing at the exact same time. Two
    interactive sessions independently observing the same genuine dependency
    change (the ordinary case: every worktree on one machine shares the same
    pyproject.toml/uv.lock) could both decide to reinstall within the same
    window, and `uv tool install --reinstall` racing itself is not a
    reinstall that degrades gracefully into "merely late" the way a stale
    rsync does — it is two writers replacing one venv's site-packages at
    once, which is exactly the kind of half-written state an unrelated
    reader (the */15 reaper cron firing mid-swap, or a third session's own
    `cassini` invocation) can observe as an ImportError with no obvious cause.

    `flock`, not this process's own `fcntl` (contrast slots.wid_lock, which
    is right for a LOCAL mutex scoped to one machine's own filesystem): the
    REMOTE branch below runs this whole command over ssh, so the lock must
    be acquired and held BY THE BOX, in the same shell invocation that runs
    the reinstall, not by whichever Python process on whichever machine
    happens to have called this function. A box-local lock file is the one
    coordination point every actor sharing that box's install pointer can
    reach identically, whether they got there over ssh or, on the workload
    host itself, via a local `bash -c` — `runtime._run_remote()` already
    collapses both to "one shell command string", which is exactly what this
    needs.

    Bounded wait (`_REINSTALL_LOCK_TIMEOUT_S`), not `--exclusive` alone: a
    caller that cannot get the lock in time returns a non-zero
    CompletedProcess exactly like a reinstall that ran and failed, which
    `push_box_copy()`'s existing "never raises for this" handling already
    covers — it prints the existing warning and leaves the deps fingerprint
    unstamped so the next call retries, rather than wedging a launch behind
    another session's install forever.

    What this does NOT fix, and cassini-768z's own description says so: the
    box's cron still shares this SAME install location with every
    interactive session — this lock only serializes REPOINTING it against
    itself, it does not give the cron's own venv a separate pointer immune
    to being repointed at all. That fuller decoupling needs the cron's own
    invocation (crontab entry provisioned on the box, outside this
    checkout) to run from somewhere this module never touches, which is out
    of this module's reach and reported separately rather than attempted
    here.

    `--editable` is NOT unconditional, cassini-b2fp. It used to be, for a
    reason that predates this file's `on_workload_host()` split: before
    cassini-98u1, `push_box_copy()` derived its own root from `__file__`,
    which only resolves correctly for an editable install — so the process
    running this code had to BE editable for `push_box_copy()` to work at
    all. cassini-98u1 replaced that with `srccache.resolved_source_root()`
    (an independent git cache, decoupled from how THIS process is
    installed), so that reason is gone. What survives it, untouched, is a
    SECOND and entirely different reason, owned by fingerprint.py, not this
    function: the box's `*/15` reaper cron entrypoint
    (`/home/sacirunner/.local/bin/cassini reap`) is ITSELF an editable
    install pointing at `~/cassini/cassini`, specifically so the rsync this
    module already runs on every push is — on its own — enough to keep the
    cron's CODE current; only a genuine dependency change needs this
    heavier reinstall (cassini-qay.14). That fact is about the BOX's
    install, never about how this process resolves its own root, and
    cassini-98u1 never touched it.

    The two branches `box_root`/`_transport()` already distinguish two lines
    above `push_box_copy()`'s call into this function turn out to name
    exactly the two different pointers `--editable` can land on:

    - OFF the workload host (the documented, standard topology: a real
      client — a laptop, or the physical host — reaching the real box over
      ssh) this reinstall's target, `~/cassini`, is ALWAYS the box's own
      shared account — the same one the reaper cron reads from. It never
      touches the calling client's own, separate `cassini` install.
      `--editable` here costs the caller nothing and is the one thing
      keeping the cron's cheap rsync-refresh working — dropping it would
      regress cassini-qay.14, silently freezing the cron's code at whatever
      snapshot existed at the next dependency-triggered reinstall.

    - ON the workload host (either genuinely running there, or
      `CASSINI_LOCAL=1` simulating it for local dev/testing —
      `TestTheReinstallIsRestrainedToDependencyChanges`'s own cassini-hnco
      repro test, tests/test_file_consumers.py, already documents this exact
      branch as "the SAME machine every ordinary interactive session's
      `cassini` command resolves through") this reinstall's target IS the
      calling machine's own `~/cassini` — so forcing `--editable` here
      repoints the CALLER's OWN interactive `cassini` tool, silently
      undoing a user's explicit, standing decision to run a clean,
      non-editable install. Confirmed live (cassini-b2fp): reverted to an
      editable mirror at least 3 times in one day, once serving code that
      predated cassini-98u1/srccache.py entirely and caused a crash
      misdiagnosed as an unrelated bug.

    "On the workload host" here means the box is this machine,
    `runtime.on_host(runtime.host())` (cassini-2i57.43). On the workload host
    after placement pinned another machine for the run, the box is that
    machine, reached over ssh, so this is the first case: its own shared
    account, kept editable.
    """
    return runtime.reinstall_box_copy(
        _BOX_ROOT,
        lock_file=_REINSTALL_LOCK_FILE,
        wait_s=_REINSTALL_LOCK_TIMEOUT_S,
        editable=not runtime.on_host(runtime.host()),
    )


def push_box_copy() -> None:
    """Keep the box's own copy of cassini current with this source.

    The supervisor IMAGE already enforces this invariant properly — stamp the
    fingerprint, compare at launch, rebuild when it differs — and the box's
    ~/cassini copy had the same invariant with nothing enforcing it.
    cassini-03k.36 was closed by running an rsync by hand, and reopened within
    the hour: eight commits later the tree read 4fae41265c2320de and the box's
    reaper still 4fbea771a29ec1b6. Closing that ticket closed a symptom, because
    the drift is not an event — it recurs on every commit.

    That copy's only consumer is the */15 reaper cron, which is exactly the
    component that DESTROYS things, so a version of it from before today's rules
    is the drift that matters most.

    HERE rather than in lifecycle, and not by choice: two structural guards
    caught the first version — tests/test_file_consumers.py says rsync argv
    belongs to this module, and tests/test_import_boundaries.py refuses
    subprocess in lifecycle. Both were right, and the ratchets built earlier
    today caught their author within the hour.

    Incremental and idempotent, so the cost when nothing changed is one ssh
    round trip. Never raises FOR TRANSIENT FAILURES: this is housekeeping and
    an ssh hiccup or a failed rsync must not fail a run — the fingerprint in
    the reaper's own log stays the backstop, which is why it exists.

    TWO EXCEPTIONS to "never raises", both deliberate, and both because this
    function is one line away from an unrecoverable `rsync --delete`:

    * cassini-068q: a `root` that does not look like a real checkout
      (`_assert_source_root()` below) raises `NotASourceCheckout` instead of
      proceeding — silently deleting pyproject.toml/uv.lock/Dockerfile.
      supervisor etc. from the box's shared copy, then stamping the
      truncated result as "current" so nothing ever retries it, is not
      housekeeping to shrug off.
    * cassini-ockg: `runtime.verified_daemon()` raises `DaemonRefused` before
      any of that if the two transports do not agree on ONE rootless daemon.
      This is the "sync-that-deletes" write-side operation the identity
      roadmap names by name — an ssh hiccup that degrades a listing is
      housekeeping; `rsync --delete` reaching a daemon/box this process never
      confirmed is the destructive half `NotASourceCheckout` already exists
      to guard, one layer up. Failing this run outright is the cheaper
      mistake, for the same reason.

    cassini-0cz0 changed what "nothing changed" MEANS. It used to be answered
    by a LOCAL stamp file: "have I, this process, already sent the current
    fingerprint". That is not the question a shared destination needs
    answered — it says nothing about what a SECOND local tree did to the box
    since this one's stamp was written, and a box reverted by another writer
    stayed reverted forever, because the fast path never asked. Confirmed
    live: the box ran ~7-hour-stale code while its pusher's stamp still read
    "current". The fix follows the pattern `_assert_image_matches_source()`
    (lifecycle.py) already uses for the image: stamp the fingerprint INTO the
    artifact, read it back from the artifact, never trust a note kept beside
    it. Measured against the real box (worker-vm) before choosing this
    shape: a bare `ssh … cat <small file>` round trip costs ~0.43-0.53s,
    CHEAPER than the 0.82s this module's own prior version measured for a
    no-op rsync — so the box's own copy of the fingerprint is now the fast
    path, not an addition to it. This function's one production caller,
    `lifecycle.start_run()`, already pays several ssh round trips per launch
    immediately before this one (`_assert_image_matches_source()` chief among
    them), so there is no cadence to design here: every call verifies.
    """
    # cassini-ockg: checked BEFORE `root`/`_assert_source_root()` below — a
    # cheap, already-cached check (this function's one caller, start_run(),
    # verifies first) that this is one rootless daemon actually confirmed,
    # not merely addressed, before anything here can reach `rsync --delete`.
    runtime.verified_daemon()
    # cassini-98u1: resolved via srccache, never `__file__`. A wheel install's
    # own `__file__` resolves into site-packages, which is exactly the broken
    # root cassini-068q's check below exists to catch — but catching it isn't
    # a fix, it's a permanent crash for every wheel install. srccache always
    # hands back a real, current git checkout instead, so the crash and the
    # check both become unreachable in ordinary operation; the check stays as
    # defense-in-depth against srccache itself somehow returning a bad path.
    root = srccache.resolved_source_root()
    # cassini-068q: the ONE check that makes an incomplete `root` (formerly
    # reachable via a wheel install's __file__ resolving into site-packages/)
    # unreachable, before anything below gets a chance to rsync --delete it
    # over the box. Raises, deliberately — see this function's own docstring
    # for why that is the cheaper mistake here.
    _assert_source_root(root)
    # cassini-98u1: fingerprinted from the SAME resolved root the rsync below
    # actually reads from — computing it from this process's own (possibly
    # wheel-narrowed) `_root()` instead would stamp the box with a fingerprint
    # that never changes when origin does, since a local wheel install's own
    # content is frozen until reinstalled. That would make every push after
    # the first a silent no-op forever, exactly the "primitive is right in
    # isolation, call site's real value is wrong" failure this ticket's own
    # testing requirement exists to catch.
    fingerprint = source_fingerprint(root=root)
    stamp = _box_stamp_path()
    # `_BOX_ROOT` ("~/cassini") only expands on the REMOTE branch, where rsync's
    # own ssh hop runs it through the remote user's shell. Handed unexpanded to
    # the LOCAL branch (subprocess argv, no shell in between) it is a literal
    # tilde: rsync creates a directory named `~` instead of landing in the home
    # directory. Same routing question `_transport()` already answers for
    # rsync_push/rsync_pull — asked here rather than re-derived, because this
    # is the same "am I the box" fact, not a second one: whether this process
    # is on the box host() names (cassini-2i57.43).
    box_root = os.path.expanduser(_BOX_ROOT) if runtime.on_host(runtime.host()) else _BOX_ROOT

    if _read_box_file(box_root, _FINGERPRINT_FILE) == fingerprint:
        # The box itself says it already holds this fingerprint — not a note
        # that we sent it once. Refresh the local breadcrumb (a plain file
        # write, not a round trip) and skip both the rsync and the reinstall.
        #
        # cassini-068q: this is also why a once-poisoned box tree does not
        # self-perpetuate forever. `_assert_source_root()` above means EVERY
        # push that reaches this point (from any patched process) rsyncs from
        # a root that genuinely has pyproject.toml/uv.lock/Dockerfile.
        # supervisor/etc — `source_fingerprint()` hashes all of those, so a
        # patched process's real fingerprint is, for all practical purposes,
        # never equal to a stale, truncated-root fingerprint a pre-fix wheel
        # install once stamped (fewer files hashed, different content
        # entirely). The comparison above therefore already fails for a
        # poisoned box on the very next correctly-sourced push, which falls
        # through to the rsync below and restores it — no separate repair
        # path needed.
        with contextlib.suppress(OSError):
            os.makedirs(os.path.dirname(stamp), exist_ok=True)
            with open(stamp, "w") as fh:
                fh.write(fingerprint)
        return

    # cassini-lzgr/AR-05: this used to be ONE 95-line contextlib.suppress
    # (Exception) covering the rsync, the stamp writes, the deps fingerprint,
    # AND the reinstall -- so the one thing this function must never quietly
    # fail to do (cassini-0cz0's reported symptom: "the box ran ~7-hour-stale
    # code while its pusher's stamp still read current") sat inside the same
    # blanket that also hid genuine bugs in the housekeeping below it. Split
    # in two: (a) a narrow `except OSError` around the rsync/stamp-write
    # TRANSPORT calls below, which is the actual "an ssh hiccup or a failed
    # rsync must not fail a run" contract this function's own docstring
    # promises; (b) a separate, LOUD handler around the deps-fingerprint/
    # reinstall block, which prints on failure the same way the existing
    # `reinstall.returncode != 0` branch already does, rather than silently
    # discarding a bug in ITS OWN local logic the way the old blanket did.
    try:
        done = subprocess.run(
            [
                "rsync",
                "-az",
                "--delete",
                *[a for x in _BOX_COPY_EXCLUDES for a in ("--exclude", x)],
                *_transport(f"{root}/", f"{box_root}/", push=True),
            ],
            capture_output=True,
            text=True,
        )
        # Recorded only on SUCCESS. Stamping first would make one transient ssh
        # failure permanent: every later call would skip, and the box would sit
        # on old code with nothing ever retrying.
        if done.returncode == 0:
            os.makedirs(os.path.dirname(stamp), exist_ok=True)
            with open(stamp, "w") as fh:
                fh.write(fingerprint)
    except OSError:
        return
    if done.returncode != 0:
        return
    # Stamp the fingerprint INTO the tree that just landed — AFTER the
    # rsync, deliberately: that rsync runs with --delete and nothing in
    # the source tree carries this file, so writing it before would
    # just have this same push remove it again.
    _write_box_file(box_root, _FINGERPRINT_FILE, fingerprint)

    # cassini-qay.14's original reasoning: the rsync above refreshes
    # SOURCE, but does nothing for the venv's SITE-PACKAGES, resolved
    # from pyproject.toml/uv.lock at install time and never touched
    # again — so a dependency added there rsyncs fine while the
    # package that imports it never reaches the interpreter, and the
    # */15 cron starts failing with ImportError on every fire.
    #
    # cassini-hnco changed how that gets fixed. The original version
    # reinstalled unconditionally on every successful rsync — correct
    # about needing SOME trigger, wrong about which fingerprint should
    # fire it. `uv tool install --reinstall --editable {_BOX_ROOT}`
    # rewrites THIS MACHINE's shared `cassini` install pointer, and
    # when the box is this machine, box_root and every session's
    # own checkout are on the SAME machine sharing that ONE pointer —
    # confirmed live: an ordinary `cassini test` run on the workload
    # host re-pointed the Mac's own installed CLI at `~/cassini`, a
    # directory whose entire contract is "may be overwritten wholesale
    # by any other tree pushing here", mid-session, with no warning.
    # Gating on `_deps_fingerprint()` — verified against what the box
    # copy was last reinstalled FROM, not assumed from "the rsync
    # succeeded" — means an ordinary code-only edit (the common case:
    # every worktree on a shared machine has the same pyproject.toml/
    # uv.lock) rsyncs the box's source current without moving the
    # install pointer at all. It still moves on a genuine dependency
    # change, because the cron's venv genuinely needs it to; that
    # residual case is the same shared-single-pointer limitation this
    # ticket's own scope stops short of redesigning (the cron would
    # need its own install, decoupled from the interactive CLI's).
    #
    # cassini-768z: a genuine dependency change is rare but not
    # impossible while ANOTHER session on the same box is also
    # mid-reinstall for the same reason (every worktree here shares
    # one pyproject.toml/uv.lock) — `_run_reinstall_locked()` below
    # serializes the actual repoint against a lock scoped to the box,
    # not to this caller, so two such reinstalls queue instead of
    # racing each other's writes to the one shared venv. It does not
    # decouple the cron's own install from the interactive CLI's —
    # see that function's own docstring for why that residual stays
    # open.
    try:
        deps = _deps_fingerprint(root)
        if _read_box_file(box_root, _DEPS_FINGERPRINT_FILE) != deps:
            reinstall = _run_reinstall_locked()
            if reinstall.returncode != 0:
                # cassini-068q investigated raising here (the bug report's
                # own suggestion) and rejected it: `lifecycle.start_run()`
                # calls this with no try/except, so a raise would fail the
                # launch outright, and `test_a_failed_reinstall_does_not_
                # stamp_the_deps_fingerprint` (tests/test_file_consumers.
                # py) encodes the same "this function must not raise for
                # ITS OWN housekeeping" contract as a real, deliberate
                # test — not an oversight to override. What this bug
                # report actually found broken was that the reinstall
                # failing was ALSO the exact symptom of a poisoned tree
                # (`_assert_source_root()` above now catches that cause
                # before rsync ever runs, let alone a reinstall), so a
                # reinstall failure that still reaches this line is a
                # genuinely separate, likely transient fault (network,
                # disk, uv's own resolver) that a launch should survive.
                # To STDERR rather than print()'s stdout default, and
                # spelled out loudly, because this is the one signal that
                # explains an otherwise unattributable exit=1 later in the
                # same run if the cron's own site-packages stay stale.
                print(
                    f"[cassini] BOX VENV REINSTALL FAILED (rc={reinstall.returncode}) -- the box's cron "
                    f"venv may now be stale; a later, unrelated-looking exit=1 may trace back to this: "
                    f"{reinstall.stderr.strip()[:200]}",
                    file=sys.stderr,
                    flush=True,
                )
            else:
                _write_box_file(box_root, _DEPS_FINGERPRINT_FILE, deps)
    except Exception as exc:
        # LOUD, not suppressed: this is the housekeeping cassini-lzgr/AR-05
        # narrowed the old blanket suppress AWAY from, because a bug here is
        # not a transient transport hiccup the way the rsync above is — it is
        # this function's own logic failing to decide whether the box's venv
        # needs reinstalling at all, and the OLD blanket hid exactly that
        # class of bug as silently as it hid a real ssh failure. Same channel
        # and shape as the reinstall.returncode != 0 branch just above, so an
        # operator sees ONE kind of message for "the box's cron venv may now
        # be stale", not two.
        print(
            f"[cassini] BOX DEPS FINGERPRINT CHECK FAILED: {exc} -- the box's cron venv fingerprint "
            f"could not be verified, so a stale reinstall may go unnoticed until the next successful push.",
            file=sys.stderr,
            flush=True,
        )


class RemoteNotReady(RuntimeError):
    """Raised by remote_preflight() when the box isn't ready for this
    identity to run anything — cassini-qwv9.

    Reported: a second real identity sharing a box for the first time hit
    two box-side problems, each surfacing as a confusing failure deep inside
    unrelated work instead of a clear check up front — `uv: command not
    found` (rc=127) from push_box_copy()'s own reinstall step, and a raw
    PermissionError traceback from slots.provision() once the supervisor
    container was already running. Checked HERE, before either: this
    identity may simply never have had `uv` bootstrapped on this box, or may
    not belong to the group `base`'s run-slot directory is shared under —
    neither is fixed by retrying, and neither should cost a docker rebuild
    to discover.
    """


_UV_INSTALL_CMD = runtime.UV_INSTALL_COMMAND


def remote_preflight(base: str) -> None:
    """uv on PATH, base itself accepting a new sibling entry, and
    base/.slots writable, for the identity that will run on the box.

    uv missing is SELF-HEALED: it is a per-identity tool nobody else's
    account is affected by, so this installs it into this identity's own
    home the same way a human would, then re-checks. base and base/.slots
    not being writable are NOT self-healed -- fixing either means changing
    ownership/mode on a tree other identities already share, which is a
    box-owner decision, not this identity's to make for itself.

    `base` itself is checked SEPARATELY from `.slots`, not inferred from
    it -- cassini-qwv9's own reported instance was a PermissionError on a
    file this identity itself already owned inside base/.slots, but a
    LATER, distinct instance (the same identity, a different day) hit an
    identical PermissionError writing a sibling file directly into
    `/srv/sa-tests` (ensure_image()'s own `$dest.cassini-build-override.yml`,
    deliberately a SIBLING of the per-wid directory, never a file inside
    it -- see lifecycle.py's own comment on why). `.slots` being writable
    said nothing about that: it is a subdirectory this identity's own
    earlier runs already made writable for themselves, while `base` itself
    -- the directory a brand new sibling file must be created directly
    inside -- was never independently checked. Both failure classes raise
    RemoteNotReady naming exactly what's wrong and why "add this identity
    to the shared group" will NOT fix it (rootless Docker's container user
    namespace never presents an invoker's supplementary groups, so a merely
    group-writable directory is evaluated as "other" -- no write -- from
    inside the container, regardless of which Unix group the real identity
    belongs to on the host).
    """
    slots_dir = f"{base}/.slots"
    probe = runtime.probe_box_readiness(base)
    out = probe.stdout or ""
    problems = []
    if "UV_OK" not in out:
        print("[cassini] uv is missing for this identity on the box -- installing it now", file=sys.stderr, flush=True)
        install = runtime.install_box_uv()
        recheck = runtime.check_box_uv()
        if "UV_OK" not in (recheck.stdout or ""):
            problems.append(
                f"uv is not installed for this identity on the box, and installing it automatically failed -- "
                f"try by hand: {_UV_INSTALL_CMD} ({(install.stderr or '').strip()[:200]})"
            )
    for label, path in (("BASE", base), ("SLOTS", slots_dir)):
        if f"{label}_OK" not in out:
            problems.append(
                f"{path} is not writable by this identity -- ask the box owner to chmod it 1777 (sticky + "
                f"world-writable, matching /tmp's own convention for a tree several real identities share -- "
                f"group membership alone does not cross identities under rootless Docker)"
            )
    if problems:
        raise RemoteNotReady("the box is not ready for this identity:\n" + "\n".join(f"  - {p}" for p in problems))


def manifest_path(base: str, wid: str) -> str:
    """Where the previous sync's file list lives — OUTSIDE the mirrored tree.

    Kept in a sibling dir (not inside `<base>/<wid>/`) so it can never be
    picked up by the box-side `git add -A` the full-run wrapper does, and never
    trips a guard that walks the tested tree.
    """
    return f"{base}/.sa-manifests/{wid}"


def _transport(local: str, remote: str, *, push: bool) -> list[str]:
    """The source/dest pair, and the ssh hop when the workload host is remote.

    Note this asks whether this process is on the workload host
    (`on_workload_host()`, inside `runtime.on_host()`), not `is_on_box()`:
    since the KVM rebuild the tree lives in the VM, so from the physical
    host a local copy would mirror host-to-host and the machine that
    actually runs the tests would never receive it (cassini-03k.12).

    cassini-5e24: the remote branch calls `runtime.verified_daemon()` before
    reading `runtime.host()` -- mirroring `push_box_copy()`'s own existing
    call immediately before its own raw rsync, one layer up. This is the ONE
    real, unguarded rsync-transport-construction site the ticket's disease
    scan found (`push_box_copy()` already guards its own separate raw rsync;
    every other `host()` call site is either already behind
    `verified_daemon()`'s existing blanket precondition or display-only).

    Deliberately NOT a hostname comparison (a prior attempt at this exact fix,
    ae8db75, compared `host()` against a hardcoded `WORKLOAD_HOSTNAME` and was
    reverted within the hour -- it refused `REMOTE_TEST_HOST=worker-a-vm`,
    a legitimately different, differently-named workload VM the user runs on
    purpose). `verified_daemon()` asks the daemon that actually answers,
    never a name: a rootful daemon disagreeing across both transports is the
    structural signature of landing on the wrong (bare-metal) machine,
    regardless of what `host()` happens to be spelled. No hostname constant,
    allowlist, or per-profile config is introduced here, and none is needed --
    the same check works unmodified for any number of arbitrarily-named boxes.

    The hop is `_RSYNC_SSH`, bounded at connect (cassini-u1yd). The handshake
    refuses a box that never answers before any copy starts; the bound ends
    the copy of a box that stopped answering after it.

    Local only when this process is on the box `host()` names,
    `runtime.on_host(runtime.host())`, the question `runtime._run_remote()`
    asks for the same box (cassini-2i57.43). A full run started on the
    workload host and placed on another machine mirrors its tree there, over
    the hop. Asking `on_workload_host()` alone copied it into the workload
    host's own run root, beside a launch that then ran there too.
    """
    if runtime.on_host(runtime.host()):
        return [local, remote] if push else [remote, local]
    runtime.verified_daemon()
    hop = ["-e", _RSYNC_SSH]
    addressed = f"{runtime.host()}:{remote}"
    return [*hop, local, addressed] if push else [*hop, addressed, local]


def rsync_push(root: str, dest: str, *, files_from: str | None = None) -> None:
    """Mirror the worktree to the box.

    Still a real copy even on the workload host: the snapshot isolates a run
    (especially the full-run wrapper's git-reconstruction) from concurrent
    edits to the live worktree. That is not a cross-machine concern, so it
    stays even when local — only the transport changes.
    """
    args = ["rsync", *PUSH_OPTS]
    if files_from:
        args += [f"--files-from={files_from}"]
    args += _transport(f"{root}/", f"{dest}/", push=True)
    subprocess.run(args, check=True)


def _merge_replacing(src: str, dest: str) -> None:
    """Move everything under `src` into `dest`, ATOM by atom, never leaving
    `dest` observably short of content it already had.

    A whole-subtree `os.rename(src, dest)` is the fast path and is what runs
    for every name `src` holds that `dest` does not yet have — one syscall,
    all-or-nothing, so a concurrent reader of `dest` either still sees nothing
    by that name or already sees the complete thing, never a partial tree
    mid-copy. That fast path is unavailable, by POSIX's own rule, whenever
    `dest`'s entry of the same name already exists AND is a non-empty
    directory (`rename(2)` returns ENOTEMPTY) -- which is exactly the case
    that matters most here: a run directory (`test-results/innet_*`) a caller
    is actively polling because it is STILL GROWING across repeated pulls of
    the same in-progress run. For that case this recurses one level and moves
    each leaf across with `os.replace()`, which is atomic for a single file
    (create-or-overwrite, no unlink-then-create window) and never touches the
    parent directory node at all -- so `test-results/innet_X/` itself is never
    removed, recreated, or otherwise absent from a directory listing while
    this runs; it only ever gains files, one atomic replace at a time.
    """
    os.makedirs(dest, exist_ok=True)
    for name in os.listdir(src):
        s = os.path.join(src, name)
        d = os.path.join(dest, name)
        if os.path.isdir(s) and not os.path.islink(s):
            if os.path.lexists(d):
                _merge_replacing(s, d)
            else:
                os.rename(s, d)
        else:
            os.replace(s, d)


def _land_atomically(tmp: str, target: str, *, is_dir: bool) -> bool:
    """Publish a fully-pulled temp tree/file at `target`, without ever making
    `target` observably empty or missing content it already had.

    `tmp` is always a directory (`tempfile.mkdtemp()`'s own return) whether
    this pull was for a directory or a single file, so `is_dir` — the same
    flag the caller already derived from `remote_path`'s trailing slash — is
    what tells the two apart; `tmp`'s own shape cannot (a single-file pull
    still leaves `tmp` holding one file, not being one).

    `tmp` and `target` MUST share a filesystem — the whole point is that
    `os.rename()`/`os.replace()` are single-syscall atomic swaps ONLY within
    one mount, which is why the caller builds `tmp` as a sibling of `target`
    (`tempfile.mkdtemp(dir=...)` against `target`'s own parent), not the
    platform temp dir, which can and does live on a different filesystem
    (e.g. tmpfs) than a worktree checked out on disk. Cleanup of `tmp` itself
    is the caller's job (a `finally` around the whole pull), not this
    function's — `os.rename()` below already moves it out from under itself
    in the common case, and duplicating a second rmtree here for the other
    branches only to have the caller redo it is one thing fewer to keep in
    sync between two functions.

    `target` not existing at all is the easy, common case (the first pull of
    a brand new run, or of a target repo's first-ever sync): one rename lands
    the whole tree (or the one file) in place, complete or not there at all,
    never observed half-built. `target` already existing — a second pull of
    an in-progress run whose `test-results/` already holds an earlier poll's
    files, or a coverage.json/htmlcov overwrite — routes through
    `_merge_replacing()` (directories) or `os.replace()` (a single file,
    already atomic with no merge needed) instead, which gives the same
    guarantee.
    """
    if is_dir:
        names = os.listdir(tmp)
        if not names:
            # Nothing came back this call. Landing an empty `tmp` here would
            # fabricate `target` as an empty directory purely as a side
            # effect of this function's own temp-dir dance, on a call that
            # copied nothing — a target that did not exist before this call
            # must not exist after it either (cassini-2y18's own contract:
            # "nothing arrived" must stay tellable apart from "arrived empty").
            return False
        if not os.path.lexists(target):
            os.rename(tmp, target)
        else:
            _merge_replacing(tmp, target)
        return True
    # A single-file pull: `tmp` is a throwaway directory holding at most one
    # file (the pulled artifact, named like `target`'s own basename).
    names = os.listdir(tmp)
    if not names:
        return False
    os.makedirs(os.path.dirname(target) or ".", exist_ok=True)
    os.replace(os.path.join(tmp, names[0]), target)
    return True


def rsync_pull(remote_path: str, local_path: str, *, local_source: bool = False) -> bool:
    """Fetch one artifact path back from the box.

    `local_source` copies from this filesystem (a fleet archive) using the
    same atomic landing path, without consulting the run host or daemon.

    Never raises for rsync's own transport failures: a non-zero exit is
    turned into `False`, never propagated as an exception. It does NOT wrap
    the filesystem calls around that transport -- `os.makedirs`,
    `tempfile.mkdtemp`, or `_land_atomically`'s `os.rename`/`os.replace` --
    so an environmental failure at the local end (no permission on `parent`,
    a full disk, a missing `rsync` binary) still raises `OSError` rather than
    returning `False`. Callers that need this to be unconditionally safe
    against local filesystem faults must catch that themselves; this
    function only absorbs the remote/transport side.

    Returns whether anything actually arrived. It used to return None and throw
    the CompletedProcess away, so it kept neither the exit code nor the transfer
    list and could not report either -- a pull from a path that does not exist,
    or from a box that refused the connection, was indistinguishable from a run
    that produced no output (cassini-7k4l).

    DIAGNOSTIC ONLY, as of cassini-8aob -- this return value is not, and must
    never again become, load-bearing for whether local test-results/ may be
    attributed to a run. cassini-2y18 (a false NEGATIVE: a second, otherwise-
    successful pull of an already-synced target reads as "nothing arrived")
    and cassini-wico (a false POSITIVE: an unrelated pre-existing local
    directory makes an empty pull read as "arrived") are two DIFFERENT ways
    this signal can be wrong, found on two different call sites of the SAME
    function within one day of each other -- proof that patching this
    signal's own accuracy is an unbounded chase, not a fix. The real arrival
    question -- "do the directories a verified manifest names as its own
    exist locally" -- is answered directly by results.attributed_results(),
    against the manifest's own results_dirs, never by this function's rc/
    itemize/os.path.exists heuristics. Callers may still print this value for
    its diagnostic wording ("was anything transferred at all"), but nothing
    may gate on it for attribution.

    Still never turns a plain transport failure into an exception, and that
    part is not a compromise: callers pull as a courtesy and a failed pull
    must not fail someone's run. A return value tells them without taking
    that away -- for the transport. It is not a blanket promise against
    every OSError this function's own local filesystem calls can raise (see
    above).

    `-i` itemizes, printing one line per transferred file. That is the only
    thing in rsync's output that distinguishes "nothing to copy" from "copied
    everything"; a zero exit says both. Non-zero is a transport failure and a
    different fact again, reported here as "nothing arrived" because nothing
    did -- the caller that needs to tell them apart reads stderr.

    An empty itemize list is ALSO what a target already fully synced by an
    earlier, successful call to this same function produces -- rsync has
    nothing new to move, so it prints nothing, byte-for-byte the same output
    as "the box has nothing at all" (cassini-2y18). Those are opposite facts:
    one means the caller's target is missing, the other means it is exactly
    where the caller left it. A returncode of 0 already means rsync itself
    confirmed local matches remote (that comparison is what decided there was
    nothing to send), so falling back to "does the target exist locally" for
    this one case tells them apart without a second network round trip --
    this module never runs with `--delete` (see PULL_OPTS/PUSH_OPTS above), so
    a target that exists locally after a clean rsync run is never a leftover
    this call itself would have removed.

    LANDS ATOMICALLY (cassini-2amt) -- rsync never writes directly into
    `local_path` any more. It writes into a throwaway sibling directory
    (`tempfile.mkdtemp(dir=...)` against `local_path`'s own parent, so it is
    guaranteed to share a filesystem with the real target -- `os.rename()` is
    only a single atomic syscall within one mount), and `_land_atomically()`
    publishes the result. A caller polling `local_path` while a pull is in
    flight used to see rsync's own file-by-file writes directly: a brand new
    run directory (`test-results/innet_*`) existing but visibly EMPTY, or
    holding a handful of its eventual hundreds of files, for as long as the
    transfer took -- confirmed by timing a synthetic several-thousand-file
    pull (tests/test_rsync_pull_atomic.py): torn for roughly 15% of samples
    taken by a busy-polling reader for the transfer's whole duration. That
    directory was never observed EMPTY of PRE-EXISTING content -- this module
    has never run `--delete` -- but "exists yet visibly incomplete" is close
    enough to "the run's results are gone" for a human polling it live to
    draw the same false conclusion cassini-2amt's own report did. Landing via
    `os.rename()`/`os.replace()` instead means a name a reader did not
    already see either does not exist yet or is already whole; a name it DID
    already see (an in-progress run's directory, growing across repeated
    polls of the same box-side path) is merged in file-by-file without the
    directory NODE itself ever being removed or recreated, so it is never
    absent from a listing mid-pull either.

    `--link-dest` against the existing `local_path`, when there is one,
    keeps this cheap: rsync hardlinks any file the temp copy would otherwise
    need to fetch but that IS already present, byte-for-byte, at the real
    target, rather than re-transferring it. Without this, every repeated
    poll of a long-running suite would re-download the whole of
    `test-results/` from scratch each time, because the temp directory rsync
    actually writes into starts out empty on every call -- the one thing
    this module's own delta-transfer used to get for free by writing
    straight into the already-synced target.
    """
    is_dir = remote_path.endswith("/")
    target = local_path.rstrip("/") if is_dir else local_path
    parent = os.path.dirname(os.path.abspath(target)) or "."
    os.makedirs(parent, exist_ok=True)
    # Best-effort: a temp dir from a call that never reached its own `finally`
    # (the process killed, not merely an exception) leaves debris named
    # exactly like this one — sweep it before it accumulates sibling to
    # `target` forever. Age-gated (5 minutes), NOT "every name that matches":
    # `cassini status` and an in-flight `cassini test`/`run` can legitimately
    # pull the same worktree's reports concurrently, each with its own live
    # temp dir of this same name pattern — deleting one from under a transfer
    # that is still actually running would be a new race of this function's
    # own making. No real pull here takes anywhere near 5 minutes; only a
    # genuinely abandoned temp dir is old enough to qualify. Never fatal: a
    # permission hiccup here must not block the pull that follows.
    cutoff = time.time() - 300
    for stale in glob.glob(os.path.join(parent, ".cassini-pull-*")):
        with contextlib.suppress(OSError):
            if os.path.getmtime(stale) < cutoff:
                shutil.rmtree(stale)
    tmp = tempfile.mkdtemp(dir=parent, prefix=".cassini-pull-")
    try:
        if is_dir:
            tmp_dest = f"{tmp}/"
            link_dest = ["--link-dest", os.path.abspath(target)] if os.path.isdir(target) else []
        else:
            tmp_dest = os.path.join(tmp, os.path.basename(target) or "artifact")
            ref_dir = os.path.dirname(os.path.abspath(target)) or "."
            link_dest = ["--link-dest", ref_dir] if os.path.isfile(target) else []

        source = [remote_path, tmp_dest] if local_source else _transport(tmp_dest, remote_path, push=False)
        args = ["rsync", "-i", *PULL_OPTS, *link_dest, *source]
        done = subprocess.run(args, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            return False
        itemized = any(line.strip() for line in done.stdout.splitlines())
        landed = _land_atomically(tmp, target, is_dir=is_dir)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if itemized:
        return True
    return landed or os.path.exists(target)


# rsync's own I/O timeout for rsync_pull_tree, in seconds: a copy that moves
# no data for this long is to be given up as failed rather than hold the
# fleet's cron controller forever. macOS openrsync does not end a copy on it:
# it reports "poll: timeout" and goes on waiting for its ssh, which ends only
# on its own (measured for cassini-074f and cassini-u1yd), so there the
# connect bound in _RSYNC_SSH is what ends a host that never answers. GNU
# rsync, which the fleet's controller runs on Linux, was not measured.
TREE_PULL_IO_TIMEOUT_S = 300


def rsync_pull_tree(
    host: str,
    remote_dir: str,
    local_dir: str,
    *,
    remote_sudo: bool = False,
    filters: Sequence[str] = (),
    regular_only: bool = False,
) -> str | None:
    """Copy the directory `remote_dir` on `host` into `local_dir`. None when
    the copy completed, else why it did not.

    `filters` are rsync's own filter options (`--include=...`,
    `--exclude=...`), passed as given and matched first to last, with
    patterns anchored at `remote_dir`: the archive copies a run root's
    results and leaves its caches and source behind (cassini-9rx5.44).

    With `remote_sudo`, rsync's far end runs as root (`--rsync-path='sudo -n
    rsync'`), for a tree whose files containers wrote under uids the login
    user cannot read (cassini-9rx5.23). `-n`: a sudo that would ask for a
    password fails at once with its own message, instead of waiting out the
    I/O timeout.

    The fleet's results archive (cassini/fleet/archive.py, cassini-9rx5.5)
    copies a temporary server's run roots home before the server is deleted,
    and a deletion waits on this answer, so it differs from rsync_pull() on
    purpose in two ways:

    - `host` is an argument. The fleet copies from several machines in one
      process, so it cannot address them through runtime.host(), the one
      process-wide REMOTE_TEST_HOST every other transport here uses; nor does
      it ask runtime.verified_daemon(), which vouches for that one host.
    - A non-zero exit is reported naming `host`, with rsync's last stderr
      line, never folded into "nothing arrived". A partial copy is a failed
      copy.

    The ssh hop is `_RSYNC_SSH`, so a host that never answers fails the copy
    within the connect bound (cassini-u1yd); a copy that is moving data has
    no overall bound.

    It merges into whatever an earlier call left in `local_dir` (no
    --delete, like every rsync in this module), so a retried copy only moves
    what changed.
    """
    os.makedirs(local_dir, exist_ok=True)
    args = [
        "rsync",
        *PULL_OPTS,
        *(["--no-links", "--no-specials", "--no-devices"] if regular_only else []),
        f"--timeout={TREE_PULL_IO_TIMEOUT_S}",
        *filters,
        *(["--rsync-path=sudo -n rsync"] if remote_sudo else []),
        "-e",
        _RSYNC_SSH,
        f"{host}:{remote_dir.rstrip('/')}/",
        f"{local_dir.rstrip('/')}/",
    ]
    try:
        done = subprocess.run(args, capture_output=True, text=True, check=False)
    except OSError as exc:
        return f"rsync could not start: {exc}"
    if done.returncode == 0:
        return None
    tail = (done.stderr.strip().splitlines() or ["no output"])[-1]
    return f"rsync from {host} exited {done.returncode}: {tail}"


def rsync_push_tree(host: str, local_dir: str, remote_dir: str) -> str | None:
    """Copy the directory `local_dir` on this machine into `remote_dir` on
    `host`. None when the copy completed, else why it did not.

    `rsync_pull_tree()`'s push sibling, for the one caller that ships a tree
    TO a machine it names (cassini-2i57.19): the bake's supervisor source,
    the checkout of cassini's main the controller's cache holds, sent to the
    builder whose rootless daemon builds the image from it. The repository
    is private, so the builder cannot fetch the commit itself; the tree the
    image builds from is the tree the bake's fingerprint was computed over.

    `host` is an argument for the same reason the pull's is (cassini-9rx5.5):
    the bake addresses a machine of its own, not the one REMOTE_TEST_HOST
    pins for this process. The hop is `_RSYNC_SSH`, so a host that never
    answers fails the copy within the connect bound; a copy that is moving
    data has no overall bound. PUSH_OPTS applies, so no `.git` travels and
    ownership is not copied -- the modes are, which BuildKit keys a COPY on.
    """
    args = ["rsync", *PUSH_OPTS, "-e", _RSYNC_SSH, f"{local_dir.rstrip('/')}/", f"{host}:{remote_dir.rstrip('/')}/"]
    try:
        done = subprocess.run(args, capture_output=True, text=True, check=False)
    except OSError as exc:
        return f"rsync could not start: {exc}"
    if done.returncode == 0:
        return None
    tail = (done.stderr.strip().splitlines() or ["no output"])[-1]
    return f"rsync to {host} exited {done.returncode}: {tail}"


def describe_target(dest: str) -> str:
    """How to name the destination in output, honestly.

    The banner used to print `{host()}:{dest}` unconditionally, so a purely
    local copy announced itself as going to worker-vm. Small, but it is the
    same class as a launch banner printed after attaching: output that states
    something the code did not do. Anyone debugging "why is my tree not on the
    box" would have been reading a line that says it is.
    """
    return dest if runtime.on_workload_host() else f"{runtime.host()}:{dest}"


def scp_bytes(data: bytes, remote_path: str) -> None:
    """Thin wrapper (cassini-v662, AR-02): the implementation now lives at
    `runtime.scp_bytes` — the declared owner of everything that touches the
    box. Kept under this name because every other module in this codebase
    (and this module's own tests, via `monkeypatch.setattr(sync, ...)`)
    already imports/patches it as `sync.scp_bytes`.
    """
    runtime.scp_bytes(data, remote_path)


def read_remote(remote_path: str) -> bytes:
    """Thin wrapper (cassini-v662, AR-02) over `runtime.read_remote` — see
    `scp_bytes`'s own docstring for why this name stays here.
    """
    return runtime.read_remote(remote_path)


# --clean only. Distinguishing box-GENERATED files from sync RESIDUE needs a rule,
# not a hand-kept list: anything the repo would gitignore is output the box made for
# itself (the on-demand /schemas/ cache, logs/, coverage, .tox venvs) and must
# survive; anything else absent from the manifest was put there by an older sync and
# is residue. Plus the mirror's own infrastructure, which the repo knows nothing about.
#
# cassini DOES still write run-state files directly into the mirror root/workdir
# (the claim this comment used to make -- "nothing writes run-state files any
# more", cassini-03k.7.1 -- was FALSE: cassini-5j42 found the full sweep silently
# deleting them). Both names below are cassini-invented filenames a target repo's
# own .gitignore has no reason to know about (results.py's cassini-qnur note
# confirms this for manifest.json specifically), so `repo.gitignored()` never
# spares them and the sweep prunes them as ordinary residue on the very next
# launch that reuses this worktree's box directory:
#   - manifest.MANIFEST_NAME  ("manifest.json"): supervisor.py's manifest.write()
#     writes it directly to `workdir`, which for a run over ssh IS this mirror
#     root (`dest = f"{base}/{wid}"`, reused for a worktree's entire lifetime).
#     Losing it destroys the sole identity-verified record of what the PREVIOUS
#     run did (cassini-8aob) -- silently, since the sweep runs before the NEXT
#     run's own work even starts.
#   - the slice junit reports (lifecycle.slice_report_name(run_id)):
#     lifecycle.run_slice_supervised() appends `--junitxml={workdir}/<that name>`
#     to the slice container's argv, and that container bind-mounts `workdir` --
#     the SAME mirror root -- so pytest writes the report there while the slice
#     is live. A concurrent second sync_tree() against that same worktree (the
#     sweep runs on every `cassini test`/`cassini run` BEFORE the new command
#     starts) can delete a still-in-flight sibling slice's report out from under
#     it, forcing a false "collected 0, executed 0" red on an otherwise-fine run.
#     The name is keyed on run_id (cassini-ksd2): it used to be one fixed
#     ".cassini-slice.xml" shared by every slice of a worktree, which is how a
#     dead slice came to be graded by its predecessor's report.
#   - the PRESERVED records of displaced runs (manifest.displaced_name(run_id),
#     cassini-98i4 leg A): `manifest.write()` copies the record it is about to
#     overwrite aside under a run-scoped name in the SAME mirror root. That
#     copy exists precisely because the original was already destroyed once, so
#     letting the next launch's sweep delete it would close the loss the copy
#     was taken to prevent -- cassini-5j42's mechanism landing on the one file
#     with no third copy anywhere.
#   - manifest.RUN_STARTED_NAME ("run-started.json", cassini-cuhw): the marker
#     supervisor.run() writes into `workdir` before anything else, so a run
#     whose supervisor is killed mid-command still says it started. It is the
#     ONLY record such a run leaves, and the next launch of the worktree sweeps
#     this root before its own supervisor writes a new marker; unprotected, a
#     launch that then fails early leaves `cassini status` nothing to name the
#     dead run with (cassini-9nau). Sparing the name is not reading it: the
#     marker's one reader is still main.remote_run_started().
#   - the supervisor's logs (cassini-p1dx): the run's own log
#     (supervisor.supervisor_log_name(run_id), tee'd from the moment the
#     command starts and named by `cassini status` when the supervisor dies),
#     the latest-run pointer (supervisor.SUPERVISOR_LOG_NAME, a symlink), and
#     the image-events window (supervisor.image_events_log_name(run_id)).
#     They used to survive only where the target repo happened to ignore
#     `*.log`; elsewhere the next launch deleted a dead run's log, and a
#     sibling launch could delete a live run's log while it was being written.
#
# ONE rule spares every per-run file (cassini-3y1j): the slice reports, the
# displaced records, the run logs and the image-events logs. A path is spared
# only when the WHOLE path, relative to the mirror root, is the kind's prefix, a
# run id in the shape launch.launch() mints it (uuid.uuid4().hex: 32
# lower-case hex), and the kind's suffix. So a run's own files survive, and a
# middle that is not a run id, a suffix after the id, a copy below the mirror
# root, or a file inside a directory named like a per-run file is still swept:
# a run writes none of those. The slice reports and displaced records used to
# be spared by their start and end only, which also spared, for example, a
# file inside a directory named ".cassini-slice-x/". The fixed names (the
# manifest, the marker, the pointer) are exact names in CLEAN_PROTECT_NAMES.
#
# The displaced prefix and suffix are read from `manifest`, their one owner,
# which this module already imports. The slice and log literals are spelled
# here: lifecycle.py imports this module (`sync_mod`, for push_box_copy()) and
# supervisor.py imports lifecycle.py, so importing either back would be an
# import cycle tests/test_import_boundaries.py forbids. The run-id shape cannot
# be imported for the same reason. TestSyncTreeSparesEveryPerRunFileByItsRunId
# (tests/test_sync_tree_full_sweep_default.py) names its files with the four
# real name functions and takes its run ids from the real launch(), so a drift
# on either side fails it.
#
# Retention: a run's records are kept for as long as the mirror root exists,
# logs included. The clean-up removes sync residue and never a run's record;
# that is one rule for every name above, and no family gets a bound of its own.
# Not the reaper's TTL either: the reaper acts on Docker resources it owns, and
# a file's age cannot tell a live run's log from a dead run's. Measured on
# 2026-11-23 on worker-a-vm, the busiest box: 121 run logs held 10 MB, against
# 155 MB of slice reports kept the same way.
CLEAN_PROTECT_NAMES: tuple[str, ...] = (
    manifest.MANIFEST_NAME,
    manifest.RUN_STARTED_NAME,
    ".cassini-supervisor.log",
)
RUN_ID_PATTERN = "[0-9a-f]{32}"
PER_RUN_NAME_RE = re.compile(
    "|".join(
        f"{re.escape(prefix)}{RUN_ID_PATTERN}{re.escape(suffix)}"
        for prefix, suffix in (
            (".cassini-slice-", ".xml"),
            (manifest.MANIFEST_DISPLACED_PREFIX, manifest.MANIFEST_DISPLACED_SUFFIX),
            (".cassini-supervisor-", ".log"),
            (".cassini-image-events-", ".log"),
        )
    )
)


def clean_sweep_protects(path: str) -> bool:
    """Whether the full sweep must spare `path` (relative to the mirror root).

    One predicate rather than three membership tests at the call site:
    cassini's run-state files are protected for ONE reason -- the box wrote
    them and the repo's manifest cannot know about them -- and a second copy of
    that rule is how a name gets added to one list and forgotten in the other.
    """
    return path in CLEAN_PROTECT_NAMES or PER_RUN_NAME_RE.fullmatch(path) is not None


# Never walked: the box's reconstructed repo, plus caches/venvs (gitignored anyway —
# skipped for speed, since .tox and .git alone hold six figures of files).
FIND_SKIP_DIRS = (
    ".git",
    ".tox",
    ".venv",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".uv-cache",
    "node_modules",
    "htmlcov",
    "__pycache__",
)


# Removes each listed path, its orphaned __pycache__ entry, and any directory the
# removal emptied. Reads the NUL-separated list on stdin — hence bash, not sh: the
# box's /bin/sh is dash, whose `read` has no -d. No `set -e`: several steps are
# legitimately allowed to fail (already-gone file, non-empty parent). Deleted paths
# go to stderr (for the human), the count to stdout (checked by the caller).


def prune_remote(dest: str, paths: list[str], label: str, *, dry_run: bool = False) -> None:
    """Delete `paths` (relative to dest) on the box, reporting each one.

    Loud on failure: a prune that silently no-ops is exactly the defect this replaces.
    """
    if not paths:
        return
    payload = b"".join(p.encode("utf-8", "surrogateescape") + b"\0" for p in paths)
    if dry_run:
        note(f"would prune {len(paths)} stale file(s) from the mirror ({label}):", WARN)
        for p in paths:
            print(f"    {p}", file=sys.stderr)
        return
    note(f"pruning {len(paths)} stale file(s) from the mirror ({label}):", WARN)
    # The script reads the file list on stdin, so the list travels as a box-side temp
    # file while the script itself is passed inline to bash -c.
    lst = f"/tmp/sa-prune-{os.getpid()}"
    scp_bytes(payload, lst)
    r = runtime.prune_mirror_files(dest, lst)
    print(r.stderr, file=sys.stderr, end="")
    removed = int(r.stdout.strip().splitlines()[-1])
    if removed != len(paths):
        note(f"{len(paths) - removed} of them were already absent from the mirror", DIM)


def remote_tree_files(dest: str) -> list[str]:
    """Every file in the mirror, minus the cache/venv trees --clean must never walk."""
    r = runtime.mirror_files(dest, FIND_SKIP_DIRS)
    return [p[2:] for p in repo.split0(r.stdout) if p.startswith("./")]


def sync_tree(
    root: str,
    base: str,
    wid: str,
    *,
    prune: bool = True,
    clean: bool = True,
    dry_run: bool = False,
    include: tuple[str, ...] = (),
) -> None:
    """Mirror the worktree to the box AND remove what no longer exists locally.

    `include` (cassini-g3sf) is a profile's `[tool.cassini.sync] include` globs,
    passed straight through to `repo.git_manifest()` — this function does not
    interpret them itself, it only carries them past the two other things that
    read the mirrored set below: the full sweep's `remote_tree_files()`/
    `repo.gitignored()` pair must still treat a mirrored-but-ignored path as
    "not stale" (`live = set(current)` already includes it, since it came back
    from `git_manifest()`), and `push_box_copy()` (a separate, unconditional
    mirror path for cassini's own source) has no analogous need for one. The
    default, an empty tuple, reproduces exactly the file set `git_manifest()`
    always produced — no include means no behaviour change.

    rsync alone cannot do the removal here: `--delete` is silently INERT when the
    transfer is driven by `--files-from`, because rsync only deletes inside
    directories it was asked to transfer, and a file list never asks for one
    (see PUSH_OPTS/this module's own module docstring above). `push_box_copy()`
    sidesteps the same constraint by not using `--files-from` at all — a full
    unconditional mirror every time — and this is the manifest-diff mechanism
    that grew because THIS path cannot copy that trick outright (the transfer
    here is a `--files-from` push by necessity: rsync must not even attempt to
    stat() a path a caller never listed).

    clean=True (the default since cassini-jwj0) sweeps every path physically present
    on the box that is neither in the current file list nor a protected cache/output
    (`remote_tree_files()` + `repo.gitignored()`), the same real-mirror guarantee
    `push_box_copy()` already proves for cassini's own source. clean=False instead
    computes `stale` as the set difference between the PREVIOUS sync's manifest and
    the current file list — an INCREMENTAL, chain-dependent mechanism that can only
    ever detect a file present in last time's manifest and absent from this time's
    list. It cannot detect or clean drift that entered any other way: a gap before
    the manifest mechanism existed, a manual/bypass rsync (cassini-03k.36 proved this
    happens), or simply an old destination directory whose first manifest postdates
    content already sitting there. Since `worktree_id()` reuses the SAME box
    directory for a worktree's entire lifetime, staleness that enters once via any of
    those gaps is PERMANENT under clean=False — cassini-jwj0 found this live: a file
    `git rm`'d locally still existed on the box, and a guard test that correctly
    failed against it locally kept passing on the box.

    Measured (cassini-jwj0): `remote_tree_files()`'s `find` and the manifest read it
    replaces cost the SAME one ssh/bash round trip either way (~0.4-1.0s against a
    ~2000-file mirror on the actual box, latency-dominated, not size-dominated); the
    diff against `live`/`gitignored()` after either is local and cheap. Defaulting to
    the full sweep therefore adds no extra network round trip on the critical path of
    every `cassini test`/`cassini run` sync — clean=False remains available (`cassini
    sync --no-clean`) for a caller that has measured its own tree is the exception.

    The manifest is written LAST, and only if the prune succeeded — a prune that blew
    up must not advance the record of what the mirror holds, or the files it failed to
    delete become invisible to every later sync.
    """
    dest = f"{base}/{wid}"
    blob = repo.git_manifest(root, include=include)
    current = repo.split0(blob)

    if not dry_run:
        with tempfile.NamedTemporaryFile("wb", delete=False, prefix="sa-files-") as f:
            f.write(blob)
            flist = f.name
        try:
            runtime.ensure_box_directory(dest)
            # Still a real copy even on the workload host: this snapshot isolates
            # a run (esp. the full-run wrapper's git-reconstruction) from concurrent
            # edits to the live worktree — not a cross-machine concern, so it stays
            # even when local. Only the transport changes.
            rsync_push(root, dest, files_from=flist)
        finally:
            os.unlink(flist)

    if prune:
        live = set(current)
        if clean:
            found = [p for p in remote_tree_files(dest) if p not in live and not clean_sweep_protects(p)]
            generated = repo.gitignored(root, found)
            stale = [p for p in found if p not in generated]
            prune_remote(dest, stale, "full sweep", dry_run=dry_run)
        else:
            previous = repo.split0(read_remote(manifest_path(base, wid)))
            stale = [p for p in previous if p not in live]
            prune_remote(dest, stale, "gone from the worktree", dry_run=dry_run)
    if not dry_run:
        scp_bytes(blob, manifest_path(base, wid))
