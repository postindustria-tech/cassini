"""Each architecture page's definition of done, read off the page itself.

Every page under `docs/architecture/` that owns an area has a `## Done when`
table. Each row is one claim the area must make true and names the test that
proves it, as one or more pytest node ids in backticks, or says `no test yet`
and names the bead that writes it. An area is done when every row names a test,
those tests pass, and the page's gaps table is empty.

`tests/test_guards_architecture_done.py` holds the pages to that format and
refuses a node id that names no test. `make done` prints the verdict per page;
`make done RUN=1` also runs every named test (cassini-58kp).
"""

from __future__ import annotations

import ast
import pathlib
import re
import subprocess
import sys
from dataclasses import dataclass

ROOT = pathlib.Path(__file__).resolve().parent.parent
PAGES_DIR = ROOT / "docs" / "architecture"
# Pages that own no area: the index and the rules every page applies.
NOT_AN_AREA = frozenset({"README.md", "principles.md"})

DONE_HEADING = "## Done when"
GAPS_HEADING = re.compile(r"^## Gaps\b")
NO_TEST_YET = "no test yet"
_NODE_ID = re.compile(r"`(tests/[\w/]+\.py(?:::\w+)+)`")
_BEAD = re.compile(r"\bcassini-[0-9a-z]+(?:\.\d+)*\b")


@dataclass(frozen=True)
class Line:
    page: str
    claim: str
    tests: tuple[str, ...]
    no_test_yet: bool
    beads: tuple[str, ...]


def area_pages() -> list[pathlib.Path]:
    return sorted(p for p in PAGES_DIR.glob("*.md") if p.name not in NOT_AN_AREA)


def _section(text: str, starts: re.Pattern[str] | str) -> list[str]:
    """The lines under the first heading matching `starts`, up to the next `## `."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        hit = starts.match(line) if isinstance(starts, re.Pattern) else line.strip() == starts
        if hit:
            body = []
            for rest in lines[i + 1 :]:
                if rest.startswith("## "):
                    break
                body.append(rest)
            return body
    return []


def _table_rows(section: list[str]) -> list[list[str]]:
    """The data rows of the first markdown table in `section`, as cells."""
    rows = [line for line in section if line.startswith("|")]
    return [[cell.strip() for cell in row.strip("|").split("|")] for row in rows[2:]]


def done_lines(page: pathlib.Path) -> list[Line]:
    out = []
    for cells in _table_rows(_section(page.read_text(), DONE_HEADING)):
        claim, test, bead = (cells + ["", "", ""])[:3]
        out.append(
            Line(
                page=page.name,
                claim=claim,
                tests=tuple(_NODE_ID.findall(test)),
                no_test_yet=NO_TEST_YET in test,
                beads=tuple(_BEAD.findall(bead)),
            )
        )
    return out


def open_gaps(page: pathlib.Path) -> int:
    return len(_table_rows(_section(page.read_text(), GAPS_HEADING)))


def _defined(path: pathlib.Path) -> set[tuple[str, ...]]:
    """Every test path a file defines: `(name,)` and `(Class, name)`, nested to any depth."""
    found: set[tuple[str, ...]] = set()

    def walk(node: ast.AST, prefix: tuple[str, ...]) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.ClassDef):
                found.add((*prefix, child.name))
                walk(child, (*prefix, child.name))
            elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                found.add((*prefix, child.name))

    walk(ast.parse(path.read_text()), ())
    return found


def missing_test(node_id: str) -> str | None:
    """Why `node_id` names no test, or None when it does."""
    file, *path = node_id.split("::")
    source = ROOT / file
    if not source.is_file():
        return f"{file} does not exist"
    if not path[-1].startswith("test"):
        return f"{path[-1]} is not a test"
    if tuple(path) not in _defined(source):
        return f"{file} defines no {'::'.join(path)}"
    return None


def main(argv: list[str]) -> int:
    run = "--run" in argv
    lines_by_page = {page: done_lines(page) for page in area_pages()}
    failed: set[str] = set()
    if run:
        ids = sorted({node for lines in lines_by_page.values() for line in lines for node in line.tests})
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-rfE", *ids],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        failed = {node for node in ids if f"FAILED {node}" in result.stdout or f"ERROR {node}" in result.stdout}
    for page, lines in lines_by_page.items():
        proven = [line for line in lines if line.tests and not (set(line.tests) & failed)]
        gaps = open_gaps(page)
        done = len(proven) == len(lines) and gaps == 0
        verdict = "DONE" if done else "NOT DONE"
        print(f"{page.name}: {verdict} -- {len(proven)} of {len(lines)} lines proven, {gaps} open gaps")
        for line in lines:
            if not line.tests:
                print(f"  no test yet ({', '.join(line.beads) or 'no bead'}): {line.claim}")
            elif set(line.tests) & failed:
                print(f"  failing: {line.claim}")
    if not run:
        print("Named tests were not run; `make done RUN=1` runs them.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
