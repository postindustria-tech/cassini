"""cassini-dche: a run's own output must name the tree and the host it used.

## What was reported, and what it actually was

An agent working in `/home/agent/projects/sa-prkv9` ran

    REMOTE_TEST_HOST=worker-a-vm cassini test unit

and got back a run whose banner named a DIFFERENT worktree
(`/home/agent/projects/sa-wt-pssfi`) on a DIFFERENT host (`worker-vm`,
the default), reporting a failure in a test file that does not exist in the
invoking tree.

cassini did not mis-route it. `worktree_id()` is a pure function of
`repo.repo_root()` — `prefix + sha1(root)[:8]`, no cache, no lookup table,
no persisted mapping anywhere in the chain — and the reported id
`sa-c3278dd3` IS `sha1('/home/agent/projects/sa-wt-pssfi')[:8]`. The
process that ran genuinely resolved that root, with no `REMOTE_TEST_HOST`
in its environment. The invoking shell's real cwd/env differed from what
the reporter believed.

That makes the defect an OUTPUT defect, and it is exactly as dangerous as a
routing defect would have been: a plausible number attributed to somebody
else's code is undetectable from the output alone. Nothing in a banner,
status header or logs header distinguished "worker-vm because the caller
asked for it" from "worker-vm because nothing set REMOTE_TEST_HOST", and
nothing anywhere said that this worktree's last actual launch went to a
different box.

## What this file pins

1. HOST PROVENANCE — every surface that names the host (`test`/`run`
   banners, the `status`/`fetch` header, the `logs` header) says WHERE that
   host came from, so an agent that typed an override and reads "default"
   sees instantly that its env never reached the process.
2. CWD-VS-ROOT — a launch refuses, naming both paths, when git resolves a
   repo root that is not the directory this process is standing in. That is
   reachable for real: `GIT_DIR`/`GIT_WORK_TREE` retarget `git rev-parse
   --show-toplevel` at another tree entirely, and this repo has already been
   bitten by exactly that leak from a linked worktree's pre-commit hook (see
   `.githooks/pre-commit`'s SECOND HAZARD, cassini-84/cassini-ux57).
3. LAST-LAUNCH HOST — a worktree remembers which host it last launched
   against, and `status` warns when the host it is querying now is a
   different one.

Everything here is deterministic and offline. The incident was never a race
(two genuinely different wids, no collision), so there is no concurrency
harness to build.
"""

from __future__ import annotations

import re
import subprocess

import pytest
from typer.testing import CliRunner

from cassini import labels, launchstamp, lifecycle, main, model, profile, repo, runtime, state, sync
from cassini import launch as launch_mod
from tests import capabilities
from tests.conftest import scrubbed_git_env

_ANSI = re.compile(r"\x1b\[[0-9;]*m")


def _plain(text: str) -> str:
    """ANSI stripped and wrapping collapsed, so an assertion is about the
    MESSAGE and not this test's terminal width (same helper, same reason, as
    tests/test_run_attach_fail_if_running.py's)."""
    return " ".join(_ANSI.sub("", text).replace("│", " ").split())


@pytest.fixture
def isolated_cache(monkeypatch, tmp_path):
    """`launchstamp`'s files under tmp_path, never the developer's own cache.

    The stamp is a real file on this machine; a test that wrote to the real
    `~/.cache/cassini` would both leak and read another session's answer.
    """
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    return cache


@pytest.fixture
def no_box_reach(monkeypatch, isolated_cache):
    """`isolated_cache`, plus the one seam a REAL `lifecycle.launch()` reaches
    before any docker setup.

    `start_run()` is stubbed in the two tests that use this, so
    `push_box_copy()` is already unreachable — but cassini-0t68's structural
    guard (tests/test_guards_push_box_copy_stub_required.py) is file-scoped
    and right to be: a test that calls launch() and relies on a stub one layer
    down is one refactor away from rsyncing its own tree over this machine's
    shared `~/cassini` mirror, and neither the network guard nor the fake
    daemon catches that.
    """
    monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
    monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)
    return isolated_cache


@pytest.fixture
def launchable_repo(monkeypatch, tmp_path):
    """A tree whose profile declares a `unit` suite and a `run_command`, with
    every box-reaching seam replaced, so `cassini test`/`cassini run` reach
    their banners and stop there rather than at some earlier refusal."""
    root = tmp_path / "tree"
    root.mkdir()
    monkeypatch.chdir(root)
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
    monkeypatch.setattr(
        main.profile,
        "load",
        lambda r: profile.Profile(
            compose_file="docker-compose.yml",
            service="tests",
            suites={"unit": "unit"},
            run_command=("true",),
        ),
    )
    monkeypatch.setattr(runtime, "on_workload_host", lambda: False)
    monkeypatch.setattr(main, "on_workload_host", lambda: False)
    # Offline: neither the in-flight warning nor the ATTACH check may reach a box.
    monkeypatch.setattr(main, "latest_run_or_unknown", lambda observer, wid: (None, True))
    monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
    monkeypatch.setattr(sync, "sync_tree", lambda *a, **k: None)
    monkeypatch.setattr(main.sync_mod, "sync_tree", lambda *a, **k: None)
    monkeypatch.setattr(
        main.launch_mod, "launch", lambda *_caps, **kw: lifecycle.Launched(name="sup-dche", run_id="run-DCHE")
    )
    monkeypatch.setattr(main.follow_mod, "follow_supervisor", lambda *a, **k: 0)
    return root


def _slice_output(*extra: str) -> str:
    return _plain(CliRunner().invoke(main.app, ["test", "unit", *extra]).output)


def _run_output(*extra: str) -> str:
    return _plain(CliRunner().invoke(main.app, ["run", "--detach", *extra]).output)


class TestTheHostSaysWhereItCameFrom:
    """An unset override is indistinguishable from an honoured one unless the
    output says which happened. `runtime.host_source()` is that fact."""

    def test_an_explicit_override_is_named_as_explicit(self, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        assert runtime.host() == "worker-a-vm"
        assert runtime.host_source() == "REMOTE_TEST_HOST"
        phrase = main.host_phrase()
        assert "worker-a-vm" in phrase
        assert "REMOTE_TEST_HOST" in phrase
        assert "default" not in phrase

    def test_an_unset_override_is_named_as_a_default(self, monkeypatch):
        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
        assert runtime.host_source() == "default"
        phrase = main.host_phrase()
        assert runtime.host() in phrase
        assert "default" in phrase
        assert "REMOTE_TEST_HOST" in phrase, "name the var that was NOT set — that is the actionable half"

    def test_provenance_follows_the_environment_and_is_never_cached(self, monkeypatch):
        """`host()` reads os.environ per call; provenance must too, or the two
        can disagree within one process (the whole point is that they cannot)."""
        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
        assert runtime.host_source() == "default"
        monkeypatch.setenv("REMOTE_TEST_HOST", "other-box")
        assert runtime.host_source() == "REMOTE_TEST_HOST"
        assert "other-box" in main.host_phrase()

    def test_the_phrase_names_the_same_box_as_the_line_beside_it(self, monkeypatch):
        """The rendering reads main's own `host` name, which is what the
        address lines interpolate — so one banner can never name two boxes."""
        monkeypatch.setattr(main, "host", lambda: "probe-box")
        assert "probe-box" in main.host_phrase()


class TestTheLaunchBannerCarriesHostProvenance:
    """Asserted on the HOST CLAUSE, not on the banner as a whole: `run`'s own
    ' DETACHED (default)' line has always carried the word "default" about
    something else entirely, and a test that could not tell the two apart
    would pass on a banner that says nothing about where the box came from."""

    def test_a_slice_banner_says_the_host_was_explicitly_requested(self, launchable_repo, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        out = _slice_output()
        assert "'worker-a-vm' (from REMOTE_TEST_HOST)" in out, "an honoured override must be visibly an override"

    def test_a_slice_banner_says_the_host_is_a_silent_default(self, launchable_repo, monkeypatch):
        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
        out = _slice_output()
        assert f"'{runtime.host()}' (default — REMOTE_TEST_HOST unset)" in out, (
            "the caller who typed an override must see it never arrived"
        )

    def test_a_full_run_banner_says_the_host_was_explicitly_requested(self, launchable_repo, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        assert "'worker-a-vm' (from REMOTE_TEST_HOST)" in _run_output()

    def test_a_full_run_banner_says_the_host_is_a_silent_default(self, launchable_repo, monkeypatch):
        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
        assert f"'{runtime.host()}' (default — REMOTE_TEST_HOST unset)" in _run_output()


class TestTheReadSideHeadersCarryHostProvenance:
    """`status`/`fetch`/`logs` query `host()` too — cassini-ihks's own Problem
    3 was an env-less status query — so the same provenance has to reach them."""

    def test_the_status_header_names_the_host_and_where_it_came_from(
        self, monkeypatch, tmp_path, isolated_cache, capsys
    ):
        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        main.reconcile(capabilities.observer(), "sa-dche", str(tmp_path / "dest"), started=None, run=None)
        out = _plain(capsys.readouterr().err)
        assert runtime.host() in out
        assert "default" in out
        assert "REMOTE_TEST_HOST" in out

    def test_the_status_header_names_an_explicit_override_as_explicit(
        self, monkeypatch, tmp_path, isolated_cache, capsys
    ):
        """Asserted on the HOST CLAUSE, not on the header as a whole -- the same
        narrowing this file's TestTheLaunchBannerCarriesHostProvenance already
        documents for the launch banner, and for the same reason: the word
        "default" appears in this header about things other than the host (the
        run ROOT's own provenance line, cassini-sh0c), and an assertion that
        cannot tell the two apart would pass on a header that says nothing at
        all about where the BOX came from."""
        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        main.reconcile(capabilities.observer(), "sa-dche", str(tmp_path / "dest"), started=None, run=None)
        err = capsys.readouterr().err
        host_clause = _plain(next(ln for ln in err.splitlines() if "host" in _ANSI.sub("", ln)))
        assert "worker-a-vm" in host_clause
        assert "REMOTE_TEST_HOST" in host_clause
        assert "default" not in host_clause

    def test_the_logs_header_names_the_host_and_where_it_came_from(self, monkeypatch, tmp_path, isolated_cache):
        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
        monkeypatch.setattr(
            main, "resolve_target", lambda observer, id_, wid: main.Target(None, str(tmp_path / "dest"), None, None)
        )
        monkeypatch.setattr(main.state, "resolve_supervisor", lambda *a, **k: state.SupervisorMatch(ids=("cid-one",)))
        monkeypatch.setattr(main.state, "dump_supervisor_logs", lambda observer, cid: 0)
        out = _plain(CliRunner().invoke(main.app, ["logs"]).output)
        assert "worker-a-vm" in out
        assert "REMOTE_TEST_HOST" in out


class TestGitMustResolveTheTreeThisProcessIsStandingIn:
    """`repo.repo_root()` shells `git rev-parse --show-toplevel` in the
    process cwd, so a leaked `GIT_DIR`/`GIT_WORK_TREE` silently answers about
    ANOTHER tree — the precise shape of the reported incident."""

    def test_leaked_git_env_really_does_retarget_the_repo_root(self, monkeypatch, tmp_path):
        """No mocking: two real repos, and the divergence is git's own."""
        here, there = tmp_path / "here", tmp_path / "there"
        for d in (here, there):
            d.mkdir()
            subprocess.run(["git", "init", "-q", str(d)], check=True, env=scrubbed_git_env())

        monkeypatch.chdir(here)
        assert repo.cwd_outside(repo.repo_root()) is None, "standing in its own root is the normal case"

        monkeypatch.setenv("GIT_DIR", str(there / ".git"))
        monkeypatch.setenv("GIT_WORK_TREE", str(there))
        root = repo.repo_root()
        assert "there" in root, "git really does answer about the retargeted tree"

        diverged = repo.cwd_outside(root)
        assert diverged is not None, "cwd is 'here' and git said 'there' — that must be detected"
        cwd, resolved = diverged
        assert "here" in cwd
        assert "there" in resolved

    def test_a_subdirectory_of_the_root_is_not_a_divergence(self, monkeypatch, tmp_path):
        root = tmp_path / "tree"
        (root / "tests").mkdir(parents=True)
        monkeypatch.chdir(root / "tests")
        assert repo.cwd_outside(str(root)) is None, "running from a subdirectory is ordinary usage"

    def test_a_slice_refuses_rather_than_running_someone_elses_tree(self, monkeypatch, tmp_path):
        here, there = tmp_path / "here", tmp_path / "there"
        here.mkdir()
        there.mkdir()
        monkeypatch.chdir(here)
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(there))
        monkeypatch.setattr(
            main.profile,
            "load",
            lambda r: profile.Profile(compose_file="c.yml", service="tests", suites={"unit": "unit"}),
        )

        def never(*_caps, **kw):
            raise AssertionError("lifecycle.launch() must not be reached on a diverged tree")

        monkeypatch.setattr(main.launch_mod, "launch", never)
        result = CliRunner().invoke(main.app, ["test", "unit"])
        out = _plain(result.output)
        assert result.exit_code != 0, out
        assert str(here) in out, "the refusal must name the cwd"
        assert str(there) in out, "the refusal must name the root git resolved"

    def test_a_full_run_refuses_rather_than_running_someone_elses_tree(self, monkeypatch, tmp_path):
        here, there = tmp_path / "here", tmp_path / "there"
        here.mkdir()
        there.mkdir()
        monkeypatch.chdir(here)
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(there))
        monkeypatch.setattr(
            main.profile,
            "load",
            lambda r: profile.Profile(compose_file="c.yml", service="tests", run_command=("true",)),
        )

        def never(*_caps, **kw):
            raise AssertionError("lifecycle.launch() must not be reached on a diverged tree")

        monkeypatch.setattr(main.launch_mod, "launch", never)
        result = CliRunner().invoke(main.app, ["run", "--detach"])
        out = _plain(result.output)
        assert result.exit_code != 0, out
        assert str(here) in out
        assert str(there) in out

    def test_start_run_refuses_too_so_no_launch_path_is_exempt(self, monkeypatch, tmp_path):
        """The wrapper's own entry point. Exempting one launch path is how the
        box's concurrency policy came to apply to only half the ways of putting
        work on it (main.py's own ONE-way-in comment)."""
        here, there = tmp_path / "here", tmp_path / "there"
        here.mkdir()
        there.mkdir()
        monkeypatch.chdir(here)
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(there))
        monkeypatch.setattr(main.profile, "load", lambda r: None)

        def never(*_caps, **kw):
            raise AssertionError("lifecycle.launch() must not be reached on a diverged tree")

        monkeypatch.setattr(main.launch_mod, "launch", never)
        result = CliRunner().invoke(main.app, ["start-run", "--suite", "unit", "true"])
        out = _plain(result.output)
        assert result.exit_code != 0, out
        assert str(here) in out
        assert str(there) in out

    def test_a_slice_launches_normally_when_cwd_and_root_agree(self, launchable_repo):
        result = CliRunner().invoke(main.app, ["test", "unit"])
        assert result.exit_code == 0, _plain(result.output)


class TestAWorktreeRemembersWhichHostItLaunchedAgainst:
    """The most direct way a mismatch becomes visible AFTER the fact: the
    worktree's own last-launch host, compared against the host being queried
    now. Mirrors sync.py's per-host stamp pattern."""

    def test_a_worktree_with_no_history_has_no_last_launch_host(self, isolated_cache):
        assert launchstamp.last_host("sa-neverlaunched") is None

    def test_the_stamp_survives_and_answers_per_worktree(self, isolated_cache):
        launchstamp.record("sa-aaaa", "worker-a-vm", run_id="r1", full_run=False)
        launchstamp.record("sa-bbbb", "worker-vm", run_id="r1", full_run=False)
        assert launchstamp.last_host("sa-aaaa") == "worker-a-vm"
        assert launchstamp.last_host("sa-bbbb") == "worker-vm"

    def test_a_launch_stamps_the_host_it_actually_launched_against(self, monkeypatch, no_box_reach):
        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        monkeypatch.setattr(launch_mod, "start_run", lambda *_caps, **kw: "sup-dche")
        launch_mod.launch(
            capabilities.observer(),
            capabilities.mutator(),
            kind=labels.Kind.TEST,
            wid="sa-dche",
            worktree="tree",
            branch=None,
            base="/root/sa-tests",
            workdir="/root/sa-tests/sa-dche",
            suites=("unit",),
            command=["pytest"],
        )
        assert launchstamp.last_host("sa-dche") == "worker-a-vm"

    def test_a_failed_launch_claims_no_host(self, monkeypatch, no_box_reach):
        """Nothing ran anywhere, so nothing may be remembered as having run."""

        def boom(*_caps, **kw):
            raise RuntimeError("no slot")

        monkeypatch.setattr(launch_mod, "start_run", boom)
        with pytest.raises(RuntimeError):
            launch_mod.launch(
                capabilities.observer(),
                capabilities.mutator(),
                kind=labels.Kind.TEST,
                wid="sa-failed",
                worktree="tree",
                branch=None,
                base="/root/sa-tests",
                workdir="/root/sa-tests/sa-failed",
                suites=("unit",),
                command=["pytest"],
            )
        assert launchstamp.last_host("sa-failed") is None

    def test_status_warns_when_this_reading_is_of_a_different_host(self, monkeypatch, tmp_path, isolated_cache, capsys):
        launchstamp.record("sa-dche", "worker-a-vm", run_id="r1", full_run=False)
        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)  # -> the default host
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        main.reconcile(capabilities.observer(), "sa-dche", str(tmp_path / "dest"), started=None, run=None)
        out = _plain(capsys.readouterr().err)
        assert "worker-a-vm" in out, "the warning must name the host this worktree actually launched against"
        assert runtime.host() in out, "and the host this reading is of"
        assert "HOST" in out.upper()

    def test_status_stays_quiet_when_the_host_is_the_one_it_launched_against(
        self, monkeypatch, tmp_path, isolated_cache, capsys
    ):
        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        launchstamp.record("sa-dche", "worker-a-vm", run_id="r1", full_run=False)
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        main.reconcile(capabilities.observer(), "sa-dche", str(tmp_path / "dest"), started=None, run=None)
        out = _plain(capsys.readouterr().err)
        assert "last launched" not in out.lower(), "a warning that fires on every healthy read is one nobody reads"

    def test_a_worktree_that_never_launched_is_not_warned_about(self, monkeypatch, tmp_path, isolated_cache, capsys):
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        main.reconcile(capabilities.observer(), "sa-nohistory", str(tmp_path / "dest"), started=None, run=None)
        out = _plain(capsys.readouterr().err)
        assert "last launched" not in out.lower()


class TestTheHostPhrasesExactWordingIsUnchangedByTheGeneralisation:
    """cassini-sh0c makes `host_phrase()` a call to a generic renderer so
    REMOTE_TEST_BASE can reuse it. Four surfaces already render this phrase --
    the `cassini test` banner, the `cassini run` banner, `status`/`fetch`'s
    header and `cassini stats`' host line -- so the EXTRACTION, not the new
    feature, is that ticket's real regression risk.

    These pin the exact strings, in both states, so a reworded generic renderer
    cannot silently change what four existing surfaces say. They are the reason
    a green suite means the generalisation was behaviour-preserving.
    """

    def test_the_explicit_wording_is_exact(self, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_HOST", "worker-a-vm")
        assert main.host_phrase() == "'worker-a-vm' (from REMOTE_TEST_HOST)"

    def test_the_default_wording_is_exact(self, monkeypatch):
        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
        assert main.host_phrase() == f"'{runtime.DEFAULT_HOST}' (default — REMOTE_TEST_HOST unset)"


class TestTheRunRootSaysWhereItCameFrom:
    """cassini-sh0c: REMOTE_TEST_BASE had the shape REMOTE_TEST_HOST had before
    cassini-dche -- an env override for an addressing fact (which root directory
    on the box) with no provenance on any surface, so an honoured override and
    one that never reached the process printed identically.

    Lower blast radius than the host case (a wrong base yields a clean "no run
    found" rather than someone else's plausible numbers), which is why it was
    not generalised preemptively -- and why the fix reuses cassini-dche's own
    mechanism with a different env argument rather than growing a second one.
    """

    def test_the_generic_source_answers_for_any_override(self, monkeypatch):
        """One function, two variables -- that IS the generalisation. If this
        needed a base-specific twin, the mechanism would have been copied."""
        monkeypatch.setenv("REMOTE_TEST_BASE", "/srv/other")
        monkeypatch.delenv("REMOTE_TEST_HOST", raising=False)
        assert runtime.env_source("REMOTE_TEST_BASE") == "REMOTE_TEST_BASE"
        assert runtime.env_source("REMOTE_TEST_HOST") == "default"

    def test_the_generic_phrase_renders_the_same_shape_for_any_override(self, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_BASE", "/srv/other")
        assert runtime.provenance_phrase("/srv/other", "REMOTE_TEST_BASE") == "'/srv/other' (from REMOTE_TEST_BASE)"
        monkeypatch.delenv("REMOTE_TEST_BASE", raising=False)
        assert (
            runtime.provenance_phrase("/srv/sa-runs", "REMOTE_TEST_BASE")
            == "'/srv/sa-runs' (default — REMOTE_TEST_BASE unset)"
        )

    def test_the_env_name_is_spelled_once(self, monkeypatch):
        """model.run_root() read the literal 'REMOTE_TEST_BASE' inline, the same
        shape HOST_ENV had before cassini-dche named it. Two readers of one
        variable must not spell it twice, or provenance can name a variable the
        value did not come from."""
        assert model.BASE_ENV == "REMOTE_TEST_BASE"
        monkeypatch.setenv(model.BASE_ENV, "/srv/elsewhere")
        assert model.run_root() == "/srv/elsewhere"

    def test_an_explicit_base_is_named_as_explicit(self, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_BASE", "/srv/other-runs")
        phrase = main.base_phrase()
        assert "/srv/other-runs" in phrase
        assert "REMOTE_TEST_BASE" in phrase
        assert "default" not in phrase

    def test_an_unset_base_is_named_as_a_default(self, monkeypatch):
        monkeypatch.delenv("REMOTE_TEST_BASE", raising=False)
        phrase = main.base_phrase()
        assert model.RUN_ROOT in phrase
        assert "default" in phrase
        assert "REMOTE_TEST_BASE" in phrase, "name the var that was NOT set — that is the actionable half"

    def test_provenance_follows_the_environment_and_is_never_cached(self, monkeypatch):
        """Same rule host_source() states for itself: read per call, never
        captured at import, or the provenance could go stale against the value
        it describes -- a confident wrong answer being worse than none."""
        monkeypatch.delenv("REMOTE_TEST_BASE", raising=False)
        assert "default" in main.base_phrase()
        monkeypatch.setenv("REMOTE_TEST_BASE", "/srv/later")
        assert "/srv/later" in main.base_phrase()


class TestStatusNamesTheRootItRead:
    def test_the_status_header_carries_base_provenance(self, monkeypatch, tmp_path, isolated_cache, capsys):
        monkeypatch.setenv("REMOTE_TEST_BASE", "/srv/other-runs")
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        main.reconcile(capabilities.observer(), "sa-sh0c", str(tmp_path / "dest"), started=None, run=None)
        out = _plain(capsys.readouterr().err)
        assert "REMOTE_TEST_BASE" in out, f"the status header names no root provenance: {out!r}"
        assert "/srv/other-runs" in out

    def test_the_status_header_says_default_when_unset(self, monkeypatch, tmp_path, isolated_cache, capsys):
        monkeypatch.delenv("REMOTE_TEST_BASE", raising=False)
        monkeypatch.setattr(main, "remote_manifest_unchecked", lambda dest: None)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        main.reconcile(capabilities.observer(), "sa-sh0c", str(tmp_path / "dest"), started=None, run=None)
        out = _plain(capsys.readouterr().err)
        assert "REMOTE_TEST_BASE" in out and "default" in out, out


class TestTheFullRunBannerCarriesBaseProvenance:
    def test_a_run_banner_says_the_root_was_explicitly_requested(self, launchable_repo, monkeypatch):
        monkeypatch.setenv("REMOTE_TEST_BASE", "/srv/other-runs")
        out = _run_output()
        assert "REMOTE_TEST_BASE" in out, f"the run banner names no root provenance: {out!r}"

    def test_a_run_banner_says_the_root_was_defaulted(self, launchable_repo, monkeypatch):
        monkeypatch.delenv("REMOTE_TEST_BASE", raising=False)
        out = _run_output()
        assert "REMOTE_TEST_BASE unset" in out, out

    def test_a_slice_banner_makes_no_claim_about_a_root_the_override_cannot_reach(self, launchable_repo, monkeypatch):
        """`cassini test` mirrors to SLICE_ROOT, which REMOTE_TEST_BASE does not
        override -- model.run_root() actively REFUSES an override equal to
        SLICE_ROOT (cassini-20i0). A provenance line on the slice banner would
        be a true-looking sentence about a value that cannot affect the address
        printed beside it, which is the very defect this bead is about."""
        monkeypatch.setenv("REMOTE_TEST_BASE", "/srv/other-runs")
        out = _slice_output()
        assert "REMOTE_TEST_BASE" not in out, f"the slice banner claims a root provenance it does not have: {out!r}"
