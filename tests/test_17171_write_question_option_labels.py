"""#17171 — `write_question` validates the whole option menu before writing.

Option labels are entity names, so a dict (or other non-string / blank entry)
cannot become a valid option. Refuse the whole menu with an actionable
``ValueError`` (and an MCP ``ERR_INVALID`` caller error) with zero graph writes.
"""
from __future__ import annotations

import pytest

import tortoise.mcp_server as mcp_server
from tortoise import mcp_auth


def _counts(sdk) -> tuple[int, int, int]:
    g = sdk._get_proj().g
    nodes = g.ro_query("MATCH (n) RETURN count(n)").result_set[0][0]
    edges = g.ro_query("MATCH ()-[r]->() RETURN count(r)").result_set[0][0]
    decisions = g.ro_query(
        "MATCH (e:Event {eventKind: 'decision'}) RETURN count(e)"
    ).result_set[0][0]
    return int(nodes), int(edges), int(decisions)


@pytest.mark.parametrize(
    "options, bad_index",
    [
        ([{"label": "0", "text": "first"}, {"label": "1", "text": "second"}], 0),
        (
            [
                {"label": "0", "text": "first"},
                {"label": "1", "text": "second"},
                {"label": "2", "text": "third"},
            ],
            0,
        ),
        (["A", {"label": "1", "text": "bad"}], 1),
        (["A", "B", {"label": "2", "text": "bad"}], 2),
        (["A", "", "C"], 1),
        (["A", "   "], 1),
        (["A", 42], 1),
    ],
)
def test_sdk_refuses_malformed_option_labels_before_any_write(
    sdk_factory, options, bad_index
):
    sdk = sdk_factory()
    try:
        before = _counts(sdk)
        with pytest.raises(ValueError) as excinfo:
            sdk._write_question(options, [], choice=0)
        msg = str(excinfo.value)
        assert f"options[{bad_index}]" in msg
        assert "non-empty string" in msg
        assert '["JSON", "YAML"]' in msg
        assert _counts(sdk) == before, (
            "a malformed option menu wrote nodes/edges before being refused"
        )
    finally:
        sdk.close()


def test_sdk_refuses_malformed_labels_when_option_entities_are_given(sdk_factory):
    sdk = sdk_factory()
    try:
        ids = [
            sdk.create_entity("object", f"Existing {i}", objectKind="WorkItem")[
                "node"
            ]["id"]
            for i in (0, 1)
        ]
        before = _counts(sdk)
        with pytest.raises(ValueError, match=r"options\[1\].*non-empty string"):
            sdk._write_question(
                ["Valid label", {"label": "1", "text": "bad"}],
                [],
                choice=0,
                option_entities=ids,
            )
        assert _counts(sdk) == before
    finally:
        sdk.close()


def test_sdk_valid_string_options_pass_unchanged(sdk_factory):
    sdk = sdk_factory()
    try:
        out = sdk._write_question(["JSON", "YAML"], ["JSON is simpler"], choice=0)
        assert len(out["option_ids"]) == 2
        names = {
            row[0]
            for row in sdk._get_proj().g.ro_query(
                "MATCH (o:Object) WHERE o.id IN $ids RETURN o.name",
                params={"ids": out["option_ids"]},
            ).result_set
        }
        assert names == {"JSON", "YAML"}
        assert out["outcome"] == out["option_ids"][0]
    finally:
        sdk.close()


def test_mcp_write_question_returns_invalid_caller_error_not_retryable_fault(
    sdk_factory, monkeypatch
):
    sdk = sdk_factory()
    transport = mcp_auth._transport_mode.set("http")
    org = mcp_auth._current_org_id.set("team-17171-hosted")
    try:
        monkeypatch.setattr(mcp_server, "_get_org_sdk", lambda: sdk)
        monkeypatch.setattr(mcp_server, "_enforce_quota", lambda *a, **k: None)
        before = _counts(sdk)
        out = mcp_server.tortoise_write_question(
            options=["Valid A", "Valid B", {"label": "2", "text": "bad"}],
            evidence=[],
            choice=0,
        )
        assert isinstance(out, dict), out
        assert out.get("code") == mcp_server.ERR_INVALID, out
        assert "options[2]" in out.get("error", "")
        assert "non-empty string" in out.get("error", "")
        assert "error_ref" not in out, out
        assert "Retry it" not in out.get("error", ""), out
        assert _counts(sdk) == before
    finally:
        mcp_auth._transport_mode.reset(transport)
        mcp_auth._current_org_id.reset(org)
        sdk.close()
