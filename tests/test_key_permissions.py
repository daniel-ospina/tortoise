"""Pure tests for the #17316 asymmetric key permission engine."""
from __future__ import annotations

import pytest

from tortoise.key_permissions import (
    EffectiveKeyPolicy,
    can_read_graph,
    can_write_graph,
    child_within_issuer,
    filter_accessible_graphs,
    intersect_project_narrowing,
    normalize_credential_policy,
    normalize_read_scope_fields,
)


def test_legacy_full_owner_key_is_unrestricted():
    p = normalize_credential_policy({
        "key_id": "k1", "legacy_full_access": True, "scopes": [],
        "graph_id": None, "read_scope_mode": "legacy", "read_graph_ids": [],
    })
    assert p.write_mode == "all" and p.read_mode == "all"
    assert p.write_graph_id is None
    assert p.read_graph_ids == frozenset()
    assert p.is_legacy_full is True
    assert p.is_restricted is False
    assert can_read_graph(p, "g_abc") and can_write_graph(p, "g_abc")


def test_session_and_oauth_principals_are_unrestricted():
    for cred in (
        {"org_id": "o1", "auth_lane": "session", "membership_role": "owner"},
        {"org_id": "o1", "user_id": "u1", "client_id": "c1"},
    ):
        p = normalize_credential_policy(cred)
        assert p.write_mode == "all" and p.read_mode == "all"
        assert p.is_legacy_full is True
        assert p.is_restricted is False


def test_graph_bound_scoped_key_legacy_mode_reads_and_writes_primary_only():
    p = normalize_credential_policy({
        "key_id": "k1", "legacy_full_access": False,
        "scopes": ["graphs:read", "graphs:write"],
        "graph_id": "g_primary", "read_scope_mode": "legacy",
        "read_graph_ids": [],
    })
    assert p.write_mode == "single" and p.write_graph_id == "g_primary"
    assert p.read_mode == "selected"
    assert p.read_graph_ids == frozenset({"g_primary"})
    assert p.is_restricted is True and p.is_legacy_full is False
    assert can_write_graph(p, "g_primary")
    assert can_read_graph(p, "g_primary")
    assert not can_read_graph(p, "g_other")


def test_selected_exhausted_grant_is_zero_reads_never_all():
    p = normalize_credential_policy({
        "key_id": "k1", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": None,
        "read_scope_mode": "selected", "read_graph_ids": [],
    })
    assert p.write_mode == "none"
    assert p.read_mode == "none"
    assert p.read_graph_ids == frozenset()
    assert p.is_restricted is True
    assert not can_read_graph(p, "g_any")
    assert not can_write_graph(p, "g_any")


def test_selected_with_primary_keeps_primary_when_read_capable():
    p = normalize_credential_policy({
        "key_id": "k1", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": "g_primary",
        "read_scope_mode": "selected",
        "read_graph_ids": ["g_extra", "g_extra"],
    })
    assert p.write_mode == "none" and p.write_graph_id is None
    assert p.read_mode == "selected"
    assert p.read_graph_ids == frozenset({"g_primary", "g_extra"})
    assert p.is_restricted is True


def test_selected_write_key_reads_primary_and_extras():
    p = normalize_credential_policy({
        "key_id": "k1", "legacy_full_access": False,
        "scopes": ["graphs:write"], "graph_id": "g_primary",
        "read_scope_mode": "selected", "read_graph_ids": ["g_extra"],
    })
    assert p.write_mode == "single" and p.write_graph_id == "g_primary"
    assert p.read_mode == "selected"
    assert p.read_graph_ids == frozenset({"g_primary", "g_extra"})


def test_read_all_mode_keeps_write_binding():
    p = normalize_credential_policy({
        "key_id": "k1", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": "g_primary",
        "read_scope_mode": "all", "read_graph_ids": [],
    })
    assert p.write_mode == "none"
    assert p.read_mode == "all"
    assert can_read_graph(p, "g_any")
    assert not can_write_graph(p, "g_any")


def test_legacy_unbound_scoped_key_reads_and_writes_all():
    p = normalize_credential_policy({
        "key_id": "k1", "legacy_full_access": False,
        "scopes": ["graphs:read", "graphs:write"], "graph_id": None,
        "read_scope_mode": "legacy", "read_graph_ids": [],
    })
    assert p.write_mode == "all" and p.read_mode == "all"
    assert p.is_legacy_full is False
    assert p.is_restricted is True


@pytest.mark.parametrize("bad", [
    {"read_scope_mode": "bogus"},
    {"read_scope_mode": None},
    {"read_scope_mode": "selected", "read_graph_ids": "g_a"},
    {"read_scope_mode": "selected", "read_graph_ids": [1]},
    {"read_scope_mode": "selected", "read_graph_ids": [""]},
    {"read_scope_mode": "selected", "read_graph_ids": ["default"]},
    {"read_scope_mode": "legacy", "read_graph_ids": ["g_a"]},
    {"read_scope_mode": "all", "read_graph_ids": ["g_a"]},
    {"graph_id": "default"},
    {"legacy_full_access": "yes"},
])
def test_invalid_credential_policy_fields_raise_fail_closed(bad):
    with pytest.raises(ValueError):
        normalize_credential_policy({"legacy_full_access": False, **bad})


def test_normalize_read_scope_fields_dedupes_and_caps():
    mode, ids = normalize_read_scope_fields(
        "selected", ["g_b", "g_a", "g_b"])
    assert mode == "selected"
    assert ids == ["g_b", "g_a"]
    with pytest.raises(ValueError):
        normalize_read_scope_fields(
            "selected", [f"g_{i}" for i in range(51)])


def test_can_read_write_reject_sentinel_and_empty_ids():
    p = normalize_credential_policy({
        "key_id": "k1", "legacy_full_access": True, "scopes": [],
    })
    for bad_id in (None, "", "default", 123):
        assert not can_read_graph(p, bad_id)  # type: ignore[arg-type]
        assert not can_write_graph(p, bad_id)  # type: ignore[arg-type]


def test_filter_accessible_graphs_uses_stable_id_and_active_rows():
    p = normalize_credential_policy({
        "key_id": "k1", "legacy_full_access": False,
        "scopes": ["graphs:write"], "graph_id": "g_primary",
        "read_scope_mode": "selected", "read_graph_ids": ["g_extra"],
    })
    rows = [
        {"graph_id": "default", "stable_id": "g_primary", "status": "active"},
        {"graph_id": "default", "stable_id": "g_extra", "status": "active"},
        {"graph_id": "g_other", "status": "active"},
        {"graph_id": "g_primary", "status": "deleted"},
        {"graph_id": "default", "stable_id": "default", "status": "active"},
    ]
    readable = filter_accessible_graphs(p, rows)
    assert [r.get("stable_id") or r.get("graph_id") for r in readable] == [
        "g_primary", "g_extra"]
    writable = filter_accessible_graphs(p, rows, write=True)
    assert [r.get("stable_id") or r.get("graph_id") for r in writable] == [
        "g_primary"]


def test_intersect_project_narrowing_strictly_narrows():
    full = normalize_credential_policy({
        "key_id": "k1", "legacy_full_access": True, "scopes": [],
    })
    narrowed = intersect_project_narrowing(
        full, write_graph="g_w", write_graph_present=True,
        read_graphs=("g_r",), read_graphs_present=True)
    assert narrowed.write_mode == "single" and narrowed.write_graph_id == "g_w"
    assert narrowed.read_mode == "selected"
    assert narrowed.read_graph_ids == frozenset({"g_r"})
    assert narrowed.is_restricted is True and narrowed.is_legacy_full is False
    # Original credential is immutable.
    assert full.write_mode == "all" and full.read_mode == "all"

    no_write = intersect_project_narrowing(
        full, write_graph=None, write_graph_present=True)
    assert no_write.write_mode == "none"
    assert no_write.read_mode == "all"
    assert no_write.is_restricted is True
    assert no_write.is_legacy_full is False

    no_reads = intersect_project_narrowing(
        full, read_graphs=(), read_graphs_present=True)
    assert no_reads.read_mode == "none" and no_reads.read_graph_ids == frozenset()

    wildcard = intersect_project_narrowing(
        full, read_graphs="*", read_graphs_present=True)
    assert wildcard.read_mode == "all"

    bound = normalize_credential_policy({
        "key_id": "k1", "legacy_full_access": False,
        "scopes": ["graphs:read", "graphs:write"], "graph_id": "g_p",
        "read_scope_mode": "selected", "read_graph_ids": ["g_a", "g_b"],
    })
    wrong_write = intersect_project_narrowing(
        bound, write_graph="g_other", write_graph_present=True)
    assert wrong_write.write_mode == "none"
    read_subset = intersect_project_narrowing(
        bound, read_graphs=("g_b", "g_c"), read_graphs_present=True)
    assert read_subset.read_mode == "selected"
    assert read_subset.read_graph_ids == frozenset({"g_b"})
    disjoint_read = intersect_project_narrowing(
        bound, read_graphs=("g_c",), read_graphs_present=True)
    assert disjoint_read.read_mode == "none"
    default_mapped = intersect_project_narrowing(
        bound, read_graphs=("default",), read_graphs_present=True,
        resolve_id={"default": "g_a"}.get)
    assert default_mapped.read_mode == "selected"
    assert default_mapped.read_graph_ids == frozenset({"g_a"})


def test_child_within_issuer_enforces_both_subsets():
    full = normalize_credential_policy({
        "key_id": "issuer", "legacy_full_access": True, "scopes": []})
    bound = normalize_credential_policy({
        "key_id": "child", "legacy_full_access": False,
        "scopes": ["graphs:read", "graphs:write"], "graph_id": "g_p",
        "read_scope_mode": "selected", "read_graph_ids": ["g_e"]})
    read_only = normalize_credential_policy({
        "key_id": "child2", "legacy_full_access": False,
        "scopes": ["graphs:read"], "graph_id": "g_p",
        "read_scope_mode": "selected", "read_graph_ids": []})
    assert child_within_issuer(full, bound)
    assert not child_within_issuer(bound, full)
    assert child_within_issuer(bound, read_only)
    assert not child_within_issuer(read_only, bound)

    wide_read = EffectiveKeyPolicy(
        write_mode="single", write_graph_id="g_p",
        read_mode="selected", read_graph_ids=frozenset({"g_p", "g_x"}),
        is_legacy_full=False, is_restricted=True)
    narrow_read = EffectiveKeyPolicy(
        write_mode="single", write_graph_id="g_p",
        read_mode="selected", read_graph_ids=frozenset({"g_p"}),
        is_legacy_full=False, is_restricted=True)
    assert child_within_issuer(wide_read, narrow_read)
    assert not child_within_issuer(narrow_read, wide_read)

    # Agent Delete ceiling is independent of Write and must bind child keys:
    # a child with write-all mirrors delete-all, so it cannot be minted under
    # an issuer whose explicit Delete capability is narrower/off.
    issuer_no_delete = normalize_credential_policy({
        "key_id": "issuer", "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": False, "agent_scoped": True,
        "agent_capabilities": ["read", "write"],
        "agent_graph_scope": {"mode": "all"},
    })
    issuer_delete_all = normalize_credential_policy({
        "key_id": "issuer2", "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": False, "agent_scoped": True,
        "agent_capabilities": ["read", "write", "delete"],
        "agent_graph_scope": {"mode": "all"},
    })
    issuer_delete_one = normalize_credential_policy({
        "key_id": "issuer3", "scopes": ["graphs:read", "graphs:write"],
        "legacy_full_access": False, "agent_scoped": True,
        "agent_capabilities": ["read", "write", "delete"],
        "agent_graph_scope": {"mode": "selected", "graphs": {"g_p": ["read", "write", "delete"]}},
    })
    child_write_all = normalize_credential_policy({
        "key_id": "child", "scopes": ["graphs:write"],
        "legacy_full_access": False, "delegation_depth": 0,
    })
    assert not child_within_issuer(issuer_no_delete, child_write_all)
    assert child_within_issuer(issuer_delete_all, child_write_all)
    assert not child_within_issuer(issuer_delete_one, child_write_all)
    child_bound_p = normalize_credential_policy({
        "key_id": "child", "scopes": ["graphs:write"],
        "legacy_full_access": False, "graph_id": "g_p", "delegation_depth": 0,
    })
    assert child_within_issuer(issuer_delete_one, child_bound_p)
