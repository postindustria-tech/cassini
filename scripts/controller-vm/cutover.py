#!/usr/bin/env python3
"""Switch the old host scheduler to the prepared guest, preserving rollback.

Run on controller-host as root after validation. The temporary transfer identity
must already be authorized on the guest. Both old controller locks are held
until guest reconciliation and scheduling succeed. No second scheduler runs.
"""

import contextlib
import fcntl
import os
import pathlib
import subprocess

base = pathlib.Path("/root/cassini-fleet")
state = pathlib.Path("/root/.local/state/cassini")
target = "cassini@192.168.50.2"
transport = [
    "ssh",
    "-i",
    "/dev/shm/cassini-controller-transfer",
    "-o",
    "BatchMode=yes",
    "-o",
    "UserKnownHostsFile=/dev/shm/cassini-controller-transfer-known-hosts",
]


def run(argv, **kwargs):
    return subprocess.run(argv, check=True, text=True, capture_output=True, **kwargs).stdout


with contextlib.ExitStack() as held:
    for name in ("fleet-reconcile.lock", "fleet-bake.lock"):
        fd = os.open(state / name, os.O_CREAT | os.O_RDWR, 0o600)
        held.callback(os.close, fd)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(f"old controller holds {name}; let it finish before cutover") from None
    original = run(["crontab", "-l"])
    if "# cassini-fleet-reconcile" not in original:
        raise SystemExit("old scheduler already removed; inspect current deployment before repeating")
    backup = base / "crontab.pre-controller-vm-20261201"
    with backup.open("x") as output:
        backup.chmod(0o600)
        output.write(original)
    old_env = {**os.environ, "CASSINI_BIN": str(base / ".venv/bin/cassini")}
    run([str(base / "fleet-cron.sh"), "remove", "--apply"], env=old_env)
    try:
        for source, dest in (
            ("/root/fleet-archive/", "/home/cassini/fleet-archive/"),
            ("/root/.local/state/cassini/", "/home/cassini/.local/state/cassini/"),
            ("/root/.cache/cassini/fleet-bake/", "/home/cassini/.cache/cassini/fleet-bake/"),
            ("/root/.cache/cassini/fleet-server-numbers/", "/home/cassini/.cache/cassini/fleet-server-numbers/"),
        ):
            if pathlib.Path(source).exists():
                run(["rsync", "-a", "--checksum", "-e", " ".join(transport), source, f"{target}:{dest}"])
        run(
            transport
            + [
                target,
                "flock -n /home/cassini/.local/state/cassini/fleet-reconcile.lock "
                "/home/cassini/cassini-fleet/.venv/bin/cassini fleet reconcile --apply --json "
                "> /home/cassini/cassini-fleet/cutover-reconcile.json",
            ]
        )
        print(
            run(
                transport
                + [
                    target,
                    "CASSINI_BIN=/home/cassini/cassini-fleet/.venv/bin/cassini "
                    "/home/cassini/cassini-fleet/fleet-cron.sh install --pool spot --pool burst --apply",
                ]
            )
        )
    except Exception:
        subprocess.run(
            transport
            + [
                target,
                "CASSINI_BIN=/home/cassini/cassini-fleet/.venv/bin/cassini "
                "/home/cassini/cassini-fleet/fleet-cron.sh remove --apply",
            ],
            capture_output=True,
        )
        run(["crontab", "-"], input=original)
        raise
    print("Controller moved: old fleet cron removed; guest reconciled and is scheduled; old data retained for rollback")
