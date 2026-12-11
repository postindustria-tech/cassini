"""cassini-m2js: `cassini cap` had ZERO test coverage before this ticket
(its own disease scan), and called `slots.recorded_cap(base)`/`slots.
set_cap(base, count)` — a bare local `open()`/`os.replace()` on `run_base()`
(`/srv/sa-runs`, a path on the BOX) — with no `on_workload_host()` gate,
unlike every other command in `main.py`. Off the box, that either silently
read/wrote the WRONG machine's own filesystem or, exactly like the sibling
`slots.wid_lock()` regression this ticket also fixes (cassini-djs9), could
crash trying to create a directory under an unwritable `/srv`.

The tests below exercise the REAL functions with the REAL production
`base` value (`run_base()` itself, never a `tmp_path` stand-in for it) —
the testing gap the djs9 postmortem named directly: a fixture that stubs
the new resolver, or that swaps in a writable `tmp_path` for the box path
under test, is not sufficient proof; at least one test must combine the
real primitive with the real call site's real argument.
"""

from __future__ import annotations

import os

import pytest
from typer.testing import CliRunner

from cassini import main, runtime, slots, sync


class TestCapOnTheBoxUsesTheRealLocalPrimitivesDirectly:
    """`on_workload_host()` True (the box itself): `slots.recorded_cap`/
    `slots.set_cap` ARE the right call, unconditionally — this is the ONE
    place `base` is genuinely a local, openable path. Exercised against a
    real `tmp_path`, not a mock, to prove the plumbing end to end."""

    def test_reading_an_unset_cap_says_so(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.setattr(main, "run_base", lambda: str(tmp_path))

        out = CliRunner().invoke(main.app, ["cap"])
        assert out.exit_code == 0, out.output
        assert "unset" in out.output

    def test_setting_then_reading_round_trips_through_the_real_files(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.setattr(main, "run_base", lambda: str(tmp_path))

        out = CliRunner().invoke(main.app, ["cap", "3"])
        assert out.exit_code == 0, out.output
        assert slots.recorded_cap(str(tmp_path)) == 3

        out = CliRunner().invoke(main.app, ["cap"])
        assert out.exit_code == 0, out.output
        assert "3" in out.output

    def test_setting_it_twice_reports_the_real_previous_value(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        monkeypatch.setattr(main, "run_base", lambda: str(tmp_path))

        CliRunner().invoke(main.app, ["cap", "2"])
        out = CliRunner().invoke(main.app, ["cap", "5"])
        assert out.exit_code == 0, out.output
        assert "2" in out.output and "5" in out.output
        assert slots.recorded_cap(str(tmp_path)) == 5
        # provision() effect: raising the cap actually provisions the new
        # slot files, not just the .cap file (slots.acquire() would raise
        # SlotsNotProvisioned for slot 4 otherwise).
        assert all(os.path.exists(p) for p in slots.slot_paths(str(tmp_path), 5))


class TestCapOffTheBoxNeverTouchesTheRealProductionPathLocally:
    """THE end-to-end regression test for cassini-m2js's cap() finding.
    `on_workload_host()` False, and `base` is `run_base()`'s REAL,
    production, un-monkeypatched value (`/srv/sa-runs`) -- never swapped
    for a writable `tmp_path`. `run_remote()` itself is stubbed (there is
    no real box in this test), but every LOCAL filesystem primitive stays
    real: if `cap()` ever again called `slots.recorded_cap`/`slots.set_cap`
    directly instead of routing through `run_remote()`, this reproduces the
    exact crash shape (an unhandled OSError from `/srv` being read-only)
    rather than a mock silently accepting the wrong call.
    """

    def test_reading_the_cap_off_the_box_never_opens_srv_locally(self, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "0")
        assert not os.access("/srv", os.W_OK) if os.path.isdir("/srv") else True, (
            "this test's whole point requires /srv/sa-runs to be unwritable here"
        )

        seen_cmds: list[str] = []

        def fake_run_remote(cmd, **kw):
            seen_cmds.append(cmd)

            class R:
                returncode = 0
                stdout = b"7\n"
                stderr = ""

            return R()

        monkeypatch.setattr(runtime, "_run_remote", fake_run_remote)
        monkeypatch.setattr(sync, "read_remote", lambda path: b"7\n")

        out = CliRunner().invoke(main.app, ["cap"])
        assert out.exit_code == 0, out.output
        assert "7" in out.output

    def test_setting_the_cap_off_the_box_shells_out_for_the_real_box_path(self, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "0")

        seen_cmds: list[str] = []

        def fake_run_remote(cmd, **kw):
            seen_cmds.append(cmd)
            text = kw.get("text", True)

            class R:
                returncode = 0
                stdout = "4\n" if text else b"4\n"
                stderr = ""

            return R()

        monkeypatch.setattr(runtime, "_run_remote", fake_run_remote)
        # cassini-1u9o: read_remote() (the primitive behind the "current cap"
        # read cap() does before it sets a new one) moved to sync.py and now
        # calls runtime.run_remote() -- a DIFFERENT name than the bare
        # `run_remote` patched above, which only still covers _remote_set_cap()
        # (still in main.py). Stubbed the same way the sibling tests just above
        # already do, so this test keeps exercising only the SET path's own
        # shell command, not a live network round trip for the read.
        monkeypatch.setattr(sync, "read_remote", lambda path: b"4\n")

        out = CliRunner().invoke(main.app, ["cap", "9"])
        assert out.exit_code == 0, out.output
        assert "4" in out.output and "9" in out.output
        assert seen_cmds, "cap() off the box never called run_remote() at all"
        assert any("/srv/sa-runs" in c for c in seen_cmds), (
            f"the shell command never referenced the box's real path: {seen_cmds}"
        )
        assert any(slots.SLOTS_DIR in c for c in seen_cmds), f"the shell command never referenced .slots: {seen_cmds}"

    def test_a_bare_local_slots_primitive_is_never_reached_off_the_box(self, monkeypatch):
        """The regression itself, guarded directly: patch the LOCAL, bare
        primitives to explode if cap() ever calls them off the box."""
        monkeypatch.setenv("CASSINI_LOCAL", "0")

        def _boom(*a, **k):
            raise AssertionError("slots.recorded_cap/set_cap called directly while off the box")

        monkeypatch.setattr(slots, "recorded_cap", _boom)
        monkeypatch.setattr(slots, "set_cap", _boom)
        monkeypatch.setattr(
            runtime, "_run_remote", lambda cmd, **kw: type("R", (), {"returncode": 0, "stdout": "1\n", "stderr": ""})()
        )
        monkeypatch.setattr(sync, "read_remote", lambda path: b"1\n")

        out = CliRunner().invoke(main.app, ["cap"])
        assert out.exit_code == 0, out.output
        out = CliRunner().invoke(main.app, ["cap", "2"])
        assert out.exit_code == 0, out.output


class TestRemoteCapHelpersMatchTheRealLocalBehaviourByteForByte:
    """`_remote_recorded_cap`/`_remote_set_cap` are the shell-script MIRROR
    of `slots.recorded_cap`/`slots.set_cap`. Proven here against a REAL
    (writable) directory standing in for the box -- `run_remote()` itself
    is not stubbed, so this exercises a genuine local `bash -c` end to end
    (on_workload_host() is real here, not forced), only the network hop a
    real remote box would need is absent."""

    def test_set_then_read_matches_what_the_local_primitive_would_have_recorded(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "1")  # run_remote() collapses to local bash -c
        base = str(tmp_path)

        previous = main._remote_set_cap(base, 4)
        assert previous is None
        assert slots.recorded_cap(base) == 4
        assert all(os.path.exists(p) for p in slots.slot_paths(base, 4))

        again = main._remote_set_cap(base, 6)
        assert again == 4
        assert slots.recorded_cap(base) == 6

        assert main._remote_recorded_cap(base) == 6

    def test_reading_an_unset_cap_returns_none(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        assert main._remote_recorded_cap(str(tmp_path)) is None

    @pytest.mark.parametrize("count", [1, 2, 5])
    def test_provisioned_slot_files_are_never_truncated_on_a_second_set(self, tmp_path, monkeypatch, count):
        monkeypatch.setenv("CASSINI_LOCAL", "1")
        base = str(tmp_path)
        main._remote_set_cap(base, count)
        marker = slots.slot_paths(base, count)[0]
        with open(marker, "w") as fh:
            fh.write("held-lock-state")
        main._remote_set_cap(base, count)
        with open(marker) as fh:
            assert fh.read() == "held-lock-state", "re-provisioning truncated an existing slot file"
