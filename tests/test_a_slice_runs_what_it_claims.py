"""A slice that executed nothing must not report success.

    cassini test bdd tests/bdd/test_uc006_...py   ->  24 skipped in 0.09s, exit=0
    saci  test bdd tests/bdd/test_uc006_...py     ->  24 passed  in 39.72s

Same worktree, same commit, no edits. A false GREEN, which is the worst kind: a
red run gets looked at.

## Cause — a deleted dict, not a missing feature

2d04f87 deleted the slice env together with run_slice; 8223d58 reintroduced the
raw `docker run` executor without it. The old dict (b5acef7:sa_cli/main.py:522):

    ENCRYPTION_KEY, GEMINI_API_KEY, ADCP_TESTING, ADCP_AUTH_TEST_MODE,
    PYTHONPYCACHEPREFIX          always
    DATABASE_URL                 when the suite is not `unit`
    BDD_E2E_ENABLED=false        when the suite is `bdd`

Today `run_slice_supervised` emits `-e HOME=` plus `BoxFacts.env`, and
salesagent's profile declares no `[tool.cassini.env]` at all — so `repo_env` is
`{}` for the only repo that uses it. The tests then skip themselves for want of
configuration and the slice exits 0.

The fossil is still in the tree: `ENCRYPTION_KEY` at cassini/main.py:79 is a
module constant with ZERO readers. ruff's F rules do not flag unused module-level
constants, so nothing said so.

## Two halves, and the second is the one that lasts

Restoring the variables fixes today. It does not stop a THIRD executor losing
them again, and it does not survive a DB outage, a renamed container or a
malformed DSN — each of which silently returns every slice to green. So the
durable half is: a slice that COLLECTED tests and EXECUTED none is a failure,
whatever the reason.

That is the same defect this codebase keeps finding — an unobserved result
indistinguishable from a good one. Zero executed reads exactly like all passed.
"""

from __future__ import annotations

import pytest

from cassini import lifecycle, main, profile

# MEASURED, and it contradicts the ticket. cassini-qay.11 warns that "the old DSN
# used db adcp_test; the profile declares adcp. A naive re-derivation gets it
# wrong." Checked against the running sidecar instead of trusting it:
#
#   POSTGRES_DB=adcp, and `select datname from pg_database` returns
#   postgres, adcp — there is no adcp_test.
#
# `adcp_test` is the GITHUB ACTIONS database (.github/workflows/ci.yml) and a
# local agent-db helper. A slice runs against the COMPOSE sidecar, which is
# `adcp` — exactly what the profile declares, and what
# docker-compose.multi-tenant.yml:64 uses.
#
# So the trap runs the other way: copying the old DSN forward points at a
# database that does not exist. The ticket's warning was true of the environment
# the old code targeted and is stale for this one.
SIDECAR_DB = "adcp"

ALWAYS = ("ENCRYPTION_KEY", "GEMINI_API_KEY", "ADCP_TESTING", "ADCP_AUTH_TEST_MODE", "PYTHONPYCACHEPREFIX")


def _salesagent() -> profile.Profile:
    """The shipped salesagent profile, via the real accessor.

    `profile.shipped()` rather than a hand-built Profile: the point is what the
    repo's own declaration contains, and constructing one here would assert my
    belief about it instead.
    """
    return next(p for p in profile.shipped() if p.name == "salesagent")


class TestTheSliceGetsItsConfiguration:
    def test_the_salesagent_profile_declares_the_env_a_slice_needs(self) -> None:
        """FAILS TODAY: salesagent.toml has no [tool.cassini.env] table at all.

        The channel exists and is already carried to the box on the supervisor's
        argv — profile.env -> BoxFacts.env -> repo_env -> `-e` flags. Nothing was
        broken; a dict was deleted and never re-declared.
        """
        env = dict(_salesagent().env or {})
        missing = [k for k in ALWAYS if k not in env]
        assert not missing, (
            f"a slice runs without {missing}; the tests skip themselves for want of configuration "
            f"and the slice exits 0 — 24 skipped in 0.09s reported as success"
        )

    def test_a_bdd_slice_disables_the_live_e2e_stack_and_others_do_not(self) -> None:
        """BDD_E2E_ENABLED=false selects in-process transports — for bdd ONLY.

        Without it a bdd slice tries to reach a live stack that a SLICE never
        starts, and every scenario fails on an unreachable server — which is how
        cassini-qay.12's incident produced 2086 identical failures.

        Asserted on the SUITE-RESOLVED env, not the flat profile table. An
        earlier draft of this test read profile.env directly and so demanded a
        flat design — which would have handed BDD_E2E_ENABLED to `unit` as well.
        The review caught that; the fix is per-suite by construction.
        """
        prof = _salesagent()
        assert main.box_facts(prof, "bdd").env.get("BDD_E2E_ENABLED") == "false"
        assert "BDD_E2E_ENABLED" not in main.box_facts(prof, "unit").env
        assert "BDD_E2E_ENABLED" not in main.box_facts(prof, "integration").env

    def test_the_database_url_is_DERIVED_from_the_sidecar_that_started(self) -> None:
        """The DSN is built where the sidecar is, not declared in TOML.

        A literal DSN in the profile would re-declare the user, password and host
        that [tool.cassini.db] already owns — two sources of truth for one set of
        credentials, which profile.py's own docstring names as the disease it
        exists to end. It would also let a DSN name a database nobody started.

        So this asserts the profile does NOT carry it, and that the derivation
        names the database the sidecar actually creates. Verified against a
        running sidecar: POSTGRES_DB=adcp, and pg_database holds only `postgres`
        and `adcp`. The ticket's `adcp_test` is the GitHub Actions database.
        """
        assert "DATABASE_URL" not in (_salesagent().env or {}), (
            "the DSN is declared in TOML; it must be derived from the DbFacts that started "
            "the sidecar, or it can name a database nobody started"
        )
        import inspect

        src = inspect.getsource(lifecycle.plan_slice)
        assert "DATABASE_URL" in src, "nothing derives a DSN for a slice that needs a database"
        assert "facts.db" in src, "the DSN does not take its database from the facts that started the sidecar"
        assert "adcp_test" not in src, "adcp_test is the GitHub Actions database, not the sidecar's"


class TestASliceThatRanNothingIsNotGreen:
    """The durable half. Restoring the variables fixes today; this fixes the class."""

    @pytest.mark.parametrize(
        ("collected", "executed", "ok"),
        [
            (24, 24, True),  # a real run
            (24, 0, False),  # THE BUG: collected, executed none, exited 0
            (0, 0, False),  # nothing collected at all is also not a pass
            (5966, 5966, True),  # a large real run
        ],
    )
    def test_a_slice_is_only_green_if_it_executed_what_it_collected(
        self, collected: int, executed: int, ok: bool
    ) -> None:
        """FAILS TODAY: no such check exists anywhere.

        Asserted on the DECISION rather than on pytest's output format, so a
        change of reporter cannot quietly disable it.
        """
        assert hasattr(lifecycle, "slice_result_is_trustworthy"), (
            "nothing decides whether a slice's exit code may be believed"
        )
        assert lifecycle.slice_result_is_trustworthy(collected=collected, executed=executed) is ok
