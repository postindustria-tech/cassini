"""Bounded controller readback and strict local unpacking of one run snapshot."""

from __future__ import annotations

import base64
import binascii
import io
import json
import shutil
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from cassini.fleet import controller
from cassini.fleet.ports import ArchiveFailed


def request(
    *,
    wid: str,
    run_id: str,
    marker: str,
    complete: str,
    lock: str,
    manifest_name: str,
    displaced_name: str,
    roots: dict[str, str],
    artifacts: list[str],
) -> dict:
    """The snapshot protocol's identity and artifact names, separate from pull markers."""
    return {
        "wid": wid,
        "run_id": run_id,
        "marker": marker,
        "complete": complete,
        "lock": lock,
        "manifest": manifest_name,
        "displaced": displaced_name,
        "roots": roots,
        "artifacts": artifacts,
    }


def unpack(payload: str, destination: Path) -> None:
    """Materialize regular files/directories only, never archive links or paths outside it."""
    try:
        raw = base64.b64decode(payload, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ArchiveFailed("controller returned an invalid archive payload") from exc
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        for member in tar:
            name = PurePosixPath(member.name)
            if name.is_absolute() or ".." in name.parts or not name.parts or not (member.isdir() or member.isfile()):
                raise ArchiveFailed("controller archive contains an unsafe path or file type")
            target = destination.joinpath(*name.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    raise ArchiveFailed("controller archive omitted a regular file's data")
                with source, target.open("wb") as output:
                    shutil.copyfileobj(source, output)


@contextmanager
def retrieve(host: str, request: dict) -> Iterator[tuple[Path, str, str] | None]:
    """Read one exact controller archive; its lock covers creation of the snapshot.

    The deployed controller need not have this version of cassini installed:
    send the standalone reader's source, and discover its fleet config there.
    Local materialization survives release of the controller's archive lock.
    """
    done = controller.read_archive(host, request, timeout_s=300.0)
    if done.returncode != 0:
        raise ArchiveFailed(f"controller archive reader exited {done.returncode}: {done.stderr.strip()[-1000:]}")
    try:
        response = json.loads(done.stdout)
        if not isinstance(response, dict) or response.get("version") != 1:
            raise ValueError("unsupported snapshot envelope")
        found = response.get("found")
        if found is False:
            run_root, source = "", ""
        elif found is not True or not isinstance(response.get("payload"), str):
            raise ValueError("missing snapshot payload")
        else:
            run_root, source = response["run_root"], response["source"]
            if run_root not in request["roots"].values() or not isinstance(source, str):
                raise ValueError("unexpected archived run location")
    except (ValueError, KeyError, TypeError) as exc:
        raise ArchiveFailed(f"controller returned an invalid archive response: {exc}") from exc
    if found is False:
        yield None
        return
    with tempfile.TemporaryDirectory(prefix="cassini-controller-archive-") as temporary:
        path = Path(temporary)
        try:
            unpack(response["payload"], path)
        except (OSError, tarfile.TarError) as exc:
            raise ArchiveFailed(f"controller archive could not be materialized: {exc}") from exc
        yield path, run_root, source
