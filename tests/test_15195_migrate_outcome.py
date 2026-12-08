"""#15195 — the `outcome` -> `selectedIn` migration must never delete what it did not move.

`outcome` is the ONLY carrier of what a decision chose, and the migration ends with
`REMOVE d.outcome`. So the property that matters is a DATA-LOSS one, not a format one:

  * a row whose option resolves is migrated — the `selectedIn` edge is written, the
    menu edge is supplied, and only then is `outcome` removed;
  * a row whose option does NOT resolve keeps its `outcome`. Nothing is written and
    nothing is erased, and the run exits non-zero so an automation is not told the
    migration finished.

The second half is the defect this file exists for: the write used to be
`MATCH (o) WHERE (o.id = $oid OR o.name = $oid)` followed by an unconditional
`REMOVE d.outcome`, so a deleted/renamed option silently destroyed the record of the
choice and the tool printed `migrated N decision(s)`.

Runnable:
  uv run python tools/test_lane.py run -- tests/test_15195_migrate_outcome.py -q
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tools.migrate_outcome_to_selected import main
from tortoise.sdk import TortoiseSDK

ENDED = "2026-12-03T00:00:00Z"


@pytest.fixture()
def sdk():
    root = tempfile.mkdtemp(prefix="tortoise_15195_migrate_")
    client = TortoiseSDK(os.path.join(root, "t.db"),
                         event_log_path=os.path.join(root, "events.jsonl"))
    try:
        yield client
    finally:
        client.close()
        shutil.rmtree(root, ignore_errors=True)


def _decision_with_legacy_outcome(sdk, name, option_id):
    """A pre-#15195 decision: the selection lives in the RETIRED `outcome` field.

    Written below the doors on purpose — no writer accepts `outcome` any more, which
    is exactly why the migration exists.
    """
    node = sdk.create_entity("event", name, eventKind="decision")["node"]
    eid = node.get("eventId") or node.get("id")
    sdk._get_proj().g.query(
        "MATCH (e:Event) WHERE e.id = $e OR e.eventId = $e "
        "SET e.outcome = $o, e.endedAt = $at, e.status = 'live'",
        params={"e": eid, "o": option_id, "at": ENDED})
    return eid


def _props(sdk, eid):
    rows = sdk._get_proj().g.query(
        "MATCH (e:Event) WHERE e.id = $e OR e.eventId = $e RETURN properties(e)",
        params={"e": eid}).result_set
    assert rows, f"no :Event {eid!r}"
    return rows[0][0]


def _selected_in(sdk, eid):
    return sdk._get_proj().g.query(
        "MATCH (o)-[:selectedIn]->(d:Event) WHERE d.id = $e OR d.eventId = $e "
        "RETURN count(o)", params={"e": eid}).result_set[0][0]


def test_a_resolved_option_is_migrated_and_only_then_is_outcome_removed(sdk, capsys):
    option = sdk.create_entity("object", "postgres")["node"]["id"]
    eid = _decision_with_legacy_outcome(sdk, "Decision-real", option)

    assert main(["--graph", "test"], sdk=sdk) == 0

    assert _selected_in(sdk, eid) == 1, "the selection was not recorded as an edge"
    assert "outcome" not in _props(sdk, eid), (
        "the retired field survived a migration that recorded the selection")
    assert "migrated 1 decision(s)" in capsys.readouterr().out


def test_an_option_that_does_not_resolve_KEEPS_outcome_and_fails_the_run(
        sdk, capsys):
    """The data-loss half: a 0-match row must be REPORTED, not erased."""
    eid = _decision_with_legacy_outcome(sdk, "Decision-orphan", "no-such-id")

    assert main(["--graph", "test"], sdk=sdk) == 1, (
        "the run reported success while leaving a row the caller must fix — the "
        "module docstring's contract is `1 = rows the caller must fix first`")

    assert _props(sdk, eid).get("outcome") == "no-such-id", (
        "the only record of what this decision chose was destroyed by a migration "
        "that matched no node")
    assert _selected_in(sdk, eid) == 0
    out = capsys.readouterr().out
    assert "UNRESOLVED" in out and "KEPT" in out


def test_a_name_is_not_an_option_identity(sdk):
    """#3633: the option is resolved by `id` only.

    A same-named node must not be handed the selection because the retired field
    happened to hold something that looks like a name.
    """
    sdk.create_entity("object", "postgres")
    eid = _decision_with_legacy_outcome(sdk, "Decision-name", "postgres")

    assert main(["--graph", "test"], sdk=sdk) == 1
    assert _selected_in(sdk, eid) == 0, (
        "a name matched an option — the selection was written onto a node the "
        "record never identified")
    assert _props(sdk, eid).get("outcome") == "postgres"
