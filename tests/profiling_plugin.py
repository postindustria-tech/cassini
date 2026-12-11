"""Python CPU and memory profiles of every test run, kept as a history (cassini-4xff).

Loaded by the Makefile's test targets with ``-p tests.profiling_plugin
--profile-dir=<dir>``. Every pytest process -- the controller and each xdist
worker -- runs pyinstrument from configure time and writes, at session finish:

- ``<role>.pyisession`` (raw, pruned after a few runs) and
  ``<role>.speedscope.json`` (kept): where the process's wall time went;
- ``<role>.memory.tsv`` (kept): one row per test.

Memory has two modes (``--profile-memory``), because the exact one is not
cheap next to the CPU profiler:

- ``rss`` (default): how far the test pushed its process's peak resident
  memory (``getrusage`` before and after the test, one syscall each). It is
  practically free and names the tests that grow a worker.
- ``tracemalloc``: each test's peak Python heap above what it started with.
  It is exact, but it traces every allocation, including the ones the CPU
  profiler's call hook makes. On the suite's CPU-bound guard tests the pair
  cost about 9x CPU (7 -> 63 CPU-s; pyinstrument alone +2%, tracemalloc alone
  1.9x; measured, cassini-4xff), so it is opt-in.

Not memray: memray and pyinstrument both install the interpreter's profile
hook, and memray removes pyinstrument's when it stops.

Why in-process: macOS lets no profiler read another process's memory without
root (py-spy and Python 3.15's sampler both refuse, even for their own child),
and only the Python side is profiled anyway -- docker is an external dependency
and shows up as wall time on the frame that waits for it.

``python -m tests.profiling_plugin report <run-dir>`` writes the compact,
kept-forever summary of a run (``ranking.txt``, ``memory.tsv``);
``python -m tests.profiling_plugin prune <history-dir> --keep-raw N`` deletes
the raw sessions of all but the newest N runs and keeps every summary.
"""

from __future__ import annotations

import argparse
import collections
import pathlib
import resource
import sys
import tracemalloc
from typing import Any

import pytest

_PROFILER = pytest.StashKey[Any]()
_MEMORY = pytest.StashKey[Any]()
RAW_SUFFIXES = (".pyisession",)
# ru_maxrss is in bytes on macOS and in kilobytes on Linux.
_MAXRSS_UNIT = 1 if sys.platform == "darwin" else 1024
MEMORY_HEADERS = {
    "rss": "test\traised_peak_rss_bytes\tpeak_rss_after_bytes",
    "tracemalloc": "test\tpeak_heap_bytes\tretained_heap_bytes",
}


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--profile-dir",
        default=None,
        help="write one pyinstrument profile per pytest process into this directory (cassini-4xff)",
    )
    parser.addoption(
        "--profile-interval",
        type=float,
        default=0.01,
        help="pyinstrument sampling interval in seconds (default 0.01)",
    )
    parser.addoption(
        "--profile-memory",
        choices=sorted(MEMORY_HEADERS),
        default="rss",
        help="per-test memory: rss (default, practically free) or tracemalloc (exact, costly)",
    )


def _role(config: pytest.Config) -> str:
    workerinput = getattr(config, "workerinput", None)
    return str(workerinput["workerid"]) if workerinput else "controller"


def _max_rss() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * _MAXRSS_UNIT


def pytest_configure(config: pytest.Config) -> None:
    out = config.getoption("--profile-dir")
    if not out:
        return
    from pyinstrument import Profiler

    mode = config.getoption("--profile-memory")
    if mode == "tracemalloc":
        tracemalloc.start(1)
    profiler = Profiler(interval=config.getoption("--profile-interval"), async_mode="disabled")
    profiler.start()
    config.stash[_PROFILER] = (profiler, pathlib.Path(out), mode)
    config.stash[_MEMORY] = []


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_protocol(item: pytest.Item):
    """One memory row per test, across its setup, call and teardown."""
    rows = item.config.stash.get(_MEMORY, None)
    if rows is None:
        yield
        return
    if tracemalloc.is_tracing():
        before = tracemalloc.get_traced_memory()[0]
        tracemalloc.reset_peak()
        yield
        current, peak = tracemalloc.get_traced_memory()
        rows.append((item.nodeid, max(peak - before, 0), current - before))
        return
    before = _max_rss()
    yield
    after = _max_rss()
    rows.append((item.nodeid, after - before, after))


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """tryfirst, so a worker has written its files before xdist hears it finished."""
    held = session.config.stash.get(_PROFILER, None)
    if held is None:
        return
    profiler, out, mode = held
    session.config.stash[_PROFILER] = None
    if not profiler.is_running:
        return
    profiler.stop()
    out.mkdir(parents=True, exist_ok=True)
    role = _role(session.config)
    profiler.last_session.save(out / f"{role}.pyisession")
    from pyinstrument.renderers import SpeedscopeRenderer

    (out / f"{role}.speedscope.json").write_text(profiler.output(SpeedscopeRenderer()))
    rows = session.config.stash.get(_MEMORY, None) or []
    lines = [MEMORY_HEADERS[mode]] + [f"{nodeid}\t{first}\t{second}" for nodeid, first, second in rows]
    (out / f"{role}.memory.tsv").write_text("\n".join(lines) + "\n")
    if tracemalloc.is_tracing():
        tracemalloc.stop()


# --- the kept-forever summary of one run --------------------------------------


# Repository frames that only pass a call through. conftest's guard wraps
# subprocess.run for every test, so without this every subprocess wait in the
# suite would be credited to the guard rather than to the code that waited.
PASS_THROUGH = frozenset({"_guarded_subprocess_run"})


def _owner(frame: Any) -> str:
    """The nearest frame in this repository's own code: where the time is spent
    from cassini's point of view, even when the leaf is a pipe read or a sleep."""
    while frame is not None:
        path = frame.file_path or ""
        mine = ("/cassini/" in path or "/tests/" in path) and "site-packages" not in path
        if mine and frame.function != "[self]" and frame.function not in PASS_THROUGH:
            return f"{frame.function} ({path.rsplit('/', 1)[-1]}:{frame.line_no})"
        frame = frame.parent
    return "(outside repository code)"


def _rank_sessions(batch_dir: pathlib.Path) -> list[str]:
    from pyinstrument.session import Session

    sessions = sorted(batch_dir.glob("*.pyisession"))
    if not sessions:
        return [f"{batch_dir.name}: no profiles"]
    by_owner: collections.Counter[str] = collections.Counter()
    lines = [f"== {batch_dir.name}: {len(sessions)} process(es)"]
    total_wall = total_cpu = 0.0
    for path in sessions:
        session = Session.load(path)
        total_wall += session.duration
        total_cpu += session.cpu_time
        lines.append(f"  {path.stem:12s} wall {session.duration:8.1f}s  cpu {session.cpu_time:8.1f}s")
        root = session.root_frame()
        stack = [root] if root is not None else []
        while stack:
            frame = stack.pop()
            own = frame.time - sum(child.time for child in frame.children)
            if own > 0:
                by_owner[_owner(frame)] += own
            stack.extend(frame.children)
    lines.append(f"  all processes: wall {total_wall:.1f}s  cpu {total_cpu:.1f}s")
    lines.append("  -- wall by owning repository frame, summed over processes (top 25)")
    lines += [f"  {seconds:9.1f}s  {owner}" for owner, seconds in by_owner.most_common(25)]
    return lines


def _memory_rows(batch_dir: pathlib.Path) -> tuple[str, list[tuple[str, int, int]]]:
    """The batch's per-test rows, heaviest first, and the header naming their mode."""
    header, rows = MEMORY_HEADERS["rss"], []
    for path in sorted(batch_dir.glob("*.memory.tsv")):
        lines = path.read_text().splitlines()
        header = lines[0] if lines else header
        for line in lines[1:]:
            nodeid, first, second = line.split("\t")
            rows.append((nodeid, int(first), int(second)))
    return header, sorted(rows, key=lambda row: -row[1])


def report(run_dir: pathlib.Path) -> None:
    ranking: list[str] = [f"profile run {run_dir.name}"]
    memory: list[str] = []
    for batch_dir in sorted(p for p in run_dir.iterdir() if p.is_dir()):
        ranking += _rank_sessions(batch_dir)
        header, rows = _memory_rows(batch_dir)
        memory = memory or [f"batch\t{header}"]
        memory += [f"{batch_dir.name}\t{test}\t{first}\t{second}" for test, first, second in rows]
        if rows:
            what = header.split("\t")[1].removesuffix("_bytes").replace("_", " ")
            ranking.append(f"  -- {what} per test, top 10 of {len(rows)}")
            ranking += [f"  {first / 2**20:9.1f} MiB  {test}" for test, first, _ in rows[:10]]
    (run_dir / "ranking.txt").write_text("\n".join(ranking) + "\n")
    (run_dir / "memory.tsv").write_text("\n".join(memory) + "\n")


def prune(history: pathlib.Path, keep_raw: int) -> list[pathlib.Path]:
    """Delete raw pyinstrument sessions of all but the newest ``keep_raw`` runs.

    Everything else (speedscope files, per-test memory, ranking) is the history and stays.

    Run directories are named by UTC stamp, so name order is time order."""
    runs = sorted(p for p in history.iterdir() if p.is_dir())
    removed = []
    for run in runs[: max(len(runs) - keep_raw, 0)]:
        for path in run.rglob("*"):
            if path.is_file() and path.suffix in RAW_SUFFIXES:
                path.unlink()
                removed.append(path)
    return removed


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.profiling_plugin")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("report").add_argument("run_dir", type=pathlib.Path)
    pruning = sub.add_parser("prune")
    pruning.add_argument("history", type=pathlib.Path)
    pruning.add_argument("--keep-raw", type=int, default=5)
    args = parser.parse_args(argv)
    if args.command == "report":
        if args.run_dir.is_dir():
            report(args.run_dir)
            print(f"profile: {args.run_dir}/ranking.txt")
        return 0
    if args.history.is_dir():
        prune(args.history, args.keep_raw)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
