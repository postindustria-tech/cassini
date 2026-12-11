"""No test opens a file in the owner's home (cassini-9rx5.26, cassini-9rx5.27).

A fleet create reads the pool's Tailscale auth key file, its token file, and
the `.pub` beside its identity_file, and renders them into the server's
cloud-init, which the fake provider records in the world file.
tests/test_fleet_pools.py once named `token_file = "~/.config/cassini/hcloud-token"`:
on the owner's machine the real fleet token would have been read. A test
names placeholders in its own directory instead (tests/fleet_keys.py).

The guard was a text match on two setting names. It missed identity_file,
Path.home(), expanduser, and f-string paths, so it is now enforced where
every form ends up: tests/conftest.py's `_no_reads_of_the_owners_home`
refuses any open of a path under the real home, outside this checkout and
the Python it runs on, and fails the test that tried, even when the code
under test catches the refusal.

Each test below runs a small pytest session in a child process with that
fixture, whose tests each open a path under the real home in one of the
missed forms. The paths name a directory that does not exist, so a guard
that let one through would read and write nothing.

cassini's own cache (~/.cache/cassini) is no exception (cassini-l52p). It
holds where each run launched, which decides the machine a real `cassini
status`, `logs` or `kill` reads under a fleet, so a test writing it could
send the developer's next command to a machine of the test's invention.
Each test gets a cache of its own instead, and the last test below proves a
launch record one test writes is gone for the next and never reaches the
cache the suite started with.
"""

from __future__ import annotations

import os
import pwd
import subprocess
import sys
import uuid
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests import fleet_keys

ROOT = Path(__file__).resolve().parents[1]
# The owner's home by the password database: what HOME names in a test may
# be anything.
_REAL_HOME = Path(pwd.getpwuid(os.getuid()).pw_dir)

_CONFTEST = """\
from tests.conftest import _no_reads_of_the_owners_home  # noqa: F401
"""

# Every form tests/conftest.py's guard must refuse, each swallowing what it
# raises, as code under test that catches OSError or Exception would.
_REFUSED = """\
import os
from pathlib import Path

from cassini.fleet import service
from cassini.fleet.domain import Pool, Provider

PROBE = {probe!r}


def test_identity_file_under_home(tmp_path):
    pool = Pool(
        name="burst",
        max_servers=1,
        runs_per_server=1,
        server_types=("cpx62",),
        locations=("hel1",),
        image="ubuntu-24.04",
        provider=Provider.HETZNER,
        tailscale_authkey_file={authkey!r},
        token_file={token!r},
        identity_file="~/" + PROBE + "/fleet-key",
    )
    try:
        service.user_data(pool, "burst-1")
    except Exception:
        pass


def test_path_home():
    try:
        (Path.home() / PROBE / "key").read_text()
    except Exception:
        pass


def test_expanduser():
    try:
        open(os.path.expanduser("~/" + PROBE + "/key"))
    except Exception:
        pass


def test_fstring_home():
    try:
        open(f"{{os.environ['HOME']}}/{{PROBE}}/key")
    except Exception:
        pass


def test_os_open():
    try:
        os.open(str(Path.home() / PROBE / "key"), os.O_RDONLY)
    except Exception:
        pass


def test_a_write():
    try:
        (Path.home() / PROBE / "cassini-fleet.conf").write_text("Host x\\n")
    except Exception:
        pass


def test_a_write_to_cassinis_own_cache():
    try:
        (Path.home() / ".cache" / "cassini" / PROBE / "last-launch-host").write_text("fleet-x\\n")
    except Exception:
        pass
"""

_ALLOWED = """\
import importlib
from importlib import resources


def test_its_own_directory(tmp_path):
    (tmp_path / "key").write_text("placeholder\\n")
    assert (tmp_path / "key").read_text() == "placeholder\\n"


def test_this_checkout_and_its_python():
    assert resources.files("cassini.fleet").joinpath("cloud-init.yaml").read_text()
    importlib.import_module("wave")
"""


# Two tests in file order: the first records a launch through the writer
# and reader `cassini run` and `cassini status` use, the second looks for it.
_LAUNCHES = """\
from cassini import launchstamp

WID = {wid!r}


def test_a_run_records_where_it_launched():
    launchstamp.record(WID, "fleet-probe-1", run_id="run-1", full_run=True)
    assert launchstamp.last_host(WID) == "fleet-probe-1"
    assert [p.host for p in launchstamp.full_runs(WID)] == ["fleet-probe-1"]


def test_the_next_test_finds_no_record():
    assert launchstamp.last_host(WID) is None
    assert launchstamp.full_runs(WID) == []
"""


def _session(
    tmp_path: Path, tests: str, *, conftest: str = _CONFTEST, env: dict[str, str] | None = None
) -> dict[str, str]:
    """Each test's outcome in a child pytest session with the guard:
    "passed", or the failure or error message."""
    session = tmp_path / "session"
    session.mkdir()
    (session / "conftest.py").write_text(conftest)
    (session / "pytest.ini").write_text("[pytest]\n")
    (session / "test_probe.py").write_text(tests)
    report = tmp_path / "report.xml"
    env = {**(os.environ if env is None else env), "PYTHONPATH": str(ROOT)}
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "-c",
            str(session / "pytest.ini"),
            "--rootdir",
            str(session),
            f"--junitxml={report}",
            str(session),
        ],
        cwd=session,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    assert report.exists(), done.stdout + done.stderr
    outcomes: dict[str, str] = {}
    for case in ET.parse(report).getroot().iter("testcase"):
        bad = [child for child in case if child.tag in ("failure", "error")]
        outcomes[case.get("name", "")] = (
            "passed" if not bad else " ".join((b.get("message") or "") + (b.text or "") for b in bad)
        )
    return outcomes


@pytest.fixture
def probe() -> str:
    return f".cassini-home-guard-probe-{uuid.uuid4().hex}"


def test_every_form_of_a_path_under_the_home_fails_its_test(tmp_path, probe):
    keys = fleet_keys.write_placeholders(tmp_path)
    tests = _REFUSED.format(probe=probe, authkey=str(keys / "authkey"), token=str(keys / "hcloud-token"))

    outcomes = _session(tmp_path, tests)

    expected = {
        "test_identity_file_under_home",
        "test_path_home",
        "test_expanduser",
        "test_fstring_home",
        "test_os_open",
        "test_a_write",
        "test_a_write_to_cassinis_own_cache",
    }
    assert expected <= set(outcomes), outcomes
    for name in expected:
        assert outcomes[name] != "passed", f"{name} opened a path under the home and passed"
        assert probe in outcomes[name], f"{name} failed without naming the path: {outcomes[name]}"
    assert not (Path.home() / probe).exists()
    assert not (_REAL_HOME / ".cache" / "cassini" / probe).exists()


def test_its_own_directory_this_checkout_and_python_pass(tmp_path):
    outcomes = _session(tmp_path, _ALLOWED)

    assert outcomes == {"test_its_own_directory": "passed", "test_this_checkout_and_its_python": "passed"}, outcomes


@pytest.mark.parametrize("developer", ["xdg-cache-home", "home-cache"])
def test_a_launch_record_one_test_writes_is_gone_for_the_next_and_never_reaches_the_real_cache(tmp_path, developer):
    """The whole suite's conftest, in a child session started as a developer
    would start it: once with XDG_CACHE_HOME naming their cache, once with
    none, so the cache is ~/.cache. That home is a directory of this test's,
    so a record that escaped would land here, not in the owner's cache."""
    wid = f"cassini-cache-probe-{uuid.uuid4().hex[:8]}"
    env = {k: v for k, v in os.environ.items() if k != "XDG_CACHE_HOME"}
    if developer == "xdg-cache-home":
        env["XDG_CACHE_HOME"] = str(tmp_path / "developer-cache")
        started_with = tmp_path / "developer-cache" / "cassini"
    else:
        env["HOME"] = str(tmp_path / "developer-home")
        started_with = tmp_path / "developer-home" / ".cache" / "cassini"

    outcomes = _session(tmp_path, _LAUNCHES.format(wid=wid), conftest='pytest_plugins = ["tests.conftest"]\n', env=env)

    assert outcomes == {
        "test_a_run_records_where_it_launched": "passed",
        "test_the_next_test_finds_no_record": "passed",
    }, outcomes
    for cache in (started_with, _REAL_HOME / ".cache" / "cassini"):
        assert not (cache / "last-launch-host" / wid).exists(), f"the launch record reached {cache}"
        assert not (cache / "full-run-placement" / wid).exists(), f"the run's placement reached {cache}"
