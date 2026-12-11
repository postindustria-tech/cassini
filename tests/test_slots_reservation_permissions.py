"""Admission must distinguish a missing reservation from one it cannot read."""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

from cassini import slots

NOW = 1_800_000_000.0

# Execute the complete box script in a real subprocess. A root test runner
# drops to nobody before any admission/read, since mode 000 cannot stop root.
_READER = """
import fcntl, json, os, pwd, sys, types
source = sys.stdin.read()
entry, base, count, unreadable = sys.argv[1:]
if os.geteuid() == 0:
    nobody = pwd.getpwnam('nobody')
    os.setgroups([])
    os.setgid(nobody.pw_gid)
    os.setuid(nobody.pw_uid)
assert os.geteuid() != 0, 'permission proof requires an unprivileged reader'
path = os.path.join(base, '.slots', 'sa-reservation-0')
try:
    with open(path):
        raise AssertionError('reservation unexpectedly readable')
except PermissionError:
    assert unreadable == 'True'
    state = 'PermissionError'
except FileNotFoundError:
    assert unreadable == 'False'
    state = 'FileNotFoundError'
print(json.dumps({'euid': os.geteuid(), 'read': state}), file=sys.stderr)
def assert_unlocked():
    for index in range(int(count)):
        with open(os.path.join(base, '.slots', f'sa-slot-{index}')) as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
module = types.ModuleType('__main__' if entry == 'take' else 'box_slots')
sys.modules[module.__name__] = module
sys.argv = ['-', 'take', base, 'new-run', count, '1', '--now', '1800000000']
try:
    exec(compile(source, 'cassini/slots.py', 'exec'), module.__dict__)
except SystemExit:
    assert_unlocked()
    raise
try:
    with module.acquire(base, count=int(count), limit=1, wait=False,
                        reservation='new-run', now=lambda: 1800000000) as index:
        print(json.dumps({'acquired': index}))
except module.SlotsBusy as exc:
    assert_unlocked()
    print(json.dumps({'refused': str(exc)}))
    sys.exit(module.BUSY_EXIT)
"""


def _read_as_unprivileged(entry: str, box: Path, count: int, *, unreadable: bool):
    done = subprocess.run(
        [sys.executable, "-c", _READER, entry, str(box), str(count), str(unreadable)],
        input=Path(slots.__file__).read_text(),
        capture_output=True,
        text=True,
        timeout=30,
    )
    proof = json.loads(done.stderr)
    assert proof["euid"] != 0, proof
    assert proof["read"] == ("PermissionError" if unreadable else "FileNotFoundError"), proof
    return done, json.loads(done.stdout)


@pytest.mark.parametrize("entry", ["take", "acquire"])
@pytest.mark.parametrize("count", [1, 2])
def test_unreadable_reservation_refuses_admission_and_counts_against_limit(entry, count):
    # A direct temporary directory remains traversable after dropping root;
    # pytest's own ancestor directories may be mode 700 and owned by root.
    with tempfile.TemporaryDirectory(prefix="cassini-c26m-") as directory:
        box = Path(directory)
        box.chmod(0o755)
        slots.provision(directory, count=count)
        original = slots.reserve(directory, "other-run", count=count, limit=1, now=NOW)
        reservation = Path(slots.reservation_path(directory, original.slot))
        content = reservation.read_bytes()
        reservation.chmod(0o000)
        try:
            done, answer = _read_as_unprivileged(entry, box, count, unreadable=True)
            assert done.returncode == slots.BUSY_EXIT, (done, answer)
            assert "cannot read reservation" in answer["refused"], answer
            assert str(reservation) in answer["refused"], answer
        finally:
            reservation.chmod(0o666)
        assert reservation.read_bytes() == content, "admission replaced another run's reservation"


@pytest.mark.parametrize("entry", ["take", "acquire"])
def test_missing_reservation_still_admits_an_unprivileged_reader(entry):
    with tempfile.TemporaryDirectory(prefix="cassini-c26m-") as directory:
        box = Path(directory)
        box.chmod(0o755)
        slots.provision(directory, count=1)
        done, answer = _read_as_unprivileged(entry, box, 1, unreadable=False)
        assert done.returncode == 0, (done, answer)
        if entry == "take":
            assert answer["reserved"]["slot"] == 0, answer
            assert answer["reserved"]["run_id"] == "new-run", answer
        else:
            assert answer == {"acquired": 0}, answer
