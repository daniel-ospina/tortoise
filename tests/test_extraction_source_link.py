"""An extracted Point is always linked to the `session:` Source it was drawn from.

⚠️ THIS FILE IS THE SURVIVOR OF `#14948` (wave 2), not a new suite. It replaces
`tests/test_website_docs_consistency.py`'s `test_the_extraction_write_path_sources_every_
extracted_point`, which stated the invariant only as evidence for a sentence published
on `website/faq.html`. The SENTENCE is prose (deleted with that suite); the INVARIANT
is provenance integrity and is kept, because losing it is silent: the extraction path
writes with `sdk.create_point`, whose `no_source` contract is ADVISORY (#8171), so
nothing refuses an unsourced extracted claim. What makes the FAQ's sentence true is
the write itself — `_extract_session_v2` passes `extractedFrom=f"session:{session_id}"`
and `create_point` wires that edge.

Measured at the `#9515` review: dropping the keyword left every website pin green while
the published claim went false and every extracted point lost its link to the capture
it came from.

The commit-path requirement (`Point.source_ref` is `Field(min_length=1)`, so an
extracted Point cannot validate without one) is already covered by
`tests/test_commit_schema.py` — that arm of the deleted suite was duplicate coverage
and did not survive.
"""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SDK = REPO_ROOT / "tortoise" / "sdk.py"


def _extraction_write_calls() -> list[ast.Call]:
    """Every `create_point(...)` call inside `SDK._extract_session_v2`.

    Parsed rather than grepped: the claim is about the DOOR the extraction path
    writes through, and a regex over the file would also match the advisory
    `sdk.create_point` mentioned in a neighbouring docstring.
    """
    tree = ast.parse(SDK.read_text(encoding="utf-8"))
    out: list[ast.Call] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_extract_session_v2":
            for sub in ast.walk(node):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr in ("create_point", "_create_point")
                ):
                    out.append(sub)
    return out


def test_every_extraction_write_links_the_session_it_was_drawn_from() -> None:
    """Each `create_point` on the extraction path passes a `session:` source.

    ⛔ The failure this prevents is silent, not loud: `create_point` answers an
    unsourced claim with an advisory and writes it anyway, so an extraction that
    drops `extractedFrom` produces Points that can never be traced back to their
    capture, and nothing reds.
    """
    calls = _extraction_write_calls()
    assert calls, (
        "no create_point(...) call found inside tortoise/sdk.py::_extract_session_v2 — "
        "the extraction write path moved or was renamed; this pin must be re-anchored, "
        "not deleted")
    for call in calls:
        kw = {k.arg: k.value for k in call.keywords if k.arg}
        assert "extractedFrom" in kw, (
            f"the extraction write at tortoise/sdk.py:{call.lineno} does not pass "
            "extractedFrom — an extracted point would then carry no link to the session "
            "it was drawn from")
        assert "session:" in ast.unparse(kw["extractedFrom"]), (
            f"the extraction write at tortoise/sdk.py:{call.lineno} no longer links the "
            "extracted point to a `session:` Source")
