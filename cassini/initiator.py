"""Billing metadata only: a stable cloud-label identifier and canonical mapping.

No authorization code reads this identity. A system identity is explicit;
an absent canonical user stays unknown instead of guessing an OS login.
"""

import hashlib
import unicodedata
from dataclasses import dataclass


@dataclass(frozen=True)
class Initiator:
    identifier: str
    canonical: str
    source: str


def of(canonical: str | None, *, source: str = "configured") -> Initiator | None:
    if canonical is None:
        return None
    if not isinstance(canonical, str):
        raise ValueError("canonical billing identity must be a string")
    value = unicodedata.normalize("NFC", canonical.strip())
    if not value or len(value) > 320 or any(ord(char) < 32 or char == "," for char in value):
        raise ValueError(
            "billing_identity must be a nonempty canonical identity of at most320 characters without controls/commas"
        )
    return Initiator("u-" + hashlib.sha256(value.encode()).hexdigest()[:60], value, source)


def system(name: str) -> Initiator:
    value = of("system:" + name, source="system")
    assert value is not None
    return value
