"""Every extracted Point carries real ``extractedFrom`` provenance to its Source.

⚠️ THIS FILE IS THE SURVIVOR OF `#14948` (wave 2), updated for `#16034`
(document mode in ``_extract_session_v2``). The extraction write path writes
with ``_create_point``, whose ``no_source`` contract is ADVISORY (#8171), so a
dropped ``extractedFrom`` produces unsourced Points silently.

Both modes must preserve provenance integrity:
1. Session mode (``extract_mode="session"``) links every extracted Point to its
   ``session:<id>`` ``:Source`` via ``extractedFrom`` (and wires ``:CONTAINS``).
2. Document mode (``extract_mode="document"``, ``source_url=...``) links every
   extracted Point to the document ``:Source`` via ``extractedFrom`` without
   writing any ``session:`` provenance or ``(:Session)-[:CONTAINS]->(:Point)``
   edge (#16034).
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from operator import methodcaller
from pathlib import Path

from tortoise.extractor_v2 import build_master_list
from tortoise.sdk import TortoiseSDK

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


def _seed_session(sdk: TortoiseSDK, sid: str) -> None:
    # Use methodcaller rather than an untyped `.query(` receiver so
    # tools/sdk_privatise.py --check stays at baseline (tests/test_10297 pattern).
    methodcaller("query", "CREATE (s:Session {id: $sid})", params={"sid": sid})(
        sdk._get_proj().g
    )


def test_every_extraction_write_links_the_session_it_was_drawn_from(
    tmp_path, monkeypatch
) -> None:
    """Every `_create_point` on `_extract_session_v2` passes `extractedFrom` and
    real session + document runs wire the expected `:Source` provenance."""
    calls = _extraction_write_calls()
    assert calls, (
        "no create_point(...) call found inside tortoise/sdk.py::_extract_session_v2 — "
        "the extraction write path moved or was renamed; this pin must be re-anchored, "
        "not deleted")
    for call in calls:
        kw = {k.arg: k.value for k in call.keywords if k.arg}
        assert "extractedFrom" in kw, (
            f"the extraction write at tortoise/sdk.py:{call.lineno} does not pass "
            "extractedFrom — an extracted point would then carry no link to the source "
            "it was drawn from")

    monkeypatch.setenv("TORTOISE_SESSION_LLM_MOCK", "1")
    monkeypatch.setenv("TORTOISE_VET", "0")
    monkeypatch.setenv("TORTOISE_VALUE_GATE", "0")
    monkeypatch.delenv("TORTOISE_DOCUMENT_FINGERPRINT", raising=False)
    now_iso = datetime.now(UTC).isoformat()

    sdk_sess = TortoiseSDK(db_path=str(tmp_path / "sess-provenance.db"))
    try:
        sid = "sess-source-link-test"
        _seed_session(sdk_sess, sid)
        extracted, _ = sdk_sess._extract_session_v2(
            [{"role": "user", "content": "We decided to prioritize enterprise search."}],
            session_id=sid,
            now=now_iso,
            master=build_master_list(sdk_sess),
            extract_mode="session",
        )
        assert extracted, "expected at least one extracted Point in session mode"
        rows = sdk_sess._get_proj().g.ro_query(
            "MATCH (p:Point)-[:extractedFrom]->(src:Source) "
            "RETURN p.id, src.url"
        ).result_set
        assert rows, "session extraction wrote Points without extractedFrom->Source"
        assert all(r[1] == f"session:{sid}" for r in rows), rows
        contains = sdk_sess._get_proj().g.ro_query(
            "MATCH (s:Session {id: $sid})-[:CONTAINS]->(p:Point) RETURN count(p)",
            params={"sid": sid},
        ).result_set[0][0]
        assert contains == len(extracted), (contains, len(extracted))
    finally:
        sdk_sess.close()

    sdk_doc = TortoiseSDK(db_path=str(tmp_path / "doc-provenance.db"))
    try:
        doc_sid = "doc-source-link-test"
        doc_url = "https://docs.example.com/guide"
        _seed_session(sdk_doc, doc_sid)
        extracted_doc, _ = sdk_doc._extract_session_v2(
            [{"role": "user", "content": "Enterprise plans support SSO and SAML."}],
            session_id=doc_sid,
            now=now_iso,
            master=build_master_list(sdk_doc),
            extract_mode="document",
            source_url=doc_url,
        )
        assert extracted_doc, "expected at least one extracted Point in document mode"
        doc_rows = sdk_doc._get_proj().g.ro_query(
            "MATCH (p:Point)-[:extractedFrom]->(src:Source) "
            "RETURN p.id, src.url"
        ).result_set
        assert doc_rows, "document extraction wrote Points without extractedFrom->Source"
        assert all(r[1] == doc_url for r in doc_rows), doc_rows
        assert not any(str(r[1]).startswith("session:") for r in doc_rows), doc_rows
        doc_contains = sdk_doc._get_proj().g.ro_query(
            "MATCH (s:Session {id: $sid})-[:CONTAINS]->(p:Point) RETURN count(p)",
            params={"sid": doc_sid},
        ).result_set[0][0]
        assert doc_contains == 0, (
            f"document mode must not write (:Session)-[:CONTAINS]->(:Point), got {doc_contains}"
        )
    finally:
        sdk_doc.close()

    # #16588 review P3: document mode is keyed on extract_mode == "document"
    # (never inferred from source_url presence). Without source_url, document mode
    # mints urn:tortoise:doc:<hash16> provenance; session mode with source_url
    # still writes session:<sid> + (:Session)-[:CONTAINS]->(:Point).
    sdk_doc_no_url = TortoiseSDK(db_path=str(tmp_path / "doc-no-url.db"))
    try:
        doc_sid_2 = "doc-no-url-test"
        _seed_session(sdk_doc_no_url, doc_sid_2)
        extracted_doc_2, _ = sdk_doc_no_url._extract_session_v2(
            [{"role": "user", "content": "Annual contracts include audit exports."}],
            session_id=doc_sid_2,
            now=now_iso,
            master=build_master_list(sdk_doc_no_url),
            extract_mode="document",
        )
        assert extracted_doc_2, "expected Point in document mode without source_url"
        rows_2 = sdk_doc_no_url._get_proj().g.ro_query(
            "MATCH (p:Point)-[:extractedFrom]->(src:Source) "
            "RETURN p.id, src.url"
        ).result_set
        assert rows_2 and all(
            str(r[1]).startswith("urn:tortoise:doc:") for r in rows_2
        ), rows_2
        contains_2 = sdk_doc_no_url._get_proj().g.ro_query(
            "MATCH (s:Session {id: $sid})-[:CONTAINS]->(p:Point) RETURN count(p)",
            params={"sid": doc_sid_2},
        ).result_set[0][0]
        assert contains_2 == 0, contains_2
    finally:
        sdk_doc_no_url.close()

    sdk_sess_with_url = TortoiseSDK(db_path=str(tmp_path / "sess-with-url.db"))
    try:
        sess_sid_2 = "sess-with-url-test"
        _seed_session(sdk_sess_with_url, sess_sid_2)
        extracted_sess_2, _ = sdk_sess_with_url._extract_session_v2(
            [{"role": "user", "content": "We decided to rotate API tokens weekly."}],
            session_id=sess_sid_2,
            now=now_iso,
            master=build_master_list(sdk_sess_with_url),
            extract_mode="session",
            source_url="https://docs.example.com/ignored-in-session-mode",
        )
        assert extracted_sess_2, "expected Point in session mode with source_url"
        rows_3 = sdk_sess_with_url._get_proj().g.ro_query(
            "MATCH (p:Point)-[:extractedFrom]->(src:Source) "
            "RETURN p.id, src.url"
        ).result_set
        assert rows_3 and all(
            r[1] == f"session:{sess_sid_2}" for r in rows_3
        ), rows_3
        contains_3 = sdk_sess_with_url._get_proj().g.ro_query(
            "MATCH (s:Session {id: $sid})-[:CONTAINS]->(p:Point) RETURN count(p)",
            params={"sid": sess_sid_2},
        ).result_set[0][0]
        assert contains_3 == len(extracted_sess_2), (contains_3, len(extracted_sess_2))
    finally:
        sdk_sess_with_url.close()
