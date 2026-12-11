"""cassini-ksd2: a slice is graded from ITS OWN junit report or from nothing.

THE DEFECT, as a sequence rather than a line of code. Every sequential slice of
one worktree runs in the SAME workdir, and the report pytest wrote there was
named by a FIXED constant -- so slice two's trustworthiness check opened slice
one's file, found "7 collected, 7 executed", and reported a slice whose pytest
had died before writing anything at all as a pass. Nothing unlinked the old
file, and nothing had to: a fixed name in a reused directory is stale content
served under a fresh question.

Same disease as cassini-ihks (`cassini logs <run_id>` printing ANOTHER run's
output through a fixed pointer) and cassini-a0ah (`results.executed_total()`
reading whichever test-results/ directory sorted newest in a cross-run
workdir). The cure is the one cassini-x5ap already established for the
supervisor's own log: the artefact carries the run id that produced it, so a
run with no artefact of its own has nothing to read and says so.

Written as BEHAVIOUR, not as a name check. The fake daemon below honours
whatever `--junitxml=` production puts on the slice container's argv, exactly
as pytest would, so these tests never state what the file is called -- they
state that a second slice cannot be graded by a first slice's work. A rename
that reintroduced sharing would still fail them.
"""

from __future__ import annotations

import contextlib
from pathlib import Path

from cassini import daemon, images, sidecar, supervisor
from tests import capabilities

HEALTHY_REPORT = '<testsuite tests="7" errors="0" failures="0" skipped="0"/>'


def _run_slice(monkeypatch, *, base, workdir, run_id, pytest_writes_report):
    """One `supervisor.run()` slice, with only the EXTERNALS faked.

    The daemon, the slot semaphore and the run-directory chmod are stubbed; the
    argv is built by the real `lifecycle.run_slice_supervised()` and the grading
    is done by the real `supervisor.run()`. `pytest_writes_report=False` is the
    reported shape: a pytest process that died before writing a report at all.
    """
    seen: dict[str, object] = {"junitxml": None, "manifest": None}

    @contextlib.contextmanager
    def fake_acquire(_base, **_kw):
        yield 0

    def fake_cli(args, **_kw):
        target = next((a.removeprefix("--junitxml=") for a in args if a.startswith("--junitxml=")), None)
        if target is not None:
            seen["junitxml"] = target
            if pytest_writes_report:
                Path(target).write_text(HEALTHY_REPORT)
        return type("R", (), {"returncode": 0, "stdout": "", "stderr": ""})()

    monkeypatch.setattr(supervisor.slots, "provision", lambda *a, **k: None)
    monkeypatch.setattr(supervisor.slots, "acquire", fake_acquire)
    monkeypatch.setattr(supervisor, "prepare_run_dir", lambda *a, **k: None)
    monkeypatch.setattr(supervisor.manifest, "write", lambda _wd, m: seen.__setitem__("manifest", m))
    monkeypatch.setattr(images, "ensure_image", lambda observer, mutator, wid, dest, **kw: f"{wid}-tests")
    monkeypatch.setattr(sidecar, "ensure_sidecar", lambda observer, mutator, wid, **kw: f"{wid}-net")
    monkeypatch.setattr(daemon, "_cli", fake_cli)

    code = supervisor.run(
        observer=capabilities.observer(),
        mutator=capabilities.mutator(),
        run_id=run_id,
        wid="sa-a1",
        base=str(base),
        workdir=str(workdir),
        suites=("unit",),
        command=["pytest", "tests/unit"],
        slice_suite="unit",
        worktree="salesagent-a1",
        branch="feat/x",
    )
    return code, seen


class TestASecondSliceIsGradedByItsOwnReportOrByNothing:
    """The reported sequence, driven end to end through `supervisor.run()`."""

    def test_a_dead_slice_is_not_graded_by_the_previous_slices_leftover_report(self, monkeypatch, tmp_path, capsys):
        """THE BUG. Slice one passes and leaves its report behind; slice two's
        pytest dies without writing one. Slice two must be RED.

        Before the fix this returned 0: the check opened the shared fixed name,
        read slice one's seven executed tests, and called a run that produced
        nothing a pass -- a false green with somebody else's evidence behind it.
        """
        wd = tmp_path / "sa-a1"
        wd.mkdir(parents=True)

        first, seen_first = _run_slice(
            monkeypatch, base=tmp_path, workdir=wd, run_id="1111aaaa1111", pytest_writes_report=True
        )
        assert first == 0, "the first slice really did execute seven tests; it must pass"
        assert Path(str(seen_first["junitxml"])).exists(), "the first slice's report must survive into the second run"
        capsys.readouterr()

        second, seen_second = _run_slice(
            monkeypatch, base=tmp_path, workdir=wd, run_id="2222bbbb2222", pytest_writes_report=False
        )

        assert second != 0, (
            "a slice whose pytest wrote NO report of its own was reported as a pass -- it was graded by the "
            "PREVIOUS slice's leftover junit sitting in the workdir both slices share"
        )
        assert "executed 0" in capsys.readouterr().out, "the refusal must say the slice executed nothing"
        assert getattr(seen_second["manifest"], "executed", "missing") is None, (
            "the manifest recorded a count this slice never produced; `cassini status` reports that number, "
            "so a stale read here restores the false green one layer down"
        )

    def test_two_slices_of_one_worktree_never_target_the_same_report_file(self, monkeypatch, tmp_path):
        """The structural reason the test above can never regress: each slice's
        pytest is pointed at a file only that run could have written.

        Asserted on the argv that reaches the daemon, because that is where the
        sharing lived -- one `--junitxml=` value for every run of the worktree.
        """
        wd = tmp_path / "sa-a1"
        wd.mkdir(parents=True)

        _, first = _run_slice(monkeypatch, base=tmp_path, workdir=wd, run_id="1111aaaa1111", pytest_writes_report=True)
        _, second = _run_slice(monkeypatch, base=tmp_path, workdir=wd, run_id="2222bbbb2222", pytest_writes_report=True)

        assert first["junitxml"] != second["junitxml"], (
            f"both slices wrote their report to {first['junitxml']} -- one run's evidence can overwrite, or be "
            "read as, another's"
        )

    def test_a_slice_that_wrote_its_own_report_is_still_trusted(self, monkeypatch, tmp_path):
        """The other direction, so the cure cannot be "call every slice red".

        A second slice that DID write its own report is judged by it, exactly as
        the first was -- refusing a healthy run is the false RED this check's own
        comments warn against, not a safe default.
        """
        wd = tmp_path / "sa-a1"
        wd.mkdir(parents=True)

        _run_slice(monkeypatch, base=tmp_path, workdir=wd, run_id="1111aaaa1111", pytest_writes_report=True)
        code, seen = _run_slice(
            monkeypatch, base=tmp_path, workdir=wd, run_id="2222bbbb2222", pytest_writes_report=True
        )

        assert code == 0, "a slice that executed seven tests of its own was refused"
        assert getattr(seen["manifest"], "executed", None) == 7
