"""Controller observation leases expire independently of workload placement."""

from datetime import datetime, timedelta, timezone

import pytest

from cassini.fleet import policy

NOW = datetime(2026, 12, 3, 12, tzinfo=timezone.utc)
TIMEOUTS = policy.Timeouts(idle_s=1800, unreachable_s=3600, provision_s=900)


def expiry(*, age=7200, seen=None, owned=True, permanent=False, now=NOW):
    facts = policy.ControlFacts(
        owned=owned, permanent=permanent, created_at=NOW - timedelta(seconds=age), observed_at_stamp=seen
    )
    return policy.control_expiry(facts, TIMEOUTS, now)


def test_last_controller_observation_owns_the_deadline():
    seen = policy.stamp_label(NOW - timedelta(minutes=45))
    verdict = expiry(seen=seen)
    assert verdict.action is policy.Action.KEEP
    assert verdict.due_at == NOW + timedelta(minutes=15)


@pytest.mark.parametrize(
    "offset,expected", [(-1, policy.Action.KEEP), (0, policy.Action.DELETE), (1, policy.Action.DELETE)]
)
def test_exact_lease_deadline(offset, expected):
    seen = policy.stamp_label(NOW - timedelta(hours=1))
    verdict = expiry(seen=seen, now=NOW + timedelta(seconds=offset))
    assert verdict.action is expected
    assert not verdict.archive and not verdict.snapshot


@pytest.mark.parametrize("seen", [None, "garbage", policy.stamp_label(NOW + timedelta(days=1))])
def test_missing_or_untrusted_controller_stamp_cannot_extend_lifetime(seen):
    verdict = expiry(age=7200, seen=seen)
    assert verdict.action is policy.Action.DELETE
    assert verdict.due_at == NOW - timedelta(hours=1)


def test_new_worker_has_a_full_timeout_before_any_observation():
    verdict = expiry(age=300)
    assert verdict.action is policy.Action.KEEP
    assert verdict.due_at == NOW + timedelta(minutes=55)


@pytest.mark.parametrize("owned,permanent", [(False, False), (False, True), (True, True)])
def test_permanent_and_foreign_resources_never_expire(owned, permanent):
    assert expiry(owned=owned, permanent=permanent).action is policy.Action.KEEP


def test_observation_cannot_make_an_instance_older_than_its_provider_identity():
    verdict = expiry(age=300, seen=policy.stamp_label(NOW - timedelta(days=1)))
    assert verdict.action is policy.Action.KEEP
    assert verdict.due_at == NOW + timedelta(minutes=55)
