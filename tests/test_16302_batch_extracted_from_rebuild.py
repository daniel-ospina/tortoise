"""#16302 — batch-only ``extractedFrom`` survives journal reconstruction.

The four-step scenario from the issue:

1. record the Slack fixture event with no permalink (channel ``slack:C01``);
2. write the Point with ``extractedFrom`` supplied ONLY through
   ``write_knowledge_batch`` ``connections``;
3. record the same event again with its permalink;
4. rebuild a disposable graph from the journal twice.

The bug: the batch connection writer called raw ``proj._link_source`` — the
live edge existed, but no journal record carried it, so replay lost both the
``extractedFrom`` edge and the channel Source that only the Point referenced.
"""
from __future__ import annotations

import json
import shutil
from pathlib import Path

from tortoise.sdk import TortoiseSDK

SLACK_CHANNEL = "slack:C01"
SLACK_PERMALINK = (
    "https://ws.slack.com/archives/C01/p1690000000.123456"
)
SLACK_EVENT_ID = "slack-msg-C01-1690000000-123456"
POINT_CONTENT = "Channel evidence"

BATCH = {
    "points": [
        {"ref": "p", "kind": "statement", "content": POINT_CONTENT},
    ],
    "connections": [
        {"from": "p", "relation": "extractedFrom", "to": SLACK_CHANNEL},
    ],
}


def _slack_event(*, source_url: str | None) -> dict:
    """The Slack fixture event, without or with its resolved permalink."""
    event = {
        "type": "EventRecorded",
        "eventId": SLACK_EVENT_ID,
        "eventKind": "slack.message",
        "subject": "slack:C01:U01",
        "object": "Hello world",
        "startedAt": "2023-07-22T14:26:40.123456+00:00",
        "endedAt": None,
        "source": SLACK_CHANNEL,
        "sourceKind": "slack_message",
        "participants": ["U01"],
    }
    if source_url is not None:
        event["sourceUrl"] = source_url
    return event


def _extracted_from_state(proj) -> list[tuple]:
    """The Point's full Point->Source provenance state: identity + version."""
    return [
        tuple(row)
        for row in proj.g.ro_query(
            "MATCH (p:Point {content:$content})-[r:extractedFrom]->(s:Source) "
            "RETURN p.id, s.id, s.url, r.sourceVersion ORDER BY s.url",
            params={"content": POINT_CONTENT},
        ).result_set
    ]


def _count(proj, cypher: str, params: dict) -> int:
    rows = proj.g.ro_query(cypher, params=params).result_set
    return int(rows[0][0]) if rows else 0


def _rebuild_from_journal(events_dir: Path, root: Path):
    """Rebuild a fresh disposable graph from a copy of the journal."""
    journal_dir = root / "journal"
    journal_dir.mkdir(parents=True)
    for path in events_dir.glob("*.jsonl"):
        shutil.copy2(path, journal_dir / path.name)
    db_dir = root / "db"
    db_dir.mkdir(parents=True)
    sdk = TortoiseSDK(str(db_dir / "tortoise.db"))
    try:
        proj = sdk._get_proj()
        proj.rebuild_all(str(journal_dir), confirm_destructive=True)
        return _extracted_from_state(proj)
    finally:
        sdk.close()


def test_batch_only_extracted_from_survives_two_rebuilds(tmp_path):
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = TortoiseSDK(
        str(tmp_path / "live.db"), event_log_path=str(journal),
    )
    try:
        proj = sdk._get_proj()

        # (1) Slack event, no permalink -> channel-keyed Source.
        sdk._apply_and_journal(proj, _slack_event(source_url=None))

        # (2) The batch-only extractedFrom connection.
        first = sdk.write_knowledge_batch(BATCH)
        assert first["created"]["connections"] == 1
        live = _extracted_from_state(proj)
        assert len(live) == 1, live
        assert live[0][2] == SLACK_CHANNEL, live

        # Repeat-batch idempotency: no duplicate edge and no duplicate fact.
        records_before = journal.read_text().splitlines()
        second = sdk.write_knowledge_batch(BATCH)
        assert second["created"]["connections"] == 0
        assert second["deduped"]["connections"] == 1
        assert second["created"]["points"] == 0
        assert second["deduped"]["points"] == 1
        assert _extracted_from_state(proj) == live
        assert journal.read_text().splitlines() == records_before, (
            "repeating the batch appended duplicate provenance records"
        )

        # (3) Same event resolved to its permalink. The Point's provenance
        # stays on the original channel Source, not retargeted to the
        # permalink Source.
        sdk._apply_and_journal(proj, _slack_event(source_url=SLACK_PERMALINK))
        after_permalink = _extracted_from_state(proj)
        assert after_permalink == live, (
            f"permalink resolution retargeted/changed the Point provenance: "
            f"{live!r} -> {after_permalink!r}"
        )
        assert [row[2] for row in after_permalink] == [SLACK_CHANNEL]
        assert _count(
            proj,
            "MATCH (s:Source {url:$url}) RETURN count(s)",
            {"url": SLACK_PERMALINK},
        ) == 1

        # (4) Two independent journal-only rebuilds reproduce the live state.
        rebuild_one = _rebuild_from_journal(events_dir, tmp_path / "rebuild-1")
        rebuild_two = _rebuild_from_journal(events_dir, tmp_path / "rebuild-2")
        assert rebuild_one == live == rebuild_two, (
            f"live={live!r} rebuild1={rebuild_one!r} rebuild2={rebuild_two!r}"
        )
    finally:
        sdk.close()


def test_batch_only_extracted_from_keeps_known_source_version(tmp_path):
    """When the Source is versioned, the Point keeps that read version."""
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = TortoiseSDK(
        str(tmp_path / "live.db"), event_log_path=str(journal),
    )
    try:
        proj = sdk._get_proj()
        sdk._apply_and_journal(
            proj, _slack_event(source_url=SLACK_PERMALINK),
        )
        result = sdk.write_knowledge_batch({
            "points": [
                {"ref": "p", "kind": "statement",
                 "content": POINT_CONTENT},
            ],
            "connections": [
                {"from": "p", "relation": "extractedFrom",
                 "to": SLACK_PERMALINK},
            ],
        })
        assert result["created"]["connections"] == 1
        live = _extracted_from_state(proj)
        assert len(live) == 1, live
        assert live[0][2] == SLACK_PERMALINK
        assert live[0][3], "precondition: the permalink Source has a version"
        rebuilt = _rebuild_from_journal(events_dir, tmp_path / "rebuild")
        assert rebuilt == live
    finally:
        sdk.close()


def test_batch_extracted_from_from_unknown_id_journals_no_malformed_point(tmp_path):
    """A connection whose `from` names no Point must not emit an id-less record.

    The pre-fix existence probe was an aggregate (`collect(...)`), which always
    returns one row, so this path folded into a nonexistent Point and appended
    a permanent `PointAdded` with no identity to the journal.
    """
    events_dir = tmp_path / "events"
    events_dir.mkdir()
    journal = events_dir / "events.jsonl"
    sdk = TortoiseSDK(
        str(tmp_path / "live.db"), event_log_path=str(journal),
    )
    try:
        proj = sdk._get_proj()
        sdk._apply_and_journal(
            proj, _slack_event(source_url=SLACK_CHANNEL),
        )
        result = sdk.write_knowledge_batch({
            "points": [],
            "connections": [
                {"from": "no-such-point", "relation": "extractedFrom",
                 "to": SLACK_CHANNEL},
            ],
        })
        assert result["created"]["connections"] == 1
        records = [
            json.loads(line) for line in journal.read_text().splitlines()
            if line.strip()
        ]
        malformed = [
            record for record in records
            if record.get("type") == "PointAdded"
            and not record.get("id")
            and not (record.get("point") or {}).get("id")
        ]
        assert malformed == [], malformed
    finally:
        sdk.close()
