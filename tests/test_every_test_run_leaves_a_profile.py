"""Every test run leaves a Python CPU and memory profile, and its history stays small (cassini-4xff).

Driven through the same surface the Makefile uses: a real pytest subprocess
with the plugin, then the report and prune commands.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

REPO = pathlib.Path(__file__).resolve().parent.parent

SAMPLE = """
def test_holds_a_large_list():
    data = [bytearray(1024) for _ in range(32768)]   # ~32 MiB alive at once
    assert len(data) == 32768

def test_does_almost_nothing():
    assert sum(range(10)) == 45
"""


def _pytest(*args: str, cwd: pathlib.Path = REPO) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "pytest", "-q", *args], cwd=cwd, capture_output=True, text=True)


def _plugin(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "tests.profiling_plugin", *args], cwd=REPO, capture_output=True, text=True
    )


def _sample(tmp_path: pathlib.Path) -> pathlib.Path:
    # Under a directory named tests/, the way the repository's own tests live,
    # so the report attributes their time to them.
    suite = tmp_path / "tests"
    suite.mkdir()
    (suite / "test_sample.py").write_text(SAMPLE)
    return suite / "test_sample.py"


def _profiled_run(tmp_path: pathlib.Path, *extra: str) -> pathlib.Path:
    run = tmp_path / "history" / "20261122T000000Z"
    batch = run / "fast"
    done = _pytest(
        "-n",
        "2",
        "-p",
        "tests.profiling_plugin",
        f"--profile-dir={batch}",
        *extra,
        str(_sample(tmp_path)),
    )
    assert done.returncode == 0, done.stdout + done.stderr
    return run


class TestAProfiledRunWritesOneProfilePerProcess:
    def test_the_controller_and_every_worker_leave_a_session(self, tmp_path):
        batch = _profiled_run(tmp_path) / "fast"
        assert sorted(p.name for p in batch.glob("*.pyisession")) == [
            "controller.pyisession",
            "gw0.pyisession",
            "gw1.pyisession",
        ]
        assert sorted(p.name for p in batch.glob("*.speedscope.json")) == [
            "controller.speedscope.json",
            "gw0.speedscope.json",
            "gw1.speedscope.json",
        ]

    def test_every_test_gets_one_memory_row(self, tmp_path):
        batch = _profiled_run(tmp_path) / "fast"
        rows = [line for tsv in batch.glob("*.memory.tsv") for line in tsv.read_text().splitlines()[1:]]
        assert sorted(row.split("\t")[0].rsplit("::", 1)[-1] for row in rows) == [
            "test_does_almost_nothing",
            "test_holds_a_large_list",
        ]

    def test_an_unprofiled_run_writes_nothing(self, tmp_path):
        done = _pytest("-n", "2", "-p", "tests.profiling_plugin", str(_sample(tmp_path)))
        assert done.returncode == 0, done.stdout + done.stderr
        assert not list(tmp_path.rglob("*.pyisession"))


def _heaviest(run: pathlib.Path) -> tuple[str, list[str]]:
    done = _plugin("report", str(run))
    assert done.returncode == 0, done.stderr
    header, *lines = (run / "memory.tsv").read_text().splitlines()
    return header, max((line.split("\t") for line in lines), key=lambda row: int(row[2]))


class TestTheReportRanksTheRun:
    def test_by_default_it_names_the_test_that_grew_its_worker(self, tmp_path):
        header, heaviest = _heaviest(_profiled_run(tmp_path))
        assert header.split("\t")[2] == "raised_peak_rss_bytes"
        assert "test_holds_a_large_list" in heaviest[1]
        assert int(heaviest[2]) > 16 * 2**20

    def test_on_request_it_names_the_test_with_the_largest_python_heap(self, tmp_path):
        header, heaviest = _heaviest(_profiled_run(tmp_path, "--profile-memory=tracemalloc"))
        assert header.split("\t")[2] == "peak_heap_bytes"
        assert "test_holds_a_large_list" in heaviest[1]
        assert int(heaviest[2]) > 32 * 2**20

    def test_it_states_wall_and_cpu_for_every_process(self, tmp_path):
        run = _profiled_run(tmp_path)
        _plugin("report", str(run))
        ranking = (run / "ranking.txt").read_text()
        for role in ("controller", "gw0", "gw1"):
            assert f"  {role}" in ranking
        assert "all processes: wall" in ranking


class TestTheHistoryKeepsSummariesAndPrunesRawProfiles:
    def _history(self, tmp_path: pathlib.Path) -> pathlib.Path:
        history = tmp_path / "history"
        for stamp in ("20261120T000000Z", "20261121T000000Z", "20261122T000000Z"):
            batch = history / stamp / "fast"
            batch.mkdir(parents=True)
            (batch / "gw0.pyisession").write_text("{}")
            (batch / "gw0.memory.tsv").write_text("test\tpeak_bytes\tretained_bytes\n")
            (batch / "gw0.speedscope.json").write_text("{}")
            (history / stamp / "ranking.txt").write_text("r")
            (history / stamp / "memory.tsv").write_text("m")
        return history

    def test_only_the_newest_runs_keep_their_raw_profiles(self, tmp_path):
        history = self._history(tmp_path)
        assert _plugin("prune", str(history), "--keep-raw", "1").returncode == 0
        raw = sorted(str(p.relative_to(history)) for p in history.rglob("*.pyisession"))
        assert raw == ["20261122T000000Z/fast/gw0.pyisession"]

    def test_every_summary_survives(self, tmp_path):
        history = self._history(tmp_path)
        _plugin("prune", str(history), "--keep-raw", "1")
        for stamp in ("20261120T000000Z", "20261121T000000Z", "20261122T000000Z"):
            for kept in ("ranking.txt", "memory.tsv", "fast/gw0.speedscope.json", "fast/gw0.memory.tsv"):
                assert (history / stamp / kept).exists(), f"{stamp}/{kept}"
