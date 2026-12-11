"""The results archive: copy a temporary server's run results home before the
fleet deletes it (docs/architecture/fleet.md, "Deletion"; cassini-9rx5.5), and
list and remove those copies for reconcile's retention (cassini-9rx5.44).

Results, manifests, and supervisor logs live only on the server, under
`/srv/sa-runs/<wid>/` and `/srv/sa-tests/<wid>/`. `RsyncArchiver` copies
the results of every run directory there, and nothing else, into
`<archive_root>/<name>-<id>/sa-runs` and `.../sa-tests` on the machine that
runs the command: `test-results/`, `coverage.json`, `htmlcov/`, the run's
`manifest.json` and every `manifest-displaced-*.json`, its supervisor logs
and the `.cassini-supervisor.log` link to the latest one, its image-events
logs, and a slice's junit report (`results_filter`). Never uv's cache, a
virtualenv, a tool's cache, the synced source, or its tests: those came to
2.5 of the 2.8 GB one copy moved (cassini-9rx5.44).

A run whose client already pulled its results leaves those files out
(cassini-9rx5.45). Once a pull lands completely, the client writes
`<run root>/.cassini-pulled-<run_id>.json` on the server
(results.mark_pulled), naming the run, its run directory, its result
directories, and a slice's report. The archive copies each root's markers
into the entry first, with each run directory's own records (its manifest
and displaced manifests), then copies the results with rsync rules that
leave out exactly the paths a proven marker names (`pulled_skips()`):
`test-results/<dir>/` for each named directory, and the run-id-named slice
report. Runs of one worktree share one run directory, so everything else
there stays: the other runs' result directories, every manifest, the
supervisor and image-events logs (never pulled), and coverage.json and
htmlcov/ (no one run's).

A marker is the client's word only, so `results.read_pull_marker` proves
it by identity, not by form (cassini-2i57.12): the record the run itself
wrote on the server, with the marker's run id, must name every result
directory the marker names. A run with no marker, with one of the wrong
form, or with one its own record does not back (a sibling run's stamp, no
record of its own, a record from before manifests named their result
directories) is copied whole.

The provider's id is in the name because server names come back once every
server of a pool is gone (policy.next_names), and a new server must not merge
its runs into an older one's archive.

The copy is file transport, so it goes through cassini/sync.py, the one
module that owns rsync (tests/test_import_boundaries.py). A copy that did not
complete raises `ports.ArchiveFailed`, and the caller keeps the server. The
failure is also written beside the copy, so `cassini fleet status` on the
same machine can say why a server is blocked: the archive directory records
what was copied there, and what was not.

Each copy, completed or not, first writes `MARKER_FILE` in its entry: the
pool the server belongs to and the time of the copy, which names the copy,
and `ENTRY_FORMAT`. A copy that completed writes `COMPLETE_FILE` last, once
every part of it landed, naming that copy and what it copied; a copy that
failed writes `FAILURE_FILE`, naming it too (cassini-2i57.26). So an entry
says how its last copy ended (`ports.CopyState`): complete, failed, or
neither, which is a copy still running or one whose process stopped midway.
Only the records say so, never the files: a stopped copy leaves the start
record and the results it got to, which is what a finished copy left before
completion records existed. Every record is written whole, through one
atomic replace (tests/test_guards_fleet_archive_records.py).

One copy at a time writes an entry: a copy holds `LOCK_FILE`'s flock for
its whole length, and a second copy of the same server refuses at once
(`_sole_copy`). A copy writes its completion record only while the start
record still names it, and any exception after the start record writes the
failure record naming the copy before it is raised, so nothing short of the
process itself stopping leaves an entry incomplete (the review of efee8c1).

Reconcile removes an entry once its pool's snapshot_retention_days have
passed since its last copy, unless that copy is incomplete: then it keeps
the entry and says so. An entry whose start record carries no format was
written before completion records, and keeps the old rule. `entries()`
lists only what this archive wrote: a directory with the marker, or, from
before entries carried one, a directory holding nothing but the run roots
and the failure record. Anything else in the root is never an entry, so a
root that also holds other files loses none of them.

fleet/context.py chooses this archive, or the fake world's, for each
archive_root, as it chooses each pool's provider (cassini-2i57.5).
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import shutil
import stat
import uuid
from collections.abc import Iterator
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from cassini import fsutil, manifest
from cassini.fleet.domain import Kind, Machine
from cassini.fleet.ports import (
    ArchiveBusy,
    ArchiveEntry,
    ArchiveFailed,
    Archiver,
    CompletedRuns,
    CopyState,
    RecoveredIngestion,
    RunRetention,
)

# Written in a server's archive directory when its last copy failed, naming
# that copy, and removed by the next copy that completes.
FAILURE_FILE = ".archive-failed.json"
# Written in a server's archive directory by every copy, first: its pool,
# when, which names the copy, and ENTRY_FORMAT.
MARKER_FILE = ".archive-pool.json"
# Written in a server's archive directory by a copy that completed, last:
# the copy it completes, by MARKER_FILE's copy time, and what it copied
# (cassini-2i57.26).
COMPLETE_FILE = ".archive-complete.json"
# MARKER_FILE's format: its copy is complete only when COMPLETE_FILE names
# it. A start record without a format was written before completion records.
ENTRY_FORMAT = 2
# Prefix of the stable sibling lock held for a copy, readback or retention.
# It must outlive the entry: deleting a lock inside the entry lets a writer
# create and lock a second inode while retention still removes the tree.
LOCK_FILE = ".archive-lock"
STAGE_FILE = ".ingest-start.json"
STAGING_BATCH = 32
INGESTION_LOCK_NAME = ".ingestion"
RECOVERY_CURSOR_FILE = ".ingest-recovery.json"


@dataclass(frozen=True)
class ArchivedRun:
    """One completed archive's exact run record and its artifact source."""

    path: Path
    record: manifest.Manifest
    manifest_name: str
    run_root: str
    source: str | None = None


def find_run(roots: tuple[Path, ...], wid: str, run_id: str) -> ArchivedRun | None:
    """Look up this run; callers copying its artifacts hold open_run instead."""
    with open_run(roots, wid, run_id) as found:
        return found


@contextlib.contextmanager
def open_run(
    roots: tuple[Path, ...], wid: str, run_id: str, *, controller_host: str | None = None
) -> Iterator[ArchivedRun | None]:
    """Hold a completed, exact run copy against archive writes and retention.

    A partial copy cannot vouch for its reports. A displaced manifest can:
    its exact run id names the report directories that belong to that run.
    A busy copy is skipped instead of waiting behind a long archive transfer.
    """
    if not run_id or Path(wid).name != wid:
        yield None
        return
    for root in roots:
        try:
            entries = RsyncArchiver(root).entries()
        except OSError:
            continue
        for entry in sorted(entries, key=lambda entry: (not entry.name.startswith("run-"), entry.name)):
            if entry.copy is not CopyState.COMPLETE:
                continue
            with contextlib.ExitStack() as held:
                try:
                    held.enter_context(_sole_copy(Path(entry.path)))
                except (ArchiveFailed, OSError):
                    continue
                try:
                    current = _entry(Path(entry.path))
                except OSError:
                    # Retention may have removed it after entries() listed it
                    # but before this reader acquired the stable sibling lock.
                    continue
                if current is None or current.copy is not CopyState.COMPLETE:
                    continue
                found = _run_in_entry(current, wid, run_id)
                if found is not None:
                    yield found
                    return
    if controller_host is not None:
        with open_controller_run(controller_host, wid, run_id) as found:
            yield found
    else:
        yield None


@contextlib.contextmanager
def open_controller_run(host: str, wid: str, run_id: str) -> Iterator[ArchivedRun | None]:
    """Materialize the controller's completed exact run; never assume its roots match ours."""
    from cassini import lifecycle, supervisor
    from cassini.fleet import archive_snapshot, controller
    from cassini.ui import WARN, note

    request = archive_snapshot.request(
        wid=wid,
        run_id=run_id,
        marker=MARKER_FILE,
        complete=COMPLETE_FILE,
        lock=LOCK_FILE,
        manifest_name=manifest.MANIFEST_NAME,
        displaced_name=manifest.displaced_name(run_id),
        roots={os.path.basename(root): root for root in _run_roots()},
        artifacts=[
            lifecycle.slice_report_name(run_id),
            supervisor.supervisor_log_name(run_id),
            supervisor.image_events_log_name(run_id),
        ],
    )
    found = None
    with contextlib.ExitStack() as held:
        try:
            snapshot = held.enter_context(archive_snapshot.retrieve(host, request))
            if snapshot is not None:
                path, run_root, remote_source = snapshot
                record = manifest.read_own(str(path), run_id)
                if record is None or record.wid != wid or record.finalized is False:
                    raise ArchiveFailed("controller snapshot does not contain this run's finalized record")
                found = ArchivedRun(path, record, manifest.MANIFEST_NAME, run_root, f"{host}:{remote_source}")
        except (ArchiveFailed, controller.ControllerError, OSError) as exc:
            note(f"could not retrieve the results archive from {host}: {exc}", WARN)
        yield found


def _run_in_entry(entry: ArchiveEntry, wid: str, run_id: str) -> ArchivedRun | None:
    for run_root in _run_roots():
        path = Path(entry.path) / os.path.basename(run_root) / wid
        record = manifest.read_own(str(path), run_id)
        if record is None or record.wid != wid or record.finalized is False:
            continue
        current = manifest.read_unchecked(str(path))
        name = (
            manifest.MANIFEST_NAME
            if current is not None and current.run_id == run_id
            else manifest.displaced_name(run_id)
        )
        return ArchivedRun(path, record, name, run_root)
    return None


def destination(root: Path, machine: Machine) -> Path:
    """Where one server's run directories are copied to."""
    server = machine.server
    return root / (f"{machine.name}-{server.id}" if server is not None else machine.name)


def _run_roots() -> tuple[str, ...]:
    from cassini import model

    return (model.RUN_ROOT, model.SLICE_ROOT)


def pulled_filter() -> tuple[str, ...]:
    """rsync's filter rules for one run root's pull markers and the records
    that prove them, and nothing else: the files a client writes beside a
    run directory once its pull of that run landed (results.mark_pulled,
    cassini-9rx5.45), and each run directory's own records, its
    manifest.json and every manifest-displaced-*.json (cassini-2i57.12).
    The root's other dot entries go before the run directories, or `/*/`
    would take uv's cache for one."""
    from cassini import manifest, results

    return (
        f"--include=/{results.PULL_MARKER_PREFIX}*{results.PULL_MARKER_SUFFIX}",
        "--exclude=/.*",
        "--include=/*/",
        f"--include=/*/{manifest.MANIFEST_NAME}",
        f"--include=/*/{manifest.displaced_name('*')}",
        "--exclude=*",
    )


def pulled_skips(local_root: Path) -> tuple[str, ...]:
    """The run-root-relative paths the markers copied into `local_root`
    say their runs' clients already have: each marked run's own result
    directories and its slice report.

    Only a marker `results.read_pull_marker` proves leaves anything out:
    one of the right form whose run's own record, copied beside it, names
    every result directory it names. Any other marker, or one that cannot
    be read, leaves out nothing, so its run is archived whole.
    """
    from cassini import results

    skips: list[str] = []
    for path in sorted(local_root.glob(f"{results.PULL_MARKER_PREFIX}*{results.PULL_MARKER_SUFFIX}")):
        marker = results.read_pull_marker(path)
        if marker is None:
            continue
        skips += [f"/{marker.run_dir}/test-results/{name}/" for name in marker.results_dirs]
        if marker.slice_report is not None:
            skips.append(f"/{marker.run_dir}/{marker.slice_report}")
    return tuple(skips)


def results_filter(skip: tuple[str, ...]) -> tuple[str, ...]:
    """rsync's filter rules for one run root: each run directory's results,
    but the paths in `skip` (pulled_skips()), nothing at the root itself,
    and nothing else in a run directory. `skip` has no default, so a new
    copy cannot leave out pulled runs' files by forgetting them
    (tests/test_guards_fleet_archive_filter.py).

    Matched first to last, each pattern anchored at the run root, so
    `/*/` is a run directory and `/*/<name>` a name directly inside one.
    The root's own dot entries (uv's cache, the sync's file lists, the pull
    markers) go first, or `/*/` would take them for run directories; the
    skipped paths next, ahead of the names they would otherwise match. The
    names come from the modules that write them, so a renamed log cannot
    drop out of the archive unnoticed.
    """
    from cassini import lifecycle, manifest, supervisor

    per_run = (
        "test-results/",
        "test-results/**",
        "coverage.json",
        "htmlcov/",
        "htmlcov/**",
        manifest.MANIFEST_NAME,
        manifest.displaced_name("*"),
        supervisor.supervisor_log_name("*"),
        supervisor.SUPERVISOR_LOG_NAME,
        supervisor.image_events_log_name("*"),
        lifecycle.slice_report_name("*"),
    )
    return (
        "--exclude=/.*",
        *(f"--exclude={path}" for path in skip),
        "--include=/*/",
        *(f"--include=/*/{name}" for name in per_run),
        "--exclude=*",
    )


class IngestingArchiver:
    """The delete gate's authoritative final preservation acknowledgement.

    The gate owns the fence around archive(), including this last inventory.
    Snapshot fallback still handles workers whose disks cannot be reached.
    """

    def __init__(self, legacy: Archiver, central: CompletedRuns) -> None:
        self._legacy, self._central = legacy, central

    def archive(self, machine: Machine, now: datetime) -> str:
        self._central.ingest(machine, now, final=True)
        # The authoritative store certifies all result-filter artifacts, even
        # orphaned/unfinalized records. A second unverified legacy copy would
        # reopen the same workload-controlled socket/link paths.
        return self._central.preservation_location(machine)

    def preservation_location(self, machine: Machine) -> str:
        return self._central.preservation_location(machine)

    def ingest(self, machine: Machine, now: datetime, *, final: bool = False) -> tuple[str, ...]:
        return self._central.ingest(machine, now, final=final)

    def entry_name(self, machine: Machine) -> str:
        return self._legacy.entry_name(machine)

    def recover_staging(self, now: datetime) -> RecoveredIngestion:
        return self._legacy.recover_staging(now)

    def entries(self) -> tuple[ArchiveEntry, ...]:
        return self._legacy.entries()

    def remove(self, entry: ArchiveEntry) -> bool:
        return self._legacy.remove(entry)

    def last_failure(self, machine: Machine) -> str | None:
        return self._legacy.last_failure(machine)


class ControllerIngestor:
    """Require the controller's authoritative copy before a checkout deletes a worker."""

    def __init__(self, host: str) -> None:
        self._host = host
        self._preserved_at: str | None = None

    def preservation_location(self, machine: Machine) -> str:
        if self._preserved_at is None:
            raise ArchiveFailed("controller did not provide its authoritative archive location")
        return f"{self._host}:{self._preserved_at}"

    def ingest(self, machine: Machine, now: datetime, *, final: bool = False) -> tuple[str, ...]:
        from cassini.fleet import controller
        from cassini.fleet.outcome import Code

        if machine.server is None:
            raise ArchiveFailed("controller ingestion before deletion requires an exact provider server ID")
        done = controller.ingest(
            self._host, machine=machine.name, server_id=machine.server.id, final=final, timeout_s=300
        )
        if done.returncode:
            raise ArchiveFailed(f"controller ingestion failed: {(done.stderr or done.stdout).strip()[-1000:]}")
        try:
            response = json.loads(done.stdout)
            ids = response["run_ids"]
            if (
                response.get("machine") != machine.name
                or response.get("server_id") != machine.server.id
                or not isinstance(response.get("outcome"), dict)
                or response["outcome"].get("code") != Code.DONE.value
                or not isinstance(ids, list)
                or not all(isinstance(value, str) for value in ids)
            ):
                raise ValueError("controller did not confirm this exact worker")
        except (ValueError, KeyError, TypeError) as exc:
            raise ArchiveFailed(f"invalid controller ingestion response: {exc}") from exc
        location = response.get("preserved_at")
        self._preserved_at = location if isinstance(location, str) and Path(location).is_absolute() else None
        return tuple(ids)


class RsyncArchiver:
    """`Archiver` that rsyncs the results of the server's run roots into
    `root`."""

    def __init__(
        self,
        root: Path,
        *,
        run_retention: RunRetention | None = None,
        retention_roots: tuple[Path, ...] = (),
        keep_runs: int | None = None,
    ) -> None:
        self._root = root
        self._preserved: dict[str, str] = {}
        self._retention = run_retention
        self._retention_roots = retention_roots or (root,)
        self._keep_runs = keep_runs

    def preservation_location(self, machine: Machine) -> str:
        return self._preserved.get(self.entry_name(machine), str(self._root))

    def ingest(self, machine: Machine, now: datetime, *, final: bool = False) -> tuple[str, ...]:
        # Serialize root writers so concurrent checkout confirmations cannot
        # each outrun the same count-retention snapshot during backfill.
        self._root.mkdir(parents=True, exist_ok=True)
        if final and machine.kind is Kind.EPHEMERAL and machine.server is not None:
            with _sole_copy(destination(self._root, machine)):
                self._preserved[self.entry_name(machine)] = self._preserve_worker(machine, now)
            return ()
        with _sole_copy(self._root / INGESTION_LOCK_NAME):
            return self._ingest(machine, now, final=final)

    def _ingest(self, machine: Machine, now: datetime, *, final: bool) -> tuple[str, ...]:
        """Publish immutable exact-run entries using the archive reader/retention contract.

        Hidden staging never counts as a completed archive. A durable receipt
        lives outside payload entries: retention may remove the payload without
        making the next periodic look copy that historical run all over again.
        A crash after publication but before the receipt repairs the receipt
        from the completed entry on retry.
        """
        try:
            rows = completed_runs(machine.ssh_alias)
        except (ValueError, KeyError, TypeError) as exc:
            raise ArchiveFailed(f"invalid completed-run inventory on {machine.name}: {exc}") from exc
        candidates = []
        failures = []
        for position, row in enumerate(rows, start=1):
            try:
                record = _validated_record(row)
                if final and record.finalized is False:
                    raise ValueError(f"run {record.run_id} is still provisional")
                if record.finalized is not False:
                    candidates.append((row, record))
            except (ValueError, KeyError, TypeError) as exc:
                failures.append(f"invalid completed-run inventory on {machine.name}, row {position}: {exc}")
        if failures and not candidates:
            raise ArchiveFailed("; ".join(failures))
        self._root.mkdir(parents=True, exist_ok=True)
        self._retain_payloads()
        published = []
        for row, record in candidates:
            changed = False
            try:
                if self._ingest_run(machine, now, row, record):
                    published.append(record.run_id)
                    changed = True
            except (ArchiveFailed, OSError) as exc:
                failures.append(f"{record.run_id}: {exc}")
            if changed:
                # Bound the FIRST history backfill too, before another run
                # can consume payload space or another retention lock pair.
                self._retain_payloads()
        if failures:
            raise ArchiveFailed("; ".join(failures))
        return tuple(published)

    def _retain_payloads(self) -> None:
        if self._keep_runs is None:
            return
        if self._retention is None:
            raise ArchiveFailed("completed-run retention has no configured adapter")
        # Interleaved backfill pruning must not remove a legacy server copy
        # whose live inventory this adapter does not own. Reconcile's final
        # released retention pass uses the actual listed-server protection.
        alive = frozenset(
            entry.name
            for root in self._retention_roots
            for entry in RsyncArchiver(root).entries()
            if _ingestion_start(Path(entry.path)) is None
        )
        retained = self._retention.retain(self._retention_roots, self._keep_runs, apply=True, alive=alive)
        if retained.deferred is not None:
            raise ArchiveFailed(f"completed-run retention deferred; backfill paused: {retained.deferred}")

    def recover_staging(self, now: datetime) -> RecoveredIngestion:
        if not self._root.exists():
            return RecoveredIngestion()
        try:
            with _sole_copy(self._root / INGESTION_LOCK_NAME):
                return self._recover_staging(now)
        except ArchiveBusy:
            pending = sum(_stage_key(path.name) is not None for path in self._root.iterdir())
            return RecoveredIngestion(busy=("archive writer",), pending=pending)

    def _recover_staging(self, now: datetime) -> RecoveredIngestion:
        """Bounded oldest-first recovery, independent of source-worker survival.

        The final entry's existing lock protects its staging too. Incomplete
        attempts are accounted durably before discard. Only the matching
        completion record plus validated exact payload can authorize publish.
        """
        if not self._root.exists():
            return RecoveredIngestion()
        candidates = sorted(
            (path for path in self._root.iterdir() if _stage_key(path.name) is not None),
            key=lambda path: (path.lstat().st_mtime_ns, path.name),
        )
        cursor = self._root / RECOVERY_CURSOR_FILE
        if cursor.is_symlink():
            raise ArchiveFailed("ingestion recovery cursor is a symlink")
        after = _read(cursor).get("after")
        names = [path.name for path in candidates]
        if after in names:
            offset = names.index(after) + 1
            candidates = candidates[offset:] + candidates[:offset]
        published, discarded, busy, errors = [], [], [], []
        for stage in candidates[:STAGING_BATCH]:
            newly_published = False
            key = _stage_key(stage.name)
            assert key is not None
            dest = self._root / f"run-{key}"
            try:
                with _sole_copy(dest):
                    if not stage.exists():
                        continue
                    if stage.is_symlink() or not stage.is_dir():
                        raise ArchiveFailed(f"unsafe ingestion staging path: {stage}")
                    entry = _entry(stage)
                    start = _read(stage / STAGE_FILE)
                    if entry is not None and entry.copy is CopyState.COMPLETE:
                        if _read(stage / COMPLETE_FILE).get("durable_payload") is not True:
                            raise ArchiveFailed("staged completion has no durable-payload witness")
                        ingestion = _ingestion_start(stage, key=key)
                        if ingestion is None:
                            raise ArchiveFailed(f"completed staging has no exact ingestion identity: {stage}")
                        identity = ingestion["evidence"]["identity"]
                        run = stage / Path(identity[0]).name / identity[1]
                        record = manifest.read_own(str(run), identity[2])
                        if record is None or _normalized(record) != ingestion["evidence"]["record"]:
                            raise ArchiveFailed(f"completed staging record does not match its identity: {stage}")
                        missing = _validate_payload(run, record)
                        expected_missing = [f"{Path(identity[0]).name}/{record.wid}/{name}" for name in missing]
                        if _read(stage / COMPLETE_FILE).get("missing_artifacts", []) != expected_missing:
                            raise ArchiveFailed("completed staging missing-artifact evidence does not match payload")
                        if dest.exists():
                            raise ArchiveFailed(f"both staging and published ingestion exist: {dest}")
                        _sync_tree(stage)
                        os.replace(stage, dest)
                        _sync_directory(self._root)
                        preserve_ingestion_evidence(_entry_required(dest), now=now)
                        published.append(identity[2])
                        newly_published = True
                    else:
                        discarded.append(_discard_stage(stage, key, now, start, "abandoned incomplete transfer"))
            except ArchiveBusy:
                busy.append(key)
            except (ArchiveFailed, OSError, ValueError) as exc:
                errors.append(f"{stage.name}: {exc}")
            if newly_published:
                self._retain_payloads()
        if candidates:
            # A protected unknown/provisional/active prefix must not starve
            # later abandoned stages forever. Persist the bounded pass cursor.
            visited = candidates[:STAGING_BATCH][-1].name
            fsutil.write_atomically(cursor, json.dumps({"after": visited}), fsync=True)
            _sync_directory(self._root)
        pending = sum(_stage_key(path.name) is not None for path in self._root.iterdir())
        return RecoveredIngestion(tuple(published), tuple(discarded), tuple(busy), pending, tuple(errors))

    def _ingest_run(self, machine: Machine, now: datetime, row: dict, record: manifest.Manifest) -> bool:
        from cassini import lifecycle, supervisor, sync

        identity = [row["root"], record.wid, record.run_id]
        key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        dest = self._root / f"run-{key}"
        receipt_dir = self._root / ".ingested"
        receipt_dir.mkdir(exist_ok=True)
        receipt = receipt_dir / f"{key}.json"
        normalized = _normalized(record)
        # JSON normalizes tuples for comparisons against persisted receipts.
        evidence = json.loads(json.dumps({"identity": identity, "record": normalized}))
        with _sole_copy(dest):
            if receipt.exists():
                if _read(receipt).get("evidence") != evidence:
                    raise ArchiveFailed(f"completed run identity conflicts with its receipt: {record.run_id}")
                return False
            existing = _entry(dest) if dest.exists() else None
            if existing is not None and existing.copy is CopyState.COMPLETE:
                copied_run = dest / Path(row["root"]).name / record.wid
                copied_record = manifest.read_own(str(copied_run), record.run_id)
                if copied_record is None or _normalized(copied_record) != normalized:
                    raise ArchiveFailed(f"completed run identity conflicts with published entry: {record.run_id}")
                missing = _validate_payload(copied_run, copied_record)
                nonregular = _nonregular(_read(dest / COMPLETE_FILE))
            else:
                if dest.exists():
                    raise ArchiveFailed(f"unexpected incomplete published entry: {dest}")
                stage = self._root / f".ingest-{key}"
                if stage.exists():
                    _discard_stage(stage, key, now, _read(stage / STAGE_FILE), "superseded incomplete transfer")
                stage.mkdir()
                started = {
                    "evidence": evidence,
                    "source": machine.ssh_alias,
                    "pool": machine.pool or "permanent",
                    "server": machine.name,
                    "copied_at": now.isoformat(),
                    "attempt": uuid.uuid4().hex,
                }
                fsutil.write_atomically(stage / STAGE_FILE, json.dumps(started), fsync=True)
                _sync_directory(stage)
                root = stage / Path(row["root"]).name
                run = root / record.wid
                artifacts = [
                    row["name"],
                    *filter(None, [record.log_path, record.image_events_path]),
                    supervisor.supervisor_log_name(record.run_id),
                    supervisor.image_events_log_name(record.run_id),
                    lifecycle.slice_report_name(record.run_id),
                ]
                request = {
                    **_inventory_request(),
                    "roots": (row["root"],),
                    "selected": {"wid": row["wid"], "name": row["name"]},
                    "artifacts": True,
                    "files": artifacts,
                }
                with _worker_snapshot(machine.ssh_alias, request) as selected:
                    if len(selected) != 1 or any(
                        selected[0].get(field) != row[field] for field in ("root", "wid", "name", "record", "stamp")
                    ):
                        raise ArchiveFailed("worker record changed before result snapshot; retry")
                    before = selected[0]["artifacts"]
                    snapshot = selected[0]["snapshot"]
                    error = sync.rsync_pull_tree(
                        machine.ssh_alias,
                        f"{snapshot}/{Path(row['root']).name}",
                        str(root),
                        remote_sudo=True,
                        filters=(),
                        regular_only=True,
                    )
                    if error is not None:
                        raise ArchiveFailed(error)
                    after = _worker_inventory(machine.ssh_alias, request)
                    if (
                        len(after) != 1
                        or after[0].get("artifacts") != before
                        or any(
                            after[0].get(field) != row[field] for field in ("root", "wid", "name", "record", "stamp")
                        )
                    ):
                        raise ArchiveFailed(f"result inventory changed during transfer: {record.run_id}; retry")
                copied = manifest.read_own(str(run), record.run_id)
                if copied is None or _normalized(copied) != normalized:
                    raise ArchiveFailed(f"run changed during completed-run transfer: {record.run_id}; retry")
                _verify_regular(run, before["regular"])
                nonregular = before["nonregular"]
                missing = _validate_payload(run, record)
                selected = run / row["name"]
                os.replace(selected, run / manifest.MANIFEST_NAME)
                os.utime(run / manifest.MANIFEST_NAME, ns=(row["stamp"], row["stamp"]))
                generation = {
                    "format": ENTRY_FORMAT,
                    "pool": machine.pool or "permanent",
                    "server": machine.name,
                    "copied_at": now.isoformat(),
                    "missing_artifacts": [f"{root.name}/{record.wid}/{name}" for name in missing],
                    "ingestion": started,
                    "nonregular_artifacts": nonregular,
                }
                _write_atomically(stage / MARKER_FILE, generation)
                # The staged completion authorizes recovery after source loss.
                # It must not reach disk ahead of the payload it certifies.
                _sync_tree(stage)
                fsutil.write_atomically(
                    stage / COMPLETE_FILE,
                    json.dumps({**generation, "roots": [root.name], "left_out": {}, "durable_payload": True}),
                    fsync=True,
                )
                _sync_directory(stage)
                os.replace(stage, dest)
                _sync_directory(self._root)
            # A receipt is committed only after the completed entry is visible.
            fsutil.write_atomically(
                receipt,
                json.dumps(
                    {
                        "evidence": evidence,
                        "source": machine.ssh_alias,
                        "ingested_at": now.isoformat(),
                        "missing_artifacts": [f"{Path(row['root']).name}/{record.wid}/{name}" for name in missing],
                        "nonregular_artifacts": nonregular,
                    }
                ),
                fsync=True,
            )
            _sync_directory(receipt_dir)
            return True

    def entry_name(self, machine: Machine) -> str:
        """The port's one naming rule for one server's entry
        (cassini-2i57.16): what `destination` spells out, so a caller that
        needs the name -- reconcile's retention, matching a still-listed
        server's entry -- never computes the layout itself."""
        return destination(self._root, machine).name

    def _preserve_worker(self, machine: Machine, now: datetime) -> str:
        from cassini import lifecycle, supervisor, sync

        request = {
            **_inventory_request(),
            "whole": True,
            "record_pattern": manifest.displaced_name("*"),
            "patterns": [
                "test-results",
                "coverage.json",
                "htmlcov",
                manifest.MANIFEST_NAME,
                manifest.displaced_name("*"),
                supervisor.supervisor_log_name("*"),
                supervisor.SUPERVISOR_LOG_NAME,
                supervisor.image_events_log_name("*"),
                lifecycle.slice_report_name("*"),
            ],
        }
        with _worker_snapshot(machine.ssh_alias, request) as roots:
            if [row.get("root") for row in roots] != list(_run_roots()):
                raise ArchiveFailed("worker did not certify every result root")
            witness = [{"root": row["root"], "artifacts": row["artifacts"]} for row in roots]
            server = machine.server
            if server is None or not server.id or not machine.pool:
                raise ArchiveFailed("final preservation requires an exact ephemeral server")
            owner = self.entry_name(machine)
            identity = {
                "pool": machine.pool,
                "server_entry": owner,
                "id": server.id,
                "created_at": server.created_at.isoformat() if server.created_at else None,
                "inventory": witness,
            }
            key = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            dest = self._root / f"{owner}-preserved-{key}"
            if dest.is_symlink():
                raise ArchiveFailed("preservation envelope is a symlink")
            dest.mkdir(exist_ok=True)
            with _sole_copy(dest):
                started = _read(dest / MARKER_FILE)
                if started and (
                    started.get("generation") != key
                    or started.get("id") != server.id
                    or started.get("server_entry") != owner
                    or started.get("pool") != machine.pool
                    or started.get("preservation_only") is not True
                ):
                    raise ArchiveFailed("preservation envelope conflicts with its generation")
                complete = _read(dest / COMPLETE_FILE)
                if complete and (
                    complete.get("inventory") != witness
                    or complete.get("durable_payload") is not True
                    or complete.get("generation") != key
                    or complete.get("id") != server.id
                    or complete.get("server_entry") != owner
                    or complete.get("pool") != machine.pool
                    or complete.get("preservation_only") is not True
                ):
                    raise ArchiveFailed("preservation completion conflicts with its generation")
                if complete:
                    _entry_required(dest)
                copy: dict[str, object] = {
                    "format": ENTRY_FORMAT,
                    "pool": machine.pool,
                    "server": machine.name,
                    "id": server.id,
                    "server_entry": owner,
                    "generation": key,
                    "copied_at": now.isoformat(),
                    "preservation_only": True,
                }
                if not complete:
                    _write_atomically(dest / MARKER_FILE, copy)
                    _sync_directory(dest)
                try:
                    for row in roots:
                        local = dest / Path(row["root"]).name
                        if not complete:
                            local.mkdir(exist_ok=True)
                            error = sync.rsync_pull_tree(
                                machine.ssh_alias,
                                f"{row['snapshot']}/{Path(row['root']).name}",
                                str(local),
                                remote_sudo=True,
                                filters=(),
                                regular_only=True,
                            )
                            if error is not None:
                                raise ArchiveFailed(error)
                        _verify_regular(local, row["artifacts"]["regular"])
                        _validate_preserved_records(local, row)
                    after = _worker_inventory(machine.ssh_alias, request)
                    if [(row.get("root"), row.get("artifacts")) for row in after] != [
                        (row["root"], row["artifacts"]) for row in roots
                    ]:
                        raise ArchiveFailed("worker results changed during final preservation; retry")
                    if not complete:
                        _sync_tree(dest)
                        fsutil.write_atomically(
                            dest / COMPLETE_FILE,
                            json.dumps(
                                {
                                    **copy,
                                    "roots": [Path(root).name for root in _run_roots()],
                                    "left_out": {},
                                    "inventory": witness,
                                    "durable_payload": True,
                                }
                            ),
                            fsync=True,
                        )
                        (dest / FAILURE_FILE).unlink(missing_ok=True)
                        _sync_directory(dest)
                    # Even a reused COMPLETE must cross the actual durability
                    # boundary; an earlier final fsync may have failed.
                    _sync_tree(dest)
                    _sync_directory(self._root)
                except Exception as exc:
                    with contextlib.suppress(OSError):
                        _write_atomically(dest / FAILURE_FILE, {**copy, "at": now.isoformat(), "reason": str(exc)})
                    raise
            return str(dest.resolve())

    def archive(self, machine: Machine, now: datetime) -> str:
        dest = destination(self._root, machine)
        dest.mkdir(parents=True, exist_ok=True)
        with _sole_copy(dest):
            self._copy(machine, now, dest)
        return str(dest)

    def _copy(self, machine: Machine, now: datetime, dest: Path) -> None:
        """One copy into `dest`, its lock held: the start record, the run
        roots, then the failure record or, last, the completion record."""
        from cassini import sync

        server = machine.server
        # This copy's name in each record it writes: the server, and when.
        copy = {
            "pool": machine.pool,
            "server": machine.name,
            "id": server.id if server is not None else None,
            "copied_at": now.isoformat(),
        }
        _write_atomically(dest / MARKER_FILE, {**copy, "format": ENTRY_FORMAT})
        failure = dest / FAILURE_FILE
        try:
            problems = []
            left_out: dict[str, list[str]] = {}
            for remote in _run_roots():
                local = dest / os.path.basename(remote)
                # The root's pull markers first, into the entry, so it records
                # what it leaves out, with each run directory's own records,
                # which prove them. A marker pass that fails is no failed copy:
                # with fewer markers or records the copy below only leaves out
                # less, and a marker or record an earlier attempt brought is as
                # true now (a run's record of its own directories never changes).
                sync.rsync_pull_tree(machine.ssh_alias, remote, str(local), remote_sudo=True, filters=pulled_filter())
                skips = pulled_skips(local)
                left_out[local.name] = list(skips)
                # As root on the server: a run's containers write files the
                # login user cannot read, and one unreadable file fails the copy.
                error = sync.rsync_pull_tree(
                    machine.ssh_alias,
                    remote,
                    str(local),
                    remote_sudo=True,
                    filters=results_filter(skips),
                )
                if error is not None:
                    problems.append(f"{remote}: {error}")
            if problems:
                reason = "; ".join(problems)
                _write_atomically(failure, {**copy, "at": now.isoformat(timespec="seconds"), "reason": reason})
                raise ArchiveFailed(reason)
            failure.unlink(missing_ok=True)
            # Only while the start record still names this copy: something
            # outside the lock that rewrote it has its own copy in the entry,
            # and a completion record naming this one beside it would leave
            # the entry incomplete for ever. No record is written then.
            if not _names(_read(dest / MARKER_FILE), _time(copy["copied_at"])):
                raise ArchiveFailed(
                    f"another copy rewrote {dest / MARKER_FILE} while this copy ran, so this copy records no completion"
                )
            # Last, once every part landed: the one record that says this copy
            # is complete. A process that stops anywhere above leaves the start
            # record and no completion, which reads as incomplete.
            _write_atomically(dest / COMPLETE_FILE, {**copy, "roots": list(left_out), "left_out": left_out})
        except ArchiveFailed:
            raise
        except Exception as exc:
            # Any other failure after the start record, an OSError from a full
            # disk above all, records itself naming this copy before it is
            # raised: left start-only, the entry would read incomplete for ever
            # once the snapshot path deleted its server. Best effort; when even
            # this write fails, the caller still sees the first exception. A
            # BaseException (a Ctrl-C, a kill) is the copy stopping, and leaves
            # the entry incomplete, as it is.
            with contextlib.suppress(OSError):
                _write_atomically(
                    failure,
                    {**copy, "at": now.isoformat(timespec="seconds"), "reason": f"{type(exc).__name__}: {exc}"},
                )
            raise

    def last_failure(self, machine: Machine) -> str | None:
        try:
            raw = json.loads((destination(self._root, machine) / FAILURE_FILE).read_text())
        except (OSError, ValueError):
            return None
        return f"the copy at {raw.get('at')} failed: {raw.get('reason')}"

    def entries(self) -> tuple[ArchiveEntry, ...]:
        try:
            children = sorted(os.scandir(self._root), key=lambda child: child.name)
        except FileNotFoundError:
            return ()
        found = (
            _entry(Path(child.path))
            for child in children
            if not child.name.startswith(".ingest") and child.is_dir(follow_symlinks=False)
        )
        return tuple(entry for entry in found if entry is not None)

    @contextlib.contextmanager
    def locked_entries(self, *, prune_empty: bool = False) -> Iterator[tuple[ArchiveEntry, ...]]:
        """List and lock every entry for a count-retention selection.

        A caller combines these contexts across roots before inspecting runs.
        Re-read each entry after acquiring the copy/readback locks.
        """
        if prune_empty:
            # Remove historical empty own-run envelopes one lock at a time,
            # BEFORE holding the selection's descriptor set. A prior crash
            # after payload removal must not create an EMFILE bootstrap trap.
            for entry in self.entries():
                with _sole_copy(Path(entry.path), preserve_legacy_clock=True):
                    current = _entry(Path(entry.path))
                    if current is not None:
                        remove_expired_ingestion(current)
        with contextlib.ExitStack() as held:
            found = []
            for entry in self.entries():
                path = Path(entry.path)
                held.enter_context(_sole_copy(path, preserve_legacy_clock=True))
                current = _entry(path)
                if current is None:
                    raise ArchiveFailed("archive entry changed while retention acquired its lock")
                found.append(current)
            yield tuple(found)

    def remove(self, entry: ArchiveEntry) -> bool:
        path = Path(entry.path)
        if path.is_symlink():
            # Replaced by a link since it was listed: the archive never wrote
            # it, and the fallback below would change modes where it points.
            return False
        if not path.exists():
            return True
        try:
            with _sole_copy(path, preserve_legacy_clock=True):
                now = _entry(path)
                if now is None or now.copied_at != entry.copied_at:
                    return False
                try:
                    shutil.rmtree(path)
                except OSError:
                    # A copy keeps the server's modes; retention owns its entry.
                    _owner_writable(path)
                    shutil.rmtree(path)
        except (ArchiveFailed, FileNotFoundError):
            return False
        return True


def remove_artifact(path: Path) -> None:
    """Remove a validated run artifact, allowing copied read-only directories."""
    if path.is_dir():
        try:
            shutil.rmtree(path)
        except PermissionError:
            _owner_writable(path)
            shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


# What an entry from before the marker holds: the run roots, and the record
# of a failed copy. A directory holding anything else is not the archive's.
def _entry_names() -> frozenset[str]:
    return frozenset(
        {*(os.path.basename(root) for root in _run_roots()), FAILURE_FILE, MARKER_FILE, COMPLETE_FILE, LOCK_FILE}
    )


def _worker_inventory(host: str, request: dict) -> list[dict]:
    from cassini.fleet import controller

    done = controller.read_completed_inventory(host, request, timeout_s=300)
    if done.returncode:
        raise ArchiveFailed(f"result inventory on {host} failed: {done.stderr.strip()[-1000:]}")
    rows = json.loads(done.stdout)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ArchiveFailed("worker inventory is not a list of objects")
    return rows


def _inventory_request() -> dict:
    return {
        "roots": _run_roots(),
        "manifest": manifest.MANIFEST_NAME,
        "prefix": manifest.MANIFEST_DISPLACED_PREFIX,
        "suffix": manifest.MANIFEST_DISPLACED_SUFFIX,
    }


def completed_runs(host: str) -> list[dict]:
    return _worker_inventory(host, _inventory_request())


@contextlib.contextmanager
def _worker_snapshot(host: str, request: dict) -> Iterator[list[dict]]:
    token = uuid.uuid4().hex
    try:
        rows = _worker_inventory(host, {**request, "snapshot": token})
        for row in rows:
            path = row.get("snapshot")
            if (
                not isinstance(path, str)
                or Path(path).name != f"cassini-results-{token}"
                or str(Path(path).parent) not in {"/var/tmp", "/private/var/tmp"}
            ):
                raise ArchiveFailed("worker did not return this attempt's private snapshot")
        yield rows
    finally:
        _worker_inventory(host, {"release": token})


def _verify_regular(run: Path, expected: list[dict]) -> None:
    actual = {}
    for path in run.rglob("*"):
        info = path.lstat()
        if stat.S_ISREG(info.st_mode):
            with path.open("rb") as handle:
                digest = hashlib.sha256()
                while block := handle.read(1024 * 1024):
                    digest.update(block)
                actual[str(path.relative_to(run))] = (info.st_size, digest.hexdigest())
        elif not stat.S_ISDIR(info.st_mode):
            raise ArchiveFailed("nonregular entry in private result payload")
    wanted = {item["path"]: (item["size"], item["sha256"]) for item in expected}
    if actual != wanted:
        raise ArchiveFailed("regular result payload does not match the worker inventory")


def _nonregular(complete: dict) -> list[dict]:
    items = complete.get("nonregular_artifacts", [])
    if not isinstance(items, list) or not all(
        isinstance(item, dict)
        and isinstance(item.get("path"), str)
        and item.get("kind") in {"symlink", "socket", "fifo", "device"}
        for item in items
    ):
        raise ArchiveFailed("invalid nonregular artifact accounting")
    return items


def _validate_preserved_records(local: Path, row: dict) -> None:
    """Identity refusal is bound to the exact bytes being acknowledged."""

    from cassini import sync

    def recognized(name: str) -> bool:
        return name == manifest.MANIFEST_NAME or (
            name.endswith(".json") and sync.PER_RUN_NAME_RE.fullmatch(name) is not None
        )

    for item in row["artifacts"]["nonregular"]:
        path = Path(item["path"])
        if len(path.parts) == 2 and recognized(path.name):
            raise ArchiveFailed("invalid completed-run identity: manifest is not a regular file")
    try:
        for directory in local.iterdir():
            if not directory.is_dir():
                continue
            for path in directory.iterdir():
                if recognized(path.name):
                    _validated_record(
                        {
                            "root": row["root"],
                            "wid": directory.name,
                            "name": path.name,
                            "record": json.loads(path.read_text()),
                            "stamp": path.stat().st_mtime_ns,
                        }
                    )
    except (ValueError, KeyError, TypeError) as exc:
        raise ArchiveFailed(f"invalid completed-run identity in preserved payload: {exc}") from exc


def _validated_record(row: dict) -> manifest.Manifest:
    record = manifest.from_inventory_dict(row["record"])
    if (
        record is None
        or row["root"] not in _run_roots()
        or record.wid != row["wid"]
        or row["name"] not in {manifest.MANIFEST_NAME, manifest.displaced_name(record.run_id)}
        or type(row["stamp"]) is not int
    ):
        raise ValueError("invalid completed-run identity")
    return record


def _normalized(record: manifest.Manifest) -> dict:
    return json.loads(json.dumps(asdict(replace(record, displaced_by=None, displaced_at=None))))


def _stage_key(name: str) -> str | None:
    key = name.removeprefix(".ingest-")
    return key if name.startswith(".ingest-") and len(key) == 64 and all(c in "0123456789abcdef" for c in key) else None


def _entry_required(path: Path) -> ArchiveEntry:
    entry = _entry(path)
    if entry is None or entry.copy is not CopyState.COMPLETE:
        raise ArchiveFailed(f"ingestion has no completed publication: {path}")
    return entry


def _ingestion_start(path: Path, *, key: str | None = None) -> dict | None:
    """Recognize only this store's exact per-run envelopes, never server metadata."""
    if key is None:
        if not path.name.startswith("run-"):
            return None
        key = path.name.removeprefix("run-")
    marker = _read(path / MARKER_FILE)
    start = marker.get("ingestion")
    if not isinstance(start, dict):
        return None
    return _validate_started(start, key, path)


def _validate_started(start: dict, key: str, path: Path) -> dict:
    try:
        evidence = start["evidence"]
        identity = evidence["identity"]
        record = manifest.from_inventory_dict(evidence["record"])
        if (
            not isinstance(identity, list)
            or len(identity) != 3
            or identity[0] not in _run_roots()
            or record is None
            or record.finalized is False
            or identity[1:] != [record.wid, record.run_id]
            or not isinstance(start["source"], str)
            or hashlib.sha256(json.dumps(identity).encode()).hexdigest() != key
        ):
            raise ValueError("identity mismatch")
    except (ValueError, KeyError, TypeError) as exc:
        raise ArchiveFailed(f"invalid ingestion evidence in {path}: {exc}") from exc
    return start


def preserve_ingestion_evidence(entry: ArchiveEntry, *, now: datetime | None = None) -> None:
    """Under the caller's entry lock, commit its receipt before payload expiry."""
    path = Path(entry.path)
    start = _ingestion_start(path)
    if start is None:
        return
    _entry_required(path)
    receipts = path.parent / ".ingested"
    if receipts.is_symlink():
        raise ArchiveFailed("ingestion receipts directory is a symlink")
    receipts.mkdir(exist_ok=True)
    receipt = receipts / f"{path.name.split('-', 1)[1]}.json"
    complete = _read(path / COMPLETE_FILE)
    missing = complete.get("missing_artifacts", [])
    if not isinstance(missing, list) or not all(isinstance(name, str) for name in missing):
        raise ArchiveFailed("invalid missing-artifact evidence")
    if receipt.exists():
        if _read(receipt).get("evidence") != start["evidence"]:
            raise ArchiveFailed("ingestion receipt conflicts with its publication")
        return
    fsutil.write_atomically(
        receipt,
        json.dumps(
            {
                "evidence": start["evidence"],
                "source": start["source"],
                "ingested_at": (now or entry.copied_at).isoformat(),
                "missing_artifacts": missing,
                "nonregular_artifacts": _nonregular(complete),
            }
        ),
        fsync=True,
    )
    _sync_directory(receipts)


def remove_expired_ingestion(entry: ArchiveEntry) -> bool:
    """Remove an empty own-run envelope under retention's existing entry lock.

    Receipts remain outside the envelope. Unknown/provisional payloads, active
    readers and legacy server metadata never authorize this cleanup.
    """
    path = Path(entry.path)
    if path.is_symlink() or _ingestion_start(path) is None:
        return False
    allowed = {MARKER_FILE, COMPLETE_FILE, FAILURE_FILE, LOCK_FILE, STAGE_FILE}
    for root in _run_roots():
        parent = path / Path(root).name
        allowed.add(parent.name)
        if parent.is_symlink() or (parent.exists() and any(parent.iterdir())):
            return False
    if any(child.name not in allowed for child in path.iterdir()):
        return False
    preserve_ingestion_evidence(entry)
    _owner_writable(path)
    shutil.rmtree(path)
    _sync_directory(path.parent)
    return True


def _discard_stage(stage: Path, key: str, now: datetime, start: dict, reason: str) -> str:
    if stage.is_symlink() or not stage.is_dir():
        raise ArchiveFailed(f"unsafe ingestion staging path: {stage}")
    _validate_started(start, key, stage)
    accounts = stage.parent / ".ingestion-failures"
    if accounts.is_symlink():
        raise ArchiveFailed("ingestion failure accounting directory is a symlink")
    accounts.mkdir(exist_ok=True)
    target = accounts / f"{key}.json"
    previous = _read(target)
    attempt = start.get("attempt", f"unmarked-{stage.stat().st_ino}")
    size = sum(path.lstat().st_size for path in stage.rglob("*") if stat.S_ISREG(path.lstat().st_mode))
    repeated = previous.get("attempt") == attempt
    record = {
        "attempt": attempt,
        "reason": reason,
        "source": start.get("source"),
        "evidence": start.get("evidence"),
        "accounted_at": now.isoformat(),
        "attempts": previous.get("attempts", 0) + (0 if repeated else 1),
        "abandoned_bytes": previous.get("abandoned_bytes", 0) + (0 if repeated else size),
    }
    fsutil.write_atomically(target, json.dumps(record), fsync=True)
    _sync_directory(accounts)
    _owner_writable(stage)
    shutil.rmtree(stage)
    _sync_directory(stage.parent)
    fsutil.write_atomically(target, json.dumps({**record, "discarded_at": now.isoformat()}), fsync=True)
    _sync_directory(accounts)
    evidence = start.get("evidence", {})
    identity = evidence.get("identity", []) if isinstance(evidence, dict) else []
    return identity[2] if isinstance(identity, list) and len(identity) == 3 else key


def _validate_payload(run: Path, record: manifest.Manifest) -> tuple[str, ...]:
    from cassini import labels, lifecycle, supervisor

    directories = [run / "test-results" / name for name in record.results_dirs]
    files = [run / name for name in (record.log_path, record.image_events_path) if name is not None]
    report = run / lifecycle.slice_report_name(record.run_id)
    missing: tuple[str, ...] = ()
    # The producer finalizes failed/provisioning slices even when pytest never
    # produced XML. A successful verdict or a positive executed count instead
    # witnesses that the report existed: its loss must not certify a full copy.
    if report.exists() or (
        record.kind == labels.Kind.TEST.value and (record.exit_code == 0 or (record.executed or 0) > 0)
    ):
        files.append(report)
    elif record.kind == labels.Kind.TEST.value:
        missing = (report.name,)
    for name in (supervisor.supervisor_log_name(record.run_id), supervisor.image_events_log_name(record.run_id)):
        path = run / name
        if path.exists():
            files.append(path)
    if any(not path.exists() for path in (*directories, *files)):
        raise ArchiveFailed(f"completed run {record.run_id} is missing declared artifacts")
    if any(not path.is_dir() for path in directories) or any(not path.is_file() for path in files):
        raise ArchiveFailed(f"completed run {record.run_id} has an invalid artifact type")
    for path in (run, *run.rglob("*")):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ArchiveFailed(f"completed run {record.run_id} contains an unsafe artifact")
    return missing


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _sync_tree(path: Path) -> None:
    """The receipt must never become durable before the payload it certifies."""
    directories = [path]
    for child in path.rglob("*"):
        if child.is_dir():
            directories.append(child)
        else:
            fd = os.open(child, os.O_RDONLY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    for directory in sorted(directories, key=lambda value: len(value.parts), reverse=True):
        _sync_directory(directory)


def _entry(path: Path) -> ArchiveEntry | None:
    """The archive entry at `path`, or None when the archive did not write
    it."""
    start = _read(path / MARKER_FILE)
    marked = _marker(start)
    if marked is not None:
        pool, copied_at = marked
        copy = _copy_state(path, copied_at) if "format" in start else CopyState.LEGACY
        owner = start.get("server_entry")
        if owner is not None and (not isinstance(owner, str) or Path(owner).name != owner):
            raise ArchiveFailed("invalid preservation server identity")
        return ArchiveEntry(path.name, str(path), pool, copied_at, copy, server_entry=owner)
    names = set(os.listdir(path))
    if not names or not names <= _entry_names():
        return None
    changed = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    return ArchiveEntry(path.name, str(path), None, changed, CopyState.LEGACY)


def _marker(start: dict) -> tuple[str, datetime] | None:
    """The pool and copy time an entry's start record holds; None without a
    readable one."""
    try:
        pool, copied_at = start["pool"], _time(start["copied_at"])
    except (ValueError, TypeError, KeyError):
        return None
    if not isinstance(pool, str) or not pool:
        return None
    return pool, copied_at


def _copy_state(path: Path, copied_at: datetime) -> CopyState:
    """How the copy an entry's start record names ended, by the records that
    name it (cassini-2i57.26): its completion record, else its failure
    record, else neither. A record that names another copy, an earlier one
    above all, says nothing about this one."""
    if _names(_read(path / COMPLETE_FILE), copied_at):
        return CopyState.COMPLETE
    if _names(_read(path / FAILURE_FILE), copied_at):
        return CopyState.FAILED
    return CopyState.INCOMPLETE


def _names(record: dict, copied_at: datetime) -> bool:
    """Whether `record` names the copy made at `copied_at`."""
    try:
        return _time(record["copied_at"]) == copied_at
    except (ValueError, TypeError, KeyError):
        return False


def _read(path: Path) -> dict:
    """The JSON object in `path`; empty when it is missing or is not one."""
    try:
        raw = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def _time(raw: object) -> datetime:
    """A record's ISO 8601 time, in UTC when it names no zone."""
    if not isinstance(raw, str):
        raise TypeError(f"not a time: {raw!r}")
    when = datetime.fromisoformat(raw)
    return when if when.tzinfo is not None else when.replace(tzinfo=timezone.utc)


@contextlib.contextmanager
def _sole_copy(dest: Path, *, preserve_legacy_clock: bool = False) -> Iterator[None]:
    """Hold `dest`'s copy lock for the whole of one copy, or refuse at once.

    A manual `cassini fleet kill` and the cron reconcile can copy one server
    at the same time (reconcile.archive_retention). Two copies writing one
    entry name different copies in its start and completion records, and the
    entry then reads incomplete for ever (the review of efee8c1). So a second
    copy raises ArchiveFailed before it writes anything; its caller keeps the
    server, as for any copy that did not complete, and the next reconcile
    copies again. It refuses rather than waits: the operator's kill gets its
    answer and the reason at once, and no reconcile is held up, without a
    deadline, behind a copy that may run for many minutes. The kernel drops
    the lock when its holder's process ends, however it ends, so none goes
    stale.
    """
    # A sibling survives rmtree(dest). Never unlink it: another process may
    # already hold this inode even after the entry itself has disappeared.
    locks = [dest.parent / f"{LOCK_FILE}-{dest.name}"]
    if dest.is_dir():
        # A previous-version writer may still own the internal lock during
        # an upgrade. Readers, writers and retention honor both versions.
        locks.append(dest / LOCK_FILE)
    with contextlib.ExitStack() as held:
        for lock in locks:
            # Adding synchronization metadata must not restart an unmarked
            # entry's retention clock. Establish the legacy lock atomically,
            # take it, then restore only our own directory metadata change.
            previous = dest.stat() if preserve_legacy_clock and lock.parent == dest else None
            created = False
            if previous is not None:
                try:
                    fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                    created = True
                except FileExistsError:
                    fd = os.open(lock, os.O_RDWR | os.O_NOFOLLOW)
            else:
                fd = os.open(lock, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            held.callback(os.close, fd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ArchiveBusy(
                    f"another copy of this server into {dest} is running; this copy did not start"
                ) from None
            if created and previous is not None:
                current = dest.stat()
                if (current.st_dev, current.st_ino) != (previous.st_dev, previous.st_ino):
                    raise ArchiveFailed("archive entry changed while its legacy lock was established")
                os.utime(dest, ns=(previous.st_atime_ns, previous.st_mtime_ns))
        yield


def _write_atomically(path: Path, record: dict[str, object]) -> None:
    """Write `record` so a reader sees the old record or the new, whole:
    fsutil.write_atomically, the one atomic write in the package
    (cassini-2i57.18; this was its own copy of the dance until then)."""
    fsutil.write_atomically(path, json.dumps(record))


def _owner_writable(path: Path) -> None:
    """Give the owner every permission on each directory under `path`."""
    os.chmod(path, stat.S_IMODE(path.lstat().st_mode) | stat.S_IRWXU)
    for child in path.iterdir():
        if child.is_dir() and not child.is_symlink():
            _owner_writable(child)
