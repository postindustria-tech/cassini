"""Private, short-lived read-side provider listings shared by local launchers.

This store coalesces metadata requests, not machine observations. Live probes
and atomic slot admission still run for every look. Provider mutations and
their safety rereads bypass it. Mutations invalidate it before their SDK call,
under the same kernel lock as readers; no fallible cache write follows an
acknowledged mutation.
An expired or failed listing is never returned as an empty or fresh inventory.
SQLite's transaction holds the refresh across processes, and rolls it back if
the owner dies. The cache is disposable; no credential is stored in it.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from dataclasses import fields
from datetime import datetime
from pathlib import Path

from cassini import fsutil
from cassini.fleet.domain import CloudServer, FleetValue, Pool, Provider, Selector
from cassini.fleet.phases import Reported
from cassini.fleet.ports import CloudReader, ProviderError, ProviderRateLimited

LISTING_TTL_S = 30.0
_LOCK_TIMEOUT_S = 5.0
_MAX_BYTES = 8 * 1024 * 1024


def scope(*parts: str) -> str:
    """An opaque private key; input may include a credential, output is never logged."""
    return hashlib.sha256(json.dumps(parts).encode()).hexdigest()


def _encode(servers: list[CloudServer]) -> str:
    rows = []
    for server in servers:
        row = dict(server.__dict__)
        row.update(created_at=server.created_at.isoformat(), reported=server.reported.value)
        row.update(labels=dict(server.labels), billing_dimensions=dict(server.billing_dimensions))
        rows.append(row)
    payload = json.dumps(rows, allow_nan=False)
    if len(payload.encode()) > _MAX_BYTES:
        raise ProviderError("provider inventory exceeds the bounded listing cache")
    return payload


def _decode(payload: str) -> list[CloudServer]:
    if len(payload.encode()) > _MAX_BYTES:
        raise ValueError("oversized cached inventory")
    rows = json.loads(payload)
    if not isinstance(rows, list):
        raise ValueError("invalid cached inventory")
    result = []
    names = {field.name for field in fields(CloudServer)}
    for row in rows:
        if not isinstance(row, dict) or set(row) != names:
            raise ValueError("invalid cached server fields")
        for field in ("id", "name", "server_type", "location", "status", "created_at", "reported"):
            if not isinstance(row[field], str):
                raise ValueError("invalid cached server identity")
        for field in ("labels", "billing_dimensions"):
            if not isinstance(row[field], dict) or not all(
                isinstance(k, str) and isinstance(v, str) for k, v in row[field].items()
            ):
                raise ValueError("invalid cached server labels")
        for descriptor in fields(CloudServer):
            if descriptor.type in (bool, "bool") and not isinstance(row[descriptor.name], bool):
                raise ValueError("invalid cached server witness")
        for field in ("ipv4", "provider_read_error"):
            if row[field] is not None and not isinstance(row[field], str):
                raise ValueError("invalid cached server text")
        price = row["hourly_price_eur"]
        if price is not None and (
            isinstance(price, bool) or not isinstance(price, (int, float)) or not math.isfinite(price) or price < 0
        ):
            raise ValueError("invalid cached price")
        row["created_at"] = datetime.fromisoformat(row["created_at"])
        if row["created_at"].tzinfo is None:
            raise ValueError("naive cached generation")
        row["reported"] = Reported(row["reported"])
        result.append(CloudServer(**row))
    return result


class ListingStore:
    def __init__(self, directory: Path | None = None, *, clock: Callable[[], float] = time.time) -> None:
        self.directory = directory if directory is not None else fsutil.cache_dir("fleet-listings")
        self.clock = clock

    def _private_directory(self) -> Path:
        directory = self.directory
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
            raise ProviderError("provider listing cache directory must be private and owned by this user")
        return directory

    @contextmanager
    def exclusive(self, key: str) -> Iterator[None]:
        """Kernel-owned per-scope coordination; process death releases it."""
        path = self._private_directory() / f"{scope(key)}.lock"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ProviderError("provider inventory coordination needs a private regular file")
            deadline = time.monotonic() + _LOCK_TIMEOUT_S
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise ProviderError(
                            "provider inventory is being refreshed or changed; capacity is unknown"
                        ) from None
                    time.sleep(0.01)
            yield
        finally:
            os.close(fd)

    @contextmanager
    def transaction(self, key: str) -> Iterator[sqlite3.Connection]:
        directory = self._private_directory()
        path = directory / f"{scope(key)}.sqlite3"
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o600:
                raise ProviderError("provider listing cache must be a private regular file")
        finally:
            os.close(fd)
        try:
            with closing(sqlite3.connect(path, timeout=_LOCK_TIMEOUT_S)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS listings "
                    "(scope TEXT PRIMARY KEY, refreshed REAL, payload TEXT, blocked_until REAL)"
                )
                yield db
        except sqlite3.Error:
            raise ProviderError(
                "provider inventory refresh is unavailable or already in progress; capacity is unknown"
            ) from None

    def read(self, key: str, load: Callable[[], list[CloudServer]]) -> list[CloudServer]:
        with self.exclusive(key):
            return self._read_locked(key, load)

    def _read_locked(self, key: str, load: Callable[[], list[CloudServer]]) -> list[CloudServer]:
        error: ProviderRateLimited | None = None
        result: list[CloudServer] = []
        with self.transaction(key) as db:
            now = self.clock()
            row = db.execute("SELECT refreshed,payload,blocked_until FROM listings WHERE scope=?", (key,)).fetchone()
            if row is not None:
                refreshed, payload, blocked = row
                if isinstance(blocked, (int, float)) and 0 < blocked - now <= ProviderRateLimited.COOLDOWN_S:
                    raise ProviderRateLimited()
                if (
                    isinstance(refreshed, (int, float))
                    and 0 <= now - refreshed < LISTING_TTL_S
                    and isinstance(payload, str)
                ):
                    try:
                        return _decode(payload)
                    except (ValueError, TypeError, KeyError, OverflowError):
                        pass  # Disposable malformed state must be refreshed, never interpreted as an empty fleet.
            try:
                result = load()
            except ProviderRateLimited as exc:
                error = exc
                db.execute(
                    "INSERT OR REPLACE INTO listings VALUES (?,?,NULL,?)",
                    (key, self.clock(), self.clock() + exc.COOLDOWN_S),
                )
            else:
                db.execute("INSERT OR REPLACE INTO listings VALUES (?,?,?,NULL)", (key, now, _encode(result)))
        if error is not None:
            raise error
        return result

    def invalidate(self, key: str) -> None:
        with self.transaction(key) as db:
            # Preserve the provider's cooldown even when a caller changes a resource.
            db.execute("UPDATE listings SET payload=NULL, refreshed=NULL WHERE scope=?", (key,))

    @contextmanager
    def changing(self, key: str) -> Iterator[None]:
        # Every cache reader uses the same kernel lock. Clear the old record
        # before the SDK operation; no fallible cache write follows its success.
        with self.exclusive(key):
            self.invalidate(key)
            yield


class ReadSideListings:
    """Composition of the shared store with this command's lazy providers."""

    def __init__(
        self,
        pools: tuple[Pool, ...],
        providers: Callable[[Pool], CloudReader],
        scope_for: Callable[[Pool], str],
        *,
        store: ListingStore | None = None,
    ) -> None:
        self.pools, self.providers, self.scope_for = pools, providers, scope_for
        self.store = store if store is not None else ListingStore()

    def read(self, pool: Pool) -> list[CloudServer]:
        if pool.provider is not Provider.HETZNER:
            return self.providers(pool).list_servers(Selector.of(FleetValue.EPHEMERAL, pool.name))
        return self.store.read(
            self.scope_for(pool),
            lambda: self.providers(pool).list_servers(Selector.of(FleetValue.EPHEMERAL, pool.name)),
        )

    def invalidate(self, pool: Pool | None = None) -> None:
        for item in (pool,) if pool is not None else self.pools:
            if item.provider is Provider.HETZNER:
                self.store.invalidate(self.scope_for(item))

    @contextmanager
    def stamping(self, pool: Pool) -> Iterator[None]:
        """One pool's merge/write sequence; never a source of provider facts."""
        if pool.provider is not Provider.HETZNER:
            yield
            return
        with self.store.transaction("stamps:" + self.scope_for(pool)):
            yield

    @contextmanager
    def mutating(self, pool: Pool) -> Iterator[None]:
        if pool.provider is not Provider.HETZNER:
            yield
            return
        with self.store.changing(self.scope_for(pool)):
            yield


class Cooldown:
    """One token/endpoint's shared refusal; contains no provider response text."""

    def __init__(self, key: str, *, store: ListingStore | None = None) -> None:
        self.key = "rate-limit:" + key
        self.store = store if store is not None else ListingStore()

    def check(self) -> None:
        with self.store.transaction(self.key) as db:
            row = db.execute("SELECT blocked_until FROM listings WHERE scope=?", (self.key,)).fetchone()
            if (
                row is not None
                and row[0] is not None
                and 0 < row[0] - self.store.clock() <= ProviderRateLimited.COOLDOWN_S
            ):
                raise ProviderRateLimited()

    def limited(self) -> None:
        with self.store.transaction(self.key) as db:
            now = self.store.clock()
            db.execute(
                "INSERT OR REPLACE INTO listings VALUES (?,?,NULL,?)",
                (self.key, now, now + ProviderRateLimited.COOLDOWN_S),
            )
