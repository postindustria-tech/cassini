"""cassini-78ep: admission counted RUNS, not memory, so the fifth run was
admitted onto a box with nothing left to give it and the OOM-killer ended it.

The cap (`lifecycle.DEFAULT_MAX_PARALLEL`, enforced box-side by
`slots.acquire()`) is a pure count, and a count is a PROXY for capacity that
goes wrong the moment stack size changes. Measured on an 86 GB box: four
concurrent full runs, 0 GB available, a fifth admitted under the cap of five
and SIGKILLed twenty-odd minutes later with an empty results directory.

Two harms, and the second is the one these tests really exist for. The killed
run wastes box time -- recoverable. A run that SURVIVES at that load
manufactures failures: timeouts read as test failures and land in a comparison
as regressions against a baseline taken on a quiet box, indistinguishable from
a real defect without re-running. So a launch that cannot fit is REFUSED
rather than admitted and degraded -- the same principle cassini already applies
when a manifest belongs to a different run: refuse to report rather than hand
back numbers that are not this run's.

Nothing here reaches a box: `top.host_stats()` is the one seam the check reads
memory through, and every test below hands it a `HostStats` directly. The
daemon is a replay of scenario start-run, recorded against a real one
(cassini-5zqh), so a launch that was admitted is one the daemon was asked to
create, and a refusal is one it was never asked anything about.
"""

from __future__ import annotations

import contextlib

import pytest
from typer.testing import CliRunner

from cassini import launch as launch_mod
from cassini import lifecycle, main, profile, top
from cassini import sync as sync_mod
from tests import capabilities
from tests import engine_replay as er
from tests import engine_scenarios as sc

# 86 GB total with 86 used is the incident's own reading: a real box, a real
# probe, and nothing left for a fifth stack.
STARVED = top.HostStats(cores=16, load1=226.0, load5=200.0, mem_total_gb=86.0, mem_used_gb=86.0, psi_cpu=None)
# The same box, quiet.
ROOMY = top.HostStats(cores=16, load1=1.2, load5=1.0, mem_total_gb=86.0, mem_used_gb=6.0, psi_cpu=None)
# What `top.host_stats()` returns when the probe never came back at all
# (`top._UNREACHABLE_HOST`): zeros everywhere, cores included.
NO_READING = top.HostStats(cores=0, load1=0.0, load5=0.0, mem_total_gb=0.0, mem_used_gb=0.0, psi_cpu=None)


def _host(available_gb: float) -> top.HostStats:
    """A reading of the same 86 GB box with `available_gb` left, expressed the
    way `/proc/meminfo` reaches `top.parse_host` -- total and used, with
    available the difference between them."""
    return top.HostStats(
        cores=16,
        load1=4.0,
        load5=4.0,
        mem_total_gb=86.0,
        mem_used_gb=86.0 - available_gb,
        psi_cpu=None,
    )


@pytest.fixture
def launched(monkeypatch, tmp_path):
    """A box whose daemon is a replay of scenario start-run, recorded against
    a real one (`python tests/capture.py --scenario start-run`), with every
    `start_run()` stand-in the recording made (the box-side copy, preflight,
    launch lock and image check) and the memory check left real.

    `launched(case)` opens the replay for one block and yields it, so a test
    reads what reached the daemon: a refusal proves it launched NOTHING by
    the daemon never having been asked anything, rather than merely by
    raising after the fact.
    """
    config = tmp_path / "docker-config"
    config.mkdir()
    # Stated here as well as in the stand-ins: the box copy and its preflight
    # are real local subprocesses under CASSINI_LOCAL=1 (cassini-0t68), and a
    # reader of this file should not have to open another to see they never run.
    monkeypatch.setattr(lifecycle.sync_mod, "push_box_copy", lambda: None)
    monkeypatch.setattr(lifecycle.sync_mod, "remote_preflight", lambda base: None)

    @contextlib.contextmanager
    def replay(case: str = "run", *, refused: bool = False):
        with (
            er.replayed(monkeypatch, "start-run", case, config_dir=str(config), allow_unused=refused) as served,
            sc.start_run_stand_ins(),
        ):
            yield served

    return replay


def _start(case: str = "run", **over):
    return launch_mod.start_run(
        capabilities.observer(), capabilities.mutator(), **{**sc.start_run_kwargs(case), **over}
    )


def _created(served) -> list[dict]:
    """The container configs the launch sent the daemon."""
    return served.served_creates()


class TestAStarvedBoxRefusesAFullRun:
    def test_the_launch_is_refused_and_names_both_numbers(self, launched, monkeypatch):
        """The bug's own acceptance wording: "insufficient memory: 0 GB
        available, a stack needs N". Both figures, because either one alone
        leaves the reader unable to tell whether to wait or to declare a
        smaller `mem_gb`."""
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: STARVED)

        with launched(refused=True), pytest.raises(lifecycle.InsufficientBoxMemory) as caught:
            _start()

        message = str(caught.value)
        assert "0.0 GB available" in message, message
        assert f"{lifecycle.DEFAULT_STACK_MEM_GB:.0f} GB" in message, message

    def test_nothing_at_all_is_launched(self, launched, monkeypatch):
        """Refuse rather than degrade, proven at the daemon rather than at the
        exception: a refusal that still created the supervisor would be the
        original bug with a warning printed over it."""
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: STARVED)

        with launched(refused=True) as daemon, pytest.raises(lifecycle.InsufficientBoxMemory):
            _start()

        asked = [f"{x.method} {x.path}" for x in daemon.served]
        assert asked == [], f"a refused launch still reached the daemon: {asked}"
        assert _created(daemon) == [], "a refused launch still created a container"

    def test_the_refusal_is_a_remote_not_ready(self):
        """The property that makes this reach all three launch commands with no
        change at any of them -- `main.py`'s `except sync_mod.RemoteNotReady`
        blocks already note the message and exit 2."""
        assert issubclass(lifecycle.InsufficientBoxMemory, sync_mod.RemoteNotReady)


class TestARoomyBoxIsUntouched:
    def test_a_full_run_launches_exactly_as_before(self, launched, monkeypatch):
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: ROOMY)

        with launched("run") as daemon:
            _start()

        assert _created(daemon), "a healthy box did not launch"


class TestAFailedMeasurementIsNotAMeasuredShortage:
    """Refuse-rather-than-degrade is about a measured shortage. Hard-blocking
    on a probe that returned nothing would convert one flaky round trip into a
    launch outage -- and `top.host_stats()`'s own unreachable sentinel carries
    zeros for every field, which a naive reader would price as "0 GB free"."""

    def test_an_unreadable_probe_still_launches(self, launched, monkeypatch):
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: NO_READING)

        with launched("run") as daemon:
            _start()

        assert _created(daemon), "an unreadable probe blocked a launch"

    def test_an_unreadable_probe_says_so(self, launched, monkeypatch, capsys):
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: NO_READING)

        with launched("run"):
            _start()

        assert "no memory figures" in capsys.readouterr().err

    def test_available_memory_is_none_rather_than_zero_when_there_is_no_reading(self):
        """The unit underneath both tests above. None and 0.0 are different
        claims: one says nothing was measured, the other says a full box was."""
        assert lifecycle.measured_available_gb(NO_READING) is None
        assert lifecycle.measured_available_gb(STARVED) == 0.0
        assert lifecycle.measured_available_gb(ROOMY) == 80.0


class TestASliceIsNeverRefusedOnAFullStacksRequirement:
    def test_a_slice_launches_on_a_box_that_would_refuse_a_full_run(self, launched, monkeypatch):
        """A slice is one container plus, at most, a warm sidecar.
        `DEFAULT_STACK_MEM_GB` is a whole compose stack's figure, and applying
        it here would refuse work that genuinely fits -- the mirror image of
        the bug."""
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: STARVED)

        with launched("slice") as daemon:
            _start("slice")

        assert _created(daemon), "a slice was refused on a full stack's figure"

    def test_a_slice_never_even_probes_for_memory(self, launched, monkeypatch):
        """Not merely tolerated -- not asked. A slice paying a round trip for a
        number nothing compares it against is a cost with no reader."""
        probes = []

        def probe():
            probes.append(1)
            return ROOMY

        monkeypatch.setattr(lifecycle.top, "host_stats", probe)

        with launched("slice"):
            _start("slice")

        assert probes == [], "a slice launch paid for a host probe it never reads"


class TestARepoCanDeclareItsOwnRequirement:
    def test_a_smaller_declared_requirement_admits_a_run_the_default_would_refuse(self, launched, monkeypatch):
        """The escape hatch the default owes a repo: `DEFAULT_STACK_MEM_GB` is
        salesagent-shaped arithmetic, and a repo whose stack is genuinely
        smaller must be able to say so rather than be refused
        over-conservatively."""
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: _host(6.0))

        with launched("declared") as daemon:
            _start("declared")

        assert _created(daemon), "a declared 4 GB requirement was still refused"

    def test_a_larger_declared_requirement_refuses_a_run_the_default_would_admit(self, launched, monkeypatch):
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: ROOMY)

        with launched(refused=True), pytest.raises(lifecycle.InsufficientBoxMemory) as caught:
            _start(box=_box(mem_gb=120.0))

        message = str(caught.value)
        assert "120 GB" in message, message
        assert "declared by this repo's profile" in message, message

    def test_a_repo_that_declares_nothing_is_told_the_figure_is_cassinis_own(self, launched, monkeypatch):
        """Provenance, for the same reason every other refusal in this codebase
        carries it: a reader who does not know where 20 came from cannot decide
        whether the right answer is to wait or to declare a `mem_gb`."""
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: STARVED)

        with launched(refused=True), pytest.raises(lifecycle.InsufficientBoxMemory) as caught:
            _start(box=_box(mem_gb=None))

        assert "declares no mem_gb" in str(caught.value)

    def test_a_run_with_no_profile_at_all_is_still_protected_by_the_default(self, launched, monkeypatch):
        """`box` is legitimately None -- a repo with no profile, per
        `box_facts_for_run()`'s own contract, which is also the zero-suite
        `cassini start-run` path. That must not become an unchecked launch."""
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: STARVED)

        with launched(refused=True), pytest.raises(lifecycle.InsufficientBoxMemory):
            _start(box=None)


def _box(*, mem_gb):
    return lifecycle.BoxFacts(
        compose_file="docker-compose.yml",
        service="tests",
        db=None,
        needs_db=False,
        env={},
        mem_gb=mem_gb,
    )


class TestTheDeclaredRequirementCrossesFromTheProfile:
    """A field parsed on the Mac and dropped before `start_run()` reads it is
    the bi-modal failure this repo already knows by name (profile.py's own
    header): the client learns a fact the check never sees."""

    def test_a_declared_mem_gb_parses_off_a_real_profile(self, tmp_path, monkeypatch):
        monkeypatch.delenv(profile.ENV_VAR, raising=False)
        (tmp_path / profile.LOCAL_NAME).write_text(
            '[tool.cassini]\ncompose_file = "docker-compose.yml"\nservice = "tests"\nmem_gb = 42\n'
        )
        loaded = profile.load(str(tmp_path))
        assert loaded is not None
        assert loaded.mem_gb == 42.0

    def test_a_profile_that_says_nothing_leaves_it_none(self, tmp_path, monkeypatch):
        """Absence is a real, complete answer -- the `needs_db` convention this
        field follows. None, not 0.0: a zero would mean "admit onto any box"."""
        monkeypatch.delenv(profile.ENV_VAR, raising=False)
        (tmp_path / profile.LOCAL_NAME).write_text(
            '[tool.cassini]\ncompose_file = "docker-compose.yml"\nservice = "tests"\n'
        )
        loaded = profile.load(str(tmp_path))
        assert loaded is not None
        assert loaded.mem_gb is None

    @pytest.mark.parametrize("declared", ['"lots"', "0", "-8"])
    def test_a_profile_that_declares_nonsense_is_refused_by_name(self, tmp_path, monkeypatch, declared):
        """A repo that TRIED to declare itself is owed an answer, the same rule
        `_require()`/`_require_db()` already state. Falling back to the default
        here would silently ignore a number someone meant."""
        monkeypatch.delenv(profile.ENV_VAR, raising=False)
        (tmp_path / profile.LOCAL_NAME).write_text(
            f'[tool.cassini]\ncompose_file = "docker-compose.yml"\nservice = "tests"\nmem_gb = {declared}\n'
        )
        with pytest.raises(profile.ProfileError, match="mem_gb"):
            profile.load(str(tmp_path))

    def test_a_full_runs_box_facts_carry_the_declared_figure(self):
        """`box_facts_for_run()` is the one place the profile becomes the value
        `start_run()` compares against."""
        prof = profile.Profile(compose_file="docker-compose.yml", service="tests", mem_gb=7.5)
        assert main.box_facts_for_run(prof, ()).mem_gb == 7.5

    def test_a_slices_box_facts_deliberately_do_not(self):
        """`box_facts()` is the SLICE builder, and a slice is never graded
        against a full stack's figure (see the slice class above)."""
        prof = profile.Profile(compose_file="docker-compose.yml", service="tests", mem_gb=7.5)
        assert main.box_facts(prof, "unit").mem_gb is None


class TestEveryLaunchCommandReportsTheRefusal:
    """The same contract tests/test_remote_not_ready_reporting.py pins for
    `remote_preflight()`'s own refusals, re-proven for this subclass at all
    three call sites -- because "it inherits, so it is caught" is a claim about
    code nobody has run."""

    @staticmethod
    def _slice_profile(root: str) -> profile.Profile | None:
        return profile.Profile(compose_file="docker-compose.yml", service="tests", suites={"unit": "unit"})

    @staticmethod
    def _run_profile(root: str) -> profile.Profile | None:
        return profile.Profile(compose_file="docker-compose.yml", service="tests", run_command=("true",))

    @staticmethod
    def _boom(*a, **k):
        raise lifecycle.InsufficientBoxMemory(
            "insufficient memory: 0.0 GB available, a full-run stack needs approximately 20 GB"
        )

    def _invoke(self, *argv):
        result = CliRunner().invoke(main.app, list(argv))
        if result.exception is not None and not isinstance(result.exception, SystemExit):
            raise result.exception
        return result.output, result.exit_code

    def _stand_in(self, monkeypatch, tmp_path):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
        monkeypatch.setattr(main.launch_mod, "launch", self._boom)
        # `cassini run` reads the unplaced host's memory before it launches
        # (cassini-9rx5.19); the launch itself is what refuses here.
        monkeypatch.setattr(lifecycle.top, "host_stats", lambda: ROOMY)

    def test_cassini_run_exits_two_naming_the_shortage(self, monkeypatch, tmp_path):
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._run_profile)
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)
        monkeypatch.setattr(sync_mod, "sync_tree", lambda *a, **k: None)

        out, code = self._invoke("run", "--detach")

        assert code == 2, out
        assert "insufficient memory" in out

    def test_cassini_test_exits_two_naming_the_shortage(self, monkeypatch, tmp_path):
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._slice_profile)
        monkeypatch.setattr(main, "on_workload_host", lambda: True)

        out, code = self._invoke("test", "unit")

        assert code == 2, out
        assert "insufficient memory" in out

    def test_cassini_start_run_exits_two_naming_the_shortage(self, monkeypatch, tmp_path):
        self._stand_in(monkeypatch, tmp_path)
        monkeypatch.setattr(main.profile, "load", self._run_profile)

        out, code = self._invoke("start-run")

        assert code == 2, out
        assert "insufficient memory" in out
