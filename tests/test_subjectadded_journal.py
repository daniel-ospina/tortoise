"""#2295 — SubjectAdded journaling for SDK-created Subjects.

SDK-created Subjects (``create_entity("subject")`` → ``_create_entity`` with
``SubjectAdded``, deterministic ``sub-<sha26(name)>`` id) must survive
``rebuild_all``: ``_create_entity`` journals ``SubjectAdded`` on FIRST
canonical registration (probe-gated — a canonical re-mention never
double-journals), mirroring the merged #2194 Object fix.

Test classes:
- RED (missing-line class — fail at base, no SubjectAdded exists pre-fix):
  round-trip byte-identity, re-mention, stub adoption + EventAPI-lane
  delta-1 variant, reserved props, no-log pop, probe fail-open,
  append-fail, delete durability, EventAPI-coexistence.
- Green-pins (pass at base BY CONSTRUCTION; discriminate a wrong/missing
  fix): duplicate-replay first-wins, falsy-name no-phantom-line.

Subject-vs-Object deltas (#2295 plan §Delta): ``#1423`` RETIRED the status
one — Subject ``status`` is now projection-owned exactly as the Object's is
(``_SUBJECT_HANDLED`` gained it and ``_upsert_subject`` SEEDS it ON CREATE),
so the stub test asserts the SAME accepted stub asymmetry the Object suite
does (LIVE adopted stub keeps its absent status; rebuild's ON CREATE writes
``status='live'``). Before #1423 status rode ``_persist_extra_props``, which
applies ON MATCH — so a re-mention of a SUPERSEDED Subject reset it to
``live`` live-side while replay kept the supersession (pinned in
``tests/test_subject_supersession_1423.py``). EventAPI ``add_subject`` mints
random ulids with no canonical override (re-id + by-design
double-registration pinned).
"""
from __future__ import annotations

import os

sys_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
import sys  # noqa: E402

sys.path.insert(0, sys_path)

import pytest  # noqa: E402
from _node_ids import node_id  # noqa: E402

from tortoise.ids import ulid  # noqa: E402
from tortoise.log import EventLog  # noqa: E402
from tortoise.sdk import TortoiseSDK  # noqa: E402


def _journaled(sdk, events_dir):
    return EventLog(str(events_dir / "events.jsonl")).read_all()


def _sas(journal):
    return [e for e in journal if e.get("type") == "SubjectAdded"]


def _name_sas(journal, name):
    return [e for e in _sas(journal) if e.get("name") == name]


def _subject_row(proj, name, *props):
    """Return result rows for a Subject by name.

    With explicit props → rows of scalars. Without props → the full node as a
    properties dict (RETURN properties(s) — FalkorDB RETURN s yields a Node
    object, not a dict).
    """
    if props:
        cols = ", ".join(f"s.{p}" for p in props)
        r = proj.g.query(
            f"MATCH (s:Subject {{name:$n}}) RETURN {cols}", params={"n": name})
    else:
        r = proj.g.query(
            "MATCH (s:Subject {name:$n}) RETURN properties(s)",
            params={"n": name})
    return r.result_set


def _api_log(proj, path):
    """EventAPI sharing the SDK's projection (same graph) with its OWN log."""
    from tortoise.api import EventAPI
    return EventAPI(EventLog(str(path)), initiated_by="extractor",
                    agent_id="test", projection=proj)


# ── Test 1 (RED): plain Subject round-trip byte-identity ───────────────────

class TestRoundTrip:
    @pytest.mark.parametrize("name", ["acme", "estrategia-ñ-日本語-💡"])
    @pytest.mark.parametrize("is_episodic", [
        True, False,
        pytest.param(None, id="not-passed"),
    ])
    def test_plain_subject_survives_rebuild_all_byte_identical(
            self, tmp_path, name, is_episodic):
        """Indicator 1+2: auto SubjectAdded exists per fresh create; the FULL
        replayed property set equals the pre-wipe live snapshot; createdAt ==
        journaled createdAt (no rebuild-time drift); is_episodic round-trips
        (True/False exercise the extras-lane bool; not-passed stays absent).

        Parametrized over ASCII + non-ASCII names (digest/param regression on
        non-ASCII would silently fail-closed on genuinely-new registrations)
        and all three is_episodic states."""
        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t1.db"),
                          event_log_path=str(events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            if is_episodic is None:
                sdk.create_entity("subject", name,
                                  subjectKind="core:team")
            else:
                sdk.create_entity("subject", name,
                                  subjectKind="core:team",
                                  is_episodic=is_episodic)
            live_rows = _subject_row(proj, name)
            assert live_rows, "subject must exist live"
            live_props = {k: v for k, v in live_rows[0][0].items()
                          if k != "embedding"}
            journal = _journaled(sdk, events)
            sas = _name_sas(journal, name)
            assert len(sas) == 1, (
                f"exactly one SubjectAdded expected: {sas}")
            line = sas[0]
            assert line["id"] == node_id(proj, "Subject", name), line
            assert line["name"] == name
            assert line["subject_kind"] == "core:team", line
            assert line["subjectKind"] == "core:team", line
            # #9974 R1: the record carries NO status for a status-less birth —
            # the door no longer fabricates `'live'` into it (absent READS live).
            assert "status" not in line, line
            assert line.get("createdAt"), line
            if is_episodic is None:
                assert "is_episodic" not in line, line
            else:
                assert line["is_episodic"] == is_episodic, line
            proj.rebuild_all(str(events), confirm_destructive=True)
            rebuilt = _subject_row(proj, name)
            assert rebuilt, "Subject must survive rebuild"
            rebuilt_props = {k: v for k, v in rebuilt[0][0].items()
                             if k != "embedding"}
            assert rebuilt_props == live_props, (
                f"replayed prop set diverges from live: "
                f"live={live_props!r} rebuilt={rebuilt_props!r}")
            assert rebuilt[0][0].get("createdAt") == line["createdAt"], (
                "createdAt must not drift to rebuild time")
        finally:
            sdk.close()


# ── Test 2 (RED): only-on-create semantics ─────────────────────────────────

class TestOnlyOnCreate:
    def test_remenion_journals_every_registration_and_subjectkind_churns_live_only(
            self, tmp_path):
        """A canonical re-mention journals a SECOND registration (#3590 retired
        the #2194/#2295 first-registration probe: journal growth is the stated
        cost of dropping a fail-open read), but both lines carry the SAME minted
        id, so replay stays idempotent. Casing pins: live node `subjectKind` ==
        the SECOND value; the FIRST journal line's `subject_kind` (snake) == the
        FIRST value; rebuilt node `subjectKind` == the SECOND value — replay now
        reproduces live, where `origin/main` diverged (a re-mention was not
        journaled at all, so its kind churned live-only).

        Was `test_remenion_does_not_double_journal_…`; the single-line count it
        asserted is the mechanism #3590 deliberately reverses, so the count is
        restated and the guarantee it protected (one node, first-wins kind) is
        asserted instead."""
        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t2.db"),
                          event_log_path=str(events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            sdk.create_entity("subject", "strategy-owner",
                              subjectKind="core:org", is_episodic=False)
            sdk.create_entity("subject", "strategy-owner",
                              subjectKind="core:team", is_episodic=False)
            # the mutation IS live (ON MATCH subjectKind coalesce updates)
            rows = _subject_row(proj, "strategy-owner", "subjectKind")
            assert rows and rows[0][0] == "core:team", rows
            journal = _journaled(sdk, events)
            sas = _name_sas(journal, "strategy-owner")
            assert len(sas) == 2, (
                "every canonical create journals its registration "
                f"(#3590): {len(sas)} lines")
            assert len({line["id"] for line in sas}) == 1, (
                "both registrations must carry ONE minted id — a re-mention "
                f"that mints a second identity is the #3590 defect: {sas}")
            assert sas[0]["subject_kind"] == "core:org", (
                "journal must hold FIRST-registration subject_kind, not the "
                "churned live value")
            proj.rebuild_all(str(events), confirm_destructive=True)
            rebuilt = _subject_row(proj, "strategy-owner", "subjectKind")
            assert rebuilt and rebuilt[0][0] == "core:team", (
                "rebuild must reproduce the LIVE subjectKind: the second "
                "registration is journaled (every create journals, #3590) and "
                "`_upsert_subject` writes it ON MATCH with "
                "`coalesce($sk, s.subjectKind)`, so the pre-#3590 "
                "only-on-create divergence is gone — rebuild == live")
        finally:
            sdk.close()


# ── Tests 3 + 3v (RED): stub adoption ──────────────────────────────────────

class TestStubAdoption:
    def test_stub_adoption_journals_canonicalization(self, tmp_path):
        """#1918/#2295 heal: a name-stub under a random ulid (raw CREATE,
        connector produces-edge shape — the ``_event_plain_merge`` Subject
        mint has no createdAt) adopted by an SDK create must journal the
        canonical registration (probe by canonical id+name misses) AND adopt
        createdAt on the live node (ON MATCH coalesce — delta 1, the
        load-bearing edit the issue body missed) so rebuild restores the
        canonical node with the journaled id + createdAt.

        status is ABSENT live and PRESENT after rebuild — the SAME accepted
        stub asymmetry the Object suite pins.

        #1423 NOTE (this assert was INVERTED before): ``status`` used to ride
        ``_persist_extra_props`` (∉ ``_SUBJECT_HANDLED``), so the ON MATCH
        extras pass stamped the adopted stub ``status='live'``. That same
        ON MATCH write also resurrected a SUPERSEDED Subject on every
        re-mention (live≠replay — measured, pinned in
        ``tests/test_subject_supersession_1423.py``). Status is now seeded ON
        CREATE and excluded from the extras lane (#1350's clause, ported), so
        a stub that was created WITHOUT a status keeps it absent live while
        rebuild's ON CREATE mints ``live`` from the journaled line — the
        plan-accepted asymmetry the Object suite already documents.
        """
        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t3.db"),
                          event_log_path=str(events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            stub_id = ulid()
            proj.g.query(
                "CREATE (s:Subject {name:$n, id:$id})",
                params={"n": "connector-person", "id": stub_id})
            sdk.create_entity("subject", "connector-person",
                              subjectKind="core:other", is_episodic=False)
            journal = _journaled(sdk, events)
            sas = _name_sas(journal, "connector-person")
            assert len(sas) == 1, (
                "stub adoption must journal the canonical registration "
                f"(probe by canonical id+name found no canonical row): {sas}")
            line = sas[0]
            assert line["id"] == node_id(proj, "Subject",
                                        "connector-person")
            # live adopted node carries the journaled createdAt (ON MATCH
            # coalesce(s.createdAt, $ca)) — delta-1 discriminator
            rows = _subject_row(proj, "connector-person", "id", "createdAt")
            assert rows and rows[0][0] == line["id"], (
                "the canonical registration must land on the adopted stub node")
            assert rows[0][1] == line["createdAt"], (
                "live adopted createdAt must equal the journaled value "
                "(delta 1 ON MATCH adoption)")
            # status ABSENT live (the clobber guard forbids an ON MATCH status
            # write) — the stub was created without one (#1423).
            live_props = _subject_row(proj, "connector-person")[0][0]
            assert "status" not in live_props, live_props
            proj.rebuild_all(str(events), confirm_destructive=True)
            rows = _subject_row(proj, "connector-person", "id", "createdAt")
            assert rows and rows[0][0] == line["id"], (
                "rebuild must restore the canonical id, not the stub ulid")
            assert rows[0][1] == line["createdAt"], rows[0]
            # Accepted stub asymmetry: rebuild's ON CREATE writes the
            # journaled line's own properties, the live stub keeps its own. Since
            # #9974 R1 the line carries NO status for a status-less birth, so
            # both sides are ABSENT and the field no longer diverges.
            rebuilt_props = _subject_row(proj, "connector-person")[0][0]
            assert "status" not in rebuilt_props, rebuilt_props
        finally:
            sdk.close()

    def test_eventapi_mention_adopts_created_at_on_stub(self, tmp_path):
        """delta-1-only RED variant: a createdAt-LESS raw stub adopted by an
        EventAPI ``add_subject`` (which journals UNCONDITIONALLY at base —
        no probe in the EventAPI lane) must get the journaled createdAt on
        the live node. RED at base for delta 1 ALONE: the line exists but
        ``_upsert_subject`` ON MATCH has no createdAt clause → live node
        stays createdAt-less. Post-fix pins the EventAPI-mention parity
        clause in delta 1's edit comment."""
        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t3v.db"))
        try:
            proj = sdk._get_proj()
            api = _api_log(proj, events / "api.jsonl")
            stub_id = ulid()
            proj.g.query(
                "CREATE (s:Subject {name:$n, id:$id})",
                params={"n": "mention-person", "id": stub_id})
            api.add_subject("mention-person")
            journal = EventLog(str(events / "api.jsonl")).read_all()
            sas = _name_sas(journal, "mention-person")
            assert len(sas) == 1, sas
            line = sas[0]
            assert line.get("createdAt"), line
            rows = _subject_row(proj, "mention-person", "createdAt")
            assert rows and rows[0][0] == line["createdAt"], (
                "live stub adopted by an EventAPI mention must carry the "
                "journaled createdAt (delta 1 ON MATCH adoption — EventAPI "
                f"parity): live={rows!r} line_ts={line['createdAt']!r}")
        finally:
            sdk.close()


# ── Green-pin: duplicate-registration replay idempotency ───────────────────

class TestDuplicateReplay:
    def test_duplicate_registration_lines_replay_idempotently(self, tmp_path):
        """Green-pin: two SubjectAdded lines for one name (the probe-window
        race shape) with DIFFERENT createdAt values → rebuild yields one node,
        createdAt == FIRST line's value (the ON CREATE / ON MATCH
        coalesce(s.createdAt, $ca) split must not flip it — a REVERSED
        coalesce would also churn LIVE createdAt on every EventAPI mention,
        an only-on-create violation). Built entirely manually so it means the
        same pre-fix and post-fix."""
        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t4.db"),
                          event_log_path=str(events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            # A journal fixture carries explicit ids; after #3590 no id is
            # derived from the name, so the fixture states its own.
            oid = "race-person-incarnation-1"
            first_ts = "2026-01-01T00:00:00+00:00"
            second_ts = "2026-06-01T00:00:00+00:00"
            sdk._emit_event("SubjectAdded", id=oid, name="race-person",
                            subject_kind="core:other", createdAt=first_ts)
            sdk._emit_event("SubjectAdded", id=oid, name="race-person",
                            subject_kind="core:other", createdAt=second_ts)
            proj.rebuild_all(str(events), confirm_destructive=True)
            rows = _subject_row(proj, "race-person", "id", "createdAt")
            assert len(rows) == 1, "exactly one Subject node after dup replay"
            assert rows[0][0] == oid, rows[0]
            assert rows[0][1] == first_ts, (
                "createdAt must be the FIRST line's value, not the second's")
        finally:
            sdk.close()


# ── Tests 5-6 (RED): reserved props dropped both lanes + GraphEvent pin ────

class TestReservedProps:
    def test_journaled_line_and_live_node_drop_reserved_props(self, tmp_path):
        """The unconditional point/payload pop (widen to Subject): excluded
        from the journal mirror AND not persisted live; envelope keys
        top-level only; no envelope pollution post-rebuild; SubjectAdded
        never hits the GraphEvent store."""
        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t5.db"),
                          event_log_path=str(events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            sdk.create_entity("subject", "reserved-person",
                              subjectKind="core:other", is_episodic=False,
                              point="x", payload="y")
            journal = _journaled(sdk, events)
            sas = _name_sas(journal, "reserved-person")
            assert len(sas) == 1, sas
            line = sas[0]
            assert "point" not in line and "payload" not in line, line
            for k in ("event_id", "ts", "type", "initiated_by",
                      "projection_version"):
                assert k in line, f"envelope key {k} missing: {line}"
            rows = _subject_row(proj, "reserved-person")
            assert rows, "subject must exist live"
            node = rows[0][0]
            assert "point" not in node and "payload" not in node, node
            proj.rebuild_all(str(events), confirm_destructive=True)
            rows = _subject_row(proj, "reserved-person")
            node = rows[0][0]
            for k in ("event_id", "ts", "initiated_by", "projection_version"):
                assert k not in node, f"envelope key {k} polluted node: {node}"
            # GraphEvent-store membership pin: SubjectAdded ∉
            # _GRAPH_EVENT_TYPES → JSONL-only (a future promotion to the set
            # would silently double-write the #432 store)
            r = proj.g.query(
                "MATCH (e:GraphEvent {type:'SubjectAdded'}) "
                "RETURN count(e)").result_set
            assert r and r[0][0] == 0, (
                "SubjectAdded must never write the GraphEvent store")
        finally:
            sdk.close()

    def test_no_log_sdk_no_journal_and_unconditional_pop(self, tmp_path):
        """RED: journal-less SDK Subject create with scalar reserved props —
        no log, no synthesis artifacts, and the reserved props are dropped
        live (the widened unconditional pop applies on BOTH lanes)."""
        sdk = TortoiseSDK(str(tmp_path / "t6.db"))
        try:
            proj = sdk._get_proj()
            sdk.create_entity("subject", "no-log-person",
                              subjectKind="core:other", is_episodic=False,
                              point="x", payload="y")
            assert not (tmp_path / "events").exists(), "no log must be written"
            rows = _subject_row(proj, "no-log-person")
            assert rows, "subject must exist live"
            node = rows[0][0]
            assert "point" not in node and "payload" not in node, (
                "unconditional pop must apply on journal-less SDKs (a "
                f"journal-gated pop would diverge persistence): {node}")
            for k in ("event_id", "ts", "initiated_by", "projection_version"):
                assert k not in node, f"envelope key {k} on node: {node}"
            assert "createdAt" in node, (
                "createdAt from the projection path (coalesce $now)")
        finally:
            sdk.close()


# ── Tests 7-8 (RED): failure injection ─────────────────────────────────────

class TestFailureInjection:
    def test_a_create_journals_without_a_holder_probe(self, tmp_path,
                                                     monkeypatch):
        """The #2194/#2295 first-registration probe is GONE (#3590): the create
        path must not read a holder row to decide whether to journal, because a
        node can exist under a minted id with NO registration line and the probe
        then HITS — the registration is never journaled and `rebuild_all`
        destroys a live node. The guard is now structural: every canonical
        create emits its registration.

        Was `test_probe_failure_fails_open_to_journal`, which injected a raise
        into the probe literal `s:Subject {id:$cid, name:$name}`. That literal
        no longer exists, so the injection could never fire and the test went
        green on any tree — the retired mechanism it named is asserted absent
        here instead, and the property it protected (the registration always
        lands, so replay cannot lose the node) is asserted directly."""
        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t7.db"),
                          event_log_path=str(events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            guarded_type = type(proj.g)
            orig_query = guarded_type.query
            seen: list[str] = []

            def _record_query(self, cypher, params=None, timeout=None, **kwargs):
                seen.append(cypher)
                return orig_query(self, cypher, params=params,
                                  timeout=timeout, **kwargs)

            monkeypatch.setattr(guarded_type, "query", _record_query)
            sdk.create_entity("subject", "fail-open-person",
                              subjectKind="core:other",
                              is_episodic=False)
            assert not any("id:$cid" in q for q in seen), (
                "the retired first-registration probe is back on the create "
                f"path — a probe that HITS suppresses the registration: {seen}")
            journal = _journaled(sdk, events)
            sas = _name_sas(journal, "fail-open-person")
            assert len(sas) == 1, (
                "probe failure must fail OPEN to journaling (durable bias): "
                f"{sas}")
            assert _subject_row(proj, "fail-open-person"), "create must succeed"
            proj.rebuild_all(str(events), confirm_destructive=True)
            assert _subject_row(proj, "fail-open-person"), (
                "fail-open journal must let rebuild restore the node")
        finally:
            sdk.close()

    def test_log_append_failure_warns_and_keeps_live(self, tmp_path,
                                                     monkeypatch, caplog):
        """An EventLog.append raise must not crash the create: warning logged,
        node live; the accepted consequence — rebuild omits the Subject (no
        registration line; #2296 backstop covers the loss)."""
        import logging

        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t8.db"),
                          event_log_path=str(events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            orig_append = EventLog.append

            def _raise_append(self, event):
                raise OSError("disk full (test)")

            monkeypatch.setattr(EventLog, "append", _raise_append)
            with caplog.at_level(logging.WARNING, logger="tortoise.sdk"):
                sdk.create_entity("subject", "append-fail-person",
                                  subjectKind="core:other",
                                  is_episodic=False)
            assert _subject_row(proj, "append-fail-person"), (
                "append failure must not crash the create; node stays live")
            assert any("failed to append" in r.getMessage()
                       for r in caplog.records), caplog.records
            monkeypatch.setattr(EventLog, "append", orig_append)
            proj.rebuild_all(str(events), confirm_destructive=True)
            assert not _subject_row(proj, "append-fail-person"), (
                "accepted consequence: rebuild omits the Subject whose "
                "registration line was lost")
        finally:
            sdk.close()


# ── Tests 9a-9b: delete durability (#3299) ─────────────────────────────────

class TestDeleteDurability:
    """Delete durability (#3295 plan; #2296 scope hook; closed by #3299).

    #3299 journals ``_delete_entity`` as an ``EntityMutated op=delete``
    JSONL record and replays it as a hard delete, so:
    - test 9a — a deleted canonical Subject is ABSENT after rebuild_all;
    - test 9b — delete→recreate journals TWO first-registrations and replay
      reproduces the SECOND (live) incarnation, not the first.
    """

    def test_deleted_subject_absent_after_rebuild(self, tmp_path):
        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t9a.db"),
                          event_log_path=str(events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            sdk.create_entity("subject", "delete-me-A",
                              subjectKind="core:other", is_episodic=False)
            oid = node_id(proj, "Subject", "delete-me-A")
            journal = _journaled(sdk, events)
            assert len(_name_sas(journal, "delete-me-A")) == 1
            assert sdk._delete_entity(oid) is True, "node must be deleted"
            rows = _subject_row(proj, "delete-me-A")
            assert not rows, "live node must be gone after delete"
            proj.rebuild_all(str(events), confirm_destructive=True)
            rows = _subject_row(proj, "delete-me-A", "createdAt")
            assert not rows, (
                "deleted Subject resurrects on rebuild — the #3299 defect "
                "(the delete is now journaled as EntityMutated op=delete)")
        finally:
            sdk.close()

    def test_delete_recreate_replays_second_incarnation(self, tmp_path):
        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t9b.db"),
                          event_log_path=str(events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            sdk.create_entity("subject", "delete-me-B",
                              subjectKind="core:other", is_episodic=False)
            oid = node_id(proj, "Subject", "delete-me-B")
            assert sdk._delete_entity(oid) is True
            sdk.create_entity("subject", "delete-me-B",
                              subjectKind="core:other", is_episodic=False)
            journal = _journaled(sdk, events)
            sas = _name_sas(journal, "delete-me-B")
            assert len(sas) == 2, (
                "delete→recreate must journal a second first-registration "
                "(the probe misses post-delete)")
            live_rows = _subject_row(proj, "delete-me-B", "createdAt")
            assert live_rows and live_rows[0][0] == sas[1]["createdAt"], (
                "live node carries the SECOND registration's createdAt")
            proj.rebuild_all(str(events), confirm_destructive=True)
            rows = _subject_row(proj, "delete-me-B", "createdAt")
            assert rows and rows[0][0] == sas[1]["createdAt"], (
                "replay must reproduce the SECOND incarnation — the "
                "journaled delete must not swallow the later recreate")
        finally:
            sdk.close()


# ── Green-pin: falsy-name no-phantom-line ──────────────────────────────────


class TestCreatedAtNoneGate:
    def test_explicit_created_at_none_is_synthesized_on_first_registration(
            self, tmp_path):
        """Green-pin for the review-round hardening: an explicit createdAt=None
        caller prop on a journaled first registration must NOT slip a NULL
        onto the journal line (replay ON CREATE would then stamp rebuild time
        ≠ live create time — the #2164-P4 drift class). The gate is
        `event.get("createdAt") is None` (not key-absence), so None is
        synthesized pre-apply. Discriminates the is-None gate: under the old
        key-absence gate the line would carry createdAt null and this fails."""
        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t9d.db"),
                          event_log_path=str(events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            sdk.create_entity("subject", "none-person",
                              subjectKind="core:other", is_episodic=False,
                              createdAt=None)
            journal = _journaled(sdk, events)
            sas = _name_sas(journal, "none-person")
            assert len(sas) == 1, sas
            line = sas[0]
            assert line.get("createdAt"), (
                "explicit createdAt=None must be synthesized on the first "
                f"registration, not journaled as null: {line!r}")
            rows = _subject_row(proj, "none-person", "createdAt")
            assert rows and rows[0][0] == line["createdAt"], rows
            proj.rebuild_all(str(events), confirm_destructive=True)
            rows = _subject_row(proj, "none-person", "createdAt")
            assert rows and rows[0][0] == line["createdAt"], (
                "rebuilt createdAt must equal the synthesized journaled "
                "value (no rebuild-time drift from a null line)")
        finally:
            sdk.close()


class TestFalsyName:
    def test_empty_name_create_does_not_mint_a_phantom_line(self, tmp_path):
        """Green-pin: an empty-name Subject create on a journaled SDK mints
        zero SubjectAdded lines AND zero Subject nodes — the truthy-name gate
        (event.get("name")) mirrors _upsert_subject's falsy-name early-return.
        A gate missing the truthy-name check would mint a phantom line on a
        no-op path (junk-line journal growth). Driven via _create_entity to
        bypass any public validation."""
        events = tmp_path / "events"
        events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t9c.db"),
                          event_log_path=str(events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            sdk._create_entity("Subject", "empty-name-id",
                               {"name": "", "subjectKind": "other",
                                "status": "live"}, "SubjectAdded")
            journal = _journaled(sdk, events)
            assert not _sas(journal), f"no phantom lines: {_sas(journal)}"
            rows = _subject_row(proj, "")
            assert not rows, "no Subject node may be minted for an empty name"
        finally:
            sdk.close()


# ── Test 10 (RED): EventAPI random-ulid coexistence (by-design pin) ────────

class TestEventAPICoexistence:
    def test_random_ulid_mention_between_sdk_creates_is_by_design(
            self, tmp_path):
        """By-design double-registration pin (delta 4): EventAPI add_subject
        mints a random ulid with NO canonical override → a mention between
        two SDK creates re-ids the live node (#1918 accepted), so the second
        SDK create probe-misses and journals a second canonical line.

        Layout pin: rebuild_all replays *.jsonl SORTED — B must NOT be
        replayed (replayed FIRST it first-wins B's createdAt ≠ live; replayed
        LAST it re-ids the node to the ulid). Rebuild the SDK log ONLY (A + C
        reproduce live — C already re-converged B's transient re-id live).
        Cross-file replay reorder is an accepted divergence (#330 class)."""
        sdk_events = tmp_path / "sdk_events"
        api_events = tmp_path / "api_events"
        sdk_events.mkdir()
        api_events.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t10.db"),
                          event_log_path=str(sdk_events / "events.jsonl"))
        try:
            proj = sdk._get_proj()
            api = _api_log(proj, api_events / "api.jsonl")
            name = "shared-person"
            # A: SDK first canonical registration
            sdk.create_entity("subject", name,
                              subjectKind="core:org", is_episodic=False)
            # B: EventAPI random-ulid mention — re-ids the live node (#1918)
            api.add_subject(name)
            # C: SDK re-mention — probe misses (live id is B's ulid) → line C
            sdk.create_entity("subject", name,
                              subjectKind="core:org", is_episodic=False)
            journal = _journaled(sdk, sdk_events)
            sas = _name_sas(journal, name)
            assert len(sas) == 2, (
                "SDK log must hold exactly two canonical SubjectAdded lines "
                f"(A + C; B lives on the API's own log): {sas}")
            assert sas[0]["id"] == sas[1]["id"] == node_id(proj, "Subject", name), sas
            api_journal = EventLog(str(api_events / "api.jsonl")).read_all()
            assert len(_name_sas(api_journal, name)) == 1, api_journal
            # live: re-canonicalized by C, createdAt first-won A's value
            live_rows = _subject_row(proj, name, "id", "createdAt")
            assert live_rows and live_rows[0][0] == node_id(
                proj, "Subject", name), live_rows
            assert live_rows[0][1] == sas[0]["createdAt"], (
                "live createdAt must be A's (first registration)")
            # rebuild against the SDK log ONLY
            proj.rebuild_all(str(sdk_events), confirm_destructive=True)
            rows = _subject_row(proj, name, "id", "createdAt")
            assert rows and rows[0][0] == node_id(
                proj, "Subject", name), (
                "rebuilt node must be canonical (B's ulid must not stick)")
            assert rows[0][1] == sas[0]["createdAt"], (
                "rebuilt createdAt must equal the SDK A-line value (== live)")
        finally:
            sdk.close()

    def test_cross_file_reversed_sort_replay_is_accepted(self, tmp_path):
        """Accepted-divergence contract pin (deep-review #3): when an EventAPI
        random-ulid log and the SDK canonical log for the SAME name share ONE
        rebuild dir, rebuild_all replays *.jsonl in sorted-filename order — a
        sort order reversed vs the live interleave first-wins the OTHER line's
        createdAt on rebuild ≠ live. Pinned so the accepted outcome is a
        contract, not an incidental (a future coalesce-direction change would
        silently break live/replay parity elsewhere).

        Layout: api.jsonl sorts BEFORE sdk_events.jsonl, so B replays first →
        rebuilt createdAt == B's (≠ live A's). Live keeps A's (createdAt
        first-won live); the divergence is exactly the documented cross-file
        class (#330; #2295 plan accepted divergences)."""
        shared = tmp_path / "shared"
        shared.mkdir()
        sdk = TortoiseSDK(str(tmp_path / "t10b.db"),
                          event_log_path=str(shared / "sdk_events.jsonl"))
        try:
            proj = sdk._get_proj()
            # API log lives in the SAME rebuild dir, sorted BEFORE the SDK log
            api = _api_log(proj, shared / "api.jsonl")
            name = "crossfile-person"
            sdk.create_entity("subject", name,
                              subjectKind="core:org", is_episodic=False)
            api.add_subject(name)  # random ulid, its own createdAt
            live_rows = _subject_row(proj, name, "id", "createdAt")
            assert live_rows, "live node must exist"
            proj.rebuild_all(str(shared), confirm_destructive=True)
            rows = _subject_row(proj, name, "id", "createdAt")
            assert rows, "cross-file rebuild must converge on one node"
            sdk_lines = _name_sas(
                EventLog(str(shared / "sdk_events.jsonl")).read_all(), name)
            api_lines = _name_sas(
                EventLog(str(shared / "api.jsonl")).read_all(), name)
            # B (api.jsonl) replays FIRST in sorted order → its createdAt wins
            assert rows[0][1] == api_lines[0]["createdAt"], (
                "sorted-first (api) line's createdAt must first-win on "
                "rebuild — accepted cross-file divergence (#330 class)")
            assert len(sdk_lines) == 1 and len(api_lines) == 1
        finally:
            sdk.close()
