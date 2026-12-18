"""#16812 — free-text organization display names, opaque graph namespaces,
and sibling punctuation/control-character hygiene.

Coarse-grained behavioural coverage for the shared Python validator, the SDK
namespace decoupling, and the sibling punctuation fixes. The JS/TS runtime
surface is exercised by `website/apps/dashboard/src/orgNameFreeText.test.js`
and `tests/test_tenant_provision_server_only.mjs` over the same corpus.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from pydantic import ValidationError

_REPO = Path(__file__).resolve().parent.parent
_CORPUS = json.loads(
    (_REPO / "tests/fixtures/org_display_name_corpus.json").read_text(encoding="utf-8")
)


def test_corpus_accepts_and_rejects_free_text_display_names():
    from tortoise.display_names import org_display_name_error

    for name in _CORPUS["valid"]:
        assert org_display_name_error(name) is None, f"should accept {name!r}"
    for name in _CORPUS["invalid"]:
        assert org_display_name_error(name) is not None, f"should reject {name!r}"


def test_code_point_length_boundary_and_nfc_normalization():
    from tortoise.display_names import normalize_org_display_name, org_display_name_error

    # 64 Unicode code points pass (including non-BMP, e.g. emoji — one code point each)
    assert org_display_name_error("A" * 64) is None
    assert org_display_name_error("🚀" * 64) is None
    # 65 code points fail, even though UTF-16 code-unit length differs for emoji
    assert org_display_name_error("A" * 65) is not None
    assert org_display_name_error("🚀" * 65) is not None
    # outer whitespace is trimmed; internal whitespace kept
    assert org_display_name_error("  Ben O'Hara  ") is None
    assert normalize_org_display_name("  Ben O'Hara  ") == "Ben O'Hara"
    # NFC normalization: decomposed e-acute composes and counts as one code point
    composed = "É" + "A" * 63
    decomposed = "E\u0301" + "A" * 63
    assert normalize_org_display_name(decomposed) == composed
    assert org_display_name_error(composed) is None
    # controls are rejected even at the outer edges (line separators are not trim-safe)
    for edge in ("\u2028abc", "abc\u2029", "\x00abc", "abc\x7f",
                 "\u200babc", "abc\u200e", "\ufeffabc", "abc\ud800"):
        assert org_display_name_error(edge) is not None
        assert org_display_name_error("  " + edge + "  ") is not None
    # non-string JSON values are rejected, never stringified
    for bad in (["Acme"], {"a": 1}, 123):
        assert org_display_name_error(bad) is not None
        with pytest.raises(ValueError):
            normalize_org_display_name(bad)


def test_sdk_org_create_decouples_graph_name_from_display_name(tmp_path):
    """Display text never reaches a physical graph namespace / journal key;
    an idempotent replay returns the stored graph_name; legacy stored
    graph_names are left untouched."""
    from tortoise.config import _JOURNAL_KEY_RE
    from tortoise.sdk import TortoiseSDK

    db_path = str(tmp_path / "org-names.db")
    sdk = TortoiseSDK(db_path=db_path)
    result = sdk._org_create("Ben O'Hara", idempotency_key="ik-16812")
    assert result["name"] == "Ben O'Hara"
    assert result["graph_name"] == f"org_{result['id']}"
    assert re.match(r"^org_[a-zA-Z0-9-]+$", result["graph_name"])
    assert "O'Hara" not in result["graph_name"]
    assert _JOURNAL_KEY_RE.match(result["graph_name"])
    # a caller can open the namespace verbatim (the constructor validates it)
    TortoiseSDK(db_path=db_path, graph_name=result["graph_name"])

    # idempotent replay returns the same stored graph_name
    replay = sdk._org_create("Ben O'Hara", idempotency_key="ik-16812")
    assert replay["existing"] is True
    assert replay["graph_name"] == result["graph_name"]

    # punctuation + Unicode title is accepted (never a regex rejection)
    other = sdk._org_create("Ó hÁra & Co.")
    assert other["name"] == "Ó hÁra & Co."
    assert other["graph_name"] == f"org_{other['id']}"
    assert other["graph_name"] != result["graph_name"]

    # a legacy Team row's stored graph_name is returned untouched on replay
    reg = sdk._get_registry()
    reg.query(
        "CREATE (t:Team {id:'legacy-1', name:'Legacy O’Hara', "
        "graph_name:'org_legacy_old_style', idempotency_key:'ik-legacy'})"
    )
    legacy = sdk._org_create("Legacy O’Hara", idempotency_key="ik-legacy")
    assert legacy["graph_name"] == "org_legacy_old_style"

    # control characters remain rejected at the SDK boundary
    from tortoise.exceptions import ControlPlaneError

    with pytest.raises(ControlPlaneError):
        sdk._org_create("Bad\x00Name")


def test_spelling_equivalence_folds_typographic_apostrophes():
    from tortoise.entity_resolver import (
        _mutually_equivalent_spellings,
        _spelling_equivalence_key,
    )

    straight = _spelling_equivalence_key("Ben O'Hara")
    for curly in ("Ben O\u2019Hara", "Ben O\u2018Hara", "Ben O\u02bcHara"):
        assert _spelling_equivalence_key(curly) == straight

    def _ent(id_, name, folded, kind="core:person"):
        return {"id": id_, "name": name, "label": "Subject",
                "folded": folded, "kind": kind}

    a = _ent("e1", "Ben O'Hara", "ben o hara")
    b = _ent("e2", "Ben O\u2019Hara", "ben o hara")
    assert _mutually_equivalent_spellings(a, b) is True
    c = _ent("e3", "C++", "c", "core:other")
    d = _ent("e4", "C#", "c", "core:other")
    assert _mutually_equivalent_spellings(c, d) is False


def test_graph_and_key_display_name_hygiene():
    from tortoise.display_names import clean_graph_display_name
    from tortoise.hosted_api import GraphPatch, _clean_key_label

    # graph display names accept apostrophes/Unicode, reject controls, cap at 200
    assert clean_graph_display_name("  Ben O'Hara — Graph  ") == "Ben O'Hara — Graph"
    assert clean_graph_display_name("g" * 200) == "g" * 200
    for bad in ("a\x00b", "a\nb", "a\x7fb", "a\u2028b", "g" * 201):
        with pytest.raises(ValueError):
            clean_graph_display_name(bad)
    with pytest.raises(ValidationError):
        GraphPatch(name="bad\x00name")
    with pytest.raises(ValidationError):
        GraphPatch(name="g" * 201)

    # API-key labels: controls replaced/stripped, then clamped to 64 code points
    assert _clean_key_label("  my\x00key\nlabel  ") == "my key label"
    assert _clean_key_label("🚀" * 70) == "🚀" * 64
    assert _clean_key_label("\x00\x07") is None


def test_sdk_graph_display_names_follow_the_shared_rule(tmp_path):
    from tortoise.sdk import TortoiseSDK

    sdk = TortoiseSDK(db_path=str(tmp_path / "graph-names.db"))
    team = sdk._org_create("Acme")
    created = sdk.create_memory_graph(team["id"], "Ben O'Hara — Q4")
    assert created["name"] == "Ben O'Hara — Q4"
    for bad in ("bad\x00name", "line\nbreak", "g" * 201, ""):
        with pytest.raises(ValueError):
            sdk.create_memory_graph(team["id"], bad)
    with pytest.raises(ValueError):
        sdk.update_memory_graph(team["id"], created["graph_id"],
                                name="bad\x00name")
