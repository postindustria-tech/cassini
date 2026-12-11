"""The wrapper's ATTACH decision, driven rather than read.

Everything else covering `bin/salesagent-remote-run` asserts on its TEXT. A scan
proves a string is present; it cannot tell whether the branch is reachable,
whether the surrounding conditional inverted, or whether an edit left the string
in a dead path (cassini-03k.21).

That gap matters most exactly here. ATTACH decides between attaching to a live
run and launching a new one, and both errors are expensive:

  - answer "not live" for a live run -> a SECOND run launches on top of it
  - answer "live" for a finished run -> the old run's results are reported as
    the new run's, which is cassini-03k.16 — a false green a human caught only
    by going and looking at the box

So this executes the real script with stubbed binaries on PATH and asserts on
what it DOES: which commands it invoked, in which order.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests import conftest

WRAPPER = Path(__file__).resolve().parent.parent / "bin" / "salesagent-remote-run"


class Result:
    """What the wrapper did, and what it told the user — both are behaviour."""

    def __init__(self, calls: str, output: str, code: int = 0, start_run_env: dict[str, str] | None = None):
        self.calls = calls
        self.output = output
        self.code = code
        # None when start-run was never invoked (e.g. attached to a live run) —
        # distinct from an empty dict, which would claim start-run ran with
        # nothing in its environment at all.
        self.start_run_env = start_run_env


# `cassini is-live` exits 0 when a run is in flight, 1 when not. Everything else
# the stub answers benignly so the script reaches its decision.
#
# start-run additionally dumps its own environment to $START_RUN_ENV — the
# tuning vars (BDD_DIST, PYTEST_XDIST_AUTO_NUM_WORKERS, ...) are set in the
# WRAPPER's shell and only matter if they actually reach this point as real
# inherited env vars, not merely as text somewhere in the script. A bug here
# once regressed silently (commit d3c4f54) because the only verification was
# a manual `docker inspect` on a real box after the fact — this is the
# automated pin cassini-i04's own architect review asked for.
STUB = """#!/bin/sh
echo "$0 $*" >> "$CALLS"
case "$1" in
  is-live) exit ${IS_LIVE_RC:-1} ;;
  start-run) env > "$START_RUN_ENV"; echo "sa-stub-supervisor-deadbeef" ;;
  follow)
    [ -n "${FOLLOW_STARTED:-}" ] && : > "$FOLLOW_STARTED"
    [ -n "${FOLLOW_SLEEP:-}" ] && sleep "$FOLLOW_SLEEP"
    exit ${FOLLOW_RC:-0} ;;
esac
exit 0
"""


@pytest.fixture
def harness(tmp_path):
    """A git repo, a bin of stubs, and a calls log. Returns a runner."""
    repo = tmp_path / "repo"
    repo.mkdir()
    # env=conftest.scrubbed_git_env() -- defense-in-depth (cassini-ux57) against
    # the GIT_DIR-leak class of bug (cassini-84, ad6a895 fixed the hook-level
    # cause; this is the test-side follow-up).
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=conftest.scrubbed_git_env())
    (repo / "run_all_tests.sh").write_text("#!/bin/sh\nexit 0\n")

    binz = tmp_path / "bin"
    binz.mkdir()
    calls = tmp_path / "calls.log"
    calls.write_text("")
    start_run_env_file = tmp_path / "start_run_env.log"
    follow_started_file = tmp_path / "follow_started.marker"
    for name in ("cassini", "ssh", "rsync", "scp", "docker"):
        p = binz / name
        p.write_text(STUB)
        p.chmod(0o755)

    def run(
        *args,
        is_live_rc=1,
        follow_rc=0,
        local=False,
        caller_env=None,
        follow_sleep=None,
        interrupt_when_following=False,
        send_signal=signal.SIGINT,
    ):
        # Base env is scrubbed of the GIT_DIR-leak vars (cassini-ux57), not raw
        # os.environ -- the wrapper itself shells out to real `git rev-parse`
        # (bin/salesagent-remote-run) against `repo`, and would otherwise be
        # misdirected at whatever gitdir this test process inherited.
        env = {
            **conftest.scrubbed_git_env(),
            "PATH": f"{binz}:{os.environ['PATH']}",
            "CALLS": str(calls),
            "START_RUN_ENV": str(start_run_env_file),
            "IS_LIVE_RC": str(is_live_rc),
            "FOLLOW_RC": str(follow_rc),
            "REMOTE_TEST_HOST": "stub-host",
            **(caller_env or {}),
        }
        if follow_sleep is not None:
            env["FOLLOW_SLEEP"] = str(follow_sleep)
        # CASSINI_LOCAL=1 is the documented override for "this IS the workload
        # host", which is the only way to exercise that branch off the box.
        if local:
            env["CASSINI_LOCAL"] = "1"
        if not interrupt_when_following:
            r = subprocess.run(
                ["bash", str(WRAPPER), *args], cwd=repo, env=env, capture_output=True, text=True, timeout=60
            )
            out, code = r.stdout + r.stderr, r.returncode
        else:
            # Synchronised on the stub's OWN marker, not a fixed sleep -- a
            # fixed delay is exactly the flake this became under -n auto: the
            # signal can arrive before the wrapper has even reached the
            # `cassini follow` line (still in is-live/sync/start-run) under
            # load, killing the WRAPPER itself with an untrapped SIGINT before
            # its trap is installed, rather than the follow child it is meant
            # to interrupt.
            follow_started_file.unlink(missing_ok=True)
            env["FOLLOW_STARTED"] = str(follow_started_file)
            # A real terminal Ctrl-C hits the WHOLE foreground process group --
            # both this script and the `cassini follow` child it is waiting on
            # -- not just the wrapper itself. start_new_session=True puts the
            # wrapper (and everything it spawns, since nothing here calls
            # setsid on itself) in its OWN group, so killpg on that group
            # reproduces exactly that shape without touching the test runner's
            # own process group.
            p = subprocess.Popen(
                ["bash", str(WRAPPER), *args],
                cwd=repo,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                start_new_session=True,
            )
            deadline = time.monotonic() + 30
            while not follow_started_file.exists():
                if time.monotonic() > deadline:
                    p.kill()
                    raise TimeoutError("cassini follow was never reached")
                time.sleep(0.01)
            os.killpg(os.getpgid(p.pid), send_signal)
            out, _ = p.communicate(timeout=60)
            code = p.returncode
        start_run_env = None
        if start_run_env_file.exists():
            start_run_env = dict(
                line.split("=", 1) for line in start_run_env_file.read_text().splitlines() if "=" in line
            )
        return Result(calls=calls.read_text(), output=out, code=code, start_run_env=start_run_env)

    return run


class TestTheAttachDecisionIsDriven:
    def test_a_live_run_is_attached_to_not_relaunched(self, harness):
        """The duplicate-run failure. If is-live says a run is in flight, the
        wrapper must NOT start another one."""
        calls = harness("ci", "unit", is_live_rc=0).calls
        assert "is-live" in calls, "never even asked"
        assert "start-run" not in calls, f"launched a duplicate on top of a live run:\n{calls}"

    def test_no_live_run_means_it_launches(self, harness):
        """The inverse, which is what makes the test above meaningful — a
        wrapper that never launches would pass it trivially."""
        calls = harness("ci", "unit", is_live_rc=1).calls
        assert "start-run" in calls, f"never launched when nothing was in flight:\n{calls}"

    def test_it_asks_before_deciding(self, harness):
        """is-live must precede start-run, not follow it."""
        calls = harness("ci", "unit", is_live_rc=1).calls.splitlines()
        asked = next(i for i, c in enumerate(calls) if "is-live" in c)
        launched = next(i for i, c in enumerate(calls) if "start-run" in c)
        assert asked < launched, f"decided before asking:\n{calls}"

    def test_the_suite_is_passed_through_to_the_supervisor(self, harness):
        """Without --suite the manifest records "suites": [] and cannot answer
        "did this suite actually run?" — the whole reason it exists."""
        calls = harness("ci", "unit", is_live_rc=1).calls
        start = next(c for c in calls.splitlines() if "start-run" in c)
        assert "--suite unit" in start, f"suite not forwarded: {start}"


class TestTheAttachDecisionReadsAllThreeLivenessCodes:
    """cassini-ai07: `cassini is-live` is tri-state (0 live, 1 not live, 2
    could not reach the daemon), and the wrapper used to fold ANY non-zero
    exit -- including 2 -- into "not live", then rsync over and launch a
    second full run beside one it simply could not see.

    Exit 2 must never take either branch a boolean read would take it to: not
    "attach" (there may be nothing there to attach to) and not "launch" (there
    may already be a live one). It must refuse.
    """

    def test_an_unreachable_daemon_refuses_to_launch(self, harness):
        r = harness("ci", "unit", is_live_rc=2)
        assert "start-run" not in r.calls, f"launched on an UNKNOWN liveness read:\n{r.calls}"

    def test_an_unreachable_daemon_does_not_silently_attach_either(self, harness):
        """Not the other boolean answer either -- there is no evidence a run
        exists, only that the question could not be answered."""
        out = harness("ci", "unit", is_live_rc=2).output
        assert "ATTACHING" not in out

    def test_an_unreachable_daemon_is_a_distinct_nonzero_exit(self, harness):
        r = harness("ci", "unit", is_live_rc=2)
        assert r.code == 2, f"exit 2 from is-live was not surfaced as such: {r.code}"

    def test_an_unreachable_daemon_explains_itself(self, harness):
        out = harness("ci", "unit", is_live_rc=2).output
        assert "FATAL" in out
        assert "is-live" in out or "daemon" in out.lower()

    def test_the_sync_never_runs_on_an_unknown_liveness_read(self, harness):
        """The other half of the guarantee this seam exists for -- refusing to
        launch also means refusing to rsync over whatever may already be
        running."""
        r = harness("ci", "unit", is_live_rc=2)
        pushed = [c for c in r.calls.splitlines() if "cassini sync" in c or " sync " in c]
        assert pushed == [], f"synced despite an unresolved liveness check:\n{chr(10).join(pushed)}"


class TestTheBannerDistinguishesAttachedFromLaunched:
    """Saying "launched" after attaching is what made a non-run read as a pass.

    The id returned is a WORKTREE id, so `cassini status` then reports whatever
    that worktree last produced — a previous run's green results, indistinguish-
    able from this invocation having succeeded (cassini-03k.16). A human noticing
    "I don't see a signing run on the box" was the only thing that caught it.
    """

    def test_attaching_says_so_and_warns_about_stale_results(self, harness):
        out = harness("--detach", "ci", "unit", is_live_rc=0).output
        assert "ATTACHED" in out
        assert "PREDATE" in out, "no warning that fetched results may be older than the code"
        assert "launched, not waiting" not in out, "claimed a launch after attaching"

    def test_launching_announces_the_supervisor_not_an_attach(self, harness):
        """A launch announces the supervisor it started. Written the other way
        first — asserting the old path's "launched, not waiting" — and the
        failure was the test being wrong about which branch runs."""
        out = harness("--detach", "ci", "unit", is_live_rc=1).output
        assert "supervisor" in out.lower(), "no indication a supervisor was launched"
        assert "ATTACHED" not in out, "claimed an attach while launching"

    def test_the_remedy_does_not_point_at_a_file_the_new_path_never_writes(self, harness):
        """The advice used to be `pgrep -af .sa-run.sh` — an artefact only the
        OLD payload creates. Following it after a supervisor-path run finds
        nothing and "confirms" the run is absent when it is running fine."""
        out = harness("--detach", "ci", "unit", is_live_rc=0).output
        assert ".sa-run.sh" not in out, "still points at an old-path artefact"
        assert "cassini status" in out


class TestAttachingDoesNotOverwriteALiveTree:
    """The wrapper's own stated guarantee, next to the ATTACH decision:

        "ATTACH to it — do NOT rsync over a live tree or launch a duplicate."

    The duplicate half is covered above. This is the other half, and it is the
    more destructive one: rsyncing over a directory while a suite is executing
    in it swaps files under a running pytest — the run then reports results for
    a mixture of two trees, which is a false result rather than a crash.
    """

    def test_a_live_run_is_not_synced_over(self, harness):
        """The guarantee is about the PUSH — `cassini sync`, which overwrites the
        run directory on the box. Pulling results BACK afterwards is harmless and
        desirable, and an earlier version of this test forbade any rsync at all,
        so it failed the moment following a finished run correctly pulled its
        reports. The destructive direction is the one to pin.
        """
        r = harness("ci", "unit", is_live_rc=0)
        pushed = [c for c in r.calls.splitlines() if "cassini sync" in c or " sync " in c]
        assert pushed == [], f"synced over a live tree:\n{chr(10).join(pushed)}"

    def test_a_normal_launch_does_sync(self, harness):
        """The inverse — otherwise a wrapper that never synced would pass."""
        r = harness("ci", "unit", is_live_rc=1)
        assert "cassini sync" in r.calls or "rsync" in r.calls, f"never synced the tree before launching:\n{r.calls}"


class TestFollowingUsesTheDaemonWhenItCan:
    """A supervisor run writes neither .sa-run.log nor .sa-run.exit, so the file
    tail shows nothing and the poll answers RUNNING forever (cassini-03k.22).

    `cassini follow` returns 127 when there is no supervisor container — which
    is precisely how an OLD-path run identifies itself, so the fallback needs no
    separate question asked of the box.
    """

    def test_it_asks_the_daemon_before_tailing_a_file(self, harness):
        # --nodetach, because detaching is the default: attaching and then
        # returning immediately is correct there, and following is exactly what
        # --nodetach means.
        r = harness("--nodetach", "ci", "unit", is_live_rc=0)
        assert "follow" in r.calls, f"went straight to the file tail:\n{r.calls}"

    def test_the_follow_precedes_any_file_poll(self, harness):
        lines = harness("--nodetach", "ci", "unit", is_live_rc=0).calls.splitlines()
        followed = next((i for i, c in enumerate(lines) if " follow " in c), None)
        polled = next((i for i, c in enumerate(lines) if ".sa-run.exit" in c), None)
        assert followed is not None, "never tried the daemon"
        if polled is not None:
            assert followed < polled, "polled the old-path file before asking the daemon"


class ThereIsOnlyOneWayToRun:
    """No flag selects a path, because there is only one."""

    def test_a_bare_run_launches_a_supervisor(self, harness):
        assert "start-run" in harness("ci", "unit").calls


class TestTheWrapperRunsNoRemoteCommandsItself:
    """It used to ssh to the box directly, wrapping each command in a
    self-elevation guard (`su - claudeuser` when running as root) because
    claudeuser owns /srv/sa-runs and a root-context run permanently EACCES-blocks
    every other CI identity.

    That guard is not weakened — it is unnecessary here now. Every remote
    command is a `cassini` call, and cassini.runtime owns transport and
    identity, so there is exactly one place where "how do I reach the box"
    is answered. The helpers were left behind by the payload removal, still
    defined and called nowhere.
    """

    def test_it_does_not_ssh_directly(self, harness):
        calls = harness("ci", "unit").calls
        direct = [c for c in calls.splitlines() if "/ssh " in c]
        assert direct == [], f"the wrapper is doing its own transport again:\n{direct}"

    def test_every_remote_step_goes_through_cassini(self, harness):
        # The BINARY is the first token's basename — splitting the whole line on
        # "/" returns the tail of the last path argument, which is how the first
        # version of this test "failed" on a perfectly correct rsync.
        bins = [c.split()[0].rsplit("/", 1)[-1] for c in harness("ci", "unit").calls.splitlines() if c.strip()]
        assert all(b in ("cassini", "rsync") for b in bins), bins


class TestTheSuiteExitCodeSurvives:
    """The worst bug of the cutover, and the one after it.

    Making the supervisor path the default left `exit 0` immediately after
    launch, so `./run_all_tests.sh` returned 0 the instant a run STARTED -
    indistinguishable from a suite that passed. A false green on every
    invocation, which is the precise failure this epic exists to remove.

    Fixing that exposed the next one: rc was read from `cat $runexit`, a variable
    deleted with the payload, so the read produced 1 no matter what happened. A
    false RED - better only because someone investigates it.

    The code now comes from the supervisor container's own State.ExitCode, via
    `cassini follow`.
    """

    def test_nodetach_propagates_a_passing_suite(self, harness):
        assert harness("--nodetach", "ci", "unit", follow_rc=0).code == 0

    def test_nodetach_propagates_a_failing_suite(self, harness):
        # 5, not 2/3/127: those three are `cassini follow`'s own reserved
        # meta-codes (cassini-wxzn, see TestCompletionReadsAllOfFollowsExitCodes
        # below) and must NOT be read as the suite's own exit code.
        assert harness("--nodetach", "ci", "unit", follow_rc=5).code == 5

    def test_nodetach_actually_waits(self, harness):
        """If it never follows, it cannot know the outcome it reports."""
        assert "follow" in harness("--nodetach", "ci", "unit").calls

    def test_the_default_detaches(self, harness):
        r = harness("ci", "unit")
        assert r.code == 0
        assert "follow" not in r.calls

    def test_the_default_warns_that_zero_means_launched(self, harness):
        """Detaching by default means exit 0 no longer describes the suite. An
        exit code that does not mean what a reader assumes MUST say so — that
        assumption is exactly what a false green exploits."""
        out = harness("ci", "unit").output
        assert "DETACHED" in out
        assert "LAUNCHED, NOT passed" in out
        assert "--nodetach" in out, "no way offered to get the real result"

    def test_the_old_detach_flag_still_works(self, harness):
        """It was the opt-in before this became the default. Erroring on a flag
        that used to work would break existing scripts for no reason."""
        assert harness("--detach", "ci", "unit").code == 0

    def test_reports_come_back_on_a_finished_run(self, harness):
        pulls = [c for c in harness("--nodetach", "ci", "unit").calls.splitlines() if "rsync" in c]
        assert pulls, "a finished run left its reports on the box"


class TestAmbiguityIsNeverReportedAsSuccess:
    """When the wrapper cannot learn the outcome, it must not invent one.

    `cassini follow` returns 127 when there is no supervisor to follow — the run
    never started, or it belongs to a worktree with nothing in flight. The
    wrapper then knows only that it does NOT know, and exit 75 (EX_TEMPFAIL)
    says exactly that. Returning 0 there would be a fabricated pass, which is the
    failure mode this entire epic exists to remove; returning the suite's usual
    codes would be a fabricated result of a different kind.
    """

    def test_an_unfollowable_run_exits_75_not_0(self, harness):
        r = harness("--nodetach", "ci", "unit", follow_rc=127)
        assert r.code == 75, f"ambiguity reported as {r.code}"

    def test_it_says_the_run_was_not_torn_down(self, harness):
        """The user's next question is 'did I just lose it?'. The answer is no,
        and the banner has to say so or they will assume the worst."""
        out = harness("--nodetach", "ci", "unit", follow_rc=127).output
        assert "NOT FINISHED" in out
        assert "Nothing was torn down" in out

    def test_it_offers_a_way_to_recover_the_result(self, harness):
        out = harness("--nodetach", "ci", "unit", follow_rc=127).output
        assert "cassini status" in out and "cassini kill" in out

    def test_no_reports_are_pulled_for_an_unknown_outcome(self, harness):
        """Pulling reports for a run whose state is unknown is how yesterday's
        numbers get published as today's."""
        calls = harness("--nodetach", "ci", "unit", follow_rc=127).calls
        assert not [c for c in calls.splitlines() if "rsync" in c and "test-results" in c]


class TestCompletionReadsAllOfFollowsExitCodes:
    """cassini-wxzn: `[ "$_supervisor_rc" = 127 ] && state=UNKNOWN || state=DONE`
    treated EVERY non-127 code as "the suite finished" -- including `cassini
    follow`'s own exit 2 (Unobserved: the result could not be read at all,
    cassini/lifecycle.py:Unobserved) and exit 3 (ProvisioningStuck: `follow`
    gave up WAITING on a stuck dependency, cassini-afyh) -- so both got reported
    as the suite's own exit code at the bottom of the script. A run that never
    finished, or whose result cassini could not even read, must never be
    reported as a suite RESULT.
    """

    def test_unobserved_is_not_reported_as_the_suites_result(self, harness):
        """Exit 2 (Unobserved) must take the same EX_TEMPFAIL path as 127, not
        be read as the suite failing with exit code 2."""
        r = harness("--nodetach", "ci", "unit", follow_rc=2)
        assert r.code == 75, f"an unreadable result was reported as a suite outcome: {r.code}"

    def test_unobserved_says_why(self, harness):
        out = harness("--nodetach", "ci", "unit", follow_rc=2).output
        assert "NOT FINISHED" in out
        assert "could not be read" in out

    def test_provisioning_stuck_is_not_reported_as_the_suites_result(self, harness):
        """Exit 3 (ProvisioningStuck) means cassini gave up WAITING -- the run
        itself is still going on the box. Reporting exit code 3 as the suite's
        result would be a fabricated FAIL for a run that has not finished."""
        r = harness("--nodetach", "ci", "unit", follow_rc=3)
        assert r.code == 75, f"an abandoned wait was reported as a suite outcome: {r.code}"

    def test_provisioning_stuck_says_why(self, harness):
        out = harness("--nodetach", "ci", "unit", follow_rc=3).output
        assert "NOT FINISHED" in out
        assert "stuck" in out.lower()

    def test_neither_reserved_code_pulls_reports(self, harness):
        for rc in (2, 3):
            calls = harness("--nodetach", "ci", "unit", follow_rc=rc).calls
            pulled = [c for c in calls.splitlines() if "rsync" in c and "test-results" in c]
            assert not pulled, f"pulled reports for an unresolved follow_rc={rc}:\n{calls}"

    def test_an_ordinary_code_still_completes(self, harness):
        """The inverse of both -- otherwise a wrapper that never reported DONE
        would pass every test above trivially."""
        r = harness("--nodetach", "ci", "unit", follow_rc=0)
        assert r.code == 0
        pulled = [c for c in r.calls.splitlines() if "rsync" in c and "test-results" in c]
        assert pulled, "a genuinely finished run never pulled its reports"


class TestAnInterruptedFollowIsNeverReportedAsCompletion:
    """cassini-wxzn: a killed local `cassini follow` is exactly the shape a
    bare `rc != 127` check cannot distinguish from a real completion. A signal
    that hits the followed process mid-stream can leave it exiting 0 (Python's
    ordinary exit for a cleanly-caught interrupt, or ssh/docker's own) -- which
    reads exactly like a passing suite unless the wrapper also asks whether ITS
    OWN wait was interrupted.
    """

    def test_an_interrupted_follow_does_not_report_success(self, harness):
        r = harness("--nodetach", "ci", "unit", follow_sleep=5, follow_rc=0, interrupt_when_following=True)
        assert r.code != 0, "a killed follow process was reported as a passing suite"

    def test_an_interrupted_follow_exits_75(self, harness):
        r = harness("--nodetach", "ci", "unit", follow_sleep=5, follow_rc=0, interrupt_when_following=True)
        assert r.code == 75, f"an interrupted wait was reported as {r.code}, not EX_TEMPFAIL"

    def test_an_interrupted_follow_says_so(self, harness):
        out = harness("--nodetach", "ci", "unit", follow_sleep=5, follow_rc=0, interrupt_when_following=True).output
        assert "NOT FINISHED" in out
        assert "interrupted" in out.lower()

    def test_an_interrupted_follow_pulls_no_reports(self, harness):
        calls = harness("--nodetach", "ci", "unit", follow_sleep=5, follow_rc=0, interrupt_when_following=True).calls
        pulled = [c for c in calls.splitlines() if "rsync" in c and "test-results" in c]
        assert not pulled, f"pulled reports for an interrupted wait:\n{calls}"

    def test_an_uninterrupted_follow_is_unaffected(self, harness):
        """Otherwise every assertion above would pass for a wrapper that always
        reports EX_TEMPFAIL, interrupted or not."""
        r = harness("--nodetach", "ci", "unit", follow_sleep=0.2, follow_rc=0)
        assert r.code == 0


class TestLocalModeTakesADifferentBranch:
    """Running ON the workload host, where nothing needs a network hop.

    CASSINI_LOCAL=1 (or hostname cassini-vm) makes rpull a plain local rsync and
    swaps the banners. It was the last branch of this file with no behavioural
    coverage — recorded as a gap on cassini-03k.21 rather than left implied,
    because "cassini only runs from the Mac or the host" is a convention, not an
    enforcement, and the override exists precisely so it can be exercised.

    The distinction that matters: LOCAL means the WORKLOAD machine (the KVM
    guest), never the physical host. Matching the host here once dispatched the
    full heavy suite onto bare metal from a box-native session — the exact
    workload the VM exists to contain.
    """

    def _run(self, harness, *args):
        return harness(*args, local=True)

    def test_it_announces_a_local_run(self, harness):
        assert "LOCAL RUN" in self._run(harness, "--nodetach", "ci", "unit").output

    def test_reports_are_still_copied(self, harness):
        """$dir is a separate snapshot from the worktree even locally, so this
        is a real copy rather than a no-op — reading $dir directly is how you
        read a tree mid-rsync."""
        calls = self._run(harness, "--nodetach", "ci", "unit").calls
        assert [c for c in calls.splitlines() if "rsync" in c], "no reports copied locally"

    def test_the_suite_code_still_propagates(self, harness):
        assert harness("--nodetach", "ci", "unit", follow_rc=6, local=True).code == 6

    def test_remote_mode_says_remote(self, harness):
        """The inverse, so the banner assertion above cannot pass trivially."""
        assert "REMOTE RUN" in harness("--nodetach", "ci", "unit").output


class TestTheWrapperCarriesNoFactsOfItsOwn:
    """Three defaults lived in this file beside cassini's own, kept in step by
    hand. Two had already drifted, and one of the drifts printed a warning on
    every single run today that everybody read past:

        [supervisor] slot cap disagreement: this run wants 2, the box was
        provisioned with 5 (see /srv/sa-runs/.slots/.cap). Using 5.

    REMOTE_TEST_MAX defaulted to 5 here, to 2 in cassini, and this file's own
    header comment said 4 — three numbers for one fact. The header also
    documented REMOTE_TEST_HOST's default as `controller-host`, which is the BARE-METAL
    host, in the file whose entire job is routing work to the VM instead
    (cassini-03k.12), and REMOTE_TEST_BASE as /root/sa-runs, which has not been
    true for longer than that.

    MAXP was worse than wrong: it was assigned and never referenced. A producer
    with no consumer looks healthy from either end.
    """

    def _wrapper(self) -> str:
        from pathlib import Path

        text = (Path(__file__).resolve().parent.parent / "bin" / "salesagent-remote-run").read_text()
        return "\n".join(ln for ln in text.splitlines() if not ln.strip().startswith("#"))

    def test_the_host_is_not_defaulted_here(self):
        assert "controller-host" not in self._wrapper(), "the wrapper hardcodes a box again"

    def test_the_slot_cap_is_not_defaulted_here(self):
        assert "REMOTE_TEST_MAX" not in self._wrapper(), "the wrapper carries its own slot cap again"

    def test_the_host_comes_from_cassini(self):
        assert "cassini host" in self._wrapper()

    def test_cassini_host_is_real_and_agrees_with_the_transport(self):
        from typer.testing import CliRunner

        from cassini import main, runtime

        out = CliRunner().invoke(main.app, ["host"])
        assert out.exit_code == 0, out.output
        assert out.output.strip() == runtime.host()

    def test_the_requested_cap_matches_what_the_box_is_provisioned_with(self):
        """The disagreement was not harmful — the supervisor uses the box's .cap
        and says so — but a warning that fires on every healthy run is a warning
        nobody reads when it finally matters."""
        import inspect

        from cassini import main

        src = inspect.getsource(main.start_run_cmd)
        assert "DEFAULT_MAX_PARALLEL" in src, "the CLI carries its own slot-cap default again"


class TestTuningVarsReachStartRun:
    """cassini-i04: the wrapper's `: "${VAR:=default}"` lines (BDD_DIST,
    PYTEST_XDIST_AUTO_NUM_WORKERS, INTEGRATION_XDIST_N, E2E_WORKERS,
    BDD_XDIST_N) set a default that is INTENDED to reach `cassini start-run`
    as a real inherited env var — but bash's `:` form sets a local,
    non-exported variable. It silently regressed once already (commit
    d3c4f54 deleted the old base64-pack mechanism, which used `${!v:-}`
    indirect expansion and could read non-exported locals; `: "${VAR:=x}"`
    was correct for THAT mechanism and became inert the moment it was
    replaced) with no test catching it — the only verification was a manual
    `docker inspect` on a real box after the fact. This is the automated pin
    the architect review asked for, so a future edit here cannot regress
    silently again.
    """

    def test_a_bare_full_run_exports_all_five_tuning_vars(self, harness):
        result = harness("ci")
        assert result.start_run_env is not None, "start-run was never invoked"
        assert result.start_run_env.get("BDD_DIST") == "load"
        assert result.start_run_env.get("PYTEST_XDIST_AUTO_NUM_WORKERS") == "16"
        assert result.start_run_env.get("INTEGRATION_XDIST_N") == "auto"
        assert result.start_run_env.get("E2E_WORKERS") == "8"
        assert result.start_run_env.get("BDD_XDIST_N") == "16"

    def test_an_explicit_bdd_suite_list_also_exports_all_five(self, harness):
        """`_engage` (E2E_WORKERS/BDD_XDIST_N specifically) requires bdd to
        actually be part of what's running — an explicit suite LIST naming
        it (matched against $1 itself, not a `ci`-prefixed $2) must engage
        the same as a bare full run."""
        result = harness("unit,bdd")
        assert result.start_run_env is not None
        assert result.start_run_env.get("E2E_WORKERS") == "8"
        assert result.start_run_env.get("BDD_XDIST_N") == "16"

    def test_a_suite_list_without_bdd_still_exports_the_unconditional_three_but_not_the_gated_two(self, harness):
        """The three that apply regardless of which suites run (BDD_DIST,
        PYTEST_XDIST_AUTO_NUM_WORKERS, INTEGRATION_XDIST_N) still export —
        they are not gated on `_engage` at all. E2E_WORKERS/BDD_XDIST_N stay
        unset: provisioning per-worker e2e servers for a run that will never
        touch bdd would spin up 8 idle servers for nothing."""
        result = harness("ci", "unit")
        assert result.start_run_env is not None
        assert result.start_run_env.get("BDD_DIST") == "load"
        assert result.start_run_env.get("PYTEST_XDIST_AUTO_NUM_WORKERS") == "16"
        assert result.start_run_env.get("INTEGRATION_XDIST_N") == "auto"
        assert "E2E_WORKERS" not in result.start_run_env, "engaged the per-worker e2e path for a bdd-less run"
        assert "BDD_XDIST_N" not in result.start_run_env, "engaged the per-worker e2e path for a bdd-less run"

    def test_a_callers_own_value_is_not_overridden(self, harness):
        """`: "${VAR:=x}"` only sets when VAR is unset — a caller who already
        exported a value must have it survive, not get silently replaced."""
        result = harness("ci", caller_env={"PYTEST_XDIST_AUTO_NUM_WORKERS": "4"})
        assert result.start_run_env is not None
        assert result.start_run_env.get("PYTEST_XDIST_AUTO_NUM_WORKERS") == "4"
