"""#388: connector Source materialization — projection choke point, idempotency,
mining regression, provenance chain, EP neutrality, list_sources regression.

Embedded real-path suite (no Docker) — applies GitHub/Linear/Slack-shaped
EventRecorded dicts through the same `proj.apply` → `_upsert_event` choke point
the connectors use, then asserts graph shape via raw Cypher + SDK consumers.
"""
from __future__ import annotations

import os
import sys
import tempfile
from contextlib import contextmanager

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from tortoise.sdk import TortoiseSDK

FRESH = "2024-01-01T00:00:00+00:00"

GH_URL = "https://github.com/test/repo/issues/42"


@contextmanager
def fresh_sdk():
    db_path = os.path.join(tempfile.mkdtemp(prefix="tt_connsrc_"), "test.db")
    sdk = TortoiseSDK(db_path)
    try:
        yield sdk
    finally:
        try:  # noqa: SIM105
            sdk.close()
        except Exception:
            pass


def _count(proj, label: str, **props) -> int:
    """Count nodes with a label + optional property constraints."""
    if props:
        where = " AND ".join(f"n.{k} = ${k}" for k in props)
        r = proj.g.query(
            f"MATCH (n:{label}) WHERE {where} RETURN count(n)",
            params={**props},
        )
    else:
        r = proj.g.query(f"MATCH (n:{label}) RETURN count(n)")
    return int(r.result_set[0][0])


def _edge_count(proj, a_label: str, a_prop: str, a_val: str,
                rel: str, b_label: str, b_prop: str, b_val: str) -> int:
    r = proj.g.query(
        f"MATCH (a:{a_label} {{{a_prop}: $av}})-[:{rel}]->"
        f"(b:{b_label} {{{b_prop}: $bv}}) RETURN count(*)",
        params={"av": a_val, "bv": b_val},
    )
    return int(r.result_set[0][0])


# ── Connector-shaped EventRecorded builders ─────────────────────────

def gh_issue_event(**over) -> dict:
    ev = {
        "type": "EventRecorded",
        "eventId": "github-issue-test/repo-42",
        "eventKind": "github.issue.open",
        "subject": "issue:test/repo#42",
        "object": "Fix login bug",
        "startedAt": "2026-07-10T10:00:00Z",
        "endedAt": None,
        "source": "github:test/repo",
        "sourceUrl": GH_URL,
        "sourceKind": "github_issue",
        "participants": [],
    }
    ev.update(over)
    return ev


def gh_pr_event(**over) -> dict:
    ev = gh_issue_event(
        eventId="github-pr-test/repo-7",
        eventKind="github.pr.open",
        subject="pr:test/repo#7",
        sourceUrl="https://github.com/test/repo/pull/7",
        sourceKind="github_pr",
    )
    ev.update(over)
    return ev


def linear_issue_event(**over) -> dict:
    ev = {
        "type": "EventRecorded",
        "eventId": "linear-issue-TEAM-42",
        "eventKind": "linear.issue.in_progress",
        "subject": "issue:linear:TEAM-42",
        "object": "Fix login flow",
        "startedAt": "2026-07-15T10:00:00Z",
        "endedAt": None,
        "source": "linear:TEAM",
        "sourceUrl": "https://linear.app/test/issue/TEAM-42",
        "sourceKind": "linear_card",
        "participants": [],
    }
    ev.update(over)
    return ev


def linear_cycle_event(**over) -> dict:
    ev = {
        "type": "EventRecorded",
        "eventId": "linear-cycle-ENG-5",
        "eventKind": "linear.cycle.active",
        "subject": "cycle:linear:ENG#5",
        "object": "Sprint 5",
        "startedAt": "2026-07-01T00:00:00Z",
        "endedAt": None,
        "source": "linear:ENG",
        "sourceUrl": "linear:ENG",  # container-level fallback (no web URL)
        "sourceKind": "linear_cycle",
        "participants": [],
    }
    ev.update(over)
    return ev


def slack_event(**over) -> dict:
    ev = {
        "type": "EventRecorded",
        "eventId": "slack-msg-C01-1690000000-123456",
        "eventKind": "slack.message",
        "subject": "slack:C01:U01",
        "object": "Hello world",
        "startedAt": "2023-07-22T14:26:40.123456+00:00",
        "endedAt": None,
        "source": "slack:C01",
        "sourceUrl": "https://ws.slack.com/archives/C01/p1690000000.123456",
        "sourceKind": "slack_message",
        "participants": ["U01"],
    }
    ev.update(over)
    return ev


# ═══════════════════════════════════════════════════════════════════════
# Choke-point materialization
# ═══════════════════════════════════════════════════════════════════════

class TestChokePointMaterialization:
    def test_github_issue_event_creates_one_source_with_references(self):
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(gh_issue_event())
            assert _count(proj, "Source") == 1
            rows = proj.g.query("MATCH (s:Source) RETURN s.url, s.sourceKind").result_set
            assert rows[0][0] == GH_URL
            assert rows[0][1] == "github_issue"
            assert _edge_count(proj, "Source", "url", GH_URL,
                               "references", "Event", "eventId",
                               "github-issue-test/repo-42") == 1

    def test_github_pr_event_materializes_with_pr_kind(self):
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(gh_pr_event())
            rows = proj.g.query("MATCH (s:Source) RETURN s.sourceKind").result_set
            assert rows[0][0] == "github_pr"  # NOT github_issue (#388 fix)

    def test_linear_issue_event_materializes(self):
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(linear_issue_event())
            rows = proj.g.query(
                "MATCH (s:Source) RETURN s.url, s.sourceKind"
            ).result_set
            assert rows[0][0] == "https://linear.app/test/issue/TEAM-42"
            assert rows[0][1] == "linear_card"

    def test_linear_cycle_event_materializes_with_fallback_key(self):
        """Cycles have no web URL — the Source keys on the container-level
        `linear:{team_key}` string and carries sourceKind linear_cycle."""
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(linear_cycle_event())
            rows = proj.g.query(
                "MATCH (s:Source) RETURN s.url, s.sourceKind"
            ).result_set
            assert rows[0][0] == "linear:ENG"
            assert rows[0][1] == "linear_cycle"

    def test_linear_cycle_event_without_source_url_materializes_via_kind_leg(self):
        """conf-55 regression: linear_cycle is in _CONNECTOR_SOURCE_KINDS, so a
        cycle event MISSING sourceUrl still materializes a Source through the
        kind leg alone (belt-and-suspenders next to the URL leg)."""
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(linear_cycle_event(sourceUrl=None))  # kind leg only
            assert _count(proj, "Source") == 1
            rows = proj.g.query(
                "MATCH (s:Source) RETURN s.url, s.sourceKind"
            ).result_set
            assert rows[0][0] == "linear:ENG"
            assert rows[0][1] == "linear_cycle"

    def test_slack_event_with_permalink_materializes(self):
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(slack_event())
            rows = proj.g.query(
                "MATCH (s:Source) RETURN s.url, s.sourceKind"
            ).result_set
            assert rows[0][0] == "https://ws.slack.com/archives/C01/p1690000000.123456"
            assert rows[0][1] == "slack_message"

    def test_slack_event_without_permalink_falls_back_to_channel(self):
        """Permalink failure → no sourceUrl → Source keys on `slack:{channel}`."""
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(slack_event(sourceUrl=None))  # explicit None → absent
            rows = proj.g.query("MATCH (s:Source) RETURN s.url").result_set
            assert rows[0][0] == "slack:C01"
            assert _count(proj, "Source") == 1

    def test_sourceUrl_alone_gate_fires(self):
        """An explicit sourceUrl materializes even with an unregistered kind
        (the linear_cycle path relies on this leg)."""
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(gh_issue_event(sourceKind="mystery_kind"))
            assert _count(proj, "Source") == 1
            rows = proj.g.query("MATCH (s:Source) RETURN s.sourceKind").result_set
            assert rows[0][0] == "mystery_kind"

    def test_fallback_source_superseded_when_real_url_appears(self):
        """conf-62: a fallback-key materialization (`slack:C01`) predates the
        real permalink; re-materializing the SAME event at the real URL must
        remove the superseded references edge and delete the now-orphaned
        fallback Source (duplicated provenance entries otherwise)."""
        PERMALINK = "https://ws.slack.com/archives/C01/p1690000000.123456"
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            # First poll: no permalink → fallback key on the channel container.
            proj.apply(slack_event(sourceUrl=None))
            assert _count(proj, "Source") == 1
            assert _edge_count(proj, "Source", "url", "slack:C01",
                               "references", "Event", "eventId",
                               "slack-msg-C01-1690000000-123456") == 1
            # Later poll resolves the real permalink for the SAME event.
            proj.apply(slack_event())
            assert _count(proj, "Source") == 1  # orphaned fallback node deleted
            rows = proj.g.query("MATCH (s:Source) RETURN s.url").result_set
            assert rows[0][0] == PERMALINK
            assert _edge_count(proj, "Source", "url", PERMALINK,
                               "references", "Event", "eventId",
                               "slack-msg-C01-1690000000-123456") == 1
            # the superseded edge is gone (single provenance entry)
            assert _edge_count(proj, "Source", "url", "slack:C01",
                               "references", "Event", "eventId",
                               "slack-msg-C01-1690000000-123456") == 0

    def test_shared_fallback_source_survives_supersession(self):
        """conf-62 guard: a fallback Source shared by OTHER events (or
        extractedFrom by Points) keeps its node — only the superseded edge to
        the re-materialized event is removed; once the LAST reference is
        superseded the orphan is deleted."""
        PERMALINK_A = "https://ws.slack.com/archives/C01/p1690000000.111111"
        PERMALINK_B = "https://ws.slack.com/archives/C01/p1690000000.222222"
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            # Two events share the channel fallback key (both no permalink).
            proj.apply(slack_event(
                eventId="slack-msg-C01-1690000000-111111", sourceUrl=None))
            proj.apply(slack_event(
                eventId="slack-msg-C01-1690000000-222222", sourceUrl=None))
            assert _count(proj, "Source") == 1  # single slack:C01
            # Event A gets a permalink → edge A superseded, node survives (B).
            proj.apply(slack_event(
                eventId="slack-msg-C01-1690000000-111111", sourceUrl=PERMALINK_A))
            assert _count(proj, "Source") == 2  # slack:C01 + permalink A
            assert _edge_count(proj, "Source", "url", "slack:C01",
                               "references", "Event", "eventId",
                               "slack-msg-C01-1690000000-111111") == 0
            assert _edge_count(proj, "Source", "url", "slack:C01",
                               "references", "Event", "eventId",
                               "slack-msg-C01-1690000000-222222") == 1
            # Event B too → slack:C01 now orphaned → fully deleted.
            proj.apply(slack_event(
                eventId="slack-msg-C01-1690000000-222222", sourceUrl=PERMALINK_B))
            assert _count(proj, "Source") == 2  # both permalinks, fallback gone
            for u in (PERMALINK_A, PERMALINK_B):
                assert _count(proj, "Source", url=u) == 1

            # An explicit classification stays with its channel, even when
            # the custom Concept is unavailable and no other Event needs it.
            event_id = "slack-msg-C02-1690000000-333333"
            channel = "slack:C02"
            url = "https://ws.slack.com/archives/C02/p1690000000.333333"
            proj.apply(slack_event(eventId=event_id, source=channel, sourceUrl=None))
            channel_id, = proj.g.query(
                "MATCH (s:Source {url: $channel}) RETURN s.id", params={"channel": channel},
            ).result_set[0]
            proj.apply({"type": "EntityKindSet", "entityLabel": "Source", "entityId": channel_id,
                        "kindConceptId": "custom:unseeded"})
            proj.apply(slack_event(eventId=event_id, source=channel, sourceUrl=url))
            assert _count(proj, "Source", id=channel_id, kindConceptId="custom:unseeded") == 1
            assert proj.g.query(
                "MATCH (s:Source)-[:references]->(:Event {eventId: $event}) RETURN s.url",
                params={"event": event_id},
            ).result_set == [[url]]

            # Registering a channel adopts the existing fallback identity.
            # Its trust and deletion state belong to the channel alone.
            registered = "slack-msg-C03-1690000000-444444"
            channel = "slack:C03"
            url = "https://ws.slack.com/archives/C03/p1690000000.444444"
            proj.apply(slack_event(eventId=registered, source=channel, sourceUrl=None))
            sdk.register_source(channel, "slack_message", tier="T3", raw_state="deleted")
            proj.apply(slack_event(eventId=registered, source=channel, sourceUrl=url))
            assert _count(proj, "Source", url=channel, credibilityTier="T3", rawState="deleted") == 1
            assert proj.g.query(
                "MATCH (s:Source)-[:references]->(:Event {eventId:$eid}) "
                "RETURN s.url, s.credibilityTier, s.rawState",
                params={"eid": registered},
            ).result_set == [[url, None, None]]

            # A trust update can predate registration metadata. The trust
            # applies to the channel, never to a message posted there.
            channel = "slack:C04"
            url = "https://ws.slack.com/archives/C04/p1690000000.555555"
            trusted = "slack-msg-C04-1690000000-555555"
            proj.apply(slack_event(eventId=trusted, source=channel, sourceUrl=None))
            sdk.manage_source_trust(channel, tier="T3")
            proj.apply(slack_event(eventId=trusted, source=channel, sourceUrl=url))
            assert _count(proj, "Source", url=channel, credibilityTier="T3") == 1
            assert proj.g.query(
                "MATCH (s:Source)-[:references]->(:Event {eventId:$eid}) "
                "RETURN s.url, s.credibilityTier",
                params={"eid": trusted},
            ).result_set == [[url, None]]

    @pytest.mark.parametrize("original", ["slack:C01", slack_event()["sourceUrl"]])
    def test_permalink_preserves_channel_ownership_on_replay(self, tmp_path, original):
        """First registration adopts the connector Source, even with unchanged fields."""
        import json

        journal = tmp_path / "events.jsonl"
        sdk = TortoiseSDK(str(tmp_path / "channel.db"), event_log_path=str(journal))
        try:
            proj = sdk._get_proj()
            first = slack_event(sourceUrl=None) if original == "slack:C01" else slack_event()
            later = slack_event(sourceUrl="https://example.org/new")
            sdk._apply_and_journal(proj, first)
            for _ in range(2):
                sdk.register_source(original, "slack_message")
                records = [json.loads(row) for row in journal.read_text().splitlines()]
                assert [row["type"] for row in records if row["type"] in
                        ("SourceCreated", "SourceVersioned")] == ["SourceCreated"]
            sdk._apply_and_journal(proj, later)

            def owners():
                return proj.g.query(
                    "MATCH (s:Source) WHERE s.url IN $urls "
                    "OPTIONAL MATCH (s)-[:references]->(e:Event) "
                    "RETURN s.url, s.id, e.eventId ORDER BY s.url",
                    params={"urls": [original, later["sourceUrl"]]},
                ).result_set

            live = owners()
            assert [(url, eid) for url, _, eid in live] == sorted([
                (original, None), (later["sourceUrl"], later["eventId"]),
            ])

            # An unusable container must not interrupt permalink recovery or
            # prevent restoration of subsequent records.
            with journal.open("a") as stream:
                for eid, channel in (("bad-container", "slack:" + chr(0xd800)), ("later", "slack:C02")):
                    stream.write(json.dumps(slack_event(
                        eventId=eid, source=channel, sourceUrl=f"https://example.com/{eid}",
                    )) + "\n")
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
            assert owners() == live
            for eid in ("bad-container", "later"):
                assert _edge_count(proj, "Source", "url", f"https://example.com/{eid}",
                                   "references", "Event", "eventId", eid) == 1
        finally:
            sdk.close()

    def test_registration_survives_permalink_during_classification(self, monkeypatch):
        """A poll during registration must leave the untiered channel's state intact."""
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(slack_event(sourceUrl=None))
            sync = proj._sync_entity_kind_concept_edges

            def resolve(label, *args, **kwargs):
                if label == "Source" and kwargs.get("supplied") is not None:
                    monkeypatch.setattr(proj, "_sync_entity_kind_concept_edges", sync)
                    proj.apply(slack_event())
                return sync(label, *args, **kwargs)

            monkeypatch.setattr(proj, "_sync_entity_kind_concept_edges", resolve)
            sdk.register_source("slack:C01", "slack_message", raw_state="deleted")
            assert proj.g.query(
                "MATCH (s:Source) OPTIONAL MATCH (s)-[:references]->(e:Event) "
                "RETURN s.url, s.rawState, e.eventId ORDER BY s.url"
            ).result_set == [[slack_event()["sourceUrl"], None, slack_event()["eventId"]],
                             ["slack:C01", "deleted", None]]

    @pytest.mark.parametrize("scheme", ["https", "HTTPS", "HtTp"])
    def test_legacy_web_duplicate_consolidates_trust(self, scheme):
        """A legacy web spelling must not strand its tier or hash on a detached node."""
        url = scheme.lower() + "://dup.example.com/a"
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.g.query(
                "CREATE (e:Event {eventId:'evt', id:'evt'}), "
                "(:Source {id:'canon', url:$url, sourceKind:'document'}), "
                "(d:Source {id:'dup', url:$old, sourceKind:'document', "
                "credibilityTier:'T0', contentHash:'h1'}) CREATE (d)-[:references]->(e)",
                params={"url": url, "old": scheme + "://dup.example.com/a/"},
            )
            proj.apply(gh_issue_event(eventId="evt", sourceUrl=url))
            assert proj.g.query(
                "MATCH (s:Source) OPTIONAL MATCH (s)-[:references]->(e:Event) "
                "RETURN s.id, s.url, s.credibilityTier, s.contentHash, e.eventId"
            ).result_set == [["canon", url, "T0", "h1", "evt"]]

    @pytest.mark.parametrize(("history", "kind"), [
        ("cited", "slack_message"),
        ("citation-first", "document"),
        ("omitted-channel", "slack_message"),
        ("delete-before", "document"),
        ("delete-after", "slack_message"),
        ("two-readers", "slack_message"),
    ])
    def test_channel_classification_survives_deferred_point_links(self, tmp_path, history, kind):
        """Only citations held when the permalink arrives protect the channel."""
        from tortoise.ids import deterministic_concept_id
        from tortoise.log import EventLog
        from tortoise.skos_type_seeder import build_type_scheme_seed_events
        from tortoise.source_identity import deterministic_source_id

        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            log = EventLog(str(tmp_path / "events.jsonl"))
            channel = "slack:C01"
            expected = deterministic_concept_id("core:sourceTypes", "core:" + kind)

            def apply(record):
                log.append(record)
                proj.apply(record)

            def cite(pid, anchor):
                apply({"type": "PointAdded", "point": {
                    "id": pid, "kind": "statement", "content": pid,
                    "extractedFrom": channel, "sourceVersionTransit": [[channel, anchor]],
                }})

            if history not in ("citation-first", "omitted-channel"):
                for record in build_type_scheme_seed_events():
                    if "core:sourceTypes" in (record.get("slug"), record.get("scheme_slug")):
                        apply(record)

            fallback = slack_event(sourceUrl=None)
            permalink = slack_event()
            deletion = {"type": "EntityMutated", "op": "delete", "label": "Point", "id": "a"}
            if history == "omitted-channel":
                permalink.pop("source")
            if history != "citation-first":
                apply(fallback)
            cite("a", "a1")
            if history == "citation-first":
                apply(fallback)
            if history == "two-readers":
                cite("b", "b1")
            if history in ("delete-before", "two-readers"):
                apply(deletion)
            apply(permalink)
            if history == "delete-after":
                apply(deletion)
            if history in ("delete-before", "delete-after"):
                cite("b", "b1")
            if history == "two-readers":
                # A new incarnation must not inherit the original citation.
                apply({"type": "PointAdded", "point": {"id": "a", "content": "unrelated", "kind": "statement"}})

            def links():
                citations = proj.g.query(
                    "MATCH (p:Point) WHERE p.id IN ['a','b'] "
                    "OPTIONAL MATCH (p)-[r:extractedFrom]->(s:Source) "
                    "OPTIONAL MATCH (s)-[:HAS_KIND]->(c:Concept) "
                    "RETURN p.id, p.content, s.id, s.url, s.sourceKind, s.kindConceptId, c.id, "
                    "r.sourceVersion ORDER BY p.id"
                ).result_set
                events = proj.g.query(
                    "MATCH (s:Source)-[:references]->(e:Event) RETURN s.url, e.eventId"
                ).result_set
                return citations, events

            pid = "b" if history in ("delete-before", "delete-after", "two-readers") else "a"
            citations = [[pid, pid, deterministic_source_id(channel), channel, kind, expected, expected, pid + "1"]]
            if history == "two-readers":
                citations.insert(0, ["a", "unrelated", None, None, None, None, None, None])
            live = links()
            assert live == (
                citations,
                [[permalink["sourceUrl"], permalink["eventId"]]],
            )
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
            assert links() == live

            # A second citation may arrive before its Point. Its default
            # must not replace the existing Source's kind edge.
            proj._link_source("late-point", channel)
            assert links() == live

    def test_snapshot_reader_retains_both_connector_owners(self, tmp_path):
        """A graph-only citation has no journal position before its connector."""
        from tortoise.log import EventLog

        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            log = EventLog(str(tmp_path / "events.jsonl"))

            def record(event):
                log.append(event)
                proj.apply(event)

            channel = "slack:C01"
            other = "https://example.org/other"
            record(slack_event(eventId="other", sourceUrl=other))
            # The real URL already owns "other". Its failed re-poll must
            # not establish the channel before the next Event creates it.
            record(slack_event(eventId="other", sourceUrl=None))
            record(slack_event(sourceUrl=None))
            # Only the snapshot can restore this Point. One Source will
            # lose its Event, the other must retain its version and hash.
            proj.apply({"type": "PointAdded", "point": {
                "id": "reader", "kind": "statement", "content": "reader",
                "extractedFrom": [channel, other],
                "sourceVersionTransit": [[channel, "v1"], [other, "v2"]],
            }})
            record(slack_event())

            def state():
                return proj.g.query(
                    "MATCH (:Point {id:'reader'})-[r:extractedFrom]->(s:Source) "
                    "OPTIONAL MATCH (s)-[:references]->(e:Event) "
                    "RETURN s.url, s.sourceKind, r.sourceVersion, e.eventId, "
                    "s.id, s.kindConceptId, s.contentHash ORDER BY s.url"
                ).result_set

            live = state()
            assert [row[:4] for row in live] == [
                [other, "slack_message", "v2", "other"],
                [channel, "slack_message", "v1", None],
            ]
            assert live[0][-1]
            proj.rebuild_all(str(tmp_path), confirm_destructive=True)
            assert state() == live

    def test_permalink_during_batch_preserves_point_provenance(self, monkeypatch):
        """Resolving an Event's permalink cannot discard a Point's channel."""
        from tortoise.projection import edges

        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(slack_event(sourceUrl=None))
            mint = edges._mint_source_identity

            def resolve_permalink(*args, **kwargs):
                identity = mint(*args, **kwargs)
                monkeypatch.setattr(edges, "_mint_source_identity", mint)
                proj.apply(slack_event())
                return identity

            monkeypatch.setattr(edges, "_mint_source_identity", resolve_permalink)
            result = sdk.write_knowledge_batch({
                "points": [{"ref": "p", "content": "Channel evidence", "kind": "statement"}],
                "connections": [{"from": "p", "relation": "extractedFrom", "to": "slack:C01"}],
            })
            assert result["created"]["connections"] == 1
            assert proj.g.query(
                "MATCH (:Point)-[:extractedFrom]->(s:Source) RETURN s.url"
            ).result_set == [["slack:C01"]]
            assert proj.g.query(
                "MATCH (s:Source)-[:references]->(:Event) RETURN s.url"
            ).result_set == [[slack_event()["sourceUrl"]]]

    def test_real_url_source_survives_late_fallback(self):
        """conf-60 (reverse direction): a transient permalink failure —
        chat_getPermalink returns None on ANY exception (rate limits,
        outages) — must NOT displace an already-materialized real-URL Source.
        Real URL first, fallback key arrives later → the real-URL Source, its
        accumulated properties, and its references edge all SURVIVE (no
        provenance churn / oscillation). And a subsequent successful poll
        still converges on the single real URL."""
        PERMALINK = "https://ws.slack.com/archives/C01/p1690000000.123456"
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            # First poll: permalink resolves → real-URL Source.
            proj.apply(slack_event())
            assert _count(proj, "Source") == 1
            # Simulate accumulated Source properties (credibilityTier / tier).
            proj.g.query(
                "MATCH (s:Source {url: $u}) SET s.credibilityTier = 'T3'",
                params={"u": PERMALINK},
            )
            # Later poll: rate-limited permalink → fallback key arrives late.
            proj.apply(slack_event(sourceUrl=None))
            assert _count(proj, "Source") == 1  # fallback NOT materialized
            rows = proj.g.query("MATCH (s:Source) RETURN s.url").result_set
            assert rows[0][0] == PERMALINK  # real URL Source survived
            assert _edge_count(proj, "Source", "url", PERMALINK,
                               "references", "Event", "eventId",
                               "slack-msg-C01-1690000000-123456") == 1
            # no fallback edge appeared (single provenance entry)
            assert _edge_count(proj, "Source", "url", "slack:C01",
                               "references", "Event", "eventId",
                               "slack-msg-C01-1690000000-123456") == 0
            # accumulated properties preserved on the surviving real Source
            rows = proj.g.query(
                "MATCH (s:Source {url: $u}) RETURN s.credibilityTier",
                params={"u": PERMALINK},
            ).result_set
            assert rows[0][0] == "T3"
            # Permalink recovers → still exactly one real-URL Source (no churn).
            proj.apply(slack_event())
            assert _count(proj, "Source") == 1
            rows = proj.g.query("MATCH (s:Source) RETURN s.url").result_set
            assert rows[0][0] == PERMALINK
            assert _edge_count(proj, "Source", "url", "slack:C01",
                               "references", "Event", "eventId",
                               "slack-msg-C01-1690000000-123456") == 0

    def test_event_without_source_metadata_creates_no_source(self):
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply({
                "type": "EventRecorded",
                "eventId": "ev-x",
                "eventKind": "deployment",
                "subject": "alice",
                "startedAt": "2026-01-01T00:00:00Z",
            })
            assert _count(proj, "Source") == 0

    def test_mining_shaped_event_creates_no_source(self):
        """Regression: mining.py emits `source` WITHOUT sourceKind/sourceUrl —
        the gate must NOT fire on bare `source` (spurious non-URL Sources)."""
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply({
                "type": "EventRecorded",
                "eventId": "meeting-abc",
                "eventKind": "meeting",
                "subject": "transcript:abc",
                "object": "summary line",
                "startedAt": "2026-01-01T00:00:00Z",
                "source": "conversation:abc",
                "participants": [],
            })
            assert _count(proj, "Source") == 0


# ═══════════════════════════════════════════════════════════════════════
# Idempotency (AC2) — no churn on re-poll, #398 kind-authoritative contract
# ═══════════════════════════════════════════════════════════════════════

class TestIdempotency:
    def test_reapply_same_event_no_churn(self):
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(gh_issue_event())
            first = proj.g.query(
                "MATCH (s:Source) RETURN s.contentHash, s.version"
            ).result_set[0]
            proj.apply(gh_issue_event())
            assert _count(proj, "Source") == 1
            assert _count(proj, "Event") == 1
            assert _edge_count(proj, "Source", "url", GH_URL,
                               "references", "Event", "eventId",
                               "github-issue-test/repo-42") == 1
            # no version bump on re-materialization (unlike _upsert_source).
            # #5214: the Source now carries a CONTENT version (the choke point
            # writes `contentHash` + the §4.6 ordinal for a real per-item URL),
            # so the pre-#5214 `version IS NULL` pin is replaced by the property
            # it was standing in for — the (hash, ordinal) pair must be STABLE
            # across a re-poll. An identical re-apply writes nothing at all (the
            # digest is unchanged and the version write is gated on a
            # difference), so a churning re-materialization shows up here as
            # 1 -> 2, or as a different hash.
            after = proj.g.query(
                "MATCH (s:Source) RETURN s.contentHash, s.version"
            ).result_set[0]
            assert after == first, f"re-poll must not churn the version: {first!r} -> {after!r}"
            assert first[1] == 1, f"§4.6: the ordinal is 1 at the first version: {first!r}"

    def test_reapply_over_pre_existing_document_stub_keeps_kind(self):
        """#398 never-overwrite contract: a pre-existing `_link_source` stub
        (sourceKind 'document') must NOT be re-stamped by connector
        materialization — kind is set on CREATE only."""
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj._link_source("pt-stub", GH_URL)  # kind 'document'
            proj.apply(gh_issue_event())
            rows = proj.g.query("MATCH (s:Source) RETURN s.sourceKind").result_set
            assert rows[0][0] == "document"

    def test_reapply_over_tiered_source_keeps_kind_and_tier(self):
        """A tiered pre-existing Source keeps BOTH its kind and tier."""
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj._link_source("pt-stub", GH_URL)
            proj.g.query(
                "MATCH (s:Source {url: $u}) SET s.credibilityTier = 'T3'",
                params={"u": GH_URL},
            )
            proj.apply(gh_issue_event())
            rows = proj.g.query(
                "MATCH (s:Source) RETURN s.sourceKind, s.credibilityTier"
            ).result_set
            assert rows[0][0] == "document"
            assert rows[0][1] == "T3"


# ═══════════════════════════════════════════════════════════════════════
# GitHub entity path — Source → Object reference via explicit sourceObjectId
# ═══════════════════════════════════════════════════════════════════════

class TestEntityPathObjectReference:
    def test_entity_path_wires_object_reference(self):
        """The github entity path emits a second Event (`{entity_id}-created`)
        carrying sourceObjectId → (Source)-[:references]->(Object {id}).
        Both Event nodes + both references edges must exist (two-Events-per-
        issue shape is pre-existing — do not enshrine a one-Event invariant)."""
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            # Object first (ingest() order: ObjectRegistered → Event → ...)
            proj.apply({
                "type": "ObjectRegistered",
                "id": "github-issue-test/repo-42",
                "name": "test/repo#42",
                "object_kind": "pm:issue",
                "title": "Fix login bug",
                "url": GH_URL,
                "createdAt": "2026-07-10T10:00:00Z",
            })
            # poll-shaped event + entity-path event (both fire in ingest())
            proj.apply(gh_issue_event())
            proj.apply(gh_issue_event(
                eventId="github-issue-test/repo-42-created",
                eventKind="pm:cardCreated",
                object="github-issue-test/repo-42",
                sourceObjectId="github-issue-test/repo-42",
            ))
            # both Event nodes exist
            assert _count(proj, "Event") == 2
            # Source references BOTH events
            assert _edge_count(proj, "Source", "url", GH_URL,
                               "references", "Event", "eventId",
                               "github-issue-test/repo-42") == 1
            assert _edge_count(proj, "Source", "url", GH_URL,
                               "references", "Event", "eventId",
                               "github-issue-test/repo-42-created") == 1
            # Source references the persisted Object by id (NOT by event.object)
            assert _edge_count(proj, "Source", "url", GH_URL,
                               "references", "Object", "id",
                               "github-issue-test/repo-42") == 1

    def test_event_object_never_used_as_object_key(self):
        """AC gate: event.object (a TITLE on poll paths) must never produce a
        Source→Object references edge."""
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(gh_issue_event())  # object = "Fix login bug", no sourceObjectId
            r = proj.g.query("MATCH (:Source)-[:references]->(:Object) RETURN count(*)").result_set
            assert r[0][0] == 0


# ═══════════════════════════════════════════════════════════════════════
# Provenance chain (P4 unblock) — AC5
# ═══════════════════════════════════════════════════════════════════════


# ═══════════════════════════════════════════════════════════════════════
# EP neutrality (AC6) — connector kinds are neutral → no weight change
# ═══════════════════════════════════════════════════════════════════════

class TestEPNeutrality:
    def test_connector_sources_do_not_change_point_weights(self):
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            # Control: a T4-tiered point (alpha = 1.1 at decay 1.0)
            p_tiered = sdk._create_point("statement", "tiered claim",
                                        extractedFrom="https://t4.example")
            proj.g.query(
                "MATCH (s:Source {url:$u}) SET s.credibilityTier = 'T4', "
                "s.sourceDate = $d, s.ingestedAt = $d",
                params={"u": "https://t4.example", "d": FRESH},
            )
            sdk._apply_source_inheritance(recency_decay=1.0)
            alpha_before = sdk._get_point(p_tiered["id"]).get("ep_alpha")
            assert alpha_before == pytest.approx(1.1, rel=1e-9)

            # Now materialize connector sources (all kinds neutral)
            for ev in (gh_issue_event(), gh_pr_event(), linear_issue_event(),
                       linear_cycle_event(), slack_event()):
                proj.apply(ev)
            sdk._apply_source_inheritance(recency_decay=1.0)
            alpha_after = sdk._get_point(p_tiered["id"]).get("ep_alpha")
            assert alpha_after == pytest.approx(alpha_before, rel=1e-9)

            # A point extracted from a neutral connector Source inherits
            # nothing — ep_alpha stays UNSET (None), exactly like any untiered
            # source: github_issue resolves to a None tier (SOURCE_KIND_DEFAULTS
            # explicit neutral), so the connector Source adds zero EP weight.
            p_conn = sdk._create_point("statement", "connector-backed claim",
                                      extractedFrom=GH_URL)
            p_plain = sdk._create_point("statement", "plain untiered claim",
                                       extractedFrom="https://plain.example")
            sdk._apply_source_inheritance(recency_decay=1.0)
            assert sdk._get_point(p_conn["id"]).get("ep_alpha") is None
            assert sdk._get_point(p_plain["id"]).get("ep_alpha") is None


# ═══════════════════════════════════════════════════════════════════════
# list_sources regression (AC4)
# ═══════════════════════════════════════════════════════════════════════

class TestListSources:
    def test_connector_sources_listed_with_kind_and_zero_points(self):
        with fresh_sdk() as sdk:
            proj = sdk._get_proj()
            proj.apply(gh_issue_event())
            proj.apply(gh_pr_event())
            proj.apply(linear_cycle_event())
            sdk.register_source("https://doc.example", "document")
            sources = {s["url"]: s for s in sdk.list_knowledge("source")}
            assert sources[GH_URL]["sourceKind"] == "github_issue"
            assert sources[GH_URL]["points"] == 0
            assert sources["https://github.com/test/repo/pull/7"]["sourceKind"] == "github_pr"
            assert sources["linear:ENG"]["sourceKind"] == "linear_cycle"
            assert sources["https://doc.example"]["sourceKind"] == "document"
