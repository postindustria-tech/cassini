"""The server's idle guard and the controller read a clock by one rule (cassini-2i57.4).

Every fleet server carries its own idle guard (cloud-init.yaml,
cassini-9rx5.23): a stdlib script that deletes the server once nothing has
kept it past its pool's idle timeout plus 30 minutes. It keeps a server
while the controller's cassini.seen-at or cassini.busy-at on it is recent,
and it reads those stamps by the controller's own rule
(policy.readable_stamp): one more than policy.STAMP_SKEW_S ahead of its
clock counts as absent (cassini-9rx5.40). Before cassini-2i57.4 the script
spelled that window as a literal (`-601`), and the label names and its
pool's selector as literals too. A change to the controller's side then
made the guard delete a server the controller keeps, under a run, or keep
one for ever.

Each test here renders the cloud-init a server boots with
(service.user_data), takes the guard script out of it exactly as the server
receives it, loads it, and asks its own `keeper` about one server's labels.

    does the guard keep what the controller would read?    one table of stamps, the same answer on both sides
    and when the controller's skew window changes?          the guard follows it
    does the script spell the window or a label itself?     no: only its constants block, rendered from the owners
    which user does the server create and authorize?        the image's user, domain.FLEET_USER
"""

from __future__ import annotations

import ast
import base64
import gzip
import importlib.util
import json
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from cassini.fleet import domain, policy, service
from cassini.fleet.domain import Pool
from tests import fleet_keys

GUARD_SCRIPT = "/usr/local/lib/cassini-fleet/idle-guard.py"
GUARD_CONF = "/etc/cassini-fleet/idle-guard.conf"
IDLE_TIMEOUT_S = 2 * 3600
# The guard's own grace past the idle timeout (cloud-init.yaml GRACE_S).
LIMIT_S = IDLE_TIMEOUT_S + 30 * 60
# A clock the table reads every stamp against, in whole seconds as the guard
# reads time.time().
NOW = 1_790_000_000
MINUTE = 60


def _pool(tmp_path: Path, **overrides: Any) -> Pool:
    keys = fleet_keys.write_placeholders(tmp_path)
    fields: dict[str, Any] = {
        "name": "burst",
        "max_servers": 2,
        "runs_per_server": 2,
        "server_types": ("cpx62",),
        "locations": ("hel1",),
        "image": "cassini-box",
        "identity_file": str(keys / "fleet-key"),
        "tailscale_authkey_file": str(keys / "authkey"),
        "token_file": str(keys / "hcloud-token"),
        "idle_timeout_s": IDLE_TIMEOUT_S,
    }
    fields.update(overrides)
    return Pool(**fields)


def _written(text: str, path: str) -> str:
    """The content of one `write_files` entry of a rendered cloud-init as
    the server writes it: its block scalar's indent removed, or its quoted
    line, base64-decoded and gunzipped when it is `encoding: gz+b64`, as
    cloud-init's write_files decodes it (the guard's script is, since
    cassini-2i57.60). A reader for the shapes the template uses
    (`content: |` under `- path:`), not a YAML parser: the project has none."""
    lines = text.splitlines()
    start = lines.index(f"  - path: {path}")
    at = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("    content:"))
    if lines[at] != "    content: |":
        content = json.loads(lines[at].removeprefix("    content: "))
        if "    encoding: gz+b64" in lines[start:at]:
            return gzip.decompress(base64.b64decode(content)).decode()
        return content
    body = []
    for line in lines[at + 1 :]:
        if line.strip() and not line.startswith("      "):
            break
        body.append(line[6:])
    return "\n".join(body).rstrip("\n") + "\n"


def _guard(tmp_path: Path, text: str) -> tuple[ModuleType, dict[str, str]]:
    """The rendered guard script, loaded as a module, and the config it reads."""
    script = tmp_path / "idle-guard.py"
    script.write_text(_written(text, GUARD_SCRIPT))
    conf = tmp_path / "idle-guard.conf"
    conf.write_text(_written(text, GUARD_CONF))
    spec = importlib.util.spec_from_file_location("cassini_idle_guard_parity", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, module.read_conf(str(conf))


def _guard_keeps(module: ModuleType, conf: dict[str, str], labels: dict[str, str]) -> bool:
    """Whether the guard keeps a server labelled `labels` at NOW: its own
    `keeper` names a reason. No other server of its pool is asked about."""
    return module.keeper(labels, lambda: [], NOW, LIMIT_S, conf) is not None


def _controller_reads(raw: str | None) -> bool:
    """Whether the controller reads `raw` as a time inside the guard's
    limit at NOW: policy.readable_stamp, the one rule for a clock."""
    now = datetime.fromtimestamp(NOW, timezone.utc)
    stamp = policy.readable_stamp(raw, now)
    return stamp is not None and (now - stamp).total_seconds() < LIMIT_S


# Each stamp, relative to NOW, in seconds; None is no label at all.
STAMPS = {
    "9-minutes-ahead": str(NOW + 9 * MINUTE),
    "10-minutes-ahead": str(NOW + 10 * MINUTE),
    "10-minutes-1-second-ahead": str(NOW + 10 * MINUTE + 1),
    "far-future": "9999999999",
    "garbage": "soon",
    "absent": None,
    "recent": str(NOW - 5 * MINUTE),
    "past-the-limit": str(NOW - LIMIT_S - MINUTE),
}


@pytest.mark.parametrize("raw", list(STAMPS.values()), ids=list(STAMPS))
@pytest.mark.parametrize("label", [domain.SEEN_AT_LABEL, domain.BUSY_AT_LABEL])
def test_the_guard_keeps_a_server_exactly_when_the_controller_reads_its_clock(tmp_path, label, raw):
    module, conf = _guard(tmp_path, service.user_data(_pool(tmp_path), "burst-1"))
    labels = {domain.FLEET_LABEL: "ephemeral", domain.POOL_LABEL: "burst"}
    if raw is not None:
        labels[label] = raw

    assert _guard_keeps(module, conf, labels) is _controller_reads(raw)


def test_the_table_holds_both_answers():
    """The table is not vacuous: some stamps keep the server and some do not."""
    answers = {name: _controller_reads(raw) for name, raw in STAMPS.items()}
    assert answers["9-minutes-ahead"] and answers["10-minutes-ahead"] and answers["recent"]
    assert not any(answers[name] for name in ("10-minutes-1-second-ahead", "far-future", "garbage", "absent"))


def test_the_guard_follows_the_controllers_skew_window(tmp_path, monkeypatch):
    """One owner: with the window at five minutes, a stamp six minutes ahead
    is unreadable to the controller, and the guard rendered then keeps
    nothing on it either."""
    monkeypatch.setattr(policy, "STAMP_SKEW_S", 5 * MINUTE)
    module, conf = _guard(tmp_path, service.user_data(_pool(tmp_path), "burst-1"))
    ahead = str(NOW + 6 * MINUTE)
    labels = {domain.FLEET_LABEL: "ephemeral", domain.POOL_LABEL: "burst", domain.SEEN_AT_LABEL: ahead}

    assert _controller_reads(ahead) is False
    assert _guard_keeps(module, conf, labels) is False
    assert _guard_keeps(module, conf, {**labels, domain.SEEN_AT_LABEL: str(NOW + 4 * MINUTE)}) is True


def _constants_block(tree: ast.Module) -> set[int]:
    """The ids of every value assigned to an UPPER_CASE name at the script's
    top level: its constants block, the one place the rendered values sit."""
    inside: set[int] = set()
    for node in tree.body:
        if isinstance(node, ast.Assign) and all(isinstance(t, ast.Name) and t.id.isupper() for t in node.targets):
            inside |= {id(n) for n in ast.walk(node.value)}
    return inside


def test_the_script_spells_no_window_and_no_label_outside_its_constants_block(tmp_path):
    text = service.user_data(_pool(tmp_path), "burst-1")
    tree = ast.parse(_written(text, GUARD_SCRIPT))
    constants = _constants_block(tree)
    words = {
        domain.FLEET_LABEL,
        domain.POOL_LABEL,
        domain.SEEN_AT_LABEL,
        domain.BUSY_AT_LABEL,
        domain.EPHEMERAL_VALUE,
        domain.EPHEMERAL_SELECTOR,
    }
    numbers = {policy.STAMP_SKEW_S, policy.STAMP_SKEW_S + 1}
    spelled = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Constant) or id(node) in constants:
            continue
        if isinstance(node.value, int) and not isinstance(node.value, bool) and abs(node.value) in numbers:
            spelled.append(f"line {node.lineno}: {node.value}")
        if isinstance(node.value, str) and any(word in node.value for word in words):
            spelled.append(f"line {node.lineno}: {node.value!r}")
    assert not spelled, f"the guard script spells the skew window or a label outside its constants block: {spelled}"
    assert "601" not in _written(text, GUARD_SCRIPT)


def test_the_server_creates_and_authorizes_the_images_user(tmp_path):
    """The user is a fact of the image (cassini-2i57.4): the cloud-init
    creates domain.FLEET_USER and writes the fleet's keys to its home, the
    account config refuses any other ssh_user for."""
    text = service.user_data(_pool(tmp_path), "burst-1")
    user = domain.FLEET_USER
    assert f"useradd -m -u 1003 -U -G ci,docker,sudo -s /bin/bash {user}" in text
    assert f"/home/{user}/.ssh/authorized_keys" in text
