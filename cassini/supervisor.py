"""The payload that runs INSIDE a supervisor container, and owns one run.

## Why a container instead of a process tree

A run used to be `setsid bash` on the box. Nothing outside that box could see
it, which is why "is this run live?" had to be answered by `pgrep` — and why
the answer got re-implemented four times in places that could not import each
other.

A supervisor container answers the same question with `State.Running`, from the
daemon, identically for the monitor, the ATTACH check and the reaper. Its exit
code is durable on the daemon regardless of what happens to the Mac, the ssh
connection, or whoever was watching.

## The ordering here is load-bearing

    1. acquire a run slot   (may WAIT — this is dead time)
    2. run the suite        (this is the work)
    3. write the manifest and record the exit code

The slot wait happens inside the supervisor, BEFORE work begins. That is
exactly the dead time the reaper's clock must exclude: the box's previous
reaper measured age from container start, swept in the queue wait and the image
build, and reaped live runs mid-suite. So the work containers this launches
carry the honest one-hour expiry, while the supervisor's own expiry has to
cover wait + build + run.

## Cleanup is not in a trap

`trap cleanup EXIT` cannot fire on SIGKILL or a host panic, which is where
every leak in this system comes from. Nothing here relies on this process
running cleanup code at all: the slot is released by the kernel when the fd
closes, and leftovers are removed by the NEXT run's clean-at-start, which acts
on labels that survive a reboot in Docker's own store.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import NamedTuple

from cassini import (
    daemon,
    labels,
    lifecycle,
    manifest,
    model,
    profile,
    results,
    runenv,
    sidecar,
    slices,
    slots,
    state,
)
from cassini.runtime import verified_daemon

# The supervisor's own expiry must cover queue wait + image build + the run, so
# it is deliberately looser than the work containers' honest hour. It is a
# backstop against a wedged supervisor, not a measure of how long work takes.

# cassini-sk6l: the ONE durable place a full run's own stdout/stderr lands,
# beside manifest.MANIFEST_NAME in the same workdir -- so a reader who already
# has the manifest (or just knows this name) can find the run's own output
# even after the container that produced it has been reaped. Hidden, like
# lifecycle.slice_report_name()'s own file, because it is cassini's own
# bookkeeping, not a suite artefact a reader would otherwise expect to see.
#
# cassini-x5ap: this is now the "latest run" POINTER, not a file `tee` ever
# opens directly -- `run()` writes each run's own output to a run-id-named
# file (`supervisor_log_name(run_id)`) and best-effort re-aims a symlink at
# this fixed name to that file after the run completes. Before this, `tee`
# opened this exact path with no `-a`, so a second sequential run of the SAME
# worktree silently TRUNCATED the first run's entire persisted log -- the one
# artefact test-results/'s own timestamped, retained directories never lose.
#
# cassini-ihks: x5ap left every READER on this fixed name on purpose ("keeps
# working unchanged"), and that is what it cost -- `cassini logs <run_id>`
# followed this symlink for a run that had no log of its own and printed
# ANOTHER run's suite results as the named run's. This name is now what it
# says it is and nothing more: a LATEST-RUN POINTER, valid to read only when
# the caller has no run id to be specific with, and only when the answer
# discloses that it may belong to a different run. A reader holding a run id
# must call supervisor_log_name(run_id) instead -- pinned package-wide by
# tests/test_guards_identity_free_reads.py.
SUPERVISOR_LOG_NAME = ".cassini-supervisor.log"


def supervisor_log_name(run_id: str) -> str:
    """The relative, run-scoped filename `run()` tees THIS run's own
    stdout/stderr into (cassini-x5ap).

    Keyed on run_id -- already the one identity threaded everywhere else in
    this codebase for exactly this purpose (manifest.run_id, the
    `cassini.run-id` label, main.py's own resolve/verify logic) -- rather than
    a timestamp, so it can never collide with a concurrent or prior run's own
    file and needs no extra bookkeeping to stay unique.

    PUBLIC as of cassini-ihks, and privately named (`_supervisor_log_name`)
    before it. x5ap made the WRITER run-scoped and deliberately left every
    READER on the fixed pointer name, which is precisely how `cassini logs
    <run_id>` came to serve a different run's output: main.py had no
    supported way to ask "which file is THIS run's own". It does now, and
    there is still exactly one function that decides the answer -- the name
    changed, a second copy did not appear.
    """
    return f".cassini-supervisor-{run_id}.log"


def _update_latest_log_symlink(workdir: str, run_log_name: str) -> None:
    """Best-effort: re-aim the fixed-name pointer (SUPERVISOR_LOG_NAME) at
    `run_log_name`, atomically, so every existing reader of the fixed path
    keeps resolving to whichever run's log is now current.

    Symlink-swap via a temp name + os.replace(), the same atomicity reasoning
    as manifest.write()'s own tempfile+os.replace() -- so nothing downstream
    ever observes the fixed name missing or half-written. Deliberately never
    touches `run_log_name` itself: the file a PRIOR run wrote is never opened,
    truncated, or unlinked by a later run -- only this pointer moves.

    Failure here (a read-only workdir, a filesystem with no symlink support)
    must not turn a captured log into a lost run, same reasoning as
    `_tee_command`'s own degrade-gracefully contract -- best-effort, logged,
    never raised.
    """
    link_path = os.path.join(workdir, SUPERVISOR_LOG_NAME)
    tmp_link = f"{link_path}.tmp-{os.getpid()}"
    try:
        if os.path.lexists(tmp_link):
            os.unlink(tmp_link)
        os.symlink(run_log_name, tmp_link)
        os.replace(tmp_link, link_path)
    except OSError as exc:
        print(
            f"[supervisor] could not point {SUPERVISOR_LOG_NAME} at this run's own log {run_log_name}: {exc}",
            flush=True,
        )
        try:
            os.unlink(tmp_link)
        except OSError:
            pass


def image_events_log_name(run_id: str) -> str:
    """The relative, run-scoped filename `run()` writes THIS run's own
    captured `docker events --filter type=image` window into, beside
    SUPERVISOR_LOG_NAME's own run-scoped file and manifest.MANIFEST_NAME in
    the same workdir -- only ever written when the persisted log names atty's
    own failure shape (_IMAGE_FAILURE_MARKERS below), so its presence already
    means "look here first" (cassini-unhj, identity roadmap step 4, change 3).

    cassini-x5ap: previously a FIXED constant (IMAGE_EVENTS_LOG_NAME,
    ".cassini-image-events.log") opened via `open(dest, "w")` -- the identical
    truncate-on-fixed-path shape as SUPERVISOR_LOG_NAME, found by that bug's
    own codebase-wide disease scan and migrated alongside it in the same fix:
    a second sequential run of the same worktree that also captured an
    image-events window would otherwise silently destroy the first run's own.
    No reader anywhere in this codebase opened that fixed name directly
    (grepped; only manifest.image_events_path, a free-form field, ever named
    it), so unlike SUPERVISOR_LOG_NAME this needed no back-compat symlink --
    the constant was simply retired in favour of this run-scoped name.
    """
    return f".cassini-image-events-{run_id}.log"


# atty's own observed failure text (docs/architecture/topology.md,
# Incident C, its transcript byte-for-byte) -- the raw daemon error a
# tag-destroyed-mid-run failure surfaces as, deep inside compose, from the
# full-run branch's OWN persisted log.
_IMAGE_FAILURE_MARKERS = ("No such image", "pull access denied", "manifest unknown")


def _now_rfc3339() -> str:
    """Current UTC time, RFC3339 Z-suffixed -- the one format `docker events
    --since`/`--until` reliably parses. Verified live (cassini-unhj): an
    otherwise-valid local-time string with a `+HHMM` offset (no colon) fails
    Go's own RFC3339 parser one character short of valid; `+HH:MM` or a bare
    `Z` both work. Z-suffixed UTC sidesteps the whole offset-formatting
    question rather than getting it right by construction."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _log_mentions_image_failure(log_path: str) -> bool:
    """Whether `log_path` (this run's own persisted stdout/stderr,
    cassini-sk6l) contains atty's own observed failure text.

    Best-effort: an unreadable log reads as "no marker found", never raises
    -- this gates a DIAGNOSTIC extra (the docker-events window below), never
    the run's own recorded outcome.
    """
    try:
        with open(log_path, errors="replace") as fh:
            content = fh.read()
    except OSError:
        return False
    return any(marker in content for marker in _IMAGE_FAILURE_MARKERS)


def _read_text(path: str) -> str | None:
    """A file's whole text, or None when it cannot be read at all.

    The same best-effort contract `_log_mentions_image_failure()` above makes,
    factored so the two readers of this run's own artifacts fail identically.
    None is a distinct answer from "" on purpose: an empty file was read and
    said nothing, an unreadable one was never consulted, and cassini-5lzl is
    entirely about not conflating those.
    """
    try:
        with open(path, errors="replace") as fh:
            return fh.read()
    except OSError:
        return None


def should_grade_gate_steps(*, slice_suite: str | None) -> bool:
    """Whether this invocation is one the repo's declared gate steps apply to.

    A SLICE is not. `cassini test <suite>` runs pytest against one directory;
    it never invokes the repo's gate script at all, so the security audit that
    script performs genuinely did not run and genuinely was not supposed to.
    Grading a slice against the full gate would record every one of them
    ABSENT and turn them red -- which is cassini-ihks's exact shape one field
    over: a slice's own perfectly healthy state, rendered through the full
    run's lens and filed as a false green's opposite.

    A named predicate rather than an inline `if not slice_suite`, so the rule
    has one statement a test can address directly.
    """
    return slice_suite is None


def _evidence_for(step: profile.GateStep, *, workdir: str, results_dirs: Sequence[str]) -> tuple[str | None, str]:
    """The text a step is graded against, and where it came from.

    A step that declares a `report` is graded on THAT FILE and nothing else --
    never falling back to the log. The fallback would silently grade a
    different question than the profile asked, and a step whose declared
    evidence never arrived is exactly the "nothing says it ran" case that must
    stay visible.

    Searched in this run's OWN results directories first (the manifest's
    before/after diff already proved those are its own), then the workdir
    itself, and nowhere else -- a broader search could pick up a neighbouring
    run's file, which is the misattribution disease cassini-8aob closed for
    suite reports.
    """
    if step.report:
        for rel in results_dirs:
            text = _read_text(os.path.join(workdir, "test-results", rel, step.report))
            if text is not None:
                return text, f"read {step.report} from test-results/{rel}"
        text = _read_text(os.path.join(workdir, step.report))
        if text is not None:
            return text, f"read {step.report} from the run directory"
        return None, f"the declared evidence file {step.report} was not produced by this run"
    return None, ""


def grade_gate_steps(
    steps: Sequence[profile.GateStep],
    *,
    workdir: str,
    results_dirs: Sequence[str],
    log_path: str | None,
) -> tuple[dict, ...]:
    """One verdict per DECLARED gate step, from this run's own evidence.

    cassini-5lzl. cassini does not invoke these steps -- the repo's own
    `run_command` already does, and `run_all_tests.sh` has invoked
    `./scripts/security-audit.sh` since af74a1769. What was missing is that
    nothing here ever NOTICED: the step writes no `*.json`, so
    `results.summarize()` had nothing to loop over and said nothing at all,
    pass or fail, for over two months of green runs.

    Graded HERE, on the box, immediately after the command exits, because
    this is the only moment the evidence and the reader coexist. The log and
    the results directory both die with the container; the verdict written
    into the manifest does not (`main.reconcile()`'s own recorded lesson that
    a pointer to a log is advice that outlives nothing).

    ABSENT is a first-class verdict, not an error case. Two of the three
    branches in salesagent's own audit block print no success line at all, so
    "this run's evidence says nothing either way" is reachable, ordinary, and
    NOT the same claim as "it failed". Both are non-clean; only one of them
    describes the step's own result.

    Best-effort throughout, in the direction of caution: anything this cannot
    read grades ABSENT with a detail naming why, never PASSED. A step that
    could not be checked has not been shown to pass.
    """
    if not steps:
        return ()
    log_text: str | None = None
    if log_path:
        log_text = _read_text(os.path.join(workdir, log_path))

    out: list[dict] = []
    for step in steps:
        if step.skip_reason:
            out.append(
                {
                    "name": step.name,
                    "verdict": profile.GateVerdict.SKIPPED.value,
                    "detail": step.skip_reason,
                }
            )
            continue

        if step.report:
            text, detail = _evidence_for(step, workdir=workdir, results_dirs=results_dirs)
        elif log_text is None:
            text, detail = (
                None,
                (
                    "this run captured no log to grade against"
                    if log_path is None
                    else f"this run's own log ({log_path}) could not be read"
                ),
            )
        else:
            text, detail = log_text, "graded against this run's own log"

        if text is None:
            out.append({"name": step.name, "verdict": profile.GateVerdict.ABSENT.value, "detail": detail})
            continue

        # Display styles are not evidence; keep the patterns and stored text intact.
        text = re.sub(r"\x1b\[[0-9;:]*m", "", text)

        # Failure first. A log can legitimately carry both signals (a retry, a
        # per-package line), and a step that said FAILED anywhere in its own
        # output did not pass.
        if step.fail_pattern and re.search(step.fail_pattern, text, re.MULTILINE):
            out.append(
                {
                    "name": step.name,
                    "verdict": profile.GateVerdict.FAILED.value,
                    "detail": f"matched fail_pattern; {detail}",
                }
            )
        elif step.pass_pattern and re.search(step.pass_pattern, text, re.MULTILINE):
            out.append({"name": step.name, "verdict": profile.GateVerdict.PASSED.value, "detail": detail})
        else:
            out.append(
                {
                    "name": step.name,
                    "verdict": profile.GateVerdict.ABSENT.value,
                    "detail": f"neither its pass nor its fail signal was observed; {detail}",
                }
            )
    return tuple(out)


def run_environment(*, wid: str) -> dict[str, str]:
    """The environment the box-side payload used to export around a run.

    Carried over line by line from bin/salesagent-remote-run, WITH its comments,
    because those comments are the only reason the omission was diagnosable when
    it broke two suites.
    """
    return {
        # TWO compose invocations read this, and they disagree — which is why
        # the old payload's one-line comment ("unique stack per worktree") is
        # true of one and false of the other:
        #
        #   scripts/test-stack.sh cmd_up()  exports COMPOSE_PROJECT_NAME=
        #       "adcp-test-$$" UNCONDITIONALLY, so the app STACK is pid-named
        #       (observed: adcp-test-30) no matter what we set.
        #   run_all_tests.sh dc()           passes -p "$COMPOSE_PROJECT_NAME",
        #       so the TEST RUNNER honours it (observed on the box:
        #       sa-602eec0b-tests-run-..., project=sa-602eec0b, service=tests).
        #
        # So this export is load-bearing for the runner and inert for the stack.
        # Without it run_all_tests.sh:58 falls back to `adcp-innet-$$` and the
        # runner stops being identifiable per worktree.
        "COMPOSE_PROJECT_NAME": wid,
        # "short-circuits the guard on the box (no recursion)" — otherwise a run
        # on the box can re-enter the remote wrapper.
        "REMOTE_TEST_ACTIVE": "1",
        # cassini-6f3k (GH #8): run_all_tests.sh mints its own results-directory
        # name from a bare `date` -- no -u of its own -- so the stamp is named
        # from whatever TZ the process that ran it happened to see. Pinned here
        # rather than left to the repo's own script hygiene: this is the ONE
        # environment cassini itself controls for a full run (merged as
        # `{**os.environ, **run_environment(wid=wid)}`, so this wins over
        # whatever ambient TZ the box's own shell exports), and it must stay
        # UTC regardless of what a target repo remembers to do with its own
        # date calls -- a repo that forgets -u should still get a
        # UTC-consistent name from a cassini-launched run.
        "TZ": "UTC",
        # run_all_tests.sh's `tox -p -o > >(tee tox.log) 2>&1` connects tox's
        # stdout to a pipe, not a tty — so CPython block-buffers it by default.
        # Observed live: quiet_for climbed monotonically for 18 straight
        # minutes across a genuinely busy 4-suite run because nothing was ever
        # flushed to the pipe cassini's log tail reads, then the whole run's
        # output arrived in one burst. This makes the child flush per line
        # instead, which is what cassini's log-tail-derived facts (.suite,
        # quiet_for) assume is already true.
        "PYTHONUNBUFFERED": "1",
        # cassini-uchu: a full run's own test image is built entirely by the
        # target repo's own script (run_all_tests.sh / docker-compose.e2e.yml)
        # -- ensure_image() and its cassini-2b6c/cassini-gl8s fixes are
        # slice-path only and do not run here at all. On a daemon whose
        # builder defaults to provenance/SBOM attestations, that build
        # exports a multi-platform MANIFEST LIST under the image's tag; the
        # classic image store cannot resolve a manifest list BY TAG (a
        # slice's own build sidesteps this by launching from the per-platform
        # DIGEST BuildKit reports, never the tag -- see ensure_image()'s own
        # docstring). A full run's own scripts reference their image by tag,
        # so they hit it squarely: reproduced live on worker-vm --
        # `docker compose build` reported success, `docker run` on the same
        # tag then failed `Error response from daemon: No such image`, and
        # setting this one variable made the export plain-single-manifest and
        # the same tag immediately resolvable. Buildx's own documented
        # environment override, set here for the same reason TZ is above:
        # this is the ONE environment cassini itself controls for a full run,
        # regardless of what a target repo's own script does or does not set.
        "BUILDX_NO_DEFAULT_ATTESTATIONS": "1",
    }


def prepare_run_dir(workdir: str) -> None:
    """Make the run directory what the suite expects before it starts.

    The old payload did this and the supervisor path replaced the payload as a
    unit, dropping it. The failure surfaced two suites later as

        PermissionError: [Errno 13] Permission denied: '/app/logs/audit.log'

    because the app opens that FileHandler at MODULE level — so the imports die
    rather than the tests, which is why it read as an app bug.
    """
    # No uid-0 refusal here anymore. Under rootful, start_run passed --user and
    # reaching this function as root meant identity was lost upstream — proceeding
    # would have created root-owned state no other CI identity could remove
    # (the slot-file bug's shape, cassini-03k.6). Under rootless there is no
    # --user at all: the supervisor runs as uid 0 by design, and that root maps
    # to the invoking host user (sacirunner), so root-owned-on-the-host is not a
    # thing that can happen. The refusal was asserting an invariant that no
    # longer holds.

    # "let uid-1001 app container write /app/logs etc." The app's containers run
    # as a different uid than the run directory's owner; group-writable is what
    # bridges them, since /srv/sa-runs is setgid `ci`.
    # stderr captured rather than discarded. The old payload wrote
    # `2>/dev/null || true`, which hid 269 real "Operation not permitted" lines
    # per run — the app's containers write .pyc files as uid 1001 while this
    # runs as 1003, and only an owner may chmod. Copying that silence would also
    # hide a chmod failing on something that MATTERS; printing every line drowns
    # the log. So: count them, say so once.
    failed = subprocess.run(
        ["chmod", "-R", "a+rwX", "."], cwd=workdir, check=False, capture_output=True, text=True
    ).stderr.splitlines()
    if failed:
        print(
            f"[supervisor] chmod could not change {len(failed)} path(s) owned by another uid "
            f"(e.g. {failed[0].split(chr(39))[1] if chr(39) in failed[0] else failed[0].strip()}); "
            f"this matched the old path's behaviour, which silenced it",
            flush=True,
        )

    # After the broad chmod, because this repairs exactly what that could not:
    # the files it does not own. Before git, because it may replace files.
    # "git ls-files == the synced tree (structural guards)". The run directory
    # is an rsync mirror, not a clone, so there may be no repository at all.
    subprocess.run(["git", "config", "--global", "--add", "safe.directory", "*"], cwd=workdir, check=False)
    if not os.path.isdir(os.path.join(workdir, ".git")):
        subprocess.run(["git", "init", "-q"], cwd=workdir, check=False)
    subprocess.run(["git", "add", "-A"], cwd=workdir, check=False)

    # "keep .git non-world-writable" — the exception carved out of the broad
    # a+rwX above. Ordered last so it cannot be undone by it.
    if os.path.isdir(os.path.join(workdir, ".git")):
        subprocess.run(["chmod", "-R", "go-w", ".git"], cwd=workdir, check=False)


def _captured_unhealthy_required(observer: daemon.Observer, *, wid: str, run_id: str) -> tuple[dict, ...]:
    """The SAME live fact `cassini status`/`top` read from the daemon while
    this run was in flight -- model.RunState.unhealthy_required -- polled one
    more time here and handed to manifest.write() so a reader of the
    FINISHED artefact can consume it directly instead of re-guessing it from
    failure-message text (cassini-zho8).

    Reachable from inside the supervisor at all only because cassini-0mz made
    it state unconditionally that it IS on the workload host: `state.list_runs()`
    then talks to the docker socket already mounted into this container
    (the one it just used to bring the run's own containers up), the same
    socket the Mac-side poll talks to over ssh -- one daemon, one derivation,
    two vantage points.

    Best-effort and never raises: a poll that cannot reach the daemon at this
    exact instant, or a run whose containers are already gone by the time the
    slot is released, must not fail the manifest write every later reader
    depends on. Empty reads exactly like "nothing declared unhealthy" already
    does everywhere else this field is read.
    """
    try:
        poll = state.list_runs(observer)
        run = poll.runs.get(str(model.RunKey(wid, run_id)))
        if run is None:
            return ()
        return tuple(svc.as_dict() for svc in run.unhealthy_required)
    except Exception:
        return ()


def _truncate(text: str, limit: int) -> str:
    """`text`, capped at `limit` characters -- a manifest is a small JSON
    statement, and an unusually verbose daemon error must not be free to
    bloat it without bound."""
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


def truncate_keeping_end(text: str, limit: int) -> str:
    """`text`, capped at `limit` characters by dropping its START.

    For the tail of a run's output, whose last lines say why the run stopped:
    pytest ends with its summary or the exception behind an `INTERNALERROR>`
    traceback, and most runners end with their failure. `_truncate()` keeps
    the front, which is right for a message whose front identifies it and
    wrong here (cassini-1k59)."""
    return text if len(text) <= limit else f"…{text[-(limit - 1) :]}"


def _provisioning_error_detail(exc: BaseException) -> str:
    """The message recorded into manifest.provisioning_error for an
    exception that pre-empted run() before it reached its own write.

    subprocess.CalledProcessError's own str() (e.g. "Command '[...]' returned
    non-zero exit status 1.") drops exactly the daemon's own error text --
    the ONE thing that makes a recorded cause specific rather than generic --
    even though lifecycle's docker-talking helper's check=True calls
    (ensure_sidecar's network create / run -d / exec pg_isready) DO pass
    capture_output=True and therefore populate .stderr/.stdout. This
    special-cases that type to pull the captured output back in.

    ensure_image()'s own docker-compose-build call is stream=True (no
    capture_output) precisely so its real output streams live to this
    container's own stdout instead -- a CalledProcessError from THAT one
    call site has no .stderr to add here, and falls back to the plain "exited
    N" form correctly: the detail already reached the container's own
    retained log (docker does not delete a container's log on exit -- only
    the NEXT launch's clean-at-start sweep removes it, cassini-sk6l's
    territory, untouched by this fix).

    Every other exception type falls back to `type(exc).__name__: str(exc)`,
    which is always at least as specific as no cause recorded at all.
    """
    if isinstance(exc, subprocess.CalledProcessError):
        detail = exc.stderr if exc.stderr else exc.stdout
        if isinstance(detail, bytes):
            detail = detail.decode(errors="replace")
        detail = (detail or "").strip()
        cmd = exc.cmd if isinstance(exc.cmd, str) else " ".join(str(c) for c in exc.cmd)
        message = f"{_truncate(cmd, 300)} exited {exc.returncode}"
        if detail:
            message = f"{message}: {_truncate(detail, 1500)}"
    else:
        message = f"{type(exc).__name__}: {exc}"
    return _truncate(message, 2000)


FAILURE_EXCERPT_LINES = 40
FAILURE_EXCERPT_CHARS = 2000


def _failure_excerpt(log_path: str | None) -> str | None:
    """The tail of this run's own persisted output, for manifest.failure_excerpt.

    cassini-armt asked for the underlying error itself, not another pointer to
    a place to look for it. `cassini logs` and the "check the supervisor log"
    line reconcile() prints both name artifacts that routinely no longer
    exist by the time anyone reads the verdict -- the container is reaped or
    swept by the next launch, and for the reported run ids no log file
    survived on the box at all. Whatever this returns, by contrast, is copied
    INTO the manifest, so it survives everything except that manifest being
    overwritten.

    The TAIL, not the head: a failing run's last lines are the ones that say
    why it failed, while its first lines are boilerplate every run shares.
    Bounded twice -- by lines and then by characters, the same cap
    `provisioning_error` uses -- because a manifest is a small JSON statement
    and a verbose failure must not be free to bloat it without bound. The
    character bound keeps the END too: forty lines of a traceback pass it, and
    their last line is the one that says why (cassini-1k59).

    None whenever there is nothing to excerpt: no log was captured (a slice,
    or a `tee` that could not be started), the file cannot be read back, or
    it holds only whitespace. An empty excerpt is not evidence, and recording
    "" would falsely claim the run's output was captured and said nothing.
    """
    if not log_path:
        return None
    try:
        with open(log_path, errors="replace") as fh:
            body = fh.read()
    except OSError:
        return None
    tail = "\n".join(body.splitlines()[-FAILURE_EXCERPT_LINES:]).strip()
    if not tail:
        return None
    return truncate_keeping_end(tail, FAILURE_EXCERPT_CHARS)


def slice_failure_excerpt(*, stdout: str | None, stderr: str | None) -> str | None:
    """pytest's own account of why a slice graded nothing, for
    manifest.failure_excerpt (cassini-unok).

    The slice counterpart of `_failure_excerpt()` above, with the same bounds,
    reading what docker logged for the slice's container
    (`lifecycle.SliceExit.stdout`/`stderr`) where a full run reads its tee'd
    file. Which stream, and which end of it, follows from where pytest writes
    each reason, MEASURED rather than assumed:

    - A usage error (exit 4: an unknown option, or a path it cannot find) is
      the one reason pytest writes to STDERR, and its first line is the cause:
      `ERROR: file or directory not found: <the argument>`. So the HEAD of
      stderr, when stderr says anything at all.
    - An interrupted collection (2), an internal error (3) and no tests
      collected (5) write nothing to stderr. Their reason is pytest's own
      summary at the END of stdout (`Interrupted: 1 error during collection`,
      the `INTERNALERROR>` traceback, `no tests ran`). So the TAIL of stdout,
      as `_failure_excerpt()` reads a full run's log.

    Each end is kept when the character bound bites, too: the head of stderr
    loses its end, and the tail of stdout loses its START. An internal error's
    traceback lines are long enough that forty of them pass the bound, and its
    last line (`INTERNALERROR> RuntimeError: ...`) is the one that says why.

    None when neither stream holds anything: an empty excerpt is not evidence.
    """
    head = "\n".join((stderr or "").splitlines()[:FAILURE_EXCERPT_LINES]).strip()
    if head:
        return _truncate(head, FAILURE_EXCERPT_CHARS)
    tail = "\n".join((stdout or "").splitlines()[-FAILURE_EXCERPT_LINES:]).strip()
    if tail:
        return truncate_keeping_end(tail, FAILURE_EXCERPT_CHARS)
    return None


def untrustworthy_slice_verdict(*, collected: int, executed: int, exit_code: int) -> str:
    """The line supervisor.run() prints when it refuses a slice's exit code
    because the slice graded nothing (`lifecycle.slice_result_is_trustworthy`).

    The refusal is the same for every such slice. The hint after it is not
    (cassini-81ah): it names a cause only where the evidence points at one.

    - pytest stopped before grading (exit 2-5: a usage error, an interrupted
      collection, an internal error, no tests collected). pytest itself said
      why, in the output streamed just above, and the record keeps it
      (`slice_failure_excerpt`). The database has nothing to do with it, so
      the line points at pytest's own words.
    - Tests were collected and none ran. They skipped themselves, and the
      measured cause of that shape is a database the tests could not find
      (salesagent's conftest skips when DATABASE_URL is unset). The hint
      exists for this case.
    - Anything else (no report at all, nothing collected without a refusal):
      no evidence names a cause, so the line guesses none.
    """
    line = (
        f"[supervisor] slice collected {collected} test(s) and executed {executed}; "
        f"refusing to report success. A run that exercised nothing is not a pass."
    )
    if lifecycle.pytest_stopped_before_grading(exit_code):
        return f"{line} pytest stopped before grading (exit {exit_code}): its own output says why."
    if collected > 0:
        return f"{line} 100% skipped is RED by design. Check DATABASE_URL and the slice env."
    return line


def _test_results_snapshot(workdir: str) -> frozenset[str] | None:
    """The names of every directory currently under workdir/test-results/, or
    None when this process could not look.

    Read for what it is: a snapshot of a shared, multi-writer NAME. It answers
    nothing about attribution by itself -- it is diffed, before against after,
    by run() below, and only the DIFFERENCE (the entries that were not there
    before this run's own command executed) is ever recorded as this run's
    own. Absent entirely (no test-results/ directory at all, e.g. before the
    first run of a fresh workdir) reads as "nothing here yet", not an error:
    an empty frozenset, which is a real observation.

    TRI-STATE since cassini-4mjo, and the third state is the load-bearing one.
    This used to swallow EVERY `OSError` into an empty frozenset, which made
    "I looked and there was nothing" and "I could not look" the same answer.
    They are not. An `EACCES` -- the cross-identity ownership shape this box
    has produced for real (see results.pull_reports()'s own account of the
    Aug 2026 root:root incident) -- or a `NotADirectoryError` means the
    snapshot is UNAVAILABLE. Read as an empty BEFORE set, every pre-existing
    directory in a workdir that slots reuse across runs diffs out as this
    run's own new work, lands in `manifest.results_dirs`, and is then owned
    by `results.attributed_results()` -- whose housekeeping removes the ones
    holding no suite report. That is dozens of other runs' directories
    attributed to, and acted on by, a run that never touched them.

    None instead, so run() can record an empty results_dirs for ITSELF --
    its own existing convention for a failure it cannot see through, rather
    than a guess about somebody else's artifacts.
    """
    tr = os.path.join(workdir, "test-results")
    try:
        return frozenset(d for d in os.listdir(tr) if os.path.isdir(os.path.join(tr, d)))
    except FileNotFoundError:
        return frozenset()
    except OSError as exc:
        # Said, never swallowed: the whole failure here is a non-observation
        # that looks like an observation, and the one thing that keeps it from
        # looking like one is saying so out loud.
        print(
            f"[supervisor] could not read {tr}: {exc} — this run records no test-results directory "
            f"of its own rather than attributing whatever is there to itself",
            flush=True,
        )
        return None


class _ResultsDelta(NamedTuple):
    """What one before/after comparison of `workdir/test-results/` saw.

    Both halves of one diff, returned together because they are one
    observation: `created` is what this run added (recorded as
    `manifest.results_dirs` since cassini-8aob) and `vanished` is what was
    already there when it started and is not there now (cassini-4mjo).
    """

    created: tuple[str, ...]
    vanished: tuple[str, ...]


def _results_delta(workdir: str, before: frozenset[str] | None, *, run_id: str) -> _ResultsDelta:
    """`workdir/test-results/` now, against `before` -- run()'s own single
    reading of what its command did to that directory.

    Empty on BOTH counts when either snapshot is unavailable (`None`, see
    above): a diff against a non-observation is not a fact about this run in
    either direction, and stating one would be the guess this whole
    before/after mechanism exists to replace.

    cassini-4mjo: the `vanished` half is announced HERE, once, so every one of
    run()'s exits through this function witnesses a mid-run disappearance the
    same way instead of three call sites each remembering to. The reported
    incident is the reason it is worth announcing at all: on the box,
    `/srv/sa-runs/<wid>/test-results` was removed and recreated WHILE a
    supervisor was running (the directory's birth time post-dates that
    supervisor's own start banner by ten minutes), taking the run's own
    already-minted stamp directory with it. A run holds both halves of this
    diff at the moment it matters and nothing else ever will -- the names and
    the window had to be reconstructed from `stat` output days later.
    """
    after = _test_results_snapshot(workdir)
    if before is None or after is None:
        return _ResultsDelta((), ())
    vanished = tuple(sorted(before - after))
    if vanished:
        print(
            f"[supervisor] {len(vanished)} pre-existing test-results/ "
            f"director{'y' if len(vanished) == 1 else 'ies'} vanished while run {run_id} was in "
            f"flight: {', '.join(vanished)} — this run did not remove them, and neither does a "
            f"fetch; something else did, inside this run's own window",
            flush=True,
        )
    return _ResultsDelta(tuple(sorted(after - before)), vanished)


def _tee_command(command: list[str], *, cwd: str, env: dict[str, str], log_path: str, banner: str) -> tuple[int, bool]:
    """Run `command`, teeing its combined stdout/stderr to BOTH this
    process's own stdout -- what `docker logs -f` streams live for an
    in-flight run, unchanged -- and `log_path`, which is what survives the
    container being reaped (cassini-sk6l: before this, that container's own
    retained log was the ONLY copy anywhere, and a reaped one took it with
    it, leaving nothing beyond the manifest's one-line cause).

    `banner` is written THROUGH the tee, before `command` starts, so it lands
    as the first line of `log_path` (cassini-ihks). run()'s identity banner
    used to be an ordinary `print()` issued before this function was ever
    called, so it reached the container's stdout and NOTHING ELSE: the durable
    file -- the only copy anyone can read after a reap -- never named the run
    that wrote it. Grepping a run's own persisted log for its own run id was
    therefore structurally guaranteed to find nothing, which is exactly why
    `cassini logs` serving a DIFFERENT run's bytes went undetected until
    someone noticed two runs' tox timings matched to the hundredth of a
    second.

    Piped through a real `tee` -- an actual OS-level pipe between two real
    processes, the same primitive a shell's own `cmd | tee file` uses --
    rather than read in Python and written twice: a full suite's own output
    can be gigabytes over several hours, and this must never hold more than
    the kernel's own pipe buffer of it in memory at once, nor make either
    destination wait on the other.

    Returns (exit_code, captured). `captured` is False, and `command` still
    runs live-streamed exactly as it would have without this function at
    all, when `tee` itself could not be started (missing from a minimal
    PATH, say) -- losing the durable copy must never cost the run itself;
    this whole mechanism exists to add a diagnostic, not to gate one.
    """
    try:
        tee = subprocess.Popen(["tee", log_path], stdin=subprocess.PIPE)
    except OSError as exc:
        print(f"[supervisor] could not start `tee` to persist output to {log_path}: {exc}", flush=True)
        # No durable file to head, but the live container log still deserves
        # the identity line -- the caller no longer prints one of its own.
        print(banner, flush=True)
        return subprocess.run(command, cwd=cwd, env=env).returncode, False
    assert tee.stdin is not None
    try:
        # FLUSHED before `command` starts. `subprocess.run` below hands this
        # same fd straight to the child, which writes to it directly; leaving
        # the banner sitting in this process's own buffer would let the
        # suite's first output overtake it and cost the file the one property
        # this line exists for -- being FIRST, so a reader can identify the
        # artefact without parsing all of it.
        tee.stdin.write(banner.encode() + b"\n")
        tee.stdin.flush()
        exit_code = subprocess.run(command, cwd=cwd, env=env, stdout=tee.stdin, stderr=subprocess.STDOUT).returncode
    finally:
        # Closing our end is what lets `tee` see EOF and exit; waiting on it
        # is what makes the file fully flushed and closed BEFORE this
        # function returns, so nothing downstream (manifest.write(), a
        # concurrent `cassini logs`) can ever observe a partially-written log.
        tee.stdin.close()
        tee.wait()
    # 0666, matching manifest.write()'s own reasoning: a box several
    # identities share, one of them writing this and the rest unable to read
    # it makes the record useless to everyone but its author. WORLD-writable,
    # not merely group-writable -- cassini-qwv9 measured that group-writable
    # does not actually cross identities under rootless Docker. Best-effort --
    # a chmod failure here must not turn a captured log into a lost run.
    try:
        os.chmod(log_path, 0o666)
    except OSError:
        pass
    return exit_code, True


def _announce_start(
    workdir: str, *, run_id: str, wid: str, started_at: str, suites: Sequence[str], is_slice: bool
) -> None:
    """Write this run's run-started marker (manifest.RunStarted) before any of
    its work, the queue wait included (cassini-cuhw).

    Every record run() writes about itself comes after its command returns, so
    a supervisor killed mid-command left nothing saying the run had started:
    the reaper's `docker rm -f` at the 6h TTL is a SIGKILL, which runs no code
    at all. This is the one write a kill cannot pre-empt, because it happens
    first.

    Best-effort, in the direction the provisional manifest write also takes: a
    diagnostic must never be the thing that fails a run, so a write that cannot
    land is reported and the run goes on.
    """
    try:
        manifest.write_run_started(
            workdir,
            manifest.RunStarted(
                run_id=run_id,
                wid=wid,
                started_at=started_at,
                kind=(labels.Kind.TEST if is_slice else labels.Kind.RUN).value,
                suites=tuple(suites),
            ),
        )
    except Exception as exc:  # noqa: BLE001 -- see the paragraph above
        print(f"[supervisor] could not write run {run_id}'s run-started marker: {exc}", flush=True)


def _slot_kind(slice_suite: str | None) -> str:
    """The kind this run records for the slot it holds (cassini-2i57.25):
    labels.Kind's value, a slice's or a full run's."""
    return (labels.Kind.TEST if slice_suite else labels.Kind.RUN).value


def run(
    *,
    observer: daemon.Observer,
    mutator: daemon.Mutator,
    run_id: str,
    wid: str,
    base: str,
    workdir: str,
    suites: tuple[str, ...],
    command: list[str],
    max_parallel: int = lifecycle.DEFAULT_MAX_PARALLEL,
    slice_suite: str | None = None,
    worktree: str = "",
    branch: str | None = None,
    compose_file: str = "docker-compose.e2e.yml",
    service: str = "tests",
    db: lifecycle.DbFacts | None = None,
    needs_db: bool | None = None,
    repo_env: dict[str, str] | None = None,
    gate_steps: tuple[profile.GateStep, ...] = (),
    machine_max_runs: int | None = None,
    forwarded: tuple[str, ...] = (),
) -> int:
    """Hold a slot, run the suite, record what happened. Returns the exit code.

    `observer` and `mutator` are the daemon capabilities `main()` built once
    for this process (cassini-ry7g.3): the supervisor is an entry point of its
    own, so it is handed them rather than reaching for one, and hands them on
    to the slice it runs.

    `machine_max_runs` is the limit of the machine `cassini run` placed this
    run on (cassini-2i57.22): the slot is taken against it without waiting.
    A lost or expired reservation must never turn a fleet launch into a
    queue (cassini-1sq6.2). None preserves the standalone box's queue/cap.

    `forwarded` names the variables the launch forwarded into this
    container's environment (cassini-ud13, lifecycle.FORWARDED_ENV). A full
    run's command inherits them with the rest of it; a slice's container is
    handed each by name (a bare `-e NAME`, so its value is on no argv), under
    the repo's own `repo_env`, as a full run's are.
    """
    # cassini-unhj (identity roadmap step 4, change 3): the START of this
    # run's own docker-events window, captured before the queue wait below --
    # atty's own tag-destroyer window is exactly the kind of thing that can
    # land WHILE a run is queued, not only once it starts working, so the
    # window this run's own failure report may later extract must cover that
    # wait too.
    run_start = _now_rfc3339()
    _announce_start(workdir, run_id=run_id, wid=wid, started_at=run_start, suites=suites, is_slice=bool(slice_suite))
    slots.provision(base, count=max_parallel)

    # BEFORE the command runs -- this is the "before" half of the
    # before/after diff that becomes manifest.results_dirs (cassini-8aob):
    # the one place a run and its own artifacts coexist, so what the DIFF
    # names is a fact about what THIS run's own command produced, never a
    # guess made later from outside by a reader with no way to tell this
    # run's own directory apart from a leftover one already sitting there.
    results_before = _test_results_snapshot(workdir)

    def _narrate(waited: float) -> None:
        # The bash path prints this every 5s and the container path printed
        # nothing at all, so a queued supervisor looked hung (cassini-03k.5.13).
        # A placed run waits on its machine's limit, which may leave most of
        # the box's slot files free, so it names that (cassini-2i57.22).
        busy = (
            f"no free run slot within this machine's limit of {machine_max_runs} run(s)"
            if machine_max_runs is not None
            else f"all {max_parallel} run-slots busy"
        )
        print(f"[supervisor] {busy} — queued {waited:.0f}s, waiting for a free slot...", flush=True)

    def _conflict(message: str) -> None:
        # Printed rather than swallowed: a run quietly using a different cap
        # than its launcher believes is how the semaphore over-admits.
        print(f"[supervisor] {message}", flush=True)

    def _adopted(message: str) -> None:
        # Which slot came from cassini run's reservation (cassini-9rx5.43):
        # its absence beside a queued wait is how a lost reservation shows.
        print(f"[supervisor] {message}", flush=True)

    # cassini-q1tg: this whole section -- slot acquisition through the
    # slice-report trustworthiness check below -- used to run with NO
    # enclosing try/except at all. Every call in it runs with check=True by
    # default (daemon.Mutator/_run_remote), so a flaky build, a sidecar
    # that never comes up, or any other transient raised an unhandled
    # exception straight out of run(), leaving NO manifest, NO results_dirs,
    # NO recorded cause whatsoever -- indistinguishable from every OTHER way
    # a run's reports can fail to arrive (cassini-i480's own "could not
    # determine" branch exists for exactly that residual case). The manifest
    # is the ONLY durable record any reader trusts (cassini-8aob), so this
    # boundary's job is to make sure ONE still gets written below, naming the
    # failure explicitly, for every path out of this function -- not to
    # pretend the failure did not happen.
    exit_code: int | None = None
    results_dirs: tuple[str, ...] = ()
    # cassini-4mjo, the other half of the same diff: directories that were
    # already under workdir/test-results/ when this run started and are gone
    # by the time it looks again. Empty for every ordinary run, and empty for
    # every path that never reaches a diff at all.
    results_dirs_vanished: tuple[str, ...] = ()
    provisioning_error: str | None = None
    # cassini-s9p9: set only by the slice branch below, from docker's own
    # `.State.OOMKilled` on the tests container it just ran (lifecycle.SliceExit).
    # Stays None for a full run, which starts no such container, and for every
    # failure boundary that never reached the branch at all -- the same "the
    # record does not say" that manifest.Manifest.oom_killed documents, never a
    # False claiming docker was asked and said no.
    oom_killed: bool | None = None
    # cassini-fcfa: set only by the slice branch below, from
    # lifecycle.SliceExit -- whether the reaper removed the slice at its TTL,
    # and the derived expiry that verdict rests on. None everywhere else, for the
    # reason `oom_killed` above gives.
    reaped_at_ttl: bool | None = None
    slice_expires_at: str | None = None
    # cassini-armt for a full run (from its tee'd log, after the slot is
    # released below) and cassini-unok for a slice (from what docker logged for
    # its container, set by the slice branch). None everywhere else.
    failure_excerpt: str | None = None
    # cassini-sk6l: set True only by the full-run branch below, and only when
    # `tee` actually started -- the fact manifest.Manifest.log_path records.
    # A slice never touches this (not yet in scope, see run_slice_supervised's
    # own call above) and stays False, same as a run that never reached the
    # branch at all (every failure boundary below).
    log_captured = False
    # cassini-x5ap: this run's OWN log filename, set alongside log_captured so
    # the image-failure check and manifest.write() below name the file THIS
    # run actually wrote, never the shared fixed name a later run's own
    # symlink update could have already re-aimed elsewhere.
    run_log_name: str | None = None
    try:
        # cassini-ockg: this container's own FIRST daemon-touching call —
        # before waiting on a slot, so a run doomed by a failed handshake
        # fails fast rather than queueing first and refusing after. Verifies
        # against CASSINI_EXPECTED_DAEMON, the name `lifecycle.start_run()`
        # threaded into this container's own environment at launch, so "the
        # daemon the client verified is the daemon this process is talking
        # to" is a checked fact rather than an inference from a shared,
        # bind-mounted socket path. A refusal here is caught by the
        # try/except below like any other provisioning failure, and recorded
        # in the manifest naming both sides — never a silent exit.
        verified_daemon()
        # cassini-9rx5.43: a run `cassini run` placed on the fleet reserved
        # its slot on this box before it synced, under this run's id; that
        # reservation is adopted here rather than a slot acquired anew, as
        # is the one a run pinned to a fleet machine took (cassini-2i57.59).
        # A run that reserved none (pinned outside the fleet) acquires as
        # before, and finds a slot another run reserved taken.
        # cassini-2i57.22: against the limit the run carries, its machine's
        # own, when it was placed or pinned to a fleet machine.
        # cassini-2i57.25: the slot's holder record names this run and its
        # kind, so the box's listing names the run holding the slot, and a
        # full run's admission does not count a slice against its machine's
        # limit. This image is built from the launching client's checkout of
        # origin/main (srccache.py), which carries this code since
        # feature/fleet merged (e79f4e2).
        with slots.acquire(
            base,
            count=max_parallel,
            wait=machine_max_runs is None,
            on_wait=_narrate,
            on_conflict=_conflict,
            reservation=run_id,
            on_adopt=_adopted,
            limit=machine_max_runs,
            kind=_slot_kind(slice_suite),
        ) as slot:
            print(f"[supervisor] slot {slot} acquired for {wid} (run {run_id})", flush=True)
            # Inside the slot: preparing the directory is part of the run, and
            # doing it before acquiring would race another run in the same tree.
            prepare_run_dir(workdir)
            if slice_suite:
                # The fast path, and it is built HERE — inside the slot — so its
                # expiry counts from when the work starts rather than from when the
                # Mac assembled an argv, queue wait included.
                slice_exit = slices.run_slice_supervised(
                    observer,
                    mutator,
                    wid=wid,
                    worktree=worktree or wid,
                    branch=branch,
                    run_id=run_id,
                    suite=slice_suite,
                    workdir=workdir,
                    command=command,
                    # The repo's own facts, arrived by argv. This container has no
                    # checkout and no config directory, so a profile that stopped at
                    # the client would build salesagent's image here for every repo.
                    compose_file=compose_file,
                    service=service,
                    db=db,
                    # None means "nobody said", which is a real case: a caller with
                    # no profile. Falling back to the suite-name rule preserves
                    # exactly what happened before profiles existed, rather than
                    # defaulting to True and starting a database for `unit`.
                    needs_db=(lifecycle.slice_needs_sidecar(slice_suite) if needs_db is None else needs_db),
                    env=repo_env,
                    forwarded=tuple(k for k in forwarded if k in os.environ),
                )
                exit_code = slice_exit.returncode
                # cassini-s9p9: docker's own answer about the kill, carried into
                # both manifest writes below. Recorded, never interpreted here:
                # whether it EXPLAINS the exit code is main.reconcile()'s
                # judgement to make and say out loud, and this function's job is
                # to make sure the answer still exists by then -- the container
                # it came from is already gone.
                oom_killed = slice_exit.oom_killed
                # cassini-fcfa: the same kind of answer, about the reaper. The
                # expiry derived from the slice's start is all that is left of it.
                reaped_at_ttl = slice_exit.reaped_at_ttl
                slice_expires_at = slice_exit.expiry
                # cassini-unok: pytest's own reason for grading nothing, when it
                # stopped before grading. The container it was logged by is
                # already gone, so this is the only copy left.
                failure_excerpt = slice_failure_excerpt(stdout=slice_exit.stdout, stderr=slice_exit.stderr)
                if reaped_at_ttl:
                    print(
                        f"[supervisor] {lifecycle.ttl_reap_death(exit_code, expires_at=slice_expires_at)}",
                        flush=True,
                    )
            else:
                env = {**os.environ, **run_environment(wid=wid), **(repo_env or {})}
                # cassini-ufe3: the repo's own [tool.cassini.db]/needs_db,
                # arrived by argv exactly as they do for a slice (this
                # container has no checkout, no config directory, and cannot
                # re-derive what the client already resolved from the
                # profile). Mirrors run_slice_supervised()'s own
                # ensure_sidecar()+DATABASE_URL derivation (lifecycle.py) so
                # there is one way to start a database, not a second one
                # hand-rolled here.
                #
                # cassini-j4a4: the gap the comment above used to describe is
                # closed, not just documented. THIS command execs directly
                # inside the supervisor's own process, which launches on
                # `--network host` (start_run()'s own comment: "the
                # supervisor ORCHESTRATES containers it does not contain") --
                # so unlike a slice's own per-command container
                # (run_slice_supervised: `docker run --network net ...`),
                # nothing here ever joins the sidecar's bridge network, and
                # the alias "postgres" cannot resolve from a host network
                # namespace. publish=True asks ensure_sidecar() to bind the
                # sidecar's 5432 to a loopback port instead, and the DSN below
                # is built against THAT port on localhost -- reachable from
                # this exact host-networked exec context, live-verified
                # against a real daemon (cassini-j4a4).
                if needs_db:
                    net = sidecar.ensure_sidecar(
                        observer,
                        mutator,
                        wid,
                        worktree=worktree or wid,
                        base=lifecycle.mount_root(workdir),
                        db=db,
                        publish=True,
                    )
                    # cassini-txgi.1: no fallback to a built-in Postgres. The
                    # ensure_sidecar() call above already refuses a missing db,
                    # so reaching here with None is impossible -- and guessing
                    # salesagent's own database for another repo is the exact
                    # defect that ticket ends. _require_db() states that here
                    # rather than leaving it to the reader. SLF001 waived, not
                    # silenced: reaching into lifecycle's private is the same
                    # cross-module debt cassini-ry7g is closing, one module over.
                    facts = lifecycle._require_db(db, context="supervisor.run()")  # noqa: SLF001
                    if net:
                        host_port = state.sidecar_published_port(observer, wid)
                        if host_port is None:
                            # ensure_sidecar(publish=True) is supposed to make
                            # this fact exist unconditionally -- a None here
                            # means the two functions have drifted apart, and
                            # silently falling back to the bridge alias would
                            # just reintroduce cassini-j4a4 with no signal.
                            # This raise is caught by run()'s own boundary
                            # below and recorded in the manifest, same as any
                            # other provisioning failure.
                            raise RuntimeError(
                                f"{wid}-pg has no published port after ensure_sidecar(publish=True) -- "
                                "a full run cannot reach its own sidecar from its host-networked exec context"
                            )
                        env.setdefault(
                            "DATABASE_URL",
                            f"postgresql://{facts.user}:{facts.password}@localhost:{host_port}/"
                            f"{facts.db}?sslmode=disable",
                        )
                # cassini-unhj (identity roadmap step 4, change 3):
                # verify-before-up, for the ONE path cassini does not own the
                # compose file for -- `command` below is salesagent's own
                # `run_all_tests.sh`, which reaches its own `docker compose
                # ... up` inside a black box this process cannot see into.
                # This cannot gate the run (there is nothing here to rebuild
                # for a compose file that is not this package's own, and a
                # cold box legitimately has not built these yet) -- it is a
                # timestamped BEFORE snapshot, so a LATER "No such image"
                # from this exact stack has something to compare against
                # instead of only the bare assertion of the failure.
                missing = state.images_missing_from_daemon(
                    observer, state.compose_image_refs(observer, workdir=workdir, compose_file=compose_file, env=env)
                )
                if missing:
                    print(
                        f"[supervisor] before this run's own `docker compose ... up`, {len(missing)} "
                        f"image(s) {compose_file} names do not yet resolve on the verified daemon: "
                        f"{', '.join(missing)} — may simply not be built yet; recorded here so a LATER "
                        "`No such image` from this stack has a timestamped BEFORE state to compare "
                        "against, not just an assertion of the failure.",
                        flush=True,
                    )
                run_log_name = supervisor_log_name(run_id)
                exit_code, log_captured = _tee_command(
                    command,
                    cwd=workdir,
                    env=env,
                    log_path=os.path.join(workdir, run_log_name),
                    # cassini-ihks: the artefact's own identity line, written
                    # THROUGH the tee so it lands in the file that outlives
                    # this container -- not merely on the container stdout the
                    # reaper takes away. Names every fact a reader needs to
                    # decide whether these bytes are the run they asked about:
                    # the run id, the worktree, and the file's own name.
                    banner=(
                        f"[supervisor] log for run {run_id} · wid {wid} · slot {slot} · "
                        f"file {run_log_name} · started {run_start}"
                    ),
                )
                if log_captured:
                    _update_latest_log_symlink(workdir, run_log_name)

        # AFTER the slot releases, diffed against the snapshot taken before the
        # command ran: the entries THIS run's own command added to
        # workdir/test-results/, by name -- not "whatever is there now" (that
        # would still be a path-only, identity-free read, just moved one line
        # down) and not "whatever rsync later reports transferring" (sync.py's
        # rc/itemize signals answer a different, weaker question -- cassini-2y18/
        # cassini-wico already showed both can lie). A pre-existing directory
        # already sitting under test-results/ before this run started -- a slot's
        # workdir can be reused across runs on the box -- is explicitly EXCLUDED
        # by the diff, even though it still exists after: it was never this run's
        # own, and a snapshot-diff is the one way to say so that does not depend
        # on trusting anything about ITS name or timestamp either.
        #
        # A pre-existing directory that is no longer there at all is the OTHER
        # thing this same comparison can see, and cassini-4mjo is what
        # discarding it cost -- `_results_delta()` keeps both halves.
        results_dirs, results_dirs_vanished = _results_delta(workdir, results_before, run_id=run_id)

        # A slice that executed nothing is not a pass, whatever its exit code says.
        #
        # GATED on slice_suite: only a slice writes this report, and applying the
        # check to a full run would turn every one of them red while the manifest
        # went on recording the uncorrected code.
        #
        # BEFORE manifest.write, so the manifest records the CORRECTED exit code —
        # the manifest is what `cassini status` reports, and a manifest holding the
        # original 0 would restore the false green one layer down.
        #
        # cassini-ksd2: THIS run's own report, by name. It used to be a fixed
        # `.cassini-slice.xml`, and `workdir` is reused by every sequential
        # slice of one worktree -- so this check opened whatever the LAST slice
        # left behind, and a slice whose pytest died before writing anything was
        # graded by its predecessor's seven executed tests and reported as a
        # pass. The "absent report is not consent" branch below existed the
        # whole time and could never fire, because the file was never absent.
        if slice_suite:
            report = os.path.join(workdir, lifecycle.slice_report_name(run_id))
            try:
                with open(report) as fh:
                    collected, executed = lifecycle.executed_counts(fh.read())
            except OSError:
                # Absent report -> (0, 0) -> NOT trustworthy. Deliberately not an
                # early return: a check whose input can vanish must treat the
                # vanishing as failure, which is the lesson of the staleness
                # detector that reads a manifest from a directory nothing writes to.
                collected, executed = 0, 0
            if not lifecycle.slice_result_is_trustworthy(collected=collected, executed=executed):
                print(
                    untrustworthy_slice_verdict(collected=collected, executed=executed, exit_code=exit_code),
                    flush=True,
                )
                exit_code = exit_code or 1
        elif not results_dirs:
            # cassini-armt: the full run's own equivalent of the slice gate
            # just above, and the reason this is a SEPARATE branch rather than
            # a relaxation of that one. The `if slice_suite` gate is right to
            # exclude full runs from ITS check -- that check reads this run's
            # own slice report, which a full run never writes, so it
            # would read (0, 0) and redden every single one. This check reads
            # something a full run DOES produce: its own before/after diff of
            # test-results/, computed immediately above. An empty diff means
            # this run's command created no results directory of its own, and
            # a full run that produced no results directory graded nothing.
            #
            # The reported shape (run sa-0c74d963, reproduced on three
            # launches) is precisely this: a command that died in its first
            # seconds, exited 0, and raised nothing -- so cassini-q1tg's
            # provisioning_error boundary never saw it, and results.
            # executed_total() honestly reported None rather than 0, which
            # left main.reconcile()'s own PROVISIONING_FAILED branch (keyed on
            # executed == 0) structurally unreachable. Deciding it HERE, from
            # the diff itself, needs no count at all and so cannot be starved
            # by that honest None.
            #
            # BEFORE manifest.write, for the same reason the slice gate states:
            # the manifest is what `cassini status` reports, and one holding
            # the original 0 would restore the false green one layer down.
            #
            # This can fire on a run that genuinely executed tests but wrote
            # into a directory that already existed (the stamp is
            # minute-resolution, so a retry inside the same minute reuses the
            # name and diffs to empty). That is a false RED, and it is the
            # safe direction: the same run already records executed=None and
            # already reads as "could not determine" client-side, so nothing
            # about it was trustworthy enough to report as a pass anyway.
            print(
                f"[supervisor] run {run_id} produced no test-results directory of its own; "
                f"refusing to report success. A full run that graded nothing is not a pass, "
                f"whatever its command's exit code ({exit_code}) says.",
                flush=True,
            )
            exit_code = exit_code or 1
    except slots.SlotsBusy as exc:
        provisioning_error = _provisioning_error_detail(exc)
        exit_code = 2
        results_dirs, results_dirs_vanished = _results_delta(workdir, results_before, run_id=run_id)
        print(
            f"[supervisor] run {run_id} refused, not queued — {provisioning_error}. "
            "Run cassini run again so the fleet can place it on an available machine.",
            flush=True,
        )
    except slots.SlotsPermissionDenied as exc:
        # Split out from the generic handler below on purpose: slots.acquire()
        # already refused to keep waiting/retrying for exactly this reason (see
        # its own docstring) -- this identity cannot open ANY of the box's slot
        # files, which no amount of queueing fixes. The message says so
        # explicitly, rather than letting it fall through to the generic
        # "<type>: <message>" formatting, so a reader of the manifest sees
        # "not retrying" and "check ownership" instead of a bare traceback that
        # looks like every other transient provisioning failure.
        provisioning_error = _provisioning_error_detail(exc)
        exit_code = exit_code or 1
        results_dirs, results_dirs_vanished = _results_delta(workdir, results_before, run_id=run_id)
        print(
            f"[supervisor] run {run_id} failed before completion, not retrying — permission denied "
            f"acquiring a run slot: {provisioning_error}",
            flush=True,
        )
    except Exception as exc:
        # Do NOT swallow this silently: the process's own exit code must keep
        # reflecting that something failed, never quietly report success.
        # `exit_code or 1` (not a bare literal 1) maps both "never assigned"
        # (None, the ordinary case -- the exception pre-empted the work
        # itself) and a genuine 0 to a nonzero code, while preserving a real
        # nonzero code from a run that had already completed and then hit a
        # narrower failure in the slice-report check above.
        provisioning_error = _provisioning_error_detail(exc)
        exit_code = exit_code or 1
        # Best-effort, same as the ordinary path above: a run that never
        # wrote test-results/ at all (the common provisioning-failure shape)
        # records an empty results_dirs, not a guess.
        results_dirs, results_dirs_vanished = _results_delta(workdir, results_before, run_id=run_id)
        print(f"[supervisor] run {run_id} failed before completion — {provisioning_error}", flush=True)

    assert exit_code is not None  # every branch above assigns it; never reaches manifest.write() as None

    # cassini-3jj6: the run's own record, written HERE, the instant its exit
    # code is known -- before every step below that can still refine it.
    #
    # The reported incident: worker-vm rebooted for a kernel upgrade at
    # 12:33 UTC while two supervisors sat in exactly this stretch of code.
    # Both had finished their suites (one had ~30 minutes of bdd results in
    # its own log, ending in a pytest summary); neither had written a manifest,
    # because there was only ever ONE write and it came after the image-events
    # capture, the failure excerpt and the gate-step grading. So both slots
    # kept a PREDECESSOR's manifest, `cassini status` correctly refused to
    # attribute someone else's numbers, and two runs' worth of box time
    # produced no answer at all.
    #
    # A killed process runs none of its own code, so no later step can recover
    # this -- the only available fix is to shrink the window, and this write is
    # that. What survives a kill from here on is the run's own identity, its
    # own suites, its own exit code (already corrected by the no-results and
    # slice gates above) and its own results_dirs. A kill MID-SUITE still loses
    # the run, and that is irreducible: there are no totals to record yet.
    #
    # `finalized=False` is the whole contract of this copy: the gate grading
    # below can only ever WORSEN an exit code, so this record's 0 is not a
    # pass, and every reader must say so (manifest.Manifest.finalized).
    #
    # The final write below is unchanged and overwrites this one. Both carry
    # the same run_id, so cassini-98i4 leg A's preserve-on-displacement step
    # never fires between them -- a run cannot displace itself.
    #
    # Deliberately NOT carrying `unhealthy_required` (a live daemon poll, which
    # is a round trip this write exists to get ahead of), `executed`, the
    # image-events window, a full run's failure excerpt or the gate steps:
    # every one of those is work that has not happened yet. This record states
    # what is already in hand and nothing else.
    #
    # Best-effort, in the direction that matters: this write exists to save a
    # run that would otherwise be lost, so it must never be the thing that
    # loses one. The failure boundary above has already closed, so an
    # unguarded raise here would escape run() entirely and leave NO manifest --
    # the exact outcome this is here to prevent.
    try:
        manifest.write(
            workdir,
            manifest.Manifest(
                run_id=run_id,
                wid=wid,
                suites=tuple(suites),
                exit_code=exit_code,
                results_dirs=results_dirs,
                # cassini-4mjo. In hand at this point (it is the other half of
                # the diff `results_dirs` above came from) and therefore part
                # of what this record states -- a kill between here and the
                # final write must not be the reason a witnessed
                # disappearance goes unrecorded, which is this early write's
                # whole reason for existing.
                results_dirs_vanished=results_dirs_vanished,
                provisioning_error=provisioning_error,
                log_path=(run_log_name if log_captured else None),
                kind=(labels.Kind.TEST if slice_suite else labels.Kind.RUN).value,
                # cassini-s9p9. In hand at this point for the same reason
                # `results_dirs_vanished` above is -- it was read the instant
                # the slice's container exited, before this write -- and it is
                # exactly the evidence a kill between here and the final write
                # would otherwise destroy, since the container it came from no
                # longer exists to be asked again.
                oom_killed=oom_killed,
                # cassini-fcfa: in hand for the same reason as `oom_killed`.
                reaped_at_ttl=reaped_at_ttl,
                slice_expires_at=slice_expires_at,
                # cassini-unok: a slice's excerpt is in hand already, for the
                # reason `oom_killed` gives above. A full run's is not (it is
                # read from the log below), so this is None for every full run.
                failure_excerpt=failure_excerpt,
                finalized=False,
            ),
        )
    except Exception as exc:  # noqa: BLE001 -- see the paragraph above
        print(f"[supervisor] could not write run {run_id}'s provisional manifest: {exc}", flush=True)

    # cassini-unhj (identity roadmap step 4, change 3): "the next tag-
    # destruction incident arrives pre-diagnosed in the run's own artifacts".
    # Gated on log_captured -- only the full-run branch ever tees a log at
    # all, which is exactly the ONE path this diagnostic targets (a slice
    # builds and confirms its own image by digest, per changes 1/2, and has
    # no compose file cassini does not own) -- and on exit_code, since a
    # passing run has nothing to diagnose. Best-effort throughout: a window
    # this cannot capture must not turn a real test failure into a SECOND,
    # noisier one.
    image_events_path: str | None = None
    if log_captured and exit_code != 0:
        assert run_log_name is not None  # log_captured is only ever set True alongside it
        persisted_log = os.path.join(workdir, run_log_name)
        if _log_mentions_image_failure(persisted_log):
            events = state.image_events_window(observer, since=run_start, until=_now_rfc3339())
            if events:
                try:
                    image_events_name = image_events_log_name(run_id)
                    dest = os.path.join(workdir, image_events_name)
                    with open(dest, "w") as fh:
                        fh.write(events)
                    # WORLD-writable, matching manifest.write()'s own
                    # reasoning (cassini-qwv9): group-writable does not
                    # actually cross identities under rootless Docker.
                    os.chmod(dest, 0o666)
                    image_events_path = image_events_name
                    print(
                        f"[supervisor] run {run_id}'s own log names a `No such image`-shaped failure; "
                        f"captured this run's docker-events window to {image_events_name}",
                        flush=True,
                    )
                except OSError as exc:
                    print(f"[supervisor] could not persist the image-events window: {exc}", flush=True)

    # cassini-armt ask 1: carry the run's own last words in the run's own
    # record. Gated on exit_code, since a passing run has nothing to explain,
    # and computed from the log this run actually wrote (run_log_name, per
    # cassini-x5ap) rather than the shared fixed name a later run's symlink
    # update could already have re-aimed elsewhere. Best-effort throughout: a
    # tail this cannot read must not turn a recorded failure into a second one.
    # A slice never captures a log, so its own excerpt (set above) is untouched.
    if exit_code != 0 and log_captured:
        assert run_log_name is not None  # log_captured is only ever set True alongside it
        failure_excerpt = _failure_excerpt(os.path.join(workdir, run_log_name))

    # cassini-5lzl: the repo's own NON-SUITE gate steps, graded from this
    # run's own evidence while that evidence still exists.
    #
    # Gated on should_grade_gate_steps(), beside the slice/no-results gates
    # above and for the same class of reason: a slice never invokes the repo's
    # gate script, so grading one would mark every declared step ABSENT and
    # redden a healthy slice.
    #
    # Unlike those gates this does NOT run before manifest.write for its own
    # sake -- it runs before it because the manifest is where the verdicts
    # live. It still corrects the exit code, and it must: a run that quietly
    # performed less than the repo's gate reporting exit 0 is the whole bug.
    # ABSENT counts against it exactly as FAILED does; SKIPPED never does.
    recorded_gate_steps: tuple[dict, ...] = ()
    if should_grade_gate_steps(slice_suite=slice_suite):
        recorded_gate_steps = grade_gate_steps(
            gate_steps,
            workdir=workdir,
            results_dirs=results_dirs,
            log_path=(run_log_name if log_captured else None),
        )
        for verdict in recorded_gate_steps:
            print(f"[supervisor] gate step {verdict['name']}: {verdict['verdict']} — {verdict['detail']}", flush=True)
        if not results.gate_steps_are_clean(recorded_gate_steps):
            print(
                f"[supervisor] run {run_id} did not confirm every gate step this repo declares; "
                f"refusing to report success. A run that performed less than the repo's own gate "
                f"is not a pass, whatever its command's exit code ({exit_code}) says.",
                flush=True,
            )
            exit_code = exit_code or 1

    # Written AFTER the slot is released: the manifest is a statement about a
    # finished run, and holding a scarce slot while writing a file would be
    # holding it for no reason.
    manifest.write(
        workdir,
        manifest.Manifest(
            run_id=run_id,
            wid=wid,
            suites=tuple(suites),
            exit_code=exit_code,
            # What the run ACTUALLY executed, recorded here because this is the
            # only moment both the run and its reports exist in one place. A
            # slice reports through its junit file; a full run writes
            # test-results/<stamp>/*.json, which results.executed_total reads
            # -- but ONLY from `results_dirs`, this run's OWN before/after
            # diff computed just above, never by guessing the newest stamp
            # directory in this shared, cross-run workdir (cassini-a0ah).
            #
            # The `if slice_suite` gate above stays where it is. It refuses to
            # BELIEVE a slice's exit code, which is a judgement, and its comment
            # is right that applying that judgement to a full run would redden
            # every one of them. Recording a number is not a judgement, so it is
            # safe for both, and it is what lets `cassini status` tell a
            # provisioning failure from a test failure (cassini-i480).
            executed=_executed_count(workdir, run_id=run_id, slice_suite=slice_suite, results_dirs=results_dirs),
            unhealthy_required=_captured_unhealthy_required(observer, wid=wid, run_id=run_id),
            # The one new fact this run states about itself that nothing
            # before cassini-8aob recorded at all: which of its own
            # directories are ITS, by name, so a client-side reader never
            # has to guess again (results.attributed_results() is the only
            # consumer that may read them).
            results_dirs=results_dirs,
            # cassini-4mjo: what DISAPPEARED from the same directory while
            # this run was in flight, by name -- the half of this run's own
            # before/after diff that used to be computed and discarded. Empty
            # on every ordinary run.
            results_dirs_vanished=results_dirs_vanished,
            # cassini-q1tg: the failure boundary above's own statement of
            # WHY, when an exception pre-empted this run before it reached
            # this write. None on every ordinary completion.
            provisioning_error=provisioning_error,
            # cassini-sk6l: the relative name of this run's own persisted
            # stdout/stderr, sitting right beside this manifest, when the
            # full-run branch above actually captured one -- None otherwise
            # (a slice, or a `tee` that could not be started). cassini-x5ap:
            # this run's OWN run-id-named file, not the shared fixed name --
            # a later run's own symlink update must never change what an
            # EARLIER run's already-written manifest claims about itself.
            log_path=(run_log_name if log_captured else None),
            # cassini-unhj: the relative name of this run's own captured
            # docker-events window, when the log above named atty's own
            # failure shape and a window was actually extracted -- None on
            # every ordinary run.
            image_events_path=image_events_path,
            # cassini-armt: the tail of this run's own output, so a reader of
            # this manifest sees the actual error instead of a pointer to a
            # container log that no longer exists. None on every ordinary
            # (zero-exit) run.
            failure_excerpt=failure_excerpt,
            # cassini-ihks: WHICH KIND of invocation this was -- the fact this
            # function has branched on since it was written (`if slice_suite`,
            # above) and, until now, discarded here. Without it a slice's own
            # perfectly healthy shape (exit 0, executed > 0, results_dirs empty,
            # because a slice grades through its junit report and never creates
            # a test-results directory) is indistinguishable from a full run
            # that provisioned nothing, and `cassini status` reported one as the
            # other. labels.Kind's own values, so this and the `cassini.kind`
            # label the live supervisor container carries cannot drift.
            kind=(labels.Kind.TEST if slice_suite else labels.Kind.RUN).value,
            # cassini-5lzl: this run's own verdict on every non-suite gate
            # step the repo declared. The evidence they were graded from dies
            # with this container; the verdicts do not.
            gate_steps=recorded_gate_steps,
            # cassini-s9p9: docker's own statement about whether the slice's
            # tests container hit its own memory ceiling -- read at the moment
            # that container exited, and the only place the answer survives it.
            # None for a full run, which starts no such container.
            oom_killed=oom_killed,
            # cassini-fcfa: whether the reaper removed the slice at its TTL,
            # and the stamp that verdict rests on. None for a full run.
            reaped_at_ttl=reaped_at_ttl,
            slice_expires_at=slice_expires_at,
        ),
    )
    print(f"[supervisor] run {run_id} finished exit={exit_code}", flush=True)
    return exit_code


def _executed_count(workdir: str, *, run_id: str, slice_suite: str | None, results_dirs: tuple[str, ...]) -> int | None:
    """How many tests this run executed, or None when that cannot be read.

    None is a real answer and never a stand-in for zero. A run whose reports are
    absent or unparseable has not been shown to execute nothing -- and reporting
    it as zero would mark it a provisioning failure, which is the false-red the
    slice gate's own comment warns about (cassini-i480, cassini-n782's shape).

    `results_dirs` is the full run's own before/after snapshot diff (computed
    once, above, in run()) -- passed straight through to results.executed_total()
    so it reads ONLY the directories this run itself produced, never whichever
    directory happens to sort newest in `workdir`'s shared, cross-run
    test-results/ (cassini-a0ah: `workdir` is reused by every run of one
    worktree, so "the latest one" can and did belong to a PREVIOUS run).
    Unused on the slice path, which never writes a stamp directory at all.

    `run_id` is the SLICE path's version of that same rule, and the reason this
    function takes one at all (cassini-ksd2). It read a fixed report name out of
    the same shared workdir, so the number recorded here -- the one `cassini
    status` prints -- could be the previous slice's count, reported for a run
    that executed nothing. This is a SECOND copy of run()'s own report read; the
    structural guard (tests/test_guards_identity_free_reads.py) could not see it
    while the function held no run identity to have ignored.
    """
    if slice_suite:
        report = os.path.join(workdir, lifecycle.slice_report_name(run_id))
        try:
            with open(report) as fh:
                _collected, executed = lifecycle.executed_counts(fh.read())
        except OSError:
            return None
        return executed
    return results.executed_total(workdir, results_dirs)


def main() -> None:
    ap = argparse.ArgumentParser(prog="cassini-supervisor", description="Owns one run inside a container.")
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--wid", required=True)
    ap.add_argument("--base", required=True, help="Root holding .slots (e.g. /srv/sa-runs)")
    ap.add_argument("--workdir", required=True, help="The run directory the suite executes in")
    ap.add_argument("--suite", action="append", default=[], help="Suite this run invokes; repeatable")
    ap.add_argument(
        "--max-parallel",
        type=int,
        default=lifecycle.DEFAULT_MAX_PARALLEL,
        help="Run-slot cap; must match the wrapper's",
    )
    ap.add_argument("--slice-suite", default=None, help="Run the command as a SLICE of this suite, in the app image")
    ap.add_argument("--worktree", default="", help="Worktree name, for labelling the slice")
    ap.add_argument("--branch", default=None, help="Branch, for labelling the slice")
    # The repo's box-side facts. Explicit flags rather than one serialised blob:
    # this argv is visible in `docker inspect` on a box where things go wrong,
    # and a base64 payload is exactly the shape this epic spent itself deleting.
    ap.add_argument("--compose-file", default="docker-compose.e2e.yml", help="Compose file that builds the image")
    ap.add_argument("--service", default="tests", help="Compose service to build and run the slice in")
    ap.add_argument("--db-image", default=None, help="Sidecar database image")
    ap.add_argument("--db-user", default="", help="Sidecar database user")
    ap.add_argument("--db-password", default="", help="Sidecar database password")
    ap.add_argument("--db-name", default="", help="Sidecar database name")
    ap.add_argument("--db-tmpfs", default="10g", help="Sidecar PGDATA tmpfs size")
    ap.add_argument("--no-db", action="store_true", help="This suite needs no database")
    ap.add_argument("--repo-env", action="append", default=[], help="KEY=VALUE for the slice container; repeatable")
    # JSON per step rather than a k=v pair (unlike --repo-env above): a regex
    # and a free-text skip reason both legitimately contain `=` and `;`, which
    # an environment variable's NAME cannot.
    ap.add_argument(
        "--gate-step",
        action="append",
        default=[],
        help="JSON describing one non-suite gate step this repo's runner performs; repeatable",
    )
    ap.add_argument("command", nargs=argparse.REMAINDER, help="The suite command, after --")
    args = ap.parse_args()

    # argparse.REMAINDER retains our leading option terminator. Every later
    # delimiter belongs to the runner and must reach it unchanged.
    command = args.command[1:] if args.command[:1] == ["--"] else list(args.command)
    if not command:
        ap.error("no command given")
    # cassini-2i57.22: the placed machine's limit arrives in this container's
    # environment, not as a flag (lifecycle.MACHINE_MAX_RUNS_ENV says why).
    # Only lifecycle.supervisor_spec() writes it, so a value that is not a run
    # count is refused rather than guessed at.
    raw_limit = os.environ.get(lifecycle.MACHINE_MAX_RUNS_ENV, "")
    machine_max_runs = int(raw_limit) if raw_limit.isascii() and raw_limit.isdigit() else None
    if raw_limit and (machine_max_runs is None or machine_max_runs < 1):
        ap.error(f"{lifecycle.MACHINE_MAX_RUNS_ENV}={raw_limit!r} is not a number of runs")

    # cassini-ud13: the names a slice's launch forwarded, in this container's
    # environment beside their values, written by lifecycle.supervisor_spec()
    # alone. A name that is not a variable name, or one cassini sets here
    # itself, is refused rather than handed to the slice.
    forwarded = tuple(name for name in os.environ.get(lifecycle.FORWARDED_ENV, "").split(",") if name)
    for name in forwarded:
        if not runenv.ENV_NAME.fullmatch(name):
            ap.error(f"{lifecycle.FORWARDED_ENV} names {name!r}, which is not a variable name")
        if name in lifecycle.SUPERVISOR_OWN_ENV:
            ap.error(f"{lifecycle.FORWARDED_ENV} names {name}, which cassini sets in this container itself")

    # The supervisor is an entry point: it builds its daemon capabilities once,
    # here, and hands them down (cassini-ry7g.3).
    sys.exit(
        run(
            observer=daemon.observer(),  # noqa: TID251
            mutator=daemon.mutator(),  # noqa: TID251
            run_id=args.run_id,
            slice_suite=args.slice_suite,
            worktree=args.worktree,
            branch=args.branch,
            compose_file=args.compose_file,
            service=args.service,
            db=(
                lifecycle.DbFacts(
                    image=args.db_image,
                    user=args.db_user,
                    password=args.db_password,
                    db=args.db_name,
                    tmpfs_size=args.db_tmpfs,
                )
                if args.db_image
                else None
            ),
            needs_db=(False if args.no_db else (True if args.db_image else None)),
            repo_env=dict(kv.split("=", 1) for kv in args.repo_env if "=" in kv),
            gate_steps=tuple(profile.gate_step_from_arg(raw) for raw in args.gate_step),
            wid=args.wid,
            base=args.base,
            workdir=args.workdir,
            suites=tuple(args.suite),
            command=command,
            max_parallel=args.max_parallel,
            machine_max_runs=machine_max_runs,
            forwarded=forwarded,
        )
    )


if __name__ == "__main__":  # pragma: no cover
    main()
