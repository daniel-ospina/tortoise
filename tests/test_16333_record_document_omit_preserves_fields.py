"""#16333 — omitted DocumentCreated metadata must survive a title update.

``EventAPI.add_document`` emits a ``DocumentCreated`` with ``summary`` and
``content_hash`` NULL when the caller omits them. The graph fold treats NULL as
"preserve existing" (``coalesce($summary, s.summary, '')`` and the hash's
``$ch IS NULL OR $ch = ''`` gate), but the record projection copied the nulls
into ``public.source``. A title re-emit therefore erased the document's summary
and version fingerprint from Postgres/table-restore while the live graph and
journal replay kept them.

The matrix below covers all seven cases from #16333: omit both fields, omit
summary only, omit content_hash only, an untouched control, a full-value repeat
with a fresh event id, an explicit empty-string clear, and a genuine revision.
Every case is asserted across the live graph, ``public.source``, the ordered
journal replay, and the table restore; a rejected change and a second tenant
must stay untouched.
"""
from __future__ import annotations

import json
import os
from contextlib import ExitStack, closing

import pytest

from tests._embedded import _uri_set_supported
from tests._live_utils import drop_test_graph
from tests.test_9078_record_written_by_production_path import (
    RECORD_DB_ENV,
    _app_role_dsn,
    _ensure_record_schema,
    _new_tenant,
    _seed_tenant,
)
from tortoise import cache_projection as cp
from tortoise import record_projection as rp
from tortoise import record_restore as rrestore
from tortoise import record_writer
from tortoise.api import EventAPI
from tortoise.ids import content_hash, ulid
from tortoise.projection import FalkorProjection
from tortoise.record_writer import use_record_tenant
from tortoise.sdk import TortoiseSDK

_SLUGS = (
    "omit-both",
    "omit-summary",
    "omit-hash",
    "untouched",
    "repeat",
    "clear-summary",
    "revision",
)


def _scratch_sdk(stack: ExitStack, path, role: str, log_path) -> TortoiseSDK:
    # The server honors explicit test names across distinct tmp_path directories.
    name = f"test_16333_{role}_{os.urandom(6).hex()}"
    sdk = stack.enter_context(closing(TortoiseSDK(
        str(path), graph_name=name, event_log_path=str(log_path))))
    if _uri_set_supported():
        stack.callback(drop_test_graph, sdk._get_proj(), name=name)
    return sdk


def _url(slug: str) -> str:
    return f"https://example.invalid/notices/{slug}.md"


def _h1(slug: str) -> str:
    return content_hash(f"Inventory consists of 28 boxes for {slug}.")


def _h2(slug: str) -> str:
    return content_hash(f"Inventory consists of 32 boxes for {slug} revised.")


def _put_doc(api: EventAPI, url: str, title: str, *,
             document_kind: str = "document",
             version: str = "1",
             needs_extraction: bool = True,
             **fields) -> str:
    return api.add_document(
        doc_id=url, source_url=url, title=title, authored_by="sample",
        document_kind=document_kind, version=version, event_id=str(ulid()),
        suppress_embedding=True, needs_extraction=needs_extraction, **fields,
    )


def _drive_case(api: EventAPI, slug: str) -> tuple[str, dict]:
    url = _url(slug)
    h1 = _h1(slug)
    assert _put_doc(
        api, url, "Inventory", version="1", needs_extraction=True,
        summary="28 boxes", content_hash=h1,
    ) == url

    expected = {
        "title": "Inventory",
        "summary": "28 boxes",
        "content_hash": h1,
        "version": 1,
        "needs_extraction": True,
    }
    if slug == "omit-both":
        assert _put_doc(api, url, "Cartons") == url
        expected["title"] = "Cartons"
    elif slug == "omit-summary":
        assert _put_doc(api, url, "Cartons", content_hash=h1) == url
        expected["title"] = "Cartons"
    elif slug == "omit-hash":
        assert _put_doc(api, url, "Cartons", summary="28 boxes") == url
        expected["title"] = "Cartons"
    elif slug == "untouched":
        pass
    elif slug == "repeat":
        assert _put_doc(
            api, url, "Inventory", summary="28 boxes", content_hash=h1,
        ) == url
    elif slug == "clear-summary":
        assert _put_doc(
            api, url, "Inventory", needs_extraction=False,
            summary="", content_hash=h1,
        ) == url
        expected.update(summary="", needs_extraction=False)
    elif slug == "revision":
        assert _put_doc(
            api, url, "Inventory revised", version="2", needs_extraction=False,
            summary="32 boxes", content_hash=_h2(slug),
        ) == url
        expected.update(
            title="Inventory revised", summary="32 boxes",
            content_hash=_h2(slug), version=2, needs_extraction=False,
        )
    else:  # pragma: no cover - guard for a typo in the matrix
        raise AssertionError(slug)
    return url, expected


def _records(events_dir) -> list[dict]:
    out: list[dict] = []
    for path in sorted(events_dir.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                out.append(json.loads(line))
    return out


def _source_props(proj, key: str) -> dict:
    rows = proj.g.ro_query(
        "MATCH (s:Source {id:$id}) RETURN properties(s)", params={"id": key},
    ).result_set
    assert rows, f"source {key} missing from graph"
    return dict(rows[0][0])


def _measured(props: dict) -> dict:
    return {
        "title": props.get("title"),
        "summary": props.get("summary"),
        "content_hash": props.get("contentHash"),
        "version": props.get("version"),
        "needs_extraction": props.get("needs_extraction"),
    }


def _assert_conflict_preserves_omitted_metadata() -> None:
    """The record plan itself: NULL preserves, "" clears summary (hash keeps)."""
    def source_insert(record: dict):
        statements = rp.mutations_for(record, org_id="o", graph_id="g")
        return next(s for s in statements
                    if s.sql.startswith("INSERT INTO public.source"))

    base = {"type": "DocumentCreated", "ts": "T", "id": "u1", "url": "u1",
            "title": "Cartons", "summary": None, "content_hash": None}
    omitted = source_insert(base)
    assert "summary = COALESCE(EXCLUDED.summary, source.summary)" in omitted.sql
    assert ("content_hash = COALESCE(NULLIF(EXCLUDED.content_hash, ''), "
            "source.content_hash)") in omitted.sql
    bound = dict(zip(omitted.param_columns, omitted.params, strict=True))
    assert bound["summary"] is None
    assert bound["content_hash"] is None

    # An absent key writes neither column at all (the SQL SET list omits it).
    absent = source_insert({k: v for k, v in base.items()
                            if k not in ("summary", "content_hash")})
    assert "summary =" not in absent.sql
    assert "content_hash =" not in absent.sql

    # An explicit empty summary must stay "" (not be coerced to NULL), so the
    # COALESCE clears it while the hash is preserved.
    cleared = source_insert({**base, "summary": "", "content_hash": "h1"})
    bound = dict(zip(cleared.param_columns, cleared.params, strict=True))
    assert bound["summary"] == ""
    assert bound["content_hash"] == "h1"


def test_document_title_update_preserves_omitted_fields_live_and_in_journal(
        tmp_path):
    """DB-free: the 7-case matrix on the live graph and in the journal."""
    _assert_conflict_preserves_omitted_metadata()

    events_dir = tmp_path / "events"
    events_dir.mkdir()
    with ExitStack() as stack:
        sdk = _scratch_sdk(stack, tmp_path / "graph.db", "live", events_dir / "events.jsonl")
        api = EventAPI(sdk._get_event_log(), initiated_by="extractor",
                       projection=sdk._get_proj())
        expected: dict[str, dict] = {}
        for slug in _SLUGS:
            url, want = _drive_case(api, slug)
            expected[url] = want
        for url, want in expected.items():
            assert _measured(_source_props(sdk._get_proj(), url)) == want

    records = [r for r in _records(events_dir)
               if r.get("type") == "DocumentCreated"]
    by_url: dict[str, list[dict]] = {}
    for rec in records:
        by_url.setdefault(rec.get("id"), []).append(rec)

    # The producer really carries NULL (not "") for omitted fields; the case-6
    # explicit clear carries "" and keeps the hash.
    slug_by_url = {_url(s): s for s in _SLUGS}
    for url in expected:
        slug = slug_by_url[url]
        recs = by_url[url]
        assert recs[0]["summary"] == "28 boxes"
        assert recs[0]["content_hash"] == _h1(slug)
        if slug == "omit-both":
            assert recs[1]["summary"] is None
            assert recs[1]["content_hash"] is None
        elif slug == "omit-summary":
            assert recs[1]["summary"] is None
            assert recs[1]["content_hash"] == _h1(slug)
        elif slug == "omit-hash":
            assert recs[1]["summary"] == "28 boxes"
            assert recs[1]["content_hash"] is None
        elif slug == "clear-summary":
            assert recs[1]["summary"] == ""
            assert recs[1]["content_hash"] == _h1(slug)
        elif slug == "revision":
            assert recs[1]["summary"] == "32 boxes"
            assert recs[1]["content_hash"] == _h2(slug)
        elif slug == "repeat":
            assert recs[1]["summary"] == "28 boxes"
            assert recs[1]["content_hash"] == _h1(slug)


def _record_row(admin, tenant: tuple[str, str], key: str) -> tuple:
    with closing(admin.cursor()) as cur:
        cur.execute(
            "SELECT title, summary, content_hash, version, needs_extraction "
            "FROM public.source WHERE org_id=%s AND graph_id=%s AND node_key=%s",
            (*tenant, key),
        )
        row = cur.fetchone()
    assert row is not None, f"public.source row missing for {key}"
    return row


def _restored_graph(stack: ExitStack, dsn: str, tenant: tuple[str, str], tmp_path, tag: str):
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(_app_role_dsn(dsn))
    try:
        view = cp.read_record_view(conn, org_id=tenant[0], graph_id=tenant[1])
        conn.rollback()
    finally:
        conn.close()
    name = f"test_16333_restore_{os.urandom(6).hex()}"
    restore = stack.enter_context(closing(FalkorProjection(
        str(tmp_path / f"restore-{tag}.db"), graph_name=name)))
    if _uri_set_supported():
        stack.callback(drop_test_graph, restore, name=name)
    outcome = rrestore.restore_from_record_view(
        view, org_id=tenant[0], graph_id=tenant[1],
        cache_graph=restore.g.name, project=restore)
    assert outcome.nodes_written >= 1, outcome.render()
    return restore


def _replayed_graph(stack: ExitStack, events_dir, tmp_path, tag: str):
    replay = _scratch_sdk(stack, tmp_path / f"replay-{tag}.db", "replay",
                          tmp_path / f"replay-{tag}.jsonl")
    replay._get_proj().rebuild_all(str(events_dir), confirm_destructive=True)
    return replay


def _assert_all_views(admin, sdk, restore, replay, tenant, url, want) -> None:
    assert _measured(_source_props(sdk._get_proj(), url)) == want
    row = _record_row(admin, tenant, url)
    got_row = {
        "title": row[0],
        "summary": row[1],
        "content_hash": row[2],
        "version": row[3],
        "needs_extraction": row[4],
    }
    assert got_row == want, f"{url}: public.source = {got_row!r}"
    assert _measured(_source_props(restore, url)) == want, url
    assert _measured(_source_props(replay._get_proj(), url)) == want, url


def test_16333_matrix_parity_across_four_views_and_scope_isolation(
        tmp_path, monkeypatch):
    """Real Postgres: all 7 cases agree across live/record/restore/replay."""
    dsn = os.environ.get(RECORD_DB_ENV)
    if not dsn:
        pytest.skip(f"{RECORD_DB_ENV} not set — no Postgres record for this lane")
    psycopg2 = pytest.importorskip("psycopg2")

    with closing(psycopg2.connect(dsn)) as admin:
        admin.autocommit = True
        _ensure_record_schema(admin)
        monkeypatch.setenv(record_writer.RECORD_DSN_ENV, _app_role_dsn(dsn))

        tenant = _new_tenant()
        _seed_tenant(admin, tenant)
        other_tenant = _new_tenant()
        _seed_tenant(admin, other_tenant)

        events_dir = tmp_path / "events"
        events_dir.mkdir()
        other_events = tmp_path / "other-events"
        other_events.mkdir()
        with ExitStack() as stack:
            sdk = _scratch_sdk(stack, tmp_path / "graph.db", "live",
                               events_dir / "events.jsonl")
            other_sdk = _scratch_sdk(stack, tmp_path / "other-graph.db", "other",
                                     other_events / "events.jsonl")
            api = EventAPI(sdk._get_event_log(), initiated_by="extractor",
                           projection=sdk._get_proj())
            other_api = EventAPI(
                other_sdk._get_event_log(), initiated_by="extractor",
                projection=other_sdk._get_proj())

            expected: dict[str, dict] = {}
            with use_record_tenant(*tenant):
                for slug in _SLUGS:
                    url, want = _drive_case(api, slug)
                    expected[url] = want

                # A rejected change (metered-genre demotion) leaves the row and
                # graph untouched — the exception fires before the journal append.
                rejected = _url("clear-summary")
                with pytest.raises(ValueError, match="metered"):
                    _put_doc(api, rejected, "Inventory", document_kind="transcript",
                             needs_extraction=False, summary="", content_hash=_h1("clear-summary"))

            other_url = "https://example.invalid/other/boxes.md"
            other_hash = content_hash("Other account inventory.")
            with use_record_tenant(*other_tenant):
                assert _put_doc(
                    other_api, other_url, "Other inventory",
                    summary="Other boxes", content_hash=other_hash,
                ) == other_url

            with ExitStack() as views:
                restore = _restored_graph(views, dsn, tenant, tmp_path, "16333")
                replay = _replayed_graph(views, events_dir, tmp_path, "16333")
                for url, want in expected.items():
                    _assert_all_views(
                        admin, sdk, restore, replay, tenant, url, want)

                other_row = _record_row(admin, other_tenant, other_url)
                assert other_row == (
                    "Other inventory", "Other boxes", other_hash, 1, True)
                assert _measured(
                    _source_props(other_sdk._get_proj(), other_url)
                ) == {
                    "title": "Other inventory", "summary": "Other boxes",
                    "content_hash": other_hash, "version": 1,
                    "needs_extraction": True,
                }
                # Tenant A's restore never materialises another tenant's source.
                assert not restore.g.ro_query(
                    "MATCH (s:Source {id:$id}) RETURN s",
                    params={"id": other_url},
                ).result_set
