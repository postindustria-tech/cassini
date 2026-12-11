"""`lifecycle.py` is handed a mutator and never an observer (cassini-ry7g.2).

docs/architecture/daemon-boundary.md, design step 4 and invariant 4: the
module that creates and removes decides from observations it is handed, so
nothing in its scope can produce one. A procedure that must read after it
writes is sequenced by a module that holds both capabilities (`kill.py`,
`reap.py`, `slices.py`, `sidecar.py`, `launch.py`, `images.py`).

No lint rule can say "this module may not take a `daemon.Observer`", so this
reads lifecycle's own signatures: no function or class in it accepts or holds
an observer. That it builds no capability at import is
tests/test_capabilities_are_built_once_and_handed_down.py's to check.
"""

from __future__ import annotations

import dataclasses
import inspect
from collections.abc import Callable

from cassini import daemon, lifecycle


def _takes_an_observer(fn: Callable[..., object]) -> list[str]:
    """The parameters of `fn` whose resolved annotation is `daemon.Observer`."""
    signature = inspect.signature(fn, eval_str=True)
    return [name for name, p in signature.parameters.items() if p.annotation is daemon.Observer]


def _own_functions(module: object) -> list[tuple[str, Callable[..., object]]]:
    return [
        (name, fn)
        for name, fn in inspect.getmembers(module, inspect.isfunction)
        if fn.__module__ == getattr(module, "__name__", None)
    ]


def test_no_lifecycle_function_takes_an_observer():
    takers = {name: params for name, fn in _own_functions(lifecycle) if (params := _takes_an_observer(fn))}
    assert not takers, (
        f"lifecycle.py functions take a daemon.Observer: {takers}. Read in the sequencing module that "
        "holds both capabilities, and hand lifecycle the value the read returned."
    )


def test_no_lifecycle_class_holds_an_observer():
    holders = [
        f"{name}.{field.name}"
        for name, cls in inspect.getmembers(lifecycle, inspect.isclass)
        if cls.__module__ == lifecycle.__name__ and dataclasses.is_dataclass(cls)
        for field in dataclasses.fields(cls)
        if "Observer" in str(field.type)
    ]
    assert not holders, f"lifecycle.py classes hold a daemon.Observer: {holders}"


class TestTheGuardSeesWhatItClaims:
    """Controls: a function that breaks only the rule must fail it."""

    def test_an_observer_parameter_is_found(self):
        def reads(observer: daemon.Observer, wid: str) -> None: ...

        assert _takes_an_observer(reads) == ["observer"]

    def test_a_renamed_observer_parameter_is_found(self):
        def reads(seen_by: daemon.Observer) -> None: ...

        assert _takes_an_observer(reads) == ["seen_by"]

    def test_a_mutator_or_a_value_is_not(self):
        def writes(mutator: daemon.Mutator, inspected: daemon.ImageInspect) -> None: ...

        assert _takes_an_observer(writes) == []

    def test_the_scan_reaches_lifecycle_s_own_functions(self):
        names = {name for name, _fn in _own_functions(lifecycle)}
        assert {"confirmed_digest", "remove_expired", "prepare_launch"} <= names, sorted(names)
