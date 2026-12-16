"""#15735 — `:Source` identity is its immutable canonical `id` (`#15702` slice 2).

WHAT THIS PINS, and it is deliberately coarse: the behaviours a caller can
observe, not the shape of any clause. Slice 1 (`#15814`) did the same for
`:Event`; this is the last canonical label.

The model, in one line: **`id` is minted once and never moves; `url` is a
mutable LOOKUP property.** `#5012` made `url` not even single-valued per
identity (`canonicalUrl` + `urlAliases` hold the other spellings), so a row or a
node keyed on it cannot express "one source, renamed" — which is why the four
cases below are the whole contract:

1. renaming a `:Source`'s `url` moves neither its `id` nor any edge;
2. `#5142` D10's two-node topology survives (a document `:Source` and its
   `corpus://…` provenance source are TWO nodes with TWO ids, linked by
   `references`);
3. a PRE-#15735 journal — one that carries only `url` spellings — still replays,
   and it replays to the SAME ids the live graph holds (`derived == replay`);
4. the record's schema contract names `id` for `Source`, and the migration that
   declares it is registered where every reader and every re-apply pass looks.

⛔ NOT pinned here, on purpose: which Cypher clause says what, how many
statements a writer issues, or the `src_<sha>`/`src_<ulid>` spelling of a
particular node. Those are the implementation, and an implementation that
improves must not red this file.
"""
from __future__ import annotations

import json

import pytest

from tortoise.sdk import TortoiseSDK
from tortoise.source_identity import (
    deterministic_source_id,
    normalize_source_url,
)

_DOC_URL = "https://real.example/doc/alpha"
_CORPUS_URL = "https://real.example/corpus"


# ── fixtures ────────────────────────────────────────────────────────────────


@pytest.fixture()
def sdk(tmp_path):
    """A journal-backed SDK: the live graph AND the JSONL a rebuild reads."""
    events = tmp_path / "events"
    events.mkdir()
    s = TortoiseSDK(str(tmp_path / "src.db"),
                    event_log_path=str(events / "events.jsonl"))
    yield s, events, tmp_path
    s.close()


def _q(sdk_or_proj, cypher: str, **params):
    """Execute a read/setup Cypher statement against a TortoiseSDK or projection."""
    proj = getattr(sdk_or_proj, "_get_proj", lambda: sdk_or_proj)()
    return proj.g.query(cypher, params=params or None).result_set


def _props(sdk, ident: str) -> dict:
    """The `:Source` a caller names by `id` OR by `url` — either addresses it."""
    rows = _q(sdk, "MATCH (s:Source {id:$k}) RETURN properties(s)", k=ident)
    if not rows:
        rows = _q(sdk, "MATCH (s:Source {url:$k}) RETURN properties(s)", k=ident)
    assert rows, f"no :Source addresses {ident!r}"
    return rows[0][0]


def _edges_from(sdk_or_proj, pid: str) -> set[tuple[str, str]]:
    return {
        (row[0], row[1])
        for row in _q(
            sdk_or_proj,
            "MATCH (p:Point {id:$id})-[r]->(t) "
            "WHERE NOT type(r) IN ['HAS_KIND', 'HAS_GENRE'] "
            "RETURN type(r), t.id",
            id=pid,
        )
    }


# ── 1. URL-rename invariance ────────────────────────────────────────────────


def test_renaming_a_source_url_moves_neither_its_id_nor_its_edges(sdk):
    """The whole point of the slice, driven end to end.

    A `:Source` is addressed by `id` at every write door, so moving its `url` —
    the mutation `url`-as-identity could not survive — must leave the node, its
    id and every edge incident to it exactly where they were.
    """
    s, _events, _tmp = sdk
    src = s.register_source(_DOC_URL, "document", title="alpha",
                            contentHash="h-1")
    sid, url = src["id"], src["url"]
    assert sid and url, src
    assert sid != url, (
        "the canonical id must not BE the url — that is the pre-slice-2 shape "
        "this slice removes")

    point = s._create_point("the claim", "a body", pointKind="statement",
                            extractedFrom=[url])
    pid = point["id"]
    before = _edges_from(s, pid)
    assert before, "the Point wired no provenance edge — nothing to preserve"

    # The RENAME: the one write `url`-as-identity could not express.
    new_url = "https://real.example/doc/alpha-renamed"
    _q(s, "MATCH (s:Source {id:$id}) SET s.url = $u", id=sid, u=new_url)

    after = _props(s, sid)
    assert after["id"] == sid
    assert after["url"] == new_url
    assert _edges_from(s, pid) == before, (
        "renaming the url moved an edge — the edges are keyed by node identity, "
        "so a rename must not touch them")

    # The node is still addressable the way a by-url reader looks it up: the
    # canonical identity is unchanged, so the resolver still lands on it.
    resolved = _q(
        s,
        "MATCH (s:Source) WHERE s.canonicalUrl = $cu RETURN s.id",
        cu=normalize_source_url(_DOC_URL),
    )
    assert [r[0] for r in resolved] == [sid], resolved


def test_a_journalled_source_rebuilds_with_the_same_id_and_edges(sdk):
    """`derived == replay` for a source the DOOR created (its id is recorded).

    The record carries the id the door minted, so a rebuild reproduces the node
    and every edge under the SAME identity. This is the invariant a url-keyed
    record could not state: `SourceCreated` used to be keyed on the url, so a
    rebuild re-derived the key instead of reproducing it.
    """
    s, events, _tmp = sdk
    src = s.register_source(_DOC_URL, "document", title="alpha",
                            contentHash="h-1")
    point = s._create_point("the claim", "a body", pointKind="statement",
                            extractedFrom=[src["url"]])
    pid = point["id"]
    live = _edges_from(s, pid)
    assert live, "the Point wired no provenance edge — nothing to compare"

    s._get_proj().rebuild_all(str(events), confirm_destructive=True)
    assert _edges_from(s, pid) == live, (
        "the rebuild disagrees with the live graph on the edges")
    assert _q(s, "MATCH (s:Source {id:$id}) RETURN s.id", id=src["id"]), (
        f"the rebuild did not reproduce the :Source under {src['id']!r} — "
        "the record's key and the node's key have parted")


def test_a_url_variant_resolves_to_the_SAME_node_and_keeps_its_id(sdk):
    """`#5012` survives: S0a/S0b is still the dedup layer, now returning `id`."""
    s, _events, _tmp = sdk
    src = s.register_source(_DOC_URL, "document", title="alpha")
    sid = src["id"]

    variant = "HTTPS://Real.Example/doc/alpha/?utm_source=x#frag"
    again = s.register_source(variant, "document", title="alpha")
    assert again["id"] == sid, (
        "a URL variant minted a second :Source identity — S0a/S0b is the "
        "lookup layer and must still fold the spellings onto one node")
    rows = _q(
        s,
        "MATCH (s:Source) WHERE s.canonicalUrl = $cu RETURN s.id",
        cu=normalize_source_url(_DOC_URL),
    )
    assert len(rows) == 1, rows


# ── 2. #5142 D10's two-node topology ────────────────────────────────────────


def test_the_document_and_its_corpus_source_stay_two_nodes_with_two_ids(sdk):
    """`#5142` D10 `OVERRIDES:` — the topology this slice must NOT collapse.

    A document `:Source` (`doc_<rel-path>`) and the `corpus://…` source it was
    indexed from are TWO distinct `:Source` nodes with TWO distinct canonical
    ids, linked by `(corpus)-[:references]->(doc)`. A slice that unified Source
    identity by merging them would satisfy "one id per identity" and break the
    model — and the merge is exactly what a `{url}` key made easy to do by
    accident, so the shape is asserted rather than assumed.
    """
    s, _events, _tmp = sdk
    corpus = s.register_source(_CORPUS_URL, "document", title="corpus")
    # The document fold: `doc_<rel-path>` is the document's own identity, and
    # `source_url` is the corpus source it was read from (D10 §4.4).
    doc_id = "doc_notes/alpha.md"
    s._get_proj()._upsert_document({
        "id": doc_id, "title": "alpha", "document_kind": "report",
        "source_url": _CORPUS_URL,
    })

    doc = _props(s, doc_id)
    corpus_props = _props(s, corpus["id"])
    assert doc["id"] == doc_id, doc
    assert doc["id"] != corpus_props["id"], (
        "the document and its corpus source collapsed onto one id — D10 keeps "
        "them as two nodes")
    assert corpus_props["id"] != corpus_props["url"], corpus_props

    linked = _q(
        s,
        "MATCH (c:Source {id:$c})-[:references]->(d:Source {id:$d}) "
        "RETURN c.id, d.id",
        c=corpus_props["id"],
        d=doc["id"],
    )
    assert linked, "the (corpus)-[:references]->(doc) link is gone"


# ── 3. a pre-#15735 journal still replays, to the same ids ─────────────────


def test_an_id_less_legacy_journal_replays_to_the_deterministic_id(tmp_path):
    """`derived == replay` across FalkorDB and Postgres for id-less journals.

    Exercises BOTH id-less legacy paths end to end through `rebuild_all` AND
    `record_projection.replay_plan`:

    1. an id-less `SourceCreated` journal line (`url` only, no `id` field),
    2. an unregistered `:Source` reached only by a `PointAdded`'s
       `extractedFrom` reference (fold stub path).

    Both must derive `deterministic_source_id(url)`, replay identically across
    repeated rebuilds (no random ULID minted on replay — `#3590 D9`), and plan
    the exact same key for `public.node_identity` / `public.source`.
    """
    from tortoise import record_projection as rp

    registered_url = "https://legacy.example/registered-no-id"
    stub_url = "https://legacy.example/stub-only"
    events = tmp_path / "events"
    events.mkdir()
    seed_events = tmp_path / "seed_events"
    seed_events.mkdir()

    # Build a valid journal using TortoiseSDK, then strip `id` from `SourceCreated`
    # and drop the unregistered stub's creation line to model a pre-#15735 id-less log.
    seed = TortoiseSDK(str(tmp_path / "seed.db"),
                       event_log_path=str(seed_events / "events.jsonl"))
    try:
        seed.register_source(registered_url, "document", title="legacy",
                             contentHash="h-legacy-1")
        point_id = seed._create_point(
            "statement", "legacy claim",
            extractedFrom=[registered_url, stub_url],
        )["id"]
    finally:
        seed.close()

    stripped_lines = []
    legacy_source_record = None
    for raw_line in (seed_events / "events.jsonl").read_text().splitlines():
        if not raw_line.strip():
            continue
        rec = json.loads(raw_line)
        if rec.get("type") == "SourceCreated":
            rec.pop("id", None)
            legacy_source_record = dict(rec)
        stripped_lines.append(json.dumps(rec))
    assert legacy_source_record is not None
    (events / "events.jsonl").write_text("\n".join(stripped_lines) + "\n")

    expected_reg = deterministic_source_id(registered_url)
    expected_stub = deterministic_source_id(stub_url)

    sdk = TortoiseSDK(str(tmp_path / "replay.db"),
                      event_log_path=str(events / "events.jsonl"))
    try:
        sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
        reg_rows = _q(sdk, "MATCH (s:Source {url:$u}) RETURN s.id, s.url",
                      u=registered_url)
        stub_rows = _q(sdk, "MATCH (s:Source {url:$u}) RETURN s.id, s.url",
                       u=stub_url)
        assert [tuple(r) for r in reg_rows] == [(expected_reg, registered_url)], reg_rows
        assert [tuple(r) for r in stub_rows] == [(expected_stub, stub_url)], stub_rows
        assert _edges_from(sdk, point_id) == {
            ("extractedFrom", expected_reg),
            ("extractedFrom", expected_stub),
        }

        # Second rebuild reproduces identical ids and edges (idempotent fold).
        sdk._get_proj().rebuild_all(str(events), confirm_destructive=True)
        assert [tuple(r) for r in _q(
            sdk, "MATCH (s:Source {url:$u}) RETURN s.id", u=registered_url
        )] == [(expected_reg,)]
        assert _edges_from(sdk, point_id) == {
            ("extractedFrom", expected_reg),
            ("extractedFrom", expected_stub),
        }
    finally:
        sdk.close()

    # Postgres plan half agrees on the exact deterministic key for id-less SourceCreated.
    plan = rp.replay_plan([legacy_source_record], org_id="o", graph_id="g")
    # `_source_key_resolution` wraps `COALESCE(<lookup>, %s)` where the trailing `%s` is the fallback `node_key`.
    ident_fallbacks = [
        stmt.params[-1] for stmt in plan
        if "public.node_identity" in stmt.sql and stmt.params[2] == "Source"
    ]
    source_rows = [
        stmt for stmt in plan if "INSERT INTO public.source" in stmt.sql
    ]
    assert ident_fallbacks == [expected_reg], ident_fallbacks
    assert len(source_rows) == 1
    node_key_params = [
        v for col, v in zip(
            source_rows[0].param_columns, source_rows[0].params, strict=True
        )
        if col == "node_key"
    ]
    assert node_key_params[-1] == expected_reg, node_key_params


def test_concurrent_first_writes_for_one_url_converge_to_one_source_id(tmp_path):
    """Concurrent first-writes of a URL (and variant) mint ONE id, not two."""
    import threading

    events = tmp_path / "events"
    events.mkdir()
    s = TortoiseSDK(str(tmp_path / "race.db"),
                    event_log_path=str(events / "events.jsonl"))
    try:
        urls = [
            "https://race.example/doc/alpha",
            "HTTPS://Race.Example/doc/alpha/?utm_source=x#frag",
            "https://race.example/doc/alpha/",
            "https://race.example/doc/alpha?fbclid=y",
        ]
        barrier = threading.Barrier(len(urls))
        results: list[dict] = []
        errors: list[BaseException] = []
        lock = threading.Lock()

        def _worker(u: str) -> None:
            try:
                barrier.wait(timeout=10)
                out = s.register_source(u, "document", title="concurrent")
                with lock:
                    results.append(out)
            except BaseException as exc:
                with lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(u,)) for u in urls]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        assert not errors, errors
        assert len(results) == len(urls)
        ids = {r["id"] for r in results}
        assert len(ids) == 1, f"concurrent first-writes minted multiple ids: {results}"
        graph_ids = _q(s, "MATCH (src:Source) RETURN src.id")
        assert len(graph_ids) == 1 and graph_ids[0][0] in ids, graph_ids
    finally:
        s.close()


# ── 4. the record's contract, and its registration ─────────────────────────


def test_the_record_keys_a_source_on_its_id_and_the_migration_is_registered():
    """The record half: one key column, one registration, both authoritative.

    `record_projection.key_properties()` is what the record WRITES and what
    `cache_projection` reads back, and it parses the FILES — so a migration that
    declares `Source -> id` but is not in `RECORD_MIGRATIONS` is a contract no
    reader sees, and a file in the registry that declares something else is a
    reader seeing a contract no file declares. Both directions, one assertion.
    """
    from tortoise import record_projection as rp

    assert rp.key_properties()["Source"] == "id", (
        "the record still keys :Source by its mutable url — a rename would then "
        "be a KEY MOVE on the record while it is an ordinary column patch on the "
        "graph")
    assert rp.NODE_TABLES["source"] == ("Source", "id")
    migration = "20261212000001_record_source_id_key.sql"
    assert migration in rp.RECORD_MIGRATIONS, (
        f"{migration} is not registered — the readers parse the FILES, so an "
        "unregistered migration is a schema change nothing sees")
    assert rp._migrations_dir().joinpath(migration).exists()


def test_the_record_resolves_a_source_endpoint_by_its_canonical_id():
    """The endpoint the record files for a `:Source` is the `id`, not the url.

    This is the join that makes a renamed source stay one row: `relation.tgt_key`
    is an FK into `node_identity`, whose `key_property` for `Source` is `id`.
    Filing the url instead would make the edge point at a key the node row no
    longer has.
    """
    from tortoise import record_projection as rp
    from tortoise.projection.edges import ID_ADDRESSED_TARGET_ADDRESSING

    assert ID_ADDRESSED_TARGET_ADDRESSING["Source"] == "id"
    assert rp._ID_ADDRESSED_TARGET_ADDRESSING["Source"] == "id", (
        "the graph's addressing map and the record's restated copy disagree — "
        "one descriptor would then resolve two different rows")


def test_a_source_write_reaches_the_record_with_the_same_key_as_the_graph(sdk):
    """The two stores agree on identity for a write that carries no explicit id.

    A door that minted an id the fold did not use, or a fold that overrode the
    record's, would plan a SECOND `public.source` row for one node — the
    duplicate-identity shape `#5016` folded the other way round. Here the record
    leg is a capture: it must be handed the JSONL line the write appended, so the
    assertion is about what the JOURNAL says, not about a dict an emit was given.
    """
    s, events, _tmp = sdk
    src = s.register_source(_DOC_URL, "document", title="alpha",
                            contentHash="h-1")
    rows = [json.loads(line) for line in
            (events / "events.jsonl").read_text().splitlines() if line]
    created = [r for r in rows if r.get("type") == "SourceCreated"]
    assert created, f"no SourceCreated journalled: {[r.get('type') for r in rows]}"
    record = created[-1]
    assert record.get("id") == src["id"], (
        f"the record's key {record.get('id')!r} is not the node's id "
        f"{src['id']!r} — the two stores would then hold two identities")
    assert record.get("url") == src["url"], (
        "the record lost the url lookup property the by-url readers resolve")


def test_the_deterministic_id_is_a_pure_function_of_the_canonical_url():
    """The one primitive a fold is allowed to mint with (#3590 D9).

    Two spellings of one identity derive ONE id; the same input derives the same
    id twice; and the value is opaque (it does not contain the url). These are
    the three properties every fold-time caller depends on.
    """
    a = deterministic_source_id(_DOC_URL)
    b = deterministic_source_id("HTTPS://Real.Example/doc/alpha/?utm_source=x#f")
    assert a == b, f"two spellings of one source derived two ids: {a} {b}"
    assert deterministic_source_id(_DOC_URL) == a
    assert a.startswith("src_")
    assert "/" not in a and "." not in a, a
    # A non-network identity is its own canonical form, so it derives stably too.
    assert deterministic_source_id("session:S1") == deterministic_source_id(
        "session:S1")
    assert deterministic_source_id("session:S1") != deterministic_source_id(
        "session:S2")


def test_a_corpus_scan_finds_no_source_MERGE_keyed_on_its_url():
    """ZERO `MERGE (s:Source {url:` sites — the indicator #15735 states.

    A source scan rather than a count of what one writer does: the defect this
    closes is that ANY writer could re-introduce a url-keyed node beside the
    id-keyed one, and a per-writer assertion cannot see the writer nobody
    thought of.

    ⚠️ SCOPE, stated so this is not read as a total guard: the scan is LINE-based
    and matches the `s`/`new` variable spellings the tree actually used. A
    url-keyed MERGE written across a line break, or under another variable name,
    passes it. The assertion that does NOT have that hole is the behavioural one
    above — `create_source`, a stub mint, a document fold and a variant all land
    ONE node with ONE id — so this is a fast tripwire beside it, not the proof.
    """
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    offenders = []
    for path in sorted((root / "tortoise").rglob("*.py")):
        text = path.read_text(encoding="utf-8", errors="replace")
        for lineno, line in enumerate(text.splitlines(), 1):
            if "MERGE" not in line:
                continue
            # Only a real statement counts: a comment describing the old shape
            # is history, not a writer.
            stripped = line.lstrip()
            if stripped.startswith("#") or stripped.startswith("*"):
                continue
            if "MERGE (s:Source {url:" in line or "MERGE (new:Source {url:" in line:
                offenders.append(f"{path.relative_to(root)}:{lineno}: {line.strip()}")
    assert offenders == [], (
        "a `:Source` MERGE is keyed on the mutable url again — that mints a "
        "second node per spelling and makes a rename a key move:\n"
        + "\n".join(offenders))


def test_the_migration_is_re_apply_safe_by_construction():
    """Idempotency is a property of the SQL, checked without a database.

    The migration ships AFTER the base shape, so a container that predates it
    must be able to take it again. Every step is therefore scoped to rows that
    still disagree, or is a `DROP … IF EXISTS` + `ADD` pair in ONE statement —
    the shape `20261014000001` established and every record re-apply entry since
    relies on.
    """
    from tortoise import record_projection as rp

    name = "20261212000001_record_source_id_key.sql"
    sql = (rp._migrations_dir() / name).read_text()

    # 1. The identity backfill is SCOPED to rows carrying NO id, so a second
    #    apply finds nothing — and ⛔ NOT wider. An earlier cut used
    #    `id NOT LIKE 'src!_%'` and thereby re-keyed every DOCUMENT row, whose
    #    `doc_<rel-path>` / ULID id the graph keeps verbatim; that is the
    #    "rebuild re-keyed a node" defect this slice removes, so the predicate's
    #    NARROWNESS is what this assertion protects.
    assert "WHERE (id IS NULL OR id = '')" in sql
    assert "NOT LIKE" not in sql, (
        "the backfill widened past id-less rows — it would re-key a document "
        "whose id the graph never derives")

    # 2. ⛔ THE CASCADE IS THE POINT (#15735 review P0). Backfilling `id` alone
    #    leaves `node_key` at the url, and the re-pinned CHECK then FAILS on
    #    exactly the population the file repairs — after the old pin has already
    #    been dropped. An assertion on the TEXT is weak, so this asserts the
    #    ORDER: the parent identities are inserted, both relation halves follow,
    #    the node rows are re-keyed, and only THEN is the pin re-declared.
    order = [
        "INSERT INTO public.node_identity",
        "SET src_key = s.id",
        "SET tgt_key = s.id",
        "UPDATE public.source SET node_key = id",
        "ADD CONSTRAINT chk_source_node_key_is_contract_key CHECK (",
    ]
    positions = [sql.index(fragment) for fragment in order]
    assert positions == sorted(positions), (
        "the re-key steps are out of order, so an earlier step would run against "
        f"a shape a later step creates: {dict(zip(order, positions, strict=True))}")
    # The old pin must go BEFORE the key moves, or `SET node_key = id` violates it.
    assert sql.index("DROP CONSTRAINT IF EXISTS chk_source_node_key_is_contract_key") \
        < sql.index("UPDATE public.source SET node_key = id")

    # 3. The generated column is dropped and re-declared, and the WHOLE CASE is
    #    re-stated (a reader takes the LAST declaration).
    assert "DROP COLUMN IF EXISTS key_property" in sql
    assert "WHEN 'Source'  THEN 'id'" in sql

    # 4. The url half is NOT weakened: url stays NOT NULL, and is no longer
    #    pinned equal to the key (that pin is what made an immutable id and a
    #    mutable url impossible to hold on one row).
    assert "id IS NOT NULL AND url IS NOT NULL AND node_key = id" in sql

    # 5. The canonical lookup index remains, non-unique and non-key.
    assert "idx_source_canonical_scope" in sql
    tail = sql.split("idx_source_canonical_scope")[1][:400]
    assert "UNIQUE" not in tail


def test_record_projection_resolves_url_variant_by_canonical_url_and_preserves_first_url():
    """Replay binds the URL's canonical form (not normalized `src_...`) and preserves `source.url`."""
    from tortoise import record_projection as rp
    from tortoise.source_identity import deterministic_source_id, normalize_source_url

    first_url = "https://example.com/a/b"
    variant_url = "https://Example.COM/a/b/?utm_source=x#frag"
    canonical = normalize_source_url(variant_url)
    assert canonical == normalize_source_url(first_url) == first_url

    plan = rp.replay_plan(
        [
            {"type": "SourceCreated", "ts": "2026-10-25T00:00:01Z",
             "id": "src_existing_first", "url": first_url},
            {"type": "SourceCreated", "ts": "2026-10-25T00:00:02Z",
             "url": variant_url},
        ],
        org_id="o", graph_id="g",
    )
    src_inserts = [s for s in plan if "INSERT INTO public.source " in s.sql]
    ident_inserts = [
        s for s in plan
        if "public.node_identity" in s.sql and s.params[2] == "Source"
    ]
    assert len(src_inserts) == 2 and len(ident_inserts) == 2

    # P2-2: the second id-less variant resolves against canonical_url = 'https://example.com/a/b',
    # never normalize_source_url('src_...'), while keeping deterministic_source_id as COALESCE fallback.
    fallback_id = deterministic_source_id(variant_url)
    assert canonical in ident_inserts[1].params, ident_inserts[1].params
    assert ident_inserts[1].params[-1] == fallback_id
    assert canonical in src_inserts[1].params, src_inserts[1].params
    node_key_params = [
        v for col, v in zip(
            src_inserts[1].param_columns, src_inserts[1].params, strict=True
        )
        if col == "node_key"
    ]
    assert canonical in node_key_params and node_key_params[-1] == fallback_id

    # P2-1: repeat variant writes preserve existing non-empty `source.url` (parity with `_upsert_source`).
    assert "url = COALESCE(NULLIF(source.url, ''), EXCLUDED.url)" in src_inserts[1].sql
    assert "url = EXCLUDED.url" not in src_inserts[1].sql
