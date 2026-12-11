"""The fleet's vocabulary has one owner each (cassini-2i57.4).

The review of feature/fleet (AR-07, DRY-04/05/10/11, CON-04/05/06) found
the fleet's words spelled where they were used: each selector built by its
own f-string (`read_again` listed with a copy of the snapshot's, so a drift
would have judged a different set of servers before a delete), the
`<pool>-<n>` grammar parsed three ways, the provider's `"reclaimed"` compared
as a literal in service.py (a rename in aws.py would have made a run wait
out its timeout on a dead spot server), and a pool's limits read and
compared in every module. Same bug class as cassini-9rx5.46, where one
server's state was read two ways.

Now domain.py owns the words (domain.Selector, domain.labelled, the alias)
and policy.py the rules over them (the name grammar, room, the provisioning
window). Two guards keep a copy from coming back, each over every module
under cassini/fleet/ (tests/package_scan.py) and each with an empty
allowlist:

- no f-string builds a selector, and no `re.escape` builds a name pattern,
  outside domain.py and policy.py;
- a pool's `max_servers` and `provision_timeout_s` are read only in
  domain.py, policy.py and config.py. A dict entry that renders the
  setting under its own name (`"max_servers": pool.max_servers`, the JSON
  of `cassini fleet status`) is a display, not a reading, and is skipped;
  a comparison, arithmetic, or a local copy is not.

The status words `"reclaimed"` and `"off"` were a third guard here, with
domain.py their owner. cassini-2i57.23 moved them to the adapters, each of
which maps its provider's words to the fleet's neutral ones (fleet/phases.py),
and tests/test_guards_fleet_provider_status_words.py now guards every
provider word (the page's invariant 11). cassini/main.py's
ReconcileState.RECLAIMED is the run-state contract, another vocabulary.

The behaviour each owner carries is pinned elsewhere: the selectors by
every CLI suite, the limits
by tests/test_fleet_pools.py and the --fleet-wait 0 table there. AST, not
text: a comment or docstring may name any of these freely.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

from cassini.fleet import domain
from tests.package_scan import PKG, modules, plant, rel

FLEET = PKG / "fleet"
# The owners: domain.py the words, policy.py the rules over them.
_OWNERS = frozenset({"fleet/domain.py", "fleet/policy.py"})
# A name that holds a label key, a label value, or a selector.
_VOCABULARY_NAME = re.compile(r"(_LABEL|_VALUE|_SELECTOR)$")
_SETTINGS = frozenset({"max_servers", "provision_timeout_s"})
_SETTINGS_READERS = frozenset({"fleet/domain.py", "fleet/policy.py", "fleet/config.py"})


# The fleet's label keys as they are written: `cassini.pool=` spelled in an
# f-string is a selector term as surely as `{POOL_LABEL}=` is.
_LABEL_KEYS = tuple(sorted(value for name, value in vars(domain).items() if name.endswith("_LABEL")))


def _name_of(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _fleet_word(node: ast.expr) -> bool:
    """A name that holds one of the fleet's label keys, label values, or
    selectors: bare, as each module imports them from domain, or through the
    domain module. A container label (`labels.OWNER_VALUE`, cassini/labels.py)
    is another vocabulary."""
    if isinstance(node, ast.Attribute) and _name_of(node.value) != "domain":
        return False
    return _VOCABULARY_NAME.search(_name_of(node)) is not None


def _selector_spellings(source: str) -> list[tuple[int, str]]:
    """(line, what) for each f-string that builds a selector term, and each
    re.escape call. A selector term formats a fleet label key, value, or
    selector name, or follows literal text ending in a fleet label key and
    `=` (`cassini.pool={pool}`)."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.JoinedStr):
            parts = node.values
            for i, part in enumerate(parts):
                if not isinstance(part, ast.FormattedValue):
                    continue
                before = parts[i - 1] if i else None
                term = isinstance(before, ast.Constant) and str(before.value).endswith(
                    tuple(f"{key}=" for key in _LABEL_KEYS)
                )
                if term or _fleet_word(part.value):
                    found.append((node.lineno, ast.unparse(node)))
                    break
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "escape"
            and _name_of(node.func.value) == "re"
        ):
            found.append((node.lineno, ast.unparse(node)))
    return sorted(found)


def _settings_reads(source: str) -> list[tuple[int, str]]:
    """(line, what) for each read of a pool's max_servers or
    provision_timeout_s, except a dict entry rendering it under its own name."""
    tree = ast.parse(source)
    displayed: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values, strict=True):
                if (
                    isinstance(key, ast.Constant)
                    and isinstance(value, ast.Attribute)
                    and value.attr in _SETTINGS
                    and key.value == value.attr
                ):
                    displayed.add(id(value))
    return sorted(
        (node.lineno, ast.unparse(node))
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute)
        and node.attr in _SETTINGS
        and isinstance(node.ctx, ast.Load)
        and id(node) not in displayed
    )


def _offenders(root: Path, scan, exempt: frozenset[str]) -> list[str]:
    return [
        f"{rel(path, root)}:{line} {what}"
        for path in modules(root / "fleet")
        if rel(path, root) not in exempt
        for line, what in scan(path.read_text())
    ]


def test_no_fleet_module_but_the_owners_builds_a_selector_or_a_name_pattern():
    offenders = _offenders(PKG, _selector_spellings, _OWNERS)
    assert not offenders, (
        "build a selector with domain.Selector.of(kind, pool) and test labels with domain.labelled(); "
        "parse a server name with policy.server_number():\n  " + "\n  ".join(offenders)
    )


def test_a_pools_limits_are_read_only_by_the_domain_the_policy_and_the_configuration():
    offenders = _offenders(PKG, _settings_reads, _SETTINGS_READERS)
    assert not offenders, (
        "ask policy (room, growable, the provisioning window) through the facts domain builds "
        "(domain.pool_facts, domain.created_facts, Pool.timeouts):\n  " + "\n  ".join(offenders)
    )


def test_each_owner_still_holds_what_the_guards_point_to():
    """The guards name these owners in their messages; a rename would leave
    them pointing at nothing."""
    domain = (FLEET / "domain.py").read_text()
    policy = (FLEET / "policy.py").read_text()
    for name in ("class Selector", "def labelled"):
        assert name in domain, name
    for name in ("def server_number", "def room", "def growable", "def within_provisioning"):
        assert name in policy, name


# --- meta-tests ---------------------------------------------------------------


def test_meta_every_selector_and_name_pattern_the_fleet_had_is_caught():
    """Positive: the shapes bake.py, reconcile.py and service.py had."""
    source = (
        'a = f"{FLEET_LABEL}={IMAGE_VALUE},{POOL_LABEL}={pool}"\n'
        'b = provider.list_servers(f"{EPHEMERAL_SELECTOR},{POOL_LABEL}={pool.name}")\n'
        'c = f"cassini.fleet=builder,cassini.pool={pool}"\n'
        'd = re.fullmatch(re.escape(pool.name) + r"-[0-9]+", name)\n'
        'e = f"labelled {FLEET_LABEL}={BUILDER_VALUE}"\n'
        'f = f"{domain.FLEET_LABEL}={kind}"\n'
    )
    assert [line for line, _ in _selector_spellings(source)] == [1, 2, 3, 4, 5, 6]


def test_meta_a_message_naming_a_pool_is_not_a_selector():
    """Negative: prose that names a pool, a flag or an environment variable
    given a value, and a container label (cassini/labels.py's, rendered into
    the idle guard's config)."""
    source = (
        'a = f"pool {pool.name} holds {held} of max_servers {pool.max_servers}"\n'
        'b = f"{name} in pool {pool}: {why}"\n'
        'c = f"--exclude={path}"\n'
        'd = f"CREATIVE_AGENT_GHCR_IMAGE={CREATIVE_AGENT_GHCR} bash x.sh build"\n'
        'e = f"{labels.OWNER}={labels.OWNER_VALUE}"\n'
    )
    assert _selector_spellings(source) == []


def test_meta_a_limit_compared_or_copied_is_caught_and_a_display_is_not():
    """Positive: the comparison service.growable made, the copy
    service._coming made, and arithmetic. Negative: the display entry of
    `cassini fleet status --json`."""
    caught = (
        "ok = held[pool.name] < pool.max_servers\n"
        "grace = c.pool.provision_timeout_s if c.pool is not None else 0\n"
        "room = pool.max_servers - len(servers)\n"
        "shown = {'max_servers': pool.max_servers, 'provision_timeout_s': pool.provision_timeout_s}\n"
        "renamed = {'limit': pool.max_servers}\n"
    )
    assert [line for line, _ in _settings_reads(caught)] == [1, 2, 3, 5]


def test_meta_the_scans_read_a_fleet_subpackage(tmp_path):
    """Every guard reads the fleet recursively: an offence planted in
    `fleet/aws/listing.py` is found, and an owner's exemption does not cover
    a same-named file in a subpackage."""
    root = plant(
        tmp_path,
        {
            "fleet/aws/listing.py": 'x = f"{FLEET_LABEL}={v}"\nz = pool.max_servers\n',
        },
    )
    assert [o.split(" ")[0] for o in _offenders(root, _selector_spellings, _OWNERS)] == ["fleet/aws/listing.py:1"]
    assert _offenders(root, _settings_reads, _SETTINGS_READERS) == ["fleet/aws/listing.py:2 pool.max_servers"]
