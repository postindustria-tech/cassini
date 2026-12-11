"""cassini-fcfa: a slice the reaper removed at its TTL said "exit 137, usually
the kernel's OOM-killer" instead of "reaped at its TTL".

WHAT WAS ACTUALLY OBSERVED (salesagent, 2026-11-21). Two BDD slices of ~4900
nodeids each died with exit 137 at about one hour, and the second had the box
to itself. Nothing was short of memory. A slice's tests container expires one
hour after it starts (labels.TTL_BY_ROLE), and reaper.plan() condemns an
expired run-scoped container whether or not it is still running. So any launch
on the box, or the */15 `cassini reap` cron, ran `docker rm -f` on a slice that
was still working. The rm is a SIGKILL, the inspect that follows finds no
container, and the only sentence the caller got was signal_death()'s OOM guess.

The owner's ruling is that the 1h TTL is correct and stays: slices should be
smaller. The defect is the report. The supervisor outlives the slice, so it
can compare the time the slice died against the slice's expiry. Since
cassini-rmo4.2 that expiry is the one the reaper derives, the slice's own
State.StartedAt plus its TTL, and the supervisor reads that start from Docker
while the slice runs: the container is gone by the time anything could ask it
afterwards.

Driven through the real supervisor.run() and the real run_slice_supervised(),
then read back through main.reconcile(). That is the path the caller sees: what
the supervisor writes is what `cassini status` says.

cassini-5zqh: the daemon is a replay of scenario slice-supervised, recorded
against a real one (`python tests/capture.py --scenario slice-supervised`) and
answered to the real docker CLI. Each death is a real one: `rm -f` from
another process while the slice runs (the reaper's own verb), a cgroup OOM
kill at a lowered ceiling, a SIGKILL from outside that leaves the container,
and an ordinary exit 1.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from cassini import labels, main, manifest, results, runtime, supervisor
from tests import capabilities
from tests import engine_replay as er
from tests import engine_scenarios as sc
from tests.test_a_slice_record_is_not_reported_as_a_full_run import _finished_run, _local_run_remote

WID = sc.SUPERVISED_WID
RUN_ID = sc.SUPERVISED_RUN_ID


@pytest.fixture
def a_box(monkeypatch, tmp_path):
    """A box whose daemon gave one recorded slice death. Returns a function
    that runs one slice through the real supervisor against it and returns its
    manifest, plus what reconcile() printed."""
    launched: list[dict] = []

    def drive(*, case: str, ttl: timedelta, capsys=None):
        # The TTL is policy (labels.TTL_BY_ROLE), so the test moves the policy
        # rather than the clock: a zero TTL is a slice that outlived its
        # expiry by the time it died, and `_well_inside()` is one that died
        # well inside it. The replay's key normalises the stamped label, so
        # either matches the recording.
        monkeypatch.setitem(labels.TTL_BY_ROLE, labels.Role.SLICE, ttl)
        config = tmp_path.parent / f"{tmp_path.name}-docker-config"
        config.mkdir(exist_ok=True)
        with (
            er.replayed(
                monkeypatch,
                "slice-supervised",
                case,
                subst=sc.tmp_subst(str(tmp_path)),
                config_dir=str(config),
            ) as replay,
            sc.slice_stand_ins(case),
        ):
            supervisor.run(
                observer=capabilities.observer(),
                mutator=capabilities.mutator(),
                **sc.supervised_kwargs(case, str(tmp_path)),
            )
        launched.extend(replay.served_creates())
        recorded = manifest.read_unchecked(str(tmp_path))
        assert recorded is not None, "the supervisor wrote no manifest at all"

        # reconcile() reads the manifest over its own remote path; run it
        # locally against the same directory, as the neighbour suite does.
        monkeypatch.setattr(main.repo, "repo_root", lambda: str(tmp_path))
        monkeypatch.setattr(runtime, "_run_remote", _local_run_remote)
        monkeypatch.setattr(results.sync, "rsync_pull", lambda remote, local: remote.endswith(manifest.MANIFEST_NAME))
        if capsys is not None:
            capsys.readouterr()
        report = main.reconcile(
            capabilities.observer(), WID, str(tmp_path), started=None, run=_finished_run(run_id=RUN_ID, wid=WID)
        )
        err = capsys.readouterr().err if capsys is not None else ""
        return recorded, report, err

    drive.launched = launched  # type: ignore[attr-defined]
    return drive


def _derived_expiry(case: str) -> str:
    """The expiry the reaper derives for the slice of recorded case `case`:
    its real State.StartedAt, as the supervisor read it while the slice ran,
    plus the slice's TTL (cassini-rmo4.2). The container is gone by the time
    the record is written, so this is the only evidence the verdict rests on."""
    return (sc.supervised_start(case) + labels.TTL_BY_ROLE[labels.Role.SLICE]).isoformat()


def _well_inside(case: str) -> timedelta:
    """A slice TTL the recorded slice died well inside of, whenever this runs.

    The supervisor times the death on its own clock, which in a replay is
    today's, while the start is the one recorded. So "inside the hour" is a
    TTL an hour longer than the time since that start, which moves the policy
    rather than the clock, as every case here does."""
    return datetime.now(timezone.utc) - sc.supervised_start(case) + timedelta(hours=1)


class TestASliceKilledPastItsExpiryIsReportedAsReapedAtItsTtl:
    def test_the_record_says_the_slice_was_reaped_at_its_ttl(self, a_box):
        recorded, _report, _err = a_box(case="reaped", ttl=timedelta(0))

        assert recorded.reaped_at_ttl is True, (
            f"a slice SIGKILLed after its own derived expiry passed was not recorded as reaped at its TTL: {recorded!r}"
        )
        assert recorded.slice_expires_at == _derived_expiry("reaped"), (
            f"the record does not carry the expiry derived from the slice's own start: {recorded!r}"
        )

    def test_the_caller_is_told_the_ttl_and_to_split_the_slice(self, a_box, capsys):
        _recorded, report, err = a_box(case="reaped", ttl=timedelta(0), capsys=capsys)

        assert "TTL" in err, f"a slice reaped at its TTL never said so:\n{err}"
        assert _derived_expiry("reaped") in err, f"the expiry the slice was reaped at is not named:\n{err}"
        assert "split" in err.lower(), f"the caller is not told what to do about it (split the slice):\n{err}"
        assert "OOM-killer" not in err, (
            f"a slice the reaper removed at its TTL was still blamed on the kernel's OOM-killer:\n{err}"
        )
        assert report.outcome is main.Outcome.INDETERMINATE, (
            f"a reaped slice graded nothing, so it has no test verdict: {report.outcome}"
        )

    def test_the_supervisor_log_says_it_too(self, a_box, capsys):
        """The supervisor's own output is the box-side record a human reads
        with `cassini logs`; it should not need the manifest to say what
        happened."""
        a_box(case="reaped", ttl=timedelta(0))
        out = capsys.readouterr().out

        assert "TTL" in out and "split" in out.lower(), f"the supervisor's own log never names the TTL:\n{out}"

    def test_the_record_names_the_derived_expiry_and_not_the_label(self, a_box):
        """cassini-rmo4.2, the Done-when line "a label does not decide a
        slice's expiry": the replayed create stamps a label from today's
        clock, while the verdict and the expiry it names come from the start
        Docker recorded for the slice, exactly as the reaper reads it."""
        recorded, _report, _err = a_box(case="reaped", ttl=timedelta(0))
        stamped = a_box.launched[-1]["Labels"][labels.EXPIRES]

        assert recorded.reaped_at_ttl is True, recorded
        assert recorded.slice_expires_at != stamped, (
            f"the record names the stamped label {stamped!r}, not the slice's derived expiry: {recorded!r}"
        )


class TestEveryOtherDeathKeepsItsOwnReading:
    """Non-vacuity. Only a SIGKILL that arrived after the expiry is the
    reaper's; anything else must read exactly as it did before."""

    def test_a_kill_well_inside_the_ttl_is_not_blamed_on_it(self, a_box, capsys):
        recorded, _report, err = a_box(case="reaped", ttl=_well_inside("reaped"), capsys=capsys)

        assert recorded.reaped_at_ttl is False, (
            f"a slice killed long before its expiry was attributed to the TTL anyway: {recorded!r}"
        )
        assert "TTL" not in err, f"a kill inside the hour was blamed on the TTL:\n{err}"
        assert "SIGKILL" in err, f"the signal itself stopped being named:\n{err}"

    def test_a_kill_docker_blames_on_the_memory_ceiling_is_not_the_ttl(self, a_box, capsys):
        """OOMKilled=true is docker's own answer about who killed it. A
        container the reaper removed cannot be inspected at all, so an inspect
        that answered `true` rules the reaper out, whatever the clock says."""
        recorded, _report, err = a_box(case="oom", ttl=timedelta(0), capsys=capsys)

        assert recorded.reaped_at_ttl is False, f"docker blamed the ceiling and the record blamed the TTL: {recorded!r}"
        assert "OOMKilled" in err, err
        assert "TTL" not in err, f"a cgroup kill was reported as a TTL reap:\n{err}"

    def test_a_kill_that_left_its_container_behind_is_not_the_reaper(self, a_box, capsys):
        """The reaper's signature is that the container is GONE: its `rm -f`
        removes it, so the inspect that follows finds nothing. A kernel
        OOM-killer kill after the hour leaves the container in place, and
        docker can still describe it (OOMKilled=false: the host killer, not the
        cgroup). The clock alone cannot tell the two apart; the container can."""
        recorded, _report, err = a_box(case="killed", ttl=timedelta(0), capsys=capsys)

        assert recorded.reaped_at_ttl is False, (
            f"a kill that left its container behind was blamed on the reaper because the clock was past "
            f"the expiry: {recorded!r}"
        )
        assert "TTL" not in err, f"a kill the reaper did not deliver was reported as a TTL reap:\n{err}"

    def test_an_ordinary_failure_makes_no_claim_about_the_ttl(self, a_box):
        recorded, _report, _err = a_box(case="exit-1", ttl=timedelta(0))

        assert recorded.reaped_at_ttl is None, (
            f"a slice that exited 1 on its own was given a verdict about being reaped: {recorded!r}"
        )

    def test_a_record_written_before_the_field_existed_claims_nothing(self):
        got = manifest.from_dict({"run_id": "run-OLD", "wid": WID, "suites": ["bdd"], "exit_code": 137, "kind": "test"})

        assert got is not None, "an old manifest must still load; every field here is additive"
        assert got.reaped_at_ttl is None and got.slice_expires_at is None, (
            f"a manifest that never recorded a TTL verdict was given one: {got!r}"
        )
