"""The package scan every structural guard reads reaches subpackages.

Every guard built on `tests/package_scan.py` is only as wide as `modules()`.
Pin that it sees the fleet, so a later narrowing fails here instead of
passing every fleet rule without reading a line of the fleet
(cassini-2i57.2).
"""

from __future__ import annotations

import importlib

from tests.package_scan import PKG, dotted, modules, plant, rel


def test_the_scan_returns_a_fleet_module():
    assert PKG / "fleet" / "probe.py" in modules()


def test_the_scan_names_a_module_by_its_path_inside_the_package():
    names = [rel(path) for path in modules()]

    assert "fleet/probe.py" in names and "runtime.py" in names
    assert "probe.py" not in names, "a fleet module was named by its file name alone"


def test_the_scan_lists_every_level_of_a_planted_package_in_order(tmp_path):
    root = plant(
        tmp_path / "pkg",
        {"zeta.py": "", "fleet/__init__.py": "", "fleet/probe.py": "", "fleet/deep/inner.py": "", "alpha.py": ""},
    )

    assert [rel(path, root) for path in modules(root)] == [
        "alpha.py",
        "fleet/__init__.py",
        "fleet/deep/inner.py",
        "fleet/probe.py",
        "zeta.py",
    ]


def test_plant_writes_each_source_where_it_is_named(tmp_path):
    root = plant(tmp_path, {"fleet/probe.py": "X = 1\n"})

    assert (root / "fleet" / "probe.py").read_text() == "X = 1\n"


def test_the_import_name_of_a_fleet_module_imports_that_module():
    probe = PKG / "fleet" / "probe.py"

    assert dotted(probe) == "cassini.fleet.probe"
    assert importlib.import_module(dotted(probe)).__file__ == str(probe)


def test_the_import_name_of_a_package_is_the_package():
    assert dotted(PKG / "fleet" / "__init__.py") == "cassini.fleet"
    assert dotted(PKG / "runtime.py") == "cassini.runtime"
