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
    """The happy path — it pins the seam and the ORDER, not the data-loss guard.

    ⛔ Non-discriminating by construction: an id-valued `outcome` resolved under
    the old write too. The two cases below are the ones that red on pre-fix code.
    """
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
        "module docstring's contract is `1 = refused, or work left for a caller`")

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


def test_a_none_row_is_REPORTED_and_left_intact_without_failing_the_run(
        sdk, capsys):
    """The `"none"` sentinel — the SHIPPED contract, and the exit-code boundary.

    `"none"` is *concluded without choosing*: zero `selectedIn` edges IS that
    record, so there is nothing to write. It is REPORTED and left alone (pinned by
    `test_15147_decision_state_table.py::test_the_migration_plans_an_edge_only_for_a_recorded_selection`),
    which means it does not set the exit code: a run whose only leftover is this row
    exits 0, because there is nothing for a caller to fix.

    ⛔ The module docstring's older "The `outcome` property is then removed" read
    as unconditional and contradicts that pin; the docstring now says the field is
    removed from the rows this run MIGRATED, which is what the code does.
    """
    eid = _decision_with_legacy_outcome(sdk, "Decision-none", "none")

    assert main(["--graph", "test"], sdk=sdk) == 0, (
        "a reported row is skipped by design — it must not fail the run")
    assert _props(sdk, eid).get("outcome") == "none", (
        "a row the run did not migrate was edited — that is the data-loss class")
    assert _selected_in(sdk, eid) == 0, (
        "a selection edge was invented for a decision that chose nothing")
    assert "concluded without choosing" in capsys.readouterr().out


def test_the_dry_run_resolves_and_refuses_like_the_real_run(sdk, capsys):
    """A preview must not promise a write the real run will skip.

    `--dry-run` is what an operator approves the change from, so a plan listing an
    unresolvable row as a migration — and exiting 0 while the real run exits 1 — is
    a false PASS of the plan itself.
    """
    eid = _decision_with_legacy_outcome(sdk, "Decision-preview", "no-such-id")

    assert main(["--graph", "test", "--dry-run"], sdk=sdk) == 1
    out = capsys.readouterr().out
    assert "UNRESOLVED" in out, "the dry run did not report the unresolvable row"
    assert "selectedIn no-such-id" not in out, (
        "the dry run promised a write the real run will not make")
    # nothing was written, and the row is untouched, as a dry run must leave it
    assert _props(sdk, eid).get("outcome") == "no-such-id"
    assert _selected_in(sdk, eid) == 0


def test_an_ambiguous_decision_identity_is_refused_on_BOTH_sides(sdk, capsys):
    """`d.id OR d.eventId` can match TWO nodes, and the delete would hit both.

    The decision side of `_resolve` is the half that is easy to forget: this row's
    `did` is node A's `id` and ALSO node B's `eventId`, so an unguarded
    `MATCH (d:Event) WHERE d.id = $did OR d.eventId = $did … REMOVE d.outcome`
    erases A's `outcome` — the row being migrated — and B's, which this run never
    looked at or moved. Both nodes must keep their record.
    """
    option = sdk.create_entity("object", "postgres")["node"]["id"]
    a = _decision_with_legacy_outcome(sdk, "Decision-A", option)
    b = sdk.create_entity("event", "Decision-B", eventKind="decision")["node"]
    bid = b.get("eventId") or b.get("id")
    g = sdk._get_proj().g
    # The row's `did` is exactly what `_rows` returns for A, so the collision has
    # to be built against THAT value (`coalesce(d.id, d.eventId)`), not against
    # whichever identity key the fixture happens to know.
    did = g.query("MATCH (d:Event) WHERE d.id = $a OR d.eventId = $a "
                  "RETURN coalesce(d.id, d.eventId) LIMIT 1",
                  params={"a": a}).result_set[0][0]
    g.query("MATCH (e:Event) WHERE e.id = $b OR e.eventId = $b "
            "SET e.eventId = $did, e.outcome = $o, e.endedAt = $at, "
            "e.status = 'live'",
            params={"b": bid, "did": did, "o": option, "at": ENDED})

    assert main(["--graph", "test"], sdk=sdk) == 1, (
        "an ambiguous decision identity must be refused, not written to two nodes")
    # Count strictly by A's OWN `id`: B legitimately migrates its own row, and its
    # `eventId` now equals `did`, so an `id OR eventId` read would conflate them.
    to_a = g.query("MATCH (o)-[:selectedIn]->(d:Event) WHERE d.id = $did "
                   "RETURN count(o)", params={"did": did}).result_set[0][0]
    assert to_a == 0, "the refused row still got a selection edge"
    assert _props(sdk, a).get("outcome") == option, (
        "node A's `outcome` was erased by a run that refused to migrate it")
    matches = g.query("MATCH (e:Event) WHERE e.id = $did OR e.eventId = $did "
                      "RETURN count(e)", params={"did": did}).result_set[0][0]
    assert matches == 2, f"the fixture did not create the ambiguity ({matches})"
    out = capsys.readouterr().out
    assert "UNRESOLVED" in out
    assert "the decision" in out, (
        "the ambiguity is on the DECISION side; a report blaming the option sends "
        "the operator hunting for a duplicate option id that does not exist")
    assert "point `outcome` at the option" not in out


def test_a_row_that_needs_a_caller_EXITS_1_and_keeps_its_outcome(sdk, capsys):
    """`no endedAt` is work left for a caller, so the run must not report success.

    ⛔ The file cannot both print "set the field they name, then re-run" and exit 0
    — that is a false PASS for anything gating on the exit code, which is the only
    reason this tool has a non-zero code at all.
    """
    node = sdk.create_entity("event", "Decision-unfinished",
                             eventKind="decision")["node"]
    eid = node.get("eventId") or node.get("id")
    option = sdk.create_entity("object", "postgres")["node"]["id"]
    sdk._get_proj().g.query(
        "MATCH (e:Event) WHERE e.id = $e OR e.eventId = $e "
        "SET e.outcome = $o, e.status = 'live'",   # no `endedAt`
        params={"e": eid, "o": option})

    assert main(["--graph", "test"], sdk=sdk) == 1, (
        "a decision with no `endedAt` cannot be migrated — the date is never "
        "invented — so the run must say it needs a caller")
    out = capsys.readouterr().out
    assert "need a caller" in out
    assert "`status='live'`" in out, (
        "the repair must name the lifecycle word too — `endedAt` alone on a "
        "word-less record is itself a fault, so the named repair would dead-end")
    assert _props(sdk, eid).get("outcome") == option, (
        "the row's only record of the choice was erased instead of reported")
    assert _selected_in(sdk, eid) == 0


def test_a_value_written_between_the_resolve_and_the_delete_is_NOT_erased(
        sdk, monkeypatch, capsys):
    """The `REMOVE` asserts the VALUE it erases, not just the node's identity.

    `_resolve` proves the node and the option exist, and then the write and the
    delete are SEPARATE statements. A concurrent writer in that seam — the
    ordinary `_upsert_event` re-record of the same Event id — leaves a NEWER
    `outcome` naming an option this run never migrated; an identity-only `REMOVE`
    erased it and exited 0, which is the narrower copy of the defect this file
    exists for. The value clause leaves the newer record in place.

    ⚠️ DISCLOSED RESIDUAL, pinned below rather than hidden: the two edge writes
    are NOT value-guarded, so this run has already recorded the OLDER option — a
    later run adds the newer one and the decision ends recording a pool including
    an option its record no longer names, and the stale edge is never retracted.
    Stated in the module docstring; making the run retract or defer is a semantics
    call this one-shot tool does not make.
    """
    import tools.migrate_outcome_to_selected as tool

    older = sdk.create_entity("object", "postgres")["node"]["id"]
    newer = sdk.create_entity("object", "mysql")["node"]["id"]
    eid = _decision_with_legacy_outcome(sdk, "Decision-race", older)
    g = sdk._get_proj().g
    real_resolve = tool._resolve
    injected = {"done": False}

    def racing_resolve(graph, did, option):
        found = real_resolve(graph, did, option)
        if not injected["done"]:
            # the concurrent write, landed exactly in the seam
            g.query("MATCH (e:Event) WHERE e.id = $e OR e.eventId = $e "
                    "SET e.outcome = $o", params={"e": eid, "o": newer})
            injected["done"] = True
        return found

    monkeypatch.setattr(tool, "_resolve", racing_resolve)

    assert main(["--graph", "test"], sdk=sdk) == 0
    assert injected["done"], "the fixture did not land the concurrent write"
    assert _props(sdk, eid).get("outcome") == newer, (
        "a value written between the resolution and the delete was erased — the "
        "REMOVE matched by identity only, so the newer record has no edge "
        "naming it")
    assert _selected_in(sdk, eid) == 1, (
        "the older selection edge the run DID write is missing")
    # ⚠️ THE DISCLOSED RESIDUAL, pinned so the next editor sees it as a known
    # limit and not as an accident: the edge recorded the OLDER option (written
    # before the value-checked delete), a second run adds the NEWER one, and the
    # decision then reads as having selected both.
    assert main(["--graph", "test"], sdk=sdk) == 0
    assert _props(sdk, eid).get("outcome") is None
    assert _selected_in(sdk, eid) == 2, (
        "the residual changed shape — update the module docstring's disclosure")


def test_a_row_with_NO_legal_lifecycle_row_is_REPORTED_and_never_migrated(
        sdk, capsys):
    """The state TABLE decides which rows may be migrated, not a hand list.

    `decision_state_violation` is the authority the write doors use, and these
    rows have no legal `(endedAt, status)` row AS THEY STAND: a legacy record that
    declares `endedAt` but no lifecycle word (the pre-#15147 shape is legal only
    while nothing is declared), and a `draft` that ran. Recording a selection on
    one would move `outcome` onto a row every door refuses and report success —
    the same false PASS as the `deprecated` class, one row over.

    ⛔ The repair names BOTH fields: `endedAt` alone on a word-less record is
    itself a fault, so "set the date, then re-run" would dead-end in a row no
    door accepts.
    """
    option = sdk.create_entity("object", "postgres")["node"]["id"]
    word_less = _decision_with_legacy_outcome(sdk, "Decision-word-less", option)
    g = sdk._get_proj().g
    g.query("MATCH (e:Event) WHERE e.id = $e OR e.eventId = $e "
            "REMOVE e.status", params={"e": word_less})
    draft = _decision_with_legacy_outcome(sdk, "Decision-draft", option)
    g.query("MATCH (e:Event) WHERE e.id = $e OR e.eventId = $e "
            "SET e.status = 'draft'", params={"e": draft})

    assert main(["--graph", "test"], sdk=sdk) == 1, (
        "the run reported success for rows whose lifecycle has no legal row")
    for eid in (word_less, draft):
        assert _selected_in(sdk, eid) == 0, (
            f"a selection was recorded on a row every door refuses ({eid!r})")
        assert _props(sdk, eid).get("outcome") == option
    out = capsys.readouterr().out
    assert "no lifecycle word" in out and "`draft` means planned" in out, out
    assert out.count("`status='live'` with this `endedAt` concludes it") == 2, (
        "both rows must name the legal row that answers them")


def test_a_deprecated_row_is_REPORTED_and_not_turned_into_an_uncallable_off_row(
        sdk, capsys):
    """Recording a selection on a `deprecated` decision is what makes it unwritable.

    `live.py` refuses to call off a decision that already SELECTED, so migrating a
    row that is ALREADY called off (`status='deprecated'`, `endedAt` set, a named
    `outcome`) converts a row the write door accepted into one it refuses — and
    reported `migrated 1 decision(s)` with exit 0. It is REPORTED, keeps its
    `outcome`, and sets exit 1, which is the tool's pattern for "a caller must
    rule on this".

    ⛔ `superseded` is NOT this class: the same guard KEEPS a superseded
    decision's selection, which is precisely what the migration records.

    The SECOND half pins the repair the row names: `status='live'` with
    `endedAt` KEPT is the table's legal concluded row, and the re-run migrates it.
    (Clearing `endedAt` instead — the obvious reading of "reopen it" — only moves
    the row to the `no endedAt` report, because this run migrates a CONCLUDED
    row.)
    """
    option = sdk.create_entity("object", "postgres")["node"]["id"]
    eid = _decision_with_legacy_outcome(sdk, "Decision-called-off", option)
    g = sdk._get_proj().g
    g.query("MATCH (e:Event) WHERE e.id = $e OR e.eventId = $e "
            "SET e.status = 'deprecated'", params={"e": eid})

    assert main(["--graph", "test"], sdk=sdk) == 1, (
        "the run reported success while leaving a row it turned into one the "
        "write door REFUSES")
    assert _selected_in(sdk, eid) == 0, (
        "a selection was recorded on a called-off decision, so `update_entity` "
        "now refuses to touch the row")
    assert _props(sdk, eid).get("outcome") == option, (
        "the only record of what this decision chose was erased by a run that "
        "refused to migrate it")
    out = capsys.readouterr().out
    assert "need a caller" in out and "CALLED OFF" in out

    # the repair the report names, performed: the concluded row keeps its date
    g.query("MATCH (e:Event) WHERE e.id = $e OR e.eventId = $e "
            "SET e.status = 'live'", params={"e": eid})
    assert main(["--graph", "test"], sdk=sdk) == 0, (
        "the named repair dead-ends — a `live` decision with its `endedAt` kept "
        "is the concluded row this run migrates")
    assert _selected_in(sdk, eid) == 1
    assert "outcome" not in _props(sdk, eid)


def test_the_graph_flag_reaches_the_client(monkeypatch):
    """`--graph` was parsed, documented, required — and never passed to the SDK.

    So `--graph prod` migrated whatever the ambient `TORTOISE_DB_URI` resolved.
    This asserts the one thing that fix must do, on the CLI path (no `sdk=`).
    """
    import tools.migrate_outcome_to_selected as tool

    seen = {}

    class Spy:
        def __init__(self, *a, **kw):
            seen.update(kw)

        def _get_proj(self):
            raise RuntimeError("stop here — the constructor is the subject")

        def close(self):
            seen["closed"] = True

    monkeypatch.setattr("tortoise.sdk.TortoiseSDK", Spy, raising=True)

    assert tool.main(["--graph", "prod"]) == 1, (
        "the refusal path returns 1; the point of the test is the constructor")
    assert seen.get("graph_name") == "prod", (
        f"`--graph` did not reach TortoiseSDK (got {seen!r})")
    assert seen.get("closed") is True, "the tool did not close the client it made"
