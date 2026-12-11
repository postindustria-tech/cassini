"""The cloud-init a temporary server boots with (cassini-9rx5.11, moved here by cassini-2i57.5).

`user_data(pool, name)` renders the shipped template
(cassini/fleet/cloud-init.yaml) for one server: its name, the pool's facts,
and the credentials its pool names, read through the command's one reader
(fleet/credentials.py), whether a file or an SSM parameter holds each.
Every create path asks for it: the controller's scale-up
(reconcile._request) and the bake's builder (bake.builder_user_data). It
lived in service.py until the scale-up stopped importing the service.
"""

from __future__ import annotations

import base64
import gzip
import json
import re
import shlex
from importlib import resources
from pathlib import Path

from cassini import labels, manifest, model, reclaim, results, slots
from cassini.fleet import domain, phases, policy
from cassini.fleet.config import FleetConfigError
from cassini.fleet.credentials import Credentials, CredentialUnreadable, credential_label
from cassini.fleet.domain import FLEET_USER, FleetValue, Pool, Provider, Selector

# One DNS label, lowercase: what Tailscale names a node after its hostname,
# and so the only server name its MagicDNS name, and the ssh alias pointing at
# it, can carry unchanged.
_TAILNET_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
# What can sit between the double quotes of the template's key line and stay
# one YAML string: printable ASCII, no space, no quote, no backslash.
_YAML_SAFE_KEY = re.compile(r"[!#-\[\]-~]+")
# One authorized_keys entry as ssh-keygen writes it to a .pub: the key type,
# the base64 blob, and an optional comment of printable ASCII.
_SSH_PUBLIC_KEY = re.compile(
    r"(?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp(?:256|384|521)|sk-(?:ssh-ed25519|ecdsa-sha2-nistp256)@openssh\.com)"
    r" [A-Za-z0-9+/]+={0,3}(?: [ -~]*)?"
)
_PLACEHOLDER = re.compile(
    r"__(HOSTNAME|TAILSCALE_AUTHKEY|SLOT_CAP|AUTHORIZED_KEYS|PROVIDER|IDLE_TIMEOUT_S|MIN_IDLE_SERVERS"
    r"|OWNER_LABEL|LIVE_ROLES|HCLOUD_TOKEN|STAMP_SKEW_S|FLEET_LABEL|EPHEMERAL_VALUE|SEEN_AT_LABEL|BUSY_AT_LABEL"
    r"|POOL_SELECTOR|RECLAIM_RECORD|RUN_ROOTS|BOOT_ID_PATH|SUPERVISOR_LABEL|RUN_ID_LABEL|WID_LABEL|KIND_LABEL"
    r"|FENCE_TTL_S|SLOT_SCRIPT|INTENT_LABEL|GUARD_INTENT|REQUESTED_INTENT|GUARD_ROOTS|CAP_FILE|PULL_MARKER|RUN_RECORDS"
    r"|RECLAIM_OP)__"
)
# Where a fleet server keeps cassini's own slot script: in the copy of
# cassini every run syncs to the fleet user's ~/cassini (sync.push_box_copy,
# main's checkout, srccache.BRANCH), which the box's reaper runs too. The
# idle guard and the reclaim watcher fence the box with it, as the delete
# gate does with the same script piped there (fleet/fence.py), so the three
# share one fence; it is there only once a run has synced
# (cassini-2i57.60).
_BOX_SLOT_SCRIPT = f"/home/{FLEET_USER}/cassini/cassini/slots.py"


def _authorized_keys(pool: Pool, credentials: Credentials) -> str:
    """The runcmd item that writes FLEET_USER's authorized_keys: every key in
    the .pub beside `pool.identity_file`, the key cassini logs in with (for
    an ssm: identity, the .pub fleet/credentials.py writes beside the key,
    first thing here when no probe has yet: cassini-2i57.31).

    One shell command (each key single-quoted) inside one YAML double-quoted
    string (JSON's string syntax is YAML's), so a comment with a quote, a
    colon, or a hash stays text. Raises FleetConfigError naming the file,
    and ParameterUnreadable for an ssm: key that cannot be read and is not
    held in RAM from an earlier command (cassini-2i57.34).
    """
    credentials.write_identity(pool.identity_file)
    pub = Path(pool.identity_file).expanduser()
    pub = pub.with_name(pub.name + ".pub")
    try:
        lines = credentials.read(str(pub), "the public key", required=False).splitlines()
    except CredentialUnreadable as exc:
        raise FleetConfigError(
            f"{exc}: it is the .pub beside pool {pool.name}'s identity_file, and a server that authorizes no key lets "
            f"nobody log in as {FLEET_USER}"
        ) from None
    keys = [line.strip() for line in lines if line.strip() and not line.lstrip().startswith("#")]
    if not keys:
        raise FleetConfigError(f"the public key file {pub} holds no public key")
    for number, key in enumerate(keys, start=1):
        if not _SSH_PUBLIC_KEY.fullmatch(key):
            raise FleetConfigError(f"key {number} in {pub} is not an ssh public key line (type, key, comment)")
    command = (
        "printf '%s\\n' " + " ".join(shlex.quote(key) for key in keys) + f" > /home/{FLEET_USER}/.ssh/authorized_keys"
    )
    return json.dumps(command)


def _guard_token(pool: Pool, credentials: Credentials) -> str:
    """The token the server's idle guard deletes it with (cassini-9rx5.23):
    what the Hetzner pool's `token_file` holds, the fleet-only project's;
    nothing for an AWS pool, whose guard reads its tags from the instance
    metadata and powers off instead (cassini-9rx5.29).

    Raises FleetConfigError naming the setting or the file, never showing
    what the file holds.
    """
    if pool.provider is Provider.AWS:
        return ""
    if pool.token_file is None:
        raise FleetConfigError(
            f"pool {pool.name} sets no `token_file`: each server deletes itself with the token in it once "
            "nothing has used it past its idle timeout, so a server created without one bills until someone "
            "deletes it if the controller stops"
        )
    token = credentials.read(pool.token_file, credential_label(pool, "token_file"))
    if not _YAML_SAFE_KEY.fullmatch(token):
        raise FleetConfigError(
            f"pool {pool.name}: the Hetzner token {credentials.where(pool.token_file)} does not hold one "
            "line with one token (printable characters, no spaces or quotes)"
        )
    return token


# A full-line YAML comment outside every block scalar: at the top level or
# beside a list item. Every block scalar in the template is indented further.
_TEMPLATE_COMMENT = re.compile(r" {0,2}#")


def _without_comments(template: str) -> str:
    """The template without its full-line comments. They explain it to
    whoever reads the repo, a server has no use for them, and EC2 caps
    user_data at 16 KiB (cassini-9rx5.23). The first line, `#cloud-config`,
    is the marker cloud-init reads the format from, and stays; so does every
    line of a block scalar, a script's comments included."""
    first, _, rest = template.partition("\n")
    kept = (line for line in rest.splitlines(keepends=True) if not _TEMPLATE_COMMENT.match(line))
    return first + "\n" + "".join(kept)


# A write_files entry the template marks `encoding: gz+b64` keeps its text
# there as a block scalar, for whoever reads the repo; the server receives it
# gzip-compressed and base64-encoded, as one quoted line, and cloud-init's
# write_files decodes it before it writes the file. cloud-init 24.1, the
# version Ubuntu 24.04 shipped with (commit 49df547305f3,
# cloudinit/config/cc_write_files.py:144-145): `if encoding_type in
# ["gz+base64", "gzip+base64", "gz+b64", "gzip+b64"]: return
# ["application/base64", "application/x-gzip"]`, which extract_contents
# undoes in that order. The idle guard and the reclaim watcher are most of
# what a server receives, and sent as text they no longer fit Hetzner's 32
# KiB with the room its size test keeps (cassini-2i57.60). EC2 receives the
# whole user data gzip-compressed (aws._compressed), where a packed entry
# only grows it, since base64 does not compress: there the entry is sent as
# text, its marker left out.
_PACKED = re.compile(r"^(    encoding: gz\+b64\n)    content: \|\n((?:(?: {6}.*)?\n)*)", re.MULTILINE)


def _packed(text: str, provider: Provider) -> str:
    """`text` with every entry marked `encoding: gz+b64` packed for
    `provider`: its block scalar, its indent removed as YAML reads it (one
    final newline), gzip-compressed with no timestamp, so one render is the
    next, and base64-encoded. For AWS, the block scalar as it is."""

    def pack(match: re.Match[str]) -> str:
        if provider is Provider.AWS:
            return f"    content: |\n{match.group(2)}"
        lines = [line[6:] for line in match.group(2).split("\n")[:-1]]
        body = ("\n".join(lines).rstrip("\n") + "\n").encode()
        data = base64.b64encode(gzip.compress(body, mtime=0)).decode("ascii")
        return f'{match.group(1)}    content: "{data}"\n'

    return _PACKED.sub(pack, text)


def user_data(pool: Pool, name: str, credentials: Credentials | None = None) -> str:
    """The cloud-init a new server called `name` boots with.

    The shipped template (cassini/fleet/cloud-init.yaml, package data so a
    wheel install has it) with the server's name as its hostname, which
    Tailscale takes as the node's MagicDNS name, the auth key read from
    source `pool.tailscale_authkey_file` names (a file or an SSM parameter,
    through `credentials`, the command's own reader; a reader of files only
    when None), the pool's runs_per_server as the slot
    cap, and the keys in `<pool.identity_file>.pub` as FLEET_USER's
    authorized_keys. The idle guard (cassini-9rx5.23) gets the pool's
    provider, its idle timeout, its min_idle_servers, which containers are
    a live run (labels.OWNER and a labels.RUN_SCOPED role, cassini-9rx5.29),
    and, for a Hetzner pool, the token its `token_file` names; its script
    gets the controller's clock skew window (policy.STAMP_SKEW_S), the label
    names it reads, and its pool's selector, so it reads a server's clocks by
    the controller's own rule (cassini-2i57.4). The reclaim watcher
    (cassini-2i57.30) gets the record's name (cassini/reclaim.py), the run
    roots, and the labels of a run's supervisor. Both also get how they
    fence the box (cassini-2i57.60): cassini's own slot script on it, the
    pool's unreachable timeout, and the watcher's operation id; the guard
    gets its draining intent, the run roots, the pull marker's name, and a
    run's records. The template's comments are left out, and on a provider
    that counts the user data as text the two scripts are sent packed
    (_packed). The result
    holds the auth key and that token: it goes into a ServerRequest's
    user_data, whose repr leaves it out, and nowhere else.

    Raises ValueError for a name MagicDNS cannot carry and FleetConfigError
    for a key file that is unset, missing, or holds anything but one key, a
    public key file that is missing or holds no ssh public key, or a Hetzner
    pool whose token file is unset, missing, or holds anything but one
    token. No error shows what a key or token file holds.
    """
    if not _TAILNET_NAME.fullmatch(name):
        raise ValueError(
            f"server name {name!r} is not one lowercase DNS label: Tailscale would name the node "
            "differently, and the fleet's ssh alias would point at nothing"
        )
    if pool.tailscale_authkey_file is None:
        raise FleetConfigError(
            f"pool {pool.name} sets no `tailscale_authkey_file`: a server created without the "
            "auth key never joins the tailnet, and its firewall lets nothing else in"
        )
    credentials = credentials or Credentials()
    source = pool.tailscale_authkey_file
    key = credentials.read(source, credential_label(pool, "tailscale_authkey_file"))
    if not _YAML_SAFE_KEY.fullmatch(key):
        raise FleetConfigError(
            f"the Tailscale auth key {credentials.where(source)} does not hold one line with one key "
            "(printable characters, no spaces or quotes)"
        )
    values = {
        "HOSTNAME": name,
        "TAILSCALE_AUTHKEY": key,
        "SLOT_CAP": str(pool.runs_per_server),
        "AUTHORIZED_KEYS": _authorized_keys(pool, credentials),
        "PROVIDER": pool.provider.value,
        "IDLE_TIMEOUT_S": str(pool.idle_timeout_s),
        "MIN_IDLE_SERVERS": str(pool.min_idle_servers),
        "OWNER_LABEL": f"{labels.OWNER}={labels.OWNER_VALUE}",
        "LIVE_ROLES": f"{labels.ROLE}={','.join(sorted(role.value for role in labels.RUN_SCOPED))}",
        "HCLOUD_TOKEN": _guard_token(pool, credentials),
        "STAMP_SKEW_S": str(policy.STAMP_SKEW_S),
        "FLEET_LABEL": domain.FLEET_LABEL,
        "EPHEMERAL_VALUE": FleetValue.EPHEMERAL.value,
        "SEEN_AT_LABEL": domain.SEEN_AT_LABEL,
        "BUSY_AT_LABEL": domain.BUSY_AT_LABEL,
        "POOL_SELECTOR": Selector.of(FleetValue.EPHEMERAL, pool.name),
        # The reclaim watcher's (cassini-2i57.30): where it records a reclaim,
        # which the client reads beside a run's directory, and the labels it
        # finds a run's supervisor and names the run by.
        "RECLAIM_RECORD": reclaim.RECORD_NAME,
        "RUN_ROOTS": f"{model.RUN_ROOT} {model.SLICE_ROOT}",
        "BOOT_ID_PATH": reclaim.BOOT_ID_PATH,
        "SUPERVISOR_LABEL": f"{labels.ROLE}={labels.Role.SUPERVISOR.value}",
        "RUN_ID_LABEL": labels.RUN_ID,
        "WID_LABEL": labels.WID,
        "KIND_LABEL": labels.KIND,
        # How the guard and the watcher fence the box (cassini-2i57.60): for
        # the gate's own time, the pool's unreachable timeout, with cassini's
        # own slot script, under the watcher's operation id for its fence.
        "FENCE_TTL_S": str(pool.timeouts.unreachable_s),
        "SLOT_SCRIPT": _BOX_SLOT_SCRIPT,
        "RECLAIM_OP": reclaim.FENCE_OP,
        # What the guard records and reads before it deletes the server: its
        # intent (domain.py), a create's intent it may write over, the run
        # roots, the slot cap's file in the first, the pull marker a client
        # leaves in a run root, and a run's records, the one it writes when
        # it starts, then the one it writes when it ends (manifest.py).
        "INTENT_LABEL": domain.INTENT_LABEL,
        "GUARD_INTENT": domain.intent_label(phases.Intent.DRAINING, domain.GUARD_OP),
        "REQUESTED_INTENT": phases.Intent.REQUESTED.value,
        "GUARD_ROOTS": f"{model.RUN_ROOT} {model.SLICE_ROOT}",
        "CAP_FILE": f"{slots.SLOTS_DIR}/{slots.CAP_NAME}",
        "PULL_MARKER": results.pull_marker_name("%s"),
        "RUN_RECORDS": f"{manifest.RUN_STARTED_NAME} {manifest.MANIFEST_NAME}",
    }
    template = _without_comments(resources.files("cassini.fleet").joinpath("cloud-init.yaml").read_text())
    for placeholder in values:
        if template.count(f"__{placeholder}__") != 1:
            # A packaging defect, not configuration: a key substituted twice
            # lands outside its 0600 file, and one never substituted leaves
            # a server that cannot join.
            raise RuntimeError(f"cassini/fleet/cloud-init.yaml must hold __{placeholder}__ exactly once")
    # One pass, so a substituted value that happens to spell a placeholder
    # (a key comment) is never substituted again. The scripts are packed
    # after it, with their rendered values in them.
    return _packed(_PLACEHOLDER.sub(lambda match: values[match.group(1)], template), pool.provider)
