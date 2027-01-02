"""A second SubjectAdded is neither a rename nor a lifecycle transition."""
from __future__ import annotations

import json
import unicodedata
from contextlib import closing

import pytest

from tests.test_9078_record_written_by_production_path import (
    _ensure_record_schema,
    _new_tenant,
    _record_db,
    _record_replay_db,
    _seed_tenant,
)
from tortoise.allowance_gate import CacheFoldDenial, cache_fold_denial_scope
from tortoise.entity_visibility import (
    alias_key,
    alias_source_map,
    encode_alias_sources,
    filter_scoped_entity_payload,
)
from tortoise.journal_fold import fold_events, subject_registration_props
from tortoise.lifecycle_vocabulary import read_caller_status
from tortoise.sdk import TortoiseSDK


def _events(birth, mutate):
    def mention(name, alias, source):
        return dict(type="SubjectAdded", id="sub-parity", name=name, canonical_name=name.lower(),
                    aliases=[alias], aliasSources=encode_alias_sources([dict(alias=alias, sources=[source])]),
                    ts="2026-12-01T00:00:00Z")

    first = mention("River", "Brook", "public")
    if birth:
        first["status"] = birth
    events = [first]
    if mutate:
        events.append(dict(type="EntityMutated", id="sub-parity", label="Subject", op="restatus",
                           state={"status": "deprecated"}, ts=first["ts"]))
    last = mention("Ocean", "Sea", "private")
    last["status"] = "live" if mutate else read_caller_status("archived")
    # Ocean is a valid alias of River, even though it is the later name.
    last["aliases"] = ["RIVER", "BROOK", "Legacy", "Sea", "Ocean", "the manager"]
    first["aliases"].append("Legacy")
    last["aliasSources"] = encode_alias_sources([
        {"alias": alias, "sources": ["private"]} for alias in last["aliases"]
    ])
    return [*events, last]


def _check(props, status):
    assert props.get("status") == status
    assert (props["name"], props["canonical_name"]) == ("River", "river")
    assert props["aliases"] == ["Brook", "Legacy", "Sea", "Ocean", "the manager"]
    assert props["_aliasText"] == "Brook Legacy Sea Ocean the manager"
    assert alias_source_map(props["aliasSources"]) == {
        "brook": ["public"], "sea": ["private"], "ocean": ["private"], "manager": ["private"],
    }
    scoped = filter_scoped_entity_payload(props, visible_ids={"public"})
    assert scoped["aliases"] == ["Brook"]
    assert "aliasSources" not in scoped
    assert scoped["_aliasText"] == "Brook"


_cases = pytest.mark.parametrize("birth,mutate,invalid", [
    (None, False, ()), ("live", False, ()), ("live", True, ()),
    *[pytest.param("live", False, (name,), id=label)
      for name, label in [("", "empty"), ("  \t", "whitespace"), (None, "null")]],
])


def _registrations(birth, mutate, invalid):
    events = _events(birth, mutate)
    for name in invalid:
        events.insert(0, dict(events[0], name=name, canonical_name="bogus", status="deprecated",
                              aliases=["Ghost"]))
    return events


@_cases
@pytest.mark.parametrize("reader", ["typed", "graph", "jsonl", "name"])
def test_subject_remention(tmp_path, birth, mutate, invalid, reader):
    events = _registrations(birth, mutate, invalid)
    status = "deprecated" if mutate else birth
    key = ("Subject", "sub-parity")
    if reader == "typed":
        _check(fold_events(events).typed_nodes[key], status)
        return
    with closing(TortoiseSDK(str(tmp_path / "subject.db"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        log = sdk._get_event_log()
        for event in events:
            log.append(event)
        if reader == "graph":
            proj = sdk._get_proj()
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
            rows = proj.g.ro_query("MATCH (s:Subject {id:'sub-parity'}) RETURN properties(s)").result_set
            _check(rows[0][0], status)
            return
        log.mark_cache_skipped()
        if reader == "name":
            assert sdk._lookup_entity_ids_by_name_in_record("Subject", "River") == ([] if mutate else [key[1]])
            assert not sdk._lookup_entity_ids_by_name_in_record("Subject", "Ocean")
        else:
            _check(sdk._lookup_nodes_by_label_in_record([key[1]], labels=("Subject",))[key], status)


@pytest.fixture
def unicode16_compatibility(monkeypatch, birth):
    """Exercise the PG16 version gap even on Python 3.12's Unicode 15 tables."""
    from tortoise.record_projection import _unicode_nfkc_map

    normalize = unicodedata.normalize
    if birth is not None or normalize("NFKC", "\U0001ccd6") == "A":
        yield
        return

    def with_outlined_a(form, text):
        return normalize(form, text.replace("\U0001ccd6", "A") if form == "NFKC" else text)

    monkeypatch.setattr(unicodedata, "normalize", with_outlined_a)
    _unicode_nfkc_map.cache_clear()
    try:
        yield
    finally:
        _unicode_nfkc_map.cache_clear()


@_cases
@pytest.mark.usefixtures("unicode16_compatibility")
@pytest.mark.parametrize("executor", ["replay", "plan"])
def test_postgres_subject_remention(birth, mutate, invalid, executor):
    from tortoise import record_projection, record_serve

    scope = _postgres_scope()
    tenant = (scope["org_id"], scope["graph_id"])
    with closing(_record_replay_db()) as conn:
        def apply(records, start, vectors):
            kwargs = dict(**scope, start_seq=start, derived=vectors)
            if executor == "replay":
                record_projection.replay(records, conn, **kwargs)
            else:
                with conn.cursor() as cur:
                    record_projection._apply_tenant_scope(cur, tenant[0], conn=conn)
                    for statement in record_projection.replay_plan(records, **kwargs):
                        cur.execute(statement.sql, statement.params)

        events = _registrations(birth, mutate, invalid)
        first = events[len(invalid)]
        first["aliases"] += ["River", "BROOK", "  "]
        first["aliasSources"] = encode_alias_sources([
            {"alias": "Brook", "sources": ["public"]}, {"alias": "Ghost", "sources": ["hidden"]},
        ])
        apply(events[:-1], 1, {len(invalid): {"embedding": [1.0, 0.0] + [0.0] * 382}})
        initial = record_serve.read_node(conn, **scope, label="Subject", key="sub-parity")
        assert initial["aliases"] == ["Brook", "Legacy"]
        assert initial["_aliasText"] == "Brook Legacy"
        assert alias_source_map(initial["aliasSources"]) == {"brook": ["public"]}
        # Legacy source records can spell an alias differently from its stored surface.
        with conn.cursor() as cur:
            legacy = {
                "aliases": ["  Brook ", "", "  ", None, 7, "X" * 121, "word " * 9, "Legacy"],
                "aliasSources": '\u00a0\x1c{"Brook":["private"],"The Brook":"public"}\x85\u2003',
            }
            cur.execute("UPDATE public.subject SET props = props || %s::jsonb "
                        "WHERE org_id = %s AND graph_id = %s AND node_key = 'sub-parity'",
                        (json.dumps(legacy), *tenant))
        apply(events[-1:], len(events), {0: {"embedding": [0.0, 1.0] + [0.0] * 382}})
        with conn.cursor() as cur:
            cur.execute("SELECT name, embedding->0, embedding->1 FROM public.subject "
                        "WHERE org_id = %s AND graph_id = %s AND node_key = 'sub-parity'", tenant)
            assert cur.fetchone() == ("River", 1.0, 0.0)
        conn.commit()
        props = record_serve.read_node(conn, **scope, label="Subject", key="sub-parity")
        _check(props, "deprecated" if mutate else birth)
        assert props["aliasSources"] == encode_alias_sources([
            {"alias": a, "sources": ["public" if a == "Brook" else "private"]}
            for a in ["Brook", "Sea", "Ocean", "the manager"]
        ])
        if birth is None:
            events = _cap_events()
            apply(events, 3, {})
            capped = record_serve.read_node(conn, **scope, label="Subject", key="cap")
            assert capped["aliases"] == [f"Brook {i}" for i in range(16)]
            first, last = _unicode_events()
            apply([first, last], 5, {1: {"embedding": [0.0, 1.0] + [0.0] * 382}})
            node = record_serve.read_node(conn, **scope, label="Subject", key="unicode")
            _check_unicode(node)
            with conn.cursor() as cur:
                cur.execute("SELECT embedding FROM public.subject WHERE org_id = %s AND graph_id = %s "
                            "AND node_key = 'unicode'", tenant)
                assert cur.fetchone() == (None,)
            apply([first], 7, {0: {"embedding": [1.0] + [0.0] * 383}})
            with conn.cursor() as cur:
                cur.execute("SELECT embedding->0 FROM public.subject WHERE org_id = %s AND graph_id = %s "
                            "AND node_key = 'unicode'", tenant)
                assert cur.fetchone() == (1.0,)
            apply([first], 8, {0: {"embedding": [0.0, 1.0] + [0.0] * 382}})
            with conn.cursor() as cur:
                cur.execute("SELECT embedding->0, embedding->1 FROM public.subject WHERE org_id = %s AND graph_id = %s "
                            "AND node_key = 'unicode'", tenant)
                assert cur.fetchone() == (0.0, 1.0)

                # A rejected legacy spelling can still own the admitted key's provenance.
                long_alias = "a" * 117
                legacy = {
                    "aliases": ["The " + long_alias, "Acme\u00a0Corp", 7, None],
                    "aliasSources": encode_alias_sources([
                        dict(alias=a, sources=["\tprivate\u00a0"]) for a in [long_alias, "Acme Corp", "7"]
                    ]),
                }
                cur.execute("UPDATE public.subject SET props = props || %s::jsonb "
                            "WHERE org_id = %s AND graph_id = %s AND node_key = 'unicode'",
                            (json.dumps(legacy), *tenant))
            incoming = dict(last, aliases=[long_alias, "Acme Corp", "7"], aliasSources=encode_alias_sources([
                dict(alias=a, sources=["public"]) for a in [long_alias, "Acme Corp", "7"]
            ]))
            apply([incoming], 9, {})
            repaired = record_serve.read_node(conn, **scope, label="Subject", key="unicode")
            # The number 7 is not a spelling and cannot own the new string "7".
            assert filter_scoped_entity_payload(repaired, visible_ids={"public"})["aliases"] == ["7"]
            expected = subject_registration_props(dict(legacy, name=first["name"]), incoming)
            for field in ("aliases", "_aliasText", "aliasSources"):
                assert repaired[field] == expected[field]

            # A rename can leave an old alias equal to the surviving name.
            with conn.cursor() as cur:
                stale = {"aliases": ["River"], "_aliasText": "River"}
                cur.execute("UPDATE public.subject SET props = props || %s::jsonb "
                            "WHERE org_id = %s AND graph_id = %s AND node_key = 'unicode'",
                            (json.dumps(stale), *tenant))
            apply([dict(last, aliases=["River"])], 10, {})
            unchanged = record_serve.read_node(conn, **scope, label="Subject", key="unicode")
            assert unchanged.get("aliases") == ["River"]
            assert unchanged["_aliasText"] == "River"
            assert unchanged["aliasSources"] == repaired["aliasSources"]
            apply([dict(last, aliases=["Unsourced"])], 11, {})
            updated = record_serve.read_node(conn, **scope, label="Subject", key="unicode")
            assert updated["aliases"] == ["Unsourced"]
            assert updated["aliasSources"] == "[]"

            # Older rows could store an empty name. Use the incoming canonical key.
            with conn.cursor() as cur:
                cur.execute("UPDATE public.subject SET name = '', embedding = NULL "
                            "WHERE org_id = %s AND graph_id = %s "
                            "AND node_key = 'unicode'", tenant)
            apply([dict(last, aliases=["Ocean", "New"])], 12, {0: {"embedding": [1.0] + [0.0] * 383}})
            adopted = record_serve.read_node(conn, **scope, label="Subject", key="unicode")
            assert adopted["aliases"] == ["Unsourced", "New"]
            with conn.cursor() as cur:
                cur.execute("SELECT name, embedding FROM public.subject WHERE org_id = %s AND graph_id = %s "
                            "AND node_key = 'unicode'", tenant)
                assert cur.fetchone() == ("", None)

            scoped = list(_scoped_unicode_events())
            apply(scoped, 13, {0: {"embedding": [1.0] + [0.0] * 383},
                               1: {"embedding": [0.0, 1.0] + [0.0] * 382}})
            _check_unicode_scope(record_serve.read_node(conn, **scope, label="Subject", key="scope"))
            with conn.cursor() as cur:
                cur.execute("SELECT embedding->0, embedding->1 FROM public.subject WHERE org_id = %s AND graph_id = %s "
                            "AND node_key = 'scope'", tenant)
                assert cur.fetchone() == (0.0, 1.0)
                # Apply the word limit to a legacy spelling before compatibility normalization.
                cur.execute("UPDATE public.subject SET props = props || %s::jsonb "
                            "WHERE org_id = %s AND graph_id = %s AND node_key = 'scope'",
                            (json.dumps({"aliases": ["➊ " * 9]}), *tenant))
            apply([dict(scoped[0], aliases=["New"])], 15, {0: {"embedding": None}})
            assert record_serve.read_node(conn, **scope, label="Subject", key="scope")["aliases"] == ["New"]
            with conn.cursor() as cur:
                cur.execute("SELECT embedding->0, embedding->1 FROM public.subject WHERE org_id = %s AND graph_id = %s "
                            "AND node_key = 'scope'", tenant)
                assert cur.fetchone() == (0.0, 1.0)
            apply(_scalar_alias_events(), 16, {})
            _check_scalar_alias(record_serve.read_node(conn, **scope, label="Subject", key="scalar"))


@pytest.mark.parametrize("denied", [False, True])
def test_scoped_subject_aliases_survive_rebuild(tmp_path, denied):
    denial = CacheFoldDenial("graph_storage", 3, 2, 1, False, "over cap")
    with closing(TortoiseSDK(str(tmp_path / "alias.db"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        with cache_fold_denial_scope(denial if denied else None):
            for alias in ("Brook", "Sea"):
                sdk._create_entity("Subject", "sub-parity", {"name": "River", "aliases": [alias]}, "SubjectAdded")

        def visible(props):
            return filter_scoped_entity_payload(props, visible_ids={"sub-parity"})["aliases"]

        graph = sdk._get_proj().g
        query = "MATCH (s:Subject {id:'sub-parity'}) RETURN properties(s)"
        rows = graph.ro_query(query).result_set
        if denied:
            assert not rows
        else:
            assert visible(rows[0][0]) == ["Brook", "Sea"]
        props = sdk._lookup_nodes_by_label_in_record(["sub-parity"], labels=("Subject",))
        assert visible(props["Subject", "sub-parity"]) == ["Brook", "Sea"]
        sdk._get_proj().rebuild_all(str(tmp_path), confirm_destructive=True)
        assert visible(graph.ro_query(query).result_set[0][0]) == ["Brook", "Sea"]


def test_repeated_alias_cannot_gain_visibility_from_a_new_source():
    first, last = _events(None, False)
    last["aliases"] = ["BROOK", "Legacy", "Sea"]
    last["aliasSources"] = encode_alias_sources([
        {"alias": alias, "sources": ["private"]} for alias in last["aliases"]
    ])
    props = fold_events([first, last]).typed_nodes["Subject", "sub-parity"]
    assert props["aliases"] == ["Brook", "Legacy", "Sea"]
    assert filter_scoped_entity_payload(props, visible_ids={"private"})["aliases"] == ["Sea"]
    assert filter_scoped_entity_payload(props, visible_ids={"public"})["aliases"] == ["Brook"]


def test_subject_stub_adoption_and_unattached_sources():
    incoming = {"name": "River", "canonical_name": "river", "aliasSources": "[]",
                "_aliasText": "Ghost", "status": "live"}
    patch = subject_registration_props({"id": "stub"}, incoming)
    assert patch == {"name": "River", "canonical_name": "river"}



def _cap_events():
    first = dict(type="SubjectAdded", id="cap", name="Sea", ts="2026-12-01T00:00:00Z")
    return [first, dict(first, name="Ocean", aliases=["sea", *[f"Brook {i}" for i in range(19)]])]


def test_canonical_spelling_does_not_consume_an_alias_slot(tmp_path):
    events = _cap_events()
    expected = [f"Brook {i}" for i in range(16)]
    assert fold_events(events).typed_nodes["Subject", "cap"]["aliases"] == expected
    with closing(TortoiseSDK(str(tmp_path / "cap.db"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        for event in events:
            sdk._get_event_log().append(event)
        proj = sdk._get_proj()
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert proj.g.ro_query("MATCH (s:Subject {id:'cap'}) RETURN s.aliases").result_set == [[expected]]


def test_invalid_subject_has_no_incarnation_or_taxonomy():
    from tortoise.consistency import _fold_journal_entities, _fold_journal_skos
    from tortoise.projection import journal_epistemic_existence, journal_first_materialization

    key = ("Subject", "sub-parity")
    invalid = [dict(type="SubjectAdded", id=key[1], name=name) for name in ("", None, "  \t")]
    assert key not in _fold_journal_entities(invalid)[0]
    assert key not in _fold_journal_skos(invalid)[1]
    events = [*invalid, _events("live", False)[0]]
    assert journal_first_materialization(events)[key] == len(invalid)
    assert journal_epistemic_existence(events)[key] == ([len(invalid)], [])



@pytest.mark.parametrize("writer", ["sdk", "event_api"])
def test_invalid_subject_refused_before_registration(tmp_path, writer):
    from tortoise.api import EventAPI

    with closing(TortoiseSDK(str(tmp_path / "live.db"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        log = sdk._get_event_log()
        api = EventAPI(log, initiated_by="extractor", agent_id="test", projection=sdk._get_proj())
        class Blank(str):
            def strip(self):
                return "River"

        for name in ("  \t", "", None, Blank("   ")):
            with pytest.raises(ValueError):
                if writer == "sdk":
                    sdk.create_entity("subject", name)
                else:
                    api.add_subject(name)
        if writer == "sdk":
            class RenderedName(str):
                def __hash__(self):
                    return 424242

            for props in ({"name": "  "}, {"name": "River", RenderedName("name"): "  "}):
                with pytest.raises(ValueError):
                    sdk.create_entity("subject", "River", props=props)
        assert not [e for e in log.read_all() if e.get("type") == "SubjectAdded"]
        assert not sdk._get_proj().g.ro_query("MATCH (s:Subject) RETURN s").result_set



def _unicode_events():
    return [
        dict(type="SubjectAdded", id="unicode", name=name, aliases=aliases,
             aliasSources=encode_alias_sources([{"alias": a, "sources": [source]} for a in aliases]),
             ts="2026-12-01T00:00:00Z")
        for name, aliases, source in [
            ("\tThe River", ["İstanbul", "A - B", "Acme —", "-X", "Y-", "'", "#_"], "public"),
            ("Ocean", ["istanbul", "B", "Acme", "X", "Y", "River", "’", "_"], "private"),
        ]
    ]


def _check_unicode(props):
    assert props["aliases"] == ["İstanbul", "A - B", "Acme —", "-X", "Y-", "'", "#_", "istanbul", "X", "Y"]
    assert alias_source_map(props["aliasSources"]) == {
        **{key: ["public"] for key in ["i\u0307stanbul", "b", "acme", "-x", "y-", "'", "_"]},
        **{key: ["private"] for key in ["istanbul", "x", "y"]},
    }


@pytest.mark.parametrize("defer", [False, True])
def test_graph_embedding_follows_stored_subject_name(tmp_path, monkeypatch, defer):
    from tortoise.projection import entities

    monkeypatch.setattr(entities, "_derived_mirror_required", lambda *a, **kw: True)
    monkeypatch.setattr(entities, "_defer_derived_embedding_allowed", lambda name: defer and name == "Ocean")
    submitted = []

    def decline(proj, **kwargs):
        submitted.append(kwargs["text"])
        return False

    monkeypatch.setattr(entities, "_submit_deferred_entity_embedding", decline)
    monkeypatch.setattr("tortoise.derived_embedding.encode", lambda text, *a, **kw:
                        ([1.0, 0.0] if text == events[0]["name"] else [0.0, 1.0]) + [0.0] * 382)
    events = _unicode_events()
    _check_unicode(fold_events(events).typed_nodes["Subject", "unicode"])
    with closing(TortoiseSDK(str(tmp_path / "vector.db"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        proj = sdk._get_proj()
        for event in events:
            sdk._apply_and_journal(proj, event)
        for rebuild in (False, True):
            if rebuild:
                proj.rebuild_all(str(tmp_path), confirm_destructive=True)
            props, vector = proj.g.ro_query(
                "MATCH (s:Subject {id:'unicode'}) RETURN properties(s), s.embedding").result_set[0]
            _check_unicode(props)
            assert (props["name"], *list(vector)[:2]) == (events[0]["name"], 1.0, 0.0)
            assert not submitted


def _scoped_unicode_events():
    pairs = [
        ("Team ➊.", "Team ➊"), ("Group Ⅱ.", "Group II"), ("Room ².", "Room 2"),
        ("The\u00a0東.", "東"), ("Cafe\u0301.", "Café"), ("#➋", "➋"),
        ("-➌.", "-➌"), ("➍-", "#➍-"), ("𐐀.", "𐐨"), ("!!!", "!!!"), ("🌊", "🌊"),
        # Unicode 16 introduced a compatibility letter, a combining class and a composition.
        *((s, unicodedata.normalize("NFKC", s)) for s in (
            "Block \U0001ccd6", "q\u0301\U000113ce", "\U000105d2\u0307",
        )),
    ]
    for source, aliases in zip(("first", "second"), zip(*pairs, strict=True), strict=True):
        yield dict(type="SubjectAdded", id="scope", name="River", aliases=list(aliases),
                   aliasSources=encode_alias_sources([dict(alias=a, sources=[source]) for a in aliases]),
                   ts="2026-12-01T00:00:00Z")


def _check_unicode_scope(props):
    expected = next(_scoped_unicode_events())["aliases"]
    assert props["aliases"] == [a.replace("\u00a0", " ") for a in expected]
    assert filter_scoped_entity_payload(props, visible_ids={"first"})["aliases"] == props["aliases"]
    assert filter_scoped_entity_payload(props, visible_ids={"second"})["aliases"] == []


def _scalar_alias_events():
    first = dict(type="SubjectAdded", id="scalar", name="River", ts="2026-12-01T00:00:00Z")
    return [
        first,
        dict(type="EntityMutated", id="scalar", label="Subject", op="revise",
             state={"aliases": 7}, ts=first["ts"]),
        dict(first, aliases=["Brook"], aliasSources=encode_alias_sources([
            dict(alias="Brook", sources=["first"]),
        ])),
    ]


def _check_scalar_alias(props):
    assert props["aliases"] == ["Brook"]
    assert props["_aliasText"] == "Brook"
    assert alias_source_map(props["aliasSources"]) == {"brook": ["first"]}


@pytest.mark.parametrize("records,check", [
    (_scoped_unicode_events, _check_unicode_scope), (_scalar_alias_events, _check_scalar_alias),
])
def test_unicode_alias_scope(tmp_path, records, check):
    _check_python_readers(tmp_path, list(records()), check)


@pytest.mark.parametrize("aliases,encoded,expected", [
    pytest.param(7, '{"Brook":["public"]}', {}, id="orphan"),
    pytest.param(["Brook"], '{"Brook":["x"],"The Brook":["private"],"Brook":["public"]}',
                 {"brook": ["private"]}, id="duplicate"),
    pytest.param(["Brook"], r'{"Brook":["public"],"\u0042rook":["private"]}',
                 {"brook": ["private"]}, id="duplicate-value"),
    pytest.param(["Brook", "Sea"], r'{"Brook":["public","\u0000"],"Sea":["public"],"\ud800":["x"]}',
                 {"brook": [], "sea": ["public"]}, id="nul"),
    pytest.param(["Brook", "Sea"], r'[{"alias":"Brook","sources":["\udfff"]},'
                 r'{"alias":"Sea","sources":["public"]},{"alias":"\u0000","sources":["x"]}]',
                 {"brook": [], "sea": ["public"]}, id="surrogate"),
    pytest.param(["Brook", "Sea"], r'{"Brook":["\ud83c\udf0a","\\u0000"],"Sea":["public"]}',
                 {"brook": ["🌊", r"\u0000"], "sea": ["public"]}, id="escaped"),
    pytest.param(["Brook", "Sea"], r'{"Other":["\ud800"],"Brook":["private"],"Sea":["","public"]}',
                 {"brook": ["private"], "sea": ["public"]}, id="unrelated"),
    pytest.param(["Ｂrook"], '{"Brook":["private"]}', {"brook": ["private"]}, id="stored-unicode"),
])
@pytest.mark.parametrize("backend", ["python", "postgres"])
def test_legacy_alias_provenance(tmp_path, aliases, encoded, expected, backend):
    first, revise, last = _scalar_alias_events()
    revise["state"] = {"aliases": aliases, "aliasSources": encoded}
    last["aliasSources"] = "[]"
    events = [first, revise, last]

    def check(props):
        spellings = aliases if isinstance(aliases, list) else ["Brook"]
        assert props["aliases"] == spellings
        assert props["aliasSources"] == encode_alias_sources([
            dict(alias=alias, sources=expected[alias_key(alias)])
            for alias in spellings if alias_key(alias) in expected
        ])
        visible = filter_scoped_entity_payload(props, visible_ids={"public"})
        assert visible["aliases"] == (["Sea"] if "sea" in expected else [])

    if backend == "python":
        _check_python_readers(tmp_path, events, check)
        return

    from tortoise import record_projection, record_serve

    scope = _postgres_scope()
    with closing(_record_replay_db()) as conn:
        record_projection.replay(events, conn, **scope)
        check(record_serve.read_node(conn, **scope, label="Subject", key=first["id"]))


@pytest.mark.parametrize("restate", [False, True])
def test_registration_by_previous_alias(tmp_path, restate):
    from tortoise import record_projection, record_serve

    first = dict(type="SubjectAdded", id="holder", name="Ann", ts="2026-12-01T00:00:00Z",
                 aliases=["annie", "Other"], aliasSources=encode_alias_sources([
                     dict(alias="annie", sources=["private"]), dict(alias="Other", sources=["public"]),
                 ]))
    last = dict(first, name="Annie", aliases=["ANN", "New"] + (["ANNIE"] if restate else []),
                aliasSources=encode_alias_sources([
                    dict(alias="New", sources=["public"]), dict(alias="ANNIE", sources=["public"]),
                ]))
    events = [first, last]

    def check(props):
        expected = (["annie"] if restate else []) + ["Other", "New"]
        assert props["name"] == "Ann"
        assert props["aliases"] == expected
        assert props["_aliasText"] == " ".join(expected)
        assert alias_source_map(props["aliasSources"]) == {
            alias_key(a): ["private" if a == "annie" else "public"] for a in expected
        }
        assert filter_scoped_entity_payload(props, visible_ids={"public"})["aliases"] == ["Other", "New"]

    _check_python_readers(tmp_path, events, check)
    scope = _postgres_scope()
    with closing(_record_replay_db()) as conn:
        record_projection.replay(events, conn, **scope)
        check(record_serve.read_node(conn, **scope, label="Subject", key="holder"))


def test_retire_final_subject_alias(tmp_path):
    from tortoise import record_projection, record_serve
    from tortoise.exceptions import BundleValidationError

    first = dict(type="SubjectAdded", id="holder", name="Ann", canonical_name="ann",
                 ts="2026-12-01T00:00:00Z", aliases=["annie"],
                 aliasSources=encode_alias_sources([dict(alias="annie", sources=["private"])]))
    events = [first, dict(first, name="Annie", aliases=[]),
              dict(first, name="Annie", aliases=["ANN"])]

    def check(props):
        assert props["name"] == "Ann"
        assert (props["aliases"], props["_aliasText"], props["aliasSources"]) == ([], "", "[]")

    holder_path = tmp_path / "bundle"
    holder_path.mkdir()
    with closing(TortoiseSDK(str(holder_path / "holder.db"), event_log_path=str(holder_path / "holder.jsonl"))) as sdk:
        sdk._create_entity("Subject", "holder", {"name": "Ann", "aliases": ["annie"]}, "SubjectAdded")
        bundle = {"entities": [
            dict(type="subject", name="Annie", aliases=["ANN"]),
            dict(type="subject", name="Chair", subjectKind="role", roleHolder="Annie"),
        ]}
        with pytest.raises(BundleValidationError, match="matches no live"):
            sdk._ingest(bundle)

    _check_python_readers(tmp_path, events, check)
    scope = _postgres_scope()
    with closing(_record_replay_db()) as conn:
        record_projection.replay(events, conn, **scope)
        check(record_serve.read_node(conn, **scope, label="Subject", key="holder"))


def _postgres_scope():
    tenant = _new_tenant()
    with closing(_record_db()) as admin:
        _ensure_record_schema(admin)
        _seed_tenant(admin, tenant)
    return dict(org_id=tenant[0], graph_id=tenant[1])


def test_ascii_registration_replay_budget():
    from time import perf_counter

    from tortoise import record_projection, record_serve

    scope = _postgres_scope()
    events = [_scalar_alias_events()[-1]] * 100
    with closing(_record_replay_db()) as conn, conn.cursor() as cur:
        start = perf_counter()
        record_projection.replay(events, conn, **scope)
        elapsed = perf_counter() - start
        plan = record_projection.replay_plan(events, **scope)
        size = sum(len(cur.mogrify(s.sql, s.params)) for s in plan)
        _check_scalar_alias(record_serve.read_node(conn, **scope, label="Subject", key="scalar"))
        print(f"100 registrations: {size:,} bytes in {elapsed:.3f}s")
        # Allow for slower CI hosts while catching per-row Unicode table parsing.
        assert size < 4_000_000
        assert elapsed < 4.0


def _check_python_readers(tmp_path, events, check):
    key = ("Subject", events[0]["id"])
    check(fold_events(events).typed_nodes[key])
    with closing(TortoiseSDK(str(tmp_path / "scope.db"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        for event in events:
            sdk._get_event_log().append(event)
        proj = sdk._get_proj()
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        rows = proj.g.ro_query("MATCH (s:Subject {id:$id}) RETURN properties(s)", {"id": key[1]}).result_set
        check(rows[0][0])
        sdk._get_event_log().mark_cache_skipped()
        check(sdk._lookup_nodes_by_label_in_record([key[1]], labels=("Subject",))[key])


@pytest.mark.parametrize("denied", [False, True])
@pytest.mark.parametrize("established,second,refresh,expected_kind", [
    (False, "Ocean", True, None),
    (False, "River", True, "river"),
    (True, "Ocean", True, "river"),
    (True, "River", True, "other"),
    (True, "River", False, "river"),
])
def test_subject_vector_survives_remention(
    tmp_path, monkeypatch, denied, established, second, refresh, expected_kind,
):
    from tortoise.projection import entities

    river = [1.0, 0.0] + [0.0] * 382
    other = [0.0, 1.0] + [0.0] * 382
    first_vector = river if established else None
    next_vector = None if not refresh else (river if not established and second == "River" else other)
    expected = {"river": river, "other": other, None: None}[expected_kind]
    events = [dict(type="SubjectAdded", id="vector", name=name, embedding=vector)
              for name, vector in [("River", first_vector), (second, next_vector)]]
    monkeypatch.setattr(entities, "_derived_mirror_required", lambda *a, **kw: True)
    monkeypatch.setattr(entities, "_defer_derived_embedding_allowed", lambda name: False)
    vectors = iter([first_vector, next_vector])
    monkeypatch.setattr("tortoise.derived_embedding.encode", lambda *a, **kw: next(vectors))
    denial = CacheFoldDenial("graph_storage", 3, 2, 1, False, "over cap")
    with closing(TortoiseSDK(str(tmp_path / "vector.db"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        proj = sdk._get_proj()
        with cache_fold_denial_scope(denial if denied else None):
            for event in events:
                sdk._apply_and_journal(proj, event)
        query = "MATCH (s:Subject {id:'vector'}) RETURN s.name, s.embedding"
        if denied:
            assert not proj.g.ro_query(query).result_set
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        name, vector = proj.g.ro_query(query).result_set[0]
        assert list(vectors) == []
        assert (name, list(vector) if vector is not None else None) == ("River", expected)
        key = ("Subject", "vector")
        flat = sdk._lookup_nodes_by_label_in_record(["vector"], labels=("Subject",))[key]
        typed = fold_events(sdk._get_event_log().read_all()).typed_nodes[key]
        for props in (flat, typed):
            assert (props["name"], props.get("embedding")) == ("River", expected)


def test_only_nameless_stubs_adopt_the_registration_vector(tmp_path, monkeypatch):
    from tortoise.projection import entities

    vector = [1.0] + [0.0] * 383
    monkeypatch.setattr(entities, "_derived_mirror_required", lambda *a, **kw: True)
    monkeypatch.setattr(entities, "_defer_derived_embedding_allowed", lambda name: False)
    monkeypatch.setattr("tortoise.derived_embedding.encode", lambda *a, **kw: vector)
    with closing(TortoiseSDK(str(tmp_path / "stub.db"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        proj = sdk._get_proj()
        for key, old_name in (("stub", None), ("legacy", "")):
            proj.g.query("CREATE (:Subject {id:$id, name:$name})", params={"id": key, "name": old_name})
            event = dict(type="SubjectAdded", id=key, name="River", embedding=vector)
            sdk._apply_and_journal(proj, event)
            name, stored = proj.g.ro_query(
                "MATCH (s:Subject {id:$id}) RETURN s.name, s.embedding", params={"id": key},
            ).result_set[0]
            expected = ("River", vector) if old_name is None else ("", None)
            patch = subject_registration_props({"name": old_name}, event)
            assert (patch.get("name", old_name), patch.get("embedding")) == expected
            assert (name, list(stored) if stored is not None else None) == expected


def test_subject_remention_embedding_overwrite_parity(tmp_path, monkeypatch):
    """Same-name SubjectAdded refreshes vectors without regressing #17886 parity."""
    import hashlib
    import math

    import numpy as np

    from tortoise import record_projection
    from tortoise.embeddings import EMBEDDING_DIM
    from tortoise.projection import entities

    def unit_vec(tag: str) -> list[float]:
        raw = hashlib.sha256(f"tortoise-17886-{tag}".encode()).digest()
        buf = (raw * (EMBEDDING_DIM // len(raw) + 1))[:EMBEDDING_DIM]
        vec = [(byte / 255.0) - 0.5 for byte in buf]
        norm = math.sqrt(sum(x * x for x in vec))
        return [x / norm for x in vec]

    vec0 = unit_vec("0")
    vec_rejected = unit_vec("rejected")
    vec1 = unit_vec("1")
    events = [
        dict(type="SubjectAdded", id="sub-vec-parity", name="River", canonical_name="river",
             subject_kind="org", aliases=["Brook"],
             aliasSources=encode_alias_sources([dict(alias="Brook", sources=["public"])]),
             embedding=vec0, ts="2026-12-01T00:00:00Z"),
        dict(type="SubjectAdded", id="sub-vec-parity", name="Ocean", canonical_name="ocean",
             status=read_caller_status("archived"), aliases=["Sea", "BROOK"],
             aliasSources=encode_alias_sources([
                 dict(alias="Sea", sources=["private"]),
                 dict(alias="BROOK", sources=["private"]),
             ]),
             embedding=vec_rejected, ts="2026-12-01T00:00:01Z"),
        dict(type="SubjectAdded", id="sub-vec-parity", name="River",
             aliases=["Delta"],
             aliasSources=encode_alias_sources([dict(alias="Delta", sources=["public"])]),
             embedding=vec1, ts="2026-12-01T00:00:02Z"),
        dict(type="SubjectAdded", id="sub-vec-parity", name="River",
             aliases=["Creek"],
             aliasSources=encode_alias_sources([dict(alias="Creek", sources=["public"])]),
             embedding=None, ts="2026-12-01T00:00:03Z"),
    ]
    sequence = [vec0, vec_rejected, vec1, None]
    monkeypatch.setattr(entities, "_derived_mirror_required", lambda *a, **kw: True)
    monkeypatch.setattr(entities, "_defer_derived_embedding_allowed", lambda name: False)
    idx = {"n": 0}

    def encode(*args, **kwargs):
        value = sequence[idx["n"]]
        idx["n"] += 1
        return None if value is None else list(value)

    monkeypatch.setattr("tortoise.derived_embedding.encode", encode)

    def check_parity(props, *, label: str, expected_vec: list[float], kind_key: str) -> None:
        assert props["name"] == "River", label
        assert props["canonical_name"] == "river", label
        assert props.get("status") is None, label
        assert props.get(kind_key) == "org", label
        assert props["aliases"] == ["Brook", "Sea", "Delta", "Creek"], label
        assert alias_source_map(props["aliasSources"]) == {
            "brook": ["public"],
            "sea": ["private"],
            "delta": ["public"],
            "creek": ["public"],
        }, label
        assert filter_scoped_entity_payload(props, visible_ids={"public"})["aliases"] == [
            "Brook", "Delta", "Creek",
        ], label
        assert filter_scoped_entity_payload(props, visible_ids={"private"})["aliases"] == [
            "Sea",
        ], label
        np.testing.assert_allclose(
            np.asarray(props["embedding"], dtype=float),
            np.asarray(expected_vec, dtype=float),
            rtol=1e-5, atol=1e-6,
            err_msg=f"{label} embedding did not match expected vector",
        )

    plan = record_projection.replay_plan(
        [events[2]], org_id="org", graph_id="graph", derived={0: {"embedding": vec1}},
    )
    assert any(
        "WHEN subject.name IS NULL OR subject.name = EXCLUDED.name "
        "THEN COALESCE(EXCLUDED.embedding, subject.embedding) "
        "ELSE subject.embedding END" in stmt.sql
        for stmt in plan
    ), "SubjectAdded replay_plan must refresh same-name embeddings and preserve on NULL"

    key = ("Subject", "sub-vec-parity")
    with closing(TortoiseSDK(str(tmp_path / "parity.db"),
                             event_log_path=str(tmp_path / "events.jsonl"))) as sdk:
        proj = sdk._get_proj()
        for i, event in enumerate(events):
            sdk._apply_and_journal(proj, event)
            if i == 1:
                stored_after_mismatch = proj.g.ro_query(
                    "MATCH (s:Subject {id:'sub-vec-parity'}) RETURN s.name, s.embedding",
                ).result_set[0]
                assert stored_after_mismatch[0] == "River"
                np.testing.assert_allclose(
                    np.asarray(stored_after_mismatch[1], dtype=float),
                    np.asarray(vec0, dtype=float),
                    rtol=1e-5, atol=1e-6,
                )
        assert idx["n"] == len(sequence)
        live_props = proj.g.ro_query(
            "MATCH (s:Subject {id:'sub-vec-parity'}) RETURN properties(s)",
        ).result_set[0][0]
        check_parity(live_props, label="falkordb-live", expected_vec=vec1, kind_key="subjectKind")

        idx["n"] = 0
        proj.rebuild_all(str(tmp_path), confirm_destructive=True)
        assert idx["n"] == len(sequence)
        rebuilt_props = proj.g.ro_query(
            "MATCH (s:Subject {id:'sub-vec-parity'}) RETURN properties(s)",
        ).result_set[0][0]
        check_parity(rebuilt_props, label="falkordb-rebuild", expected_vec=vec1, kind_key="subjectKind")

        flat = sdk._lookup_nodes_by_label_in_record(["sub-vec-parity"], labels=("Subject",))[key]
        check_parity(flat, label="jsonl-node", expected_vec=vec1, kind_key="subject_kind")
        typed = fold_events(sdk._get_event_log().read_all()).typed_nodes[key]
        check_parity(typed, label="journal-fold", expected_vec=vec1, kind_key="subject_kind")
