"""#13098 — the Cypher census and its differential harness, pinned.

WHAT THIS SUITE IS FOR
======================
`docs/architecture/CYPHER-INVENTORY.src.md` publishes counts — the tracked SOURCE,
whose 25 pins `--check` grades; `CYPHER-INVENTORY.md` beside it is `--render`'s
gitignored output — and a published count without a gate is a number that rots the
first time a statement is added. Two
things are therefore pinned here:

1. **The census reconciles and the doc matches it** — `tools/cypher_inventory.py
   --check` re-runs the enumeration and compares every pinned count; drift is a
   red, not a footnote. ⚠️ Those doc-vs-tree arms are `@requires_doc_pin`: they
   do NOT gate a merge (#2148/B1) and run at full strength in the path-filtered,
   non-required `cypher-diff` job — see the block comment below the imports for
   the measured reason (a ten-PR re-cut chain from one product move).
2. **The classifier's precedence is the thing that decides a verdict**, so it is
   tested directly rather than through the doc: a statement that needs a walk and
   also matches "plain" must be `traversal`; a fulltext QUERY must not be
   swallowed by the DDL arm (the first version of that regex ate every
   `CALL db.idx.*` and hid the whole class); a Postgres `CREATE TABLE` must not be
   counted as Cypher.

⛔ AND THE HARNESS MUST BE ABLE TO REFUSE. A differential harness whose only
observable outcome is "empty diff" is the vacuous-pin failure this epic has hit
repeatedly (#11859). `tools/cypher_diff_harness.py` therefore has an exit code
for "could not run" (2), and these tests pin that it is used: no lanes, an
inapplicable mutation, and a corpus that lacks a declared edge all refuse rather
than report agreement.
"""

from __future__ import annotations

import ast
import errno
import inspect
import io
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from tools import cypher_diff_harness as harness  # noqa: E402
from tools import cypher_inventory as census  # noqa: E402

# --------------------------------------------------------------------------- #
# THE DOCUMENT IS RENDERED, NOT COMMITTED (#13098)
# --------------------------------------------------------------------------- #
# `docs/architecture/CYPHER-INVENTORY.src.md` is the hand-authored SOURCE — the
# prose, the 25 pins — and the only TRACKED file. `docs/architecture/
# CYPHER-INVENTORY.md` is `--render`'s OUTPUT: the source plus one `file:line`
# row per statement site, appended from the live tree, and it is GITIGNORED.
#
# ⛔ WHY. The appendix's rows carry a line number each, so any product commit
# that moves a statement restamps every later row. While that output was
# COMMITTED, every such PR had to carry its own regenerated copy —
# measured 2026-11-24 at `939e37f664`: 8 of 11 open PRs held an edited copy, it
# was in 6 of 6 then-conflicting PRs, and 3 of the last 20 commits on `main`
# regenerated it. A committed generated artifact plus N open branches is a
# guaranteed conflict on every merge round.
#
# ⛔ WHAT IS PRESERVED, EXACTLY. The pin/prose arms grade the SOURCE; the appendix
# arms grade a freshly RENDERED document — the same prose, and the same rows a
# committed copy carried — and `--check` still reads the same 25 pins. A census
# that disagrees with the tree still reds (proved on this change: one added
# statement site reds `--check` and the published-decomposition arm). What went
# away is only the obligation to COMMIT a regenerated copy.
DOC_SRC = ROOT / "docs" / "architecture" / "CYPHER-INVENTORY.src.md"


def _source_text() -> str:
    """The tracked SOURCE: prose + the 25 pins, and NOT one census row."""
    return DOC_SRC.read_text(encoding="utf-8")


def _document_text() -> str:
    """The DOCUMENT: the source + THIS run's appendix, rendered from the tree."""
    return census.render(DOC_SRC, census.census(("tortoise",)))


# ⛔ THE APPENDIX ARMS SLICE FROM THE TABLE'S OWN HEADER ROW, not from the heading's
# newline. The tracked source carries a VISIBLE note under that heading (`#14625`
# review, P2: the served file ended on a heading with nothing rendered under it), so
# the table no longer starts immediately after the marker and a `+ len(marker) + 1`
# slice would compare the note against the rows.
APPENDIX_HEADER = "| file:line | fn | shape | role | verdict | statement |\n"

# --------------------------------------------------------------------------- #
# WHERE THE DOC-VS-TREE PIN RUNS (#2148/B1)
# --------------------------------------------------------------------------- #
# The arms below marked `@requires_doc_pin` grade the census against the live tree,
# and they split by WHAT they read (#13098): SIX read the tracked SOURCE — three the
# 25 pins (`--check`, the drift arm, the `files_scanned` arm), three its published
# prose (the decomposition, the narrative pin, the anchored-arm coverage) — and
# THREE involve a render (the two appendix arms render to `tmp_path` through a
# subprocess; the table-shape arm renders in-process). ⛔ NOT "the committed
# document": after the split there is none, and the two SOURCE halves are not
# interchangeable — `check()` reads only the HTML pins, so the prose arms are the
# only grading §0/§1's prose tables get. Any product commit can move those counts,
# so in the
# pre-merge matrix (where this file is `core`-registered and rides the REQUIRED
# `python-ci-gate`) each of them redded PRs that touched neither the census tool
# nor its doc — #14296 reconciled NINE open PRs / 115 files over exactly this and
# still failed, and #13879 → #14088 → #14087 → #14064 → #13992 → #13887 → #13755 →
# #13750 → #13746 → #13589 is a ten-PR chain from one product move.
#
# The pin is therefore DECOUPLED from the merge gate and kept at full strength:
# `TORTOISE_CYPHER_DOC_PIN=1` is set ONLY by `.github/workflows/cypher-diff.yml`,
# which is not a required context AND is already path-filtered to exactly the
# diffs that can move a count (`tortoise/**`, `supabase/migrations/**`,
# `tools/cypher_inventory.py`, `tools/cypher_diff_harness.py`,
# `docs/architecture/CYPHER-INVENTORY.src.md`, this file). Nothing was deleted: the
# arms, the tool and `cypher_inventory.py --check` all still run there, and a
# genuinely wrong census still reds a job — just not somebody else's merge.
#
# The classifier/harness arms below stay UNGATED: they pin behaviour (precedence,
# diff semantics, the refusal exit codes), not a number that rots with the tree.
_DOC_PIN_ENV = "TORTOISE_CYPHER_DOC_PIN"
requires_doc_pin = pytest.mark.skipif(
    os.environ.get(_DOC_PIN_ENV) != "1",
    reason=(
        f"doc-vs-tree census pin: DECOUPLED from the required merge gate by "
        f"#2148/B1 — a count that moves with any product commit must not block an "
        f"unrelated PR. It runs at full strength in the path-filtered `cypher-diff` "
        f"job, which sets {_DOC_PIN_ENV}=1 (see the block comment above)."
    ),
)


# --------------------------------------------------------------------------- #
# the census
# --------------------------------------------------------------------------- #
@requires_doc_pin
def test_the_doc_counts_match_the_census():
    """The pinned counts in CYPHER-INVENTORY.src.md are the census's own numbers."""
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "cypher_inventory.py"), "--check"],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 0, f"census drift:\n{proc.stdout}\n{proc.stderr}"


@requires_doc_pin
def test_the_doc_appendix_is_the_tools_own_output(tmp_path):
    """Appendix A is DERIVED from the tree, so the doc must carry the tool's output.

    ⛔ THIS ARM EXISTS BECAUSE THE PINS DO NOT REACH THE APPENDIX, and the gap is
    not theoretical — it cost this document the same defect twice in ONE PR
    (`#13223`). The 25 pins are SCALARS (`sites`, `shape_plain`, …): `--check`
    prints "25 pinned counts match" while §Appendix A's ~1,309 `file:line` rows
    name lines that no longer exist, because a later commit moved code inside a
    file that already carried sites. The counts do not move (an insertion is not a
    new statement) so EVERY gate in this suite stays green over a table whose
    whole purpose is to be a resolvable index.

    Measured twice on `#13223`: 644 of 1,309 rows wrong after `#13116`
    (`hosted_api.py` +131, `sdk.py` net +72), and 6 more after `#13214` moved
    `tortoise/metering.py` by +7 and `tortoise/postgres_bytes.py` by +4 — while
    `--check` was RC=0 both times.

    Why a byte comparison rather than sampling: the appendix is `--markdown`'s
    output verbatim (`tools/cypher_inventory.py`, one row per site, sorted by
    `(path, line)`), so any difference at all is a row the tree no longer
    supports. Sampling cannot say that — a sample of 12 passed on the run that
    still carried the 6 stale rows.
    """
    marker = "## Appendix A — every statement site, by shape\n"
    # ⛔ RENDERED IN A SEPARATE PROCESS FROM THIS ARM'S OWN CENSUS CALL, on
    # purpose: the teeth here are that the FILE `--render` writes carries every
    # row, in order, exactly once — a truncated, duplicated or mis-ordered write
    # reds even though `markdown_table` itself is fine.
    out = tmp_path / "CYPHER-INVENTORY.md"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "cypher_inventory.py"),
         "--render", str(out)],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 0, f"--render refused:\n{proc.stdout}\n{proc.stderr}"
    doc = out.read_text(encoding="utf-8")
    assert marker in doc, (
        "the rendered document no longer carries Appendix A's heading — this arm\n"
        "reads the table from that heading, so re-point it rather than deleting it")
    # ⛔ AND THE SOURCE CARRIES NO ROW ITSELF. A row pasted back into the tracked
    # file is the conflict this split removed, returning silently.
    assert not census.CENSUS_ROW.search(_source_text()), (
        f"{DOC_SRC.relative_to(ROOT)} carries a census row — the appendix is "
        "GENERATED: delete the rows and let `--render` append them")
    assert APPENDIX_HEADER in doc, (
        "the rendered document no longer carries Appendix A's table header — this\n"
        "arm slices the rows from it, so re-point it rather than deleting it")
    appendix = doc[doc.index(APPENDIX_HEADER):]
    result = census.census(("tortoise/",))
    expected = census.markdown_table(result["sites"]) + "\n"
    if appendix == expected:
        return
    head_rows = appendix.splitlines()
    tool_rows = expected.splitlines()
    stale = [(i, a, b) for i, (a, b) in enumerate(zip(head_rows, tool_rows, strict=False))
             if a != b]
    shown = "\n".join(
        f"  row {i}: doc  {a[:96]}\n          tool {b[:96]}" for i, a, b in stale[:10])
    if len(stale) > 10:
        shown += f"\n  … and {len(stale) - 10} more differing row(s)"
    if not shown:
        # No COMMON row differs, so the difference is in length (a truncation or a
        # tail insertion) or in trailing bytes only. ⛔ These three cases are stated
        # SEPARATELY: an earlier cut printed "same length, differs only in trailing
        # bytes" unconditionally, which contradicted the row counts printed directly
        # above it on a truncation (measured: doc=1310 tool=1313 printed that line).
        if len(head_rows) != len(tool_rows):
            shown = (f"  no shared row differs — the appendix is the wrong LENGTH "
                     f"(doc={len(head_rows)}, tool={len(tool_rows)} rows)")
        else:
            shown = "  same row count and every shared row matches — differs only in trailing bytes"
    raise AssertionError(
        "the rendered Appendix A is not the census tool's own output — it is\n"
        "DERIVED from the tree, so the RENDERER (or the source it appends to) is\n"
        "what is wrong; no row is ever edited by hand:\n"
        "    python tools/cypher_inventory.py --render\n"
        "A row pasted back into `CYPHER-INVENTORY.src.md` is REFUSED — exit 2 by\n"
        "`--render`, exit 1 (naming the rows) by `--check` — the rows belong to\n"
        "the generator.\n"
        f"rows: doc={len(head_rows)} tool={len(tool_rows)}; "
        f"{len(stale)} row(s) differ.\n" + shown)


@requires_doc_pin
def test_the_doc_appendix_row_count_is_the_census_site_count(tmp_path):
    """The appendix's row count is §0's `sites` pin — one row per classified site.

    A cheap second angle on the same artifact: a truncated or duplicated appendix
    still reds here, and the message names the number the document itself publishes.

    ⛔ AND IT GRADES THE FILE `--render` WRITES, not an in-process re-render. The
    first cut of this split read `_document_text()`, which assembles the table from
    `markdown_table()` — one row per site BY CONSTRUCTION — so the arm could not
    fail however broken the renderer was (the vacuity `#11859` names, caught in
    review of this change rather than by it).
    """
    out = tmp_path / "CYPHER-INVENTORY.md"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "cypher_inventory.py"),
         "--render", str(out)],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 0, f"--render refused:\n{proc.stdout}\n{proc.stderr}"
    doc = out.read_text(encoding="utf-8")
    assert APPENDIX_HEADER in doc, (
        "the rendered document no longer carries Appendix A's table header — this\n"
        "arm slices the rows from it, so re-point it rather than deleting it")
    appendix = doc[doc.index(APPENDIX_HEADER):]
    rows = [ln for ln in appendix.splitlines() if ln.startswith("| `")]
    result = census.census(("tortoise/",))
    assert len(rows) == len(result["sites"]), (
        f"the rendered Appendix A carries {len(rows)} site rows, the census "
        f"classifies {len(result['sites'])} — re-render it with "
        "`python tools/cypher_inventory.py --render` rather than hand-editing")


def test_the_source_does_not_end_on_an_appendix_heading_with_nothing_visible():
    """Appendix A is EXPLAINED in the TRACKED file, not only inside an HTML comment.

    ⛔ THE READER HERE IS NOT THE TEST SUITE. `CYPHER-INVENTORY.src.md` is the only
    TRACKED half of this document — the rendered `CYPHER-INVENTORY.md` is gitignored —
    so a person opening the path on a forge gets the SOURCE and nothing else. It used
    to END on the `## Appendix A …` heading with the explanation of the missing rows
    inside an `<!-- … -->` block, which a forge does not render: the last thing a
    reader saw was a heading promising rows the file does not carry, with no visible
    word about where they come from (`#14625` review, P2).

    ⛔ WHY IT IS AN ARM AND NOT THE COMMENT: the note is the only visible statement of
    the split's own contract in the artifact a reader reads, and prose added for a
    reviewer is deleted by the next tidy-up precisely because nothing reds. This arm
    reds on three separate ways to lose it — the note deleted, the note emptied of the
    command that produces the rows, and the note left where `--render` drops it.
    """
    source = _source_text()
    marker = "## Appendix A — every statement site, by shape\n"
    assert marker in source, (
        "the source no longer carries Appendix A's heading — the two appendix arms\n"
        "and this one all anchor on it; re-point them rather than deleting it")
    tail = source[source.index(marker) + len(marker):]
    # ⛔ STRIP THE HTML COMMENTS FIRST: what is left is what a forge renders. Counting
    # raw characters would pass on the comment block alone, which is the exact state
    # this arm exists to refuse.
    visible = re.sub(r"<!--.*?-->", "", tail, flags=re.DOTALL).strip()
    assert visible, (
        f"{DOC_SRC.relative_to(ROOT)} ends on Appendix A's heading with nothing\n"
        "VISIBLE under it — the note explaining why the rows are absent is inside an\n"
        "HTML comment, which a forge does not render, so the tracked file reads as a\n"
        "heading promising rows it does not carry. Put the note in the PROSE.")
    assert "tools/cypher_inventory.py --render" in visible, (
        "the visible note under Appendix A must name the COMMAND that produces the\n"
        "rows (`tools/cypher_inventory.py --render`); a note that says 'generated' —\n"
        "or only mentions the `--render` flag in some other clause — leaves the\n"
        "reader with no way to get the rows. MEASURED: the weaker `\"--render\" in\n"
        "visible` check stayed GREEN when the command was replaced, because the\n"
        "note's closing sentence names the flag again.")
    # ⛔ AND THE RENDERER KEEPS IT, above the table: the note is the source's own prose,
    # so `--render` appends to it rather than replacing the tail. Rendered with an EMPTY
    # site list on purpose — this arm is ungated (it rides the required gate) and a full
    # tree walk would be the only cost it adds.
    first_line = visible.splitlines()[0].strip()
    rendered = census.render(DOC_SRC, {"sites": []})
    assert first_line in rendered, (
        "the note under Appendix A does not survive `--render` — it is the tracked\n"
        "file's own prose, so the rendered document must carry it too")
    assert rendered.index(first_line) < rendered.index(APPENDIX_HEADER), (
        "the note must sit ABOVE the table in the rendered document, not below it —\n"
        "a note under the rows explains nothing to the reader who is scrolling them")


def test_the_renderer_refuses_a_source_that_carries_the_appendix(tmp_path, capsys):
    """The split's guard: the appendix cannot be pasted back into the source.

    ⛔ WITHOUT THIS THE CONFLICT ENGINE COMES BACK SILENTLY. The obvious way to
    "refresh the census" is to copy `--markdown` into the tracked file — that is
    what the tracked document WAS for eight PRs' worth of merges. `--render`
    therefore REFUSES a source that already carries a census row rather than
    appending a second copy, and `--check` refuses it too: a committed appendix
    is the defect this split removed, and it must fail loudly, not render twice.
    """
    source = _source_text()
    assert not census.CENSUS_ROW.search(source), (
        "the shipped source carries a census row — the appendix is generated")
    rowed = tmp_path / "rowed.src.md"
    rowed.write_text(
        source
        + "| `tortoise/sdk.py:1` | `f` | plain | read | candidate:SQL-shaped | `RETURN 1` |\n",
        encoding="utf-8",
    )
    # ⛔ NO CENSUS HERE, AND THAT IS THE POINT: both refusals return BEFORE they
    # touch the result (verified — `render(rowed, None)` raises 2 and `check(rowed,
    # None)` returns 1), so measuring the tree here would add a full walk (~8 s) to
    # the REQUIRED `python-ci-gate` for a value nothing reads. Passing `None` is
    # deliberate: if a future edit makes either path consult the census, this arm
    # TypeErrors HERE rather than quietly re-adding the cost.
    result = None
    with pytest.raises(SystemExit) as refused:
        census.render(rowed, result)
    # 2 is this tool's "could not run" — never 1, which is the DRIFT verdict the
    # `--check` arm above reserves (`SystemExit(<str>)` would have been 1).
    assert refused.value.code == 2, (
        f"the refusal must exit 2 (could not run), got {refused.value.code!r}")
    assert "carries 1 census row" in capsys.readouterr().err, (
        "the refusal must name the row it found on stderr")
    assert census.check(rowed, result) == 1, (
        "`--check` must refuse a SOURCE that carries the appendix (exit 1), not "
        "grade its pins over a committed copy of the rows")


def test_the_renderer_refuses_the_all_surface_combination(tmp_path):
    """`--render --all-surface` would write a document that contradicts its own pins.

    The source's 25 pins are PRODUCT-surface counts, and `--render` appends one row
    per site under them. The all-surface census is many times wider in rows as well as
    in files, so the pair produced a
    document whose §0 `sites` pin — a product-surface count — sat above an appendix
    several times longer while `--render` printed success — a self-contradictory
    artifact, which is the "false pass in prose" class this file exists to refuse.
    The recorded measurement of the unguarded run — a historical observation, not a
    live count: `render: wrote 10327 lines` when it was taken.

    ⛔ A LOUD REFUSAL, NOT A SILENT SCOPE-NARROWING: a lane that asked for the wide
    census and quietly got the product one would believe it had rendered the wide
    table.
    """
    out = tmp_path / "wide.md"
    for verb in ("--render", "--check"):
        argv = [sys.executable, str(ROOT / "tools" / "cypher_inventory.py"),
                verb] + ([str(out)] if verb == "--render" else []) + ["--all-surface"]
        proc = subprocess.run(argv, capture_output=True, text=True, cwd=ROOT)
        # ⛔ `--check --all-surface` IS THE SAME CONTRADICTION ONE VERB OVER: the
        # pins are product counts, so the wide census can never satisfy them —
        # measured before this guard, it exited 1 with 27 DRIFT keys, a guaranteed
        # false RED reached through the documented verb.
        assert proc.returncode == 2, (
            f"`{verb} --all-surface` must exit 2 (could not run), got "
            f"{proc.returncode}")
        assert "--all-surface" in proc.stderr, (
            f"the refusal must name the flag that contradicts `{verb}`; stderr was:\n"
            + proc.stderr)
        assert not out.exists(), (
            "the refusal must write NOTHING — a half-written wide document is the "
            "artifact the refusal exists to prevent")


#: THE PER-ITEM BUDGET THIS ONE ARM DECLARES, because its cost is a FULL-TREE
#: CENSUS — `--markdown --all-surface` walks every tracked Python file (~9,239
#: rows) — and `pyproject.toml`'s `timeout = 300` note says exactly what an item
#: like that must do: "a leg that needs a longer single item must SAY so —
#: `--timeout=N` in the workflow or `@pytest.mark.timeout(N)` on the test".
#: MEASURED, not guessed: ~54.5 s for that census on an idle box, and the shipped
#: 300 s cap is crossed by LOAD ALONE — CI run 45926492586, shard `(h)`:
#: `FAILED tests/test_13098_cypher_inventory.py::test_check_and_render_in_one_command_are_REFUSED_so_the_write_cannot_vanish
#: - Failed: Timeout (>300.0s) from pytest-timeout.` ⛔ THAT RED IS NOT THIS
#: SUITE'S GUARD AND NOT `#14741`'s: the cost is the census's AST walk, measured
#: on BOTH trees over the same tree — `origin/main`'s `--markdown --all-surface`
#: 51.0 s / 9,239 rows vs this head's 54.5 s / 9,239 rows, i.e. the boundary guard
#: this PR adds does not move it (it runs in the `--render` branch only, and
#: `--render` with `--check` is REFUSED here in 0.08 s).
#:
#: ⛔ AND ONLY ONE CENSUS IS PAID NOW, NOT TWO (`#14757`). The arm used to run
#: `--json --all-surface` for real as well, and that form enumerates TWICE
#: (`census()` then `rg_totals()`) — measured **6m10s** on this head over 2,604
#: tracked files, i.e. the expensive half of the arm and past the 300 s default ON
#: ITS OWN. The JSON form's widening is now graded at the TERM that carries it (the
#: `prefixes`/`drop_test_modules` pair `main()` hands the enumerators) instead of by
#: paying for the traversal twice — see the arm's own comment — so the surviving
#: 600 s bound is ~11x the idle cost of what remains and absorbs the CI load the
#: 300 s default could not. It is also the same bound
#: `tests/test_7951_delete_resurrection.py` declares for its own cold-load arm.
_DOUBLE_CENSUS_BUDGET_S = 600


def _item_timeout_s(item) -> float:
    """The pytest-timeout budget that will ACTUALLY bound ONE item.

    Read from the plugin's own resolver (`_get_item_settings`) rather than
    re-implemented, so the marker -> `--timeout` -> `PYTEST_TIMEOUT` -> ini
    precedence cannot drift from pytest-timeout's — the same read
    `tests/test_7951_delete_resurrection.py::_item_budget_s` makes, for the same
    reason (a hand-rolled resolver silently graded an env-rung `PYTEST_TIMEOUT`
    at the ini value there). A non-positive or absent budget is `inf`, because
    pytest-timeout arms NOTHING in that case: "no bound" is the true reading,
    not `0`.
    """
    import pytest_timeout

    timeout = pytest_timeout._get_item_settings(item).timeout
    value = float(timeout) if timeout is not None else 0.0
    return value if value > 0 else float("inf")


@pytest.mark.timeout(_DOUBLE_CENSUS_BUDGET_S)
def test_check_and_render_in_one_command_are_REFUSED_so_the_write_cannot_vanish(
        tmp_path, request, monkeypatch, capsys):
    """`--check --render <path>` must not accept a write it then silently drops.

    ⛔ THE NO-OP-GATE SHAPE, measured at #14625's round-4 review: `main()` returns
    from the `--check` branch before the `--render` branch, so
    `cypher_inventory.py --check --render /tmp/both.md` printed
    `check: 25 pinned counts match`, exited **0**, and NEVER WROTE the file. Both are
    independent optional flags and no §7 sentence declares a precedence, while §7's
    procedure names both halves (item 1 renders, item 2 re-checks) — so running them
    as one command is a plausible reading, and a green check beside a write that did
    not happen is exactly the "gate that silently does nothing" class this module
    exists to refuse. 2 (could not run) is the honest answer; 0 is not.
    """
    # ⛔ THE BUDGET IS ASSERTED, NOT ASSUMED. Dropping the decorator above leaves
    # this arm grading itself with `pyproject.toml`'s 300 s, which is the budget
    # MEASURED to be flaked by load alone (run 45926492586 above) — and nothing
    # else in the file would notice the drop, because the arms below have no
    # clock of their own. Read through the plugin's resolver so a `--timeout` or
    # `PYTEST_TIMEOUT` that arrived from somewhere else is graded here too
    # instead of being missed (`tests/test_7951_delete_resurrection.py` pins the
    # identical pair for its cold-load arm).
    budget = _item_timeout_s(request.node)
    assert budget == float(_DOUBLE_CENSUS_BUDGET_S), (
        f"this arm must carry @pytest.mark.timeout({_DOUBLE_CENSUS_BUDGET_S}); it "
        f"resolves to {budget:g} s. Its surviving FULL-TREE census costs ~54.5 s "
        "idle and the 300 s default was crossed by CI LOAD alone ("
        "`Failed: Timeout (>300.0s)`, run 45926492586 shard (h)), so a lower budget "
        "hands this arm back to a flake that reds the required `python-ci-gate` for "
        "a diff it does not touch — and the assertions below cannot see that."
    )

    out = tmp_path / "both.md"
    proc = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "cypher_inventory.py"),
         "--check", "--render", str(out)],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert proc.returncode == 2, (
        "`--check --render` must exit 2 (could not run), got "
        f"{proc.returncode}; a 0 here reads as 'checked and rendered' when the write "
        f"never happened. stdout was:\n{proc.stdout}")
    assert not out.exists(), (
        "the refused command must write NOTHING — it was accepted and the write was "
        "SILENTLY DROPPED instead")
    assert "25 pinned counts match" not in proc.stdout, (
        "the refusal must not print a check verdict; stdout was:\n" + proc.stdout)
    assert "--check" in proc.stderr and "--render" in proc.stderr, (
        "the refusal must name BOTH verbs so the lane knows what to split; stderr "
        f"was:\n{proc.stderr}")

    # ⛔ THE INVARIANT IS ABOUT THE SET, NOT THAT ONE PAIR (#14625 review, P2). The
    # guard above tested `--check`+`--render` only, so every OTHER pair of output
    # verbs was accepted and ran one verb while DISCARDING the other with rc 0 —
    # measured on the shipped tree: `--check --json` printed `check: 25 pinned counts
    # match` and emitted no JSON, `--check --markdown` the same line and no table, and
    # `--json --markdown` returned the JSON payload to a caller who asked for the
    # appendix table. Each is the same "gate that silently does nothing" shape, so
    # each must answer 2 and name both verbs. `--all-surface` is a MODIFIER (not an
    # output verb), so the two wide-census forms stay legal — asserted below, because
    # a fix that refused them would break §1's own recipe.
    for combo in (("--check", "--json"),
                  ("--check", "--markdown"),
                  ("--json", "--markdown"),
                  ("--render", "--json")):
        both = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "cypher_inventory.py"), *combo],
            capture_output=True, text=True, cwd=ROOT,
        )
        assert both.returncode == 2, (
            f"`{' '.join(combo)}` must exit 2 (could not run), got "
            f"{both.returncode}; a 0 here reads as 'ran both' when one verb's output "
            f"was SILENTLY DROPPED. stdout was:\n{both.stdout}")
        for verb in combo:
            assert verb in both.stderr, (
                f"the refusal must name every verb in `{' '.join(combo)}` so the lane "
                f"knows what to split; stderr was:\n{both.stderr}")

    # ⛔ AND THE WIDENING OF BOTH WIDE FORMS, WITH ONLY ONE TRAVERSAL PAID FOR
    # (#14757, measured). `--all-surface` widens the census in exactly TWO terms
    # inside `main()` — `prefixes = (".",)` instead of `("tortoise",)` and
    # `drop_test_modules=False` instead of `True` — and a wide table's SIZE is a
    # consequence of those two terms, not an independent fact. So:
    #
    #   * `--markdown --all-surface` runs FOR REAL: the end-to-end wide census stays
    #     graded, so a regression that breaks the enumeration itself still reds;
    #   * `--json --all-surface` is graded at the TERM, because it is the form that
    #     enumerates TWICE (`census()` then `rg_totals()`): measured **6m10s** on this
    #     head over 2,604 tracked files — past this repo's 300 s per-test timeout ON
    #     ITS OWN — and CI paid for it: `Failed: Timeout (>300.0s) from
    #     pytest-timeout`, after which shard (h) was WATCHDOG-killed at 22m (rc 137)
    #     reporting `test leg INCOMPLETE — no pytest summary; failure set
    #     unobservable`, discarding 1,496 results that had already passed. A gate that
    #     cannot run fails on the WRONG axis: it grades the box, not the invariant it
    #     claims.
    #
    # The prefix assertion is also STRICTER than the row count it replaces: `>2000
    # lines` could not tell `--all-surface` from a wider default, and the PRODUCT
    # direction is graded below too, so a form that widened UNCONDITIONALLY cannot
    # ride either.
    ok = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "cypher_inventory.py"),
         "--markdown", "--all-surface"],
        capture_output=True, text=True, cwd=ROOT,
    )
    assert ok.returncode == 0, (
        "`--markdown --all-surface` must stay LEGAL — `--all-surface` is the "
        "modifier that widens the census, not a second output verb; got "
        f"{ok.returncode} with stderr:\n{ok.stderr}")
    # ⛔ AND THE PAYLOAD, NOT JUST THE EXIT CODE (#14625 review, P2). `rc == 0` alone
    # cannot tell §1's WIDE census from the PRODUCT census — a regression that
    # silently ignores `--all-surface` would stay green, and the two outputs differ
    # by ~7,900 rows. Measured at this head: `--markdown` emits ~1,334 lines,
    # `--markdown --all-surface` ~9,239.
    assert len(ok.stdout.splitlines()) > 2000, (
        "`--markdown --all-surface` must emit the WIDE table (thousands of rows at "
        f"this tree); got {len(ok.stdout.splitlines())} line(s), i.e. "
        "`--all-surface` was accepted and then ignored")

    handed: list[tuple[str, tuple[str, ...], bool]] = []

    def _recording(name):
        def recorder(prefixes, *, drop_test_modules=True):
            handed.append((name, prefixes, drop_test_modules))
            return {"prefixes": list(prefixes), "files_scanned": 0,
                    "files_with_sites": 0, "sites": [],
                    "non_cypher_door_calls": 0, "unparsed_files": 0, "partial": 0}
        return recorder

    monkeypatch.setattr(census, "census", _recording("census"))
    monkeypatch.setattr(census, "rg_totals", _recording("rg_totals"))

    capsys.readouterr()
    assert census.main(["--json", "--all-surface"]) == 0, (
        "`--json --all-surface` must stay LEGAL — `--all-surface` is the modifier "
        "that widens the census, not a second output verb; a refusal here breaks "
        "§1's own wide-census recipe")
    assert ("census", (".",), False) in handed, (
        "`--json --all-surface` must census the ROOT prefix `.` with the test modules "
        "INCLUDED — that is what `--all-surface` means. `main()` handed the "
        f"enumerator {[(n, p, d) for n, p, d in handed]}, so the flag was accepted "
        "and then IGNORED")
    assert ("rg_totals", (".",), False) in handed, (
        "`--json --all-surface` re-reads the index for its `rg` totals, so that "
        "SECOND enumeration must widen too; `main()` handed it "
        f"{[(n, p, d) for n, p, d in handed]}")
    payload = json.loads(capsys.readouterr().out)
    assert payload["prefixes"] == ["."], (
        "`--json --all-surface` must report the ROOT prefix `.` (the wide census); "
        f"got prefixes={payload['prefixes']!r} — `--all-surface` was accepted and "
        "then ignored")

    # ⛔ THE COUNTERWEIGHT. Without it, a `main()` that widened UNCONDITIONALLY — the
    # mirror regression, which would make §1's product counts unreproducible — passes
    # every assertion above.
    handed.clear()
    assert census.main(["--json"]) == 0, (
        "the PRODUCT `--json` form must stay legal; it answered non-zero")
    assert handed and {(prefixes, drop) for _, prefixes, drop in handed} == {
        (("tortoise",), True)}, (
        "the product `--json` form must census `tortoise/` with the test-module "
        f"exclusion ON; `main()` handed {[(n, p, d) for n, p, d in handed]}")


def test_the_output_verb_refusal_is_pinned_over_the_PARSER_not_over_a_hand_list():
    """The one-verb-per-command guard must be complete over the CLASS, not a list.

    ⛔ THE DEFECT THIS ARM GRADES IS THE ONE THE GUARD ITSELF KEEPS REPEATING. The
    refusal was first written for `--check` + `--render` alone while its own comment
    stated the invariant about the SET, so three more pairs exited **0** having run one
    verb and dropped the other (`#14625` review, P2). The repair enumerated the four
    verbs — and an enumeration is only a class as long as nothing is added to it, so
    the SAME hole reopens the moment a fifth output verb reaches `build_parser()`:
    it would run, the other verb's output would vanish, and every hand-written pair
    list in this file would stay green. That is the shape this arm closes.

    Two directions, because either alone is bypassable:

    * the parser's flag set must be EXACTLY `OUTPUT_VERBS | MODIFIERS`, so a new flag
      is a red that forces a classification rather than slack that rides;
    * every verb's argparse `dest` must be the derived one (`--all-surface` →
      `all_surface`), because `main()` counts a verb as selected by reading that dest
      off the parsed namespace — a verb whose dest did not match would be listed in
      `OUTPUT_VERBS` and silently never counted, i.e. the guard would name it and
      still drop it;
    * and EVERY pair is REFUSED with 2, swept from the tuple rather than typed, so
      the coverage grows with the declaration.

    `--all-surface` is a MODIFIER and is deliberately outside the sweep: the two wide
    census forms must stay legal (the sibling arm asserts their payload, not only
    their exit code), because refusing them would break §1's own recipe.
    """
    parser = census.build_parser()
    # `--help` is argparse's OWN flag: it prints usage and exits before any verb runs,
    # so it is neither an output verb nor a modifier and cannot be combined into a
    # silent drop. Every other long flag is this module's own and must be classified.
    declared = {flag for action in parser._actions
                for flag in action.option_strings
                if flag.startswith("--") and flag != "--help"}
    assert declared == set(census.OUTPUT_VERBS) | set(census.MODIFIERS), (
        "the parser declares a flag that this module has not classified. A flag that "
        "produces output of its own MUST be in `OUTPUT_VERBS` (otherwise a command "
        "selecting it plus another verb runs one and SILENTLY DROPS the other with "
        "rc 0 — measured for three pairs at `#14625`); a flag that only modifies a "
        "run belongs in `MODIFIERS`. Offending: "
        f"{sorted(declared ^ (set(census.OUTPUT_VERBS) | set(census.MODIFIERS)))} "
        f"(parser={sorted(declared)}, OUTPUT_VERBS={sorted(census.OUTPUT_VERBS)}, "
        f"MODIFIERS={sorted(census.MODIFIERS)})")

    dests = {flag: action.dest for action in parser._actions
             for flag in action.option_strings}
    for verb in census.OUTPUT_VERBS:
        derived = verb.removeprefix("--").replace("-", "_")
        assert dests.get(verb) == derived, (
            f"`{verb}` has argparse dest {dests.get(verb)!r}, not the derived "
            f"{derived!r}. `main()` counts a verb as SELECTED by reading that dest "
            "off the parsed namespace, so a mismatched dest leaves the verb listed in "
            "`OUTPUT_VERBS` and never counted — refused in name, dropped in fact")

    for first, second in itertools.combinations(census.OUTPUT_VERBS, 2):
        rc = census.main([first, second])
        assert rc == 2, (
            f"`{first} {second}` answered {rc} — a 0 here reads as 'ran both' when "
            "one verb's output was SILENTLY DROPPED. Both verbs own their own "
            "output stream, so the honest answer is 2 (could not run) and the "
            "message must name both")


def test_a_directory_destination_is_refused_AS_a_directory(tmp_path):
    """A directory destination exits 2 with the TRUE cause, not "a TRACKED path".

    ⛔ `git ls-files --error-unmatch -- <dir>` exits **0** for any directory that
    merely CONTAINS tracked files, so the tracked-path probe claimed
    `--render docs/architecture` and prescribed "Pick an untracked path" while the
    real error is EISDIR — which the write guard names only for a directory holding
    no tracked file (measured at #14625's round-4 review). Exit status was 2 in both
    cases, so this arm grades the DIAGNOSIS: a reader sent to "pick an untracked
    path" re-runs the same command on another directory and gets the same refusal.
    """
    untracked = tmp_path / "empty-dir"
    untracked.mkdir()
    for dest in (ROOT / "docs" / "architecture", untracked):
        proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "cypher_inventory.py"),
             "--render", str(dest)],
            capture_output=True, text=True, cwd=ROOT,
        )
        assert proc.returncode == 2, (
            f"`--render {dest}` must exit 2 (could not run), got {proc.returncode}")
        assert "DIRECTORY" in proc.stderr, (
            f"the refusal for `{dest}` must name the DIRECTORY as the cause; stderr "
            f"was:\n{proc.stderr}")
        assert "TRACKED path" not in proc.stderr, (
            f"`{dest}` was refused as a TRACKED path — the proven FALSE cause for a "
            "directory that contains tracked files (the real error is EISDIR); "
            f"stderr was:\n{proc.stderr}")


def test_an_enumeration_failure_is_could_not_run_never_drift(monkeypatch, tmp_path):
    """`--render`/`--check` answer 2 when the census cannot enumerate the tree.

    `surface_files()` runs `git ls-files … check=True`, so a box with no `git` or no
    index raises — and an uncaught exception exits the interpreter with **1**, the
    code this tool reserves for the DRIFT verdict. `--render` has no drift verdict at
    all, so a lane that could not enumerate would read "the census drifted" and re-cut
    25 pins that were correct; `--check` would report drift about a box that could not
    answer. The probe wrapper closes that for `git ls-files --error-unmatch`; this arm
    closes it for the enumeration, which runs on EVERY path (measured: before the
    guard, `PATH` without `git` gave `FileNotFoundError` and exit 1).

    Both verbs are graded, and the target must not be written — the failure precedes
    the render.
    """
    def boom(*_args, **_kwargs):
        raise FileNotFoundError("No such file or directory: 'git'")

    out = tmp_path / "never.md"
    monkeypatch.setattr(census, "census", boom)
    for argv in (["--render", str(out)], ["--check"], [], ["--markdown"], ["--json"]):
        rc = census.main(argv)
        assert rc == 2, (
            f"`{' '.join(argv) or '(bare census)'}` must exit 2 (could not run), got {rc} — "
            "1 is this tool's DRIFT verdict and would misreport an unreadable tree")
    assert not out.exists(), "the failure precedes the write, so nothing is rendered"
    monkeypatch.undo()

    # ⛔ AND `--json` ENUMERATES TWICE: `rg_totals()` re-reads the index, so a PARTIAL
    # failure (first walk fine, second refused) escaped the first guard and exited 1 —
    # measured with a `git` shim that delegates the first `ls-files` and exits 128 on
    # the second (#13098 review round 12, P2).
    def boom_totals(*_args, **_kwargs):
        raise subprocess.CalledProcessError(128, ["git", "ls-files"])

    monkeypatch.setattr(census, "rg_totals", boom_totals)
    # ⛔ AND DO NOT WALK THE TREE TO GRADE THE SECOND CALL. This arm rides the REQUIRED
    # `python-ci-gate`, and a real `census()` costs ~7 s, so two of them would add ~14 s
    # to every PR to prove something that does not depend on the tree — the same reason
    # the table-shape arm is kept out of the merge gate. The subject is `rg_totals`'s
    # SECOND call, so the first is stubbed with the shape the verbs read.
    monkeypatch.setattr(
        census, "census",
        lambda *_a, **_k: {
            "sites": [], "prefixes": ("tortoise",), "files_scanned": 0,
            "files_with_sites": 0, "non_cypher_door_calls": 0,
            "partial": 0, "unparsed_files": [], "excluded_test_modules": 0,
            "ast_door_calls": 0, "unresolved_files": [],
        },
    )
    for argv in (["--json"], []):
        assert census.main(argv) == 2, (
            f"`{' '.join(argv) or '(bare census)'}` re-enumerates for `rg_totals` "
            f"(directly, or through `report()`); that second call must answer 2 too")


def test_the_json_verb_enumerates_rg_totals_once_and_emits_through_the_writer(
        monkeypatch):
    """`--json` must enumerate `rg_totals()` ONCE, and write its payload through `emit()`.

    ⛔ NEITHER PROPERTY WAS GRADED (#13098 round 5, P2), and both are this change's own
    invariant:
      1. The eager `rg_totals()` call was moved INSIDE the enumeration guard, because a
         SECOND walk that fails after the first succeeded escaped it and exited 1 — the
         DRIFT code. A counting stub asserts exactly ONE call, so re-eager-ifying
         `"rg_totals": rg` (calling it while building the payload) reds here;
      2. the payload must go through `emit()`, or a stdout that cannot be written
         answers 1 or 120 instead of 2 — the `emit` contract stated in its own docstring.
    The tree walk is stubbed: the subject is the call COUNT and the writer, not the census.
    """
    calls = []

    def counting_totals(*args, **kwargs):
        calls.append((args, kwargs))
        return {"door": 0, "bare": 0, "verb": 0}

    monkeypatch.setattr(census, "rg_totals", counting_totals)
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))

    out = io.StringIO()
    monkeypatch.setattr(sys, "stdout", out)
    assert census.main(["--json"]) == 0, "a healthy `--json` run must answer 0"
    assert len(calls) == 1, (
        f"`--json` must enumerate `rg_totals()` exactly ONCE (the second walk is inside "
        f"the guard, never repeated at payload build time); got {len(calls)} call(s)")
    payload = json.loads(out.getvalue())
    assert payload["rg_totals"] == {"door": 0, "bare": 0, "verb": 0}, (
        "the payload must carry the ONE enumeration's totals")

    class _Unwritable(io.StringIO):
        def write(self, _text):
            raise OSError(28, "No space left on device")

        def flush(self):
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(sys, "stdout", _Unwritable())
    assert census.main(["--json"]) == 2, (
        "a payload that cannot be written is 2 (could not run), never 1 (DRIFT) and "
        "never 120 — `--json` must write through `emit()`")


def test_a_stdout_that_cannot_be_written_is_could_not_run_never_drift(monkeypatch, tmp_path):
    """A closed pipe or a full disk is 2 (could not run), never 1 (DRIFT) and never 120.

    ⛔ `--markdown` IS the appendix table — the verb a lane pipes (`| head`) or
    redirects — and it is the one verb whose payload is far larger than the stdout
    buffer. Measured before the guard: `--markdown | head -3` exited **1** with
    `BrokenPipeError`, `--markdown >/dev/full` exited **1** with `OSError ENOSPC`, and
    the smaller BARE verb exited **120**, because its bytes fit the buffer and the
    failure landed at the interpreter's shutdown flush instead. Three statuses, none of
    them "could not run", from the failure class a pipe reaches by accident — and a
    lane reading `1` re-cuts 25 pins that were correct.

    Graded on the writer, not through a subprocess: the point is the returned status,
    and a subprocess would need a real census (~7 s) inside the REQUIRED gate.
    """

    class Failing:
        def __init__(self, err):
            self.err = err

        def write(self, _text):
            raise self.err

        def flush(self):  # pragma: no cover - `write` raises first
            raise self.err

    class Recording:
        def __init__(self):
            self.text = ""
            self.flushed = False

        def write(self, text):
            self.text += text

        def flush(self):
            self.flushed = True

    class FailsOnFlush:
        """A write that BUFFERS and fails at `flush` — the 120 case, and only it.

        ⛔ WITHOUT THIS THE LOAD-BEARING HALF OF THE FIX IS UNGRADED (#13098 review):
        `Failing` raises in `write`, so control never reaches `flush`, and deleting
        `emit()`'s `out.flush()` left every assertion above green while the real
        process regressed to exit **120** at interpreter shutdown (`--markdown >
        /dev/full` measured). A write that appears to succeed and fails on flush is
        exactly the smaller-payload case, so it gets its own double.
        """

        def write(self, _text):
            pass      # buffered: this succeeds

        def flush(self):
            raise OSError(28, "No space left on device")

    assert census.emit("x", Failing(OSError(28, "No space left on device"))) == 2, (
        "a full disk on `--markdown`'s 1,327-row payload must answer 2 — 1 is DRIFT")
    assert census.emit("x", Failing(BrokenPipeError(32, "Broken pipe"))) == 2, (
        "`--markdown | head` must answer 2 — 1 is DRIFT")
    # ⛔ AND THE `None` STREAM: with fd 1 closed at start CPython makes `sys.stdout`
    # `None`, and `None.write` raises AttributeError — which exits 1, the DRIFT code.
    # The bare `print()` this writer replaced was a NO-OP on a None stream, so the
    # guard would otherwise have been the one path that INTRODUCED the misclassification
    # it exists to remove (measured: `--markdown >&-` exited 0 before it, 1 after it).
    monkeypatch.setattr(sys, "stdout", None)
    assert census.emit("x") == 2, (
        "a closed fd 1 (sys.stdout is None) must answer 2 — 1 is DRIFT")
    monkeypatch.undo()

    assert census.emit("x", FailsOnFlush()) == 2, (
        "a write that buffers and fails at FLUSH must answer 2 — returning 0 lets the "
        "shutdown flush become exit 120, which is neither 'could not run' nor DRIFT")
    ok = Recording()
    assert census.emit("row", ok) == 0 and ok.text == "row\n", (
        "the writer still writes when it can")
    assert ok.flushed, (
        "emit() must FLUSH — an unflushed payload fails at interpreter shutdown as 120 "
        "with no diagnostic, which is the regression the explicit flush() exists to stop")

    # ⛔ AND THE TWO CALL SITES, not only the writer. Routing `check()`'s and
    # `--render`'s success lines through `emit` is graded by NOTHING above — the arm
    # calls `emit` directly — so reverting either call site to `print()` + `return 0`
    # restored exit **120** with the whole suite green (measured: a bare
    # `print("hello") >/dev/full` answers 120, because the buffered bytes re-raise at
    # the interpreter's shutdown flush — which is also why the writer detaches fd 1).
    # Drive the verbs themselves, on the cheap shapes: 8 zero-valued pins make
    # `check()` reach its success line with no tree walk, and a stubbed census makes
    # `--render` reach its write line the same way.
    pins = "".join(
        f"<!-- cypher-inventory:{key} = 0 -->\n"
        for key in ("sites", "files", "files_scanned", "unresolved", "candidates",
                    "non_cypher_door_calls", "ast_door_calls", "partial"))
    src = tmp_path / "pins.src.md"
    src.write_text(pins, encoding="utf-8")
    empty = {"sites": [], "files_with_sites": 0, "files_scanned": 0,
             "non_cypher_door_calls": 0, "partial": 0}
    monkeypatch.setattr(
        sys, "stdout", Failing(OSError(28, "No space left on device")))
    assert census.check(src, empty) == 2, (
        "`--check`'s success line must go through `emit`: a full disk on stdout is "
        "2 (could not run), never 120 and never 1 (DRIFT)")
    monkeypatch.setattr(
        census, "census",
        lambda *_a, **_k: {
            "sites": [], "prefixes": ("tortoise",), "files_scanned": 0,
            "files_with_sites": 0, "non_cypher_door_calls": 0, "partial": 0,
            "unparsed_files": [], "excluded_test_modules": 0,
            "ast_door_calls": 0,
        },
    )
    assert census.main(["--render", str(tmp_path / "out.md")]) == 2, (
        "`--render`'s `render: wrote …` line must go through `emit` for the same "
        "reason: the document WAS written, but the tool still cannot report it")


def test_a_failed_stdout_write_is_DETACHED_so_the_shutdown_flush_cannot_return_120():
    """The `_detach_stdout()` half is graded END-TO-END on REAL file descriptors —
    BOTH call sites, because they sit in DIFFERENT `except` branches.

    ⛔ EVERY DOUBLE THE ARM ABOVE USES HAS NO `fileno()`, so `_detach_stdout()` is a
    SUPPRESSED NO-OP in all of them — which means the two calls that make that arm's
    2 survive the interpreter's teardown were graded by NOTHING (#13098 round 11,
    P2). Measured with both calls deleted: `tools/cypher_inventory.py >/dev/full`
    exited **120** (`Exception ignored … OSError: [Errno 28]`) while this suite still
    read `97 passed / 15 skipped`, i.e. a guard the writer's own docstring calls
    "load-bearing" was deletable in silence.

    Graded on the FD, not through a `subprocess` with a real census: the failure this
    protects against happens at TEARDOWN, so re-flushing the object after `emit()`
    returns IS the shutdown flush, and it costs no tree walk inside the required gate.
    """
    if not Path("/dev/full").exists():  # pragma: no cover - Linux/BSD only
        pytest.skip("this platform has no /dev/full to fail a write on")
    with open("/dev/full", "w", encoding="utf-8") as stream:
        assert census.emit("x", stream) == 2, (
            "a full disk on a real FD must answer 2 — 1 is DRIFT")
        # ⛔ THE DETACH ITSELF: without it the failed `flush()` leaves its bytes in
        # the buffer and the interpreter's shutdown flush retries them, replacing the
        # 2 with 120. A re-flush here is that retry, one frame earlier.
        stream.flush()
        assert os.fstat(stream.fileno()).st_rdev == os.stat(os.devnull).st_rdev, (
            "the stream that could not be written was NOT re-pointed at devnull, so "
            "the shutdown flush will re-raise and turn this 'could not run' into 120")
    # ⛔ AND THE OTHER CALL SITE — `except BrokenPipeError` — which the `/dev/full`
    # case above CANNOT reach (a full disk raises ENOSPC, a closed pipe the other
    # exception, and they sit in different `except` branches). Measured: deleting
    # ONLY that branch's `_detach_stdout(out)` left this suite at
    # `98 passed / 15 skipped` while `--check | true` answered **120** on a real
    # invocation, so without this half the arm's own claim that "both call sites"
    # are graded would have been false (#13098 round 12, P2).
    read_end, write_end = os.pipe()
    os.close(read_end)
    with os.fdopen(write_end, "w", encoding="utf-8") as pipe:
        assert census.emit("x", pipe) == 2, (
            "a closed pipe on a real FD must answer 2 — 1 is DRIFT")
        pipe.flush()
        assert os.fstat(pipe.fileno()).st_rdev == os.stat(os.devnull).st_rdev, (
            "a closed pipe was NOT re-pointed at devnull, so the shutdown flush "
            "re-raises BrokenPipeError and turns this 'could not run' into 120")


def test_check_reports_an_unreadable_document_as_could_not_run(tmp_path):
    """A doc that exists but cannot be READ is 2 (could not run), never 1 (drift).

    Same class as the enumeration wrap, in the same verb: an uncaught
    `PermissionError`/`EIO` would exit 1, which this tool reserves for "the pins
    drifted", so a lane would re-cut 25 correct pins over a file it never read.

    ⛔ BOTH HALVES OF `except (OSError, UnicodeDecodeError)` ARE GRADED HERE WITHOUT A
    `chmod` PREMISE — the decode half by the latin-1 document, the `OSError` half by the
    directory. Neither may sit behind `_skip_if_chmod_does_not_deny`: on a root runner
    (this repo's containers, `unshare -r`) that skip is the ONLY coverage for `OSError`,
    so the keyword could be deleted with the file green.
    """
    doc = tmp_path / "src.md"
    doc.write_text("<!-- cypher-inventory:sites = 1327 -->\n", encoding="utf-8")
    # ⛔ THE DECODE HALF COMES FIRST, because the `chmod(0o000)` half can SKIP on a root
    # runner and `pytest.skip` aborts the whole function — placed after it, this
    # assertion would lose its only coverage exactly where the premise above fails.
    # ⛔ AND NOT JUST AN `OSError`: `UnicodeDecodeError` is a ValueError, so it slipped
    # past an `except OSError` in this very guard and exited 1 (measured on a latin-1
    # byte). Same verb, same reserve of the DRIFT code.
    latin1 = tmp_path / "latin1.md"
    latin1.write_bytes(b"<!-- cypher-inventory:sites = 1327 -->\n" + b"\xff\xfe\n")
    assert census.check(latin1, {"sites": []}) == 2, (
        "a document that cannot be DECODED must answer 2 (could not run), not 1 (drift)")
    # ⛔ AND THE `OSError` HALF NEEDS ITS OWN CHMOD-FREE ARM (#13098 round 4): the
    # `chmod(0o000)` row below was the ONLY thing grading `except OSError` in
    # `check()`, and it SKIPS on a root runner — so under `unshare -r` (or a root CI
    # container) narrowing the guard to `except (UnicodeDecodeError,)` left the whole
    # file green (`1 skipped, 109 deselected`, measured). A DIRECTORY is an `OSError`
    # (`IsADirectoryError`) that needs no permission premise, so it grades the half on
    # every runner — the same twin `render()`'s arm already carries.
    assert census.check(tmp_path, {"sites": []}) == 2, (
        "a DIRECTORY as the document must answer 2 (could not run), not 1 (drift)")

    doc.chmod(0o000)
    try:
        _skip_if_chmod_does_not_deny(doc)
        rc = census.check(doc, {"sites": []})
    finally:
        doc.chmod(0o600)
    assert rc == 2, f"an unreadable document must answer 2 (could not run), got {rc}"


def test_check_REFUSES_a_duplicated_pin_instead_of_letting_the_last_win(
    tmp_path, monkeypatch, capsys
):
    """A pin declared twice is "could not run" (2) — never a silent last-wins (0).

    ⛔ THE FALSE PASS THIS CLOSES (#14625 review, round 3, P3): `pinned` was built with a
    dict comprehension over `PINNED.findall`, so a REPEATED key kept only its LAST
    occurrence — measured with a source that declares `sites` as 1339 and then 1332 (26
    pin comments): `--check` printed "check: 25 pinned counts match" and exited **0**,
    i.e. an author who edited the FIRST declaration got a green check for a number
    nobody graded, from the one verb whose whole job is to refuse a wrong number. The
    miscount is invisible by construction: 26 declarations still count as 25 pins.
    """
    src = _source_text()
    # ⛔ DERIVE the declared value; never spell it. A legitimate re-pin moves this
    # number, and a literal here silently DISABLED the arm: measured at #14858's
    # cut (`sites` 1332 -> 1334) the `replace` matched nothing, the "duplicated"
    # source was byte-identical to the original, `--check` answered 0 and THIS
    # test failed — a pin-breaking test rather than a finding about `--check`.
    sites_decl = [v for k, v in census.PINNED.findall(src) if k == "sites"]
    assert len(sites_decl) == 1, (
        f"the premise: the real source declares the `sites` pin exactly once "
        f"(found {sites_decl})")
    sites = sites_decl[0]
    dup = tmp_path / "dup.md"
    # ⛔ THE DUPLICATED LITERAL IS READ FROM THE SOURCE, never typed: this arm used to spell
    # `sites = 1332`, so the day the census legitimately re-cut that pin the `replace` below
    # matched nothing, the copy carried NO duplicate, and the arm redded on a `1` that was the
    # appendix comparison — a test about duplicate pins failing over a number no pin carries
    # (#8694 re-cut it to 1331). The measured pin is what gets duplicated, whatever it is.
    live = re.search(r"<!-- cypher-inventory:sites = (\d+) -->", src)
    assert live, "the real source no longer declares a `sites` pin at all"
    pin = live.group(0)
    dup.write_text(
        src.replace(
            f"<!-- cypher-inventory:sites = {sites} -->",
            f"<!-- cypher-inventory:sites = {int(sites) + 7} -->\n"
            f"<!-- cypher-inventory:sites = {sites} -->",
            1,
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    rc = census.main(["--check", str(dup)])
    assert rc == 2, (
        f"a duplicated pin must answer 2 (could not run) — 0 is the last-wins false "
        f"pass, 1 would send a lane to re-cut pins that are not the problem; got {rc}")
    err = capsys.readouterr().err
    assert "sites" in err and "more than once" in err, (
        f"the refusal must name the duplicated pin so it can be found; stderr:\n{err}")


def test_a_missing_source_or_document_answers_could_not_run_AND_SAYS_WHY(tmp_path, capsys):
    """Both `exists()` refusals answer 2 AND name the path they never found.

    ⛔ MESSAGE-ONLY COVERAGE, and that is the point: with either guard deleted the very
    next `read_text()` raises `FileNotFoundError` (⊂ `OSError`), which the twin guard
    below answers 2 for — so the VERDICT is redundantly covered and only the stderr
    text changes. That is exactly why neither guard was graded by any arm (measured:
    deleting each left 95 passed / 15 skipped): a run told "could not read" instead of
    "no source at <path>" sends the lane looking for a permission problem that is not
    there.
    """
    missing_src = tmp_path / "no-such-source.md"
    with pytest.raises(SystemExit) as refused:
        census.render(missing_src, {"sites": []})
    assert refused.value.code == 2, (
        f"a MISSING source must refuse with 2 (could not run), got {refused.value.code!r}")
    assert f"no source at {missing_src}" in capsys.readouterr().err, (
        "the refusal must NAME the missing path, not report it as a read failure")

    missing_doc = tmp_path / "no-such-doc.md"
    assert census.check(missing_doc, {"sites": []}) == 2, (
        "a MISSING document must answer 2 (could not run), never 1 (drift)")
    assert f"no doc at {missing_doc}" in capsys.readouterr().err, (
        "the refusal must NAME the missing path, not report it as a read failure")


def test_an_unresolvable_render_target_is_could_not_run(tmp_path):
    """A destination that cannot be RESOLVED answers 2, never 1.

    `Path.resolve()` raises `RuntimeError("Symlink loop …")` on ELOOP — a
    `RuntimeError`, not an `OSError` — and the resolve happens before every guard, so
    the traceback escaped and the interpreter exited 1 (this tool's DRIFT code) from
    a verb with no drift verdict. Measured with two symlinks pointing at each other.
    """
    a, b = tmp_path / "a", tmp_path / "b"
    a.symlink_to(b)
    b.symlink_to(a)
    rc = census.main(["--render", str(a / "deep.md")])
    assert rc == 2, (
        f"an unresolvable render target must answer 2 (could not run), got {rc}")


def test_the_renderer_reports_an_unreadable_source_as_could_not_run(tmp_path):
    """`--render` on a source it cannot read answers 2, never 1.

    `--render` has no drift verdict, so an uncaught `PermissionError` (chmod 000) or
    `IsADirectoryError` (a path that exists and is a directory) exits 1 — "the pins
    drifted" — and §7 tells every lane to run this verb. The twin of
    `check()`'s guard, graded here because the two are separate reads.
    """
    unreadable = tmp_path / "src.md"
    unreadable.write_text("<!-- cypher-inventory:sites = 1327 -->\n", encoding="utf-8")
    # ⛔ THE DIRECTORY HALF COMES FIRST: the `chmod(0o000)` half can SKIP on a root runner
    # and `pytest.skip` aborts the whole function, so an assertion placed after it would
    # lose its only coverage exactly where that premise fails.
    with pytest.raises(SystemExit) as refused_dir:
        census.render(tmp_path, {"sites": []})   # exists, and is a directory
    assert refused_dir.value.code == 2, (
        f"a directory as the source must refuse with 2, got {refused_dir.value.code!r}")

    # ⛔ AND NOT JUST AN `OSError` — the twin of `check()`'s pair. `UnicodeDecodeError` is
    # a `ValueError`, so an `except OSError` guard alone let a non-UTF-8 source reach the
    # traceback and exit 1 (the DRIFT code) from a verb that has NO drift verdict. Graded
    # here because the other twin's decode half is graded by `check()`'s arm while this
    # one was graded by NOTHING: dropping the keyword from `render()`'s guard otherwise
    # leaves the whole suite green (measured: 95 passed / 15 skipped, and 110 passed with
    # the doc pin armed, with the decode half removed).
    latin1_src = tmp_path / "latin1-src.md"
    latin1_src.write_bytes(b"# the source, with no pins and no rows\n" + b"\xff\xfe\n")
    with pytest.raises(SystemExit) as refused_latin1:
        census.render(latin1_src, {"sites": []})
    assert refused_latin1.value.code == 2, (
        "a source that cannot be DECODED must refuse with 2 (could not run), got "
        f"{refused_latin1.value.code!r}")

    unreadable.chmod(0o000)
    try:
        _skip_if_chmod_does_not_deny(unreadable)
        with pytest.raises(SystemExit) as refused:
            census.render(unreadable, {"sites": []})
        assert refused.value.code == 2, (
            f"an unreadable SOURCE must refuse with 2 (could not run), got "
            f"{refused.value.code!r}")
    finally:
        unreadable.chmod(0o600)


def test_the_renderer_refuses_to_write_over_the_source(tmp_path, monkeypatch, capsys):
    """`--render <the source>` would corrupt the tracked file AND lock the tool.

    `render()`'s own refusal guards the SOURCE'S CONTENT, never the DESTINATION, so
    pointing `--render` at `CYPHER-INVENTORY.src.md` read the clean source, passed
    that refusal, and wrote source + the appendix rows over the tracked file. That is
    self-locking: `--check` then exits 1 (it carries rows) and `--render` exits 2 (it
    refuses a rowed source), so the tool can neither grade nor repair the tree it
    just wrote. §7 tells every lane to run this verb, so a mistyped path is the
    plausible route to the conflict this split exists to remove.

    ⛔ AND THE SOURCE IS BUILT IN A THROWAWAY GIT TREE, NOT IN THIS CHECKOUT: this arm
    is graded by MUTATION, and the write it guards IS reachable — neutralise the source
    branch, make the tracking probe answer "not tracked" (an UNTRACKED source, or an
    empty index), and the pre-fix body wrote the appendix over the REAL
    `docs/architecture/CYPHER-INVENTORY.src.md`, taking any uncommitted edit to the source
    with it.

    ⛔ WHICH IS WHY THE PRECONDITION IS STATED, NOT ASSUMED: with the source TRACKED the
    probe refuses first and nothing is written (the path the comment below records), and
    outside a work tree the census refuses before the write is ever reached. So the one
    mutation that writes is the probe-answering-"not tracked" one, and that is the reason
    this arm builds its source in a scratch tree rather than over the tracked file. The
    scratch source is `git add`ed so the TRACKED-PATH branch stays reachable, which is
    what keeps the stderr assertion below discriminating.

    In-process and cheap: the guard sits BEFORE the census, so this never walks the
    tree; the source is compared byte-for-byte to prove nothing was written.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", src.name], check=True)
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))

    before = src.read_bytes()
    rc = census.main(["--render", src.relative_to(repo).as_posix()])
    assert rc == 2, f"`--render <source>` must exit 2, got {rc}"
    assert src.read_bytes() == before, (
        "the SOURCE was rewritten — the guard must refuse before writing")
    # ⛔ ASSERT THE BRANCH, NOT JUST THE EXIT CODE (#13098 round 3): the source is
    # ALSO tracked, so `git ls-files` refuses it too — an exit-2-only assertion
    # therefore stays green if the `target == DOC_SRC` branch is DELETED, and that
    # branch is the one that still holds where `git ls-files` cannot answer at all:
    # an UNTRACKED source, or a tree with no index (exit 128). ⛔ NOT the
    # modify/delete case — measured in a scratch repo, an index with a `UD` path
    # makes `git ls-files --error-unmatch` print the path at both stages and exit 0,
    # so THAT state is caught by the tracked-path branch above.
    assert "refusing to render over the SOURCE" in capsys.readouterr().err, (
        "refused, but by the TRACKED-PATH branch rather than the SOURCE branch — "
        "the source-specific guard is then pinned by nothing")


def test_the_renderer_refuses_to_write_over_a_tracked_path(tmp_path, monkeypatch):
    """…and over ANY tracked path, not only the source.

    ⛔ THE TRACKED-PATH BRANCH IS PINNED WITHOUT RISKING A REAL FILE — not even under
    this arm's own mutant: the target is built inside a THROWAWAY git work tree, so a
    regressed guard writes its document into `tmp_path` and never into this
    repository. The tool's `git ls-files` probe is the thing under test, so it is the
    thing replaced — a fake that reports "tracked" for a path that does not exist. If
    the guard is present, nothing is written and the target stays absent; if it
    regressed, this reds on the assertion below.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    target = repo / "docs" / "architecture" / "refuse-me.md"
    target.parent.mkdir(parents=True)
    # ⛔ THE PREMISE IS THE ISOLATION, NOT "nothing is there yet": the scratch repo is
    # created fresh by `_scratch_repo`, so a pre-existence check on the target could
    # never fire — it is unfalsifiable. What IS load-bearing is that a REGRESSED guard
    # writes inside the throwaway tree, so that is what is asserted.
    assert repo in target.parents, (
        "the target must live inside the SCRATCH repo: a regressed guard writes into "
        "`tmp_path`, never into this checkout")
    real_run = census.subprocess.run

    def fake_run(cmd, **kwargs):
        if list(cmd[:2]) == ["git", "ls-files"]:
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(census.subprocess, "run", fake_run)
    rc = census.main(["--render", target.relative_to(repo).as_posix()])
    assert rc == 2, f"`--render <tracked path>` must exit 2, got {rc}"
    assert not target.exists(), (
        "the guard must refuse before writing — a rendered document over a tracked "
        "path is the artifact this split exists to prevent")


def test_the_renderer_refuses_to_write_over_git_metadata(tmp_path, monkeypatch, capsys):
    """…and over GIT METADATA, which the tracked-path probe cannot see at all.

    ⛔ THE TRACKED-PATH PROBE IS BLIND HERE BY CONSTRUCTION: it asks `git ls-files`
    "is this path in the index", and `.git/config`, `.git/index`, `.git/HEAD` and
    every ref are untracked, so all of them passed it. Measured before this arm was
    written, in a scratch repo: `--render .git/config` exited **0** having read the
    source and written 144,193 bytes over the 92-byte repository config — silent
    destruction of git metadata that no git command can restore, from the verb §7
    tells every lane to run (#14625 review, P2).

    The target is a THROWAWAY repo's `.git/config`, so a regressed guard destroys
    `tmp_path`'s config and never this checkout's; the assertion is that the bytes
    are untouched, which is what "refused before anything was written" means.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    target = repo / ".git" / "config"
    assert target.is_file(), (
        "the premise is that git metadata ALREADY exists at the target: \n"
        "`git init` wrote it, and a pre-existence check on nothing would prove nothing")
    before = target.read_bytes()
    rc = census.main(["--render", ".git/config"])
    assert rc == 2, f"`--render .git/config` must exit 2, got {rc}"
    assert target.read_bytes() == before, (
        "the guard must refuse before writing — `--render` over git metadata is "
        "unrecoverable, and it exited 0 before this arm existed")
    err = capsys.readouterr().err
    assert "GIT METADATA" in err, (
        f"the refusal must say WHICH class it hit, not 'pick an untracked path'; "
        f"stderr:\n{err}")


def test_the_renderer_refuses_a_linked_worktrees_dot_git_FILE(tmp_path, monkeypatch, capsys):
    """…and the metadata path the `rev-parse` probe cannot see: a worktree's `.git` FILE.

    ⛔ IN A LINKED WORKTREE `.git` IS A REGULAR FILE holding `gitdir: …`, AND IT IS NOT
    INSIDE EITHER DIRECTORY `git rev-parse --git-dir --git-common-dir` REPORTS: from a
    worktree those answer `<common>/worktrees/<name>` and `<common>`, while the link is
    `<worktree>/.git`. So the probe-only guard above keeps the write for the one path a
    lane in a worktree is most likely to type — measured at `037d0c68` before this arm
    existed: `--render .git` printed `render: wrote 4 lines`, exited **0**, replaced the
    file, and every later `git` call in that worktree answered **128**, i.e. the
    worktree was detached from its repository and no `git` command restores it.

    The worktree here is REAL (`git worktree add`) and the arm proves the link still
    RESOLVES afterwards, so it cannot pass on a refusal that happened to leave a
    half-written file behind.
    """
    main_repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    subprocess.run(
        ["git", "-C", str(main_repo), "-c", "user.name=t", "-c", "user.email=t@e",
         "commit", "-q", "--allow-empty", "-m", "seed"], check=True)
    wt = tmp_path / "wt"
    subprocess.run(["git", "-C", str(main_repo), "worktree", "add", "-q", str(wt)],
                   check=True)
    src = wt / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", wt)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", wt / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    link = wt / ".git"
    assert link.is_file(), (
        "the premise: in a linked worktree `.git` is a FILE, which is the shape a "
        "probe over the reported git dirs cannot reach")
    reported = subprocess.run(
        ["git", "-C", str(wt), "rev-parse", "--git-dir", "--git-common-dir"],
        capture_output=True, text=True, check=True)
    assert all(
        str(link.resolve()) != str((wt / line.strip()).resolve())
        for line in reported.stdout.splitlines() if line.strip()
    ), (
        "the premise: the link is NOT one of the dirs the probe reports — if that ever "
        "changes, the probe half covers this case and the component half is redundant")
    before = link.read_bytes()
    rc = census.main(["--render", ".git"])
    assert rc == 2, f"`--render .git` in a linked worktree must exit 2, got {rc}"
    assert link.read_bytes() == before, (
        "the worktree's git LINK was overwritten — the worktree is now detached from "
        "its repository and no `git` command restores it")
    resolved = subprocess.run(
        ["git", "-C", str(wt), "rev-parse", "--git-dir"],
        capture_output=True, text=True)
    assert resolved.returncode == 0, (
        f"the worktree no longer resolves its git dir: {resolved.stderr}")
    assert "GIT METADATA" in capsys.readouterr().err, (
        "the refusal must name the class it hit, like its `.git/config` sibling")


def test_the_renderer_refuses_a_separate_git_dir_OUTSIDE_the_work_tree(tmp_path, monkeypatch):
    """…and the half the `.git` COMPONENT cannot see: metadata living outside the tree.

    ⛔ `git init --separate-git-dir=<abs>` puts the repository's metadata in a directory
    whose name is not `.git` and which is NOT under the work tree, so the component half
    of the guard keeps the write and the render lands in `<meta>/config` — the same
    unrecoverable destruction, one layout over. This is the arm that makes the
    `rev-parse` probe LOAD-BEARING rather than decorative: with it removed, this row is
    the only one that reds (every other metadata destination carries a `.git`
    component).
    """
    meta = tmp_path / "meta"
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", f"--separate-git-dir={meta}", str(repo)],
                   check=True)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    config = meta / "config"
    assert config.is_file(), (
        "the premise: this layout's metadata lives OUTSIDE the work tree")
    assert ".git" not in config.parts, (
        "the premise: and it carries no `.git` component, so only the probe can see it")
    before = config.read_bytes()
    rc = census.main(["--render", str(config)])
    assert rc == 2, f"`--render <separate git dir>/config` must exit 2, got {rc}"
    assert config.read_bytes() == before, (
        "the separate git dir's config was REWRITTEN — the probe half of the guard "
        "is what refuses this layout")


def test_an_unanswerable_git_metadata_probe_is_REFUSED_not_read_as_harmless(
    tmp_path, monkeypatch, capsys
):
    """…and a probe that CANNOT ANSWER is refused, never read as "not metadata".

    ⛔ THE FAIL-OPEN THIS CLOSES (#14625 review, P1): the guard only acted when
    `git rev-parse` exited 0, so a layout git could not read — or a broken git —
    turned the whole metadata guard into a no-op. Measured at `bf0dbcf9` by forcing the
    probe to exit 128 on a `--separate-git-dir` target: the render landed, rc=0, over a
    repository config no git command can restore.

    The destination is OUTSIDE `ROOT`, so the tracked-path probe does not run and the
    only subprocess in this path is the one under test.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "doc.md"

    def _unanswerable(cmd, **_k):
        # ⛔ ONLY THE METADATA PROBE IS MADE UNANSWERABLE (#14625 review, P2). The
        # TRACKED-path probe runs first and, since the fix this arm's neighbour names,
        # refuses a non-zero exit of its own — so a blanket fake would be caught one
        # guard EARLIER and this arm would grade the wrong refusal (it reds on the
        # "GIT METADATA" message below). Answering that probe honestly is what keeps
        # this arm the only executable assertion for the metadata guard's own
        # could-not-answer path.
        if list(cmd[:2]) == ["git", "ls-files"]:
            return subprocess.CompletedProcess(
                args=cmd, returncode=1, stdout="",
                stderr="error: pathspec 'doc.md' did not match any file(s) known to git\n",
            )
        # ⛔ AND SINCE #14625's ROUND-6 REVIEW THERE IS A SECOND PROBE: an `ls-files`
        # rc 1 is an answer about the INDEX, so `_path_in_HEAD` asks HEAD before it
        # permits (an absent index says "not tracked" about a path a commit still names).
        # This fake answered every other call at 128, so that second probe came back
        # unreadable and the guard refused ONE SCREEN EARLIER — the arm then graded the
        # TRACKING refusal instead of the metadata one, which is exactly the "caught one
        # guard earlier" failure its own comment below names. Answering this probe
        # honestly (an empty HEAD, so the path is not committed) keeps this the only
        # executable assertion for the METADATA guard's could-not-answer path.
        if list(cmd[:2]) == ["git", "ls-tree"]:
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout="", stderr="")
        return subprocess.CompletedProcess(
            args=cmd, returncode=128, stdout="",
            stderr="fatal: unable to read repository\n",
        )

    monkeypatch.setattr(census.subprocess, "run", _unanswerable)
    rc = census.main(["--render", str(target)])
    assert rc == 2, (
        f"an unanswerable metadata probe must exit 2 (could not run), got {rc}; "
        "0 here is the fail-open that let a separate git dir's config be overwritten")
    assert not target.exists(), (
        "the write landed on a probe that never answered — 'cannot determine' must "
        "not be read as 'not metadata'")
    err = capsys.readouterr().err
    assert "GIT METADATA" in err, (
        f"the refusal must say the class it could not rule out; stderr:\n{err}")


def test_a_plain_directory_destination_is_NOT_refused_by_the_metadata_guard(
    tmp_path, monkeypatch
):
    """…and the fail-closed arm above does not over-block a plain directory.

    ⛔ THE COUNTERWEIGHT TO IT: treating EVERY non-zero probe as metadata refuses
    `--render /tmp/x.md`, which is a legitimate destination (and what a lane running a
    one-off comparison uses). git's own `not a git repository`, with no `.git` entry on
    any ancestor, is the ONE answer that permits the write — so the pair fails closed
    without turning a refusal (P2-shaped friction) into a wall on the common case.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    outside = tmp_path / "plain"
    outside.mkdir()
    target = outside / "doc.md"
    # ⛔ THE PERMIT HAS TWO HALVES AND ONLY ONE OF THEM IS STUBBED, so the other is
    # ASSERTED rather than read from whatever filesystem the suite happens to run on
    # (#14625 review, round 3, P3): the stub below names git's answer, while
    # `plainly_outside` ALSO asks the real filesystem whether any ancestor carries git
    # metadata — and an ambient `tmp_path` under such a directory would make this arm
    # pass or fail for a reason it does not name. The premise is that it carries none.
    assert not any(
        census._looks_like_git_metadata(parent)
        for parent in (outside, *outside.parents)
    ), (
        "the premise: this arm proves the PLAIN-directory permit, so no ancestor of "
        "tmp_path may look like git metadata — the suite is running under a tree that "
        "does, and the permit below would be graded for the wrong reason")

    def _not_a_repo(*_a, **_k):
        return subprocess.CompletedProcess(
            args=[], returncode=128, stdout="",
            stderr=("fatal: not a git repository (or any of the parent "
                    "directories): .git\n"),
        )

    monkeypatch.setattr(census.subprocess, "run", _not_a_repo)
    rc = census.main(["--render", str(target)])
    assert rc == 0, (
        f"a plain directory is a legitimate destination — an honest 'not a "
        f"repository' must not be refused; got rc={rc}")
    assert target.is_file(), "the document was not written to a legitimate destination"


def test_a_metadata_probe_that_never_answers_is_bounded_and_REFUSED(
    tmp_path, monkeypatch, capsys
):
    """A git that never answers must REFUSE, not hang `--render` forever.

    ⛔ THE COMMENT WAS A CLAIM WITH NO CODE BEHIND IT (#14625 review, P3). The refusal
    block counted "a timeout" among the failures that refuse, but no `timeout=` was
    passed, so a hung git hung the tool: measured at `9e477cdb` with a `git` that
    sleeps, an external `timeout 40` returned **124** — no refusal printed, nothing
    written, and no bound of the tool's own. A probe that never finishes protects
    nothing; it just moves the fail-open from "wrote over the metadata" to "never
    returned".

    Pinned at the exception boundary rather than with a sleeping subprocess, so the
    arm costs no wall clock: the subject is the `TimeoutExpired` exit path, and
    `timeout=` being passed at all is asserted separately below.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    outside = tmp_path / "outside"
    outside.mkdir()
    target = outside / "doc.md"
    probe: dict = {}
    real_run = subprocess.run

    def _hangs(argv, *args, **kwargs):
        # ⛔ ONLY THE METADATA PROBE. `census.subprocess` IS the module, so patching its
        # `run` reaches EVERY subprocess in `main()` — including the tracked-path probe,
        # which answers first. Delegating everything but `rev-parse` keeps this arm about
        # the one bound it pins. ⛔ The tracked probe HAS its own bound and its own
        # `TimeoutExpired` arm now (a later commit added both, after this arm was
        # written), and neither is graded here: this fake delegates that call, so it
        # cannot see whether a `timeout=` was passed. That gap is what
        # `test_EVERY_git_probe_carries_the_modules_own_timeout_bound` closes.
        if list(argv[:2]) == ["git", "rev-parse"]:
            # ⛔ NOT `probe.update(kwargs)`. `python3 tools/sdk_privatise.py --check` is a
            # RATCHET over untyped `.update(`/`.query(`/`.delete(` receivers and this
            # arm's landing RAISED it (measured at this head: 11912 -> 11913 overall,
            # `seen.update` 103 -> 104, `python-ci` step `run: python3
            # tools/sdk_privatise.py --check` rc 0 -> 1). A test helper is not worth a
            # ratchet exception, so the kwargs are stored under one key.
            probe["passed_kwargs"] = kwargs
            raise subprocess.TimeoutExpired(
                cmd=argv, timeout=kwargs.get("timeout"))
        return real_run(argv, *args, **kwargs)

    monkeypatch.setattr(census.subprocess, "run", _hangs)
    rc = census.main(["--render", str(target)])
    passed = probe.get("passed_kwargs")
    assert passed is not None, (
        "the metadata probe passed no `timeout=` — the refusal below claims a timeout "
        "REFUSES, so an unbounded probe lets a hung git hang `--render`")
    assert passed.get("timeout") == census._GIT_PROBE_TIMEOUT_S, (
        f"the probe's bound must be the module's own; got {passed.get('timeout')}")
    assert rc == 2, (
        f"a timed-out probe must exit 2 (could not run), got {rc} — `TimeoutExpired` "
        "is not an `OSError`, so without its own arm it raises out of `main()`")
    assert not target.exists(), "the write landed on a probe that never answered"
    err = capsys.readouterr().err
    assert "GIT METADATA" in err and "did not answer" in err, (
        f"the timeout refusal must say what it could not rule out; stderr:\n{err}")


def test_a_git_that_never_answers_makes_could_not_run_not_drift(tmp_path, monkeypatch, capsys):
    """A hung `git` anywhere in the pipeline answers 2 — never the DRIFT code 1.

    ⛔ BOUNDING THE METADATA PROBE ALONE WAS NOT ENOUGH (#14625 review, P3, measured)
    and this arm is why. `--render` runs the TRACKED-path probe first, and both
    `--check` and the default verb run the census's own `git ls-files`, so a hung git
    still hung the tool even after the metadata probe carried a `timeout=` — an
    external `timeout 90` returned **124**. Worse, an uncaught `TimeoutExpired` is not
    in the `(OSError, CalledProcessError)` tuples that guard the census, so it would
    exit **1**, which this tool reserves for `the pins drifted`: a lane on a wedged box
    would be told to re-cut 25 correct pins.

    Every git call is made to hang at once; all three verbs must answer 2.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")

    def _hangs(argv, *_a, **kwargs):
        raise subprocess.TimeoutExpired(cmd=argv, timeout=kwargs.get("timeout"))

    monkeypatch.setattr(census.subprocess, "run", _hangs)
    target = tmp_path / "doc.md"
    for argv, label in (
        (["--check"], "--check"),
        ([], "the default verb"),
        (["--render", str(target)], "--render"),
    ):
        rc = census.main(argv)
        assert rc == 2, (
            f"{label} answered {rc} on a hung git; 1 is the DRIFT verdict, so anything "
            "but 2 sends a lane to re-cut pins that a wedged box could not measure")
    assert not target.exists(), "the write landed although no git call answered"
    err = capsys.readouterr().err
    assert "could not" in err.lower(), (
        f"each refusal must read as 'could not run'; stderr:\n{err}")


def test_a_repository_BETWEEN_ROOT_and_the_destination_cannot_permit_what_it_tracks(
    tmp_path, monkeypatch, capsys
):
    """…and two named providers are still an enumeration — ask every BOUNDARY.

    ⛔ THE ROUNDS KEPT LOSING TO NESTING DEPTH (#14625 review, round 10, P3,
    measured). Round 7 fixed the destination's own repository; round 8 added ROOT. The
    shape both miss sits BETWEEN them: `ROOT/inner` tracks `deeper/docs/DOC.md`,
    `ROOT/inner/deeper` is a second repository whose commit does not name it, and ROOT
    does not track it either — so the destination half answers "untracked", the ROOT
    half answers "untracked", and `--render` replaced 11 bytes of content `inner`'s index
    AND HEAD both hold at **rc 0**, no stderr. Two named providers is an enumeration that
    the next nesting level defeats, so the guard asks ROOT, every ancestor directory
    below it that holds a `.git`, and the destination's own directory; a refusal from any
    one is the verdict, which is MONOTONE (a provider can only add refusals).

    This arm pins the intermediate boundary: drop it and it reds.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    inner = repo / "inner"
    keeper = inner / "deeper" / "docs" / "DOC.md"
    keeper.parent.mkdir(parents=True)
    keeper.write_text("keep me\n", encoding="utf-8")
    inner.mkdir(exist_ok=True)
    subprocess.run(["git", "-C", str(inner), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(inner), "add", "--", "deeper/docs/DOC.md"], check=True)
    subprocess.run(
        ["git", "-C", str(inner), "-c", "user.email=a@b", "-c", "user.name=a",
         "commit", "-qm", "inner tracks it"],
        check=True,
    )
    deeper = inner / "deeper"
    # ⛔ THE DEEPER REPOSITORY GETS A COMMIT THAT DOES NOT NAME THE KEEPER, and NOT via
    # `git add -A`: that would put the keeper in the DEEPER index and the destination
    # half would refuse for the wrong reason — the vacuous-fixture trap round 10's
    # reviewer hit first and had to rebuild its row-2 fixture for.
    config = ["-c", "user.email=a@b", "-c", "user.name=a"]
    subprocess.run(["git", "-C", str(deeper), "init", "-q"], check=True)
    (deeper / "placeholder.txt").write_text("unrelated\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(deeper), "add", "--", "placeholder.txt"], check=True)
    subprocess.run(["git", "-C", str(deeper), *config, "commit", "-qm", "unrelated"],
                   check=True)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # ALL THREE HALVES OF THE PREMISE MEASURED: only the INTERMEDIATE repository may
    # know the path, or the arm would grade the ROOT or the destination half instead.
    root_answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "inner/deeper/docs/DOC.md"],
        cwd=repo, capture_output=True, text=True, env=census._git_env(),
    )
    assert root_answer.returncode == 1, (
        "the premise: ROOT must NOT track the destination; got "
        f"rc={root_answer.returncode}")
    inner_answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "deeper/docs/DOC.md"],
        cwd=inner, capture_output=True, text=True, env=census._git_env(),
    )
    assert inner_answer.returncode == 0, (
        "the premise: the INTERMEDIATE repository must track it; got "
        f"rc={inner_answer.returncode} — without that there is nothing for it to refuse")
    dest_answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "docs/DOC.md"],
        cwd=deeper, capture_output=True, text=True, env=census._git_env(),
    )
    assert dest_answer.returncode == 1, (
        "the premise: the DESTINATION's own repository must NOT name it; got "
        f"rc={dest_answer.returncode} — if it did, this arm would grade the "
        "destination half rather than the boundary between")
    before = keeper.read_bytes()
    rc = census.main(["--render", keeper.relative_to(repo).as_posix()])
    assert rc == 2, (
        f"an INTERMEDIATE repository must not permit what it tracks, got {rc} — "
        "asking only ROOT and the destination misses every boundary between them")
    err = capsys.readouterr().err
    assert "TRACKED path" in err, f"the refusal must name the tracked path; stderr:\n{err}"
    assert keeper.read_bytes() == before, (
        "tracked content was overwritten: the guard asked two providers and the "
        "repository that tracks the path was neither of them")


def test_a_LINKED_WORKTREE_boundary_cannot_permit_what_it_tracks(
    tmp_path, monkeypatch, capsys
):
    """…and a boundary is a boundary whether its `.git` is a DIRECTORY or a FILE.

    ⛔ A DECLARED SHAPE WITH NO ARM IS HOW ROUNDS 5, 7, 8, 10 AND 11 EACH SHIPPED A
    FAIL-OPEN (#14625 review, round 12, P2, measured). `_destination_probes` decides a
    boundary with `os.path.lexists(boundary / ".git")`, whose docstring names three
    shapes: a nested repository (`.git` directory), a LINKED WORKTREE (a `.git` FILE
    holding `gitdir:`), and a submodule's gitlink. BOTH boundary arms above build `.git`
    DIRECTORIES, so a one-token refactor to `(boundary / ".git").is_dir()` deleted the
    worktree boundary with the suite GREEN — measured: the shape below then answered
    PERMIT and overwrote content the worktree's repository held in its index AND HEAD,
    while every arm passed.

    `.worktrees/` is this fleet's standard lane layout, so the shape is the PRODUCTION
    one, not an exotic nesting: the intermediate boundary here is a real
    `git worktree add` checkout, its `.git` is a FILE, and the repository it belongs to
    tracks the destination.

    This arm pins the FILE form: revert `lexists` to `is_dir` and it reds.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    config = ["-c", "user.email=a@b", "-c", "user.name=a"]
    # The repository the intermediate boundary BELONGS to — a separate checkout, so the
    # worktree's `.git` is a FILE that names this gitdir rather than a directory.
    source = tmp_path / "source"
    source.mkdir()
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    source_keeper = source / "inner" / "docs" / "DOC.md"
    source_keeper.parent.mkdir(parents=True)
    source_keeper.write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(source), "add", "--", "inner/docs/DOC.md"],
                   check=True)
    subprocess.run(["git", "-C", str(source), *config, "commit", "-qm", "source tracks it"],
                   check=True)
    wt = repo / "wt"
    subprocess.run(["git", "-C", str(source), "worktree", "add", "-q", str(wt),
                    "-b", "wt-branch"], check=True)
    # ⛔ THE KEEPER IS THE WORKTREE'S OWN COPY, not the source's: the destination has to
    # sit under ROOT for the in-ROOT branch to be graded, and the write must be able to
    # reach the file the WORKTREE's repository tracks.
    keeper = wt / "inner" / "docs" / "DOC.md"
    # ⛔ THE PREMISE, ASSERTED WHERE IT IS CONSTRUCTED: this only grades the FILE form if
    # the boundary's `.git` really is a file. A git that ever materialised a worktree as
    # a directory would make this arm a duplicate of the two above rather than a new one.
    assert (wt / ".git").is_file() and not (wt / ".git").is_dir(), (
        "the premise: a linked worktree's `.git` must be a FILE; got "
        f"is_file={(wt / '.git').is_file()} is_dir={(wt / '.git').is_dir()}")
    # The nested repository BELOW the boundary, committed WITHOUT the keeper — the shape
    # that makes the innermost provider answer "untracked", so only the worktree
    # boundary can refuse. NOT via `git add -A`: that would put the keeper in the nested
    # index and the destination half would refuse for the wrong reason (the vacuous
    # fixture trap the round-10 reviewer hit).
    inner = wt / "inner"
    subprocess.run(["git", "-C", str(inner), "init", "-q"], check=True)
    (inner / "placeholder.txt").write_text("unrelated\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(inner), "add", "--", "placeholder.txt"], check=True)
    subprocess.run(["git", "-C", str(inner), *config, "commit", "-qm", "unrelated"],
                   check=True)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    rel = keeper.relative_to(repo).as_posix()
    # ALL THREE HALVES OF THE PREMISE MEASURED, so a refusal cannot come from the wrong
    # provider: ROOT must not know the path, the WORKTREE must, the nested repo must not.
    for what, cwd, spec, want in (
        ("ROOT", repo, rel, 1),
        ("the LINKED WORKTREE", wt, "inner/docs/DOC.md", 0),
        ("the NESTED repository", inner, "docs/DOC.md", 1),
    ):
        answer = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", spec],
            cwd=cwd, capture_output=True, text=True, env=census._git_env(),
        )
        assert answer.returncode == want, (
            f"the premise: {what} must answer rc={want} about {spec}; got "
            f"rc={answer.returncode} — without that this arm grades some other provider")
    before = keeper.read_bytes()
    rc = census.main(["--render", rel])
    assert rc == 2, (
        f"a LINKED-WORKTREE boundary must not permit what its repository tracks, got "
        f"{rc} — a `.git` FILE is a boundary exactly like a `.git` directory, and "
        "`is_dir()` in place of `lexists` silently deletes it from the walk")
    err = capsys.readouterr().err
    assert "TRACKED path" in err, f"the refusal must name the tracked path; stderr:\n{err}"
    assert keeper.read_bytes() == before, (
        "tracked content was overwritten: the worktree's `.git` is a FILE and the walk "
        "did not treat it as a repository boundary")


def test_a_repository_ABOVE_ROOT_cannot_permit_what_it_tracks(
    tmp_path, monkeypatch, capsys
):
    """…and ROOT is not a fence: a repository ABOVE it is a boundary too.

    ⛔ THE WALK USED TO STOP AT ROOT (#14625 review, round 12, P2, measured). It was
    justified by "a linked worktree's ancestors include the MAIN checkout, which tracks
    the same relative paths" — and that justification is FALSE, measured: the main
    checkout is asked with the WORKTREE-RELATIVE remainder (`.worktrees/<lane>/docs/…`),
    which it does not track, so `ls-files --error-unmatch` answers rc 1 and permits. The
    stop bought no protection and cost the outermost provider, leaving this shape open:
    `outer` commits `inner/sub/docs/DOC.md`; `inner` is a repository created later whose
    commit does not name it; ROOT is `inner/sub`. `--render docs/DOC.md` exited **0** and
    replaced 8 bytes of content `outer`'s index AND HEAD both hold.

    This arm pins the walk PAST ROOT: reinstate the stop and it reds.
    """
    config = ["-c", "user.email=a@b", "-c", "user.name=a"]
    outer = tmp_path / "outer"
    outer.mkdir()
    subprocess.run(["git", "init", "-q", str(outer)], check=True)
    keeper = outer / "inner" / "sub" / "docs" / "DOC.md"
    keeper.parent.mkdir(parents=True)
    keeper.write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(outer), "add", "--", "inner/sub/docs/DOC.md"],
                   check=True)
    subprocess.run(["git", "-C", str(outer), *config, "commit", "-qm", "outer tracks it"],
                   check=True)
    # The nested repository BETWEEN the above-ROOT repository and ROOT, committed WITHOUT
    # the keeper — so the INNERMOST provider permits and only the repository ABOVE ROOT
    # can refuse.
    inner = outer / "inner"
    subprocess.run(["git", "-C", str(inner), "init", "-q"], check=True)
    (inner / "placeholder.txt").write_text("unrelated\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(inner), "add", "--", "placeholder.txt"], check=True)
    subprocess.run(["git", "-C", str(inner), *config, "commit", "-qm", "unrelated"],
                   check=True)
    top = inner / "sub"
    monkeypatch.setattr(census, "ROOT", top)
    src = top / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", top / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # THE PREMISE, MEASURED: ROOT itself holds no repository (so its own probe answers
    # from the INNERMOST enclosing one, a permit), that innermost repository permits, and
    # the ONLY provider that tracks the path is the repository ABOVE ROOT.
    assert not (top / ".git").exists(), (
        "the premise: ROOT must not itself be a repository, or the walk would be "
        "asking a provider inside it rather than one above")
    for what, cwd, spec, want in (
        ("the INNERMOST repository", inner, "sub/docs/DOC.md", 1),
        ("the repository ABOVE ROOT", outer, "inner/sub/docs/DOC.md", 0),
    ):
        answer = subprocess.run(
            ["git", "ls-files", "--error-unmatch", "--", spec],
            cwd=cwd, capture_output=True, text=True, env=census._git_env(),
        )
        assert answer.returncode == want, (
            f"the premise: {what} must answer rc={want} about {spec}; got "
            f"rc={answer.returncode} — without that this arm grades some other provider")
    before = keeper.read_bytes()
    rc = census.main(["--render", keeper.relative_to(top).as_posix()])
    assert rc == 2, (
        f"a repository ABOVE ROOT must not permit what it tracks, got {rc} — stopping "
        "the walk at ROOT drops the outermost provider, and a worktree lane is asked "
        "with a remainder its main checkout does not track, so the stop protects nothing")
    err = capsys.readouterr().err
    assert "TRACKED path" in err, f"the refusal must name the tracked path; stderr:\n{err}"
    assert keeper.read_bytes() == before, (
        "tracked content was overwritten: the repository above ROOT was never asked")


def test_a_repository_ABOVE_an_OUT_of_ROOT_destination_cannot_permit_what_it_tracks(
    tmp_path, monkeypatch, capsys
):
    """…and the boundary walk is not skipped for a destination OUTSIDE `ROOT`.

    ⛔ THE WALK WAS BUILT INSIDE `if rel is not None:` (#14625 review, round 11, P2,
    measured). So this arm — the arm above with ROOT swapped for an UNRELATED
    repository — took the other branch, which produced exactly ONE provider, and ONE
    `git -C` invocation answers from the INNERMOST repository git discovers, never an
    enclosing one (`git-ls-files(1)`: `--error-unmatch` is a membership test on the
    CURRENT repository's index and does not search ancestors). `--render` exited **0**,
    no stderr, and replaced content the OUTER repository's index AND HEAD both hold.

    The trigger is the BRANCH, not a deeper nesting level, which is why no in-ROOT arm
    could see it: `peer` is a sibling of ROOT, so `target.relative_to(ROOT)` raises and
    `rel` is None. Every premise below is measured, and the destination's own
    repository answers "untracked" so this cannot grade the destination half.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)  # ROOT — unrelated to `peer`
    peer = tmp_path / "peer"  # the OUTER repository: NOT ROOT, which is the whole point
    keeper = peer / "inner" / "deeper" / "docs" / "DOC.md"
    keeper.parent.mkdir(parents=True)
    keeper.write_text("keep me\n", encoding="utf-8")
    config = ["-c", "user.email=a@b", "-c", "user.name=a"]
    subprocess.run(["git", "-C", str(peer), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(peer), "add", "--", "inner/deeper/docs/DOC.md"], check=True)
    subprocess.run(
        ["git", "-C", str(peer), *config, "commit", "-qm", "peer tracks it"],
        check=True,
    )
    deeper = peer / "inner" / "deeper"
    # ⛔ THE DESTINATION'S OWN REPOSITORY GETS A COMMIT THAT DOES NOT NAME THE KEEPER,
    # and NOT via `git add -A`: that would put the keeper in THIS index and the
    # destination half would refuse for the wrong reason (the vacuous-fixture trap the
    # arm above names).
    subprocess.run(["git", "-C", str(deeper), "init", "-q"], check=True)
    (deeper / "placeholder.txt").write_text("unrelated\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(deeper), "add", "--", "placeholder.txt"], check=True)
    subprocess.run(
        ["git", "-C", str(deeper), *config, "commit", "-qm", "unrelated"], check=True)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # THE PREMISE THAT MAKES THIS ARM GRADES THE `rel is None` BRANCH AT ALL: `peer` is
    # a SIBLING of ROOT, so the destination is not under it.
    with pytest.raises(ValueError):
        keeper.relative_to(repo)
    # AND THE OTHER TWO HALVES, MEASURED: only the OUTER repository may know the path.
    peer_answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "inner/deeper/docs/DOC.md"],
        cwd=peer, capture_output=True, text=True, env=census._git_env(),
    )
    assert peer_answer.returncode == 0, (
        "the premise: the OUTER repository must track the destination; got "
        f"rc={peer_answer.returncode} — without that there is nothing for it to refuse")
    dest_answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "docs/DOC.md"],
        cwd=deeper, capture_output=True, text=True, env=census._git_env(),
    )
    assert dest_answer.returncode == 1, (
        "the premise: the DESTINATION's own repository must NOT name it; got "
        f"rc={dest_answer.returncode} — if it did, this arm would grade the "
        "destination half rather than the repository above it")
    before = keeper.read_bytes()
    rc = census.main(["--render", str(keeper)])
    assert rc == 2, (
        f"a repository ABOVE the destination must not permit what it tracks, got {rc} — "
        "the boundary walk was built only when the destination sat under ROOT, so an "
        "OUTSIDE-ROOT destination asked ONE provider and that provider is the "
        "INNERMOST repository git discovers")
    err = capsys.readouterr().err
    assert "TRACKED path" in err, f"the refusal must name the tracked path; stderr:\n{err}"
    assert keeper.read_bytes() == before, (
        "tracked content was overwritten: the guard asked only the destination's own "
        "repository, and the repository that tracks the path was above it")


def test_a_NESTED_repository_under_ROOT_cannot_permit_what_ROOT_tracks(
    tmp_path, monkeypatch, capsys
):
    """…and asking the DESTINATION's repository alone is not enough — ask BOTH.

    ⛔ THE ROUND-7 FIX INVERTED TWO ROWS (#14625 review, round 8, P0). Following the
    destination was right for a linked worktree, a nested repository and a submodule
    gitlink — and wrong for a nested repository that does NOT name the path while ROOT
    does: `git init` in a tracked subdirectory (or a nested repo whose commit predates
    the file) answers `ls-files` rc 1 and `ls-tree` "not a valid object name", the guard
    read both as permits, and `--render` replaced 12 bytes of ROOT-TRACKED content with
    109 at **rc 0**, no stderr. The pre-fix code refused both of those rows, so the fix
    traded two fail-opens for two others.

    Neither repository is authoritative, so both are asked and either refusal wins. This
    arm pins the composite: drop the ROOT half and it reds.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    inner = repo / "inner"
    keeper = inner / "docs" / "DOC.md"
    keeper.parent.mkdir(parents=True)
    keeper.write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", "inner/docs/DOC.md"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a",
         "commit", "-qm", "tracked"],
        check=True,
    )
    subprocess.run(["git", "-C", str(inner), "init", "-q"], check=True)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # ⛔ BOTH HALVES OF THE PREMISE MEASURED, because the arm is about two repositories
    # disagreeing and a git that resolved differently would make it vacuous: ROOT must
    # TRACK the path, and the nested repository must answer "not tracked" for it.
    root_answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "inner/docs/DOC.md"],
        cwd=repo, capture_output=True, text=True, env=census._git_env(),
    )
    assert root_answer.returncode == 0, (
        "the premise: ROOT must TRACK the destination; got "
        f"rc={root_answer.returncode} — without that, the ROOT half has nothing to refuse")
    nested_answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "docs/DOC.md"],
        cwd=inner, capture_output=True, text=True, env=census._git_env(),
    )
    assert nested_answer.returncode == 1, (
        "the premise: the NESTED repository must not name the path; got "
        f"rc={nested_answer.returncode} — if it tracked it the arm would grade the "
        "nested half instead of the composite")
    before = keeper.read_bytes()
    rc = census.main(["--render", keeper.relative_to(repo).as_posix()])
    assert rc == 2, (
        f"a nested repository must not permit what ROOT tracks, got {rc} — "
        "following the destination alone reopens this")
    err = capsys.readouterr().err
    assert "TRACKED path" in err, f"the refusal must name the tracked path; stderr:\n{err}"
    assert keeper.read_bytes() == before, (
        "ROOT-tracked content was overwritten: the composite guard did not ask ROOT")


def test_EVERY_git_probe_carries_the_modules_own_timeout_bound():
    """The `timeout=` on every `subprocess.run` is graded at the CALL SITE, not only by
    the exception it raises.

    ⛔ THE HOLE THIS CLOSES (#14625 review, P3, OPENED AT 07:34 AND NOT CLOSED): the
    arms above prove that when `subprocess.run` RAISES `TimeoutExpired` the verbs answer
    2 — but a fake that raises unconditionally cannot see whether a bound was ever
    passed, so `timeout=` could be deleted from a call site with the whole file green.
    MEASURED before the arm existed, on the pre-rebase base (`137 passed, 15 skipped`
    there — the figure belongs to THAT tree, not to this one): deleting
    `timeout=_GIT_PROBE_TIMEOUT_S` from `surface_files`'s `git ls-files` stayed GREEN;
    from `_tracked_destination_refusal`'s probe, GREEN again. Re-verified at this head by
    mutation — every one of the six `subprocess.run` sites reds when its kwarg goes.
    ⛔ NOT "a call site": the metadata probe's own arm records `passed_kwargs`, so
    deleting the kwarg THERE reds it (`the probe's bound must be the module's own`). The
    two sites this arm exists for are the other two. The artifact claimed the bound was
    graded everywhere, which is the finding: an arm that grades a CONSEQUENCE is not an
    arm that grades the CAUSE, and `_GIT_PROBE_TIMEOUT_S` is the cause.

    So this arm reads the module's own AST: every `subprocess.run` in
    `tools/cypher_inventory.py` is a git probe (asserted, not assumed), and every one of
    them must pass the module constant — not a literal, so re-cutting the bound stays a
    one-line edit and cannot leave a site pinned to a stale number.

    ⛔ THE POPULATION IS PINNED TOO, and it is pinned EXACTLY — the same convention as
    `len(test_functions)`/`len(split_arms)` in this file. Deleting a probe site whole
    would otherwise shrink the population this arm walks and stay green; a NEW
    `subprocess.run` that is not a git probe (a future `git apply`, a formatter) reds,
    and the remedy is to classify it here rather than to widen the loop silently.

    ↳ THE FIFTH SITE is `_boundary_is_unaskable`'s `git rev-parse --show-toplevel`
    (#14741 review, cycle 2): it asks git WHICH repository it resolved, so it is a git
    probe and it carries the same bound — a hung git there hangs every `--render` before
    any other refusal can fire.

    ↳ AND THE SIXTH SITE is `_resolves_to_own_gitdir`'s `git rev-parse --absolute-git-dir`
    (#14741 review, cycle 4): the SECOND subprocess that decides askability, added when the
    gitdir identity replaced ancestor-hood as the discriminator. It is reached from both
    askability branches, so a hung git there hangs every `--render` exactly as the fifth
    site does, and it carries `_GIT_PROBE_TIMEOUT_S` for the same reason.
    """
    source = Path(census.__file__).read_text(encoding="utf-8")
    calls = [
        node for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
    ]
    assert len(calls) == 6, (
        f"expected EXACTLY 6 `subprocess.run` probe sites in the census; got "
        f"{len(calls)} at lines {[c.lineno for c in calls]} — a probe site was removed "
        "(its bound and its refusal went with it) or added (classify it here: this arm "
        "asserts every site is a git probe and carries the module's bound)")
    for call in calls:
        argv = call.args[0] if call.args else None
        assert isinstance(argv, ast.List) and argv.elts, (
            f"the probe at line {call.lineno} does not pass a literal argv list, so this "
            "arm cannot tell what it runs")
        first = argv.elts[0]
        assert isinstance(first, ast.Constant) and first.value == "git", (
            f"the `subprocess.run` at line {call.lineno} is not a git probe "
            f"(argv[0]={ast.dump(first)}); classify it here rather than leaving it "
            "outside the bound")
        kwargs = {kw.arg: kw.value for kw in call.keywords if kw.arg is not None}
        assert "timeout" in kwargs, (
            f"the git probe at line {call.lineno} passes NO `timeout=` — a hung git "
            "hangs every verb that reaches it (measured pre-fix: external `timeout 90` "
            "-> 124), and the raise-only arms above cannot see this")
        bound = kwargs["timeout"]
        assert isinstance(bound, ast.Name) and bound.id == "_GIT_PROBE_TIMEOUT_S", (
            f"the git probe at line {call.lineno} carries a bound that is not the "
            f"module's own (`{ast.dump(bound)}`); a literal here goes stale the moment "
            "`_GIT_PROBE_TIMEOUT_S` is re-cut, and `timeout=None` is no bound at all")
    assert census._GIT_PROBE_TIMEOUT_S > 0, "the bound must be a positive number of seconds"


def test_the_metadata_guard_is_not_defeated_by_an_inherited_GIT_DIR(
    tmp_path, monkeypatch, capsys
):
    """…and neither guard may be answered by a repository the caller's env names.

    ⛔ THE ROOT CAUSE THE ROUND-4 FINDINGS SHARE (#14625 review, P1): both `--render`
    guards run `git` in the INHERITED environment, so an exported `GIT_DIR` makes the
    probe describe a DIFFERENT repository — and git's answer is then read as
    permission. Measured at `4019fa5` from the tool's own bytes: with
    `GIT_DIR=<other>` and the destination an INTACT `--separate-git-dir` config,
    `--render` exited **0** and wrote 145,745 bytes over 92, after which
    `git -C <repo> rev-parse --git-dir` answered 128 ("bad config line 1"). The same
    repository with a CLEAN env was refused (2, 92 bytes) — so the layout was
    protected and only the environment was the hole. Git exports `GIT_DIR` into hooks
    and wrappers/CI export it routinely.
    """
    meta = tmp_path / "meta"
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", f"--separate-git-dir={meta}", str(repo)],
                   check=True)
    other = tmp_path / "other"
    other.mkdir()
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    config = meta / "config"
    assert config.is_file(), "the premise: this layout's metadata lives outside the tree"
    before = config.read_bytes()
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    assert "GIT_DIR" not in census._git_env(), (
        "the premise: the scrubber must drop the variable under test")
    rc = census.main(["--render", str(config)])
    assert rc == 2, (
        f"an inherited GIT_DIR must not retarget the metadata probe — pre-fix this "
        f"exited 0 having overwritten the intact config; got {rc}")
    assert config.read_bytes() == before, (
        "the render landed on git metadata because the probe answered about the "
        "repository `GIT_DIR` named instead of the destination's own")


def test_the_tracked_path_guard_is_not_defeated_by_an_inherited_GIT_INDEX_FILE(
    tmp_path, monkeypatch, capsys
):
    """…and the TRACKED-path guard is defeated by the same root cause, not only that one.

    ⛔ THE SAME EXPORTED-VARIABLE HOLE POINTS AT THE OTHER GUARD (#14625 review, P1).
    `git ls-files --error-unmatch` reads the index `GIT_INDEX_FILE` names, so with it
    pointed at a scratch index the probe answers "untracked" for a path this
    repository TRACKS — measured at `4019fa5`: `--render <tracked doc>` exited **0** and
    wrote 145,745 bytes over 14, while the same destination with a clean env was
    refused (2, 14 bytes unchanged). That is the self-locking corruption the refusal
    message describes: the document `--render` writes is never committed, so nothing
    restores the tracked file it replaced.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    (repo / "docs").mkdir()
    tracked = repo / "docs" / "TRACKED.md"
    tracked.write_text("# a tracked doc\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    before = tracked.read_bytes()
    monkeypatch.setenv("GIT_INDEX_FILE", str(tmp_path / "junk.idx"))
    assert "GIT_INDEX_FILE" not in census._git_env(), (
        "the premise: the scrubber must drop the variable under test")
    rc = census.main(["--render", "docs/TRACKED.md"])
    assert rc == 2, (
        f"a tracked destination must be refused whatever index the caller's env "
        f"names — pre-fix this exited 0 having overwritten it; got {rc}")
    assert tracked.read_bytes() == before, (
        "the tracked document was overwritten because the probe read a FOREIGN index")
    assert "TRACKED path" in capsys.readouterr().err, (
        "the refusal must still say WHICH class it hit")


def test_a_damaged_git_directory_is_refused_without_any_help_from_git(
    tmp_path, monkeypatch, capsys
):
    """…and a metadata directory git can no longer resolve is still metadata.

    ⛔ "NOT A REPOSITORY" IS NOT "NOT METADATA" (#14625 review, P1). A git directory
    whose own `HEAD` was removed answers exactly like a plain directory, and the
    permit for a plain directory asked only whether an ANCESTOR carried a `.git`
    ENTRY — which a bare repository's metadata never does (there is no separate
    `.git`, the directory IS the metadata). So the structural term is required: the
    directory's own `objects/` plus one marker. Measured at `4019fa5` with NO
    environment variable set at all: `--render <bare>/config` exited **0** and wrote
    145,745 bytes over a 66-byte config (the same bare repo with `HEAD` intact was
    refused, 2, 66 bytes) — a fail-open reachable by damage alone.
    """
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    (bare / "HEAD").unlink()
    damaged = subprocess.run(["git", "-C", str(bare), "rev-parse", "--git-dir"],
                             capture_output=True, text=True)
    assert damaged.returncode != 0, (
        "the premise: git must no longer resolve this metadata, and this arm must not "
        "set any GIT_* variable — the structural term is what has to catch it")
    assert census._looks_like_git_metadata(bare), (
        "the premise: the directory still HOLDS metadata (objects/ + refs/)")
    config = bare / "config"
    before = config.read_bytes()
    rc = census.main(["--render", str(config)])
    assert rc == 2, (
        f"metadata that git cannot resolve is still metadata — pre-fix this exited 0 "
        f"having overwritten the bare repository's config; got {rc}")
    assert config.read_bytes() == before, (
        "the write landed on metadata the probe could not be answered about")


def test_a_git_directory_that_lost_objects_is_STILL_refused(tmp_path, monkeypatch, capsys):
    """…and the damage does not have to be `HEAD`.

    ⛔ THE FIRST VERSION OF THE STRUCTURAL TERM REQUIRED ``objects/``, and a round-5
    reviewer falsified it in one command: `rm -rf <bare>/objects` leaves `HEAD`,
    `refs/` and `config` intact, git still answers "not a git repository" (128), the
    guard said "not metadata" — and `--render` wrote 145,745 bytes over the bare
    repository's 66-byte config at exit 0 (measured by both the reviewer and again
    here). A marker set that names ONE required file is a hole that moves when the
    damage moves, so the predicate is now "a distinctive marker plus any second one".
    """
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    shutil.rmtree(bare / "objects")
    damaged = subprocess.run(["git", "-C", str(bare), "rev-parse", "--git-dir"],
                             capture_output=True, text=True)
    assert damaged.returncode != 0, "the premise: git must no longer resolve this tree"
    assert not (bare / "objects").exists(), "the premise: objects/ is what was removed"
    assert (bare / "HEAD").exists() and (bare / "refs").is_dir(), (
        "the premise: the other markers are INTACT, so a predicate that needs any one "
        "of them must still see this directory")
    assert census._looks_like_git_metadata(bare), (
        "the structural term must recognise metadata through a missing objects/")
    config = bare / "config"
    before = config.read_bytes()
    rc = census.main(["--render", str(config)])
    assert rc == 2, f"a metadata directory is refused however it was damaged; got {rc}"
    assert config.read_bytes() == before, (
        "the write landed on a bare repository's config because the marker it happened "
        "to check was the one that had been removed")


def test_a_TRACKED_destination_elsewhere_is_refused_in_ITS_OWN_repository(
    tmp_path, monkeypatch, capsys
):
    """…and the tracked-path guard follows the DESTINATION, not just `ROOT`.

    ⛔ THE PROBE USED TO ANSWER ONLY FOR A TARGET INSIDE `ROOT` (`rel` is not None), so
    `--render` into ANOTHER checkout's tracked file never asked anybody and overwrote it
    at exit 0 (measured by a round-5 reviewer and again here: 27 -> 145,745 bytes). The
    guard's own message prescribes "pick an untracked path" — a global invariant — while
    the code enforced it over one tree. A destination in no repository at all must
    still be permitted, which is the second half of this arm.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    peer = tmp_path / "peer"
    (peer / "docs").mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(peer)], check=True)
    victim = peer / "docs" / "README.md"
    victim.write_text("# tracked in the PEER checkout\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(peer), "add", "-A"], check=True)
    before = victim.read_bytes()
    rc = census.main(["--render", str(victim)])
    assert rc == 2, (
        f"a TRACKED destination is refused in whichever repository tracks it; got {rc}")
    assert victim.read_bytes() == before, (
        "a peer checkout's tracked file was replaced by a generated document")
    assert "TRACKED path" in capsys.readouterr().err
    fresh = peer / "docs" / "UNTRACKED.md"
    assert census.main(["--render", str(fresh)]) == 0, (
        "the same repository's UNTRACKED path is a legitimate destination — the guard "
        "must not become a wall on the other checkout")
    assert fresh.is_file()
    # ⛔ AND A TRACKED PATH WHOSE PARENT DIRECTORIES ARE GONE (#14625 review, round 5,
    # P3). The probe walks up to the nearest EXISTING ancestor, so asking about the
    # destination's BASENAME in that directory answered "untracked" for
    # `peer/sub/deep/x.md` once `sub/` was removed — and the render landed a generated
    # document on a TRACKED path at rc 0. `git ls-files` matches an index entry whose
    # work-tree file is absent, so the probe must name the whole remainder.
    deep = peer / "sub" / "deep" / "x.md"
    deep.parent.mkdir(parents=True)
    deep.write_text("# tracked deep\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(peer), "add", "-A"], check=True)
    shutil.rmtree(peer / "sub")
    tracked_deep = subprocess.run(
        ["git", "-C", str(peer), "ls-files", "--", "sub/deep/x.md"],
        capture_output=True, text=True)
    assert tracked_deep.stdout.strip() == "sub/deep/x.md", (
        "the premise: the path is still in the index while its work-tree copy is gone")
    rc = census.main(["--render", str(deep)])
    assert rc == 2, (
        f"a tracked path stays tracked after its parent directories are removed — got "
        f"{rc}")
    assert not deep.exists(), (
        "a generated document landed on a TRACKED path because the probe named only "
        "the basename in an ancestor directory")


def test_a_render_through_a_HARDLINK_to_git_metadata_is_refused(tmp_path, monkeypatch,
                                                               capsys):
    """…and metadata can also be reached by a SECOND NAME, which no path guard sees.

    ⛔ THE LAST RESIDUAL OF THE DESTINATION GUARDS (#14625 review, P3). Every guard
    above decides metadata-ness from the PATH: the tracked-path probe asks the index,
    the metadata probe asks git where the metadata LIVES, and the `.git` component
    test reads the destination's parts. A hardlink is ONE inode with TWO names, so
    `ln -f <repo>/.git/config /tmp/x/doc.md` satisfies all three — the destination
    carries no `.git` component, is untracked, and sits in no repository — and the
    write lands THROUGH the link. Measured at `059a0382`, with every other guard in
    place: rc **0**, `render: wrote 2451 lines`, and the repository's 92-byte config
    became 391,249 bytes; `git -C <repo> rev-parse --git-dir` then answered 128 ("bad
    config line 1") on a repository nothing restores. `Path.resolve()` cannot see it
    — it follows symlinks, and a hardlink is not one — so the guard is the link COUNT.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    config = repo / ".git" / "config"
    assert config.is_file(), "the premise: the scratch repo carries its own config"
    outside = tmp_path / "outside"
    outside.mkdir()
    hard = outside / "doc.md"
    os.link(config, hard)
    assert hard.stat().st_nlink == 2, (
        "the premise: ONE inode under TWO names, and the destination path carries no "
        "`.git` component — the shape no path-based guard above can classify")
    before = config.read_bytes()
    rc = census.main(["--render", str(hard)])
    assert rc == 2, (
        f"`--render` must refuse a destination that is a second name for git metadata "
        f"— pre-fix this exited 0 and the write landed THROUGH the link on a config "
        f"git cannot restore; got {rc}")
    assert config.read_bytes() == before, (
        "the repository's config was overwritten through a hardlink: the write follows "
        "the inode, so a path-based guard permits it while the bytes land on metadata")
    err = capsys.readouterr().err
    assert "hard" in err.lower() and "link" in err.lower(), (
        f"the refusal must name the property it refused on (the link count); stderr:\n{err}")


def test_a_second_name_for_a_PLAIN_destination_is_refused_too(tmp_path, monkeypatch):
    """…and the refusal is about the LINK COUNT, not about metadata-ness.

    ⛔ THE POINT OF THIS ARM IS WHAT THIS DESTINATION IS NOT: an ordinary file outside
    every repository, hardlinked to another ordinary file. A guard phrased as a fourth
    "is this metadata?" predicate would pass it — that is the shape three review rounds
    of findings kept producing (a predicate naming one damage mode, then one file, then
    one repository), so the invariant is stated over the NUMBER OF NAMES the destination
    inode has. Two names means the generated document is written through to the other
    one wherever it lives, which is the one thing `--render`'s output must never do.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    outside = tmp_path / "plain"
    outside.mkdir()
    other = outside / "notes.md"
    other.write_text("# somebody else's file\n", encoding="utf-8")
    linked = outside / "doc.md"
    os.link(other, linked)
    assert linked.stat().st_nlink == 2, "the premise: two names, one inode"
    assert not any(
        part.lower() == ".git" for part in linked.parts
    ), "the premise: no `.git` component, so only the link count can decide"
    assert not census._looks_like_git_metadata(outside), (
        "the premise: this directory is not metadata, so a metadata-shaped guard would "
        "permit it — the link count is the only term that can refuse")
    before = other.read_bytes()
    rc = census.main(["--render", str(linked)])
    assert rc == 2, (
        f"a destination with a second name is written through to that name; pre-fix "
        f"this exited 0; got {rc}")
    assert other.read_bytes() == before, (
        "the document was written through the hardlink onto an unrelated file")


def test_an_UPPERCASE_dot_GIT_component_is_refused_too(tmp_path, monkeypatch, capsys):
    """…and the component test is CASE-INSENSITIVE, which nothing used to grade.

    ⛔ A ROUND-3 REVIEWER FOUND THIS ARM MISSING (#14625 review, P2): the guard matches
    `part.lower() == ".git"` precisely so that `.GIT/config` — the same directory on a
    case-insensitive filesystem, i.e. macOS's default — cannot slip past it, and
    `grep -c '.GIT'` in this module answered **0**, so reverting `part.lower()` to
    `part` left the whole suite green while re-opening the fail-open on every
    case-insensitive checkout. On a case-SENSITIVE filesystem the arm is still exact:
    the destination carries a `.GIT` component, the guard refuses it as metadata before
    anything is written, and the directory is not created.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    target = repo / ".GIT" / "config"
    assert ".GIT" in target.parts and ".git" not in target.parts, (
        "the premise: the component is upper-case, so only a case-insensitive test "
        "can recognise it")
    rc = census.main(["--render", ".GIT/config"])
    assert rc == 2, (
        f"a `.GIT` component is git metadata on a case-insensitive filesystem and is "
        f"refused on every filesystem — got {rc}")
    assert not target.exists(), (
        "the render created `.GIT/config`: the component test is case-SENSITIVE, which "
        "is the fail-open this arm exists to grade")
    assert "GIT METADATA" in capsys.readouterr().err


def test_the_retargeting_env_list_is_the_one_lane_stash_already_scrubs():
    """The scrubber is ONE list, not a seventh copy of it.

    ⛔ `tools/lane_stash.py` already carries `_RETARGETING_ENV` with the same reasoning
    (inherited-from-a-hook variables "would silently make this tool write lane refs …
    against a peer worktree"). Two hand-maintained copies of the same set drift the
    moment git adds a variable or one list is extended, and this module's list decides
    whether a DESTRUCTIVE guard can be retargeted — so the pair is pinned rather than
    trusted.
    """
    from tools import lane_stash

    assert set(census._GIT_RETARGETING_ENV) == set(lane_stash._RETARGETING_ENV), (
        "the metadata/tracked-path guards and lane_stash must scrub the same GIT_* "
        f"retargeting set; census={sorted(census._GIT_RETARGETING_ENV)} "
        f"lane_stash={sorted(lane_stash._RETARGETING_ENV)}")


def test_the_census_enumerates_ROOTS_repository_not_the_one_GIT_DIR_names(
    tmp_path, monkeypatch
):
    """…and the CENSUS itself is one of the probes that env can retarget.

    ⛔ THE THIRD SYMPTOM OF THE SAME ROOT CAUSE (#14625 review, P1), and the quietest:
    `surface_files()` runs `git ls-files` in the inherited environment, so an exported
    `GIT_DIR` enumerates a PEER repository's index — and the census then parses ROOT's
    copy of those paths, silently DROPPING every file the other index does not list.
    A truncation at exit 0 is worse than a refusal: the rendered document looks
    normal, carries fewer rows, and nothing in the run says so. Measured at
    `4019fa5`: with `GIT_DIR` naming a repo that tracks only one of ROOT's two
    files, `--render` exited 0 and the appendix lost the other file's sites.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    (repo / "tortoise").mkdir()
    for name in ("alpha.py", "beta.py"):
        (repo / "tortoise" / name).write_text(
            "def f(store):\n    return store.query('MATCH (p:Point) RETURN p')\n",
            encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    other = tmp_path / "other"
    (other / "tortoise").mkdir(parents=True)
    (other / "tortoise" / "alpha.py").write_text(
        "def f(store):\n    return store.query('MATCH (p:Point) RETURN p')\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(other)], check=True)
    subprocess.run(["git", "-C", str(other), "add", "-A"], check=True)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    out = repo / "rendered.md"
    assert census.main(["--render", str(out)]) == 0
    clean_rows = len(out.read_text(encoding="utf-8").splitlines())
    out.unlink()
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    rc = census.main(["--render", str(out)])
    rows = len(out.read_text(encoding="utf-8").splitlines()) if out.exists() else 0
    assert rc == 0, f"the plain render must still succeed; got {rc}"
    assert rows == clean_rows, (
        f"the census enumerated the repository `GIT_DIR` names and silently truncated "
        f"the document ({rows} lines vs {clean_rows} clean) — a wrong document at "
        f"exit 0 is the failure mode this scrub exists to prevent")


def test_the_renderer_reports_a_write_failure_as_could_not_run(tmp_path, monkeypatch, capsys):
    """A write that cannot happen exits 2 (could not run), never 1 (DRIFT).

    ⛔ `--render` HAS NO DRIFT VERDICT AT ALL, so ANY exit 1 from it is a
    misclassification by construction: 1 is what `--check` reserves for "the pins
    drifted". The write path this split adds was unwrapped, so an OSError
    (`IsADirectoryError`, a read-only mount, ENOSPC) terminated the interpreter with
    status 1 — and §7 tells every lane to run `--render`, so a lane that happened to
    render into a path it cannot write read "the census drifted" and re-cut 25 pins
    that were correct (#13098 review, P2).

    The failure is reached without a tree walk: `census()` is replaced, because the
    subject here is the WRITE's status, not the enumeration. The parent is a regular
    FILE, so `mkdir(parents=True, exist_ok=True)` answers `NotADirectoryError`.
    """
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory\n", encoding="utf-8")
    out = blocker / "CYPHER-INVENTORY.md"
    monkeypatch.setattr(census, "census", lambda *a, **k: {"sites": []})
    rc = census.main(["--render", str(out)])
    assert rc == 2, (
        f"a write failure must exit 2 (could not run), got {rc} — 1 is the DRIFT "
        "verdict this verb never reports")
    err = capsys.readouterr().err
    assert "could not write" in err, f"the refusal must say what failed; stderr:\n{err}"
    assert str(out) in err, f"the refusal must name the path; stderr:\n{err}"


def test_the_renderer_reports_a_probe_failure_as_could_not_run(monkeypatch, capsys):
    """…and neither does the `git ls-files` probe that guards a tracked target.

    An absent `git` binary raises `FileNotFoundError` out of `subprocess.run`; left
    uncaught it exits 1, which is indistinguishable from "the census drifted" — the
    same misclassification as the write path, one call over (#13098 review, P2).
    Refused BEFORE the census runs, so this arm costs no tree walk.
    """
    target = ROOT / "docs" / "architecture" / "probe-failure-me.md"
    assert not target.exists(), "a real file sits at the probe path — pick another"
    real_run = census.subprocess.run

    def fake_run(cmd, **kwargs):
        if list(cmd[:2]) == ["git", "ls-files"]:
            raise FileNotFoundError(2, "No such file or directory", "git")
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(census.subprocess, "run", fake_run)
    rc = census.main(["--render", target.relative_to(ROOT).as_posix()])
    assert rc == 2, (
        f"a failed tracking probe must exit 2 (could not run), got {rc} — 1 is the "
        "DRIFT verdict this verb never reports")
    err = capsys.readouterr().err
    assert "could not probe" in err, f"the refusal must say what failed; stderr:\n{err}"
    assert not target.exists(), "the refusal must happen before anything is written"


def test_a_tracking_probe_that_cannot_answer_is_REFUSED_not_read_as_untracked(
    tmp_path, monkeypatch, capsys
):
    """…and a non-zero exit is NOT the permit: only git's own ANSWER is.

    ⛔ THE SIBLING OF THE ARM ABOVE, AND THE ONE THAT WAS MISSING (#14625 review, P2).
    `FileNotFoundError` was graded; a `git` that RUNS and CANNOT ANSWER was not — and
    the guard read every non-zero exit as "this path is untracked". That is a different
    statement from "git could not read the index": the documented non-match is exit
    **1**, while three measured states answer **128** with neither 0 nor 1 — a corrupt
    `.git/index`, an unreadable one, and an index that is a directory (git 2.43). So
    `--render` over a TRACKED path in a peer checkout whose index is unreadable WROTE at
    exit 0 — the self-locking corruption this refusal describes, from the verb §7 tells
    every lane to run — while the metadata guard 300 lines down refused its own
    unanswerable probe. The fake names `128` + a corrupt-index stderr, i.e. the class,
    not the one state that happens to be reproduced here.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    target = repo / "docs" / "unanswerable.md"
    target.parent.mkdir(parents=True)
    real_run = census.subprocess.run

    def fake_run(cmd, **kwargs):
        if list(cmd[:2]) == ["git", "ls-files"]:
            return subprocess.CompletedProcess(
                args=cmd, returncode=128, stdout="",
                stderr="fatal: .git/index: index file smaller than expected\n",
            )
        return real_run(cmd, **kwargs)

    monkeypatch.setattr(census.subprocess, "run", fake_run)
    rc = census.main(["--render", target.relative_to(repo).as_posix()])
    assert rc == 2, (
        f"a tracking probe that cannot answer must exit 2 (could not run), got {rc} — "
        "0 means it was read as 'untracked', which is how the write landed")
    err = capsys.readouterr().err
    assert "for tracking" in err and "could not probe" in err, (
        f"the refusal must name the TRACKING probe that could not answer; stderr:\n{err}")
    assert "exited 128" in err, (
        f"the refusal must carry git's own exit code so a reader can tell 1 from 128; "
        f"stderr:\n{err}")
    assert not target.exists(), (
        "the guard must refuse before writing — an unanswerable probe is not a "
        "verdict, and the write it permits is unrecoverable when the path IS tracked")


def test_a_damaged_git_directory_is_NOT_a_permit_for_the_TRACKING_probe(
    tmp_path, monkeypatch, capsys
):
    """…and `not a git repository` from a checkout git DISOWNS is not a permit either.

    ⛔ THE STRING ALONE IS NOT AN ANSWER, which is the lesson the METADATA guard's first
    P1 already recorded ("not a repository" is not the same as "not metadata") and the
    tracked-path probe had not learned. Measured on git 2.43: a checkout whose
    `.git/HEAD` was removed — index and object store INTACT — answers
    `fatal: not a git repository (or any of the parent directories): .git` at **128**,
    byte-identical in shape to a plain directory, while `docs-keep.md` is still in
    `.git/index` and one `git checkout` would bring it back. A stderr-only permit
    therefore reopens the same clobber from the other side, so the permit needs the
    structural half the metadata guard already had.

    ⛔ AND THE REFUSAL IS ASSERTED TO COME FROM THE TRACKING PROBE: with the structural
    term removed, the metadata guard one screen later refuses this destination anyway,
    so a code-only assertion would stay green while the tracking probe had permitted the
    write. The message is what pins the branch.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    keeper = repo / "docs-keep.md"
    keeper.write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", keeper.name], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a",
         "commit", "-qm", "tracked"],
        check=True,
    )
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    assert (repo / ".git" / "index").is_file(), (
        "the premise is a DAMAGED repository, not a destroyed one: the index must still "
        "be there holding the tracked path, or nothing could be restored and the arm "
        "would grade an empty directory")
    (repo / ".git" / "HEAD").unlink()
    # ⛔ THE PREMISE IS MEASURED, NOT ASSUMED: this arm is about a repository answer that
    # LOOKS like "no repository", so the real git must produce both halves — the code
    # AND the string — or the arm would fail for a git-version reason it does not name.
    damaged = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", keeper.name],
        cwd=repo, capture_output=True, text=True,
    )
    assert damaged.returncode == 128 and "not a git repository" in damaged.stderr, (
        "the premise: a disowned checkout answers 128 + 'not a git repository'; got "
        f"rc={damaged.returncode} stderr={damaged.stderr!r} — the permit this arm "
        "guards is not reachable on this git")
    before = keeper.read_bytes()
    rc = census.main(["--render", keeper.relative_to(repo).as_posix()])
    assert rc == 2, (
        f"a git-disowned checkout must not permit the write, got {rc} — the path is "
        "TRACKED in an index that is still there")
    err = capsys.readouterr().err
    assert "for tracking" in err, (
        "the TRACKING probe must refuse this, not the metadata guard behind it — "
        f"otherwise deleting its structural term reds nothing; stderr:\n{err}")
    assert keeper.read_bytes() == before, (
        "the tracked file was overwritten: 'not a git repository' from a repository "
        "git merely disowns is could-not-answer, not a permit")


def test_a_tracking_probe_answers_about_the_INDEX_so_HEAD_is_asked_before_a_permit(
    tmp_path, monkeypatch, capsys
):
    """…and `not tracked` from a checkout with NO INDEX is not a permit either.

    ⛔ `git ls-files --error-unmatch` ANSWERS ABOUT THE INDEX. Its rc 1 is the
    documented non-match, but an ABSENT index answers 1 too, with an error line
    byte-identical to the honest one, while HEAD still names the path — and the state
    that produces it is not exotic: a fresh clone with `git read-tree` not yet run, a
    checkout whose index was deleted, a damaged index a lane cleared to "fix" git. #14625
    review round 7 measured `--render` overwriting a COMMITTED file at rc 0 that way, so
    the permit now confirms the answer against HEAD, and this arm pins that: with the
    HEAD probe reverted to the pre-fix `return None`, this reds.

    The premise is MEASURED on the real git in front of it — both halves, the index's `1`
    and HEAD's name — or the arm would fail for a git-version reason it does not name.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    keeper = repo / "docs-keep.md"
    keeper.write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", keeper.name], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a",
         "commit", "-qm", "tracked"],
        check=True,
    )
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    (repo / ".git" / "index").unlink()
    answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", keeper.name],
        cwd=repo, capture_output=True, text=True, env=census._git_env(),
    )
    assert answer.returncode == 1, (
        "the premise: an ABSENT index answers 1 (not 128); got "
        f"rc={answer.returncode} stderr={answer.stderr!r} — without this the arm grades "
        "a different refusal than the one it describes")
    in_head = subprocess.run(
        ["git", "ls-tree", "--name-only", "HEAD", "--", keeper.name],
        cwd=repo, capture_output=True, text=True, env=census._git_env(),
    )
    assert in_head.returncode == 0 and keeper.name in in_head.stdout, (
        "the premise: HEAD still names the path after the index is gone; got "
        f"rc={in_head.returncode} stdout={in_head.stdout!r}")
    before = keeper.read_bytes()
    rc = census.main(["--render", keeper.relative_to(repo).as_posix()])
    assert rc == 2, (
        f"`not tracked` from an ABSENT index is not a permit for a COMMITTED path; got "
        f"{rc} — an absent index answers the same thing about a file a commit names")
    err = capsys.readouterr().err
    assert "IS in" in err, (
        "the refusal must name the second question it asked (HEAD), so reverting the "
        f"HEAD probe reds this arm rather than being covered by a later guard:\n{err}")
    assert keeper.read_bytes() == before, (
        "the committed file was overwritten: an index-shaped answer is not content-shaped")


def test_a_DANGLING_git_entry_is_NOT_a_permit_for_the_tracking_probe(
    tmp_path, monkeypatch, capsys
):
    """…and a `.git` that EXISTS but cannot be RESOLVED is a damage state, not a plain dir.

    ⛔ THE STRUCTURAL HALF OF THE PERMIT USED `Path.exists()`, WHICH FOLLOWS THE LINK
    (#14625 review, round 7). A `.git` that is a symlink to a gitdir on a volume that is
    not mounted — `.git-real` intact, its index still tracking the destination — makes
    git answer `fatal: not a git repository` at 128, which is the stderr half of the
    permit, while `exists()` reads False. Measured: `--render` overwrote the TRACKED file
    at rc 0. `lexists` asks the question that was meant, and this arm pins it: with
    `lexists` reverted to `exists`, this reds.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    keeper = repo / "docs-keep.md"
    keeper.write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", keeper.name], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a",
         "commit", "-qm", "tracked"],
        check=True,
    )
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    real_git_dir = repo / ".git-real"
    (repo / ".git").rename(real_git_dir)
    os.symlink(str(tmp_path / "gitdir-on-an-unmounted-volume"), repo / ".git")
    assert (repo / ".git").exists() is False, (
        "the premise: a DANGLING symlink makes `exists()` False while the entry is "
        "present — without that, this arm would grade `lexists` on a name that is "
        "simply absent")
    assert os.path.lexists(repo / ".git"), "…and `lexists` sees it"
    answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", keeper.name],
        cwd=repo, capture_output=True, text=True, env=census._git_env(),
    )
    assert answer.returncode == 128 and "not a git repository" in answer.stderr, (
        "the premise: git answers 128 + 'not a git repository' through a dangling "
        f".git; got rc={answer.returncode} stderr={answer.stderr!r}")
    assert (real_git_dir / "index").is_file(), (
        "the premise: the real index is INTACT and still tracks the file, so the write "
        "is restorable damage rather than an empty directory")
    before = keeper.read_bytes()
    rc = census.main(["--render", keeper.relative_to(repo).as_posix()])
    assert rc == 2, (
        f"a dangling `.git` must not permit the write, got {rc} — the entry EXISTS, it "
        "simply cannot be resolved, and that is a damage state")
    err = capsys.readouterr().err
    assert "for tracking" in err, (
        f"the TRACKING probe must refuse this; stderr:\n{err}")
    assert keeper.read_bytes() == before, (
        "the tracked file was overwritten through a `.git` that git could not resolve")


def test_a_DANGLING_git_entry_on_a_BOUNDARY_is_asked_about_SOMEBODY_ELSE(
    tmp_path, monkeypatch, capsys
):
    """…and one nesting level DOWN, a dangling `.git` is not a provider that can be asked.

    ⛔ `lexists` MAKES IT A BOUNDARY AND THAT IS ONLY HALF THE JOB (#14741 review, P2,
    measured). The arm above ends up answering `fatal: not a git repository` at 128 —
    git's own admission that it found nothing — because the dangling `.git` sits on the
    repository the probe is aimed at. `ROOT/sub` is a different case: git SKIPS the
    entry it cannot stat and keeps walking UP, finds ROOT, and ANSWERS — rc 1, the
    documented non-match, about ROOT's index instead of `sub`'s. So `sub`'s intact index
    (which tracks the path) is never consulted, no probe ever says "not a git
    repository", and `--render` overwrote the 8 bytes that index AND HEAD both hold at
    **rc 0** with empty stderr — one `git checkout -q` from restore, which is exactly the
    class this module refuses rather than restores.

    This arm is the mutant's target: delete the `spec is None` branch in
    `_destination_probes` (or `_boundary_is_unaskable`) and it reds; every in-ROOT
    arm stays green, because finding a repository one level up is precisely what they
    need git to do.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)  # ROOT: tracks nothing here
    sub = repo / "sub"
    keeper = sub / "docs" / "K.md"
    keeper.parent.mkdir(parents=True)
    keeper.write_text("sub keep\n", encoding="utf-8")
    config = ["-c", "user.email=a@b", "-c", "user.name=a"]
    subprocess.run(["git", "-C", str(sub), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(sub), "add", "--", "docs/K.md"], check=True)
    subprocess.run(
        ["git", "-C", str(sub), *config, "commit", "-qm", "sub tracks docs/K.md"],
        check=True,
    )
    git_dir = sub / ".git-real"
    (sub / ".git").rename(git_dir)
    os.symlink(str(tmp_path / "gitdir-on-an-unmounted-volume"), sub / ".git")
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # PREMISE 1 — the entry is PRESENT and cannot be RESOLVED.
    assert os.path.lexists(sub / ".git") and not (sub / ".git").exists(), (
        "the premise: `lexists` sees the entry and `exists()` does not — a name that is "
        "simply absent would grade nothing")
    # PREMISE 2 — the nested repository's index AND HEAD both hold the path. Asked
    # through the REAL gitdir, because `sub` itself is no longer a repository to git.
    indexed = subprocess.run(
        ["git", "--git-dir", str(git_dir), "--work-tree", str(sub), "ls-files"],
        cwd=sub, capture_output=True, text=True, env=census._git_env(),
    )
    assert indexed.stdout.split() == ["docs/K.md"], (
        "the premise: the DAMAGED repository's index must track the destination; got "
        f"{indexed.stdout!r}")
    committed = subprocess.run(
        ["git", "--git-dir", str(git_dir), "--work-tree", str(sub),
         "ls-tree", "--name-only", "HEAD", "--", "docs"],
        cwd=sub, capture_output=True, text=True, env=census._git_env(),
    )
    assert committed.stdout.split() == ["docs"], (
        "the premise: HEAD must name it too, so the write is restorable damage rather "
        f"than an untracked file; got {committed.stdout!r}")
    # PREMISE 3 — THE MECHANISM: git run AT the boundary silently answers as the
    # ENCLOSING repository. Without this the arm would grade a refusal git already makes.
    enclosing = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=sub, capture_output=True, text=True, env=census._git_env(),
    )
    assert Path(enclosing.stdout.strip()).resolve() == repo.resolve(), (
        "the premise: git at the boundary must discover the ENCLOSING repository — that "
        f"answer is what makes the probe a permit; got {enclosing.stdout!r}")
    root_answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "sub/docs/K.md"],
        cwd=repo, capture_output=True, text=True, env=census._git_env(),
    )
    assert root_answer.returncode == 1, (
        "the premise: ROOT must NOT track it, or this arm would grade the ROOT probe; "
        f"got rc={root_answer.returncode}")
    before = keeper.read_bytes()
    rc = census.main(["--render", "sub/docs/K.md"])
    assert rc == 2, (
        f"a boundary whose `.git` dangles must not permit the write, got {rc} — git "
        "answered as the repository ABOVE it, and that repository does not hold this "
        "path while the damaged one does")
    err = capsys.readouterr().err
    assert "could not probe" in err and "does not resolve" in err, (
        f"the refusal must name the unaskable boundary; stderr:\n{err}")
    assert keeper.read_bytes() == before, (
        "tracked content was overwritten through a boundary git answered from the "
        "wrong repository")


def test_a_DANGLING_git_entry_ON_ROOT_is_asked_about_SOMEBODY_ELSE(
    tmp_path, monkeypatch, capsys
):
    """…and ROOT itself is not exempt: the same damage AT ROOT, nested in a repository.

    ⛔ ROOT WAS THE ONE PROVIDER THAT NEVER PASSED THE ASKABILITY TEST (#14741 review,
    cycle 3, P2, measured). `_destination_probes` `add`ed `(ROOT, rel)` unconditionally
    and the walk STOPPED at ROOT, so ROOT was a provider no askability test could
    reach. With `inner/.git` dangling inside an enclosing repository `O`, probe 1
    (`git -C inner ls-files --error-unmatch -- docs/K.md`) SKIPS the entry, answers as
    `O` (rc 1 — "untracked") and permits; `probe_dir` IS `inner`, so the `seen` key
    deduped it away; and nothing else was asked. `--render docs/K.md` replaced the 8
    bytes `inner`'s intact index AND HEAD both hold at **rc 0** with empty stderr — the
    class this module refuses rather than restores.

    The arm above cannot see it: its fixture has NO enclosing repository, so git answers
    `128 + not a git repository` and the refusal comes from
    `_plainly_outside_any_repository`'s structural half, never from the askability
    mechanism. Nesting the same fixture one level inside a repository is what makes the
    mechanism — not git's own failure — the thing under test.

    This arm pins ROOT's INCLUSION in the boundary walk: make ROOT exempt from the loop
    (`if boundary == ROOT: continue`, the walk's old `stop = ROOT` shape) and it reds
    alone, because every other arm's unaskable boundary is NOT ROOT.
    """
    outer = _scratch_repo(tmp_path, needs_non_utf8=False)  # the ENCLOSING repository
    (outer / "README.md").write_text("outer\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(outer), "add", "--", "README.md"], check=True)
    inner = outer / "inner"  # ROOT: a repository of its own, tracking the destination
    keeper = inner / "docs" / "K.md"
    keeper.parent.mkdir(parents=True)
    keeper.write_text("inner keep\n", encoding="utf-8")
    config = ["-c", "user.email=a@b", "-c", "user.name=a"]
    subprocess.run(["git", "-C", str(inner), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(inner), "add", "--", "docs/K.md"], check=True)
    subprocess.run(
        ["git", "-C", str(inner), *config, "commit", "-qm", "inner tracks docs/K.md"],
        check=True,
    )
    subprocess.run(["git", "-C", str(outer), *config, "commit", "-qm", "outer"],
                   check=True)
    git_dir = inner / ".git-real"
    (inner / ".git").rename(git_dir)
    os.symlink(str(tmp_path / "gitdir-on-an-unmounted-volume"), inner / ".git")
    monkeypatch.setattr(census, "ROOT", inner)
    src = inner / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", inner / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # PREMISE 1 — the entry at ROOT is PRESENT and cannot be RESOLVED. A name that is
    # simply absent would grade the `lexists` half instead of askability.
    assert os.path.lexists(inner / ".git") and not (inner / ".git").exists(), (
        "the premise: `lexists` sees ROOT's `.git` and `exists()` does not")
    # PREMISE 2 — ROOT's REAL repository indexes AND commits the destination. Asked
    # through the real gitdir, because ROOT is no longer a repository to git.
    indexed = subprocess.run(
        ["git", "--git-dir", str(git_dir), "--work-tree", str(inner), "ls-files"],
        cwd=inner, capture_output=True, text=True, env=census._git_env(),
    )
    assert indexed.stdout.split() == ["docs/K.md"], (
        "the premise: ROOT's DAMAGED repository must track the destination; got "
        f"{indexed.stdout!r}")
    committed = subprocess.run(
        ["git", "--git-dir", str(git_dir), "--work-tree", str(inner),
         "ls-tree", "--name-only", "HEAD", "--", "docs"],
        cwd=inner, capture_output=True, text=True, env=census._git_env(),
    )
    assert committed.stdout.split() == ["docs"], (
        "the premise: HEAD must name it too, so the write is restorable damage rather "
        f"than an untracked file; got {committed.stdout!r}")
    # PREMISE 3 — THE MECHANISM: git run AT ROOT skips the damaged entry and answers as
    # the ENCLOSING repository, which does NOT hold the path — i.e. probe 1 permits.
    enclosing = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=inner, capture_output=True, text=True, env=census._git_env(),
    )
    assert Path(enclosing.stdout.strip()).resolve() == outer.resolve(), (
        "the premise: git at ROOT must discover the ENCLOSING repository — that answer "
        f"is what made ROOT's own probe a permit; got {enclosing.stdout!r}")
    root_answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "docs/K.md"],
        cwd=inner, capture_output=True, text=True, env=census._git_env(),
    )
    assert root_answer.returncode == 1, (
        "the premise: ROOT's own probe must answer 'untracked' (as the ENCLOSING "
        f"repository); got rc={root_answer.returncode}")
    outer_answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "inner/docs/K.md"],
        cwd=outer, capture_output=True, text=True, env=census._git_env(),
    )
    assert outer_answer.returncode == 1, (
        "the premise: the ENCLOSING repository must NOT track it, or this arm could be "
        f"satisfied by a provider other than ROOT's askability; got rc={outer_answer.returncode}")
    before = keeper.read_bytes()
    rc = census.main(["--render", "docs/K.md"])
    assert rc == 2, (
        f"ROOT's own `.git` dangling must not permit the write, got {rc} — git answered "
        "as the repository ABOVE ROOT, and that repository does not hold this path "
        "while the damaged ROOT does")
    err = capsys.readouterr().err
    assert "could not probe" in err and "does not resolve" in err, (
        f"the refusal must name the unaskable ROOT; stderr:\n{err}")
    assert keeper.read_bytes() == before, (
        "ROOT's tracked content was overwritten through a `.git` git answers from the "
        "wrong repository")


def test_a_BOUNDARY_git_DISOWNS_is_asked_about_SOMEBODY_ELSE(tmp_path, monkeypatch, capsys):
    """…and the damage shapes `lexists` CANNOT see: `.git` present AND resolvable, git disowned.

    ⛔ THE PREDICATE CLOSED ONE OF FOUR SHAPES (#14741 review, cycle 2, P1, measured).
    `lexists(.git) and not exists(.git)` is a test of the NAME's resolvability. Three
    other shapes leave a `.git` that is PRESENT and fully RESOLVABLE and still not a
    repository git will use — `HEAD` removed, `objects/` removed, a symlink to an
    existing non-gitdir — and in every one of them git WALKS UP and answers from the
    ENCLOSING repository, so the boundary was probed, the probe permitted, and
    `--render` overwrote content the damaged repository's index AND HEAD both hold at
    **rc 0** with empty stderr. For the `objects/`-removed row those bytes are the LAST
    copy, so that instance is damage git cannot restore.

    So askability is decided by asking git which repository it resolved
    (`rev-parse --show-toplevel` must name the boundary), not by enumerating shapes —
    the same lesson rounds 5-11 kept re-learning one enumeration wider. This arm pins
    the `HEAD`-removed row, which is the restorable one and the one the module's
    `_plainly_outside_any_repository` docstring already names as a damage state.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)  # ROOT: tracks nothing here
    sub = repo / "sub"
    keeper = sub / "docs" / "K.md"
    keeper.parent.mkdir(parents=True)
    keeper.write_text("sub keep\n", encoding="utf-8")
    config = ["-c", "user.email=a@b", "-c", "user.name=a"]
    subprocess.run(["git", "-C", str(sub), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(sub), "add", "--", "docs/K.md"], check=True)
    subprocess.run(
        ["git", "-C", str(sub), *config, "commit", "-qm", "sub tracks docs/K.md"],
        check=True,
    )
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # THE DAMAGE: the index survives, `HEAD` does not. `.git` is untouched, so every
    # name-based test — `exists`, `lexists`, `_looks_like_git_metadata` — still sees a
    # perfectly ordinary repository.
    (sub / ".git" / "HEAD").unlink()
    # PREMISE 1 — the `.git` NAME is resolvable, so the arm cannot be graded by the
    # dangling predicate the arm above pins.
    assert (sub / ".git").exists() and (sub / ".git").is_dir(), (
        "the premise: `.git` must be PRESENT and RESOLVABLE; otherwise this arm grades "
        "the dangling shape instead")
    # PREMISE 2 — git DISOWNS the damaged gitdir when it is NAMED.
    named = subprocess.run(
        ["git", "--git-dir", str(sub / ".git"), "ls-files"],
        cwd=sub, capture_output=True, text=True, env=census._git_env(),
    )
    assert named.returncode == 128, (
        "the premise: git must DISOWN the damaged gitdir when it is named; got "
        f"rc={named.returncode} stderr={named.stderr!r}")
    # PREMISE 3 — AND SILENTLY WALKS UP when asked through cwd discovery, which is what
    # makes the probe an answer about the ENCLOSING repository rather than a refusal.
    discovered = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=sub, capture_output=True, text=True, env=census._git_env(),
    )
    assert Path(discovered.stdout.strip()).resolve() == repo.resolve(), (
        "the premise: cwd discovery must land on the ENCLOSING repository; got "
        f"{discovered.stdout!r}")
    # PREMISE 4 — the damaged repository's index still tracks it (that is the file the
    # write would replace), and ROOT does not (or this arm would grade the ROOT probe).
    indexed = subprocess.run(
        ["git", "--git-dir", str(sub / ".git"), "--work-tree", str(sub), "ls-files"],
        cwd=sub, capture_output=True, text=True, env=census._git_env(),
    )
    root_answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "sub/docs/K.md"],
        cwd=repo, capture_output=True, text=True, env=census._git_env(),
    )
    assert root_answer.returncode == 1, (
        "the premise: ROOT must NOT track it; got "
        f"rc={root_answer.returncode}")
    before = keeper.read_bytes()
    rc = census.main(["--render", "sub/docs/K.md"])
    assert rc == 2, (
        f"a boundary git disowns must not permit the write, got {rc} — git walked up "
        "and answered from the repository above, which does not hold this path "
        f"(damaged index says: {indexed.stdout!r})")
    err = capsys.readouterr().err
    assert "could not probe" in err and "does not resolve" in err, (
        f"the refusal must name the unanswerable boundary; stderr:\n{err}")
    assert keeper.read_bytes() == before, (
        "tracked content was overwritten through a boundary git answered from the "
        "wrong repository")


def test_a_DAMAGED_bare_gitdir_boundary_cannot_permit_what_it_tracks(
    tmp_path, monkeypatch, capsys
):
    """…and the METADATA-IN-PLACE form of the same damage, which the `.git` test skipped.

    ⛔ THE BARE-GITDIR EXEMPTION WAS A DECLARED SHAPE WITH NO ARM (#14741 review,
    cycle 3, P2, measured). `_boundary_is_unaskable` returned early for a boundary that
    carries no `.git` NAME, justified by "its metadata lives in place, and the GIT
    METADATA guard decides it". That premise holds only while git still RECOGNISES the
    directory: once git disowns it, every guard answers about the ENCLOSING repository —
    the tracked probe's `git -C <boundary> ls-files` walks up and answers rc 1 (a
    permit), `_path_in_HEAD` agrees, and the metadata guard's own `rev-parse --git-dir`
    also walks up, so the destination is not "inside metadata" to it either. Measured on
    the real `main()`: `--render outer4x/bare.git/doc.md` exited **0** with empty stderr
    and replaced the bytes that gitdir's INDEX still holds — its LAST copy, since the
    damage that disowned it was the removed `HEAD`.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)  # ROOT: tracks nothing here
    bare = repo / "bare.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    # PREMISE 1 — the bare gitdir's OWN INDEX names the destination. That is the content
    # a permit would overwrite, and the reason a bare boundary is a provider at all.
    blob = subprocess.run(
        ["git", "--git-dir", str(bare), "hash-object", "-w", "--stdin"],
        input="bare keeps me\n", capture_output=True, text=True,
        env=census._git_env(), check=True,
    ).stdout.strip()
    subprocess.run(
        ["git", "--git-dir", str(bare), "update-index", "--add", "--cacheinfo",
         f"100644,{blob},doc.md"],
        env={**census._git_env(), "GIT_INDEX_FILE": str(bare / "index")}, check=True,
    )
    keeper = bare / "doc.md"
    keeper.write_text("bare keeps me\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # THE DAMAGE: `HEAD` is removed, so git no longer accepts the directory as a
    # repository — while `objects/`, `refs/`, `config/` and `index` all survive, which is
    # what `_looks_like_git_metadata` grades it on, so it is still a BOUNDARY.
    (bare / "HEAD").unlink()
    assert not (bare / ".git").exists(), (
        "the premise: a bare gitdir carries no `.git` name, so the name-based test never "
        "asks it — which is exactly why the exemption was a hole")
    assert census._looks_like_git_metadata(bare), (
        "the premise: the damaged bare gitdir must still be a BOUNDARY")
    # PREMISE 2 — git DISOWNS it when named.
    named = subprocess.run(
        ["git", "--git-dir", str(bare), "ls-files"], cwd=bare,
        capture_output=True, text=True, env=census._git_env(),
    )
    assert named.returncode == 128, (
        "the premise: git must DISOWN the damaged gitdir when it is named; got "
        f"rc={named.returncode} stderr={named.stderr!r}")
    # PREMISE 3 — and WALKS UP through cwd discovery, so every probe answers about the
    # ENCLOSING repository: that is the mechanism, not an assumption.
    discovered = subprocess.run(
        ["git", "rev-parse", "--git-dir"], cwd=bare,
        capture_output=True, text=True, env=census._git_env(),
    )
    assert Path(discovered.stdout.strip()).resolve() == (repo / ".git").resolve(), (
        "the premise: cwd discovery must land on the ENCLOSING repository; got "
        f"{discovered.stdout!r}")
    # PREMISE 4 — and that walking-up answer is a PERMIT for this path, which is what
    # made the write possible rather than merely misreported.
    permitting = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", ":(literal)doc.md"], cwd=bare,
        capture_output=True, text=True, env=census._git_env(),
    )
    assert permitting.returncode == 1, (
        "the premise: the ENCLOSING repository must NOT track it, so the walked-up probe "
        f"permits; got rc={permitting.returncode}")
    before = keeper.read_bytes()
    rc = census.main(["--render", "bare.git/doc.md"])
    assert rc == 2, (
        f"a metadata-in-place boundary git disowns must not permit the write, got {rc} — "
        "git walked up and answered from the repository above, which does not hold this "
        f"path (the damaged gitdir's index still holds {blob})")
    err = capsys.readouterr().err
    assert "could not probe" in err and "does not resolve" in err, (
        f"the refusal must name the unanswerable boundary; stderr:\n{err}")
    assert keeper.read_bytes() == before, (
        "tracked content was overwritten through a bare boundary git answered from the "
        "wrong repository")


def test_a_DAMAGED_boundary_under_a_RETARGETED_enclosing_repo_cannot_permit_what_it_tracks(
    tmp_path, monkeypatch, capsys
):
    """…and an enclosing REPOSITORY retargeted by `core.worktree` is not a permit either.

    ⛔ ANCESTOR-HOOD ALONE CANNOT DECIDE ASKABILITY, because the "elsewhere" answer is TWO
    shapes (#14741 review, cycle 4, P2, measured). One is the healthy retargeted work tree
    — the boundary's OWN `core.worktree` points somewhere else, so the destination is not
    in that work tree, nothing is at risk, and refusing would be an over-block. The other
    is THIS arm: the boundary is DAMAGED (`HEAD` removed) and the repository it falls back
    to is the one retargeted, so git walks up and answers with the ENCLOSING repository's
    `core.worktree` — also elsewhere. The old test (`answer is a strict ancestor of me`)
    read that as a permit and `--render` exited **0**, no stderr, replacing content the
    damaged boundary's OWN index still holds.

    `core.worktree` moves the work tree and never the git dir, so the verdict is derived
    from the GITDIR identity: this boundary's own git dir, or somebody else's (a refusal).

    This arm pins the discriminator: revert `_resolves_to_own_gitdir` to the ancestor test
    and it reds — measured, `render: wrote 4 lines` over the damaged boundary's tracked
    file.
    """
    config = ["-c", "user.email=a@b", "-c", "user.name=a"]
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)  # ROOT: tracks nothing here
    # ⛔ THE ENCLOSING REPOSITORY IS THE RETARGETED ONE, and its own index names ONLY an
    # unrelated path — so it can supply neither a refusal nor the destination. That is
    # what makes the DAMAGED BOUNDARY the sole provider that could refuse.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    outer = repo / "outer"
    outer.mkdir()
    subprocess.run(["git", "init", "-q", str(outer)], check=True)
    subprocess.run(
        ["git", "-C", str(outer), "config", "core.worktree", str(elsewhere)], check=True)
    (elsewhere / "unrelated.txt").write_text("unrelated\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(outer), "add", "--", "unrelated.txt"], check=True)
    subprocess.run(["git", "-C", str(outer), *config, "commit", "-qm", "outer"], check=True)
    # The boundary: a real repository whose OWN index tracks the destination.
    sub = outer / "inner" / "sub"
    (sub / "docs").mkdir(parents=True)
    keeper = sub / "docs" / "DOC.md"
    keeper.write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(sub), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(sub), "add", "--", "docs/DOC.md"], check=True)
    subprocess.run(
        ["git", "-C", str(sub), *config, "commit", "-qm", "sub tracks it"], check=True)
    # THE DAMAGE: `HEAD` removed, so git will not accept this directory's `.git` and walks
    # UP — to `outer`, which is retargeted to `elsewhere`.
    (sub / ".git" / "HEAD").unlink()
    # PREMISE 1 (measured against the boundary's OWN INDEX BYTES, because git disowns the
    # damaged gitdir even when it is named — `git --git-dir sub/.git ls-files` answers 128,
    # which is the damage itself): the tracking SURVIVES in the index that is about to be
    # overwritten, and the path appears there verbatim.
    own_index = (sub / ".git" / "index").read_bytes()
    assert b"docs/DOC.md" in own_index, (
        "the premise: the damaged boundary's OWN index must still name the destination — "
        "without that there is no tracked content for a permit to destroy")
    # PREMISE 2 — the walked-up answer is ELSEWHERE, i.e. NEITHER this boundary NOR an
    # ancestor of it. That single fact is what the old predicate mistook for a permit.
    walked_up = subprocess.run(
        ["git", "-C", str(sub), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, env=census._git_env(),
    )
    walked_up_real = Path(os.path.realpath(walked_up.stdout.strip()))
    assert walked_up.returncode == 0, (
        f"the premise: git must answer through the walk-up; rc={walked_up.returncode}")
    assert walked_up_real == Path(os.path.realpath(elsewhere)), (
        "the premise: the walked-up answer must be the ENCLOSING repository's retargeted "
        f"work tree ({elsewhere}); got {walked_up_real}")
    assert walked_up_real != Path(os.path.realpath(sub)), (
        "the premise: the answer must differ from the boundary itself")
    assert walked_up_real not in Path(os.path.realpath(sub)).parents, (
        "the premise: the answer must NOT be an ancestor of the boundary — if it were, "
        "the ancestor test would have refused and this arm would grade nothing new")
    # PREMISE 3 — and `--absolute-git-dir` DOES name somebody else's git dir, which is the
    # question that separates this shape from a healthy retargeted boundary.
    assert not census._resolves_to_own_gitdir(sub), (
        "the premise: the gitdir git resolves must NOT be this boundary's own")
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    before = keeper.read_bytes()
    rc = census.main(["--render", keeper.relative_to(repo).as_posix()])
    assert rc == 2, (
        f"a DAMAGED boundary under a RETARGETED enclosing repository must not permit the "
        f"write, got {rc} — the walked-up answer is 'elsewhere', which the ancestor test "
        "reads as a healthy retargeted work tree and permits")
    err = capsys.readouterr().err
    assert "does not resolve" in err, (
        f"the refusal must name the unanswerable boundary; stderr:\n{err}")
    assert keeper.read_bytes() == before, (
        "tracked content was overwritten: `core.worktree` moved the enclosing work tree, "
        "so the walked-up answer was neither this boundary nor an ancestor of it")


def test_a_DAMAGED_boundary_whose_ENCLOSING_worktree_COINCIDES_with_it_cannot_permit_what_it_tracks(
    tmp_path, monkeypatch, capsys
):
    """…and the coincidence form: the enclosing work tree IS this boundary.

    ⛔ THE SAME DEFECT ONE BRANCH OVER, AND IT WAS A P1 (#14741 review, cycle 5, measured).
    The previous round established that `core.worktree` moves the work tree and never the
    git dir, and applied that to the ELSEWHERE branch only. An ENCLOSING repository
    retargeted to point AT this boundary makes its work tree root EQUAL the boundary, so a
    DAMAGED boundary's walked-up `--show-toplevel` answers the boundary ITSELF — equal —
    and the `== boundary` branch returned "askable" without ever asking the gitdir question.
    `--render` then exited **0**, no stderr, and replaced bytes the damaged boundary's OWN
    index still held, while `_resolves_to_own_gitdir` answered `False` (correctly) and was
    never consulted.

    Measured before the fix: `show-toplevel == boundary` (True),
    `absolute-git-dir = <outer>/.git`, `_resolves_to_own_gitdir = False`,
    `_boundary_is_unaskable = False`, `--render` rc 0, `8 -> 89` bytes.

    ⛔ THE MUTANT MOVED WITH THE FIX, and naming a branch this head no longer has would
    send the next lane to mutate code that is not here. There is no `== boundary` branch to
    revert: the pointer form has ONE decision, so `return
    not _resolves_to_own_gitdir(boundary)` → `return False` is the applicable mutant, and it
    reds FIVE arms, not one (measured: this arm plus
    `test_a_DANGLING_git_entry_on_a_BOUNDARY_is_asked_about_SOMEBODY_ELSE`,
    `test_a_DANGLING_git_entry_ON_ROOT_is_asked_about_SOMEBODY_ELSE`,
    `test_a_BOUNDARY_git_DISOWNS_is_asked_about_SOMEBODY_ELSE` and
    `test_a_DAMAGED_boundary_under_a_RETARGETED_enclosing_repo_cannot_permit_what_it_tracks`).
    This arm's own contribution to that red set is the COINCIDENCE shape — the enclosing work
    tree made equal to the boundary — which no other arm constructs.
    """
    config = ["-c", "user.email=a@b", "-c", "user.name=a"]
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)  # ROOT: tracks nothing here
    outer = repo / "outer"
    sub = outer / "sub"
    sub.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(outer)], check=True)
    # ⛔ THE ENCLOSING REPOSITORY'S WORK TREE IS THE BOUNDARY — that coincidence is the
    # whole shape, and it is what made the walked-up answer look "self-resolved". Its index
    # is left EMPTY on purpose: nothing but the damaged boundary's own index may hold the
    # destination, or this arm would grade a different provider.
    subprocess.run(
        ["git", "-C", str(outer), "config", "core.worktree", str(sub)], check=True)
    # The boundary: a REAL nested repository whose OWN index tracks the destination.
    subprocess.run(["git", "-C", str(sub), "init", "-q"], check=True)
    (sub / "docs").mkdir()
    keeper = sub / "docs" / "DOC.md"
    keeper.write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(sub), "add", "--", "docs/DOC.md"], check=True)
    subprocess.run(
        ["git", "-C", str(sub), *config, "commit", "-qm", "sub tracks it"], check=True)
    # THE DAMAGE: `HEAD` removed, so git will not accept this directory's `.git` and walks
    # UP — to `outer`, whose `core.worktree` points back AT `sub`.
    (sub / ".git" / "HEAD").unlink()
    # PREMISE 1 — the tracking survives in the index about to be overwritten (read from the
    # index BYTES, because git disowns the damaged gitdir and answers 128 even when named).
    own_index = (sub / ".git" / "index").read_bytes()
    assert b"docs/DOC.md" in own_index, (
        "the premise: the damaged boundary's OWN index must still name the destination")
    # PREMISE 2 — the walked-up answer EQUALS the boundary. This is the coincidence the arm
    # exists for: without it the ancestor / elsewhere branch would be graded instead.
    walked_up = subprocess.run(
        ["git", "-C", str(sub), "rev-parse", "--show-toplevel"],
        capture_output=True, text=True, env=census._git_env(),
    )
    assert walked_up.returncode == 0, (
        f"the premise: git must answer through the walk-up; rc={walked_up.returncode}")
    assert Path(os.path.realpath(walked_up.stdout.strip())) == Path(os.path.realpath(sub)), (
        "the premise: the walked-up answer must EQUAL the boundary — that coincidence is "
        f"the shape this arm grades; got {walked_up.stdout.strip()!r}")
    # PREMISE 3 — and the gitdir question DOES name somebody else's git dir, which is the
    # discriminator that was never reached.
    assert not census._resolves_to_own_gitdir(sub), (
        "the premise: the gitdir git resolves must NOT be this boundary's own")
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    before = keeper.read_bytes()
    rc = census.main(["--render", keeper.relative_to(repo).as_posix()])
    assert rc == 2, (
        f"a DAMAGED boundary whose ENCLOSING work tree coincides with it must not permit "
        f"the write, got {rc} — the walked-up answer equals the boundary, so work-tree "
        "identity cannot decide askability and the gitdir must be asked on this branch too")
    err = capsys.readouterr().err
    assert "does not resolve" in err, (
        f"the refusal must name the unanswerable boundary; stderr:\n{err}")
    assert keeper.read_bytes() == before, (
        "tracked content was overwritten: the gitdir question was never reached because "
        "the walked-up work tree root happened to equal the boundary")


def test_a_directory_that_only_LOOKS_like_git_metadata_still_RENDERS(tmp_path, monkeypatch):
    """…and the COUNTERWEIGHT: the metadata heuristic must not refuse a plain directory.

    ⛔ ASKABILITY REFUSES A HEURISTIC HIT, SO THE HEURISTIC NEEDS A FLOOR (#14741 review,
    cycle 3, P2, measured). `_looks_like_git_metadata` is "one distinctive marker plus
    any second", and the cycle-3 fix refuses a boundary that git will not resolve to
    itself. Without a further term a plain project directory holding `objects/`,
    `refs/` and `config/` (no `.git`, not a repository, no index) became an UNASKABLE
    boundary and `--render` into it answered 2 where `origin/main` answered 0 — a NEW
    over-block, attributable to that fix. A gitdir's tracking lives in its INDEX, so a
    metadata-in-place boundary is one that HOLDS an index: with one, a disowned gitdir
    may hold this very path and only it can be asked (the fail-open the same round
    closes); without one there is no tracked entry for this guard to protect, and git
    refuses to call the directory a repository either way — so no test separates it from
    the lookalike, and the fail-closed side is reserved for the shape with bytes to lose.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    lookalike = repo / "data" / "objects"
    (lookalike / "refs").mkdir(parents=True)
    (lookalike / "config").write_text("[core]\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # PREMISE 1 — the heuristic DOES fire on it, so this arm grades the floor and not a
    # directory the boundary walk would have skipped anyway.
    assert census._looks_like_git_metadata(lookalike), (
        "the premise: the lookalike must trip `_looks_like_git_metadata`, or the arm is "
        "vacuous")
    assert not (lookalike / ".git").exists(), "the premise: there is no `.git` name"
    # PREMISE 2 — and it holds NO index, which is what makes it safe to skip.
    assert not (lookalike / "index").exists(), (
        "the premise: the lookalike must hold no index; an index is the marker that "
        "makes a metadata-in-place boundary refuse rather than skip")
    # PREMISE 3 — and git does not resolve it to itself, so the askability test would
    # refuse it if it were treated as a boundary at all.
    resolved = subprocess.run(
        ["git", "rev-parse", "--absolute-git-dir"], cwd=lookalike,
        capture_output=True, text=True, env=census._git_env(),
    )
    assert Path(resolved.stdout.strip()).resolve() != lookalike.resolve(), (
        "the premise: git must not resolve the lookalike to itself; got "
        f"{resolved.stdout!r}")
    rc = census.main(["--render", "data/objects/OUT.md"])
    assert rc == 0, (
        f"a directory that merely LOOKS like git metadata must not block a render, got "
        f"{rc} — `origin/main` answered 0 for this shape")
    out = lookalike / "OUT.md"
    assert out.exists() and out.stat().st_size > 0, "the render wrote nothing"


def test_a_HEALTHY_worktree_RETARGETED_elsewhere_is_NOT_refused(tmp_path, monkeypatch):
    """…and the askability test must not read a HEALTHY retargeted work tree as damage.

    ⛔ `--show-toplevel` ANSWERS A PATH, AND "NOT THIS DIRECTORY" HAS TWO CAUSES (#14741
    review, P3, measured). One is damage — git walked UP and answered as the repository
    ABOVE, which is a strict ANCESTOR of this boundary and is why the refusal exists. The
    other is a healthy repository whose work tree has been retargeted
    (`git config core.worktree <elsewhere>`): git resolves this directory to ITSELF and
    reports a work tree root that is neither this directory nor above it. Treating that
    as unaskable refused `--render` on a shape `origin/main` permits (rc 0), i.e. an
    over-block on a healthy repository — the failure mode the other arms here guard the
    opposite side of.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    sub = repo / "sub"
    (sub / "docs").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    subprocess.run(["git", "-C", str(sub), "init", "-q"], check=True)
    subprocess.run(
        ["git", "-C", str(sub), "config", "core.worktree", str(elsewhere)],
        check=True,
    )
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # THE PREMISE THAT MAKES THIS THE RETARGETED SHAPE AND NOT THE DAMAGE SHAPE: git
    # answers a toplevel that is NOT this boundary and NOT an ancestor of it.
    resolved = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=sub,
        capture_output=True, text=True, env=census._git_env(),
    )
    assert resolved.returncode == 0, (
        f"the premise: git must resolve the retargeted work tree; rc={resolved.returncode} "
        f"stderr={resolved.stderr!r}")
    toplevel = Path(resolved.stdout.strip()).resolve()
    assert toplevel != sub.resolve(), "the premise: the work tree root must NOT be this dir"
    assert not sub.resolve().is_relative_to(toplevel), (
        "the premise: the answer must NOT be an ancestor of the boundary — an ancestor is "
        "the DAMAGE signature, and this arm would then grade the wrong shape")
    assert census._boundary_is_unaskable(sub) is False, (
        "a healthy repository whose work tree is ELSEWHERE must be askable: git resolved "
        "this directory to itself, so it is not 'the repository above'")
    rc = census.main(["--render", "sub/docs/K.md"])
    assert rc == 0, (
        f"a retargeted work tree is not damage and must not block the render, got {rc} — "
        "`origin/main` permits this shape")
    assert (sub / "docs" / "K.md").exists(), "the render wrote nothing"


def test_a_HEALTHY_repository_retargeted_to_AN_ANCESTOR_is_NOT_refused(
        tmp_path, monkeypatch):
    """…and a strictly-ANCESTOR work tree root is not a refusal signal either.

    ⛔ THE OTHER HALF OF "THE ANSWER IS NOT THIS DIRECTORY", and the shape every prior
    round left ungraded (#14741 review, cycle 7, P2, measured). The arm above deliberately
    pins a toplevel that is NOT an ancestor, on the belief — carried in the docstring as
    "Only a strict ANCESTOR still means walked-up" — that an ancestor answer can only be
    git walking UP to an enclosing repository. **Measured false.** A HEALTHY repository
    whose own `core.worktree` names a **PARENT** of the boundary (its metadata sits in a
    subdirectory of its own work tree — the inverse of the layout `--separate-git-dir`
    creates) answers a strict ancestor while its gitdir is its own:

        --show-toplevel      -> <parent>        (a STRICT ANCESTOR of the boundary)
        --absolute-git-dir   -> <b>/.git        (its OWN gitdir)
        git ls-files         -> rc 0 over the destination

    The removed fast path refused that boundary without ever asking the gitdir, and the
    refusal it printed ("that directory's `.git` entry does not resolve to a repository
    git will use, so it answers as the repository ABOVE it") is false in every clause:
    the `.git` DOES resolve, and that repository DOES hold the path. So the gitdir question
    now decides EVERY pointer-form answer and this arm is what reds if an `answer`-shape
    shortcut is reintroduced on any branch.

    Non-vacuity: on the pre-fix head `_boundary_is_unaskable(sub)` is **True** (the fast
    path returns before the gitdir question) while `_resolves_to_own_gitdir(sub)` is
    **True** — so the assertions below fail there, which is the attribution for the fix.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    sub = repo / "sub"
    (sub / "docs").mkdir(parents=True)
    subprocess.run(["git", "-C", str(sub), "init", "-q"], check=True)
    # THE RETARGET: this repository's work tree is its own PARENT, so git answers with a
    # strict ancestor of the boundary — the shape that was read as damage.
    subprocess.run(
        ["git", "-C", str(sub), "config", "core.worktree", str(repo)], check=True)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # PREMISE 1 — the toplevel answer is a STRICT ANCESTOR of the boundary. This is the
    # whole point: without it the arm grades the `elsewhere` shape instead.
    resolved = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=sub,
        capture_output=True, text=True, env=census._git_env(),
    )
    assert resolved.returncode == 0, (
        f"the premise: git must resolve the retargeted work tree; rc={resolved.returncode} "
        f"stderr={resolved.stderr!r}")
    toplevel = Path(resolved.stdout.strip()).resolve()
    assert sub.resolve().is_relative_to(toplevel), (
        "the premise: the answer must BE an ancestor of the boundary — this arm exists to "
        f"grade the ancestor shape, and git answered {toplevel}")
    assert toplevel != sub.resolve(), (
        "the premise: the answer must be a STRICT ancestor, not the boundary itself")
    # PREMISE 2 — while the GITDIR is this boundary's OWN. That pair is what ancestor-hood
    # cannot separate from damage, and what `_resolves_to_own_gitdir` can.
    gitdir = subprocess.run(
        ["git", "rev-parse", "--absolute-git-dir"], cwd=sub,
        capture_output=True, text=True, env=census._git_env(),
    )
    assert Path(gitdir.stdout.strip()).resolve() == (sub / ".git").resolve(), (
        "the premise: the gitdir must be this boundary's OWN, so the gitdir question "
        f"permits; git answered {gitdir.stdout!r}")
    assert census._resolves_to_own_gitdir(sub) is True, (
        "the premise: the gitdir question must PERMIT this healthy repository — that is "
        "what makes an `answer`-shape refusal a false diagnosis rather than a true one")
    assert census._boundary_is_unaskable(sub) is False, (
        "a healthy repository whose work tree root is a strict ANCESTOR must still be "
        "askable: ancestor-hood is not the damage signature, and refusing it reported a "
        "`.git` that does not resolve when it provably does")
    rc = census.main(["--render", "sub/docs/K.md"])
    assert rc == 0, (
        f"an ancestor-shaped but HEALTHY work tree must not block the render, got {rc} — "
        "the destination is untracked, so no provider has a reason to refuse it")
    assert (sub / "docs" / "K.md").exists(), "the render wrote nothing"


def test_the_tracking_probe_still_PERMITS_both_honest_answers(tmp_path, monkeypatch):
    """…and the fail-closed arm above does not over-block either honest permit.

    ⛔ THE COUNTERWEIGHT, AND IT IS TWO-SIDED BECAUSE THE FIX HAS TWO PERMIT ARMS — git's
    documented non-match (**1**, a path simply not in the index) and git's own `not a git
    repository` (**128**) for a destination with no repository anywhere above it.
    Refusing every non-zero probe reds the first half; refusing every 128 reds the second
    — and the second is the shape §7's own one-off comparison uses (`--render /tmp/x.md`),
    so over-blocking it turns a refusal into a wall on the common case.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # HALF 1 — git answered `1`: the path is in a repository and is NOT tracked.
    inside = repo / "docs" / "untracked.md"
    inside.parent.mkdir(parents=True)
    answer = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", inside.relative_to(repo).as_posix()],
        cwd=repo, capture_output=True, text=True, env=census._git_env(),
    )
    assert answer.returncode == 1, (
        f"the premise: an untracked path answers 1, not {answer.returncode} — the "
        "non-match arm of the permit cannot be graded on this git")
    rc = census.main(["--render", inside.relative_to(repo).as_posix()])
    assert rc == 0, f"an untracked path in a repository is a legitimate destination; got {rc}"
    assert inside.is_file(), "the document was not written to a legitimate destination"
    # HALF 2 — git answered `128` + `not a git repository`: no repository at all.
    outside = tmp_path / "plain"
    outside.mkdir()
    assert not any(
        (parent / ".git").exists() or census._looks_like_git_metadata(parent)
        for parent in (outside, *outside.parents)
    ), (
        "the premise: this half proves the NO-REPOSITORY permit, so no ancestor of "
        "tmp_path may carry `.git` or look like git metadata")
    target = outside / "doc.md"
    rc = census.main(["--render", str(target)])
    assert rc == 0, (
        f"a plain directory is a legitimate destination — an honest 'not a "
        f"repository' must not be refused; got rc={rc}")
    assert target.is_file(), "the document was not written outside any repository"


def test_a_PATTERN_shaped_destination_is_asked_about_LITERALLY(tmp_path, monkeypatch, capsys):
    """A destination is a PATH, so neither probe may hand it to git as a PATHSPEC.

    ⛔ THE OVER-BLOCK THE ROUND-8 REVIEW FOUND, AND THE CONFLATION BEHIND IT (#14625
    review, P3). `git ls-files --error-unmatch -- docs/*.md` is a GLOB, so an UNTRACKED
    destination shaped like one was refused whenever some tracked file happened to
    match it — `--render 'docs/*.md'` answered 2 over a clean write path, and the file
    the caller never named is what decided it. The premise is measured here, not read:
    the bare argument MATCHES the tracked `notes.md` (rc 0) while `:(literal)` finds
    nothing at the destination itself (rc 1), so the two spellings really do answer
    about different things on this git.

    ⛔ AND THE SECOND HALF IS WHY THE FIX IS NOT "ESCAPE THE WILD CARDS": a TRACKED
    destination whose own name carries pathspec magic must still be REFUSED. Git's
    literal fallback happens to refuse that shape even with the bare argument, so this
    half is a counterweight rather than a mutant target — it reds for a fix that reads
    the magic characters out of the path instead of telling git not to interpret them.
    """
    repo = _scratch_repo(tmp_path, needs_non_utf8=False)
    docs = repo / "docs"
    docs.mkdir()
    tracked = docs / "notes.md"
    tracked.write_text("keep me\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", "docs/notes.md"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a",
         "commit", "-qm", "tracked"],
        check=True,
    )
    monkeypatch.setattr(census, "ROOT", repo)
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    # ⛔ BOTH HALVES OF THE PREMISE, on the git this suite is running against: the GLOB
    # reading matches the tracked file, the LITERAL reading does not. Without the first
    # the over-block could not reproduce; without the second the permit would be lucky.
    globbed = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", "docs/*.md"],
        cwd=repo, capture_output=True, text=True, env=census._git_env(),
    )
    assert globbed.returncode == 0 and "docs/notes.md" in globbed.stdout, (
        "the premise: git must read the BARE argument as a pattern that matches the "
        f"tracked file; got rc={globbed.returncode} out={globbed.stdout!r}")
    literal = subprocess.run(
        ["git", "ls-files", "--error-unmatch", "--", ":(literal)docs/*.md"],
        cwd=repo, capture_output=True, text=True, env=census._git_env(),
    )
    assert literal.returncode == 1, (
        "the premise: nothing is TRACKED at the literal destination, so the literal "
        f"form must answer the documented non-match; got rc={literal.returncode}")
    pattern = repo / "docs" / "*.md"
    before = tracked.read_bytes()
    rc = census.main(["--render", "docs/*.md"])
    assert rc == 0, (
        f"an untracked destination shaped like a pattern is writable, got {rc} — "
        "a tracked file the caller never named must not decide it: "
        f"{capsys.readouterr().err}")
    assert pattern.is_file(), (
        "the document must land at the LITERAL path, not be expanded onto a match")
    assert tracked.read_bytes() == before, (
        "the tracked file was written — the probe followed the pattern instead of "
        "the destination")
    # HALF 2 — a TRACKED destination that carries the magic itself is still refused.
    magic = docs / "a[1].md"
    magic.write_text("keep me too\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", "docs/a[1].md"], check=True)
    subprocess.run(
        ["git", "-C", str(repo), "-c", "user.email=a@b", "-c", "user.name=a",
         "commit", "-qm", "tracked-magic"],
        check=True,
    )
    magic_before = magic.read_bytes()
    rc = census.main(["--render", "docs/a[1].md"])
    assert rc == 2, (
        f"a TRACKED destination whose name carries pathspec magic must be refused, "
        f"got {rc} — the fix must not read the magic out of the path")
    assert magic.read_bytes() == magic_before, "the tracked file was overwritten"


def test_a_hand_authored_prose_row_is_not_read_as_a_census_row(tmp_path, capsys):
    r"""The guard matches the GENERATED row, not any table starting with `file:line`.

    ⛔ THE BROAD PATTERN REFUSED CORRECT PROSE AND PRESCRIBED DELETING IT. A two-cell
    prose row (`| `file:line` | what it is |`) matched `^\| `file:line` \|` exactly as
    a six-cell generated row did, so a source that put a site address in a table's
    first column was refused by `--render` (exit 2, "Delete the rows") and read by
    `--check` as DRIFT (exit 1) — on a source whose 25 pins were all correct — and
    `cypher-diff.yml` reads that 1 as "the doc's numbers are wrong" (#13098 review,
    P2). Narrowing cannot blind the guard: the pattern still matches every row the
    generator emits, graded here against `markdown_table`'s OWN output so a column
    change reds instead of silently detaching the guard.
    """
    prose_row = "| `tortoise/sdk.py:1234` | the only place the ontology label is written |\n"
    assert not census.CENSUS_ROW.search(prose_row), (
        "a two-cell hand-authored row is not a census row — the appendix has SIX cells")
    generated = census.markdown_table([
        census.Site("tortoise/sdk.py", 1234, "f", "query", "plain", "read", "RETURN 1"),
        # `unresolved` is the one row whose cells are not read/write — the shape and
        # role of a statement the AST could not resolve. It must match too.
        census.Site("tortoise/sdk.py", 1235, "g", "query", "unresolved", "unresolved",
                    "<unresolved>"),
    ])
    assert census.CENSUS_ROW.search(generated), (
        "the guard no longer matches the generator's own rows — a pasted appendix "
        "would now pass; re-cut CENSUS_ROW with `markdown_table`")
    assert len(census.CENSUS_ROW.findall(generated)) == 2, (
        "every generated data row must match, not only the first")
    # …and both consumers must now treat a prose-carrying source as CLEAN. The pins
    # below are exactly what an empty census computes, so 0 means "no row refused and
    # no pin drifted" — the pre-fix code answered 1 here, for the prose row.
    src = tmp_path / "prose.src.md"
    pins = "".join(
        f"<!-- cypher-inventory:{key} = 0 -->\n"
        for key in ("sites", "files", "files_scanned", "unresolved", "candidates",
                    "non_cypher_door_calls", "ast_door_calls", "partial"))
    src.write_text(pins + "\n" + prose_row, encoding="utf-8")
    empty = {"sites": [], "files_with_sites": 0, "files_scanned": 0,
             "non_cypher_door_calls": 0, "partial": 0}
    assert census.check(src, empty) == 0, (
        "`--check` refused a source whose only 'row' is hand-authored prose — the "
        "guard must match the GENERATED shape")
    assert "census row" not in capsys.readouterr().err
    rendered = census.render(src, {"sites": []})
    assert prose_row in rendered, (
        "`--render` must append the appendix to a prose-carrying source unchanged")


# --------------------------------------------------------------------------- #
# THE NON-UTF-8 FIVE: every `surrogateescape`/`backslashreplace` arm, graded
# --------------------------------------------------------------------------- #
# ⛔ WHY THIS BLOCK EXISTS (#13098 round 7, P2). `tools/cypher_inventory.py` carries
# five decode/encode tolerances — `surface_files()`'s `surrogateescape`, the
# `--render` tracking probe's `surrogateescape`, the `--render` write's
# `backslashreplace`, `main()`'s stdout `reconfigure`, and `--render`'s no-path
# `const=` default — and at the previous head NONE of them was exercised by any arm:
# each could be reverted with the whole suite green. They are all instances of this
# PR's own invariant ("2 is could not run; 1 is the DRIFT verdict"), on the path a
# lane reaches by accident (a non-UTF-8 filename, a strict locale), so they are graded
# here against REAL bytes rather than assumed.
#
# ⛔ THE SCRATCH REPO IS LOAD-BEARING, not decoration: a stubbed `subprocess.run`
# returning a `str` decodes nothing, so it would stay green with
# `errors="surrogateescape"` deleted — exactly the vacuity the round-7 review named.
# `git ls-files -z` emits RAW filename bytes (measured), which is what makes a strict
# `text=True` decode raise, and `core.quotePath=false` makes the tracking PROBE's
# stderr emit them too.


def _skip_if_chmod_does_not_deny(path: Path) -> None:
    """Skip the row when `chmod(0o000)` does not actually deny THIS runner's user.

    ⛔ A ROOT RUNNER READS A `0o000` FILE, so the "cannot be read" premise those two
    arms rest on silently becomes false and each would grade a READABLE file instead
    (`check()` answers 0/raises, `render()` succeeds) — failing with an unrelated error
    rather than reporting a premise it could not construct. The repo already solved
    this the same way in `tests/test_12483_12487_spool_integrity.py`'s `_lock()`.
    """
    try:
        path.read_bytes()
    except OSError:
        return
    path.chmod(0o600)
    pytest.skip(
        "chmod(0o000) does not deny this runner's user (root): the 'cannot be read'"
        " premise these rows rest on cannot be constructed here, so they would grade"
        " a READABLE file")


def _scratch_repo(tmp_path: Path, *, needs_non_utf8: bool = True) -> Path:
    """A throwaway git work tree that can hold a non-UTF-8 filename.

    `core.quotePath=false` is what puts RAW byte `0xe9` on the probe's stderr; with
    git's default the path is quoted into ASCII and the decode arm would prove nothing.

    ⛔ `needs_non_utf8=False` FOR THE ARMS THAT NEED A SCRATCH TREE BUT NOT A NON-UTF-8
    NAME. Without it such an arm would inherit the premise skip below, and on a
    filesystem that refuses those names it would lose its only coverage for an
    unrelated reason (the tracked-path guard is graded by no other arm).
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    if needs_non_utf8:
        # ⛔ THE PREMISE, ASSERTED WHERE THE PREMISE IS CONSTRUCTED: a name that is not
        # valid UTF-8 is not accepted by every filesystem (macOS validates filenames as
        # UTF-8). Without this probe the non-UTF-8 arms fail inside `write_text`/`git
        # add` with an unrelated error instead of skipping, which is a red nobody can
        # act on. Only EILSEQ means "this filesystem rejects the name" — anything else
        # (ENOSPC, EROFS, EACCES) is a real failure of the fixture and must propagate.
        probe = repo / os.fsdecode(b"caf\xe9.probe")
        try:
            probe.write_bytes(b"x")
            probe.unlink()
        except OSError as err:
            if err.errno != errno.EILSEQ:
                raise
            pytest.skip("this filesystem rejects a non-UTF-8 filename (EILSEQ) — the"
                        " premise these arms rest on cannot be constructed here")
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "core.quotePath", "false"],
                   check=True)
    return repo


def _stub_census(sites: list) -> dict:
    """The `census()` shape `--render`/`--markdown` read — no tree walk, no git."""
    return {
        "sites": sites, "prefixes": ("tortoise",), "files_scanned": 0,
        "files_with_sites": 0, "non_cypher_door_calls": 0, "partial": 0,
        "unparsed_files": [], "excluded_test_modules": 0, "ast_door_calls": 0,
    }


def test_a_non_utf8_tracked_filename_is_enumerated_not_a_crash(tmp_path, monkeypatch):
    """`surface_files()` tolerates a tracked filename that is not valid UTF-8.

    ⛔ `git ls-files -z` EMITS RAW FILENAME BYTES, so `text=True` with strict UTF-8
    raises `UnicodeDecodeError` — a `ValueError`, NOT an `OSError`, so it slipped past
    both of `main()`'s guards and exited 1 (the DRIFT code) on the DEFAULT verb and on
    `--check` (measured in a scratch repo with a tracked `caf\xe9.py`). This is the
    enumeration path EVERY verb uses, and at the previous head no arm touched it.

    Real git, real bytes: the mutant is deleting `errors="surrogateescape"` from
    `surface_files()`'s `subprocess.run`, and it reds here as a traceback.
    """
    repo = _scratch_repo(tmp_path)
    name = os.fsdecode(b"caf\xe9.py")          # a lone 0xe9 — not UTF-8 decodable
    (repo / "tortoise").mkdir()
    (repo / "tortoise" / name).write_text("RETURN 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "--", f"tortoise/{name}"],
                   check=True)
    monkeypatch.setattr(census, "ROOT", repo)

    files = census.surface_files(("tortoise",))
    assert files == [f"tortoise/{name}"], (
        "a tracked non-UTF-8 filename must be ENUMERATED (surrogate-escaped), not "
        f"raise a decode error from a verb that has no drift verdict; got {files}")
    # …and the escaped form still addresses the file, which is the whole point of
    # `surrogateescape` over dropping the name.
    assert (repo / files[0]).read_text(encoding="utf-8") == "RETURN 1\n", (
        "the surrogate-escaped path must still OPEN the file it came from")


def test_the_renderer_tolerates_a_non_utf8_tracking_probe(tmp_path, monkeypatch):
    """The `--render` tracking probe must not fail DECODING its own payload.

    With `core.quotePath=false` in the user's config, `git ls-files --error-unmatch`
    emits RAW filename bytes on stdout AND stderr, so a strict decode raised
    `UnicodeDecodeError` — a `ValueError`, not the `OSError` the guard catches — and a
    plain untracked destination became a traceback and exit 1 (measured with
    `quotePath false` and a `caf\xe9.md`). The payload is unused, so decoding it must
    never be able to change the status.
    """
    repo = _scratch_repo(tmp_path)
    # The source/document globals are re-based onto the scratch repo with `ROOT`: the
    # parser's `const=str(DOC_SRC.relative_to(ROOT))` is computed at `main()` time, so a
    # `ROOT` that does not contain the real source reds before the probe is reached.
    src = repo / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    monkeypatch.setattr(census, "ROOT", repo)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", repo / "CYPHER-INVENTORY.md")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))
    name = os.fsdecode(b"caf\xe9.md")

    rc = census.main(["--render", name])
    assert rc == 0, (
        f"`--render` to an UNTRACKED non-UTF-8 path answered {rc} — 1 is the DRIFT "
        "verdict this verb never reports, and the probe's payload is unused")
    written = repo / name
    assert written.exists(), "the render must still write its destination"
    assert "| file:line |" in written.read_text(encoding="utf-8"), (
        "the rendered document must carry the table header the tool appended")


def test_the_renderer_writes_a_surrogate_escaped_path(tmp_path, monkeypatch):
    """`--render` can WRITE a table row carrying a surrogate-escaped path.

    ⛔ THE TABLE CARRIES A NON-UTF-8 TRACKED FILENAME STRAIGHT FROM THE CENSUS, which
    strict UTF-8 cannot ENCODE: `write_text` raised `UnicodeEncodeError` — a
    `ValueError` — leaving an EMPTY file behind. `backslashreplace` renders such a byte
    as text, so the document is complete and the verb reports success. Reverting that
    keyword reds here (`rc` becomes 2 and the document is not the table).
    """
    site = census.Site(os.fsdecode(b"tortoise/caf\xe9.py"), 12, "f", "query",
                       "plain", "read", "RETURN 1")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([site]))
    out = tmp_path / "out.md"

    rc = census.main(["--render", str(out)])
    assert rc == 0, (
        f"a document carrying a surrogate-escaped path must still be WRITTEN, got {rc}")
    text = out.read_text(encoding="utf-8")
    assert "\\udce9" in text, (
        "the surrogate byte must be rendered as an escape, not dropped from the row:"
        f"\n{text[-400:]}")


def test_a_strict_stdout_cannot_turn_a_success_into_drift(monkeypatch):
    """A strict-locale stdout must not turn the tool's SUCCESS into exit 1 (DRIFT).

    ⛔ THE LOCALE DECIDED THE EXIT STATUS. A non-UTF-8 tracked filename reaches the
    report as a surrogate escape, and under a real UTF-8 locale (`en_US.UTF-8`, macOS's
    default) `sys.stdout.errors` is `strict`, so the write raised `UnicodeEncodeError`
    — uncaught, since `emit()` guards only `BrokenPipeError`/`OSError` — and the bare
    verb exited **1**, the drift code, while the same run under `C.UTF-8` exited 0
    (measured). `main()`'s `sys.stdout.reconfigure(errors="backslashreplace")` is the
    fix; delete those two lines and this arm raises instead of returning 0.
    """
    site = census.Site(os.fsdecode(b"tortoise/caf\xe9.py"), 12, "f", "query",
                       "plain", "read", "RETURN 1")
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([site]))
    buf = io.BytesIO()
    stdout = io.TextIOWrapper(buf, encoding="utf-8", errors="strict", newline="\n")
    monkeypatch.setattr(sys, "stdout", stdout)

    rc = census.main(["--markdown"])
    assert rc == 0, (
        f"a strict stdout is a LOSSY TERMINAL, not a census failure; got {rc} — 1 is "
        "the DRIFT verdict, and a locale must never be able to produce it")
    stdout.flush()
    assert b"\\udce9" in buf.getvalue(), (
        "the surrogate must reach the terminal as an escape, not abort the run: "
        f"{buf.getvalue()[-200:]!r}")


def test_the_default_render_target_is_the_gitignored_document(tmp_path, monkeypatch):
    """`--render` with NO PATH writes `DOC_OUT` — the command §7 step 1 gives every lane.

    ⛔ NO ARM RAN THE BARE `uv run python tools/cypher_inventory.py --render` that
    `docs/architecture/CYPHER-INVENTORY.src.md` §7 instructs every lane to run: every
    other `--render` invocation in this suite passes an explicit path, so the `const=`
    default was pinned by nothing. Authored against `tmp_path` (never the repo) so the
    REQUIRED gate cannot write into a gitignored path during a test run.
    """
    # The default is the GITIGNORED document beside the source — the identity the
    # name of this arm claims, asserted on the real constants before they are stubbed.
    assert census.DOC_OUT.relative_to(ROOT) == Path(
        "docs/architecture/CYPHER-INVENTORY.md"), census.DOC_OUT
    src = tmp_path / "CYPHER-INVENTORY.src.md"
    src.write_text("# the source, with no pins and no rows\n", encoding="utf-8")
    out = tmp_path / "CYPHER-INVENTORY.md"
    monkeypatch.setattr(census, "ROOT", tmp_path)
    monkeypatch.setattr(census, "DOC_SRC", src)
    monkeypatch.setattr(census, "DOC_OUT", out)
    monkeypatch.setattr(census, "census", lambda *_a, **_k: _stub_census([]))

    rc = census.main(["--render"])
    assert rc == 0, f"`--render` with no path must succeed, got {rc}"
    assert out.exists(), (
        "`--render` with NO PATH did not write `DOC_OUT` — the default every lane is "
        "told to run is then pinned by nothing; files here: "
        f"{sorted(p.name for p in tmp_path.iterdir())}")


NARRATIVE_PATTERN = r"([\d,]+) of ([\d,]+) product statements \(([\d.]+) %\)"

# ⛔ EVERY `_exactly_one` ARM `_grade_doc_text` MAKES, one row each, as
# `(arm, what, bounds, pattern)`. The patterns are the ARM'S OWN constants (defined here, used
# by `_grade_doc_text` below), so this table cannot drift from the arms it claims to cover:
# renaming or re-cutting a pattern re-points the row with it, and deleting a row cannot leave a
# stale literal behind. `what` is the `what=` string the arm passes to `_exactly_one`, which lets
# the assertion name the arm that fired rather than accepting any refusal.
#
# ⛔ "ARM" IS THE UNIT OF THIS TABLE, NOT "LOOKUP" — `_grade_doc_text` also makes TWO
# `re.search` calls (#13458` review F1): the §0/§1 bounds lookups. Those are not arms and are
# not graded here: their slice is a SUPERSET of the region an arm reads, so an in-section decoy
# is still refused by the arm that reads it. They are COUNTED instead, below.
#
# ⛔ THIS TABLE IS THE UNIQUENESS COVERAGE CLAIM (`#13458` review P2-3). Before it existed,
# the mutant proof duplicated only NARRATIVE_PATTERN, so arm (b) was the only arm whose
# revert-to-`re.search` any test could redden, while two docstrings said "any arm". One row
# per arm makes that claim executable. A deleted row, a
# DUPLICATED row and a row whose `what=` matches nothing are all reds
# (`test_every_graded_lookup_has_a_coverage_row`); a DUPLICATED row alone would not be, which is
# why that test asserts multiplicity and arm-id uniqueness on top of set equality.
#
# A row whose pattern no longer matches its section fails loudly ("no line in the scoped
# section matches") rather than silently proving nothing, so a re-cut that moves a row
# cannot leave a dead case behind.
SECTION0_BOUNDS = r"^## 0\..*?^## 1\."
SECTION1_BOUNDS = r"^## 1\..*?^## 2\."
DECOMPOSITION_PATTERN = (
    r"^= ([\d,]+) +classified Cypher statements \+ ([\d,]+) non-Cypher door calls$")
TABLE_NON_CYPHER_PATTERN = (
    r"^\| non-Cypher door calls \(excluded from every shape total\) \| (\d+) \|$")
TABLE_AST_PATTERN = r"^\| \*\*AST door calls\*\* = census \+ non-Cypher \| \*\*(\d+)\*\* \|$"
TABLE_SITES_PATTERN = r"^\| \*\*statement sites \(this census\)\*\* \| \*\*(\d+)\*\* \|$"
TABLE_CANDIDATES_PATTERN = (
    r"^\| \*\*`plain` READS — the migration candidates\*\* \| \*\*(\d+)\*\* \|$")
PRODUCT_SURFACE_PATTERN = (
    r"^\| product surface \(this census\) \| \*\*(\d+)\*\* \| \*\*(\d+)\*\* \|")

_GRADED_LOOKUPS: tuple[tuple[str, str, str, str], ...] = (
    ("a", "§1's decomposition line (publishes §0's operands)", SECTION1_BOUNDS,
     DECOMPOSITION_PATTERN),
    ("a2-non-cypher", "§0's `non-Cypher door calls` table row", SECTION0_BOUNDS,
     TABLE_NON_CYPHER_PATTERN),
    ("a2-ast", "§0's `AST door calls` table row", SECTION0_BOUNDS, TABLE_AST_PATTERN),
    ("a2-sites", "§0's `statement sites` table row", SECTION0_BOUNDS, TABLE_SITES_PATTERN),
    ("a2-candidates", "§0's `plain` READS table row", SECTION0_BOUNDS,
     TABLE_CANDIDATES_PATTERN),
    ("b-narrative", "§0's 'N of M product statements (P %)' line", SECTION0_BOUNDS,
     NARRATIVE_PATTERN),
    ("c-product-surface", "§1's product-surface table row", SECTION1_BOUNDS,
     PRODUCT_SURFACE_PATTERN),
)

# The ONLY bare `re.search` lookups `_grade_doc_text` is allowed to make: the §0 and §1 region
# bounds. They are not arms — a slice is a SUPERSET of the region its arms read, so an
# in-section decoy is still refused by the arm that reads it — and they are counted by
# `test_every_graded_lookup_has_a_coverage_row` so a third one cannot arrive unremarked
# (`#13458` review F1).
_UNGRADED_BOUNDS_LOOKUPS = 2


def _exactly_one(pattern: str, text: str, *, what: str, flags: int = re.MULTILINE) -> tuple[str, ...]:
    """The ONE occurrence of `pattern` in `text`; zero or MANY is a red, never first-match.

    ⛔ `re.search` takes the FIRST match, so a SECOND occurrence of a pinned
    publication — a decoy planted ABOVE the real one **inside the same section** —
    re-points the arm at the decoy while the real line rots green. Slicing to a
    section closes the CROSS-section decoy; this closes the IN-section one, which is
    the same mechanism one level in (`#13424` review P2-1). Uniqueness rather than
    first-match is the property a pin actually needs: "one anchored expected value"
    only holds if the pattern can match once.

    ⛔ THE ANCHORED ARMS ARE GUARDED TOO, deliberately. The review called that case
    "much weaker" because a decoy there must reproduce an entire row label — true, and
    a duplicated whole row IS itself a doc defect, but the consequence is identical: a
    correct duplicate above a rotted real row is a GREEN pin over a doc that disagrees
    with the census, which is the false PASS this whole test exists to refuse. One
    helper, every arm, no arm left as the hole the next decoy walks through.

    ⛔ AND THAT IS PROVEN ARM BY ARM, not asserted (`#13458` review P2-3): `_GRADED_LOOKUPS`
    enumerates every `_exactly_one` ARM below and `test_every_anchored_arm_refuses_a_duplicate`
    drives THIS helper through `_grade_doc_text` once per row, so each named arm has its own red
    when reverted to `re.search`. Adding an ARM without a table row is the gap that review found;
    the two lists must stay the same length. (The two §0/§1 BOUNDS `re.search` calls are not
    arms and have no rows — their slice is a superset, and the coverage test counts them
    separately so a third bare `re.search` still reds.)
    """
    found = re.findall(pattern, text, flags)
    assert found, f"{what} moved or changed shape; re-cut this pin with it"
    assert len(found) == 1, (
        f"{what} now appears {len(found)} times; this pin can only grade ONE — "
        "remove the duplicate, or re-cut this pin with them")
    match = found[0]
    # `findall` returns a bare string for a one-group pattern and a tuple for several;
    # callers unpack uniformly, so normalise here rather than at four call sites.
    return match if isinstance(match, tuple) else (match,)


def _grade_doc_text(doc_text: str, *, sites: int, non_cypher: int, candidates: int,
                    files_with_sites: int) -> None:
    """Grade EVERY publication of §0's operand pair in `doc_text`, or red.

    ⛔ EXTRACTED FROM THE TEST ON PURPOSE (`#13424` review P2-1): a guard nothing can be
    pointed at is an assertion nobody has shown to bite. TWO tests drive THIS function
    against a doctored document, and they partition the arms below between them:
    `test_the_narrative_pin_refuses_an_in_section_decoy` reproduces the false PASS end to
    end for arm (b), and `test_every_anchored_arm_refuses_a_duplicate` walks
    `_GRADED_LOOKUPS` — one case per lookup — so reverting ANY arm to a first-match
    `re.search` reds the row named after THAT arm instead of quietly re-opening the false
    PASS. ⛔ Every `_exactly_one` ARM below appears in `_GRADED_LOOKUPS`; a new arm that is not
    listed there is a coverage gap, and adding one without a row is the overclaim this was
    caught making (`#13458` review P2-3). The function's TWO other regex lookups are the §0/§1
    bounds `re.search` calls, which are deliberately NOT arms — their slice is a superset of
    the region an arm reads, so an in-section decoy is still refused by that arm. They are
    counted by the coverage test so a THIRD bare `re.search` cannot slip in unremarked.

    The reasoning below is the test's, moved with the arms it explains.
    """
    # ⛔ REGION BOUNDS, established ONCE for every arm below.
    #
    # Each of the four publications this test grades lives in a SPECIFIC section, and a
    # whole-document `re.search` takes the FIRST match ANYWHERE in the file. So a decoy —
    # say a correct `= 1314 … + 258` planted above §0, or any other prose quoting the
    # phrase — silently re-points the arm at the decoy while the real publication rots
    # green. That is a false PASS, the exact failure mode every guard in this test exists
    # to refuse (`#13424` review P2-F1).
    #
    # Slicing first makes the SHAPE GUARD do its job: if a section stops publishing its
    # pair, the arm REDS instead of matching some other section. Arm (b) was scoped this
    # way from the start; leaving (a), (a2) and (c) unscoped was an inconsistency, not a
    # decision, and it was measurably exploitable.
    #
    # ⛔ AND A SLICE IS ONLY HALF THE GUARD: it stops ANOTHER section re-pointing an arm,
    # not a SECOND occurrence INSIDE this one. Every arm below therefore goes through
    # `_exactly_one`, which refuses a duplicate instead of taking the first match
    # (`#13424` review P2-1; `test_the_narrative_pin_refuses_an_in_section_decoy` is the
    # executable proof that the refusal is load-bearing).
    section0 = re.search(SECTION0_BOUNDS, doc_text, re.MULTILINE | re.DOTALL)
    assert section0, "§0's section bounds moved (no `## 0.` … `## 1.`); re-cut this pin with them"
    section1 = re.search(SECTION1_BOUNDS, doc_text, re.MULTILINE | re.DOTALL)
    assert section1, "§1's section bounds moved (no `## 1.` … `## 2.`); re-cut this pin with them"

    # (a) §1's decomposition line — §0's operand pair, published in §1's block:
    # `= N classified Cypher statements + M non-Cypher door calls`
    #
    # ⛔ It sits in §1's block, not §0 — §0 publishes the same pair in its table and its
    # narrative, and this line is the third publication, one screen further down. Scoped
    # to §1 for the decoy reason above. The MESSAGES below name §1 too, deliberately: a
    # re-cutter whose arm fires is told where the line actually lives, so they do not
    # hunt for it in §0 and "fix" a publication this arm does not read (`#13424` R2).
    doc_sites_raw, doc_non_cypher_raw = _exactly_one(
        DECOMPOSITION_PATTERN,
        section1.group(0),
        what="§1's decomposition line (publishes §0's operands)")
    doc_sites = int(doc_sites_raw.replace(",", ""))
    doc_non_cypher = int(doc_non_cypher_raw.replace(",", ""))
    assert (doc_sites, doc_non_cypher) == (sites, non_cypher), (
        "§1's decomposition states §0's deltas, and it disagrees with the census: "
        f"doc={doc_sites}+{doc_non_cypher} measured={sites}+{non_cypher}")

    # (a2) §0's count TABLE publishes the same pair one screen above the block, and
    # it is the arm nothing else grades: on the `#13249` re-cut at `ffe10dd198` the
    # table and the block both read `260 / 1571` while the pins said `258 / 1569`
    # and `--check` printed `25 pinned counts match` — a whole merge shipped a table
    # contradicting the pins, the block's own `1,622 − 53` arithmetic AND §7.
    # Scoped to §0 (`#13424` review P2-F1): the table is the FIRST publication in the
    # document, so a decoy above it would re-point these four rows.
    (table_non_cypher,) = _exactly_one(
        TABLE_NON_CYPHER_PATTERN,
        section0.group(0), what="§0's `non-Cypher door calls` table row")
    (table_ast,) = _exactly_one(
        TABLE_AST_PATTERN,
        section0.group(0), what="§0's `AST door calls` table row")
    # The two OPERAND rows, not just the two derived ones: `non-Cypher` and `AST` are
    # both COMPUTED from the pair below, so a re-cut that moved only the operands would
    # red (a)/(b) and this arm alike — but the reverse is what shipped at `ffe10dd198`:
    # the table published its own operands, and nothing here read them. Pinning the
    # operands adds NO new failure surface: (a) and (b) already require a re-cut to move
    # `sites` and `candidates` in the block and the narrative, so a re-cutter is already
    # obliged to touch these rows. It closes the remaining way THIS table can go stale
    # while every other publication is right — the exact class the arm exists for.
    (table_sites,) = _exactly_one(
        TABLE_SITES_PATTERN,
        section0.group(0), what="§0's `statement sites` table row")
    (table_candidates,) = _exactly_one(
        TABLE_CANDIDATES_PATTERN,
        section0.group(0), what="§0's `plain` READS table row")
    assert int(table_sites) == sites, (
        f"§0's table says {table_sites} statement sites, the census measures {sites}")
    assert int(table_candidates) == candidates, (
        f"§0's table says {table_candidates} `plain` migration candidates, the census "
        f"measures {candidates}")
    assert int(table_non_cypher) == non_cypher, (
        f"§0's table says {table_non_cypher} non-Cypher door calls, the census "
        f"measures {non_cypher}")
    assert int(table_ast) == sites + non_cypher, (
        f"§0's table says {table_ast} AST door calls, {sites} + {non_cypher} is "
        f"{sites + non_cypher}")

    # (b) §0's narrative: `N of M product statements (P %)` — N is the candidate
    # count (plain READS), M is the statement sites, and P is DERIVED from them.
    #
    # ⛔ SCOPED TO §0's OWN TEXT, for the same decoy reason every arm above is now
    # scoped (`#13249` review, `#13424` P2-F1). The pattern is deliberately loose about
    # the line's PREFIX (a legitimate reword must not red) but not about WHERE: the
    # shared `section0` slice above makes the shape guard do its job, so if §0 stops
    # publishing the pair the arm REDS rather than matching some other section.
    #
    # ⛔ AND IT DEMANDS UNIQUENESS, not a first match — this arm's pattern is the one
    # that is deliberately loose about the line's prefix, so a second restatement of the
    # pair inside §0 is the plausible way in (a re-cutter adding a summary sentence above
    # the finding line). Uniqueness makes that a red instead of a re-pointed arm
    # (`#13424` review P2-1).
    doc_candidates_raw, doc_statement_sites_raw, doc_percent_raw = _exactly_one(
        NARRATIVE_PATTERN, section0.group(0),
        what="§0's 'N of M product statements (P %)' line")
    doc_candidates = int(doc_candidates_raw.replace(",", ""))
    doc_statement_sites = int(doc_statement_sites_raw.replace(",", ""))
    doc_percent = float(doc_percent_raw)
    assert (doc_candidates, doc_statement_sites) == (candidates, sites), (
        "§0's narrative count disagrees with the census: "
        f"doc={doc_candidates} of {doc_statement_sites} measured={candidates} of {sites}")
    assert doc_percent == round(candidates / sites * 100, 1), (
        f"§0's percentage is {doc_percent}, but {candidates}/{sites} is "
        f"{round(candidates / sites * 100, 1)}")

    # (c) §1's comparison table: the product-surface row, and the files carrying a site.
    row_sites, row_files = _exactly_one(
        PRODUCT_SURFACE_PATTERN,
        section1.group(0), what="§1's product-surface table row")
    assert (int(row_sites), int(row_files)) == (sites, files_with_sites), (
        "§1's comparison table disagrees with the census: "
        f"doc={row_sites} sites / {row_files} files, "
        f"measured={sites} / {files_with_sites}")


@requires_doc_pin
def test_the_published_decomposition_names_the_measured_operands():
    """§0/§1 reconcile ARITHMETICALLY over operands, and the operands are the claim.

    ⛔ The failure this refuses is the exact shape `test_the_census_reconciles_
    arithmetically` was written against, one layer up: at `b4c6ce8294` — the head
    `3ca7c6a4f0` re-cut — §0 read `= 1310 classified Cypher statements + 257
    non-Cypher door calls` while the census measured `1311` statement sites and
    `256` non-Cypher door calls. Both terms were off by ONE in OPPOSITE directions,
    so the line's own total still closed at 1,567 and every pin stayed green
    (`#13249` review round 13 F1, round 14). Nothing could see it: `check()` reads
    only the HTML pins, and the reconciliation test recomputes from MEASURED
    values, never from this prose.

    The narrative in §0 and §1's PRODUCT-surface row publish the same two
    quantities, so they are pinned by the same test — they were wrong at the same
    commit and for the same reason (the pins were re-cut, the prose was not). A
    re-cut that moves any of these numbers must move this line with it.

    ⛔ THIS TEST WAS DELETED, TWICE, BY CONFLICT RESOLUTIONS on the branch that
    landed this doc — at `243dbdbe6b` and again at `fa48ba6d70` — and the squash
    merge of `#13249` (`63aa947381`) carried the absence into `main`, with a fully
    green suite. That is the whole reason it is being re-added rather than merely
    kept: the class it grades is the class that shipped. Measured on `main` at
    `9cebd72ad7`: §1 read "the verb-at-end-of-line scan alone finds `175`" against
    `176`, and §7 quoted a `ten-prose/three-Cypher` split its own §1 contradicted —
    with `--check` printing `25 pinned counts match` over both (`#13368` R2-R4).

    ⛔ WHAT IT DOES NOT GRADE, stated rather than implied (`#13249` review,
    handover item 2): it pins §1's decomposition line (§0's operand pair, published
    in §1's block), §0's narrative
    pair and §1's PRODUCT-surface row, plus FOUR rows of §0's count TABLE —
    `statement sites`, `` `plain` READS``, `non-Cypher door calls` and `AST door calls`.
    It does NOT pin the shape-split rows under them (`860 (579 read, 281 write)`,
    `adjacency` / `ep` / `traversal` / `fulltext` / `ddl` / `unresolved`) nor §0's
    scanned-file count: those are INDEPENDENT census quantities, NOT derived from the
    four that are graded, so any of them CAN go stale here and stay green. (The files
    carrying a site ARE pinned, by (c).) That is a declared trade-off, not a property:
    pinning nine more scalars buys a wider re-cut obligation, and this test chooses not
    to pay it. Measured on a `/tmp` copy (`#13424` review P2-F2): changing `traversal`
    from `3` to `4`, and `860 (579 read, 281 write)` to `860 (579 read, 999 write)`,
    each leaves this test GREEN while §0 publishes a row whose own split does not add
    up. Only their SUM is constrained by `sites`. Do not read the absence of these
    assertions as a guarantee that they are right. It does
    NOT pin the `--all-surface` row that
    sits beneath that row in §1's mode table: that population includes `tests/`, so
    a pin on it would red an unrelated PR for a number this document does not rest
    on, and NOT pinning it is a recorded decision (`#13098` review P2) — do not
    "fix" this by adding one. The consequence is that the mode row CAN go stale
    while every assertion here stays green; it did, repeatedly. A re-cutter must
    re-derive it separately with `python tools/cypher_inventory.py --all-surface
    --json` (`sites` / `files_with_sites`); see §7's "third place the same cut can
    leave stale".
    """
    doc_text = _source_text()
    result = census.census(("tortoise",))
    sites = len(result["sites"])
    non_cypher = result["non_cypher_door_calls"]
    candidates = sum(1 for s in result["sites"] if s.verdict.startswith("candidate"))

    # ⛔ THE ARMS LIVE IN `_grade_doc_text`, so the identical code can be driven against
    # the in-section decoy mutant (`test_the_narrative_pin_refuses_an_in_section_decoy`);
    # that function's comments carry the region-bounds and per-arm reasoning.
    _grade_doc_text(doc_text, sites=sites, non_cypher=non_cypher,
                    candidates=candidates, files_with_sites=result["files_with_sites"])

@requires_doc_pin
def test_the_narrative_pin_refuses_an_in_section_decoy():
    """A SECOND occurrence INSIDE §0 must red the arm, not re-point it (`#13424` P2-1).

    Slicing arm (b) to §0's own text closed the CROSS-section decoy. It did not close
    the same mechanism one level in: the arm's pattern is prefix-loose by design (a
    legitimate reword must not red), so a `> 579 of 1314 product statements (44.1 %)`
    restatement planted ABOVE the finding line — plausible in §0, which is where the
    numbers are first published — was what `re.search` bound to, while the real line
    rotted to `580 of 1314`. Measured on the pre-fix arm: **GREEN** over a §0 that
    disagrees with the census.

    This test is the non-vacuity proof for the fix: it builds exactly that mutant from
    the live doc and asserts BOTH halves — that a first-match search binds the decoy
    (the false PASS being refused), and that `_grade_doc_text` — the REAL grading path,
    baseline-GREEN on the unmutated doc — refuses it. Either half alone is won't-do:
    the first is what makes this test FAIL on the pre-fix arm, the second is what makes it
    fail if arm (b) — the one this mutant duplicates — is ever reverted to first-match.
    ⛔ IT PROVES ARM (b) ONLY, and says so: the other six lookups have their own rows in
    `test_every_anchored_arm_refuses_a_duplicate`, which is where their proof lives
    (`#13458` review P2-3: this docstring used to claim "an arm", i.e. any arm).
    """
    doc_text = _source_text()
    result = census.census(("tortoise",))
    sites = len(result["sites"])
    candidates = sum(1 for s in result["sites"] if s.verdict.startswith("candidate"))
    percent = round(candidates / sites * 100, 1)

    section0 = re.search(r"^## 0\..*?^## 1\.", doc_text, re.MULTILINE | re.DOTALL)
    assert section0, "§0's section bounds moved (no `## 0.` … `## 1.`); re-cut this pin with them"
    # The mutant is the WHOLE document with one bullet added inside §0 — it has to be, or
    # `_grade_doc_text` (which grades §1 too) would red on the missing section rather than
    # on the defect this test names, i.e. the proof would be of the wrong thing.
    lines = doc_text.splitlines(keepends=True)
    real = next(i for i, line in enumerate(lines) if re.search(NARRATIVE_PATTERN, line))
    assert section0.start() <= len("".join(lines[:real])) < section0.end(), (
        "the narrative line is no longer inside §0, so this decoy is not the in-section one")

    # The decoy states the CORRECT pair, so a first-match search is satisfied by it...
    decoy = f"> **The count, restated:** {candidates} of {sites} product statements ({percent} %)\n"
    # ...and the REAL line rots to a different count, which is the doc defect the pin exists
    # to catch. Only the real line moves; the decoy is a plain addition above it.
    rotted = re.sub(r"\b[\d,]+ of [\d,]+", f"{candidates + 1} of {sites}", lines[real], count=1)
    assert rotted != lines[real], "the fixture's rot did not take; the decoy proof would be vacuous"
    mutant = "".join([*lines[:real], decoy, rotted, *lines[real + 1:]])

    # 1. THE FALSE PASS, reproduced: the pre-fix arm binds the decoy and grades GREEN over a
    #    §0 whose own finding line now disagrees with the census.
    first = re.search(NARRATIVE_PATTERN, mutant)
    assert first, "the mutant stopped publishing the pair at all — the proof is not the one claimed"
    assert (int(first.group(1)), int(first.group(2)), float(first.group(3))) == (
        candidates, sites, percent), (
        "the decoy is not what a first-match search binds to, so this test would not have "
        "failed on the pre-fix arm")

    # 2. AND THE REAL GRADING PATH REFUSES IT — not a helper in isolation: the same
    #    `_grade_doc_text` the pin above runs is handed the mutant, so reverting arm (b)
    #    to a first-match `re.search` reds THIS test. The OTHER six lookups are not this
    #    mutant's business (it duplicates only the narrative line) — each has its own
    #    duplicate, and its own case, in `test_every_anchored_arm_refuses_a_duplicate`.
    #    ⛔ Do not read "the arms share one helper" as "this test covers them": that is
    #    precisely the overclaim `#13458` review P2-3 returned.
    kwargs = dict(sites=sites, non_cypher=result["non_cypher_door_calls"],
                  candidates=candidates, files_with_sites=result["files_with_sites"])
    _grade_doc_text(doc_text, **kwargs)  # baseline GREEN, so step 3's red is the mutant's
    with pytest.raises(AssertionError) as refused:
        _grade_doc_text(mutant, **kwargs)
    message = str(refused.value)
    assert "now appears 2 times" in message, message
    assert "can only grade ONE" in message, message


@pytest.fixture(scope="module")
def measured_census() -> dict[str, int]:
    """The census, measured ONCE — the arm-coverage test grades one mutant per
    `_GRADED_LOOKUPS` row against ONE doc.

    `census()` is a full tree walk (measured ~6 s at `#13458`), so measuring it per case
    would add ~40 s to prove what one measurement already settles.
    """
    result = census.census(("tortoise",))
    return {
        "sites": len(result["sites"]),
        "non_cypher": result["non_cypher_door_calls"],
        "candidates": sum(1 for s in result["sites"] if s.verdict.startswith("candidate")),
        "files_with_sites": result["files_with_sites"],
    }


def test_every_graded_lookup_has_a_coverage_row():
    """`_GRADED_LOOKUPS` and the `_exactly_one` arms of `_grade_doc_text` are the SAME set.

    Read from the function's own source rather than counted, so the pairing is mechanical: an
    arm added without a row is a coverage gap named here, and a row left behind for an arm
    that no longer exists is a DEAD case that silently proves nothing. Both directions matter
    — before this existed the mutant proof covered arm (b) only while two docstrings said
    "any arm", which is the overclaim the review returned (`#13458` P2-3).

    ⛔ SET EQUALITY ALONE WAS NOT ENOUGH (`#13458` review F1/F2), and both gaps were executed
    before they were closed:

    * the `what=` scan can only see a DOUBLE-QUOTED literal, so an arm added as
      `what=f"…"`, `what='…'` or a bare `re.search` was invisible to it while this function's
      own docstring promised it would be caught. The call COUNTS below close that: arms by
      `_exactly_one(`, and the two bounds lookups by `re.search(` against a named constant.
    * a DUPLICATED row keeps set equality (`set` dedupes), so nothing redded. Multiplicity and
      arm-id uniqueness are asserted explicitly.
    """
    source = inspect.getsource(_grade_doc_text)
    armed = set(re.findall(r'what="([^"]+)"', source))
    listed = {row[1] for row in _GRADED_LOOKUPS}
    assert listed == armed, (
        "every arm in `_grade_doc_text` needs exactly one row in `_GRADED_LOOKUPS`, and every\n"
        "row needs a live arm — otherwise the uniqueness claim has a hole nobody can see:\n"
        f"  arms with NO proof row: {sorted(armed - listed)}\n"
        f"  proof rows with NO arm: {sorted(listed - armed)}")
    assert len(_GRADED_LOOKUPS) == len(listed), (
        f"`_GRADED_LOOKUPS` carries {len(_GRADED_LOOKUPS)} rows but only {len(listed)} distinct\n"
        "arms: a DUPLICATED row proves nothing twice and is invisible to the set comparison")
    assert len({row[0] for row in _GRADED_LOOKUPS}) == len(_GRADED_LOOKUPS), (
        "two rows share an arm id, so one of their cases reports under the other's name")
    # Both counts are whitespace-tolerant on purpose: a formatter's `_exactly_one (` or
    # `re.search (` is the same call, and a `str.count` of the tight spelling would miss it
    # (`#13458` review notes). The pair must stay symmetric — a tolerant arm count next to a
    # tight bounds count is the asymmetry that let a spaced third `re.search` pass.
    arm_calls = len(re.findall(r"_exactly_one\s*\(", source))
    assert arm_calls == len(_GRADED_LOOKUPS), (
        f"`_grade_doc_text` makes {arm_calls} `_exactly_one` calls but the\n"
        f"table lists {len(_GRADED_LOOKUPS)} arms. The `what=` scan above only sees a\n"
        "double-quoted literal, so an arm added with `what=f\"…\"` or `what='…'` would pass it\n"
        "silently — add a row for the arm, and this count keeps the two in step")
    assert len(re.findall(r"re\.search\s*\(", source)) == _UNGRADED_BOUNDS_LOOKUPS, (
        f"`_grade_doc_text` makes {len(re.findall(r're\.search\s*\(', source))} bare "
        "`re.search` lookups; only\n"
        f"the {_UNGRADED_BOUNDS_LOOKUPS} section bounds are allowed to be ungraded. A new one\n"
        "is either an ARM (use `_exactly_one` and add a `_GRADED_LOOKUPS` row) or it needs its\n"
        "own justification written down where the bounds are established")


@requires_doc_pin
@pytest.mark.parametrize("arm, what, bounds, pattern", _GRADED_LOOKUPS,
                         ids=[row[0] for row in _GRADED_LOOKUPS])
def test_every_anchored_arm_refuses_a_duplicate(arm, what, bounds, pattern, measured_census):
    """EACH ARM's uniqueness guard reds on its own duplicate (`#13458` review P2-3).

    The sibling mutant test proves arm (b) end to end, including the false PASS a first-match
    search reproduces. That is one arm. `_grade_doc_text` makes one `_exactly_one` arm per
    `_GRADED_LOOKUPS` row, and a guard no test can redden is exactly the "quietly re-opened
    false PASS" the arms exist to refuse — so this test drives the REAL grading path once per
    row of `_GRADED_LOOKUPS`:

      1. locate the line this arm binds, INSIDE the section it is scoped to;
      2. duplicate that line ABOVE itself — a CORRECT restatement, which is the decoy shape
         (a first-match search stays satisfied by the copy while the real line rots);
      3. assert the unmutated doc grades GREEN, so the red below is the mutant's;
      4. assert the refusal names THIS arm (`"<what> now appears 2 times"`), not some earlier
         assertion that happens to fire first.

    ⛔ Step 4 is what makes this non-vacuous per arm: revert JUST that arm to `re.search` and
    only that arm's case reds, so the failure names the arm it belongs to.
    """
    doc_text = _source_text()
    section = re.search(bounds, doc_text, re.MULTILINE | re.DOTALL)
    assert section, f"arm ({arm}): its section bounds moved; re-cut this pin with them"
    section_text = section.group(0)
    hit = re.search(pattern, section_text, re.MULTILINE)
    assert hit, (
        f"arm ({arm}): no line in the scoped section matches this arm's pattern — the case\n"
        f"would prove nothing about arm ({arm}); pattern={pattern!r}")
    line_start = section_text.rfind("\n", 0, hit.start()) + 1
    line_end = section_text.find("\n", hit.end())
    assert line_end != -1, (
        f"arm ({arm}): the matched line carries no terminator; re-cut this case")
    real_line = section_text[line_start:line_end + 1]
    mutant_section = section_text[:line_start] + real_line + section_text[line_start:]
    mutant = doc_text[:section.start()] + mutant_section + doc_text[section.end():]

    # Baseline GREEN on the unmutated doc, so step 4's red is the MUTANT's, not the fixture's
    # (the same anti-vacuity property the sibling test states).
    _grade_doc_text(doc_text, **measured_census)
    with pytest.raises(AssertionError) as refused:
        _grade_doc_text(mutant, **measured_census)
    message = str(refused.value)
    assert f"{what} now appears 2 times" in message, (
        f"arm ({arm}) has a uniqueness guard no test can redden: duplicating its own line did\n"
        f"not red THAT arm. The refusal raised was:\n{message}")


def test_the_census_reconciles_arithmetically():
    """regex occurrences − non-call occurrences = AST door calls = classified + non-Cypher.

    This is the assertion the #13098 review earned: the first version of the tool
    printed a residual that ABSORBED a 52-statement loss, so the arithmetic closed
    over a wrong number. The reconciliation is only worth printing if it is an
    equality between measured values.
    """
    result = census.census(("tortoise",))
    totals = census.rg_totals(("tortoise",))
    ast_door_calls = len(result["sites"]) + result["non_cypher_door_calls"]
    assert totals["lines_door_calls"] - totals["door_occurrences_without_a_call"] == ast_door_calls
    # ⛔ This second assertion was an IDENTITY and could never fail: both buckets
    # come from the SAME regex, so `regex − non-call` equals the regex's own
    # partition total by construction, and subtracting the AST count from it is
    # the assertion above rearranged. Its comment claimed a line regex and an AST
    # walk were "measured independently", which the arithmetic denies
    # (`#13098` review P2). What is asserted now is a PER-LINE cross-check of the
    # line regex against the AST's own door nodes — strictly stronger than the
    # sum, because a balanced pair of opposite errors (one line where the regex
    # sees two occurrences and the AST holds one node, another off in the other
    # direction) leaves the totals closing perfectly and is caught only here.
    # Non-vacuity MEASURED, and stated for exactly what it shows: putting a
    # docstring `.query(` on a line that already carries a real door call takes
    # this counter 0 -> 1. That mutant ALSO reddens the assertion above (the
    # occurrence leaves `door_occurrences_without_a_call`, so `regex − non-call`
    # grows by one) — so what it proves is that this counter can be non-zero, NOT
    # that it is the only arm that sees a divergence. What only this counter sees
    # is the BALANCED case: two lines that are wrong in opposite directions leave
    # every total above closing perfectly, and no assertion on those totals can
    # ever notice (`#13098` review P3 caught this comment claiming more than the
    # mutant showed).
    assert totals["lines_where_regex_and_ast_disagree"] == 0, (
        "the door regex and the AST disagree on how many door calls ONE LINE carries — the "
        "totals can still close over that, which is exactly why this arm exists: "
        f"{totals}"
    )


@requires_doc_pin
def test_the_census_pin_can_report_drift(tmp_path):
    """The pin's FAILURE path is asserted, not just its happy path.

    `test_the_doc_counts_match_the_census` only asserts `returncode == 0`, so
    making `check()` permanently unable to redden (its drift guard replaced by
    `if False:`) left this suite green — the vacuous-pin class the module's own
    docstring cites (`#11859`), and the `#13098` review's F1. Each arm below is a
    way the pin is supposed to fail.
    """
    result = census.census(("tortoise",))
    doc_text = _source_text()
    assert census.check(DOC_SRC, result) == 0

    def write(text: str):
        path = tmp_path / "doc.md"
        path.write_text(text, encoding="utf-8")
        return path

    # (a) a pin one off — DRIFT
    drifted = write(doc_text.replace("<!-- cypher-inventory:sites = ", "<!-- cypher-inventory:sites = 1", 1))
    assert census.check(drifted, result) == 1
    # (b) a pin removed — MISSING
    missing_line = next(line for line in doc_text.splitlines()
                        if line.startswith("<!-- cypher-inventory:candidates ="))
    assert census.check(write(doc_text.replace(missing_line + "\n", "")), result) == 1
    # (c) a pin the tool no longer computes — STALE
    assert census.check(write(doc_text + "\n<!-- cypher-inventory:shape_retired = 1 -->\n"),
                        result) == 1
    # (d) no doc at all — could not run, which is 2 and never 0
    assert census.check(tmp_path / "absent.md", result) == 2


def test_a_lambda_body_is_part_of_its_enclosing_function():
    """`lambda: sdk.query("MATCH …")` is a statement site, not an invisible one.

    The review found 52 of these (23 in `hosted_api.py`, 29 in `sdk.py`), dropped
    because the walker stopped at `ast.Lambda` and the residual line printed them
    as "comments".
    """
    import ast

    source = (
        "def f(sdk):\n"
        "    return asyncio.to_thread(lambda: sdk.query(\"MATCH (n:Point) RETURN n.id\"))\n"
    )
    tree = ast.parse(source)
    func = tree.body[0]
    calls = [n for n in census._own_nodes(func) if isinstance(n, ast.Call)]
    assert any(census._is_door(c) == "query" for c in calls), (
        "a door call inside a lambda must be visible to the census"
    )


@pytest.mark.parametrize(
    "statement,shape",
    [
        # precedence: a walk that also matches "plain" is a traversal
        ("MATCH path = (a)-[:IMPL|NAND*1..2]-(b) RETURN count(path)", "traversal"),
        ("MATCH p = shortestPath((a:Point)-[*]-(b:Point)) RETURN p", "traversal"),
        # adjacency: an edge pattern with no variable length
        ("MATCH (op:Point)-[:IMPL]->(t) RETURN t.id", "adjacency"),
        # adjacency: the BRACKETLESS spellings. They have no brackets for the first
        # arm to see, so they fell through every shape arm to `plain`/`read` →
        # `candidate:SQL-shaped`, the one direction the verdict flips (`#13098`
        # review P3). There IS one live site in this form —
        # `tortoise/domain_validators.py:240`'s `AND NOT (n)--()`, which is a real
        # adjacency predicate — so this is not purely prophylactic.
        ("MATCH (a:Point {id:$a})-->(b:Point) RETURN b.id", "adjacency"),
        ("MATCH (a:Point {id:$a})<--(b:Point) RETURN a.id", "adjacency"),
        ("MATCH (a:Point {id:$a})--(b:Point) RETURN a.id", "adjacency"),
        # a fulltext QUERY must not be eaten by the DDL arm
        ("CALL db.idx.fulltext.queryNodes('Point', $q) YIELD node, score", "fulltext"),
        ("CALL db.idx.fulltext.createNodeIndex('Point', ['content'])", "ddl"),
        # EP state
        ("MATCH (n:Point) WHERE n.ep_alpha > 0.5 RETURN n.id", "ep"),
        # plain: single node, no edge, no ep
        ("MATCH (n:Point {id:$id}) RETURN n.content", "plain"),
        ("MATCH (t:Team) RETURN t.id, t.name", "plain"),
    ],
)
def test_shape_precedence(statement, shape):
    assert census.classify(statement)[0] == shape


def test_a_sql_comment_is_not_a_bracketless_edge():
    """The bracketless arm is CONTEXT-ANCHORED, and this is why.

    `--` is also SQL's comment introducer, so a blanket `--` arm reports
    `SELECT * FROM public.point -- note` as an `adjacency` statement. In
    `enumerate_file` that is currently harmless because `SQL_VETO` runs first —
    but a classification that is correct only because of a caller's ordering is
    a latent false candidate, which is the class this fix removes. So an
    arrowhead (`-->`, `<--`) counts anywhere, and a bare `--` counts only BETWEEN
    two node patterns, which is where no SQL comment sits.
    """
    for sql in (
        "SELECT id FROM public.point -- the draft filter",
        "INSERT INTO public.point (id) VALUES ($1) -- note",
        "UPDATE public.point SET content = $1 WHERE id = $2 -- note",
    ):
        assert census.classify(sql)[0] != "adjacency", sql
    # …while the Cypher bare `--` between node patterns does.
    assert census.classify(
        "MATCH (n:Point {status:'draft'}) WHERE NOT (n)--() RETURN n.id")[0] == "adjacency"
    # The widening must not touch the SQL veto: `--` is NOT a node pattern, so a
    # SQL statement carrying a comment is still vetoed as non-Cypher.
    assert not census.NODE_PATTERN.search("SELECT id FROM public.point -- note")


def test_the_one_live_bracketless_site_is_an_adjacency_predicate():
    """`tortoise/domain_validators.py:240` — the site the widening actually moves.

    It left `candidate:SQL-shaped` for `measure:across shapes`, which is the
    correct direction: `AND NOT (n)--()` asks the graph a question about EDGES, so
    it is not a statement an SQL row could answer. Pinned by file:line so a later
    edit that removes the predicate also removes this expectation.
    """
    source = (census.ROOT / "tortoise/domain_validators.py").read_text()
    assert "AND NOT (n)--()" in source, (
        "the live bracketless site moved or was deleted; re-cut the census pins "
        "and this test together (§7 of the doc)"
    )


def test_a_postgres_statement_is_not_cypher():
    """`CREATE TABLE` through a shared `execute` door is not a Cypher statement."""
    assert not census.CYPHER_MARK.search("CREATE TABLE IF NOT EXISTS public.point (id text)")
    assert census.CYPHER_MARK.search("CREATE (n:Point {id:'x'})")


@pytest.mark.parametrize(
    "statement,shape",
    [
        # the write-clause shapes the first `WRITE_INLINE` arm could not see. Each
        # left role=`read` on a statement that mutates the graph, so a `plain`
        # one got verdict `candidate:SQL-shaped` — the one direction the verdict
        # flips, and therefore an inflated headline candidate count
        # (`#13098` review P2, measured on Appendix A's own output).
        ("MATCH (n:Point {id:$id}) SET n += $props RETURN count(n)", "plain"),
        ("MATCH (n:Point {id:$id}) SET n = $props RETURN count(n)", "plain"),
        ("MATCH (n:Point {id:$id}) SET n:Object RETURN count(n)", "plain"),
        ("MATCH (n:Point {id:$id}) SET n.version = 1 RETURN count(n)", "plain"),
        # the SET target folded out of the literal: nothing follows the keyword
        ("MATCH (n:Point {id:$id}) SET {} RETURN n.id", "plain"),
        ("MATCH (n:Point {id:$id}) SET ??? RETURN count(n)", "plain"),
        # the verb is inline, so the `^`-anchored `WRITE_VERB` arm cannot see it
        ("MATCH (a:Point {id:$a}), (b:Point {id:$b}) MERGE (a)-[:CORR]->(b)", "adjacency"),
        ("MATCH (s:Point {id:$sid}), (t) WHERE ID(t) = $tid CREATE (s)-[:CONTAINS]->(t)",
         "adjacency"),
        ("MATCH ({} {id:$id}) REMOVE {}.embedding", "plain"),
        # a BACKTICKED target containing a space. The SET arm was widened for this
        # spelling and the DELETE/REMOVE/DROP arm was not, so a legal Cypher write
        # still classified role=`read` → `candidate:SQL-shaped` (`#13098` review P3).
        ("MATCH (n:Point {id:$id}) SET `my node`.`a b` = 1 RETURN count(n)", "plain"),
        ("MATCH (n:Point {id:$id}) REMOVE `my node`.`a b` RETURN count(n)", "plain"),
        ("MATCH (n:Point {id:$id}) DELETE `my node` RETURN count(n)", "plain"),
        ("MATCH (n:Point {id:$id}) DROP `my node` RETURN count(n)", "plain"),
    ],
)
def test_an_inline_write_clause_is_a_write_not_a_candidate(statement, shape):
    """A statement carrying a write clause gets role `write`, never `candidate`.

    Role is half the verdict (`VERDICTS[(shape, role)]`), so a write read as a
    read is a migration candidate for a statement that mutates the graph — or, on
    an adjacency shape, a `measure`. No test asserted `role` at all before this
    one, which is why the defect was unguarded (`#13098` review P2).
    """
    got_shape, role = census.classify(statement)
    assert got_shape == shape, f"premise: {statement!r} classifies by shape as {got_shape!r}"
    assert role == "write", f"{statement!r} is a write clause, classified role={role!r}"
    assert not census.VERDICTS[(shape, role)].startswith(("candidate", "measure"))


def test_a_call_whose_procedure_name_the_text_cannot_prove_is_not_a_candidate():
    """A `CALL` naming no provable procedure must not be published as a READ.

    ⛔ The live defect (`#13098` review P1): `tortoise/projection/__init__.py` loops
    over `("db.idx.fulltext.drop", "db.idx.fulltext.dropIndex")` and calls
    `CALL {drop_proc}('Point')`. The resolver folds a loop variable to `{}`, so the
    NAME left the text — and a fulltext-index DROP was classified `plain`/`read`,
    which the verdict table maps to `candidate:SQL-shaped`: two graph WRITES inside
    the headline migration-candidate count. The un-folded spellings are the
    premise-check for this test: they classify `ddl`, so the loss was the folding,
    not the DDL arm.
    """
    for statement in ("CALL db.idx.fulltext.drop('Point')",
                      "CALL db.idx.fulltext.dropIndex('Event')"):
        assert census.classify(statement) == ("ddl", "ddl"), statement
    for statement in ("CALL {}('Point')",
                      "CALL ???('Point')",
                      # outside the engine's own namespace: read-vs-write is the
                      # plugin's business and is not visible in the statement
                      "CALL apoc.create.node(['X'], {}) YIELD node RETURN node"):
        assert census.classify(statement) == ("unresolved", "unresolved"), statement
    # …and the `db.*` procedures that ARE provable keep their own shapes: a blanket
    # "any CALL is unknown" would swallow every fulltext/vector READ.
    assert census.classify("CALL db.idx.fulltext.queryNodes('Point', 'x') YIELD node RETURN node") \
        == ("fulltext", "read")


def test_a_read_clause_is_still_a_read():
    """The other direction: the fix must not make every statement a write.

    A guard that fires on everything is as useless as one that fires on nothing,
    and it would deflate the candidate count instead of inflating it.
    """
    for statement in (
        "MATCH (n:Point {id:$id}) RETURN n.content",
        "MATCH (n:Point) WHERE n.createdAt IS NULL RETURN count(n)",
        "MATCH (m:Membership {user_id:$uid, role:'owner'}) RETURN m.role",
    ):
        assert census.classify(statement)[1] == "read", statement


# --------------------------------------------------------------------------- #
# the harness
# --------------------------------------------------------------------------- #
def test_the_harness_refuses_without_both_stores(capsys):
    """No lanes is exit 2 — a diff without two stores compares nothing to nothing."""
    assert harness.main(["--candidate", "point-by-id"]) == 2
    assert "could not run" in capsys.readouterr().err


def test_an_inapplicable_mutation_is_refused_not_applied():
    """`null-order` on a statement with no ORDER BY must refuse, never no-op.

    Review finding: the mutation used to return the SQL unchanged, so the run
    printed "diff EMPTY" and exited 0 while reporting `mutation: null-order` —
    a green run that proved nothing.
    """
    candidate = harness.CANDIDATES["point-by-id"]
    with pytest.raises(KeyError):
        harness._mutated(candidate, "null-order")


def test_every_declared_mutation_actually_changes_the_sql():
    """A mutation that changes nothing cannot prove the harness can fail."""
    for name, candidate in harness.CANDIDATES.items():
        for mutation in candidate.mutations:
            mutated = harness._mutated(candidate, mutation)
            assert mutated != candidate.sql, f"{name}/{mutation} changed nothing"


def test_the_diff_reports_a_dropped_row():
    """Row count is compared before values, so a filter change cannot hide in a zip."""
    candidate = harness.CANDIDATES["point-by-id"]
    result = harness.diff(
        candidate,
        [("p-1", "c", None)], ["id", "content", "point_kind"],
        [], ["id", "content", "point_kind"],
        ["p-1"],
    )
    assert result["equal"] is False
    assert any(d["kind"] == "row-count" for d in result["differences"])


def test_the_diff_separates_null_from_empty_string_and_zero():
    """Three-way null handling: '' and 0 are NOT 'the same as null'."""
    candidate = harness.CANDIDATES["point-by-id"]
    result = harness.diff(
        candidate,
        [("p-1", None, 0)], ["id", "content", "point_kind"],
        [("p-1", "", False)], ["id", "content", "point_kind"],
        ["p-1"],
    )
    assert result["equal"] is False
    kinds = {d["kind"] for d in result["differences"]}
    assert "family" in kinds


def test_the_diff_reports_order_for_an_ordered_statement():
    """An ordered statement compared as a sequence: the NULLS-LAST defect class."""
    candidate = harness.CANDIDATES["point-listing"]
    # the SAME rows, reversed — the null-placement defect exactly
    rows_cypher = [("a", "x", None), ("b", "y", "2026-01-01")]
    rows_sql = [("b", "y", "2026-01-01"), ("a", "x", None)]
    result = harness.diff(
        candidate, rows_cypher, ["id", "content", "created_at"],
        rows_sql, ["id", "content", "created_at"],
        ["a", "b"],
    )
    assert result["equal"] is False
    assert any(d["kind"] == "order" for d in result["differences"])


def test_the_order_pass_uses_the_value_pass_equality_for_numbers():
    """A numeric column must not report `order` on two forms that agree.

    ⛔ The order pass compared `_canon` (a json serialisation) while the value
    pass compared `_norm`, and those disagree on `1` vs `1.0`: `public.point`
    carries `confidence` as `double precision`, so the record answers
    `float`/`Decimal` where FalkorDB answers the `int` the property was written
    with. Measured before the fix: identical rows in identical order reported
    `['order']` (`#13098` review P2) — so an ordered EP-shaped candidate could
    never return an empty diff. Both directions are pinned here: the numeric
    difference is NOT an order difference, and a real reorder still is.
    """
    candidate = harness.CANDIDATES["point-listing"]
    cols = ["id", "content", "created_at"]
    # same rows, same order; the record's numbers arrive as Decimal/float
    result = harness.diff(
        candidate, [("a", "x", 1), ("b", "y", 2)], cols,
        [("a", "x", Decimal("1")), ("b", "y", Decimal("2.0"))], cols,
        ["a", "b"],
    )
    assert result["equal"] is True, result["differences"]
    # …and the same values REORDERED is still the null-placement class
    reversed_rows = harness.diff(
        candidate, [("a", "x", 1), ("b", "y", 2)], cols,
        [("b", "y", Decimal("2.0")), ("a", "x", Decimal("1"))], cols,
        ["a", "b"],
    )
    assert reversed_rows["equal"] is False
    assert [d["kind"] for d in reversed_rows["differences"]] == ["order"]


def test_the_multiset_pass_pairs_rows_with_the_equality_it_compares_with():
    """A multiset that is equal must not report `value` differences.

    ⛔ The pass sorted by `_canon` (a json string) and compared by `_norm`: `1`
    serialises `"1"` and `1.0` as `"1.0"`, and `]` > `,` > `.`, so the two sides
    sorted into OPPOSITE orders and the positional pairing compared different rows
    — two `value` differences on multisets that are equal (`#13098` review P3).
    Reachable from the real stores for the same reason the order pass was: the
    record's numeric columns arrive as `float`/`Decimal`.
    """
    candidate = harness.Candidate(name="numeric", cypher="", sql="",
                                 columns=("id", "confidence"), ordered=False)
    cols = ["id", "confidence"]
    equal = harness.diff(candidate, [("a", 1), ("a", 10)], cols,
                        [("a", 1.0), ("a", 10.0)], cols, ["a"])
    assert equal["equal"] is True, equal["differences"]
    # …and a REAL value difference in the same shape is still reported
    different = harness.diff(candidate, [("a", 1), ("a", 10)], cols,
                            [("a", 1.0), ("a", 11.0)], cols, ["a"])
    assert different["equal"] is False
    assert [(d["kind"], d["cypher"], d["sql"]) for d in different["differences"]] == \
        [("value", 10, 11.0)]


def test_the_multiset_sort_key_agrees_with_the_equality_for_collections_too():
    """The sort key must be a total order that agrees with `_norm_row` — for lists
    and dicts, not only scalars.

    ⛔ `_norm` recurses into collections but a json rendering of its result does
    not, so `[1]` and `[1.0]` stayed different keys and the false `value`
    difference this file's `_sort_key` closes for a scalar column was still
    reproducible for a collection column (`#13098` review P3). The census lists
    plenty of `collect(…)`/`properties(…)` reads, so this is the shape a future
    candidate would hit.
    """
    candidate = harness.Candidate(name="collections", cypher="", sql="",
                                 columns=("id", "tags"), ordered=False)
    cols = ["id", "tags"]
    for cypher_rows, sql_rows in (
        ([("a", [1]), ("a", [10])], [("a", [1.0]), ("a", [10.0])]),
        ([("a", {"k": 1})], [("a", {"k": 1.0})]),
        ([("a", [1, [2]])], [("a", [1.0, [2.0]])]),
    ):
        result = harness.diff(candidate, cypher_rows, cols, sql_rows, cols, ["a"])
        assert result["equal"] is True, (cypher_rows, sql_rows, result["differences"])
    # …and the collection pass still reports a REAL difference
    different = harness.diff(candidate, [("a", [1])], cols, [("a", [2])], cols, ["a"])
    assert different["equal"] is False
    assert [d["kind"] for d in different["differences"]] == ["value"]


def test_a_type_family_inside_a_collection_is_still_a_difference():
    """`bool` vs `int` nested in a list/map/set must redden — it is a FAMILY change.

    ⛔ `_family` answered only for the TOP-LEVEL value, so two lists compared as
    `list` vs `list` and Python's own `[True] == [1]` then called them equal: the
    header's rule ("a type family change — int vs str, bool vs int — is a
    DIFFERENCE") was silently not applied inside a collection, which is a false
    PASS — the worst class this file can produce (`#13098` review P3).
    """
    candidate = harness.Candidate(name="families", cypher="", sql="",
                                 columns=("id", "v"), ordered=False)
    cols = ["id", "v"]
    pairs = (([True], [1]), ({"k": True}, {"k": 1}), ([1], ["1"]), ({True}, {1}),
             # ⛔ a SWAP between two positions: the SET of leaf families is identical
             # on both sides, so a set-based check skipped the gate and Python's own
             # `True == 1` then certified the row — a false PASS (`#13098` review P2)
             ([[True], [1]], [[1], [True]]),
             ({"flag": True, "count": 1}, {"flag": 1, "count": True}),
             # …and a null nested under a key is still three-way
             ({"k": None}, {"k": ""}))
    for cypher_val, sql_val in pairs:
        result = harness.diff(candidate, [("a", cypher_val)], cols,
                             [("a", sql_val)], cols, ["a"])
        assert result["equal"] is False, (cypher_val, sql_val, result["differences"])
        assert [d["kind"] for d in result["differences"]] == ["family"], result["differences"]
    # …and a numeric spelling change inside a collection is NOT a difference
    numeric = harness.diff(candidate, [("a", [1])], cols, [("a", [1.0])], cols, ["a"])
    assert numeric["equal"] is True, numeric["differences"]


def test_a_shape_change_is_a_VALUE_difference_not_a_family_one():
    """Structure is not a family: arity, key names and emptiness must read `value`.

    ⛔ The first cut of the recursive check carried ARITY and KEY NAMES in the
    compared signature, so a list that merely grew an element was relabelled
    `kind: family` — and the `continue` then skipped the value comparison that used
    to name it. That is a diagnostic regression: `kind` is what the CLI prints and
    what §5 of the census doc documents (`#13098` review P3).
    """
    candidate = harness.Candidate(name="shape", cypher="", sql="",
                                 columns=("id", "v"), ordered=False)
    cols = ["id", "v"]
    pairs = (([1], [1, 2]), ([1, 2], [1, 2, 3]), ({"a": 1}, {"a": 1, "b": 2}),
             ({"a": 1}, {"b": 1}), ([], [1]), ({}, {"a": 1}), ([1], []),
             # ⛔ ONE LEVEL DOWN too: `_skeleton`'s entry arm dropped the value
             # subtree, so every map below the top level had one skeleton and a pure
             # structure change was labelled `family` (`#13098` review P3)
             ({"a": [1]}, {"a": [1, 2]}), ({"a": {"x": 1}}, {"a": {"x": 1, "y": 2}}),
             ({"a": {"x": 1}}, {"a": {"y": 1}}), ({"a": {}}, {"a": {"x": 1}}),
             ({"a": {"x": 1}}, {"a": [1]}))
    for cypher_val, sql_val in pairs:
        result = harness.diff(candidate, [("a", cypher_val)], cols,
                             [("a", sql_val)], cols, ["a"])
        assert result["equal"] is False, (cypher_val, sql_val)
        assert [d["kind"] for d in result["differences"]] == ["value"], \
            (cypher_val, sql_val, result["differences"])


def test_the_same_nan_on_both_sides_is_not_a_difference():
    """A NaN must compare EQUAL to itself, at any depth.

    Python says `nan != nan`, so the same NaN on both sides reddened forever on a
    column that can legitimately hold one — and nested it depended on whether the
    driver handed back one object or two, i.e. on allocation rather than on data
    (`#13098` review P3).
    """
    candidate = harness.Candidate(name="nan", cypher="", sql="",
                                 columns=("id", "v"), ordered=False)
    cols = ["id", "v"]
    nan = float("nan")
    for cypher_val, sql_val in ((nan, float("nan")), ([nan], [float("nan")]),
                                ([nan], [nan]), ({"k": nan}, {"k": float("nan")})):
        result = harness.diff(candidate, [("a", cypher_val)], cols,
                             [("a", sql_val)], cols, ["a"])
        assert result["equal"] is True, (cypher_val, sql_val, result["differences"])
    # …but a NaN is NOT equal to a number, to null, or to a STRING that spells it.
    # ⛔ `"NaN"` is the case that matters: canonicalising a NaN to that token put an
    # ordinary string into the number's slot, so a row holding a real `"NaN"`
    # cancelled a NaN in another position (`#13098` review P2).
    for other in (0, 1, None, "nan", "NaN", "NAN"):
        result = harness.diff(candidate, [("a", nan)], cols, [("a", other)], cols, ["a"])
        assert result["equal"] is False, other
    swapped = harness.diff(candidate, [("a", [nan, "NaN"])], cols,
                          [("a", ["NaN", nan])], cols, ["a"])
    assert swapped["equal"] is False, swapped["differences"]
    # ⛔ and the FINGERPRINT must still tell them apart: a str token put the string
    # into the number's slot, so two different rows fingerprinted identically
    nan_fp = harness.diff(candidate, [("a", nan)], cols, [("a", nan)], cols, ["a"])
    str_fp = harness.diff(candidate, [("a", "NaN")], cols, [("a", "NaN")], cols, ["a"])
    assert nan_fp["fingerprint"] != str_fp["fingerprint"], "a NaN and the string 'NaN' render alike"


def test_a_numeric_spelling_change_is_one_number_but_a_rounded_one_is_not():
    """`Decimal`/`float`/`int` compare NUMERICALLY — and EXACTLY.

    ⛔ `_norm` converted a `Decimal` to `float`, which ROUNDS: two distinct numerics
    beyond the float mantissa became the same number and a real difference read
    EQUAL — a false PASS in the value pass (`#13098` review P3).
    """
    from decimal import Decimal

    candidate = harness.Candidate(name="numeric", cypher="", sql="",
                                 columns=("id", "v"), ordered=False)
    cols = ["id", "v"]
    for left, right in ((Decimal("1"), 1), (Decimal("1.0"), 1), (Decimal("1"), 1.0),
                        (Decimal("NaN"), float("nan"))):
        result = harness.diff(candidate, [("a", left)], cols, [("a", right)], cols, ["a"])
        assert result["equal"] is True, (left, right, result["differences"])
    # …and the two values `float()` folds together are NOT one number
    for left, right in ((Decimal("9007199254740993"), Decimal("9007199254740992")),
                        (Decimal("9007199254740993"), 9007199254740992)):
        result = harness.diff(candidate, [("a", left)], cols, [("a", right)], cols, ["a"])
        assert result["equal"] is False, (left, right)


def test_a_bytes_like_compares_and_renders_by_content_not_by_address():
    """`str(memoryview(b"x"))` is an ADDRESS, so rendering it reported a false `value`.

    psycopg2 returns `memoryview` for `bytea`, so this is the common bytea path, and
    the fingerprint of one row changed per object (`#13098` review P3).
    """
    candidate = harness.Candidate(name="bytes", cypher="", sql="",
                                 columns=("id", "v"), ordered=False)
    cols = ["id", "v"]
    same = harness.diff(candidate, [("a", memoryview(b"x"))], cols,
                       [("a", memoryview(b"x"))], cols, ["a"])
    assert same["equal"] is True, same["differences"]
    # the two driver spellings of one `bytea` are one family
    across = harness.diff(candidate, [("a", b"x")], cols, [("a", memoryview(b"x"))], cols, ["a"])
    assert across["equal"] is True, across["differences"]
    # …and different content is a difference, not a representation one
    differ = harness.diff(candidate, [("a", b"x")], cols, [("a", b"y")], cols, ["a"])
    assert differ["equal"] is False and [d["kind"] for d in differ["differences"]] == ["value"]
    # ⛔ TWO rows in BOTH orders: rendering the ADDRESS sorted the same data into two
    # different orders, so the multiset pass could pair the wrong rows and invent a
    # `value` difference on identical data.
    for rows in ([("a", memoryview(b"x")), ("b", memoryview(b"y"))],
                 [("b", memoryview(b"y")), ("a", memoryview(b"x"))]):
        same_rows = harness.diff(candidate, rows, cols, rows, cols, ["a"])
        assert same_rows["equal"] is True, same_rows["differences"]
    # ⛔ the FINGERPRINT is a function of the data, not of the object: at the parent
    # commit these two measurements of the identical row differed (`#13098` review P3)
    one = harness.diff(candidate, [("a", memoryview(b"x"))], cols,
                       [("a", memoryview(b"x"))], cols, ["a"])
    two = harness.diff(candidate, [("a", memoryview(b"x"))], cols,
                       [("a", memoryview(b"x"))], cols, ["a"])
    assert one["fingerprint"] == two["fingerprint"], "the fingerprint follows object identity"
    other = harness.diff(candidate, [("a", memoryview(b"y"))], cols,
                        [("a", memoryview(b"y"))], cols, ["a"])
    assert one["fingerprint"] != other["fingerprint"]


def test_a_non_string_dict_key_does_not_take_the_diff_down():
    """A map KEY of any type must not raise after every comparison has succeeded.

    `json.dumps` accepts only str/int/float/bool/None keys — a bare `_norm` dump
    raised there — and `_norm`'s own `sorted(value.items())` raised for a map mixing
    key TYPES. Either one is a `TypeError` out of `diff()` instead of a verdict
    (`#13098` review P3). Reachability is nil today (psycopg2's `jsonb` and
    FalkorDB's maps both yield str keys), which is why it needs a pin.
    """
    from decimal import Decimal

    candidate = harness.Candidate(name="keys", cypher="", sql="",
                                 columns=("id", "v"), ordered=False)
    cols = ["id", "v"]
    rows = [("a", {Decimal("1"): "x"}),
            ("a", {Decimal("1"): "x", "a": "y"}),   # two key TYPES
            ("a", {1: "x", "1": "y"})]              # two keys, one rendering
    for row in rows:
        result = harness.diff(candidate, [row], cols, [row], cols, ["a"])
        assert result["equal"] is True, (row, result["differences"])
        assert result["fingerprint"], "the fingerprint is computed after the sort — it must survive"
    # ⛔ and the fingerprint must still tell two such maps APART: a bare `str(k)`
    # collapsed `1` and `"1"` into one entry and dropped the other's value, so two
    # different rows fingerprinted identically (`#13098` review P3).
    left = harness.diff(candidate, [("a", {1: "x", "1": "y"})], cols,
                       [("a", {1: "x", "1": "y"})], cols, ["a"])
    right = harness.diff(candidate, [("a", {1: "x", "1": "z"})], cols,
                        [("a", {1: "x", "1": "z"})], cols, ["a"])
    assert left["fingerprint"] != right["fingerprint"], "a map key was dropped from the rendering"
    # ⛔ and a NON-JSON leaf (`date`, `bytes`) must not collide with the string that
    # spells it — the same identity loss, one line below the NaN arm
    import datetime

    for value, spelling in ((datetime.date(2020, 1, 1), "2020-01-01"), (b"x", "x")):
        left = harness.diff(candidate, [("a", value)], cols, [("a", value)], cols, ["a"])
        right = harness.diff(candidate, [("a", spelling)], cols, [("a", spelling)], cols, ["a"])
        assert left["fingerprint"] != right["fingerprint"], (value, spelling)

def test_a_projection_that_drifts_on_both_sides_still_reddens_against_the_declaration():
    """`Candidate.columns` is a CONTRACT, not a comment (`#13098` review P3).

    The cross-engine checks alone cannot see this: both stores dropping the same
    column agrees with itself, so only the declared list can catch it.
    """
    candidate = harness.CANDIDATES["point-by-id"]  # declares id/content/point_kind
    result = harness.diff(
        candidate, [("a", "x")], ["id", "content"],
        [("a", "x")], ["id", "content"],
        ["a"],
    )
    assert result["equal"] is False
    shape = [d for d in result["differences"] if d["kind"] == "shape"]
    assert shape, result["differences"]
    assert shape[0]["detail"] == "declared column list"
    assert shape[0]["declared"] == ["id", "content", "point_kind"]


def test_an_unordered_statement_is_compared_as_a_multiset():
    """Row order is not part of an unordered statement's answer."""
    candidate = harness.CANDIDATES["point-by-id"]
    result = harness.diff(
        candidate, [("a", "x", None), ("b", "y", None)], ["id", "content", "point_kind"],
        [("b", "y", None), ("a", "x", None)], ["id", "content", "point_kind"],
        ["a", "b"],
    )
    assert result["equal"] is True, result["differences"]


def test_a_dropped_column_is_a_shape_difference():
    """Projection drift is not a value difference and must not be absorbed."""
    candidate = harness.CANDIDATES["point-by-id"]
    result = harness.diff(
        candidate, [("a", "x")], ["id", "content"],
        [("a", "x", None)], ["id", "content", "point_kind"],
        ["a"],
    )
    assert result["equal"] is False
    assert any(d["kind"] == "shape" for d in result["differences"])


def test_the_fingerprint_is_stable_across_runs():
    candidate = harness.CANDIDATES["point-by-id"]
    args = ([("a", "x", None)], ["id", "content", "point_kind"],
            [("a", "x", None)], ["id", "content", "point_kind"], ["a"])
    first = harness.diff(candidate, *args)["fingerprint"]
    second = harness.diff(candidate, *args)["fingerprint"]
    assert first == second


def test_a_credential_never_reaches_the_output():
    """The secret-hygiene rule the record modules apply, applied here."""
    redacted = harness._redact("postgresql://postgres:s3cret@127.0.0.1:15499/db")
    assert "s3cret" not in redacted
    assert "postgres:***@" in redacted


def test_a_password_containing_an_at_sign_is_redacted_whole():
    """`@` is legal unencoded in a password, and the authority ends at the LAST one.

    The pre-fix `_redact` split on the FIRST `@`, so
    `postgresql://postgres:p@ssw0rd@host/db` printed `ssw0rd` — the tail of a
    working credential, in CI logs, on every run (`#13098` review). libpq and
    redis-py both split userinfo at the last `@`, so this is reachable with a
    real generated DSN.
    """
    leaked = harness._redact("postgresql://postgres:p@ssw0rd@127.0.0.1:15499/db")
    assert "ssw0rd" not in leaked, f"the password tail reached the output: {leaked}"
    assert "p@ssw0rd" not in leaked
    assert leaked == "postgresql://postgres:***@127.0.0.1:15499/db"


def test_the_benchmark_reports_no_verdict_and_still_checks_the_corpus(monkeypatch):
    """`--bench` is a measurement: it must not exit 0, and it must still refuse a
    corpus that lacks a declared edge.

    Exit 0 is this tool's word for "the two forms are the same answer". `--bench`
    diffed nothing and used to return 0 — before the corpus-edge check, too — so
    a caller keying on 0 read a timing run as agreement (`#13098` review).
    """
    monkeypatch.setattr(harness, "seed_graph", lambda *_a, **_k: {"graph": "g", "points": 6})
    monkeypatch.setattr(harness, "seed_record", lambda *_a, **_k: {"points": 6})
    monkeypatch.setattr(harness, "run_cypher",
                        lambda *_a, **_k: ([("p-null-content",), ("p-retired",), ("p-null-created",)], ["id"]))
    monkeypatch.setattr(harness, "run_sql",
                        lambda *_a, **_k: ([("p-null-content",), ("p-retired",), ("p-null-created",)], ["id"]))
    monkeypatch.setattr(harness, "bench", lambda *_a, **_k: {"candidate": "point-listing"})
    argv = ["--graph-uri", "docker://:p@127.0.0.1:1",
            "--record-dsn", "postgresql://u:p@127.0.0.1/db",
            "--bench", "10"]

    # (a) the corpus edge is present -> the bench runs, and it does NOT report equal
    assert harness.main([*argv, "--candidate", "point-listing"]) == harness.EXIT_NO_VERDICT
    assert harness.EXIT_NO_VERDICT != 0

    # (b) the corpus edge is ABSENT -> refused with 2, and `bench` never ran
    monkeypatch.setattr(harness, "run_cypher", lambda *_a, **_k: ([], ["id"]))
    monkeypatch.setattr(harness, "run_sql", lambda *_a, **_k: ([], ["id"]))
    ran = []
    monkeypatch.setattr(harness, "bench", lambda *_a, **_k: ran.append(1) or {})
    assert harness.main([*argv, "--candidate", "point-listing"]) == 2
    assert ran == [], "a corpus missing a declared edge must be refused BEFORE it is measured"


def test_an_unexpected_failure_is_could_not_run_not_a_difference(monkeypatch, capsys):
    """Exit **1** means "the diff is NON-EMPTY" — so a crash must not be able to reach it.

    `bench()` was called outside every inner `try` in `main()`, and `main()` had no
    outer boundary, so any exception there escaped as the interpreter's own exit 1:
    this tool's word for a FINDING. That is not cosmetic — the CI mismatch step
    (`cypher-diff.yml`) passes only on `rc == 1`, because 1 is the evidence that the
    harness CAN fail, so a crash satisfied the assertion the job exists for
    (`#13098` review P2).

    Arm (a) is the real reproducer, not a synthetic raise: `--bench 10 --bench-iters 0`
    reaches `statistics.median([])` inside `bench()` and raises `StatisticsError`.
    Arms (b)/(c) keep the boundary honest: it is not exception-type-specific, and it
    does not swallow a genuine verdict.
    """
    import statistics

    monkeypatch.setattr(harness, "seed_graph", lambda *_a, **_k: {"graph": "g", "points": 6})
    monkeypatch.setattr(harness, "seed_record", lambda *_a, **_k: {"points": 6})
    ids = [("p-null-content",), ("p-retired",), ("p-null-created",)]
    monkeypatch.setattr(harness, "run_cypher", lambda *_a, **_k: (ids, ["id"]))
    monkeypatch.setattr(harness, "run_sql", lambda *_a, **_k: (ids, ["id"]))
    argv = ["--graph-uri", "docker://:p@127.0.0.1:1",
            "--record-dsn", "postgresql://u:p@127.0.0.1/db"]
    bench_argv = [*argv, "--bench", "10", "--bench-iters", "0"]

    # (a) the real defect: median([]) inside bench() — must be 2 (could not run), never 1
    def median_of_nothing(*_a, **_k):
        return statistics.median([])

    monkeypatch.setattr(harness, "bench", median_of_nothing)
    assert harness.main([*bench_argv, "--candidate", "point-listing"]) == 2
    err = capsys.readouterr().err
    assert "could not run" in err, err
    assert "StatisticsError" in err, err
    assert 2 != 1, "the whole finding: a crash must not share the code that means 'different'"

    # (b) the boundary is not exception-type-specific
    def boom(*_a, **_k):
        raise RuntimeError("the driver changed its mind")

    monkeypatch.setattr(harness, "bench", boom)
    assert harness.main([*bench_argv, "--candidate", "point-listing"]) == 2
    assert "RuntimeError" in capsys.readouterr().err

    # (c) …and it does NOT absorb a verdict: a real difference is still 1
    monkeypatch.setattr(harness, "diff", lambda *_a, **_k: {
        "equal": False, "differences": [{"kind": "row-count"}],
        "columns": {"cypher": ["id"], "sql": ["id"]}, "fingerprint": "f"})
    assert harness.main([*argv, "--candidate", "point-listing", "--json"]) == 1


def test_a_listing_is_not_a_verdict(capsys):
    """`--list` prints candidates and compares nothing, so it is not exit 0 either."""
    assert harness.main(["--list"]) == harness.EXIT_NO_VERDICT
    assert "point-by-id" in capsys.readouterr().out


def test_every_declared_corpus_edge_exists_in_the_shared_corpus():
    """A `requires` name that no corpus row provides would refuse EVERY run."""
    ids = {row["id"] for row in harness.CORPUS}
    for name, candidate in harness.CANDIDATES.items():
        for edge in candidate.requires:
            assert edge in ids, f"{name} requires {edge!r}, which no corpus row provides"


def test_the_empty_result_is_compared_by_a_candidate_not_merely_declared(monkeypatch):
    """The EMPTY result must be an edge the harness actually asks both stores for.

    The docstring used to declare an empty-tenant edge that no candidate
    queried, so a port that turned an empty answer into an error or `None`
    would not have been caught (`#13098` review F2).
    """
    candidate = harness.CANDIDATES["point-by-absent-id"]
    # no `requires` entry can assert an ABSENCE, so the candidate's honesty rests
    # on the id being absent from every fixture — including a future corpus edit
    assert candidate.requires == ()
    assert candidate.params == {"id": harness.ABSENT_ID}
    assert harness.ABSENT_ID not in {row["id"] for row in harness.CORPUS}
    # zero rows on both sides, same columns: that IS the same answer
    result = harness.diff(candidate, [], ["id", "content", "point_kind"],
                          [], ["id", "content", "point_kind"], [])
    assert result["equal"] is True and result["row_count"] == {"cypher": 0, "sql": 0}
    # ⛔ an empty answer whose projection is MISSING is not the same answer — the
    # shape a port returning `None`/a bare empty instead of no-rows would have
    assert harness.diff(candidate, [], [], [],
                        ["id", "content", "point_kind"], [])["equal"] is False
    # and the CLI path reaches that verdict end to end: empty stores -> exit 0
    monkeypatch.setattr(harness, "seed_graph", lambda *_a, **_k: {"graph": "g", "points": 0})
    monkeypatch.setattr(harness, "seed_record", lambda *_a, **_k: {"points": 0})
    monkeypatch.setattr(harness, "run_cypher",
                        lambda *_a, **_k: ([], ["id", "content", "point_kind"]))
    monkeypatch.setattr(harness, "run_sql",
                        lambda *_a, **_k: ([], ["id", "content", "point_kind"]))
    assert harness.main(["--graph-uri", "docker://:p@127.0.0.1:1",
                         "--record-dsn", "postgresql://u:p@127.0.0.1/db",
                         "--candidate", "point-by-absent-id"]) == 0


def test_a_missing_psql_is_could_not_run_not_a_difference(monkeypatch, capsys):
    """A setup failure must never be reported as `1` = "the two forms DIFFER".

    `bootstrap_record` called `subprocess.run(["psql", …])` outside any `try`, so
    a box without the client raised `FileNotFoundError`, escaped `main()`, and
    the interpreter exited **1** — this tool's code for a FINDING. The harness
    would report its own missing dependency as a porting defect (`#13098`
    review).
    """
    def _missing(*_a, **_k):
        raise FileNotFoundError(2, "No such file or directory", "psql")

    monkeypatch.setattr(harness.subprocess, "run", _missing)
    assert harness.bootstrap_record("postgresql://u:p@127.0.0.1/db") == 2
    assert "could not run" in capsys.readouterr().err


def test_bootstrap_refuses_when_the_record_schema_never_materialises(monkeypatch, capsys):
    """`public.point` absent after the migrations is 2, never 0.

    The function used to `return 0` unconditionally, so `bootstrapped 0/85
    migrations` reported success and the caller's `rc != 0` guard was dead code.
    A partial apply IS tolerated (the record builds on the control-plane schema),
    but only while the schema the corpus needs exists.
    """
    class _Proc:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode, self.stdout, self.stderr = returncode, stdout, stderr

    monkeypatch.setattr(harness.subprocess, "run", lambda *_a, **_k: _Proc())
    assert harness.bootstrap_record("postgresql://u:p@127.0.0.1/db") == 2
    assert "no public.point" in capsys.readouterr().err


def test_bootstrap_tolerates_a_partial_apply_that_does_build_the_record(monkeypatch):
    """A file that fails does not stop the record from existing — and that is 0."""
    class _Proc:
        def __init__(self, returncode=0, stdout="", stderr=""):
            self.returncode, self.stdout, self.stderr = returncode, stdout, stderr

    calls = {"n": 0}

    def _run(argv, **_k):
        calls["n"] += 1
        if "-tAc" in argv:                       # the to_regclass probe
            return _Proc(0, "public.point\n")
        if "-f" in argv and "0001_user_teams" in argv[-1]:
            return _Proc(1, "", "psql:…: ERROR: schema \"auth\" does not exist")
        return _Proc()

    monkeypatch.setattr(harness.subprocess, "run", _run)
    assert harness.bootstrap_record("postgresql://u:p@127.0.0.1/db") == 0
    assert calls["n"] > 1


@requires_doc_pin
def test_the_files_scanned_count_is_pinned_too(tmp_path):
    """§0 publishes the scanned-file count as its own row, which `files` (the files
    WITH a site) is not — a module can be scanned and carry no statement.

    `check()` compared only the keys it computed, so the doc's scanned count could
    drift by any amount while `--check` stayed green (`#13098` review P3).

    ⛔ Neither figure is quoted here: this docstring said "295 files scanned" long
    after §0 had stopped saying it, which is the rot a number beside a claim buys.

    ⛔ `@requires_doc_pin` (#2148/B1), and the NON-VACUITY assert is what makes
    that safe. This arm's mutation is a `str.replace` of the pin AT THE MEASURED
    VALUE, so once the committed pin is stale the replace is a NO-OP and
    `check()` answers 1 — and prints `DRIFT files_scanned` — for the STALE PIN
    ITSELF, so every assertion below passes while the drift path this arm exists
    for was never reached. Measured on the pre-fix arm: `files_scanned`
    simulated `+3` gave `rc=1` and `DRIFT files_scanned: doc=308 tool=311`, i.e.
    GREEN under drift. The mutation is therefore asserted to have CHANGED the
    document before it is graded.
    """
    result = census.census(("tortoise",))
    doc_text = _source_text()
    assert "<!-- cypher-inventory:files_scanned = " in doc_text
    path = tmp_path / "doc.md"
    path.write_text(doc_text.replace(
        f"<!-- cypher-inventory:files_scanned = {result['files_scanned']} -->",
        f"<!-- cypher-inventory:files_scanned = {result['files_scanned'] + 1} -->", 1),
        encoding="utf-8")
    assert path.read_text(encoding="utf-8") != doc_text, (
        "the mutation did not change the document, so `check()` below would be "
        "grading the STALE PIN rather than the mutated one — this arm's own "
        "failure class, one level in")
    assert census.check(path, result) == 1
    # ⛔ AND it is reported as a COUNT MISMATCH, not as a pin the tool stopped
    # computing: dropping the key from `check()`'s `actual` still reddens through
    # the STALE arm, so `== 1` alone cannot tell the two apart (measured — that
    # mutant survived this assertion).
    import contextlib
    import io

    captured = io.StringIO()
    with contextlib.redirect_stderr(captured):
        census.check(path, result)
    assert "DRIFT files_scanned" in captured.getvalue(), captured.getvalue()


def test_a_corpus_row_that_lost_its_edge_property_is_refused(monkeypatch, capsys):
    """Presence is not the pin: the NULL that makes `p-null-created` an edge case is.

    A seeding change that keeps the row in both stores but gives it a
    `created_at` disarms the `null-order` mutation — the run still exits 1, for
    the wrong reason — while the presence pin stays green (`#13098` review P3).
    """
    ids = [row["id"] for row in harness.CORPUS]
    monkeypatch.setattr(harness, "seed_graph", lambda *_a, **_k: {"graph": "g", "points": 6})
    monkeypatch.setattr(harness, "seed_record", lambda *_a, **_k: {"points": 6})

    def _run(statement, *_a, **_k):
        # every presence question is answered YES; every PROPERTY question is
        # answered NO — exactly the shape a stripped property produces
        if "WHERE n." in statement or " IS NULL" in statement or " IS NOT NULL" in statement:
            return [], ["id"]
        return [(i,) for i in ids], ["id"]

    monkeypatch.setattr(harness, "run_cypher", lambda _u, _g, cypher, params: _run(cypher))
    monkeypatch.setattr(harness, "run_sql", lambda _d, sql, params: _run(sql))
    rc = harness.main(["--graph-uri", "docker://:p@127.0.0.1:1",
                       "--record-dsn", "postgresql://u:p@127.0.0.1/db",
                       "--candidate", "point-listing"])
    assert rc == 2
    assert "PROPERTY" in capsys.readouterr().err


class _FakeGraph:
    """A graph that reports its labels and its Point ids — nothing else is read."""

    def __init__(self, labels, ids):
        self.labels, self.ids = labels, ids

    def query(self, statement):
        from types import SimpleNamespace

        if "UNWIND labels" in statement:
            return SimpleNamespace(result_set=[(label,) for label in self.labels])
        return SimpleNamespace(result_set=[(i,) for i in self.ids])


def test_a_graph_this_harness_did_not_build_is_refused_not_wiped():
    """The seed DETACH DELETEs every `:Point` in its target, so the target is checked.

    Two refusals, both raising (which `main` turns into exit 2): a node label the
    harness never writes, and a Point id it never wrote — the shapes a mistyped
    `--graph-name`, or a target inherited from `TORTOISE_DB_URI`, would produce
    (`#13098` review P2-3).
    """
    with pytest.raises(RuntimeError, match="Operator"):
        harness._refuse_a_foreign_graph(_FakeGraph({"Point", "Operator"}, []), "real-graph")
    with pytest.raises(RuntimeError, match="never wrote"):
        harness._refuse_a_foreign_graph(_FakeGraph({"Point"}, ["a-real-point-id"]), "real-graph")
    # its own corpus graph, and its own bench padding, is the one shape it accepts
    harness._refuse_a_foreign_graph(
        _FakeGraph({"Point"}, [row["id"] for row in harness.CORPUS] + ["p-pad-00001"]),
        "cypher-diff",
    )


@pytest.mark.parametrize("knob", [None, "none", "0"],
                         ids=["unset", "opt-out-none", "opt-out-zero"])
def test_the_seed_refuses_a_foreign_graph_before_it_deletes(monkeypatch, knob):
    """The guard is WIRED into `seed_graph`, not merely available.

    ⛔ Calling `_refuse_a_foreign_graph` directly (the test above) stays green if
    the call site is deleted — measured: replacing it with `pass` survived. This
    drives `seed_graph` through a stand-in `falkordb` so a missing call REDDENS.

    ⛔ The stand-in `from_url` takes `**kwargs` because the construction now
    carries the product's read bound (#13211 governs this fix; #13140 is the
    defect's origin) — and it ASSERTS the bound rather than accepting it
    blindly: a stub that swallowed `**kwargs` would leave the seed's socket
    policy unpinned here, and `socket_timeout` absent from the received kwargs
    reds this test (the shape the seed had before the fix).

    ⛔ IT ASSERTS THE BOUND WAS *PASSED*, NOT THE VALUE IT RESOLVED TO (#13212
    review P2-1). The first cut asserted `seen["socket_timeout"] is not None`,
    which is the RESOLVED value: `_bounded_server_socket_kwargs()` returns
    `socket_timeout=None` for every spelling of the DOCUMENTED opt-out
    (`TORTOISE_DB_SOCKET_TIMEOUT` = `none`/`off`/`false`/`0`/any value ≤ 0, see
    `tortoise/projection/__init__.py`), a configuration the sibling suite pins
    as CORRECT — so an operator shell that exported the opt-out reddened this
    row on a tree that obeyed #3065, accusing the seed of a defect it did not
    have. The presence of the kwarg is the thing this pin is about; its VALUE is
    the operator's business, asserted below only for the two documented shapes.
    """
    from types import SimpleNamespace

    # The operator's own shell must not decide this row's verdict — the repo's
    # established shape for that (`tests/test_cache_eviction_census.py`, and
    # `_graph_viz_connection_module` in `test_bounded_raw_clients_3065.py`).
    monkeypatch.delenv("TORTOISE_DB_SOCKET_TIMEOUT", raising=False)
    monkeypatch.delenv("TORTOISE_DB_SOCKET_CONNECT_TIMEOUT", raising=False)
    if knob is not None:
        monkeypatch.setenv("TORTOISE_DB_SOCKET_TIMEOUT", knob)

    client = SimpleNamespace(select_graph=lambda name: _FakeGraph({"Point", "Operator"}, []))
    seen: dict = {}

    def _from_url(url, **kwargs):
        seen.update(kwargs)
        return client

    monkeypatch.setitem(sys.modules, "falkordb",
                        SimpleNamespace(FalkorDB=SimpleNamespace(from_url=_from_url)))
    with pytest.raises(RuntimeError, match="Operator"):
        harness.seed_graph("docker://:p@127.0.0.1:1", "real-graph")
    assert "socket_timeout" in seen, (
        "the seed's client was constructed with NO read bound (#3065/#8118): "
        f"from_url received {sorted(seen)}")
    if knob is None:
        assert seen["socket_timeout"] > 0, (
            "the seed's client received `socket_timeout=None` with no opt-out "
            f"exported (#3065/#8118): from_url received {seen}")
    else:
        assert seen["socket_timeout"] is None, (
            f"TORTOISE_DB_SOCKET_TIMEOUT={knob} is the documented unbounded "
            "opt-out and the resolver's answer must reach the seed too — this "
            f"arm exists so the pin above cannot accuse correct code: {seen}")


@pytest.mark.parametrize("axis", [None, "--graph-uri", "--record-dsn"],
                         ids=["both-omitted", "graph-uri", "record-dsn"])
def test_the_store_targets_are_named_never_inherited_from_the_environment(monkeypatch, capsys, axis):
    """⛔ No ambient `TORTOISE_DB_URI` / `TORTOISE_RECORD_DSN` default — PER AXIS.

    Both targets defaulted to the PRODUCT's own stores while the seed DELETEs the
    target graph's `:Point` rows and rewrites its tenant's `public.point` rows, so
    a bare invocation in a developer shell could wipe the store that shell pointed
    at (`#13098` review P2-3). They are command-line only now — including when the
    environment DOES name a store.

    ⛔ WHY THIS IS PARAMETRISED AND NOT A SINGLE `main([...])` CALL. The guard it
    exercises is `if not args.graph_uri or not args.record_dsn`, so with BOTH
    arguments omitted it fires on whichever axis is still empty — and a regression
    that restores the OTHER axis from the environment is then invisible to the
    assertion (`#13098` review F13; measured: reintroducing the ambient
    `--graph-uri` default left this test GREEN, because the empty `--record-dsn`
    triggered the refusal first). Each axis is therefore tested with the OTHER
    target supplied EXPLICITLY, so the only thing that can stop the seed is the
    axis under test. The `both-omitted` case is kept because it is the guard's own
    contract and it costs nothing.
    """
    monkeypatch.setenv("TORTOISE_DB_URI", "docker://:pw@127.0.0.1:6379")
    monkeypatch.setenv("TORTOISE_RECORD_DSN", "postgresql://postgres:x@127.0.0.1:5432/db")
    # ⛔ the refusal must happen BEFORE any store is touched: restoring EITHER
    # ambient default is invisible to an exit-code-only assertion (the seed fails
    # on an unreachable lane and returns 2 as well — measured, that mutant
    # survived), so the stubs below fail loudly instead.
    monkeypatch.setattr(harness, "seed_graph",
                        lambda *_a, **_k: pytest.fail("must not seed from an ambient target"))
    monkeypatch.setattr(harness, "seed_record",
                        lambda *_a, **_k: pytest.fail("must not seed from an ambient target"))
    # The axis NOT under test is supplied explicitly, so the sibling arm of the
    # `or` cannot answer for it.
    other = {
        "--graph-uri": ["--record-dsn", "postgresql://u:p@127.0.0.1:5432/db"],
        "--record-dsn": ["--graph-uri", "docker://:p@127.0.0.1:1"],
    }.get(axis, [])
    assert harness.main(["--candidate", "point-by-id", *other]) == 2
    assert "could not run" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# the installing step must PROVE the client RUNS (PR #13314 review)
# --------------------------------------------------------------------------- #
# ⛔ WHY THIS SUITE PINS A WORKFLOW AND NOT THE HARNESS. The harness already
# refuses correctly when `psql` is missing (2 = "could not run"), and
# `test_a_missing_psql_is_could_not_run_not_a_difference` pins that. The gap was
# one level up: the CI step that INSTALLS the client claimed to prove the binary
# exists, and proved only that the name resolves. Measured on run 44158572832 at
# `aff4eaef81`: `apt-get install postgresql-client` exited 0 having unpacked just
# the metapackage, and the very next step died with
# `FileNotFoundError: [Errno 2] … 'psql'`.
#
# Mutation attribution, as the review asked: `git grep -ln "cypher-diff"` over
# tests/ found nothing asserting this step, so every one of these properties was
# unpinned — deleting the refusal, the probe or the `$GITHUB_PATH` repair left
# the suite GREEN. They are pinned here because the fail-closed branch IS the
# change, and a one-line edit that removes it would otherwise be invisible.

WORKFLOW_PATH = ROOT / ".github" / "workflows" / "cypher-diff.yml"


def test_the_doc_pin_env_has_a_producer_and_that_producer_RUNS_this_file():
    """#2148/B1: the `@requires_doc_pin` skip is default-OFF, so its producer is a GATE.

    The doc-vs-tree arms above skip unless `TORTOISE_CYPHER_DOC_PIN=1`, and the ONE
    place that sets it is a step of `cypher-diff.yml` — a workflow this module does
    not control. Delete, rename or detach that `env:` entry and every gated arm — each
    single one plus each parametrized duplicate-arm case, counted from
    `_GRADED_LOOKUPS` rather than typed here — goes back to SKIPPING in
    every job in the repo, with no red anywhere to notice: a pin that appears to
    protect the census and enforces nothing, which is the INERT-ENFORCER class the
    decoupling was allowed to create only because this pin closes it.

    Pinned HERE, beside the arms that depend on it, for the same reason the
    `psql`-install step below is pinned rather than trusted: that file has already
    shipped a step whose removal would have left the suite green.
    """
    steps = yaml.safe_load(WORKFLOW_PATH.read_text())["jobs"]["differential"]["steps"]
    runners = [s for s in steps
               if "pytest" in (s.get("run") or "")
               and "tests/test_13098_cypher_inventory.py" in (s.get("run") or "")]
    assert len(runners) == 1, (
        "expected EXACTLY ONE `cypher-diff` step to run this file; got "
        f"{[(s.get('name'), s.get('run')) for s in runners]} — with none, the "
        "doc-vs-tree arms skip in every job and nothing reds")
    env = runners[0].get("env") or {}
    assert env.get(_DOC_PIN_ENV) == "1", (
        f"the step that runs this file does not set {_DOC_PIN_ENV}=1 (its env is "
        f"{env!r}) — every `@requires_doc_pin` arm would skip silently, so the "
        "census document would be graded by NOTHING")
    # ⛔ AND THE SESSION GATE MUST BE SATISFIED, or the step errors before a single
    # arm runs: `tests/conftest.py::_p4_uri_required` refuses a URI-less session
    # unless `TORTOISE_DB_URI` or `TORTOISE_TEST_CARVE_OUT` is set, and this job
    # exports no `TORTOISE_DB_URI` (its stores reach the harness through
    # `--graph-uri`/`--record-dsn`). Measured at this head: with the doc-pin env set
    # and this flag absent the file reports `90 errors, 0 skipped` — every case,
    # including this pin. So both halves of "the step RUNS" are asserted, and a
    # future edit that drops either one reds HERE rather than in a job nobody
    # watches.
    assert env.get("TORTOISE_DB_URI") or env.get("TORTOISE_TEST_CARVE_OUT") == "1", (
        "the step that runs this file satisfies neither half of the session URI gate "
        f"(`TORTOISE_DB_URI` or `TORTOISE_TEST_CARVE_OUT=1`; its env is {env!r}), so "
        "pytest errors in session setup and no census arm runs at all")
    # ⛔ AND THE TRIGGER, not only the step. Everything above asserts that the step
    # which RUNS this file is intact — but that step is reached only when the
    # workflow's `paths:` filter fires, and this split is what rewrote that filter
    # (`CYPHER-INVENTORY.md` -> `.src.md`). Deleting the source's entry left the whole
    # suite GREEN (measured: `97 passed / 15 skipped` with the line removed), and the
    # failure is silent in the other direction too: a source-only pin edit would run
    # NO job at all, so every gated arm above would simply never be asked and
    # `TORTOISE_CYPHER_DOC_PIN` would have no producer for that diff — the same
    # inert-enforcer shape one level out from the `env:` entry this pin already grades.
    workflow = yaml.safe_load(WORKFLOW_PATH.read_text())
    triggers = workflow.get("on", workflow.get(True)) or {}
    paths = (triggers.get("pull_request") or {}).get("paths") or []
    for required in (
        "tortoise/**",
        "tools/cypher_inventory.py",
        "tools/cypher_diff_harness.py",
        "docs/architecture/CYPHER-INVENTORY.src.md",
        "tests/test_13098_cypher_inventory.py",
    ):
        assert required in paths, (
            f"the `cypher-diff` trigger does not fire on {required!r} (its paths are "
            f"{paths!r}) — that diff would run NO census job, so the gated arms this "
            "pin protects are never asked, which is identical to their being absent")
    # …and the arms it produces for are still here. A structural count, not a
    # reading of the file's content: the decorator is applied at 8 arms + 1
    # parametrized one (one case per `_GRADED_LOOKUPS` row) — 8 since #13098 split the
    # table-shape arm, whose rendered half now renders a document — and an arm leaving
    # this module is a diff a reviewer sees; what is invisible is the ENV disappearing,
    # which is above.
    #
    # ⛔ COUNTED AS DECORATORS, never as the raw token: `str.count("@requires_doc_pin")`
    # is 18 at this head — 9 decorator lines PLUS 9 prose/format mentions: FIVE in
    # four docstrings (one of them names it twice), TWO in block comments (this one
    # included), ONE in an f-string and ONE in an assertion literal. ⛔ Re-measure
    # rather than trusting these numbers: `#13098`'s own review rounds added mentions
    # faster than the sentence describing them was re-read. Measured, not assumed: under the previous `>= 8` form, deleting SEVEN
    # of the eight gated arms left the count at `1 decorator + 7 prose = 8` and this
    # row stayed GREEN, so the arm it claims to protect ("the arms this pin exists for
    # are gone") did not fire until seven eighths of them were gone. The AST cannot
    # see prose; `== 9` rather than `>= 9` means a TENTH gated arm is a red a reviewer
    # reads instead of slack that a silently-deleted arm can absorb.
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    decorated = [
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
        and any(
            isinstance(dec.func if isinstance(dec, ast.Call) else dec, ast.Name)
            and (dec.func if isinstance(dec, ast.Call) else dec).id == "requires_doc_pin"
            for dec in node.decorator_list
        )
    ]
    assert len(decorated) == 9, (
        "expected EXACTLY 9 `@requires_doc_pin` arms (8 single + 1 parametrized); got "
        f"{len(decorated)}: {decorated} — the arms this pin exists for are gone; "
        "delete this pin with them, or restore them")
    # AND THE UNGATED HALF. The count above sees only DECORATED arms; the arms that
    # carry #13098's own split invariants are deliberately UNGATED (they cost no tree
    # walk and must ride the required gate), so deleting one would leave no red
    # anywhere — the invisible-deletion class this pin exists for, one set over.
    # Pinned by NAME, because each name states the invariant it protects: the document
    # is untracked, the appendix cannot be pasted back into the source, the render
    # target cannot be the source or any other tracked path, a rendered document
    # cannot contradict its own pins, a run that cannot read/probe/write answers 2
    # rather than the DRIFT code 1, and the row guard matches the GENERATOR's shape
    # rather than any table whose first cell is a `file:line`.
    defined = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    split_arms = {
        "test_the_rendered_document_is_not_tracked",
        "test_the_renderer_refuses_a_source_that_carries_the_appendix",
        "test_the_renderer_refuses_to_write_over_the_source",
        "test_the_renderer_refuses_to_write_over_a_tracked_path",
        # ⛔ THE SIBLING THE TRACKED-PATH PROBE IS BLIND TO (#14625 review, P2):
        # `.git/config` is untracked by construction, so the probe above passed it
        # and `--render` exited 0 having overwritten git metadata it cannot restore.
        "test_the_renderer_refuses_to_write_over_git_metadata",
        # ⛔ AND THE HALF THAT PROBE CANNOT SEE (#14625 review, P2): in a LINKED WORKTREE
        # `.git` is a regular FILE outside both dirs `rev-parse` reports, so the
        # probe-only guard kept the write — measured at `037d0c68`, `--render .git`
        # exited 0, replaced the link, and every later `git` call in that worktree
        # answered 128. Deleting the `.git`-component half reds only this arm; deleting
        # the probe half reds only the `--separate-git-dir` sibling BELOW (the
        # `.git/config` sibling above is caught by the component half alone).
        "test_the_renderer_refuses_a_linked_worktrees_dot_git_FILE",
        # ⛔ AND THE PROBE HALF'S OWN ARM (#14625 review, P2): a `--separate-git-dir`
        # checkout's metadata carries no `.git` component and sits OUTSIDE the work tree,
        # so the component half cannot see it — with the probe removed, this is the only
        # row that reds, which is what keeps that half from being inert.
        "test_the_renderer_refuses_a_separate_git_dir_OUTSIDE_the_work_tree",
        # ⛔ AND THE TWO ARMS THAT KEEP THE PROBE FROM BEING PROBE-ONLY (#14625 review,
        # P1): an UNANSWERABLE probe must refuse (it used to no-op, and a
        # `--separate-git-dir` config was overwritten), and an honest "not a
        # repository" must still permit a plain directory — otherwise the fix trades a
        # fail-open for a wall on the common `--render /tmp/x.md` case. Deleting the
        # else-branch reds the first; refusing every non-zero probe reds the second.
        "test_an_unanswerable_git_metadata_probe_is_REFUSED_not_read_as_harmless",
        "test_a_plain_directory_destination_is_NOT_refused_by_the_metadata_guard",
        # ⛔ AND THE THREE ARMS THAT CLOSE THE ROOT CAUSE BOTH GUARDS ABOVE SHARE
        # (#14625 review, P1, round 5): every probe ran in the INHERITED git
        # environment and read a non-positive answer as permission. An exported
        # `GIT_DIR` retargeted the metadata probe (intact config overwritten, rc 0) and
        # `GIT_INDEX_FILE` retargeted the tracked-path probe (tracked doc overwritten,
        # rc 0); a DAMAGED metadata directory needed no variable at all. Deleting the
        # `env=_git_env()` scrub reds the first two; deleting the structural term in
        # `plainly_outside` reds the third; and the fourth pins the scrub list to the
        # one `tools/lane_stash.py` already carries, so the two cannot drift apart.
        "test_the_metadata_guard_is_not_defeated_by_an_inherited_GIT_DIR",
        "test_the_tracked_path_guard_is_not_defeated_by_an_inherited_GIT_INDEX_FILE",
        "test_a_damaged_git_directory_is_refused_without_any_help_from_git",
        "test_the_retargeting_env_list_is_the_one_lane_stash_already_scrubs",
        "test_the_census_enumerates_ROOTS_repository_not_the_one_GIT_DIR_names",
        # ⛔ AND THE TWO A ROUND-5 REVIEWER FALSIFIED, both measured here before they
        # were fixed: the structural term's first version REQUIRED ``objects/`` (a bare
        # repo with objects/ removed was still writable at rc 0, 66 -> 145,745 bytes),
        # and the tracked-path probe answered only for destinations inside `ROOT` (a
        # PEER checkout's tracked doc was overwritten at rc 0, 27 -> 145,745 bytes).
        # Deleting `_looks_like_git_metadata`'s second marker reds the first; reverting
        # `_tracked_destination_refusal` to the `rel is not None` gate reds the second.
        "test_a_git_directory_that_lost_objects_is_STILL_refused",
        "test_a_TRACKED_destination_elsewhere_is_refused_in_ITS_OWN_repository",
        # ⛔ AND THE LAST PATH-BLIND RESIDUAL (#14625 review, P3): a HARDLINK is one
        # inode under two names, so it defeats every path-based guard at once — no
        # `.git` component, untracked, in no repository — and the write lands through
        # the link (measured at `059a0382`: rc 0, a 92-byte config became 391,249
        # bytes). Deleting the `st_nlink > 1` branch reds the first arm; phrasing the
        # guard as a fourth metadata predicate instead reds the second, which is
        # deliberately a PLAIN file so that only the link count can refuse it.
        "test_a_render_through_a_HARDLINK_to_git_metadata_is_refused",
        "test_a_second_name_for_a_PLAIN_destination_is_refused_too",
        # ⛔ AND THE COMPONENT TEST'S OWN CASE-INSENSITIVITY, which a round-3 reviewer
        # found ungraded: `part.lower() == ".git"` is what stops `.GIT/config` on a
        # case-insensitive filesystem, and reverting it to `part` reds nothing else.
        "test_an_UPPERCASE_dot_GIT_component_is_refused_too",
        # ⛔ AND THE GRADER'S OWN FALSE PASS (#14625 review, round 3, P3): a `sites` pin
        # declared twice printed "25 pinned counts match" at rc 0 because the dict
        # comprehension kept the last value. Deleting the duplicate check reds this arm.
        "test_check_REFUSES_a_duplicated_pin_instead_of_letting_the_last_win",
        # ⛔ AND THE BOUND THE REFUSAL COMMENT ALREADY CLAIMED (#14625 review, P3):
        # "a timeout — REFUSES" had no `timeout=` behind it, so a hung git hung
        # `--render` (measured at `9e477cdb`: external `timeout 40` -> 124, no refusal,
        # no write). Deleting the `timeout=` kwarg reds this arm; deleting the
        # `TimeoutExpired` arm makes it error rather than refuse.
        "test_a_metadata_probe_that_never_answers_is_bounded_and_REFUSED",
        # ⛔ AND THE BOUNDS THAT ARM ALONE DOES NOT COVER (#14625 review, P3): bounding
        # the metadata probe left the TRACKED-path probe and the census's own
        # `git ls-files` unbounded, so a hung git still hung `--render` (measured:
        # external `timeout 90` -> 124) and an uncaught `TimeoutExpired` would exit 1,
        # the DRIFT code. ⛔ THIS ARM GRADES THE REFUSAL PATH ONLY — and only ONE
        # of the two census handlers: dropping `TimeoutExpired` from the ENUMERATION
        # guard (`main()`, the first `surface_files` call) reds it; the `report()`
        # guard is reached only after enumeration succeeds, and its fake hangs the
        # FIRST call, so dropping the term there leaves this arm GREEN (measured in
        # round 9 — no fake in this file raises `TimeoutExpired` from `rg_totals`).
        # It does NOT grade that a
        # `timeout=` was PASSED: its fake raises unconditionally, so dropping the kwarg
        # left it GREEN (measured at this head, twice) — which is why the arm below
        # exists, and why the sentence that used to stand here ("Deleting `timeout=`
        # from `surface_files` or from the tracked probe reds this arm") was FALSE and
        # carried a later review round to a wrong CLEAN verdict.
        "test_a_git_that_never_answers_makes_could_not_run_not_drift",
        # ⛔ AND THE CAUSE THE ARM ABOVE CANNOT SEE (#14625 review, P3, the finding two
        # rounds left OPEN): every `subprocess.run` in the census must pass the module's
        # own bound, read from the module's AST rather than from a consequence, because
        # a fake that always raises is green whether or not a `timeout=` exists.
        "test_EVERY_git_probe_carries_the_modules_own_timeout_bound",
        "test_the_renderer_refuses_the_all_surface_combination",
        # ⛔ THE TWO ROUND-4 RESIDUALS (#14625): a combination that silently dropped
        # the write, and a directory destination refused with a false cause. Both are
        # message/precedence defects, so nothing else in the tree asserts them.
        "test_check_and_render_in_one_command_are_REFUSED_so_the_write_cannot_vanish",
        "test_a_directory_destination_is_refused_AS_a_directory",
        "test_the_renderer_reports_a_probe_failure_as_could_not_run",
        # ⛔ AND THE OTHER HALF OF THAT PROBE (#14625 review, P2, the finding this round
        # was dispatched for): an absent `git` was graded, a `git` that RUNS and CANNOT
        # ANSWER was not — the guard read every non-zero exit as "untracked", so a
        # corrupt/unreadable peer index turned a refusal into a write at rc 0, in the one
        # guard whose damage git CAN restore while its metadata sibling already failed
        # closed. The first arm is the mutant's target (`return None` for any non-zero);
        # the second pins the STRUCTURAL term that keeps a git-disowned checkout (HEAD
        # removed, index intact, stderr says "not a git repository") from being read as a
        # plain directory; the third is the counterweight, because a fix that refuses
        # every non-zero probe passes the first two and walls off `--render /tmp/x.md`.
        "test_a_tracking_probe_that_cannot_answer_is_REFUSED_not_read_as_untracked",
        "test_a_damaged_git_directory_is_NOT_a_permit_for_the_TRACKING_probe",
        "test_a_tracking_probe_answers_about_the_INDEX_so_HEAD_is_asked_before_a_permit",
        "test_a_DANGLING_git_entry_is_NOT_a_permit_for_the_tracking_probe",
        # ⛔ AND THE SAME DAMAGE ONE NESTING LEVEL DOWN (#14741 review, P2, measured):
        # the arm above is answered by git (`not a git repository`, 128) because the
        # dangling entry sits on the repository being asked. With it one level UP, git
        # skips the entry and ANSWERS as the enclosing repository — rc 1, a permit — so
        # nothing in the tree refuses and `--render` overwrote the nested repository's
        # committed bytes at rc 0. Every in-ROOT arm stays green with the `spec is None`
        # branch deleted, which is why this one has to exist.
        "test_a_DANGLING_git_entry_on_a_BOUNDARY_is_asked_about_SOMEBODY_ELSE",
        # ⛔ AND THE SAME DAMAGE **AT ROOT ITSELF** (#14741 review, cycle 3, P2,
        # measured): ROOT was the ONE provider that never passed an askability test —
        # `add(ROOT, rel)` was unconditional and the walk stopped at ROOT, so with
        # `ROOT/.git` dangling inside an enclosing repository the first probe skipped
        # the entry and answered as the repository ABOVE (rc 1, a permit), `probe_dir`
        # was deduped away, and `--render` replaced ROOT's committed bytes at rc 0.
        # The arm above cannot see it: with no enclosing repository git answers `128 +
        # not a git repository` and a DIFFERENT mechanism (the structural half of
        # `_plainly_outside_any_repository`) refuses. Only nested does this arm grade
        # ROOT's inclusion in the walk.
        "test_a_DANGLING_git_entry_ON_ROOT_is_asked_about_SOMEBODY_ELSE",
        # ⛔ AND THE SAME HOLE WHERE `.git` IS RESOLVABLE AND STILL DISOWNED (#14741
        # review, cycle 2, P1, measured): `lexists`/`exists` is a test of the NAME, and
        # three of the four damage shapes (HEAD removed, objects/ removed, a symlink to
        # an existing non-gitdir) pass it while git walks up and answers from the
        # repository ABOVE — rc 0, tracked content replaced. Askability is therefore
        # decided by `rev-parse --show-toplevel` naming the boundary, not by enumerating
        # shapes; this arm is the `HEAD`-removed row.
        "test_a_BOUNDARY_git_DISOWNS_is_asked_about_SOMEBODY_ELSE",
        "test_a_repository_BETWEEN_ROOT_and_the_destination_cannot_permit_what_it_tracks",
        "test_a_NESTED_repository_under_ROOT_cannot_permit_what_ROOT_tracks",
        # ⛔ AND THE DESTINATION IS A PATH, NOT A PATHSPEC (#14625 review, round 8, P3):
        # handing it to `git ls-files`/`git ls-tree` bare made an UNTRACKED destination
        # shaped like a pattern refuse whenever a tracked file matched it (measured:
        # `--render 'docs/*.md'` answered 2 over a clean write path), and the question
        # both probes mean to ask is "is THIS path tracked". Nothing else in the tree
        # asserts the literal form, so deleting `_literal` from either argv reds this
        # arm alone.
        "test_a_PATTERN_shaped_destination_is_asked_about_LITERALLY",
        "test_the_tracking_probe_still_PERMITS_both_honest_answers",
        "test_the_renderer_reports_a_write_failure_as_could_not_run",
        # ⛔ THE OTHER THREE "COULD NOT RUN" SIBLINGS. The set named only the probe
        # and the render-WRITE arm while its own comment claimed "a run that cannot
        # read/probe/write answers 2", so deleting any of these three left BOTH
        # structural pins GREEN — measured by removing each `def` block and re-running
        # the pin's own AST logic. The stdout arm is the only thing in the tree that
        # asserts `emit`'s 2-not-1 contract, so it is named here for the same reason.
        "test_the_renderer_reports_an_unreadable_source_as_could_not_run",
        "test_check_reports_an_unreadable_document_as_could_not_run",
        "test_a_stdout_that_cannot_be_written_is_could_not_run_never_drift",
        # ⛔ AND THE DETACH THAT MAKES THAT 2 SURVIVE TEARDOWN (#13098 round 11, P2):
        # every double the arm above uses has no `fileno()`, so `_detach_stdout()` was
        # a suppressed no-op under test and BOTH call sites were deletable with the
        # suite green — measured, `>/dev/full` then exits 120 instead of 2.
        "test_a_failed_stdout_write_is_DETACHED_so_the_shutdown_flush_cannot_return_120",
        "test_a_hand_authored_prose_row_is_not_read_as_a_census_row",
        # ⛔ THE NON-UTF-8 FIVE (#13098 round 7, P2). This set is the pin's answer to
        # "an arm left the module and nothing noticed"; the five behaviours below were
        # live with NO arm at all, so this set could not name them because they did not
        # exist. Each is the only executable assertion for one decode/encode tolerance
        # and for `--render`'s no-path default — the command §7 tells every lane to run.
        "test_a_non_utf8_tracked_filename_is_enumerated_not_a_crash",
        "test_the_renderer_tolerates_a_non_utf8_tracking_probe",
        "test_the_renderer_writes_a_surrogate_escaped_path",
        "test_a_strict_stdout_cannot_turn_a_success_into_drift",
        "test_the_default_render_target_is_the_gitignored_document",
        # ⛔ TWO ARMS THAT WERE THE SOLE COVERAGE OF THEIR GUARD AND WERE NOT NAMED
        # (#13098 round 4, P2). Each is the ONLY arm that reaches the branch it grades:
        # `main()`'s enumeration wrap, `report()`'s wrap, and the render target's
        # `Path.resolve()` guard (`RuntimeError` on ELOOP, not an `OSError`).
        # Measured by deleting each `def` block: BOTH structural pins stayed GREEN.
        # These are undecorated, so the `len(decorated) == 9` pin above cannot see them
        # — this set is their only pin, which is why its comment promises names.
        "test_an_enumeration_failure_is_could_not_run_never_drift",
        "test_an_unresolvable_render_target_is_could_not_run",
        # ⛔ AND THE MESSAGE-ONLY PAIR: with either `exists()` guard deleted the twin
        # `OSError` guard preserves the exit code, so nothing reds unless an arm reads
        # the stderr text that names the missing path.
        "test_a_missing_source_or_document_answers_could_not_run_AND_SAYS_WHY",
        # ⛔ AND `--json`'s TWO PROPERTIES: one enumeration of `rg_totals()` (the eager
        # second walk this change moved inside the guard) and a payload written through
        # `emit()`. Reverting either left the suite green (#13098 round 5, P2).
        "test_the_json_verb_enumerates_rg_totals_once_and_emits_through_the_writer",
        # ⛔ THE UNGATED HALF OF THE TABLE-SHAPE PAIR (#14625 review, P2). Its gated
        # twin below is counted by `len(decorated) == 9`; this one carries the arm the
        # REQUIRED `docs` check actually grades (`CYPHER-INVENTORY.src.md` is the
        # tracked file) and was the ONLY one of this change's 25 new arms neither pin
        # named — measured: deleting its `def` block left the whole file green at
        # `99 passed, 15 skipped`.
        "test_the_source_tables_are_not_broken_across_physical_lines",
        # ⛔ AND THE READER-FACING HALF OF THE SAME SPLIT (#14625 review, P2): the
        # tracked file ended on Appendix A's heading with the explanation inside an
        # HTML comment, which no forge renders, so the served file promised rows it
        # does not carry. Deleting this arm leaves that state unpinned and silent.
        "test_the_source_does_not_end_on_an_appendix_heading_with_nothing_visible",
        # ⛔ AND THE CLASS-LEVEL PIN ON THE ONE-VERB-PER-COMMAND REFUSAL (#14625
        # review, P2, twice): the guard was rewritten from one pair to a four-verb
        # enumeration, and an enumeration is only a class while nothing is added to
        # it — so the parser's flag SET is pinned, each verb's argparse dest is
        # pinned to the name `main()` derives, and every pair is swept. Without this
        # arm a fifth output verb would silently drop its neighbour with every
        # hand-written pair list in this file still green.
        "test_the_output_verb_refusal_is_pinned_over_the_PARSER_not_over_a_hand_list",
        # ⛔ AND THE BRANCH, NOT THE DEPTH (#14625 review, round 11, P2): the boundary
        # walk was built inside `if rel is not None:`, so a destination OUTSIDE ROOT got
        # one provider and `--render` overwrote an outer repository's TRACKED file at
        # rc 0. Every in-ROOT arm stays green with the walk deleted from that branch, so
        # this is the only arm that pins it.
        "test_a_repository_ABOVE_an_OUT_of_ROOT_destination_cannot_permit_what_it_tracks",
        # ⛔ AND THE BOUNDARY WHOSE `.git` IS A FILE (#14625 review, round 12, P2): the
        # two arms above build `.git` DIRECTORIES, so `lexists` -> `is_dir()` in
        # `_destination_probes` deleted the linked-worktree boundary and left the whole
        # suite green. This is the only arm that pins the FILE form.
        "test_a_LINKED_WORKTREE_boundary_cannot_permit_what_it_tracks",
        # ⛔ AND THE PROVIDER ABOVE ROOT (#14625 review, round 12, P2): the walk stopped
        # at ROOT, so a repository ABOVE it was never asked and the same fail-open
        # exit 0. This is the only arm that pins the walk past ROOT.
        "test_a_repository_ABOVE_ROOT_cannot_permit_what_it_tracks",
        # ⛔ AND THE METADATA-IN-PLACE BOUNDARY (#14741 review, cycle 3, P2): the bare/
        # `--separate-git-dir` form has no `.git` NAME, so `_boundary_is_unaskable`
        # exempted it and a disowned bare gitdir was never asked — every probe answered
        # from the enclosing repository and `--render` replaced its indexed bytes at
        # rc 0. This is the only arm that pins the non-`.git` form.
        "test_a_DAMAGED_bare_gitdir_boundary_cannot_permit_what_it_tracks",
        # ⛔ AND ITS FLOOR (#14741 review, cycle 3): an index-less directory that merely
        # trips the metadata heuristic must still render. Without this arm the fix's own
        # over-block (rc 2 where `origin/main` answered 0) is invisible.
        "test_a_directory_that_only_LOOKS_like_git_metadata_still_RENDERS",
        # ⛔ AND THE OTHER OVER-BLOCK (#14741 review, P3, measured): a HEALTHY repository
        # whose work tree is retargeted answers `--show-toplevel` with a directory that is
        # not an ancestor — that is "a work tree elsewhere", not "the repository above",
        # and refusing it turned a legitimate render into rc 2.
        "test_a_HEALTHY_worktree_RETARGETED_elsewhere_is_NOT_refused",
        # ⛔ AND THE ANCESTOR-SHAPED ONE (#14741 review, cycle 7, P2, measured): a healthy
        # repository whose `core.worktree` names a PARENT of the boundary answers a STRICT
        # ANCESTOR at `--show-toplevel` while its gitdir is its OWN. The fast path that read
        # an ancestor as walked-up refused it with a diagnosis that is false about it, and no
        # arm graded this shape because the `elsewhere` counterweight above deliberately
        # asserts its answer is NOT an ancestor. The gitdir question decides every
        # pointer-form answer, and this is the only arm that pins the ancestor one.
        "test_a_HEALTHY_repository_retargeted_to_AN_ANCESTOR_is_NOT_refused",
        # ⛔ AND THE OTHER SHAPE THAT ANSWERS "ELSEWHERE" (#14741 review, cycle 4, P2):
        # a DAMAGED boundary whose ENCLOSING repository is retargeted by `core.worktree`
        # answers `--show-toplevel` with a directory that is neither the boundary nor an
        # ancestor of it — indistinguishable from the healthy arm above by ancestor-hood
        # alone, and read as a permit it replaced content the damaged boundary's OWN index
        # still held, at rc 0. Only the GITDIR identity separates the two, and this arm
        # constructs the `elsewhere`-answer form of it. ⛔ NOT "the only arm that pins it":
        # reverting the pointer decision to the pre-round-4 code (equality permit + ancestor
        # test) reds this arm TOGETHER WITH the coincident-work-tree arm below and the
        # healthy-ancestor counterweight — 3 arms, measured. The single-arm claim was true
        # when written and was falsified by the counterweight this same delta added.
        "test_a_DAMAGED_boundary_under_a_RETARGETED_enclosing_repo_cannot_permit_what_it_tracks",
        # ⛔ AND THE SAME DEFECT WHERE THE COINCIDENCE HIDES IT (#14741 review, cycle 5,
        # **P1**): an ENCLOSING repository retargeted to point AT this boundary makes its
        # work tree root EQUAL the boundary, so a damaged boundary's walked-up
        # `--show-toplevel` answers the boundary itself and the `== boundary` branch returned
        # askable WITHOUT asking the gitdir — `--render` exited 0 over bytes the damage left
        # in the boundary's own index. Both branches are decided by the gitdir identity, and
        # this is the only arm that pins the `== boundary` one.
        "test_a_DAMAGED_boundary_whose_ENCLOSING_worktree_COINCIDES_with_it_cannot_permit_what_it_tracks",
    }
    # ⛔ AND THE SET'S OWN SIZE — the direction `missing` structurally cannot see.
    # `missing` reds for a NAME that no longer resolves; it stays GREEN for a member
    # PRUNED from the literal, which leaves the arm that name protected silently
    # deletable — the exact class this pin exists for (measured: removing one member
    # left the file green at `100 passed, 15 skipped`). The other direction, a new
    # ungated invariant arm nobody names, is the same hole from the other side, and
    # `len(decorated) == 9` cannot see it either because these arms are ungated on
    # purpose. So the size is EXACT, for the reason `== 9` is: a red a reviewer reads
    # rather than slack a silently-removed name can absorb. Bump it WITH a new name.
    # ⛔ AND THE LINKED-WORKTREE BOUNDARY TAKES IT 56 -> 57: the FILE-form boundary was
    # the one declared shape with no arm, and the same round reported it.
    # ⛔ AND ROOT-IS-NOT-A-FENCE TAKES IT 57 -> 58: a repository ABOVE ROOT was one more
    # provider the stop silently dropped, and the same round measured it.
    # ⛔ AND THE METADATA-IN-PLACE BOUNDARY TAKES IT 58 -> 59: the bare-gitdir form had no
    # `.git` name, so the askability test skipped it and a DISOWNED bare gitdir was asked
    # about the repository above it — a permit (#14741 review, cycle 3, P2, measured).
    # ⛔ AND ROOT'S OWN ASKABILITY TAKES IT 59 -> 60: ROOT was the one provider no
    # askability test could reach (its `add` was unconditional and the walk stopped
    # there), so the same dangling-`.git` damage AT ROOT, nested in a repository,
    # overwrote ROOT's committed bytes at rc 0 (#14741 review, cycle 3, P2, measured).
    # The code path is closed; this arm is what reds if ROOT is exempted again.
    # ⛔ AND ITS OVER-BLOCK FLOOR TAKES IT 60 -> 61: refusing a heuristic hit made a plain
    # `objects/`+`refs/` directory unaskable and turned a legitimate render into rc 2
    # (#14741 review, cycle 4, P2, measured against `origin/main`).
    # ⛔ AND THE RETARGETED-WORK-TREE COUNTERWEIGHT TAKES IT 61 -> 62 (#14741 review, P3,
    # measured): a healthy repository whose work tree is RETARGETED answers
    # `--show-toplevel` with a directory that is not an ancestor, and treating that as
    # "the repository above" refused a legitimate render.
    assert len(split_arms) == 65, (
        f"expected EXACTLY 65 named split arms; got {len(split_arms)} — either a "
        "member was PRUNED from the literal (leaving the arm it named deletable "
        "with nothing red) or a new ungated invariant arm was added without being "
        f"named here: {sorted(split_arms)}")
    missing = sorted(split_arms - defined)
    assert not missing, (
        f"the #13098 split's own invariant arms are GONE: {missing} — they are "
        "ungated on purpose (so they ride the required gate) and NOTHING else "
        "asserts what they carry; restore them")
    # ⛔ AND THE DIRECTION BOTH PINS ABOVE STRUCTURALLY CANNOT SEE — a NEW ungated arm.
    # `len(split_arms) == 65` reds a name PRUNED from the literal and `missing` reds a
    # name that no longer resolves; neither can red for an arm that was never named at
    # all, because such an arm adds nothing to either set. MEASURED, which is why this
    # is a pin and not a comment: a `def test_…(): assert True` appended to this file
    # left the whole suite GREEN (100 passed, 15 skipped), so the sentence above — that
    # the size pin closes "the same hole from the other side" — was false as written.
    # The module's TEST population is therefore pinned EXACTLY, the same shape and for
    # the same reason as `len(decorated) == 9`: an arm that arrives must either be named
    # in `split_arms` (when it carries a #13098 split invariant) or bump this count
    # deliberately — a red a reviewer reads rather than slack that a silently-added arm
    # rides. Counted over `defined`, so the 9 decorated arms are inside it too.
    # 99 -> 103, in two landings that each ADDED arms rather than pruned a name: the
    # round-6 timeout bound took it to 101 (with `split_arms` 40 -> 42), and this
    # hardlink pair takes it to 103 (`test_a_render_through_a_HARDLINK_to_git_metadata_is_refused`
    # and `test_a_second_name_for_a_PLAIN_destination_is_refused_too`, also named in
    # `split_arms`, which moved 42 -> 44 with them).
    # ⛔ AND THAT SENTENCE IS THE AUTHORITY, NOT THE COMMIT MESSAGE OF THE LANDING THAT
    # MOVED THE SECOND PAIR. `865776d6ce`'s message states "`split_arms` (40 -> 42)" and
    # "(99 -> 101)", which are its PARENT's (`4ee385ec10`'s) deltas: `git show
    # 865776d6ce^:tests/test_13098_cypher_inventory.py` reads `== 42` and `== 101`, and
    # `git show 865776d6ce -- tests/test_13098_cypher_inventory.py` moves them to `== 44`
    # and `== 103`. Its stated suite count (118 passed / 15 skipped) is likewise the
    # earlier landing's; at that commit's tree the suite reads **120 passed / 15
    # skipped**, and those TWO ARMS are the whole 118 -> 120 delta — nothing else in
    # this module's arm population differs between the two trees, and the only later
    # non-comment change to it (`8a2a7d968a`'s helper body) adds no arm. A lane
    # applying the message's delta to a tree at 44/103 lands on a self-inconsistent
    # literal.
    test_functions = {n for n in defined if n.startswith("test_")}
    # ⛔ AND THE ROUND THAT CLOSED THE TRACKED PROBE'S COULD-NOT-ANSWER HOLE TAKES IT
    # 103 -> 106 (`split_arms` 44 -> 47 with them): the refusal arm, the structural-term
    # arm that keeps a git-disowned checkout out of the permit, and the over-block
    # counterweight. All three carry a #13098 split invariant and are named above.
    # ⛔ AND THE ROUND-8 COSMETIC TAKES IT 110 -> 111 (`split_arms` 51 -> 52): both
    # probes handed the DESTINATION to git as a bare argument, which git reads as a
    # PATHSPEC — so an untracked destination shaped like a pattern was refused whenever
    # a TRACKED file matched it (`--render 'docs/*.md'`, measured). `_literal` tells git
    # not to interpret it; that arm is the only thing that reds if either argv loses it.
    # ⛔ AND THE ROUND-8 P0's COMPOSITE GUARD TAKES IT 109 -> 110 (`split_arms`
    # 50 -> 51): following the DESTINATION alone inverted two rows — a nested `git
    # init` under ROOT answers "untracked" for a path ROOT tracks, and `--render`
    # overwrote it at rc 0. The guard now asks BOTH repositories; that arm is the only
    # thing that reds if the ROOT half is dropped again.
    # ⛔ AND THE ARM THAT GRADES THE `timeout=` ITSELF TAKES IT 108 -> 109
    # (`split_arms` 49 -> 50) — scoped to what was measured: with the kwarg deleted,
    # `surface_files`'s `git ls-files` and `_tracked_destination_refusal`'s probe are
    # GREEN from the raise-only arms alone. The metadata probe's arm records
    # `passed_kwargs` and DOES see its own bound, so it is not one of the blind ones.
    # ⛔ AND THE `rel is None` BRANCH TAKES IT 112 -> 113 (`split_arms` 53 -> 54): the
    # boundary walk was built only for a destination under ROOT, so an OUTSIDE-ROOT
    # destination asked one provider — the innermost repository — and an OUTER
    # repository's TRACKED file was overwritten at rc 0 (#14625 review, round 11, P2).
    # ⛔ AND A BOUNDARY WHOSE `.git` DANGLES TAKES IT 113 -> 114 (`split_arms` 54 -> 55):
    # `lexists` made such a boundary a provider, but git SKIPS the entry and answers as
    # the repository ABOVE it — so the probe returned the enclosing repository's permit
    # and the damaged repository's committed bytes were overwritten at rc 0 (#14741
    # review, P2, measured).
    # ⛔ AND THE LINKED-WORKTREE BOUNDARY TAKES IT 115 -> 116 (`split_arms` 56 -> 57):
    # the FILE-form boundary was a declared shape with no arm, and a one-token
    # `lexists` -> `is_dir()` reopened the fail-open with the suite green (#14625
    # review, round 12, P2).
    # ⛔ AND WALKING PAST ROOT TAKES IT 116 -> 117 (`split_arms` 57 -> 58): a repository
    # ABOVE ROOT was never asked, measured as a fail-open at rc 0 (#14625 review,
    # round 12, P2 — the same round that falsified the stop's own justification).
    # ⛔ AND THE METADATA-IN-PLACE BOUNDARY TAKES IT 117 -> 118 (`split_arms` 58 -> 59):
    # a bare gitdir has no `.git` name, so the exemption skipped the askability test and
    # a DISOWNED one was asked about the repository above it at rc 0 (#14741 review,
    # cycle 3, P2 — measured against the real `main()`).
    # ⛔ AND ROOT'S OWN ASKABILITY TAKES IT 118 -> 119 (`split_arms` 59 -> 60): the
    # arm that pins ROOT as a boundary the unaskability test reaches — the one provider
    # the `stop = ROOT` walk exempted by construction (#14741 review, cycle 3, P2).
    # ⛔ AND THE OVER-BLOCK COUNTERWEIGHT TAKES IT 119 -> 120 (`split_arms` 60 -> 61).
    # ⛔ AND THE RETARGETED-WORK-TREE COUNTERWEIGHT TAKES IT 120 -> 121 (`split_arms`
    # 61 -> 62): `--show-toplevel` answering a NON-ancestor is a healthy work tree that
    # is elsewhere, not "the repository above", and refusing it was an over-block on a
    # healthy repository (#14741 review, P3, measured against `origin/main`).
    # ⛔ AND THE RETARGETED-ENCLOSING-REPO ARM TAKES IT 121 -> 122 (`split_arms` 62 -> 63):
    # a DAMAGED boundary under a RETARGETED enclosing repository answers `--show-toplevel`
    # with a directory that is neither the boundary nor an ancestor of it, which the
    # ancestor test read as the healthy counterweight above and permitted — replacing
    # content the damaged boundary's OWN index still held (#14741 review, cycle 4, P2,
    # measured). Only the GITDIR identity separates the two.
    # ⛔ AND ITS COINCIDENT-WORK-TREE ARM TAKES IT 122 -> 123 (`split_arms` 63 -> 64): the
    # identical defect one branch over, where the enclosing repository's `core.worktree`
    # points AT the boundary so the walked-up `--show-toplevel` equals the boundary and the
    # `== boundary` branch returned askable without asking the gitdir at all (#14741
    # review, cycle 5, P1, measured — `--render` exited 0 over indexed bytes).
    # ⛔ AND THE ANCESTOR-SHAPED HEALTHY COUNTERWEIGHT TAKES IT 123 -> 124
    # (`split_arms` 64 -> 65): a healthy repository whose `core.worktree` names a PARENT of
    # the boundary answers a strict ANCESTOR, which the fast path read as walked-up and
    # refused with a false diagnosis. Ancestor-hood is not the damage signature
    # (#14741 review, cycle 7, P2, measured), and the gitdir question now decides every
    # pointer-form answer.
    assert len(test_functions) == 124, (
        f"expected EXACTLY 124 test functions in this module; got "
        f"{len(test_functions)} — a NEW arm was added: {sorted(test_functions)}"
        " — if it carries a #13098 split invariant, add its NAME to `split_arms`; "
        "either way bump this count, so the addition is a decision rather than slack")


def _psql_install_run() -> str:
    """The `run:` block of the step that installs the client — the artifact under test."""
    doc = yaml.safe_load(WORKFLOW_PATH.read_text())
    steps = doc["jobs"]["differential"]["steps"]
    match = [s for s in steps if "install postgresql-client" in (s.get("name") or "")]
    assert len(match) == 1, f"expected exactly one client-install step, got {len(match)}"
    return match[0]["run"]


def _run_install_step(tmp_path, psql_body: str | None, versioned_psql: str | None = None):
    """Execute that step hermetically: `sudo`/`dpkg`/`ls` are stubs, the client is the variable.

    `psql_body=None` puts NO `psql` on PATH, and PATH carries **nothing from the host**
    but the shell plumbing the step itself invokes. That hermeticity is load-bearing:
    with `PATH=f"{bin_dir}:/usr/bin:/bin"` — the previous spelling — `command -v psql`
    searched `/usr/bin`, so on any box carrying a real client the MISSING-client arm
    resolved the HOST's binary and never reached the refusal it exists to pin (measured
    on this host before the fix: `psql: /usr/bin/psql (psql (PostgreSQL) 16.15 …)`,
    exit 0, `$GITHUB_PATH`=/usr/bin — #13314 review, P1). Nothing here touches the
    network or a database — the step's own shell is the code under test.

    `versioned_psql=<script>` installs that client at `<tmp>/vendor/bin/psql` and makes
    `ls` report `<tmp>/vendor/bin` as the `/usr/lib/postgresql/*/bin` hit, so the
    step's FALLBACK arm is reachable without consulting the host either. It defaults to
    `None`, where `ls` exits 1 and nothing resolves. That arm pins the fallback
    RESOLUTION and the probe/reach-`$GITHUB_PATH` behaviour, not the `sort -V` version
    SELECTION — `sort` is stubbed to a pass-through for exactly that reason.

    ⛔ `ls` IS A STUB, NOT A HOST SYMLINK, AND THAT IS A MEASUREMENT. This host carries
    `/usr/lib/postgresql/16/bin/psql`, so a real `ls` on a hermetic PATH would let the
    step's fallback resolve a working client, the refusal would never be reached, and
    the MISSING-client arm would be host-dependent again — the very defect being fixed.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("sudo", "dpkg"):
        stub = bin_dir / name
        stub.write_text("#!/bin/sh\nexit 0\n")
        stub.chmod(0o755)
    # `ls` NEVER sees the host's `/usr/lib/postgresql`: the arms under test are "nothing
    # resolves", "the client on PATH is the one we supplied" and (via `versioned_psql`)
    # "only a versioned client outside PATH resolves".
    ls_stub = bin_dir / "ls"
    if versioned_psql is None:
        ls_stub.write_text("#!/bin/sh\nexit 1\n")
    else:
        vendor_bin = tmp_path / "vendor" / "bin"
        vendor_bin.mkdir(parents=True)
        fake = vendor_bin / "psql"
        fake.write_text(versioned_psql)
        fake.chmod(0o755)
        ls_stub.write_text(f"#!/bin/sh\necho '{vendor_bin}'\n")
    ls_stub.chmod(0o755)
    # Shell plumbing, not the subject under test: `bash` (which `subprocess` must resolve
    # THROUGH this PATH, since `env` is passed), and the utilities the step's own lines
    # invoke. Omitting them would turn this into an assertion about which coreutils a
    # runner ships instead of about the step's logic — so a host missing one is a LOUD
    # failure here, not a silently wrong verdict three assertions later.
    for name in ("bash", "dirname", "tail"):
        real = shutil.which(name)
        assert real is not None, f"this suite needs `{name}` on the host to drive the step"
        (bin_dir / name).symlink_to(real)
    # ⛔ `sort` IS STUBBED, NOT SYMLINKED. The step resolves the fallback with `sort -V`,
    # and `-V` is a GNU coreutils extension — symlinking the host's `sort` would make this
    # arm's verdict depend on the host being GNU (measured: a non-GNU `sort` reds it, and
    # it reds with a message that blames the STEP, because the pipeline's failure is
    # swallowed by the step's own `|| true`). The version SELECTION is not what this arm
    # claims to pin; one candidate line makes `sort -V | tail -1` a pass-through, so a
    # pass-through stub is the honest stand-in (#13314 review, P2). It must IGNORE argv:
    # the step passes `-V`, and `exec cat` inherits it and dies on it.
    sort_stub = bin_dir / "sort"
    sort_stub.write_text(
        "#!/bin/sh\n"
        "# pass-through: ignore argv (the step passes -V) and echo stdin unchanged\n"
        'while IFS= read -r line; do printf \'%s\\n\' "$line"; done\n'
    )
    sort_stub.chmod(0o755)
    if psql_body is not None:
        fake = bin_dir / "psql"
        fake.write_text(psql_body)
        fake.chmod(0o755)

    github_path = tmp_path / "github_path"
    github_path.write_text("")
    script = tmp_path / "step.sh"
    script.write_text(_psql_install_run())

    env = {
        **os.environ,
        # ⛔ `bin_dir` ALONE, with no `/usr/bin` suffix. That suffix was the whole defect:
        # the host's `psql` lives there and `command -v psql` searches PATH, so a
        # missing-client arm silently inherited a working client.
        "PATH": str(bin_dir),
        "GITHUB_PATH": str(github_path),
    }
    return (
        subprocess.run(["bash", str(script)], capture_output=True, text=True, env=env),
        github_path,
    )


# `postgresql-client-common`'s pg_wrapper: present, executable, and UNABLE to run —
# exactly the state the apt evidence points at (`command -v` and `-x` both pass).
BROKEN_PSQL = (
    "#!/bin/sh\n"
    'echo "Error: You must install at least one postgresql-client-<version> package" >&2\n'
    "exit 1\n"
)
WORKING_PSQL = '#!/bin/sh\necho "psql (PostgreSQL) 16.1 (Ubuntu 16.1-1)"\n'


def test_a_resolvable_but_broken_psql_fails_the_install_step(tmp_path):
    """The step's claim is that the client RUNS; a resolvable-but-broken one must red it.

    Pre-fix the probe was `echo "psql: $psql_bin ($("$psql_bin" --version))"`: the
    substitution's status is discarded (the simple command's status is `echo`'s, so
    `set -e` never fires), and the step exited **0** printing `psql: … ()`. The
    harness then reported the same exit 2 one step later, misattributed to the
    DSN/migrations — the outcome the step exists to prevent.
    """
    proc, github_path = _run_install_step(tmp_path, BROKEN_PSQL)

    assert proc.returncode == 1, (
        "a client that resolves but cannot run must FAIL the step, not pass it:\n"
        f"stdout={proc.stdout}\nstderr={proc.stderr}"
    )
    assert "but cannot run" in proc.stdout
    assert "You must install at least one postgresql-client" in proc.stdout, (
        "the refusal must quote the client's own error — that is the remedy text"
    )
    # The pre-fix signature: an empty `()` where the version should be.
    assert "()" not in proc.stdout
    # And it must NOT have repaired PATH for the later steps on a failed probe.
    assert github_path.read_text() == ""


def test_a_missing_client_fails_with_the_word_psql_in_the_remedy(tmp_path):
    """The MISSING-client arm: the refusal must still print the word `psql`.

    This is the other half of the review's finding 1, and it is the arm a static
    backtick sweep cannot reach: the sweep proves no line DOUBLE-quotes a backtick,
    while this proves what the operator actually reads on the only path that reaches
    the line. Pre-fix the message was `echo "::error::… no `psql` binary resolves …"`,
    so bash ran `psql` (absent here), printed `command not found` into the middle of
    the diagnostic, and the remedy read `no  binary resolves` — losing the one word a
    human repairing the runner needs. Measured on that spelling: stdout
    `::error::postgresql-client is installed but no  binary resolves …` plus two
    `bash: line N: psql: command not found` lines.
    """
    proc, github_path = _run_install_step(tmp_path, None)
    combined = proc.stdout + proc.stderr

    assert proc.returncode != 0, (
        f"no resolvable `psql` must red the step; stdout={proc.stdout} stderr={proc.stderr}"
    )
    assert "no `psql` binary resolves" in proc.stdout, (
        "the `::error::` message must keep its backticks LITERAL — double-quoted they "
        f"command-substitute the word away; stdout={proc.stdout}"
    )
    assert "command not found" not in combined, (
        "bash's own error leaked into the diagnostic, which is the signature of a "
        f"command-substituted `::error::` message; stdout={proc.stdout} stderr={proc.stderr}"
    )
    assert github_path.read_text() == "", (
        "nothing resolved, so nothing may be appended to $GITHUB_PATH"
    )


def test_a_working_client_still_passes_and_repairs_path(tmp_path):
    """The mirror arm: the fix must not over-block, and the repair must still happen.

    `$GITHUB_PATH` is what makes the versioned client visible to the two harness
    steps, so it is as load-bearing as the refusal — deleting it was invisible too.
    """
    proc, github_path = _run_install_step(tmp_path, WORKING_PSQL)

    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "psql (PostgreSQL) 16.1" in proc.stdout
    assert github_path.read_text().strip().endswith("bin"), (
        "the client's directory must be appended to $GITHUB_PATH for the harness steps"
    )


def test_a_versioned_client_outside_path_is_resolved_by_the_fallback(tmp_path):
    """The `/usr/lib/postgresql/*/bin` fallback arm — the reason `ls` is stubbed at all.

    Its sibling tests shadow the fallback (so no host client can satisfy them), which
    would leave this branch unpinned: deleting the `ls -d … | sort -V | tail -1`
    resolution would red nothing. Here the fallback is the ONLY client that exists, so
    the step must find it, probe it, and put its directory on `$GITHUB_PATH` — the
    trimmed-image case the step's comment describes.
    """
    proc, github_path = _run_install_step(tmp_path, None, versioned_psql=WORKING_PSQL)

    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "psql (PostgreSQL) 16.1" in proc.stdout, (
        "the fallback client must be probed, not merely found: "
        f"stdout={proc.stdout} stderr={proc.stderr}"
    )
    repaired = github_path.read_text().strip()
    assert repaired.endswith("vendor/bin"), (
        "the RESOLVED client's directory — not /usr/bin — must reach $GITHUB_PATH: "
        f"got {repaired!r}"
    )


def test_the_version_probe_is_a_statement_a_failing_step_can_observe():
    """Structural pin, independent of the exact spelling the behavioural tests exercise.

    A probe nested in `$( … )` inside `echo` cannot fail the step no matter what it
    prints, which is why this asserts POSITION: the `--version` invocation must sit
    on an `if` line (a condition `set -e` observes), and that arm must `exit 1`.
    """
    run = _psql_install_run()
    probe_lines = [ln.strip() for ln in run.splitlines()
                   if "--version" in ln and not ln.strip().startswith("#")]
    assert probe_lines, "the step must actually invoke `--version` — the probe is the point"
    for line in probe_lines:
        assert line.startswith("if "), (
            f"the probe must be a statement position (`if …`), not a discarded "
            f"command substitution: {line!r}"
        )
    first_probe = run.index(probe_lines[0])
    assert "exit 1" in run[first_probe:], "the failed-probe arm must exit non-zero"


def test_no_error_line_command_substitutes_a_backticked_word():
    """`echo "::error::… `psql` …"` executes `psql` and drops the word from the message.

    Repo-wide sweep over every workflow, not just this step: the hazard is the
    shape (a backtick inside a double-quoted `echo`), and the only path that
    reaches the line is the one where the word does not resolve — so bash's own
    "command not found" lands mid-diagnostic and the remedy text reads
    "no  binary resolves" (#13314 review P2).
    """
    offenders = []
    for wf in sorted((ROOT / ".github" / "workflows").glob("*.y*ml")):
        doc = yaml.safe_load(wf.read_text())
        for job in (doc.get("jobs") or {}).values():
            for step in job.get("steps") or []:
                run = step.get("run") or ""
                for lineno, line in enumerate(run.splitlines(), 1):
                    if "echo \"" not in line or "::error::" not in line:
                        continue
                    # A BACKSLASH-ESCAPED backtick is literal prose (`ci-timing.yml` uses
                    # that spelling throughout), so strike those before looking for a live
                    # one — otherwise this guard reds on correct code.
                    if "`" in line.replace("\\`", ""):
                        offenders.append(f"{wf.name}:{lineno}: {line.strip()}")
    assert not offenders, (
        "a double-quoted echo with a backtick COMMAND-SUBSTITUTES it; single-quote the "
        "message instead:\n" + "\n".join(offenders)
    )


def _table_shape_offenders(text: str) -> list[str]:
    """A table row is ONE physical line — a hard wrap inside one reds the `docs` gate.

    ⛔ THIS IS NOT HYPOTHETICAL (`#14038`). A lane re-cut one prose cell of §1's
    `--all-surface` row — the longest row in the document — and the editor wrapped
    it across three physical lines. `docs` is a REQUIRED context, and the pinned
    linter reported SIX findings on that single row, all of them the same defect:

    ```
    CYPHER-INVENTORY.md:69:5170 error MD055 leading_only        (Missing trailing pipe)
    CYPHER-INVENTORY.md:70:1    error MD055 no_leading_or_trailing
    CYPHER-INVENTORY.md:70:102  error MD056 Expected: 4; Actual: 1
    CYPHER-INVENTORY.md:71:1    error MD055 trailing_only
    CYPHER-INVENTORY.md:71:2377 error MD056 Expected: 4; Actual: 1
    ```

    ⚠️ `tools/cypher_inventory.py --check` stayed GREEN throughout, and it had to:
    the pins are scalars and a line break is not a statement. The appendix arm
    above does not see it either — it compares ROWS, and every row was intact. So
    the gate that READ the break was the linter, in CI, on the required check —
    after the push. This arm is the same two rules the linter applies
    (`MD055` `leading_and_trailing` and `MD056` column count, both enabled by
    `.markdownlint-cli2.jsonc`'s `default: true`), narrowed to the rows it can
    decide without the linter: a line that STARTS with `|` must also END with one
    (a line that starts with `|` is unambiguously a row), and each row of a table
    must carry the column count its own separator row declares.

    Measured non-vacuous: on the pre-fix blob (`a642d54b8678`) this fails at line
    69 with `no-trailing` AND `colcount` (4 pipes where the separator declares 5).

    ⛔ WHY ONE CHECKER AND TWO ARMS (#13098 review). After the split, the PROSE
    tables live in the TRACKED source (what `docs` lints) and the appendix lives in
    a gitignored render that `docs` never sees. One arm reading `_document_text()`
    therefore paid a FULL TREE WALK (`_document_text()` calls `census()`) inside the
    REQUIRED `python-ci-gate` to grade rows no required check can red, and it added
    ~22 s to every PR — the cost this file's own `@requires_doc_pin` block exists to
    keep out of the merge gate. So: the source half is UNGATED (cheap, and it is the
    half `docs` reads) and the rendered half is `@requires_doc_pin`.
    """
    lines = text.split("\n")

    def pipes(line: str) -> int:
        # `\|` renders a literal pipe and does not delimit a cell — the doc uses
        # that spelling inside an inline `git ls-tree … | grep` command.
        return re.sub(r"\\\|", "", line).count("|")

    offenders: list[str] = []
    i = 0
    while i < len(lines):
        if not lines[i].strip().startswith("|"):
            i += 1
            continue
        # A table is a maximal run of rows; the line after it is prose again.
        j = i
        while j < len(lines) and lines[j].strip().startswith("|"):
            if not lines[j].rstrip().endswith("|"):
                offenders.append(
                    f":{j + 1}: row starts with '|' but does not end with one "
                    f"(MD055 leading_and_trailing) — {lines[j].strip()[-70:]!r}"
                )
            j += 1
        # The separator row (`|---|---|`) declares how many cells every row has.
        sep = i + 1
        if sep < j and set(lines[sep].strip()) <= set("|-: "):
            declared = pipes(lines[sep])
            for k in range(i, j):
                if pipes(lines[k]) != declared:
                    offenders.append(
                        f":{k + 1}: {pipes(lines[k]) - 1} cells, separator declares "
                        f"{declared - 1} (MD056) — {lines[k].strip()[:70]!r}"
                    )
        i = j

    return offenders


def test_the_source_tables_are_not_broken_across_physical_lines():
    """The PROSE tables — the half a REQUIRED check actually reads.

    Ungated on purpose: this is the text `docs` lints (`CYPHER-INVENTORY.src.md` is
    the tracked file), it costs one `read_text`, and a wrapped cell here is exactly
    the `#14038` break that redded a required context.
    """
    offenders = _table_shape_offenders(_source_text())
    assert not offenders, (
        "a markdown table row in the tracked SOURCE is broken across physical "
        "lines, which reds the REQUIRED `docs` check as MD055/MD056. A row is one "
        "line — re-join it rather than re-wrapping it:\n" + "\n".join(offenders)
    )


@requires_doc_pin
def test_the_rendered_tables_are_not_broken_across_physical_lines():
    """The whole RENDERED document — prose plus Appendix A's generated rows.

    ⛔ PINNED, not ungated: `_document_text()` runs a full census, and the appendix
    it grades lives in a gitignored file that no required check ever sees — so it
    belongs where the census already runs (`cypher-diff`, which sets
    `TORTOISE_CYPHER_DOC_PIN=1`), not in the merge gate. An offender inside Appendix
    A is a `markdown_table`/`_digest` bug rather than a row to re-join, because
    every generated row is one line by construction.
    """
    offenders = _table_shape_offenders(_document_text())
    assert not offenders, (
        "a markdown table row in the RENDERED document is broken across physical "
        "lines (MD055/MD056). ⛔ Inside Appendix A this is a `markdown_table` bug, "
        "never a row to re-join — fix the generator:\n" + "\n".join(offenders)
    )


def test_the_rendered_document_is_not_tracked():
    """The split's OTHER half: `CYPHER-INVENTORY.md` must stay OUT of the index.

    ⛔ WITHOUT THIS THE CONFLICT RETURNS BY THE RESOLUTION PATH, NOT THE EDIT PATH.
    Every open PR that still holds a copy meets this change as a `CONFLICT
    (modify/delete)`, and the standard "keep our version" resolution RE-STAGES the
    file — `.gitignore` governs UNTRACKED paths, so it does not refuse a path that
    already has an index stage. Nothing else would notice: `--check` reads the
    source, the appendix arms render into `tmp_path`, and `docs` lints a re-added
    copy and finds nothing wrong with it. The path is derived from `census.DOC_OUT`
    so the assertion cannot drift from the constant `--render` writes.
    """
    rel = census.DOC_OUT.relative_to(ROOT).as_posix()
    # ⛔ `env=census._git_env()` ON BOTH PROBES (#14625 review round 2, P3). Without it the
    # arm answered about whichever index `GIT_INDEX_FILE` NAMED rather than the one in this
    # worktree — the exact retargeting class `tools/cypher_inventory.py`'s
    # `_GIT_RETARGETING_ENV` scrubs for every probe it ships, and which this file otherwise
    # honours at ten call sites. Measured false pass: with the rendered doc `git add -f`-ed,
    # `GIT_INDEX_FILE`
    # pointing at a clean pre-add index made this arm PASS over a tracked document, which is
    # the one state it exists to red. git sets that variable for hooks, and the fleet's own
    # scratch-index tools set it too, so it is not a hypothetical.
    tracked = subprocess.run(
        ["git", "ls-files", "--error-unmatch", rel],
        cwd=ROOT, capture_output=True, text=True, env=census._git_env(),
    )
    # ⛔ `== 1`, NOT `!= 0` (#14625 review, P2). `--error-unmatch`'s documented NON-MATCH
    # is exit 1; a non-zero exit ALSO covers git saying it could not read the index
    # (128), so `!= 0` was half-blind on the one path whose whole job is to notice a
    # re-staged copy — it passed just as happily for "this index is unreadable" as for
    # "this path is not in it". The stderr assertion names the answer as well, so a git
    # that fails for any other reason reds this arm instead of satisfying it.
    assert tracked.returncode == 1 and "did not match any file(s) known to git" in tracked.stderr, (
        f"{rel} is TRACKED again — or this probe could not answer (rc={tracked.returncode}); "
        "it is `--render`'s output, not a source (#13098).\n"
        f"    git rm --cached {rel}\n"
        "A modify/delete conflict resolved by keeping the incoming copy re-stages "
        "it, and no other arm in this suite reads the tracked path."
    )
    ignored = subprocess.run(
        ["git", "check-ignore", "-q", rel], cwd=ROOT, env=census._git_env(),
    )
    assert ignored.returncode == 0, (
        f"{rel} is not gitignored — `--render`'s output must never be stageable; "
        "re-add the path to `.gitignore`'s #13098 block"
    )
