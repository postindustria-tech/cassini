"""cassini-63e: `reconcile()` prints a finished run's manifest data — exit
code, per-suite totals — without ever checking that the manifest it just
read actually belongs to the run it is reporting on.

## The reported defect

Three separate `cassini run --detach` invocations against the same
worktree each reported `state: finished, exit=0` with only ONE of seven
suites fresh — a DIFFERENT suite each time — and the rest STALE, all
pointing back at the SAME leftover `test-results/innet_160826_2050/`
directory from an earlier, unrelated run. `cassini status` also
intermittently printed "warning: work is running with no supervisor
owning it" while `cassini stats --once`, polling moments apart, saw the
same supervisor healthy and building.

## Root cause

`reconcile()` (cassini/main.py:681) reads two facts about "the run"
through two INDEPENDENT round trips that are never cross-checked against
each other:

- `run` (a `RunState`) — from a docker poll, already fetched by the
  caller (`latest_run`/`state.list_runs`). Its liveness (`run.is_running`,
  `run.orphaned`) is computed purely from whatever containers THAT ONE
  poll happened to observe. A poll that silently drops the supervisor's
  row (this project has hit exactly that shape before: a `--format`
  field erroring on some containers drops them from the reply without
  failing the poll — see `state.POLL_CMD`'s own `count=`/`container_census`
  guard, which detects this and only PRINTS a warning, never invalidates the
  read) makes a genuinely-running supervisor look gone.
- `m` (`run_manifest(dest)`) — a SEPARATE raw file read of
  `manifest.json` at `dest`, a path scoped to the WORKTREE, not to any
  one run. `manifest.json` is overwritten by whichever run finishes
  LAST, so if the run reconcile() is being asked about is not the one
  that most recently finished, `m` is a different run's own statement of
  what IT did — silently.

`reconcile()` never compares `m.run_id` to `run.run_id`. It has both
values in hand and uses neither for the comparison the rest of this
module's own culture treats as the obvious question to ask ("two facts
about the same run and fetching them separately is how they come to
disagree" — `main.latest_run`'s own docstring, one function above this
one). Whenever they diverge, `reconcile()` confidently reports the WRONG
run's exit code and (via `results.summarize()`'s manifest-vs-.suites
logic) attributes fresh/stale per-suite totals to a run that never
produced them.

## Why this test, not a live-box repro

The container-derived half of this decision already has real-daemon
coverage (`tests/test_scenario_status.py`, whose own docstring notes the
manifest half is untested locally: "No local world can produce
[main.run_manifest's exit code]"). This closes exactly that stated gap.
`reconcile()`'s only network-shaped calls are `runtime.run_remote`
(reached via `main.run_remote`, the name main.py imports it under) and
rsync (`sync.rsync_pull`, gated by `runtime.on_workload_host()`) — both
substituted at the transport boundary only, the same substitution
`tests/worlds.py`'s `use_scenario_daemon_for_state` already uses for the
container-poll half: a local shell/local copy, never mocking `_parse`,
`_group`, `results.summarize()`, or reconcile()'s own decision logic.
"""

from __future__ import annotations

import json
import re
import subprocess

import pytest

from cassini import main, manifest, model, runtime, supervisor
from cassini.labels import NS, PROVISIONING, REQUIRED, SERVICES_SEP
from tests import capabilities
from tests.test_model import daemon_at


def _finished_run(*, run_id: str, wid: str) -> model.RunState:
    """A supervisor that has already exited -- is_running is False purely
    from its own container state, no docker call involved."""
    obs = model.Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-08-17T10:00:00.000000000Z",
                "ExitCode": 0,
                "FinishedAt": "2026-08-17T10:05:00.000000000Z",
            },
            "Config": {
                "Labels": {
                    f"{NS}.owner": "cassini",
                    f"{NS}.role": "supervisor",
                    f"{NS}.wid": wid,
                    f"{NS}.run-id": run_id,
                }
            },
        }
    )
    return model.RunState(observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"), containers=(obs,))


@pytest.fixture
def local_transport(monkeypatch):
    """The same substitution `worlds.use_scenario_daemon_for_state` makes
    for the container-poll half: the ssh hop becomes a local shell, and
    `on_workload_host()=True` makes rsync a plain local copy. Nothing here
    reaches a network; `read_remote`/`pull_reports`/`rsync_pull` run for
    real against local paths.

    Patches BOTH `main.run_remote` (the name main.py imports it under) and
    `runtime.run_remote` itself (cassini-ufr): `state.is_live()`'s own poll,
    reached via `_note_poll_health()` on the live branch below, calls
    `runtime.run_remote` directly rather than through main.py's alias, so
    patching only the latter left that one call going to the REAL function
    (routed locally by the `on_workload_host()` stub below, so never
    actually reaching the network -- but still the real function, not this
    fixture's own controlled stand-in)."""

    def local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
        return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)

    monkeypatch.setattr(runtime, "_run_remote", local_run_remote)
    monkeypatch.setattr(runtime, "on_workload_host", lambda: True)


def test_reconcile_does_not_attribute_a_different_runs_manifest_to_this_one(
    monkeypatch, tmp_path, local_transport, capsys
) -> None:
    """The worktree's shared `dest` still holds run-OLD's manifest (exit=0,
    only ever invoked `unit`) and its old report. reconcile() is asked
    about run-NEW, whose OWN manifest was never written (it never got the
    chance -- this is exactly the premature-finished window the bug
    report describes). reconcile() must not report run-OLD's exit code or
    suite totals as run-NEW's own."""
    dest = tmp_path / "box" / "run"
    dest.mkdir(parents=True)
    root = tmp_path / "worktree"
    root.mkdir()
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

    manifest.write(str(dest), manifest.Manifest(run_id="run-OLD", wid="sa-63e", suites=("unit",), exit_code=0))
    stamp = dest / "test-results" / "innet_160826_2050"
    stamp.mkdir(parents=True)
    (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 5993, "passed": 5993, "failed": 0}}))

    run = _finished_run(run_id="run-NEW", wid="sa-63e")

    main.reconcile(capabilities.observer(), "sa-63e", str(dest), started=None, run=run)
    err = capsys.readouterr().err

    assert "finished, exit=0" not in err, (
        f"reconcile() reported run-OLD's exit code as run-NEW's own, with no run_id check (cassini-63e):\n{err}"
    )
    assert "run-OLD" in err and "run-NEW" in err, (
        f"expected a mismatch diagnostic naming both the manifest's run_id and the run being asked about:\n{err}"
    )


def test_reconcile_still_reports_normally_when_the_manifest_matches(
    monkeypatch, tmp_path, local_transport, capsys
) -> None:
    """Not a regression guard against fixing the wrong thing: when `m.run_id
    == run.run_id`, reconcile() must report normally -- this is the
    overwhelmingly common case (a worktree's own run finishing), and a fix
    that made every mismatch check fire unconditionally would break it."""
    dest = tmp_path / "box" / "run"
    dest.mkdir(parents=True)
    root = tmp_path / "worktree"
    root.mkdir()
    monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

    manifest.write(str(dest), manifest.Manifest(run_id="run-NEW", wid="sa-63e", suites=("unit",), exit_code=0))
    stamp = dest / "test-results" / "innet_170826_1200"
    stamp.mkdir(parents=True)
    (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 5993, "passed": 5993, "failed": 0}}))
    (stamp / ".suites").write_text("unit")

    run = _finished_run(run_id="run-NEW", wid="sa-63e")

    main.reconcile(capabilities.observer(), "sa-63e", str(dest), started=None, run=run)
    err = capsys.readouterr().err

    assert "finished, exit=0" in err, f"a matching manifest must still report normally:\n{err}"


class TestRemoteManifestVerifiedProvesIdentity:
    """cassini-h0f, renamed and split per cassini-8aob:
    remote_manifest_verified() requires a real expected_run_id so the
    cross-check lives in the primitive itself, rather than being every
    caller's own responsibility to remember (the same gap reconcile() itself
    fell into, per cassini-63e) -- and remote_manifest_unchecked() is the
    honestly-unchecked sibling with no expected_run_id parameter at all, not
    a default that lets a caller skip the check silently. Exercised through
    local_transport, the only harness in tests/ that runs read_remote() for
    real against local paths -- test_scenario_status.py explicitly declares
    this deliberately uncovered there."""

    def test_a_matching_expected_run_id_returns_the_manifest_unchanged(self, local_transport, tmp_path):
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        manifest.write(str(dest), manifest.Manifest(run_id="run-NEW", wid="sa-h0f", suites=("unit",), exit_code=0))

        got = main.remote_manifest_verified(str(dest), expected_run_id="run-NEW")

        assert got is not None
        assert got.run_id == "run-NEW"

    def test_a_mismatched_expected_run_id_raises_a_diagnostic_naming_both_run_ids(self, local_transport, tmp_path):
        """remote_manifest_verified()'s only caller (reconcile()) has always
        named both run_ids in its warning -- a bare None on mismatch cannot
        do that, so this primitive raises instead."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        manifest.write(str(dest), manifest.Manifest(run_id="run-OLD", wid="sa-h0f", suites=("unit",), exit_code=0))

        with pytest.raises(manifest.ManifestRunMismatch) as excinfo:
            main.remote_manifest_verified(str(dest), expected_run_id="run-NEW")

        assert excinfo.value.found_run_id == "run-OLD"
        assert excinfo.value.expected_run_id == "run-NEW"

    def test_no_manifest_at_all_raises_manifestmissing_not_manifestrunmismatch(self, local_transport, tmp_path):
        """cassini-8aob: 'nothing to check identity against' and 'checked,
        and it disagrees' are two DIFFERENT facts -- collapsing them into one
        return value was the disease this whole ticket exists to close, one
        level deeper than its headline symptom."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)

        with pytest.raises(manifest.ManifestMissing):
            main.remote_manifest_verified(str(dest), expected_run_id="run-NEW")

    def test_an_empty_run_id_on_the_manifest_does_not_invalidate_a_real_expectation(self, local_transport, tmp_path):
        """Falsy-safe, mirroring lifecycle.py's stale_from_previous_runs
        idiom: remote_manifest_unchecked()'s dynamic object defaults run_id
        to "" when absent (main.py's d.get("run_id", "")), and that must
        read as 'cannot decide', not 'mismatch'."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        (dest / manifest.MANIFEST_NAME).write_text(
            json.dumps({"run_id": "", "wid": "sa-h0f", "suites": ["unit"], "exit_code": 0})
        )

        got = main.remote_manifest_verified(str(dest), expected_run_id="run-NEW")

        assert got is not None, "an empty run_id on the manifest wrongly invalidated a real expected_run_id"
        assert got.run_id == ""

    def test_an_empty_expected_run_id_is_rejected(self, local_transport, tmp_path):
        """remote_manifest_verified() cannot prove identity against nothing
        -- a caller with no real id should call remote_manifest_unchecked()
        instead of passing an empty string in."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        manifest.write(str(dest), manifest.Manifest(run_id="run-OLD", wid="sa-h0f", suites=("unit",), exit_code=0))

        with pytest.raises(ValueError):
            main.remote_manifest_verified(str(dest), expected_run_id="")

    def test_remote_manifest_unchecked_has_no_expected_run_id_parameter_at_all(self, local_transport, tmp_path):
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        manifest.write(str(dest), manifest.Manifest(run_id="run-OLD", wid="sa-h0f", suites=("unit",), exit_code=0))

        got = main.remote_manifest_unchecked(str(dest))

        assert got is not None
        assert got.run_id == "run-OLD"


def _observation(
    *,
    role: str | None = None,
    compose_service: str = "",
    running: bool = True,
    health: str = "",
    exit_code: int | None = None,
    started_at: str = "2026-08-17T10:00:00.000000000Z",
    required_services: tuple[str, ...] = (),
    provisioning_services: tuple[str, ...] = (),
    wid: str = "sa-2g5",
    run_id: str = "r" * 32,
) -> model.Observation:
    """One container observation, built the same way `_finished_run` above
    builds its supervisor -- a raw `docker inspect` shaped dict, nothing
    derived smuggled in."""
    lbls: dict[str, str] = {"com.docker.compose.service": compose_service} if compose_service else {}
    if role is not None:
        lbls |= {f"{NS}.owner": "cassini", f"{NS}.role": role, f"{NS}.wid": wid, f"{NS}.run-id": run_id}
        if required_services:
            lbls[REQUIRED] = SERVICES_SEP.join(required_services)
        if provisioning_services:
            lbls[PROVISIONING] = SERVICES_SEP.join(provisioning_services)
    state: dict = {"Running": running, "StartedAt": started_at}
    if health:
        state["Health"] = {"Status": health}
    if not running:
        state["ExitCode"] = 0 if exit_code is None else exit_code
        state["FinishedAt"] = "2026-08-17T10:04:00.000000000Z"
    return model.Observation({"State": state, "Config": {"Labels": lbls}})


class TestReconcileSurfacesProvisioningDiagnostics:
    """cassini-2g5 item 2: `reconcile()`'s RUNNING branch (main.py:730-764)
    prints `doing: <phase>` and `quiet: <duration>` today and NOTHING else --
    not which declared service is unhealthy, not which provisioning
    containers are actually up. Every fact asserted below is already computed
    by RunState (model.py) and already rendered for the LIVE dashboard by
    `top._phase_cell` (top.py:191-249); this only pins that `cassini status`/
    `fetch`, which never reach `_phase_cell` at all, say the same thing
    through `reconcile()`.

    The reported bug (cassini-5oz) was a permission error inside a server
    container that `docker logs` on ANY container would have shown -- but
    `cassini status` printed nothing beyond `doing: provisioning` for three
    stalls in a row, and the run's own declared-unhealthy service was never
    named.
    """

    def test_a_declared_services_unhealthy_healthcheck_is_printed(self, monkeypatch, tmp_path, local_transport, capsys):
        """The repo declared `server` a required service (required_services),
        and `server-gw0`'s own healthcheck is failing. `unhealthy_required`
        already computes this (model.py:500-596); reconcile() must say so --
        display only, per the Core Invariant, never gating the run."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        supervisor = _observation(role="supervisor", required_services=("server",))
        server_gw0 = _observation(compose_service="server-gw0", running=True, health="unhealthy")
        run = model.RunState(
            observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"), containers=(supervisor, server_gw0)
        )
        assert run.is_running is True, "the scenario must be a LIVE run, or reconcile() never reaches this branch"
        assert tuple(u.service for u in run.unhealthy_required) == ("server-gw0",), (
            "the fixture itself must produce a declared failure"
        )

        main.reconcile(capabilities.observer(), "sa-2g5", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "server-gw0" in err, (
            f"a declared service's failing healthcheck never reached `cassini status`'s output "
            f"(cassini-2g5's whole complaint -- the bug's own PermissionError was visible only in "
            f"`docker logs`, never here): {err!r}"
        )
        assert re.search(r"unhealthy", err, re.IGNORECASE), (
            f"server-gw0 was named but nothing marked it as the unhealthy/declared-failure line: {err!r}"
        )

    def test_an_undeclared_noisy_sidecar_does_not_escalate_and_provisioning_names_only_observed_containers(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """Two properties of the same PROVISIONING scenario, pinned together
        on purpose: an UNDECLARED service's failing healthcheck (`redis`, not
        in `required_services`) must never be treated as the run's own
        trouble (qay.6's false-alarm-on-busy-sidecar bug, reopened if the
        declared-roster filter is bypassed) -- while the provisioning text
        must still name the containers that actually exist (`server-gw0` up,
        `server-gw1` exited), because `provisioning_services` is a PREFIX
        roster and cassini cannot observe how many containers were EXPECTED,
        so no 'N/M' denominator may ever be invented."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))

        supervisor = _observation(role="supervisor", required_services=("server",), provisioning_services=("server",))
        server_gw0 = _observation(compose_service="server-gw0", running=True, health="")
        server_gw1 = _observation(compose_service="server-gw1", running=False, exit_code=1)
        redis = _observation(compose_service="redis", running=True, health="unhealthy")
        run = model.RunState(
            observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"),
            containers=(supervisor, server_gw0, server_gw1, redis),
        )
        assert run.is_running is True
        assert run.phase is model.Phase.PROVISIONING, "the fixture itself must land in the phase under test"
        assert run.unhealthy_required == (), (
            "the fixture's undeclared sidecar must not already read as a declared failure"
        )

        main.reconcile(capabilities.observer(), "sa-2g5", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "redis" not in err, (
            f"an UNDECLARED sidecar's failing healthcheck escalated into cassini status's output -- "
            f"exactly the qay.6 false-alarm-on-busy-sidecar shape the declared-roster filter exists "
            f"to prevent: {err!r}"
        )
        assert "server-gw0" in err, (
            f"the provisioning diagnostic never named an OBSERVED, currently-up container: {err!r}"
        )
        assert "server-gw1" in err, (
            f"the provisioning diagnostic never named an OBSERVED, exited container -- POLL_CMD sees "
            f"exited containers too (`docker ps -aq`), so silently dropping them re-hides exactly the "
            f"PermissionError this ticket exists to surface: {err!r}"
        )
        assert not re.search(r"\d+\s*/\s*\d+", err), (
            f"a fabricated 'N/M' denominator was printed -- cassini cannot observe how many "
            f"containers were EXPECTED, only how many exist: {err!r}"
        )


def _running_run(*, run_id: str, wid: str) -> model.RunState:
    """A supervisor that is still up -- is_running is True purely from its own
    container state, no docker call involved (the mirror of `_finished_run`)."""
    obs = model.Observation(
        {
            "State": {"Running": True, "StartedAt": "2026-08-17T10:00:00.000000000Z", "ExitCode": 0},
            "Config": {
                "Labels": {
                    f"{NS}.owner": "cassini",
                    f"{NS}.role": "supervisor",
                    f"{NS}.wid": wid,
                    f"{NS}.run-id": run_id,
                }
            },
        }
    )
    return model.RunState(observed_at=daemon_at("2026-08-17T10:06:00.000000000Z"), containers=(obs,))


class TestTheTwoSourcesOfTruthSayWhenTheyDisagree:
    """cassini-8h1q: `cassini status` and `cassini run`'s in-flight guard read
    genuinely different sources about the same worktree, and could disagree in
    silence.

    The mechanism is not abstract -- it is visible on one line. reconcile()
    computes

        live = run.is_running if run is not None else state.is_live(wid)

    whose PRIMARY branch asks about ONE run and whose FALLBACK asks about the
    WHOLE worktree, while `cassini run`'s guard
    (`state.is_live(wid, kind=RUN)`) only ever asks the second question.
    So which question `cassini status` answered depends on whether its poll
    happened to resolve a run, and only one of the two is the question the next
    command will ask.

    Detection, not unification: the bead puts merging the two code paths
    explicitly out of scope. What must not happen is the disagreement being
    invisible.
    """

    def test_a_finished_run_beside_a_live_worktree_is_reported_as_a_disagreement(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """The operationally sharp case: `cassini status` says this run
        finished, and `cassini run` is about to refuse to launch. An operator
        told the tree is clear by one command and refused by the next has no way
        to reconcile the two except by knowing cassini's internals."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
        manifest.write(str(dest), manifest.Manifest(run_id="run-DONE", wid="sa-8h1q", suites=("unit",), exit_code=0))
        # The WORKTREE is live -- a second run the poll did not pick as latest.
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: True)

        main.reconcile(
            capabilities.observer(),
            "sa-8h1q",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-DONE", wid="sa-8h1q"),
        )
        err = capsys.readouterr().err

        assert "disagree" in err.lower(), f"the two sources disagreed in silence: {err!r}"
        assert "cassini run" in err, (
            f"the warning must name the COMMAND that will contradict this one -- that is the "
            f"operator's next action: {err!r}"
        )

    def test_a_manifest_for_the_run_the_daemon_calls_running_is_reported(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """The other direction. A manifest is written only at COMPLETION, so one
        existing for the very run_id the poll reports as running is a direct
        contradiction between the two sources about that one run."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
        manifest.write(str(dest), manifest.Manifest(run_id="run-LIVE", wid="sa-8h1q", suites=("unit",), exit_code=0))

        main.reconcile(
            capabilities.observer(),
            "sa-8h1q",
            str(dest),
            started=None,
            run=_running_run(run_id="run-LIVE", wid="sa-8h1q"),
        )
        err = capsys.readouterr().err

        assert "disagree" in err.lower(), f"a completed manifest for a running run was not reported: {err!r}"
        assert "run-LIVE" in err, f"the warning must name the run the two sources disagree about: {err!r}"

    def test_a_finished_run_on_a_quiet_worktree_says_nothing(self, monkeypatch, tmp_path, local_transport, capsys):
        """The ordinary end of every run. A warning that fires here is one
        nobody reads when it finally means something -- the standard this module
        applies to every other alarm it has added."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
        manifest.write(str(dest), manifest.Manifest(run_id="run-DONE", wid="sa-8h1q", suites=("unit",), exit_code=0))
        monkeypatch.setattr(main.state, "is_live", lambda *a, **k: False)

        main.reconcile(
            capabilities.observer(),
            "sa-8h1q",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-DONE", wid="sa-8h1q"),
        )
        err = capsys.readouterr().err

        assert "disagree" not in err.lower(), f"the ordinary finished-run case raised a false alarm: {err!r}"

    def test_a_running_run_with_no_manifest_of_its_own_says_nothing(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """The ordinary middle of every run: it is up, and it has not written a
        manifest because it has not finished."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))

        main.reconcile(
            capabilities.observer(),
            "sa-8h1q",
            str(dest),
            started=None,
            run=_running_run(run_id="run-LIVE", wid="sa-8h1q"),
        )
        err = capsys.readouterr().err

        assert "disagree" not in err.lower(), f"a healthy live run raised a false alarm: {err!r}"

    def test_a_running_run_beside_a_previous_runs_manifest_says_nothing(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """reconcile()'s own documented normal case: `dest` is worktree-scoped,
        so it holds whatever run finished LAST there. A manifest for a DIFFERENT
        run than the live one is not a disagreement -- it is the expected state
        of every worktree that has ever run twice."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
        manifest.write(str(dest), manifest.Manifest(run_id="run-OLD", wid="sa-8h1q", suites=("unit",), exit_code=0))

        main.reconcile(
            capabilities.observer(),
            "sa-8h1q",
            str(dest),
            started=None,
            run=_running_run(run_id="run-NEW", wid="sa-8h1q"),
        )
        err = capsys.readouterr().err

        assert "disagree" not in err.lower(), f"a previous run's manifest was misread as a disagreement: {err!r}"

    def test_a_cross_check_that_cannot_reach_the_daemon_neither_crashes_nor_claims_agreement(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """The cross-check reaches the daemon, so it can fail. A status read must
        not begin crashing because its new second opinion was unavailable -- and
        it must not report agreement it could not verify either. Absence of
        evidence is not evidence of absence, the same rule this module applies at
        every other poll boundary."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
        manifest.write(str(dest), manifest.Manifest(run_id="run-DONE", wid="sa-8h1q", suites=("unit",), exit_code=0))

        def boom(*a, **k):
            raise RuntimeError("no daemon answered `docker info` on either transport")

        monkeypatch.setattr(main.state, "is_live", boom)

        report = main.reconcile(
            capabilities.observer(),
            "sa-8h1q",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-DONE", wid="sa-8h1q"),
        )
        err = capsys.readouterr().err

        assert report is not None, "the status read itself must survive its cross-check failing"
        assert "disagree" not in err.lower(), f"an unreachable cross-check was reported as a disagreement: {err!r}"


class TestADisplacedRunIsToldWhatHappenedToIt:
    """cassini-98i4 leg B + cassini-3jj6 D1, sharing one choke point.

    `state: UNKNOWN -- the box's manifest belongs to a different run` is a
    correct refusal and a useless answer: it names the OTHER run and stops.
    The caller is left with an hour of box time, no verdict, and no account of
    what happened to their run. There are three genuinely different situations
    behind that one message, and this class pins one honest answer for each:

    - the run's own record was PRESERVED as it was overwritten (cassini-98i4
      leg A): say DISPLACED, by whom, when, and what the run itself concluded.
    - no preserved record, but the run's OWN log is still on the box (the
      reboot shape, cassini-3jj6): stay UNKNOWN and hand over the log's path
      and tail, LABELLED AS EVIDENCE -- never as graded totals, which is why
      the design rejects synthesizing a manifest from that log's text.
    - neither: stay UNKNOWN, but still name the mechanism and the displacer.
    """

    def _worktree(self, monkeypatch, tmp_path):
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        return dest

    def test_two_sequential_launches_leave_the_first_run_a_displaced_verdict(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """cassini-98i4 AC4, driven through the REAL write path: two runs of
        one worktree land in the same box directory in sequence, exactly as
        two `cassini run` launches do, and the FIRST one is then asked about."""
        dest = self._worktree(monkeypatch, tmp_path)

        # Launch one: the displaced run's own supervisor writes its verdict.
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-OLD",
                wid="sa-98i4",
                suites=("unit", "bdd"),
                exit_code=1,
                executed=2857,
                failure_excerpt="= 365 failed, 2125 passed =",
            ),
        )
        # Launch two: the same worktree, so the same directory and the same
        # single manifest slot.
        manifest.write(str(dest), manifest.Manifest(run_id="run-NEW", wid="sa-98i4", suites=(), exit_code=0))

        report = main.reconcile(
            capabilities.observer(),
            "sa-98i4",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-OLD", wid="sa-98i4"),
        )
        err = capsys.readouterr().err

        assert report.state is main.ReconcileState.DISPLACED, (
            f"a run whose box directory was reused still reports {report.state.value}, which says "
            f"nothing about what happened to it:\n{err}"
        )
        assert report.cause is not None
        assert "run-NEW" in report.cause, "the displacing run is not named"
        assert re.search(r"20\d\d-\d\d-\d\d", report.cause), f"the displacement is not dated: {report.cause}"
        assert report.exit_code == 1, "the displaced run's own recovered exit code is not reported"
        assert "2857" in report.cause, "the displaced run's own recovered verdict is not reported"
        assert f"state  : {report.state.value}" in err, err

    def test_a_recovered_exit_code_of_zero_is_never_reported_as_a_pass(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """The recovered record is what the run said about itself, not a
        graded verdict: nothing attributed its suite reports, so `outcome`
        stays empty rather than becoming the one word every caller reads as
        'green'."""
        dest = self._worktree(monkeypatch, tmp_path)
        manifest.write(
            str(dest), manifest.Manifest(run_id="run-OLD", wid="sa-98i4", suites=("unit",), exit_code=0, executed=10)
        )
        manifest.write(str(dest), manifest.Manifest(run_id="run-NEW", wid="sa-98i4", suites=(), exit_code=0))

        report = main.reconcile(
            capabilities.observer(),
            "sa-98i4",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-OLD", wid="sa-98i4"),
        )
        capsys.readouterr()

        assert report.state is main.ReconcileState.DISPLACED
        assert report.outcome is None, f"a displaced run was handed a verdict it never earned: {report.outcome}"

    def test_with_no_preserved_record_the_runs_own_surviving_log_is_named_as_evidence(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """cassini-3jj6 D1, and the reboot incident exactly: the run never
        wrote a manifest (its supervisor was killed), so the slot still holds
        a PREDECESSOR's. Its own log is right there beside it."""
        dest = self._worktree(monkeypatch, tmp_path)
        manifest.write(str(dest), manifest.Manifest(run_id="run-OTHER", wid="sa-3jj6", suites=(), exit_code=0))
        log = dest / supervisor.supervisor_log_name("run-DEAD")
        log.write_text(
            "\n".join(
                [
                    "[cassini] suite=bdd_inprocess",
                    "= 365 failed, 2125 passed, 3 skipped, 5668 xfailed, 21 xpassed in 1780.72s =",
                    "bdd_inprocess: exit 1 (1834.15 seconds)",
                ]
            )
            + "\n"
        )

        report = main.reconcile(
            capabilities.observer(),
            "sa-3jj6",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-DEAD", wid="sa-3jj6"),
        )
        err = capsys.readouterr().err

        assert report.state is main.ReconcileState.UNKNOWN, (
            "an unattributable run must stay UNKNOWN -- a log tail is evidence, not a verdict"
        )
        assert report.cause is not None
        assert log.name in report.cause, f"the surviving log is not named, so the run is still unreachable:\n{err}"
        assert "bdd_inprocess: exit 1" in report.cause, "the log's own last lines were not handed over"
        assert "excerpt" in report.cause.lower(), (
            f"the log tail is not labelled as an excerpt, so it reads as graded totals: {report.cause}"
        )
        assert report.exit_code is None, "a number scraped from a log must never be reported as this run's exit code"

    def test_a_long_surviving_log_is_cut_by_the_same_rule_as_the_manifests_excerpt(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        """cassini-3j7j: the lost run's excerpt is bounded by the supervisor's
        one keep-the-end rule. It keeps the last line, stays inside the bound,
        and marks the cut the way manifest.failure_excerpt does, so a reader
        sees the same artefact in both places."""
        dest = self._worktree(monkeypatch, tmp_path)
        manifest.write(str(dest), manifest.Manifest(run_id="run-OTHER", wid="sa-3j7j", suites=(), exit_code=0))
        lines = [f"progress {i:03d} {'x' * 90}" for i in range(60)] + ["FATAL: 3j7j the reason is the last line"]
        (dest / supervisor.supervisor_log_name("run-DEAD")).write_text("\n".join(lines) + "\n")

        report = main.reconcile(
            capabilities.observer(),
            "sa-3j7j",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-DEAD", wid="sa-3j7j"),
        )
        capsys.readouterr()

        assert report.cause is not None
        excerpt = report.cause.split("no suite was attributed):\n", 1)[1]
        tail = "\n".join(lines[-supervisor.FAILURE_EXCERPT_LINES :])
        assert excerpt == supervisor.truncate_keeping_end(tail, supervisor.FAILURE_EXCERPT_CHARS), excerpt[:200]
        assert excerpt.startswith("…") and excerpt.endswith("FATAL: 3j7j the reason is the last line"), excerpt
        assert len(excerpt) <= supervisor.FAILURE_EXCERPT_CHARS, "the excerpt is unbounded"

    def test_with_neither_the_mechanism_and_the_displacer_are_still_named(
        self, monkeypatch, tmp_path, local_transport, capsys
    ):
        dest = self._worktree(monkeypatch, tmp_path)
        manifest.write(str(dest), manifest.Manifest(run_id="run-OTHER", wid="sa-98i4", suites=(), exit_code=0))

        report = main.reconcile(
            capabilities.observer(),
            "sa-98i4",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-GONE", wid="sa-98i4"),
        )
        err = capsys.readouterr().err

        assert report.state is main.ReconcileState.UNKNOWN
        assert report.cause is not None
        assert "run-OTHER" in report.cause and "run-GONE" in report.cause, err
        assert "reused" in report.cause, (
            f"the cause still does not say WHY this run's record is missing: {report.cause}"
        )

    def test_the_new_state_is_additive_not_a_rename(self):
        """The `--json` contract: consumers key on these strings, so the three
        that existed keep their spellings and their meanings."""
        vocabulary = {s.value for s in main.ReconcileState}
        assert {"running", "finished", "unknown"} <= vocabulary
        assert "displaced" in vocabulary
        assert vocabulary == {v.lower() for v in vocabulary}


class TestAProvisionalRecordIsNeverACleanPass:
    """cassini-3jj6 D2's consumer rule. The provisional manifest is written
    before the gate grading, and gate grading can only ever WORSEN an exit
    code (supervisor.run()'s own `exit_code or 1`) -- so reporting a
    provisional 0 as PASSED states that a gate ran which did not.
    """

    def _finished_pass(self, monkeypatch, tmp_path, *, finalized):
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        stamp = dest / "test-results" / "innet_170826_1200"
        stamp.mkdir(parents=True)
        (stamp / "unit.json").write_text(json.dumps({"summary": {"total": 12, "passed": 12, "failed": 0}}))
        (stamp / ".suites").write_text("unit")
        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-NEW",
                wid="sa-3jj6",
                suites=("unit",),
                exit_code=0,
                executed=12,
                results_dirs=("innet_170826_1200",),
                finalized=finalized,
            ),
        )
        return main.reconcile(
            capabilities.observer(),
            "sa-3jj6",
            str(dest),
            started=None,
            run=_finished_run(run_id="run-NEW", wid="sa-3jj6"),
        )

    def test_a_fully_graded_green_run_still_passes(self, monkeypatch, tmp_path, local_transport, capsys):
        """The control: without this, a fix that reddened everything would
        look like it worked."""
        report = self._finished_pass(monkeypatch, tmp_path, finalized=None)
        capsys.readouterr()
        assert report.outcome is main.Outcome.PASSED

    def test_the_same_run_reported_provisionally_is_not_a_pass(self, monkeypatch, tmp_path, local_transport, capsys):
        report = self._finished_pass(monkeypatch, tmp_path, finalized=False)
        err = capsys.readouterr().err

        assert report.outcome is not main.Outcome.PASSED, (
            "a record whose gate grading never ran was reported as a clean pass -- the exact false "
            f"green cassini-3jj6 D2's caveat exists to prevent:\n{err}"
        )
        assert report.cause is not None and "gate" in report.cause.lower(), report.cause
        assert "provisional" in err.lower(), f"nothing in the prose says this record is provisional:\n{err}"
