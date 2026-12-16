"""`tools/audit_doc_pins.py` emits a markdown table into a REQUIRED-gate-linted file.

The tool renders one table row per hit, and the `asserts` cell carries the raw
source line of the Python assertion. That source routinely contains a BACKTICK —
`assert f"the {name} `repo` is missing"` — and the first version of the renderer
wrapped every cell in single backticks. A backtick inside the content then closed
the span early, leaving stray backticks and spaces inside spans, which is
`MD038/no-space-in-code`.

Measured cost: 46 findings across `docs/evidence/4336-test-pin-audit/ROWS.md`,
reddening the REQUIRED `docs` check on PR #15399. The finding count is one per row
whose assertion text held a backtick, so it grows with the population — this is a
property of the renderer, not a one-off typo, and a green table on the day it was
written proves nothing about the next row.

So this test asserts the PROPERTY the renderer must hold, not its implementation:
whatever assertion source it is handed, the cell it emits must (a) survive as ONE
GFM table cell, and (b) parse back, under the CommonMark code-span rule, to that
same content. The parser below is deliberately independent of the renderer — it is
the rule from the spec, not a mirror of `code_span`.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Adversarial assertion sources. Each is a shape that broke, or could break, a
# naive single-backtick wrap: one internal backtick, a doubled pair, content that
# is nothing but backticks, content that starts or ends with one, a pipe (which
# splits a GFM cell even inside a code span), and a newline (a table cell is one
# line).
CONTENTS = [
    'assert START in agents and END in agents',
    'assert f"{MEMORY} is the index `AGENTS.md` mandates; it is missing"',
    'assert "`provenance.probe_sha256`" in readme',
    'assert x == "``double``"',
    '`leading backtick',
    'trailing backtick`',
    '`both ends`',
    'only ```triple``` inside',
    'table | pipe in content',
    'assert y, (\n    "second line of the message"\n)',
]

# Assertion source whose pipe ALREADY carries a backslash — a regex alternation
# (`re.search(r"a\|b", text)`) or a shell `grep -E "a\|b"`. These are the cases a
# blanket `|` -> `\|` replace gets WRONG: it turns an already-ODD backslash run
# into an even one, and an even run does not escape the pipe, so the row grows an
# extra cell. Measured against the pinned linter, 5-column rows: `a|b` (0
# backslashes) and `a\\|b` (2) split into 6 cells (MD056), while `a\|b` (1) and
# `a\\\|b` (3) do not — the rule is ODD holds, EVEN splits.
BACKSLASH_PIPE_CONTENTS = [
    'assert re.search(r"a\\|b", text)',
    'grep -E "a\\|b" docs/X.md',
    'assert re.search(r"a\\\\|b", text)',
    'assert re.search(r"a\\\\\\|b", text)',
]


def _split_gfm_row(row: str) -> list[str]:
    """Split a GFM table row on pipes that are NOT backslash-escaped."""
    body = row[1:-1] if row.endswith("|") else row[1:]
    cells, cur, i = [], "", 0
    while i < len(body):
        if body[i] == "\\" and i + 1 < len(body):
            cur += body[i:i + 2]
            i += 2
            continue
        if body[i] == "|":
            cells.append(cur.strip())
            cur = ""
            i += 1
            continue
        cur += body[i]
        i += 1
    cells.append(cur.strip())
    return cells


def _decode_code_span(cell: str) -> str:
    """Recover a code span's content by the CommonMark rule, from the spec.

    A span opens with a run of N backticks and closes with the NEXT run of exactly
    N. Content that begins and ends with a space, and is not all spaces, has one
    space stripped from each end. `\\|` is the table escape for a literal pipe.
    """
    n = 0
    while n < len(cell) and cell[n] == "`":
        n += 1
    assert n, f"cell does not open a code span: {cell!r}"
    fence = "`" * n
    close = cell.find(fence, n)
    while close != -1 and close + n < len(cell) and cell[close + n] == "`":
        # A LONGER run is not this span's closer; keep looking.
        close = cell.find(fence, close + n + 1)
    assert close != -1, f"code span opened but never closed: {cell!r}"
    content = cell[n:close]
    if len(content) > 2 and content.startswith(" ") and content.endswith(" "):
        content = content[1:-1]
    return content.replace("\\|", "|")


def test_a_rendered_cell_is_one_cell_and_keeps_its_pipes() -> None:
    r"""The renderer's whole job: any source line becomes exactly ONE table cell.

    Fidelity is asserted where GFM can carry it. `|` is the one lossy character:
    the table grammar consumes one backslash from every `\|` escape, so a
    backslash that immediately precedes a pipe cannot be recovered from the
    rendered cell. Pinning a byte-exact round-trip over `|` would be a claim the
    format cannot meet — and, worse, a test that passes while the cell splits.
    So: exact round-trip for pipe-free content, and pipe COUNT preserved (plus
    exactly one cell) for content that contains one.
    """
    sys.path.insert(0, str(ROOT))
    from tools.audit_doc_pins import code_span

    for content in CONTENTS + BACKSLASH_PIPE_CONTENTS:
        cell = code_span(content)
        row = f"| {cell} | verdict |"

        cells = _split_gfm_row(row)
        assert len(cells) == 2, (
            f"the rendered cell split into {len(cells)} GFM cells — an unescaped "
            f"pipe reached the table. content={content!r} cell={cell!r}"
        )

        expected = " ".join(content.split())
        parsed = _decode_code_span(cells[0])

        assert parsed.count("|") == expected.count("|"), (
            f"a pipe was lost or invented.\n"
            f"  content:  {content!r}\n"
            f"  rendered: {cells[0]!r}\n"
            f"  parsed:   {parsed!r}"
        )
        if "|" not in expected:
            assert parsed == expected, (
                f"the code span did not round-trip pipe-free content.\n"
                f"  content:  {content!r}\n"
                f"  expected: {expected!r}\n"
                f"  rendered: {cells[0]!r}\n"
                f"  parsed:   {parsed!r}"
            )
