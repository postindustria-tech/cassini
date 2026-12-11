"""Keep the newest N completed run identities across local result archives.

All entry locks are held across enumeration and removal, using the same stable
and legacy locks as copy/readback. A busy entry defers the entire operation:
otherwise an unseen newer run could make the global selection incorrect.
Only files attributed by validated manifests are removed; unknown/provisional
records and shared result directories are protected. Journal evidence remains.
"""

from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass
from pathlib import Path

from cassini import lifecycle, manifest, model
from cassini.fleet import archive
from cassini.fleet.ports import ArchiveFailed, CopyState
from cassini.fleet.ports import RetainedRuns as Retained


class LocalRetention:
    def retain(self, roots: tuple[Path, ...], keep: int, *, apply: bool, alive: frozenset[str]) -> Retained:
        return retain(roots, keep, apply=apply, alive=alive)


@dataclass(frozen=True)
class _Record:
    path: Path
    record: manifest.Manifest
    stamp: int
    protected: bool


def _plain(path: Path) -> bool:
    return not path.is_symlink() and path.is_file()


def retain(roots: tuple[Path, ...], keep: int, *, apply: bool, alive: frozenset[str] = frozenset()) -> Retained:
    """Plan/apply one global selection, including duplicates only once.

    The source manifest's preserved mtime orders historical completions. Explicit
    displacement links break same-time ties in favor of the replacing run. A run
    copied more than once uses its earliest timestamp, never a later recopy time.
    """
    if keep < 1:
        raise ValueError("keep must be positive")
    from cassini import sync

    with contextlib.ExitStack() as held:
        entries = []
        try:
            for root in sorted(set(roots)):
                for entry in held.enter_context(archive.RsyncArchiver(root).locked_entries(prune_empty=apply)):
                    # Preserve the archive's existing compatibility contract:
                    # legacy entries predate completion markers. Only their
                    # own finalized run manifests can authorize removal.
                    if entry.copy not in {CopyState.COMPLETE, CopyState.LEGACY}:
                        return Retained(deferred=f"archive {entry.name} has no completed copy")
                    entries.append(entry)
        except (ArchiveFailed, FileNotFoundError) as exc:
            return Retained(deferred=f"archive copy/read in progress: {exc}")
        records = []
        protected_dirs: set[Path] = set()
        for entry in entries:
            for remote in (model.RUN_ROOT, model.SLICE_ROOT):
                parent = Path(entry.path) / Path(remote).name
                if parent.is_symlink():
                    return Retained(deferred="archive run root is a symlink")
                if not parent.exists():
                    continue
                for workdir in parent.iterdir():
                    if workdir.is_symlink() or not workdir.is_dir():
                        continue
                    for path in workdir.iterdir():
                        current = path.name == manifest.MANIFEST_NAME
                        if not current and (
                            path.suffix != ".json" or sync.PER_RUN_NAME_RE.fullmatch(path.name) is None
                        ):
                            continue
                        if not _plain(path):
                            return Retained(deferred="archive manifest is not a regular file")
                        record = manifest.from_dict(json.loads(path.read_text()))
                        if not current and (record is None or path.name != manifest.displaced_name(record.run_id)):
                            continue
                        if record is None or record.wid != workdir.name:
                            return Retained(deferred=f"invalid manifest in {entry.name}/{workdir.name}")
                        if any(not _safe(name) for name in (record.run_id, *record.results_dirs)) or any(
                            name is not None and not _safe(name) for name in (record.log_path, record.image_events_path)
                        ):
                            return Retained(deferred="unsafe path in an archived manifest")
                        if record.finalized is False:
                            protected_dirs.add(workdir)
                            continue
                        records.append(
                            _Record(
                                path,
                                record,
                                path.stat().st_mtime_ns,
                                (entry.name in alive or entry.server_entry in alive),
                            )
                        )
        stamps: dict[str, int] = {}
        for item in records:
            key = item.record.run_id
            stamps[key] = min(stamps.get(key, item.stamp), item.stamp)
        # A displaced record was rewritten when its replacement finished, so
        # its mtime can tie or exceed the replacement's. Restore that ordering.
        for _ in range(len(stamps)):
            changed = False
            for item in records:
                old, new = item.record.run_id, item.record.displaced_by
                if new in stamps and stamps[old] >= stamps[new]:
                    stamps[old] = stamps[new] - 1
                    changed = True
            if not changed:
                break
        else:
            if stamps:
                return Retained(deferred="cyclic run displacement records")
        newest = tuple(sorted(stamps, key=lambda key: (stamps[key], key), reverse=True)[:keep])
        wanted = set(newest)
        for base in {item.path.parent for item in records}:
            known = {item.record.run_id for item in records if item.path.parent == base}
            if _unfinished(base, known):
                protected_dirs.add(base)
        expired = [item for item in records if item.record.run_id not in wanted and not item.protected]
        preserved = [item for item in records if item not in expired]
        protected_paths = set()
        for item in preserved:
            protected_paths.update(_artifacts(item))
        removed = set()
        # Compute and validate every removal before touching anything. Recheck
        # path components: archive contents came from a workload machine.
        paths = set()
        for item in expired:
            if item.path.parent in protected_dirs:
                continue
            removed.add(item.record.run_id)
            for path in _artifacts(item) | {item.path}:
                if path in protected_paths:
                    continue
                if any(part.is_symlink() for part in (path, *path.parents)):
                    return Retained(deferred="symlink in an expired run's artifact path")
                paths.add(path)
        empty_workdirs = set()
        for base in {item.path.parent for item in expired} - protected_dirs:
            if all(item in expired for item in records if item.path.parent == base):
                # Once every run of this worktree copy has expired, remove
                # shared coverage and historical reports lacking ownership
                # fields too. A pending/unknown run-start marker protects it.
                empty_workdirs.add(base)
        if apply:
            # A crash can publish a complete immutable entry before its
            # receipt. Preserve that durable identity evidence before any
            # payload/manifest removal, under the same held entry locks.
            for entry in entries:
                archive.preserve_ingestion_evidence(entry)
            record_paths = {item.path for item in expired}
            payloads = paths - record_paths
            for base in empty_workdirs:
                payloads.update(path for path in base.iterdir() if path not in record_paths)
            # Keep the authorizing manifests until every payload is gone,
            # including shared/legacy children of a fully expired worktree.
            # A failed recursive removal can then be retried on the next tick.
            for path in sorted(payloads, key=lambda p: (-len(p.parts), str(p))):
                if path.is_symlink():
                    path.unlink(missing_ok=True)
                else:
                    archive.remove_artifact(path)
            for path in sorted(paths & record_paths):
                archive.remove_artifact(path)
            for base in sorted(empty_workdirs):
                base.rmdir()
            for entry in entries:
                archive.remove_expired_ingestion(entry)
        return Retained(newest, tuple(sorted(removed)))


def _artifacts(item: _Record) -> set[Path]:
    record, base = item.record, item.path.parent
    names = [record.log_path, record.image_events_path]
    found = {base / name for name in names if name is not None}
    found.update(base / "test-results" / name for name in record.results_dirs)
    # Slice report names are also run-scoped, unlike shared coverage files.
    found.add(base / lifecycle.slice_report_name(record.run_id))
    return found


def _safe(value: str) -> bool:
    return bool(value) and value not in {".", ".."} and Path(value).name == value


def _unfinished(base: Path, known: set[str]) -> bool:
    """Use a start marker only as identity evidence, never as a manifest."""
    started = Path(manifest.run_started_path_for(str(base)))
    if not started.exists():
        return False
    marker = None if started.is_symlink() else manifest.run_started_from_dict(json.loads(started.read_text()))
    return marker is None or marker.wid != base.name or marker.run_id not in known
