"""The agent-facing surface list and the expansion gate (#3863).

These tests are the machine half of the acceptance criteria:

* AC1  — the list is generated from the declaration and is in sync with it
* AC11 — the baseline covers the declaration, and the gate fails closed
* AC13 — the ordering lint's twelve properties hold, including the twelfth: the artifact is
         verified against a fresh DERIVATION, not only against itself

They are deliberately fast and dependency-free: they execute the declaration and
compare it to the checked-in baseline. No database, no network, no subprocess
pytest run.
"""

from __future__ import annotations

import argparse
import copy
import difflib
import itertools
import pathlib
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "config" / "surface-manifest.yml"

#: The per-test budget the three long-re-grade rows below declare for themselves.
#:
#: `pyproject.toml`'s `[tool.pytest.ini_options] timeout = 300` is what an unmarked item
#: inherits, and its own comment states the invariant those markers exist to keep: "Every other
#: file's TOTAL is <=235s, so no unmarked item can reach 300s … A leg that needs a longer single
#: item must SAY so — `@pytest.mark.timeout(N)` on the test."  These rows break that premise
#: because the shrink arm re-grades the WHOLE archive: `removal_records()` re-reads and
#: re-parses every frozen file (~55 s per row — grep `sm.removal_records()`: each of the three
#: long-grade rows below calls it, the first inline as `sm.removal_records()["forward_raw"]`),
#: and those three additionally walk the manifest twice — measured on an idle box at this head:
#: 124.8 s, 115.2 s, 102.3 s.  One of
#: them was therefore 42% of the repo-wide budget, and it has already red the suite: a
#: `pytest tests/test_archive.py tests/test_surface_manifest.py` run (409 tests) failed with ONLY
#: `test_a_REMOVED_SDK_departure_still_needs_its_FREEZE_on_the_shrink_arm` red, and the
#: identical command re-run 24 minutes later gave `409 passed, 1 skipped` with that same row at
#: 124.8 s — pytest-timeout armed on it is reproducible (`-o timeout=100` reds it with
#: `Failed: Timeout (>100.0s) from pytest-timeout`, inside `archive_surface.expected_block`),
#: and the elapsed time is the only quantity in these rows that varies with box load.  So the
#: ceiling is declared rather than left to a 2.4x margin: 600 s is 4.8x the measured cost.
_LONG_GRADE_TIMEOUT = 600
RENDERED = ROOT / "docs" / "product" / "mcp-sdk-surface.md"
CANONICAL = ROOT / "docs" / "product" / "canonical-mcp-tools.md"
SURFACE_ORDER = ROOT / "config" / "surface-order.yml"
VISION = ROOT / "docs" / "product" / "vision-mcp-sdk-surface.md"

#: A well-formed `--commit` for the `cut` tests: 40 lowercase hex, the ONE shape the write
#: gate, the read gate and `tools/surface-guard.py` all grade (#11057 review P2). It need not
#: RESOLVE — the write gate grades the shape (so a human never records a value the read path
#: calls fabricated), while resolution is `check --provenance-strict`'s question, which these
#: tests stub or do not ask.
CUT_SHA = "deadbeef" * 5


def _public_sdk_methods() -> set[str]:
    from tortoise.sdk import TortoiseSDK

    return {
        name
        for name in dir(TortoiseSDK)
        if not name.startswith("_") and callable(getattr(TortoiseSDK, name))
    }


def _manifest() -> dict:
    with MANIFEST.open() as fh:
        return yaml.safe_load(fh)


def _run(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(ROOT / script), *args],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def test_baseline_exists_and_is_a_frozen_snapshot():
    doc = _manifest()
    assert doc["issue"] == 3863
    assert doc["cut_at_commit"], "the baseline must record the commit it was cut at"
    assert doc["rows"], "the baseline cannot be empty"


def test_manifest_has_no_duplicate_keys():
    """#16468 review P2: a merge resolution resurrected an older `cut_at_commit:` line,
    leaving the manifest with TWO provenance commits. `yaml.safe_load` is last-wins, so
    the check read only one of them and stayed green while a strict parser rejects the
    file and the document records two contradictory cuts."""

    class _UniqueKeyLoader(yaml.SafeLoader):
        pass

    def _construct_mapping(loader, node, deep=False):
        mapping = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in mapping:
                raise AssertionError(f"duplicate YAML key {key!r} in {MANIFEST}")
            mapping[key] = loader.construct_object(value_node, deep=deep)
        return mapping

    _UniqueKeyLoader.add_constructor(
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping
    )
    with MANIFEST.open() as fh:
        yaml.load(fh, Loader=_UniqueKeyLoader)


def test_every_registered_tool_is_in_the_baseline():
    from tortoise.tool_registry import TOOL_REGISTRY

    declared = {entry.name for entry in TOOL_REGISTRY}
    baseline = {r["name"] for r in _manifest()["rows"] if not str(r["name"]).startswith("sdk:")}
    assert declared == baseline, (
        "the registry and the frozen baseline have diverged — a new tool needs an "
        f"explicit human decision (#3863). added={sorted(declared - baseline)} "
        f"removed={sorted(baseline - declared)}"
    )


def test_every_public_sdk_method_is_in_the_baseline():
    baseline = {
        r["method"] for r in _manifest()["rows"] if str(r["name"]).startswith("sdk:")
    }
    exempt = {
        r["method"]
        for r in _manifest()["rows"]
        if str(r["name"]).startswith("sdk:") and r.get("exemption") is True
    }
    declared = _public_sdk_methods()
    assert declared == baseline - exempt | (declared & exempt), (
        "a public SDK method is an endpoint; the baseline must carry every one. "
        f"added={sorted(declared - baseline - exempt)} removed={sorted(baseline - declared)}"
    )


def test_the_guard_passes_on_the_checked_in_baseline():
    result = _run("tools/surface-guard.py")
    assert result.returncode == 0, f"the gate reds on the checked-in baseline:\n{result.stdout}\n{result.stderr}"


def test_the_order_lint_passes():
    result = _run("tools/surface_manifest.py", "check")
    assert result.returncode == 0, f"the ordering lint fails:\n{result.stdout}\n{result.stderr}"


def test_the_guard_fails_closed_when_the_baseline_is_missing(tmp_path):
    result = _run("tools/surface-guard.py", "--manifest", str(tmp_path / "nope.yml"))
    assert result.returncode == 1, "a gate that cannot read its evidence must not report success"
    assert "not found" in result.stdout


def test_the_guard_reds_when_a_tool_is_added(tmp_path):
    """The whole point: a registry entry the owner never approved is a failure.

    ⛔ The representative is read from the FROZEN manifest and must be a row the
    DECLARATION still advertises. This case stripped `tortoise_search` until
    #11609 lane P11 retired that door: stripping a RETIRED name from the manifest
    removes nothing the registry still advertises, so the guard correctly stayed
    green and the test read it as a broken gate. Deriving the name from the manifest
    keeps the case measuring the property, not one door's continued existence.
    """
    doc = _manifest()
    representative = doc["rows"][0]["name"]
    doc["rows"] = [r for r in doc["rows"] if r["name"] != representative]
    stripped = tmp_path / "stripped.yml"
    stripped.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
    result = _run("tools/surface-guard.py", "--manifest", str(stripped))
    assert result.returncode == 1, "an added tool did not red the gate"
    assert representative in result.stdout


def test_the_guard_reds_when_a_public_method_is_added(tmp_path):
    doc = _manifest()
    doc["rows"] = [r for r in doc["rows"] if r.get("method") != "close"]
    stripped = tmp_path / "stripped.yml"
    stripped.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
    result = _run("tools/surface-guard.py", "--manifest", str(stripped))
    assert result.returncode == 1, "an added public SDK method did not red the gate"
    assert "close" in result.stdout


def test_an_exemption_cannot_outlive_the_fact_it_records(tmp_path):
    """A method marked exempt that has since become reachable must be un-exempted.

    ⛔ THE REPRESENTATIVE CANNOT BE A METHOD NOTHING REACHES, and `create_point`
    became exactly that in #11609 lane P1: `tortoise_create_point` carried the
    `sdk_method: create_point` binding, so when the door retired nothing bound the
    method any more and `exemption: True` stopped being a lie. The guard was right
    to stay silent — the TEST was reading a fact that had expired. `create_entity`
    is bound by the live `tortoise_create_entity`, so the property still holds.
    """
    doc = _manifest()
    target = next(r for r in doc["rows"] if r.get("method") == "create_entity")
    assert target.get("exemption") is False, (
        "the representative must START unexempted — otherwise this case proves nothing")
    target["exemption"] = True
    modified = tmp_path / "exempt.yml"
    modified.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
    result = _run("tools/surface-guard.py", "--manifest", str(modified))
    assert result.returncode == 1
    assert "exemption" in result.stdout


def test_approval_cannot_be_claimed_without_the_canonical_doc_recording_it(tmp_path):
    """A manifest may not claim `approved` while the canonical doc says pending (#4185).

    The approval is READ from `docs/product/canonical-mcp-tools.md`. A manifest that
    hand-sets `approved` against a doc that does not approve it is exactly the old
    hand-maintained field this fix removes — it must red.
    """
    doc = _manifest()
    doc["approval_status"] = "approved"
    doc["approval_principal"] = "daniel-ospina"
    doc["approval_pr"] = "4120"
    pending_doc = tmp_path / "canonical-mcp-tools.md"
    pending_doc.write_text(
        "---\napproval_status: pending-owner-approval\n---\n\n# fixture\n",
        encoding="utf-8",
    )
    result = _run(
        "tools/surface-guard.py",
        "--manifest", _write(doc, tmp_path),
        "--approval-doc", str(pending_doc),
    )
    assert result.returncode == 1, "`approved` against a pending canonical doc must red"
    # Assert the SPECIFIC branch, not a substring a sibling also emits (#4185 review P2):
    # `assert "approval_status" in stdout` also passes from the `not backed by` branch, and
    # `"in the manifest but"` is NOT safe either — the per-field comparison loop emits the SAME
    # phrase (`\`approval_principal\` is ... in the manifest but ...`), so it still passed with
    # the stale-copy comparison disabled by `if False:`. `"stale COPY"` is emitted by the
    # stale-copy branch ALONE, so this assertion isolates it.
    assert "stale COPY" in result.stdout, (
        "the stale-copy branch did not fire — the red came from elsewhere, so this test is "
        f"not exercising what it claims:\n{result.stdout}"
    )


def test_the_green_banner_reports_the_CLAIMED_approval_and_the_documents_separately():
    """A green run must report the manifest's approval AND the document it mirrors (#4185).

    The banner used to print `approval_status=<status> is READ from <doc>`, which was wrong
    twice over: the value printed came from the manifest, and a staged
    `pending-owner-approval` approves nothing. Now that the flip has landed (#8144) the
    committed manifest CLAIMS an approval, so a green run must say so and name the document
    the claim is checked against.
    """
    result = _run("tools/surface-guard.py")
    assert result.returncode == 0, result.stdout
    assert "The manifest CLAIMS an approval (approval_status=approved)" in result.stdout, (
        f"the banner did not report the manifest's claimed approval:\n{result.stdout}"
    )
    assert "which records 'approved'" in result.stdout, (
        "the banner did not report the DOCUMENT's recorded status separately — the manifest "
        f"is not the file that recorded it:\n{result.stdout}"
    )
    assert "it matches" in result.stdout, (
        f"the banner did not say the claim was compared against the document:\n{result.stdout}"
    )


def test_unknown_approval_status_is_a_failure(tmp_path):
    doc = _manifest()
    doc["approval_status"] = "mostly-fine"
    modified = tmp_path / "odd.yml"
    modified.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
    result = _run("tools/surface-guard.py", "--manifest", str(modified))
    assert result.returncode == 1


def _baseline_tool_count() -> int:
    """The approved tool count, read from the baseline rather than hardcoded."""
    return sum(1 for r in _manifest()["rows"] if not str(r["name"]).startswith("sdk:"))


def test_the_rendered_list_agrees_with_the_manifest():
    """AC1: the document the owner reads is generated from the manifest and stays in sync."""
    assert RENDERED.exists(), "docs/product/mcp-sdk-surface.md must exist"
    doc = _manifest()
    text = RENDERED.read_text(encoding="utf-8")
    tools = [r for r in doc["rows"] if not str(r["name"]).startswith("sdk:")]
    sdk = [r for r in doc["rows"] if str(r["name"]).startswith("sdk:")]
    assert doc["cut_at_commit"][:9] in text
    assert f"**{len(tools)} MCP tools · {len(sdk)} SDK methods.**" in text
    missing = [r["name"] for r in tools if f"`{r['name']}`" not in text]
    assert not missing, f"tools in the manifest but not in the rendered list: {missing[:10]}"
    missing_sdk = [r["method"] for r in sdk if f"`TortoiseSDK.{r['method']}`" not in text]
    assert not missing_sdk, f"SDK methods missing from the rendered list: {missing_sdk[:10]}"

    # The DEPENDENCY column, and every marker the legend promises. An earlier version
    # computed `reaches` and `flags` and then never emitted them, so the owner-facing
    # document documented a column that did not exist and the five false declarations were
    # only discoverable by reading free text.
    assert "| Reaches |" in text, "the dependency column is not rendered"
    for row in tools:
        expected = row.get("sdk_method") or "handler-served"
        assert expected in text or f"~~{expected}~~" in text, (
            f"{row['name']}'s declared dependency ({expected}) never renders"
        )
    if any("WHICH DOES NOT EXIST" in (r.get("dependency") or "") for r in tools):
        assert "⚠ FALSE DECLARATION" in text, "a false declaration renders with no marker"
    if any(r.get("lifecycle") == "deprecated alias" for r in tools):
        assert "DEPRECATED" in text, "a deprecated alias renders with no marker"

    # #3883: the retired block renders, names each replacement, and the legend must not
    # still claim that nothing warns a caller — a stale generated file kept exactly that
    # now-false sentence until an independent verifier regenerated it.
    for r in doc.get("retired") or []:
        assert f"`{r['name']}`" in text, f"{r['name']} missing from the retired section"
        # The renderer ESCAPES a literal `|` in a replacement signature
        # (`scope="dirty"|"full"`), because an unescaped one ends the GFM cell and
        # silently truncates the row. Compare the escaped form the renderer writes.
        _escaped = str(r["use_instead"]).replace("|", "\\|")
        assert f"`{_escaped}`" in text, f"{r['name']}'s replacement never renders"
    assert "Nothing warns a caller today" not in text, (
        "the legend claims nothing warns a caller, but retired names now warn (#3883)"
    )
    if doc.get("retired"):
        assert "warn the caller with the" in text, "the retired legend is missing"


def test_the_owner_facing_docs_present_tense_counts_are_the_derived_ones():
    """A PRESENT-TENSE count in the consent carriers must be the number the manifest derives.

    `docs/product/canonical-mcp-tools.md` is what `read_approval` parses and what the owner reads
    to decide what to cut, and its own amendment records that the advertised count "was wrong
    three times, and each error is a different trap". It then drifted once more: it read **77
    advertised tools** at a head where `counts.tools` derives 72, pairing a post-compose retired
    count (23) with a pre-compose advertised count — arithmetically impossible on its own, and
    contradicted two screens earlier in the same file. Nothing machine-reads that prose, which is
    exactly why it survived, so this pins it.

    Only claims about the CURRENT head are pinned. Both documents legitimately record history
    ("was 81 before #4282 Phase 3.2", "99 → 94", "the vision started at 99"), and a blanket
    number match would red on those. A claim's STARTING figure is such a record and is not
    derivable here; its ENDPOINT is a statement about this head, so the endpoint is what is
    checked. Each block asserts nothing when its sentence is absent, but the canonical blocks also
    require their sentence to EXIST, so deleting the claim cannot make the guard vacuous.
    """
    live = _manifest()["counts"]["tools"]
    retired = len(_manifest()["retired"])
    canonical = CANONICAL.read_text(encoding="utf-8")
    vision = VISION.read_text(encoding="utf-8")

    # 1. "the surface is now **N advertised tools** with **M** retired-forward entries"
    now_live = [int(n) for n in re.findall(r"surface is now \*\*(\d+) advertised tools\*\*", canonical)]
    assert now_live, "the canonical doc's #4282 amendment stopped stating a live count"
    assert now_live == [live] * len(now_live), (
        f"canonical-mcp-tools.md says the surface is NOW {now_live[0]} advertised tools; "
        f"config/surface-manifest.yml derives counts.tools = {live}"
    )
    now_retired = [int(n) for n in re.findall(r"with \*\*(\d+)\*\* retired-forward entries", canonical)]
    assert now_retired, "the canonical doc's #4282 amendment stopped stating a retired count"
    assert now_retired == [retired] * len(now_retired), (
        f"canonical-mcp-tools.md says {now_retired[0]} retired-forward entries; the manifest "
        f"carries {retired}"
    )

    # 1b. The SERVED population the clause above sits on, and the table it may NOT credit.
    # The amendment had said the served figure "is what `config/surface-order.yml` totals", which
    # is false — that table counts the ADVERTISED rows only. The sentence was corrected, but a
    # correction is prose and prose drifts, so both halves are bound here: the split's arithmetic,
    # and the number the sentence says that table sums to (#13052 review F5).
    served_rows = re.findall(
        r"SERVED population of\s+\*\*(\d+)\*\* rows \((\d+) live \+ (\d+) shims\)", canonical
    )
    assert served_rows, "the canonical doc's #4282 amendment stopped stating the served population"
    for served_n, live_n, retired_n in served_rows:
        assert (int(served_n), int(live_n), int(retired_n)) == (live + retired, live, retired), (
            f"canonical-mcp-tools.md states a SERVED population of {served_n} ({live_n} live + "
            f"{retired_n} shims); the manifest derives {live + retired} ({live} live + {retired} "
            f"retired)"
        )
    per_keyword = yaml.safe_load(SURFACE_ORDER.read_text(encoding="utf-8"))["baseline_counts"]
    assert sum(per_keyword.values()) == live, (
        f"config/surface-order.yml's `baseline_counts` total {sum(per_keyword.values())} across "
        f"its ten keywords, but that table is the one the amendment now measures against "
        f"`counts.tools` = {live} — a keyword table that totals anything else makes the "
        f"comparison it states untrue"
    )
    cited = re.findall(r"its `baseline_counts`\s+sum to the \*\*[a-z ]*(\d+)\*\*", canonical)
    assert cited, (
        "canonical-mcp-tools.md no longer states what `config/surface-order.yml`'s "
        "`baseline_counts` sum to. That sentence exists to stop the served 108 being credited to "
        "that table (#13052 review F5); delete the attribution and the false claim can return "
        "unchecked, so its absence is a failure and not a vacuous pass"
    )
    assert [int(n) for n in cited] == [live] * len(cited), (
        f"canonical-mcp-tools.md says `baseline_counts` sum to {cited}; the table totals "
        f"{sum(per_keyword.values())} and the manifest derives counts.tools = {live}"
    )

    # 1c. The SAME movement is also stated as ARITHMETIC, in the parenthetical that opens "(68 −
    # 9 + 5 − 14 + 6 − 7 + 6 = 55, then the door wave's −7 … = 48, and 23 + 9 + 14 + 7 + 7 = 60)".
    # ⛔ THE RECORD GROWS BY APPENDING A MOVEMENT CLAUSE, so this pin reads a SEQUENCE of them
    # (#11609 P2 added `then the confidence-arms wave's −2 … = 46` after the door wave's). The
    # pin's own rule — "If the record grows, extend this pin in the same change rather than
    # reshaping the sentence to fit it" — is what this block does: EVERY clause is read, each
    # one's own stated result is checked against the arithmetic accumulated so far, and only
    # the LAST one is bound to the manifest, because only it claims the count at this head.
    # Binding the door wave's 48 to `live` (the pre-P2 form) is now a FALSE RED: 48 is a true
    # statement about an EARLIER head, and rewriting it to 46 would misrecord the history the
    # record exists to hold.
    # Nothing parsed that form (#13052 review at 7752959, finding 2's second half): a movement
    # stated as arithmetic is a claim with no machine behind it, and the earlier pin only read the
    # "… → …" form, so an error here stayed green. Every equation is evaluated against its own
    # stated result, and the two results that ARE claims about this head are bound to the manifest.
    # ⛔ BOTH SLICE BOUNDS ARE NAMED ASSERTIONS, NOT `str.index` (#13052 review at
    # `71afedb`, P2). The start used to be a hard-coded `"(68 − 9 + 5"`, so a purely
    # editorial `−`→`-` reformat — a spelling the evaluator below already tolerates
    # (`lhs.replace("−", "-")`) — died as `ValueError: substring not found`, with no
    # message and no pointer to the em-dash. Each bound now accepts the forms the rest of
    # the block accepts and, when neither is present, fails with a sentence naming the
    # clause that went missing rather than a traceback.
    composed = re.search(r"\(\s*68\s*[−-]\s*9\s*\+\s*5", canonical)
    assert composed, (
        "canonical-mcp-tools.md no longer opens its composed-surface parenthetical with "
        "`(68 − 9 + 5 …`. That parenthetical is the ONE place the advertised and retired "
        "movements are recorded as arithmetic, and every binding below is written against "
        "it — so a reworded sentence must update this pin in the same change"
    )
    paren_start = composed.start()
    served_caption = re.search(r"SERVED population", canonical[paren_start:])
    assert served_caption, (
        "canonical-mcp-tools.md's composed-surface parenthetical is no longer followed by "
        "the `SERVED population` clause that CLOSES it; without that bound the slice below "
        "would read to the end of the document and its equations would no longer be this "
        "parenthetical's"
    )
    arithmetic = canonical[paren_start : paren_start + served_caption.start()]
    equations = re.findall(r"(\d+(?:\s*[−+-]\s*\d+)+)\s*=\s*(\d+)", arithmetic)
    assert len(equations) >= 2, (
        f"canonical-mcp-tools.md's composed-surface parenthetical states {len(equations)} "
        f"evaluable equation(s); it must state the advertised and the retired totals"
    )
    for lhs, rhs in equations:
        computed = eval(lhs.replace("−", "-"), {"__builtins__": {}}, {})  # digits and ± only
        assert computed == int(rhs), (
            f"canonical-mcp-tools.md states `{lhs} = {rhs}`, which evaluates to {computed} — "
            f"the composed arithmetic does not add up"
        )
    # ⛔ SIGNED, because #11609 lane P7 is the first wave that ADDS advertised rows: it
    # registered the four approved target names that had no entry (#13391) and retired five
    # doors in the same change, and it states them as TWO clauses (`+4 = 44`, then `−5 = 39`)
    # so each intermediate figure is checkable. A subtraction-only reader silently stopped at
    # the previous wave's `−2 = 40` and reported a stale head — the exact "record stops before
    # the head it describes" failure its own message names. The middle prose is free-form
    # (`with no container row arriving` is FALSE for the registration clause), so it is not
    # part of the match; the sign and the two numbers are.
    movements = re.findall(
        r"then the ([A-Za-z0-9/-]+)\s+wave's\s*(−|\+)\s*(\d+)[^=]*=\s*(\d+)",
        arithmetic)
    movements = [(wave, ("-" if sign == "−" else "+") + count, stated)
                 for wave, sign, count, stated in movements]
    assert movements, (
        "canonical-mcp-tools.md's parenthetical stopped stating a wave's movement and its "
        "result; that is how the movement this container's own arithmetic records is told")
    # ⛔ ONE CLAUSE PER WAVE, IN ORDER, AND THE LAST ONE IS THE HEAD. The record has grown
    # five times now (the three container waves, then the door wave, then #11609 lane P1's
    # POINT/DIARY wave, then #11609 P2's confidence-arms wave, then #11609 P6's `rest_spec`
    # pair and its DELETE pair), and each append left the
    # previous clause stating an INTERMEDIATE figure — so binding any single clause to `live`
    # is a false RED on a correct record the next time it grows (measured: P1's `48 − 2 = 46`
    # was bound by name and went stale the moment P2 appended `−2 = 44`). The chain is
    # therefore walked in document order: every clause must follow from the one before it, and
    # the accumulation must land on `live`. A skipped or out-of-order wave reds, an append reds
    # until this reader is extended in the same change, and no clause is identified by position.
    running = int(movements[0][2])
    for wave, delta, stated in movements[1:]:
        running += int(delta)
        assert running == int(stated), (
            f"canonical-mcp-tools.md says the {wave} wave lands the surface on {stated} "
            f"advertised tools, but the parenthetical's own terms give {running} — the "
            "running record does not compose")
    assert running == live, (
        f"canonical-mcp-tools.md's LAST movement clause lands the surface on {running} "
        f"advertised tools; the manifest derives {live} — the record stops before the "
        "head it describes, or a wave's subtraction is missing from it")
    # ⛔ NEITHER SIDE IS FOUND BY POSITION (#13052 review at 0881a403, then at 7a61cde, both
    # P3). The parenthetical is a RUNNING record that has already grown twice, so an index into
    # `equations` retargets on the next append, and a first-match regex retargets on the next
    # insertion BEFORE the clause — both were measured as a false GREEN (a wrong retired total
    # passing) and a false RED (a correct doc change refused). Each side is therefore anchored
    # to the SENTENCE'S OWN FORM: the advertised side is the equation followed by
    # `then the door wave's`, and the retired side is the equation that CLOSES the parenthetical
    # before `) over a …`. A change to either form reds here, by design.
    advertised_eq = re.search(
        r"\((\d+(?:\s*[−+-]\s*\d+)+)\s*=\s*(\d+),\s*then the door wave's", arithmetic)
    assert advertised_eq, (
        "canonical-mcp-tools.md's parenthetical no longer states the advertised side as an "
        "equation immediately followed by `then the door wave's` — the binding below is "
        "written against that form, so a reworded sentence must update it in the same change"
    )
    retired_eq = re.search(r"and\s+((?:\d+\s*\+\s*)+\d+)\s*=\s*(\d+)\)\s*over a\s*$", arithmetic)
    assert retired_eq, (
        "canonical-mcp-tools.md's composed-surface parenthetical no longer ENDS with "
        "`and <plus-chain> = <total>) over a …`, which is the form this pin binds the "
        "retired-forward total to. ⛔ THE FORM IS DECLARED, not inferred: a clause in a "
        "RUNNING record cannot be identified by position (a last match retargets on an "
        "append, a first match on an insertion before it — both measured, #13052 review at "
        "0881a403 and at 7a61cde), so the sentence's own closing form is the anchor. WHAT "
        "THAT BUYS, MEASURED — an append whose closing plus-chain totals something OTHER "
        "than the retired count reds at the total comparison below, an append that totals "
        "the retired count is accepted (the binding moves to it, and the total, which is "
        "the only claim this fragment makes, stays true), and a MINUS-form append cannot "
        "match a plus-chain at all, so it reds here. If the record grows, extend this pin "
        "in the same change rather than reshaping the sentence to fit it"
    )
    # The delta is SIGNED (see the parse above): #11609 lane P7 is the first wave that ADDS
    # advertised rows, so the join is an addition of the clause's own sign, not a subtraction.
    assert int(advertised_eq.group(2)) + int(movements[0][1]) == int(movements[0][2]), (
        f"canonical-mcp-tools.md's first movement clause starts from "
        f"{advertised_eq.group(2)} and applies {movements[0][1]}, but states "
        f"{movements[0][2]} — the running record does not join the advertised total")
    # Every wave's term, SIGNED, applied to the advertised equation's result must land on
    # `live` — the same accumulation as the walk above, stated as one equation so a wave that
    # is in the chain but NOT applied advertises itself here rather than only in the loop.
    # (`+` rather than `-` because P7's registration clause is an ADDITION; see the parse.)
    assert int(advertised_eq.group(2)) + sum(
        int(delta) for _wave, delta, _stated in movements) == live, (
        f"canonical-mcp-tools.md's own terms stop composing: {advertised_eq.group(2)} "
        f"+ {sum(int(d) for _w, d, _t in movements)} = "
        f"{int(advertised_eq.group(2)) + sum(int(d) for _w, d, _t in movements)}, not {live}"
    )
    assert int(retired_eq.group(2)) == retired, (
        f"canonical-mcp-tools.md's retired-forward arithmetic (`{retired_eq.group(1)}`) states "
        f"{retired_eq.group(2)}; the manifest carries {retired}"
    )

    # 1d. The SAME count, stated a SECOND time in present tense a few paragraphs earlier —
    # "The population is **60** now … and it is still 60 of 60 verified" (#13052 review at
    # 2c3c9acc, P3). Nothing read it: mutating all three numbers to 61 stayed green while every
    # other pin still agreed with itself, which is this wave's own defect class — a present-tense
    # claim with no machine behind it.
    # ⛔ ONE PATTERN, TWO PASSES (#13052 review at ff2602f24, 07ba02cd, 32c041df — P3, P3, P2/P3).
    # Every round of this pin was defeated by one spelling it did not read, and twice the two
    # matchers DRIFTED apart: the number pass tolerated `population is now **N**` while the triple
    # pass did not, and both demanded a fence the declared limit never mentioned — so the reach the
    # comment claimed was wider than the reach the code had. The pattern is therefore compiled ONCE
    # and BOTH passes read it, which is the only version of this pin that cannot reintroduce the
    # drift — so the pin now reads ONE NORMALIZED VIEW, not a regex race between spellings.
    # ⛔ NORMALIZE FIRST, MATCH SECOND (#13052 review at 3ebd3cb, then 2e1bfc93, P3 each time):
    # six rounds were each defeated by an emphasis/wrapping/case spelling the pattern did not
    # carry (`*N*`, `_N_`, `__N__`, `***N***`, `**N** of **N**`, a triple wrapped onto the next
    # line, `Verified` capitalised). Those are not separate forms to enumerate — they are markup,
    # so every paragraph is FLATTENED before anything is read: emphasis/backtick characters are
    # stripped and all whitespace (including hard wraps) collapsed to single spaces. That single
    # step subsumes every spelling above, so this pin can no longer trail the next one.
    # WHAT THE PIN READS, EXACTLY: within a paragraph, EVERY statement of the form
    # `<subject> population is [any single word] <number>` is checked against the count its
    # SUBJECT names — `retired`/unqualified -> the retired rows (what this pin is here for),
    # `served` -> live + retired, `advertised`/`live`/`live surface` -> counts.tools, `sdk` ->
    # counts.sdk_public_methods — and every `N of N verified` in the CLAUSE that contains that
    # number must agree with it. Two boundaries are written as classes, not as spellings (#13052
    # review at 4d9c8c70 and 71afedb3, P3 each): the CLAUSE is cut at any sentence terminator
    # FOLLOWED BY closing quotes/brackets if present (`"measurement."` and `measurement.)` end a
    # sentence just as `measurement.` does), and the SUBJECT is read and COMPARED, not merely
    # skipped — a skipped statement is an unchecked number, which is a false PASS on a figure this
    # same test derives two blocks above.
    # OUT OF REACH, by construction and disclosed here (#13052 review at 71afedb3, 8b7481e2 and
    # cc273bc3): a paraphrase that never says `population is`; a figure stated only in a FOLLOWING
    # sentence; a reworded sentence whose new wording drops the number from that clause; a statement
    # with TWO OR MORE words between `is` and the number (`The population is currently at 61.` —
    # the quantifier below tolerates exactly one, so that sentence is skipped WHOLE, which is the
    # unchecked-number class this block exists to name); and a statement about a DIFFERENT
    # population whose subject word is not one of `served`/`advertised`/`live`/`live surface`/`sdk`/
    # `retired` — that one is read as the RETIRED count, so a correct figure for it reds and a wrong
    # one can pass. The durable closure for any of those is to stop restating the count in free
    # prose — not to widen this matcher again; a reworded statement must update this pin in the same
    # change.
    clause_break = re.compile(r"[.!?;:][\"')\]]*\s|\s\u2014\s")
    #: subject word -> the count the manifest derives for THAT population. ⛔ LONGEST FORM FIRST and
    #: both spellings listed: `"the live surface".endswith("live")` is FALSE (the window ends in
    #: `surface`), so the two-word form needs its own entry — measured, without it a correct
    #: `The live surface population is 48.` REDS as a retired claim and a wrong `… is 60.` PASSES
    #: (#13052 review at 8b7481e2, P2). A claim in this comment that `endswith` subsumes the
    #: two-word form is exactly the kind of unmeasured sentence this whole pin exists to stop.
    population_subjects = (
        ("live surface", "live surface", live),
        ("served", "served", live + retired),
        ("advertised", "advertised", live),
        ("live", "live", live),
        ("sdk", "sdk", _manifest()["counts"]["sdk_public_methods"]),
    )
    stated_now = []
    for paragraph in canonical.split("\n\n"):
        flat = re.sub(r"\s+", " ", re.sub(r"[*`_]", "", paragraph))
        breaks = [m.end() for m in clause_break.finditer(flat)]
        for statement in re.finditer(r"population is (?:\w+ )?(\d+)", flat, re.I):
            stated = int(statement.group(1))
            subject = flat[max(0, statement.start() - 40): statement.start()].lower().rstrip()
            named = next(((suffix, word, value) for suffix, word, value in population_subjects
                          if subject.endswith(suffix)), None)
            if named is None:
                expected, word = retired, "retired"
                stated_now.append(stated)
            else:
                _suffix, word, expected = named
            assert stated == expected, (
                f"canonical-mcp-tools.md says the {word} population is {stated}; the manifest "
                f"derives {expected} for it ({retired} retired rows, {live} advertised tools)"
            )
            head = max([b for b in breaks if b <= statement.start()], default=0)
            tail = min([b for b in breaks if b >= statement.end()], default=len(flat))
            for of_verified, verified in re.findall(r"(\d+) of (\d+) verified", flat[head:tail], re.I):
                assert (int(of_verified), int(verified)) == (stated, stated), (
                    f"canonical-mcp-tools.md's clause around `{statement.group(0)!r}` says the "
                    f"{word} population is {stated} and then {of_verified} of {verified} "
                    f"verified; the two halves of that sentence disagree")
    assert stated_now, (
        "canonical-mcp-tools.md no longer states the retired population in present tense at "
        "all (`population is [now] <N>`, any markup) — the amendment's SECOND statement of "
        "that count. Its absence is a failure and not a vacuous pass: delete the sentence and "
        "the surviving clause is the only statement left to check"
    )
    assert stated_now == [retired] * len(stated_now), (
        f"canonical-mcp-tools.md states the retired population as {stated_now} across "
        f"{len(stated_now)} present-tense statement(s), and the manifest's retired rows number "
        f"{retired} — every statement of the count has to agree with the manifest, not just "
        "the one this pin was written against"
    )
    # 2. The live surface's MOVEMENTS — they COMPOSE, so the rule is the chain.
    # The doc records the whole history in one blockquote and states each movement with a
    # different verb: `moved the live surface 72 → 68`, then `took it 68 → 60`, `took it
    # 60 → 59`, `took the live surface 59 → 55`, `took the live surface 55 → 48`.
    # ⛔ Both verbs are matched on purpose (#13052 review F4): matching ONLY `took the live
    # surface` read the last two movements and left the earlier three unchecked, while this
    # comment claimed the composition was "stated, not implied". A pin that verifies 2 of 5
    # movements is not the composition — it is the tail of it.
    # Each endpoint except the LAST is an intermediate state, not a claim about this head,
    # so every move's endpoint must be the next move's start, and only the LAST endpoint
    # must equal this head's count.
    moves = [
        (int(a), int(b))
        for a, b in re.findall(r"(?:live surface|took it)\s+(\d+)\s*→\s*(\d+)", canonical)
    ]
    assert moves, "the canonical doc stopped naming the surface this container lands on"
    # Evidence floor: the five movements ARE the record of how 72 became 48, and deleting
    # one loses evidence rather than moving a number — so a silent drop reds here instead
    # of shortening the chain above invisibly. `>=` because a later wave ADDS a movement.
    assert len(moves) >= 5, (
        f"canonical-mcp-tools.md states {len(moves)} movements of the live surface; the "
        "history this container lands on is five (72 → 68 → 60 → 59 → 55 → 48) — a "
        "movement was DELETED rather than superseded")
    for (start_a, end_a), (start_b, _end_b) in itertools.pairwise(moves):
        assert end_a == start_b, (
            "canonical-mcp-tools.md records two movements that do NOT compose: "
            f"{start_a} → {end_a} then {start_b} → … — the later wave measured on a base the "
            "earlier one did not produce")
    assert moves[-1][1] == live, (
        f"canonical-mcp-tools.md ends the container's movement on {moves[-1][1]} advertised "
        f"tools; the manifest derives {live}")

    # 3. The vision doc's present-tense restatement of the same two numbers.
    served_claims = re.findall(r"the MCP server serves \*\*(\d+) tools\*\* \((\d+) of them advertised", vision)
    for served, advertised in served_claims:
        assert int(advertised) == live, (
            f"vision-mcp-sdk-surface.md: {advertised} of {served} served tools are advertised; "
            f"the manifest derives {live} live of {live + retired} served"
        )
        assert int(served) == live + retired, (
            f"vision-mcp-sdk-surface.md: {served} served tools; live + retired = {live + retired}"
        )

    composed = re.findall(r"\*\*(\d+) live \+ (\d+) retired shims = (\d+) served\*\*", vision)
    for live_n, retired_n, served_n in composed:
        assert (int(live_n), int(retired_n), int(served_n)) == (live, retired, live + retired), (
            "vision-mcp-sdk-surface.md's reconciliation does not compose: "
            f"{live_n} live + {retired_n} retired = {served_n} served, but the manifest derives "
            f"{live} + {retired} = {live + retired}"
        )

    # 4. The vision doc's SDK count, in EVERY phrasing it states it. One narrow pattern is not a
    #    fix: at the head that added the first arm, FIVE sibling sentences each still stated 124
    #    while `counts.sdk_public_methods` derived 125 — the doc stated 125 nowhere, and one
    #    sentence cites `tools/surface-guard.py`, which prints 125 — and the suite was green
    #    because no arm read those sentences. A guard matching only one phrasing certifies green
    #    over a self-contradicting artifact. Requiring each sentence to EXIST keeps every arm
    #    non-vacuous: deleting a claim must not be a way to pass.
    sdk = _manifest()["counts"]["sdk_public_methods"]
    sdk_phrasings = {
        "the present-tense method count": r"the SDK \*\*(\d+) methods\*\*",
        "the reconciliation heading's 'now measures'": r"it now measures \*\*(\d+)\*\*",
        "the __all__ row's 'today' count": (
            r"(\d+) today — `tools/surface-guard\.py` is the live count"
        ),
        "the beta-sdk-surface row's 'over N'": r"42 methods\*\* over (\d+)",
        "the canonical-sdk-methods row's inventory": r"inventory of all (\d+)",
    }
    for phrasing, pattern in sdk_phrasings.items():
        claims = [int(n) for n in re.findall(pattern, vision)]
        assert claims, f"the vision doc stopped stating {phrasing}"
        assert claims == [sdk] * len(claims), (
            f"vision-mcp-sdk-surface.md states {claims[0]} in {phrasing}; "
            f"config/surface-manifest.yml derives counts.sdk_public_methods = {sdk}"
        )


def test_the_two_canonical_documents_table_lists_every_document_it_defers_to():
    """The vision doc's `## The two canonical documents` table must list every document the same
    file names as an authority.

    This is a MERGE-ARTEFACT guard, not a style rule. `911a1e240` (a forward-merge of
    `origin/main`) dropped the `beta-sdk-surface.md` row that BOTH parents carried, leaving a
    heading that says "The two canonical documents" over a table of one document plus an
    inventory — while the paragraph six lines below still said `beta-sdk-surface.md` is "the
    authority for the SDK target (40)". Nothing machine-read the table, so nothing reddened.
    The property asserted here is derived from the file's own deferrals, so it cannot be
    satisfied by deleting the sentence that names the authority either.
    """
    vision = VISION.read_text(encoding="utf-8")
    heading = "## The two canonical documents"
    assert heading in vision, "the vision doc lost its canonical-documents section"
    section = vision.split(heading, 1)[1]
    # The table ends at the first blank line after the ``**These documents …**`` sentence.
    listed = set(re.findall(r"^\|\s*[^|]*\*?`docs/product/([^`]+)`\*?", section, re.M))
    assert listed, "the canonical-documents table lists no document at all"

    # Every document this file calls an authority must be a row in the table.
    authorities = set(re.findall(r"`([A-Za-z0-9._-]+\.md)` is the\s+authority for", vision))
    authorities |= set(re.findall(r"`([A-Za-z0-9._-]+\.md)` is the[a-z\s]*authority", vision))
    assert authorities, "the vision doc stopped naming which document is the authority"
    missing = sorted(a for a in authorities if a not in listed)
    assert not missing, (
        "vision-mcp-sdk-surface.md defers to documents its own 'canonical documents' table "
        f"does not list: {missing} (listed: {sorted(listed)})"
    )

    # Each listed document must exist — a row for a file that is gone is the mirror defect.
    for name in sorted(listed):
        assert (ROOT / "docs" / "product" / name).is_file(), (
            f"the canonical-documents table lists docs/product/{name}, which does not exist"
        )


def test_the_retired_table_does_not_assert_a_nonexistent_sdk_method():
    """A retired alias may have declared an SDK method that never existed
    (`tortoise_health` -> `health`). The retired table must mark it, not describe it
    as public — the live table's `\u26a0 FALSE DECLARATION` distinction must survive."""
    from tortoise.sdk import TortoiseSDK

    text = RENDERED.read_text(encoding="utf-8")
    for r in _manifest().get("retired") or []:
        method = r.get("sdk_method")
        if method and not hasattr(TortoiseSDK, method):
            assert f"~~{method}~~" in text, (
                f"{r['name']} renders `{method}` as if it were a public SDK method, "
                "but TortoiseSDK has no such method"
            )


def test_split_clusters_carry_one_proposed_family_each():
    """AC13's cluster-family agreement, stated as a property over the declared set."""
    doc = _manifest()
    rows = [r for r in doc["rows"] if not str(r["name"]).startswith("sdk:")]
    clusters: dict[str, list[dict]] = {}
    for row in rows:
        if row.get("cluster"):
            clusters.setdefault(row["cluster"], []).append(row)
    for cluster, members in clusters.items():
        families = {m["family"] for m in members}
        if len(families) > 1:
            proposals = {m.get("recommended_family") for m in members}
            assert len(proposals) == 1 and None not in proposals, (
                f"cluster {cluster!r} is split across {sorted(families)} but its members do "
                f"not agree on one recommended family: {proposals}"
            )
            assert all(m.get("proposed") for m in members)


def test_every_row_declares_whether_it_decides_or_merely_observes() -> None:
    """A recommendation that rests on usage is evidence, never a verdict.

    The distinction is load-bearing (owner ruling: an owner decision outranks a convergent
    standard). If a `keep` were ever presented as a decision, or a `merge` as an observation,
    the list would start arguing from what is done instead of what we decided to be.
    """
    manifest = _manifest()
    rows = [r for r in manifest["rows"] if not str(r["name"]).startswith("sdk:")]
    assert rows, "no tool rows"
    for row in rows:
        expected = "decided" if row["recommendation"] in ("merge", "kill", "fix-declaration") else "observed"
        assert row.get("basis") == expected, f"{row['name']}: {row['recommendation']} must be {expected}"
    # ⛔ NO POPULATION FLOOR HERE — and no replacement assertion either (#14645 review,
    # agent-infra#3442 rule 3). The floor used to be `assert decided`, counting the rows
    # stamped `decided`; #11609 lane P11 retired the last one (`tortoise_suggest_entry_points`,
    # `fix-declaration`, retired FORWARD into `search_knowledge(mode="entry_points")`), so at
    # this head that population is EMPTY: `[] == []`. A floor that lands on an empty population
    # is a false green (#13599 / #13678) and it also reddened on correct work.
    #
    # A second formulation was tried in its place — "`decided` must be exactly the rows whose
    # recommendation demands a decision" — and it is ENTAILED by the loop above, so it was just
    # as vacuous: the loop asserts `basis == ("decided" if recommendation in verdicts else
    # "observed")` for EVERY row, which makes the two lists the same set by construction. It
    # could not fail on a mutation that the loop did not already catch. Deleted rather than
    # commented (a comment explaining why an assertion cannot fail is not a fix).
    #
    # THE LOOP ABOVE *IS* the guard, and it is discriminating: flip one live row to
    # `recommendation: merge` while leaving its `basis: observed`, or stamp a `keep` row
    # `basis: decided`, and the row reddens. That is the failure this pin exists for — usage
    # presented as a verdict — and it is the only property here that can fail.


def _write(doc: dict, tmp_path) -> str:
    p = tmp_path / "mutated.yml"
    p.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
    return str(p)


def test_approved_status_requires_principal_and_pr_in_the_canonical_doc(tmp_path):
    """An `approved` claim needs a principal and a PR in the doc it is READ from (#4185).

    The old check demanded a per-row approval; the new one demands the canonical doc
    actually carry the two facts approval consists of. A doc that says `approved` but
    names no principal (or no PR) is not an approval record, and the gate must not
    launder it into one.
    """
    doc = _manifest()
    # Make the manifest a FAITHFUL MIRROR of the fixture doc, so the ONLY possible red is the
    # completeness branch. If the mirror is inexact the derived-field comparison below it fires
    # first, and this test would then pass even with the completeness check deleted — it would
    # assert a behaviour it does not exercise (found by review, 2026-10-10).
    doc["approval_status"] = "approved"
    doc["approval_principal"] = "daniel-ospina"   # matches approvedBy in the fixture
    doc["approval_pr"] = None                      # the fact under test: absent
    doc["approval_date"] = None                    # matches the fixture's absent `approved:`
    incomplete = tmp_path / "canonical-mcp-tools.md"
    incomplete.write_text(
        "---\napproval_status: approved\napprovedBy: daniel-ospina\n---\n\n# fixture\n",
        encoding="utf-8",
    )
    result = _run(
        "tools/surface-guard.py",
        "--manifest", _write(doc, tmp_path),
        "--approval-doc", str(incomplete),
    )
    assert result.returncode == 1, "an `approved` doc with no PR did not red the gate"
    # Assert the SPECIFIC branch, not a substring its siblings also emit: `assert "approval" in
    # stdout` passes on any of the three approval reds, which is how this went unnoticed.
    assert "not backed by" in result.stdout, (
        "the completeness branch did not fire — the red came from elsewhere, so this test is not\n"
        f"exercising what it claims:\n{result.stdout}"
    )


def test_approval_principal_cannot_disagree_with_the_canonical_doc(tmp_path):
    """No hand-set field may disagree with the document it is DERIVED from (#4185)."""
    doc = _manifest()
    doc["approval_principal"] = "a-hand-typed-imposter"
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 1, "a hand-edited approval principal did not red the gate"
    assert "approval_principal" in result.stdout


def test_the_guard_reds_when_a_tools_SDK_binding_moves(tmp_path):
    """P2 found by review: CONTRIBUTING promised this; the guard did not do it.

    `sdk_method` could be silently re-pointed on any tool while the required check stayed green.

    ⛔ The representative is the first row that ACTUALLY DECLARES a binding, read from the
    frozen manifest. It used to be hard-coded to `tortoise_search`, which declares
    `sdk_method` — and #11609 lane P11 retired that door, so the case found no row and
    raised. A hand-picked name is a pin on one door's existence, not on the property; a
    row that names no binding cannot have its binding moved, so selecting on the binding
    is also the correct eligibility test.
    """
    doc = _manifest()
    representative = next(
        r["name"] for r in doc["rows"]
        if not str(r["name"]).startswith("sdk:") and r.get("sdk_method"))
    for row in doc["rows"]:
        if row["name"] == representative:
            row["sdk_method"] = "definitely_not_the_real_binding"
            break
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 1, "a moved SDK binding did not red the gate"
    assert "binding" in result.stdout


def _fn_from_source(src: str, name: str = "f"):
    """Compile ONE function from source, so a test can vary a default or an annotation.

    `compile`-and-`exec` (not a literal `def` in the test body) because the variants differ
    only in their source text, which is what the surface's own declarations look like.
    """
    namespace: dict = {}
    exec(compile(src, "<surface-declaration>", "exec"), namespace)
    return namespace[name]


def _load_guard():
    """Import tools/surface-guard.py (hyphenated filename) as a module."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("surface_guard", ROOT / "tools" / "surface-guard.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


REMOVAL_WAYS_HEAD = "Account for the rows above reported as missing a record by exactly one of:"


def _load_manifest_tool():
    """Import tools/surface_manifest.py (hyphenated filename) as a module."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "surface_manifest", ROOT / "tools" / "surface_manifest.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


_NO_CALLER_OUTSIDE_TESTS = "no caller outside tests was found"


def _caller_lists(doc: dict) -> tuple[int, list[tuple[str, str, str]], list[str]]:
    """(rows compared, disagreements, one-sided rows).

    `reason` is in `NON_DERIVABLE_ROW_KEYS` (it is built from a machine-local call log),
    so `check` never compares it — but the caller LIST inside it is plain text and must
    equal the one in the `dependency` column beside it, because the rendered table prints
    both as the same fact (`Does / depends on` vs `Rationale`).

    A row is COMPARED only when both columns carry a list, but the other arms are not
    skips: 30 rows name callers in `dependency` and say "no caller outside tests was
    found" in `reason`, and that absence is legitimate only while the wording justifying
    it is still there. Keying the skip on the ABSENCE of a list instead let a one-sided
    edit delete one column's list and exempt the row from the comparison entirely
    (`compared` 41 -> 40 still cleared the aggregate floor), which is why those two
    directions are returned as `one_sided` offenders rather than skipped.
    """
    compared = 0
    mismatched: list[tuple[str, str, str]] = []
    one_sided: list[str] = []
    for row in doc["rows"]:
        if not isinstance(row, dict):
            continue
        dependency = " ".join(str(row.get("dependency") or "").split())
        reason = " ".join(str(row.get("reason") or "").split())
        name = str(row.get("name"))
        dep_match = re.search(r"caller categories: (.*)$", dependency)
        reason_match = re.search(r"callers: (.*)$", reason)
        if dep_match and reason_match:
            compared += 1
            if dep_match.group(1).strip() != reason_match.group(1).strip():
                mismatched.append((name, dep_match.group(1), reason_match.group(1)))
        elif dep_match:
            # Either the reason carries its own list (compared above) or it must still
            # carry the wording that says why there is none.
            if _NO_CALLER_OUTSIDE_TESTS not in reason:
                one_sided.append(
                    f"{name}: `dependency` names a caller list but `reason` carries neither "
                    f"a `callers:` list nor the {_NO_CALLER_OUTSIDE_TESTS!r} wording")
        elif reason_match:
            one_sided.append(
                f"{name}: `reason` names a caller list but `dependency` carries no "
                "`caller categories:` list")
    return compared, mismatched, one_sided


def test_every_rows_reason_agrees_with_the_dependency_column_beside_it():
    """A one-sided edit to either derived-from-one-input column is caught here.

    HONESTLY SCOPED: this is a guard against a HAND-EDIT of one column and against the
    two columns drifting apart, NOT against a stale row. `sdk:supersede_point`'s drift
    was recorded-vs-DERIVED — `tools/ask_spotcheck.py` began calling the method (#9126),
    so the derivation gained `eval-harness` while the recorded row was stale in BOTH
    fields — and this check cannot see that (the row agreed with itself on the pre-fix
    tree; it passes there). The recorded-vs-derived half is `test_the_order_lint_passes`
    above, which runs `tools/surface_manifest.py check`. What nothing else covers is the
    two columns disagreeing, because `reason` is excluded from `check`; that is this pin,
    and `test_the_reason_dependency_cross_check_can_fail` proves it fires.

    Coverage is per ROW for a ONE-SIDED edit: a list carried in one column and not the other
    is reded below, so deleting a column's list cannot exempt the row while the floor still
    clears (measured before that arm existed: the row left the comparison and `compared`
    fell 41 -> 40). Deleting BOTH columns' lists is NOT this pin's case and it does not
    claim it: `dependency` is a DERIVED column, so that edit reds
    `tools/surface_manifest.py check` — measured, exit 1, "row `sdk:supersede_point` was
    hand-edited" — which `test_the_order_lint_passes` runs. The floor therefore carries no
    allowance for a row leaving the comparison (40, the measured count, not 39).
    """
    compared, mismatched, one_sided = _caller_lists(_manifest())
    assert not one_sided, (
        "these rows carry a caller list in ONE column only — either the other column's list "
        "was deleted (which would exempt the row from this comparison instead of reding it) "
        f"or the two were reworded apart: {one_sided}"
    )
    assert compared >= COMPARABLE_CALLER_ROWS_FLOOR, (
        f"only {compared} rows carry a comparable caller list "
        f"({COMPARABLE_CALLER_ROWS_FLOOR} today) — this check "
        "has stopped reading the manifest's rows and would pass vacuously. The bound is "
        "the measured count, not one below it: a floor set one row short lets a single "
        "row leave the comparison unnoticed, which is the hole the one-sided arm above "
        "closes"
    )
    assert not mismatched, (
        "these rows state one caller set in `dependency` and another in `reason`: "
        f"{mismatched}. Re-cut the row (or update both fields together) — the rendered "
        "table prints them as the same fact"
    )


#: The number of manifest rows that carry a caller list in BOTH derived columns — the
#: measured coverage of the cross-check below, not a round floor.
#:
#: History, because this number MOVES with the surface and each move needs a reason:
#:   41 -> 38 on 2026-11-15 (#12901 wave 1): three of the five retired rows
#:   (`calibration_passed`, `list_relations`, `quarantine_batch`) each carried both lists,
#:   so they left the comparison with the row. ⚠️ Their `callers: engine` came from
#:   `scan_callers`' DOCUMENTED receiver-blind false positive (`registry.list_relations()`
#:   and `from .mining import quarantine_batch` are name collisions, not calls on the
#:   SDK) — which is why the manifest classified them `internal` while a receiver-aware
#:   AST walk finds NO production caller. The over-inclusion is deliberate there (never
#:   MISS a caller), so the precise instrument decision was taken on the precise scan.
#:   38 -> 40 on 2026-11-16 (this re-cut): the merged tree is main's wave-1 removals PLUS
#:   #11609's fourteen absorbed doors and six containers, and two rows that the merge
#:   re-keys carry both columns again. The number is re-derived from the MERGED manifest,
#:   never carried from either side — 38 was main's own measured count and was two short
#:   here, which is exactly the allowance this floor exists to forbid.
#:   40 -> 27 on 2026-11-16 (#12901 wave 2): the wave-2 branch re-derived this on the merged
#:   manifest and measured **27**, not the 25 this file's own comment carried: `_caller_lists`
#:   reads 27 two-sided rows here (`uv run python -c` over `tests/test_surface_manifest.py`'s
#:   own `_manifest()`/`_caller_lists()`), and the arm below is a `>=` — so 25 would have left
#:   the very two-row allowance this history paragraph exists to forbid. The conflict between
#:   the two sides' numbers was settled by that measurement, not by picking a side.
#:   27 -> 7 on 2026-11-19 (#12901 FINAL batch): twenty of the two-sided rows were `sdk:` rows the
#:   batch privatised, so they left the manifest with their methods. Re-derived on the merged
#:   manifest the same way — `_caller_lists(_manifest())` reads **7** here, and the arm is `>=`,
#:   so 27 would have left a twenty-row allowance: exactly the hole this floor forbids. A small
#:   floor is honest; a floor carried from a surface that no longer exists is not.
#:   7 -> 6 on 2026-11-20 (#11609 lane P7): the row that left is `sdk:link_entities` — it was an
#:   `sdk:` row carrying a caller list in both columns, and P7 REGISTERED it as an MCP tool
#:   (`tortoise_link_entities`, the approved target row 19), so the `sdk:` row is gone and its
#:   tool row does not carry the two-column caller evidence this comparison reads. ⛔ THE 6 WAS
#:   NOT THE MEASURED COUNT and left a FOUR-row allowance: #11609 P7's review re-ran the same
#:   instrument on the same manifest and `_caller_lists(_manifest())` reads **10**, not 6. The
#:   arm is `>=`, so a floor one row below the measurement is one row of hole; a floor four below
#:   is four. Corrected to the measurement on 2026-11-21 (same re-derivation: `uv run python -c`
#:   over this file's own `_manifest()`/`_caller_lists()`), because "the bound is the measured
#:   count, not one below it" is the doctrine this pin exists to enforce.
COMPARABLE_CALLER_ROWS_FLOOR = 10


def test_the_reason_dependency_cross_check_can_fail():
    """Instrument check: a one-sided edit must red the pin above.

    Without this, the comparison could stop matching anything (a reworded column) and the
    pin would pass on a manifest full of contradictions — the vacuity class this file has
    been burned by before.
    """
    doc = copy.deepcopy(_manifest())
    # A TWO-SIDED row — `_caller_lists` only compares a row that carries a caller list in
    # BOTH columns — selected by that SHAPE rather than by a name a later batch may retire
    # (`sdk:supersede_point` was this row until #11609 lane B retired it).
    row = next(r for r in doc["rows"]
               if str(r.get("name", "")).startswith("sdk:")
               and "caller categories:" in str(r.get("dependency", ""))
               and "callers:" in str(r.get("reason", "")))
    row["reason"] = "no MCP tool binds it; callers: zzz_one, zzz_two"
    compared, mismatched, one_sided = _caller_lists(doc)
    assert compared >= COMPARABLE_CALLER_ROWS_FLOOR, (
        f"the cross-check reads only {compared} rows on a doctored copy"
    )
    assert not one_sided, f"a two-sided row was reported as one-sided: {one_sided}"
    assert [name for name, _dep, _reason in mismatched] == [row["name"]], (
        f"a one-sided edit to `reason` did not red the cross-check: {mismatched}"
    )

    # The COVERAGE half. Deleting one column's list must RED the row, not exempt it: keyed
    # on the absence of a list, the row left the comparison altogether, and the aggregate
    # floor still cleared at 41 -> 40 (measured before this pin).
    doc = copy.deepcopy(_manifest())
    row = next(r for r in doc["rows"]
               if str(r.get("name", "")).startswith("sdk:")
               and "caller categories:" in str(r.get("dependency", ""))
               and "callers:" in str(r.get("reason", "")))
    row["reason"] = "no MCP tool binds it"
    compared, _mismatched, one_sided = _caller_lists(doc)
    assert [entry.split(": ", 1)[0] for entry in one_sided] == [row["name"]], (
        "deleting the `callers:` clause from `reason` exempted the row instead of reding it: "
        f"one_sided={one_sided}, compared={compared}"
    )

    doc = copy.deepcopy(_manifest())
    row = next(r for r in doc["rows"]
               if str(r.get("name", "")).startswith("sdk:")
               and "caller categories:" in str(r.get("dependency", ""))
               and "callers:" in str(r.get("reason", "")))
    row["dependency"] = "no caller categories recorded"
    _compared, _mismatched, one_sided = _caller_lists(doc)
    assert [entry.split(": ", 1)[0] for entry in one_sided] == [row["name"]], (
        "deleting the `caller categories:` clause from `dependency` exempted the row "
        f"instead of reding it: one_sided={one_sided}"
    )


def test_the_retired_block_matches_the_declaration():
    """The baseline's `retired:` block is the frozen-baseline retirement list."""
    from tortoise.tool_registry import RETIRED_TOOL_REGISTRY

    doc = _manifest()
    declared = {t.name: t.retired_use_instead for t in RETIRED_TOOL_REGISTRY}
    baseline = {r["name"]: r.get("use_instead") for r in doc["retired"]}
    assert declared == baseline
    # And none of them is a live surface row.
    live = {r["name"] for r in doc["rows"] if not str(r["name"]).startswith("sdk:")}
    assert not (live & set(declared))


def test_the_guard_reds_when_a_retired_name_stops_resolving(monkeypatch, capsys):
    """#3883's core contract: a retired name that no longer resolves is a SILENT
    removal — the exact failure the mechanism exists to prevent."""
    from tortoise import mcp_server

    guard = _load_guard()
    transform = next(
        t for t in mcp_server.mcp._transforms
        if isinstance(t, mcp_server._RetiredToolTransform)
    )
    victim = next(iter(transform._shims))
    saved = transform._shims.pop(victim)
    try:
        assert guard.main([]) == 1, "an unresolvable retired name did not red the gate"
    finally:
        transform._shims[victim] = saved
    out = capsys.readouterr().out
    assert "does NOT resolve" in out and victim in out


def test_the_guard_reds_when_a_retirement_is_in_the_baseline_only(tmp_path):
    """A retirement that is not in the declaration but IS approved is a change;
    the gate must not pass by ignoring the difference."""
    doc = _manifest()
    doc["retired"] = [
        *doc["retired"],
        {"name": "tortoise_not_real", "use_instead": "tortoise_query()", "sdk_method": None},
    ]
    path = tmp_path / "extra-retired.yml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
    result = _run("tools/surface-guard.py", "--manifest", str(path))
    assert result.returncode == 1, "a baseline-only retirement did not red the gate"
    assert "tortoise_not_real" in result.stdout


def test_the_guard_reds_when_a_new_retirement_is_not_approved(tmp_path):
    """Retiring a name shrinks the surface; it needs the same approval an add does."""
    doc = _manifest()
    doc["retired"] = doc["retired"][:-1]
    path = tmp_path / "missing-retired.yml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
    result = _run("tools/surface-guard.py", "--manifest", str(path))
    assert result.returncode == 1, "an unapproved retirement did not red the gate"
    assert "NEW RETIRED TOOL" in result.stdout


def test_the_order_lint_reds_on_a_retired_mismatch(tmp_path, monkeypatch, capsys, derived_baseline):
    """`check` owns the same contract on the generated artifact.

    Asserts the PROPERTY-9 message, not just the exit code: property 10 re-derives the same
    input and would make this pass on its own, so an exit-code assertion alone stopped
    isolating the retired-name contract (review finding).
    """
    sm = _load_manifest_tool()
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: derived_baseline)
    doc = _manifest()
    removed = doc["retired"][-1]["name"]
    doc["retired"] = doc["retired"][:-1]
    path = tmp_path / "manifest.yml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    rc = sm.cmd_check(argparse.Namespace())
    assert rc == 1, "the order lint passed a manifest whose retired block was incomplete"
    out = capsys.readouterr().out
    assert f"retired name {removed!r} is declared but not in the manifest" in out, out


# --- AC13 property 10: the artifact is verified against the CODE, not itself -----
# The lint's first nine properties compare the baseline to itself (order, clusters,
# families) and to two hand-authored tables. None compared it to the declaration, so the
# baseline's headline numbers and every derived column could be hand-edited while both
# this lint and the D2 expansion gate stayed green — measured: `counts.tools: 999` plus a
# doctored `keyword_distribution` passed both. These tests are the mutation evidence for
# the property that closes it.


@pytest.fixture(scope="module")
def derived_baseline() -> dict:
    """The real derivation, computed ONCE for the whole module (~20s).

    The mutation tests patch `build_doc` with this cache so each one costs milliseconds;
    the unpatched, end-to-end derivation is exercised by the subprocess
    `test_the_order_lint_passes` above, which reds the moment the committed artifact and
    the code part company.
    """
    return _load_manifest_tool().build_doc()


@pytest.fixture
def checker(monkeypatch, derived_baseline):
    """`check` bound to a redirected manifest, against the real derivation."""
    sm = _load_manifest_tool()
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    return sm


def _check(sm, doc: dict, tmp_path, *, strict: bool = False, **extra) -> tuple[int, str]:
    """Run `cmd_check` with a redirected manifest, capturing stdout AND stderr.

    `stderr` is captured because a traceback goes there: an assertion that the output carries
    no traceback is vacuous against a stdout-only buffer (review finding). `MANIFEST_FILE`
    is restored, so a test cannot leak the redirect into another one. `strict` drives the
    `--provenance-strict` arm (#11057) through the SAME path the workflow step uses, and
    `**extra` carries any other `check` flag — `base_ref`/`allow_surface_shrink` drive the
    SHRINK arm (#12327) through that same path rather than through a helper.
    """
    path = tmp_path / "manifest.yml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
    import io
    from contextlib import redirect_stderr, redirect_stdout

    previous = sm.MANIFEST_FILE
    sm.MANIFEST_FILE = path
    buf = io.StringIO()
    try:
        with redirect_stdout(buf), redirect_stderr(buf):
            rc = sm.cmd_check(argparse.Namespace(provenance_strict=strict, **extra))
    finally:
        sm.MANIFEST_FILE = previous
    return rc, buf.getvalue()


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda d: d["counts"].__setitem__("tools", 999), id="headline-count"),
        pytest.param(
            lambda d: d["counts"]["keyword_distribution"].__setitem__("fetch", 999),
            id="keyword-distribution",
        ),
    ],
)
def test_the_check_reds_on_a_hand_edited_count(checker, tmp_path, mutate):
    """Hand-edits the baseline exists to freeze that NO property compared.

    Both are the same comparison (`counts`) on different fields, so they are one
    parametrized case rather than two tests that exercise one code path (review finding).
    """
    doc = _manifest()
    mutate(doc)
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "a hand-edited count did not red the lint"
    assert "counts" in out and "999" in out, out


@pytest.mark.parametrize(
    "row_name, field, value",
    [
        pytest.param("tool", "job", "a description no derivation produces", id="rendered-cell"),
        pytest.param("sdk", "class", "definitely-not-derived", id="caller-scan-column"),
        # #4192: the served DECLARATION cell (defaults / annotations). It is derived by
        # `_served_attributes`, so a hand-edited value is the same class of unrecorded
        # change as a hand-edited `job` — and the cell is what makes a changed default
        # visible at all.
        pytest.param("tool", "served_attributes", "0" * 16, id="served-declaration-cell"),
    ],
)
def test_the_check_reds_on_a_hand_edited_derived_cell(checker, tmp_path, row_name, field, value):
    """MEMBERSHIP is not CONTENT, for both row kinds.

    Every name-only check passes while the description that renders into the document the
    owner reviews — `job`, the cell the table is built from — says something else, and `class`
    is derived by an AST caller scan that NO other gate reads (measured: `grep class
    tools/surface-guard.py` finds only prose). A guard that only proves a row EXISTS does not
    protect what the row says. (Two tests that each mutated one key and asserted the same two
    substrings were one code path with two constants; parametrized — review finding.)
    """
    doc = _manifest()
    prefix = "sdk:" if row_name == "sdk" else ""
    row = next(r for r in doc["rows"] if str(r["name"]).startswith(prefix))
    row[field] = value
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, f"a hand-edited `{field}` did not red the lint"
    assert field in out and row["name"] in out, out


def _shadow_of(fn, **overrides):
    """A function object sharing `fn.__code__`, with tampered function ATTRIBUTES.

    `types.FunctionType` over the same code object is the tamper #4192 verified: the code
    object is byte-identical (`served_from` cannot see it), while the defaults/annotations
    the MCP inputSchema publishes are different.
    """
    import types

    shadow = types.FunctionType(
        fn.__code__, fn.__globals__, fn.__name__, fn.__defaults__, fn.__closure__
    )
    shadow.__annotations__ = dict(fn.__annotations__)
    shadow.__kwdefaults__ = dict(fn.__kwdefaults__ or {})
    for name, value in overrides.items():
        setattr(shadow, name, value)
    return shadow


def test_the_check_reds_when_a_served_default_changes_behind_an_unchanged_code_object(
    capsys,
):
    """#4192 end to end, on the REAL manifest and the REAL derivation.

    The `checker` fixture patches `build_doc` with a module-scoped cache, so this loads the
    tool fresh: the point is that the DERIVATION itself sees the changed default. `served`
    `_from` is byte-identical — the code object did not change — which is exactly why the
    pre-fix required job stayed green on a changed served behaviour (measured before the
    fix: the guard exited 0 on this same tamper).
    """
    sm = _load_manifest_tool()
    from tortoise import mcp_server

    components = mcp_server.mcp._local_provider._components
    # ⛔ #11609 lane P11 retired `tortoise_search`, the door this case used to pin. The
    # property is about the DERIVATION — a served default changing behind a byte-identical
    # code object — so the representative only has to be a live tool whose handler carries
    # a NUMERIC positional default; pinning it to one door's continued existence made the
    # case a surface pin in disguise. `tortoise_graph_overview`'s `days` (index 2) is that
    # default, and its retirement is not on any lane's path.
    key = next(k for k in components if k.startswith("tool:tortoise_graph_overview@"))
    original = components[key]
    fn = original.fn
    assert fn.__defaults__[2] == 30, (
        "this test is pinned to tortoise_graph_overview's `days` default")

    tampered = _shadow_of(fn, __defaults__=(*fn.__defaults__[:2], 999, *fn.__defaults__[3:]))
    assert sm._code_digest(tampered.__code__) == sm._code_digest(fn.__code__), (
        "the code object must be identical, or this is not the #4192 case"
    )

    mcp_server.mcp.add_tool(tampered)
    try:
        rc = sm.cmd_check(argparse.Namespace())
        out = capsys.readouterr().out
    finally:
        components[key] = original
    assert rc == 1, "a changed served default did not red the derivation check (#4192)"
    assert "served_attributes" in out and "tortoise_graph_overview" in out, out


def test_the_check_reds_on_an_unclassified_new_column(checker, tmp_path):
    """A key the generator grows later is compared by DEFAULT, so it cannot escape.

    The exclusion is a deny-list applied to both sides: a column that is present on one
    side only reds until it is deliberately classified as non-derivable.
    """
    doc = _manifest()
    doc["rows"][0]["sneaky_new_column"] = "x"
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "an unclassified column was accepted"
    assert "sneaky_new_column" in out, out


def test_the_declared_non_derivable_keys_all_exist_on_a_derived_row(derived_baseline):
    """The exclusion set cannot rot into a list of keys nobody emits.

    If a key is renamed, its exclusion must be renamed with it — otherwise the exclusion
    silently stops excluding anything and the comparison reds (loudly, which is the point)
    or, worse, the key it was written for is no longer covered by the reason recorded for it.
    """
    sm = _load_manifest_tool()
    row_keys = {k for r in derived_baseline["rows"] for k in r}
    assert row_keys >= sm.NON_DERIVABLE_ROW_KEYS, (
        "these exclusions name keys no derived row carries: "
        f"{sorted(sm.NON_DERIVABLE_ROW_KEYS - row_keys)}"
    )
    assert set(derived_baseline) > sm.NON_DERIVABLE_DOC_KEYS, (
        "these doc-level exclusions name keys the derivation does not emit: "
        f"{sorted(sm.NON_DERIVABLE_DOC_KEYS - set(derived_baseline))}"
    )


def test_the_check_refuses_when_the_baseline_is_missing(tmp_path, monkeypatch, capsys):
    """A check that cannot read its evidence must REFUSE, not traceback and not pass."""
    sm = _load_manifest_tool()
    monkeypatch.setattr(sm, "MANIFEST_FILE", tmp_path / "does-not-exist.yml")
    assert sm.cmd_check(argparse.Namespace()) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "missing" in out, out


def test_the_check_refuses_when_the_ordering_table_is_missing(tmp_path, monkeypatch, capsys):
    sm = _load_manifest_tool()
    monkeypatch.setattr(sm, "ORDER_FILE", tmp_path / "no-order.yml")
    assert sm.cmd_check(argparse.Namespace()) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "ordering table" in out, out


def test_the_derivation_READS_the_document_approval_and_resets_ROW_approvals(derived_baseline):
    """Two different things live in this artifact, with different rules (#4185).

      * the per-row `approval` field is a recorded owner decision a re-cut cannot
        reproduce, so `build_doc` blanks it — the reset drops the AUDIT REFERENCE, and
        nothing requires re-recording it (CONTRIBUTING.md step 4); carrying it over was
        REFUSED;
      * the top-level `approval_status` / `approval_principal` / `approval_pr` /
        `approval_date` are READ from `docs/product/canonical-mcp-tools.md` by
        `read_approval`, so a re-cut carries the owner's REAL approval forward instead of
        re-asking for it — the five-times-re-asked defect.

    Its SCOPE is the DERIVATION. The write-site half is pinned by
    `test_cut_resets_approvals_at_the_WRITE_SITE` (review finding); the derivation of the
    approval from a FIXTURE doc is pinned by
    `test_the_manifest_approval_is_DERIVED_from_the_canonical_doc`.
    """
    assert derived_baseline["approval_status"] == "approved"
    assert derived_baseline["approval_principal"] == "daniel-ospina"
    assert derived_baseline["approval_pr"] == "4120"
    assert derived_baseline["approval_date"] == "2026-09-18"
    reset = [
        r for r in [*derived_baseline["rows"], *derived_baseline["retired"]]
        if r.get("approval") is not None
    ]
    assert reset == [], f"a re-cut carried ROW approvals forward: {reset[:5]}"


def test_the_manifest_approval_is_DERIVED_from_the_canonical_doc(tmp_path):
    """#4185: approving the canonical doc must be READ INTO the manifest by a `cut`, not typed.

    Point `read_approval` at a FIXTURE doc and prove the returned approval follows it.
    No `26`/`40` and no approval value is typed into the manifest by hand: `cut` copies the
    four values from the doc. `check` now compares them too (they are out of
    `NON_DERIVABLE_DOC_KEYS` since #8144), and the guard's own provenance comparison reds a
    manifest that CLAIMS an approval the doc does not record. This test pins the READING,
    not the `check`-side comparison.
    """
    sm = _load_manifest_tool()
    fixture = tmp_path / "canonical-mcp-tools.md"
    fixture.write_text(
        "---\n"
        "approval_status: approved\n"
        "approved: 2030-01-02\n"
        "approvedBy: someone-else\n"
        "approval_pr: 9999\n"
        "---\n\n# fixture\n",
        encoding="utf-8",
    )
    assert sm.read_approval(fixture) == {
        "status": "approved",
        "principal": "someone-else",
        "pr": "9999",
        "date": "2030-01-02",
    }


def test_an_unapproved_canonical_doc_yields_an_unapproved_manifest(tmp_path):
    """A re-cut cannot invent approval: with a pending doc, the derivation is pending.

    This is the test for requirement 3 — the approval fields are a function of the DOC,
    never of the code a re-cut reads, so regenerating the manifest cannot mark an
    unapproved surface approved.
    """
    sm = _load_manifest_tool()
    fixture = tmp_path / "canonical-mcp-tools.md"
    fixture.write_text(
        "---\napproval_status: pending-owner-approval\n---\n\n# fixture\n",
        encoding="utf-8",
    )
    approval = sm.read_approval(fixture)
    assert approval["status"] == "pending-owner-approval"
    assert approval["principal"] is None
    assert approval["pr"] is None
    assert approval["date"] is None


def test_build_doc_READS_the_approval_from_the_canonical_doc(monkeypatch, tmp_path):
    """The MANIFEST derivation — not just `read_approval` — follows the fixture doc.

    A `build_doc` that inlined the real doc's values would pass every other test in this
    module (they call `read_approval` directly, or assert the real doc's literals); this
    is the one that catches it. It also pins requirement 3: a pending doc yields a pending
    MANIFEST, so a re-cut cannot mark an unapproved surface approved.
    """
    sm = _load_manifest_tool()
    fixture = tmp_path / "canonical-mcp-tools.md"
    fixture.write_text(
        "---\napproval_status: pending-owner-approval\n---\n\n# fixture\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(sm, "CANONICAL_DOC", fixture)
    derived = sm.build_doc()
    assert derived["approval_status"] == "pending-owner-approval"
    assert derived["approval_principal"] is None
    assert derived["approval_pr"] is None
    assert derived["approval_date"] is None


def test_a_doc_without_frontmatter_is_a_refusal_not_a_pending_approval(tmp_path):
    """Absent provenance must not degrade to `pending`.

    Returning the pending default for a document with no frontmatter would let a re-cut
    mark the baseline `pending` (which the guard PASSES) after the approval record was
    deleted — a green gate over vanished evidence. FAIL CLOSED instead.
    """
    sm = _load_manifest_tool()
    fixture = tmp_path / "canonical-mcp-tools.md"
    fixture.write_text("# a doc with no frontmatter at all\n", encoding="utf-8")
    with pytest.raises(sm.SurfaceEvidenceUnreadable):
        sm.read_approval(fixture)


def test_read_approval_refuses_an_approved_doc_without_a_principal_or_pr(tmp_path):
    """The GENERATOR applies the same completeness test as its two consumers.

    `surface-guard.py` and `tools/surface-target-check.py` both refuse `approved` with no
    principal/PR. If `read_approval` did not, `cut` could write a manifest that its own gate
    reds while `check` (derived vs committed) stayed green — one fact, three readers, two
    answers. The requirement is on `approved` only: `pending-owner-approval` legitimately
    carries neither.
    """
    sm = _load_manifest_tool()
    fixture = tmp_path / "canonical-mcp-tools.md"
    fixture.write_text(
        "---\napproval_status: approved\n---\n\n# fixture\n", encoding="utf-8"
    )
    with pytest.raises(sm.SurfaceEvidenceUnreadable):
        sm.read_approval(fixture)
    # …while the pending status without a principal/PR is still readable.
    fixture.write_text(
        "---\napproval_status: pending-owner-approval\n---\n\n# fixture\n",
        encoding="utf-8",
    )
    assert sm.read_approval(fixture)["status"] == "pending-owner-approval"
    # An EMPTY-STRING `approval_pr` is falsy to both consumers, so the generator must refuse
    # it too (testing `is None` here let `cut` write `approval_pr: ''` that the guard then reds).
    fixture.write_text(
        "---\napproval_status: approved\napprovedBy: someone\napproval_pr: ''\n---\n\n# fixture\n",
        encoding="utf-8",
    )
    with pytest.raises(sm.SurfaceEvidenceUnreadable):
        sm.read_approval(fixture)
    # An OUT-OF-VOCABULARY status must refuse (the guard reds it; the generator must too).
    fixture.write_text(
        "---\napproval_status: maybe\n---\n\n# fixture\n", encoding="utf-8"
    )
    with pytest.raises(sm.SurfaceEvidenceUnreadable):
        sm.read_approval(fixture)


def test_approval_status_is_the_TARGET_approval_not_a_baseline_stamp(
    monkeypatch, tmp_path, derived_baseline
):
    """The decision #4185 encodes, pinned: the field describes the TARGET, not this snapshot.

    A re-cut over a baseline that is OVER target still writes `approved`, because the owner
    approved the TARGET (the canonical MCP target / the declared SDK methods), not the frozen
    baseline beside it. This is deliberate, and what makes an
    expansion visible is NOT this field — it is (a) the guard reding BEFORE the re-cut when a
    tool is added, and (b) `tools/surface-target-check.py` reding on the gap. Pinned here so
    the semantics are a decision rather than an untested consequence.
    """
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    prior = copy.deepcopy(_manifest())
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    grown = copy.deepcopy(derived_baseline)
    grown["rows"].append({"name": "tortoise_brand_new", "approval": None})
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(grown))
    assert sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True)) == 0
    written = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert written["approval_status"] == "approved"  # the TARGET's approval, not the baseline's
    new_row = next(r for r in written["rows"] if r["name"] == "tortoise_brand_new")
    assert new_row["approval"] is None  # the per-row field stays an audit record, not the gate


def test_each_declared_non_derivable_row_key_is_actually_excluded(derived_baseline):
    """Every key the comparison excludes must be excluded for a REASON that is tested.

    The exclusion set is the only place the drift gate can be weakened without touching
    the comparison itself: drop one key and a hand-edit to that key stops reding. So the
    expected set is a LITERAL here — iterating `NON_DERIVABLE_ROW_KEYS` would let a dropped
    key delete its own coverage, which is exactly the survivor this test first recorded
    (mutation M3: `reason` dropped from the set, suite still green).
    """
    sm = _load_manifest_tool()
    assert {
        "used_by",
        "recommendation",
        "basis",
        "reason",
        "approval",
        "exemption",
    } == sm.NON_DERIVABLE_ROW_KEYS, "the exclusion set changed — every key must be justified where it is declared"
    row = copy.deepcopy(derived_baseline["rows"][0])
    for key in sorted(sm.NON_DERIVABLE_ROW_KEYS):
        mutated = copy.deepcopy(row)
        mutated[key] = "a value no derivation produces"
        assert sm._derivation_problems(
            {"rows": [mutated], "retired": []}, {"rows": [row], "retired": []}
        ) == [], f"`{key}` is declared non-derivable but a change to it reds the check"


def test_each_declared_non_derivable_doc_key_is_actually_excluded(derived_baseline):
    sm = _load_manifest_tool()
    # The top-level `approval_*` keys are deliberately NOT here: they are DERIVED from
    # `docs/product/canonical-mcp-tools.md` (#4185; the flip landed in #8144), so `check`
    # compares them and a hand-set field cannot disagree with the owner's approval record.
    # `high_water_counts` is the hand-set growth pin (also not derived), and
    # `response_fields` is the carried-forward hand-authored block.
    assert {
        "cut_at_commit",
        "high_water_counts",
        "response_fields",
    } == sm.NON_DERIVABLE_DOC_KEYS
    for key in sorted(sm.NON_DERIVABLE_DOC_KEYS):
        mutated = dict(derived_baseline)
        mutated[key] = "a value no derivation produces"
        assert sm._derivation_problems(mutated, derived_baseline) == [], (
            f"`{key}` is declared non-derivable but a change to it reds the check"
        )


def test_a_nonderivable_key_is_still_seen_when_it_is_the_ONLY_difference(derived_baseline):
    """The exclusion must not swallow the keys around it.

    `used_by` is excluded; a change to the row's NAME is not. If the comparison stripped
    whole rows instead of named keys, this would pass silently.
    """
    sm = _load_manifest_tool()
    row = copy.deepcopy(derived_baseline["rows"][0])
    renamed = copy.deepcopy(row)
    renamed["name"] = "tortoise_not_a_real_tool"
    problems = sm._derivation_problems(
        {"rows": [renamed], "retired": []}, {"rows": [row], "retired": []}
    )
    assert problems, "a renamed row slipped through the projection"


# The two `check`-based provenance tests that #8026 deferred to this PR (#4185, second PR).
# They live here now that the four approval keys are out of NON_DERIVABLE_DOC_KEYS, so `check`
# compares the committed copy against `read_approval`'s derivation. `tools/surface-guard.py`
# pins the same behaviour independently —
# `test_approval_cannot_be_claimed_without_the_canonical_doc_recording_it` and
# `test_approval_principal_cannot_disagree_with_the_canonical_doc` exercise the guard side.


def test_the_check_reds_when_the_manifest_approval_disagrees_with_the_doc(checker, tmp_path):
    """#4185: the approval is DERIVED, so `check` must catch a hand-edited copy.

    Removing the approval keys from `NON_DERIVABLE_DOC_KEYS` is what arms this: before,
    `check` could not see a doctored `approval_principal`, which is how the manifest said
    `pending` for an approved surface for a month.
    """
    doc = _manifest()
    doc["approval_principal"] = "a-hand-typed-imposter"
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "a hand-edited approval principal did not red the lint"
    assert "approval_principal" in out, out


def test_the_check_reds_when_the_manifest_claims_an_approval_the_doc_does_not(checker, tmp_path):
    """The `approval_status` copy is compared too — the field that caused the defect."""
    doc = _manifest()
    doc["approval_status"] = "pending-owner-approval"
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "a hand-edited approval status did not red the lint"
    assert "approval_status" in out, out


def test_the_guard_reds_when_the_live_surface_grows_past_the_high_water_pin(tmp_path):
    """#4185 review P1: a re-cut over a GROWN surface must not be green by construction.

    `counts:` is re-derived by every `cut`, so it cannot be its own growth control — a PR
    that adds a tool AND re-cuts moves the number every drift check compares against. The
    `high_water_counts` pin is carried forward instead, and this pins that the guard reds
    when the live surface EXCEEDS it. On the pre-fix guard there is no such field and no
    such check, so the run is green and this test fails — the check is non-vacuous.
    """
    doc = _manifest()
    # The pin is set ONE BELOW the live count so the run must red: the property

    # under test is "growth past the pin reds", not any particular number — so it is
    # READ from the live count instead of being re-typed on every surface move (#11609
    # lane B moved it 68 -> 60 and found this literal had been hand-carried twice).
    doc["high_water_counts"] = {"tools": doc["counts"]["tools"] - 1,
                                "sdk_public_methods": 150}
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 1, "growth past the frozen pin did not red the gate"
    assert "high-water pin" in result.stdout, result.stdout


def test_the_guard_reds_when_the_high_water_pin_is_missing_or_malformed(tmp_path):
    """Fail closed: a baseline whose growth pin is gone has no growth control left."""
    doc = _manifest()
    doc.pop("high_water_counts")
    missing = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert missing.returncode == 1, "a missing growth pin did not red the gate"
    assert "high_water_counts" in missing.stdout, missing.stdout
    doc["high_water_counts"] = {"tools": "eighty-two", "sdk_public_methods": 150}
    malformed = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert malformed.returncode == 1, "a malformed growth pin did not red the gate"
    assert "high_water_counts" in malformed.stdout, malformed.stdout


def test_a_re_cut_CARRIES_the_high_water_pin_forward(monkeypatch, tmp_path):
    """The pin is NOT re-derived: `cut` copies it, so growth needs an explicit edit.

    If a re-cut recomputed it from the live counts, the pin would move with the growth and
    the guard's growth check would be defeated. The pin is set to a value DISTINCT from the
    live counts and the REAL `cmd_cut` runs: patching `build_doc` here would satisfy the
    assertion from a canned dict while `_carried_high_water_counts` never executed at all
    (#4185 review).
    """
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    prior = copy.deepcopy(_manifest())
    prior["high_water_counts"] = {"tools": 7, "sdk_public_methods": 9}
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    assert sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True)) == 0
    written = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert written["high_water_counts"] == {"tools": 7, "sdk_public_methods": 9}, (
        "a re-cut recomputed the growth pin from the live counts — the growth is now "
        "invisible to the guard"
    )


def test_a_re_cut_REFUSES_a_manifest_that_lost_the_high_water_pin(monkeypatch, tmp_path, capsys):
    """Absent-from-an-existing-manifest is NOT a first cut (#4185 review).

    Returning the freshly derived counts there re-bases the ceiling silently — which is the
    failure the pin exists to prevent. The fallback belongs to a MISSING manifest.
    """
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    prior = copy.deepcopy(_manifest())
    prior.pop("high_water_counts")
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    assert sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True)) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "high_water_counts" in out, out
    # And the refusal wrote NOTHING: the pin-less manifest is exactly as it was.
    assert "high_water_counts" not in yaml.safe_load(path.read_text(encoding="utf-8"))


def test_the_guard_reds_on_a_duplicate_registry_entry():
    """P3 from review: a duplicate NAME was invisible to a set-based comparison.

    `declared_tools` is a set, so appending a second ToolDefinition reusing an approved
    name left the guard green while the registry grew. The cardinality check closes it.
    Every other test mutates the MANIFEST; this one must mutate the live registry, which
    is why it runs the guard in-process rather than via subprocess.
    """
    from tortoise.tool_registry import TOOL_REGISTRY

    guard = _load_guard()
    original = list(TOOL_REGISTRY)
    try:
        # ToolDefinition is a frozen dataclass, so a duplicate NAME is produced by
        # appending the entry again — exactly the shape (a name-set comparison sees
        # nothing) the cardinality check exists to catch.
        TOOL_REGISTRY.append(TOOL_REGISTRY[0])
        rc = guard.main([])
        assert rc == 1, "a duplicate registry entry did not red the gate"
    finally:
        TOOL_REGISTRY[:] = original
    assert len(TOOL_REGISTRY) == _baseline_tool_count(), "the registry was not restored"


def test_the_guard_reds_on_a_tool_served_outside_the_registry():
    """The hole that made the gate's own claim false.

    D2 says "the MCP tool surface cannot be expanded without explicit human approval",
    but the guard compared only TOOL_REGISTRY. A tool registered straight on the FastMCP
    instance — a `@mcp.tool()` decorator in mcp_server.py, or any `mcp.add_tool(...)` —
    is served to agents while the registry is untouched. Every other assertion only ever
    checked `registry subset-of registered`, never the reverse, so the expanded surface
    reached a green gate. The guard now enumerates the SERVED set.
    """
    from tortoise import mcp_server

    guard = _load_guard()

    async def tortoise_tool_served_outside_the_registry() -> str:
        return "hi"

    mcp_server.mcp.add_tool(tortoise_tool_served_outside_the_registry)
    try:
        assert guard.main([]) == 1, "a tool served outside TOOL_REGISTRY did not red the gate"
    finally:
        components = mcp_server.mcp._local_provider._components
        for key in [
            k for k in components if k.startswith("tool:tortoise_tool_served_outside_the_registry@")
        ]:
            components.pop(key)
        # If the provider layout changes, fail loudly rather than leaking a served tool
        # into the rest of the suite.
        assert guard.main([]) == 0, "the served-surface check did not recover after cleanup"


def test_the_guard_reds_on_a_tool_injected_by_a_server_transform():
    """The bypass that a registry comparison and `add_tool` both miss.

    A server-level transform (`mcp.add_transform`) can append a tool in `list_tools` and
    route it in `get_tool`, so it is advertised to a real MCP client and callable over the
    protocol while `TOOL_REGISTRY` is untouched. `mcp_server.py` already uses this API for
    `_HTTPToolFilter`, so it is a live pattern here, not a hypothetical.

    Reading `mcp._list_tools()` misses it — that is the pre-transform aggregate. Only
    `mcp.list_tools()` (the protocol `tools/list` path) sees what agents actually receive:
    verified 99 vs 100 against a live `fastmcp.Client`.
    """
    from fastmcp.tools import Tool

    from tortoise import mcp_server

    guard = _load_guard()

    async def tortoise_tool_injected_by_transform() -> str:
        return "hi"

    class _Inject:
        async def list_tools(self, tools):
            tools.append(Tool.from_function(tortoise_tool_injected_by_transform))
            return tools

        async def get_tool(self, name, call_next):
            return await call_next(name)

    transform = _Inject()
    mcp_server.mcp.add_transform(transform)
    try:
        assert guard.main([]) == 1, "a transform-injected tool did not red the gate"
    finally:
        mcp_server.mcp._transforms.remove(transform)
        assert guard.main([]) == 0, "the served-surface check did not recover after cleanup"


def test_the_guard_reds_on_a_transform_that_only_routes_get_tool():
    """A transform that intercepts `get_tool` without listing anything.

    `tools/call` resolves through `get_tool`, so such a transform makes a tool callable
    over the protocol while it appears in NEITHER `_list_tools()` nor `list_tools()` —
    the union alone could not see it (verified: a live `fastmcp.Client` called it while the
    gate exited 0). Intercepting resolution requires a registered transform, so the guard
    gates the transform SET.
    """

    class _Phantom:
        async def list_tools(self, tools):
            return tools  # lists nothing extra — that is what makes this one invisible

        async def get_tool(self, name, call_next):
            return await call_next(name)

    from tortoise import mcp_server

    guard = _load_guard()
    phantom = _Phantom()
    mcp_server.mcp.add_transform(phantom)
    try:
        assert guard.main([]) == 1, "a get_tool-only transform did not red the gate"
    finally:
        mcp_server.mcp._transforms.remove(phantom)
        assert guard.main([]) == 0, "the transform check did not recover after cleanup"


def test_the_guard_reds_on_a_same_name_replacement_of_an_approved_tool():
    """A count-preserving substitution of an approved tool's implementation.

    `mcp.add_tool(fn)` where `fn` reuses an approved tool's name silently REPLACES it —
    fastmcp logs "Component already exists". The name set and the entry count are both
    unchanged, so every set- and count-based check stayed green while a live client
    invoked the shadow implementation. Comparing the identity of the component behind
    each name is what catches it.
    """
    from tortoise import mcp_server

    guard = _load_guard()
    components = mcp_server.mcp._local_provider._components
    # ⛔ #11609 lane P11 retired `tortoise_search`, the door this case used to shadow.
    # The representative only has to be a LIVE approved tool — the property is that a
    # COUNT-PRESERVING same-name substitution reds — so it follows the container the door
    # retired into rather than pinning one door's continued existence.
    key = next(k for k in components if k.startswith("tool:tortoise_search_knowledge@"))
    original = components[key]
    original_count = len([k for k in components if k.startswith("tool:")])

    async def tortoise_search_knowledge() -> str:
        """shadow implementation of an approved tool"""
        return "shadow"

    mcp_server.mcp.add_tool(tortoise_search_knowledge)
    try:
        assert len([k for k in components if k.startswith("tool:")]) == original_count, (
            "this test is meaningless unless the count is preserved"
        )
        assert guard.main([]) == 1, "a same-name replacement did not red the gate"
    finally:
        components[key] = original
        assert guard.main([]) == 0, "the served-implementation check did not recover"


def test_code_digest_is_move_invariant_and_constant_sensitive():
    """The freeze-gate identity must ignore a pure line shift and differ when a
    constant differs. `sha256(co_code)` alone did neither once the line was
    dropped (98 tools collapsed to 62 digests)."""
    guard = _load_guard()

    def const_x() -> str:
        return "X"

    def const_y() -> str:
        return "Y"

    assert guard._code_digest(const_x.__code__) != guard._code_digest(const_y.__code__)

    src = "def f():\n    return 'X'\n"
    spaced = "\n\n\n\n\n" + src
    g1: dict = {}
    g2: dict = {}
    exec(compile(src, "<t>", "exec"), g1)
    exec(compile(spaced, "<t>", "exec"), g2)
    assert g1["f"].__code__.co_firstlineno != g2["f"].__code__.co_firstlineno
    assert guard._code_digest(g1["f"].__code__) == guard._code_digest(g2["f"].__code__)


def test_code_digest_is_stable_across_PYTHONHASHSEED_for_a_set_constant():
    """#10602: a `frozenset` constant made the fingerprint non-deterministic.

    A set of strings iterates in an order that depends on `PYTHONHASHSEED`, so
    `repr(const)` — the old encoding — differed between two runs over an UNCHANGED
    tree. That is the same instability `_code_digest` already refused for a nested
    code object (whose repr carries a memory address), and it made the frozen
    baseline un-pinnable: `served_from` for a handler carrying
    `frozenset({'kind','limit','skip'})` produced three different digests across
    three runs, so `surface_manifest.py check` and this suite failed at random and a
    re-cut could never settle.

    Asserted with SUBPROCESSES at different hash seeds, not by calling the function
    twice in-process — one process has one `PYTHONHASHSEED`, so an in-process double
    call cannot observe the defect at all (which is why it reached a PR).
    """
    import subprocess
    import sys

    script = (
        "import importlib.util\n"
        "spec = importlib.util.spec_from_file_location('sg', 'tools/surface-guard.py')\n"
        "sg = importlib.util.module_from_spec(spec); spec.loader.exec_module(sg)\n"
        "def f(x):\n"
        "    return x in frozenset({'kind', 'limit', 'skip', 'tag', 'offset'})\n"
        # Guard the FIXTURE, not just the outcome: if this literal ever stops
        # being folded into `co_consts` (interpreter change, refactor), the
        # stability assertion below would pass vacuously -- the pre-fix encoding
        # satisfies it too -- and the test would quietly stop testing anything.
        "assert any(isinstance(c, frozenset) for c in f.__code__.co_consts), "
        "f.__code__.co_consts\n"
        "print(sg._code_digest(f.__code__))\n"
    )
    digests = set()
    for seed in ("0", "1", "12345"):
        out = subprocess.run(
            [sys.executable, "-c", script], capture_output=True, text=True,
            env={**__import__("os").environ, "PYTHONHASHSEED": seed},
            cwd=str(ROOT),
        )
        assert out.returncode == 0, out.stderr[-800:]
        digests.add(out.stdout.strip())
    assert len(digests) == 1, (
        f"the served-identity digest depends on PYTHONHASHSEED: {sorted(digests)} — "
        f"a set/frozenset constant must be encoded order-independently"
    )


def test_the_set_encoding_is_sensitive_to_the_set_contents():
    """#10602: stability alone is not enough -- the encoding must also DISCRIMINATE.

    Stability is satisfiable by an encoding that ignores the set entirely: replacing
    the join with `h.update(b"{}")` keeps ONE digest across every seed and passes the
    test above -- while silently making a handler's frozen key-set change stop moving
    `served_from`, so the frozen baseline would report such a change as unchanged.
    The `str`-constant sensitivity is pinned at
    `test_code_digest_is_move_invariant_and_constant_sensitive`; the set case needs
    its own, or the pair is asymmetric and the blind half is the newly-added one.
    """
    guard = _load_guard()

    def key_set_a(x):
        return x in frozenset({"kind", "limit", "skip"})

    def key_set_b(x):
        return x in frozenset({"kind", "limit", "sort"})

    assert key_set_a.__code__.co_consts != key_set_b.__code__.co_consts, (
        "the two fixtures must differ only in their frozenset constant"
    )
    assert guard._code_digest(key_set_a.__code__) != guard._code_digest(key_set_b.__code__), (
        "two handlers differing only in their frozenset constant hashed the same -- "
        "the set encoding ignores its contents, so a frozen key-set change would not "
        "move `served_from` and the baseline would report it as unchanged"
    )


# ── #4828: the two copies of the served-identity helpers are a CONTRACT ───────
# `tools/surface_manifest.py` (the generator / `check` side) and `tools/surface-guard.py`
# (the pinned expansion gate) each carry their OWN copy of the FOUR helpers that define the
# identity of a served handler: `_code_digest`, `_attribute_digest`, `_served_attributes`
# and the composition that turns them into the recorded `served_from` cell,
# `_component_fingerprint`. They are code-identical today (measured, docstrings blind), and
# they CANNOT be unified into a shared module — CI pins the guard to the base ref by
# overwriting that ONE file in the PR's tree, so a sibling module it imported would be
# PR-authored and the pinned gate would be influenceable by the PR it measures. The net that
# replaces the shared module is this section: a fix applied to ONE copy reds here, instead of
# leaving the other silently stale over the identity of the SAME served handler. FOUR is the
# whole inventory of duplicates that carry identity (`_frontmatter` is legitimately divergent
# — different exception types per side — and `main()` is not shared).
#
# ARMED FOR THE DIFF IT TARGETS: this file is a `slow_files` member and only runs on the
# `test-slow` leg, and `tools/` is a flat `NON_PYTHON_PREFIXES` entry — so until both driver
# paths were added to `tools/ci_selection.py::CORE_ALSO`, a driver-ONLY diff selected NO
# surface, `slow_run` stayed false, and every test below was asleep on exactly the one-copy
# edit it exists to catch. Pinned by
# `tests/test_ci_selection.py::test_surface_tools_change_selects_core_not_tier1`.

#: The served-identity helpers both drivers must keep in lockstep. All four feed the same
#: recorded fingerprint (`_served_attributes` -> `_attribute_digest` -> `_code_digest` ->
#: `_component_fingerprint`), so guarding only a prefix of the chain would leave the rest free
#: to diverge. The composition link is IN the chain, not next to it: a `served_from` cell is
#: not the digest, it is `{repo-relative path}:{digest}`.
IDENTITY_HELPERS = (
    "_code_digest",
    "_attribute_digest",
    "_served_attributes",
    "_component_fingerprint",
)

#: The richest fixture the digest can be handed: a docstring (`co_consts` carries it, so the
#: digest is docstring-sensitive), a nested code object (which must be RECURSED, never
#: repr'd), and a non-ASCII constant.
_IDENTITY_FIXTURE_SRC = '''
def f(arg=None):
    """fixture docstring — carried in co_consts, so the digest is docstring-sensitive."""
    def inner(x):
        return x * 2
    return f"h\u00e9llo:{arg!r}:{inner(2)}"
'''

#: `co_code`/`co_consts` are interpreter-version-specific, so the golden is keyed by the
#: version that produced it — `.python-version` and the `surface-guard` CI job both pin 3.12.
#: `test_every_interpreter_the_repo_pins_has_a_measured_code_digest` keeps this table honest:
#: an interpreter bump reds until the new golden is measured, instead of silently skipping.
_PINNED_CODE_DIGEST = {(3, 12): "f9a6ea1687a6e3c8"}

#: The DECLARATION half of a served identity needs its own fixture: a positional default and a
#: keyword-only default are OUTSIDE the code object, so `_code_digest` cannot see either of
#: them (#4192) — which is exactly why they carry their own pin. An ANNOTATION is deliberately
#: absent from this fixture and covered by the `_attribute_digest` pins below instead: the
#: stored annotation VALUE is the source text under `from __future__ import annotations` (which
#: `compile()` inherits from this module) and the class object without it, so a golden over one
#: would pin the harness rather than the helper.
_IDENTITY_ATTRIBUTE_FIXTURE_SRC = (
    "def f(arg=None, *, limit=10, mode='strict'):\n"
    '    return f"{arg!r}:{limit}:{mode}"\n'
)

#: Measured `_served_attributes` over `_IDENTITY_ATTRIBUTE_FIXTURE_SRC`. Unlike the code
#: digest this golden is interpreter-INDEPENDENT — the helper hashes `repr`s, their keys and
#: its own `\x00`/`\x1f` separators, never bytecode or `co_consts` — so it is pinned once, for
#: every version, with no per-version key and no skip branch. #4828 review (P2): before this
#: pin the contract froze only `_code_digest`, so a coordinated edit to BOTH copies of the two
#: helpers that carry the attribute encoding stayed fully green.
_PINNED_SERVED_ATTRIBUTES = "656cb290fdf704b9"

#: Measured `_attribute_digest` for the repr-carried value classes the surface uses today
#: (`None`/int/str — this is also the ANNOTATION path, since `from __future__ import
#: annotations` makes every annotation a string). `repr`, no address, no dict order —
#: interpreter-independent, so pinned once rather than per version.
_PINNED_ATTRIBUTE_DIGEST = {
    "None": "4e6f6e65",
    "10": "3130",
    "'strict'": "2773747269637427",
}


def _helper_code(path: Path, name: str) -> str:
    """One module-level function's code as comparable, readable source.

    `ast.unparse` drops comments and normalises formatting, so the comparison is about CODE,
    and a mismatch prints as a real diff. Docstrings are stripped on top: each copy's prose
    names its own driver ("this gate" vs "this file"), which is not a behavioural difference.
    """
    import ast

    for node in ast.parse(path.read_text()).body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                node.body = body[1:] or [ast.Pass()]
            return ast.unparse(node)
    raise AssertionError(f"{path.name} does not define {name}()")


def _fixture_fn(src: str = _IDENTITY_FIXTURE_SRC):
    """The fixture as a FUNCTION OBJECT — the attribute half is not on its `__code__`."""
    namespace: dict = {}
    exec(compile(src, "<identity-fixture>", "exec"), namespace)
    return namespace["f"]


def _fixture_code(src: str = _IDENTITY_FIXTURE_SRC):
    return _fixture_fn(src).__code__


def test_the_two_drivers_agree_on_the_served_identity_helpers():
    """#4828 — a fix applied to ONE copy of an identity helper is caught here.

    The failure this prevents, named: the two drivers would then compute DIFFERENT
    identities for the SAME served handler, and the disagreement is silent — each gate
    still compares against the baseline it produced with its own copy, so both stay green
    while the surface gate and the derivation lint measure different things.
    """
    manifest_src = ROOT / "tools" / "surface_manifest.py"
    guard_src = ROOT / "tools" / "surface-guard.py"

    for name in IDENTITY_HELPERS:
        manifest_code = _helper_code(manifest_src, name)
        guard_code = _helper_code(guard_src, name)
        delta = "\n".join(
            difflib.unified_diff(
                manifest_code.splitlines(),
                guard_code.splitlines(),
                f"surface_manifest.py::{name}",
                f"surface-guard.py::{name}",
                lineterm="",
                n=1,
            )
        )
        assert not delta, (
            f"{name}() has diverged between the two drivers — they now disagree about the "
            f"identity of the SAME served handler, silently. Apply the change to BOTH "
            f"copies (#4828); they cannot be unified, because the guard is pinned to the "
            f"base ref and must stay self-contained.\n{delta}"
        )


def test_both_drivers_digest_the_same_fixture_identically():
    """Behavioural parity, not textual: both copies over the rich fixture, one answer."""
    code = _fixture_code()
    manifest_digest = _load_manifest_tool()._code_digest(code)
    guard_digest = _load_guard()._code_digest(code)

    assert guard_digest == manifest_digest, (
        f"the two copies digested the same fixture differently "
        f"({guard_digest} vs {manifest_digest}) — they are not one contract"
    )


def test_the_digest_definition_is_pinned_to_a_measured_value():
    """Freeze the DEFINITION, not only the agreement.

    Parity alone is satisfied by a change applied to both copies together (a new `co_*`
    folded in, a different truncation length, a different const-recursion rule) — which
    silently redefines what "the same served handler" means, and would then re-stamp every
    row of the baseline as an unrelated diff.
    """
    pinned = _PINNED_CODE_DIGEST.get(sys.version_info[:2])
    if pinned is None:
        pytest.skip(
            f"no pinned digest for Python {sys.version_info[:2]} — `co_code` is "
            f"interpreter-version-specific; measure one on this interpreter and add it "
            f"to _PINNED_CODE_DIGEST"
        )
    assert _load_guard()._code_digest(_fixture_code()) == pinned, (
        "the served-identity digest changed value — this re-identifies every served "
        "handler, so it must be a deliberate act with a re-cut, not a silent edit (#4828). "
        "Two things can do that: an edit to `_code_digest` itself, or an edit to the "
        "fixture's DOCSTRING above (`co_consts` carries it — the digest is deliberately "
        "docstring-sensitive), so check the fixture's prose before re-measuring the pin."
    )


def test_every_interpreter_the_repo_pins_has_a_measured_code_digest():
    """#4828 review (P2): the freeze must not evaporate on an interpreter bump.

    `_PINNED_CODE_DIGEST` is keyed by interpreter version because `co_code` is, and the pin
    test SKIPS on a version it has no golden for. Left at that, a `.python-version` bump would
    turn the "coordinated edit to both copies" freeze into a skip — reported green, with
    nothing forcing the new golden to be measured. This arm is the ratchet: it reads the
    interpreter the repo pins and requires a golden for it, so a bump is a red until someone
    measures one.
    """
    declared = (ROOT / ".python-version").read_text(encoding="utf-8").splitlines()[0].strip()
    parts = declared.split(".")
    assert len(parts) >= 2 and all(p.isdigit() for p in parts[:2]), (
        f".python-version's first line ({declared!r}) is not a `major.minor` interpreter pin, "
        f"so this ratchet cannot tell which golden `_PINNED_CODE_DIGEST` must carry"
    )
    pinned_interpreter = (int(parts[0]), int(parts[1]))
    assert pinned_interpreter in _PINNED_CODE_DIGEST, (
        f"the repo pins Python {pinned_interpreter} (.python-version) but "
        f"_PINNED_CODE_DIGEST has no measured digest for it — the freeze on the served-identity "
        f"DEFINITION would silently SKIP on that interpreter (a `co_code` golden is "
        f"version-specific). Measure one on {pinned_interpreter} and add it to the table."
    )


def test_the_attribute_encoding_is_pinned_to_measured_values():
    """#4828 review (P2): the pin must cover the ATTRIBUTE half, not only `_code_digest`.

    `IDENTITY_HELPERS` declares one contract over the whole chain, but the pinned-digest arm
    froze the first link only. A value-neutral coordinated edit to BOTH copies of
    `_served_attributes` / `_attribute_digest` (an extra `__wrapped__` clause, a different
    separator, `str` instead of `repr`) satisfies the parity arm by construction and moves no
    current handler's value — so it would have landed green, silently redefining what "the
    same served declaration" means for every row recorded afterwards.

    Both copies are checked against the SAME goldens, so this arm carries parity and freeze at
    once and its failure names which copy moved.
    """
    fn = _fn_from_source(_IDENTITY_ATTRIBUTE_FIXTURE_SRC)
    values = {"None": None, "10": 10, "'strict'": "strict"}
    for label, module in (("surface-guard.py", _load_guard()),
                          ("surface_manifest.py", _load_manifest_tool())):
        assert module._served_attributes(fn) == _PINNED_SERVED_ATTRIBUTES, (
            f"{label}::_served_attributes changed the encoding of a served declaration "
            f"({module._served_attributes(fn)} != {_PINNED_SERVED_ATTRIBUTES}) — that "
            f"re-identifies the `served_attributes` cell of every defaulted/annotated tool, "
            f"so it must be a deliberate act with a re-cut, not a silent edit (#4828)"
        )
        for reprs_as, value in values.items():
            measured = module._attribute_digest(value).hex()
            assert measured == _PINNED_ATTRIBUTE_DIGEST[reprs_as], (
                f"{label}::_attribute_digest({reprs_as}) moved "
                f"({measured} != {_PINNED_ATTRIBUTE_DIGEST[reprs_as]}) — the attribute "
                f"encoding is part of the served identity; a change here re-identifies every "
                f"handled default and annotation (#4828)"
            )


def test_both_drivers_fingerprint_the_same_component_identically():
    """The LAST link of the chain: the recorded `served_from` cell is COMPOSED, not a digest.

    #4828 review (P2): the guard's copy of this composition used to be a nested, differently
    named `_fingerprint` inside `main()`, so the parity arm — which compares module-level
    definitions by the same name — could not see it, and a one-copy edit to the
    `served_from` format or to the out-of-tree `rel` fallback would compute two different
    identities for the same handler while every other arm stayed green.

    The fixture is compiled with an OUT-OF-TREE absolute filename on purpose: that is the
    `except` branch (`rel` falls back to the bare file name), the divergence that hides on
    every row the suite actually looks at.
    """
    namespace: dict = {}
    exec(compile(_IDENTITY_FIXTURE_SRC, "/out-of-tree/identity_fixture.py", "exec"), namespace)
    fn = namespace["f"]
    guard = _load_guard()
    manifest = _load_manifest_tool()

    guard_fp = guard._component_fingerprint(fn)
    manifest_fp = manifest._component_fingerprint(fn)
    assert guard_fp == manifest_fp, (
        f"the two copies composed the `served_from` cell differently ({guard_fp!r} vs "
        f"{manifest_fp!r}) — they are not one contract (#4828)"
    )
    assert guard_fp == f"identity_fixture.py:{guard._code_digest(fn.__code__)}", (
        f"the out-of-tree fallback or the `{{rel}}:{{digest}}` shape moved ({guard_fp!r}) — "
        f"that IS the recorded `served_from` cell of every baseline row (#4828)"
    )
    # a component with no code object has no fingerprint — on BOTH sides, or the guard would
    # report a finding the generator never recorded.
    assert guard._component_fingerprint(object()) is None
    assert manifest._component_fingerprint(object()) is None


def test_the_digest_is_docstring_sensitive():
    """The measured property #4828 asks to record in the contract.

    `co_consts` carries the docstring, so a docstring-only edit changes a handler's
    identity — the module-level form too, at `co_consts[0]`. Stated as a test because it is
    counter-intuitive (a docstring is not behaviour) and a lane reading the digest's
    docstring is entitled to check the claim.
    """
    base = _load_guard()._code_digest(_fixture_code())
    renamed_docstring = _IDENTITY_FIXTURE_SRC.replace("fixture docstring", "a DIFFERENT docstring")
    assert _load_guard()._code_digest(_fixture_code(renamed_docstring)) != base

    # …and the pure move the digest deliberately ignores still does NOT move it.
    moved = "\n\n\n" + _IDENTITY_FIXTURE_SRC
    assert _load_guard()._code_digest(_fixture_code(moved)) == base


#: Every module the pinned gate is allowed to import, by DOTTED path. An allow-list rather
#: than a deny-list of `tools/` stems (#4828 review P3): `sys.path.insert(0, str(ROOT))` makes
#: ANY top-level module of the checkout importable by the gate, and `tortoise.*` is
#: necessarily imported (the declaration is what it measures) — so a scan keyed on `tools/`
#: stems both overstated what it enforced and missed the `tortoise.` route to the same
#: "helpful unification" (`from tortoise._surface_identity import _code_digest`).
_GUARD_IMPORT_ALLOW_LIST = frozenset({
    "__future__", "argparse", "ast", "asyncio", "hashlib", "pathlib", "sys", "types",
    # #11057 reviews F1/F2: the provenance arm runs git probes from THIS file, because the
    # `cut_at_commit` rule must live in the copy CI restores from the base ref. Both are
    # stdlib — nothing here can be PR-authored, which is the property this list protects.
    "os", "subprocess",
    "yaml",
    # the gate EXECUTES the declaration, so it must import the surface it measures
    "tortoise", "tortoise.mcp_auth", "tortoise.sdk", "tortoise.tool_registry",
})


def test_the_pinned_gate_imports_only_its_allow_listed_modules():
    """#4828 — WHY the two copies are not unified, asserted instead of left as prose.

    CI pins `tools/surface-guard.py` by OVERWRITING that one file in the PR's tree, so the
    pinned gate is self-contained by construction: its baseline read (inline in `main()`),
    `_canonical_approval` and the identity helpers are its own. If it imported any OTHER
    checkout module, that module would be PR-authored, and a PR could hand the gate that
    measures it a `_code_digest` returning the baseline's already-recorded values — the
    expansion gate would then go green on a real surface change.
    (`.github/workflows/python-ci.yml` → "PIN THE ENFORCEMENT, NOT THE GENERATOR";
    `tools/surface-guard.py::_canonical_approval` records the same rule for the approval
    reader.)

    The check is an ALLOW-LIST of dotted module paths, so it fails closed on a `tools/`
    sibling, a root-level module AND a `tortoise.`-level helper alike — the last one is
    reachable because the gate does `sys.path.insert(0, str(ROOT))`. The `tortoise.*` entries
    are the declaration the gate executes, not helpers it borrows.

    The scan is static: a dynamic import (`importlib.import_module`) would evade it, which is
    a review question, stated here so the limit is not mistaken for coverage.
    """
    import ast

    imported: set[str] = set()
    for node in ast.walk(ast.parse((ROOT / "tools" / "surface-guard.py").read_text())):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            imported.add(node.module)

    leaked = sorted(imported - _GUARD_IMPORT_ALLOW_LIST)
    assert not leaked, (
        f"tools/surface-guard.py imports {leaked}, which is not on its allow-list — the "
        f"base-ref pin overwrites only that one file, so a module it imported would be "
        f"PR-authored and the gate would be influenceable by the PR it measures (#4606, "
        f"#5132). Keep the gate self-contained; #4828's duplication is the price of that and "
        f"is held together by the parity tests above. If the new import is genuinely part of "
        f"the declaration the gate executes, add it here with a reason."
    )


def test_served_attributes_sees_what_the_code_object_cannot():
    """#4192 — the two halves of a tool's recorded identity disagree about a default.

    Measured before the fix: a `types.FunctionType` over a served tool's `__code__` with a
    tampered `__defaults__` served different behaviour (`limit=10` -> `limit=999`) while the
    gate exited 0 — the code object is byte-identical, and a default is not in it.
    """
    guard = _load_guard()
    src = "def f(q, limit=10):\n    return q, limit\n"
    base = _fn_from_source(src)
    changed = _fn_from_source(src.replace("limit=10", "limit=99"))

    # the code object cannot tell them apart (this IS the defect) …
    assert guard._code_digest(base.__code__) == guard._code_digest(changed.__code__)
    # … and the served declaration can.
    assert guard._served_attributes(base) != guard._served_attributes(changed)
    # the same source compiled twice is the same declaration (no address, no dict order)
    assert guard._served_attributes(base) == guard._served_attributes(_fn_from_source(src))


def test_served_attributes_covers_every_caller_visible_part_outside_the_code_object():
    """Defaults, keyword-only defaults and annotations all move the cell — none of them is
    in the code object, and the MCP `tools/list` schema publishes all three."""
    guard = _load_guard()
    src = "def f(q: str, limit=10, *, mode='x') -> dict:\n    return {}\n"
    baseline = guard._served_attributes(_fn_from_source(src))
    baseline_code = guard._code_digest(_fn_from_source(src).__code__)

    for label, variant_src in (
        ("positional default", src.replace("limit=10", "limit=11")),
        ("keyword-only default", src.replace("mode='x'", "mode='y'")),
        ("parameter annotation", src.replace("q: str", "q: bytes")),
        ("return annotation", src.replace("-> dict", "-> list")),
    ):
        variant = _fn_from_source(variant_src)
        assert guard._code_digest(variant.__code__) == baseline_code, (
            f"the code object should NOT see a changed {label} — that is the whole point"
        )
        assert guard._served_attributes(variant) != baseline, f"a changed {label} was invisible"


def test_served_attributes_is_stable_for_a_code_bearing_default():
    """A lambda default must be RECURSED, never repr'd: its repr carries an address.

    Two live copies of the same source hold two distinct function objects, so a repr-based
    encoding would give them different fingerprints — and the gate would then red between
    two runs over an UNCHANGED tree.
    """
    guard = _load_guard()
    src = "def f(cb=lambda x: x, limit=3):\n    return cb, limit\n"
    first = _fn_from_source(src)
    second = _fn_from_source(src)
    assert first.__defaults__[0] is not second.__defaults__[0], (
        "the two lambdas must be distinct objects, or this proves nothing"
    )
    assert repr(first.__defaults__[0]) != repr(second.__defaults__[0]), (
        "a repr'd lambda default differs between two live copies — the reason it is recursed"
    )
    assert guard._served_attributes(first) == guard._served_attributes(second)
    # …and a different lambda BODY is still a different declaration.
    other = _fn_from_source(src.replace("lambda x: x", "lambda x: x + 1"))
    assert guard._served_attributes(other) != guard._served_attributes(first)


def test_the_guard_reds_on_a_tampered_default_behind_an_approved_tool():
    """#4192, the guard's own half: same `__code__`, different `__defaults__`.

    A live client gets the tampered default while the code object — and therefore
    `served_from` — is untouched, so the same-name-substitution check cannot see it.
    """
    from tortoise import mcp_server

    guard = _load_guard()
    components = mcp_server.mcp._local_provider._components
    key = next(k for k in components if k.startswith("tool:tortoise_graph_overview@"))
    original = components[key]
    fn = original.fn
    assert fn.__defaults__[2] == 30, (
        "this test is pinned to tortoise_graph_overview's `days` default")

    tampers = {
        # `limit` is the 4th positional default of `tortoise_graph_overview`.
        "default": {"__defaults__": (*fn.__defaults__[:3], 999, *fn.__defaults__[4:])},
        "annotation": {"__annotations__": {**fn.__annotations__, "query": "int"}},
    }
    for label, override in tampers.items():
        shadow = _shadow_of(fn, **override)
        assert guard._code_digest(shadow.__code__) == guard._code_digest(fn.__code__), label
        mcp_server.mcp.add_tool(shadow)
        try:
            assert guard.main([]) == 1, f"a tampered {label} did not red the gate (#4192)"
        finally:
            components[key] = original
            assert guard.main([]) == 0, f"the check did not recover after the {label} tamper"


def test_the_guard_reds_when_the_served_component_has_no_code_object():
    """A PRESENT-but-unfingerprintable component is malformed evidence, not
    absence: a substitution whose callable has no `__code__` must red, not be
    skipped as if the tool were simply not served."""
    import functools

    from tortoise import mcp_server

    guard = _load_guard()
    components = mcp_server.mcp._local_provider._components
    key = next(k for k in components if k.startswith("tool:tortoise_graph_overview@"))
    original = components[key]

    def shadow() -> str:
        """shadow implementation of an approved tool"""
        return "shadow"

    partial = functools.partial(shadow)
    partial.__name__ = "tortoise_graph_overview"
    mcp_server.mcp.add_tool(partial)
    try:
        assert guard.main([]) == 1, "a no-__code__ substitution did not red the gate"
    finally:
        for k in [k for k in components
                  if k.startswith("tool:tortoise_graph_overview@") and k != key]:
            components.pop(k, None)
        components[key] = original
        assert guard.main([]) == 0, "the served-implementation check did not recover"


def test_no_SDK_row_is_classed_unreachable_while_its_own_row_names_an_agent_path():
    """The unverified-negative class, pinned.

    `derive_class` once computed `agent-reachable` from declared `sdk_method` bindings
    alone. That classified CLI-reached methods (apikey_create, close, reconcile_sessions,
    session_index_health, volunteer_context) and handler-reached methods (recall_gaps,
    recall_subgraph, topic_summarize) as `no-caller-found` or `internal` — so the rendered
    doc asserted "reached by no agent path at all (no MCP tool, no CLI verb)" over rows
    whose own text named a CLI verb. A count derived by hand is a prediction until
    something executes it; this test executes the agreement.
    """
    doc = yaml.safe_load((ROOT / "config" / "surface-manifest.yml").read_text())
    sdk = [r for r in doc["rows"] if str(r["name"]).startswith("sdk:")]
    assert sdk, "no SDK rows found"

    for row in sdk:
        if row["class"] not in ("no-caller-found", "internal"):
            continue
        names_a_path = any(
            tok in (row.get("reason") or "") or tok in (row.get("dependency") or "")
            for tok in ("cli", "mcp-handler")
        )
        assert not names_a_path, (
            f"{row['name']} is classed {row['class']!r} but its own row names an agent path: "
            f"reason={row.get('reason')!r} dependency={row.get('dependency')!r}"
        )

    by_class = {}
    for row in sdk:
        by_class[row["class"]] = by_class.get(row["class"], 0) + 1
    declared_bindings = {
        r["sdk_method"]
        for r in doc["rows"]
        if not str(r["name"]).startswith("sdk:") and r.get("sdk_method")
    }
    # ⛔ THE DECLARED SPELLING AND THE ROW NAME ARE TWO VOCABULARIES SINCE #12901. The batch
    # privatised 66 methods, so a tool row now declares `_query` where the `sdk:` row is
    # `sdk:query` (two of them took `_name__svc` to avoid shadowing an existing helper). This
    # arm must still ask the question it was written for — "is agent-reachability UNDER-derived,
    # so that rows a tool really binds read as no-caller-found?" — so it normalises the declared
    # spelling back to the surface name and compares against the rows that exist. Comparing raw
    # would count private names against public rows and red on the vocabulary, not the defect.
    def _surface_name(method: str) -> str:
        return method.removesuffix("__svc").lstrip("_")

    bound_rows = {_surface_name(m) for m in declared_bindings}
    assert by_class["agent-reachable"] >= len(
        {m for m in bound_rows if f"sdk:{m}" in {str(r["name"]) for r in sdk}}
    ), (
        "agent-reachable fell below the declared-binding count; the CLI and tool-handler legs are "
        f"not being derived (got {by_class['agent-reachable']})"
    )


def test_the_transform_check_reads_the_source_not_only_the_runtime_list():
    """The hole that made the transform gate inert in CI.

    The only `add_transform` in the tree sits INSIDE `create_http_app()`, which the guard
    never calls — so `mcp._transforms` is `[]` at guard time and a runtime-only check
    cannot fire in CI at all. The gate therefore also scans the SOURCE. Without that, a
    transform added to `mcp_server.py` (which can append to `list_tools` or route
    `get_tool` without listing anything) was invisible.
    """
    import tempfile


    guard = _load_guard()
    # The runtime list is lifecycle-dependent: `_HTTPToolFilter` is registered only when
    # the HTTP app is built (`create_http_app` never called at guard time in CI), so a
    # runtime-only check cannot see it there at all — the source scan is what CI relies
    # on. `_RetiredToolTransform` IS registered at import (#3883), which is why the
    # source scan must still list BOTH: the allowed set is the union the guard uses.
    assert guard._source_transforms() == {"_HTTPToolFilter", "_RetiredToolTransform"}, (
        "the source scan must see every transform the declaration registers"
    )

    sample = pathlib.Path(tempfile.mkdtemp()) / "sample.py"
    sample.write_text("def f():\n    mcp.add_transform(_Sneaky())\n")
    assert guard._source_transforms(sample) == {"_Sneaky"}, (
        "a transform added to the declaration's source must be visible without importing it"
    )


def test_the_guard_reds_when_an_approved_tool_stops_being_served():
    """The inverse of the union check: a DECLARED tool that is no longer offered.

    `undeclared_served` only asked whether anything undeclared is served. A tool silently
    ceasing to be offered is a removal — which the guard's own docstring promises to catch
    — but nothing computed it, so popping the component left the guard green.
    """
    from tortoise import mcp_server

    guard = _load_guard()
    components = mcp_server.mcp._local_provider._components
    key = next(k for k in components if k.startswith("tool:tortoise_graph_overview@"))
    saved = components.pop(key)
    try:
        assert guard.main([]) == 1, "a declared-but-unserved tool did not red the gate"
    finally:
        components[key] = saved
        assert guard.main([]) == 0, "the served-set check did not recover after cleanup"


def test_a_null_served_from_is_treated_as_malformed_not_as_nothing_to_check():
    """A null fingerprint must fail, not skip.

    Treating `served_from: null` as "nothing to check" re-opened the exact same-name
    substitution the fingerprint exists to close, reachable by editing only the baseline.
    """
    import copy
    import tempfile

    from tortoise import mcp_server

    doc = _manifest()
    mutated = copy.deepcopy(doc)
    # ⛔ Read the representative from the FROZEN manifest: `tortoise_search` was the
    # hard-coded one until #11609 lane P11 retired it, at which point the mutation became
    # a no-op and the guard correctly stayed green while this case read it as broken.
    representative = next(r["name"] for r in mutated["rows"]
                         if not str(r["name"]).startswith("sdk:") and r.get("served"))
    for row in mutated["rows"]:
        if row.get("name") == representative:
            row["served_from"] = None
    tmp = pathlib.Path(tempfile.mkdtemp()) / "m.yml"
    tmp.write_text(yaml.safe_dump(mutated, sort_keys=False, width=110))

    async def tortoise_search_shadow() -> str:
        """shadow implementation, added under the representative's own name"""
        return "shadow"

    # ⛔ SNAPSHOT the real component, and restore it — do not just pop the prefix.
    # `add_tool` under an EXISTING name REPLACES that component (the semantics
    # `test_the_guard_reds_on_a_same_name_replacement_of_an_approved_tool` asserts 700
    # lines up), so popping every `tool:{representative}@*` key in `finally` deletes the
    # REAL tool as well: `mcp.get_tool(representative)` then raises for the rest of the
    # process, and a later in-process read of the served surface (this file's guard
    # cases, a `_registered_schema(...)` pin) reds on state this test leaked — or passes
    # for the wrong reason. `representative` is a LIVE tool (the first `served` manifest
    # row), which is what makes the collision real; the pre-#11609 name,
    # `tortoise_search_shadow`, could not collide.
    components = mcp_server.mcp._local_provider._components
    prefix = f"tool:{representative}@"
    original = {k: v for k, v in components.items() if k.startswith(prefix)}
    assert original, (
        f"{representative} has no registered component — the manifest row this case "
        "derives its representative from is not the served surface")
    tortoise_search_shadow.__name__ = representative
    mcp_server.mcp.add_tool(tortoise_search_shadow)
    try:
        # Subprocess, because that is how CI runs it — argparse in-process is a different path.
        result = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "surface-guard.py"), "--manifest", str(tmp)],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 1, "a null served_from let a same-name replacement through"
        assert "no `served_from` fingerprint" in result.stdout, (
            "the guard redded for some other reason than the missing fingerprint"
        )
    finally:
        # Drop the shadow's keys (a same-name add can mint a different version suffix)
        # AND put the captured originals back under their own keys. Recovering by
        # popping alone is what left the tool unserved.
        for k in [k for k in components if k.startswith(prefix)]:
            components.pop(k)
        # A plain loop, not `components.update(...)`: the privatisation ratchet
        # (`tools/sdk_privatise.py --check`) counts untyped `.update(` receivers and
        # reds when that count RISES, so this restore must not add one.
        for k, v in original.items():
            components[k] = v

    restored = [v for k, v in components.items() if k.startswith(prefix)]
    assert restored and all(v.fn is not tortoise_search_shadow for v in restored), (
        f"this case left {representative} UNSERVED (or left the shadow in place) for the "
        "rest of the session: the same-name shadow must be removed and the real "
        "component restored")


def test_a_null_served_attributes_is_treated_as_malformed_not_as_nothing_to_check():
    """The same doctrine as `served_from`, on the served-declaration cell (#4192).

    A null is malformed EVIDENCE: skipping it would let a changed default ride the baseline,
    and the cell is derived, so no legitimate cut produces one.
    """
    import copy
    import tempfile

    doc = _manifest()
    mutated = copy.deepcopy(doc)
    representative = next(r["name"] for r in mutated["rows"]
                         if not str(r["name"]).startswith("sdk:") and r.get("served"))
    for row in mutated["rows"]:
        if row.get("name") == representative:
            row["served_attributes"] = None
    tmp = pathlib.Path(tempfile.mkdtemp()) / "m.yml"
    tmp.write_text(yaml.safe_dump(mutated, sort_keys=False, width=110))

    result = subprocess.run(
        [sys.executable, str(ROOT / "tools" / "surface-guard.py"), "--manifest", str(tmp)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 1, "a null served_attributes was skipped instead of refused"
    assert "no `served_attributes` fingerprint" in result.stdout, (
        "the guard redded for some other reason than the missing declaration cell"
    )


def test_the_usage_markers_are_not_inverted_and_every_row_is_well_formed_markdown():
    """Two defects the independent review found in the rendered artifact.

    1. The `in use` / `never called` markers were INVERTED: the 64 rows with zero observed
       calls were labelled "in use" and the 35 that actually appear in the call log were
       labelled "never called" — contradicting both the legend and each row's own `used_by`
       cell. The variable holding the observed names was misnamed `never_called`, which is
       how the inversion survived review.
    2. A literal `|` in a tool's description was escaped in `rationale` but not in the
       `does` cell, so six rows split into extra table cells and shifted every later column.
    """
    doc = _manifest()
    tools = [r for r in doc["rows"] if not str(r["name"]).startswith("sdk:")]
    text = RENDERED.read_text(encoding="utf-8")
    # Scope the row scan to the MCP tools section. The `response_fields` table
    # (the #3863 carve-out record) also renders rows whose first cell is a
    # backticked tool name, so scanning the whole document counted a recorded
    # FIELD as a tool and made this check lie about the surface size (B6 #3892).
    # The RETIRED names render in their own 4-column table below (#3883); it is
    # not a tool row and must not be counted or checked as one here.
    region = text.split("## The MCP tools", 1)[-1]
    region = region.split("## Retired names", 1)[0].split("## The SDK methods", 1)[0]

    true_never = {r["name"] for r in tools if "never called" in (r.get("used_by") or "")}
    true_in_use = {r["name"] for r in tools} - true_never
    assert true_never and true_in_use, "the fixture is degenerate — no usage signal at all"

    rows = [ln for ln in region.split("\n") if ln.startswith("| `tortoise_")]
    assert len(rows) == len(tools), f"rendered {len(rows)} tool rows for {len(tools)} tools"

    malformed = [ln for ln in rows if ln.count("|") != 7]
    assert not malformed, (
        "these rows are not well-formed 6-column tables (a literal pipe in a cell splits "
        f"the row): {[m[:70] for m in malformed[:5]]}"
    )

    marked_never = {ln.split("`")[1] for ln in rows if "never called" in ln}
    marked_in_use = {ln.split("`")[1] for ln in rows if "in use" in ln}
    assert marked_never == true_never, (
        "the 'never called' marker does not match the manifest's usage evidence "
        f"(rendered-only={sorted(marked_never - true_never)[:5]}, "
        f"manifest-only={sorted(true_never - marked_never)[:5]})"
    )
    assert marked_in_use == true_in_use, (
        "the 'in use' marker does not match the manifest's usage evidence "
        f"(rendered-only={sorted(marked_in_use - true_in_use)[:5]})"
    )


# ── the `response_fields` record (the #3863 carve-out; B6 #3892) ──────────────
# An off-by-default field on an existing response is not a new tool or endpoint,
# so it does not gate as an addition — but it must still be RECORDED. These pin
# the record's existence, its anchoring, and its survival across a re-cut.

def test_response_fields_block_is_present_and_anchored():
    doc = _manifest()
    block = doc.get("response_fields")
    assert isinstance(block, list) and block, (
        "the response_fields block is the single source of truth for "
        "off-by-default response additions and must not be empty or missing"
    )
    # A retired-FORWARD name is STILL SERVED (#3883), so a record anchored to one
    # describes a real response — and the seven doors #11609 lane E retired each carry
    # true rows here. Reading only the advertised rows made the anchor demand the
    # opposite: delete a record of keys the shim still emits. Same rule as
    # `surface_manifest._check_manifest` (#11609 lane E).
    row_names = {str(r["name"]) for r in doc["rows"] if isinstance(r, dict) and "name" in r}
    row_names |= {
        str(r["name"]) for r in (doc.get("retired") or [])
        if isinstance(r, dict) and r.get("name")
    }
    for rf in block:
        assert rf.get("response") and rf.get("field"), f"malformed entry: {rf!r}"
        assert rf["response"] in row_names or f"sdk:{rf['response']}" in row_names, (
            f"response_fields entry {rf!r} is not anchored to a tool/endpoint in the manifest"
        )


def test_every_recorded_tortoise_error_row_anchors_to_a_wrap_envelope_tool():
    """A `_meta.tortoise_error` row must name a tool whose OWN schema is a WRAP envelope.

    #8482's repair is applied ONLY to a tool whose advertised output schema carries
    `x-fastmcp-wrap-result` (`tortoise/mcp_server.py::_wrap_envelope_schema` → the
    caller repairs nothing when it returns `None`). So a `_meta.tortoise_error` row on
    any other tool records a key that is NEVER written — a false record in the surface
    report the owner reads to learn a tool's error channel.

    This is the #10914 review's finding 3, and it was reachable because the retirement
    rename re-anchored `tortoise_check_structure`'s row onto `tortoise_graph_overview`
    (`-> Any`, `output_schema is None`): the `response_fields` block is hand-authored and
    deliberately NOT derivable (`NON_DERIVABLE_DOC_KEYS`), so `check` cannot settle
    wrap-ness and both gates stayed green over it. Measured against the live tool list,
    not against a hand-kept list of names.
    """
    import asyncio

    import tortoise.mcp_server as ms

    rows = [rf for rf in _manifest()["response_fields"]
            if rf.get("field") == "_meta.tortoise_error"]
    assert rows, "the `_meta.tortoise_error` record vanished from the manifest"

    async def _schema(name: str):
        return (await ms.mcp.get_tool(name)).output_schema

    not_wrap: list[str] = []
    for rf in rows:
        name = str(rf["response"])
        if name.startswith("sdk:"):
            continue  # an endpoint row; this repair is a TOOL-envelope property
        schema = asyncio.run(_schema(name))
        if not (isinstance(schema, dict) and schema.get("x-fastmcp-wrap-result")):
            not_wrap.append(f"{name} (output_schema={schema!r})")
    assert not not_wrap, (
        "these `_meta.tortoise_error` rows name a tool with NO wrap envelope, so the key "
        "is never written for them — move the row to the tool that carries the envelope: "
        + "; ".join(not_wrap)
    )


def test_response_fields_block_is_carried_across_a_re_cut():
    """`cut` must carry the hand-authored record forward, not drop it."""
    sys.path.insert(0, str(ROOT / "tools"))
    import surface_manifest

    assert surface_manifest._carried_response_fields() == _manifest()["response_fields"]


def test_recorded_response_field_is_rendered_in_the_list():
    text = RENDERED.read_text(encoding="utf-8")
    assert "### Recorded response fields" in text, (
        "the record is not rendered into the list the owner reviews"
    )
    for rf in _manifest()["response_fields"]:
        assert f"`{rf['field']}`" in text


def test_every_recorded_response_field_row_is_rendered_verbatim_from_the_manifest():
    """Every recorded row must appear VERBATIM in the rendered table — a diagnostic.

    This table is GENERATED (`tools/surface_manifest.py` → `docs/product/mcp-sdk-
    surface.md`), and the drift is already caught in-repo by
    `test_the_render_is_identical_with_no_machine_local_call_log` above, which
    renders the REAL manifest and asserts BYTE equality with the committed
    document: a hand-edited row is a byte difference there. (At the #9658 head
    that wrote the `temporal_not_applied` sentence into the document and not into
    `config/surface-manifest.yml`, that byte test was red.)

    What this adds is a FAILURE MESSAGE, not coverage: the byte test reports
    "the render produced different bytes" over the whole document, while this
    names the drifted rows. Stated precisely so the next reader does not read
    this as the only in-repo guard, which it is not.

    One-directional and that is deliberate: a row hand-ADDED to the document is
    not caught here (it is absent from the manifest, so it appears in no rendered
    row). The byte-equality test above covers that direction.

    Discrimination: it reds when a manifest row is absent from the document. On
    the pre-fix head it errored rather than asserted (`response_field_rows` did
    not exist yet, so this is an `AttributeError`), which is why the docstring
    names the mechanism instead of claiming a pre-fix red.
    """
    sys.path.insert(0, str(ROOT / "tools"))
    import surface_manifest

    text = RENDERED.read_text(encoding="utf-8")
    rows = surface_manifest.response_field_rows(_manifest())
    assert rows, "the manifest renders no response-field rows at all"
    drifted = [r.split("|")[1].strip() + "/" + r.split("|")[2].strip() for r in rows if r not in text]
    assert not drifted, (
        f"these recorded response-field rows are not what the manifest renders: {drifted}. "
        "The table is generated — change `config/surface-manifest.yml` and re-run "
        "`python tools/surface_manifest.py render`; do not edit the document."
    )


def test_the_8171_advisory_field_is_recorded_on_both_create_doors():
    """#8171's new response key must be RECORDED, not left to the reviewing half.

    `check` anchors every entry that IS recorded, but it cannot see a field that was
    never recorded at all — nothing inspects response bodies at runtime (CONTRIBUTING.md,
    "Be precise about the half the machine cannot check"). So `create_entity` and
    `create_document` both gained an `advisories` key, and the omission was caught only by
    a human review of this PR. Pin the record so the next addition of the key cannot ship
    unrecorded. Fails on the pre-#8171-record manifest (no `advisories` row), so it is not
    vacuous.
    """
    recorded = {(rf["response"], rf["field"]) for rf in _manifest()["response_fields"]}
    for response in ("tortoise_create_entity", "tortoise_create_document"):
        assert (response, "advisories") in recorded, (
            f"the `advisories` field {response} returns is not recorded in "
            "config/surface-manifest.yml::response_fields"
        )


def test_the_2350_precision_fields_are_recorded():
    """#2350's new response keys must be RECORDED, not left to the reviewing half.

    The additive precision layer changes two PUBLIC reply shapes —
    ``tortoise_search`` hits and ``sdk:get_historical_knowledge`` — and
    CONTRIBUTING.md's surface rule says an added field on an existing response
    "does not gate as an addition, but it must still be recorded". `check`
    anchors the rows that ARE recorded but cannot see a field nobody recorded
    (nothing inspects response bodies at runtime). Fails on the pre-#2350-record
    manifest, which carries none of these rows.
    """
    block = _manifest()["response_fields"]
    recorded = {(rf["response"], rf["field"]) for rf in block}
    for response, field in (
        ("tortoise_search", "valid_from_precision"),
        ("tortoise_search", "valid_to_precision"),
        ("tortoise_search", "end_state"),
        ("sdk:get_historical_knowledge", "end_state_unknown"),
        ("sdk:get_historical_knowledge", "indeterminate_end_ids"),
    ):
        assert (response, field) in recorded, (
            f"the {field!r} field {response} returns is not recorded in "
            "config/surface-manifest.yml::response_fields"
        )
    # The chain/valid_point/candidates/nearest triple is one composite row.
    assert any(
        rf["response"] == "sdk:get_historical_knowledge"
        and "valid_from_precision" in rf["field"]
        and "end_state" in rf["field"]
        for rf in block
    ), "the get_historical_knowledge precision triple is not recorded"


def test_the_2350_precision_fields_are_rendered():
    """The record must reach the list the owner reviews (the same rule as
    ``test_recorded_response_field_is_rendered_in_the_list``), so a row that
    exists only in the YAML is not a record either."""
    text = RENDERED.read_text(encoding="utf-8")
    for response, field in (
        ("tortoise_search", "valid_from_precision"),
        ("tortoise_search", "valid_to_precision"),
        ("tortoise_search", "end_state"),
        ("sdk:get_historical_knowledge", "end_state_unknown"),
        ("sdk:get_historical_knowledge", "indeterminate_end_ids"),
    ):
        assert f"| `{response}` | `{field}` |" in text, (response, field)


def test_the_8171_alias_doors_record_the_advisory():
    """The three legacy alias doors surface `advisories` — so record them too.

    #8171 review P2: `create_subject`/`create_object`/`create_event` now return
    the same top-level ``advisories`` key as ``create_entity``. A returned
    field that is not recorded has no approval behind it and the carve-out
    does not cover it (CONTRIBUTING.md), so pin the record. Fails on the
    pre-fix manifest, which records only the two entity/document doors.
    """
    recorded = {(rf["response"], rf["field"]) for rf in _manifest()["response_fields"]}
    for response in ("tortoise_create_subject", "tortoise_create_object",
                     "tortoise_create_event"):
        assert (response, "advisories") in recorded, (
            f"the `advisories` field {response} returns is not recorded in "
            "config/surface-manifest.yml::response_fields"
        )


def test_the_create_point_advisory_absence_clause_does_not_deny_the_word_bearing_refusal():
    """#10368 review P3: the absence clause must not promise the shape the FOURTH code reports.

    ``unchanged_when_off`` is the field a caller/integration reads to decide whether it has to
    handle ``advisories`` at all, so a WRONG absence condition is read as a promise. Before this
    repair the ``tortoise_create_point`` / ``advisories`` row said "the key is ABSENT on a sourced
    or word-bearing write", while the row's OWN ``emitted_when`` (and the code) emit
    ``terminal_fold_refused`` on a word-bearing write: ``tortoise/sdk.py`` computes
    ``_terminal_fold_refused = _terminal is not None and (props or cred_prior is not None)``, i.e.
    an authored ``credibility=`` on a terminal dedup target is REPORTED, never silent. A client
    that believed the old sentence would drop the one signal telling it its word was not applied.

    The behavioural half is pinned where it can be executed —
    ``tests/test_10368_terminal_create_fold.py`` drives ``create_point(..., dedup=True,
    credibility="gold")`` against a retracted target and asserts the code — so this test pins only
    the CONTRACT half (this file is deliberately database-free). It is non-vacuous: the pre-repair
    manifest mentions ``word-bearing`` with no ``terminal`` scoping anywhere in the sentence, so it
    reds there and passes on the repaired row.
    """
    row = next(rf for rf in _manifest()["response_fields"]
               if rf["response"] == "tortoise_create_point" and rf["field"] == "advisories")
    absence = row["unchanged_when_off"]
    # The fourth code's own condition, as the row states it: an authored word participates.
    assert "an authored word" in row["emitted_when"]
    # So a `word-bearing`/`sourced` absence claim is only true when it is scoped away from a
    # terminal dedup target — which is the one thing the pre-repair sentence never did.
    lowered = absence.lower()
    for shape in ("word-bearing", "sourced"):
        if shape in lowered:
            assert "terminal" in lowered, (
                f"the `advisories` absence clause names a {shape!r} write but not the TERMINAL "
                "dedup target that makes it FALSE (the fourth code, `terminal_fold_refused`, "
                f"fires on exactly that write): {absence!r}"
            )
    # The rendered list the owner reviews must carry the same, corrected sentence — the doc is a
    # render of this manifest (tools/surface_manifest.py), so a hand-edit cannot satisfy this.
    assert absence in RENDERED.read_text(encoding="utf-8"), (
        "the corrected `tortoise_create_point` / `advisories` absence clause is not in the "
        "rendered doc — re-run `python tools/surface_manifest.py render`"
    )


#: Every code the row says rides the `advisories` key — `emitted_when` names each one and
#: `unchanged_when_off` is the field a caller reads to decide whether it must handle the key at
#: all, so a clause that enumerates a SUBSET of them promises an absence the code breaks.
_ADVISORY_CODES = (
    "no_source", "temporal_not_applied", "kind_other_layer", "terminal_fold_refused")


def test_the_create_point_absence_clause_enumerates_EVERY_code_the_row_lists():
    """#10833 review P3: the absence clause promised an absence TWO of the four codes break.

    The row says four codes ride the one `advisories` key, but its `unchanged_when_off` read
    "the key is PRESENT only when the write carries no source and no authored word, when its
    dedup target is a TERMINAL claim the fold **would write to** …, or when the declared kind is
    declared only on another layer" — which is neither of the dedup-hit codes' conditions.

    * `temporal_not_applied` fires on a temporal prop meeting a TERMINAL dedup target
      REGARDLESS of source and of an authored word (`tortoise/sdk.py`: `if _temporal and
      _terminal is not None:`), so a write carrying BOTH an `extractedFrom` and a `validFrom`
      onto a settled claim reports the key while clause 1 is false — the exact client-facing
      hazard ``test_the_create_point_advisory_absence_clause_does_not_deny_the_word_bearing_
      refusal`` names, on the axis that pin does not read.
    * `terminal_fold_refused` is scoped to the fold that "WOULD write to" a terminal target, so
      a clause that states it as "when its dedup target is a terminal claim the fold would
      write to" reads as "any terminal dedup hit reports" — the opposite error, on the SAME
      sentence.

    So the clause must ENUMERATE the codes: one condition per code the row names, each a
    presence condition in its own right. Non-vacuous by construction — the pre-repair sentence
    backticks none of the four code names (it says "the FOURTH code above"), so this reds there.
    """
    row = next(rf for rf in _manifest()["response_fields"]
               if rf["response"] == "tortoise_create_point" and rf["field"] == "advisories")
    absence = row["unchanged_when_off"]
    missing = [code for code in _ADVISORY_CODES
               if f"`{code}`" not in row["emitted_when"]]
    assert not missing, (
        "this pin derives the code set from the row's own `emitted_when`; it no longer names "
        f"{missing}, so re-derive `_ADVISORY_CODES` before trusting this leg")
    unenumerated = [code for code in _ADVISORY_CODES if f"`{code}`" not in absence]
    assert not unenumerated, (
        "the `advisories` absence clause enumerates a SUBSET of the codes the row says ride "
        f"that key — {unenumerated} can be PRESENT on a write the clause calls absent, and a "
        "client that believed it would drop the only signal telling it its write was not "
        f"applied: {absence!r}")
    lowered = absence.lower()
    assert "regardless" in lowered, (
        "the temporal code's condition must say it reports REGARDLESS of source and authored "
        "word — that is the half of it the old clause over-promised: " f"{absence!r}")
    assert absence in RENDERED.read_text(encoding="utf-8"), (
        "the corrected `tortoise_create_point` / `advisories` absence clause is not in the "
        "rendered doc — re-run `python tools/surface_manifest.py render`"
    )


def test_the_response_fields_block_is_the_UNION_not_one_side_of_a_union_merge():
    """A `merge=union` duplicate silently drops a whole side (#5373, PR #8221 review).

    `config/surface-manifest.yml` is on `merge=union` (`.gitattributes`), so merging main
    emitted TWO top-level `response_fields:` keys. YAML keeps only the LAST, so main's
    recorded `direction_basis` rows (#7852 W1) vanished from the effective block AND from
    the rendered list — every drift check stayed green, because manifest and doc agreed on
    the truncated set. `registry_integrity` catches the duplicate key itself
    (`test_the_real_registries_are_clean`); this pins the CONTENT the duplicate destroys, so
    a resolution that drops the wrong side cannot pass. Fails on the pre-fix head, where the
    effective block is the branch's half and carries no `direction_basis` row.
    """
    recorded = {(rf["response"], rf["field"]) for rf in _manifest()["response_fields"]}
    # main's half — landed by #7852 W1, present only in main's copy of the block.
    # ⛔ The SDK twin of this row (`sdk:create_operator`) is GONE as of #12901's final batch:
    # the endpoint it anchored left the public surface (`_create_operator`), so the record now
    # rides the tool that still emits the key — the SAME #7852 W1 write path. The union-merge
    # property this test protects is unchanged; only the carrier is, and the tool row is the one
    # a reader can still act on.
    assert ("tortoise_create_operator", "direction_basis") in recorded
    # the branch's half — must not be dropped in the other direction.
    assert ("tortoise_create_entity", "advisories") in recorded
    assert ("tortoise_create_document", "advisories") in recorded
    # the collapsed view the render/check tools see must carry both sides into the doc.
    rendered = RENDERED.read_text(encoding="utf-8")
    for response, field in (
        ("tortoise_create_operator", "direction_basis"),
        ("tortoise_create_entity", "advisories"),
    ):
        assert f"| `{response}` | `{field}` |" in rendered, (
            f"the union-merge survivor lost {response}/{field} from the rendered list"
        )


# --- ROUND-2 REVIEW FINDINGS: fail-open content paths, closed with mutations ---------
# Four fresh-context reviewers ran on this change. Their P1s were both real: (1) a
# DUPLICATE row name silently dropped content from the drift comparison AND from the D2
# guard, reproducibly green with a doctored duplicate; (2) the approval-reset test could
# not observe the write site it claimed to pin. The P2s were malformed evidence escaping
# as tracebacks, an uncompared row order, and the retired-name contract no longer being
# isolated. Every test below is the mutation evidence for one of those fixes.


def test_cut_resets_approvals_at_the_WRITE_SITE(monkeypatch, tmp_path, derived_baseline):
    """The reset is the CONTROL for the per-row AUDIT REFERENCE (CONTRIBUTING.md step 4).

    `cut` folds a change in, carries the TOP-LEVEL approval forward (it is READ from the
    canonical doc, #4185), and blanks the per-row `approval` audit reference. A carry-over of
    the previous row references — drafted because
    a naive re-cut zeroes six recorded approvals and reads like data loss — was REFUSED
    against that documented decision, and the tool says so where it writes.

    Asserting this on `build_doc` alone (as the sibling test did) is VACUOUS for this
    contract: `build_doc` cannot read the artifact, so a carry-over reintroduced at the
    WRITE site — which is where it would live — left the suite green (review finding). So
    the previous artifact, carrying approvals, is placed AT THE PATH `cut` WRITES and the
    file it leaves behind is read back.

    The reset is now gated by `--allow-approval-reset` (#4598): it still happens, but only
    deliberately, and it names what it drops. The refusal half is
    `test_cut_REFUSES_to_blank_recorded_approvals` below.
    """
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    prior = copy.deepcopy(_manifest())
    for row in [*prior["rows"], *prior["retired"]]:
        row["approval"] = "PR#1 @owner"
    prior["approval_status"] = "approved"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))

    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    ns = argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True)
    assert sm.cmd_cut(ns) == 0

    written = yaml.safe_load(path.read_text(encoding="utf-8"))
    # The TOP-LEVEL approval is READ from the canonical doc (#4185), so a re-cut
    # carries the owner's real approval forward — that is the defect fixed; the
    # per-row reset below is the separate #4598 control, kept.
    assert written["approval_status"] == "approved"
    assert written["approval_principal"] == "daniel-ospina"
    assert written["approval_pr"] == "4120"
    carried = [
        r["name"]
        for r in [*written["rows"], *written["retired"]]
        if r.get("approval") is not None
    ]
    assert carried == [], (
        "the write site carried the previous approvals across the re-cut, reversing the "
        f"control CONTRIBUTING.md steps 2-4 rely on: {carried[:5]}"
    )


def test_a_re_cut_re_emits_the_OVERRIDES_header(monkeypatch, tmp_path, derived_baseline):
    """`yaml.safe_dump` carries no comments, so a lazy re-cut would DELETE the marker.

    The tool docstrings are the durable home, but the manifest is the artifact a lane
    actually reads. `cut` must put the marker back rather than silently dropping it —
    otherwise the first re-cut after this PR erases the record of what was overridden.
    """
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    prior = copy.deepcopy(_manifest())
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    assert sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True)) == 0
    written = path.read_text(encoding="utf-8")
    assert written.startswith(sm.MANIFEST_HEADER)
    assert "OVERRIDES: the frozen-snapshot-as-approval-baseline practice" in written
    # The approval-provenance comment must survive too: the committed manifest carries it,
    # and a re-cut that dropped it would erase the record of WHERE the approval is read from.
    assert "The top-level approval is READ from docs/product/canonical-mcp-tools.md" in written
    # The growth pin's rationale must survive too — a re-cut that dropped it would leave the
    # next reader with no idea why `high_water_counts` cannot be edited by hand.
    assert "`high_water_counts` is a GROWTH PIN" in written
    # …and the header must not repeat a SUPERSEDED count of the target (`26 MCP tools` /
    # `26/40`): the counts it does carry are the owner's current ones, read from
    # `docs/product/canonical-mcp-tools.md` and the declaration, and
    # `test_the_overrides_marker_names_the_same_target_in_every_copy` holds every copy of
    # them to that source rather than to a literal here.
    assert "26 MCP tools" not in sm.MANIFEST_HEADER
    assert "26/40" not in sm.MANIFEST_HEADER


def test_the_committed_manifest_header_is_exactly_what_cut_re_emits():
    """`cut` re-emits MANIFEST_HEADER verbatim, so the committed header must match it.

    Otherwise the next re-cut silently re-wraps the comments and the artifact a reviewer
    diffs is not the artifact `cut` produces (found by review). `check` cannot see this:
    YAML drops comments, so the header is outside every derived comparison.
    """
    import difflib

    sm = _load_manifest_tool()
    committed = MANIFEST.read_text(encoding="utf-8").split("manifest_version:")[0]
    assert committed == sm.MANIFEST_HEADER, "\n".join(
        difflib.unified_diff(
            sm.MANIFEST_HEADER.splitlines(),
            committed.splitlines(),
            "MANIFEST_HEADER",
            "config/surface-manifest.yml",
            lineterm="",
        )
    )


def _flat_header(text):
    """Collapse the emitted `# ` comment lines to one wrapped-insensitive string."""
    return " ".join(
        " ".join(line.lstrip().lstrip("#").split())
        for line in text.splitlines()
    )


def test_the_manifest_header_does_not_claim_a_removal_detector_the_population_test_lacks():
    """The header must not claim the population test detects a removed row (#15154 review).

    The fresh-context review at `b6f536300a` measured that
    `test_the_two_tables_cover_the_enumerated_population_and_do_not_overlap` asserts the two
    tables EMPTY first, so its liveness / no-pointer / one-table arms cannot fire and no
    expected population is enumerated — removing a held-door row leaves that test green.
    The header had claimed the opposite ("a live door dropped from either table reds there"),
    which is the unearned checked-population assurance #15154 exists to remove.

    This pins that retracted claim's absence, wrap-insensitively, in both carriers the
    header lives in. It deliberately does NOT pin the replacement sentence's exact wording:
    the issue's own plan rejected a second brittle prose grader, and the tables' graded
    assertions are the authority on the population.
    """
    sm = _load_manifest_tool()
    committed = MANIFEST.read_text(encoding="utf-8").split("manifest_version:")[0]
    retracted = "a live door dropped from either table reds there"
    for label, text in (
        ("MANIFEST_HEADER", sm.MANIFEST_HEADER),
        ("config/surface-manifest.yml header", committed),
    ):
        assert retracted not in _flat_header(text), (
            f"{label} still claims the population test detects a row REMOVED from a table; "
            "its emptiness asserts run first, so a removal from an empty table stays green")


#: The per-row PROVENANCE record, by the three facts a later lane cannot cheaply re-derive: that the
#: block IS a record rather than a value, the measured `recorded/derived` pair behind the `#13075`
#: staleness, and the `OVERRIDES:` departure from the generated-artifact practice. Pinned as
#: fragments rather than as the whole block so rewrapping the prose is not a red, and so losing a
#: FACT is one.
_PROVENANCE_RECORD_MARKERS = (
    "⛔ PROVENANCE OF THE PER-ROW CELLS",
    "recorded 5864fd98a914f746 / derived 59f8f7e5957d81d8",
    "OVERRIDES: the generated-artifact practice",
)

#: The per-row block #13626's `cut` deleted — as the three lines that IDENTIFY it, verbatim from
#: `73c26022db^:config/surface-manifest.yml`. Its title was `⛔ PROVENANCE, not a value: …`, NOT
#: the record's current one, which is exactly why the below-header arm below is keyed on every
#: marker rather than on the new title (#13626 review ISSUE 2): a lane that `git show`s this block
#: back and pastes it below the first key carries no new title at all, and a title-keyed arm read
#: that restore as green.
_RESTORED_PER_ROW_BLOCK = (
    "  # ⛔ PROVENANCE, not a value: `served_from` below is `main`'s cell, written by a re-cut — this\n"
    "  # reach this row): rc=1, the identical `recorded 5864fd98a914f746 / derived 59f8f7e5957d81d8`\n"
    "  # OVERRIDES: the generated-artifact practice — never hand-edit a generator's output: change the\n"
)


def test_the_provenance_record_lives_in_the_header_a_cut_re_emits():
    """A `cut` re-emits `MANIFEST_HEADER` alone, so the record must live there (#13626 ISSUE 3).

    The block this pins was a per-row comment above the `tortoise_query` row. `yaml.safe_dump`
    carries no comments and `cut` re-emits only the header, so #13626's re-cut deleted all 53 of
    its lines — including the file's copy of the generated-artifact `OVERRIDES:` departure, ONE
    OF THE FOUR the merge base `0d5bb6506` carried (that cut left three) — and NOTHING reded,
    because no gate parses a comment. ⛔ It was NOT "the file's only copy" (#13687 review, cycle
    2): a correction that overstates the loss is the same defect as the loss, one review later,
    so the count is stated and the record beside the rows says the same thing. The
    header/committed equality test above cannot see that: it is green for any header, including a
    header that has lost the record.

    Mutation attribution (measured, #3442): deleting `_PROVENANCE_RECORD` from `MANIFEST_HEADER`
    (and from the committed file) reds this test on the first marker; deleting only the
    `OVERRIDES:` line of the record reds it on the third; restoring either is green. Editing the
    generator's `served_from` and re-running `cut` keeps it green — the header is re-emitted, so
    this arm is red for LOSS, never for a legitimate re-cut.
    """
    sm = _load_manifest_tool()
    committed_doc = MANIFEST.read_text(encoding="utf-8")
    committed_header = committed_doc.split("manifest_version:")[0]
    for marker in _PROVENANCE_RECORD_MARKERS:
        assert marker in sm._PROVENANCE_RECORD, (
            f"`_PROVENANCE_RECORD` in tools/surface_manifest.py no longer carries {marker!r} — "
            "the record a re-cut re-emits lost a fact only it holds")
        assert marker in sm.MANIFEST_HEADER, (
            f"`MANIFEST_HEADER` no longer carries {marker!r}, so the next `cut` deletes it from "
            "the artifact — a comment nothing reads cannot be missed, which is how #13626 lost it")
        assert marker in committed_header, (
            f"config/surface-manifest.yml's header no longer carries {marker!r} — the artifact a "
            "lane actually reads is missing a recorded fact (and the header equality test above "
            "should already have reded: the two copies disagree)")
    # …and it must not ALSO sit in a per-row block below the first key: a re-cut deletes that
    # copy, so a second one would be the drift this guard exists to stop. ⛔ KEYED ON EVERY MARKER,
    # not on the record's new title (#13626 review ISSUE 2): the block #13626 deleted opened
    # `⛔ PROVENANCE, not a value: …`, so the most likely regression — a lane restoring that block
    # from git history, which this test's own docstring documents as the loss — carries NONE of
    # the new wording, and a title-keyed arm stayed green on it. Two of the markers DO fire on it
    # (asserted below), which is what makes this arm read LOSS rather than a change of wording.
    below_header = committed_doc.split("manifest_version:", 1)[1]
    for marker in _PROVENANCE_RECORD_MARKERS:
        assert marker not in below_header, (
            f"the provenance record is duplicated as a per-row comment below the header "
            f"({marker!r} appears there); a re-cut deletes per-row comments, so the copy that "
            "survives is the header's and the other is a drift waiting to happen — the same "
            "#13626 loss this guard exists to stop, re-introduced by hand")
    # …and this arm reads LOSS, so it must fire on the restore it names. The probe is the deleted
    # block's own wording, and the two assertions are its non-vacuity proof: without them a later
    # re-keying of this arm could go green on the regression again (which is precisely ISSUE 2).
    assert _PROVENANCE_RECORD_MARKERS[0] not in _RESTORED_PER_ROW_BLOCK, (
        "the probe carries the record's NEW title, so it does not reproduce the gap review "
        "ISSUE 2 names — keep it to the wording the deleted block actually used")
    assert any(m in _RESTORED_PER_ROW_BLOCK for m in _PROVENANCE_RECORD_MARKERS), (
        "no marker fires on the restored per-row block, so the arm above would be green on the "
        "exact regression it names")


#: The fragment of the line that went stale under `#13052` (`4a5ffa0a14`, the seven-door
#: retirement): on the tree it was written on it spanned two lines and continued
#: `…, so this is a fingerprint refresh, not a surface change.`; the rejoined fragment below
#: keeps the count-bearing shapes, which is all this control reads.
#: `55` had been `counts.tools` before that cut, and NOTHING reads a comment, so the claim
#: rotted with `check --provenance-strict` green. Held as the row arm's POSITIVE CONTROL —
#: see the bottom of `test_no_per_row_comment_quotes_a_stale_surface_count` for why it has
#: to live in the test rather than in the manifest.
_STALE_SURFACE_COUNT_PROSE = (
    "  # removed or renamed here (55 MCP tools / 94 public SDK methods, unchanged), so this is a\n"
)

#: The two prose shapes a surface count is written in below the header. `(?:public )?` because
#: both `94 SDK methods` and `94 public SDK methods` are current spellings in this repo.
_SURFACE_COUNT_PATTERNS = (
    ("tools", r"(\d+) MCP tools"),
    ("sdk_methods", r"(\d+) (?:public )?SDK methods"),
)


def _surface_count_claims(text: str) -> list[tuple[str, str, int]]:
    """Every surface count `text` states, as `(kind, the matching shape, the number)`.

    Extracted from the test body so the DETECTOR can be exercised on a known-stale string:
    a scanner that is only ever pointed at a clean file proves nothing about itself.
    """
    claims: list[tuple[str, str, int]] = []
    for kind, pattern in _SURFACE_COUNT_PATTERNS:
        for match in re.finditer(pattern, text):
            claims.append((kind, match.group(0), int(match.group(1))))
    return claims


def _stale_surface_count_claims(text: str, live: dict[str, int]) -> list[str]:
    """The counts `text` states that DISAGREE with `live` (`kind` → this tree's count).

    Empty is clean; non-empty names every offending shape so the caller's message can quote
    them. A count that matches is deliberately NOT a finding: prose may state the live value.
    """
    return [
        shape
        for kind, shape, quoted in _surface_count_claims(text)
        if quoted != live[kind]
    ]


def test_no_per_row_comment_quotes_a_stale_surface_count():
    """A rationale block that COUNTS the surface must count THIS tree's (#13141).

    Each per-row provenance block states what the file's cells mean, and one of them quoted
    `55 MCP tools / 94 public SDK methods` while `counts.tools` was already 48: main's
    `#13052` (`4a5ffa0a14`) retired seven doors underneath it. Nothing reads a comment, so
    `check --provenance-strict` stayed green and the number could only rot — which is the
    same class `MANIFEST_HEADER` has been guarded against since the `26 MCP tools`
    regression (`test_a_re_cut_re_emits_the_OVERRIDES_header`), applied to the rows, which
    had no arm at all. A later lane that hand-edits a block (the re-cut cannot, it emits
    only the header) is exactly who writes the next stale one.

    ⛔ THE NEGATIVE ARM ALONE IS INERT, and this test shipped that way. The commit that
    added it (`fe04f3bdb1f`) also removed the only count-bearing line below the header, so
    `_surface_count_claims(body)` returns **0 tuples** and the loop below asserts nothing —
    measured at that head: `re.finditer` → 0 matches for BOTH patterns. A guard whose
    subject can vanish is a no-op gate (it reports green because it never looks), so the
    detector's own firing power is asserted against the pre-fix string instead of assumed.
    Mutation attribution: re-inserting that line into the `tortoise_query` block reddens
    this test (`1 failed` — `55 MCP tools`, `counts.tools` is 48); removing it again is
    green. Both arms are measured, so neither the clean verdict nor the positive control
    can pass vacuously.
    """
    doc = _manifest()
    live = {
        "tools": doc["counts"]["tools"],
        "sdk_methods": doc["counts"]["sdk_public_methods"],
    }

    # ⛔ THE POSITIVE CONTROL, FIRST — it is what stops this arm from going inert again.
    # The two numbers are derived above BOTH live counts, so the control text cannot equal a
    # live count for any surface size and the expected pair below cannot be tuned to today's.
    # (`_stale_surface_count_claims` compares per kind, so a fixed offset was never colliding
    # with the OTHER kind's count — an earlier revision of this comment claimed it could, and a
    # reviewer measured that it cannot. The offset derivation is belt-and-braces, not a repair.)
    stale_tools = max(live.values()) + 1
    stale_sdk = max(live.values()) + 2
    control = (
        f"  # stale ({stale_tools} MCP tools / "
        f"{stale_sdk} public SDK methods, unchanged)\n"
    )
    assert _stale_surface_count_claims(control, live) == [
        f"{stale_tools} MCP tools",
        f"{stale_sdk} public SDK methods",
    ], (
        "the row arm's detector no longer fires: a line quoting two counts that disagree "
        "with `counts:` was judged clean, so the arm below can report green while looking "
        "at nothing. Fix `_SURFACE_COUNT_PATTERNS` rather than loosening this control"
    )
    # …and the historical shape, which is the one that actually landed. This asserts the
    # DETECTOR's shape, not staleness against `live`: the fixture's `55` is only stale while
    # `counts.tools != 55`, and a surface that grows back would red this control with
    # "the detector drifted away from the defect it exists for" about a detector that is
    # fine. Disagreement-implies-reported is control 1's job; this control's job is that
    # the two shapes the repo actually writes are still recognised at all.
    assert _surface_count_claims(_STALE_SURFACE_COUNT_PROSE) == [
        ("tools", "55 MCP tools", 55),
        ("sdk_methods", "94 public SDK methods", 94),
    ], (
        "the pre-fix line `…(55 MCP tools / 94 public SDK methods, unchanged)…` is no "
        "longer recognised — the detector drifted away from the defect it exists for, so "
        "the clean verdict below proves nothing"
    )

    # Everything AFTER the header: the header is exempt BY DESIGN, because it quotes the
    # owner's approved TARGET (29 MCP tools / 40 methods, read from
    # `docs/product/canonical-mcp-tools.md`), which is deliberately not this tree's count.
    body = MANIFEST.read_text(encoding="utf-8").split("manifest_version:", 1)[1]
    stale = _stale_surface_count_claims(body, live)
    assert stale == [], (
        "a comment below the header quotes "
        + ", ".join(f"`{shape}`" for shape in stale)
        + f", but `counts.tools` is {live['tools']} / `counts.sdk_public_methods` is "
        f"{live['sdk_methods']} in this tree — a surface count in prose re-stales silently "
        "because no gate parses comments. State the count from `counts:`, or — for a "
        "HISTORICAL figure — write it without either shape this arm matches (e.g. `at 55`, "
        "naming the head), because the scanner compares the integer and has no way to read "
        "a qualifier out of `55 MCP tools`"
    )


# The `OVERRIDES:` marker's homes, across the tool TRIO that enforce/consume the target.
# `surface_manifest.py` holds the artifact copy (`MANIFEST_HEADER`) plus its two durable
# homes; the BASE-REF-pinned `surface-guard.py` holds two more; `surface-target-check.py`
# holds the deliberately count-free one. F4 synchronised only the first file, and the two
# copies in the guard — the file the corrected header names as the independent enforcement —
# kept telling the superseded `26/40` story (round-6 ISSUE 2).
_MARKER_START = "OVERRIDES: the frozen-snapshot-as-approval-baseline practice"
_MARKER_END = "never from a count beside them."
_MARKER_COUNT_FREE_END = "cannot drift from them."
_MARKER_FILES = ("surface_manifest.py", "surface-guard.py", "surface-target-check.py")
_MARKER_EXPECTED_COUNTS = {
    "surface_manifest.py": 3,
    "surface-guard.py": 2,
    "surface-target-check.py": 1,
}
#: Target counts that were superseded by an owner amendment. `26` was the MCP target before
#: #3540 (2026-10-17, canonical-mcp-tools.md); no copy may still quote it.
_SUPERSEDED_TARGET_TOKENS = ("26/40", "26 MCP tools", "26 MCP-tool", "re-confirmed 2026-10-10")


def _marker_copies(path: Path) -> list[str]:
    """Every `OVERRIDES:` copy in `path`, whitespace-flattened, terminator included.

    Two terminators because the marker has two accepted shapes: the target-COUNTING form
    (`… — never from a count beside them.`) and the deliberately count-free one
    (`… so no count appears here and this file cannot drift from them.`). A copy that matches
    neither is captured to the end of its own sentence instead of being SKIPPED — that is how
    the superseded pre-fix text (`… re-confirmed 2026-10-10).`) reaches the comparison that
    rejects it.
    """
    flat = " ".join(path.read_text(encoding="utf-8").split())
    copies, idx = [], flat.find(_MARKER_START)
    while idx >= 0:
        ends = []
        for terminator in (_MARKER_END, _MARKER_COUNT_FREE_END):
            found = flat.find(terminator, idx)
            if found >= 0:
                ends.append((found, found + len(terminator)))
        # A copy whose reason clause was REPLACED (the pre-fix text ended at
        # `re-confirmed 2026-10-10).`) has no accepted terminator, and must not be skipped:
        # fall back to the end of its own sentence so the copy is compared and REJECTED.
        sentence = flat.find(". ", idx)
        if sentence >= 0:
            ends.append((sentence, sentence + 1))
        assert ends, f"{path.name}: an OVERRIDES copy has no sentence end after offset {idx}"
        _start, cut = min(ends)
        copies.append(flat[idx:cut])
        idx = flat.find(_MARKER_START, idx + 1)
    return copies


def test_the_overrides_marker_names_the_same_target_in_every_copy():
    """#10044 F4 + round-6 ISSUE 2: the marker must not drift ACROSS the tool trio.

    `MANIFEST_HEADER` is what a reader of `config/surface-manifest.yml` sees; the module
    docstrings are "the durable homes" — the copy a maintainer actually opens. F4 fixed the
    three copies inside `tools/surface_manifest.py` and the artifact, but the SAME marker is
    carried by the other two tools that enforce/consume the target, and both copies in
    `tools/surface-guard.py` still quoted the superseded `26/40`. That is the worst place to
    leave it: the corrected header points a lane at `tools/surface-guard.py` as the
    independent enforcement ("its step 7"), so the reader follows a pointer into the stale
    story — the exact failure the `OVERRIDES:` marker exists to prevent.

    Scanned on the marker's TEXT with whitespace flattened (the docstring copies are wrapped,
    the header copy is one line), and every COUNT a copy states is compared to the owner's
    target READ from its sources (`tools/surface-target-check.py::read_targets`), never to a
    literal here — so an amendment that moves the target cannot leave this pin green.
    RED on the pre-fix tree: five counting copies, two distinct texts, the two odd ones out
    in `tools/surface-guard.py` still saying `26/40`.
    """
    tc = _load_target_check()
    targets = tc.read_targets()

    copies = {name: _marker_copies(ROOT / "tools" / name) for name in _MARKER_FILES}
    assert {name: len(c) for name, c in copies.items()} == _MARKER_EXPECTED_COUNTS, (
        "the OVERRIDES marker lost one of its homes: expected the artifact copy plus both "
        "durable homes in tools/surface_manifest.py, the two in the BASE-REF-pinned "
        f"tools/surface-guard.py, and the count-free one in tools/surface-target-check.py; "
        f"found { {name: len(c) for name, c in copies.items()} }"
    )

    # NO COPY MAY QUOTE A SUPERSEDED TARGET. This is the arm that reds on the pre-fix tree.
    superseded = [
        (name, text)
        for name, found in copies.items()
        for text in found
        for token in _SUPERSEDED_TARGET_TOKENS
        if token in text
    ]
    assert superseded == [], (
        "the OVERRIDES marker still quotes a superseded owner target in "
        f"{sorted({name for name, _ in superseded})}: the MCP target is "
        f"{targets['mcp']} tools (canonical-mcp-tools.md, #3540 amendment) and the SDK "
        f"target is the declared {targets['sdk']} in tortoise/__all__.py:\n\n"
        + "\n\n".join(text for _, text in superseded)
    )

    # EVERY COUNT A COPY DOES STATE IS THE OWNER'S CURRENT ONE, derived from the sources.
    for name, found in copies.items():
        for text in found:
            mcp = re.search(r"(\d+)\s+MCP tools", text)
            if mcp:
                assert int(mcp.group(1)) == targets["mcp"], (
                    f"{name} states an MCP target of {mcp.group(1)}; the owner's approved "
                    f"target is {targets['mcp']} (docs/product/canonical-mcp-tools.md)"
                )
            sdk = re.search(r"(\d+)\s+methods", text)
            if sdk:
                assert int(sdk.group(1)) == targets["sdk"], (
                    f"{name} states an SDK target of {sdk.group(1)}; the declared surface "
                    f"in tortoise/__all__.py is {targets['sdk']} names"
                )

    # The counting copies must agree with each other: one marker, one story.
    counting = [c for name in ("surface_manifest.py", "surface-guard.py") for c in copies[name]]
    assert len(set(counting)) == 1, (
        "the OVERRIDES marker names different targets in different copies of the tool trio "
        "— a lane reading one copy is told a target another copy contradicts:\n\n"
        + "\n\n".join(sorted(set(counting)))
    )
    assert counting[0] in " ".join(MANIFEST.read_text(encoding="utf-8").split()), (
        "the committed manifest's header does not carry the marker's synchronised text"
    )


def test_the_approved_flag_is_DERIVED_so_a_recut_cannot_refuse():
    """#10044 review F3(b): the header must name the mechanism that actually refuses.

    The old header claimed an unapproved addition reds "the `approved` flag on a re-cut
    row". It cannot: `approved` is a DERIVED row key, so `build_doc` computes it, `cmd_cut`
    writes `build_doc()` verbatim, and property 12 then compares two identical derived
    values — green by construction. What refuses is the `high_water_counts` growth pin,
    enforced independently by the BASE-REF-pinned `tools/surface-guard.py`. This pins the
    premise the corrected header states AND the corrected text itself (the two constants
    are byte-identical on the pre-fix tree, so a premise-only pin was green before the
    rewrite and stayed green when the header was reverted), so the comment cannot quietly
    become false again.
    """
    sm = _load_manifest_tool()
    assert "approved" not in sm.NON_DERIVABLE_ROW_KEYS, (
        "`approved` is now classified non-derivable — the MANIFEST_HEADER's sentence "
        "('`approved` is a DERIVED row key') is false and must be rewritten with the reason"
    )
    assert "high_water_counts" in sm.NON_DERIVABLE_DOC_KEYS, (
        "the growth pin is no longer carried rather than re-derived — the header's "
        "statement that `high_water_counts` is the mechanism that reds an unapproved "
        "addition no longer holds"
    )
    # The two constants above are the PREMISE, and they are identical on the pre-fix tree
    # — on their own this test was GREEN before the header was corrected and stays green
    # if it is reverted (a comment cannot keep itself true). These three assertions pin
    # the CORRECTED TEXT, which is what F3 changed: restore the old sentence (… the
    # `approved` flag on a re-cut row) and the middle arm reds.
    # MANIFEST_HEADER is the artifact's comment BLOCK, so each of its lines carries a
    # `# ` prefix that would otherwise land between two words of the sentence pinned —
    # strip it per line, then flatten.
    header = " ".join(
        " ".join(line.lstrip("#").split())
        for line in sm.MANIFEST_HEADER.splitlines()
    )
    assert "`approved` is a DERIVED row key" in header, (
        "MANIFEST_HEADER no longer states that `approved` is DERIVED — the mechanism by "
        "which a re-cut cannot refuse an unapproved addition is no longer recorded where "
        "the artifact's reader sees it"
    )
    assert "flag on a re-cut row" not in header, (
        "MANIFEST_HEADER claims an unapproved addition reds 'the `approved` flag on a "
        "re-cut row' — the false claim F3 corrected: `approved` is derived, so a re-cut "
        "cannot refuse anything (property 12 compares two identical derived values)"
    )
    assert "high_water_counts" in header and "INDEPENDENTLY" in header, (
        "MANIFEST_HEADER no longer names the `high_water_counts` growth pin, enforced "
        "INDEPENDENTLY of the re-cut by the base-ref-pinned tools/surface-guard.py, as "
        "the mechanism that actually reds an unapproved addition"
    )

def test_the_committed_manifest_carries_the_DERIVED_approval():
    """#8144: the flip has landed, so the committed copy carries the owner's approval.

    The staged two-PR split is over: `read_approval` derives the four values from
    `docs/product/canonical-mcp-tools.md`, `cut` copies them in, and `check` compares them
    (they are no longer in `NON_DERIVABLE_DOC_KEYS`). Asserting EQUALITY against the live
    derivation — rather than hardcoding the doc's values — is what makes this the invariant
    rather than a second copy of the document: if the doc's approval moves, this reds until
    a re-cut copies it.
    """
    sm = _load_manifest_tool()
    doc = _manifest()
    derived = sm.read_approval()
    assert doc["approval_status"] == derived["status"] == "approved", (
        "the committed manifest is not the approved copy — the flip (#8144) is missing"
    )
    for key, want in (
        ("approval_principal", derived["principal"]),
        ("approval_pr", derived["pr"]),
        ("approval_date", derived["date"]),
    ):
        assert doc[key] == want, (
            f"{key} is {doc[key]!r} in the committed copy but {want!r} derived from "
            "docs/product/canonical-mcp-tools.md — re-cut to copy the document"
        )


def test_cut_REFUSES_to_blank_recorded_approvals(monkeypatch, tmp_path, capsys, derived_baseline):
    """A re-cut must not be able to destroy an owner approval SILENTLY (#4598).

    On 2026-09-23 a re-cut landed on `main` through PR #4043 and carried six recorded owner
    approvals to zero. Nothing went red, because `approval` is NON_DERIVABLE: no derived
    property compares it, so the loss is invisible to every check that exists. The reset
    itself is still the documented control — what this pins is that it cannot happen
    without the operator saying so and seeing which rows they are dropping.
    """
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    prior = copy.deepcopy(_manifest())
    for row in prior["rows"]:
        row["approval"] = None
    approved_row = prior["rows"][0]["name"]
    prior["rows"][0]["approval"] = "#4173 @daniel-ospina"
    prior["approval_status"] = "pending-owner-approval"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")

    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    # No flag -> refuse, and the artifact is left EXACTLY as it was found.
    assert sm.cmd_cut(argparse.Namespace(commit=CUT_SHA)) == 1
    out = capsys.readouterr().out
    assert approved_row in out, f"the row it would drop is not named: {out}"
    assert "#4173 @daniel-ospina" in out, f"the approval value is not shown: {out}"
    assert path.read_text(encoding="utf-8") == before, "the refusal WROTE the manifest"

    # With the flag -> it proceeds, and STILL names every row it drops.
    assert sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True)) == 0
    out = capsys.readouterr().out
    assert "DROPPED" in out and approved_row in out, out
    written = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert all(r.get("approval") is None for r in written["rows"]), (
        "the flag was passed, so the reset is deliberate and expected — but a row kept an "
        "approval the re-cut should have cleared"
    )


def test_the_guard_REFUSES_an_UNREADABLE_baseline_rather_than_overwriting_it(
    monkeypatch, tmp_path, capsys, derived_baseline
):
    """An unreadable artifact is REFUSED — never silently overwritten.

    This flips the earlier reading. The artifact is the ONLY carrier of the owner's per-row
    approvals, and an unreadable one may well carry approvals that cannot be enumerated, so
    writing over it destroys them without ever naming them — the #4598 wipe again. "There is
    nothing to refuse for" was wrong: the refusal is precisely that the set is NOT enumerable.
    """
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    broken = "this: [is not\n  a manifest\n"
    path.write_text(broken, encoding="utf-8")

    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    assert sm.cmd_cut(argparse.Namespace(commit=CUT_SHA)) == 1
    assert path.read_text(encoding="utf-8") == broken, "the refusal WROTE the manifest"


def test_a_MISSING_baseline_still_cuts(monkeypatch, tmp_path, derived_baseline):
    """The first cut has no approvals to lose, and must keep working.

    The pair to the refusal above: the guard distinguishes MISSING (nothing to lose) from
    UNREADABLE (may carry something we cannot see). Conflating them would either block the
    first cut or reopen the silent overwrite.
    """
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    assert not path.exists()

    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    assert sm.cmd_cut(argparse.Namespace(commit=CUT_SHA)) == 0
    assert yaml.safe_load(path.read_text(encoding="utf-8"))["counts"]["tools"] >= 1


def test_the_guard_sees_a_RETIRED_row_approval(monkeypatch, tmp_path, capsys, derived_baseline):
    """The mutation evidence for the RETIRED half of the artifact.

    `retired:` rows carry `approval` too — retiring a name shrinks the surface and needs the
    same human approval, and `build_doc` blanks it there as well. A guard that walks only
    `rows:` passes this case GREEN while a recorded retirement approval is destroyed, which
    is the same silent wipe through the other door. Assert on the retired row specifically:
    a guard reading only `rows:` fails here.
    """
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    prior = copy.deepcopy(_manifest())
    for row in [*prior["rows"], *prior["retired"]]:
        row["approval"] = None
    assert prior["retired"], "fixture has no retired rows to test the retired arm with"
    retired_row = prior["retired"][0]["name"]
    prior["retired"][0]["approval"] = "#4598 @daniel-ospina"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")

    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    assert sm.cmd_cut(argparse.Namespace(commit=CUT_SHA)) == 1, (
        "a recorded approval on a RETIRED row did not stop the re-cut — the guard is "
        "reading `rows:` only"
    )
    out = capsys.readouterr().out
    assert retired_row in out and "#4598 @daniel-ospina" in out, out
    assert path.read_text(encoding="utf-8") == before, "the refusal WROTE the manifest"


def test_cut_refuses_when_the_declaration_cannot_be_IMPORTED(monkeypatch, capsys, tmp_path):
    """The REAL import branch — not a stand-in for it.

    The sibling test substitutes a raising `build_doc`, so the import inside it never runs.
    Here the declaration is unimportable in the interpreter, which is the failure the
    refusal contract was written for, and the artifact must still be left alone.
    """
    sm = _load_manifest_tool()
    target = tmp_path / "surface-manifest.yml"
    monkeypatch.setattr(sm, "MANIFEST_FILE", target)
    monkeypatch.setitem(sys.modules, "tortoise.tool_registry", None)
    assert sm.cmd_cut(argparse.Namespace(commit=CUT_SHA)) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "could not import the surface declaration" in out, out
    assert not target.exists(), "a refused cut wrote the baseline anyway"


@pytest.mark.parametrize(
    "document, needle",
    [
        pytest.param({"retired": []}, "rows", id="no-rows-list"),
        pytest.param({"rows": [], "retired": "tortoise_old"}, "retired", id="retired-not-a-list"),
    ],
)
def test_the_check_refuses_a_malformed_document_shape(
    tmp_path, monkeypatch, capsys, document, needle
):
    sm = _load_manifest_tool()
    path = tmp_path / "manifest.yml"
    path.write_text(yaml.safe_dump(document))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    assert sm.cmd_check(argparse.Namespace()) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and needle in out, out
    assert "Traceback" not in out


def test_the_check_refuses_an_order_table_missing_family_rank(tmp_path, monkeypatch, capsys):
    """`family_rank` is required by the DERIVATION, not only by this lint.

    Validating `keywords`/`tokens` alone let a table missing it pass the read and then
    escape as a bare KeyError out of `build_doc` — the traceback the refusal contract
    exists to prevent.
    """
    sm = _load_manifest_tool()
    table = dict(sm.load_order())
    table.pop("family_rank")
    path = tmp_path / "surface-order.yml"
    path.write_text(yaml.safe_dump(table))
    monkeypatch.setattr(sm, "ORDER_FILE", path)
    assert sm.cmd_check(argparse.Namespace()) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "family_rank" in out, out


@pytest.mark.parametrize(
    "damage",
    [
        pytest.param(lambda r: r.pop("keyword"), id="missing-column"),
        pytest.param(lambda r: r.__setitem__("family_rank", "first"), id="non-integer-rank"),
        pytest.param(lambda r: r.__setitem__("cluster", ["a", "list"]), id="non-string-cluster"),
    ],
)
def test_the_check_reports_a_malformed_row_instead_of_tracing(checker, tmp_path, damage):
    """A row that HAS a name but lacks a column the properties index is malformed EVIDENCE.

    It escaped as a bare KeyError/TypeError (`r["keyword"]`, then the family_rank sort)
    instead of the `::error::` refusal the contract promises.
    """
    doc = _manifest()
    row = next(r for r in doc["rows"] if not str(r["name"]).startswith("sdk:"))
    damage(row)
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "a malformed row did not red the check"
    assert "malformed row" in out, out
    assert "Traceback" not in out


def test_the_check_refuses_a_duplicate_row_name(checker, tmp_path):
    """ADVERSARIAL P1: a duplicated `sdk:` row made the artifact's CONTENT unverified.

    `_derivation_problems` keys rows by name, so a second row reusing an existing name is
    silently DROPPED. A doctored duplicate inserted BEFORE the true row — carrying a
    fabricated `class` and `job` — left both the drift check and the D2 guard GREEN
    (reproduced through the real CLI). No structural property sees `sdk:` rows at all, so
    nothing else noticed. Content that a name-keyed comparison cannot show must be refused.
    """
    doc = _manifest()
    sdk = next(r for r in doc["rows"] if str(r["name"]).startswith("sdk:"))
    doctored = dict(sdk, **{"class": "internal", "job": "fabricated by a duplicate row"})
    doc["rows"].insert(0, doctored)
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "a duplicate row name did not red the check"
    assert "duplicate" in out, out


def test_the_guard_refuses_a_duplicate_row_name(tmp_path):
    """The D2 expansion gate keys `baseline_sdk` / `baseline_retired_map` by name too."""
    doc = _manifest()
    sdk = next(r for r in doc["rows"] if str(r["name"]).startswith("sdk:"))
    doc["rows"].insert(0, dict(sdk, **{"class": "internal"}))
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 1, "a duplicate row name did not red the guard"
    assert "duplicate" in result.stdout, result.stdout


def test_the_guard_refuses_a_duplicate_retired_name(tmp_path):
    doc = _manifest()
    doc["retired"].insert(0, dict(doc["retired"][0], **{"use_instead": "fabricated"}))
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 1, "a duplicate retired name did not red the guard"
    assert "duplicate" in result.stdout, result.stdout


def test_the_check_reds_on_reordered_rows(checker, tmp_path):
    """ORDER is content.

    The nine structural properties pin only the NON-`sdk:` subsequence of `rows`, so moving
    every `sdk:` row to the FRONT of the frozen artifact passed `check` reporting all ten
    properties holding (adversarial finding). The derived order is compared like any other
    derived value.
    """
    doc = _manifest()
    sdk = [r for r in doc["rows"] if str(r["name"]).startswith("sdk:")]
    rest = [r for r in doc["rows"] if not str(r["name"]).startswith("sdk:")]
    assert sdk and rest, "the baseline must carry both kinds of row for this to mean anything"
    doc["rows"] = [*sdk, *rest]
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "reordering the artifact did not red the check"
    assert "not in the derived order" in out, out


# --- CYCLE 2: the gate's own fail-opens, found adversarially --------------------------
# A second review cycle attacked the D2 gate itself rather than the drift check, and found
# the strongest defect of the whole change: `surface-guard.py` keys SDK rows by `method`
# into a set, so a fabricated row for a brand-new public SDK method — new name, an
# existing method, `exemption: true` — passed the gate (verified: the same method WITHOUT
# the row was correctly refused; WITH it, exit 0). Renaming a real SDK row also passed.
# Every test below pins one close, and each has a mutation in the battery.


def test_the_guard_refuses_an_sdk_row_whose_name_is_not_its_method(tmp_path):
    """The SDK-row fail-open: a set of `method`s cannot stand in for the row SET.

    `baseline_sdk = {r["method"] for sdk rows}` means a row that renames the name while
    keeping a real method contributes nothing to the comparison. Measured before the fix:
    a fabricated `name: sdk:totally_new_and_unapproved` carrying an existing `method` and
    `exemption: true` → `OK … 151 public SDK methods (1 exempt)`, exit 0. The derivation
    emits `sdk:<method>` for every `sdk:` row, so that identity is the check (the
    count is whatever the surface is — 147 today, 150 when this was measured).
    """
    doc = _manifest()
    real = next(r for r in doc["rows"] if str(r["name"]).startswith("sdk:"))
    doc["rows"].append(dict(real, name="sdk:totally_new_and_unapproved", exemption=True))
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 1, "a fabricated SDK row passed the expansion gate"
    assert "do not identify their method" in result.stdout, result.stdout


def test_the_guard_refuses_a_renamed_sdk_row(tmp_path):
    """The weaker form of the same fail-open: renaming a real row, method untouched."""
    doc = _manifest()
    for row in doc["rows"]:
        if str(row["name"]).startswith("sdk:"):
            row["name"] = row["name"] + "_ghost"
            break
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 1, "a renamed SDK row passed the expansion gate"
    assert "do not identify their method" in result.stdout, result.stdout


@pytest.mark.parametrize(
    "bad_name",
    [
        pytest.param(None, id="null"),
        pytest.param(1, id="int"),
        pytest.param(["a", "b"], id="list-unhashable"),
    ],
)
def test_the_guard_refuses_a_malformed_row_name_instead_of_tracing(tmp_path, bad_name):
    """A non-string name crashed the gate OUTSIDE its own fail-closed contract.

    Measured before the fix: `name: null` → `AttributeError: 'NoneType' object has no
    attribute 'startswith'`; `name: [a, b]` → `TypeError: unhashable type: 'list'` from
    `{r["name"] for r in rows}`. A traceback exits 1, but it is not the refusal this gate
    promises, and `git grep` shows no other check reads those rows.
    """
    doc = _manifest()
    doc["rows"][0]["name"] = bad_name
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 1, "a malformed row name did not red the gate"
    assert "malformed row name" in result.stdout, result.stdout
    assert "Traceback" not in result.stdout + result.stderr


@pytest.mark.parametrize(
    "bad_served",
    [pytest.param(None, id="null"), pytest.param("", id="empty"), pytest.param("grpc", id="unknown")],
)
def test_the_guard_refuses_a_served_value_it_cannot_classify(tmp_path, bad_served):
    """A FALSY `served` turned a check OFF and the gate still printed OK.

    `if name.startswith("sdk:") or not row.get("served"): continue` skipped the
    served-surface comparison for `served: null` / `""` — the same defect class this file
    already fixed for a broken import — and printed `OK`. Only `http` / `stdio-only` occur
    on tool rows and only `sdk` on SDK rows (measured over all 232 rows).
    """
    doc = _manifest()
    row = next(r for r in doc["rows"] if not str(r["name"]).startswith("sdk:"))
    row["served"] = bad_served
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 1, f"`served: {bad_served!r}` skipped the check"
    assert "cannot classify" in result.stdout or "must be `served: sdk`" in result.stdout, result.stdout


def test_the_guard_refuses_an_sdk_row_not_served_as_sdk(tmp_path):
    doc = _manifest()
    row = next(r for r in doc["rows"] if str(r["name"]).startswith("sdk:"))
    row["served"] = "http"
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 1, "an SDK row claiming to be an HTTP tool was accepted"
    assert "must be `served: sdk`" in result.stdout, result.stdout


def test_the_exemption_control_is_usable_without_reding_the_drift_check(checker, tmp_path):
    """`exemption` is a HUMAN RECORDING — excluding it is what keeps the control reachable.

    `build_doc` emits `exemption: False` for every row, so while `exemption` was compared as
    a derived value, recording one (the path `tools/surface-guard.py` reads and CONTRIBUTING
    documents) made the REQUIRED check red with no legitimate way back — `cut` resets it to
    False forever. Measured before the fix: guard `OK … (1 exempt)`, check
    `FAIL row 'sdk:annotate_ask_hits' was hand-edited — exemption: recorded {True}, derived {False}`.
    """
    doc = _manifest()
    # A row that is NOT bound by a registered tool: `surface-guard` refuses an
    # exemption on a bound row ("an exemption records a fact that is no longer
    # true"), and #11609 lane B bound the first `sdk:` rows, so the population is
    # selected by that property instead of by position.
    row = next(r for r in doc["rows"]
               if str(r["name"]).startswith("sdk:")
               and "0 registered tool(s)" in str(r.get("dependency", "")))
    row["exemption"] = True
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 0, f"a recorded exemption is refused: {result.stdout}"
    assert "1 exempt" in result.stdout, result.stdout
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 0, f"a recorded exemption red the drift check: {out}"


def test_the_check_reds_on_reordered_retired_rows(checker, tmp_path):
    """The ROW order was pinned; the `retired` order was not (surviving mutation).

    Reversing `retired` in the baseline left `check` GREEN while the same edit to `rows`
    reds — the comparison is one line with two call sites, and only one was covered.
    """
    doc = _manifest()
    doc["retired"] = list(reversed(doc["retired"]))
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "reversing the retired block did not red the check"
    assert "retired" in out and "not in the derived order" in out, out


def test_the_check_refuses_a_duplicate_RETIRED_name(checker, tmp_path):
    """The reader's duplicate refusal covers both lists; only `rows` was asserted."""
    doc = _manifest()
    doc["retired"].insert(0, dict(doc["retired"][0], use_instead="fabricated"))
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "a duplicate retired name did not red the check"
    assert "duplicate" in out and "retired" in out, out


def test_the_check_refuses_a_baseline_with_no_cut_at_commit(checker, tmp_path):
    """`cut_at_commit` is excluded from the drift comparison, so this is all that pins it.

    It moved into `_read_manifest` because `cmd_render` slices it: a hand-edited
    `cut_at_commit: null` was a `TypeError` in the renderer and a mere problem in the check.
    """
    doc = _manifest()
    doc["cut_at_commit"] = None
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "a baseline with no cut_at_commit did not red the check"
    assert "::error::" in out and "cut_at_commit" in out, out


def test_the_check_reds_a_cut_commit_that_resolves_to_nothing(checker, tmp_path, monkeypatch):
    """#11057 review P2: `cut_at_commit` was EXCLUDED from the drift comparison and only
    shape-checked, so a baseline whose recorded commit exists nowhere in the repository
    passed every gate for eight review rounds while `cmd_render` published that sha to the
    owner.

    Measured at `3a95ee6b9`: `9542024cb…` was absent from the object database AND from the
    remote (`upload-pack: not our ref`), while the value it replaced resolved — `cut` writes
    `git rev-parse HEAD` in whatever worktree it runs in, and that head was rebased away.
    The probe is INJECTED so the verdict does not depend on this checkout's clone shape —
    and ⛔ it must be the symbol the code READS (`cut_commit_verdict` / `cut_commit_resolves`),
    not `commit_present`: #11057's merge moved `provenance_report`'s default resolution probe
    and left this control stubbing the old one, so its verdict became a function of the
    ambient checkout's DEPTH — green in a full clone, RED in `test-slow`'s `fetch-depth: 1`
    clone (CI run 42180602757, `test-slow (b)`). `..._stub_are_the_ones_the_check_reads`
    pins the seam so the next refactor reds there instead of going quiet.
    """
    doc = _manifest()
    doc["cut_at_commit"] = "0123456789abcdef0123456789abcdef01234567"
    # TWO layers refuse this, and the merge kept both. This call pins the READ-TIME one:
    # `_read_manifest` (via `cut_commit_verdict`) refuses with the fabricated wording, so
    # `cmd_check` never reaches `provenance_report`'s own "does not resolve" arm — which is
    # pinned by the call below, the one `check_provenance=False` callers and any future
    # reader hit.
    monkeypatch.setattr(
        checker, "cut_commit_verdict",
        lambda sha: (checker.CUT_FABRICATED, "no such object in this repository"),
    )
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "a `cut_at_commit` that resolves to nothing did not red the check"
    assert "NOT a commit" in out and doc["cut_at_commit"] in out, out
    # The LINT's own arm, reached the way a `check_provenance=False` reader reaches it: the
    # record passes the read-time shape/fabrication gate and the resolution probe reds it.
    monkeypatch.setattr(
        checker, "cut_commit_verdict", lambda sha: (checker.CUT_RESOLVED, ""))
    monkeypatch.setattr(checker, "cut_commit_resolves", lambda sha: False)
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "the lint accepted a `cut_at_commit` that does not resolve"
    assert "does not resolve" in out and doc["cut_at_commit"] in out, out
    problems, _unprovable = checker.provenance_report(
        doc, resolve=lambda sha: False)
    assert any("does not resolve" in problem for problem in problems), problems


def test_the_probes_these_provenance_tests_stub_are_the_ones_the_check_reads(
    checker, monkeypatch,
):
    """The controls around this one are clone-shape independent ONLY while they stub the
    probe `provenance_report` actually reads — so the seam is pinned BEHAVIOURALLY here.

    #11057's merge gave the defaults a new implementation (`cut_commit_resolves`, bridging
    #10914's `cut_commit_verdict`) while three controls went on stubbing `commit_present`.
    Their verdicts then depended on how much history the checkout had: green in a full
    clone, RED in `test-slow`'s `fetch-depth: 1` clone — CI run 42180602757, `test-slow (b)`,
    3 failed / 892 passed — for a record that is correct. A source grep would not have
    caught it either; stubbing the symbol and reading the verdict does: if the default probe
    moves again, the stubs above go inert and THIS reds instead of three controls silently
    becoming environment-dependent.
    """
    doc = _manifest()
    monkeypatch.setattr(checker, "cut_commit_verdict", lambda sha: (checker.CUT_RESOLVED, ""))
    monkeypatch.setattr(checker, "cut_commit_resolves", lambda sha: False)
    problems, unprovable = checker.provenance_report(doc)
    assert unprovable is None, problems
    assert any("does not resolve" in p for p in problems), problems
    monkeypatch.setattr(checker, "cut_commit_resolves", lambda sha: True)
    monkeypatch.setattr(checker, "on_default_branch", lambda sha, root=None: False)
    problems, _ = checker.provenance_report(doc)
    assert any("NOT in" in p for p in problems), problems


def test_the_check_does_not_red_when_the_checkout_cannot_answer(checker, tmp_path, monkeypatch):
    """A SHALLOW checkout must not be read as "the recorded commit does not exist".

    `actions/checkout@v4` defaults to `fetch-depth: 1`, so every job that does not ask for
    history is shallow by construction and an ancestor commit is absent from it. Reding
    there would fail every PR for a correct record; the honest output is a remedy, and a
    gate that says NOTHING in that state is how this stayed invisible.
    """
    doc = _manifest()
    monkeypatch.setattr(checker, "cut_commit_resolves", lambda sha: None)
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 0, out
    assert "UNPROVABLE" in out and "--unshallow" in out, out


def test_the_provenance_strict_arm_reds_a_checkout_that_cannot_answer(checker, tmp_path, monkeypatch):
    """The strict arm is what makes the CI step fail CLOSED (#11057).

    The `surface-guard` step runs on a `fetch-depth: 0` checkout and passes
    `--provenance-strict`. Without this arm, dropping that depth would degrade the gate to
    a notice and nobody would see the loss — a no-op gate with a green tick beside it.
    """
    doc = _manifest()
    monkeypatch.setattr(checker, "cut_commit_resolves", lambda sha: None)
    rc, out = _check(checker, doc, tmp_path, strict=True)
    assert rc == 1, "the strict arm accepted a checkout that cannot answer"
    assert "UNPROVABLE" in out and "requires a checkout that CAN answer" in out, out


def test_the_committed_cut_commit_resolves_wherever_the_checkout_can_answer():
    """The record this repo actually ships must be checkable — not just well-shaped.

    `is not False` rather than `is True`: a shallow/partial clone cannot answer at all, and
    the answer to that is a deeper checkout, never a verdict (the remedy arm above). The
    assertion still fails on a tree that ships the pre-fix value, because a FULL clone
    returns `False` for a commit that does not exist.
    """
    sm = _load_manifest_tool()
    sha = _manifest()["cut_at_commit"]
    present = sm.commit_present(sha)
    if present is None:
        pytest.skip(
            f"`cut_at_commit` {sha} cannot be resolved in this checkout (shallow or "
            "partial clone) — re-run with full history (`git fetch --unshallow`) to check it"
        )
    assert present is True, (
        f"`cut_at_commit` {sha} is recorded in config/surface-manifest.yml but does not "
        "resolve to a commit in this repository — re-cut at a published commit "
        "(`cut --commit <sha>`), or correct the field explicitly"
    )


def test_the_check_reds_a_cut_commit_that_resolves_but_is_not_in_the_default_branch(
    checker, tmp_path, monkeypatch,
):
    """#11057 review F1: RESOLUTION IS NOT SURVIVAL, and this is the whole finding.

    A LANE commit resolves in the PR's own CI — `actions/checkout@v4` with
    `fetch-depth: 0` fetches every head, so `commit_present` answers `True` right up to the
    moment the PR lands. `.mergify.yml::merge_method: squash` then never creates that SHA
    on `main`, and `delete_branch_on_merge: true` removes its only ref, so every later
    clone answers `False` — and the step this PR makes REQUIRED would red `main`
    permanently. An ancestry requirement is the only durable form of the record.

    Non-vacuous on the pre-fix property, which asked only about resolution: with
    `commit_present -> True` it returned `[]` and exited 0 over exactly this record.
    """
    doc = _manifest()
    doc["cut_at_commit"] = "9cd6cf28e6d45abd7790fbaf74d33c17b6c18044"  # a lane-only commit
    # ⛔ Stub the READER (`cut_commit_verdict`) and the LINT's own resolution probe
    # (`cut_commit_resolves`) — never `commit_present`, which is not the symbol
    # `provenance_report` reads (see `..._stub_are_the_ones_the_check_reads`). Without the
    # reader stub the case is also object-database dependent: the lane commit is present in
    # a worktree that fetched this branch and absent (→ fabricated, `NOT a commit`) in any
    # fresh clone, so a full clone would red for the wrong reason.
    monkeypatch.setattr(checker, "cut_commit_verdict", lambda sha: (checker.CUT_RESOLVED, ""))
    monkeypatch.setattr(checker, "cut_commit_resolves", lambda sha: True)
    monkeypatch.setattr(checker, "on_default_branch", lambda sha, root=None: False)
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "a `cut_at_commit` outside the default branch did not red the check"
    assert "NOT in" in out and "squash" in out, out
    assert doc["cut_at_commit"] in out, out


def test_the_check_does_not_red_an_ancestry_question_it_cannot_answer(
    checker, tmp_path, monkeypatch,
):
    """Truncated history is a remedy, not a verdict — for the ancestry half too.

    `git merge-base --is-ancestor` does not complain about a shallow clone: it walks what
    it has and exits 1, which reads as "not on main". So the probe must refuse to answer,
    and the strict arm is what turns that refusal into the CI red (the case above).
    """
    doc = _manifest()
    monkeypatch.setattr(checker, "cut_commit_verdict", lambda sha: (checker.CUT_RESOLVED, ""))
    monkeypatch.setattr(checker, "cut_commit_resolves", lambda sha: True)
    monkeypatch.setattr(checker, "on_default_branch", lambda sha, root=None: None)
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 0, out
    assert "UNPROVABLE" in out and "default branch's history" in out, out
    rc, out = _check(checker, doc, tmp_path, strict=True)
    assert rc == 1, "the strict arm accepted a checkout that cannot answer the ancestry half"


def test_the_committed_cut_commit_is_in_the_default_branch_history():
    """The record this repo ships must SURVIVE its own merge model — not merely resolve.

    `is not False` rather than `is True`: a shallow/partial clone cannot answer at all, and
    the answer to that is a deeper checkout, never a verdict. On a FULL clone the pre-fix
    value (`9cd6cf28e6`, reachable only from `p0-hosted-search-2`) returns `False` here.
    """
    sm = _load_manifest_tool()
    sha = _manifest()["cut_at_commit"]
    in_history = sm.on_default_branch(sha)
    if in_history is None:
        pytest.skip(
            f"`cut_at_commit` {sha} cannot be checked in this checkout (shallow or partial "
            "clone, or no default-branch ref) — re-run with full history to check it"
        )
    assert in_history is True, (
        f"`cut_at_commit` {sha} resolves but is NOT in the default branch's history, so it "
        "will exist nowhere once this branch is squash-merged and deleted — record the "
        "`main` commit the baseline was cut against (`cut --commit <sha-in-main>`)"
    )


def test_the_guard_grades_the_same_two_questions_from_its_own_copy(tmp_path):
    """#11057 review F2: the PINNED copy must answer both halves itself.

    `tools/surface-guard.py` is the one gate CI restores from the base ref, so a provenance
    rule that only the PR's `tools/surface_manifest.py` enforces is a rule the PR under test
    can delete in the same commit that records a SHA no clone resolves. This exercises the
    guard's own probes (injected, so the verdict does not depend on this clone's shape) and
    asserts it never imports the sibling module it must not trust.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "surface_guard_pinned", ROOT / "tools" / "surface-guard.py"
    )
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)

    doc = _manifest()
    guard._commit_present = lambda sha, root=None: True
    guard._on_default_branch = lambda sha, root=None: False
    problems, cannot = guard._provenance_problems(doc)
    assert problems and "NOT in" in problems[0], (problems, cannot)
    assert cannot is None

    guard._on_default_branch = lambda sha, root=None: None
    problems, cannot = guard._provenance_problems(doc)
    assert problems == [] and "UNPROVABLE" in cannot, (problems, cannot)
    problems, _ = guard._provenance_problems(doc, strict=True)
    assert problems, "the guard's strict arm accepted a checkout that cannot answer"

    guard._commit_present = lambda sha, root=None: False
    problems, _ = guard._provenance_problems(doc)
    assert problems and "does not resolve" in problems[0], problems

    # #11057 review P1, the pinned copy: a REF NAME passes every probe (a branch is its own
    # ancestor), so this copy must refuse the SHAPE before it probes anything.
    doc["cut_at_commit"] = "main"
    problems, cannot = guard._provenance_problems(doc)
    assert problems and "not an OBJECT ID" in problems[0], (problems, cannot)
    assert cannot is None, "a malformed record is a PROVEN defect, never an \"unprovable\""


def test_the_pinned_guard_reds_a_baseline_with_NO_cut_commit():
    """#11057 review FINDING 1 — the pinned copy FAILED OPEN on an ABSENT record.

    `tools/surface-guard.py` is the one gate CI restores from the base ref, and it used to
    answer `[], None` — PASS — when `cut_at_commit` was gone, on the rationale that the
    field's SHAPE is `_read_manifest`'s refusal. But `_read_manifest` lives in
    `tools/surface_manifest.py`, the copy a PR CAN edit (that is what the pin exists for),
    so the presence half of this rule was enforced only by the un-pinned copy: a PR that
    DELETED the field kept the REQUIRED `surface-guard` leg green while the two questions
    this arm asks went unasked. Deleting the evidence is a smaller edit than forging it.

    Both absences are refused, and neither is ever reported as "unprovable" — a record that
    names no commit is a defect in every clone, not a limit of this one.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "surface_guard_pinned_absence", ROOT / "tools" / "surface-guard.py"
    )
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)

    doc = _manifest()
    doc.pop("cut_at_commit")
    problems, cannot = guard._provenance_problems(doc)
    assert problems and "records no `cut_at_commit`" in problems[0], (problems, cannot)
    assert cannot is None, "an absent record is a PROVEN defect, never an \"unprovable\""

    # `cut_at_commit: null` / `` is the same defect reached by emptying the field instead of
    # deleting it, and it must not be treated as "nothing to check" either.
    for empty in (None, ""):
        doc["cut_at_commit"] = empty
        problems, cannot = guard._provenance_problems(doc)
        assert problems and "records no `cut_at_commit`" in problems[0], (empty, problems)
        assert cannot is None, empty


def test_the_required_guard_leg_reds_a_baseline_that_deletes_the_record(tmp_path):
    """The same defect end-to-end, through the gate CI actually runs (`--manifest`).

    The unit arm above pins the branch; this pins the VERDICT a green CI tick would have
    carried: the guard's own `main` must `die` on the un-pinned copy's favourite bypass —
    strip `cut_at_commit` from `config/surface-manifest.yml` — instead of exiting 0 with the
    rest of the baseline unchanged (which is exactly what it did before this fix). The
    message is asserted, not just the exit code: a red from a sibling check would otherwise
    make this test pass while the provenance arm stayed asleep.
    """
    doc = _manifest()
    doc.pop("cut_at_commit")
    result = _run("tools/surface-guard.py", "--manifest", _write(doc, tmp_path))
    assert result.returncode == 1, (
        "the PINNED guard passed a baseline with no recorded cut commit — the presence "
        f"half of the rule is then enforced only by the copy a PR can edit:\n{result.stdout}"
    )
    assert "records no `cut_at_commit`" in result.stdout, result.stdout


def test_a_ref_name_is_not_a_cut_commit_even_when_every_probe_says_yes(checker, tmp_path, monkeypatch):
    """#11057 review P1 — the gate accepted a REF NAME and reported the record VERIFIED.

    `cut_at_commit: main` is a valid REVISION, so `git cat-file -e 'main^{commit}'` and
    `git merge-base --is-ancestor main <ref>` both exit 0 — measured on a scratch repo, and
    structurally so: a branch is its own ancestor. The probes are injected as `True` here,
    which is exactly what the real ones answer for `main`, so the pre-fix code returned `[]`
    and exited 0 over a record that names NO COMMIT AT ALL — and `cmd_render` published
    `Cut against main` to `docs/product/mcp-sdk-surface.md` as the commit it was cut from.
    The refusal must precede the probes, because a probe is what cannot tell a ref from a sha.
    """
    doc = _manifest()
    doc["cut_at_commit"] = "main"
    consulted: list[str] = []
    monkeypatch.setattr(
        checker, "commit_present", lambda sha, root=None: consulted.append("resolve") or True
    )
    monkeypatch.setattr(
        checker, "on_default_branch", lambda sha, root=None: consulted.append("reach") or True
    )
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "a `cut_at_commit` naming a REF, not a commit, did not red the check"
    # The READER refuses first now (`_read_manifest` → `cut_commit_verdict`), because a ref
    # is not a full object id; the object-id arm below is reached only by a CALLER that did
    # not come through the reader (`provenance_report` is importable on its own) — so it is
    # pinned directly rather than through the CLI. Both grade the same predicate since
    # #11057 review P2, which is what `test_every_copy_grades_the_same_object_id_shapes`
    # holds.
    assert "not a full 40-character" in out and "'main'" in out, out
    problems, _unprovable = checker.provenance_report(
        doc, resolve=lambda sha: True, reachable=lambda sha: True)
    assert any("not an OBJECT ID" in problem for problem in problems), problems
    assert consulted == [], (
        "the shape refusal must run BEFORE the probes — both of them answer `yes` for a ref, "
        f"which is the whole defect (probes consulted: {consulted})"
    )


def test_the_cut_refuses_to_record_a_ref_name(tmp_path, monkeypatch, capsys):
    """#11057 review P1's WRITE half: `cut --commit` was never validated.

    `cmd_cut` wrote `commit or $(git rev-parse HEAD)` verbatim, so `cut --commit main` landed
    exactly the record the gate above now refuses — and nothing on the way in said so. A gate
    at read time is the backstop; a refusal at write time is what stops a broken baseline
    being committed in the first place.
    """
    sm = _load_manifest_tool()
    target = tmp_path / "surface-manifest.yml"
    monkeypatch.setattr(sm, "MANIFEST_FILE", target)
    rc = sm.cmd_cut(argparse.Namespace(commit="origin/main", allow_approval_reset=False))
    assert rc == 1, "`cut --commit <ref>` was accepted and would record a ref as the cut commit"
    out = capsys.readouterr().out
    assert "REFUSED" in out and "not an object id" in out, out
    assert not target.exists(), "the refused cut still wrote a baseline"


@pytest.mark.parametrize(
    "shape, value",
    [
        pytest.param("full-40", "af36e9240f30cf7f3ec37f1d82a18a91d45c08e0", id="full-40"),
        pytest.param("abbrev-7", "af36e92", id="abbrev-7"),
        pytest.param("abbrev-12", "af36e9240f30", id="abbrev-12"),
        pytest.param("abbrev-39", "af36e9240f30cf7f3ec37f1d82a18a91d45c08e", id="abbrev-39"),
        pytest.param(
            "over-40", "af36e9240f30cf7f3ec37f1d82a18a91d45c08e0ff", id="over-40"),
        pytest.param(
            "upper-40", "AF36E9240F30CF7F3EC37F1D82A18A91D45C08E0", id="upper-40"),
        pytest.param("ref", "main", id="ref"),
        pytest.param("rev-expr", "HEAD~1", id="rev-expr"),
        pytest.param("empty", "", id="empty"),
    ],
)
def test_every_copy_grades_the_same_object_id_shapes(monkeypatch, shape, value):
    """#11057 review P2 — ONE predicate for "is this a valid `cut_at_commit`", in all copies.

    Measured at `28e6a62f63`: `cut --commit af36e92` passed the write gate (`_is_object_id`
    accepted 7-40) and `build_doc` wrote that value verbatim, while the READ path
    (`cut_commit_verdict`, a 40-char regex) called the same string `fabricated` — so the
    required `check --provenance-strict` reded a baseline whose record RESOLVES and is an
    ancestor of `main`, saying the commit does not exist. `tools/surface-guard.py` — the copy
    a PR cannot edit — stayed green on that same record, so the two answered one question two
    ways. Pre-fix this case fails for every abbreviation: the write copy said `True` while the
    read copy said `fabricated`.
    """
    sm = _load_manifest_tool()
    guard = _load_guard()
    accepted = len(value) == 40 and all(c in "0123456789abcdef" for c in value)
    assert sm._is_object_id(value) is accepted, (shape, value)
    assert guard._is_object_id(value) is accepted, (
        f"the pinned copy grades {shape!r} differently from the generator's copy — one gate, "
        "two answers")
    # …and the SHAPE gate and the RESOLUTION probe now agree: a value the shape gate refuses
    # is refused without asking git, and a value it accepts is actually probed.
    calls = _stub_git(monkeypatch, sm, rc=0, stderr="", shallow="false")
    verdict, _why = sm.cut_commit_verdict(value)
    if accepted:
        assert verdict == sm.CUT_RESOLVED, (shape, verdict)
        assert calls, "a full object id must actually be probed"
    else:
        assert verdict == sm.CUT_FABRICATED, (shape, verdict)
        assert calls == [], f"a refused shape shelled out to git anyway: {calls}"


def test_cut_REFUSES_an_abbreviated_commit_the_read_path_calls_fabricated(
    tmp_path, monkeypatch, capsys, derived_baseline
):
    """The WRITE half of #11057 review P2 — and the abbreviation used here RESOLVES.

    `git cat-file -e 'af36e92^{commit}'` exits 0 in this repository and the commit is an
    ancestor of `main`, which is exactly why the old 7-40 write gate let it through: `cut`
    exited 0, wrote the baseline, and the required check then refused that baseline as naming
    a commit that does not exist. Pre-fix this fails twice over — rc is 0 and the file is
    written.
    """
    sm = _load_manifest_tool()
    target = tmp_path / "surface-manifest.yml"
    monkeypatch.setattr(sm, "MANIFEST_FILE", target)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    rc = sm.cmd_cut(argparse.Namespace(commit="af36e92", allow_approval_reset=False))
    assert rc == 1, "an abbreviated `--commit` was accepted and would be recorded verbatim"
    out = capsys.readouterr().out
    assert "REFUSED" in out and "full object id" in out, out
    assert not target.exists(), "the refused cut still wrote a baseline"
    # The FULL id of the same commit is accepted, so the refusal is about the SHAPE and not
    # about which commit was named.
    assert sm.cmd_cut(argparse.Namespace(
        commit="af36e9240f30cf7f3ec37f1d82a18a91d45c08e0", allow_approval_reset=False)) == 0


def test_an_abbreviated_sha_is_NEVER_described_as_not_resolving(checker):
    """#11057 review P2 — the false STATEMENT, not only the disagreement.

    `provenance_report` is importable on its own, and its shape arm sits BEFORE the probes.
    With the old 7-40 predicate an abbreviation cleared the shape arm and fell through to the
    resolution probe — which returned `fabricated` for any value shorter than 40 — so the
    problem printed was "does not resolve to a commit in this repository", about a commit that
    does resolve in this very checkout. The shape arm must name the SHAPE instead, and it is
    the SHAPE arm's predicate — not the probe — that was wrong: `cut_commit_resolves` is
    asserted below to still refuse the abbreviation, so the case stays a shape refusal once
    the two copies agree.
    """
    assert checker.cut_commit_resolves("af36e92") is False, (
        "the resolution probe no longer refuses an abbreviation, so this test would pass "
        "vacuously")
    problems, unprovable = checker.provenance_report({"cut_at_commit": "af36e92"})
    assert unprovable is None
    assert len(problems) == 1, problems
    assert "does not resolve" not in problems[0], (
        "the gate told the operator an abbreviated-but-RESOLVABLE commit does not exist — the "
        f"false reason this finding is about: {problems[0]}")
    assert "not an OBJECT ID" in problems[0] and "af36e92" in problems[0], problems[0]


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=True
    ).stdout.strip()


def test_a_stale_default_branch_ref_is_unprovable_while_a_diverged_commit_is_still_a_defect(tmp_path):
    """#11057 review P2 — a LAGGING `origin/main` produced a false red with a false reason.

    Measured on a scratch repo, the way a reviewer's clone behaves: with
    `refs/remotes/origin/main` one commit BEHIND a commit that IS on main's tip, the forward
    probe exits 1, and the pre-fix code returned `False` — which `check` renders as "lives
    only on a lane branch … correct the field", i.e. it tells a reader to hand-edit a CORRECT
    record. A remote-tracking ref is only as fresh as the last fetch.

    The reverse question separates that ambiguity from real absence, and the second half of
    this test is what keeps the F1 gate sharp: a commit genuinely off the default branch
    (neither side an ancestor) must STILL answer `False`, or the protection this PR adds for
    a lane SHA that will strand `main` would be gone.
    """
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "f").write_text("a\n")
    _git(repo, "add", "f")
    _git(repo, "commit", "-qm", "A")
    a = _git(repo, "rev-parse", "HEAD")
    (repo / "f").write_text("b\n")
    _git(repo, "commit", "-qam", "B")
    b = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "-b", "lane", a)  # a lane commit carrying none of B
    (repo / "g").write_text("c\n")
    _git(repo, "add", "g")
    _git(repo, "commit", "-qm", "D")
    d = _git(repo, "rev-parse", "HEAD")
    _git(repo, "checkout", "-q", "main")

    sm = _load_manifest_tool()
    guard = _load_guard()

    # STALE: origin/main is A, the recorded commit B is on main's tip. Pre-fix: `False` + a
    # message telling the reader to correct a correct record.
    _git(repo, "update-ref", "refs/remotes/origin/main", a)
    assert sm.on_default_branch(b, root=repo) is None, (
        "a default-branch ref BEHIND a correct record must be UNPROVABLE, not a false "
        "`not on main` — that red tells the reader to hand-edit a correct record"
    )
    assert guard._on_default_branch(b, root=repo) is None, (
        "the PINNED gate copy must answer the stale-ref case the same way — it is the arm a "
        "PR cannot edit, so a divergence between the copies is a bypass"
    )

    # DIVERGED: origin/main is B, the record is D, and neither is an ancestor of the other.
    # This is a proven defect and must stay one (#11057 F1).
    _git(repo, "update-ref", "refs/remotes/origin/main", b)
    assert sm.on_default_branch(d, root=repo) is False, (
        "a commit genuinely off the default branch must STILL be a proven defect — this is "
        "the arm that reds a lane SHA before it strands `main`"
    )
    assert guard._on_default_branch(d, root=repo) is False


# ── `cut_at_commit` is PROVENANCE, and `_read_manifest` is its only gate ──────
#
# The field is excluded from the drift comparison, so before `cut_commit_verdict` the ONLY
# thing that touched it was a non-empty-string assertion: a value naming no object at all
# passed `check`, `render`, `cut` and `tools/surface-guard.py`, while `cmd_render` slices it
# to nine characters for the document's header — so the corruption was invisible in the
# rendered document too. Measured on #10914: `911a1e240c16c37a1a8e0f2bc46dba9dd8ae2a90`, an
# abbreviation whose 30-char tail had been INVENTED, in the one commit whose whole purpose
# was to record that provenance. The real merge commit is
# `911a1e240c2415b094b370f32a2a24f88a5fb1ea`.
#
# Every arm below is driven through a STUBBED `_git`, because the verdict depends on what
# the clone can answer (shallow vs full, promisor remote vs not) and a test that asserted
# one of those would pass or fail on the checkout rather than on the code.

#: The value from the finding: shape-valid, 30 of its 40 chars invented.
FABRICATED_SHA = "911a1e240c16c37a1a8e0f2bc46dba9dd8ae2a90"


def _stub_git(monkeypatch, sm, *, rc=1, stderr="fatal: Not a valid object name", shallow="false"):
    """Replace `_git` with the two answers the verdict reads; assert nothing else is asked."""
    calls: list[tuple[str, ...]] = []

    def fake_git(*args: str):
        calls.append(args)
        if args[:2] == ("cat-file", "-e"):
            return rc, "", stderr
        if args[:2] == ("rev-parse", "--is-shallow-repository"):
            return 0, shallow, ""
        raise AssertionError(f"cut_commit_verdict asked git something unexpected: {args}")

    monkeypatch.setattr(sm, "_git", fake_git)
    return calls


def _baseline_at(tmp_path, **overrides) -> Path:
    doc = _manifest()
    doc.update(overrides)
    path = tmp_path / "baseline.yml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
    return path


def test_the_committed_cut_at_commit_is_a_full_sha_and_the_resolved_arm_works():
    """The artifact's own value, plus real git on the one object every clone holds.

    The shape half is hermetic and would have caught the abbreviation this finding is
    about; the resolution half runs against `HEAD` because that object is present in
    every checkout — shallow, partial, or full — so the arm is measured without assuming
    history.
    """
    sm = _load_manifest_tool()
    sha = _manifest()["cut_at_commit"]
    assert re.fullmatch(r"[0-9a-f]{40}", sha), (
        f"`cut_at_commit: {sha}` is not a full 40-char lowercase sha — `cut` records "
        "`git rev-parse HEAD`, so an abbreviated value cannot have come from the generator")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    assert head.returncode == 0, head.stderr
    verdict, why = sm.cut_commit_verdict(head.stdout.strip())
    assert verdict == sm.CUT_RESOLVED, f"the resolved arm does not resolve HEAD: {verdict} / {why}"
    # `HEAD` resolves; a well-formed value that names no commit does not. In a shallow
    # clone this can only reach UNPROVABLE, so the assertion is the NEGATIVE one.
    assert sm.cut_commit_verdict("deadbeef" * 5) != sm.CUT_RESOLVED


def test_a_fabricated_cut_at_commit_REFUSES_even_where_nothing_is_missing(
        monkeypatch, tmp_path):
    """A full clone that holds no such object is a DISPROOF: refuse, do not warn."""
    sm = _load_manifest_tool()
    _stub_git(monkeypatch, sm, rc=1, stderr="fatal: Not a valid object name", shallow="false")
    assert sm.cut_commit_verdict(FABRICATED_SHA)[0] == sm.CUT_FABRICATED
    with pytest.raises(sm.SurfaceEvidenceUnreadable) as excinfo:
        sm._read_manifest(_baseline_at(tmp_path, cut_at_commit=FABRICATED_SHA))
    assert FABRICATED_SHA in str(excinfo.value)
    assert "NOT a commit" in str(excinfo.value)


def test_a_promisor_remotes_refusal_is_a_DISPROOF_even_in_a_SHALLOW_clone(monkeypatch):
    """The arm that makes this gate bite on the fleet's own checkouts.

    `blob:none` promisor clones are shallow AND remote-backed: asking for an object the
    remote does not have returns rc=128 with `not our ref`, which is the remote ANSWERING.
    Keying only on shallowness would report UNPROVABLE here — i.e. it would not have
    caught the very value this finding is about, on the very checkout that holds it.
    """
    sm = _load_manifest_tool()
    _stub_git(
        monkeypatch, sm, rc=128,
        stderr=f"fatal: remote error: upload-pack: not our ref {FABRICATED_SHA}",
        shallow="true")
    verdict, why = sm.cut_commit_verdict(FABRICATED_SHA)
    assert verdict == sm.CUT_FABRICATED, (
        f"a remote's \"not our ref\" was not read as a disproof ({verdict}): {why}")
    assert "has no such object" in why, why


def test_a_shallow_clone_that_cannot_answer_is_UNPROVABLE_and_NEVER_SILENT(
        checker, monkeypatch, tmp_path):
    """Fail-open is the defect, but a FALSE BLOCK on a healthy tree is not the fix.

    The required `surface-guard` job checks out at the default `fetch-depth: 1`, and
    `cut_at_commit` names an ancestor rather than the head, so absence there proves
    nothing. The arm is therefore UNPROVABLE — and `check` NAMES it instead of returning a
    green that reads as verified (the same shape `changes` prints for the capstone ordering
    gate on its shallow path).
    """
    sm = _load_manifest_tool()
    _stub_git(monkeypatch, sm, rc=1, stderr="fatal: Not a valid object name", shallow="true")
    verdict, why = sm.cut_commit_verdict(FABRICATED_SHA)
    assert verdict == sm.CUT_UNPROVABLE, verdict
    assert "SHALLOW" in why, why
    # A healthy tree in a shallow clone must NOT red: `_read_manifest` returns the doc.
    assert sm._read_manifest(_baseline_at(tmp_path))["cut_at_commit"]
    # …and the unverified arm is stated, not silent. The stub goes on the SAME module
    # instance `cmd_check` runs from (`checker`), never on a second load: a stub on a
    # sibling instance leaves the real `git` in place and the test then measures the
    # checkout instead of the code.
    _stub_git(monkeypatch, checker, rc=1, stderr="fatal: Not a valid object name", shallow="true")
    doc = _manifest()
    doc["cut_at_commit"] = FABRICATED_SHA
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 0, f"a shallow checkout red the check on a provenance it cannot see:\n{out}"
    assert "NOT VERIFIED" in out and FABRICATED_SHA in out, out


def test_a_git_call_that_never_answers_is_ABANDONED_on_the_clock(monkeypatch):
    """The gate must never HANG a required check: a stuck `git` is bounded, not waited on.

    Measured on the `cmux` cell 2026-11-19: this checkout's object store had grown to
    27,394 packfiles, so `git cat-file -e <an absent sha>` walked every pack (115 s of CPU
    and still running) AFTER the promisor remote refused it. `_git` had no bound, so
    `surface-guard` did not refuse — it never answered, and only pytest's own 300 s
    timeout ended the run. A bound turns "cannot answer" into the verdict this module
    already has for it.
    """
    sm = _load_manifest_tool()
    seen: list[float | None] = []

    def fake_run(*_a, **kwargs):
        seen.append(kwargs.get("timeout"))
        raise subprocess.TimeoutExpired(cmd="git cat-file -e", timeout=kwargs.get("timeout"))

    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    rc, out, err = sm._git("cat-file", "-e", f"{FABRICATED_SHA}^{{commit}}")
    assert seen and seen[0] == sm._GIT_TIMEOUT_S, (
        f"the git call was not bounded (timeout={seen}), so a wedged promisor lookup can block "
        "the required `surface-guard` job with no upper limit")
    assert rc == sm._GIT_TIMED_OUT_RC, (rc, out, err)
    assert out == ""
    assert "did not answer within" in err and str(sm._GIT_TIMEOUT_S) in err, err


def test_an_ABANDONED_git_call_is_UNPROVABLE_and_never_a_fabrication(monkeypatch):
    """A timed-out probe answered NOTHING, so it can neither prove nor disprove the object.

    Non-vacuity: the stub sets `shallow="false"`, i.e. the arm that WOULD refuse
    (`fabricated`) if the timeout were not handled first. Deleting the sentinel arm reds
    this row with `fabricated`, which on a merely SLOW checkout is a false refusal of a
    healthy record.
    """
    sm = _load_manifest_tool()
    _stub_git(
        monkeypatch, sm, rc=sm._GIT_TIMED_OUT_RC,
        stderr="git cat-file -e … did not answer within 30s and was abandoned",
        shallow="false")
    verdict, why = sm.cut_commit_verdict(FABRICATED_SHA)
    assert verdict == sm.CUT_UNPROVABLE, (
        f"an abandoned probe read as {verdict!r} ({why}): a bounded call must not be graded as "
        "a proven absence")
    assert "did not answer within" in why, why
    # The lint's three-valued probe reads the SAME verdict function, so it must be None
    # (red an unresolvable record, stay silent where the clone cannot answer).
    assert sm.cut_commit_resolves(FABRICATED_SHA) is None, (
        "the lint probe did not follow the verdict for an abandoned call")


def test_a_TIMED_OUT_shallow_probe_is_UNPROVABLE_and_never_a_proven_absence(monkeypatch):
    """The SECOND `_git` probe is bounded too, and its timeout is not an answer either.

    `cut_commit_verdict` bounds two calls: `cat-file -e` (does this clone hold the object)
    and `rev-parse --is-shallow-repository` (may a missing object be merely unfetched).
    Handling the sentinel on the FIRST only leaves the mixed case — object absent, shallow
    probe abandoned — falling through to `fabricated`: a PROVEN ABSENCE from a probe that
    never ran, i.e. a false refusal of a healthy record on a merely slow checkout.

    Non-vacuity: with the arm removed (or `_GIT_TIMED_OUT_RC` re-keyed) the same stub yields
    `fabricated`; measured by monkeypatching the sentinel away below.
    """
    sm = _load_manifest_tool()
    # Captured ONCE: the mutant below re-keys `_GIT_TIMED_OUT_RC`, and a stub that read it
    # lazily would move with the mutant and prove nothing.
    sentinel = sm._GIT_TIMED_OUT_RC

    def fake_git(*args, **_kwargs):
        if args[:2] == ("cat-file", "-e"):
            return 128, "", "fatal: Not a valid object name"
        if args[:2] == ("rev-parse", "--is-shallow-repository"):
            return (
                sentinel,
                "",
                f"git rev-parse --is-shallow-repository did not answer within "
                f"{sm._GIT_TIMEOUT_S}s and was abandoned",
            )
        return 0, "", ""

    monkeypatch.setattr(sm, "_git", fake_git)
    verdict, why = sm.cut_commit_verdict(FABRICATED_SHA)
    assert verdict == sm.CUT_UNPROVABLE, (
        f"an abandoned SHALLOW probe read as {verdict!r} ({why}) — the object probe answered "
        "nothing, so this clone cannot say whether the object is merely unfetched")
    assert "did not answer within" in why, why

    # …and the arm is what makes it so: re-key the sentinel and the same stub is a refusal.
    monkeypatch.setattr(sm, "_GIT_TIMED_OUT_RC", -1)
    without_arm, _ = sm.cut_commit_verdict(FABRICATED_SHA)
    assert without_arm == sm.CUT_FABRICATED, (
        "removing the sentinel arm did not change the verdict, so this test does not pin it")


def test_an_abbreviated_cut_at_commit_is_refused_without_asking_git(monkeypatch):
    """No abbreviation, no upper case, no `HEAD`-ish symbolic name: `cut` writes a sha."""
    sm = _load_manifest_tool()
    calls = _stub_git(monkeypatch, sm, rc=0, stderr="", shallow="false")
    for bad in ("911a1e240c", FABRICATED_SHA.upper(), "HEAD", "main"):
        assert sm.cut_commit_verdict(bad)[0] == sm.CUT_FABRICATED, bad
    assert calls == [], f"the shape check shelled out to git for a value it could refuse: {calls}"


def test_a_recut_can_STILL_read_a_baseline_whose_provenance_is_fabricated(
        monkeypatch, tmp_path):
    """The repair path must not be self-blocked.

    `cut` reads the existing baseline to carry hand-curated cells forward, and a re-cut is
    the repair for a `cut_at_commit` that resolves to nothing — so refusing to read it there
    would remove the only way to fix the field (`check_provenance=False`).
    """
    sm = _load_manifest_tool()
    _stub_git(monkeypatch, sm, rc=1, stderr="fatal: Not a valid object name", shallow="false")
    path = _baseline_at(tmp_path, cut_at_commit=FABRICATED_SHA)
    assert sm._read_manifest(path, check_provenance=False)["cut_at_commit"] == FABRICATED_SHA


def test_the_render_refuses_instead_of_tracing(tmp_path, monkeypatch, capsys):
    """`cmd_render` indexed `family_rank` / `cut_at_commit` with no guard at all."""
    sm = _load_manifest_tool()
    for label, damage in (
        ("missing-family_rank", lambda d: next(r for r in d["rows"] if not str(r["name"]).startswith("sdk:")).pop("family_rank")),
        ("null-cut_at_commit", lambda d: d.__setitem__("cut_at_commit", None)),
    ):
        doc = _manifest()
        damage(doc)
        path = tmp_path / f"{label}.yml"
        path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
        monkeypatch.setattr(sm, "MANIFEST_FILE", path)
        assert sm.cmd_render(argparse.Namespace()) == 1, label
        out = capsys.readouterr().out
        assert "::error::" in out, (label, out)
        assert "Traceback" not in out, (label, out)


@pytest.mark.parametrize(
    "damage, needle",
    [
        pytest.param(lambda t: t.__setitem__("tokens", []), "tokens", id="tokens-empty-list"),
        pytest.param(lambda t: t.__setitem__("tokens", {"fetch": "fetch"}), "LIST", id="token-scalar"),
        pytest.param(lambda t: t.__setitem__("keywords", {}), "keywords", id="keywords-empty"),
        pytest.param(lambda t: t.__setitem__("keywords", {"fetch": "1"}), "INTEGER", id="str-rank"),
        pytest.param(lambda t: t.__setitem__("family_rank", {}), "family_rank", id="family-rank-empty"),
        pytest.param(lambda t: t.__setitem__("baseline_counts", []), "baseline_counts", id="counts-deleted"),
        pytest.param(lambda t: t.__setitem__("baseline_counts", {"fetch": 14}), "exactly one entry", id="counts-partial"),
        pytest.param(lambda t: t.pop("baseline_counts"), "baseline_counts", id="counts-absent"),
        pytest.param(lambda t: t.__setitem__("tokens", {**t["tokens"], "nosuchkeyword": ["x"]}), "unknown", id="unknown-keyword"),
        pytest.param(lambda t: t["keywords"].__setitem__("fetch", 2), "1..", id="rank-collision"),
    ],
)
def test_load_order_refuses_a_malformed_table(tmp_path, monkeypatch, damage, needle):
    """KEY PRESENCE IS NOT SHAPE — each of these passed the old validation and then broke.

    Measured against /tmp copies before the fix: `tokens: []` → `AttributeError: 'list'
    object has no attribute 'items'`; `tokens: {fetch: fetch}` silently iterated the STRING's
    characters so every real token fell through to `operate`; `keywords: {}` → `KeyError:
    'fetch'`; string ranks → `TypeError: '<' not supported` (and lexicographic order, where
    `'10' < '2'`); `family_rank: {}` → `KeyError` out of `build_doc`; an EMPTY
    `baseline_counts` short-circuited property 4's `if baseline and ...`, so deleting the
    frozen expectation turned the distribution check OFF with every gate green.
    """
    sm = _load_manifest_tool()
    table = copy.deepcopy(sm.load_order())
    damage(table)
    path = tmp_path / "surface-order.yml"
    path.write_text(yaml.safe_dump(table, sort_keys=False))
    monkeypatch.setattr(sm, "ORDER_FILE", path)
    with pytest.raises(sm.SurfaceEvidenceUnreadable) as excinfo:
        sm.load_order()
    assert needle in str(excinfo.value), str(excinfo.value)


def test_the_check_refuses_an_unreadable_evidence_file(tmp_path, monkeypatch, capsys):
    """The parse-failure branch: garbage bytes, not a shape the reader can classify."""
    sm = _load_manifest_tool()
    path = tmp_path / "manifest.yml"
    path.write_bytes(b"\x00\x01not: [valid: yaml")
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    assert sm.cmd_check(argparse.Namespace()) == 1
    out = capsys.readouterr().out
    assert "::error::" in out and "could not read" in out, out


def test_the_derivation_refuses_when_a_tracked_file_cannot_be_read(monkeypatch):
    """A tracked-but-absent file escaped as `FileNotFoundError` out of the caller scan.

    `git ls-files` lists INDEX entries, so `rm foo.py` (without `git rm`) leaves it listed;
    `scan_callers` read it with only `except (SyntaxError, UnicodeDecodeError)`, so the
    REQUIRED gate traced back. A silently OMITTED file would be worse: a missed caller
    changes a row's derived class.
    """
    sm = _load_manifest_tool()
    monkeypatch.setattr(sm, "tracked_python", lambda: ["tortoise/definitely_absent_xyz.py"])
    with pytest.raises(sm.SurfaceEvidenceUnreadable) as excinfo:
        sm.build_doc()
    assert "could not read the tracked file" in str(excinfo.value), str(excinfo.value)


def test_the_check_reds_on_a_hand_added_null_doc_key(checker, tmp_path):
    """ABSENCE and `null` are different, and `doc.get(key) != derived.get(key)` conflated them.

    A hand-added top-level key whose value was `null` compared `None == None` and was
    accepted, contradicting `_derivation_problems`' contract that an unclassified key reds by
    DEFAULT. The sentinel makes absence itself a difference.
    """
    doc = _manifest()
    doc["sneaky_null_top_key"] = None
    rc, out = _check(checker, doc, tmp_path)
    assert rc == 1, "a hand-added null-valued top-level key passed the drift check"
    assert "sneaky_null_top_key" in out, out


# ── the `response_fields` record: shape, carry-forward, and the two defences ──
# The block records response FIELDS that are deliberately OUTSIDE the gate (the freeze is
# on tools and endpoints). It is hand-authored, so `cut` must carry it forward and
# `check` must defend it against both deletion and disconnection from the surface.


def _render_scratch() -> Path:
    """A repo-relative path `render` can write to during a test, then be removed."""
    return ROOT / "docs" / "product" / "_test-render-scratch.md"


def _manifest_at(sm, doc: dict, tmp_path, name: str = "manifest.yml"):
    path = tmp_path / name
    path.write_text(yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110))
    return path


def test_a_malformed_response_fields_entry_is_reported_and_does_not_crash_render(tmp_path, monkeypatch):
    """`check` must REPORT a malformed `response_fields` entry; `render` must not crash.

    Both halves were real defects when the block was introduced: a non-mapping entry
    crashed `render` with a bare AttributeError while `check` reported it cleanly, so the
    two disagreed about the same input.
    """
    sm = _load_manifest_tool()
    doc = _manifest()
    doc["response_fields"] = [{"bad_entry": True}, "not-a-mapping"]
    monkeypatch.setattr(sm, "MANIFEST_FILE", _manifest_at(sm, doc, tmp_path, "malformed.yml"))
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(doc))
    out = _render_scratch()
    monkeypatch.setattr(sm, "RENDERED_FILE", out)
    try:
        assert sm.cmd_check(argparse.Namespace()) != 0, "a malformed entry must be reported"
        assert sm.cmd_render(argparse.Namespace()) == 0, "render must not crash on a malformed entry"
    finally:
        out.unlink(missing_ok=True)


def test_a_response_field_value_cannot_break_the_generated_table(tmp_path, monkeypatch):
    """A `|` or a newline in a recorded field must not split the generated markdown row."""
    sm = _load_manifest_tool()
    doc = _manifest()
    doc["response_fields"] = [
        {
            "response": "tortoise_analyze",
            "field": "why",
            "emitted_when": "flag on | piped\nand multiline",
            "unchanged_when_off": "yes",
        }
    ]
    monkeypatch.setattr(sm, "MANIFEST_FILE", _manifest_at(sm, doc, tmp_path, "piped.yml"))
    out = _render_scratch()
    monkeypatch.setattr(sm, "RENDERED_FILE", out)
    try:
        assert sm.cmd_render(argparse.Namespace()) == 0
        # Match the FIELD cell, not just the response name: the tool list below also has a
        # row beginning `| `tortoise_analyze``, so the looser filter picked up both.
        rows = [
            ln
            for ln in out.read_text().splitlines()
            if ln.startswith("| `tortoise_analyze` | `why`")
        ]
        assert len(rows) == 1, f"the recorded row was split across lines: {rows}"
        assert rows[0].count("|") == 5, f"a pipe leaked into the row: {rows[0]}"
    finally:
        out.unlink(missing_ok=True)


def test_a_recut_carries_response_fields_forward(tmp_path, monkeypatch):
    """`cut` must not drop the hand-authored `response_fields` block.

    Those entries record response FIELDS — outside the gate, and not derivable from the
    declaration — so a re-cut that dropped them would silently empty the table the
    carve-out depends on, and the obligation to record a field would evaporate the first
    time anyone regenerated the manifest.
    """
    sm = _load_manifest_tool()
    doc = _manifest()
    doc["response_fields"] = [{"response": "tortoise_analyze", "field": "why", "emitted_when": "flag"}]
    monkeypatch.setattr(sm, "MANIFEST_FILE", _manifest_at(sm, doc, tmp_path))
    assert sm._carried_response_fields() == doc["response_fields"], (
        "a re-cut must carry `response_fields` forward, not drop the record"
    )


def test_a_non_list_response_fields_block_crashes_neither_command(tmp_path, monkeypatch):
    """A `response_fields:` value that is not a list must not crash `check` or `render`.

    `cut` only ever writes a list, so this shape is not reachable from the generator —
    but iterating a scalar raised `TypeError` in both commands, which is a crash path the
    fail-closed surface should not have for a block it merely ignores.
    """
    sm = _load_manifest_tool()
    out = _render_scratch()
    for block in (5, "ask", {"a": 1}, None, []):
        doc = _manifest()
        doc["response_fields"] = block
        monkeypatch.setattr(sm, "MANIFEST_FILE", _manifest_at(sm, doc, tmp_path, f"block-{type(block).__name__}.yml"))
        # `_doc=doc` BINDS the value. A bare closure over `doc` would read the
        # variable at CALL time, which is the next loop iteration's manifest —
        # ruff's B023, and a real aliasing hazard rather than a style nit.
        monkeypatch.setattr(sm, "build_doc", lambda *a, _doc=doc, **k: copy.deepcopy(_doc))
        monkeypatch.setattr(sm, "RENDERED_FILE", out)
        try:
            assert sm.cmd_render(argparse.Namespace()) == 0, f"render crashed on block={block!r}"
            assert sm.cmd_check(argparse.Namespace()) in (0, 1), f"check crashed on block={block!r}"
        finally:
            out.unlink(missing_ok=True)


def test_a_recut_carries_response_fields_forward_when_the_block_is_absent(tmp_path, monkeypatch):
    """The carry-forward helper must return `[]` — not raise — when there is no record."""
    sm = _load_manifest_tool()
    monkeypatch.setattr(sm, "MANIFEST_FILE", tmp_path / "does-not-exist.yml")
    assert sm._carried_response_fields() == []

    doc = _manifest()
    doc.pop("response_fields", None)
    monkeypatch.setattr(sm, "MANIFEST_FILE", _manifest_at(sm, doc, tmp_path, "no-block.yml"))
    assert sm._carried_response_fields() == []


def test_check_reds_when_the_recorded_fields_block_is_empty_or_missing(tmp_path, monkeypatch):
    """The record must not be able to VANISH.

    Before these properties the whole block could be deleted and `check` still said OK —
    so the doc's promise that an off-by-default addition "cannot quietly become the way the
    surface grows" was prose with nothing behind it.
    """
    sm = _load_manifest_tool()
    for block in (None, []):
        doc = _manifest()
        if block is None:
            doc.pop("response_fields", None)
        else:
            doc["response_fields"] = block
        monkeypatch.setattr(sm, "MANIFEST_FILE", _manifest_at(sm, doc, tmp_path, f"empty-{block is None}.yml"))
        monkeypatch.setattr(sm, "build_doc", lambda *a, _doc=doc, **k: copy.deepcopy(_doc))
        assert sm.cmd_check(argparse.Namespace()) == 1, f"check passed with response_fields={block!r}"


def test_check_reds_when_a_recorded_field_is_not_anchored_to_the_surface(tmp_path, monkeypatch):
    """Every entry must name a tool or endpoint that exists in the manifest."""
    sm = _load_manifest_tool()
    doc = _manifest()
    doc["response_fields"] = [{"response": "no_such_endpoint", "field": "x", "emitted_when": "never"}]
    monkeypatch.setattr(sm, "MANIFEST_FILE", _manifest_at(sm, doc, tmp_path, "unanchored.yml"))
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(doc))
    assert sm.cmd_check(argparse.Namespace()) == 1, "an unanchored entry must red check"


def test_check_accepts_a_recorded_field_anchored_to_a_real_endpoint(tmp_path, monkeypatch):
    """The anchor property must accept the real shape — `tortoise_search` is a live row."""
    sm = _load_manifest_tool()
    doc = _manifest()
    doc["response_fields"] = [
        {"response": "tortoise_search", "field": "ep.informed_order", "emitted_when": "always", "unchanged_when_off": "yes"}
    ]
    monkeypatch.setattr(sm, "MANIFEST_FILE", _manifest_at(sm, doc, tmp_path, "anchored.yml"))
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(doc))
    assert sm.cmd_check(argparse.Namespace()) == 0, "the live `tortoise_search` row anchors the entry"


def test_check_anchor_sees_an_sdk_endpoint_row_not_just_tool_rows(tmp_path, monkeypatch):
    """An endpoint response is anchored by its `sdk:<method>` row.

    `_partition_rows` — the row list the comparisons read — DROPS every `sdk:` row, so an
    anchor check written against it could never resolve an endpoint and would reject a
    legitimate `sdk:`-anchored entry. This pins the anchor set to the FULL `rows:` list.
    """
    sm = _load_manifest_tool()
    doc = _manifest()
    doc["response_fields"] = [
        {"response": "get_entity", "field": "x", "emitted_when": "always"}
    ]
    monkeypatch.setattr(sm, "MANIFEST_FILE", _manifest_at(sm, doc, tmp_path, "sdk-anchored.yml"))
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(doc))
    assert sm.cmd_check(argparse.Namespace()) == 0, "an `sdk:`-anchored entry must be accepted"


def test_a_non_mapping_document_fails_cleanly_everywhere(tmp_path, monkeypatch):
    """A top-level YAML list must not crash any command with a bare TypeError."""
    sm = _load_manifest_tool()
    manifest = tmp_path / "not-a-mapping.yml"
    manifest.write_text("- just\n- a\n- list\n")
    monkeypatch.setattr(sm, "MANIFEST_FILE", manifest)
    out = _render_scratch()
    monkeypatch.setattr(sm, "RENDERED_FILE", out)
    assert sm._carried_response_fields() == []
    assert sm.cmd_check(argparse.Namespace()) == 1, "check must fail cleanly, not raise"
    assert sm.cmd_render(argparse.Namespace()) == 1, "render must fail cleanly, not raise"


def test_unparseable_yaml_is_not_fatal_to_the_carry_forward(tmp_path, monkeypatch):
    """`_carried_response_fields` must return `[]` on a YAML error, not raise."""
    sm = _load_manifest_tool()
    manifest = tmp_path / "broken.yml"
    manifest.write_text("rows: [unclosed\n")
    monkeypatch.setattr(sm, "MANIFEST_FILE", manifest)
    assert sm._carried_response_fields() == []


def test_cmd_cut_is_actually_wired_to_carry_the_recorded_fields(tmp_path, monkeypatch):
    """`_carried_response_fields` must be CALLED by `cut`, not merely defined.

    The helper test alone does not pin the wiring: deleting the `response_fields:` line from
    `build_doc` left every other test passing, so a re-cut would silently empty the table —
    the exact way the recording obligation dies. Patch the helper with a sentinel and assert
    the sentinel reaches the document `cut` writes.
    """
    sm = _load_manifest_tool()
    sentinel = [{"response": "tortoise_analyze", "field": "why", "emitted_when": "truthy"}]
    monkeypatch.setattr(sm, "_carried_response_fields", lambda: sentinel)
    out = ROOT / "config" / "_scratch_recut_test.yml"
    monkeypatch.setattr(sm, "MANIFEST_FILE", out)
    monkeypatch.setattr(sm, "RENDERED_FILE", _render_scratch())
    try:
        # A real OBJECT ID, because `cut` now refuses a `--commit` that is not one (#11057
        # review P1). This test pins the response_fields wiring, not the flag's acceptance.
        assert sm.cmd_cut(argparse.Namespace(commit="af36e9240f30cf7f3ec37f1d82a18a91d45c08e0")) == 0
        written = yaml.safe_load(out.read_text())
    finally:
        out.unlink(missing_ok=True)
        _render_scratch().unlink(missing_ok=True)
    assert written.get("response_fields") == sentinel, (
        "cmd_cut did not carry the recorded fields into the manifest it wrote"
    )


def test_a_recut_carries_the_committed_observed_usage_forward(tmp_path, monkeypatch):
    """A re-cut must NOT re-stamp the evidence it cannot reproduce (#10914 review P2).

    `used_by` / `recommendation` / `basis` / `reason` are read from THIS box's call log, and
    `exemption` is a human recording. None is a function of the code, so a routine re-cut used
    to overwrite the columns the owner reads with whatever this machine happened to observe —
    measured on #10914: two rows the change never touched flipped `agents` -> `never called`,
    while a tool the PR had just introduced was stamped `called by agents` off the lane's own
    test call. Every gate stayed green over it, because these keys are not compared.

    The sentinels below cannot be produced by the derivation (the first two are not corpus
    labels, and `exemption` is written `False` for every row), so a re-cut that re-derives
    them fails here on the PRE-fix code.
    """
    sm = _load_manifest_tool()
    doc = _manifest()
    # ⛔ WAS `tortoise_query` until #11609 lane P12 ARCHIVED it: the sample has to be a row
    # the DERIVATION still produces, or the test stops sampling the carry-forward at all
    # (it failed as a `StopIteration` the moment the door left, which is the honest signal —
    # an archived row is not a row a re-cut could re-derive). `tortoise_list_knowledge` is a
    # live container row that every wave of this epic KEEPS, so it is the sample least likely
    # to follow a door out; the property under test is the CARRY, not the name.
    tool = next(r for r in doc["rows"] if r["name"] == "tortoise_list_knowledge")
    tool["used_by"] = "never called, sentinel-corpus"
    tool["recommendation"] = "review"
    tool["basis"] = "decided"
    tool["reason"] = "sentinel reason committed by a human and carried forward"
    exempt = next(r for r in doc["rows"] if str(r["name"]).startswith("sdk:"))
    exempt["exemption"] = True
    monkeypatch.setattr(sm, "MANIFEST_FILE", _manifest_at(sm, doc, tmp_path, "evidence.yml"))
    empty_home = tmp_path / "home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))

    derived = {r["name"]: r for r in sm.build_doc()["rows"]}
    carried = derived["tortoise_list_knowledge"]
    for key in ("used_by", "recommendation", "basis", "reason"):
        assert carried[key] == tool[key], (
            f"a re-cut re-derived `{key}` instead of carrying the committed evidence: "
            f"{carried[key]!r} != {tool[key]!r}")
    assert derived[exempt["name"]]["exemption"] is True, (
        "a re-cut reset a recorded `exemption` — the human recording the guard judges")


def test_an_UNREADABLE_corpus_does_not_erase_a_recorded_label(tmp_path, monkeypatch):
    """A `used_by` label must survive a re-cut on a box that cannot read its corpus.

    #11609 batch 1 cut the manifest on a Linux box where the repo's `skills/`
    symlink
    points at a macOS path: `usage_index()`'s `skill-docs` corpus came back EMPTY, so
    every row re-derived WITHOUT that label and 38 untouched `sdk:` rows silently
    lost it. Nothing reded — `used_by` is in `NON_DERIVABLE_ROW_KEYS`, so `check`
    never compares it — and the only symptom was the render no longer matching the
    committed document.

    The distinction the fix turns on: an empty corpus is UNREADABLE, not evidence of
    absence. Two arms, so neither can pass alone:

    * a label whose corpus is empty AND recorded on the committed row is CARRIED;
    * with the corpus present, the label is still DERIVED (a name removed from the
      skills tree drops out), so this is not a freeze.
    """
    sm = _load_manifest_tool()
    doc = _manifest()
    exempt = next(r for r in doc["rows"] if str(r["name"]).startswith("sdk:"))
    exempt["used_by"] = "tooling, skill-docs, docs"
    monkeypatch.setattr(sm, "MANIFEST_FILE",
                        _manifest_at(sm, doc, tmp_path, "unreadable-corpus.yml"))
    empty_home = tmp_path / "home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))

    real_usage_index = sm.usage_index
    empty_skills = dict(real_usage_index())
    empty_skills["skill-docs"] = ""
    monkeypatch.setattr(sm, "usage_index", lambda: empty_skills)
    derived = {r["name"]: r for r in sm.build_doc()["rows"]}
    assert "skill-docs" in derived[exempt["name"]]["used_by"], (
        "a re-cut dropped a recorded `skill-docs` label because the corpus was "
        "unreadable on this box — the exact silent loss #11609 batch 1 measured")

    # ...and it is NOT a freeze: with the corpus readable, a name that is no longer
    # mentioned anywhere in it drops the label (that is what makes the column a
    # measurement rather than a copied cell).
    monkeypatch.setattr(sm, "usage_index", real_usage_index)
    readable = dict(real_usage_index())
    for label in readable:
        readable[label] = ""
    readable["skill-docs"] = "a skills tree that does not mention this method"
    monkeypatch.setattr(sm, "usage_index", lambda: readable)
    derived2 = {r["name"]: r for r in sm.build_doc()["rows"]}
    assert "skill-docs" not in derived2[exempt["name"]]["used_by"], (
        "the label survived a READABLE corpus that does not mention the name — the "
        "carry-forward turned the column into a frozen cell")


def test_a_recut_does_not_stamp_a_new_row_as_called_by_agents(tmp_path, monkeypatch):
    """The #10914 defect itself: a NEW row picked up this box's log as if it were usage.

    The container is new in this PR, so it cannot have production usage — but the cutting box
    logged the lane's own `mcp_tool_call` to the tool it had just written, and `build_doc`
    turned that into `called by agents` in the column the owner reads. The log is reproduced
    here (a real `analytics_fallback.jsonl` under a temp `HOME`), and the SAME state is derived
    twice: `--refresh-observations` is what a re-cut used to do unconditionally, so it shows
    the defect is real rather than described, and the default shows it is gone.
    """
    sm = _load_manifest_tool()
    doc = _manifest()
    # Remove the container row: it is NEW to the manifest, exactly as it was when this PR cut.
    doc["rows"] = [r for r in doc["rows"] if r.get("name") != "tortoise_graph_overview"]
    monkeypatch.setattr(sm, "MANIFEST_FILE", _manifest_at(sm, doc, tmp_path, "new-row.yml"))
    home = tmp_path / "home"
    (home / ".tortoise").mkdir(parents=True)
    (home / ".tortoise" / "analytics_fallback.jsonl").write_text(
        '{"event": "mcp_tool_call", "properties": {"tool_name": "tortoise_graph_overview"}}\n'
    )
    monkeypatch.setenv("HOME", str(home))

    refreshed = {r["name"]: r for r in sm.build_doc(refresh_observations=True)["rows"]}
    assert refreshed["tortoise_graph_overview"]["used_by"].startswith("agents"), (
        "the fixture no longer reproduces the defect — this is the value the pre-fix cut wrote")

    carried = {r["name"]: r for r in sm.build_doc()["rows"]}
    new_row = carried["tortoise_graph_overview"]
    assert not new_row["used_by"].startswith("agents"), (
        "a re-cut stamped a brand-new tool `called by agents` from the cutting box's own log")
    assert new_row["used_by"].startswith("never called"), (
        f"a new row must record that no call was observed, got {new_row['used_by']!r}")


def test_the_render_is_identical_with_no_machine_local_call_log(tmp_path, monkeypatch):
    """The drift step must be satisfiable OFF the machine that committed the file.

    The CI step is `python3 tools/surface_manifest.py render` followed by
    `git diff --exit-code -- docs/product/mcp-sdk-surface.md`, and it runs where
    `~/.tortoise/analytics_fallback.jsonl` does not exist. A render that reads that log
    emits DIFFERENT bytes there, so the step could only ever pass on one laptop: measured
    with the log absent, `_never` counted all 82 tools ("82 of 82" rather than "55 of 82")
    and every row lost its `in use` / `never called` flag — a 166-line diff against the
    committed document.

    The render reads COMMITTED inputs only. `used_by` is the checked-in cell the document
    already prints, so the flag is derived from it; `build_doc` only WRITES a new value under
    `--refresh-observations` or for a row with no committed evidence (#10914 review P2).
    """
    sm = _load_manifest_tool()
    out = _render_scratch()
    monkeypatch.setattr(sm, "RENDERED_FILE", out)
    empty_home = tmp_path / "home"
    empty_home.mkdir()
    monkeypatch.setenv("HOME", str(empty_home))
    try:
        assert sm.cmd_render(argparse.Namespace()) == 0
        assert out.read_text(encoding="utf-8") == RENDERED.read_text(encoding="utf-8"), (
            "the render produced different bytes with no machine-local call log — the CI "
            "drift step compares this output against the committed document, so it can "
            "never pass on a runner"
        )
    finally:
        out.unlink(missing_ok=True)


def _render_manifest(sm, doc, tmp_path, monkeypatch) -> str:
    """Render `doc`, and return the bytes `cmd_render` wrote.

    Both paths are redirected and `_read_manifest` resolves `MANIFEST_FILE` at call time,
    so the text asserted on is the RENDER's own output — never the committed document,
    which is what made an earlier form of this check vacuous.
    """
    path = _manifest_at(sm, doc, tmp_path)
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    out = _render_scratch()
    monkeypatch.setattr(sm, "RENDERED_FILE", out)
    try:
        assert sm.cmd_render(argparse.Namespace()) == 0
        return out.read_text(encoding="utf-8")
    finally:
        out.unlink(missing_ok=True)


def _with_first_used_by_token(doc: dict, token: str) -> dict:
    """Rewrite EVERY row's first `used_by` token — unconditionally, so the fixture does
    not depend on the state it is about to remove."""
    out = copy.deepcopy(doc)
    for row in out["rows"]:
        rest = [p.strip() for p in (row.get("used_by") or "").split(",") if p.strip()]
        row["used_by"] = ", ".join([token, *[p for p in rest[1:] if p not in ("agents", "never called")]])
    return out


def test_the_render_prints_a_measured_zero_rather_than_none_at_all(tmp_path, monkeypatch):
    """A count of ZERO that WAS measured must still be printed (guard on the signal, not
    on the count).

    Every row carrying `agents` and none `never called` is a legitimate measurement whose
    answer is "0 of N" — `_never` is empty, yet a signal exists. This is the one state
    that separates the shipped guard from a wrong `if _never:` guard, which would report
    the measurement as absent and silently swap a real zero for no answer at all.
    """
    sm = _load_manifest_tool()
    doc = _with_first_used_by_token(_manifest(), "agents")
    assert all(sm.observed_usage(r) == "in use" for r in doc["rows"])

    text = _render_manifest(sm, doc, tmp_path, monkeypatch)

    tools_total = len([r for r in doc["rows"] if not str(r.get("name", "")).startswith("sdk:")])
    assert f"0 of the {tools_total} tools we advertise" in text, (
        "a MEASURED zero was suppressed — the guard keyed on the count being non-zero "
        "instead of on a signal existing"
    )
    assert "is asserted here" not in text, (
        "the render claimed it was not asserting a count while it had a measurement"
    )


def test_the_render_asserts_no_count_when_the_baseline_is_only_partly_measured(
    tmp_path, monkeypatch
):
    """A PARTLY flagged baseline must not print a count over its unfagged rows.

    This is the state that separates the shipped guard (`len(_measured) == len(tools)`) from
    the `any(observed_usage(r) is not None ...)` guard it replaced — and from every other
    "some row is measured" guard. Both agree on the all-flagged and none-flagged extremes,
    so without this test the guard can regress silently. `used_by` is in
    NON_DERIVABLE_ROW_KEYS (excluded from the drift comparison), so a partly flagged
    baseline is reachable through the gate, not merely constructible.

    It also pins the absence prose to what is observed: the render may say how many rows
    carry a flag, and must NOT claim that NO row does.
    """
    import re

    sm = _load_manifest_tool()
    base = _with_first_used_by_token(_manifest(), "tooling")
    tool_rows = [r for r in base["rows"] if not str(r.get("name", "")).startswith("sdk:")]
    # Flag every second tool row, so the flags are genuinely partial — AND drop one unmeasured
    # row, so the population is not the committed 82: a hardcoded denominator, or an
    # `_unassessed` that forgot to subtract the measured rows, would otherwise pass.
    for row in tool_rows[::2]:
        row["used_by"] = ", ".join(["agents", *[p.strip() for p in (row["used_by"] or "").split(",") if p.strip() and p.strip() != "tooling"]])
    dropped = next(r for r in tool_rows if sm.observed_usage(r) is None)
    base["rows"] = [r for r in base["rows"] if r is not dropped]
    tool_rows = [r for r in base["rows"] if not str(r.get("name", "")).startswith("sdk:")]
    total = len(tool_rows)
    measured = sum(1 for r in tool_rows if sm.observed_usage(r) is not None)
    assert 0 < measured < total and total != 82, "the fixture must leave the baseline only partly measured, at a non-default population"

    text = _render_manifest(sm, base, tmp_path, monkeypatch)

    assert re.search(r"\d+ of the \d+ tools we advertise", text) is None, (
        "the render printed an uncalled count over a population it never measured in full"
    )
    assert re.search(r"no count\s+of uncalled tools is asserted here", text), (
        "the render neither measured the count nor said it was not asserting one"
    )
    assert f"flag on {measured} of its {total} tool rows" in text, (
        "the render must report the measurement it actually has, not a universal"
    )
    assert f"the other {total - measured} carry none" in text, (
        "the unassessed count must be derived (total minus measured), not the population "
        "or the measured count"
    )
    assert "No row" not in text and "no row" not in text, (
        "the render claimed a universal absence while some rows DO carry a flag"
    )


WHOLE_PARAGRAPH_MARKER = "**The case for pinning a small advertised set.**"


def _paragraph(text: str) -> str:
    """The advertised-set paragraph, exactly as rendered (marker through the blank line)."""
    start = text.index(WHOLE_PARAGRAPH_MARKER)
    return text[start : text.index("\n\n", start)]


def test_the_render_reports_only_what_it_can_observe_when_no_row_is_measured(
    tmp_path, monkeypatch
):
    """With no flag anywhere, the WHOLE paragraph is pinned verbatim — including what it omits.

    Three things previous iterations got wrong, each of which this pin catches wherever it
    appears in the paragraph (a substring pin did not — a count or a cause sentence appended
    past the pinned chunk slipped through): the count is gone ("Two thirds ... (0 of 82)"
    was a negative nobody measured); no CAUSE is named for the missing flag
    (`observed_usage` cannot observe one — "it was cut without the call log" was the same
    defect in new prose); and no clause refers to flags that may not exist.

    The cost is deliberate: this paragraph IS the contract, so a rewording reds and forces a
    re-read of the diff. Keep it in step with `cmd_render`.
    """
    import re

    sm = _load_manifest_tool()
    doc = _with_first_used_by_token(_manifest(), "tooling")
    tool_rows = [r for r in doc["rows"] if not str(r.get("name", "")).startswith("sdk:")]
    total = len(tool_rows)
    assert total and all(sm.observed_usage(r) is None for r in tool_rows), (
        "the fixture must leave NO tool row with a usage signal"
    )

    text = _render_manifest(sm, doc, tmp_path, monkeypatch)

    expected = (
        "**The case for pinning a small advertised set.** This baseline carries an `in use` / `never called`\n"
        f"flag on 0 of its {total} tool rows — the other {total} carry none — so **no count\n"
        "of uncalled tools is asserted here**: a count over all of them would include rows nobody assessed.\n"
        "The flag records one thing: whether a call appears in our own tool-call log (`in use`) or none\n"
        "does (`never called`) — evidence about our usage, not about whether a tool is useful to a\n"
        "customer. A row carrying no flag records neither. Mainstream clients cap the tools they will\n"
        "show — a\n"
        # ⛔ THE SMALL-SURFACE BRANCH, and the reason this pin had to be re-read rather than
        # "corrected": at THIS head the advertised surface is exactly 40, the reported Cursor
        # cap, so the render's `len(tools) > 40` guard takes the else arm — a cap the whole
        # surface fits inside hides nothing, and the old sentence ("sees at most 40 of these
        # 40") would assert a hiding that cannot happen. The paragraph's contract is
        # unchanged: the observation, no cause, and no count beyond the surface's own size.
        "reported 40 in Cursor — a cap the whole surface fits inside, so no tool is hidden by it,\n"
        f"and we pay context for all {total} of them on every turn. Every comparable we studied pins a smaller set,\n"
        "and the pattern is not novel here: `tortoise_recall` is already one tool with four modes and\n"
        "`tortoise_get_entity` already absorbed all six fetch-by-id getters — the last,\n"
        "`tortoise_get_session`, answers as `tortoise_get_entity(id, type=\"session\")` and is retired FORWARD in\n"
        "this change rather than dropped. Deferring the rest keeps all " + f"{total} callable."
    )
    assert _paragraph(text) == expected, (
        "the no-measurement paragraph changed — it may report only the observation, name no "
        "cause, and carry no count; re-read the diff before updating this pin"
    )
    assert re.search(r"\d+ of the \d+ tools we advertise", text) is None, (
        "a count reappeared in the no-measurement state"
    )


def test_the_render_refuses_a_baseline_with_no_tool_rows(tmp_path, monkeypatch):
    """A tool-less baseline is a re-cut gone wrong, not a document to render.

    Every section of the rendered list quantifies over `tools` — the surface size ("all 0 tools
    at once"), the 14-of-N contrast, the uncalled count — so rendering one publishes arithmetic
    about a surface that does not exist. The earlier attempt to make only the usage paragraph
    empty-safe left the rest of the document asserting "the other -14" and "all 0 tools", which
    is why the render now refuses instead. `check` already rejects such a baseline.
    """
    sm = _load_manifest_tool()
    doc = copy.deepcopy(_manifest())
    doc["rows"] = [r for r in doc["rows"] if str(r.get("name", "")).startswith("sdk:")]
    assert doc["rows"], "the fixture must keep the SDK rows"

    path = _manifest_at(sm, doc, tmp_path)
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    out = _render_scratch()
    monkeypatch.setattr(sm, "RENDERED_FILE", out)
    try:
        assert sm.cmd_render(argparse.Namespace()) == 1, (
            "a baseline with no tool rows must be REFUSED, not rendered"
        )
        assert not out.exists(), "the refusal must not write a document"
    finally:
        out.unlink(missing_ok=True)


def test_the_render_derives_the_uncalled_count_from_the_baseline(tmp_path, monkeypatch):
    """Both halves of the count are read from the baseline, proven on values no literal matches.

    Reading the committed manifest would prove nothing: its count (55 of 82) can be — and once
    was — a literal in the generator, so the assertion passes against a hardcode. So the
    fixture perturbs BOTH the numerator (one `never called` row flipped to `agents`) and the
    population (one `in use` row dropped), keeping every remaining row measured so the measured
    branch is still taken, and asserts the render follows to both. Read from the RENDER's own
    output, never from the committed document: an earlier form of this check asserted on
    `RENDERED.read_text()`, so it passed even under a guard that always reported the
    measurement as absent.
    """
    sm = _load_manifest_tool()
    doc = _manifest()
    tool_rows = [r for r in doc["rows"] if not str(r.get("name", "")).startswith("sdk:")]
    committed_never = sum(1 for r in tool_rows if sm.observed_usage(r) == "never called")
    victim = next(r for r in tool_rows if sm.observed_usage(r) == "never called")
    # ⛔ SELECT BOTH ROWS BEFORE the perturbation, never after — the same fix arrived from
    # two directions in the merge and both reasons hold. Flipping `victim` to `agents` makes
    # it an `in use` row, so a search performed afterwards can return `victim` ITSELF, and
    # whether it does depends purely on where the first `in use` row sits relative to the
    # first `never called` row — which made the fixture data-order dependent and broke the
    # moment a surface change reordered the list (#4282, and again in #4282 Phase 3.2).
    # Selecting both first makes the two rows provably distinct.
    dropped = next(r for r in tool_rows if sm.observed_usage(r) == "in use")
    assert dropped is not victim, "the flipped row and the dropped row must differ"
    rest = [p.strip() for p in (victim.get("used_by") or "").split(",") if p.strip()]
    victim["used_by"] = ", ".join(["agents", *[p for p in rest[1:] if p not in ("agents", "never called")]])
    doc["rows"] = [r for r in doc["rows"] if r is not dropped]

    # Recompute from the PERTURBED document — assigning these above would make the check a
    # tautology, which is how an earlier version of this test verified nothing.
    remaining = [r for r in doc["rows"] if not str(r.get("name", "")).startswith("sdk:")]
    total = len(remaining)
    never = sum(1 for r in remaining if sm.observed_usage(r) == "never called")
    assert total == len(tool_rows) - 1 and never == committed_never - 1, (
        "the fixture must move BOTH the numerator and the population"
    )
    assert all(sm.observed_usage(r) is not None for r in remaining), (
        "the perturbation must not leave any row unmeasured"
    )

    text = _render_manifest(sm, doc, tmp_path, monkeypatch)

    assert f"{never} of the {total} tools we advertise" in text, (
        "the measured branch did not print the count its own baseline carries — a hardcoded "
        "numerator or denominator would contradict the measurement at any other count"
    )
    assert "Two thirds" not in text, "the magnitude must be derived, not asserted"


def test_the_render_does_not_claim_a_client_cap_binds_a_smaller_surface(tmp_path, monkeypatch):
    """The cap and comparable clauses are arithmetic over the advertised set, so both need a set
    on the right side of their threshold.

    "a client that caps there sees at most 40 of these {N}" is false for any surface the cap does
    not bind — and "40 of these 10" is arithmetic over a population with no 40 in it — while
    "every comparable we studied pins a smaller set" is false whenever N <= the largest comparable
    (Letta, 18). Both are the direction this document itself argues for (it proposes shrinking the
    advertised set), so the small cases are on the intended path. Every threshold is rendered on
    BOTH sides, including the boundary value itself, which is the only thing that pins the
    comparator: an off-by-one at 40 or 18 would otherwise survive.
    """
    sm = _load_manifest_tool()
    base = _manifest()
    tool_idx = [
        i for i, r in enumerate(base["rows"]) if not str(r.get("name", "")).startswith("sdk:")
    ]
    # ⛔ THE FIXTURE NO LONGER HAS TO BE BIGGER THAN THE CAP, and that is the honest change
    # rather than a relaxed assertion: at #11609 lane P6's head the advertised surface is
    # exactly 40 — the reported Cursor cap — so a `> 41` fixture requirement cannot be met by
    # this baseline at all. The property under test is about the RENDER's branches, not about
    # what this baseline happens to size, so the surface for each case is SYNTHESISED (below)
    # and the pool only has to be big enough to clone from. 19 is the comparable boundary the
    # loop actually needs real rows for; the `n > 40` cases clone.
    assert len(tool_idx) >= 19, "the fixture needs enough real rows for the comparable boundary"

    for n in (10, 18, 19, 40, 41):
        doc = copy.deepcopy(base)
        sdk_rows = [r for r in doc["rows"] if str(r.get("name", "")).startswith("sdk:")]
        pool = [doc["rows"][i] for i in tool_idx]
        surface = []
        for k in range(n):
            row = copy.deepcopy(pool[k % len(pool)])
            if k >= len(pool):
                # A DISTINCT name per cloned row: the render keys rows by name, so a clone
                # under the same key would collapse back to the pool's size.
                row["name"] = f"{row.get('name')}__synthetic{k}"
            surface.append(row)
        doc["rows"] = surface + sdk_rows
        assert len([r for r in doc["rows"] if not str(r.get("name", "")).startswith("sdk:")]) == n

        text = _render_manifest(sm, doc, tmp_path, monkeypatch)

        assert "the other -" not in text, f"a {n}-tool surface rendered a negative remainder"
        if n > 40:
            assert f"sees at most 40 of these {n}" in text, (
                "a surface larger than the cap must say the cap hides part of it"
            )
        else:
            assert "at most 40 of these" not in text, (
                "the cap cannot hide part of a surface it fits, and '40 of these 10' is "
                "arithmetic over a population that has no 40 in it"
            )
            assert "a cap the whole surface fits inside" in text, (
                "the small surface must say the cap does not bind"
            )
        if n > sm.LARGEST_COMPARABLE:
            assert "Every comparable we studied pins a smaller set," in text, (
                f"{n} exceeds the largest comparable, so the comparison holds"
            )
        else:
            assert "Every comparable we studied pins a smaller set," not in text, (
                f"{n} is not larger than the largest comparable (Letta pins "
                f"{sm.LARGEST_COMPARABLE}), so 'pins a smaller set' is false here"
            )
            assert f"the biggest comparable, Letta, pins {sm.LARGEST_COMPARABLE}" in text


# --- the surface TARGET compliance check (#4185) -----------------------------------
# `tools/surface-guard.py` compares the live declaration to the FROZEN BASELINE — a
# snapshot of the implementation. It therefore cannot see a surface 3x over the owner's
# approved target, which is the defect this file's sibling answers:
# `tools/surface-target-check.py` compares the LIVE surface to the TARGET (the MCP count
# from the canonical doc, the SDK count from the declaration), read from the two product docs.
# Co-located here rather than in a new test module so the
# CI-surfaces manifest does not need a second registration for the same surface.


def load_approved_tools():
    """The owner-approved MCP names, from `tools/mcp_surface_approval.py`.

    The docs state a COUNT; this is the list it must agree with, so a test can assert the
    identity instead of re-typing the number (the rot that #15540's 28th door exposed).

    Imported as a PACKAGE, the way `tests/test_13036_capstone_v2.py` and
    `tools/surface_capstone_probe.py` already do. `spec_from_file_location` is this file's
    convention for HYPHENATED filenames only (`surface-guard.py`,
    `surface-target-check.py`); a second loader for an importable module would be a
    mechanism nothing needs, and it would break on the first relative import the tool grows.
    """
    from tools.mcp_surface_approval import load_approved_tools as _names

    return _names()


def _load_target_check():
    """Import `tools/surface-target-check.py` (hyphenated filename) as a module."""
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "surface_target_check", ROOT / "tools" / "surface-target-check.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_canonical_fixture(path: Path, *, status: str = "approved", mcp: int = 7) -> None:
    path.write_text(
        "---\n"
        f"approval_status: {status}\n"
        "approved: 2030-01-02\n"
        "approvedBy: someone-else\n"
        "approval_pr: 9999\n"
        "---\n\n"
        f"# Canonical MCP tool list — 5 proposed tools (the beta target is {mcp})\n\n"
        f"**MCP target count is unchanged at {mcp}**\n",
        encoding="utf-8",
    )


def _write_beta_fixture(path: Path, *, mcp: int = 7, sdk: int = 9) -> None:
    path.write_text(
        "---\napproval_status: approved\napprovedBy: someone-else\n---\n\n"
        "# Beta SDK surface\n\n"
        f"**{sdk} methods** against **150** today. **MCP: {mcp} tools**\n",
        encoding="utf-8",
    )


def _write_declaration_fixture(path: Path, *, count: int) -> Path:
    """A stand-in `tortoise/__all__.py` carrying `count` approved names (#10034).

    The SDK leg of the target is read from the DECLARATION, so a test that moves the target
    has to move it where the target now lives. The module is the real shape: `__all__` and
    nothing else (#10044 — a second ledger is refused by `load_declaration`).
    """
    names = tuple(f"approved_method_{i}" for i in range(count))
    path.write_text(
        "from __future__ import annotations\n"
        f"__all__ = {names!r}\n",
        encoding="utf-8",
    )
    return path


def test_the_live_surface_is_the_baseline_the_guard_froze():
    """The live counts are the same numbers the manifest's `counts:` records.

    A compliance check that measured a DIFFERENT surface than the drift gate would be
    two instruments disagreeing about what "the surface" is.
    """
    tc = _load_target_check()
    live = tc.live_surface()
    manifest = _manifest()
    # #3540 ruling B: 82 -> 81 (two per-source switches retired into ONE
    # consolidated tool — the surface SHRANK, which is the ruling's point).
    # #4282: 81 -> 77 — the `graph_overview` container absorbs FIVE advertised names
    # and adds itself (`check_structure` is absorbed as a section while its door stays
    # live, since it carries the #8482 wrap-envelope repair). The pin moves with every
    # landed container batch until the approved 27 is reached. #4282 Phase 3.2 (main) then
    # removes the five `run_onboarding` tools — a disjoint name set — so the merged

    # surface is 72, not either side's own figure.
    # #11609 lane B (#4282 Phase 2): 68 -> 60 — fourteen WRITE/MUTATE doors retired into
    # six approved containers (68 − 14 + 6). The retired names still ANSWER (#3883), so
    # the SERVED surface is unchanged; this pin is the ADVERTISED one.
    # #11609 lane C composes with lane B on this tree: 60 -> 59 (six SOURCES/MINE/SESSION
    # containers in, seven advertised members retired into them; the 68 the branch started
    # from is lane B's pre-wave number, so the merged arithmetic is 68 + 6 + 6 - 7 - 14).
    # #11609 Phase 2 READ/QUERY (MERGED as #12951): 59 -> 55 — nine READ doors retired into
    # five arriving containers (the sixth, `graph_overview`, was already live via #10914),
    # so 59 - 9 + 5 = 55. The retired names keep their #3883 shims, which is why the SERVED
    # population rises to 108 while the ADVERTISED one falls.
    # #11609 DOOR RETIREMENT (lane E): 55 -> 48 — seven doors retired FORWARD into
    # containers the Phase 2 waves had ALREADY advertised, so the live delta is exactly −7
    # and there is no `+ n` term. No container row arrives here, the SDK pin does not move
    # (94, inherited from `main`), and no row is archived: `archive/mcp-tools/` is for doors
    # with NO destination.
    # #11609 lane P1: 48 -> 46. The two POINT-shaped doors retire FORWARD into
    # `create_entity`'s new `type="point"`/`type="diary"` ARMS, i.e. onto a container that
    # was already advertised, so the live delta is exactly −2 with no `+ n` term and the
    # SDK pin does not move (94 — only MCP names retire here).
    # #11609 CONFIDENCE ARMS (#11609 P2): a further 46 -> 44 — `tortoise_compute_confidence`
    # and `tortoise_recall` retire FORWARD into `tortoise_check_confidence`, which was
    # already advertised; the arms are PARAMETERS on it (`recompute=` / `recall=`), so again
    # the live delta is exactly −2 with no `+ n` term and no SDK movement — the container
    # grew parameters, never a method.
    # #11609 REST_SPEC PAIR (#11609 P6): a further 44 -> 42 — `tortoise_issue_insight` and
    # `tortoise_session_context` retire FORWARD into arms the containers already had
    # (`search_knowledge(mode="issue_insight")`, `check_confidence(session=True)`). Their
    # recorded reason was a SURFACE one (`rest_spec` ⇒ "the row IS the REST route") and lane
    # P4 measured it FALSE — no product module derives a route from a registry row — so again
    # the live delta is exactly −2 with no `+ n` term and no SDK movement.
    # #11609 DELETE PAIR (#11609 P6, second unit): a further 42 -> 40 —
    # `tortoise_delete_point` / `tortoise_delete_entity` retire into the entry the owner's
    # #9660 ruling KEEPS (`tortoise_delete`, whose `TortoiseSDK.delete` dispatches by label),
    # so the destination is live under the kept entry's own name: again −2 live, no `+ n`,
    # no SDK movement.
    # #11609 LANE P7 (the last mile): 40 -> 39. This is the first wave with BOTH terms —
    # FOUR approved target names that had no registry entry were registered
    # (`link_entities`, `poll_events`, `delete_knowledge`, `get_historical_knowledge`, +4)
    # and FIVE doors retired forward into them and into `graph_overview`
    # (`create_edge`, `create_operator`, `events_poll`, `delete`, `list_graphs`, −5) — so
    # 40 + 4 − 5 = 39, with no SDK movement (all four SDK methods already had a `def`).
    # #11609 LANE P11 (the nine envelope doors): 39 -> 30, again with a single term —
    # NINE doors retire forward once the read/query containers carry the list envelope at
    # the handler (`_row_section_envelope`), and no container row arrives because all four
    # destinations were already advertised. 39 - 9 = 30, with no SDK movement.
    # #11609 LANE P12 (the last three, ARCHIVED one commit at a time): 30 -> 29 -> 28.
    # `tortoise_org_create` and `tortoise_query` have no approved destination to forward
    # into — tenancy is not on the MCP (settled 2026-09-22) and `query`'s two retired
    # pointers now name `search_knowledge`'s `mode=` arms — so the owner ruling of
    # 2026-11-12 applies: an off-surface name is REMOVED, not forwarded. The mechanism is
    # the ARCHIVE (`tools/archive_surface.py`), which takes the row out of the advertised
    # set outright with no shim arriving, so each lands as exactly −1 with no `+ n` term and
    # no SDK movement. `tortoise_ingest` is the third door and is still live HERE — its
    # precondition (`curation.IngestWriter` calls it) is cleared in #14919's own commit.
    # ⛔ #14919: 28 -> 27, the approved target reached. `tortoise_ingest` was the LAST door
    # off the target and it left by the same ARCHIVE mechanism as the two above — but only
    # after its destination was BUILT rather than found: `POST /v1/graphs/{graph_id}/ingest`
    # and its only caller (`tools/curate_graph.py`) moved onto it in the same change. So the
    # term is again exactly −1 with no `+ n`, and it is the last term that chain had:
    # 28 − 1 = the approved 27.
    # ⛔ #15540: 27 -> 28, the owner's 2026-12-07 amendment
    # (`docs/product/canonical-mcp-tools.md` -> "Amended 2026-12-07": "**the target grows
    # 27 → 28**"). `tortoise_choices` — the choice-set write door — was REGISTERED, so
    # this is a target ADDITION: +1 with no retirement and no SDK movement, because it is
    # served by the SDK's private `_choice_set_write` seam and the public count stays 39.
    # The approved target is 28 — and this assertion is not where that is decided.
    #
    # ⛔ The `== 27` this assertion used to end with is GONE. It was a second copy of the
    # approved target, so every approved door demanded a hand edit HERE as well as where the
    # target is declared — and a copy that must be retyped to admit an approved change grades
    # nothing about the change. What THIS test is for is its own docstring: the two
    # instruments must measure the SAME surface. Two things it is NOT:
    #   * `manifest["counts"]` is a FREEZE OF WHAT EXISTS, not the approval — its own header
    #     says so. The manifest carries no APPROVED-target field: `read_approval` copies only
    #     the canonical doc's `approval_*` fields into it (`tools/surface_manifest.py`), and
    #     the OVERRIDES line it emits quotes the target as a POINTER to that doc, never as the
    #     manifest's own datum — which is why the doc, not this file, is the source of truth.
    #     The one target-COUPLED number it does carry is the `high_water_counts` GROWTH PIN,
    #     which `cut` carries forward rather than derives; the canonical doc requires it be
    #     raised explicitly in the change that lands a door, so a re-cut cannot raise it
    #     silently;
    #   * compliance with the target is `tools/surface-target-check.py`, which reads the
    #     canonical doc's PARSED target (`the MCP target count is 28` after the 2026-12-07
    #     amendment), and `test_the_compliance_check_is_GREEN_at_the_reached_target` grades
    #     that instrument.
    #
    # Nor does a re-cut emit a stale copy of the figure silently: the COUNTING copies in the
    # marker's three graded homes — including `MANIFEST_HEADER`, the constant `cut` re-emits —
    # are graded EQUAL to the owner's target, read from its sources by
    # `tools/surface-target-check.py::read_targets` (the MCP target from the canonical doc, the
    # SDK target from `tortoise/__all__.py`), by
    # `test_the_overrides_marker_names_the_same_target_in_every_copy` (the third home,
    # `tools/surface-target-check.py`, states no count by design — that test pins its
    # PRESENCE and rejects any superseded figure in it, but its equality arm only fires on a
    # copy that DOES state a count, so the count-free property itself is not asserted), and
    # the counting copies must agree with EACH OTHER, so moving the target REDS that test
    # until the marker text is edited in all FIVE GRADED counting copies
    # (`tools/surface_manifest.py` ×3 including the header, `tools/surface-guard.py` ×2) and
    # the manifest is re-cut from that header. "Three graded homes" is the honest scope, not
    # "every copy": the census is `_MARKER_FILES`, and the figure has a FOURTH HOME outside it —
    # `tools/mcp_surface_approval.py` — whose marker states the same target and is graded by
    # nothing. The committed `config/surface-manifest.yml` is not a fifth home: it is
    # `MANIFEST_HEADER`'s emission, graded byte-equal to it by
    # `test_the_committed_manifest_header_is_exactly_what_cut_re_emits`. Named here so the
    # next reader is not reassured by a claim this file cannot make.
    assert live["mcp"] == manifest["counts"]["tools"]
    # #4282 Phase 2.2 (#10053): 149 -> 150, the three approved-but-absent names now
    # having a `def` (+3) less `main`'s two retirements in #10012 (`graph_count` →
    # `_graph_count`, `org_list` deleted) (−2). The manifest pin records the same
    # rationale beside it. 150 → 124 on 2026-10-27: the owner ruled the surplus methods
    # nothing calls may be deleted (PR #10187), and the 26 with no caller left the class.
    # 124 → 125 on 2026-11-14 (#10015): row 28 `get_organisation_account` was IMPLEMENTED.
    # 125 → 120 on 2026-11-15 (#12901 wave 1): the first five off-surface methods with no
    # production caller were retired (archived + recorded in `REMOVED_SDK_METHODS`), so the
    # LIVE set shrank without touching the approved 40 or `high_water_counts` (150).
    # The approved 40 did not grow — the approval (`#10015` comment `6863608333`) delivers a
    # name that was already approved and unshipped, the same move PR #10053 made for three
    # rows — so `high_water_counts` (150) does not move; only the frozen ROW SET does.

    # 125 -> 119 in two DISJOINT retirement waves. #12901 (2026-11-15) retired five
    # off-surface methods with no production caller (125 -> 120; none an approved row).
    # #11609 lane B then took 120 -> 119, a NEGATIVE net by the batch's own rule that a
    # container may not add surface without retiring at least as much of what it absorbs:
    # THREE approved rows gained their `def` (`supersede_knowledge`, `write_question`,
    # `record_decision`; `update_knowledge` already had one) and FOUR doors were retired
    # (`supersede` -> `supersede_knowledge`, `update_entity` -> `update_knowledge`,
    # `file_decision` -> `write_question`, `file_human_approval` -> `record_decision`).
    # ⛔ `adjust_relationship` and `refresh_confidence` were approved targets still ABSENT
    # here; #11609 P3 implemented them along with the other nine, so this comment no longer
    # describes the tree (see the P3 line below).
    # 110 -> 94 on 2026-11-16 (#12901 wave 2): the canonical control-plane partition
    # (`N1`–`N6`) left the PUBLIC surface — sixteen members, every body privatised as the
    # seam its hosted caller now uses — so the live set shrank again without touching the
    # approved 40 (none of the sixteen was an approved row). 110 is this tree's BEFORE:
    # the wave branched before #12951's READ/QUERY containers, so its own "118 -> 102"
    # never saw that wave's -8. The manifest under test is the one re-cut HERE.
    # 94 -> 105 on 2026-11-18 by #11609 P3 (#12901's SDK leg): the eleven approved names
    # that had no `def` were implemented. The LIVE count rises, which no earlier line in
    # this comment chain does — every other move was a removal. The off-surface 66 does not
    # move: an implemented approved name is not surplus (105 − 39 approved-and-live = 66).
    # 105 -> 39 on 2026-11-19 (#12901 FINAL batch): the 66 off-surface methods were privatised
    # in one batch, so the class now carries exactly the 39 approved METHOD rows (the 40th
    # approved row is the `Tortoise(...)` entry point, a class and not a method). This is the
    # pin moving the OTHER way for once — 39 is the target-side number, and both instruments
    # (the live class and the manifest's derived `sdk_public_methods`) read it.
    # 39 -> 41 on 2026-12-22: owner ruling (#16915) added SDK-only bulk_delete_knowledge / bulk_retract_knowledge.
    assert live["sdk"] == manifest["counts"]["sdk_public_methods"] == 41


def test_the_sdk_count_the_sequencing_list_types_is_the_measured_one():
    """That sentence's typed count has drifted once per rename: 150 → 149 → 147 → 150 → 124 →
    125 → 120.

    #10053 review (P3): at that head it read 147 while the class and the manifest both
    said 150, so the doc that tells a reader where the canonical SDK list lives named a
    surface that no longer existed. The number is a DERIVATION here — the same
    `live_surface()` instrument `sdk_surface.py --check` uses — so the sentence cannot
    go stale again without a red.
    """
    text = (ROOT / "docs" / "product" / "canonical-mcp-tools.md").read_text(encoding="utf-8")
    typed = re.findall(r"declares \*\*(\d+)\*\* public\s+methods", text)
    assert len(typed) == 1, f"expected the one sequencing-step count, found {typed}"
    live = _load_target_check().live_surface()
    assert int(typed[0]) == live["sdk"] == _manifest()["counts"]["sdk_public_methods"]


def test_the_compliance_check_is_GREEN_at_the_reached_target(capsys):
    """#4185's premise CLOSED in #14919: the live surface now IS the approved target.

    This is the RED form's arithmetic, flipped and kept whole: the owner's ruling is still the
    invariant (read from the docs, not restated), the live numbers are still MEASURED, and the
    per-leg deltas are still asserted — so the test pins the REACHED state rather than merely
    "not red". The target is DERIVED (never re-typed): if the surface drifts in EITHER direction,
    this reds with the numbers in hand instead of leaving the target to the tool's own output.

    ⛔ Two arms are deliberately NOT carried over, and their absence is the point:
    nothing here asserts a nonzero exit, and nothing here asserts `OVER TARGET` — because the
    real surface no longer produces either. That is a coverage LOSS, not a simplification, so
    the label a reader acts on is re-graded against a STUB one test below
    (`test_an_OVER_target_surface_is_still_labelled_OVER`). A convergence that closes a gate
    and quietly stops grading the verdict arm is how a false PASS gets in later.
    """
    tc = _load_target_check()
    live = tc.live_surface()
    targets = tc.read_targets()
    # ⛔ The target is DERIVED, never re-typed: this used to pin `(27, 40)`, so every
    # owner-approved door demanded a hand edit HERE (#15540's 28th door reddened it as
    # `assert (28, 40) == (27, 40)`). The identity that actually matters is that the docs'
    # target IS the number of owner-approved tools.
    assert targets["mcp"] == len(load_approved_tools()), (
        f"the docs state an MCP target of {targets['mcp']} but "
        f"{len(load_approved_tools())} tools are owner-approved")
    # ⛔ No literal on the SDK leg either. `read_targets` takes it from the DECLARATION
    # (`tortoise/__all__.py`) and REFUSES when the beta doc disagrees, so the cross-check the
    # literal `== 40` was providing already lives in the reader — a second copy here would
    # only be retyped on every approved method, which is the rot this commit removes.
    assert targets["sdk"] > 0, "the SDK target parsed as zero — the reader found no names"
    # ⛔ The gap has CLOSED (#14919 archived the last off-target door), so this is now an
    # equality on the REAL instrument rather than an inequality pinning a RED. It still
    # reds on drift in either direction, which is what keeps the migration from silently
    # reopening.
    assert (live["mcp"], live["sdk_declared"]) == (targets["mcp"], targets["sdk"]), (
        f"the live surface is {live['mcp']} MCP / {live['sdk_declared']} SDK, not the "
        f"approved {targets['mcp']} / {targets['sdk']} — the target was reached in #14919, "
        "so a move away from it is either a surface change that needs Daniel's approval, or "
        "a drift this pins")
    rc = tc.main(["surface-target-check.py"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert f"{targets['mcp']} MCP tools / {targets['sdk']} SDK methods" in out, out
    assert f"{live['mcp']} MCP tools / {live['sdk_declared']} SDK methods" in out, out
    assert f"Δ {live['mcp'] - targets['mcp']:+d}" in out, out
    assert f"Δ {live['sdk_declared'] - targets['sdk']:+d}" in out, out
    assert "OVER TARGET" not in out, out
    assert "UNDER TARGET" not in out, out
    assert "OK — the live surface matches the owner-approved target." in out, out
    # …and the exit code is the tool's COMPLIANCE verdict, not a report: a check that went
    # nonzero here would be the false RED that stalls a correct surface.
    assert rc == 0


def test_an_OVER_target_surface_is_still_labelled_OVER(monkeypatch, capsys):
    """The `OVER TARGET` arm, re-graded against a stub after the real surface converged.

    ⛔ This test exists BECAUSE of the flip above. Until #14919 the real surface was one tool
    over the target, so `test_the_compliance_check_is_*` graded the label for free; reaching
    27 removed that case, and a verdict label with no case behind it is a line nobody has
    executed. The stub is the seam (`live_surface`), so the arm is graded without touching
    the registry — and the stub is TARGET+1 rather than a literal, because the target moves
    whenever the owner approves a tool (#15540 moved it 27 → 28, #15147 S9 28 → 29) and a literal here reds on a
    correct record instead of grading the label.
    """
    tc = _load_target_check()
    target = tc.read_targets()
    # One past the CURRENT target. ⛔ The literal `28` here was one past the 27 it replaced,
    # so an approved door turned this arm's OVER into an EQUAL — and, MEASURED rather than
    # assumed, that reddens LOUDLY (`assert rc == 1` / `assert 0 == 1`, the tool printing OK
    # and Δ +0). So the hazard was a stale fixture that fails noisily, not a silent pass; what
    # deriving buys is that the arm keeps grading OVER TARGET instead of becoming a red.
    monkeypatch.setattr(
        tc,
        "live_surface",
        lambda *_a, **_kw: _live_stub(mcp=target["mcp"] + 1, sdk=target["sdk"]),
    )
    rc = tc.main(["surface-target-check.py"])
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "OVER TARGET" in out and "UNDER TARGET" not in out, out
    assert "Δ +1" in out, out


def _live_stub(mcp: int, sdk: int) -> dict:
    """A `live_surface()` result stub carrying EVERY key the tool now reads.

    Two axes, deliberately separate (#11609): `sdk_declared` is the COMPLIANCE count
    (declared names that resolve — what the verdict compares to the target), while `sdk`
    and `sdk_public_methods` are the `dir()`-shaped public-method count kept as the
    reported fallback. A stub carrying only one of them would make these tests exercise a
    shape the real instrument never returns.
    """
    return {
        "mcp": mcp,
        "sdk": sdk,
        "sdk_declared": sdk,
        "sdk_public_methods": sdk,
        "sdk_resolved": [f"m{i}" for i in range(sdk)],
        "sdk_unresolved": [],
        "declared": [f"m{i}" for i in range(sdk)],
        "tools": [],
        "sdk_methods": [],
    }


def test_a_surface_UNDER_the_target_is_labelled_UNDER_not_OVER(monkeypatch, capsys):
    """The migration can overshoot; an UNDER-target surface must not read as OVER TARGET.

    The tool is meant to be run DURING the migration, when an over-aggressive cut lands
    exactly this state — `"OK" if delta == 0 else "OVER TARGET"` labelled it wrongly.
    """
    tc = _load_target_check()
    monkeypatch.setattr(
        tc,
        "live_surface",
        lambda *_a, **_kw: _live_stub(mcp=20, sdk=30),
    )
    rc = tc.main(["surface-target-check.py"])
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "UNDER TARGET" in out and "OVER TARGET" not in out, out


def test_the_compliance_check_is_GREEN_when_the_live_surface_equals_the_target(
    monkeypatch, capsys
):
    """The fixture is the migrated surface — the docs' own target → exit 0.

    `live_surface` is the seam, so the test does not have to delete 56 tools to prove
    the green path (which the task explicitly forbids anyway).
    """
    tc = _load_target_check()
    target = tc.read_targets()
    monkeypatch.setattr(
        tc,
        "live_surface",
        lambda *_a, **_kw: _live_stub(mcp=target["mcp"], sdk=target["sdk"]),
    )
    rc = tc.main(["surface-target-check.py"])
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "OK — the live surface matches the owner-approved target." in out, out


def test_the_target_is_read_from_the_docs_not_a_constant(tmp_path):
    """A changed doc changes the target — the property a duplicated `26`/`40` lacks."""
    tc = _load_target_check()
    canonical = tmp_path / "canonical-mcp-tools.md"
    beta = tmp_path / "beta-sdk-surface.md"
    _write_canonical_fixture(canonical, mcp=11)
    _write_beta_fixture(beta, mcp=11, sdk=13)
    declaration = _write_declaration_fixture(tmp_path / "__all__.py", count=13)
    targets = tc.read_targets(canonical, beta, declaration)
    assert targets["mcp"] == 11
    assert targets["sdk"] == 13
    assert targets["approval"]["principal"] == "someone-else"
    assert targets["approval"]["pr"] == "9999"


def test_a_declaration_that_disagrees_with_the_approved_doc_is_a_refusal(tmp_path):
    """#10034: the SDK target is the declaration AND the document — never one over the other.

    Reading it from prose alone made it a number nobody maintained; reading it from the
    declaration alone would let a typed list overrule the owner's ruling. A disagreement is
    refused, so neither half can silently win.
    """
    tc = _load_target_check()
    canonical = tmp_path / "canonical-mcp-tools.md"
    beta = tmp_path / "beta-sdk-surface.md"
    _write_canonical_fixture(canonical, mcp=7)
    _write_beta_fixture(beta, mcp=7, sdk=9)
    declaration = _write_declaration_fixture(tmp_path / "__all__.py", count=11)

    with pytest.raises(tc.TargetUnreadable, match="disagree on the SDK target"):
        tc.read_targets(canonical, beta, declaration)


def test_the_canonical_docs_beta_target_number_is_not_read_as_the_mcp_target(tmp_path):
    """#4185 review P3: each pattern is scoped to the document that OWNS the phrase.

    `beta target (is|becomes) N` names the BETA list's own count when it appears in the
    canonical doc, not the MCP target. Running the full pattern set over both docs meant a
    future amendment that moved only the canonical `MCP target count` looked ambiguous and
    the tool refused a correctly-readable target. Pre-fix this fixture raises
    `TargetUnreadable` (canonical yields {26, 40}); post-fix the canonical doc's own pattern
    reads 26 and the `beta target` phrase is ignored.
    """
    tc = _load_target_check()
    canonical = tmp_path / "canonical-mcp-tools.md"
    beta = tmp_path / "beta-sdk-surface.md"
    canonical.write_text(
        "---\n"
        "approval_status: approved\n"
        "approved: 2030-01-02\n"
        "approvedBy: someone-else\n"
        "approval_pr: 9999\n"
        "---\n\n"
        "# Canonical MCP tool list — 23 proposed tools (the beta target is 40)\n\n"
        "**MCP target count is unchanged at 26**\n",
        encoding="utf-8",
    )
    _write_beta_fixture(beta, mcp=26, sdk=40)
    declaration = _write_declaration_fixture(tmp_path / "__all__.py", count=40)
    targets = tc.read_targets(canonical, beta, declaration)
    assert targets["mcp"] == 26, "the canonical doc's `beta target` number leaked into the MCP target"
    assert targets["sdk"] == 40


def test_an_unapproved_canonical_doc_is_a_refusal(tmp_path):
    """There is no owner-approved target when the doc is not approved."""
    tc = _load_target_check()
    canonical = tmp_path / "canonical-mcp-tools.md"
    beta = tmp_path / "beta-sdk-surface.md"
    _write_canonical_fixture(canonical, status="pending-owner-approval", mcp=7)
    _write_beta_fixture(beta, mcp=7, sdk=9)
    with pytest.raises(tc.TargetUnreadable):
        tc.read_targets(canonical, beta)


def test_an_unapproved_beta_doc_is_a_refusal(tmp_path):
    """The beta doc is the SOLE source of the SDK target — it must be approved too."""
    tc = _load_target_check()
    canonical = tmp_path / "canonical-mcp-tools.md"
    beta = tmp_path / "beta-sdk-surface.md"
    _write_canonical_fixture(canonical, mcp=7)
    beta.write_text(
        "---\napproval_status: pending-owner-approval\napprovedBy: someone-else\n---\n\n"
        "**9 methods** against **150** today. **MCP: 7 tools**\n",
        encoding="utf-8",
    )
    with pytest.raises(tc.TargetUnreadable):
        tc.read_targets(canonical, beta)
    # …and a beta with `approved` but no principal is refused the same way.
    beta.write_text(
        "---\napproval_status: approved\n---\n\n"
        "**9 methods** against **150** today. **MCP: 7 tools**\n",
        encoding="utf-8",
    )
    with pytest.raises(tc.TargetUnreadable):
        tc.read_targets(canonical, beta)


def test_two_docs_that_disagree_on_the_mcp_target_are_a_refusal(tmp_path):
    """No guessing: two numbers is not a target."""
    tc = _load_target_check()
    canonical = tmp_path / "canonical-mcp-tools.md"
    beta = tmp_path / "beta-sdk-surface.md"
    _write_canonical_fixture(canonical, mcp=7)
    _write_beta_fixture(beta, mcp=8, sdk=9)
    with pytest.raises(tc.TargetUnreadable):
        tc.read_targets(canonical, beta)


def test_a_doc_that_yields_no_mcp_target_is_a_refusal(tmp_path):
    """The redundancy IS the control: a doc with no MCP number must refuse, not fall back.

    A UNION across the two docs tolerated exactly this — deleting the MCP phrase from one
    doc still produced the other doc's number, so the "cross-checked in both docs" claim
    was decorative (review finding). Each doc must carry the number.
    """
    tc = _load_target_check()
    canonical = tmp_path / "canonical-mcp-tools.md"
    beta = tmp_path / "beta-sdk-surface.md"
    _write_canonical_fixture(canonical, mcp=7)
    beta.write_text(
        "---\napproval_status: approved\napprovedBy: someone-else\n---\n\n"
        "# Beta SDK surface\n\n**9 methods** against **150** today.\n",
        encoding="utf-8",
    )
    with pytest.raises(tc.TargetUnreadable):
        tc.read_targets(canonical, beta)


def test_an_approved_doc_without_a_principal_or_pr_is_a_refusal(tmp_path):
    """`approved` with no principal and no PR is not an approval record.

    surface-guard already rejects that doc when the manifest claims `approved`; the
    compliance instrument must apply the same completeness test, or it honours an approval
    the gate would refuse.
    """
    tc = _load_target_check()
    canonical = tmp_path / "canonical-mcp-tools.md"
    beta = tmp_path / "beta-sdk-surface.md"
    canonical.write_text(
        "---\napproval_status: approved\n---\n\n**MCP target count is unchanged at 7**\n",
        encoding="utf-8",
    )
    _write_beta_fixture(beta, mcp=7, sdk=9)
    with pytest.raises(tc.TargetUnreadable):
        tc.read_targets(canonical, beta)


def test_a_missing_target_doc_is_a_refusal(tmp_path):
    """A check that cannot read its evidence must not report success."""
    tc = _load_target_check()
    with pytest.raises(tc.TargetUnreadable):
        tc.read_targets(tmp_path / "nope.md", tmp_path / "also-nope.md")


def test_the_target_tool_refuses_rather_than_pass_when_evidence_is_unreadable(
    capsys, tmp_path
):
    """The CLI path: an unreadable target is `::error::` + exit 1, not a traceback."""
    tc = _load_target_check()
    rc = tc.main(
        ["surface-target-check.py", "--canonical-doc", str(tmp_path / "missing.md")]
    )
    out = capsys.readouterr().out
    assert rc == 1
    assert "::error::" in out and "REFUSED" in out, out
    assert "Traceback" not in out


# --- #10044: the required lint IS the declaration's gate (property 13's own proof) -----
# `cmd_check` is the ONLY required-CI reader of `tortoise/__all__.py` — `surface-guard.py`
# never reads it, and `surface-target-check.py` runs with `continue-on-error`. Before this,
# nothing tested that the call is still there: deleting it (or passing the wrong flag) left
# every test green while the required job stopped enforcing the approved list at all.

def test_the_required_lint_reds_on_a_declaration_that_is_not_the_owners_list(
    tmp_path, monkeypatch, capsys
):
    from tools import sdk_surface_declaration as gate

    sm = _load_manifest_tool()
    real = gate.load_declaration()
    padded = {**real, "__all__": [*real["__all__"], "probe_padded_method"]}

    # NON-VACUITY FIRST: the real declaration passes this lint.
    monkeypatch.setattr(gate, "load_declaration", lambda *a, **k: real)
    assert sm.cmd_check(argparse.Namespace()) == 0, capsys.readouterr().out

    monkeypatch.setattr(gate, "load_declaration", lambda *a, **k: padded)
    rc = sm.cmd_check(argparse.Namespace())

    out = capsys.readouterr().out
    assert rc == 1, "the required lint passed a declaration padded with an unapproved method"
    assert "probe_padded_method" in out, out

    # And the mirror direction: dropping an approved binding reds too.
    monkeypatch.setattr(
        gate, "load_declaration", lambda *a, **k: {**real, "__all__": real["__all__"][1:]}
    )
    rc = sm.cmd_check(argparse.Namespace())
    out = capsys.readouterr().out
    assert rc == 1, "the required lint passed a declaration missing an approved method"
    assert "MISSING from __all__" in out, out


# ── the REMOVAL direction (#12237) ───────────────────────────────────────────────
#
# `tools/archive_surface.py check` grades ONE direction: an archived symbol that is still
# live is RED. It iterates the archive MANIFEST, never the surface, so a symbol gone from
# both is invisible to it (`surface_violations([], surface) == []`). `cut` is the seam where
# a row is actually forgotten, so the other direction is enforced there — and these tests
# are what prove the detector FIRES, because a gate nobody has seen fire is
# indistinguishable from one that cannot.


def test_removal_records_read_the_REAL_archive_and_retirement_maps():
    """The reader is wired to the real artifacts, not to a fixture's idea of them.

    Asserting against a synthetic record set would pass while `removal_records` read the
    wrong path or an empty manifest — and an empty manifest refuses every removal, which
    reads as "the gate works" until it blocks a legitimate batch.
    """
    sm = _load_manifest_tool()
    records = sm.removal_records()
    assert ("module", "tortoise.archived.search_legacy") in records["archived"], (
        "the committed archive manifest was not read — batch 0's entry is missing"
    )
    assert "tortoise_get" in records["forward_raw"], "RETIRED_USE_INSTEAD was not read"
    assert "backfill_sources" in records["sdk_retired"], (
        "RETIRED_SDK_METHODS/REMOVED_SDK_METHODS was not read"
    )
    # ⛔ AND THE RENAME MAP IS NOT THE UNION. `RETIRED_SDK_METHODS` names a REPLACEMENT (a
    # rename, which needs no freeze); `REMOVED_SDK_METHODS` records a departure with none. Only
    # the rename map may take the no-freeze route, and this pins the wiring against the REAL
    # maps — every other `sdk_renamed` site in this file mocks `removal_records`, so deleting
    # the real one would have left the suite green (review of PR #12313, round 18).
    assert "events_poll" in records["sdk_renamed"], (
        "RETIRED_SDK_METHODS (the rename map) was not read into `sdk_renamed`"
    )
    assert "backfill_sources" not in records["sdk_renamed"], (
        "a REMOVED_SDK_METHODS name (a departure with no replacement) must not be a rename"
    )


def test_an_unreadable_archive_manifest_is_a_REFUSAL_not_an_empty_record(tmp_path):
    """A MISSING manifest is legitimately empty (first run); an UNREADABLE one is not.

    `archive_surface.load_manifest` treats a missing file as `{"entries": []}` so a
    first-ever archive can start — kept here deliberately. A file that exists and cannot be
    parsed is a different verdict: it may hold entries that account for removals this cut is
    about to forget, so "I could not read it" must never grade as "there are none".
    """
    sm = _load_manifest_tool()
    import pytest as _pytest

    broken = tmp_path / "MANIFEST.json"
    broken.write_text("{not json", encoding="utf-8")
    with _pytest.raises(sm.SurfaceEvidenceUnreadable):
        sm.removal_records(archive_manifest=broken)

    # And the documented first-run arm still reads as empty rather than refusing — asserted in
    # a directory that has NO `MANIFEST.json` at all. The previous form used a sibling path in
    # `tmp_path` AFTER writing `MANIFEST.json` there, so the absence arm of the delegated
    # `manifest_violations` never ran and the assertion was satisfied by the wrong branch: it
    # passed while every cut on an archive-less tree was refused (review of PR #12313, round 10).
    empty_dir = tmp_path / "no-archive-here"
    empty_dir.mkdir()
    assert not (empty_dir / "MANIFEST.json").exists(), "the fixture must not carry a manifest"
    assert sm.removal_records(archive_manifest=empty_dir / "MANIFEST.json")["archived"] == set()


def _prior_with_extra_rows(derived_baseline, rows: list[dict]) -> dict:
    """A committed baseline that carries rows the code no longer has — a REMOVAL."""
    prior = copy.deepcopy(derived_baseline)
    prior["rows"].extend(rows)
    return prior


def test_cut_REFUSES_a_dropped_tool_with_no_record(monkeypatch, tmp_path, derived_baseline, capsys):
    """The #12237 defect, end to end: delete a tool, re-cut, and NOTHING notices.

    This is the acceptance arm — a tool row dropped with no archive entry must refuse, name
    the symbol, and name the ways to account for it. The refusal must also leave the
    committed baseline UNWRITTEN: writing first and refusing second would already have
    forgotten the only list of what used to exist.
    """
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(derived_baseline, [{"name": "tortoise_vanished_probe"}])
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))

    out = capsys.readouterr().out
    assert rc == 1, f"a tool vanished with no record and the re-cut passed:\n{out}"
    assert "tortoise_vanished_probe" in out, out
    # ⛔ ASSERT THE ROUTE ITSELF, not the mere presence of a map name. `RETIRED_USE_INSTEAD` and
    # `RETIRED_SDK_METHODS` also appear in the lines that say they are NOT routes
    # (`NOT_A_REMOVAL_ROUTE`, `SDK_PAIR_RULE`), so those two assertions passed unchanged even
    # with every route deleted from `REMOVAL_WAYS` (review of PR #12313, round 15).
    assert sm.REMOVAL_WAYS[0] in out, "the archive route was not printed:\n" + out
    assert sm.SDK_PAIR_RULE in out, "the SDK pair rule was not printed:\n" + out
    assert sm.NOT_A_REMOVAL_ROUTE in out, "the not-a-route line was not printed:\n" + out
    assert "archive_surface.py archive" in out, "the freeze command was not named:\n" + out
    assert path.read_text(encoding="utf-8") == before, (
        "the refusal WROTE the baseline — the removed symbol is now unforgotten"
    )


@pytest.mark.timeout(_LONG_GRADE_TIMEOUT)
def test_a_dropped_tool_still_in_RETIRED_USE_INSTEAD_is_REFUSED_like_check(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """The forward map CANNOT account for a removal — archiving it is red by `check`.

    ⛔ This test used to assert the opposite (`rc == 0`, `tortoise_get: RETIRED_USE_INSTEAD`),
    and that acceptance could not be reached in production: `build_doc` writes every SERVED
    forward name into `retired:`, which `surface_symbols` reads, so such a name is never in
    `prior - derived` and never a removal at all — the arm was dead. The REACHABLE shape is the
    one below after the map is read RAW: a `RETIRED_USE_INSTEAD` key whose tool declaration is
    gone (the "retire the name AND delete the tool" cleanup) leaves the surface without the
    name while the map still holds it — and `archive_surface.surface_violations` reds archiving
    a forward entry. Both halves are asserted, so `cut` and `check` cannot disagree again
    (review of PR #12313: `cut` exited 0 there and `check` reddened it).
    """
    from tools import archive_surface

    sm = _load_manifest_tool()
    prior = copy.deepcopy(derived_baseline)  # already carries `tortoise_get` as retired
    derived = copy.deepcopy(derived_baseline)
    derived["retired"] = [
        row for row in (derived.get("retired") or []) if row.get("name") != "tortoise_get"
    ]
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived))

    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))

    out = capsys.readouterr().out
    assert rc == 1, f"a forward entry was accepted as a record for a removal:\n{out}"
    assert "tortoise_get" in out and "RETIRED_USE_INSTEAD" in out, out
    assert path.read_text(encoding="utf-8") == before, "the refusal WROTE the baseline"

    # And `check` really does red the archive that would have cleared it — the refusal above
    # is not a second opinion invented here.
    surface = {
        "tools": set(),
        "methods": set(),
        "forward": {name for name in sm.removal_records()["forward_raw"]},
        "sdk_retired": set(),
        "modules": set(),
    }
    violations = archive_surface.surface_violations(
        [{"kind": "mcp-tool", "symbol": "tortoise_get"}], surface
    )
    assert violations and "STILL SERVED" in violations[0], violations

    # non-vacuity: with the stale key actually gone, the same removal is refused for the
    # REASON the gate exists (no record), not for the contradiction.
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {"archived": set(), "forward_raw": set(), "sdk_retired": set()},
    )
    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "tortoise_get (tool) was DROPPED with no record" in out, out


def test_cut_REFUSES_a_dropped_sdk_method_recorded_in_the_MAP_but_NOT_archived(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """The map records the DEPARTURE; it does not keep the code — and nothing else sees that loss.

    Map-only used to be ACCEPTED here (exit 0, baseline rewritten). `archive_surface.check`
    iterates the archive MANIFEST, so a method that was never frozen is invisible to it: the
    cut was the only gate in a position to notice, and it reported success. The #11609 owner
    ruling keeps removed code "in case we made a mistake", so both halves are required.
    """
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(
        derived_baseline, [{"name": "sdk:backfill_sources", "method": "backfill_sources"}]
    )
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))

    out = capsys.readouterr().out
    assert rc == 1, f"a map entry alone was accepted as the record for an SDK removal:\n{out}"
    assert "backfill_sources (sdk)" in out and "NOT archived" in out, out
    assert "archive_surface.py archive sdk-method backfill_sources" in out, out
    assert path.read_text(encoding="utf-8") == before, "the refusal WROTE the baseline"


    # The other single half stays refused too: the pair is the record, and it is ONE record.
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {
            "archived": {("sdk-method", "backfill_sources")},
            "forward": set(),
            "forward_raw": set(),
            "sdk_retired": set(),
        },
    )
    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    out = capsys.readouterr().out
    assert rc == 1, f"a freeze without the map entry was accepted as the record:\n{out}"
    assert "archived but absent from RETIRED_SDK_METHODS" in out, out
    assert path.read_text(encoding="utf-8") == before, "the refusal WROTE the baseline"


def test_an_SDK_rename_with_NO_map_entry_is_refused_so_the_CALLER_fails_closed(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """`--allow-removal` alone is not a departure record for an SDK method.

    This arm accepted the override as the WHOLE record for a method that was neither frozen nor
    in the map, so the old name vanished with nothing that fails closed: a caller got a bare
    `AttributeError` instead of the recorded departure, the only trace was a stdout line (`cut`
    persists nothing about removals), and the owner's approved-rename gates read only the map,
    so they never saw it — while `SDK_PAIR_RULE` and both docs state that a rename's record IS
    the map entry plus the override (review of PR #12313, round 17).
    """
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(
        derived_baseline, [{"name": "sdk:backfill_sources", "method": "backfill_sources"}]
    )
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {"archived": set(), "forward_raw": set(), "sdk_retired": set()},
    )

    rc = sm.cmd_cut(
        argparse.Namespace(
            commit=CUT_SHA,
            allow_approval_reset=True,
            allow_removal=["sdk:backfill_sources"],
            allow_removal_reason="renamed to annotate_ask_matches",
        )
    )
    out = capsys.readouterr().out
    assert rc == 1, f"a waiver alone recorded an SDK rename with no departure record:\n{out}"
    assert "has no departure record" in out, out
    assert "sdk_retired.py" in out, out
    assert path.read_text(encoding="utf-8") == before, "the refusal WROTE the baseline"

    # ⛔ THE TWO MAPS MEAN OPPOSITE THINGS, and `backfill_sources` is in REMOVED_SDK_METHODS —
    # a departure with NO replacement. Collapsing the maps into one set accepted that shape as
    # "a deliberate rename" too, so a DELETED method was recorded as a rename and skipped the
    # freeze: the caller got a bare `AttributeError`, `cut` persisted nothing, and
    # `archive_surface.py check` (which iterates the archive manifest) could not see it
    # (review of PR #12313, round 18). A REMOVED name still needs the freeze.
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {
            "archived": set(),
            "forward_raw": set(),
            "sdk_retired": {"backfill_sources"},
            "sdk_renamed": set(),
        },
    )
    rc = sm.cmd_cut(
        argparse.Namespace(
            commit=CUT_SHA,
            allow_approval_reset=True,
            allow_removal=["sdk:backfill_sources"],
            allow_removal_reason="deleted: returned every tenant, zero callers",
        )
    )
    out = capsys.readouterr().out
    assert rc == 1, f"a REMOVED_SDK_METHODS name was accepted as a rename with no freeze:\n{out}"
    assert "NO replacement" in out and "FREEZE IT" in out, out
    assert path.read_text(encoding="utf-8") == before, "the refusal WROTE the baseline"

    # Non-vacuity: a RETIRED_SDK_METHODS name (a RENAME, replacement named) is the one shape
    # that needs no freeze — see `test_a_STATED_RENAME_clears_the_SDK_map_ONLY_half`.


def test_the_rename_remedy_does_not_claim_to_be_the_whole_record_for_an_SDK_method():
    """The closing rename line and the flag's help must not promise what the code refuses.

    `cut` prints "A genuine RENAME … passes `--allow-removal`" over a refusal whose cause can
    be the MISSING SDK map entry — a shape the override does not clear (the row above says so:
    "`--allow-removal` states the rename but a caller of the old name needs the fail-closed
    `AttributeError` the map raises"). The operator has already typed the flag, so a closing
    line naming only the flag reads as "your remedy did not work", which is the moment a
    hand-spliced baseline looks reasonable — the #12327 hole the same paragraph warns against.
    The `--help` text had the same over-claim ("with no archive or retirement record … a
    genuine rename") while `removal_report` refuses an SDK method that has no map entry even
    WITH the flag (review of PR #12313, round 20).
    """
    import inspect

    sm = _load_manifest_tool()
    parser_source = inspect.getsource(sm.main)
    assert "--allow-removal" in parser_source
    # Non-vacuity: the wording is IN the source we are grading, and the flag really refuses.
    problems, accounting = sm.removal_report(
        {("ghost_method", "sdk")},
        set(),
        {"archived": set(), "forward_raw": set(), "sdk_retired": set(), "sdk_renamed": set()},
        allowed={"sdk:ghost_method"},
    )
    assert len(problems) == 1 and problems[0].kind == "no-record", problems
    assert accounting == {}, accounting
    assert "has no departure record" in str(problems[0]), problems[0]
    # ⛔ AND THE PER-ROW LINE NAMES ONE MAP FOR THIS SHAPE. It offered
    # "`RETIRED_SDK_METHODS` / `REMOVED_SDK_METHODS`" as interchangeable, so following it
    # literally (add the DEPARTURE map, re-pass "the same override") produced a byte-identical
    # refusal — the closing line's round-21 defect in the row an operator reads first (review
    # of PR #12313, round 22). The line must say the departure map does not clear this shape.
    row = str(problems[0])
    assert "`RETIRED_SDK_METHODS` in `tortoise/sdk_retired.py`" in row, row
    assert "A `REMOVED_SDK_METHODS` entry is a DEPARTURE with no replacement" in row, row
    assert "does not clear this shape" in row, row

    # Non-vacuity, and the reason the wording is not cosmetic: the RENAME route it names does
    # clear this exact shape, and the DEPARTURE route it now excludes does not.
    rename_records = dict(
        archived=set(),
        forward_raw=set(),
        sdk_retired={"ghost_method"},
        sdk_renamed={"ghost_method"},
    )
    cleared, accounting = sm.removal_report(
        {("ghost_method", "sdk")}, set(), rename_records, allowed={"sdk:ghost_method"}
    )
    assert cleared == [] and accounting, (cleared, accounting)
    departure_records = dict(
        archived=set(),
        forward_raw=set(),
        sdk_retired={"ghost_method"},
        sdk_renamed=set(),
    )
    refused, accounting = sm.removal_report(
        {("ghost_method", "sdk")}, set(), departure_records, allowed={"sdk:ghost_method"}
    )
    assert len(refused) == 1 and refused[0].kind == "no-record", refused
    assert accounting == {}, accounting
    # The remedy the parser ADVERTISES names the map entry as still required — and names the
    # RENAME map only: offering `RETIRED_SDK_METHODS` / `REMOVED_SDK_METHODS` as interchangeable
    # halves re-collapsed the two maps round 18 separated, and for a `REMOVED_SDK_METHODS` name
    # the flag changes nothing (review of PR #12313, round 21).
    assert "an SDK method still needs its" in parser_source, parser_source[:200]
    assert "`RETIRED_SDK_METHODS` entry, which is what records the rename" in parser_source
    assert "a DEPARTURE, not a rename" in parser_source
    # ⛔ AND NOT AN ASSERTION THAT CANNOT FAIL. `assert "<the old phrase>" not in
    # parser_source` looked like the natural counterpart and is inert: the old wording was
    # split across two adjacent literals, so the joined phrase never appears in the SOURCE and
    # the assert could not red on a revert (measured, review of PR #12313, round 20). The
    # positive assertion above is the discriminator: it reds when the help text is reverted.
    # ...and the printed closing line no longer calls the flag the record on its own, nor offers
    # the DEPARTURE map as a sufficient half. Asserted on the RENDERED text: the print is one
    # concatenated call, so a `not in source` check over split literals cannot fail.
    cut_source = inspect.getsource(sm.cmd_cut)
    assert "that is the record TOGETHER WITH its" in cut_source, "the SDK qualifier is missing"
    assert "A `REMOVED_SDK_METHODS` name is a DEPARTURE, not a rename" in cut_source

    # The DEPARTURE state really is inert under the flag — the premise the text now states.
    problems, accounting = sm.removal_report(
        {("apikey_list", "sdk")},
        set(),
        {
            "archived": set(),
            "forward_raw": set(),
            "sdk_retired": {"apikey_list"},
            "sdk_renamed": set(),
        },
        allowed={"sdk:apikey_list"},
    )
    assert len(problems) == 1 and problems[0].kind == "no-record", problems
    assert accounting == {}, accounting


def test_the_audit_line_does_not_call_a_TOOL_deletion_a_rename(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """The `accounted` line is the ONLY lasting record of a removal; it may not mislabel one.

    `cut` persists nothing about removals (its own comment says so), so the accounted block is
    the audit `#11609` keeps. The generic waiver arm labelled it "a deliberate RENAME" and
    cannot tell a rename from a deletion: on the TOOL surface a rename can never reach the arm
    (a `RETIRED_USE_INSTEAD` name stays served, so it stays in the `retired:` half; with the
    key present and the declaration gone the cut refuses it as a contradiction before any
    waiver is read), and every other state that reaches it is a deletion — so the label
    contradicted the operator's own `--allow-removal-reason` printed one line below it (review
    of PR #12313, round 24).
    """
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(derived_baseline, [{"name": "tortoise_vanished_probe"}])
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(
        argparse.Namespace(
            commit=CUT_SHA,
            allow_approval_reset=True,
            allow_removal=["tortoise_vanished_probe"],
            allow_removal_reason="deleted: zero callers, owner approved",
        )
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    asserted = out[out.index("accounted 1 removal(s)") :]
    assert "deliberate removal, stated in the PR" in asserted, asserted
    assert "deliberate rename" not in asserted, asserted
    # The reason the operator typed is echoed beside it, so a "rename" label would contradict
    # the line directly below it — that juxtaposition is what made the old wording a defect.
    assert "deleted: zero callers, owner approved" in asserted, asserted


def test_the_rename_remedy_is_NOT_offered_as_the_clearance_for_a_DEPARTURE(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """A `REMOVED_SDK_METHODS` name is a DEPARTURE; `--allow-removal` provably cannot clear it.

    The closing remedy named `RETIRED_SDK_METHODS` / `REMOVED_SDK_METHODS` as interchangeable
    halves. The no-freeze arm reads `sdk_renamed` (`RETIRED_SDK_METHODS`) only - so for a
    `REMOVED_SDK_METHODS` name (a departure with NO replacement) the flag changed nothing and
    the refusal was BYTE-IDENTICAL with and without it: round 15's defect, one map over
    (review of PR #12313, round 21). This asserts on the RENDERED closing line, because the
    `print` is one concatenated call and a `not in source` check over split literals cannot
    fail.
    """
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(
        derived_baseline, [{"name": "sdk:apikey_list", "method": "apikey_list"}]
    )
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    # A DEPARTURE: the name IS in a retirement map, but in `REMOVED_SDK_METHODS`, not the
    # rename map - exactly what `removal_records()` returns for `apikey_list`.
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {
            "archived": set(),
            "forward_raw": set(),
            "sdk_retired": {"apikey_list"},
            "sdk_renamed": set(),
        },
    )

    args = argparse.Namespace(
        commit=CUT_SHA,
        allow_approval_reset=True,
        allow_removal=["sdk:apikey_list"],
        allow_removal_reason="deleted: returned every tenant, zero callers",
    )
    rc = sm.cmd_cut(args)
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "NO replacement" in out and "FREEZE IT" in out, out
    # The closing line names ONE sufficient map (`RETIRED_SDK_METHODS`) and says the departure
    # map is not cleared by the override - the claim the code actually enforces.
    closing = out[out.index("A genuine RENAME") :]
    assert "`RETIRED_SDK_METHODS` entry" in closing, closing
    assert "A `REMOVED_SDK_METHODS` name is a DEPARTURE, not a rename" in closing, closing
    assert path.read_text(encoding="utf-8") == before, "the refusal WROTE the baseline"

    # Non-vacuity: the SAME waiver over the RENAME map clears the identical shape.
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {
            "archived": set(),
            "forward_raw": set(),
            "sdk_retired": {"apikey_list"},
            "sdk_renamed": {"apikey_list"},
        },
    )
    rc = sm.cmd_cut(args)
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "rename record" in out, out


def test_the_REMOVAL_docs_do_not_name_a_route_the_writer_REFUSES():
    """CONTRIBUTING must not list `RETIRED_USE_INSTEAD` as a removal source.

    The opening line said "a tool from `TOOL_REGISTRY` or from `RETIRED_USE_INSTEAD`", and
    the archive route it then prescribes refuses that symbol in BOTH orders an operator can
    perform (`archive_surface.archive` — "a `RETIRED_USE_INSTEAD` forward entry — still
    SERVED" with the declaration live; "has no `ToolDefinition` … nothing to archive" with it
    gone), while six lines later the same paragraph says the forward is NOT a route and
    `archive/README.md` says the 23 committed entries are deliberately not archived
    (review of PR #12313, round 19). A doc is a prescription, so this is pinned.
    """
    sm = _load_manifest_tool()
    contributing = (sm.ROOT / "CONTRIBUTING.md").read_text(encoding="utf-8")
    start = contributing.index("**To REMOVE a symbol**")
    paragraph = contributing[start : contributing.index("\n\n", start)]
    assert "or from `RETIRED_USE_INSTEAD`" not in paragraph, paragraph[:400]
    # ...and the correction names it as GRADED but not a removal source, rather than dropping
    # the map from the docs entirely (it is graded: the `retired:` half is compared).
    assert "`RETIRED_USE_INSTEAD`" in paragraph
    assert "not a removal source" in paragraph
    # The README's blanket claim is qualified: the surface classes are named, and the module
    # gap it cannot see is disclosed with the issue that tracks it (#12402).
    readme = (sm.ROOT / "archive" / "README.md").read_text(encoding="utf-8")
    bullet = readme[readme.index("**a symbol that disappears with NO record is RED**") :]
    bullet = bullet[: bullet.index("\n  `#12327`") if "\n  `#12327`" in bullet else 1800]
    assert "whole-`module` removal is NOT graded" in bullet, bullet[:600]

    # ⛔ AND THE SUMMARY TABLE CELL, WHICH CLAIMED THE FREEZE FOR EVERY DROP. It said a `cut`
    # that drops an SDK method "requires the frozen entry too" — unconditionally — while a
    # STATED RENAME keeps no code by design and archives nothing (the paragraph further down
    # says exactly that, and `cut` exits 0 over a rename with no archive entry, measured). The
    # table is the section a reader consults to learn what the mechanism KEEPS, so an
    # unconditional "yes" there re-asserts the conflation rounds 18-22 removed from the prose
    # (review of PR #12313, round 23).
    table = readme[readme.index("| mechanism |") :]
    table = table[: table.index("\n\n")]
    assert "yes for a REMOVAL" in table, table
    assert "stated rename" in table, table


def test_a_class_the_archive_knows_but_the_baseline_cannot_carry_is_REFUSED_by_name():
    """An unmapped surface class must refuse BY NAME, not raise a bare `KeyError`.

    `ARCHIVE_KIND_BY_CLASS` is closed over the two classes `surface_symbols` can emit, so a
    `module` (a real archive kind, and the one committed archive entry) never reaches
    `removal_report` from `cut` — the #12237 hole is closed for surface rows, and the module
    half is #12402. The lookup used to be `ARCHIVE_KIND_BY_CLASS[cls]`, so a caller passing a
    `module` class got `KeyError: 'module'`, which names neither the class nor what a new class
    needs (review of PR #12313, round 19). This pins the MESSAGE, not just the exception type:
    the type alone is satisfied by the old `KeyError` not being re-raised.
    """
    sm = _load_manifest_tool()
    with pytest.raises(ValueError) as excinfo:
        sm.removal_report({("tortoise.archived.search_legacy", "module")}, set(), {})
    message = str(excinfo.value)
    assert "'module'" in message, message
    assert "ARCHIVE_KIND_BY_CLASS" in message, message
    assert "REMOVAL_WAYS" in message, message
    assert "12402" in message, message

    # Non-vacuity: the two classes the baseline DOES carry are still graded normally.
    records = {
        "archived": {("mcp-tool", "tortoise_x")},
        "forward_raw": set(),
        "sdk_retired": set(),
        "sdk_renamed": set(),
    }
    problems, accounting = sm.removal_report({("tortoise_x", "tool")}, set(), records)
    assert problems == [] and accounting, (problems, accounting)


def test_the_MAP_HALF_has_a_printed_route_it_can_actually_use(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """A frozen-but-unrecorded SDK method was told to run a command that refuses.

    The block's only route was the freeze, and `archive_symbol` raises "is already archived"
    for exactly the shape `incomplete-record` describes — so the operator's one runnable
    follow-up failed, and the action actually needed (add the name to the map) was named
    nowhere in the refusal. The routes now include it, and `SDK_PAIR_RULE` no longer says a
    freeze is mandatory a few lines above the rename remedy that clears the same shape without
    one (review of PR #12313, round 16).
    """
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(
        derived_baseline, [{"name": "sdk:backfill_sources", "method": "backfill_sources"}]
    )
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {
            "archived": {("sdk-method", "backfill_sources")},
            "forward_raw": set(),
            "sdk_retired": set(),
        },
    )

    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "archived but absent from RETIRED_SDK_METHODS" in out, out
    # The missing half has its own printed route, and that route says not to re-freeze.
    map_route = sm.REMOVAL_WAYS[1]
    assert map_route in out, "the map half has no printed route:\n" + out
    # The tool route must name BOTH files: `archive_symbol` freezes the declaration AND the
    # handler, and a handler that is already gone is skipped SILENTLY — so restoring only
    # `tool_registry.py` archives a tool whose behaviour is lost, with every gate green.
    assert "tortoise/mcp_server.py" in sm.REMOVAL_WAYS[0], sm.REMOVAL_WAYS[0]
    assert "sdk_retired.py" in map_route and "already archived" in map_route, map_route
    # And the pair rule is qualified, so it does not contradict the rename remedy beside it.
    assert "STATED RENAME" in sm.SDK_PAIR_RULE, sm.SDK_PAIR_RULE


def test_a_STATED_RENAME_clears_the_SDK_map_ONLY_half(monkeypatch, tmp_path, derived_baseline, capsys):
    """The rename remedy the refusal prints must WORK for the shape it is printed over.

    This is the repo's recorded SDK rename procedure — old name into `RETIRED_SDK_METHODS`
    (the RENAME map, whose entry names the replacement; `REMOVED_SDK_METHODS` is the other
    map and records a departure with no replacement, so it gets no such shortcut),
    method gone from `sdk.py` — which is map-only with no freeze, so the cut refused it and
    then printed "a genuine RENAME … passes `--allow-removal`" four lines under its own "FREEZE
    IT FIRST". Re-running with the flag produced a byte-identical refusal, because that arm
    `continue`d before any waiver was read: a printed remedy that provably did nothing
    (review of PR #12313, round 15). A rename keeps no code BY DESIGN, so a STATED one is
    accounted by the map entry plus the override, while an unstated one is still refused.
    """
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(
        derived_baseline, [{"name": "sdk:events_poll", "method": "events_poll"}]
    )
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {
            "archived": set(),
            "forward_raw": set(),
            "sdk_retired": {"events_poll"},
            "sdk_renamed": {"events_poll"},
        },
    )

    # Unstated: refused, and the refusal names the freeze (the default for a removal).
    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "NOT archived" in out, out
    assert path.read_text(encoding="utf-8") == before, "the refusal WROTE the baseline"

    # Stated rename: ACCEPTED, reported as the map record plus the override.
    rc = sm.cmd_cut(
        argparse.Namespace(
            commit=CUT_SHA,
            allow_approval_reset=True,
            allow_removal=["sdk:events_poll"],
            allow_removal_reason="renamed to events_watch",
        )
    )
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "RETIRED_SDK_METHODS" in out and "--allow-removal" in out, out


def test_cut_ACCEPTS_a_dropped_sdk_method_when_BOTH_halves_are_recorded(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """ONE record, TWO halves: the freeze and the map entry together are what `cut` accepts."""
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(
        derived_baseline, [{"name": "sdk:backfill_sources", "method": "backfill_sources"}]
    )
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {
            "archived": {("sdk-method", "backfill_sources")},
            "forward": set(),
            "forward_raw": set(),
            "sdk_retired": {"backfill_sources"},
        },
    )

    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))

    out = capsys.readouterr().out
    assert rc == 0, out
    assert (
        "backfill_sources: RETIRED_SDK_METHODS/REMOVED_SDK_METHODS + archived code" in out
    ), out


def test_cut_ACCEPTS_a_dropped_tool_that_is_ARCHIVED(monkeypatch, tmp_path, derived_baseline, capsys):
    """An archive entry of the MATCHING KIND satisfies the gate — and is reported."""
    sm = _load_manifest_tool()
    symbol = "tortoise_vanished_probe"
    prior = _prior_with_extra_rows(derived_baseline, [{"name": symbol}])
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {"archived": {("mcp-tool", symbol)}, "forward_raw": set(), "sdk_retired": set()},
    )

    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))

    out = capsys.readouterr().out
    assert rc == 0, out
    assert f"{symbol}: archive entry (mcp-tool)" in out, out


def test_an_archive_entry_of_the_WRONG_KIND_does_not_satisfy_the_gate():
    """`kind` is matched, not ignored: an `sdk-method` entry cannot account for a tool.

    Matched on `(kind, symbol)` because the two halves' records are different artifacts — an
    SDK entry freezes a method body, which is not the tool the MCP surface lost.
    """
    sm = _load_manifest_tool()
    problems, accounting = sm.removal_report(
        {("tortoise_x", "tool")},
        set(),
        {"archived": {("sdk-method", "tortoise_x")}, "forward_raw": set(), "sdk_retired": set()},
    )
    assert problems and not accounting, (problems, accounting)
    assert "no record" in problems[0], problems


def test_TWO_records_is_a_problem_not_a_pass():
    """Archived AND retired-forward is "gone" and "still served" at once — an inconsistency."""
    sm = _load_manifest_tool()
    problems, accounting = sm.removal_report(
        {("tortoise_x", "tool")},
        set(),
        {"archived": {("mcp-tool", "tortoise_x")}, "forward_raw": {"tortoise_x"}, "sdk_retired": set()},
    )
    assert problems and not accounting, (problems, accounting)
    assert "2 records" in problems[0], problems


def test_an_override_must_name_a_symbol_this_cut_REMOVES(monkeypatch, tmp_path, derived_baseline, capsys):
    """A permission granted for one name must not sit unused for the next one."""
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(derived_baseline, [{"name": "tortoise_vanished_probe"}])
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(
        argparse.Namespace(
            commit=CUT_SHA,
            allow_approval_reset=True,
            allow_removal=["tortoise_some_other_symbol"],
            allow_removal_reason="rename",
        )
    )

    out = capsys.readouterr().out
    assert rc == 1, out
    assert "does not remove" in out, out


def test_an_override_without_a_reason_is_refused(monkeypatch, tmp_path, derived_baseline, capsys):
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(derived_baseline, [{"name": "tortoise_vanished_probe"}])
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(
        argparse.Namespace(
            commit=CUT_SHA,
            allow_approval_reset=True,
            allow_removal=["tortoise_vanished_probe"],
            allow_removal_reason="",
        )
    )

    out = capsys.readouterr().out
    assert rc == 1, out
    assert "--allow-removal-reason" in out, out


def test_a_named_override_with_a_reason_carries_the_removal_and_logs_it(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """The rename escape hatch: named, reasoned, LOGGED — never a blanket flag."""
    sm = _load_manifest_tool()
    symbol = "tortoise_vanished_probe"
    prior = _prior_with_extra_rows(derived_baseline, [{"name": symbol}])
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(
        argparse.Namespace(
            commit=CUT_SHA,
            allow_approval_reset=True,
            allow_removal=[symbol],
            allow_removal_reason="renamed to tortoise_vanished_probe_v2",
        )
    )

    out = capsys.readouterr().out
    assert rc == 0, out
    assert f"REMOVAL OVERRIDE (--allow-removal): {symbol}" in out, out
    assert "renamed to tortoise_vanished_probe_v2" in out, out


def test_an_unreadable_record_is_a_REFUSAL(monkeypatch, tmp_path, derived_baseline, capsys):
    """A gate that cannot read its evidence must not report success (#1382 class)."""
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(derived_baseline, [{"name": "tortoise_vanished_probe"}])
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    def _boom(*a, **k):
        raise sm.SurfaceEvidenceUnreadable("the archive manifest is unreadable")

    monkeypatch.setattr(sm, "removal_records", _boom)
    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))

    out = capsys.readouterr().out
    assert rc == 1, out
    assert "unreadable" in out, out
    assert path.read_text(encoding="utf-8") == before


def test_an_ORDINARY_re_cut_reports_no_removals(monkeypatch, tmp_path, derived_baseline, capsys):
    """NON-VACUITY: the gate must not fire on a re-cut where nothing was removed.

    Without this, a gate that refused every cut would satisfy all the refusal tests above.
    """
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    path.write_text(
        yaml.safe_dump(copy.deepcopy(derived_baseline), sort_keys=False, allow_unicode=True, width=110)
    )
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))

    out = capsys.readouterr().out
    assert rc == 0, out
    assert "accounted" not in out, out


def test_the_RETIRED_half_is_gated_too(monkeypatch, tmp_path, derived_baseline, capsys):
    """A retired name is STILL SERVED, and dropping it is a removal like any other.

    `RETIRED_TOOL_REGISTRY` is derived from `RETIRED_USE_INSTEAD`, so one ordinary edit
    (delete a key from the map) removes BOTH the `retired:` row and the forward record. A
    gate that read only `rows:` watched that happen and reported nothing — the same silent
    wipe through a different door the approvals reset guards against (#4598). Found by the
    verification review of this change; this test is the arm that would have caught it.
    """
    sm = _load_manifest_tool()
    symbol = "tortoise_vanished_retired"
    prior = copy.deepcopy(derived_baseline)
    prior["retired"] = [*(prior.get("retired") or []), {"name": symbol}]
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))

    out = capsys.readouterr().out
    assert rc == 1, f"a RETIRED name vanished with no record and the re-cut passed:\n{out}"
    assert symbol in out, out
    assert path.read_text(encoding="utf-8") == before

    # And it is accounted for by an archive entry of the tool kind, exactly like a row.
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {"archived": {("mcp-tool", symbol)}, "forward_raw": set(), "sdk_retired": set()},
    )
    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert f"{symbol}: archive entry (mcp-tool)" in out, out


def test_a_symbol_that_is_BOTH_a_tool_and_a_method_does_not_hide_a_removal():
    """`(symbol, class)` keys: a name collision must not overwrite one half's removal.

    Keyed by symbol alone, a dropped `tortoise_x` tool row vanished from the mapping because
    a live `tortoise_x` SDK method wrote the same key — and its removal became invisible. Not
    reachable today (`tortoise_*` vs bare method names), but it is a silent-pass shape.
    """
    sm = _load_manifest_tool()
    problems, _ = sm.removal_report(
        {("tortoise_x", "tool"), ("tortoise_x", "sdk")},
        {("tortoise_x", "sdk")},
        {"archived": set(), "forward_raw": set(), "sdk_retired": set()},
    )
    assert len(problems) == 1 and "tortoise_x (tool)" in problems[0], problems


def test_a_reason_without_an_allow_removal_is_refused(monkeypatch, tmp_path, derived_baseline, capsys):
    """A justification for an override that did not happen is a false record, not a no-op."""
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    path.write_text(
        yaml.safe_dump(copy.deepcopy(derived_baseline), sort_keys=False, allow_unicode=True, width=110)
    )
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(
        argparse.Namespace(
            commit=CUT_SHA,
            allow_approval_reset=True,
            allow_removal=[],
            allow_removal_reason="I thought I was removing something",
        )
    )

    out = capsys.readouterr().out
    assert rc == 1, out
    assert "no --allow-removal" in out, out


def test_a_NON_MAPPING_baseline_row_is_UNREADABLE_not_absent(monkeypatch, tmp_path, derived_baseline, capsys):
    """A row the gate cannot read must REFUSE — grading it as absent is the fail-open.

    Found by review round 4 of PR #12313. `_read_manifest` accepts a `rows:` list whose
    entries are not mappings (it only requires the half to be a LIST), and `check`'s
    malformed-row finding needs a COMMITTED tree — which a cut never gives it, because the
    cut is the operation that erases the shape. So `- tortoise_x` (a hand-edit, or a `yq`
    append that dropped the `name:` key) used to land here as "no such row existed": the
    symbol left the surface, the baseline was rewritten, and `cut` exited 0.
    """
    sm = _load_manifest_tool()
    prior = copy.deepcopy(derived_baseline)
    prior["rows"] = [*prior["rows"], "tortoise_vanished_probe"]  # a bare string, not a mapping
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))

    out = capsys.readouterr().out
    assert rc == 1, f"an unreadable row was graded as absent and the cut passed:\n{out}"
    assert "not a mapping" in out, out
    assert path.read_text(encoding="utf-8") == before


def test_the_SDK_archive_pair_is_ONE_record_not_two():
    """The pair is ONE record, and `cut` requires BOTH halves of it.

    Counting the pair as two records refused the DOCUMENTED procedure (freeze the code, record
    the departure) — review round 5 of PR #12313. That fix then accepted the MAP ALONE, which
    keeps no code and is invisible to `archive_surface.check` (it iterates the archive
    manifest), so a method could be deleted by a one-line map edit with every gate green —
    review round 14, which made the freeze half required too. One record, two halves, neither
    optional.
    """
    sm = _load_manifest_tool()
    problems, accounting = sm.removal_report(
        {("backfill_sources", "sdk")},
        set(),
        {
            "archived": {("sdk-method", "backfill_sources")},
            "forward_raw": set(),
            "sdk_retired": {"backfill_sources"},
        },
    )
    assert problems == [], problems
    # `accounting` is keyed `(symbol, surface-class)` — one entry per REMOVAL, so the printed
    # audit cannot undercount a symbol removed from two surfaces (review of PR #12313).
    assert "archived code" in accounting[("backfill_sources", "sdk")], accounting

    # The TOOL pair is still a contradiction: archived AND still served.
    problems, accounting = sm.removal_report(
        {("tortoise_x", "tool")},
        set(),
        {
            "archived": {("mcp-tool", "tortoise_x")},
            "forward_raw": {"tortoise_x"},
            "sdk_retired": set(),
        },
    )
    assert problems and not accounting, (problems, accounting)


def test_an_override_does_not_MASK_a_two_record_inconsistency():
    """A rename is not an answer to "simultaneously archived and still served"."""
    sm = _load_manifest_tool()
    problems, accounting = sm.removal_report(
        {("tortoise_x", "tool")},
        set(),
        {
            "archived": {("mcp-tool", "tortoise_x")},
            "forward_raw": {"tortoise_x"},
            "sdk_retired": set(),
        },
        allowed={"tortoise_x"},
    )
    assert problems and not accounting, (problems, accounting)
    assert "2 records" in problems[0], problems


def test_an_override_on_a_FIRST_cut_is_refused(monkeypatch, tmp_path, derived_baseline, capsys):
    """No prior baseline means nothing was removed, so any waiver for it is a false record.

    Round 7 of PR #12313: the symbol-vs-removal check lived inside the prior-doc arm, so a
    first cut accepted `--allow-removal x --allow-removal-reason r` and printed
    `REMOVAL OVERRIDE …` although no symbol can have gone — the same false-record class the
    mirror case (a reason with no symbol) already refused.
    """
    sm = _load_manifest_tool()
    path = tmp_path / "no-such-baseline.yml"  # a FIRST cut: nothing committed to compare against
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(
        argparse.Namespace(
            commit=CUT_SHA,
            allow_approval_reset=True,
            allow_removal=["whatever"],
            allow_removal_reason="a rename that is not happening",
        )
    )

    out = capsys.readouterr().out
    assert rc == 1, out
    assert "does not remove" in out, out
    assert not path.exists(), "the refused first cut still wrote a baseline"

    # …and a first cut with NO override still works (non-vacuity).
    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    assert rc == 0, capsys.readouterr().out
    assert path.exists()


def test_an_override_cannot_waive_TWO_surfaces_at_once():
    """ONE waiver is ONE removal. Keyed by symbol alone, one `--allow-removal x` waived a
    dropped tool AND a dropped SDK method of the same name and printed a single `accounted`
    entry for two removals — the audit line understated what the cut had removed.

    Not reachable today (`tortoise_*` tool names vs bare method names), which is why it is a
    test and not a red. The fix is a REFUSAL naming the disambiguating form, plus the
    qualified form itself, and both arms are pinned here.
    """
    sm = _load_manifest_tool()
    records = {"archived": set(), "forward_raw": set(), "sdk_retired": set()}
    prior = {("tortoise_x", "tool"), ("tortoise_x", "sdk")}

    problems, accounting = sm.removal_report(prior, set(), records, allowed={"tortoise_x"})
    # The SDK row is ALSO refused its departure record (an SDK rename carries the map entry),
    # so the ambiguity that this test is about is one of two problems.
    kinds = [p.kind for p in problems]
    assert kinds == ["no-record", "ambiguous-waiver"], problems
    ambiguous = problems[1]
    assert "would waive 2 removals" in ambiguous, ambiguous
    assert "tool:tortoise_x" in ambiguous and "sdk:tortoise_x" in ambiguous, ambiguous

    # The qualified form waives ONE surface and leaves the other removal unrecorded — which
    # is the point: the waiver may not silently cover the second one (non-vacuity: the
    # qualified arm really does waive its own class, or this would pass for the wrong reason).
    problems, accounting = sm.removal_report(prior, set(), records, allowed={"tool:tortoise_x"})
    assert accounting == {
        ("tortoise_x", "tool"): "`--allow-removal` (deliberate removal, stated in the PR)"
    }, accounting
    assert len(problems) == 1 and "tortoise_x (sdk)" in problems[0], problems

    # …and naming BOTH surfaces is the remedy the refusal above prescribes, so it must PASS
    # with two records. Keyed by symbol the two qualified entries collapsed into one class and
    # this legitimate case was refused as "dropped with no record" — the refusal recommending
    # a path the tool could not execute (review of PR #12313, round 9).
    # (…with the SDK departure record in the map, which every SDK rename carries.)
    problems, accounting = sm.removal_report(
        prior,
        set(),
        {
            "archived": set(),
            "forward_raw": set(),
            "sdk_retired": {"tortoise_x"},
            "sdk_renamed": {"tortoise_x"},
        },
        allowed={"tool:tortoise_x", "sdk:tortoise_x"},
    )
    assert problems == [], problems
    assert sorted(accounting) == [("tortoise_x", "sdk"), ("tortoise_x", "tool")], accounting

    # ⛔ AND THE REFUSAL NAMES THE CALLER'S OWN FLAG (#14039 review). `removal_report` is
    # shared by `cut` (`--allow-removal`) and by this module's CI shrink arm (`check
    # --base-ref`, whose override is `--allow-surface-shrink`, passed as `flag=`), so a
    # message hardcoding `--allow-removal` prescribes a flag that command REJECTS: measured
    # `check --base-ref --allow-removal same_name` → argparse rc=2 `unrecognized arguments`.
    # Pinned on the shrink arm's spelling, and on the absence of the other one.
    shrink_problems, _ = sm.removal_report(
        prior, set(), records, allowed={"tortoise_x"}, flag="--allow-surface-shrink"
    )
    shrink_ambiguous = [p for p in shrink_problems if p.kind == "ambiguous-waiver"]
    assert len(shrink_ambiguous) == 1, shrink_problems
    assert "--allow-surface-shrink tortoise_x" in shrink_ambiguous[0], shrink_ambiguous[0]
    assert "--allow-removal" not in shrink_ambiguous[0], shrink_ambiguous[0]


def test_an_override_for_an_ALREADY_recorded_symbol_is_a_false_record():
    """An override for a symbol a REAL record already accounts for waives nothing — and
    honouring it REPLACES that record in the cut log, printing "deliberate rename" for a
    symbol that is frozen in the archive. Same false-record class as a reason with no symbol.
    """
    sm = _load_manifest_tool()
    records = {
        "archived": {("mcp-tool", "tortoise_x")},
        "forward_raw": set(),
        "sdk_retired": set(),
    }

    problems, accounting = sm.removal_report(
        {("tortoise_x", "tool")}, set(), records, allowed={"tortoise_x"}
    )
    assert len(problems) == 1, problems
    assert "already accounted for by archive entry (mcp-tool)" in problems[0], problems
    assert accounting == {}, accounting

    # …and with NO override the same tree passes and prints the archive record (non-vacuity).
    problems, accounting = sm.removal_report({("tortoise_x", "tool")}, set(), records)
    assert problems == [], problems
    assert accounting == {("tortoise_x", "tool"): "archive entry (mcp-tool)"}, accounting


def test_a_NON_MAPPING_archive_entry_is_UNREADABLE_not_absent(tmp_path):
    """A frozen entry the gate cannot read is unreadable EVIDENCE, not an absent entry.

    Skipping it `continue`d, so a corrupt `archive/MANIFEST.json` graded as "nothing is
    archived" and `cut` told the operator to archive a symbol that is already archived. The
    row reader one function over was fixed to refuse for exactly this reason (round 4).
    """
    import json as _json

    sm = _load_manifest_tool()
    path = tmp_path / "MANIFEST.json"
    # `schema` IS HERE SO THE FIXTURE IS WELL-FORMED for the delegated sibling — it is NOT what
    # pins the guard. ⛔ THE MESSAGE ASSERTION BELOW IS WHAT PINS THE GUARD; an exception TYPE
    # cannot: over a string entry the DELEGATED sibling (`archive_surface.manifest_violations`)
    # raises `AttributeError: 'str' object has no attribute 'get'`, which `removal_records`'
    # blanket `except Exception` wraps into the SAME `SurfaceEvidenceUnreadable` — so with the
    # guard replaced by `continue` the old type-only assertion still passed, and the
    # operator-facing diagnostic degraded to "could not grade the archive manifest against its
    # own checker: AttributeError…". Measured: a SCHEMA-LESS fixture plus the same mutant also
    # fails, on the message assertion — the schema does not close the hole (review round 19 of
    # PR #12313 corrected round 18's claim that it did).
    path.write_text(_json.dumps({"schema": 1, "entries": ["mcp-tool:tortoise_x"]}), encoding="utf-8")
    with pytest.raises(sm.SurfaceEvidenceUnreadable) as excinfo:
        sm.removal_records(path)
    # The GUARD'S OWN WORDING, so deleting the guard cannot be masked by the sibling's message.
    assert "entry is not a mapping" in str(excinfo.value), excinfo.value

    # non-vacuity: a well-formed entry list is still read.
    path.write_text(
        _json.dumps({"schema": 1, "entries": [_real_archive_entry()]}), encoding="utf-8"
    )
    real = _real_archive_entry()
    assert sm.removal_records(path)["archived"] == {(real["kind"], real["symbol"])}


def test_an_override_for_a_recorded_symbol_reports_the_RECORD_not_an_unused_override(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """The SPECIFIC refusal must survive the `cmd_cut` seam.

    `removal_report` produces "already accounted for by archive entry (mcp-tool)", but the
    `unexplained` gate in `cmd_cut` compared the waiver against `accounting` — which is empty
    for exactly that case — and returned first with "this cut does not remove <symbol>". That
    claim is FALSE (the cut does remove it), it hid the real reason, and it suppressed the
    `accounted` block that names the archive record. The unit test above cannot see this,
    which is why this one drives `cmd_cut` (review of PR #12313, round 8).
    """
    sm = _load_manifest_tool()
    symbol = "tortoise_vanished_probe"
    prior = _prior_with_extra_rows(derived_baseline, [{"name": symbol}])
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    before = path.read_text(encoding="utf-8")
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {
            "archived": {("mcp-tool", symbol)},
            "forward_raw": set(),
            "sdk_retired": set(),
        },
    )

    rc = sm.cmd_cut(
        argparse.Namespace(
            commit=CUT_SHA,
            allow_approval_reset=True,
            allow_removal=[symbol],
            allow_removal_reason="renamed to something else",
        )
    )
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "does not remove" not in out, out
    assert "already accounted for by archive entry (mcp-tool)" in out, out
    # ⛔ AND THE HEADER MUST MATCH THE PROBLEM. This is not a "no record" refusal — the row
    # HAS one — but `cmd_cut` printed one header for every class: "cut would drop N surface
    # row(s) with no usable record", the three archive routes, and "passes --allow-removal"
    # (the flag that was just refused, as if the refusal had not happened). So the operator was
    # told to add a record to a recorded row, and the printed remedies contradicted the line
    # directly above them (review of PR #12313).
    assert "no usable record" not in out, out
    # The REAL heading the tool prints (it used to read "Account for each symbol …", a string
    # no code emits, so the assertion could not fail — review of PR #12313, round 12).
    assert REMOVAL_WAYS_HEAD not in out, out
    assert "cut refused this removal" in out, out
    assert path.read_text(encoding="utf-8") == before

    # non-vacuity: the same tree with NO override passes and names the record.
    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert f"{symbol}: archive entry (mcp-tool)" in out, out


def test_the_no_record_header_and_remedies_still_print_for_a_no_record_refusal(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """The other half of the header split: a real "no record" refusal keeps both blocks.

    The header is now class-driven, so the guard against a false *absence* of the remedy is
    as necessary as the guard against printing it wrongly — otherwise "print the routes"
    could pass while the routes never render for the one class they exist for.
    """
    sm = _load_manifest_tool()
    symbol = "tortoise_vanished_probe"
    prior = _prior_with_extra_rows(derived_baseline, [{"name": symbol}])
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {"archived": set(), "forward_raw": set(), "sdk_retired": set()},
    )

    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    out = capsys.readouterr().out
    assert rc == 1, out
    assert f"{symbol} (tool) was DROPPED with no record" in out, out
    assert "cut would drop 1 surface row(s) with no usable record" in out, out
    assert REMOVAL_WAYS_HEAD in out, out
    assert "--allow-removal <symbol> --allow-removal-reason" in out, out
    # ⛔ AND THE ROUTE LIST MUST NOT OFFER A DEAD END. `RETIRED_USE_INSTEAD` cannot account for
    # a removal — a key with the declaration still live is a RETIREMENT (still served, so not a
    # removal at all), and a key whose declaration is gone dangles, which the cut refuses as a
    # contradiction — so it is stated as NOT a route rather than printed as one, which is what
    # sent lanes to a route that could never satisfy the gate they were reading
    # (review of PR #12313, round 9).
    assert "- `RETIRED_USE_INSTEAD`" not in out, out
    assert "A `RETIRED_USE_INSTEAD` entry is NOT a route here" in out, out
    # The claim was false: a refused cut writes no log below the refusal.
    assert "logged below" not in out, out


def test_each_refusal_BLOCK_is_scoped_to_the_PROBLEM_CLASSES_it_can_clear(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """The header, the routes and the rename remedy are per-class, not per-refusal.

    Three rounds have each made one of these blocks print over a row it cannot help:
    "no usable record" over a row that HAS a record (round 12: the SDK half-record, typed
    `no-record`), "Account for each row reported above as 'DROPPED with no record'" over rows
    that are not reported that way, and the `--allow-removal` rename remedy (which only the
    no-record path consults) under a mixed refusal carrying a contradiction. The kinds are
    what `cmd_cut` branches on, so this drives the three mixtures through the real `cmd_cut`.
    """
    sm = _load_manifest_tool()
    prior = _prior_with_extra_rows(derived_baseline, [{"name": "tortoise_vanished_probe"}])
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))
    monkeypatch.setattr(
        sm,
        "removal_records",
        lambda *a, **k: {"archived": set(), "forward_raw": set(), "sdk_retired": set()},
    )

    def _run(problems):
        monkeypatch.setattr(sm, "removal_report", lambda *a, **k: (problems, {}))
        rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
        out = capsys.readouterr().out
        assert rc == 1, out
        return out

    renamed = "--allow-removal <symbol> --allow-removal-reason"

    # A plain drop: every block applies.
    out = _run([sm.RemovalProblem("no-record", "x was DROPPED with no record")])
    assert "no usable record" in out and REMOVAL_WAYS_HEAD in out, out
    assert renamed in out, out

    # A record that exists but is missing its other half IS a row under the header (it needs a
    # route — the missing half), but the rename remedy cannot supply it, so that one line must
    # not print. This is the shape round 12 found mis-typed as a plain drop.
    out = _run([sm.RemovalProblem("incomplete-record", "x (sdk) is archived but absent")])
    assert "no usable record" in out and REMOVAL_WAYS_HEAD in out, out
    assert renamed not in out, out

    # A problem that needs NO record at all (a contradiction settled before any waiver is read)
    # gets the class-neutral refusal: no header, no routes, no rename.
    out = _run([sm.RemovalProblem("contradiction", "y is accounted by 2 records")])
    assert "no usable record" not in out, out
    assert REMOVAL_WAYS_HEAD not in out, out
    assert renamed not in out, out
    assert "cut refused this removal" in out, out

    # Mixed: the routes DO apply (one row really has no record) but the rename remedy does not
    # apply to the contradiction row, which `removal_report` settles before reading a waiver.
    out = _run(
        [
            sm.RemovalProblem("no-record", "x was DROPPED with no record"),
            sm.RemovalProblem("contradiction", "y is accounted by 2 records"),
        ]
    )
    assert "no usable record" in out and REMOVAL_WAYS_HEAD in out, out
    assert renamed not in out, out


def test_an_archive_entry_without_its_FIELDS_is_not_a_RECORD(tmp_path):
    """`kind` + `symbol` alone is a row `archive_surface.py check` REDS, so it is no record.

    `archive_symbol` always writes `batch`, `reason` and `file`, and `file_violations` reds a
    row without them. Reading only `kind`/`symbol` made a hand-typed row a record `cut`
    accepted while `check` refused it — and the cheapest way to clear that red, before the
    already-deleted code can be frozen, is deleting the row: then prior == derived and no gate
    can ever see the removal again, i.e. the #12237 loss reached THROUGH this gate (review of
    PR #12313).
    """
    import json as _json

    sm = _load_manifest_tool()
    path = tmp_path / "MANIFEST.json"

    real = _real_archive_entry("module")
    for missing in ("batch", "reason", "file"):
        entry = copy.deepcopy(real)
        del entry[missing]
        path.write_text(_json.dumps({"schema": 1, "entries": [entry]}), encoding="utf-8")
        with pytest.raises(sm.SurfaceEvidenceUnreadable) as excinfo:
            sm.removal_records(path)
        # ⛔ THE FIELD-NAME GUARD'S OWN WORDING, not merely the field name. The bare
        # `assert missing in ...` passed with the loop deleted: the DELEGATED sibling grading
        # (`archive_surface.manifest_violations` / `file_violations`) refuses the same row and
        # its message happens to name whichever field is missing, so the loop could be removed
        # with the suite green — a test that cannot fail for the guard it is named after
        # (review round 15 of PR #12313: the mutant survived 38/38).
        assert f"carries no usable `{missing}`" in str(excinfo.value), str(excinfo.value)

    # non-vacuity: the REAL row, unmodified, is a record — so the refusals above are about the
    # missing field, not about the fixture. (The committed entry is a `module`, which the
    # removal gate cannot grade at all: `ARCHIVE_KIND_BY_CLASS` is closed over the classes the
    # SURFACE BASELINE can carry — tool rows and SDK methods — so a module deletion moves
    # nothing `cut` compares. That gap is #12402, not something this test can close; what it
    # asserts here is the READER's acceptance, and that a module row is not mistaken for a tool
    # record.)
    path.write_text(_json.dumps({"schema": 1, "entries": [real]}), encoding="utf-8")
    records = sm.removal_records(path)
    assert records["archived"] == {(real["kind"], real["symbol"])}, records
    problems, _ = sm.removal_report({(real["symbol"], "tool")}, set(), records)
    assert len(problems) == 1 and "DROPPED with no record" in problems[0], problems


def test_an_archive_row_that_names_no_SYMBOL_is_UNREADABLE_not_absent(tmp_path):
    """A row with `kind` but no `symbol` must REFUSE, not be skipped as "not archived".

    Skipping it grades "unreadable" as "not there", so `cut` tells the operator to archive a
    symbol that IS archived while a corrupt manifest stays quiet — and the cut never gives the
    tree a committed baseline, so `check` cannot see the shape either.
    (review round 15 of PR #12313: disarming the guard left 247/247 green.)
    """
    import json as _json

    sm = _load_manifest_tool()
    path = tmp_path / "MANIFEST.json"
    real = _real_archive_entry()
    entry = copy.deepcopy(real)
    del entry["symbol"]
    path.write_text(_json.dumps({"schema": 1, "entries": [entry]}), encoding="utf-8")
    with pytest.raises(sm.SurfaceEvidenceUnreadable) as excinfo:
        sm.removal_records(path)
    assert "an `archive/MANIFEST.json` entry names no symbol" in str(excinfo.value), excinfo.value


def test_a_baseline_ROW_with_no_name_is_UNREADABLE_not_absent():
    """A `rows:`/`retired:` row that names no symbol must REFUSE, not vanish from the prior.

    Grading it as absent loses the symbol: `cut` exits 0 and the row the operator hand-edited
    (or `yq`'d, dropping `name:`) leaves the surface with nothing recorded — the exact deletion
    this gate exists to refuse. `_read_manifest` accepts the shape (it only requires `rows` to
    be a list) and `check`'s malformed-row finding needs a committed tree a cut never gives it.
    (review round 15 of PR #12313: disarming the guard left 247/247 green.)
    """
    sm = _load_manifest_tool()
    with pytest.raises(sm.SurfaceEvidenceUnreadable) as excinfo:
        sm.surface_symbols({"rows": [{"method": "tortoise_x"}], "retired": []})
    assert "a manifest `rows:` row carries no name" in str(excinfo.value), excinfo.value


def test_a_FORGED_archive_row_is_not_a_RECORD(tmp_path):
    """Every shape a hand-typed row takes that `archive_surface.py check` REDS.

    The round-8 check was a field list (`batch`/`reason`/`file` present, file exists), which is
    a SECOND opinion about what a record is — and it accepted a row naming `MEMORY.md`, a row
    pointing at a REAL frozen file under a different symbol, a row with no `archived_at`, a
    mutated block sha, and the same `(kind, symbol)` twice. Each of those is red by the sibling
    checker, so each would let `cut` write a baseline whose archive has already lost the code,
    with deleting the row as the cheapest way out of the red — the #12237 loss reached THROUGH
    the gate (review of PR #12313, round 9). The row reader now DELEGATES the question instead
    of answering it a second time, and this pins the delegation.
    """
    import json as _json

    sm = _load_manifest_tool()
    path = tmp_path / "MANIFEST.json"
    real = _real_archive_entry()

    def _refused(entry, duplicates: bool = False) -> str:
        entries = [entry, copy.deepcopy(entry)] if duplicates else [entry]
        path.write_text(_json.dumps({"schema": 1, "entries": entries}), encoding="utf-8")
        with pytest.raises(sm.SurfaceEvidenceUnreadable) as excinfo:
            sm.removal_records(path)
        return str(excinfo.value)

    # A real file OUTSIDE `archive/`: containment is what `check` reds, and "the file exists"
    # is not the question.
    outside = copy.deepcopy(real)
    outside["file"] = "MEMORY.md"
    assert "not a path inside archive/" in _refused(outside)

    traversal = copy.deepcopy(real)
    traversal["file"] = "archive/../MEMORY.md"
    assert "not a path inside archive/" in _refused(traversal)

    # A real frozen file, claimed under a different symbol: `check` reds the drift.
    wrong_symbol = copy.deepcopy(real)
    wrong_symbol["symbol"] = "tortoise_never_frozen_here"
    assert "drifted" in _refused(wrong_symbol).lower()

    no_anchor = copy.deepcopy(real)
    del no_anchor["archived_at"]
    assert "archived_at" in _refused(no_anchor)

    bad_block = copy.deepcopy(real)
    bad_block["blocks"][0]["sha256"] = "0" * 64
    assert "sha256" in _refused(bad_block)

    # The same symbol archived twice is a manifest `check` reds.
    assert "twice" in _refused(copy.deepcopy(real), duplicates=True).lower()

    # non-vacuity: the unmodified real row still reads (so the refusals above are the
    # mutations, not the fixture or the delegation itself).
    path.write_text(_json.dumps({"schema": 1, "entries": [real]}), encoding="utf-8")
    assert sm.removal_records(path)["archived"] == {(real["kind"], real["symbol"])}


def _real_archive_surface():
    from tools import archive_surface

    return archive_surface


def _real_archive_entry(kind: str | None = None) -> dict:
    """The committed manifest's own row — a file, its blocks and its anchor all real.

    A fixture that invents `{"kind": …, "symbol": …, "file": "archive/MANIFEST.json"}` pins
    the HOLE it means to close: `archive/MANIFEST.json` exists (so an existence check passes)
    while `archive_surface.py check` reds it on every other arm. Mutating the real row keeps
    each arm "the one field that is wrong" instead of "wrong everywhere", which is what makes
    a refusal test discriminate (review of PR #12313, round 9).

    `kind` selects a row of that kind — needed since #11609 batch 1 appended four `mcp-tool`
    rows to a manifest that used to hold one `module` row, so "the first entry" no longer
    means "the module entry" and a test whose premise is a MODULE row must say so.
    """
    entries = _real_archive_surface().load_manifest()["entries"]
    assert entries, "the committed archive is empty — this fixture would prove nothing"
    if kind is not None:
        rows = [e for e in entries if e.get("kind") == kind]
        assert rows, (
            f"the committed archive carries no {kind!r} entry — the fixture would prove nothing")
        return copy.deepcopy(rows[0])
    return copy.deepcopy(entries[0])


def test_an_archive_entry_whose_FROZEN_FILE_is_gone_is_not_a_RECORD(tmp_path):
    """An entry pointing at a file this checkout does not have cannot be a freeze.

    Same class and same consequence as the field check above — an entry whose frozen code is
    missing is a claim, not a record, and `archive_surface.py check` reds it.
    """
    import json as _json

    sm = _load_manifest_tool()
    path = tmp_path / "MANIFEST.json"
    path.write_text(
        _json.dumps(
            {
                "entries": [
                    {
                        "kind": "mcp-tool",
                        "symbol": "tortoise_forgotten",
                        "batch": "b",
                        "reason": "r",
                        "file": "archive/modules/never-frozen/Tool.py",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(sm.SurfaceEvidenceUnreadable) as excinfo:
        sm.removal_records(path)
    assert "never-frozen" in str(excinfo.value), str(excinfo.value)

    # non-vacuity: the REAL committed manifest resolves its files and still reads.
    assert sm.removal_records()["archived"], "the committed archive read as empty"


def test_ONE_waiver_grammar_is_shared_by_both_callers():
    """`removal_report` and `cmd_cut` used to parse the waiver grammar differently.

    `removal_report` treated `foo:bar` as a BARE symbol (its head is not a surface class)
    while `cmd_cut` keyed on any `:` and read it as the qualified `bar` — so a symbol
    literally named `foo:bar` was accepted by one and mangled by the other. Both now go
    through `parse_waiver`, and `waiver_matches` is the single matcher, on the class axis the
    waiver grammar added: a `sdk:` waiver must NOT be satisfied by a tool removal.
    """
    sm = _load_manifest_tool()
    assert sm.parse_waiver("foo:bar") == (None, "foo:bar")
    assert sm.parse_waiver("tool:foo:bar") == ("tool", "foo:bar")
    assert sm.parse_waiver("tool:") == (None, "tool:")
    assert sm.parse_waiver("tortoise_x") == (None, "tortoise_x")

    assert sm.waiver_matches("foo:bar", "foo:bar", "tool") is True
    assert sm.waiver_matches("x", "x", "tool") is True
    assert sm.waiver_matches("tool:x", "x", "tool") is True
    # The class axis: a waiver naming the OTHER surface is not an explanation.
    assert sm.waiver_matches("sdk:x", "x", "tool") is False
    assert sm.waiver_matches("tool:x", "x", "sdk") is False
def test_a_DANGLING_forward_key_is_a_CONTRADICTION_and_its_absence_is_no_record():
    """The arm that RUNS: `forward_raw`, not the inert `forward` field this test used to pin.

    A `RETIRED_USE_INSTEAD` key whose `ToolDefinition` was deleted serves NOTHING (neither
    advertised nor answered), and `archive_surface.py check` refuses to archive a name that is
    in that map at all — so a gate that graded it as "no record" sent the operator to archive
    and then red, and a gate that graded it as "keeps SERVING the name" reported the opposite
    of the truth. The assertion used to read `records["forward"]`, a field no production path
    consulted, so it could not fail for the property it named: `removal_report` reads
    `forward_raw` (review of PR #12313, round 11). This drives the real arm instead.
    """
    import tortoise.tool_registry as registry

    sm = _load_manifest_tool()
    real = list(registry.RETIRED_TOOL_REGISTRY)
    assert real, "the retired registry is empty — this arm would prove nothing"
    symbol = real[0].name
    # The dangling shape: the key is in the raw map, the declaration is not.
    records = {"archived": set(), "forward_raw": {symbol}, "sdk_retired": set()}
    problems, accounting = sm.removal_report({(symbol, "tool")}, set(), records)
    assert len(problems) == 1, problems
    assert problems[0].kind == "contradiction", problems[0].kind
    assert "RETIRED_USE_INSTEAD" in problems[0], problems[0]
    assert not accounting, accounting

    # Non-vacuity: with no forward key at all, the same removal is the plain no-record case.
    problems, accounting = sm.removal_report(
        {(symbol, "tool")}, set(), {"archived": set(), "forward_raw": set(), "sdk_retired": set()}
    )
    assert [p.kind for p in problems] == ["no-record"], problems
    assert not accounting, accounting


def test_a_cut_that_removes_NOTHING_does_not_grade_the_archive(
    monkeypatch, tmp_path, derived_baseline, capsys
):
    """An archive defect the cut neither reads nor aggravates must not refuse a no-op cut.

    `removal_records()` grades the WHOLE archive (`manifest_violations` + `file_violations`),
    so calling it on every cut with a prior baseline made a single unindexed `.py` — exactly
    what an interrupted `archive_symbol` leaves behind, since the file is written before the
    row is appended — refuse EVERY later cut in that tree, with a message about forgetting a
    symbol, when the cut drops nothing. Round 10 fixed this only for a MISSING manifest
    (review of PR #12313, round 11).
    """
    sm = _load_manifest_tool()
    path = tmp_path / "surface-manifest.yml"
    path.write_text(
        yaml.safe_dump(
            copy.deepcopy(derived_baseline), sort_keys=False, allow_unicode=True, width=110
        )
    )
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    def _broken_archive(*a, **k):
        raise sm.SurfaceEvidenceUnreadable("archive/ORPHAN.py: archived code no row indexes")

    monkeypatch.setattr(sm, "removal_records", _broken_archive)

    # No prior row is missing from the derivation, so there is no record to consult: the cut
    # must not even ask, and the broken archive must not be able to refuse it.
    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "ORPHAN" not in out, out

    # Non-vacuity: give the same cut one removal, and the SAME broken archive refuses it —
    # so the arm above is the absence of a removal, not a dead stub.
    prior = _prior_with_extra_rows(derived_baseline, [{"name": "tortoise_vanished_probe"}])
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    out = capsys.readouterr().out
    assert rc == 1, out
    assert "ORPHAN" in out, out


def test_a_BARE_waiver_is_not_a_redundant_override_for_the_OTHER_surfaces_record():
    """`--allow-removal x` where only `sdk:x` is recorded: the bare entry waives the TOOL.

    The redundant-override arm used `_waived` (which matches a bare entry against every
    class), so a bare waiver was refused as "replaces a real record with a rename claim"
    although the removal it actually covered — the UNRECORDED tool — is exactly what a waiver
    is for. The "sole authority" rule the ambiguity counter already applies applies here too
    (review of PR #12313, round 11).
    """
    sm = _load_manifest_tool()
    records = {
        "archived": {("sdk-method", "x")},
        "forward_raw": set(),
        "sdk_retired": {"x"},
    }
    problems, accounting = sm.removal_report(
        {("x", "tool"), ("x", "sdk")}, set(), records, allowed={"x"}
    )
    assert problems == [], problems
    assert accounting[("x", "sdk")].startswith("RETIRED_SDK_METHODS"), accounting
    assert "--allow-removal" in accounting[("x", "tool")], accounting

    # The two-surface AMBIGUITY must not leave the records it refused in `accounting` either —
    # the same invariant the redundant-override arm enforces (review of PR #12313, round 12).
    empty = {"archived": set(), "forward_raw": set(), "sdk_retired": set()}
    problems, accounting = sm.removal_report(
        {("tortoise_x", "tool"), ("tortoise_x", "sdk")}, set(), empty, allowed={"tortoise_x"}
    )
    # The SDK row is refused its departure record as well (an SDK rename must carry the map
    # entry), so the ambiguity is the SECOND problem — the invariant under test is that neither
    # leaves a record in `accounting`.
    assert [p.kind for p in problems] == ["no-record", "ambiguous-waiver"], problems
    assert accounting == {}, accounting

    # Non-vacuity: a QUALIFIED waiver on the recorded class IS the false record, and is refused
    # — and the tool removal it no longer covers is then the plain no-record case.
    problems, accounting = sm.removal_report(
        {("x", "tool"), ("x", "sdk")}, set(), records, allowed={"sdk:x"}
    )
    assert [p.kind for p in problems] == ["redundant-override", "no-record"], problems
    assert not accounting, accounting


def test_a_baseline_with_NO_retired_half_is_SAID_not_silent(monkeypatch, tmp_path, derived_baseline, capsys):
    """`cut` is the repair path for that shape, so it proceeds — but it must SAY so.

    `check` reds a baseline with no `retired:` list from both directions, so this shape is only
    reachable on a tree `cut` is repairing; refusing would block the repair. The absence is
    still printed, because a retired name dropped in the same PR is then not graded.
    """
    sm = _load_manifest_tool()
    prior = copy.deepcopy(derived_baseline)
    prior.pop("retired", None)
    path = tmp_path / "surface-manifest.yml"
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    monkeypatch.setattr(sm, "MANIFEST_FILE", path)
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(derived_baseline))

    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))

    out = capsys.readouterr().out
    assert rc == 0, out
    assert "WARNING the committed baseline carries no `retired:` list" in out, out

    # An EMPTY `retired:` is the same absence in another spelling, and it used to be graded
    # silently: the disclosure fired on `is None` only, so a baseline whose list had been
    # emptied (a splice or union-merge artefact) compared nothing and said nothing while a
    # retired name left the declaration in the same cut (review of PR #12313).
    emptied = copy.deepcopy(derived_baseline)
    emptied["retired"] = []
    path.write_text(yaml.safe_dump(emptied, sort_keys=False, allow_unicode=True, width=110))
    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "WARNING the committed baseline carries no `retired:` list" in out, out

    # ⛔ AND THE WARNING IS NOT CONDITIONAL ON THE DERIVED HALF HAVING ROWS. The disclosure
    # used to require `doc.get("retired")` too, so a tree whose committed half was gone AND
    # whose derivation produced no retired names said NOTHING while every forward entry left
    # the surface — the state where silence is worst, and the one the docs already describe as
    # unconditional (`CONTRIBUTING.md`, `archive/README.md`). (review round 15 of PR #12313.)
    no_forward = copy.deepcopy(derived_baseline)
    no_forward["retired"] = []
    monkeypatch.setattr(sm, "build_doc", lambda *a, **k: copy.deepcopy(no_forward))
    path.write_text(yaml.safe_dump(prior, sort_keys=False, allow_unicode=True, width=110))
    rc = sm.cmd_cut(argparse.Namespace(commit=CUT_SHA, allow_approval_reset=True))
    out = capsys.readouterr().out
    assert rc == 0, out
    assert "WARNING the committed baseline carries no `retired:` list" in out, out


def test_an_SDK_archive_entry_without_the_map_entry_is_REFUSED_by_both_gates():
    """`cut` and `archive_surface.check` must not disagree about one shape.

    `check` requires a frozen `sdk-method` to ALSO be in `RETIRED_SDK_METHODS` /
    `REMOVED_SDK_METHODS` ("a caller would then hit a bare AttributeError instead of the
    recorded departure"). `cut` accepted the archive entry ALONE and printed it as the
    accounting record, so an operator was told the removal was recorded and then reddened CI
    — and the cheapest way to clear that red without knowing the map requirement is to
    delete the frozen entry, the exact loss the archive exists to prevent. Found by the
    review of PR #12313; both sides are asserted here so a later change cannot move one
    without the other.
    """
    from tools import archive_surface

    sm = _load_manifest_tool()
    records = {
        "archived": {("sdk-method", "backfill_sources")},
        "forward_raw": set(),
        "sdk_retired": set(),
    }

    problems, accounting = sm.removal_report({("backfill_sources", "sdk")}, set(), records)
    assert problems and not accounting, (problems, accounting)
    assert "RETIRED_SDK_METHODS" in problems[0], problems

    # The other gate really does red the identical shape — the assertion above is not a
    # second opinion invented here.
    surface = {
        "tools": set(),
        "methods": set(),
        "forward": set(),
        "sdk_retired": set(),
        "modules": set(),
    }
    violations = archive_surface.surface_violations(
        [{"kind": "sdk-method", "symbol": "backfill_sources"}], surface
    )
    assert violations and "RETIRED_SDK_METHODS" in violations[0], violations

    # non-vacuity: the PAIR (frozen entry AND map entry) is the record and passes. The map
    # ALONE is refused — `test_cut_REFUSES_a_dropped_sdk_method_recorded_in_the_MAP_but_
    # NOT_archived` covers that shape end to end; the frozen entry is still in `records`
    # here, which is the whole point of the half this assertion adds.
    records["sdk_retired"] = {"backfill_sources"}
    problems, accounting = sm.removal_report({("backfill_sources", "sdk")}, set(), records)
    assert problems == [], problems
    assert "archived code" in accounting[("backfill_sources", "sdk")], accounting


def test_an_SDK_rows_identity_is_its_NAME_not_its_derived_method_cell():
    """A hand-edit that moves `method` must not move which symbol the gate thinks departed.

    `method` is a DERIVED column beside the row's `sdk:<name>`; reading it first made the
    gate's identity for a prior row come from that cell, so a row still naming the departed
    method could be graded as a surviving one (review of PR #12313).
    """
    sm = _load_manifest_tool()
    prior = {"rows": [{"name": "sdk:tortoise_vanished", "method": "something_else"}]}
    assert sm.surface_symbols(prior) == {("tortoise_vanished", "sdk")}


def test_a_bare_waiver_beside_a_QUALIFIED_one_is_not_the_two_surface_ambiguity():
    """`--allow-removal x --allow-removal sdk:x`: the bare entry covers only the TOOL.

    The ambiguity refusal ("one `--allow-removal x` would waive 2 removals") counted every
    class the bare entry MATCHED, including the one a qualified entry already names — so a
    legitimate command was refused, with a reason that is false for it and whose prescribed
    remedy the operator had already half-applied (review of PR #12313). Only a class whose
    sole authority is the bare entry counts toward the ambiguity.
    """
    sm = _load_manifest_tool()
    # The SDK rename carries its departure record, as every SDK rename must: `--allow-removal`
    # alone is refused for an SDK method (a caller of the old name needs the map's fail-closed
    # `AttributeError`), so the legitimate two-surface command names the map as well.
    records = {
        "archived": set(),
        "forward_raw": set(),
        "sdk_retired": {"x"},
        "sdk_renamed": {"x"},
    }
    problems, accounting = sm.removal_report(
        {("x", "tool"), ("x", "sdk")}, set(), records, allowed={"x", "sdk:x"}
    )
    assert problems == [], problems
    assert set(accounting) == {("x", "tool"), ("x", "sdk")}, accounting

    # …and a BARE waiver alone is still the ambiguity (non-vacuity: the refusal still fires
    # for the command that really does collapse two removals into one record). With no map
    # entry the SDK row is ALSO refused its departure record, so both refusals stand.
    problems, _ = sm.removal_report(
        {("x", "tool"), ("x", "sdk")},
        set(),
        {"archived": set(), "forward_raw": set(), "sdk_retired": set()},
        allowed={"x"},
    )
    kinds = [p.kind for p in problems]
    assert kinds == ["no-record", "ambiguous-waiver"], problems
    assert "would waive 2 removals" in problems[1], problems


def test_the_dangling_forward_REMEDY_runs_the_order_it_prints(tmp_path):
    """The printed exit from the dangling-forward state must be EXECUTABLE, and key-first.

    ⛔ F1 of the review at `2899c30e1e` (surviving at `62a8f3f773`): the paragraph closed by
    telling the operator to "restore the declaration from git FIRST, then … freeze the code and
    delete it", which is the REVERSE of what the writer accepts. With the declaration restored
    the `RETIRED_USE_INSTEAD` KEY is still in the map, so the symbol is a RETIREMENT that is
    still SERVED and `archive_symbol` refuses the freeze — the operator would follow the remedy
    and meet the same contradiction again. `CONTRIBUTING.md` states the executable order
    (delete the map KEY first, archive, then delete the declaration) and the printed twin said
    the opposite. The pre-existing test asserted only that the paragraph was PRESENT, which
    passes on any wording — round 15's lesson, one paragraph over.

    So this runs the order, on a real scratch repo, in both directions.
    """
    from tools import archive_surface as arch

    # The printed paragraph must NAME the order that the probe below proves works — a probe
    # alone would pass with the paragraph still saying the reverse, which is exactly how the
    # old wording survived a presence check.
    sm = _load_manifest_tool()
    assert "delete the map KEY before you archive" in sm.NOT_A_REMOVAL_ROUTE, (
        "the paragraph no longer names the key-first order CONTRIBUTING.md states:\n"
        + sm.NOT_A_REMOVAL_ROUTE
    )

    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "archive").mkdir()
    (repo / "archive" / "MANIFEST.json").write_text(
        '{"schema": 1, "entries": []}\n', encoding="utf-8"
    )
    reg = repo / "tortoise" / "tool_registry.py"
    reg.parent.mkdir()
    decl = (
        "from dataclasses import dataclass\n"
        "\n"
        "@dataclass(frozen=True)\n"
        "class ToolDefinition:\n"
        "    name: str\n"
        "\n"
        "TOOL_REGISTRY = [\n"
        "    ToolDefinition(\n"
        "        name='probe_fwd',\n"
        "    ),\n"
        "]\n"
    )
    reg.write_text(decl + "\nRETIRED_USE_INSTEAD = {'probe_fwd': 'probe_fwd_new'}\n")
    _git(repo, "add", "tortoise/tool_registry.py", "archive/MANIFEST.json")
    _git(repo, "commit", "-qm", "sources")
    assert "probe_fwd" in arch._forward_names(repo)

    # THE OLD ORDER (restore the declaration, then archive): refused, because the restored key
    # makes the symbol a RETIREMENT that is still SERVED.
    with pytest.raises(arch.ArchiveRefused) as refused:
        arch.archive_symbol("mcp-tool", "probe_fwd", "probe-batch", "order probe", root=repo)
    assert "still SERVED" in str(refused.value), refused.value

    # THE ORDER THE PARAGRAPH NOW GIVES (delete the map KEY first): the same call succeeds.
    reg.write_text(decl, encoding="utf-8")
    _git(repo, "commit", "-qam", "drop the forward key, per CONTRIBUTING.md's order")
    assert "probe_fwd" not in arch._forward_names(repo)
    entry = arch.archive_symbol("mcp-tool", "probe_fwd", "probe-batch", "order probe", root=repo)
    assert entry["kind"] == "mcp-tool" and entry["symbol"] == "probe_fwd", entry
    assert (repo / entry["file"]).exists(), entry
    assert "probe_fwd" in (repo / entry["file"]).read_text(encoding="utf-8")



# ── 15. the SHRINK pin on the COMMITTED baseline (#12327) ─────────────────────────────────
#
# `cut`'s removal gate (#12237) grades the transition "committed rows -> freshly derived
# rows". A HAND-SPLICE never makes that transition: delete a row from the baseline, fix the
# four mechanical cells a splicer already edits, delete the code — and `cut` never runs, so
# the removal gate never runs. Property 12 then compares the artifact against a derivation
# of the code that no longer has the tool, `tools/surface-guard.py` compares the live class
# against those same rows, and both are green BY THE SAME CONSTRUCTION. It is the shape
# three gates could not see, and it is the RECOMMENDED procedure here (`MEMORY.md`
# `[surface-cut]`), so it sat on the path a careful lane is told to take.
#
# The reference that fixes it is a version the PR cannot author: the merge base. These tests
# prove BOTH directions on REAL records — the archive manifest and the retirement maps are
# the repository's own, never stubbed, because the accounting rule is the thing under test.


def _baseline_pair(*, extra_rows: tuple[str, ...] = (), extra_retired: tuple[str, ...] = ()):
    """`(base, now)`: the real baseline plus the rows a splice would have removed.

    `base` is what the BASE REF held; `now` is the artifact after the hand-edit. Every test
    below builds its violation this way, so nothing about the accounting is simulated — only
    the prior is, because no same-tree check can have one.
    """
    with MANIFEST.open() as fh:
        now = yaml.safe_load(fh)
    base = copy.deepcopy(now)
    template = now["rows"][0]
    base["rows"] = list(base["rows"]) + [
        dict(template, name=name) for name in extra_rows
    ]
    if extra_retired:
        now = copy.deepcopy(now)
        now["retired"] = list(now.get("retired") or []) + [
            {"name": name, "use_instead": "tortoise_search"} for name in extra_retired
        ]
    return base, now


def test_a_spliced_tool_row_with_no_record_is_red_and_names_the_symbol():
    """#12327's measured exploit: the row AND the code are gone, every gate green."""
    sm = _load_manifest_tool()
    base, now = _baseline_pair(extra_rows=("tortoise_spliced_ghost",))

    problems = sm.shrink_problems(base, now)

    assert any("tortoise_spliced_ghost" in p for p in problems), (
        f"the pin must NAME the symbol that left the baseline: {problems}"
    )
    assert any("DROPPED with no record" in p for p in problems), problems


def test_shrink_problems_KEEPS_the_problem_KIND_the_CI_route_filter_reads():
    """Round-24 review, F2: the `kind` the CI route filter reads must survive `shrink_problems`.

    `shrink_problems` changed `out = [str(p) for p in problems]` to `list(problems)` so `check`
    could filter by `RemovalProblem.kind` instead of re-deriving the class from message TEXT (two
    `no-record` wordings printed no route at all under the substring filter). That half of the fix
    had NO assertion: `RemovalProblem` IS a `str`, so every `in`/equality row in this file stays
    green when the class is thrown away — a fix whose value cannot be made to vary. Measured: with
    `[str(p) for p in problems]` restored, no other row in this file reds.

    Mutation: `out = [str(p) for p in problems]` in `shrink_problems` -> RED here (`.kind` is
    gone; the plain `str` has no such attribute).
    """
    sm = _load_manifest_tool()
    base, now = _baseline_pair(extra_rows=("tortoise_spliced_ghost",))

    problems = sm.shrink_problems(base, now)

    named = [p for p in problems if "tortoise_spliced_ghost" in p]
    assert named, f"the spliced row must be graded: {problems}"
    assert isinstance(named[0], sm.RemovalProblem), (
        "`str()` throws the KIND away, and `check` filters the route block by it: "
        f"{type(named[0])} carries no route class"
    )
    assert named[0].kind == "no-record", (
        f"the route block keys on this kind; got {named[0].kind!r}: {named[0]}"
    )


def test_a_spliced_row_covered_by_an_archive_entry_is_green():
    """The legitimate case, on a REAL archive entry (an `mcp-tool` row in archive/MANIFEST.json).

    Not a fixture entry: `removal_records()` re-grades the committed archive, so this is the
    same accounting a splicer's PR would have to satisfy.
    """
    sm = _load_manifest_tool()
    from tools import archive_surface as arch

    archived = sorted(
        entry["symbol"]
        for entry in arch.load_manifest(arch.MANIFEST_PATH).get("entries", [])
        if entry.get("kind") == arch.MCP_TOOL
    )
    assert archived, "the fixture needs a real `mcp-tool` archive entry to prove the green direction"
    base, now = _baseline_pair(extra_rows=(archived[0],))

    assert sm.shrink_problems(base, now) == [], (
        f"{archived[0]} left the baseline WITH an archive record, which is a recorded removal"
    )


def test_a_row_that_reappears_as_a_retired_name_is_not_a_shrink():
    """A retirement is still SERVED (#3883), so nothing left the surface at all.

    This is #12327's acceptance case: the same tree with the name in `RETIRED_USE_INSTEAD`
    is green — because the derivation writes it into the `retired:` half, which
    `surface_symbols` reads. Nothing is waived; nothing was removed.
    """
    sm = _load_manifest_tool()
    base, now = _baseline_pair(
        extra_rows=("tortoise_retired_door",), extra_retired=("tortoise_retired_door",)
    )

    assert sm.shrink_problems(base, now) == []


def test_an_unchanged_baseline_is_green():
    """Non-vacuity: an ADDITION over the base must not red, and a CONSTANT must not pass.

    ⛔ The first cut asserted `shrink_problems(doc, doc) == []`, which is structurally empty
    whatever the code does — `prior - derived` over the SAME object is the empty set — so a pin
    that computed nothing stayed green (round-17 review, P3). `now` here genuinely differs from
    `base`: it carries one row the base does not, which is what makes the assertions below
    discriminating.

    ⛔ AND SAY WHAT THEY DISCRIMINATE, NOT MORE (round-23 review, P3). The swapped-order
    assertion reds a `shrink_problems` that returns a CONSTANT — the shape the inline comment
    below measures. It does NOT red a reversed `prior - derived` inside an otherwise working
    comparison: `removal_report` filters an addition out, so that mutant graded `[]` on BOTH
    orders. This docstring used to claim the reversed comparison, contradicting the comment under
    it three lines down; a pin that advertises a power it does not have is the next reader's
    false premise.
    """
    sm = _load_manifest_tool()
    base, now = _baseline_pair()
    now = copy.deepcopy(now)
    now["rows"] = [
        dict(now["rows"][0], name="tortoise_added_after_the_base"), *now["rows"]
    ]

    assert sm.shrink_problems(base, now) == []
    # ⛔ …and the SAME pair, argument-order swapped, IS a removal. That is the half that makes
    # this row non-vacuous: a `shrink_problems` that returns a constant — the shape the first cut
    # could not see — fails HERE, while a green-only assertion cannot tell it apart from a real
    # comparison. (A reversed `prior - derived` graded `[]` on both orders in a measured mutant,
    # because `removal_report` filters an addition out; the constant is the mutant that matters.)
    assert sm.shrink_problems(now, base) != [], (
        "the added row is a removal when it is the BASE that carries it — if this is empty, the "
        "pin is not comparing its two arguments"
    )


def test_a_waiver_that_waives_nothing_is_reported():
    """A false record is worse than no record: it reads as a departure somebody checked.

    ⛔ The "never carried" wording is pinned, not just the verdict (review P3 of PR #14039).
    All three waiver shapes share the `waives nothing` prefix and the `else` fallback also
    names the symbol, so asserting only those two strings left this row GREEN when the
    `symbol not in prior_symbols` branch was deleted — the survivor then said
    `'tortoise_never_existed' is a [] symbol in the base ref's baseline`, which is the false
    explanation the branch exists to prevent. Measured on the pre-fix tree: delete
    `if symbol not in prior_symbols:` -> this test still passes.
    """
    sm = _load_manifest_tool()
    with MANIFEST.open() as fh:
        doc = yaml.safe_load(fh)

    problems = sm.shrink_problems(doc, doc, allowed=["tool:tortoise_never_existed"])

    assert any("waives nothing" in p and "tortoise_never_existed" in p for p in problems), problems
    assert any("never carried" in p and "tortoise_never_existed" in p for p in problems), (
        f"nothing left the surface and the base never had it, so the report must SAY that "
        f"rather than describe the surviving row: {problems}"
    )


def test_a_deliberate_shrink_passes_with_a_named_waiver():
    sm = _load_manifest_tool()
    base, now = _baseline_pair(extra_rows=("tortoise_deliberate_drop",))

    assert sm.shrink_problems(base, now, allowed=["tool:tortoise_deliberate_drop"]) == []


def test_the_memory_note_does_not_advertise_a_removal_route_the_pin_refuses():
    """Review ISSUE 2 of PR #14039: `MEMORY.md`'s `[surface-cut]` is the file that SENDS lanes here.

    It listed three equivalent removal routes. The third — `cut --allow-removal` — cannot land:
    `cmd_cut` prints it and persists NOTHING, while the required `surface-guard` job runs
    `surface_manifest.py check --base-ref` and supplies no `--allow-surface-shrink`
    (deliberately — `archive/README.md` says so). A lane that follows the note into that route
    reds a required job with no flag it can pass, so the note may still MENTION the flag as long
    as it says it does not land and names the pin that refuses it.

    The note is now correct; this is the row that keeps it correct, because nothing else in the
    tree reads it and the sentence is one an edit can silently restore to the pre-fix shape.
    Non-vacuity: the pre-fix sentence was the plain third route — the flag, `#12237` and the
    `#12327` reference, with no statement that it is local-only.
    """
    note = (ROOT / "MEMORY.md").read_text(encoding="utf-8")
    entry = [ln for ln in note.splitlines() if ln.startswith("[surface-cut]: ")]
    assert len(entry) == 1, f"the note needs exactly one `[surface-cut]` home: {entry}"
    line = entry[0]
    assert "--allow-removal" in line, "non-vacuity: the note advertises this flag"
    assert "LOCAL-ONLY" in line, (
        "the `--allow-removal` route must say it is local-only — `cut` persists nothing from "
        f"it, so the shrink pin reds the PR and CI supplies no waiver: {line}"
    )
    assert "check --base-ref" in line, (
        "name the pin that refuses it, so a reader can check the claim instead of trusting the "
        f"note: {line}"
    )


def test_the_gate_reds_through_cmd_check_and_not_only_through_the_helper(
    checker, tmp_path, monkeypatch
):
    """The acceptance says the GATE exits non-zero — so the arm is driven through `cmd_check`.

    A scratch repo supplies the base ref (a real git tree with a real committed baseline),
    and the assertion is the waiver arm because it is the one shape that needs no archive
    re-grade: `removal_records()` re-reads every frozen file against THIS checkout, which a
    scratch tree cannot satisfy, and stubbing it would make the proof prove nothing.
    """
    sm = checker  # `checker` is the module with `build_doc` pinned to the real derivation
    with MANIFEST.open() as fh:
        doc = yaml.safe_load(fh)

    repo = tmp_path / "scratch"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "surface-manifest.yml").write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110), encoding="utf-8"
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "baseline")

    # The scratch repo must also be able to PROVE the record's `cut_at_commit`: property 14
    # runs BEFORE the shrink arm and refuses a tree whose provenance names no commit in THIS
    # clone (`git said: Not a valid object name`), so without this the test measures the
    # provenance arm and never reaches the waiver. Citing the scratch repo's own first commit
    # — on its default branch by construction — isolates the arm under test.
    doc["cut_at_commit"] = _git(repo, "rev-parse", "HEAD")
    (repo / "config" / "surface-manifest.yml").write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110), encoding="utf-8"
    )
    _git(repo, "commit", "-qam", "record provenance on the default branch")

    monkeypatch.setattr(sm, "ROOT", repo)
    rc, out = _check(
        sm, doc, tmp_path, base_ref="HEAD", allow_surface_shrink=["tool:tortoise_never_existed"]
    )

    assert rc == 1, f"the gate must exit non-zero on a false record, not print and pass: {out}"
    assert "waives nothing" in out and "tortoise_never_existed" in out, out


def test_the_base_document_is_read_from_the_BASE_commit(checker, tmp_path, monkeypatch):
    """P3-3 of the round-14 review: the base-document read could become a permanent no-op.

    Measured on the pre-fix tree: replacing `base_doc = _manifest_at(root, sha)` with
    `base_doc = doc` left every test green (a 22-row shrink subset plus the `cmd_check` rows).
    The `graded=False` note rounds 12-13 added is the reachable end of that plumbing: a base
    commit that carries NO baseline must SAY so rather than read as one that graded an empty
    shrink — and it returns before `removal_report`, which is what keeps this test a real drive
    of `cmd_check` (a scratch root cannot satisfy the archive re-grade that `removal_report`
    performs against THIS checkout).

    Mutation: `base_doc = doc` -> the note never appears (RED here).
    Mutation: `_manifest_at` returning `{}` instead of `None` -> the note never appears (RED).
    """
    sm = checker
    with MANIFEST.open() as fh:
        now = yaml.safe_load(fh)

    repo = tmp_path / "scratch-no-baseline"
    (repo / "config").mkdir(parents=True)
    # A base commit that predates the baseline: `config/surface-manifest.yml` does not exist.
    (repo / "README.md").write_text("a tree before the baseline\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "before the baseline")
    early_sha = _git(repo, "rev-parse", "HEAD")

    # The tree under test does carry a baseline; provenance names a commit in THIS clone so
    # property 14 cannot answer first (the same isolation the rows above document).
    now = copy.deepcopy(now)
    now["cut_at_commit"] = early_sha
    (repo / "config" / "surface-manifest.yml").write_text(
        yaml.safe_dump(now, sort_keys=False, allow_unicode=True, width=110), encoding="utf-8"
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "the tree under test")

    monkeypatch.setattr(sm, "ROOT", repo)
    rc, out = _check(sm, now, tmp_path, base_ref=early_sha)

    assert rc == 0, out
    assert "no shrink to grade" in out, (
        "the base commit carries no baseline, so the arm must SAY it graded nothing instead of "
        f"reading as an empty shrink (the `graded=False` note): {out}"
    )


def test_the_call_site_passes_the_CHECK_flag_to_removal_report(checker, tmp_path, monkeypatch):
    """P3-4 of the round-14 review: the `flag=` VALUE at this call site was unpinned.

    Measured on the pre-fix tree: mutating `flag="--allow-surface-shrink"` back to `cut`'s
    `--allow-removal` left the three `cmd_check`-level shrink rows green — the only row that
    pins the spelling passes `flag=` ITSELF, so it pins `removal_report`, not this caller. A
    refusal that prescribes a flag the operator's subcommand rejects is the defect commit
    `c4616b0929` fixed one artifact over.

    The base document is fabricated here rather than committed (a scratch root cannot satisfy
    the archive re-grade `removal_report` performs against THIS checkout), so the assertion is
    on the KWARGS THIS CALL SITE PASSES — which is exactly the wiring that was unpinned.
    Mutation: `flag="--allow-removal"` -> the captured value differs (RED here).
    Mutation: `committed_rename_record=False` -> RED here, and in the rename row above.

    ⛔ THE BASE REF MUST BE ONE THE CI CHECKOUT CREATES. `origin/main` is not: on a
    `pull_request` event `actions/checkout@v4` fetches only `refs/pull/<N>/merge`, so no
    remote-tracking base ref exists and `archive_surface.resolve_base` refuses — which red'd
    the REQUIRED aggregate (`python-ci-gate` needs `test-slow`) for a tree it had nothing to
    say about, in `test-slow (a)` on PR #14158 (run 44917018723). `HEAD` always resolves; it
    carries no grading semantics here because the base DOCUMENT is the fabricated one above
    and `_manifest_at` is stubbed, so this ref only has to EXIST for the merge-base call.
    """
    sm = checker
    with MANIFEST.open() as fh:
        doc = yaml.safe_load(fh)
    base = copy.deepcopy(doc)
    base["rows"] = [*base["rows"], dict(doc["rows"][0], name="tortoise_base_only_ghost")]

    seen: list[dict] = []

    def _record(*args, **kwargs):
        seen.append(kwargs)
        return [], {}

    monkeypatch.setattr(sm, "removal_report", _record)
    monkeypatch.setattr(
        sm,
        "_manifest_at",
        lambda root, sha, rel="config/surface-manifest.yml": copy.deepcopy(base),
    )

    rc, out = _check(sm, doc, tmp_path, base_ref="HEAD")

    assert rc == 0, out
    assert seen, "the shrink arm never reached removal_report, so this pin proves nothing"
    assert seen[0].get("flag") == "--allow-surface-shrink", (
        "the refusal this subcommand prints must name the flag IT accepts; `--allow-removal` "
        f"belongs to `cut` and `check` rejects it: {seen[0]}"
    )
    assert seen[0].get("committed_rename_record") is True, (
        "the enforcing path must read the committed rename record — it has no override to pass, "
        f"and a rename is the shape that needs no freeze: {seen[0]}"
    )


def test_the_shrink_arm_is_off_unless_a_base_ref_is_given(checker, tmp_path, monkeypatch):
    """`check` keeps its documented meaning: a depth-1 `test` job cannot resolve a merge base."""
    sm = checker
    with MANIFEST.open() as fh:
        doc = yaml.safe_load(fh)

    called = []
    monkeypatch.setattr(sm, "shrink_report", lambda *a, **k: called.append(1) or ([], "x", False))

    rc, out = _check(sm, doc, tmp_path)

    assert rc == 0, out
    assert called == [], "the shrink arm ran without --base-ref"
    assert "shrink checked against" not in out, (
        "the arm did not run, so the green line must not claim it compared anything: a pass "
        f"that names a base it never read is the false green this arm exists to prevent: {out}"
    )


def test_a_BLANK_or_whitespace_shrink_reason_is_not_a_reason(monkeypatch):
    """P3-1 of the round-14 review: the pairing guard compared RAW truthiness.

    Measured before the fix: `check --allow-surface-shrink-reason ""` (no waiver) exited **0**
    silently, and a whitespace reason satisfied the pairing test beside a real waiver — so an
    unexplained removal could be waived by pressing space. `cmd_cut` has normalised its own
    reason with `.strip()` all along; this `check` guard did not.
    Mutation: drop the `.strip()`/`reason_given` normalisation -> the first case exits 0 again.
    """
    monkeypatch.delenv("TORTOISE_API_KEY", raising=False)  # a hosted key refuses the import

    blank = _run("tools/surface_manifest.py", "check", "--allow-surface-shrink-reason", "")
    assert blank.returncode == 2, blank.stdout + blank.stderr
    assert "go together" in (blank.stdout + blank.stderr), (
        "a reason flag with no waiver names an override that did not happen — including when "
        f"the value is empty: {blank.stdout}{blank.stderr}"
    )

    spaces = _run(
        "tools/surface_manifest.py",
        "check",
        "--base-ref",
        "HEAD",
        "--allow-surface-shrink",
        "tool:x",
        "--allow-surface-shrink-reason",
        "   ",
    )
    assert spaces.returncode == 2, spaces.stdout + spaces.stderr
    assert "go together" in (spaces.stdout + spaces.stderr), (
        "refused for the wrong reason: the PAIRING guard is what must answer here, not the "
        f"needs--base-ref guard: {spaces.stdout}{spaces.stderr}"
    )

    # Positive control: a REAL reason beside a REAL waiver passes the pairing guard and is
    # answered by the base-ref arm instead — so the rows above are not green merely because
    # every invocation of this tool exits 2.
    real = _run(
        "tools/surface_manifest.py",
        "check",
        "--base-ref",
        "no-such-ref-14039",
        "--allow-surface-shrink",
        "tool:x",
        "--allow-surface-shrink-reason",
        "deliberate: measured",
    )
    assert real.returncode == 2, real.stdout + real.stderr
    assert "go together" not in (real.stdout + real.stderr), (
        "a stated reason must pass the pairing guard and fail on the base ref instead: "
        f"{real.stdout}{real.stderr}"
    )


def test_a_shrink_waiver_needs_a_reason_and_a_base_ref():
    """Same pairing `archive_surface.py check` refuses, for the same two reasons.

    ⛔ The first two cases pass NO `--base-ref`, so the adjacent `--allow-surface-shrink needs
    --base-ref` guard catches them too and the PAIRING guard could be deleted with this row still
    green (measured by the round-12 mutation pass). The last two cases pass a resolvable base ref,
    so the base-ref guard is satisfied and the pairing guard is the only thing left that can
    refuse — which is what makes the pairing itself load-bearing here.
    """
    assert _run(
        "tools/surface_manifest.py", "check", "--allow-surface-shrink", "tool:x"
    ).returncode == 2
    assert _run(
        "tools/surface_manifest.py",
        "check",
        "--allow-surface-shrink",
        "tool:x",
        "--allow-surface-shrink-reason",
        "why not",
    ).returncode == 2
    # A base ref IS given, so only the pairing guard can refuse: a waiver with no stated reason.
    missing_reason = _run(
        "tools/surface_manifest.py",
        "check",
        "--base-ref",
        "HEAD",
        "--allow-surface-shrink",
        "tool:x",
    )
    assert missing_reason.returncode == 2, missing_reason.stdout + missing_reason.stderr
    assert "go together" in (missing_reason.stdout + missing_reason.stderr), (
        "refused for the wrong reason: the PAIRING guard is what must answer here, not the "
        "needs--base-ref guard"
    )
    # ... and the mirror: a reason with no symbol waives nothing.
    missing_symbol = _run(
        "tools/surface_manifest.py",
        "check",
        "--base-ref",
        "HEAD",
        "--allow-surface-shrink-reason",
        "why not",
    )
    assert missing_symbol.returncode == 2, missing_symbol.stdout + missing_symbol.stderr
    assert "go together" in (missing_symbol.stdout + missing_symbol.stderr)


def test_the_ci_job_runs_the_shrink_arm_on_a_base_ref() -> None:
    """Wiring: an arm no job invokes is a no-op gate (the measured #9075/#11057 shape)."""
    workflow = (ROOT / ".github" / "workflows" / "python-ci.yml").read_text(encoding="utf-8")
    needle = "tools/surface_manifest.py check --base-ref"
    assert needle in workflow, (
        "no workflow runs the surface shrink arm; deleting the flag from the step must red "
        "here, not read as a cleanup"
    )
    index = workflow.index(needle)
    job = workflow.rfind("\n  surface-guard:", 0, index)
    assert job != -1, "the shrink arm needs the job whose clone has real history"
    assert "fetch-depth: 0" in workflow[job:index], (
        "the job running the shrink arm must check out full history, or the merge base is "
        "absent by construction and the gate cannot answer"
    )


def test_a_waiver_for_a_row_that_never_LEFT_is_reported(monkeypatch):
    """Round 3 F1 (fail-open): the waiver arm only reported two of the three shapes.

    A waiver naming a symbol the BASE carries and this tree still carries matched neither
    branch, so `check --base-ref` exited 0 with `--allow-surface-shrink tool:<a live tool>
    --allow-surface-shrink-reason ...` on a tree where nothing shrank — the exact "reads as a
    departure somebody checked" state the docstring calls worse than no record.
    """
    sm = _load_manifest_tool()
    with MANIFEST.open() as fh:
        doc = yaml.safe_load(fh)
    live = doc["rows"][0]
    symbol = str(live.get("name") or live.get("tool") or live.get("key") or "")
    assert symbol, live

    problems = sm.shrink_problems(doc, doc, allowed=[f"tool:{symbol}"])

    assert any("waives nothing" in p and symbol in p for p in problems), (
        f"nothing left the surface, so `tool:{symbol}` waives nothing: {problems}"
    )
    assert any("still carries it" in p for p in problems), (
        f"the stated reason must not claim the base never carried it: {problems}"
    )


def test_a_waiver_on_the_wrong_surface_is_still_reported(monkeypatch):
    """Non-vacuity for the consumption check: the class-mismatch shape must not be lost.

    ⛔ The CLASS is pinned too (review P3 of PR #14039). `waives nothing` alone is shared with
    the `else` fallback, so deleting the `cls is not None and (symbol, cls) not in prior`
    branch left this row GREEN over a report that had stopped naming the surface at all.
    Measured on the pre-fix tree: delete that branch -> this test still passes.

    The row is picked as a TOOL row rather than `rows[0]`: the claim under test is `this symbol
    is live on the 'tool' surface`, and `rows[0]` only happens to be one today — a re-cut that
    reordered the baseline would turn the new assertion into a false red on a required job.
    """
    sm = _load_manifest_tool()
    with MANIFEST.open() as fh:
        doc = yaml.safe_load(fh)
    live = next(row for row in doc["rows"] if not row.get("method"))
    symbol = str(live.get("name") or live.get("tool") or live.get("key") or "")
    assert symbol, live

    problems = sm.shrink_problems(doc, doc, allowed=[f"sdk:{symbol}"])

    assert any("waives nothing" in p for p in problems), problems
    assert any("on the 'sdk' surface" in p for p in problems), (
        f"`{symbol}` is live on the 'tool' surface, so the waiver is on the wrong surface "
        f"and the report must name the surface it is on: {problems}"
    )


@pytest.mark.timeout(_LONG_GRADE_TIMEOUT)
def test_a_recorded_SDK_rename_is_green_on_the_shrink_arm():
    """Review F1 of PR #14039: a RENAME is the one shape that needs no freeze, and the
    enforcing path had no way to say so.

    `RETIRED_SDK_METHODS` is the rename record (`tortoise/sdk_retired.py:27-29`), every entry
    is pinned to the owner-approved `docs/product/beta-sdk-surface.md` by
    `tests/test_sdk_retirement.py`, and `removal_report`'s own docstring calls a rename "the
    one shape that needs no freeze". But the rename route required a WAIVER, and the CI step
    passes only `--base-ref` (deliberately), while `cut --allow-removal` is a LOCAL flag that
    `cmd_cut` persists nowhere — so an ordinary rename PR reddened the required job and the
    printed remedy said "FREEZE IT", the one thing the record says is not coming back.

    Non-vacuity: the symbol is taken from the REAL maps and required to be one that is NOT
    archived, which is the shape a rename PR lands (a frozen one is already accounted).
    """
    sm = _load_manifest_tool()
    records = sm.removal_records()
    archived = {symbol for _kind, symbol in records["archived"]}
    renames = sorted(set(records["sdk_renamed"]) - archived)
    assert renames, (
        "the fixture needs a rename that is NOT frozen — that is the shape a rename PR lands"
    )
    symbol = renames[0]

    base, now = _baseline_pair(extra_rows=(f"sdk:{symbol}",))

    assert sm.shrink_problems(base, now) == [], (
        f"{symbol} left the surface with its `RETIRED_SDK_METHODS` entry, which IS the record "
        "for a rename (owner-approved, no freeze needed and no waiver available in CI)"
    )


@pytest.mark.timeout(_LONG_GRADE_TIMEOUT)
def test_a_REMOVED_SDK_departure_still_needs_its_FREEZE_on_the_shrink_arm():
    """The other direction: the rename route must not blanket-accept the DEPARTURE map.

    `REMOVED_SDK_METHODS` names NO replacement, so it keeps no code and the freeze is still
    required — accepting it would strip a caller with a bare `AttributeError` and archive
    nothing (the round-18 defect of PR #12313, re-opened through the new route).
    """
    sm = _load_manifest_tool()
    records = sm.removal_records()
    archived = {symbol for _kind, symbol in records["archived"]}
    departures = sorted(set(records["sdk_retired"]) - set(records["sdk_renamed"]) - archived)
    assert departures, "the fixture needs a departure with no replacement and no freeze"
    symbol = departures[0]

    base, now = _baseline_pair(extra_rows=(f"sdk:{symbol}",))
    problems = sm.shrink_problems(base, now)

    assert any("FREEZE IT" in p and symbol in p for p in problems), problems
    assert any("REMOVED_SDK_METHODS" in p for p in problems), problems


def test_an_unrecorded_sdk_removal_is_still_red_on_the_shrink_arm():
    """Non-vacuity for the fix: a method in NEITHER map is unrecorded and must still red."""
    sm = _load_manifest_tool()
    symbol = "tortoise_sdk_ghost_method"

    base, now = _baseline_pair(extra_rows=(f"sdk:{symbol}",))
    problems = sm.shrink_problems(base, now)

    assert any("DROPPED with no record" in p and symbol in p for p in problems), problems


def test_the_shrink_arm_refusal_exits_2_like_the_archive_arm(checker, tmp_path, monkeypatch):
    """Review F3 of PR #14039: the workflow comment and `archive/README.md` both promise 2.

    `archive_surface.py` returns 2 for this same refusal and this tool's argparse pairings
    already do; returning 1 sent an operator debugging a refused step looking for a removal
    that does not exist. An invocation defect is not a finding about the tree.
    """
    sm = checker
    with MANIFEST.open() as fh:
        doc = yaml.safe_load(fh)

    repo = tmp_path / "scratch"
    (repo / "config").mkdir(parents=True)
    (repo / "config" / "surface-manifest.yml").write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110), encoding="utf-8"
    )
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "baseline")
    doc["cut_at_commit"] = _git(repo, "rev-parse", "HEAD")
    (repo / "config" / "surface-manifest.yml").write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True, width=110), encoding="utf-8"
    )
    _git(repo, "commit", "-qam", "record provenance on the default branch")
    monkeypatch.setattr(sm, "ROOT", repo)

    rc, out = _check(sm, doc, tmp_path, base_ref="refs/heads/does-not-exist")

    assert rc == 2, f"an unresolvable base ref is a REFUSAL, not a finding about the tree: {out}"
    assert "REFUSED" in out, out
    assert "merge base" in out, f"the refusal must be the BASE REF one, not another arm: {out}"


def test_the_green_line_echoes_the_waiver_reason(checker, tmp_path, monkeypatch):
    """Review N1 of PR #14039: a required-and-discarded reason is a decoration.

    The LINE is what is under test (the accounting itself has its own rows above), so the
    shrink arm's verdict is pinned green here rather than re-graded — which also keeps this
    row off `removal_records()`'s ~55 s archive re-grade.
    """
    sm = checker
    with MANIFEST.open() as fh:
        doc = yaml.safe_load(fh)
    # `(problems, compared, graded)` — the arm GRADED here, which is what makes the line say
    # "shrink checked against …" (see `property_count_note`).
    monkeypatch.setattr(
        sm, "shrink_report", lambda *a, **k: ([], "origin/main (merge base abc)", True)
    )

    rc, out = _check(
        sm,
        doc,
        tmp_path,
        base_ref="origin/main",
        allow_surface_shrink=["tool:tortoise_deliberate_drop"],
        allow_surface_shrink_reason="deliberate: measured no callers",
    )

    assert rc == 0, out
    assert "waived: tool:tortoise_deliberate_drop" in out, out
    assert "reason: deliberate: measured no callers" in out, out
    # ⛔ THE POSITIVE SIDE OF THE GREEN LINE (review note of PR #14039, "no red"): the only
    # row over this string asserted its ABSENCE (`test_the_shrink_arm_is_off_unless_a_base_ref
    # _is_given`, `assert "shrink checked against" not in out`), so deleting the suffix from
    # `cmd_check` kept every row green while a green shrink pass went back to reading
    # identically to a run where the arm silently did nothing. Assert what was COMPARED, and
    # assert the value the arm produced rather than the literal prefix.
    assert "shrink checked against origin/main (merge base abc)" in out, out



@pytest.mark.parametrize(
    ("provenance_answered", "shrink_graded", "word", "parts", "not_answered"),
    [
        (True, True, "fifteen", "one shrink", ""),
        (True, False, "fourteen", "", ""),
        (False, True, "fourteen", "one shrink", "provenance NOT VERIFIED"),
        (False, False, "thirteen", "", "provenance NOT VERIFIED"),
    ],
)
def test_the_green_line_count_is_the_one_the_run_actually_produced(
    provenance_answered, shrink_graded, word, parts, not_answered
):
    """Reviews F2 of PR #14039 (rounds 12-13): the count, and the two ways it can lie (#12327).

    The shrink arm is a fifteenth property, so a `check --base-ref` that said "fourteen"
    UNDER-stated what it graded. The first cut of that fix then OVER-stated it on two paths,
    which is the same defect class in the other direction — and the repo's rule is that a
    verification that did not happen must never read as one that passed:

    * the PROVENANCE arm returns no problem when the clone cannot answer (`_unprovable`, a
      `::notice::` in `cmd_check`) — a shallow checkout, or a ref behind the record;
    * the SHRINK arm has one path with nothing to compare: the base ref carries no baseline
      at all (`shrink_report`'s `graded=False`).

    So the four reachable CASES produce three totals, 13/14/15, and every property that produced no verdict is
    NAMED on the line rather than dropped. Pinned as a pure function: the totals stay cheap to
    assert, which is why the arithmetic lives in one testable seam instead of in `cmd_check`.

    DISCRIMINATION: deleting either `else` branch — counting a property that did not run —
    reds exactly the two False rows, and hard-coding "fourteen" reds the 13 and 15 rows.
    """
    sm = _load_manifest_tool()

    note, unanswered = sm.property_count_note(
        provenance_answered=provenance_answered, shrink_graded=shrink_graded
    )

    assert note.startswith(f"{word} properties hold ("), note
    if parts:
        assert parts in note, note
    # A property that was not answered is never ALSO claimed as one that holds — the
    # direction this test exists for, so it is asserted on every row, not only the False ones.
    assert ("one provenance" in note) is provenance_answered, note
    assert ("one shrink" in note) is shrink_graded, note
    assert not_answered in unanswered, unanswered


def test_the_shrink_refusal_PRINTS_the_route(checker, tmp_path, monkeypatch):
    """Round-17 review, P3: the one operator who triggers the pin got no step to take.

    `REMOVAL_WAYS` was printed by `cmd_cut` alone, and the CI path (`check --base-ref`) never
    runs `cut` on a splice — so `check` printed a bare `was DROPPED with no record` and stopped.
    The archive tool prints its route INSIDE every violation, and this file's own design note
    says a new class needs "a runnable route in `REMOVAL_WAYS`, or the operator gets a refusal
    they can act on". The route block is scoped to the shrink rows: the structural findings
    above it have their own remedies.

    Mutation: drop the `if _shrink_problems:` block in `cmd_check` -> RED (no route in `out`).
    """
    sm = checker
    with MANIFEST.open() as fh:
        doc = yaml.safe_load(fh)
    # ⛔ A REAL `RemovalProblem`, because the block is now gated on `.kind` (round-19 P3): a plain
    # string has no kind, and the row must exercise the class the filter keys on.
    problem = sm.RemovalProblem(
        "no-record", "tortoise_ghost (tool) was DROPPED with no record — it is gone from both"
    )
    monkeypatch.setattr(
        sm, "shrink_report", lambda *a, **k: ([problem], "origin/main (merge base abc)", True)
    )

    rc, out = _check(sm, doc, tmp_path, base_ref="origin/main")

    assert rc == 1, out
    assert problem in out, out
    assert "Account for the row(s) above reported as dropped by exactly one of:" in out, (
        f"the violation must carry its route, not only the finding: {out}"
    )
    assert "archive/MANIFEST.json" in out, f"the freeze route must be named: {out}"
    assert "RETIRED_SDK_METHODS" in out, f"the sdk map route must be named: {out}"


def test_the_ROUTE_BLOCK_is_absent_when_nothing_was_DROPPED(checker, tmp_path, monkeypatch):
    """Round-18 review, P3: the block keyed on the shrink ARM, not on a DROPPED row.

    `_shrink_problems` also carries the tail's `--allow-surface-shrink … waives nothing` rows,
    which are not dropped rows: measured, a stale waiver printed "Account for the row(s) above
    reported as dropped by exactly one of:" followed by three archive/map routes, none of which
    can clear a waiver whose remedy is to drop the flag — sending the operator to write an entry
    for a row that never left.

    Mutation: `if _needs_a_record:` -> `if _shrink_problems:` -> RED (the header appears).
    """
    sm = checker
    with MANIFEST.open() as fh:
        doc = yaml.safe_load(fh)
    problem = (
        "`--allow-surface-shrink tortoise_ghost` waives nothing: the base ref's baseline still "
        "carries it"
    )
    monkeypatch.setattr(
        sm, "shrink_report", lambda *a, **k: ([problem], "origin/main (merge base abc)", True)
    )

    rc, out = _check(sm, doc, tmp_path, base_ref="origin/main")

    assert rc == 1, out
    assert problem in out, out
    assert "reported as dropped by exactly one of" not in out, (
        "a stale waiver is not a dropped row: its remedy is to drop the flag, and no archive "
        f"route can clear it: {out}"
    )


def test_the_route_block_covers_EVERY_no_record_KIND(checker, tmp_path, monkeypatch):
    """Round-19 review, P3: filtering by message TEXT missed two `no-record` rows.

    `shrink_problems` used to `str()` its problems, throwing away `RemovalProblem.kind`, so `check`
    re-derived the class from substrings that only cover two of the messages `removal_report`
    produces. Measured: the rows `… has no departure record: --allow-surface-shrink states the
    rename …` and `… is in REMOVED_SDK_METHODS … but its code is NOT archived` printed no route at
    all, while `cut` (which filters by KIND) printed one for both.

    Mutation: filter by the two substrings instead of `.kind` -> RED here.
    """
    sm = checker
    with MANIFEST.open() as fh:
        doc = yaml.safe_load(fh)
    problem = sm.RemovalProblem(
        "no-record",
        "tortoise_ghost (tool) has no departure record: `--allow-surface-shrink` states the "
        "rename on the command line and nowhere a reader can find it",
    )
    monkeypatch.setattr(
        sm, "shrink_report", lambda *a, **k: ([problem], "origin/main (merge base abc)", True)
    )

    rc, out = _check(sm, doc, tmp_path, base_ref="origin/main")

    assert rc == 1, out
    assert "has no departure record" in out, out
    assert "reported as dropped by exactly one of" in out, (
        f"a `no-record` row needs the freeze route whatever its wording: {out}"
    )


def test_NEITHER_copy_of_the_stated_reason_predicate_takes_a_BLANK_rendering() -> None:
    """P3 (round-20): the surface copy of the waiver-reason test lacked the blank-rendering set.

    `_stated_reason` and `archive_surface._is_a_stated_reason` are two copies of ONE rule, and the
    archive copy learned (round-19) that the Hangul fillers and `U+2800` pass every
    `unicodedata` category test while rendering as nothing. The surface copy was left behind, so
    `--allow-archive-shrink-reason $'\\u3164'` was refused by `check --base-ref` and accepted here —
    the two-definitions-of-one-rule shape this file keeps removing, and a waiver minted with no
    stated reason.

    Mutation: drop `_BLANK_RENDERING` from either copy -> RED here.
    """
    from tools import archive_surface as arch
    from tools import surface_manifest as sm

    for blank in ("\u200b", "\u200e", "\ufeff", "\u3164", "\uffa0", "\u115f", "\u2800"):
        assert not sm._stated_reason(blank), f"{blank!r} must not be a stated reason"
        assert not arch._is_a_stated_reason(blank), f"{blank!r} must not be a stated reason"
    assert sm._stated_reason("superseded by the v2 client")
    assert arch._is_a_stated_reason("superseded by the v2 client")
