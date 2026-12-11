"""cassini-unok: a slice that pytest refused kept no word of why.

WHAT WAS ACTUALLY OBSERVED (salesagent-r01tt on worker-a-vm, 2026-11-22, run
4716aa60). `cassini test unit $FILES`, with FILES holding seventeen test
paths, exited 4 in 0.066 s with 0 tests collected. The slice's junit was an
empty testsuite, and its manifest said `exit_code: 4, executed: 0,
failure_excerpt: null`. The same seventeen files passed when they were typed
out across three slices.

WHY, reproduced on the same box (run 6ba3265c) with the same command line:
the caller's shell is zsh, and zsh does not word-split an unquoted `$FILES`.
So `cassini test unit $FILES` handed cassini ONE argument holding all
seventeen paths and their separating spaces. cassini forwards argv as a list
with no shell in between, which is correct, so pytest received that one
argument too, and its stderr said so:

    ERROR: file or directory not found: tests/unit/test_architecture_ci_...py
    tests/unit/test_architecture_e2e_compose_tls_origins.py ... (all seventeen)

That line reached only the supervisor container's own log. The caller cut it
off with `| tail -40`, and that container is removed by the next launch of the
worktree, so after the fact nothing anywhere said what pytest had refused.

THE DEFECT FIXED HERE is the second one. pytest exits 2, 3, 4 or 5 when it
stops before grading anything (an interrupted collection, an internal error, a
usage error, no tests collected). A slice that ends that way now keeps
pytest's own account of why in the manifest's `failure_excerpt`, and
`cassini status` prints it. The first lines of stderr when stderr says
anything: a usage error is written there, and its first line is the cause.
Otherwise, the last lines of stdout: for 2, 3 and 5 pytest writes nothing to
stderr at all (measured below, not assumed) and puts its summary of why it
stopped at the end of stdout.

No test here invents Docker's replies (docs/architecture/test-strategy.md).
pytest's behaviour is exercised for real: real pytest runs on the real argv
cassini builds, and its real exit code and streams are what the supervisor
records. The one Docker fact this design relies on, that `docker logs` keeps a
container's stderr apart from its stdout, is checked against the real local
daemon in the capture-marked class at the bottom.
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from cassini import images, labels, lifecycle, main, manifest, results, runtime, slices, supervisor
from tests import capabilities, capture
from tests.test_a_slice_record_is_not_reported_as_a_full_run import _finished_run, _local_run_remote

WID = "sa-unok"
RUN_ID = "0b0c0000feedface"

# What each scenario's pytest says about why it stopped. A phrase pytest
# itself prints, so a match means the excerpt carries pytest's own words.
_INCIDENT = "file or directory not found"


def _two_test_files(root: Path) -> list[str]:
    unit = root / "tests" / "unit"
    unit.mkdir(parents=True)
    (unit / "test_one.py").write_text("def test_one():\n    assert True\n")
    (unit / "test_two.py").write_text("def test_two():\n    assert True\n")
    return ["tests/unit/test_one.py", "tests/unit/test_two.py"]


def _scenario(root: Path, name: str) -> tuple[list[str], str]:
    """Build one real pytest situation under `root`. Returns the pytest
    arguments a caller passes to `cassini test unit`, and the phrase pytest
    prints when it stops for that reason ('' when it does not stop)."""
    paths = _two_test_files(root)
    if name == "joined-paths":
        # The incident's own argv: what zsh hands over for an unquoted
        # `$FILES` built with `ls ... | tr '\n' ' '`. One argument.
        return [" ".join(paths) + " "], _INCIDENT
    if name == "unknown-option":
        return [*paths, "--no-such-option"], "unrecognized arguments: --no-such-option"
    if name == "collection-error":
        (root / "tests" / "unit" / "test_broken.py").write_text("import no_such_module_unok\n")
        return ["tests/unit/test_broken.py"], "error during collection"
    if name == "internal-error":
        (root / "conftest.py").write_text(
            "def pytest_collection_modifyitems(items):\n    raise RuntimeError('unok internal boom')\n"
        )
        return paths, "unok internal boom"
    if name == "nothing-collected":
        (root / "tests" / "empty").mkdir()
        return ["tests/empty"], "no tests ran"
    if name == "a-test-failed":
        (root / "tests" / "unit" / "test_fails.py").write_text("def test_fails():\n    assert False\n")
        return ["tests/unit/test_fails.py"], ""
    if name == "passed":
        return paths, ""
    raise AssertionError(name)


def _real_pytest(root: Path, pytest_args: list[str], *, run_id: str = RUN_ID) -> subprocess.CompletedProcess:
    """Run real pytest, in `root`, on exactly the argv a salesagent slice runs.

    The argv comes from cassini's own `lifecycle.slice_command()` (salesagent
    declares no slice template, so this is its path), with the `--junitxml`
    that `run_slice_supervised()` appends. Only the leading `pytest` becomes
    this interpreter's `python -m pytest`, so the run cannot pick up some
    other pytest from PATH.
    """
    argv = lifecycle.slice_command(suite="unit", pytest_args=pytest_args)
    assert argv[0] == "pytest", argv
    # Without this, the inner pytest inherits the outer run's xdist and
    # profiling environment and behaves like a worker of it.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "PROFILE"))}
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            *argv[1:],
            f"--junitxml={root}/{lifecycle.slice_report_name(run_id)}",
        ],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


STOPPED = ["joined-paths", "unknown-option", "collection-error", "internal-error", "nothing-collected"]
GRADED = ["a-test-failed", "passed"]


class TestPytestsOwnExitCodesSayWhetherItGradedAnything:
    @pytest.mark.parametrize("name", STOPPED)
    def test_a_stop_before_grading_is_recognised(self, tmp_path, name):
        args, _phrase = _scenario(tmp_path, name)
        done = _real_pytest(tmp_path, args)

        assert done.returncode in (2, 3, 4, 5), f"{name}: pytest exited {done.returncode}\n{done.stdout}"
        assert lifecycle.pytest_stopped_before_grading(done.returncode), (
            f"{name}: pytest exit {done.returncode} means it stopped before grading, and cassini did not recognise it"
        )

    @pytest.mark.parametrize("name", GRADED)
    def test_a_graded_run_is_not_mistaken_for_one(self, tmp_path, name):
        args, _phrase = _scenario(tmp_path, name)
        done = _real_pytest(tmp_path, args)

        assert done.returncode in (0, 1), f"{name}: pytest exited {done.returncode}\n{done.stdout}"
        assert not lifecycle.pytest_stopped_before_grading(done.returncode), (
            f"{name}: pytest graded this run (exit {done.returncode}), and it was read as a refusal"
        )


class TestTheExcerptIsPytestsOwnAccountOfWhy:
    @pytest.mark.parametrize("name", STOPPED)
    def test_the_excerpt_carries_pytests_reason(self, tmp_path, name):
        args, phrase = _scenario(tmp_path, name)
        done = _real_pytest(tmp_path, args)

        excerpt = supervisor.slice_failure_excerpt(stdout=done.stdout, stderr=done.stderr)

        assert excerpt is not None and phrase in excerpt, (
            f"{name}: pytest said why it stopped and the excerpt lost it.\n"
            f"excerpt: {excerpt!r}\nstderr: {done.stderr!r}\nstdout tail: {done.stdout[-600:]!r}"
        )
        assert len(excerpt) <= supervisor.FAILURE_EXCERPT_CHARS, f"{name}: the excerpt is unbounded"

    def test_the_incidents_excerpt_names_the_argument_pytest_could_not_find(self, tmp_path):
        """The point of keeping it: the joined argument, spaces and all, is
        what tells a reader that the paths arrived as one."""
        args, _phrase = _scenario(tmp_path, "joined-paths")
        done = _real_pytest(tmp_path, args)

        excerpt = supervisor.slice_failure_excerpt(stdout=done.stdout, stderr=done.stderr)

        assert excerpt is not None and args[0].strip() in excerpt, excerpt

    def test_nothing_captured_is_not_an_excerpt(self):
        assert supervisor.slice_failure_excerpt(stdout=None, stderr=None) is None
        assert supervisor.slice_failure_excerpt(stdout="  \n", stderr="\n") is None, (
            "an empty excerpt would claim the slice's output was captured and said nothing"
        )


@pytest.fixture
def a_slice(monkeypatch, tmp_path):
    """Run one slice through the real supervisor.run(), with the slice itself
    being real pytest on the real argv, then read it back through the real
    main.reconcile() -- the function `cassini status` is built from.

    `run_slice_supervised()` is replaced at its boundary by real pytest run
    in the slice's workdir, which writes the same run-named junit report the
    supervisor reads. The SliceExit it returns carries pytest's real streams
    exactly where the real function puts `docker logs`' answer. No Docker reply
    is made up: the Docker half is the capture class below.
    """
    workdir = tmp_path / "box" / "run"
    workdir.mkdir(parents=True)

    def drive(name: str, *, capsys):
        args, phrase = _scenario(workdir, name)

        def real_pytest_as_the_slice(*_caps, **kw):
            assert kw["run_id"] == RUN_ID and kw["workdir"] == str(workdir)
            done = _real_pytest(workdir, args)
            stopped = lifecycle.pytest_stopped_before_grading(done.returncode)
            return lifecycle.SliceExit(
                returncode=done.returncode,
                oom_killed=False,
                stdout=done.stdout if stopped else None,
                stderr=done.stderr if stopped else None,
            )

        monkeypatch.setattr(supervisor.slices, "run_slice_supervised", real_pytest_as_the_slice)
        supervisor.run(
            observer=capabilities.observer(),
            mutator=capabilities.mutator(),
            run_id=RUN_ID,
            wid=WID,
            base=str(tmp_path),
            workdir=str(workdir),
            suites=("unit",),
            command=lifecycle.slice_command(suite="unit", pytest_args=args),
            slice_suite="unit",
            needs_db=False,
        )
        recorded = manifest.read_unchecked(str(workdir))
        assert recorded is not None, "the supervisor wrote no manifest at all"

        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: remote.endswith(manifest.MANIFEST_NAME))
        capsys.readouterr()
        report = main.reconcile(
            capabilities.observer(), WID, str(workdir), started=None, run=_finished_run(run_id=RUN_ID, wid=WID)
        )
        return recorded, report, capsys.readouterr().err, phrase

    return drive


class TestASliceThatPytestRefusedSaysWhy:
    def test_the_incidents_record_keeps_pytests_error(self, a_slice, capsys):
        recorded, _report, _err, phrase = a_slice("joined-paths", capsys=capsys)

        assert recorded.exit_code == 4, recorded
        assert recorded.kind == labels.Kind.TEST.value, recorded
        assert recorded.failure_excerpt is not None and phrase in recorded.failure_excerpt, (
            f"a slice pytest refused with a usage error kept nothing of why in its own record: {recorded!r}"
        )

    @pytest.mark.parametrize("name", STOPPED)
    def test_cassini_status_prints_it(self, a_slice, capsys, name):
        _recorded, report, err, phrase = a_slice(name, capsys=capsys)

        assert phrase in err, f"{name}: `cassini status` printed nothing of pytest's own reason:\n{err}"
        assert phrase in (report.cause or ""), (
            f"{name}: the structured record (`cassini status --json`'s cause) lost pytest's reason: {report.cause!r}"
        )

    def test_a_slice_whose_tests_failed_keeps_its_own_reading(self, a_slice, capsys):
        """Non-vacuity. A graded failure is explained by its junit report, and
        nothing here may start attaching output to it."""
        recorded, _report, _err, _phrase = a_slice("a-test-failed", capsys=capsys)

        assert recorded.exit_code == 1, recorded
        assert recorded.failure_excerpt is None, (
            f"a slice that graded its tests and failed one was given a refusal excerpt: {recorded!r}"
        )


@pytest.mark.capture
class TestTheRealSlicePathAsksDockerBeforeRemovingTheContainer:
    """The Docker half, against the real local daemon, through the real
    `run_slice_supervised()`: a real `docker run` of a container that does what
    pytest does on a usage error (a banner on stdout, the reason on stderr,
    exit 4), then the real `docker logs` and the real `rm -f`.

    Two things are replaced, and neither is a Docker reply. The image build
    (`ensure_image()` builds salesagent's compose service; `alpine` is already
    an image this daemon holds) and the identity handshake, which refuses any
    daemon that is not rootless. Every fast test gets the same handshake stub
    from tests/conftest.py, and `capture.require_local_daemon()` below checks
    the outcome that handshake exists for: the daemon that answers is this
    machine's own.
    """

    _SCRIPT = "echo 'collected 0 items'; echo 'ERROR: file or directory not found: a.py b.py' >&2; exit 4"

    def _run(self, monkeypatch, tmp_path, script: str) -> tuple[lifecycle.SliceExit, str]:
        capture.require_local_daemon()
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.delenv("DOCKER_HOST", raising=False)
        monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
        stub = lambda: runtime.VerifiedDaemon(name=capture.daemon_name(), rootless=True, endpoint="local")  # noqa: E731
        monkeypatch.setattr(runtime, "verified_daemon", stub)
        monkeypatch.setattr(lifecycle, "verified_daemon", stub)
        monkeypatch.setattr(images, "ensure_image", lambda observer, mutator, wid, workdir, **kw: "alpine")
        workdir = tmp_path / "run"
        workdir.mkdir()
        wid = f"cassini-capture-unok-{uuid.uuid4().hex[:8]}"
        run_id = uuid.uuid4().hex
        got = slices.run_slice_supervised(
            capabilities.observer(),
            capabilities.mutator(),
            wid=wid,
            worktree=wid,
            branch=None,
            run_id=run_id,
            suite="unit",
            workdir=str(workdir),
            # The `--junitxml=` the function appends lands as `sh -c`'s $0.
            command=["sh", "-c", script],
            needs_db=False,
        )
        return got, f"{wid}-slice-{run_id[:8]}"

    def test_a_refused_slice_hands_back_pytests_stderr_and_is_removed(self, monkeypatch, tmp_path):
        got, container = self._run(monkeypatch, tmp_path, self._SCRIPT)

        assert got.returncode == 4, got
        assert got.stderr is not None and "file or directory not found: a.py b.py" in got.stderr, got
        assert "collected 0 items" not in (got.stderr or ""), f"docker mixed stdout into stderr: {got!r}"
        assert supervisor.slice_failure_excerpt(stdout=got.stdout, stderr=got.stderr) == (
            "ERROR: file or directory not found: a.py b.py"
        ), got
        left = subprocess.run(
            ["docker", "ps", "-aq", "--filter", f"name=^{container}$"],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert left.stdout.strip() == "", f"the slice's container outlived it: {container}"

    def test_a_graded_slice_costs_no_logs_read(self, monkeypatch, tmp_path):
        got, _container = self._run(monkeypatch, tmp_path, "echo 'ERROR: not a refusal' >&2; exit 1")

        assert got.returncode == 1, got
        assert got.stdout is None and got.stderr is None, (
            f"a slice that graded its tests (exit 1) had its output read as a refusal: {got!r}"
        )
