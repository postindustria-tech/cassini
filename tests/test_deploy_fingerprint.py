"""If a file can reach the box, changing it must change the fingerprint.

`source_fingerprint()` decides two skips:

    lifecycle.py:797  _assert_image_matches_source -> equal? do not rebuild
    sync.py:107       push_box_copy                -> equal? do not push

It used to hash `cassini/*.py` and nothing else. Three deploy paths ship more:

    Dockerfile.supervisor:55   COPY pyproject.toml README.md ./
    Dockerfile.supervisor:56   COPY cassini ./cassini      (incl. profiles/*.toml)
    sync.py:113-126            rsync of the WHOLE repo root, incl. bin/

So a fix living in `cassini/profiles/salesagent.toml`, `Dockerfile.supervisor` or
`bin/salesagent-remote-run` lands in git, leaves the hash untouched, and both
gates conclude the box is already current. The change never arrives, and nothing
anywhere reports that it did not.

The failure mode is silence, which is why it needs a test rather than care: the
hash agreeing is indistinguishable from the deploy being current, exactly as an
empty reap is indistinguishable from a failed one (cassini-qay.9).

## The two gates are not one gate

    lifecycle.py  _assert_image_matches_source   REBUILDS on mismatch, refuses
                                                  to start only if that rebuild
                                                  itself fails
    sync.py       push_box_copy                  re-runs an rsync

`bin/` reaches the box but does not change what the image contains, so a single
widened hash would block every run behind a full image rebuild for a shell-script
edit — the same "this gate costs too much, turn it off" pressure the fingerprint
exists to remove, relocated.

`Dockerfile.supervisor` is the exception and was tagged wrongly at first: it is
not IN the image, it DEFINES the image, so a change to it makes the built image
stale by definition. Tagged BOX-only it pushed to the box and never rebuilt,
which is this file's own subject one level up. Content must be COPYd in; the
recipe is never copied and decides what is.
"""

from __future__ import annotations

import pathlib
import subprocess

import pytest

from cassini import fingerprint
from cassini.sync import _BOX_COPY_EXCLUDES

ROOT = pathlib.Path(__file__).resolve().parent.parent

# What push_box_copy refuses to send. IMPORTED, not restated — the first draft of
# this file copied the tuple out of sync.py, which is the very disease this bug
# is about: a second place holding a fact that must agree with the first, and
# nothing able to notice when they stop agreeing. Caught by this fix's own sweep.
NOT_SHIPPED = tuple(_BOX_COPY_EXCLUDES)

# Anything reaching the box that is NOT covered must be declared, with a reason.
# Imported rather than restated: a second copy of this list is the disease.
#
# NOTE this list may GROW. "May only shrink" was the wrong ratchet and would have
# been violated the first time anyone added a doc — adding documentation is not a
# defect. The ratchet is that no path may be added without a reason string.


def _tracked() -> list[str]:
    out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True)
    return [line for line in out.stdout.splitlines() if line.strip()]


def _on_disk() -> list[str]:
    """What push_box_copy would actually send — the WORKING TREE, not the index.

    rsync copies a directory, so an UNTRACKED file reaches the box while
    `git ls-files` cannot see it. A guard that reads only the index is blind in
    exactly the direction that matters: a new module someone has not committed
    yet is running on the box and is not in any hash.
    """
    found: list[str] = []
    for path in ROOT.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(ROOT)
        # rsync's `--exclude __pycache__` matches that NAME AT ANY DEPTH, not just
        # at the root. Filtering by prefix instead reported every nested
        # cassini/__pycache__/*.pyc as shipped-but-unhashed — this guard's first
        # run caught that in itself.
        if any(part.rstrip("/") in {p.rstrip("/") for p in NOT_SHIPPED} for part in rel.parts):
            continue
        found.append(rel.as_posix())
    return found


# Classified by CONSUMER, not by prefix. A path must be covered iff a process the
# deploy STARTS reads it — the supervisor entrypoint, the */15 reaper cron (quoted
# verbatim at the top of fingerprint.py), or a bin/ shim. Defining it by negation, as an earlier
# version did, made every doc and dotfile a required entry and forced the
# allowlist to grow from 2 to ~12 on its own first run.
EXECUTED_ON_THE_BOX = ("cassini/", "bin/", "Dockerfile.supervisor", "pyproject.toml", "uv.lock")


def _shipped_and_executable(path: str) -> bool:
    """Does a deploy path put this where something the box RUNS will read it?"""
    if any(path.startswith(prefix) for prefix in NOT_SHIPPED):
        return False
    # tests/ ride along in the rsync but the box never runs them from ~/cassini;
    # the tested tree is the mirrored worktree, a different path entirely.
    if path.startswith("tests/"):
        return False
    return any(path == p or path.startswith(p) for p in EXECUTED_ON_THE_BOX)


def test_every_file_the_deploy_ships_is_covered_by_the_fingerprint() -> None:
    """The ratchet. Fails by NAMING the file, so the fix is obvious.

    FAILS TODAY for cassini/profiles/salesagent.toml, Dockerfile.supervisor,
    bin/*, pyproject.toml and docs/* — everything the rsync carries that is not
    a cassini/*.py.
    """
    covered = set(fingerprint.covered_paths())
    declared = fingerprint.DECLARED_NON_EXECUTABLE
    # The WORKING TREE as well as the index — rsync copies a directory, so an
    # untracked file reaches the box while `git ls-files` cannot see it.
    on_disk = set(_on_disk()) | set(_tracked())
    missing = sorted(p for p in on_disk if _shipped_and_executable(p) and p not in covered and p not in declared)
    assert not missing, (
        "these files reach the box but changing them does not change the fingerprint, "
        "so neither the image rebuild nor the box push will fire:\n  " + "\n  ".join(missing)
    )


def test_the_fingerprint_covers_nothing_that_is_not_actually_there() -> None:
    """The other direction. A hash over a path that does not exist is a lie.

    One-directional guards rot. If a glob stops matching — a directory renamed,
    a file moved — the hash quietly narrows and both gates start agreeing more
    often, which is indistinguishable from a healthy deploy.
    """
    absent = sorted(p for p in fingerprint.covered_paths() if not (ROOT / p).is_file())
    assert not absent, f"the fingerprint claims to cover paths that do not exist: {absent}"


def _redirect_root_to_tmp_copy(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> pathlib.Path:
    """Copy every fingerprinted file into `tmp_path` and point `_root()` there.

    `fingerprint._root()` hardcodes the real repository root with no way to
    accept an arbitrary path, so a test that needs to mutate a shipped file to
    probe fingerprinting builds its own copy of every file `covered_paths()`
    finds and monkeypatches `_root()` to point at it for the test's duration.
    Every probe write below then lands in a copy the test owns exclusively —
    never in the real, shipped file (`cassini/profiles/salesagent.toml`,
    `Dockerfile.supervisor`, or a `bin/` script). A prior version
    wrote+restored the real file in place, which could leave it modified on
    disk if interrupted or racing another -n auto worker also computing a
    fingerprint over the real tree (cassini-mrim, same defect class fixed for
    test_supervisor.py by cassini-fg8z).

    Returns `tmp_path`, which callers should build their target path under.
    """
    real_root = fingerprint._root()
    for rel in fingerprint.covered_paths():
        src = real_root / rel
        dst = tmp_path / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(src.read_bytes())
    monkeypatch.setattr(fingerprint, "_root", lambda: tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    "shipped",
    ["cassini/profiles/salesagent.toml", "Dockerfile.supervisor", "bin/salesagent-remote-run"],
)
def test_editing_a_shipped_file_moves_the_fingerprint(
    shipped: str, tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The acceptance, stated as behaviour rather than as coverage.

    Each of these is where a fix for cassini-qay.11/.12/.13 actually lives. If
    the hash does not move, that fix reaches git and stops.

    Probes a tmp_path copy via `_redirect_root_to_tmp_copy` — see its
    docstring — rather than the real, shipped file.
    """
    if not (ROOT / shipped).exists():
        pytest.skip(f"{shipped} does not exist in this checkout")

    tmp_root = _redirect_root_to_tmp_copy(tmp_path, monkeypatch)
    target = tmp_root / shipped

    before = fingerprint.source_fingerprint()
    original = target.read_bytes()
    target.write_bytes(original + b"\n# fingerprint probe\n")
    after = fingerprint.source_fingerprint()

    assert after != before, (
        f"editing {shipped} left the fingerprint at {before} — the deploy gates will conclude the "
        f"box is already current and neither rebuild nor push will happen"
    )


def test_the_fingerprint_ignores_what_never_reaches_the_box() -> None:
    """The other half: it must not churn on things the box never sees.

    A fingerprint that changes when a test file changes would rebuild the
    supervisor image on every test edit, and the cost of that is what makes
    people reach for a skip.
    """
    covered = set(fingerprint.covered_paths())
    leaked = sorted(p for p in covered if p.startswith("tests/") or p.startswith(".beads/"))
    assert not leaked, f"the fingerprint covers files the box never runs: {leaked}"


def test_the_image_gate_and_the_box_gate_are_genuinely_separate(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A box-only file moves the push hash and NOT the image label.

    The core of the refined design. If this collapses, editing bin/sa-top starts
    blocking runs behind a supervisor rebuild — a cost with no benefit, since
    that file is not in the image and cannot make it stale.

    Probes a tmp_path copy via `_redirect_root_to_tmp_copy` — see its
    docstring — rather than the real, shipped `bin/sa-top`.
    """
    if not (ROOT / "bin" / "sa-top").exists():
        pytest.skip("bin/sa-top not in this checkout")

    tmp_root = _redirect_root_to_tmp_copy(tmp_path, monkeypatch)
    target = tmp_root / "bin" / "sa-top"

    image_before, source_before = fingerprint.image_fingerprint(), fingerprint.source_fingerprint()
    original = target.read_bytes()
    target.write_bytes(original + b"\n# probe\n")
    image_after, source_after = fingerprint.image_fingerprint(), fingerprint.source_fingerprint()

    assert source_after != source_before, "editing bin/sa-top did not trigger a box push"
    assert image_after == image_before, (
        "editing bin/sa-top moved the IMAGE label, so it will block every run behind a full "
        "supervisor rebuild for a file that is not in the image"
    )


def test_an_image_file_moves_both(tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The converse: what IS in the image makes the image stale, and ships too.

    Probes a tmp_path copy via `_redirect_root_to_tmp_copy` — see its
    docstring — rather than the real, shipped salesagent profile.
    """
    if not (ROOT / "cassini" / "profiles" / "salesagent.toml").exists():
        pytest.skip("no salesagent profile in this checkout")

    tmp_root = _redirect_root_to_tmp_copy(tmp_path, monkeypatch)
    target = tmp_root / "cassini" / "profiles" / "salesagent.toml"

    image_before, source_before = fingerprint.image_fingerprint(), fingerprint.source_fingerprint()
    original = target.read_bytes()
    target.write_bytes(original + b"\n# probe\n")
    assert fingerprint.image_fingerprint() != image_before, "a profile change did not make the image stale"
    assert fingerprint.source_fingerprint() != source_before, "a profile change did not trigger a push"


def test_the_dockerfile_copies_everything_the_image_hash_claims() -> None:
    """The image subset must actually be IN the image.

    Prefix-aware on purpose: `COPY cassini ./cassini` is a directory, not a file
    list, so set equality would fail on every file under it.
    """
    dockerfile = (ROOT / "Dockerfile.supervisor").read_text().splitlines()
    copied: list[str] = []
    for line in dockerfile:
        if line.startswith("COPY ") and "--from=" not in line:
            copied.extend(line.split()[1:-1])  # sources, dropping the destination

    # The Dockerfile is exempt, and the exemption is the point rather than a
    # convenience. Everything else in the image hash is CONTENT: it must be COPYd
    # in, or the label describes something the image does not contain. The
    # Dockerfile is the RECIPE — never copied into the image, and it decides what
    # the image IS, so a change to it makes the built image stale by definition.
    #
    # This assertion previously had no exemption, and the tag it therefore forced
    # (BOX-only) meant editing the Dockerfile pushed it to the box and never
    # rebuilt the image. Both the tag and this test asked "is it IN the image?"
    # when the question is "does it DETERMINE the image?".
    recipe = {"Dockerfile.supervisor"}
    uncopied = [
        path
        for path in fingerprint.covered_paths(fingerprint.IMAGE)
        if path not in recipe and not any(path == c or path.startswith(c.rstrip("/") + "/") for c in copied)
    ]
    assert not uncopied, (
        "the image fingerprint covers files Dockerfile.supervisor does not COPY, so the label "
        f"describes content the image does not contain: {uncopied}"
    )


def test_missing_for_is_empty_on_a_real_checkout() -> None:
    """The converse of `test_the_fingerprint_covers_nothing_that_is_not_actually_there`.

    A genuine checkout (this repo) has every file DEPLOYED names, for every
    consumer. If `missing_for()` ever reported something here, either DEPLOYED
    names a path this checkout does not actually have, or a real deploy path
    just silently narrowed for everyone -- not only a wheel install.
    """
    assert fingerprint.missing_for() == ()
    assert fingerprint.missing_for(fingerprint.IMAGE) == ()
    assert fingerprint.missing_for(fingerprint.BOX) == ()


def test_missing_for_names_the_gap_a_wheel_install_cannot_fill(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cassini-em7h. A wheel install's `_root()` is site-packages/, not a
    checkout: only the `cassini/` package itself (and its packaged data) ever
    lands there -- never `bin/`, `pyproject.toml`, or `uv.lock` (cassini-068q
    documents the same shape for `NotASourceCheckout`).

    Before `missing_for()`, that shape produced a `source_fingerprint()` that
    looked exactly like a real checkout's -- a plain hex string -- with no way
    for a caller to tell it was computed over a strictly smaller set of files.
    """
    fake_root = tmp_path / "fake-wheel-site-packages"
    fake_cassini_pkg = fake_root / "cassini"
    fake_cassini_pkg.mkdir(parents=True)
    (fake_cassini_pkg / "fingerprint.py").write_text("# stand-in for the packaged module\n")
    monkeypatch.setattr(fingerprint, "_root", lambda: fake_root)

    missing = fingerprint.missing_for(fingerprint.BOX)
    assert "bin/*" in missing, "a wheel install's missing bin/ must be named, not silently dropped"
    assert "pyproject.toml" in missing
    assert "uv.lock" in missing
    # cassini/*.py DID match (the stand-in module above), so it must not be
    # reported as missing -- `missing_for()` only names patterns with ZERO
    # matches, not every pattern that could in principle grow more files.
    assert "cassini/*.py" not in missing


def test_reap_flags_an_incomplete_fingerprint_instead_of_hiding_it(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], no_daemon: None
) -> None:
    """The one artefact a human actually reads (cassini-03k.23) must say so
    when it cannot back up its own claim, rather than print a hash that looks
    exactly as trustworthy as a real checkout's.

    `no_daemon`: main.reap() ends with a compose-project listing through the
    docker CLI, which reached worker-vm over ssh from here (cassini-2i57.33).
    """
    from cassini import main

    fake_root = tmp_path / "fake-wheel-site-packages"
    fake_cassini_pkg = fake_root / "cassini"
    fake_cassini_pkg.mkdir(parents=True)
    (fake_cassini_pkg / "fingerprint.py").write_text("# stand-in\n")
    monkeypatch.setattr(fingerprint, "_root", lambda: fake_root)
    monkeypatch.setattr(main.reap_mod, "reap_expired", lambda *a, **kw: [])

    main.reap()

    out = capsys.readouterr().err
    assert "incomplete" in out, f"an incomplete fingerprint reached the log silently: {out!r}"
    assert "bin/*" in out, f"the log named the hash but not what it could not cover: {out!r}"


def test_every_declared_non_executable_path_carries_a_reason() -> None:
    """The ratchet on the escape hatch.

    This list is ALLOWED to grow — adding a doc is not a defect. What is refused
    is growing it silently: an entry without a reason is someone deciding a file
    is harmless without saying why.
    """
    unexplained = sorted(p for p, why in fingerprint.DECLARED_NON_EXECUTABLE.items() if not (why or "").strip())
    assert not unexplained, f"declared non-executable without a reason: {unexplained}"
