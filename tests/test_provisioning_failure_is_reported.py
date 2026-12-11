"""cassini-q1tg: supervisor.run() (cassini/supervisor.py) had no failure
boundary at all between slot acquisition and its own manifest.write() -- any
exception in ensure_image()/ensure_sidecar()/the slice-report check produced
a dead supervisor with NO manifest, NO results_dirs, and NO machine-readable
cause. That shape is indistinguishable from every OTHER way a run's reports
can fail to arrive -- which is exactly the residual, honest-but-vague case
main.reconcile() already names: `cause  : could not determine -- no suite
reports were pulled and the run recorded no executed count` (cassini-i480).

tests/test_supervisor.py's sibling class (TestAProvisioningFailureStillWritesAManifest)
pins the WRITE half of the fix: an exception now still produces a manifest
naming the failure. This file pins the READ half: once that manifest exists,
main.reconcile() (the shared primitive behind `cassini status` and `cassini
fetch`) must surface the SPECIFIC recorded cause instead of falling through
to the vague fallback -- proving a caller can now say something true and
specific about what happened, per the ticket's own acceptance criterion (b).
"""

from __future__ import annotations

import subprocess

from cassini import main, manifest, model, results, runtime
from cassini.labels import NS
from tests import capabilities
from tests.test_model import daemon_at


def _finished_run(*, run_id: str, wid: str) -> model.RunState:
    """A supervisor that has already exited -- is_running is False purely
    from its own container state, no docker call involved. Copied from
    test_a_failed_pull_does_not_report_stale_local_totals.py's own helper of
    the same shape."""
    obs = model.Observation(
        {
            "State": {
                "Running": False,
                "StartedAt": "2026-08-17T10:00:00.000000000Z",
                "ExitCode": 1,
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


def _local_run_remote(cmd, *, stream=False, check=True, text=True, input=None):  # noqa: A002
    """The transport substitution reconcile()'s own manifest read (`run_manifest`
    -> `read_remote`) needs to run for real against a local path, without
    reaching any network. Copied from the sibling file's own `local_transport`
    fixture body."""
    return subprocess.run(["bash", "-c", cmd], capture_output=True, text=text, check=False, input=input)


# cassini-1u9o: read_remote() moved into sync.py, which calls the qualified
# `runtime.run_remote(...)` -- patching `main.run_remote` (the bare name this
# used to resolve through) no longer reaches it, so both call sites below
# patch `runtime.run_remote` instead.


class TestReconcileNamesARecordedProvisioningError:
    def test_a_recorded_provisioning_error_replaces_could_not_determine(self, monkeypatch, tmp_path, capsys):
        """The exact shape the fix exists for: a manifest with no suite
        reports (nothing to attribute) but `provisioning_error` SET -- what
        supervisor.run()'s new boundary now records when an exception
        pre-empts it. Before this field existed, this manifest was
        indistinguishable from a genuine 'reports never got pulled for some
        other reason' case, and printed the same vague line as that case."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: remote.endswith(manifest.MANIFEST_NAME))

        manifest.write(
            str(dest),
            manifest.Manifest(
                run_id="run-X",
                wid="sa-qerr",
                suites=(),
                exit_code=1,
                provisioning_error=(
                    "CalledProcessError: ['docker', 'exec', 'sa-qerr-pg', ...] exited 1: "
                    "pg_isready: could not connect to server: Connection refused"
                ),
            ),
        )

        run = _finished_run(run_id="run-X", wid="sa-qerr")
        main.reconcile(capabilities.observer(), "sa-qerr", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "could not determine" not in err, (
            f"a recorded, specific cause was available but the vague fallback still printed:\n{err}"
        )
        assert "pg_isready" in err and "Connection refused" in err, (
            f"the recorded cause's own specific detail did not reach the printed line:\n{err}"
        )
        assert "state  : finished, exit=1" in err

    def test_no_provisioning_error_still_falls_back_to_could_not_determine(self, monkeypatch, tmp_path, capsys):
        """Non-vacuity: an ordinary manifest with nothing recorded (the
        pre-existing residual case cassini-i480 already handles -- reports
        genuinely never arrived, for a reason nobody recorded) must still
        print the honest fallback. This fix narrows the vague case; it must
        not silently swallow the part that is genuinely still unknown."""
        dest = tmp_path / "box" / "run"
        dest.mkdir(parents=True)
        root = tmp_path / "worktree"
        root.mkdir()
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(root))
        monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: False)

        manifest.write(str(dest), manifest.Manifest(run_id="run-X", wid="sa-qerr", suites=(), exit_code=1))

        run = _finished_run(run_id="run-X", wid="sa-qerr")
        main.reconcile(capabilities.observer(), "sa-qerr", str(dest), started=None, run=run)
        err = capsys.readouterr().err

        assert "cause  : could not determine" in err, f"the pre-existing honest fallback regressed:\n{err}"
