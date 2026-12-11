"""The one place a test builds a daemon capability.

`ruff check` refuses `daemon.observer()` and `daemon.mutator()` outside the
entry points that build them once per invocation (TID251, cassini-ry7g.3). A
test is its own entry point, so it builds a capability here, as
`capabilities.observer()` or `capabilities.mutator()`, and this module carries
the tests' single marker.

These are the factories themselves, bound when this module is imported, so a
test that patches `daemon.observer` to count what an entry point builds still
reaches the real one from here.
"""

from __future__ import annotations

from cassini.daemon import builder, mutator, observer  # noqa: TID251

__all__ = ["builder", "mutator", "observer"]
