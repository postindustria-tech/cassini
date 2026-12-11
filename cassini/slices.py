"""A slice: run it, read what it said, remove it (cassini-ry7g.2).

The supervisor runs every slice through `run_slice_supervised()`, inside the
slot it holds. The fast path: the app image, a warm sidecar, pytest run
directly against it.

## Why the slice is not in lifecycle.py

A slice writes, reads, and writes again: it creates its tests container, asks
docker afterwards whether the memory ceiling killed it and, when pytest graded
nothing, what pytest said, and only then removes the container. `lifecycle.py`
receives a mutator and no observer (docs/architecture/daemon-boundary.md,
design step 4), so a read that has to come AFTER the run cannot happen there.

So this module sequences. `lifecycle.py` plans the container
(`plan_slice()`: its labels, its ceilings, its environment and its argv),
removes it (`remove_slice()`) and grades what came back (`slice_exit()`);
this module runs it through the `daemon.Mutator` it is handed and reads its
verdicts through the `daemon.Observer` it is handed, the same split as
`kill.py`.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import tempfile
import threading
import time
from datetime import datetime, timezone

from cassini import daemon, images, lifecycle, sidecar, state

# How often, and how many times, the slice's own read of its start asks docker
# while the container is created but not yet started (cassini-rmo4.2). Ten
# seconds in all: a start slower than that is read as unknown, which costs the
# reaped-at-TTL verdict, never the slice.
START_POLL_S = 0.1
START_POLLS = 100
# How many more reads once `docker run` has returned. A container that has not
# started by then never will, so the read stops soon after, instead of asking
# for the rest of its ten seconds. Not one: a replay's `docker run` returns at
# once, before the recorded start, and must still be asked every question the
# recording holds, a few "created" answers included.
READS_AFTER_RETURN = 5
# How often that read looks for the docker CLI's cidfile, which it writes once
# the container exists.
CIDFILE_POLL_S = 0.02
# The longest the slice waits for that read once `docker run` has returned.
START_JOIN_S = 30.0


class _StartReading:
    """The slice's own State.StartedAt, read from Docker while the slice runs.

    cassini-rmo4.2, the lead's decision of 2026-11-25 (option a). The reaper
    derives a running slice's expiry from that start, and when its `rm -f`
    removes the slice nothing is left to ask, so the supervisor reads it
    beforehand to say afterwards whether that is what killed it, on the same
    clock the reaper read (`lifecycle.reaped_at_ttl()`).

    `docker run` holds the calling thread for as long as the slice runs, so
    the read runs on its own thread. It waits for the docker CLI's own
    `--cidfile`, which the CLI writes once it has CREATED the container, so
    the read can only follow the run's create, and a stand-in for the CLI
    that creates nothing is asked nothing. Then it asks until Docker reports
    a real start, a bounded number of times. It never raises: what it reads
    is evidence about an outcome, not part of the slice's own result.
    """

    def __init__(self, observer: daemon.Observer, *, name: str, cidfile: str) -> None:
        self._observer = observer
        self._name = name
        self._cidfile = cidfile
        self._returned = threading.Event()
        self._started: datetime | None = None
        self._result: datetime | None = None
        self._joined = False
        self._thread = threading.Thread(target=self._read, name=f"start-of-{name}", daemon=True)
        self._thread.start()

    def _created(self) -> bool:
        # The CLI opens the file empty before the create and writes the id
        # after it, so an empty file is a create still in flight.
        try:
            return os.path.getsize(self._cidfile) > 0
        except OSError:
            return False

    def _read(self) -> None:
        with contextlib.suppress(Exception):
            while not self._created():
                if self._returned.is_set():
                    if not self._created():
                        return  # the run ended without creating a container
                    break
                time.sleep(CIDFILE_POLL_S)
            after_return = 0
            for _ in range(START_POLLS):
                if self._returned.is_set():
                    if after_return >= READS_AFTER_RETURN:
                        return  # created, and it will not start now
                    after_return += 1
                said = self._observer.start_time(self._name)
                if said is None:
                    return  # docker could not describe it at all
                started = state.parse_state_time(said)
                if started is not None:
                    self._started = started
                    return
                if not said.startswith("0001-01-01"):
                    return  # an answer this cannot read, which waiting will not change
                time.sleep(START_POLL_S)

    def result(self) -> datetime | None:
        """The start that was read, once the run has returned; None if none was.

        Idempotent: the first call tells the read the run has returned and
        waits for it, at most START_JOIN_S; every later call returns that
        answer at once, so the `finally` that calls it again on the way out
        cannot wait a second time.
        """
        if not self._joined:
            self._returned.set()
            self._thread.join(timeout=START_JOIN_S)
            self._joined = True
            self._result = None if self._thread.is_alive() else self._started
        return self._result


def run_slice_supervised(
    observer: daemon.Observer,
    mutator: daemon.Mutator,
    *,
    wid: str,
    worktree: str,
    branch: str | None,
    run_id: str,
    suite: str,
    workdir: str,
    command: list[str],
    compose_file: str = "docker-compose.e2e.yml",
    service: str = "tests",
    db: lifecycle.DbFacts | None = None,
    needs_db: bool = True,
    env: dict[str, str] | None = None,
    forwarded: tuple[str, ...] = (),
) -> lifecycle.SliceExit:
    """Run a slice against the warm image, from INSIDE the supervisor's slot.

    The fast path, restored. `cassini test` existed as something distinct from
    `cassini run` because it built the app image once, reused a WARM sidecar and
    ran pytest directly against it: seconds, not a full stack bring-up. Unifying
    the entry point (cassini-zp4) correctly removed the SECOND EXECUTOR — that
    version acquired no slot — but took the speed with it.

    So this is the fast path as a parameter of the one entry point rather than
    an alternative to it. The supervisor still holds the slot for the whole
    duration, still owns the expiry, still writes the manifest, still records
    the exit code. What differs is the COMMAND, which is the only thing that was
    ever supposed to differ.

    Called at EXEC time, inside `with slots.acquire(...)`, and that placement is
    the point rather than an implementation detail: the container starts then,
    and its expiry counts from its own State.StartedAt (cassini-rmo4.2), not
    from when the Mac assembled an argv. A slice that waited twenty minutes for
    a slot is not born twenty minutes into its hour.

    cassini-s9p9: the slice OWNS the removal of the container it starts, and
    returns docker's own verdict on the kill alongside the exit code (see
    `lifecycle.SliceExit`). It used to pass `--rm` and return a bare int, which
    raced cassini out of ever asking the one authority on whether the
    `--memory` ceiling is what stopped the slice: the daemon auto-removes an
    exited `--rm` container, so by the time `docker run` returns there is
    usually nothing left to inspect.
    """
    # Announced, not inferred. The monitor reads the suite from the run's own
    # output; a full run gets it free from tox's env banner, and a slice has no
    # banner to give. One line we control beats parsing someone else's format.
    print(f"[cassini] suite={suite}", flush=True)
    # cassini-unhj (identity roadmap step 4): `image` is the DIGEST
    # `images.ensure_image()` confirmed on the verified daemon (`sha256:<id>`),
    # not the mutable `<project>-<service>` tag it built under, so the run
    # below launches by it.
    image = images.ensure_image(observer, mutator, wid, workdir, compose_file=compose_file, service=service)
    # Only when the suite needs a database, and the REPO says which suites do.
    # `cassini test unit` touching no sidecar and no network is most of why it
    # was fast, and agent-stark keeps that property by declaring needs_db=["all"].
    # The sidecar's per-wid lock (cassini-uhyn, cassini-m2js) needs the box's
    # shared root under this workdir, the directory every supervisor container
    # of this box has bind-mounted, not the workdir itself.
    net = (
        sidecar.ensure_sidecar(
            observer,
            mutator,
            wid,
            worktree=worktree,
            base=lifecycle.mount_root(workdir),
            db=db,
        )
        if needs_db
        else None
    )
    # cassini-rmo4.2: where the docker CLI writes the container's id once it
    # exists, in a directory of this process's own, so no other slice's file
    # can be mistaken for it. Removed with the container below.
    scratch = tempfile.mkdtemp(prefix="cassini-slice-")
    # Everything from here on is inside the `finally` that removes it: a plan
    # that refuses (no database facts, say) or a reader that cannot start
    # leaves no directory behind.
    try:
        planned = lifecycle.plan_slice(
            wid=wid,
            worktree=worktree,
            branch=branch,
            run_id=run_id,
            workdir=workdir,
            command=command,
            image=image,
            network=net,
            db=db,
            env=env,
            forwarded=forwarded,
            cidfile=os.path.join(scratch, "cid"),
        )
        # The container the run below created, once it has returned. Until then
        # nothing has resolved it, which is what the `finally` reads.
        ran: daemon.SliceRun | None = None
        reading = _StartReading(observer, name=planned.spec.name, cidfile=os.path.join(scratch, "cid"))
        try:
            # Foreground on purpose. The supervisor is what holds the slot, so it
            # must not return until the work is done — and it is the
            # supervisor's own death that must free the slot, not a client's.
            ran = mutator.run_slice(planned.spec)
            rc = ran.returncode
            # cassini-fcfa: when the slice died, on this box's clock, for
            # `lifecycle.reaped_at_ttl()`. Taken the moment `docker run` returns,
            # before the inspect's own round trip.
            died_at = datetime.now(timezone.utc)
            # cassini-rmo4.2: the start read while it ran, which the verdict
            # compares that death with. Joined before any read below, so every
            # question this slice asks docker comes in one order.
            started_at = reading.result()
            # cassini-s9p9, and the whole reason `--rm` is gone. Asked BEFORE the
            # removal below, of a container this slice owns, so there is no race
            # left to lose: docker is the only authority on whether the `--memory`
            # ceiling is what killed this slice. See `daemon.OomReading` for why
            # only docker's two real answers are believed.
            said = observer.oom_reading(ran.container)
            # cassini-unok: pytest's own account of why it graded nothing, asked
            # of docker before the removal below, for the reason the inspect
            # above gives. Asked only when pytest stopped before grading: a slice
            # that ran its tests has its junit report, and costs no extra round
            # trip.
            logged = (
                _slice_output(observer, ran.container) if lifecycle.pytest_stopped_before_grading(rc) else (None, None)
            )
        finally:
            # Idempotent: a no-op wait when the run returned and was read above.
            reading.result()
            lifecycle.remove_slice(mutator, ran, planned.spec.name)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return lifecycle.slice_exit(rc, said=said, started_at=started_at, died_at=died_at, logged=logged)


def _slice_output(observer: daemon.Observer, container: daemon.ContainerRef) -> tuple[str | None, str | None]:
    """An exited slice container's own (stdout, stderr), or (None, None).

    Never raises, and that is the contract. This is evidence about an outcome
    already decided, so a daemon that refuses, times out or no longer knows the
    container must not replace the slice's real exit code with an exception
    the supervisor would record as exit 1. (None, None) means docker did not
    say, which is never confused with pytest saying nothing.
    """
    try:
        logged = observer.exited_output(
            container, tail=lifecycle.SLICE_LOGS_TAIL_LINES, timeout=state.DUMP_LOGS_TIMEOUT_S
        )
    except Exception:  # noqa: BLE001 -- see the docstring
        return None, None
    if logged is None:
        return None, None
    return logged
