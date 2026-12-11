"""What source this build is, so a deployed copy cannot silently differ.

Lived in supervisor.py, which lifecycle.py then had to import — and the accepted
design for cassini-llw needs supervisor.py to import lifecycle.py, which would
close a cycle. It was never the supervisor's fact anyway: it describes THE
PACKAGE, and both the image build and the reaper's log line want it.

Moved rather than duplicated. A second copy of "what version am I" is the exact
disease this value exists to detect.

## Why there is a LIST here, and why it is tagged

This module used to hash `cassini/*.py` and nothing else, while three deploy
paths shipped considerably more:

    Dockerfile.supervisor:55   COPY pyproject.toml README.md ./
    Dockerfile.supervisor:56   COPY cassini ./cassini      (incl. profiles/*.toml)
    sync.py:113-126            rsync of the WHOLE repo root, incl. bin/

Both gates skip when the hash matches, so a fix living in
`cassini/profiles/salesagent.toml`, `Dockerfile.supervisor` or
`bin/salesagent-remote-run` landed in git and stopped there — the hash cannot
disagree about a file it does not hash, so "in sync" and "blind" looked identical
from the laptop. Three sets that must agree were written in three languages in
three files with nothing able to compare them.

## Why TWO hashes and not one

The two gates ask different questions at very different costs:

    lifecycle.py  _assert_image_matches_source   REBUILDS on mismatch, refuses
                                                  to start only if that rebuild
                                                  itself fails
    sync.py       push_box_copy                  re-runs an rsync

The image carries only pyproject.toml, README.md and cassini/. If ONE widened
hash fed both, editing `bin/sa-top` would block every run until a full supervisor
image rebuild — the same "the gate costs too much, disable it" pressure that this
whole area exists to remove, relocated from tests to shell scripts.

So the list is tagged by CONSUMER and two hashes are derived from it. Adding a
file is one edit in one place; which gate notices is a property of the tag.
"""

from __future__ import annotations

import hashlib
import pathlib

# The box-side consumer of ~/cassini, recorded verbatim because it lives on the
# box and in no other tracked file. Without it, "what the box can execute" is an
# assertion about a machine rather than a fact about this repository — and an
# unfalsifiable principle drifts exactly the way the three sets did.
#
#     */15 * * * * /home/sacirunner/.local/bin/cassini reap >> ~/cassini-reap.log 2>&1
#
# That entrypoint is an EDITABLE install pointing at ~/cassini/cassini, so the
# rsync does refresh what cron runs. Its virtualenv is a separate artefact that
# nothing reinstalls — tracked as cassini-qay.14, not solved here.
#
# PROSE, not `BOX_CRON = "..."`. It was a module-level constant with zero readers
# sitting two lines under a comment already quoting it verbatim — the record was
# always the comment, and the assignment was a second copy that no code could
# ever disagree with because no code read it (cassini-qay.22).

IMAGE = "image"
BOX = "box"

# ONE ordered list. Each entry is (glob relative to the repo root, consumers).
#
# `image`: shipped by Dockerfile.supervisor's COPY set, so a change means the
#          image is stale and a run must not start against it.
# `box`:   shipped by push_box_copy's rsync, so a change means the box's copy is
#          stale and should be pushed. Cheap; never blocks a run.
DEPLOYED: tuple[tuple[str, frozenset[str]], ...] = (
    ("cassini/*.py", frozenset({IMAGE, BOX})),
    # cassini-9rx5: the fleet subpackage ships in the same image and box copy.
    # A separate entry because `*.py` above does not descend into it.
    ("cassini/fleet/*.py", frozenset({IMAGE, BOX})),
    # cassini-9rx5.11: the cloud-init template fleet/service.py renders for
    # every new server. Package data, so it ships wherever the package does.
    ("cassini/fleet/*.yaml", frozenset({IMAGE, BOX})),
    # cassini-2i57.17: the bake's builder step, package data beside it, which
    # fleet/bake.py renders into every builder's cloud-init.
    ("cassini/fleet/*.sh", frozenset({IMAGE, BOX})),
    ("cassini/profiles/*.toml", frozenset({IMAGE, BOX})),
    ("pyproject.toml", frozenset({IMAGE, BOX})),
    # BOX only, and the reason is worth stating: the image does NOT use the
    # lockfile. Dockerfile.supervisor runs `pip install --no-cache-dir .`, which
    # resolves from pyproject.toml alone, so uv.lock cannot make the image stale
    # and tagging it {IMAGE} would make the label describe content the image does
    # not contain. It is still BOX, because `uv lock --upgrade` changes it
    # without touching pyproject.toml and it defines the venv the box's cron runs
    # in (cassini-qay.14).
    ("uv.lock", frozenset({BOX})),
    # BOTH, and the reasoning here was wrong once. Dockerfile.supervisor is not
    # COPYd INTO the image, so a first pass tagged it BOX-only on the grounds
    # that "it is not in the image". That asked the wrong question. It is not IN
    # the image; it DEFINES the image, and a change to it makes the built image
    # stale by definition.
    #
    # Tagged BOX-only, editing it moved source_fingerprint and not
    # image_fingerprint — so adding a binary to the image would have pushed the
    # Dockerfile to the box and left the image itself untouched. The change would
    # have reached git, reached the box, and never reached the thing it changes.
    # That is this module's own defect, one level up.
    #
    # There is no blocking cost: _assert_image_matches_source REBUILDS on
    # mismatch and only refuses if the rebuild fails. Its docstring rejects
    # "narrowing what the fingerprint covers, which trades a real guarantee for
    # convenience" — which is precisely what the BOX-only tag did.
    ("Dockerfile.supervisor", frozenset({IMAGE, BOX})),
    # BOX only, and correctly so: bin/* reaches the box and is executable there,
    # but nothing about it changes what the image contains.
    #
    # cassini-em7h: BOX-only also means "only ever hashed by a process that has
    # a bin/ to hash". A non-editable (`uv tool install`, no `--editable`)
    # wheel install's `__file__` resolves into site-packages/, which never
    # contains bin/ at all -- packaging never puts it there, no matter what
    # this tuple claims. Nothing here can make bin/* exist where it structurally
    # cannot; `missing_for()` below exists so a caller can at least tell the
    # two apart ("unchanged" vs "this install cannot possibly ship it") instead
    # of both looking like an identical, silently-narrower hash.
    ("bin/*", frozenset({BOX})),
)

# Reaches the box but cannot change how it behaves. This list is ALLOWED TO GROW
# — adding documentation is not a defect — but every entry carries a reason, and
# the guard fails on an entry without one. "May only shrink" was the wrong
# ratchet: it would have been violated the first time anyone added a doc.
DECLARED_NON_EXECUTABLE = {
    "README.md": "prose; shipped by the Dockerfile COPY but read by nothing that runs",
    "LICENSE": "license text; distributed as legal metadata, never executed",
    "NOTICE": "copyright notices; distributed as legal metadata, never executed",
}


def _root() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parent.parent


def covered_paths(consumer: str | None = None, *, root: pathlib.Path | str | None = None) -> tuple[str, ...]:
    """Repo-relative paths this fingerprint covers, sorted.

    Exists so a guard can compare SETS rather than re-deriving a glob. Its
    absence is a large part of why the three definitions drifted apart: nothing
    in the tree could state what any of them contained, so nothing could notice
    they disagreed.

    `root`, cassini-98u1: optional override of `_root()`'s own `__file__`-derived
    guess, for the two callers (`push_box_copy()`, `_assert_image_matches_source()`)
    that resolve a real checkout themselves (`srccache.resolved_source_root()`)
    rather than trust however THIS process happens to be installed. Every other
    caller (this process's own about-banner, the test suite's own probes of
    `_root()`) is unaffected — `root=None` is the same `_root()` this always did.
    """
    r = pathlib.Path(root) if root is not None else _root()
    found: set[str] = set()
    for pattern, consumers in DEPLOYED:
        if consumer is not None and consumer not in consumers:
            continue
        for path in r.glob(pattern):
            if path.is_file():
                found.add(path.relative_to(r).as_posix())
    return tuple(sorted(found))


def missing_for(consumer: str | None = None) -> tuple[str, ...]:
    """DEPLOYED patterns tagged for `consumer` that matched NOTHING at `_root()`.

    `covered_paths()` silently drops a pattern that matches no file, which is
    correct for what it does — `_hash()` cannot hash a file that is not
    there — but it makes two very different situations look identical from
    the outside: "this consumer's set never included that file" and "this
    root cannot possibly have that file at all". A genuine checkout never
    triggers the second case (every DEPLOYED pattern matches something real
    there; see `test_the_fingerprint_covers_nothing_that_is_not_actually_there`'s
    converse in tests/test_deploy_fingerprint.py). A WHEEL install
    (`uv tool install` without `--editable`) does: its `__file__` resolves
    into site-packages/, which never contains `bin/*`, `pyproject.toml` or
    `uv.lock` (cassini-068q, cassini-em7h) — so `source_fingerprint()` there
    silently narrows to whatever subset of DEPLOYED the wheel happens to
    carry, and nothing could previously tell a caller that had happened.

    Not root-overridable like its siblings: its only caller (main.py's about-
    banner) is answering "what can THIS process see", the same question
    `_root()`'s default already answers — see source_fingerprint()'s own note.

    Returns the raw glob PATTERNS (not resolved paths — nothing matched, so
    there is no path to report) so a caller can name exactly what it cannot
    vouch for. Empty on a real checkout; non-empty is the tell that whatever
    `source_fingerprint()`/`image_fingerprint()` just returned does not cover
    everything DEPLOYED claims for `consumer`.
    """
    root = _root()
    missing: list[str] = []
    for pattern, consumers in DEPLOYED:
        if consumer is not None and consumer not in consumers:
            continue
        if not any(path.is_file() for path in root.glob(pattern)):
            missing.append(pattern)
    return tuple(missing)


def _hash(paths: tuple[str, ...], *, root: pathlib.Path | str | None = None) -> str:
    r = pathlib.Path(root) if root is not None else _root()
    h = hashlib.sha256()
    for rel in paths:
        h.update(rel.encode())
        h.update((r / rel).read_bytes())
    return h.hexdigest()[:16]


def image_fingerprint(*, root: pathlib.Path | str | None = None) -> str:
    """What the supervisor IMAGE contains — the value stamped on it as a label.

    `start_run` compares this against the running image and, on a mismatch,
    rebuilds the image to match rather than refusing to start -- it only
    refuses if that rebuild itself fails. A rebuild-then-refuse-on-failure
    still catches the danger this exists for: a container running old code
    comes up, behaves subtly differently, and produces a confident wrong
    answer.

    Deliberately NARROWER than source_fingerprint(): a file that is not in the
    image cannot make the image stale, and treating it as if it did would block
    runs for an edit that could never affect them.

    `root`: see covered_paths()'s own docstring (cassini-98u1).
    """
    return _hash(covered_paths(IMAGE, root=root), root=root)


def source_fingerprint(*, root: pathlib.Path | str | None = None) -> str:
    """Everything a deploy path puts where the box can execute it.

    Feeds push_box_copy, whose remedy is an rsync — cheap, and safe to trigger
    more often than strictly needed. Hashing content rather than mtimes keeps it
    stable across checkouts and machines, which matters because the copies are
    per-machine and drift independently.

    `root`: see covered_paths()'s own docstring (cassini-98u1). Left at its
    default (None) here means "this process's own `_root()`" — correct for
    main.py's about-banner, which is answering "what am I", not "what should
    the box become".

    Silently narrower than its own claim when `_root()` is not a real checkout
    (a wheel install, cassini-em7h) — `missing_for()` names exactly which
    DEPLOYED patterns this call could not find, for a caller that needs to
    know whether to trust the result rather than merely display it.
    """
    return _hash(covered_paths(root=root), root=root)
