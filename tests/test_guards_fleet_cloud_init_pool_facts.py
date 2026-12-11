"""The fleet cloud-init holds no per-pool fact as a literal (cassini-9rx5.6).

The template once wrote `echo 2` into the slot cap and authorized one public
key by value, so a pool sized for three runs, or one logging in with another
key, booted servers that refused a run or a login. Both now come from the
pool (service.user_data(): runs_per_server and `<identity_file>.pub`). This
guard keeps a literal from coming back in a later edit; the behaviour itself
is pinned by tests/test_fleet_cloud_init.py.
"""

from __future__ import annotations

import re
from importlib import resources

# A public key by value: an OpenSSH key type followed by its base64 blob.
_LITERAL_KEY = re.compile(
    r"(?:ssh-(?:ed25519|rsa|dss)|ecdsa-sha2-nistp\d+|sk-[a-z0-9-]+@openssh\.com)\s+AAAA[A-Za-z0-9+/]"
)
# Any write of a number into the slot cap file, however it is spelled.
_LITERAL_CAP = re.compile(r"\b\d+\s*['\"]?\s*>{1,2}\s*\S*\.slots/\.cap\b")


def _offences(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if not line.lstrip().startswith("#") and (_LITERAL_KEY.search(line) or _LITERAL_CAP.search(line))
    ]


def test_the_shipped_template_holds_no_literal_key_or_slot_cap():
    template = resources.files("cassini.fleet").joinpath("cloud-init.yaml").read_text()
    assert not _offences(template), _offences(template)


def test_the_guard_catches_a_literal_key_and_cap():
    """Positive: the two forms the template once had."""
    old = (
        '  - echo "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIN4hu0NYGB4usWNMzYEOKwU9Adw4 cassini-fleet" > keys\n'
        "  - echo 2 > /srv/sa-runs/.slots/.cap\n"
    )
    assert len(_offences(old)) == 2


def test_the_guard_passes_the_placeholders():
    """Negative: the rendered-from-the-pool forms are not literals."""
    assert _offences("  - __AUTHORIZED_KEYS__\n  - echo __SLOT_CAP__ > /srv/sa-runs/.slots/.cap\n") == []


def test_the_guard_catches_the_spellings_a_narrow_pattern_would_miss():
    """Regex slip: another key type, a security key, printf, an append, a
    quoted number, and the sa-tests tree."""
    variants = (
        "  - printf 'ecdsa-sha2-nistp256 AAAAE2VjZHNhLXNoYTItbmlzdHAyNTY= x' > keys\n"
        "  - echo 'sk-ssh-ed25519@openssh.com AAAAGnNrLXNzaC1lZDI1NTE5QG9wZW5zc2guY29t x' >> keys\n"
        "  - printf '3' >> /srv/sa-tests/.slots/.cap\n"
        '  - echo "4">/srv/sa-runs/.slots/.cap\n'
    )
    assert len(_offences(variants)) == 4
