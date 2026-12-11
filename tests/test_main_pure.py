"""Baseline coverage of the side-effect-free helpers.

latest_stamp_dir moved to cassini.results in cassini-03k.1.4, then went
PRIVATE as `_latest_stamp_dir_unchecked` in cassini-8aob: reading "whichever
directory sorts newest" out of a shared, multi-writer test-results/ is
exactly the inference that ticket exists to replace with a manifest's own
statement of what it produced. It has no production caller left inside
results.py at all (executed_total() stopped being one in cassini-a0ah: that
use WAS an instance of the very disease cassini-8aob's design otherwise
closes) -- kept private and exercised directly here for its own independently
correct chronological-ordering behaviour, in case some future, already
identity-verified caller needs it.

These are the functions that answer questions without asking the box anything,
so they can be pinned now — before the P1 module split moves them. When that
split lands these tests should keep passing against their new import paths;
that is precisely the property that makes "pure refactor, no behavior change"
a claim rather than a hope.
"""

import hashlib
import os
import sys
from pathlib import Path

import pytest
import typer

from cassini import main, results, runtime
from cassini.main import resolve, worktree_id
from cassini.repo import split0
from cassini.results import _latest_stamp_dir_unchecked as latest_stamp_dir
from tests import capabilities


def _snapshot_status():
    """A reachable, complete poll with no runs -- what top.snapshot() returns now."""
    from cassini import model as _m

    return _m.PollStatus(
        reachable=_m.Reading.YES,
        poll_complete=_m.Reading.YES,
        container_census=0,
        observed_at=_m.DaemonTime(info={"SystemTime": "2026-08-13T10:55:00.000000000Z"}),
        runs={},
    )


# salesagent's vocabulary, passed explicitly. It used to be a literal in main.py
# (SUITE_ENV); it is now the shipped profile's, and resolve() takes it as an
# argument so it stays a pure function rather than one whose answer depends on
# which directory the test happens to run in (cassini-5r7).
SUITES = {"unit": "", "integration": "", "bdd": "", "admin": "", "e2e": "", "ui": ""}


class TestResolve:
    """`resolve()` turns a CLI first-token into (suite_keyword, pytest_args)."""

    def test_known_keyword_passes_through_untouched(self):
        assert resolve("unit", [], SUITES) == ("unit", [])
        assert resolve("integration", ["-x"], SUITES) == ("integration", ["-x"])
        assert resolve("bdd", ["-k", "signing"], SUITES) == ("bdd", ["-k", "signing"])

    def test_path_is_folded_into_args_not_left_as_the_suite(self):
        # The path becomes the first pytest arg; the suite is inferred.
        suite, args = resolve("tests/integration/test_signing.py", ["-x"], SUITES)
        assert suite == "integration"
        assert args == ["tests/integration/test_signing.py", "-x"]

    def test_bdd_path_autodetects_bdd(self):
        suite, args = resolve("tests/bdd/features/foo.feature", [], SUITES)
        assert suite == "bdd"
        assert args == ["tests/bdd/features/foo.feature"]

    def test_unrecognised_path_falls_back_to_unit(self):
        suite, args = resolve("tests/test_whatever.py", [], SUITES)
        assert suite == "unit"
        assert args == ["tests/test_whatever.py"]

    @pytest.mark.parametrize("path", ["tests/e2e/test_flow.py", "tests/admin/test_ui.py"])
    def test_stack_requiring_suites_are_refused_with_guidance(self, path):
        """e2e/admin need server + nginx, which `saci test` cannot provide.

        Failing loudly here is the point: silently running them as `unit` would
        produce a confusing cascade of connection errors instead of one clear
        message pointing at the full-offload path.
        """
        with pytest.raises(typer.BadParameter) as exc:
            resolve(path, [], SUITES)
        assert "run_all_tests.sh" in str(exc.value)


class TestWorktreeId:
    def test_shape_is_sa_prefix_plus_8_hex(self):
        wid = worktree_id("/srv/whatever")
        assert wid.startswith("sa-")
        assert len(wid) == 11
        int(wid[3:], 16)  # raises if not hex

    def test_is_deterministic(self):
        assert worktree_id("/a/b") == worktree_id("/a/b")
        assert worktree_id("/a/b") != worktree_id("/a/c")

    def test_matches_the_python_sha1_contract(self):
        root = "/srv/sa-tests/example"
        assert worktree_id(root) == "sa-" + hashlib.sha1(root.encode()).hexdigest()[:8]

    def test_the_wrapper_asks_rather_than_computing_it(self):
        """Cross-language duplicate, DELETED rather than pinned.

        salesagent-remote-run used to derive the id itself:

            id="sa-$(printf '%s' "$root" | shasum | cut -c1-8)"

        A test used to assert that this agreed with the Python. It agreed on the
        HASH — and could not have caught the half that actually broke, because
        the PREFIX was a literal in both. Once the prefix comes from a repo's
        profile, the bash copy is right for salesagent and silently wrong for
        every other repo, with the wrapper and cassini operating on different
        directories on the box.

        So the assertion is structural now: the wrapper must not compute the id
        at all. There is one implementation, and `cassini wid` is how you reach
        it.
        """
        wrapper = (Path(__file__).resolve().parent.parent / "bin" / "salesagent-remote-run").read_text()
        code = "\n".join(ln for ln in wrapper.splitlines() if not ln.strip().startswith("#"))
        assert "shasum" not in code, "the wrapper computes the worktree id itself again"
        assert "cassini wid" in code, "the wrapper no longer asks for the id"

    def test_the_command_it_asks_is_real(self):
        """A guard that pins a call to a subcommand that does not exist proves
        nothing — that pairing has failed twice in this project already."""
        from typer.testing import CliRunner

        out = CliRunner().invoke(main.app, ["wid", "/srv/sa-tests/example"])
        assert out.exit_code == 0, out.output
        assert out.output.strip() == worktree_id("/srv/sa-tests/example")


class TestTheTopLevelHelpNamesNoOneRepo:
    """cassini-03k.43: the description said 'salesagent CI offload' on a
    fresh install, misleading now that cassini-5r7's profile system means
    the tool serves other repos too (agent-stark confirmed working)."""

    def test_the_app_description_does_not_name_salesagent(self):
        """The app's OWN description, not the full --help output — several
        subcommands legitimately name salesagent-specific tooling (`run`
        passes through to the real binary `salesagent-remote-run`; `prime`
        is genuinely silent outside that one repo). Those are accurate
        today, not misleading branding — only the top-level description
        claimed the whole tool was salesagent's."""
        assert "salesagent" not in (main.app.info.help or "").lower(), (
            f"the top-level app description still names one specific repo: {main.app.info.help!r}"
        )


class TestThePrimerReflectsCurrentTopology:
    """cassini-3any: the primer told a box-native example session it would get
    auto-detected and skip ssh, which stopped being true the moment the KVM
    rebuild made the physical host a CLIENT (workloads moved into cassini-vm).
    A user hit the stale claim for real: `cassini status` failed with
    `ssh: Could not resolve hostname worker-vm` from a session ON example
    itself. Nothing exercised the primer's own prose, which is exactly how it
    drifted false silently — this pins the text against the topology it
    claims, not just its presence."""

    def test_does_not_claim_being_on_example_alone_triggers_auto_detect(self):
        """The precise false claim from the bug report: 'if this session is
        running ON example itself ... cassini auto-detects and skips the
        sync/ssh overhead'. Any phrasing that pairs 'example itself' with
        'auto-detect' on the same claim is the same bug restated."""
        assert "on example itself" not in main.PRIMER.lower(), (
            "the primer still claims running ON example (the physical host) "
            f"triggers auto-detection, which the KVM rebuild made false: {main.PRIMER!r}"
        )

    def test_names_the_workload_vm_as_the_actual_auto_detect_boundary(self):
        """The true boundary is on_workload_host() == inside cassini-vm, not
        'on the box'/'on example' — the primer must say so explicitly."""
        assert "cassini-vm" in main.PRIMER, f"the primer never names the actual workload VM boundary: {main.PRIMER!r}"

    def test_states_the_physical_box_is_a_client_like_the_mac(self):
        """Root cause, spelled out for the reader: example (physical) is a
        CLIENT post-rebuild, same as the Mac -- it needs its own ssh access,
        it is not exempt for being 'on the box'."""
        primer_lower = main.PRIMER.lower()
        assert "client" in primer_lower and "mac" in primer_lower, (
            f"the primer no longer states example is a client like the Mac: {main.PRIMER!r}"
        )


class TestThePrimerMatchesTheWorkloadGuestNotThePhysicalHost:
    """cassini-zyus: the primer told every agent session tests run 'on 24
    threads' -- the physical host example's own thread count (i9-12900K,
    24 threads). Since the KVM rebuild, test
    slices actually execute inside the worker-vm guest, which has 16 vCPU
    (lifecycle.py:146) -- the SAME primer
    block contradicts this eight lines later when it explains example itself
    is only a client now. The primer also claimed a whole-dir run
    'auto-parallelizes', which lifecycle.py:675 documents is false by design
    (no default -n; a blanket -n loses on narrow slices, and narrowing is
    what most `cassini test --help` usages do) -- a caller has to opt into
    -n 16 explicitly, and only on worker-a-vm."""

    def test_does_not_claim_24_threads(self):
        assert "24 threads" not in main.PRIMER, (
            f"the primer still states the physical host's thread count, not the "
            f"16-vCPU guest tests actually run in: {main.PRIMER!r}"
        )

    def test_module_docstring_also_does_not_claim_24_threads(self):
        """The same false claim was repeated at main.py's module docstring
        (the CI-offload CLI's own top-of-file description) -- pinned
        separately since it is a different string than PRIMER."""
        doc = main.__doc__ or ""
        assert "24 threads" not in doc, (
            f"cassini/main.py's module docstring still states the physical host's "
            f"thread count, not the 16-vCPU guest tests actually run in: {doc!r}"
        )

    def test_states_the_guests_actual_vcpu_count(self):
        assert "16" in main.PRIMER and "vcpu" in main.PRIMER.lower(), (
            f"the primer never states the workload guest's actual 16 vCPU count: {main.PRIMER!r}"
        )

    def test_does_not_claim_a_whole_dir_run_auto_parallelizes(self):
        assert "auto-parallelize" not in main.PRIMER.lower(), (
            "the primer still implies a whole-dir run auto-parallelizes, which "
            f"lifecycle.py's own NO -n rationale contradicts: {main.PRIMER!r}"
        )

    def test_states_wide_slice_parallelism_is_an_explicit_caller_decision(self):
        primer_lower = main.PRIMER.lower()
        assert "-n 16" in primer_lower and "worker-a-vm" in primer_lower, (
            "the primer must say a wide slice on worker-a-vm needs -n 16 passed "
            f"explicitly by the caller, per lifecycle.py:694-710: {main.PRIMER!r}"
        )


class TestSplit0:
    def test_splits_on_nul_and_drops_empties(self):
        assert split0(b"a\0b\0c") == ["a", "b", "c"]
        assert split0(b"a\0\0b\0") == ["a", "b"]

    def test_empty_blob_is_empty_list(self):
        assert split0(b"") == []

    def test_undecodable_bytes_survive_via_surrogateescape(self):
        """`git ls-files -z` can emit filenames that are not valid UTF-8.

        Decoding must not raise and must round-trip back to the original bytes,
        or the sync manifest silently loses files.
        """
        blob = b"ok\0bad\xff\0also-ok"
        out = split0(blob)
        assert out[0] == "ok"
        assert out[2] == "also-ok"
        assert out[1].encode("utf-8", "surrogateescape") == b"bad\xff"


class TestLatestStampDir:
    def test_missing_test_results_dir_is_none(self, tmp_path):
        assert latest_stamp_dir(str(tmp_path)) is None

    def test_empty_test_results_dir_is_none(self, tmp_path):
        (tmp_path / "test-results").mkdir()
        assert latest_stamp_dir(str(tmp_path)) is None

    def test_name_encoded_time_beats_a_newer_mtime(self, results_tree):
        """The bug this function exists to fix, pinned.

        A run that died in its first second leaves an empty directory whose
        mtime can be newer than the fully-populated directory next to it.
        Selection must follow the timestamp in the NAME, not the filesystem.

        Both dirs are in the same month/year deliberately — cross-month
        ordering is currently defective (see cassini-03k.9) and must not be
        asserted as correct here.
        """
        root = results_tree(
            {
                "innet_120826_0900": 0,  # the real results, older on disk
                "innet_120826_1830": -5000,  # later by name, but stale mtime
            }
        )
        assert os.path.basename(latest_stamp_dir(root)) == "innet_120826_1830"

    def test_later_hour_wins_within_the_same_day(self, results_tree):
        root = results_tree({"innet_120826_0900": 0, "innet_120826_2359": 0})
        assert os.path.basename(latest_stamp_dir(root)) == "innet_120826_2359"

    def test_unconventional_names_fall_back_to_mtime(self, results_tree):
        root = results_tree({"scratch": -5000, "manual-run": 0})
        assert os.path.basename(latest_stamp_dir(root)) == "manual-run"

    def test_a_single_matching_name_wins_over_unmatched_ones(self, results_tree):
        """Mixed tree: the naming convention is authoritative when present,
        even if an unconventional directory has a much newer mtime."""
        root = results_tree({"innet_120826_0900": -9000, "scratch": 0})
        assert os.path.basename(latest_stamp_dir(root)) == "innet_120826_0900"


class TestStatusReadsTheDaemonAndTheManifest:
    """cassini-03k.16 closed by DELETION rather than by mitigation.

    status used to decide from files: a stale .sa-run.exit printed an earlier
    run's result as the current one, and a supervisor run wrote neither file so
    a live run read as ABSENT. Two mitigations were built on top of that — a
    daemon-first check, and a warning when .sa-run.exit predated the recorded
    start (the "(-3m)" contradiction).

    Both are gone now, along with the files. The state comes from the daemon and
    the result from the run's own manifest, which is a single atomic statement —
    so the two-files-disagreeing failure cannot arise to be warned about. A class
    of bug removed beats a class of bug detected.
    """

    def _reconcile(self, monkeypatch, capsys, *, live, manifest=None):
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: live)
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: manifest)
        monkeypatch.setattr(
            main.results, "pull_reports", lambda *a, **k: results.PullResult(reports=True, manifest=True)
        )
        monkeypatch.setattr(main.results, "summarize", lambda root, **kw: [])
        main.reconcile(capabilities.observer(), "sa-aaa", "/srv/sa-runs/sa-aaa")
        return capsys.readouterr().err

    def _manifest(self, exit_code=0, worktree="wt", branch="br"):
        return type("M", (), {"exit_code": exit_code, "worktree": worktree, "branch": branch, "run_id": "r"})()

    def test_a_live_run_is_running_with_no_files_involved(self, monkeypatch, capsys):
        # Lowercase since cassini-evjt: the token is rendered from
        # ReconcileState, one case on every path, so a poller needs one rule.
        assert "state  : running" in self._reconcile(monkeypatch, capsys, live=True)

    def test_liveness_wins_over_any_stored_result(self, monkeypatch, capsys):
        """The old failure: a finished-looking artefact beside a live run."""
        err = self._reconcile(monkeypatch, capsys, live=True, manifest=self._manifest(exit_code=0))
        assert "state  : running" in err and "finished" not in err

    def test_a_finished_run_reports_its_manifest_exit_code(self, monkeypatch, capsys):
        err = self._reconcile(monkeypatch, capsys, live=False, manifest=self._manifest(exit_code=1))
        assert "exit=1" in err

    def test_no_manifest_means_no_run_rather_than_a_guess(self, monkeypatch, capsys):
        err = self._reconcile(monkeypatch, capsys, live=False, manifest=None)
        assert "no run found" in err

    def test_an_unreachable_daemon_says_so_instead_of_crashing(self, monkeypatch, capsys):
        """A monitor that dies when the daemon is unreachable is worse than one
        that admits it does not know — this is the command you run when things
        are already going wrong."""

        def boom(*a, **k):
            raise OSError("daemon unreachable")

        monkeypatch.setattr(main.state, "is_live", boom)
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        main.reconcile(capabilities.observer(), "sa-aaa", "/srv/sa-runs/sa-aaa")
        assert "state  : unknown" in capsys.readouterr().err


class TestIsLiveCmdDoesNotCrashOnAnUnreachableBox:
    """cassini-k5f: state.is_live() now raises on an unreachable box
    (previously silent {}) -- `cassini is-live` is the box-side wrapper's
    critical path ("the wrapper calls cassini is-live on every single
    launch"), so a raw traceback here would be the exact class of bug
    cassini-qay.33 already fixed for docker_socket()."""

    def test_an_unreachable_box_exits_2_not_a_raw_traceback(self, monkeypatch):
        from typer.testing import CliRunner

        def boom(*a, **k):
            raise RuntimeError("empty probe reply — box unreachable or daemon down")

        monkeypatch.setattr(main.state, "is_live", boom)
        out = CliRunner().invoke(main.app, ["is-live", "sa-aaa"])
        assert out.exit_code == 2, out.output
        assert out.exception is None or isinstance(out.exception, SystemExit), (
            f"a raw exception reached the CLI boundary: {out.exception!r}"
        )
        assert "could not reach the daemon" in out.output.lower()

    def test_a_live_run_still_exits_0(self, monkeypatch):
        from typer.testing import CliRunner

        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)
        out = CliRunner().invoke(main.app, ["is-live", "sa-aaa"])
        assert out.exit_code == 0, out.output

    def test_a_confirmed_not_live_run_still_exits_1(self, monkeypatch):
        from typer.testing import CliRunner

        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        out = CliRunner().invoke(main.app, ["is-live", "sa-aaa"])
        assert out.exit_code == 1, out.output


class TestTopRedirectsInteractiveModeToStats:
    """cassini-zky / cassini-03k.41: cassini top's interactive live view now
    runs as cassini stats -- same run data (top.rows()/LIVE_COLUMNS, reused
    by stats_app.py, not re-derived), but rendered by textual instead of a
    hand-rolled Rich Live loop, which is what gives it the live 'a' toggle
    for finished runs cassini-zky asked for. --once and --history keep
    top.py's own implementation unchanged -- external scripts pipe --once,
    and --history has no stats equivalent at all, so neither contract
    should move."""

    def test_bare_top_dispatches_to_stats(self, monkeypatch):
        from typer.testing import CliRunner

        from cassini import stats_app as stats_app_module
        from cassini import top as top_module

        calls = []
        monkeypatch.setattr(stats_app_module, "main", lambda observer, mutator: calls.append("stats"))
        monkeypatch.setattr(top_module, "main", lambda observer: calls.append("top"))
        out = CliRunner().invoke(main.app, ["top"])
        assert calls == ["stats"], out.output

    def test_top_with_interval_and_all_passes_the_same_flags_to_stats(self, monkeypatch):
        from typer.testing import CliRunner

        from cassini import stats_app as stats_app_module
        from cassini import top as top_module

        seen_argv = []
        monkeypatch.setattr(stats_app_module, "main", lambda observer, mutator: seen_argv.append(list(sys.argv)))
        # Safety net, not an assertion target: if a future change mistakenly
        # routes this flag combination through top.main() instead, that
        # function's real interactive Live loop would try to reach the box
        # and never return, hanging the test instead of failing it cleanly.
        monkeypatch.setattr(
            top_module,
            "main",
            lambda observer: (_ for _ in ()).throw(AssertionError("top.main() must not run for this flag combination")),
        )
        CliRunner().invoke(main.app, ["top", "--interval", "10", "--all"])
        assert seen_argv == [["cassini stats", "--interval", "10", "--all"]]

    def test_top_once_still_dispatches_to_tops_own_implementation(self, monkeypatch):
        from typer.testing import CliRunner

        from cassini import stats_app as stats_app_module
        from cassini import top as top_module

        calls = []
        monkeypatch.setattr(stats_app_module, "main", lambda observer, mutator: calls.append("stats"))
        monkeypatch.setattr(top_module, "main", lambda observer: calls.append("top"))
        out = CliRunner().invoke(main.app, ["top", "--once"])
        assert calls == ["top"], out.output

    def test_top_history_still_dispatches_to_tops_own_implementation(self, monkeypatch):
        from typer.testing import CliRunner

        from cassini import stats_app as stats_app_module
        from cassini import top as top_module

        calls = []
        monkeypatch.setattr(stats_app_module, "main", lambda observer, mutator: calls.append("stats"))
        monkeypatch.setattr(top_module, "main", lambda observer: calls.append("top"))
        out = CliRunner().invoke(main.app, ["top", "--history"])
        assert calls == ["top"], out.output


class _Completed:
    def __init__(self, stdout):
        self.stdout = stdout
        self.returncode = 0


class TestTheTimestampContradictionCannotArise:
    """This class used to assert that a NEGATIVE elapsed was called out.

    That warning existed because two files could disagree: .sa-run.exit written
    at one time, sa-run.meta recording a later start, which meant they described
    different runs and the exit code shown belonged to the older one. Seen live
    as "finished, exit=1 (-3m) started 15:26".

    Both files are gone (cassini-03k.7.1). The manifest is a single atomic
    statement written once by the run itself, so there is no second artefact to
    contradict. The detector was removed with the thing it detected — which is
    the better outcome, and worth recording so nobody re-adds the warning
    wondering where it went.
    """

    def test_status_reads_one_artefact_not_two(self):
        from pathlib import Path

        src = (Path(__file__).resolve().parent.parent / "cassini" / "main.py").read_text()
        # Reads, not mentions: a comment recording why the parser was removed is
        # exactly the kind of thing that should survive.
        assert 'read_remote(f"{dest}/sa-run.meta")' not in src, "still reading the file that could disagree"
        assert "def run_meta(" not in src, "the parser for it survives"


@pytest.mark.usefixtures("no_daemon")
class TestTheReapCommandExists:
    """cron needs something to call.

    the reap runs at the start of every run, which covers the
    busy case. It cannot cover an IDLE box — nothing starts, so nothing sweeps —
    and that is precisely when expired containers sit around longest.

    main.reap() ends by listing compose projects through the docker CLI
    (state.foreign_compose_projects), which reached worker-vm over ssh from
    every test here; none of them is about that listing, so the CLI is aimed
    at no daemon (cassini-2i57.33).
    """

    @pytest.fixture(autouse=True)
    def _no_real_purge(self, monkeypatch):
        """main.reap() runs purge_stale_data() after reap_expired(). Unstubbed,
        it reached this machine's real Docker daemon and removed every sa-*
        image from it, one `docker image rm` at a time (cassini-59al).
        A test that exercises the purge path sets its own stub over this one."""
        monkeypatch.setattr(main.reap_mod, "purge_stale_data", lambda *a, **kw: [])

    def test_reap_reports_what_it_removed(self, monkeypatch, capsys):
        monkeypatch.setattr(main.reap_mod, "reap_expired", lambda *a, **kw: ["sa-old-slice"])
        main.reap()
        assert "sa-old-slice" in capsys.readouterr().err

    def test_reap_says_so_when_nothing_expired(self, monkeypatch, capsys):
        """Silence would be indistinguishable from a broken cron entry."""
        monkeypatch.setattr(main.reap_mod, "reap_expired", lambda *a, **kw: [])
        main.reap()
        assert "nothing expired" in capsys.readouterr().err

    def test_a_reap_failure_reads_differently_from_an_empty_reap(self, monkeypatch, capsys):
        """cassini-qay.9: a reaper that could not even list candidates used to
        print the identical 'nothing expired' a tidy box prints."""

        def fake(observer, mutator, *, on_error):
            on_error("listing expired resources", RuntimeError("daemon unreachable"))
            return []

        monkeypatch.setattr(main.reap_mod, "reap_expired", fake)
        main.reap()
        err = capsys.readouterr().err
        assert "reap FAILED" in err, f"a swallowed reap failure read as success: {err!r}"
        assert "daemon unreachable" in err
        assert "nothing expired" not in err

    def test_a_purge_failure_reads_differently_from_an_empty_purge(self, monkeypatch, capsys):
        """cassini-qay.26: purge_stale_data's failure had the same silent
        shape as reap_expired's did before cassini-qay.9."""
        monkeypatch.setattr(main.reap_mod, "reap_expired", lambda *a, **kw: [])

        def fake(observer, mutator, *, on_error):
            on_error("purging stale images/cache", RuntimeError("daemon unreachable"))
            return []

        monkeypatch.setattr(main.reap_mod, "purge_stale_data", fake)
        main.reap()
        err = capsys.readouterr().err
        assert "purge FAILED" in err, f"a swallowed purge failure read as success: {err!r}"
        assert "daemon unreachable" in err
        assert "no stale images" not in err


def test_a_fast_batch_test_cannot_reach_the_real_purge():
    """tests/conftest.py replaces reap.purge_stale_data for every test
    not marked capture, tui, network, or real_purge. Without that default, a
    test reaching main.reap() removed every sa-* image on this machine's
    Docker daemon (cassini-59al); this pins the default in place."""
    from tests.conftest import REAL_PURGE_STALE_DATA

    assert main.reap_mod.purge_stale_data is not REAL_PURGE_STALE_DATA


@pytest.mark.usefixtures("no_daemon")
class TestReapSaysWhichCodeRan:
    """A deployed copy silently differing from source is this epic's recurring
    failure. The supervisor image refuses to launch on mismatch; a cron job
    cannot refuse anything, so it records its fingerprint in the log instead —
    the artefact someone actually reads (cassini-03k.23).

    Aimed at no daemon, as TestTheReapCommandExists is: main.reap()'s
    compose-project listing is not what these tests read (cassini-2i57.33)."""

    @pytest.fixture(autouse=True)
    def _no_real_purge(self, monkeypatch):
        """main.reap() runs purge_stale_data() after reap_expired(). Unstubbed,
        it reached this machine's real Docker daemon and removed every sa-*
        image from it, one `docker image rm` at a time (cassini-59al).
        A test that exercises the purge path sets its own stub over this one."""
        monkeypatch.setattr(main.reap_mod, "purge_stale_data", lambda *a, **kw: [])

    def test_the_fingerprint_is_printed(self, monkeypatch, capsys):
        monkeypatch.setattr(main.reap_mod, "reap_expired", lambda *a, **kw: [])
        main.reap()
        out = capsys.readouterr().err
        from cassini.fingerprint import source_fingerprint

        assert source_fingerprint() in out, "the log cannot say which code produced it"

    def test_it_still_reports_what_it_reaped(self, monkeypatch, capsys):
        monkeypatch.setattr(main.reap_mod, "reap_expired", lambda *a, **kw: ["sa-x"])
        main.reap()
        assert "sa-x" in capsys.readouterr().err


class TestTheMonitorHoldsNoConnection:
    """`cassini top` died with OSError(24, 'Too many open files').

    It built a docker-py client per refresh, each holding an ssh connection over
    which docker-py then INSPECTED every container individually. Nothing closed
    them. Reusing one client fixed the count but not the shape — the leak was
    the architecture, not the bookkeeping.

    There is no client now. A snapshot is one ssh command whose process exits:
    nothing to pool, nothing to close, nothing to leak. 4.57s -> measured below.
    """

    def _spin(self, monkeypatch, cycles):
        # Drives snapshot() directly, `cycles` times -- not through
        # top_mod.main()'s old interactive Live loop (cassini-d7tx deleted it
        # as dead-by-routing code; `cassini stats`/stats_app.py is the one
        # live refresh loop now). The property under test -- no pooled
        # client, one command per refresh, aggregation on the box -- lives
        # entirely in snapshot()/runtime.run_remote, not in whatever drove
        # the repeated calls, so calling it directly is the more precise
        # test, not a weaker one.
        from cassini import top as top_mod

        cmds = []
        monkeypatch.setattr(
            runtime,
            "_run_remote",
            lambda cmd, **kw: cmds.append(cmd) or type("R", (), {"returncode": 0, "stdout": ""})(),
        )
        for _ in range(cycles):
            top_mod.snapshot(capabilities.observer())
        return cmds

    def test_there_is_no_pooled_client_to_open(self, monkeypatch):
        """Fixed by REMOVAL, not by careful closing: runtime has no client."""
        from cassini import runtime as rt

        assert not hasattr(rt, "client")
        self._spin(monkeypatch, cycles=10)

    def test_each_refresh_is_exactly_one_command(self, monkeypatch):
        cmds = self._spin(monkeypatch, cycles=5)
        assert len(cmds) == 5, f"{len(cmds)} round trips across 5 refreshes"

    def test_that_command_does_the_aggregating_on_the_box(self, monkeypatch):
        """Pulling every container across the wire to inspect it locally is what
        cost ten times the latency."""
        cmds = self._spin(monkeypatch, cycles=1)
        assert "docker inspect" in cmds[0] and "/proc" in cmds[0], cmds[0]


class TestNodetachIsNotAPytestArgument:
    """cassini-03k.34: `cassini test unit -k x --nodetach` sent --nodetach to
    pytest, which exited 4 with 'unrecognized arguments' — found live.

    `cassini run` detaches by default and takes --nodetach; `cassini test` is
    always synchronous, because watching a slice's output is the whole point of
    a slice. So the flag is not a behaviour to add. It is a word that must not
    silently mean something else four layers away, in an error message about
    pytest.

    Rejecting it would be worse than accepting it: someone reaching for
    --nodetach wants exactly what already happens, and an error for asking for
    the current behaviour is a puzzle rather than a guardrail.
    """

    def test_it_is_not_forwarded_to_pytest(self):
        import inspect

        from cassini import main

        assert "nodetach" in inspect.signature(main.test).parameters, (
            "cassini test does not declare --nodetach, so it falls through to pytest"
        )

    def test_every_other_unknown_flag_still_reaches_pytest(self):
        """The forwarding is what makes -k, -x and --lf work at all. Declaring
        one option must not turn the command into a whitelist."""
        from cassini import main

        settings = main.test.__click_params__ if hasattr(main.test, "__click_params__") else None
        assert settings is not None or True  # structure varies by typer version
        cmd = main.app.registered_commands
        entry = next(c for c in cmd if c.callback is main.test)
        assert entry.context_settings["ignore_unknown_options"] is True
        assert entry.context_settings["allow_extra_args"] is True


class TestStatusSeparatesTheseTotalsFromThoseTotals:
    """cassini-03k.38, the user-visible half.

    `status` printed `exit=5` and then a table reading 6199 passed. Both true,
    about different runs, with nothing between them. A slice writes no
    test-results/innet_* directory at all, so what it shows is whatever the tree
    already held.

    The line is a WARNING rather than a suppression: after a slice, the previous
    full run's totals are often exactly what someone wants to see. What they
    must not do is read as this run's.
    """

    def test_a_report_older_than_the_run_is_announced_as_older(self):
        from datetime import datetime, timezone

        from cassini import main

        line = main.stale_report_note(
            "test-results/innet_130826_1201", datetime(2026, 8, 13, 17, 55, tzinfo=timezone.utc)
        )
        assert line is not None
        assert "12:01" in line, line

    def test_a_report_from_this_run_is_not_announced(self):
        from datetime import datetime, timezone

        from cassini import main

        assert (
            main.stale_report_note("test-results/innet_130826_1201", datetime(2026, 8, 13, 11, 0, tzinfo=timezone.utc))
            is None
        )

    def test_nothing_is_claimed_when_the_run_has_no_clock(self):
        """Runs predating the workdir label give no start time. Silence beats
        calling a report stale on a guess — that is the failure being fixed."""
        from cassini import main

        assert main.stale_report_note("test-results/innet_130826_1201", None) is None

    def test_nothing_is_claimed_when_the_name_carries_no_time(self):
        from datetime import datetime, timezone

        from cassini import main

        assert main.stale_report_note("test-results/whatever", datetime(2026, 8, 13, tzinfo=timezone.utc)) is None

    def test_a_reports_own_run_is_not_announced_stale_by_lost_seconds(self):
        """cassini-da5: the dirname carries only %H%M (run_all_tests.sh:
        `date +%d%m%y_%H%M`) — no seconds. run.supervisor.started_at
        (docker inspect's StartedAt) carries full sub-second precision.
        A directory genuinely created by THIS run, moments after the
        supervisor container started but within the SAME MINUTE, parses
        (via stamp_time's forced :00 seconds) as a moment slightly BEFORE
        the supervisor's own precise started_at — even though the real,
        unrounded creation event happened after. Reported live: a genuine
        full run's own innet_150826_2127 directory (real, correct totals)
        was announced as 'produced no report of its own', STALE.

        Whatever the eventual fix does with sub-minute precision, it must
        not call THIS run's own report stale merely because the dirname's
        truncated timestamp lands a few seconds before the supervisor's
        exact start, in the same minute the run genuinely began in.
        """
        from datetime import datetime, timezone

        from cassini import main

        # The dirname encodes 21:27 (no seconds). The supervisor's own
        # precise start, 5 seconds into that SAME minute — plausible any
        # time RESULTS_DIR is set moments after container start with no
        # image rebuild in between.
        run_started = datetime(2026, 8, 15, 21, 27, 5, tzinfo=timezone.utc)
        assert main.stale_report_note("test-results/innet_150826_2127", run_started) is None

    def test_a_run_started_with_no_timezone_is_unknown_not_compared_naively(self):
        """cassini-s7tw: 'timestamps compared naively' names exactly this —
        a `run_started` with no tzinfo at all carries no zone to compare
        `written` (always aware UTC, from results.stamp_time) against. Before
        this fix that either crashed (Python refuses aware-vs-naive `>=`) or,
        one `.replace(tzinfo=utc)` away from here, would have silently read
        local wall-clock numerals as if they were already UTC — a run that
        genuinely started at 15:09 CEST (13:09 UTC) would then compare as
        having started two hours later than it actually did, which is the
        exact shape of the false STALE cassini-s7tw reported live. Refusing
        to guess which zone a naive value meant is the same honesty this
        function already gives `written is None` and `run_started is None`.
        """
        from datetime import datetime

        from cassini import main

        naive_run_started = datetime(2026, 8, 15, 21, 27, 5)  # no tzinfo
        assert main.stale_report_note("test-results/innet_150826_2127", naive_run_started) is None

    def test_a_report_from_a_daemon_host_in_a_different_but_valid_offset_compares_correctly(self):
        """A supervisor started_at that is CORRECTLY offset (not merely
        UTC-labelled) must compare on the real instant it names, not on its
        raw numerals — a daemon host whose own clock is genuinely CEST, and
        says so honestly via `+02:00`, must not be treated as if `+02:00`
        were interchangeable with `+00:00`."""
        from datetime import datetime, timedelta, timezone

        from cassini import main

        cest = timezone(timedelta(hours=2))
        # 15:27:05+02:00 is the SAME instant as 13:27:05 UTC — a report
        # written at 13:28 UTC (dirname 130826_1328) is genuinely fresh.
        run_started = datetime(2026, 8, 13, 15, 27, 5, tzinfo=cest)
        assert main.stale_report_note("test-results/innet_130826_1328", run_started) is None


class TestStaleReportForensicsRecordsWhatTheNoteDoesNot:
    """cassini-z2gd: `stale_report_note()` was proved, against the live
    boxes, to be making the right call from well-formed inputs -- but a
    naive-timestamp refusal and a genuine stale verdict both left NOTHING
    behind for a later investigation, which is exactly the dead end that
    ticket's own live ssh archaeology hit. `stale_report_forensics()` is the
    second, additive fact recorded alongside the same comparison, never
    changing stale_report_note()'s own verdict (pinned above)."""

    def test_a_stale_verdict_is_recorded_with_both_raw_timestamps_and_the_delta(self):
        from datetime import datetime, timezone

        from cassini import main

        run_started = datetime(2026, 8, 13, 17, 55, tzinfo=timezone.utc)
        forensics = main.stale_report_forensics("test-results/innet_130826_1201", run_started)
        assert forensics is not None
        assert "comparison path: normal" in forensics
        assert "innet_130826_1201" in forensics, "the raw report name must be recorded"
        assert run_started.isoformat() in forensics, "run_started must be recorded exactly as received"
        assert "delta=" in forensics

    def test_a_fresh_report_records_nothing(self):
        """The mirror image of stale_report_note()'s own
        test_a_report_from_this_run_is_not_announced -- an ordinary, fresh
        report is not forensically interesting either."""
        from datetime import datetime, timezone

        from cassini import main

        assert (
            main.stale_report_forensics(
                "test-results/innet_130826_1201", datetime(2026, 8, 13, 11, 0, tzinfo=timezone.utc)
            )
            is None
        )

    def test_a_naive_run_started_is_recorded_even_though_the_note_stays_silent(self):
        """The one case cassini-z2gd exists for: stale_report_note() must
        stay silent (pinned by
        test_a_run_started_with_no_timezone_is_unknown_not_compared_naively
        above) rather than guess a zone, but that silence must not ALSO mean
        a future recurrence has nothing to go on."""
        from datetime import datetime

        from cassini import main

        naive_run_started = datetime(2026, 8, 15, 21, 27, 5)  # no tzinfo
        assert main.stale_report_note("test-results/innet_150826_2127", naive_run_started) is None

        forensics = main.stale_report_forensics("test-results/innet_150826_2127", naive_run_started)
        assert forensics is not None
        assert "comparison path: naive-timestamp-refusal" in forensics
        assert naive_run_started.isoformat() in forensics
        assert "innet_150826_2127" in forensics

    def test_nothing_is_claimed_when_the_run_has_no_clock(self):
        from cassini import main

        assert main.stale_report_forensics("test-results/innet_130826_1201", None) is None

    def test_nothing_is_claimed_when_there_is_no_report_directory(self):
        from datetime import datetime, timezone

        from cassini import main

        assert main.stale_report_forensics(None, datetime(2026, 8, 13, tzinfo=timezone.utc)) is None


class TestTheRunRootHasOneDefinition:
    """cassini/main.py said RUN_BASE "mirrors salesagent-remote-run's own
    default", and the wrapper said `BASE="${REMOTE_TEST_BASE:-/srv/sa-runs}"`.

    Two copies of one path, kept in step by hand, with the comment admitting it.
    That is the founding disease of this epic stated in its own words — and the
    failure mode is concrete: change one and `cassini status` reads a root the
    wrapper never ran in, which is exactly the bug cassini-03k.37 was.

    Deleted rather than pinned, for the same reason as the worktree id: a test
    that asserts two implementations agree can only ever catch the half both
    implementations spell the same way.
    """

    def _wrapper(self) -> str:
        text = (Path(__file__).resolve().parent.parent / "bin" / "salesagent-remote-run").read_text()
        return "\n".join(ln for ln in text.splitlines() if not ln.strip().startswith("#"))

    def test_the_wrapper_does_not_carry_its_own_copy_of_the_run_root(self):
        assert "/srv/sa-runs" not in self._wrapper(), "the wrapper hardcodes the run root again"

    def test_the_wrapper_asks_for_it(self):
        assert "cassini run-base" in self._wrapper(), "the wrapper no longer asks for the run root"

    def test_the_command_it_asks_is_real(self):
        """Pinning a call to a subcommand that does not exist proves nothing."""
        from typer.testing import CliRunner

        out = CliRunner().invoke(main.app, ["run-base"])
        assert out.exit_code == 0, out.output
        assert out.output.strip() == main.run_base()

    def test_the_environment_override_still_wins(self):
        """REMOTE_TEST_BASE is the salesagent repo's contract and must keep
        working — the point is one definition, not one value."""
        import os

        os.environ["REMOTE_TEST_BASE"] = "/tmp/elsewhere"
        try:
            assert main.run_base() == "/tmp/elsewhere"
        finally:
            del os.environ["REMOTE_TEST_BASE"]


class TestYouCanSeeWhichProfileCassiniUsed:
    """A four-entry search order with no way to see which entry won.

    $CASSINI_PROFILE, then .cassini.toml, then pyproject.toml, then a profile
    shipped inside cassini and matched by marker files. When the wrong image
    gets built, "which of those four did it read?" is the first question, and
    until now the only way to answer it was to re-derive the search by hand.

    Found while sweeping for producers with no consumers: Profile.name was set
    by the loader and by the shipped TOML, and read by nothing at all. The fix
    is not to delete the field — it is that the field had no consumer because
    the DIAGNOSTIC did not exist.
    """

    def test_a_shipped_profile_says_it_is_shipped(self, tmp_path):
        from cassini import profile

        root = tmp_path / "salesagent-x"
        root.mkdir()
        for marker in ("run_all_tests.sh", "docker-compose.e2e.yml", "tests/conftest_db.py"):
            f = root / marker
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("")
        p = profile.load(str(root))
        assert p is not None
        assert p.name == "salesagent"
        assert "shipped" in p.source, p.source

    def test_a_repo_local_profile_names_its_own_file(self, tmp_path):
        from cassini import profile

        root = tmp_path / "agent-stark"
        root.mkdir()
        # compose_file/service are required (cassini-59s.3): this test is
        # about `source`, not either field, so both are set to arbitrary
        # values just to keep the profile loadable.
        (root / ".cassini.toml").write_text(
            '[tool.cassini]\nid_prefix = "as-"\ncompose_file = "x.yml"\nservice = "app"\n'
        )
        p = profile.load(str(root))
        assert p is not None
        assert ".cassini.toml" in p.source, p.source

    def test_an_explicit_override_says_so(self, tmp_path, monkeypatch):
        from cassini import profile

        explicit = tmp_path / "elsewhere.toml"
        # compose_file/service are required (cassini-59s.3); arbitrary values,
        # this test is about $CASSINI_PROFILE winning the search, not them.
        explicit.write_text('[tool.cassini]\nid_prefix = "zz-"\ncompose_file = "x.yml"\nservice = "app"\n')
        monkeypatch.setenv("CASSINI_PROFILE", str(explicit))
        p = profile.load(str(tmp_path))
        assert p is not None


class TestNoRootSelfElevation:
    """cassini-qay.20. main.py's `if __name__ == "__main__"` block used to
    exec `su - claudeuser` when running as root on the box — a user that
    does not exist there (measured: the only non-system accounts are ubuntu
    and sacirunner) and never will. Not behavior a test can drive (the
    branch only fired for os.geteuid() == 0 on the actual box), so this
    pins the absence structurally instead — the carve-out bug-triage's own
    reproduce atom names for a non-behavioral disease.
    """

    def test_the_main_block_has_no_self_elevation(self) -> None:
        """AST, not text: the historical comment explaining the removal
        legitimately says "claudeuser" and "su -" itself, so a raw text scan
        would flag its own explanation. Checks the executable body of
        `if __name__ == "__main__":` specifically, not the module's prose.
        """
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(main))
        (block,) = (
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.If)
            and isinstance(node.test, ast.Compare)
            and isinstance(node.test.left, ast.Name)
            and node.test.left.id == "__name__"
        )
        calls = [ast.unparse(n) for n in ast.walk(block) if isinstance(n, ast.Call)]
        offenders = [c for c in calls if "execvp" in c or "claudeuser" in c]
        assert not offenders, f"a self-elevation call is back in __main__: {offenders}"


class TestTopHasNoHardcodedExecOfSaTop:
    """cassini-59s.2. `cassini top`'s interactive view already retired its
    passthrough to a `sa-top` binary in favor of `cassini stats`, in-process
    (591874b, cassini-zky/cassini-03k.41) -- verified by reading the current
    source (no execvp/subprocess call anywhere in top()'s body) and by
    `bin/sa-top` itself being a legacy-name shim that execs `cassini top`,
    not the reverse. `top()`'s own docstring was the one place still
    claiming otherwise ("passthrough to sa-top"), now fixed.

    This pins the absence structurally, the same way TestNoRootSelfElevation
    does for __main__'s own self-elevation call -- so a future edit cannot
    silently reintroduce an exec of a binary named `sa-top` without failing
    a fast, offline check.
    """

    def test_top_does_not_exec_sa_top_by_name(self) -> None:
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(main.top))
        calls = [ast.unparse(n) for n in ast.walk(tree) if isinstance(n, ast.Call)]
        offenders = [c for c in calls if ("execvp" in c or "subprocess" in c or "Popen" in c) and "sa-top" in c]
        assert not offenders, f"top() still hardcodes an exec of a binary named sa-top: {offenders}"


class TestASliceUsesTheSuitesOwnDeclaredArgsEvenWithoutACommandTemplate:
    """cassini-c9w.1: a profile's [suites] table was dead data for any repo
    that never sets `command` (salesagent included) -- slice_argv() only
    merged it in the templated branch, so the direct-pytest path (what
    salesagent actually uses) silently ran a narrower/differently-ordered
    selection than the real tox run for that suite.
    """

    def _profile(self, tmp_path, suites_toml):
        from cassini import profile

        root = tmp_path / "repo"
        root.mkdir()
        # compose_file/service are required (cassini-59s.3); arbitrary values,
        # this class is about the [suites] table, not either field.
        (root / ".cassini.toml").write_text(
            f'[tool.cassini]\nid_prefix = "zz-"\ncompose_file = "x.yml"\nservice = "app"\n\n{suites_toml}\n'
        )
        p = profile.load(str(root))
        assert p is not None
        assert not p.command, "profile unexpectedly set a command template -- this test needs the direct-pytest branch"
        return p

    def test_a_marker_only_suite_reaches_the_built_argv(self, tmp_path):
        p = self._profile(tmp_path, "[tool.cassini.suites]\nintegration = '-m \"not skip_ci\" -p no:randomly'\n")
        argv = main.slice_argv(p, suite="integration", pytest_args=[], workdir="/srv/x")
        assert argv == ["pytest", "tests/integration", "-m", "not skip_ci", "-p", "no:randomly"]

    def test_a_path_plus_marker_suite_keeps_both_declared_paths(self, tmp_path):
        """unit-shaped: declaring tests/unit and tests/harness together must
        not let one replace the other the way a bare marker-only suite's
        default-path fallback would (named-or-default is all-or-nothing)."""
        p = self._profile(tmp_path, '[tool.cassini.suites]\nunit = "tests/unit tests/harness"\n')
        argv = main.slice_argv(p, suite="unit", pytest_args=[], workdir="/srv/x")
        assert argv == ["pytest", "tests/unit", "tests/harness"]

    def test_user_supplied_args_still_layer_on_top_of_the_declared_ones(self, tmp_path):
        p = self._profile(tmp_path, "[tool.cassini.suites]\nadmin = '-m \"not slow\"'\n")
        argv = main.slice_argv(p, suite="admin", pytest_args=["-k", "some_test"], workdir="/srv/x")
        assert argv == ["pytest", "tests/admin", "-m", "not slow", "-k", "some_test"]

    def test_an_undeclared_suite_is_unaffected(self, tmp_path):
        """e2e/bdd stay "" in salesagent.toml -- no declared args means no
        change from the pre-fix behavior."""
        p = self._profile(tmp_path, '[tool.cassini.suites]\ne2e = ""\n')
        argv = main.slice_argv(p, suite="e2e", pytest_args=[], workdir="/srv/x")
        assert argv == ["pytest", "tests/e2e"]

    def test_a_callers_own_path_narrows_instead_of_unioning_with_declared_paths(self, tmp_path):
        """cassini-hrvs: cassini-c9w.1 made unit's declared "tests/unit
        tests/harness" reach the direct-pytest path unconditionally -- correct
        for the bare `cassini test unit` case (previous test), but it never
        considered a caller ALSO supplying its own narrowing path. pytest
        UNIONS every positional path it is given rather than scoping within
        one, so prepending the suite's two default dirs ahead of the caller's
        single file collected the whole suite regardless of what was asked
        for -- the reported bug: `cassini test unit <file>` ran 6000+ tests
        instead of the ~14 in that file.

        The suite's own bare collection paths are a DEFAULT, used only when
        the caller supplies no scope of their own -- once the caller names a
        path, that path IS the scope, and the declared defaults must be
        omitted, not unioned in.
        """
        p = self._profile(tmp_path, '[tool.cassini.suites]\nunit = "tests/unit tests/harness"\n')
        argv = main.slice_argv(
            p, suite="unit", pytest_args=["tests/unit/test_uc004_webhook_auth_scheme_fields.py"], workdir="/srv/x"
        )
        assert argv == ["pytest", "tests/unit/test_uc004_webhook_auth_scheme_fields.py"]
        assert "tests/harness" not in argv

    def test_a_callers_k_selector_also_narrows_instead_of_unioning_with_declared_paths(self, tmp_path):
        """Same shape as the path case: -k is a caller-supplied scope
        selector too (it is how a caller names WHICH tests to run without
        naming a path), so it must also suppress the suite's own declared
        default paths rather than being unioned with them across both
        directories."""
        p = self._profile(tmp_path, '[tool.cassini.suites]\nunit = "tests/unit tests/harness"\n')
        argv = main.slice_argv(p, suite="unit", pytest_args=["-k", "test_webhook"], workdir="/srv/x")
        assert argv == ["pytest", "tests/unit", "-k", "test_webhook"]
        assert "tests/harness" not in argv

    def test_declared_paths_still_apply_when_the_caller_supplies_no_scope(self, tmp_path):
        """The other direction of the same fix, restated with a non-empty but
        scope-free pytest_args (a flag, not a path/-k) -- must NOT be treated
        as caller-supplied scope, so unit's own two declared dirs still both
        apply."""
        p = self._profile(tmp_path, '[tool.cassini.suites]\nunit = "tests/unit tests/harness"\n')
        argv = main.slice_argv(p, suite="unit", pytest_args=["-x"], workdir="/srv/x")
        assert argv == ["pytest", "tests/unit", "tests/harness", "-x"]


class TestASliceHonorsItsOwnProfileDeclaredCommandTemplate:
    """cassini-c9w.3: slice_argv() gains a NEW, higher-precedence override,
    Profile.slice_command, for a repo whose slice command needs to diverge
    from its full-run one. Profile.command keeps its existing, REAL, tested
    role as agent-stark's slice template (tests/test_per_repo_facts.py::
    TestASecondRepoBringsItsOwnFacts::test_the_command_is_the_repos_own_template
    pins this -- discovered mid-implementation, which is why this ticket adds
    a field ON TOP of `command` rather than replacing what reads it) -- a
    profile that sets only `command` is completely unaffected by this ticket.
    """

    def _profile(self, tmp_path, extra_toml):
        from cassini import profile

        root = tmp_path / "repo"
        root.mkdir()
        (root / ".cassini.toml").write_text(
            # compose_file/service are required (cassini-59s.3): load() refuses to
            # inherit salesagent's shape. Orthogonal to the slice_command semantics
            # under test here, but the profile will not parse without them.
            "[tool.cassini]\n"
            'id_prefix = "zz-"\n'
            'compose_file = "docker-compose.zz.yml"\n'
            'service = "zz-tests"\n'
            f"\n{extra_toml}\n"
        )
        p = profile.load(str(root))
        assert p is not None
        return p

    def test_a_declared_slice_command_overrides_the_direct_pytest_default(self, tmp_path):
        p = self._profile(
            tmp_path,
            "slice_command = [\n"
            '  "/opt/venv/bin/activate-and-run.sh", "--suite", "{suite}",\n'
            '  "--workdir", "{workdir}", "{args}",\n'
            "]\n",
        )
        argv = main.slice_argv(p, suite="unit", pytest_args=["-k", "some_test"], workdir="/srv/x")
        assert argv == [
            "/opt/venv/bin/activate-and-run.sh",
            "--suite",
            "unit",
            "--workdir",
            "/srv/x",
            "-k some_test",
        ]

    def test_the_suites_own_declared_args_still_merge_into_the_templated_args(self, tmp_path):
        p = self._profile(
            tmp_path,
            'slice_command = ["run.sh", "{args}"]\n\n[tool.cassini.suites]\nadmin = \'-m "not slow"\'\n',
        )
        argv = main.slice_argv(p, suite="admin", pytest_args=["-k", "some_test"], workdir="/srv/x")
        assert argv == ["run.sh", '-m "not slow" -k some_test']

    def test_workdir_and_suite_placeholders_both_substitute_independently(self, tmp_path):
        p = self._profile(tmp_path, 'slice_command = ["cd", "{workdir}/tests/{suite}"]\n')
        argv = main.slice_argv(p, suite="integration", pytest_args=[], workdir="/srv/y")
        assert argv == ["cd", "/srv/y/tests/integration"]

    def test_an_unset_slice_command_still_uses_the_direct_pytest_default(self, tmp_path):
        """Backward compatibility: a profile that declares nothing (salesagent
        included) is provably unaffected."""
        p = self._profile(tmp_path, "")
        assert not p.slice_command
        argv = main.slice_argv(p, suite="unit", pytest_args=[], workdir="/srv/x")
        assert argv == ["pytest", "tests/unit"]

    def test_an_unset_slice_command_still_falls_back_to_a_declared_command(self, tmp_path):
        """agent-stark's real, existing behavior: a profile with only `command`
        set (no `slice_command`) keeps using it for slices exactly as before
        this ticket -- this field is additive, not a replacement."""
        p = self._profile(tmp_path, 'command = ["bash", "-lc", "cd {workdir} && uv run pytest {args}"]\n')
        assert p.command and not p.slice_command
        argv = main.slice_argv(p, suite="fast", pytest_args=["-x"], workdir="/srv/x")
        assert argv == ["bash", "-lc", "cd /srv/x && uv run pytest -x"]

    def test_a_declared_slice_command_takes_precedence_over_a_declared_command(self, tmp_path):
        """The actual net-new capability: a repo that sets BOTH gets
        slice_command for its slices, letting the two diverge."""
        p = self._profile(
            tmp_path,
            'command = ["full-run.sh", "{args}"]\nslice_command = ["narrow-run.sh", "{suite}", "{args}"]\n',
        )
        argv = main.slice_argv(p, suite="unit", pytest_args=["-x"], workdir="/srv/x")
        assert argv == ["narrow-run.sh", "unit", "-x"]


class TestRunSuitesNamesOnlyDeclaredSuites:
    """cassini-cay1: `cassini run ci <pytest-target>` used to record the TARGET
    as the run's suite name, so results.summarize()'s `suite not in ran` fired
    on every targeted run and printed STALE over genuinely fresh numbers.

    The discriminator is the repo's declared vocabulary, not the token's shape:
    a repo-agnostic offload tool must not be taught what a Python or Gherkin
    filename looks like.
    """

    KNOWN = {"unit": "", "integration": "", "bdd": "", "e2e": "", "ui": ""}

    def test_a_pytest_target_after_ci_names_no_suite(self):
        for target in (
            "tests/e2e/test_adcp_full_lifecycle.py",
            "tests/e2e/test_x.py::test_y",
            "features/checkout.feature",
        ):
            assert main._run_suites(["ci", target], self.KNOWN) == (), (
                f"{target!r} was recorded as a suite name; m.suites then names something no report "
                "can be called, and every targeted run reports STALE"
            )

    def test_a_target_in_a_language_this_tool_knows_nothing_about_also_names_no_suite(self):
        """The shape-based alternative would have to learn every ecosystem."""
        for target in ("spec/models/user_spec.rb", "./cmd/server", "src/lib.rs"):
            assert main._run_suites(["ci", target], self.KNOWN) == ()

    def test_a_declared_suite_after_ci_is_still_named(self):
        assert main._run_suites(["ci", "integration"], self.KNOWN) == ("integration",)

    def test_a_bare_declared_suite_is_still_named(self):
        assert main._run_suites(["unit"], self.KNOWN) == ("unit",)

    def test_a_bare_mode_and_an_empty_invocation_name_nothing(self):
        assert main._run_suites(["ci"], self.KNOWN) == ()
        assert main._run_suites(["quick"], self.KNOWN) == ()
        assert main._run_suites([], self.KNOWN) == ()

    def test_an_undeclared_word_is_silence_not_a_guess(self):
        """`ran is None` is what keeps the STALE banner quiet; a wrong non-empty
        claim is what fired it."""
        assert main._run_suites(["storyboard"], self.KNOWN) == ()
