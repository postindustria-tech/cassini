"""Every architecture area's definition of done names real tests (cassini-58kp).

An area is done when every line of its page's `## Done when` table names a test
that passes and its gaps table is empty. `make quality` runs every named test,
so this guard only has to hold the tables honest: each page has one, each line
names a test or says `no test yet` with the bead that writes it, and each named
test exists. A renamed or deleted test fails here, not silently in the verdict.
"""

from __future__ import annotations

import pathlib

import pytest

from tests import architecture_done as done


@pytest.mark.parametrize("page", done.area_pages(), ids=lambda p: p.name)
def test_every_area_page_has_a_done_when_table(page: pathlib.Path) -> None:
    assert done.done_lines(page), f"{page.name} has no rows under '{done.DONE_HEADING}'"


@pytest.mark.parametrize("page", done.area_pages(), ids=lambda p: p.name)
def test_every_line_names_a_test_or_the_bead_that_writes_one(page: pathlib.Path) -> None:
    unproven = [line.claim for line in done.done_lines(page) if not line.tests and not line.beads]
    malformed = [line.claim for line in done.done_lines(page) if not line.tests and not line.no_test_yet]
    assert not unproven, f"{page.name}: a line with no test must name its bead: {unproven}"
    assert not malformed, f"{page.name}: a line names no test in backticks and does not say 'no test yet': {malformed}"


@pytest.mark.parametrize("page", done.area_pages(), ids=lambda p: p.name)
def test_every_named_test_exists(page: pathlib.Path) -> None:
    missing = [
        f"{node}: {why}"
        for line in done.done_lines(page)
        for node in line.tests
        if (why := done.missing_test(node)) is not None
    ]
    assert not missing, f"{page.name} names tests that do not exist:\n  " + "\n  ".join(missing)


class TestTheParserSeesWhatItClaims:
    _NAMED = "tests/test_guards_architecture_done.py::TestTheParserSeesWhatItClaims::test_a_named_test_is_read"
    _PAGE = f"""# Area

## Done when

| Done when | Test | Bead |
|---|---|---|
| A thing holds. | `{_NAMED}` | none |
| Another holds. | no test yet | cassini-abcd.2 |

## Gaps on `main`

| Gap | Where | Bead |
|---|---|---|
| One. | here | cassini-abcd |
"""

    def _page(self, tmp_path: pathlib.Path, text: str) -> pathlib.Path:
        page = tmp_path / "area.md"
        page.write_text(text)
        return page

    def test_a_named_test_is_read(self, tmp_path: pathlib.Path) -> None:
        first, second = done.done_lines(self._page(tmp_path, self._PAGE))
        assert first.tests == (self._NAMED,)
        assert done.missing_test(first.tests[0]) is None
        assert second.no_test_yet and second.beads == ("cassini-abcd.2",)

    def test_the_gaps_table_is_counted(self, tmp_path: pathlib.Path) -> None:
        assert done.open_gaps(self._page(tmp_path, self._PAGE)) == 1

    def test_a_test_that_does_not_exist_is_refused(self) -> None:
        assert done.missing_test("tests/test_guards_architecture_done.py::test_there_is_no_such_test")
        assert done.missing_test("tests/no_such_file.py::test_x")
        assert done.missing_test("tests/test_guards_architecture_done.py::TestTheParserSeesWhatItClaims")
