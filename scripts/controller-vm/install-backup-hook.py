#!/usr/bin/env python3
"""Extend the existing example restic pre-hook; no repository or secret changes."""

import argparse
import os
import pathlib
import shutil
import stat
import subprocess
import tempfile

MARKER = "# BEGIN CASSINI CONTROLLER VM BACKUP"


def replace(path, text):
    permissions = stat.S_IMODE(path.stat().st_mode)
    backup = path.with_name(path.name + ".pre-cassini-controller")
    if not backup.exists():
        shutil.copy2(path, backup)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as handle:
        temporary = pathlib.Path(handle.name)
        try:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            subprocess.run(["bash", "-n", str(temporary)], check=True)
            temporary.chmod(permissions)
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def install(root, source, *, apply):
    prehook = root / "pre-backup.sh"
    driver = root / "backup.sh"
    before, original = prehook.read_text(), driver.read_text()
    block = (
        f"{MARKER}\n"
        'echo "[pre-hook] Cassini controller VM..."\n'
        f"python3 {root}/cassini-controller-backup.py --apply\n"
        "# END CASSINI CONTROLLER VM BACKUP\n\n"
    )
    if MARKER not in before:
        anchor = 'echo "[pre-hook] Done."'
        if before.count(anchor) != 1:
            raise ValueError("unrecognized pre-backup script; no file changed")
        before = before.replace(anchor, block + anchor)
    excluded = '  "--exclude=/tmp/restic-dumps/cassini-controller/*.incomplete"\n'
    if excluded not in original:
        if original.count("EXCLUDES=(\n") != 1:
            raise ValueError("unrecognized backup driver; no file changed")
        original = original.replace("EXCLUDES=(\n", "EXCLUDES=(\n" + excluded)
    if not apply:
        print(f"Would install Cassini VM staging hook in {prehook}; existing repository/retention unchanged")
        return
    target = root / "cassini-controller-backup.py"
    if source.resolve() != target.resolve():
        shutil.copyfile(source, target)
    target.chmod(0o700)
    if prehook.read_text() != before:
        replace(prehook, before)
    if driver.read_text() != original:
        replace(driver, original)
    print(f"Installed Cassini VM staging hook in {prehook}; existing restic repository/retention unchanged")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--restic-root", type=pathlib.Path, default=pathlib.Path("/root/services/restic"))
    parser.add_argument("--source", type=pathlib.Path, default=pathlib.Path(__file__).with_name("backup.py"))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    install(args.restic_root, args.source, apply=args.apply)


if __name__ == "__main__":
    main()
