"""Cross-tenant scoping for the connector CRUD surface (#2642 re-review P1).

Every connector helper runs on the service-role key, which BYPASSES RLS — so
the ``org_id`` predicate the seam builds is the ONLY tenancy boundary. These
tests pin that boundary at both levels:

* **helper level** (``FakeControlPlane``; no HTTP — runs in every lane): the
  built filter list carries the org predicate, and a foreign org's connector is
  invisible / immutable / undeletable; no returned row carries
  ``credential_enc``.
* **endpoint level** (``TestClient`` + dependency override + fake control
  plane): org B receives **404** (not 200) for org A's connector id on
  GET / PATCH / DELETE, and no response ever carries ``credential_enc``.

The 404 (not 403) choice matches the neighbouring opaque-id endpoints in
``hosted_api.py`` — ``/v1/index/github/{job_id}`` and the invitation
endpoints raise ``404 "not found"`` for a cross-org id, so a foreign id is
indistinguishable from an absent one (no existence oracle).

**Discrimination:** each test names the unfixed form it goes red against.
Reverting the org predicate turns the ``*_is_org_scoped`` /
``foreign_org`` / endpoint tests red; reverting the public select allow-list
turns the ``credential_enc`` tests red.
"""
from __future__ import annotations

import os
import re
from pathlib import Path

os.environ.setdefault("TORTOISE_SECRET_PEPPER", "test-static-pepper")
os.environ.setdefault(
    "TORTOISE_ENCRYPTION_KEY", "I2n-E3K857hF9ENLgrOZ8YBPkEB4tu4jyrb1aJMUtnI=")

import pytest
from fastapi.testclient import TestClient

from tests._http_fixtures import patched_tortoise_sdk
from tests.fake_control_plane import FakeControlPlane
from tortoise import supabase_control as sc

ORG_A = "org-a-connector"
ORG_B = "org-b-connector"
CONN_A = "aaaaaaaa-0000-0000-0000-00000000000a"
CONN_B = "bbbbbbbb-0000-0000-0000-00000000000b"


def _rows() -> list[dict]:
    return [
        {"id": CONN_A, "org_id": ORG_A, "source_type": "github",
         "config": {"repo": "alpha"}, "sync_status": "idle",
         "credential_enc": "enc-blob-a",
         "created_at": "2026-01-01T00:00:00+00:00"},
        {"id": CONN_B, "org_id": ORG_B, "source_type": "github",
         "config": {"repo": "beta"}, "sync_status": "idle",
         "credential_enc": "enc-blob-b",
         "created_at": "2026-01-02T00:00:00+00:00"},
    ]


def _cp() -> FakeControlPlane:
    return FakeControlPlane(tables={"connectors": _rows()})


class _RecordingCP:
    """Wraps a FakeControlPlane and records each query's (table, kwargs).

    Used to assert the *built* predicate, not merely its observable effect —
    the reviewer's suggested proof that the org term is in the filter list.
    """

    def __init__(self, inner: FakeControlPlane) -> None:
        self.inner = inner
        self.calls: list[tuple[str, dict]] = []

    def query(self, table: str, **kwargs):
        self.calls.append((table, dict(kwargs)))
        return self.inner.query(table, **kwargs)

    def last(self) -> tuple[str, dict]:
        return self.calls[-1]


# ── Helper level — the predicate itself ─────────────────────────────────────

def test_connector_by_id_filters_on_org_and_id() -> None:
    """The built filter list carries BOTH the org term and the id term.

    REDs on: reverting ``filters=[("id", "eq", connector_id)]`` (id-only).
    """
    rec = _RecordingCP(_cp())
    sc.connector_by_id(rec, ORG_A, CONN_A)
    table, kw = rec.last()
    assert table == "connectors"
    assert ("org_id", "eq", ORG_A) in kw["filters"]
    assert ("id", "eq", CONN_A) in kw["filters"]


def test_connector_update_filters_on_org_and_id() -> None:
    """REDs on: reverting the UPDATE helper to an id-only filter."""
    rec = _RecordingCP(_cp())
    sc.connector_update(rec, ORG_A, CONN_A, sync_status="syncing")
    _, kw = rec.last()
    assert ("org_id", "eq", ORG_A) in kw["filters"]
    assert ("id", "eq", CONN_A) in kw["filters"]


def test_connector_delete_filters_on_org_and_id() -> None:
    """Both the existence read AND the DELETE carry the org term.

    REDs on: reverting the DELETE helper to an id-only filter.
    """
    rec = _RecordingCP(_cp())
    sc.connector_delete(rec, ORG_A, CONN_A)
    assert len(rec.calls) == 2
    for table, kw in rec.calls:
        assert table == "connectors"
        assert ("org_id", "eq", ORG_A) in kw["filters"]
        assert ("id", "eq", CONN_A) in kw["filters"]


def test_connector_by_id_foreign_org_returns_none() -> None:
    """Org A reading org B's id → None (the API then answers 404).

    REDs on: an id-only filter, which returns org B's row.
    """
    cp = _cp()
    assert sc.connector_by_id(cp, ORG_A, CONN_B) is None
    assert sc.connector_by_id(cp, ORG_B, CONN_B)["id"] == CONN_B


def test_connector_by_id_excludes_credential_enc() -> None:
    """The row handed to an API caller never contains ``credential_enc``.

    REDs on: dropping the explicit ``select`` (the implicit ``*`` read returns
    the ciphertext).
    """
    rec = _RecordingCP(_cp())
    row = sc.connector_by_id(rec, ORG_A, CONN_A)
    _, kw = rec.last()
    assert "credential_enc" not in kw["select"]
    assert "credential_enc" not in row
    assert row["id"] == CONN_A and row["config"] == {"repo": "alpha"}


def test_connector_by_org_excludes_credential_enc() -> None:
    """The list read is column-projected too (regression lock — it already was).

    REDs on: replacing the explicit select with the implicit ``*``.
    """
    rec = _RecordingCP(_cp())
    rows = sc.connector_by_org(rec, ORG_A)
    _, kw = rec.last()
    assert "credential_enc" not in kw["select"]
    assert rows and all("credential_enc" not in r for r in rows)


def test_connector_by_org_source_filters_on_org_and_source() -> None:
    """The (org, source) read carries BOTH terms — the tenancy boundary plus
    the identity the unique index makes single-row.

    REDs on: an id-only or source-only filter, which would answer with another
    org's connector for the same source.
    """
    rec = _RecordingCP(_cp())
    row = sc.connector_by_org_source(rec, ORG_A, "github")
    table, kw = rec.last()
    assert table == "connectors"
    assert ("org_id", "eq", ORG_A) in kw["filters"]
    assert ("source_type", "eq", "github") in kw["filters"]
    assert "credential_enc" not in kw["select"]
    assert row is not None and "credential_enc" not in row


def test_connector_by_org_source_is_org_scoped_and_per_source() -> None:
    """Org A's github row, org B's github row, and a MISS for a source the
    org has none of.

    REDs on: dropping the org term (org A reads org B's row), dropping the
    source term (a ``slack`` lookup answers with the ``github`` row), or a
    ``[]``-vs-``None`` mix-up (the create path would never be reached).
    """
    cp = _cp()
    assert sc.connector_by_org_source(cp, ORG_A, "github")["id"] == CONN_A
    assert sc.connector_by_org_source(cp, ORG_B, "github")["id"] == CONN_B
    assert sc.connector_by_org_source(cp, ORG_A, "slack") is None


def test_connector_update_foreign_org_is_noop_and_false() -> None:
    """A foreign-org PATCH changes nothing and reports False.

    REDs on: an id-only filter, which mutates org B's row and returns True.
    """
    cp = _cp()
    assert sc.connector_update(cp, ORG_A, CONN_B, config={"hacked": True}) is False
    other = next(r for r in cp.tables["connectors"] if r["id"] == CONN_B)
    assert other["config"] == {"repo": "beta"}
    # positive control: the owning org's PATCH applies
    assert sc.connector_update(cp, ORG_A, CONN_A, config={"repo": "alpha2"}) is True
    mine = next(r for r in cp.tables["connectors"] if r["id"] == CONN_A)
    assert mine["config"] == {"repo": "alpha2"}


def test_connector_update_empty_body_reads_existence_org_scoped() -> None:
    """An empty update body reads existence FIRST, scoped to the org.

    PostgREST makes zero updates for ``{}``, so the PATCH representation is
    ``[]`` whether or not the row exists — it cannot establish existence.
    REDs on: inferring existence from ``bool(rows)`` of the PATCH (the
    own-org call returns False), and on dropping the org term from the
    existence read (a foreign id returns True).
    """
    rec = _RecordingCP(_cp())
    assert sc.connector_update(rec, ORG_A, CONN_A) is True
    _, kw = rec.last()
    assert kw.get("method") != "PATCH"
    assert ("org_id", "eq", ORG_A) in kw["filters"]
    assert ("id", "eq", CONN_A) in kw["filters"]

    cp = _cp()
    assert sc.connector_update(cp, ORG_A, CONN_B) is False


def test_connector_delete_foreign_org_is_noop_and_false() -> None:
    """A foreign-org DELETE removes nothing and reports False.

    REDs on: an id-only filter, which deletes org B's connector.
    """
    cp = _cp()
    assert sc.connector_delete(cp, ORG_A, CONN_B) is False
    assert any(r["id"] == CONN_B for r in cp.tables["connectors"])
    # positive control: the owning org's DELETE applies
    assert sc.connector_delete(cp, ORG_A, CONN_A) is True
    remaining = [r["id"] for r in cp.tables["connectors"]]
    assert CONN_A not in remaining and CONN_B in remaining


def test_connector_create_echo_excludes_credential_enc() -> None:
    """The POST echo is column-projected, and the create call is valid.

    REDs on (a): dropping ``select=`` (the echo contains ``credential_enc``).
    REDs on (b): restoring the stale ``headers={"Prefer": ...}`` kwarg, which
    is not a ``query()`` parameter — it is a TypeError, so this line raises.
    """
    cp = _cp()
    row = sc.connector_create(cp, org_id=ORG_A, source_type="slack",
                              config={"channels": ["#general"]})
    assert row is not None
    assert "credential_enc" not in row
    assert row["org_id"] == ORG_A and row["source_type"] == "slack"


def test_connector_sync_sweep_reads_idle_and_error_only() -> None:
    """The system-side sweep stays org-agnostic and returns idle + error.

    Also locks the dialect fix: the previous ``("sync_status", "in", ...)``
    filter is an op the query dialect does not implement (ValueError).
    """
    cp = FakeControlPlane(tables={"connectors": [
        {"id": "c1", "org_id": ORG_A, "sync_status": "idle",
         "credential_enc": "e1"},
        {"id": "c2", "org_id": ORG_B, "sync_status": "error",
         "credential_enc": "e2"},
        {"id": "c3", "org_id": ORG_A, "sync_status": "completed",
         "credential_enc": "e3"},
    ]})
    rows = sc.connector_list_by_sync_eligible(cp)
    ids = sorted(r["id"] for r in rows)
    assert ids == ["c1", "c2"]
    # the sync engine is the ONE intentional credential reader
    assert all("credential_enc" in r for r in rows)


# ── Endpoint level — 404 across tenants, no ciphertext in responses ─────────

@pytest.fixture
def client(tmp_path, monkeypatch):
    """TestClient with a fake control plane and a resolved org-A session.

    No live Supabase: the connector handlers resolve ``is_supabase_enabled`` /
    ``get_control_plane`` lazily from ``tortoise.supabase_control`` at call
    time, so patching the SOURCE module is enough.
    """
    db_path = str(tmp_path / "connectors.db")
    cp = _cp()
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: True)
    monkeypatch.setattr(sc, "get_control_plane", lambda: cp)
    from tortoise.hosted_api import app, get_current_org_session_ungated
    app.dependency_overrides[get_current_org_session_ungated] = \
        lambda: {"org_id": ORG_A}
    with patched_tortoise_sdk(db_path):
        try:
            with TestClient(app) as tc:
                yield tc, cp
        finally:
            app.dependency_overrides.clear()


def test_get_foreign_connector_404_and_own_ok(client) -> None:
    """Org A GET org B's id → 404; GET its own → 200 without credential_enc.

    REDs on: an id-only read, which answers 200 with org B's row (credential
    ciphertext included).
    """
    tc, _ = client
    foreign = tc.get(f"/v1/connectors/{CONN_B}")
    assert foreign.status_code == 404, foreign.text
    assert foreign.json()["detail"] == "Connector not found"

    own = tc.get(f"/v1/connectors/{CONN_A}")
    assert own.status_code == 200, own.text
    body = own.json()["connector"]
    assert body["id"] == CONN_A and body["config"] == {"repo": "alpha"}
    assert "credential_enc" not in body


def test_list_endpoint_returns_own_org_only(client) -> None:
    """The list endpoint is org-scoped and never carries credential_enc."""
    tc, _ = client
    r = tc.get("/v1/connectors")
    assert r.status_code == 200, r.text
    connectors = r.json()["connectors"]
    assert [c["id"] for c in connectors] == [CONN_A]
    assert all("credential_enc" not in c for c in connectors)


def test_patch_foreign_connector_404_and_row_unchanged(client) -> None:
    """Org A PATCH org B's id → 404 and org B's row is untouched.

    REDs on: an id-only filter, which mutates org B and answers 200.
    """
    tc, cp = client
    r = tc.patch(f"/v1/connectors/{CONN_B}", json={"config": {"hacked": True}})
    assert r.status_code == 404, r.text
    other = next(x for x in cp.tables["connectors"] if x["id"] == CONN_B)
    assert other["config"] == {"repo": "beta"}

    ok = tc.patch(f"/v1/connectors/{CONN_A}", json={"config": {"repo": "alpha3"}})
    assert ok.status_code == 200, ok.text
    mine = next(x for x in cp.tables["connectors"] if x["id"] == CONN_A)
    assert mine["config"] == {"repo": "alpha3"}


def test_patch_empty_body_own_connector_200(client) -> None:
    """An empty update body still succeeds for the caller's OWN connector.

    ``{}`` (and the equivalent ``{"config": null}``, which
    ``exclude_none=True`` reduces to ``{}``) makes PostgREST perform zero
    updates and answer ``[]`` under ``return=representation``, so the
    representation cannot establish existence. REDs on: inferring existence
    from ``bool(rows)`` — that 404s the caller's own connector.
    """
    tc, _ = client
    for payload in ({}, {"config": None}):
        r = tc.patch(f"/v1/connectors/{CONN_A}", json=payload)
        assert r.status_code == 200, (payload, r.text)
        assert r.json() == {"status": "updated"}


def test_patch_empty_body_foreign_connector_404(client) -> None:
    """An empty-body PATCH on a FOREIGN id still 404s and touches nothing.

    The existence read is org-scoped, so "nothing to update" never becomes an
    existence oracle. REDs on: dropping the org term from the existence read
    (200 for a foreign id).
    """
    tc, cp = client
    r = tc.patch(f"/v1/connectors/{CONN_B}", json={})
    assert r.status_code == 404, r.text
    assert r.json()["detail"] == "Connector not found"
    other = next(x for x in cp.tables["connectors"] if x["id"] == CONN_B)
    assert other["config"] == {"repo": "beta"}


def test_delete_foreign_connector_404_and_row_present(client) -> None:
    """Org A DELETE org B's id → 404 and org B's row survives.

    REDs on: an id-only filter, which deletes org B and answers 200.
    """
    tc, cp = client
    r = tc.delete(f"/v1/connectors/{CONN_B}")
    assert r.status_code == 404, r.text
    assert any(x["id"] == CONN_B for x in cp.tables["connectors"])

    ok = tc.delete(f"/v1/connectors/{CONN_A}")
    assert ok.status_code == 200, ok.text
    remaining = [x["id"] for x in cp.tables["connectors"]]
    assert CONN_A not in remaining and CONN_B in remaining


def test_create_endpoint_returns_no_credential_enc(client) -> None:
    """POST /v1/connectors answers 200 and never echoes the credential column.

    REDs on: the stale ``headers=`` kwarg on ``connector_create`` (TypeError →
    the request never succeeds) or a select-less POST echo.
    """
    tc, cp = client
    r = tc.post("/v1/connectors", json={"source_type": "slack"})
    assert r.status_code == 200, r.text
    body = r.json()["connector"]
    assert body["org_id"] == ORG_A and body["source_type"] == "slack"
    assert "credential_enc" not in body
    assert any(x["source_type"] == "slack" and x["org_id"] == ORG_A
               for x in cp.tables["connectors"])


# ── Boundary validation (#2642 re-review P2) ────────────────────────────────
# The allowed value sets live in the migration's CHECK constraints, so without a
# boundary validator a bad value reaches PostgREST, whose 4xx raises out of the
# seam and surfaces as the generic 500 `{"detail": "Internal server error"}`.

def test_create_rejects_an_unknown_source_type_at_the_boundary(client) -> None:
    """Unknown source_type → 422 and no write.

    Observed RED shape (validator stripped): 200 with the invalid row INSERTED.
    The fake models no CHECK, so it cannot show the production half — there the
    PostgREST rejection raises out of the seam and the generic handler turns it
    into a 500. These assertions pin the half the fake can show: the boundary is
    what stops the write.
    """
    tc, cp = client
    r = tc.post("/v1/connectors", json={"source_type": "gitlab"})
    assert r.status_code == 422, r.text
    assert not any(x["source_type"] == "gitlab"
                   for x in cp.tables["connectors"])


def test_patch_rejects_an_unknown_sync_status_at_the_boundary(client) -> None:
    """Unknown sync_status → 422 and no write, same shape as source_type.

    Observed RED shape by the same method (validator stripped): 200
    ``{"status": "updated"}``, with the invalid value written to the row.
    """
    tc, cp = client
    r = tc.patch(f"/v1/connectors/{CONN_A}", json={"sync_status": "retrying"})
    assert r.status_code == 422, r.text
    mine = next(x for x in cp.tables["connectors"] if x["id"] == CONN_A)
    assert mine["sync_status"] == "idle"


def test_list_connectors_501s_on_self_host(client, monkeypatch) -> None:
    """Self-host list is 501 like its siblings, not a silently-empty [].

    REDs on: restoring the ``:Connector`` graph-node read, which no endpoint in
    this surface can ever populate, so it answered [] for every org.
    """
    tc, _ = client
    monkeypatch.setattr(sc, "is_supabase_enabled", lambda: False)
    r = tc.get("/v1/connectors")
    assert r.status_code == 501, r.text


# ── the validators' mirror of the migration, and the duplicate-create 409 ────
# A hand-copied enum list rots on the next migration: a member dropped from the
# code 422s a value the DB CHECK accepts (the inverse of the defect the
# validators close), and no test above would notice because they exercise only
# `gitlab` (invalid) and `slack`/`github` (valid). So the mirror is DERIVED from
# the SQL and pinned, the same shape as
# tests/test_fake_control_plane.py::test_registry_matches_the_migrations.

_MIGRATIONS = Path(__file__).resolve().parent.parent / "supabase" / "migrations"


def _check_list_from_migration(column: str) -> set[str]:
    """Extract the EFFECTIVE `CHECK (<column> IN ('a', 'b', ...))` list.

    Migration files are immutable history: the original connectors migration
    declares the initial CHECK and a later migration may replace it with a
    superset (e.g. #18052 adding 'trello'). Sorted by filename, the LAST
    declaration in the concatenated SQL is the current schema's list.
    """
    sql = "".join(p.read_text()
                  for p in sorted(_MIGRATIONS.glob("*connectors*.sql")))
    matches = list(re.finditer(
        rf"CHECK\s*\(\s*{column}\s+IN\s*\(([^)]*)\)", sql, re.S))
    assert matches, f"no CHECK ({column} IN ...) in the connectors migration"
    return set(re.findall(r"'([^']+)'", matches[-1].group(1)))


def _source_type_slug_check() -> re.Pattern[str]:
    """The provider-neutral `source_type ~ '^...'` CHECK from the migrations.

    Sorted concatenation: the LAST declaration wins, so a later migration that
    tightens the slug regex is what this guard checks against.
    """
    sql = "".join(p.read_text()
                  for p in sorted(_MIGRATIONS.glob("*.sql")))
    matches = list(re.finditer(r"source_type\s*~\s*'(\^[^']+)'", sql))
    assert matches, "no provider-neutral source_type slug CHECK in migrations"
    return re.compile(matches[-1].group(1))


def test_the_validators_mirror_the_migration_check_lists() -> None:
    """sync_status keeps exact SQL-CHECK mirror equality; source_type keeps the
    historical enum values and every allowlisted value satisfies the
    provider-neutral slug CHECK (20261217020000_analytic_feed_staging.sql).

    REDs on: a dropped historical source type, a source type the DB slug CHECK
    refuses, or a sync_status drift between the code and the SQL enum.
    """
    from tortoise.hosted_api import (
        _CONNECTOR_SOURCE_TYPES,
        _CONNECTOR_SYNC_STATUSES,
        ConnectorCreateRequest,
        ConnectorUpdateRequest,
    )
    declared_source = _check_list_from_migration("source_type")
    declared_sync = _check_list_from_migration("sync_status")
    # Guard the derivation: a collapsed parse would make equality vacuous.
    assert len(declared_source) >= 7 and len(declared_sync) >= 4, (
        f"migration CHECK parse collapsed ({declared_source}, {declared_sync})")
    # sync_status keeps the closed SQL enum → exact mirror.
    assert declared_sync == _CONNECTOR_SYNC_STATUSES
    # source_type's static enum was superseded by the provider-neutral slug
    # CHECK in 20261217020000_analytic_feed_staging.sql (so analytic providers
    # can register at runtime). The built-in allowlist must therefore:
    #   * keep every historically enumerated value (no silent drop), and
    #   * every member must satisfy the DB slug CHECK, or the insert 500s at
    #     PostgREST instead of the boundary answering 422.
    assert declared_source <= _CONNECTOR_SOURCE_TYPES, (
        f"connector types dropped from the allowlist: "
        f"{sorted(declared_source - _CONNECTOR_SOURCE_TYPES)}")
    slug_check = _source_type_slug_check()
    for v in sorted(declared_source | _CONNECTOR_SOURCE_TYPES):
        assert slug_check.fullmatch(v), (
            f"{v!r} is refused by the DB source_type slug CHECK")
        assert ConnectorCreateRequest(source_type=v).source_type == v
    for v in sorted(declared_sync):
        assert ConnectorUpdateRequest(sync_status=v).sync_status == v


def test_non_uuid_connector_id_is_a_422_not_a_500(client) -> None:
    """A malformed path id is 422 on GET / PATCH / DELETE, never a 500.

    `connectors.id` is uuid, so PostgREST casts the filter literal and a
    non-UUID one is a 22P02 → HTTP 400 → a RuntimeError out of the seam → the
    generic 500. The fake now raises that same 400 for a registered uuid column
    (`UUID_FILTER_COLUMNS`), so this fails RED without the boundary check and
    green with it — the same class as the source_type/sync_status validators.
    """
    tc, _ = client
    for method in ("get", "patch", "delete"):
        kw = {"json": {"config": {"x": 1}}} if method == "patch" else {}
        r = getattr(tc, method)("/v1/connectors/not-a-uuid", **kw)
        assert r.status_code == 422, (method, r.status_code, r.text)
        assert r.json()["detail"] == "connector_id must be a UUID"


def test_non_finite_json_is_a_422_not_a_500(client) -> None:
    """NaN/Infinity in a JSON body is refused, and the refusal RENDERS.

    `json.loads` accepts NaN, httpx then serializes the control-plane call with
    `allow_nan=False` and raises, so the client's malformed body surfaced as a
    500. A model validator is not enough on its own: FastAPI's 422 body echoes
    the offending input and Starlette renders it with `allow_nan=False`, so the
    error response raises during rendering and the caller STILL sees a 500.
    Hence the request-body dependency, which never lets the value into the error
    body.

    REDs on: removing `_reject_non_finite_body` (POST → 500) or, with only the
    model validator present, a 422 that raises while being rendered.
    """
    tc, cp = client
    # Every content type FastAPI parses as JSON: a gate on the literal
    # `application/json` substring was a fail-open hole — `+json` subtypes and
    # case variants skipped it and the 500 came back.
    for ctype in ("application/json", "application/merge-patch+json",
                  "application/vnd.api+json", "APPLICATION/JSON"):
        for literal in ("NaN", "Infinity", "-Infinity"):
            post = tc.post("/v1/connectors",
                           content='{"source_type":"slack","config":{"x":' + literal + '}}',
                           headers={"content-type": ctype})
            assert post.status_code == 422, (ctype, literal, post.status_code, post.text)
            assert "non-finite" in post.json()["detail"]
            patch = tc.patch(f"/v1/connectors/{CONN_A}",
                             content='{"config":{"x":' + literal + '}}',
                             headers={"content-type": ctype})
            assert patch.status_code == 422, (ctype, literal, patch.status_code, patch.text)
            # ...and the value never reached the row.
            mine = next(x for x in cp.tables["connectors"] if x["id"] == CONN_A)
            assert mine["config"] == {"repo": "alpha"}
    # The refusal must not swallow the shapes FastAPI owns: a malformed body is
    # still FastAPI's 422, and a non-JSON body must not 500 here.
    assert tc.post("/v1/connectors", content="{not json",
                   headers={"content-type": "application/json"}).status_code == 422
    assert tc.post("/v1/connectors", content="plain text",
                   headers={"content-type": "text/plain"}).status_code == 422


def test_connector_auth_distinguishes_unknown_from_unimplemented(client) -> None:
    """A known source type without a flow is 501; only a bad one is 400.

    `slack` is a valid, creatable connector type, so `400 Unsupported source
    type: slack` states something false about the model — the same conflation
    the list endpoint's 501 exists to avoid.
    """
    tc, _ = client
    unimplemented = tc.post("/v1/connectors/slack/auth")
    assert unimplemented.status_code == 501, unimplemented.text
    unknown = tc.post("/v1/connectors/bitbucket/auth")
    assert unknown.status_code == 400, unknown.text


def test_non_canonical_uuid_id_resolves_to_the_same_row(client) -> None:
    """A 32-hex uuid literal addresses the row it names.

    Postgres normalizes every accepted uuid literal before comparing, so
    production matches; the fake's string compare needed the canonical form.
    REDs on: `_require_uuid_connector_id` returning the raw string.
    """
    tc, _ = client
    assert tc.get(f"/v1/connectors/{CONN_A}").status_code == 200
    packed = CONN_A.replace("-", "")
    assert packed != CONN_A and len(packed) == 32
    r = tc.get(f"/v1/connectors/{packed}")
    assert r.status_code == 200, r.text
    assert r.json()["connector"]["id"] == CONN_A


def test_duplicate_source_type_is_a_409_not_a_500(client) -> None:
    """A second connector of the same source type in one org → 409.

    The migration declares `idx_connectors_org_source` (one per org+source_type),
    so the INSERT is a 23505 that PostgREST reports as HTTP 409. Without the
    handler's mapping it escapes as the generic 500.

    REDs on: removing the `"HTTP 409"` arm in `create_connector` (the fake's
    unique parity raises RuntimeError, which then propagates as a 500).
    """
    tc, cp = client
    first = tc.post("/v1/connectors", json={"source_type": "slack"})
    assert first.status_code == 200, first.text
    dup = tc.post("/v1/connectors", json={"source_type": "slack"})
    assert dup.status_code == 409, dup.text
    assert len([x for x in cp.tables["connectors"]
                if x["org_id"] == ORG_A and x["source_type"] == "slack"]) == 1


def test_connector_delete_expected_config_generation_is_atomic_and_strict() -> None:
    """Conditional DELETE uses ONE PostgREST DELETE with select=['id'] and generation filter."""
    rows = _rows()
    rows[0]["config_generation"] = 2
    rows[1]["config_generation"] = 2
    rec = _RecordingCP(FakeControlPlane(tables={"connectors": rows}))

    # Stale generation returns False and leaves row intact in one DELETE call.
    assert sc.connector_delete(rec, ORG_A, CONN_A, expected_config_generation=1) is False
    assert len(rec.calls) == 1
    table, kw = rec.last()
    assert table == "connectors"
    assert kw["method"] == "DELETE"
    assert kw["select"] == ["id"]
    assert ("org_id", "eq", ORG_A) in kw["filters"]
    assert ("id", "eq", CONN_A) in kw["filters"]
    assert ("config_generation", "eq", 1) in kw["filters"]
    assert any(r["id"] == CONN_A for r in rec.inner.tables["connectors"])

    # Foreign org returns False and leaves row intact.
    assert sc.connector_delete(rec, ORG_A, CONN_B, expected_config_generation=2) is False
    assert any(r["id"] == CONN_B for r in rec.inner.tables["connectors"])

    # Invalid generation values fail closed.
    for bad in (0, -1, True, "2"):
        with pytest.raises(ValueError, match="expected_config_generation"):
            sc.connector_delete(rec, ORG_A, CONN_A, expected_config_generation=bad)  # type: ignore[arg-type]

    # Matching generation deletes atomically and returns True.
    assert sc.connector_delete(rec, ORG_A, CONN_A, expected_config_generation=2) is True
    remaining = [r["id"] for r in rec.inner.tables["connectors"]]
    assert CONN_A not in remaining and CONN_B in remaining


def test_delete_prefer_header_matches_select() -> None:
    """DELETE sends return=representation only when select is supplied."""
    seen_headers: list[dict] = []

    class _FakeResp:
        status_code = 200
        content = b'[{"id":"x"}]'

        def __init__(self) -> None:
            self.headers: dict = {}

        def json(self):
            return [{"id": "x"}]

    class _FakeHttp:
        def delete(self, url, params=None, headers=None, **kwargs):
            seen_headers.append(dict(headers or {}))
            return _FakeResp()

    cp = sc.SupabaseControlPlane.__new__(sc.SupabaseControlPlane)
    cp._url = "https://cp.example.test"
    cp._key = "service-role-test"
    cp._http = _FakeHttp()
    cp._headers = lambda: {}

    rows_rep = cp.query_with_total(
        "connectors", method="DELETE", select=["id"], filters=[("id", "eq", CONN_A)],
    )[0]
    assert rows_rep == [{"id": "x"}]
    assert seen_headers[-1]["Prefer"] == "return=representation"

    cp.query_with_total(
        "connectors", method="DELETE", filters=[("id", "eq", CONN_A)],
    )
    assert seen_headers[-1]["Prefer"] == "return=minimal"
