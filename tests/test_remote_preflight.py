"""cassini-qwv9: uv-on-PATH, base itself accepting a new sibling entry, and
base/.slots writable, checked before any docker/rebuild work starts, not
discovered from wherever they happen to surface next (a bash exit 127
buried in a reinstall step, a raw PermissionError traceback from inside the
supervisor container, or a bare "Permission denied" from a build-override
file written directly into base -- a LATER, distinct instance of the same
identity hitting the identical disease one level up, which is why base
itself is checked independently of .slots rather than inferred from it).
uv missing is self-healed (a per-identity tool, safe to install on this
identity's own behalf); base/.slots not being writable is not (a
shared-permission grant only a box owner can make).

CASSINI_LOCAL=1 collapses runtime.run_remote()'s "remote" branch to a real
local `bash -c` invocation (the same convention tests/test_sync_tree_include.py
already uses), so these tests exercise the real shell probe against a real
tmp_path -- not a mocked stand-in for it.
"""

from __future__ import annotations

import re

import pytest

from cassini import sync
from cassini.sync import RemoteNotReady, remote_preflight


class TestRemotePreflight:
    def test_a_ready_box_raises_nothing(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        remote_preflight(str(tmp_path))

    def test_uv_missing_self_heals_when_the_install_succeeds(self, tmp_path, monkeypatch):
        """The self-heal path: uv missing is fixed automatically, not just
        reported -- it's a per-identity tool nobody else's account is
        affected by, unlike .slots' shared-permission problem below.

        HOME is pointed at a fake, empty directory -- the real check/recheck
        commands explicitly export $HOME/.local/bin onto PATH (cassini-qwv9:
        that is not on PATH by default for a plain non-interactive shell,
        even once uv genuinely is installed), so without this the test would
        silently find whatever uv is really installed at the actual $HOME
        on the machine running it, rather than proving the mechanism."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        fake_home = tmp_path / "fakehome"
        monkeypatch.setenv("HOME", str(fake_home))
        monkeypatch.setenv("PATH", "/bin:/usr/bin")
        # Stands in for the real installer: drops a `uv` where the real one
        # would (`$HOME/.local/bin`), the same observable effect this
        # function's own recheck cares about.
        fake_uv_install = (
            'mkdir -p "$HOME/.local/bin" && printf "#!/bin/sh\\n" > "$HOME/.local/bin/uv" '
            '&& chmod +x "$HOME/.local/bin/uv"'
        )
        monkeypatch.setattr(sync, "_UV_INSTALL_CMD", fake_uv_install)
        remote_preflight(str(tmp_path))

    def test_uv_missing_is_reported_by_name_when_the_install_also_fails(self, tmp_path, monkeypatch):
        """A fake, empty HOME (no real uv to be accidentally found there) and
        PATH=/bin (bash/mkdir/rm resolve, curl genuinely does not) -- the
        self-heal attempt itself fails locally, with no network ever
        reached, and that failure is what gets reported."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.setenv("HOME", str(tmp_path / "fakehome"))
        monkeypatch.setenv("PATH", "/bin")
        with pytest.raises(RemoteNotReady, match="installing it automatically failed"):
            remote_preflight(str(tmp_path))

    def test_an_unwritable_slots_dir_is_reported_by_name(self, tmp_path, monkeypatch):
        """The exact shape volodymyr hit the first time: slots provisioned by
        a different identity, this one locked out of the directory entirely.
        base itself stays writable here (0o700, owned by the test's own
        identity) so this isolates the .slots-specific failure from the
        base-specific one below."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        slots_dir = tmp_path / ".slots"
        slots_dir.mkdir()
        slots_dir.chmod(0o500)
        try:
            with pytest.raises(RemoteNotReady, match=r"\.slots is not writable"):
                remote_preflight(str(tmp_path))
        finally:
            slots_dir.chmod(0o700)

    def test_an_unwritable_base_is_reported_by_name(self, tmp_path, monkeypatch):
        """The second, distinct shape volodymyr hit on a later day: .slots
        was fine (his own earlier runs had already made it writable for
        himself), but base itself -- where ensure_image()'s own sibling
        .cassini-build-override.yml gets written, deliberately never inside
        the per-wid directory -- was never independently checked."""
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        base = tmp_path / "unwritable-base"
        base.mkdir()
        base.chmod(0o500)
        try:
            with pytest.raises(RemoteNotReady, match=rf"{re.escape(str(base))} is not writable"):
                remote_preflight(str(base))
        finally:
            base.chmod(0o700)
